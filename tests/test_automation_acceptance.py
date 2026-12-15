"""Behavioral acceptance tests for the TODO automation plan."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tektonize.converter import Converter
from tektonize.operation_issues import collect_operation_issues_from_python
from tektonize.tekton.pipeline_fragment import PipelineFragment
from tektonize.tekton.task_definition import TaskDefinition


def convert(
    tmp_path: Path, source: str, *, image: str | None = None, filename: str = "Example.groovy"
) -> tuple[dict[str, Any], dict[str, Any], str]:
    lib = tmp_path / "lib"
    lib.mkdir(exist_ok=True)
    (lib / filename).write_text(source)
    out = tmp_path / "out"
    report = Converter(input_dir=lib, output_dir=out, default_image=image).run()
    assert report["failed"] == 0, report
    import yaml

    report = yaml.safe_load((out / "conversion_report.yaml").read_text())
    output = next(p for p in (out / "05_final").glob("*.py") if p.name != "__init__.py")
    code = output.read_text()
    ns: dict[str, Any] = {}
    exec(compile(code, str(output), "exec"), ns)
    return ns, report, code


def factory(
    tmp_path: Path, body: str, params: str = "", args: tuple[Any, ...] = ()
) -> TaskDefinition | PipelineFragment:
    ns, _, _ = convert(tmp_path, f"class Example {{ def run({params}) {{ {body} }} }}")
    return ns["Example"]().run(*args)


def execute(
    task: TaskDefinition,
    tmp_path: Path,
    *,
    extra_env: dict[str, str] | None = None,
    check: bool = True,
) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
    assert len(task.steps) == 1
    step = task.steps[0]
    env = dict(os.environ)
    paths = {result["name"]: tmp_path / (result["name"] + ".result") for result in task.results}
    for key, val in step.env.items():
        val = val.replace("$(workspaces.shared-workspace.path)", str(tmp_path))
        for name, path in paths.items():
            val = val.replace("$(results." + name + ".path)", str(path))
        env[key] = val
    env.update(extra_env or {})
    result = subprocess.run(
        [sys.executable, "-c", step.script],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=check,
    )
    return result, {k: p.read_text() for k, p in paths.items() if p.exists()}


def test_quote_aware_shell_and_multiple_calls(tmp_path: Path) -> None:
    task = factory(tmp_path, "sh('echo first'); sh('echo returnStatus: false; // literal')")
    assert isinstance(task, TaskDefinition)
    assert [s.script for s in task.steps] == ["echo first", "echo returnStatus: false; // literal"]


def test_interpolation_and_literal_shell_variables(tmp_path: Path) -> None:
    task = factory(
        tmp_path,
        """sh("echo ${person}"); sh('echo $HOME'); sh("echo \\$HOME")""",
        "String person",
        ("Ada",),
    )
    assert isinstance(task, TaskDefinition)
    assert [s.script for s in task.steps] == ["echo Ada", "echo $HOME", "echo $HOME"]


def test_method_factories_do_not_collide(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        "class First { def run() { sh('first') } }\nclass Second { def run() { sh('second') } }",
    )
    assert ns["First"]().run().steps[0].script == "first"
    assert ns["Second"]().run().steps[0].script == "second"


def test_instance_capture_and_default_image(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        "class Example { String command\n Example(String command) { this.command = command }\n def run() { sh(this.command) } }",
        image="busybox:1.36",
    )
    task = ns["Example"]("echo field").run()
    assert task.steps[0].script == "echo field"
    assert task.steps[0].image == "busybox:1.36"
    other = tmp_path / "other"
    other.mkdir()
    assert factory(other, "sh('echo default')").steps[0].image == "ubuntu:22.04"


def test_nested_dir_env_scope_restoration(tmp_path: Path) -> None:
    task = factory(
        tmp_path,
        "withEnv(['A=outer']) { dir('one') { withEnv(['A=inner']) { dir('two') { sh('a') } }; sh('b') } }; sh('c')",
    )
    assert isinstance(task, TaskDefinition)
    assert task.steps[0].working_dir.endswith("/one/two")
    assert task.steps[0].env == {"A": "inner"}
    assert task.steps[1].env == {"A": "outer"}
    assert task.steps[1].working_dir.endswith("/one")
    assert task.steps[2].env == {}


def test_dynamic_env_preserves_strings_and_rejects_nested_lists(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path, "class Example { def run(moreEnv) { withEnv(['A=1', moreEnv]) { sh('env') } } }"
    )
    result, _ = execute(ns["Example"]().run("B=2"), tmp_path)
    assert "A=1" in result.stdout.splitlines()
    assert "B=2" in result.stdout.splitlines()
    result, _ = execute(ns["Example"]().run(["B=2"]), tmp_path, check=False)
    assert result.returncode != 0
    assert "withEnv requires NAME=value strings" in result.stderr
    assert not result.stdout


def test_all_credentials_and_one_binding_pass(tmp_path: Path) -> None:
    task = factory(
        tmp_path,
        "withCredentials([string(credentialsId:'one',variable:'TOKEN'), usernamePassword(credentialsId:'two',usernameVariable:'USER',passwordVariable:'PASS'),file(credentialsId:'three',variable:'CONFIG')]) { sh('run') }; sh('outside')",
    )
    assert isinstance(task, TaskDefinition)
    assert {r["credential_id"] for r in task.requirements} == {"one", "two", "three"}
    assert "secretRef" not in json.dumps(task.to_dict())
    bound = task.bind_credentials(
        {
            "one": {"secret_name": "token-secret", "keys": {"variable": "token"}},
            "two": {
                "secret_name": "login-secret",
                "keys": {"usernameVariable": "user", "passwordVariable": "password"},
            },
            "three": {"secret_name": "file-secret", "keys": {"variable": "config"}},
        }
    )
    assert not bound.requirements
    env = bound.steps[0].to_dict()["env"]
    assert {entry["name"] for entry in env} == {"TOKEN", "USER", "PASS", "CONFIG"}
    assert bound.steps[0].volume_mounts and bound.volumes
    assert not bound.steps[1].volume_mounts and not bound.steps[1].env_value_from
    assert len(task.requirements) == 3  # Binding returns a copy.


def test_source_container_image_and_unbound_image(tmp_path: Path) -> None:
    task = factory(
        tmp_path,
        "podTemplate(containers:[containerTemplate(name:'build',image:'alpine:3.20')]) { container('build') { sh('make') } }",
    )
    assert isinstance(task, TaskDefinition)
    assert task.steps[0].image == "alpine:3.20" and not task.requirements
    other = tmp_path / "other"
    other.mkdir()
    unbound = factory(other, "container('build') { sh('make') }")
    assert unbound.requirements[0]["container"] == "build"
    assert unbound.steps[0].image == "$(params.container-image-build)"


def test_wrapper_arguments_closure_and_inheritance(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        """
class Base {
  def command(String text) { sh(text) }
  def scoped(String label, Closure body) { withEnv(["LABEL=${label}"]) { body() } }
}
class Example extends Base {
  def run(String label) { scoped('inner') { command("echo ${label}") } }
}
""",
    )
    task = ns["Example"]().run("outer")
    assert task.steps[0].script == "echo outer"
    assert task.steps[0].env == {"LABEL": "inner"}


def test_wrapper_cycle_is_diagnosed(tmp_path: Path) -> None:
    ns, report, _ = convert(
        tmp_path,
        "class Example { def recurse() { recurse() }; def run() { recurse(); sh('never') } }",
    )
    with pytest.raises(NotImplementedError, match="wrapper_cycle"):
        ns["Example"]().run()
    assert any(
        "wrapper_cycle" in i["unresolved_dependency"]
        for i in report["file_results"][0]["operation_issues"]
    )


def test_local_input_is_not_a_jenkins_step(tmp_path: Path) -> None:
    ns, _, code = convert(
        tmp_path,
        "class Example { def input(String text) { return text }; def run() { input('local') } }",
    )
    assert ns["Example"]().run() == "local"
    assert "input step" not in code


def test_implicit_return(tmp_path: Path) -> None:
    ns, _, _ = convert(tmp_path, "class Example { def answer() { 42 } }")
    assert ns["Example"]().answer() == 42


def test_vars_factory(tmp_path: Path) -> None:
    ns, _, _ = convert(tmp_path, "def call(String text) { sh(text) }", filename="runCommand.groovy")
    assert ns["run_command"]("echo entry").steps[0].script == "echo entry"


def test_stdout_status_trim_and_workspace_runtime(tmp_path: Path) -> None:
    task = factory(
        tmp_path,
        """
def raw = sh(script: 'printf "hi\\n\\n"', returnStdout: true)
writeFile(file:'raw.txt', text:raw)
def trimmed = sh(script:'printf "  hi  \\n"', returnStdout:true).trim()
writeFile(file:'trimmed.txt', text:trimmed)
def status = sh(script:'exit 7', returnStatus:true)
if (status == 7) { writeFile(file:'status.txt', text:'failed') }
def loaded = readFile('raw.txt')
return loaded
""",
    )
    assert isinstance(task, TaskDefinition)
    assert not (tmp_path / "raw.txt").exists()
    _, results = execute(task, tmp_path)
    assert (tmp_path / "raw.txt").read_text() == "hi\n\n"
    assert (tmp_path / "trimmed.txt").read_text() == "hi"
    assert (tmp_path / "status.txt").read_text() == "failed"
    names = json.loads(task.annotations["tektonize.dev/runtime-results"])
    assert json.loads(Path(results[names["return_value"]]).read_text()) == "hi\n\n"
    assert set(names) == {"return_value"}


def test_runtime_json_yaml_exists_and_scoped_cleanup(tmp_path: Path) -> None:
    task = factory(
        tmp_path,
        """
writeFile(file:'data.json', text:'{"answer":42}')
def data = readJSON(file:'data.json')
writeYaml(file:'data.yaml', data:data)
def yaml = readYaml(file:'data.yaml')
writeJSON(file:'copy.json', json:yaml)
def exists = fileExists('copy.json')
if (exists == true) { sh('touch exists') }
try { sh('exit 9') } finally { writeFile(file:'cleanup', text:'done') }
""",
    )
    assert isinstance(task, TaskDefinition)
    result, _ = execute(task, tmp_path, check=False)
    assert result.returncode != 0
    assert (tmp_path / "cleanup").read_text() == "done"
    assert json.loads((tmp_path / "copy.json").read_text()) == {"answer": 42}
    assert (tmp_path / "exists").exists()
    assert "PyYAML" in task.requirements[-1]["requires"]


def test_parallel_join_retry_timeout_and_definitions(tmp_path: Path) -> None:
    graph = factory(
        tmp_path,
        """
stage('build') { sh('build') }
parallel(left:{ sh('left') }, right:{ sh('right') })
retry(3) { timeout(time:2, unit:'DAYS') { stage('test') { sh('test') } } }
""",
    )
    assert isinstance(graph, PipelineFragment)
    assert len(graph.tasks) == len(graph.task_definitions) == 4
    first, left, right, last = graph.tasks
    assert left.run_after == right.run_after == [first.name]
    assert set(last.run_after) == {left.name, right.name}
    assert last.retries == 2 and last.timeout == "48h"
    assert all("taskSpec" in t and "taskRef" not in t for t in graph.to_pipeline()["spec"]["tasks"])


def test_parameter_conditions_and_pipeline_cleanup(tmp_path: Path) -> None:
    graph = factory(
        tmp_path,
        """
try {
  if (params.MODE == 'go') { stage('build') { sh('build') } }
} finally { sh('cleanup') }
""",
    )
    assert isinstance(graph, PipelineFragment)
    assert graph.tasks[0].when[0].to_dict() == {
        "input": "$(params.MODE)",
        "operator": "in",
        "values": ["go"],
    }
    assert graph.finally_tasks and not graph.finally_tasks[0].run_after
    assert {p["name"] for p in graph.to_pipeline()["spec"]["params"]} == {"MODE"}


def test_runtime_result_crosses_stage_boundary(tmp_path: Path) -> None:
    graph = factory(
        tmp_path,
        "stage('produce') { version = sh(script:'echo v1',returnStdout:true).trim() }; stage('consume') { sh(\"echo ${version}\") }",
    )
    assert isinstance(graph, PipelineFragment)
    producer, consumer = graph.tasks
    assert consumer.run_after == [producer.name]
    assert consumer.params["input-version"].startswith("$(tasks." + producer.name + ".results.")
    assert "$(params.input-version)" in graph.task_definitions[1].steps[0].env.values()
    _, produced = execute(graph.task_definitions[0], tmp_path)
    value = next(iter(produced.values()))
    task = graph.task_definitions[1]
    task.steps[0].env = {
        k: v.replace("$(params.input-version)", value) for k, v in task.steps[0].env.items()
    }
    result, _ = execute(task, tmp_path)
    assert result.stdout == "v1\n"


@pytest.mark.parametrize(
    "body, reason",
    [
        ("retry(2) { parallel(left:{ sh('a') }, right:{ sh('b') }) }", "scope"),
        ("timeout(time:1,activity:true) { sh('a') }", "activity"),
        ("catchError(buildResult:'UNSTABLE') { sh('a') }", "unsupported"),
        (
            "if (params.X == 'yes') { def result = sh(script:'echo x',returnStdout:true) }; sh(result)",
            "producer",
        ),
    ],
)
def test_unsupported_semantics_remain_explicit(tmp_path: Path, body: str, reason: str) -> None:
    ns, _, _ = convert(tmp_path, "class Example { def run() { " + body + " } }")
    with pytest.raises(NotImplementedError, match=reason):
        ns["Example"]().run()


def test_comment_stubs_and_string_markers_are_not_coverage() -> None:
    issues = collect_operation_issues_from_python(
        "def run():\n    # TaskStep(script='echo x')\n    return 'TEKTONIZE-TODO: text'\n"
    )
    assert len(issues) == 1 and issues[0].disposition == "unsupported"
    assert issues[0].start_line == 0 and issues[0].extras["output_line"] == 2


def test_reporting_uses_original_method_span(tmp_path: Path) -> None:
    _, report, _ = convert(
        tmp_path, "// source header\n\nclass Example {\n  def run() {\n    sh('hello')\n  }\n}\n"
    )
    issues = report["file_results"][0]["operation_issues"]
    converted = [i for i in issues if i["disposition"] == "converted"]
    assert len(converted) == 1
    assert converted[0]["owning_method"] == "Example.run"
    assert (converted[0]["start_line"], converted[0]["end_line"]) == (5, 5)


def test_pinned_tekton_v1_schema(tmp_path: Path) -> None:
    """Validate complete generated object shapes against the upstream v1 definitions."""
    from jsonschema import Draft4Validator

    schema = json.loads(
        (Path(__file__).parent / "fixtures/tekton-v0.65.2/swagger.json").read_text()
    )
    task = factory(
        tmp_path,
        "withCredentials([string(credentialsId:'one',variable:'TOKEN')]) { sh('echo $TOKEN') }",
    )
    assert isinstance(task, TaskDefinition)
    task = task.bind_credentials(
        {"one": {"secret_name": "token-secret", "keys": {"variable": "token"}}}
    )
    Draft4Validator({**schema, "$ref": "#/definitions/v1.Task"}).validate(task.to_dict())
    directory = tmp_path / "graph"
    directory.mkdir()
    graph = factory(
        directory,
        "stage('build') { sh('build') }; parallel(a:{sh('a')},b:{sh('b')}); retry(2) { timeout(time:1,unit:'MINUTES') { sh('check') } }",
    )
    assert isinstance(graph, PipelineFragment)
    Draft4Validator({**schema, "$ref": "#/definitions/v1.Pipeline"}).validate(graph.to_pipeline())
    invalid = task.to_dict()
    invalid["spec"]["steps"][0]["env"] = ["TOKEN"]
    assert list(Draft4Validator({**schema, "$ref": "#/definitions/v1.Task"}).iter_errors(invalid))


def test_scopes_wrap_each_pipeline_task(tmp_path: Path) -> None:
    graph = factory(
        tmp_path,
        "withEnv(['A=1']) { dir('work') { stage('one') { sh('one') }; stage('two') { sh('two') } } }",
    )
    assert isinstance(graph, PipelineFragment)
    assert len(graph.tasks) == 2
    assert all(
        t.steps[0].env == {"A": "1"} and t.steps[0].working_dir.endswith("/work")
        for t in graph.task_definitions
    )


def test_wrapper_cleanup_runs_and_caller_continues(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        """
class Example {
  def scoped(Closure body) { try { return body() } finally { writeFile(file:'cleanup',text:'done') } }
  def run() { scoped { writeFile(file:'body',text:'yes') }; writeFile(file:'after',text:'yes') }
}
""",
    )
    task = ns["Example"]().run()
    execute(task, tmp_path)
    assert (tmp_path / "cleanup").read_text() == "done"
    assert (tmp_path / "after").read_text() == "yes"


def test_multiple_closure_invocations_are_explicit(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        "class Example { def twice(Closure body) { body(); body() }; def run() { twice { sh('once') } } }",
    )
    assert [step.script for step in ns["Example"]().run().steps] == ["once", "once"]


def test_wrapper_defaults_and_cross_file_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib

    lib = tmp_path / "lib"
    sources = lib / "src" / "neutral_wrapper_fixture"
    sources.mkdir(parents=True)
    (sources / "Helper.groovy").write_text(
        "package neutral_wrapper_fixture\nclass Helper { static def execute(String text = 'echo default') { sh(text) } }"
    )
    (sources / "Example.groovy").write_text(
        "package neutral_wrapper_fixture\nimport neutral_wrapper_fixture.Helper\nclass Example { def run() { Helper.execute() } }"
    )
    out = tmp_path / "out"
    report = Converter(input_dir=lib, output_dir=out).run()
    assert report["failed"] == 0
    monkeypatch.syspath_prepend(str(out / "05_final/src"))
    module = importlib.import_module("neutral_wrapper_fixture.example")
    try:
        assert module.Example().run().steps[0].script == "echo default"
    finally:
        for key in list(sys.modules):
            if key.startswith("neutral_wrapper_fixture"):
                del sys.modules[key]


def test_credential_precedence_and_pipeline_binding(tmp_path: Path) -> None:
    task = factory(
        tmp_path,
        "withEnv(['TOKEN=outside']) { withCredentials([string(credentialsId:'one',variable:'TOKEN')]) { sh('one'); withEnv(['TOKEN=inside']) { sh('two') } } }",
    )
    assert isinstance(task, TaskDefinition)
    bound = task.bind_credentials({"one": {"secret_name": "secret", "keys": {"variable": "token"}}})
    assert "TOKEN" in bound.steps[0].env_value_from and "TOKEN" not in bound.steps[0].env
    assert bound.steps[1].env["TOKEN"] == "inside" and not bound.steps[1].env_value_from
    directory = tmp_path / "graph"
    directory.mkdir()
    graph = factory(
        directory,
        "stage('one') { withCredentials([string(credentialsId:'one',variable:'TOKEN')]) { sh('one') } }",
    )
    assert isinstance(graph, PipelineFragment)
    assert graph.requirements[0]["credential_id"] == "one"
    assert "tektonize.dev/requirements" in graph.to_pipeline()["metadata"]["annotations"]
    bound_graph = graph.bind_credentials(
        {"one": {"secret_name": "secret", "keys": {"variable": "token"}}}
    )
    assert not bound_graph.requirements


def test_nested_runtime_credentials_restore_scope(tmp_path: Path) -> None:
    task = factory(
        tmp_path,
        """
withCredentials([string(credentialsId:'one',variable:'TOKEN')]) {
 writeFile(file:'one',text:env.TOKEN)
 withCredentials([string(credentialsId:'two',variable:'TOKEN')]) { writeFile(file:'two',text:env.TOKEN) }
 writeFile(file:'after',text:env.TOKEN)
}
""",
    )
    assert isinstance(task, TaskDefinition)
    secrets = {
        r["env_names"]["TOKEN"]: r["credential_id"]
        for r in task.requirements
        if r["kind"] == "credential"
    }
    execute(task, tmp_path, extra_env=secrets)
    assert [(tmp_path / name).read_text() for name in ("one", "two", "after")] == [
        "one",
        "two",
        "one",
    ]


def test_runtime_missing_file_does_not_read_factory_filesystem(tmp_path: Path) -> None:
    task = factory(
        tmp_path,
        "def exists = fileExists('absent'); if (exists == false) { writeFile(file:'missing',text:'yes') }",
    )
    assert isinstance(task, TaskDefinition)
    assert not (tmp_path / "missing").exists()
    execute(task, tmp_path)
    assert (tmp_path / "missing").read_text() == "yes"


def test_reject_unsupported_encoding_and_duration(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        "class Example { def run() { readFile(file:'a',encoding:'UnknownCodec') }; def timed() { timeout(time:2,unit:'WEEKS') { sh('a') } } }",
    )
    with pytest.raises(NotImplementedError, match="encoding"):
        ns["Example"]().run()
    with pytest.raises(NotImplementedError, match="known unit"):
        ns["Example"]().timed()


def test_secret_ref_has_complete_key_references() -> None:
    from tektonize.tekton.param_schema import SecretRef

    unresolved = SecretRef(credential_id="logical", env_bindings={"TOKEN": "token"}).to_dict()
    assert unresolved["envBindings"] == {"TOKEN": "token"} and "env" not in unresolved
    resolved = SecretRef(secret_name="bound", env_bindings={"TOKEN": "token"}).to_dict()
    assert resolved["env"][0]["valueFrom"]["secretKeyRef"]["name"] == "bound"


def test_return_stdout_and_java_trim(tmp_path: Path) -> None:
    task = factory(
        tmp_path, "return sh(script:'printf \\\"  hi  \\\\n\\\"',returnStdout:true).trim()"
    )
    assert isinstance(task, TaskDefinition)
    _, results = execute(task, tmp_path)
    result = json.loads(task.annotations["tektonize.dev/runtime-results"])["return_value"]
    assert json.loads(Path(results[result]).read_text()) == "hi"


def test_parameter_named_sh_is_not_a_builtin(tmp_path: Path) -> None:
    ns, _, _ = convert(tmp_path, "class Example { def run(Closure sh) { sh('hello') } }")
    with pytest.raises(NotImplementedError, match="dynamic parameter call"):
        ns["Example"]().run(lambda text: text)


def test_captured_argument_names_do_not_collide(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        "class Example { String command = 'field'\n def run(String this_command) { sh(this_command); sh(this.command) } }",
    )
    task = ns["Example"]().run("param")
    assert [s.script for s in task.steps] == ["param", "field"]


def test_case_distinct_class_factories_are_unique(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        "class FooBar { def run() { sh('first') } }\nclass Foo_bar { def run() { sh('second') } }",
    )
    assert ns["FooBar"]().run().steps[0].script == "first"
    assert ns["Foo_bar"]().run().steps[0].script == "second"
    assert ns["FooBar"]().run().name != ns["Foo_bar"]().run().name


def test_parsed_graph_helpers_retain_bodies() -> None:
    from tektonize.transformer.pipeline_graphs import build_sequential_fragment, parse_stage

    stage = parse_stage("stage('build') { sh('make') }")
    assert stage is not None and stage.ops
    graph = build_sequential_fragment([stage])
    assert graph.task_definitions[0].steps[0].script == "make"


def test_top_level_lowering_is_in_transform_artifact(tmp_path: Path) -> None:
    convert(tmp_path, "def call() { sh('entry') }", filename="entry.groovy")
    transformed = json.loads((tmp_path / "out/03_transformed/entry.json").read_text())
    assert transformed["data"]["lowered_operations"][0]["method"] == "call"


def test_runtime_json_retains_factory_value_types(tmp_path: Path) -> None:
    task = factory(
        tmp_path,
        "writeJSON(file:'map.json',json:config); writeJSON(file:'number.json',json:42); writeJSON(file:'bool.json',json:false)",
        "Map config",
        ({"answer": 42},),
    )
    assert isinstance(task, TaskDefinition)
    execute(task, tmp_path)
    assert json.loads((tmp_path / "map.json").read_text()) == {"answer": 42}
    assert json.loads((tmp_path / "number.json").read_text()) == 42
    assert json.loads((tmp_path / "bool.json").read_text()) is False


def test_json_result_retains_type_across_stages(tmp_path: Path) -> None:
    graph = factory(
        tmp_path,
        "stage('produce') { data = readJSON(text:'{\"answer\":42}') }; stage('consume') { writeJSON(file:'copy.json',json:data) }",
    )
    assert isinstance(graph, PipelineFragment)
    _, produced = execute(graph.task_definitions[0], tmp_path)
    result_name = json.loads(
        graph.task_definitions[0].annotations["tektonize.dev/runtime-results"]
    )["data"]
    consumer = graph.task_definitions[1]
    consumer.steps[0].env = {
        k: v.replace("$(params.input-data)", produced[result_name])
        for k, v in consumer.steps[0].env.items()
    }
    execute(consumer, tmp_path)
    assert json.loads((tmp_path / "copy.json").read_text()) == {"answer": 42}


def test_runtime_requirement_is_in_source_report(tmp_path: Path) -> None:
    _, report, _ = convert(tmp_path, "class Example { def run() { readFile('runtime-file') } }")
    issue = next(
        i
        for i in report["file_results"][0]["operation_issues"]
        if i["reason_code"] == "runtime_capabilities_binding"
    )
    assert issue["extras"]["requirement"]["requires"] == ["python3"]
    assert issue["disposition"] == "binding_required"


def test_empty_condition_input_is_serialized_literally() -> None:
    from tektonize.tekton.pipeline_fragment import WhenCondition

    assert WhenCondition(input_value="", values=[""]).to_dict()["input"] == ""


def test_return_in_wrapper_does_not_return_from_caller(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        "class Example { def capture() { return sh(script:'echo hello',returnStdout:true) }; def run() { capture(); writeFile(file:'after',text:'ran') } }",
    )
    execute(ns["Example"]().run(), tmp_path)
    assert (tmp_path / "after").read_text() == "ran"
