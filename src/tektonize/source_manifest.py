"""Content-pinned source inventory and conservative dependency preflight.

References are syntactic evidence, not a claim that dynamic dispatch was resolved.
No source class, constructor, controller or resource content is executed.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from tektonize.parser.ast_nodes import GroovySourceFile
from tektonize.parser.operation_syntax import UnsupportedSyntax, closing, parse_call, tokens


def call_references(source: str) -> list[dict[str, Any]]:
    """Inventory parenthesized calls, including nested argument calls, quote-safely."""
    refs: list[dict[str, Any]] = []
    try:
        ts = tokens(source)
        for i, token in enumerate(ts):
            if token.kind == "string" or not re.fullmatch(r"[A-Za-z_]\w*", token.text):
                continue
            if i + 1 >= len(ts) or ts[i + 1].text != "(":
                continue
            if token.text in {"if", "for", "while", "switch", "catch", "synchronized"}:
                continue
            start = i
            while start >= 2 and ts[start - 1].text == "." and ts[start - 2].kind != "string":
                start -= 2
            end = closing(ts, i + 1)
            call = parse_call(source[ts[start].start : ts[end].end])
            if call:
                refs.append(
                    {
                        "receiver": call.receiver,
                        "name": call.name,
                        "arguments": call.args,
                        "named_arguments": call.named,
                        "kind": (
                            "constructor" if start > 0 and ts[start - 1].text == "new" else "call"
                        ),
                        "start_line": source.count("\n", 0, ts[start].start) + 1,
                    }
                )
    except UnsupportedSyntax as exc:
        refs.append({"kind": "unparsed", "message": str(exc)})
    return refs


def build_source_manifest(
    root: Path, sources: list[tuple[Path, str, GroovySourceFile | None]]
) -> dict[str, Any]:
    from tektonize.transformer.declarative import _literal
    from tektonize.transformer.library_index import build_library_index

    index = build_library_index([parsed for _, _, parsed in sources if parsed is not None])
    files = []
    resources = []
    for path, text, parsed in sorted(sources, key=lambda entry: str(entry[0])):
        refs = call_references(text)
        item: dict[str, Any] = {
            "path": str(path),
            "sha256": hashlib.sha256(text.encode()).hexdigest(),
            "imports": [i.path for i in parsed.imports] if parsed else [],
            "references": refs,
            "declarations": [],
        }
        if parsed:
            item["declarations"] = [
                {
                    "owner": cls.name,
                    "name": m.name,
                    "constructor": m.is_constructor,
                    "parameters": [
                        {
                            "name": p.name,
                            "type": str(p.type_ref) if p.type_ref else None,
                            "default_expression": p.default_value,
                        }
                        for p in m.parameters
                    ],
                    "references": call_references(m.original_body_text or m.body_text),
                    "body_start_line": m.original_body_line,
                }
                for cls in parsed.classes
                for m in [*cls.methods, *getattr(cls, "constructors", [])]
            ] + [
                {
                    "owner": "",
                    "name": m.name,
                    "constructor": False,
                    "parameters": [
                        {
                            "name": p.name,
                            "type": str(p.type_ref) if p.type_ref else None,
                            "default_expression": p.default_value,
                        }
                        for p in m.parameters
                    ],
                    "references": call_references(m.original_body_text or m.body_text),
                    "body_start_line": m.original_body_line,
                }
                for m in parsed.top_level_methods
            ]
        for ref in refs:
            if ref.get("kind") == "constructor" and parsed:
                name = ".".join(p for p in (ref["receiver"], ref["name"]) if p)
                try:
                    class_name = index.class_name(name, "vars:" + Path(parsed.file_path).stem)
                    cls = index.classes[class_name]
                    ref["source_file"] = index.sources[class_name].file_path
                    count = len(ref["arguments"]) + bool(ref["named_arguments"])
                    matches = [
                        c
                        for c in cls.constructors
                        if sum(p.default_value is None for p in c.parameters)
                        <= count
                        <= len(c.parameters)
                    ]
                    ref["arity_candidates"] = [
                        [str(p.type_ref) for p in c.parameters] for c in matches
                    ]
                    known_types = {
                        str: "String",
                        bool: "Boolean",
                        int: "Integer",
                        list: "List",
                        dict: "Map",
                    }
                    argument_types = [
                        known_types.get(type(value["value"])) if value.get("resolved") else None
                        for arg in ref["arguments"]
                        if (value := _literal(arg))
                    ]
                    if ref["named_arguments"]:
                        argument_types.insert(0, "Map")
                    ref["argument_literal_types"] = argument_types
                    aliases = {"boolean": "Boolean", "int": "Integer", "java.lang.String": "String"}
                    ref["literal_type_candidates"] = [
                        [str(p.type_ref) for p in c.parameters]
                        for c in matches
                        if all(
                            actual is None
                            or p.type_ref is None
                            or str(p.type_ref) in {"Object", "def"}
                            or aliases.get(str(p.type_ref), str(p.type_ref)).split("<")[0] == actual
                            for actual, p in zip(argument_types, c.parameters, strict=False)
                        )
                    ]
                    ref["resolution"] = (
                        "requires_type_and_state_analysis" if matches else "no_declared_arity_match"
                    )
                    if matches and not ref["literal_type_candidates"]:
                        ref["resolution"] = "no_literal_type_match_requires_review"
                except UnsupportedSyntax:
                    ref["resolution"] = "external_or_ambiguous"
            elif ref.get("kind") == "call":
                ref["resolution"] = "not_resolved"
            if ref.get("name") != "libraryResource" or ref.get("kind") != "call":
                continue
            expression = (
                ref["arguments"][0]
                if len(ref["arguments"]) == 1
                else ref["named_arguments"].get("resource", "")
            )
            literal = _literal(expression)
            resource: dict[str, Any] = {
                "source_file": str(path),
                "start_line": ref["start_line"],
                "expression": expression,
                "status": "dynamic",
            }
            resource_name = literal.get("value")
            if isinstance(resource_name, str):
                resource["name"] = resource_name
                resolved = (root / "resources" / resource_name).resolve()
                if not resolved.is_relative_to(root.resolve() / "resources"):
                    resource["status"] = "outside_library"
                elif resolved.is_file():
                    try:
                        resource.update(
                            status="available",
                            sha256=hashlib.sha256(resolved.read_bytes()).hexdigest(),
                        )
                    except OSError as exc:
                        resource.update(status="unreadable", message=str(exc))
                else:
                    resource["status"] = "missing"
            resources.append(resource)
        files.append(item)
    pins = [(f["path"], f["sha256"]) for f in files]
    pins.extend((r.get("name", r["expression"]), r.get("sha256", r["status"])) for r in resources)
    digest = hashlib.sha256(json.dumps(sorted(pins), ensure_ascii=True).encode()).hexdigest()
    return {
        "version": 1,
        "source_set_sha256": digest,
        "reference_scope": "syntactic_parenthesized_calls_not_a_resolved_call_graph",
        "files": files,
        "resources": resources,
    }
