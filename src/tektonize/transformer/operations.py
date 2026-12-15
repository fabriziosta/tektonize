"""Typed, conservative lowering of supported scripted Jenkins operations."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

from tektonize.parser.ast_nodes import MethodDecl, SourceLocation
from tektonize.parser.operation_syntax import (
    Call,
    UnsupportedSyntax,
    literal_string,
    parse_call,
    split_top,
    statements,
    tokens,
)
from tektonize.transformer.name_converter import convert_identifier


@dataclass
class ScriptValue:
    text: str
    is_literal: bool = True
    interpolate: bool = False
    literal_kind: str = "string"
    expr: dict[str, Any] | None = None


@dataclass
class ShellOp:
    script: ScriptValue
    location: SourceLocation = field(default_factory=SourceLocation)
    return_stdout: bool = False
    return_status: bool = False
    assign_to: str = ""
    trim: bool = False


@dataclass
class EnvScopeOp:
    env: dict[str, Any] = field(default_factory=dict)
    body: list[Any] = field(default_factory=list)
    location: SourceLocation = field(default_factory=SourceLocation)


@dataclass
class DirScopeOp:
    path: str = ""
    body: list[Any] = field(default_factory=list)
    location: SourceLocation = field(default_factory=SourceLocation)


@dataclass
class SleepOp:
    seconds: str = "0"
    location: SourceLocation = field(default_factory=SourceLocation)


@dataclass
class CredentialScopeOp:
    credential_id: str = ""
    binding_kind: str = ""
    env_vars: list[str] = field(default_factory=list)
    body: list[Any] = field(default_factory=list)
    location: SourceLocation = field(default_factory=SourceLocation)
    unresolved: bool = True
    bindings: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class ScopeOp:
    kind: str
    body: list[Any] = field(default_factory=list)
    values: dict[str, Any] = field(default_factory=dict)
    branches: list[tuple[str, list[Any]]] = field(default_factory=list)
    assign_to: str = ""
    location: SourceLocation = field(default_factory=SourceLocation)


@dataclass
class UnresolvedOp:
    reason_code: str
    message: str
    location: SourceLocation = field(default_factory=SourceLocation)
    kind: str = "other"


Resolver = Callable[[Call], list[Any] | None]
_REF = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*")
_INTERPOLATION = re.compile(r"(?<!\x00)\$(?:\{([^}]+)\}|([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*))")


def value(text: str) -> ScriptValue:
    from tektonize.transformer.value_expressions import parse_expression

    text = text.strip()
    expr = parse_expression(text, allow_calls=True)
    if expr["kind"] == "literal" and isinstance(expr["value"], str):
        return ScriptValue(expr["value"], expr=expr)
    if text.startswith(("'", '"')) and expr["kind"] == "interpolation":
        body, _ = literal_string(text)
        return ScriptValue(body, True, True, expr=expr)
    if expr["kind"] == "literal":
        return ScriptValue(text, literal_kind="json", expr=expr)
    return ScriptValue(text, False, expr=expr)


def constant(text: str) -> str:
    v = value(text)
    if not v.is_literal or (v.interpolate and _INTERPOLATION.search(v.text)):
        raise UnsupportedSyntax("expected a constant value")
    return v.text.replace("\x00$", "$")


def assignment(text: str) -> tuple[str, str]:
    match = re.match(
        r"^(?:(?:def|String|int|Integer|boolean|Boolean|Map|List)(?:<[^>]+>)?\s+)?(\w+)\s*=(?!=)\s*(.*)$",
        text.strip(),
        re.DOTALL,
    )
    return (match.group(1), match.group(2)) if match else ("", text.strip())


def closure_parameters(text: str) -> tuple[list[str], str]:
    """Recognize a closure header at depth zero, preserving the original body."""
    from tektonize.parser.operation_syntax import closing

    ts = tokens(text)
    i = 0
    while i < len(ts):
        if ts[i].text == "->":
            params = []
            for declaration in split_top(text[: ts[i].start]):
                match = re.fullmatch(
                    r"(?:(?:def|[A-Za-z_]\w*(?:<[^>]+>)?)\s+)?([A-Za-z_]\w*)", declaration
                )
                if not match:
                    raise UnsupportedSyntax("unsupported closure parameter: " + declaration)
                params.append(match[1])
            if len(params) != len(set(params)):
                raise UnsupportedSyntax("duplicate closure parameter")
            return params, text[ts[i].end :]
        if ts[i].text in {"(", "[", "{"}:
            i = closing(ts, i)
        i += 1
    return ["it"], text


def parse_shell_op(text: str) -> ShellOp | None:
    try:
        target, expr = assignment(text.strip().rstrip(";"))
        trim = expr.endswith(".trim()")
        if trim:
            expr = expr[:-7]
        call = parse_call(expr)
        if (
            call is None
            or call.name != "sh"
            or call.receiver not in {"", "script", "self.script", "this.script"}
            or call.body is not None
        ):
            return None
        if set(call.named) - {"script", "returnStdout", "returnStatus", "encoding", "label"}:
            return None
        if "encoding" in call.named and constant(call.named["encoding"]).lower() not in {
            "utf-8",
            "utf8",
        }:
            return None
        if call.named:
            if call.args or "script" not in call.named:
                return None
            script = value(call.named["script"])
        elif len(call.args) == 1:
            script = value(call.args[0])
        else:
            return None
        flags = [call.named.get(n, "false") for n in ("returnStdout", "returnStatus")]
        if any(f not in {"true", "false"} for f in flags) or flags == ["true", "true"]:
            return None
        if trim and flags[0] != "true":
            return None
        return ShellOp(
            script,
            return_stdout=flags[0] == "true",
            return_status=flags[1] == "true",
            assign_to=target,
            trim=trim,
        )
    except UnsupportedSyntax:
        return None


def _literal_list(text: str) -> list[str]:
    from tektonize.parser.operation_syntax import closing

    ts = tokens(text)
    if not ts or ts[0].text != "[" or ts[-1].text != "]" or closing(ts, 0) != len(ts) - 1:
        raise UnsupportedSyntax("expected a literal list")
    return split_top(text[ts[0].end : ts[-1].start])


def _condition(text: str) -> dict[str, Any]:
    condition = value(text)
    result: dict[str, Any] = {"condition": condition}
    match = re.fullmatch(r"\s*(.+?)\s*(==|!=)\s*(.+?)\s*", text, re.DOTALL)
    if match:
        result.update(left=value(match[1]), operator=match[2], right=value(match[3]))
    return result


def lower_statement(text: str, *, resolver: Resolver | None = None) -> Any | None:
    from tektonize.transformer.pipeline_graphs import normalize_timeout_duration
    from tektonize.transformer.runtime_values import parse_file_io

    text = text.strip().rstrip(";")
    target, expr = assignment(text)
    if not target:
        from tektonize.parser.operation_syntax import closing

        ts = tokens(text)
        i = 0
        while i < len(ts):
            if ts[i].text == "=":
                destination = value(text[: ts[i].start])
                if (
                    not destination.expr
                    or destination.expr["kind"] != "access"
                    or destination.expr.get("safe")
                ):
                    raise UnsupportedSyntax("unsupported assignment destination")
                receiver = destination.expr["receiver"]
                if receiver.get("kind") == "ref" and receiver["name"] in {
                    "this",
                    "self",
                    "env",
                    "params",
                    "currentBuild",
                }:
                    raise UnsupportedSyntax(
                        "assignment to an instance or Jenkins property requires an explicit object model"
                    )
                node = {
                    "kind": "set",
                    "target": destination.expr,
                    "value": value(text[ts[i].end :]).expr,
                }
                return ScopeOp("assign", values={"value": ScriptValue(text, False, expr=node)})
            if ts[i].text in {"(", "[", "{"}:
                i = closing(ts, i)
            i += 1
    if text.startswith("return "):
        expr = text[7:].strip()
        # Returned calls use exactly the same lexical dispatch as assigned calls.
        call = parse_call(expr[:-7] if expr.endswith(".trim()") else expr)
        if call:
            producer = lower_statement("_returned_value = " + expr, resolver=resolver)
            if producer is not None:
                return ScopeOp(
                    "wrapper",
                    body=[producer, ScopeOp("return", values={"value": value("_returned_value")})],
                )
        return ScopeOp("return", values={"value": value(expr)})
    if text.startswith("assert "):
        parts = split_top(text[7:], separator=":")
        if len(parts) == 1:
            parts = split_top(text[7:])
        if len(parts) > 2:
            raise UnsupportedSyntax("unsupported assertion message")
        return ScopeOp(
            "assert",
            values={
                "condition": value(parts[0]),
                "message": value(parts[1]) if len(parts) == 2 else ScriptValue("Assertion failed"),
            },
        )
    loop_match = re.fullmatch(
        r"for\s*\(\s*(?:def\s+|String\s+|int\s+)?([A-Za-z_]\w*)\s+(?:in|:)\s+(.+?)\)\s*\{(.*)\}",
        expr,
        re.DOTALL,
    )
    if loop_match:
        return ScopeOp(
            "loop",
            body=_require_body(loop_match[3], resolver),
            values={"variable": loop_match[1], "iterable": value(loop_match[2])},
        )
    each_match = re.fullmatch(
        r"(.+)\.each\s*\{(.*)\}",
        expr,
        re.DOTALL,
    )
    if each_match:
        names, closure_text = closure_parameters(each_match[2])
        if len(names) not in {1, 2}:
            raise UnsupportedSyntax("each requires one or two closure parameters")
        return ScopeOp(
            "loop",
            assign_to=target,
            body=[
                ScopeOp(
                    "wrapper", body=_require_body(closure_text, resolver), values={"closure": True}
                )
            ],
            values={
                "variable": names[0],
                "value_variable": names[1] if len(names) == 2 else "",
                "iterable": value(each_match[1]),
                "returns_iterable": True,
            },
        )
    # try/finally and conditional else are compound statements, not ordinary calls.
    ts = tokens(expr)
    if ts and ts[0].text == "try":
        from tektonize.parser.operation_syntax import closing

        if len(ts) < 3 or ts[1].text != "{":
            raise UnsupportedSyntax("unsupported try statement")
        end = closing(ts, 1)
        body = _require_body(expr[ts[1].end : ts[end].start], resolver)
        branches: list[tuple[str, list[Any]]] = []
        options: dict[str, Any] = {}
        cursor = end + 1
        if cursor < len(ts) and ts[cursor].text == "catch":
            if cursor + 1 >= len(ts) or ts[cursor + 1].text != "(":
                raise UnsupportedSyntax("unsupported catch declaration")
            declaration_end = closing(ts, cursor + 1)
            declaration = expr[ts[cursor + 1].end : ts[declaration_end].start].split()
            if len(declaration) != 2 or declaration[0] not in {"Exception", "RuntimeException"}:
                raise UnsupportedSyntax(
                    "only a source-known Exception/RuntimeException catch is supported"
                )
            if any(
                isinstance(child, ScopeOp) and child.kind == "timeout" for child in walk_ops(body)
            ):
                raise UnsupportedSyntax("catching timeout interruption is unsupported")
            opening = declaration_end + 1
            if ts[opening].text != "{":
                raise UnsupportedSyntax("catch requires a block")
            close = closing(ts, opening)
            options["exception"] = declaration[1]
            options["exception_type"] = declaration[0]
            branches.append(
                ("catch", _require_body(expr[ts[opening].end : ts[close].start], resolver))
            )
            cursor = close + 1
        if cursor < len(ts) and ts[cursor].text == "finally" and ts[cursor + 1].text == "{":
            close = closing(ts, cursor + 1)
            branches.append(
                ("finally", _require_body(expr[ts[cursor + 1].end : ts[close].start], resolver))
            )
            cursor = close + 1
        if cursor != len(ts) or not branches:
            raise UnsupportedSyntax("unsupported try/catch/finally tail")
        return ScopeOp("try", body=body, values=options, branches=branches)
    if ts and ts[0].text == "if":
        from tektonize.parser.operation_syntax import closing

        if len(ts) < 4 or ts[1].text != "(":
            raise UnsupportedSyntax("if requires a parenthesized condition")
        cond_end = closing(ts, 1)
        if ts[cond_end + 1].text != "{":
            raise UnsupportedSyntax("if requires a block")
        body_end = closing(ts, cond_end + 1)
        body = _require_body(expr[ts[cond_end + 1].end : ts[body_end].start], resolver)
        branches = []
        if body_end != len(ts) - 1:
            tail = ts[body_end + 1 :]
            if len(tail) > 1 and tail[0].text == "else" and tail[1].text == "if":
                nested = lower_statement(expr[tail[1].start :], resolver=resolver)
                return ScopeOp(
                    "if",
                    body=body,
                    values=_condition(expr[ts[1].end : ts[cond_end].start]),
                    branches=[("else", [nested])],
                )
            if (
                len(tail) < 3
                or tail[0].text != "else"
                or tail[1].text != "{"
                or closing(tail, 1) != len(tail) - 1
            ):
                raise UnsupportedSyntax("unsupported conditional tail")
            branches = [("else", _require_body(expr[tail[1].end : tail[-1].start], resolver))]
        return ScopeOp(
            "if",
            body=body,
            values=_condition(expr[ts[1].end : ts[cond_end].start]),
            branches=branches,
        )

    call = parse_call(expr[:-7] if expr.endswith(".trim()") else expr)
    if call is None:
        return ScopeOp("assign", values={"value": value(expr)}, assign_to=target)
    # A resolved local/library method wins over a same-named Jenkins builtin.
    if resolver:
        resolved = resolver(call)
        if resolved is not None:
            return ScopeOp("wrapper", body=resolved, values={"name": call.name}, assign_to=target)
    if call.receiver not in {"", "script", "this.script", "self.script"}:
        return ScopeOp("assign", values={"value": value(expr)}, assign_to=target)
    shell = parse_shell_op(text)
    if shell is not None:
        return shell
    io = parse_file_io(text)
    if io is not None:
        return io
    if target:
        return ScopeOp("assign", values={"value": value(expr)}, assign_to=target)
    if (
        call.name in {"echo", "error"}
        and len(call.args) == 1
        and not call.named
        and call.body is None
    ):
        return ScopeOp(call.name, values={"value": value(call.args[0])})
    if call.name == "sleep" and call.body is None:
        amount = constant(call.named.get("time", call.args[0] if len(call.args) == 1 else ""))
        unit = constant(call.named.get("unit", "'SECONDS'"))
        if set(call.named) - {"time", "unit"} or not re.fullmatch(r"\d+(?:\.\d+)?", amount):
            raise UnsupportedSyntax("sleep requires a literal nonnegative duration")
        factors = {
            "NANOSECONDS": 1e-9,
            "MICROSECONDS": 1e-6,
            "MILLISECONDS": 0.001,
            "SECONDS": 1,
            "MINUTES": 60,
            "HOURS": 3600,
            "DAYS": 86400,
        }
        if unit not in factors:
            raise UnsupportedSyntax("unknown sleep unit")
        seconds = float(amount) * factors[unit]
        return SleepOp(format(seconds, "g"))
    if call.name == "parallel" and call.body is None:
        mapping = call.named
        if call.args:
            if len(call.args) != 1 or mapping:
                raise UnsupportedSyntax("parallel requires a static branch map")
            try:
                entries = _literal_list(call.args[0])
            except UnsupportedSyntax:
                return ScopeOp("static_parallel", values={"entries": value(call.args[0])})
            mapping = {}
            for entry in entries:
                ets = tokens(entry)
                if len(ets) < 3 or ets[1].text != ":":
                    raise UnsupportedSyntax("parallel branch is not named")
                mapping[ets[0].text.strip("'\"")] = entry[ets[1].end :].strip()
        if not mapping or "failFast" in mapping:
            raise UnsupportedSyntax("parallel failFast/dynamic branches are unsupported")
        return ScopeOp(
            "parallel", branches=[(n, _require_body(b, resolver)) for n, b in mapping.items()]
        )
    if call.body is None:
        return None
    if call.name in {"catchError", "warnError"}:
        if call.named.get("catchInterruptions") != "false":
            raise UnsupportedSyntax(
                "unsupported interruption handling; require catchInterruptions:false"
            )
        if call.args or set(call.named) - {
            "catchInterruptions",
            "buildResult",
            "stageResult",
            "message",
        }:
            raise UnsupportedSyntax("unsupported error/status option")
        default = "'UNSTABLE'" if call.name == "warnError" else "'FAILURE'"
        build = constant(call.named.get("buildResult", default))
        stage = constant(
            call.named.get("stageResult", default if call.name == "warnError" else "'SUCCESS'")
        )
        if build not in {"SUCCESS", "UNSTABLE", "FAILURE", "null"} or stage not in {
            "SUCCESS",
            "UNSTABLE",
            "FAILURE",
            "null",
        }:
            raise UnsupportedSyntax("unknown build/stage result")
        return ScopeOp(
            "catch",
            body=_require_body(call.body, resolver),
            values={
                "build_result": build,
                "stage_result": stage,
                "message": value(call.named.get("message", "''")),
            },
        )
    if call.name == "withEnv":
        if len(call.args) != 1 or call.named:
            raise UnsupportedSyntax("withEnv requires one complete list")
        try:
            entries = _literal_list(call.args[0])
        except UnsupportedSyntax:
            return ScopeOp(
                "environment",
                body=_require_body(call.body, resolver),
                values={"entries": value(call.args[0])},
            )
        env: dict[str, ScriptValue] = {}
        for entry in entries:
            v = value(entry)
            if not v.is_literal or "=" not in v.text:
                return ScopeOp(
                    "environment",
                    body=_require_body(call.body, resolver),
                    values={"entries": value(call.args[0])},
                )
            name, val = v.text.split("=", 1)
            if not re.fullmatch(r"[A-Za-z_]\w*(?:\+[A-Za-z_]\w*)?", name):
                raise UnsupportedSyntax("invalid environment name")
            env[name] = value(entry[0] + val + entry[-1])
        return EnvScopeOp(env, _require_body(call.body, resolver))
    if call.name == "dir" and len(call.args) == 1 and not call.named:
        return DirScopeOp(constant(call.args[0]), _require_body(call.body, resolver))
    if call.name == "withCredentials":
        if len(call.args) != 1 or call.named:
            raise UnsupportedSyntax("credentials require an explicit binding list")
        try:
            credential_entries = _literal_list(call.args[0])
        except UnsupportedSyntax:
            return ScopeOp(
                "static_credentials",
                body=_require_body(call.body, resolver),
                values={"entries": value(call.args[0])},
            )
        bindings = []
        for arg in credential_entries:
            binding = parse_call(arg)
            if (
                binding is None
                or binding.name not in {"string", "usernamePassword", "file", "sshUserPrivateKey"}
                or binding.args
                or binding.body is not None
            ):
                raise UnsupportedSyntax("unsupported credential binding")
            allowed = {
                "credentialsId",
                "variable",
                "usernameVariable",
                "passwordVariable",
                "keyFileVariable",
                "passphraseVariable",
            }
            if set(binding.named) - allowed or "credentialsId" not in binding.named:
                raise UnsupportedSyntax("incomplete credential binding")
            required = {
                "string": {"variable"},
                "file": {"variable"},
                "usernamePassword": {"usernameVariable", "passwordVariable"},
                "sshUserPrivateKey": {"keyFileVariable"},
            }[binding.name]
            roles = set(binding.named) - {"credentialsId"}
            optional = (
                {"usernameVariable", "passphraseVariable"}
                if binding.name == "sshUserPrivateKey"
                else set()
            )
            if not required <= roles or roles - required - optional:
                raise UnsupportedSyntax("incomplete credential variables")
            try:
                fields = {k: constant(v) for k, v in binding.named.items()}
            except UnsupportedSyntax:
                return ScopeOp(
                    "static_credentials",
                    body=_require_body(call.body, resolver),
                    values={"entries": value(call.args[0])},
                )
            if any(
                not re.fullmatch(r"[A-Za-z_]\w*", v)
                for k, v in fields.items()
                if k != "credentialsId"
            ):
                raise UnsupportedSyntax("invalid credential variable")
            bindings.append(
                {
                    "credential_id": fields.pop("credentialsId"),
                    "binding_kind": binding.name,
                    "variables": fields,
                }
            )
        return CredentialScopeOp(body=_require_body(call.body, resolver), bindings=bindings)
    if call.name == "stage" and len(call.args) == 1 and not call.named:
        return ScopeOp(
            "stage",
            _require_body(call.body, resolver),
            {
                "name": (
                    constant(call.args[0])
                    if value(call.args[0]).is_literal and not value(call.args[0]).interpolate
                    else value(call.args[0])
                )
            },
        )
    if call.name == "retry" and len(call.args) == 1 and not call.named:
        n = constant(call.args[0])
        if not n.isdigit() or int(n) < 1:
            raise UnsupportedSyntax("retry requires positive literal attempts")
        return ScopeOp("retry", _require_body(call.body, resolver), {"attempts": int(n)})
    if call.name == "timeout" and not call.args:
        if set(call.named) - {"time", "unit"} or "time" not in call.named:
            raise UnsupportedSyntax("activity/dynamic timeouts are unsupported")
        duration = normalize_timeout_duration(
            constant(call.named["time"]), constant(call.named.get("unit", "'MINUTES'"))
        )
        return ScopeOp("timeout", _require_body(call.body, resolver), {"duration": duration})
    if call.name == "container" and len(call.args) == 1 and not call.named:
        return ScopeOp(
            "container", _require_body(call.body, resolver), {"name": constant(call.args[0])}
        )
    if call.name == "podTemplate" and set(call.named) == {"containers"} and not call.args:
        images = {}
        for arg in _literal_list(call.named["containers"]):
            template = parse_call(arg)
            if (
                template is None
                or template.name != "containerTemplate"
                or set(template.named) != {"name", "image"}
                or template.args
                or template.body
            ):
                raise UnsupportedSyntax("only name/image container templates are supported")
            images[constant(template.named["name"])] = constant(template.named["image"])
        return ScopeOp("podTemplate", _require_body(call.body, resolver), {"images": images})
    if call.name == "script":
        if call.args or call.named:
            raise UnsupportedSyntax("script block must not have arguments")
        return ScopeOp(
            "wrapper", _require_body(call.body, resolver), {"name": "script", "closure": True}
        )
    if call.name in {"timestamps", "ansiColor"}:
        return ScopeOp("wrapper", _require_body(call.body, resolver), {"name": call.name})
    return None


def _require_body(text: str, resolver: Resolver | None) -> list[Any]:
    ops = lower_body(text, resolver=resolver, strict=True)
    if ops is None:
        raise UnsupportedSyntax("unsupported block")
    return ops


def lower_body(
    body_text: str,
    *,
    resolver: Resolver | None = None,
    strict: bool = False,
    finalize: Callable[[Any], None] | None = None,
) -> list[Any] | None:
    try:
        result: list[Any] = []
        returned = False
        blockers: list[dict[str, object]] = []
        for stmt in statements(body_text):
            try:
                if returned:
                    raise UnsupportedSyntax("statements after return")
                returned = stmt.startswith("return ")
                op = lower_statement(stmt, resolver=resolver)
                if op is None or isinstance(op, UnresolvedOp):
                    raise UnsupportedSyntax(f"unsupported statement: {stmt}")
                op._statement = stmt
                op._declares = bool(
                    re.match(
                        r"^(?:def|String|int|Integer|boolean|Boolean|Map|List)(?:<[^>]+>)?\s+\w+\s*=",
                        stmt,
                    )
                )
                if finalize:
                    finalize(op)
                result.append(op)
            except UnsupportedSyntax as exc:
                blockers.extend(exc.blockers or [{"message": str(exc), "statement": stmt}])
        if blockers:
            raise UnsupportedSyntax(str(blockers[0]["message"]), blockers=blockers)
        return result
    except (UnsupportedSyntax, IndexError) as exc:
        if strict:
            if isinstance(exc, UnsupportedSyntax):
                raise
            raise UnsupportedSyntax(str(exc)) from exc
        return None


def walk_ops(ops: list[Any]) -> list[Any]:
    result = []
    for op in ops:
        result.append(op)
        result.extend(walk_ops(getattr(op, "body", [])))
        for _, branch in getattr(op, "branches", []):
            result.extend(walk_ops(branch))
    return result


def method_is_shell_factory_candidate(method: MethodDecl) -> list[Any] | None:
    ops = lower_body(method.original_body_text or method.body_text)
    if not ops or all(isinstance(o, ScopeOp) and o.kind == "return" for o in ops):
        return None
    return ops


def operation_spec(op: Any) -> dict[str, Any]:
    data = asdict(op)
    data["op"] = type(op).__name__
    if getattr(op, "_declares", False):
        data["declares"] = True
    if hasattr(op, "_local_names"):
        data["local_names"] = op._local_names
    if hasattr(op, "provenance"):
        data["provenance"] = op.provenance
    if hasattr(op, "body"):
        data["body"] = [operation_spec(o) for o in op.body]
    if hasattr(op, "branches"):
        data["branches"] = [(n, [operation_spec(o) for o in body]) for n, body in op.branches]
    return data


def ops_summary(ops: list[Any]) -> list[dict[str, Any]]:
    return [operation_spec(op) for op in ops]


def factory_method_name(method_name: str, class_name: str = "") -> str:
    prefix = convert_identifier(class_name.replace(".", "_")) + "_" if class_name else ""
    import hashlib

    suffix = (
        "_" + hashlib.sha256((class_name + "." + method_name).encode()).hexdigest()[:8]
        if class_name
        else ""
    )
    return f"build_{prefix}{convert_identifier(method_name)}_task{suffix}"


def task_name_for(method_name: str, class_name: str = "") -> str:
    import hashlib

    raw = f"{class_name}-{method_name}" if class_name else method_name
    name = re.sub(r"[^a-z0-9-]+", "-", convert_identifier(raw).lower()).strip("-") or "task"
    return name[:52].rstrip("-") + "-" + hashlib.sha256(raw.encode()).hexdigest()[:10]


def value_refs(value_: ScriptValue) -> set[str]:
    from tektonize.transformer.value_expressions import expression_references

    if value_.expr is not None:
        return expression_references(value_.expr)
    if not value_.is_literal:
        return {value_.text}
    return (
        {m.group(1) or m.group(2) for m in _INTERPOLATION.finditer(value_.text)}
        if value_.interpolate
        else set()
    )


def operation_refs(ops: list[Any]) -> set[str]:
    refs: set[str] = set()

    def visit(obj: Any) -> None:
        if isinstance(obj, ScriptValue):
            refs.update(value_refs(obj))
        elif isinstance(obj, dict):
            for v in obj.values():
                visit(v)
        elif isinstance(obj, (list, tuple)):
            for v in obj:
                visit(v)
        elif hasattr(obj, "__dataclass_fields__"):
            for key in obj.__dataclass_fields__:
                visit(getattr(obj, key))

    visit(ops)
    return refs


def captured_refs(ops: list[Any]) -> set[str]:
    free: set[str] = set()

    def visit(items: list[Any], bound: set[str]) -> None:
        known = set(bound)
        for op in items:
            own = {
                key: getattr(op, key)
                for key in op.__dataclass_fields__
                if key not in {"body", "branches"}
            }
            free.update(operation_refs([own]) - known)
            inner = known | (
                set(op.values) if isinstance(op, ScopeOp) and op.kind == "bindings" else set()
            )
            visit(getattr(op, "body", []), inner)
            for _, branch in getattr(op, "branches", []):
                visit(branch, inner)
            if getattr(op, "assign_to", ""):
                known.add(op.assign_to)

    visit(ops, set())
    return free


def emit_task_factory_lines(
    ops: list[Any],
    *,
    method_name: str,
    class_name: str = "",
    param_names: list[str] | None = None,
    image: str | None = None,
    binding_profile: dict[str, Any] | None = None,
) -> list[str]:
    from tektonize.tekton import task_definition

    params = list(param_names or [])
    for ref in sorted(captured_refs(ops)):
        if ref.startswith(("this.", "self.")) and ref not in params:
            params.append(ref)
    arguments = {
        p: convert_identifier(p.replace(".", "_")) + "_" + str(i) for i, p in enumerate(params)
    }
    signature = ", ".join(arguments.values())
    bindings = "{" + ", ".join(f"{key!r}: {arg}" for key, arg in arguments.items()) + "}"
    # Serialize data, never Python/Groovy expressions. The builder has no IO side effects.
    return [
        f"def {factory_method_name(method_name, class_name)}({signature}):",
        "    from tektonize.transformer.artifact_builder import build_artifact",
        "    from tektonize.tekton.binding_profile import apply_profile",
        "    artifact = build_artifact(",
        f"        {ops_summary(ops)!r},",
        f"        bindings={bindings},",
        f"        task_name={task_name_for(method_name, class_name)!r},",
        f"        image={(image or task_definition.DEFAULT_TASK_IMAGE)!r},",
        f"        source_class={class_name!r}, source_method={method_name!r},",
        "    )",
        f"    artifact = apply_profile(artifact, {binding_profile or {}!r})",
        "    from tektonize.tekton.validation import validate_artifact",
        "    validate_artifact(artifact)",
        "    return artifact",
    ]


def ops_to_task_definition(
    ops: list[Any],
    *,
    task_name: str,
    source_class: str = "",
    source_method: str = "",
    image: str | None = None,
) -> Any:
    from tektonize.tekton import task_definition
    from tektonize.transformer.artifact_builder import build_artifact

    # Standalone structural inspection keeps unbound inputs symbolic.
    bindings = {
        ref: f"$(params.{convert_identifier(ref)})"
        for ref in operation_refs(ops)
        if not ref.startswith(("params.", "env."))
    }
    return build_artifact(
        ops_summary(ops),
        bindings=bindings,
        task_name=task_name,
        image=image or task_definition.DEFAULT_TASK_IMAGE,
        source_class=source_class,
        source_method=source_method,
    )
