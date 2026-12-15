"""Runtime results and workspace IO; parsing never reads the workspace."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from tektonize.parser.ast_nodes import SourceLocation
from tektonize.parser.operation_syntax import UnsupportedSyntax, parse_call
from tektonize.transformer.operations import (
    ScriptValue,
    ShellOp,
    assignment,
    constant,
    parse_shell_op,
    value,
)


@dataclass
class RuntimeValue:
    name: str
    producer: str
    kind: str
    consumers: list[str] = field(default_factory=list)


@dataclass
class FileOp:
    kind: str
    path: ScriptValue | None = None
    text: ScriptValue | None = None
    assign_to: str = ""
    location: SourceLocation = field(default_factory=SourceLocation)
    encoding: str = "utf-8"
    return_text: bool = False
    overwrite: bool = False


def parse_runtime_shell(text: str) -> tuple[ShellOp, RuntimeValue] | None:
    op = parse_shell_op(text)
    if op is None or not (op.return_stdout or op.return_status):
        return None
    kind = "stdout" if op.return_stdout else "status"
    return op, RuntimeValue(op.assign_to or f"_sh_{kind}", "shell", kind)


def parse_file_io(text: str) -> FileOp | None:
    target, expr = assignment(text)
    call = parse_call(expr)
    if (
        not call
        or call.body is not None
        or call.receiver not in {"", "script", "this.script", "self.script"}
    ):
        return None
    kinds = {
        "readFile",
        "writeFile",
        "fileExists",
        "readJSON",
        "writeJSON",
        "readYaml",
        "writeYaml",
        "pwd",
        "deleteDir",
    }
    if call.name not in kinds:
        return None
    named = dict(call.named)
    if "encoding" in named and call.name not in {"readFile", "writeFile"}:
        raise UnsupportedSyntax("unsupported encoding option for this step")
    if "returnText" in named and call.name not in {"writeJSON", "writeYaml"}:
        raise UnsupportedSyntax("unsupported returnText option for this step")
    encoding = constant(named.pop("encoding", "'UTF-8'")).lower()
    if encoding not in {
        "utf-8",
        "utf8",
        "base64",
        "us-ascii",
        "iso-8859-1",
        "utf-16",
        "utf-16le",
        "utf-16be",
    }:
        raise UnsupportedSyntax("unsupported workspace encoding: " + encoding)
    if encoding not in {"utf-8", "utf8"} and call.name not in {"readFile", "writeFile"}:
        raise UnsupportedSyntax("encoding is supported only for text file operations")
    overwrite = named.pop("overwrite", "false") if call.name == "writeYaml" else "false"
    if overwrite not in {"true", "false"}:
        raise UnsupportedSyntax("overwrite must be a literal boolean")
    returns = named.pop("returnText", "false")
    if returns not in {"true", "false"} or (
        returns == "true" and call.name not in {"writeJSON", "writeYaml"}
    ):
        raise UnsupportedSyntax("unsupported returnText mode")
    if returns == "true" and "overwrite" in call.named:
        raise UnsupportedSyntax("returnText cannot be combined with overwrite")
    if call.name in {"pwd", "deleteDir"}:
        if named or call.args or (target and call.name == "deleteDir"):
            raise UnsupportedSyntax("unsupported workspace helper options")
        return FileOp(call.name, assign_to=target)
    if call.name == "readJSON" and "returnPojo" in named and named.pop("returnPojo") != "true":
        raise UnsupportedSyntax("JSON object implementation is not modeled")
    allowed = {
        "readFile": {"file"},
        "writeFile": {"file", "text"},
        "fileExists": {"file"},
        "readJSON": {"file", "text"},
        "readYaml": {"file", "text"},
        "writeJSON": {"file", "json"},
        "writeYaml": {"file", "data"},
    }[call.name]
    if set(named) - allowed:
        raise UnsupportedSyntax("unsupported workspace IO option")
    if call.args:
        if len(call.args) != 1 or named or call.name not in {"readFile", "fileExists"}:
            raise UnsupportedSyntax("unsupported workspace IO arguments")
        named["file"] = call.args[0]
    path = value(named["file"]) if "file" in named else None
    data = next((value(named[k]) for k in ("text", "json", "data") if k in named), None)
    if call.name in {"readFile", "fileExists"} and (path is None or data is not None):
        raise UnsupportedSyntax("workspace path is required")
    if call.name.startswith("write") and (
        data is None or ((path is None) != (returns == "true")) or (target and returns != "true")
    ):
        raise UnsupportedSyntax("write requires a path and data")
    if call.name in {"readJSON", "readYaml"} and (path is None) == (data is None):
        raise UnsupportedSyntax("read requires exactly one of file or text")
    return FileOp(
        call.name,
        path,
        data,
        target,
        encoding=encoding,
        return_text=returns == "true",
        overwrite=overwrite == "true",
    )


def runtime_result_declarations(values: list[RuntimeValue]) -> list[dict[str, Any]]:
    return [{"name": v.name, "type": "string", "description": f"Runtime {v.kind}"} for v in values]
