"""Neutral behavioral regressions for the follow-up automation plan."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tektonize.transformer.value_expressions import evaluate_expression, parse_expression
from tests.test_automation_acceptance import convert, execute, factory


def evaluate(text: str, **values: Any) -> Any:
    return evaluate_expression(parse_expression(text), values.__getitem__)


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("null == false", False),
        ("false == 0", False),
        ("1 == 1.0", True),
        ("1 == '1'", False),
        ("null == null", True),
        ("![]", True),
        ("![:]", True),
        ("!''", True),
        ("!'false'", False),
        ("!0", True),
        ("!null", True),
        ("false && missing.key", False),
        ("true || missing.key", True),
        ("[a:1, b:2].a + 2", 3),
        ("[a:null].a ?: 'fallback'", "fallback"),
        ("null?.a ?: 'fallback'", "fallback"),
        ("true ? 'yes' : missing.key", "yes"),
        ("[1,2][0]", 1),
        ("[a:1].getOrDefault('b', 2)", 2),
        ("3..1", [3, 2, 1]),
    ],
)
def test_typed_values(expression: str, expected: Any) -> None:
    assert evaluate(expression) == expected


def test_returned_local_sh_keeps_lexical_dispatch(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        "class Example { def sh(String text) { return 'local' }; def run() { return sh('echo unexpected') } }",
    )
    assert ns["Example"]().run() == "local"


def test_declarations_maps_reassignment_assertion(tmp_path: Path) -> None:
    task = factory(
        tmp_path,
        """def config = [message:'hello', enabled:true]
    def message = config.message
    message = message + ' world'
    assert config.enabled && message != null : 'required'
    sh("printf '%s' '${message}'")""",
    )
    result, _ = execute(task, tmp_path)
    assert result.stdout == "hello world"


def test_assertion_prevents_shell_side_effect(tmp_path: Path) -> None:
    task = factory(
        tmp_path, "assert enabled : 'disabled'; sh('touch unexpected')", "boolean enabled", (False,)
    )
    result, _ = execute(task, tmp_path, check=False)
    assert result.returncode != 0
    assert "disabled" in result.stderr
    assert not (tmp_path / "unexpected").exists()


def test_script_alias_and_named_map_wrapper(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        """class Example {
    def scoped(Map options, Closure body) { withEnv(["LABEL=${options.label}"]) { body() } }
    def run(Object context) { def script = context.script; scoped(label:'value') { script.sh('echo alias') } }
    }""",
    )
    task = ns["Example"]().run(object())
    assert task.steps[0].script == "echo alias"
    assert task.steps[0].env == {"LABEL": "value"}


def test_nested_wrapper_returns_do_not_return_caller(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        """class Example {
    def version() { return sh(script:'printf v1', returnStdout:true) }
    def helper() { def result = version(); return result + '-ok' }
    def run() { def version = helper(); sh("printf '%s' '${version}'"); sh('printf done') }
    }""",
    )
    result, _ = execute(ns["Example"]().run(), tmp_path)
    assert result.stdout == "v1-okdone"


def test_known_container_and_base64_roundtrip(tmp_path: Path) -> None:
    payload = bytes(range(256)) * 40
    (tmp_path / "input.bin").write_bytes(payload)
    task = factory(
        tmp_path,
        """podTemplate(containers:[containerTemplate(name:'worker',image:'python:3.12')]) {
    container('worker') {
      def encoded = readFile(file:'input.bin', encoding:'Base64')
      writeFile(file:'output.bin', text:encoded, encoding:'Base64')
    } }""",
    )
    assert task.steps[0].image == "python:3.12"
    execute(task, tmp_path)
    assert (tmp_path / "output.bin").read_bytes() == payload


def test_loops_truth_and_captured_closure_writes(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        """class Example {
      def twice(Closure body) { body(); body() }
      def run() {
        def count = 0
        twice { count = count + 1 }
        for (item in ['a','b']) { if (count == 2) { sh("printf ${item}") } }
        [x:1,y:2].each { key, val -> sh("printf ${key}${val}") }
      }
    }""",
    )
    result, _ = execute(ns["Example"]().run(), tmp_path)
    assert result.stdout == "abx1y2"


def test_environment_unset_path_and_restore(tmp_path: Path) -> None:
    task = factory(
        tmp_path,
        """withEnv(['REMOVE=', 'PATH+TOOLS=/tools']) {
        sh('test -z "${REMOVE+x}"; printf "%s\\n" "$PATH"')
    }
    sh('printf "%s\\n" "$REMOVE:$PATH"')""",
    )
    result, _ = execute(task, tmp_path, extra_env={"REMOVE": "original", "PATH": "/bin"})
    assert result.stdout.splitlines() == ["/tools:/bin", "original:/bin"]


def test_json_return_text_and_scoped_deletion(tmp_path: Path) -> None:
    task = factory(
        tmp_path,
        """def text = writeJSON(json:[message:'hello'], returnText:true)
    writeFile(file:'data.json', text:text)
    dir('temporary') { sh('touch disposable'); deleteDir() }
    def here = pwd()
    sh("test -f '${here}/data.json'")""",
    )
    execute(task, tmp_path)
    assert json.loads((tmp_path / "data.json").read_text()) == {"message": "hello"}
    assert list((tmp_path / "temporary").iterdir()) == []


def test_two_images_keep_values_and_environment(tmp_path: Path) -> None:
    from dataclasses import replace

    from tektonize.tekton.task_definition import TaskDefinition

    task = factory(
        tmp_path,
        """podTemplate(containers:[containerTemplate(name:'one',image:'python:3.12'), containerTemplate(name:'two',image:'python:3.13')]) {
      container('one') { text = readFile('input.txt'); sh('printf first') }
      withEnv(['LABEL=scoped']) { container('two') { writeFile(file:'copy.txt',text:text); sh('printf "$LABEL"') } }
    }""",
    )
    (tmp_path / "input.txt").write_text("retained\r\n", newline="")
    assert [step.image for step in task.steps] == ["python:3.12", "python:3.13"]
    outputs = []
    for step in task.steps:
        result, _ = execute(replace(task, steps=[step]), tmp_path)
        outputs.append(result.stdout)
    assert outputs == ["first", "scoped"]
    assert (tmp_path / "copy.txt").read_bytes() == b"retained\r\n"
    assert isinstance(task, TaskDefinition)


def test_unused_large_file_is_not_exported(tmp_path: Path) -> None:
    (tmp_path / "large").write_text("x" * 100_000)
    task = factory(tmp_path, "def unused = readFile('large'); sh('printf done')")
    assert not task.results
    result, _ = execute(task, tmp_path)
    assert result.stdout == "done"


def test_finite_stage_expansion_and_branch_map(tmp_path: Path) -> None:
    from tektonize.tekton.pipeline_fragment import PipelineFragment
    from tektonize.tekton.validation import validate_artifact

    task = factory(
        tmp_path,
        """for (item in ['a','b']) { stage("build-${item}") { sh("echo ${item}") } }
      def branches = [left:{ sh('echo left') }, right:{ sh('echo right') }]
      parallel branches""",
    )
    assert isinstance(task, PipelineFragment)
    assert len(task.tasks) == 4
    assert "build-a" in task.tasks[0].name and "build-b" in task.tasks[1].name
    assert task.tasks[2].run_after == task.tasks[3].run_after == [task.tasks[1].name]
    assert task.task_definitions[0].steps[0].script == "echo a"
    validate_artifact(task)


def test_nested_retry_repeats_whole_sequential_body(tmp_path: Path) -> None:
    task = factory(
        tmp_path,
        """retry(2) {
      stage('first') { sh('printf x >> attempts') }
      retry(2) { stage('second') { sh('printf x >> inner; test $(wc -c < attempts) -eq 2') } }
    }""",
    )
    execute(task, tmp_path)
    assert (tmp_path / "attempts").read_text() == "xx"
    assert (tmp_path / "inner").read_text() == "xxx"


def test_timeout_kills_shell_and_runs_cleanup(tmp_path: Path) -> None:
    task = factory(
        tmp_path,
        """timeout(time:1,unit:'SECONDS') {
      try { stage('slow') { sh('sleep 3; touch too-late') } }
      finally { writeFile(file:'cleanup',text:'done') }
      stage('after') { sh('touch after') }
    }""",
    )
    result, _ = execute(task, tmp_path, check=False)
    assert result.returncode != 0 and "timed out" in result.stderr
    assert (tmp_path / "cleanup").read_text() == "done"
    assert not (tmp_path / "after").exists()
    assert not (tmp_path / "too-late").exists()


def test_catch_status_and_plain_catch(tmp_path: Path) -> None:
    task = factory(
        tmp_path,
        """catchError(buildResult:'UNSTABLE',stageResult:'UNSTABLE',catchInterruptions:false) { sh('exit 7') }
      assert currentBuild.currentResult == 'UNSTABLE'
      try { sh('exit 8') } catch (Exception failure) { writeFile(file:'caught',text:failure.message) }
      finally { writeFile(file:'cleanup',text:'done') }
      sh('printf continued')""",
    )
    result, outputs = execute(task, tmp_path)
    assert result.stdout.endswith("continued")
    assert "8" in (tmp_path / "caught").read_text()
    assert (tmp_path / "cleanup").exists()
    names = json.loads(task.annotations["tektonize.dev/runtime-results"])
    assert outputs[names["currentBuild.currentResult"]] == "UNSTABLE"
    assert any(r["kind"] == "status_policy" for r in task.requirements)


def test_unique_overload_and_explicit_closure(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        """class Example {
      def command(String text) { sh(text) }
      def command(int code) { sh('echo number') }
      def scoped(Closure body) { body() }
      def run() { scoped({ command('echo text') }) }
    }""",
    )
    assert ns["Example"]().run().steps[0].script == "echo text"


def test_injected_receiver_is_not_guessed(tmp_path: Path) -> None:
    ns, report, _ = convert(
        tmp_path,
        """class Helper { def execute() { sh('echo known') } }
    class Example { Helper helper; def run() { helper.execute() } }""",
    )
    issues = report["file_results"][0]["operation_issues"]
    assert any(
        "receiver" in issue["message"]
        for issue in issues
        if issue["reason_code"] == "analysis_blocker"
    )
    assert "build_example_run_task" not in "\n".join(ns)
    with pytest.raises(NotImplementedError, match="receiver"):
        ns["Example"]().run()


def test_pure_helper_uses_typed_values_without_sanitizing(tmp_path: Path) -> None:
    ns, report, _ = convert(
        tmp_path,
        """class Example {
      def message(Map options) { def value = options.message ?: 'default'; return [value:value, enabled:options.enabled == true] }
    }""",
    )
    assert ns["Example"]().message({"enabled": True}) == {"value": "default", "enabled": True}
    assert not any(
        i["reason_code"] == "sanitizer_recovery"
        for i in report["file_results"][0]["operation_issues"]
    )


def test_profile_binds_all_requirements_and_is_idempotent(tmp_path: Path) -> None:
    from tektonize.tekton.binding_profile import apply_profile
    from tektonize.tekton.validation import validate_artifact

    task = factory(
        tmp_path,
        """container('worker') {
      withCredentials([string(credentialsId:'api',variable:'TOKEN')]) { writeFile(file:'a',text:'hello') }
    }""",
    )
    profile = {
        "version": 1,
        "images": {"worker": "python:3.12"},
        "capabilities": {"python:3.12": ["python3"]},
        "credentials": {"api": {"secret_name": "api-token", "keys": {"variable": "token"}}},
    }
    bound = apply_profile(task, profile)
    validate_artifact(bound, require_bindings=True)
    assert not bound.requirements
    assert bound.steps[0].image == "python:3.12"
    assert apply_profile(bound, profile).to_dict() == bound.to_dict()
    with pytest.raises(ValueError, match="Unknown"):
        apply_profile(task, {"secret_values": {"token": "not-allowed"}})


def test_profile_cli_and_template(tmp_path: Path) -> None:
    from click.testing import CliRunner

    from tektonize.cli import cli

    lib = tmp_path / "library"
    lib.mkdir()
    (lib / "Example.groovy").write_text(
        "class Example { def run() { container('worker') { sh('echo hello') } } }"
    )
    profile = tmp_path / "profile.json"
    profile.write_text(json.dumps({"images": {"worker": "alpine:3.20"}}))
    out = tmp_path / "converted"
    result = CliRunner().invoke(
        cli,
        ["convert", "--input-dir", str(lib), "--output-dir", str(out), "--bindings", str(profile)],
    )
    assert result.exit_code == 0, result.output
    namespace: dict[str, Any] = {}
    exec((out / "05_final/example.py").read_text(), namespace)
    assert namespace["Example"]().run().steps[0].image == "alpine:3.20"
    template = json.loads((out / "binding-requirements.json").read_text())
    assert template["profile"]["images"] == {"worker": ""}


def test_semantic_validator_rejects_bad_graph(tmp_path: Path) -> None:
    from tektonize.tekton.validation import validate_artifact

    graph = factory(tmp_path, "stage('first') { sh('a') }; stage('second') { sh('b') }")
    graph.tasks[0].run_after = [graph.tasks[1].name]
    with pytest.raises(ValueError, match="Cyclic"):
        validate_artifact(graph)


def test_operation_ids_survive_formatting_and_all_blockers_are_reported(tmp_path: Path) -> None:
    _, first, _ = convert(tmp_path, "class Example { def run() { sh('echo hello') } }")
    _, second, _ = convert(tmp_path, "\nclass Example {\n def run() {\n  sh( 'echo hello' )\n }\n}")
    a = next(
        i for i in first["file_results"][0]["operation_issues"] if i["disposition"] == "converted"
    )
    b = next(
        i for i in second["file_results"][0]["operation_issues"] if i["disposition"] == "converted"
    )
    assert a["extras"]["operation_id"] == b["extras"]["operation_id"]
    assert (b["start_line"], b["end_line"]) == (4, 4)
    _, blocked, _ = convert(
        tmp_path,
        "class Example { def run() { unknownOne(); unknownTwo(); sh('echo unreachable') } }",
    )
    reasons = [
        i["message"]
        for i in blocked["file_results"][0]["operation_issues"]
        if i["reason_code"] == "analysis_blocker"
    ]
    assert any("unknownOne" in reason for reason in reasons)
    assert any("unknownTwo" in reason for reason in reasons)
    assert not any(
        i["disposition"] == "converted" for i in blocked["file_results"][0]["operation_issues"]
    )


def test_closure_locals_do_not_escape_or_overwrite_outer(tmp_path: Path) -> None:
    task = factory(
        tmp_path,
        "def text = 'outer'; withEnv(['A=1']) { def text = 'inner'; sh(\"printf ${text}\") }; sh(\"printf ${text}\")",
    )
    result, _ = execute(task, tmp_path)
    assert result.stdout == "innerouter"
    with pytest.raises(NotImplementedError, match="producer"):
        factory(tmp_path, "stage('a') { def text = readFile('a') }; stage('b') { sh(text) }")


def test_returning_branch_keeps_caller_lifecycle(tmp_path: Path) -> None:
    task = factory(
        tmp_path,
        "if (enabled) { return 'stopped' } else { message = 'continued' }; stage('later') { sh(\"printf ${message}\") }",
        "boolean enabled",
        (True,),
    )
    result, outputs = execute(task, tmp_path)
    assert result.stdout == ""
    names = json.loads(task.annotations["tektonize.dev/runtime-results"])
    assert json.loads(Path(outputs[names["return_value"]]).read_text()) == "stopped"


def test_short_circuit_and_runtime_environment_alias(tmp_path: Path) -> None:
    task = factory(
        tmp_path,
        """def environment = script.env
      if (false && missing.key) { sh('touch unexpected') }
      assert true || missing.key
      def message = environment.LABEL
      sh("printf ${message}")""",
    )
    result, _ = execute(task, tmp_path, extra_env={"LABEL": "runtime"})
    assert result.stdout == "runtime"
    assert not (tmp_path / "unexpected").exists()


def test_source_known_immutable_receiver(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        """class Helper { final String text = 'echo known'; def execute() { sh(this.text) } }
    class Example { final Helper helper = new Helper(); def run() { helper.execute() } }""",
    )
    assert ns["Example"]().run().steps[0].script == "echo known"


def test_sanitizer_records_source_owner_and_warning_repairs(tmp_path: Path) -> None:
    from tektonize.emitter.python_emitter import PythonEmitter
    from tektonize.parser.groovy_ast import GroovyParser

    emitter = PythonEmitter()
    parsed = GroovyParser().parse_source("class Example { def run() { unknown() } }")
    emitter._source_file = parsed
    emitter._sanitize_syntax("class Example:\n    def run(self):\n        value = [a:1]\n")
    recovery = emitter.sanitizer_recoveries[0]
    assert recovery["owning_method"] == "Example.run"
    assert recovery["start_line"] == 1
    assert recovery["span_kind"] == "source_method"
    assert recovery["root_cause"] == "collection"
    emitter._sanitize_syntax('class Example:\n    def run(self):\n        return "\\{value}"\n')
    assert any(item["category"] == "syntax_warning" for item in emitter.sanitizer_recoveries)


def test_bounded_control_result_retains_numeric_type(tmp_path: Path) -> None:
    graph = factory(
        tmp_path,
        "stage('produce') { status = sh(script:'exit 7',returnStatus:true) }; stage('consume') { assert status == 7; sh('printf typed') }",
    )
    _, produced = execute(graph.task_definitions[0], tmp_path)
    result_name = json.loads(
        graph.task_definitions[0].annotations["tektonize.dev/runtime-results"]
    )["status"]
    assert produced[result_name] == "7"
    consumer = graph.task_definitions[1]
    consumer.steps[0].env = {
        key: value.replace("$(params.input-status)", produced[result_name])
        for key, value in consumer.steps[0].env.items()
    }
    result, _ = execute(consumer, tmp_path)
    assert result.stdout == "typed"


def test_typed_collection_equality() -> None:
    assert evaluate("[false] == [0]") is False
    assert evaluate("[x:false] == [x:0]") is False
    assert evaluate("[1:'one'][1]") == "one"


def test_complex_parallel_condition_has_boolean_producer(tmp_path: Path) -> None:
    from tektonize.tekton.validation import validate_artifact

    graph = factory(
        tmp_path,
        "if (enabled && config.ready) { parallel(left:{ sh('left') }, right:{ sh('right') }) }",
        "boolean enabled, Map config",
        (True, {"ready": True}),
    )
    assert len(graph.tasks) == 3
    predicate, left, right = graph.tasks
    assert left.run_after == right.run_after == [predicate.name]
    assert left.when[0].input_value.startswith("$(tasks." + predicate.name + ".results.")
    _, produced = execute(graph.task_definitions[0], tmp_path)
    assert list(produced.values()) == ["true"]
    validate_artifact(graph)


def test_constructor_constant_assignments_are_interpreted(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        """class Helper { final String text; Helper(String text) { this.text = text }; def execute() { sh(this.text) } }
    class Example { final Helper helper = new Helper('echo constructed'); def run() { helper.execute() } }""",
    )
    assert ns["Example"]().run().steps[0].script == "echo constructed"


def test_yaml_overwrite_is_explicit_and_options_are_checked(tmp_path: Path) -> None:
    (tmp_path / "existing.yaml").write_text("original: true\n")
    task = factory(tmp_path, "writeYaml(file:'existing.yaml',data:[replacement:true])")
    result, _ = execute(task, tmp_path, check=False)
    assert result.returncode != 0 and "FileExistsError" in result.stderr
    assert (tmp_path / "existing.yaml").read_text() == "original: true\n"
    task = factory(
        tmp_path, "writeYaml(file:'existing.yaml',data:[replacement:true],overwrite:true)"
    )
    execute(task, tmp_path)
    assert "replacement: true" in (tmp_path / "existing.yaml").read_text()
    with pytest.raises(NotImplementedError, match="option"):
        factory(tmp_path, "writeJSON(file:'a',json:[:],text:'ignored')")


def test_abstract_declaration_blockers_have_source_spans(tmp_path: Path) -> None:
    _, report, _ = convert(
        tmp_path,
        'interface Contract {\n String command(String text);\n}\nclass Example { def run() { sh("hello") } }',
    )
    blocker = next(
        i
        for i in report["file_results"][0]["operation_issues"]
        if i["reason_code"] == "analysis_blocker" and "unimplemented" in i["message"]
    )
    assert blocker["start_line"] == blocker["end_line"] == 2


def test_sanitizer_recovers_unique_owner_after_indentation_loss() -> None:
    from tektonize.emitter.python_emitter import PythonEmitter
    from tektonize.parser.groovy_ast import GroovyParser

    emitter = PythonEmitter()
    emitter._source_file = GroovyParser().parse_source(
        "class Example {\n def composeReport() { unknown() }\n}"
    )
    emitter._sanitize_syntax("def composeReport(self):\n    data = [a:1]\n")
    recovery = emitter.sanitizer_recoveries[0]
    assert recovery["owning_method"] == "Example.composeReport"
    assert recovery["start_line"] == 2


def test_nested_static_graph_expansion_stops_at_budget(tmp_path: Path) -> None:
    with pytest.raises(NotImplementedError, match="expanded operation limit"):
        factory(
            tmp_path,
            "for (a in 1..1000) { for (b in 1..1000) { stage('work') { sh('echo item') } } }",
        )


def test_pure_loop_helper_returns_a_value(tmp_path: Path) -> None:
    ns, _, _ = convert(
        tmp_path,
        "class Example { def count() { def count = 0; for (item in [1,2]) { count = count + 1 }; return count } }",
    )
    assert ns["Example"]().count() == 2


def test_arithmetic_uses_supported_groovy_integer_semantics() -> None:
    from tektonize.parser.operation_syntax import UnsupportedSyntax

    assert evaluate("-5 % 3") == -2
    assert evaluate("5 % -3") == 2
    with pytest.raises(UnsupportedSyntax, match="decimal"):
        evaluate("0.1 + 0.2")
    with pytest.raises(UnsupportedSyntax, match="division"):
        evaluate("1 / 3")


def test_expanded_closure_keeps_caller_source_ownership(tmp_path: Path) -> None:
    _, report, _ = convert(
        tmp_path,
        "class Example {\n def scoped(Closure body) { body() }\n def run() { scoped {\n sh('echo closure')\n } }\n}",
    )
    shell = next(
        i
        for i in report["file_results"][0]["operation_issues"]
        if i["disposition"] == "converted" and i["operation_kind"] == "shell"
    )
    assert shell["owning_method"] == "Example.run"
    assert shell["start_line"] == shell["end_line"] == 4
    assert shell["extras"]["span_kind"] == "source_operation"


def test_multi_image_early_return_is_retained(tmp_path: Path) -> None:
    from dataclasses import replace

    task = factory(
        tmp_path,
        "podTemplate(containers:[containerTemplate(name:'one',image:'python:3.12'),containerTemplate(name:'two',image:'python:3.13')]) { container('one') { if (enabled) { return 'early' }; writeFile(file:'first',text:'not reached') }; container('two') { sh('touch too-late') } }",
        "boolean enabled",
        (True,),
    )
    outputs = {}
    for index, step in enumerate(task.steps):
        _, outputs = execute(
            replace(
                task, steps=[step], results=task.results if index == len(task.steps) - 1 else []
            ),
            tmp_path,
        )
    assert not (tmp_path / "first").exists()
    assert not (tmp_path / "too-late").exists()
    result_name = json.loads(task.annotations["tektonize.dev/runtime-results"])["return_value"]
    assert json.loads(Path(outputs[result_name]).read_text()) == "early"


def test_multi_image_build_status_boundary_stays_explicit(tmp_path: Path) -> None:
    with pytest.raises(NotImplementedError, match="build-status"):
        factory(
            tmp_path,
            "podTemplate(containers:[containerTemplate(name:'one',image:'python:3.12'),containerTemplate(name:'two',image:'python:3.13')]) { container('one') { catchError(catchInterruptions:false) { sh('exit 1') } }; container('two') { writeFile(file:'later',text:'must follow catch') } }",
        )
