"""Generic Declarative migration: structure is separate from executable bodies."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from tektonize.converter import Converter
from tektonize.tekton.declarative_pipeline import DeclarativePipeline
from tektonize.tekton.validation import validate_artifact
from tests.test_automation_acceptance import execute


def convert(
    tmp_path: Path, source: str, extra: dict[str, str] | None = None, *, intermediates: bool = True
) -> tuple[DeclarativePipeline, dict[str, Any], Path]:
    lib = tmp_path / "library"
    lib.mkdir(parents=True)
    (lib / "vars").mkdir()
    (lib / "vars" / "Flow.groovy").write_text(source)
    for path, text in (extra or {}).items():
        file = lib / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
    output = tmp_path / "output"
    result = Converter(lib, output, stage_filter=None if intermediates else {"05_final"}).run()
    assert result["failed"] == 0, result
    namespace: dict[str, Any] = {}
    code = (output / "05_final/vars/flow.py").read_text()
    exec(compile(code, "flow.py", "exec"), namespace)
    model = namespace["flow"]()
    assert isinstance(model, DeclarativePipeline)
    return model, yaml.safe_load((output / "conversion_report.yaml").read_text()), output


def test_unknown_dependencies_preserve_structure_and_importability(tmp_path: Path) -> None:
    source = """import absent.arbitrary.Factory
def call(Map config = [:]) {
    Factory services = new Factory(this, config)
    pipeline {
        agent { kubernetes { yaml libraryResource('pods/worker.yml') } }
        options { timeout(time: 8, unit: 'HOURS'); customOption('opaque') }
        stages {
            stage('First arbitrary name') {
                when { expression { return params.ENABLED } }
                steps { script { services.anyNewService.perform(config) } }
                post { always { services.archive() } }
            }
            stage('Second') { steps { sh 'echo "pipeline { stage() }"' } }
        }
        post { cleanup { services.destroy() }; failure { services.notify() } }
    }
}"""
    model, report, output = convert(tmp_path, source)
    assert [s["name"] for s in model.stages] == ["First arbitrary name", "Second"]
    assert [s["status"] for s in model.stages] == ["blocked", "supported"]
    assert "new Factory" in model.structure[0]["source"]
    root = model.structure[1]
    assert [n["kind"] for n in root["children"]] == ["agent", "options", "stages", "post"]
    assert [n["kind"] for n in root["children"][-1]["children"]] == ["cleanup", "failure"]
    with pytest.raises(NotImplementedError, match="lifecycle"):
        model.to_pipeline()
    with pytest.raises(NotImplementedError, match="services"):
        model.build_stage_body(model.stages[0]["id"])
    status = report["file_results"][0]["declarative_pipelines"][0]
    assert status["execution_status"] == "blocked"
    assert status["stage_bodies_supported"] == 1
    assert any(
        i["reason_code"] == "stage_body_blocked"
        for i in report["file_results"][0]["operation_issues"]
    )
    transformed = json.loads((output / "03_transformed/vars/Flow.json").read_text())
    assert transformed["data"]["declarative_pipelines"][0]["stage_bodies"] == model.stage_bodies
    manifest = json.loads((output / "source-manifest.json").read_text())
    assert manifest["resources"][0]["status"] == "missing"


def test_parameter_metadata_includes_unused_and_unresolved_declarations(tmp_path: Path) -> None:
    source = """import generic.Options
def call() {
    pipeline {
        parameters {
            booleanParam(name: 'ENABLED', defaultValue: false, description: 'Run check')
            string(name: 'UNUSED', defaultValue: '')
            choice(name: 'FLAVOR', choices: Options.FLAVORS)
            choice(name: 'DYNAMIC', choices: external.lookup())
            text(name: 'NOTES', defaultValue: 'one\\ntwo')
            customParameter(name: 'EXTENSION', extra: ['a', 'b'])
        }
        stages { stage('Anything') { steps { echo 'ok' } } }
    }
}"""
    model, _, output = convert(
        tmp_path,
        source,
        {
            "src/generic/Options.groovy": "package generic\nclass Options { static final List FLAVORS = ['small', 'large'] }"
        },
    )
    declarations = {p["name"]: p for p in model.parameter_declarations}
    assert declarations["ENABLED"]["type"] == "boolean"
    assert declarations["ENABLED"]["fields"]["defaultValue"]["value"] is False
    assert declarations["FLAVOR"]["fields"]["choices"]["value"] == ["small", "large"]
    assert declarations["DYNAMIC"]["fields"]["choices"] == {
        "expression": "external.lookup()",
        "resolved": False,
    }
    assert declarations["UNUSED"]["fields"]["defaultValue"]["value"] == ""
    assert set(model.param_schema.required) == {"ENABLED", "UNUSED", "FLAVOR", "DYNAMIC", "NOTES"}
    assert model.param_schema.optional == {}
    assert all("default" not in p for p in model.param_schema.to_params_list())
    namespace: dict[str, Any] = {}
    exec((output / "05_final/vars/flow.py").read_text(), namespace)
    assert namespace["_PARAM_SCHEMA"].declarations == model.parameter_declarations


@pytest.mark.parametrize(
    "status,success", [("200", True), ("301", True), ("302", True), ("503", False)]
)
def test_isolated_verification_body_runs_with_explicit_inputs(
    tmp_path: Path, status: str, success: bool
) -> None:
    source = r'''def call() {
    pipeline {
        stages {
            stage('Endpoint verification') {
                steps { container('runner') { script {
                    String host = sh(script: "printf '  ${deployment.host}  \\n'", returnStdout: true).trim()
                    sh """
                        echo "Checking ${host}"
                        code=\$(./request-status)
                        if [ "\${code}" != "200" ] && [ "\${code}" != "301" ] && [ "\${code}" != "302" ]; then
                            exit 1
                        fi
                        echo 'Verified'
                    """
                } } }
            }
        }
    }
}'''
    model, _, _ = convert(tmp_path, source)
    stage = model.stages[0]
    assert stage["status"] == "supported", stage["blockers"]
    assert stage["required_inputs"] == ["deployment"]
    with pytest.raises(ValueError, match="deployment"):
        model.build_stage_body(stage["id"])
    task = model.build_stage_body(stage["id"], inputs={"deployment": {"host": "example.invalid"}})
    validate_artifact(task)
    assert task.steps[0].image == "$(params.container-image-runner)"
    assert any(r["kind"] == "container_image" for r in task.requirements)
    request = tmp_path / "request-status"
    request.write_text("#!/bin/sh\nprintf '%s' \"$HTTP_STATUS\"\n")
    request.chmod(0o755)
    result, _ = execute(task, tmp_path, extra_env={"HTTP_STATUS": status}, check=False)
    assert (result.returncode == 0) is success, result.stderr
    assert "Checking example.invalid\n" in result.stdout
    assert ("Verified" in result.stdout) is success


def test_nested_stages_and_duplicate_names_have_distinct_paths(tmp_path: Path) -> None:
    model, _, _ = convert(
        tmp_path,
        """def call() { pipeline {
      stages {
        stage('Group') { parallel {
          stage('Repeated') { steps { echo 'left' } }
          stage('Repeated') { steps { echo 'right' } }
        } }
        stage(params.RUNTIME_NAME) { steps { unknownCall() } }
      }
    } }""",
    )
    assert [s["name"] for s in model.stages] == ["Group", "Repeated", "Repeated", None]
    assert len({s["id"] for s in model.stages}) == 4
    assert len({s["task_name"] for s in model.stages}) == 4
    assert model.stages[0]["status"] == "blocked"
    assert model.stages[-1]["name_expression"] == ["params.RUNTIME_NAME"]


def test_no_intermediates_still_has_source_manifest_and_structural_report(tmp_path: Path) -> None:
    _, report, output = convert(
        tmp_path,
        "def call() { pipeline { stages { stage('A') { steps { echo 'hi' } } } } }",
        intermediates=False,
    )
    assert not (output / "03_transformed").exists()
    assert (output / "source-manifest.json").exists()
    assert report["file_results"][0]["declarative_pipelines"][0]["stage_bodies_total"] == 1


def test_conditional_local_is_not_treated_as_an_external_capture(tmp_path: Path) -> None:
    model, _, _ = convert(
        tmp_path,
        """def call() { pipeline { stages { stage('X') { steps { script {
      if (params.FLAG) { def local = 'value' }
      sh(local)
    } } } } } }""",
    )
    assert model.stages[0]["status"] == "blocked"
    assert "producer" in model.stages[0]["blockers"][0]["message"]


def test_source_known_helper_is_resolved_without_a_method_allowlist(tmp_path: Path) -> None:
    # Class methods exercise the same Declarative analysis as vars entry points.
    from tektonize.emitter.python_emitter import PythonEmitter
    from tektonize.parser.groovy_ast import GroovyParser

    source = """class Example {
      def entirelyNewHelper(String value) { echo(value.trim()) }
      def workflow() { pipeline { stages { stage('Custom') { steps { entirelyNewHelper('done') } } } } }
    }"""
    parsed = GroovyParser().parse_source(source, "Example.groovy")
    namespace: dict[str, Any] = {}
    exec(PythonEmitter().emit_file(parsed), namespace)
    model = namespace["Example"]().workflow()
    assert model.stages[0]["status"] == "supported", model.stages
    task = model.build_stage_body(model.stages[0]["id"])
    result, _ = execute(task, tmp_path)
    assert "done" in result.stdout


def test_manifest_pins_resources_without_reading_outside_library(tmp_path: Path) -> None:
    from tektonize.parser.groovy_ast import GroovyParser
    from tektonize.source_manifest import build_source_manifest

    root = tmp_path / "lib"
    (root / "resources").mkdir(parents=True)
    resource = root / "resources/worker.yml"
    resource.write_text("image: sample:1\n")
    source = "def call() { libraryResource('worker.yml'); libraryResource('../../outside'); libraryResource(params.PATH) }"
    parsed = GroovyParser().parse_source(source, "Flow.groovy")
    inputs = [(Path("vars/Flow.groovy"), source, parsed)]
    first = build_source_manifest(root, inputs)
    assert [r["status"] for r in first["resources"]] == ["available", "outside_library", "dynamic"]
    assert first == build_source_manifest(root, inputs)
    resource.write_text("image: sample:2\n")
    assert first["source_set_sha256"] != build_source_manifest(root, inputs)["source_set_sha256"]


def test_unknown_outer_wrapper_retains_pipeline_without_inventing_wrapper_effects(
    tmp_path: Path,
) -> None:
    model, _, _ = convert(
        tmp_path,
        """def call() {
      anyFutureWrapper('configuration') {
        pipeline { stages { stage('Check') { steps { script { echo 'ok' } } } } }
      }
    }""",
    )
    assert model.structure[0]["kind"] == "anyFutureWrapper"
    assert [s["name"] for s in model.stages] == ["Check"]
    assert any("anyFutureWrapper" in d["message"] for d in model.diagnostics)
    step_node = model.structure[0]["children"][0]["children"][0]["children"][0]["children"][0]
    assert step_node["kind"] == "steps"
    assert step_node["children"][0]["kind"] == "script"


def test_scripted_stage_calls_are_not_additional_declarative_stages(tmp_path: Path) -> None:
    model, _, _ = convert(
        tmp_path,
        """def call() { pipeline {
      stages { stage('Outer') { steps { script { stage('Scripted') { echo 'inside' } } } } }
    } }""",
    )
    assert [s["name"] for s in model.stages] == ["Outer"]
    assert "Scripted" in model.source["body"]


@pytest.mark.parametrize(
    "source",
    [
        "def call(Closure pipeline) { pipeline { stages { } } }",
        "def call() { def pipeline = [:]; pipeline { stages { } } }",
        "class Example { def pipeline(Closure body) { body() }; def flow() { pipeline { echo 'hi' } } }",
    ],
)
def test_pipeline_shadowing_does_not_invent_a_declarative_entrypoint(source: str) -> None:
    from tektonize.emitter.python_emitter import PythonEmitter
    from tektonize.parser.groovy_ast import GroovyParser

    emitter = PythonEmitter()
    emitter.emit_file(GroovyParser().parse_source(source, "Example.groovy"))
    assert emitter.library_index is not None
    assert not emitter.library_index.declarative


def test_manifest_records_constructor_type_candidates_without_constructing_objects(
    tmp_path: Path,
) -> None:
    from tektonize.parser.groovy_ast import GroovyParser
    from tektonize.source_manifest import build_source_manifest

    parser = GroovyParser()
    source = "import generic.Factory\ndef call() { Factory thing = new Factory(this, [:], 'type'); thing.anyMethod() }"
    factory = "package generic\nclass Factory { Factory(Object script, Map settings, Config config, String name='default') { dangerousSideEffect() } }"
    inputs = [
        (Path("vars/Flow.groovy"), source, parser.parse_source(source, "vars/Flow.groovy")),
        (
            Path("src/generic/Factory.groovy"),
            factory,
            parser.parse_source(factory, "src/generic/Factory.groovy"),
        ),
    ]
    manifest = build_source_manifest(tmp_path, inputs)
    flow = next(f for f in manifest["files"] if f["path"] == "vars/Flow.groovy")
    ref = next(r for r in flow["references"] if r.get("kind") == "constructor")
    assert ref["argument_literal_types"] == [None, "Map", "String"]
    assert ref["resolution"] == "no_literal_type_match_requires_review"
    assert flow["declarations"][0]["references"][-1]["name"] == "anyMethod"


def test_symlinked_resources_outside_input_are_not_read(tmp_path: Path) -> None:
    from tektonize.source_manifest import build_source_manifest

    root = tmp_path / "lib"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "worker.yml").write_text("external content")
    (root / "resources").symlink_to(outside, target_is_directory=True)
    manifest = build_source_manifest(
        root, [(Path("Flow.groovy"), "libraryResource('worker.yml')", None)]
    )
    assert manifest["resources"][0]["status"] == "outside_library"
    assert "sha256" not in manifest["resources"][0]


def test_source_snapshot_and_parser_use_identical_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib

    root = tmp_path / "library"
    root.mkdir()
    path = root / "Flow.groovy"
    original = (
        b"def call() {\r\n pipeline { stages { stage('Original') { steps { echo 'ok' } } } }\r\n}"
    )
    path.write_bytes(original)
    converter = Converter(root, tmp_path / "output")
    parse_source = converter.parser.parse_source

    def concurrent_change(source: str, file_path: str) -> Any:
        path.write_text("def call() { throw new Exception('changed') }")
        return parse_source(source, file_path)

    monkeypatch.setattr(converter.parser, "parse_source", concurrent_change)
    assert converter.run()["failed"] == 0
    manifest = json.loads((tmp_path / "output/source-manifest.json").read_text())
    assert manifest["files"][0]["sha256"] == hashlib.sha256(original).hexdigest()
    namespace: dict[str, Any] = {}
    exec((tmp_path / "output/05_final/flow.py").read_text(), namespace)
    assert namespace["flow"]().stages[0]["name"] == "Original"


def test_inspecting_model_does_not_evaluate_source_argument_defaults(tmp_path: Path) -> None:
    model, _, _ = convert(
        tmp_path,
        """import missing.CustomType
      def call(CustomType config = fetchFromController()) {
        pipeline { stages { stage('A') { steps { echo 'ok' } } } }
      }
    """,
    )
    assert model.source["parameters"][0]["default_expression"] == "fetchFromController()"
    assert len(model.stages) == 1


def test_source_script_helper_is_not_unwrapped_as_jenkins_script(tmp_path: Path) -> None:
    from tektonize.emitter.python_emitter import PythonEmitter
    from tektonize.parser.groovy_ast import GroovyParser

    source = """class Example {
      def script(Closure body) { echo('before'.trim()); body(); echo('after'.trim()) }
      def flow() { pipeline { stages { stage('A') { steps { script { echo('inside'.trim()) } } } } } }
    }"""
    namespace: dict[str, Any] = {}
    exec(
        PythonEmitter().emit_file(GroovyParser().parse_source(source, "Example.groovy")), namespace
    )
    model = namespace["Example"]().flow()
    task = model.build_stage_body(model.stages[0]["id"])
    result, _ = execute(task, tmp_path)
    assert result.stdout.splitlines() == ["before", "inside", "after"]


def test_empty_map_remains_a_positional_call_argument() -> None:
    from tektonize.parser.operation_syntax import parse_call

    call = parse_call("Factory(this, [:], 'label')")
    assert call is not None
    assert call.args == ["this", "[:]", "'label'"]
    assert call.named == {}


def test_repeated_stage_commands_have_their_own_source_locations(tmp_path: Path) -> None:
    source = """def call() {
    pipeline {
        stages {
            stage('First') { steps { sh('echo identical') } }
            stage('Second') { steps { sh('echo identical') } }
        }
    }
}"""
    model, _, _ = convert(tmp_path, source)
    provenance = [stage["operations"][0]["provenance"] for stage in model.stages]
    assert [p["start_line"] for p in provenance] == [4, 5]
    assert len({p["operation_id"] for p in provenance}) == 2


def test_script_blocks_keep_lexical_scope_and_reject_leaked_locals(tmp_path: Path) -> None:
    model, _, _ = convert(
        tmp_path,
        """def call() { pipeline { stages { stage('A') { steps {
      script { def local = 'inside' }
      script { sh(local) }
    } } } } }""",
    )
    assert model.stages[0]["status"] == "blocked"
    assert "producer" in model.stages[0]["blockers"][0]["message"]


def test_native_script_scopes_work_inside_other_supported_wrappers(tmp_path: Path) -> None:
    model, _, _ = convert(
        tmp_path,
        """def call() { pipeline { stages { stage('A') { steps {
      withEnv(['MARK=present']) {
        script { def local = sh(script:'printf "$MARK"', returnStdout:true); echo(local.trim()) }
      }
    } } } } }""",
    )
    task = model.build_stage_body(model.stages[0]["id"])
    result, _ = execute(task, tmp_path)
    assert result.stdout.splitlines() == ["present"]


def test_ambiguous_entrypoint_overloads_retain_existing_blocker() -> None:
    from tektonize.emitter.python_emitter import PythonEmitter
    from tektonize.parser.groovy_ast import GroovyParser

    source = """class Example {
      def flow(String value) { pipeline { stages { stage('Text') { steps { echo value } } } } }
      def flow(Map value) { pipeline { stages { stage('Map') { steps { echo value } } } } }
    }"""
    emitter = PythonEmitter()
    emitter.emit_file(GroovyParser().parse_source(source, "Example.groovy"))
    assert emitter.library_index is not None
    assert not emitter.library_index.declarative
    assert all("overloaded entry point" in e for e in emitter.library_index.errors.values())
