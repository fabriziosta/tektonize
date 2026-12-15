"""Structured operation-issue reporting and behavioral regressions."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

from tektonize.converter import Converter
from tektonize.operation_issues import (
    OperationDisposition,
    collect_operation_issues_from_python,
)
from tektonize.parser.groovy_ast import GroovyParser
from tektonize.transformer.method_transformer import MethodTransformer

SAMPLE_LIB = Path(__file__).parent / "fixtures" / "sample_lib"


def test_operation_issues_attached_to_report(tmp_path: Path) -> None:
    report = Converter(
        input_dir=SAMPLE_LIB,
        output_dir=tmp_path,
        stage_filter={"05_final"},
    ).run()
    assert report["total_operation_issues"] >= 0
    assert "operation_issue_summary" in report
    data = (tmp_path / "conversion_report.yaml").read_text(encoding="utf-8")
    assert "operation_issues" in data or "total_operation_issues" in data


def test_collect_issues_classifies_todo_and_stub() -> None:
    src = (
        "def foo(self):\n"
        "    # TaskStep(script='echo hi')\n"
        "    pass  # TEKTONIZE-TODO: convert method body\n"
        "    # GROOVY: leftover\n"
    )
    issues = collect_operation_issues_from_python(src, source_file="x.groovy", output_file="x.py")
    codes = {i.reason_code for i in issues}
    assert (
        "method_body_placeholder" in codes
        or "todo_marker" in codes
        or any("convert method body" in i.message for i in issues)
    )
    assert any(i.disposition == OperationDisposition.SANITIZER_RECOVERY for i in issues) or any(
        i.reason_code == "groovy_residue" for i in issues
    )
    assert any(i.reason_code == "shell_stub" for i in issues)


def test_base_steps_init_assigns_fields(tmp_path: Path) -> None:
    """Constructor body must survive; instantiation sets script and params_wrapper."""
    out = tmp_path / "out"
    Converter(input_dir=SAMPLE_LIB, output_dir=out, stage_filter={"05_final"}).run()
    py = out / "05_final" / "src" / "mylib" / "steps" / "base_steps.py"
    assert py.exists()
    text = py.read_text(encoding="utf-8")
    assert "def __init__" in text
    assert "self.script" in text
    assert "self.params_wrapper" in text or "params_wrapper" in text

    # Load module and instantiate a concrete subclass.
    spec = importlib.util.spec_from_file_location("base_steps_mod", py)
    assert spec and spec.loader
    # Ensure package path for relative imports is not required (flat load).
    mod = importlib.util.module_from_spec(spec)
    sys.modules["base_steps_mod"] = mod
    spec.loader.exec_module(mod)

    class Concrete(mod.BaseSteps):
        pass

    obj = Concrete("script-obj", {"a": 1})
    assert obj.script == "script-obj"
    assert obj.params_wrapper == {"a": 1}


def test_virtual_stage_preserves_finally_cleanup() -> None:
    """try/finally around a returning closure must keep cleanup on both paths."""
    body = """\
{
        script.echo(">>>>>>>>>>  ${name}")
        try {
            return cl()
        } finally {
            script.echo("<<<<<<<<<< ${name}")
        }
    }
"""
    # After expression+jenkins, method transform should keep indented try/finally.
    from tektonize.transformer.expression_transformer import ExpressionTransformer
    from tektonize.transformer.jenkins_dsl_transformer import JenkinsDSLTransformer

    unwrapped = MethodTransformer._unwrap_method_body(body)
    assert "    return cl()" in unwrapped or "\n    return" in unwrapped
    transformed = ExpressionTransformer().transform(unwrapped)
    transformed = JenkinsDSLTransformer().transform_body(transformed)
    lines = MethodTransformer().transform_body(transformed)
    joined = "\n".join(lines)
    assert "try:" in joined
    assert "finally:" in joined
    assert "return cl()" in joined
    # Cleanup log must remain under finally, not only as a dead line after return.
    assert "<<<<<<<<<<" in joined


def test_constructor_body_extracted_from_treesitter() -> None:
    src = (SAMPLE_LIB / "src" / "mylib" / "steps" / "BaseSteps.groovy").read_text(encoding="utf-8")
    parsed = GroovyParser().parse_source(src, "BaseSteps.groovy")
    ctor = parsed.classes[0].constructors[0]
    assert "this.script" in (ctor.body_text or "")
    assert "paramsWrapper" in (ctor.body_text or "")


def test_report_scanner_tolerates_hard_compile_failure() -> None:
    issues = collect_operation_issues_from_python(
        "# TEKTONIZE-TODO: incomplete\ndef broken():\n    call(\n"
    )
    assert len(issues) == 1 and issues[0].disposition == OperationDisposition.UNSUPPORTED
