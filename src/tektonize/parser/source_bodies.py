"""Attach original method bodies/spans after tree-sitter normalization."""

from __future__ import annotations

import re

from tektonize.parser.ast_nodes import (
    ClassDecl,
    FieldDecl,
    GroovySourceFile,
    SourceLocation,
    TypeRef,
)
from tektonize.parser.operation_syntax import (
    UnsupportedSyntax,
    closing,
    parse_call,
    split_top,
    statements,
    strip_block,
    tokens,
)


def attach_source_bodies(result: GroovySourceFile, source: str) -> GroovySourceFile:
    try:
        ts = tokens(source)
        classes = []
        for i, token in enumerate(ts[:-2]):
            if token.text in {"class", "interface", "enum"} and token.kind != "string":
                opening = next((j for j in range(i + 2, len(ts)) if ts[j].text == "{"), None)
                if opening is not None:
                    classes.append((ts[i + 1].text, opening, closing(ts, opening)))
        found: dict[tuple[str, str], list[tuple[str, SourceLocation, int, int, str]]] = {}
        for cls in result.classes:
            matches = [c for c in classes if c[0] == cls.name]
            if len(matches) == 1 and hasattr(cls, "original_body_text"):
                _, start, end = matches[0]
                cls.original_body_text = source[ts[start].start : ts[end].end]
        prototypes = {
            (cls.name, method.name)
            for cls in result.classes
            for method in cls.methods
            if "abstract" in method.modifiers or not method.body_text.strip()
        }
        i = 0
        while i + 2 < len(ts):
            if (
                ts[i].kind != "string"
                and ts[i + 1].text == "("
                and ts[i].text not in {"if", "while", "for", "switch", "catch", "synchronized"}
            ):
                end = closing(ts, i + 1)
                owners = [c for c in classes if c[1] < i < c[2]]
                owner = min(owners, key=lambda c: c[2] - c[1])[0] if owners else ""
                has_body = end + 1 < len(ts) and ts[end + 1].text == "{"
                prototype = (owner, ts[i].text) in prototypes and (
                    end + 1 == len(ts)
                    or ts[end + 1].text in {";", "}"}
                    or "\n" in source[ts[end].end : ts[end + 1].start]
                )
                if has_body or prototype:
                    body_end = (
                        closing(ts, end + 1)
                        if has_body
                        else (end + 1 if end + 1 < len(ts) and ts[end + 1].text == ";" else end)
                    )
                    location = SourceLocation(
                        start_line=source.count("\n", 0, ts[i].start) + 1,
                        end_line=source.count("\n", 0, ts[body_end].end) + 1,
                    )
                    body = source[ts[end + 1].start : ts[body_end].end] if has_body else ""
                    found.setdefault((owner, ts[i].text), []).append(
                        (
                            body,
                            location,
                            source.count("\n", 0, ts[end + 1].start) + 1,
                            ts[end + 1].start - source.rfind("\n", 0, ts[end + 1].start) - 1,
                            source[ts[i + 1].end : ts[end].start],
                        )
                    )
                    i = body_end
            i += 1
        groups = [(c.name, [*c.methods, *getattr(c, "constructors", [])]) for c in result.classes]
        groups.append(("", result.top_level_methods))
        for owner, methods in groups:
            consumed: dict[str, int] = {}
            for method in methods:
                candidates = found.get((owner, method.name), [])
                index = consumed.get(method.name, 0)
                if index < len(candidates):
                    body, location, body_line, body_column, parameters = candidates[index]
                    method.original_body_text = body
                    method.original_location = location
                    method.original_body_line = body_line
                    method.original_body_column = body_column
                    for param, original in zip(
                        method.parameters, split_top(parameters), strict=False
                    ):
                        prefix = re.match(
                            r"\s*([A-Za-z_][\w.]*)(?:<[^>]+>)?\s+" + re.escape(param.name) + r"\b",
                            original,
                        )
                        if param.type_ref is None and prefix and prefix[1] != "def":
                            param.type_ref = TypeRef(name=prefix[1])
                    consumed[method.name] = index + 1
        # A newline after an uninitialized field can make the CST treat a lone
        # constructor as a method with that field as its return type. Reconcile
        # only a unique original-source declaration/body match; never guess an
        # overload or reinterpret an explicitly typed same-name method.
        for cls in result.classes:
            if not isinstance(cls, ClassDecl) or cls.constructors:
                continue
            constructor_methods = [m for m in cls.methods if m.name == cls.name]
            declarations = []
            recovered_fields = []
            for statement in statements(cls.original_body_text):
                field_match = re.fullmatch(
                    r"((?:(?:public|protected|private|final|static|transient|volatile)\s+)*)"
                    r"([A-Za-z_][\w.]*)\s+([A-Za-z_]\w*)",
                    statement,
                )
                if field_match and field_match[3] not in {f.name for f in cls.fields}:
                    recovered_fields.append(
                        FieldDecl(
                            name=field_match[3],
                            type_ref=TypeRef(name=field_match[2]),
                            modifiers=field_match[1].split(),
                        )
                    )
                match = re.match(
                    r"(?:(?:public|protected|private)\s+)*(" + re.escape(cls.name) + r"\s*\()",
                    statement,
                )
                if match:
                    call = parse_call(statement[match.start(1) :])
                    if call and call.body is not None:
                        declarations.append(call)
            if len(constructor_methods) == len(declarations) == 1:
                method, declaration = constructor_methods[0], declarations[0]
                original_tokens = [t.text for t in tokens(strip_block(method.original_body_text))]
                declared = [t.text for t in tokens(strip_block(declaration.body or ""))]
                if original_tokens == declared and len(method.parameters) == len(declaration.args):
                    method.is_constructor = True
                    method.return_type = None
                    cls.methods.remove(method)
                    cls.constructors.append(method)
                    cls.fields.extend(recovered_fields)
    except UnsupportedSyntax:
        # Preserve the parser's diagnostics on lexical failures; never guess offsets.
        pass
    return result
