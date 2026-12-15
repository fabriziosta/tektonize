"""Operation IR, shell factories, scopes, wrappers, runtime, pipeline graphs."""

from __future__ import annotations

from pathlib import Path

from tektonize.converter import Converter
from tektonize.parser.groovy_ast import GroovyParser
from tektonize.tekton.param_schema import SecretRef
from tektonize.tekton.task_definition import TaskDefinition, TaskStep
from tektonize.transformer.library_index import build_library_index
from tektonize.transformer.operations import (
    DirScopeOp,
    EnvScopeOp,
    SleepOp,
    emit_task_factory_lines,
    factory_method_name,
    lower_body,
    method_is_shell_factory_candidate,
    ops_to_task_definition,
    parse_shell_op,
)
from tektonize.transformer.pipeline_graphs import (
    StageOp,
    build_parallel_fragment,
    build_sequential_fragment,
    jenkins_retry_to_tekton,
    normalize_timeout_duration,
    supported_when_from_param,
)
from tektonize.transformer.runtime_values import (
    parse_file_io,
    parse_runtime_shell,
    runtime_result_declarations,
)

SAMPLE_LIB = Path(__file__).parent / "fixtures" / "sample_lib"


def test_parse_literal_and_param_shell() -> None:
    lit = parse_shell_op('sh("echo hi")')
    assert lit is not None and lit.script.is_literal and lit.script.text == "echo hi"
    param = parse_shell_op("script.sh(shellScript)")
    assert param is not None and not param.script.is_literal


def test_lower_with_env_dir_sleep() -> None:
    body = """\
{
        withEnv(['FOO=bar']) {
            dir('sub') {
                sh('echo nested')
            }
        }
        sleep 5
    }
"""
    ops = lower_body(body)
    assert ops is not None
    assert isinstance(ops[0], EnvScopeOp)
    assert ops[0].env["FOO"].text == "bar"
    assert isinstance(ops[0].body[0], DirScopeOp)
    assert isinstance(ops[1], SleepOp)


def test_ops_to_task_definition_nested_scopes() -> None:
    ops = lower_body("{ withEnv(['A=1']) { dir('work') { sh('make') } } }")
    assert ops is not None
    task = ops_to_task_definition(ops, task_name="nested", source_method="m")
    assert len(task.steps) == 1
    step = task.steps[0]
    assert step.script == "make"
    assert step.env["A"] == "1"
    assert "work" in step.working_dir
    d = task.to_dict()
    assert d["kind"] == "Task"
    assert d["spec"]["steps"][0]["script"] == "make"


def test_sample_shell_methods_emit_factories(tmp_path: Path) -> None:
    out = tmp_path / "out"
    Converter(input_dir=SAMPLE_LIB, output_dir=out).run()
    py = out / "05_final" / "src" / "mylib" / "steps" / "base_steps.py"
    text = py.read_text(encoding="utf-8")
    assert "TaskDefinition" in text
    assert "build_base_steps_sh_with_user_env_task" in text
    assert "def sh_with_user_env" in text

    # Object-level: load factory and inspect to_dict script/image/workspaces.
    # Rewrite imports so the generated module can load outside the package tree.
    # Prefer evaluating the factory source fragment directly.

    src = (SAMPLE_LIB / "src/mylib/steps/BaseSteps.groovy").read_text(encoding="utf-8")
    parsed = GroovyParser().parse_source(src, "BaseSteps.groovy")
    method = next(m for m in parsed.classes[0].methods if m.name == "shWithUserEnv")
    ops = method_is_shell_factory_candidate(method)
    assert ops is not None
    lines = emit_task_factory_lines(
        ops, method_name="shWithUserEnv", class_name="BaseSteps", param_names=["shellScript"]
    )
    ns: dict = {"TaskDefinition": TaskDefinition, "TaskStep": TaskStep}
    exec("\n".join(lines), ns)
    task = ns[factory_method_name("shWithUserEnv", "BaseSteps")]("echo from-param")
    assert isinstance(task, TaskDefinition)
    data = task.to_dict()
    assert data["spec"]["steps"][0]["script"] == "echo from-param"
    assert data["spec"]["steps"][0]["image"]
    assert data["spec"]["workspaces"][0]["name"] == "shared-workspace"


def test_collect_xunit_multiline_shell_factory() -> None:
    src = (SAMPLE_LIB / "src/mylib/steps/BaseSteps.groovy").read_text(encoding="utf-8")
    parsed = GroovyParser().parse_source(src, "BaseSteps.groovy")
    method = next(m for m in parsed.classes[0].methods if m.name == "collectXUnitXmlFile")
    ops = method_is_shell_factory_candidate(method)
    assert ops is not None
    task = ops_to_task_definition(
        ops, task_name="xunit", source_class="BaseSteps", source_method="collectXUnitXmlFile"
    )
    assert "xunit_reports" in task.steps[0].script
    assert "${WORKSPACE}" in task.steps[0].script or "WORKSPACE" in task.steps[0].script


def test_secret_ref_omits_empty_name() -> None:
    unresolved = SecretRef(credential_id="cred-1", binding_kind="usernamePassword", keys=["USER"])
    d = unresolved.to_dict()
    assert d.get("unresolved") is True
    assert "secretName" not in d
    resolved = SecretRef(secret_name="k8s-secret", keys=["USER"])
    assert resolved.to_dict()["secretName"] == "k8s-secret"


def test_task_definition_emits_volumes_and_env_from() -> None:
    task = TaskDefinition(
        name="t",
        steps=[
            TaskStep(name="s", script="true", env_from_secrets=["my-secret"]),
        ],
        volumes=[{"name": "v", "secret": {"secretName": "my-secret"}}],
    )
    d = task.to_dict()
    assert d["spec"]["volumes"][0]["name"] == "v"
    assert d["spec"]["steps"][0]["envFrom"][0]["secretRef"]["name"] == "my-secret"


def test_library_index_summarizes_shell_forwarder(tmp_path: Path) -> None:
    lib = tmp_path / "lib"
    (lib / "src" / "mylib").mkdir(parents=True)
    (lib / "src" / "mylib" / "Wrap.groovy").write_text(
        "package mylib\nclass Wrap {\n  def runSh(String s) { script.sh(s) }\n}\n",
        encoding="utf-8",
    )
    (lib / "src" / "mylib" / "WrapEnv.groovy").write_text(
        "package mylib\nclass WrapEnv {\n"
        "  def withFoo(Closure body) { withEnv(['FOO=1']) { body() } }\n}\n",
        encoding="utf-8",
    )
    sources = []
    for p in sorted(lib.rglob("*.groovy")):
        sources.append(GroovyParser().parse_source(p.read_text(encoding="utf-8"), str(p)))
    index = build_library_index(sources)
    sh = index.lookup("Wrap", "runSh")
    assert sh is not None and sh.forwards_to_sh
    other = index.resolve_wrapper_call("Wrap", "runSh")
    assert isinstance(other, list) and other


def test_runtime_shell_and_file_io() -> None:
    parsed = parse_runtime_shell("def out = sh(script: 'echo hi', returnStdout: true)")
    assert parsed is not None
    op, val = parsed
    assert op.return_stdout and val.kind == "stdout"
    results = runtime_result_declarations([val])
    assert results[0]["name"] == "out"

    rf = parse_file_io("def t = readFile('a.txt')")
    assert rf is not None and rf.path.text == "a.txt"
    wf = parse_file_io("writeFile(file: 'b.txt', text: 'x')")
    assert wf is not None and wf.path.text == "b.txt"
    # Factory must not execute workspace IO — parsing only.
    assert parse_file_io("fileExists('missing')") is not None


def test_pipeline_graphs_retry_timeout_when() -> None:
    assert jenkins_retry_to_tekton(3) == 2
    assert jenkins_retry_to_tekton(1) == 0
    assert normalize_timeout_duration("2", "DAYS") == "48h"
    assert normalize_timeout_duration("10", "MINUTES") == "10m"

    frag = build_sequential_fragment(
        [StageOp(name="Build", body_task="build"), StageOp(name="Test", body_task="test")],
        name="seq",
    )
    d = frag.to_dict()
    assert d["tasks"][1]["runAfter"] == ["build"]

    par = build_parallel_fragment([("A", "task-a"), ("B", "task-b")])
    names = [t.name for t in par.tasks]
    assert "join" in names
    join = next(t for t in par.tasks if t.name == "join")
    assert set(join.run_after) == {"a", "b"}

    when = supported_when_from_param("DEPLOY", "true")
    assert when.to_dict()["input"] == "$(params.DEPLOY)"
    assert "expression" not in when.to_dict()


def test_03_transformed_includes_lowered_operations(tmp_path: Path) -> None:
    out = tmp_path / "out"
    Converter(input_dir=SAMPLE_LIB, output_dir=out).run()
    transformed = list((out / "03_transformed").rglob("*.json"))
    assert transformed
    import json

    found = False
    for path in transformed:
        data = json.loads(path.read_text(encoding="utf-8"))
        lowered = data.get("data", {}).get("lowered_operations") or []
        if lowered:
            found = True
            assert lowered[0]["ops"]
    assert found
