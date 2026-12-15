"""Structured unresolved-operation reporting for conversion outputs.

Existing ``TEKTONIZE-TODO`` / ``# GROOVY:`` marker counts remain for compatibility.
These issues attach a stable reason code, disposition, and owning method so
remaining work is visible without treating comment text as the coverage metric.
"""

from __future__ import annotations

import io
import re
import tokenize
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class OperationDisposition(str, Enum):
    """How a source operation was handled in the generated artifact."""

    CONVERTED = "converted"
    BINDING_REQUIRED = "binding_required"
    UNSUPPORTED = "unsupported"
    SANITIZER_RECOVERY = "sanitizer_recovery"


class OperationKind(str, Enum):
    """High-level kind of Jenkins/Groovy operation or residue."""

    SHELL = "shell"
    WRAPPER = "wrapper"
    CREDENTIAL = "credential"
    STAGE = "stage"
    CONTROL = "control"
    IO = "io"
    EXPRESSION = "expression"
    METHOD_BODY = "method_body"
    CONTINUATION = "continuation"
    STUB = "stub"
    OTHER = "other"


@dataclass
class OperationIssue:
    """One structured conversion issue attached to a file/method/artifact."""

    reason_code: str
    disposition: OperationDisposition | str
    operation_kind: OperationKind | str = OperationKind.OTHER
    source_file: str = ""
    output_file: str = ""
    owning_method: str = ""
    start_line: int = 0
    end_line: int = 0
    message: str = ""
    unresolved_dependency: str = ""
    generated_artifact: str = ""
    parent_reason_code: str = ""
    extras: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        disp = self.disposition
        kind = self.operation_kind
        data["disposition"] = disp.value if isinstance(disp, OperationDisposition) else str(disp)
        data["operation_kind"] = kind.value if isinstance(kind, OperationKind) else str(kind)
        if not data.get("extras"):
            data.pop("extras", None)
        return data


_TODO_RE = re.compile(r"^(\s*)#\s*TEKTONIZE-TODO:\s*(.+)$")
_INLINE_TODO_RE = re.compile(r"TEKTONIZE-TODO:\s*(.+)$")
_GROOVY_RE = re.compile(r"^(\s*)#\s*GROOVY:\s*(.*)$")
_STUB_PREFIXES = (
    "# TaskStep(",
    "# SecretRef(",
    "# TaskStep.env",
    "# TaskDefinition.results",
    "# WorkspaceRef",
    "# TaskRef(",
    "# timeout=",
    "# retries=",
    "# on_error=",
    "# PipelineFragment",
)
_CONTINUATION_HINTS = (
    "block continuation",
    "description continuation",
    "with* map-arg",
    "closure continuation",
)
_METHOD_DEF_RE = re.compile(r"^(\s*)def\s+(\w+)\s*\(")


def _classify_todo_message(message: str) -> tuple[str, OperationKind, OperationDisposition]:
    lower = message.lower()
    if lower.startswith("operation_blocked:"):
        return "operation_blocked", OperationKind.METHOD_BODY, OperationDisposition.UNSUPPORTED
    if "convert method body" in lower:
        return (
            "method_body_placeholder",
            OperationKind.METHOD_BODY,
            OperationDisposition.UNSUPPORTED,
        )
    if any(h in lower for h in _CONTINUATION_HINTS):
        return "block_continuation", OperationKind.CONTINUATION, OperationDisposition.UNSUPPORTED
    if "input step" in lower or "script.build" in lower or "lock ->" in lower:
        return "external_step", OperationKind.OTHER, OperationDisposition.BINDING_REQUIRED
    if "wrapper" in lower or message.strip().startswith("with") or "sh" in lower[:4]:
        return "library_wrapper", OperationKind.WRAPPER, OperationDisposition.UNSUPPORTED
    if "ternary" in lower:
        return "unsupported_ternary", OperationKind.EXPRESSION, OperationDisposition.UNSUPPORTED
    if "job dsl" in lower or "declarative" in lower:
        return "declarative_or_job_dsl", OperationKind.OTHER, OperationDisposition.UNSUPPORTED
    if "secret" in lower or "credential" in lower or "vault" in lower:
        return "credential_binding", OperationKind.CREDENTIAL, OperationDisposition.BINDING_REQUIRED
    return "todo_marker", OperationKind.OTHER, OperationDisposition.UNSUPPORTED


def _classify_stub_line(stripped: str) -> tuple[str, OperationKind, OperationDisposition]:
    if stripped.startswith("# TaskStep(script="):
        return "shell_stub", OperationKind.SHELL, OperationDisposition.UNSUPPORTED
    if stripped.startswith("# SecretRef(") or "env_from_secrets" in stripped:
        return "secret_stub", OperationKind.CREDENTIAL, OperationDisposition.BINDING_REQUIRED
    if stripped.startswith("# TaskRef("):
        return "task_ref_stub", OperationKind.OTHER, OperationDisposition.BINDING_REQUIRED
    if "PipelineFragment" in stripped:
        return "pipeline_stub", OperationKind.STAGE, OperationDisposition.UNSUPPORTED
    if stripped.startswith("# timeout=") or stripped.startswith("# retries="):
        return "error_policy_stub", OperationKind.CONTROL, OperationDisposition.UNSUPPORTED
    return "structured_stub", OperationKind.STUB, OperationDisposition.UNSUPPORTED


def collect_operation_issues_from_python(
    source: str,
    *,
    source_file: str = "",
    output_file: str = "",
) -> list[OperationIssue]:
    """Scan generated Python for TODOs, GROOVY comments, stubs, and sanitizer recovery."""
    issues: list[OperationIssue] = []
    owning = ""
    open_parent: OperationIssue | None = None

    comments: dict[int, str] = {}
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.COMMENT:
                comments[token.start[0]] = token.string
    except (tokenize.TokenError, IndentationError):
        # A hard compile failure must still produce the conversion report.
        pass
    for lineno, original in enumerate(source.splitlines(), start=1):
        line = comments.get(lineno, "")
        stripped = line.strip()
        mdef = _METHOD_DEF_RE.match(original)
        if mdef:
            owning = mdef.group(2)
            open_parent = None

        todo = _TODO_RE.match(line)
        inline = None if todo else _INLINE_TODO_RE.search(line)
        if todo or inline:
            message = (todo.group(2) if todo else inline.group(1)).strip()  # type: ignore[union-attr]
            reason, kind, disp = _classify_todo_message(message)
            issue = OperationIssue(
                reason_code=reason,
                disposition=disp,
                operation_kind=kind,
                source_file=source_file,
                output_file=output_file,
                owning_method=owning,
                extras={"output_line": lineno},
                message=message,
                generated_artifact=output_file,
            )
            if reason == "block_continuation" and open_parent is not None:
                issue.parent_reason_code = open_parent.reason_code
                issue.unresolved_dependency = open_parent.message
            else:
                open_parent = issue
            issues.append(issue)
            continue

        groovy = _GROOVY_RE.match(line)
        if groovy:
            # Sanitizer recovery often leaves ``# GROOVY:`` on lines it had to drop.
            issues.append(
                OperationIssue(
                    reason_code="groovy_residue",
                    disposition=OperationDisposition.UNSUPPORTED,
                    operation_kind=OperationKind.EXPRESSION,
                    source_file=source_file,
                    output_file=output_file,
                    owning_method=owning,
                    extras={"output_line": lineno},
                    message=groovy.group(2).strip() or stripped,
                    generated_artifact=output_file,
                    parent_reason_code=open_parent.reason_code if open_parent else "",
                )
            )
            continue

        if stripped.startswith(_STUB_PREFIXES) or any(
            stripped.startswith(p) for p in _STUB_PREFIXES
        ):
            reason, kind, disp = _classify_stub_line(stripped)
            issues.append(
                OperationIssue(
                    reason_code=reason,
                    disposition=disp,
                    operation_kind=kind,
                    source_file=source_file,
                    output_file=output_file,
                    owning_method=owning,
                    extras={"output_line": lineno},
                    message=stripped.lstrip("# ").strip(),
                    generated_artifact=output_file,
                )
            )
            continue

        if (
            "pass  # TEKTONIZE-TODO" in line
            or stripped == "pass  # TEKTONIZE-TODO: convert method body"
        ):
            # Already counted via TODO regex when formatted as comment-only;
            # keep explicit sanitizer/empty-body recovery when combined with pass.
            pass

    return issues


def summarize_operation_issues(issues: list[OperationIssue]) -> dict[str, Any]:
    """Aggregate counts useful for milestone comparisons."""
    by_disposition: dict[str, int] = {}
    by_reason: dict[str, int] = {}
    by_kind: dict[str, int] = {}
    for issue in issues:
        disp = (
            issue.disposition.value
            if isinstance(issue.disposition, OperationDisposition)
            else str(issue.disposition)
        )
        kind = (
            issue.operation_kind.value
            if isinstance(issue.operation_kind, OperationKind)
            else str(issue.operation_kind)
        )
        by_disposition[disp] = by_disposition.get(disp, 0) + 1
        by_reason[issue.reason_code] = by_reason.get(issue.reason_code, 0) + 1
        by_kind[kind] = by_kind.get(kind, 0) + 1
    return {
        "total": len(issues),
        "by_disposition": by_disposition,
        "by_reason_code": by_reason,
        "by_operation_kind": by_kind,
    }


__all__ = [
    "OperationDisposition",
    "OperationIssue",
    "OperationKind",
    "collect_operation_issues_from_python",
    "summarize_operation_issues",
]


def source_operation_issues(
    parsed: Any, index: Any, output_file: str, source_file: str
) -> list[OperationIssue]:
    """Report actual lowering decisions using original Groovy method spans."""
    from tektonize.transformer.operations import CredentialScopeOp, ScopeOp, walk_ops

    issues = []
    methods = [(cls.name, m) for cls in parsed.classes for m in cls.methods]
    methods.extend(("", m) for m in parsed.top_level_methods)
    for owner, method in methods:
        model = index.declarative.get(id(method))
        if model is not None:
            diagnostics = [*model.diagnostics, *model.execution.get("blockers", [])]
            for diagnostic in diagnostics:
                if (
                    model.execution.get("status") == "supported"
                    and diagnostic["reason_code"] == "declarative_semantics"
                ):
                    continue
                location = diagnostic.get("location", {})
                issues.append(
                    OperationIssue(
                        reason_code=diagnostic["reason_code"],
                        disposition="unsupported",
                        operation_kind=(
                            "stage"
                            if diagnostic["reason_code"] == "stage_body_blocked"
                            else "control"
                        ),
                        source_file=source_file,
                        output_file=output_file,
                        owning_method=model.name,
                        message=diagnostic["message"],
                        start_line=location.get("start_line", 0),
                        end_line=location.get("end_line", 0),
                        extras=diagnostic,
                    )
                )
            if model.execution.get("status") == "supported":
                issues.append(
                    OperationIssue(
                        reason_code="declarative_lifecycle_converted",
                        disposition="converted",
                        operation_kind="control",
                        source_file=source_file,
                        output_file=output_file,
                        owning_method=model.name,
                        extras={
                            "scope": "sequential-shared-state",
                            "requirements": model.execution.get("requirements", []),
                        },
                    )
                )
            for stage in model.stages:
                if stage["status"] == "supported":
                    issues.append(
                        OperationIssue(
                            reason_code="stage_body_converted",
                            disposition="converted",
                            operation_kind="stage",
                            source_file=source_file,
                            output_file=output_file,
                            owning_method=model.name,
                            start_line=stage["location"]["start_line"],
                            end_line=stage["location"]["end_line"],
                            extras={
                                "node_id": stage["id"],
                                "scope": "isolated_steps_body",
                                "requirements": stage["requirements"],
                            },
                        )
                    )
            continue
        ops = index.analyses.get(id(method))
        if not ops:
            for blocker in index.blockers.get(id(method), []):
                issues.append(
                    OperationIssue(
                        reason_code="analysis_blocker",
                        disposition="unsupported",
                        operation_kind="method_body",
                        source_file=source_file,
                        output_file=output_file,
                        owning_method=blocker.get("owning_method", owner + "." + method.name),
                        start_line=blocker.get("start_line", method.original_location.start_line),
                        end_line=blocker.get("end_line", method.original_location.end_line),
                        message=blocker["message"],
                        unresolved_dependency=" -> ".join(blocker.get("dependency_chain", [])),
                        extras=blocker,
                    )
                )
            continue
        location = method.original_location
        for op in walk_ops(ops):
            kind = (
                "shell"
                if type(op).__name__ == "ShellOp"
                else "io" if type(op).__name__ == "FileOp" else "wrapper"
            )
            if isinstance(op, ScopeOp):
                kind = "stage" if op.kind in {"stage", "parallel"} else "control"
            provenance = getattr(op, "provenance", {})
            extras: dict[str, Any] = {
                "span_kind": "source_method",
                **provenance,
                "emitted_owner": (owner + "." if owner else "") + method.name,
            }
            disposition = "converted"
            reason = "operation_converted"
            if isinstance(op, CredentialScopeOp):
                kind, disposition, reason = "credential", "binding_required", "credential_binding"
                extras["bindings"] = op.bindings
                if all(
                    binding["credential_id"] in index.binding_profile.get("credentials", {})
                    for binding in op.bindings
                ):
                    disposition, reason = "converted", "operation_converted"
            issues.append(
                OperationIssue(
                    reason_code=reason,
                    disposition=disposition,
                    operation_kind=kind,
                    source_file=provenance.get("source_file", source_file),
                    output_file=output_file,
                    owning_method=provenance.get(
                        "owning_method", (owner + "." if owner else "") + method.name
                    ),
                    start_line=provenance.get("start_line", location.start_line),
                    end_line=provenance.get("end_line", location.end_line),
                    generated_artifact=output_file,
                    extras=extras,
                )
            )
        for requirement in index.requirements.get(id(method), []):
            if requirement["kind"] == "credential":
                continue  # Already attributed to each credential scope above.
            issues.append(
                OperationIssue(
                    reason_code=requirement["kind"] + "_binding",
                    disposition="binding_required",
                    operation_kind="other",
                    source_file=source_file,
                    output_file=output_file,
                    owning_method=(owner + "." if owner else "") + method.name,
                    start_line=location.start_line,
                    end_line=location.end_line,
                    generated_artifact=output_file,
                    extras={"span_kind": "source_method", "requirement": requirement},
                )
            )
    return issues
