"""Inspect source factory contracts independently of executable construction.

These records explain dependencies even when a call has incompatible arguments.
They never imply that constructing the factory or invoking a getter is executable.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from tektonize.parser.operation_syntax import (
    UnsupportedSyntax,
    closing,
    parse_call,
    statements,
    tokens,
)

if TYPE_CHECKING:
    from tektonize.parser.ast_nodes import MethodDecl
    from tektonize.transformer.library_index import LibraryIndex


def lazy_initializer(method: MethodDecl) -> tuple[str, str] | None:
    """Match a complete null-guarded cache getter, with no omitted statements."""
    if method.parameters:
        return None
    body = statements(method.original_body_text or method.body_text)
    if len(body) != 2:
        return None
    returned = re.fullmatch(r"return\s+(?:this\.)?([A-Za-z_]\w*)", body[1])
    if not returned:
        return None
    name = returned[1]
    ts = tokens(body[0])
    if len(ts) < 6 or [t.text for t in ts[:2]] != ["if", "("]:
        return None
    end = closing(ts, 1)
    if end + 1 >= len(ts) or ts[end + 1].text != "{" or closing(ts, end + 1) != len(ts) - 1:
        return None
    condition = [t.text for t in ts[2:end]]
    ref = ["this", ".", name] if "this" in condition else [name]
    if condition not in (["!", *ref], [*ref, "==", "null"], ["null", "==", *ref]):
        return None
    guarded = statements(body[0][ts[end + 1].end : ts[-1].start])
    if len(guarded) != 1:
        return None
    assigned = re.fullmatch(
        r"(?:this\.)?" + re.escape(name) + r"\s*=\s*(new\s+.+)", guarded[0], re.DOTALL
    )
    if not assigned:
        return None
    call = parse_call(assigned[1].removeprefix("new "))
    if not call or call.named or call.body is not None:
        return None
    return name, assigned[1]


def factory_contract(index: LibraryIndex, owner: str) -> dict[str, Any] | None:
    cls = index.classes[owner]
    getters = []
    for method in cls.methods:
        lazy = lazy_initializer(method)
        if not lazy or not method.name.startswith("get"):
            continue
        cache, expression = lazy
        call = parse_call(expression.removeprefix("new "))
        assert call is not None
        target_name = ".".join(p for p in [call.receiver, call.name] if p)
        try:
            target = index.class_name(target_name, owner)
            target_file = index.sources[target].file_path
        except UnsupportedSyntax:
            target, target_file = target_name, None
        getters.append(
            {
                "method": method.name,
                "property": method.name[3:4].lower() + method.name[4:],
                "cache_field": cache,
                "target": target,
                "source_file": target_file,
                "arguments": call.args,
                "start_line": method.original_location.start_line,
            }
        )
    if not getters:
        return None
    constructors = []
    for constructor in cls.constructors:
        body = statements(constructor.original_body_text or constructor.body_text)
        delegations, effects = [], []
        for statement in body:
            call = parse_call(statement)
            if call and not call.receiver and call.name in {"this", "super"}:
                delegations.append({"kind": call.name, "arguments": call.args})
            elif not re.fullmatch(r"(?:this\.)?\w+\s*(?:=|\+=)\s*.+", statement, re.DOTALL):
                effects.append(statement)
        constructors.append(
            {
                "parameters": [
                    {
                        "name": p.name,
                        "type": str(p.type_ref or "Object"),
                        "default_expression": p.default_value,
                    }
                    for p in constructor.parameters
                ],
                "delegations": delegations,
                "effects_requiring_lowering": effects,
                "start_line": constructor.original_location.start_line,
            }
        )
    return {
        "kind": "factory_contract",
        "status": "inspection_only",
        "target": owner,
        "source_file": index.sources[owner].file_path,
        "constructors": constructors,
        "lazy_getters": getters,
    }
