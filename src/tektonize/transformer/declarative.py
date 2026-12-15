"""Recognize Declarative structure without guessing user-defined DSL behavior."""

from __future__ import annotations

import copy
import hashlib
from contextlib import suppress
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from tektonize.parser.ast_nodes import MethodDecl
from tektonize.parser.operation_syntax import (
    UnsupportedSyntax,
    closing,
    parse_call,
    statements,
    tokens,
)
from tektonize.tekton.declarative_pipeline import DeclarativePipeline
from tektonize.tekton.task_definition import TaskDefinition
from tektonize.transformer.operations import (
    assignment,
    captured_refs,
    ops_summary,
    task_name_for,
    walk_ops,
)
from tektonize.transformer.value_expressions import evaluate_expression, parse_expression

if TYPE_CHECKING:
    from tektonize.transformer.library_index import LibraryIndex


# Grammar positions, not library-method or stage-name allowlists. Unknown
# directives are retained verbatim. Script/steps bodies use the existing lowerer.
_SECTIONS = {
    "pipeline",
    "agent",
    "options",
    "parameters",
    "stages",
    "stage",
    "steps",
    "script",
    "when",
    "post",
    "environment",
    "tools",
    "triggers",
    "parallel",
    "matrix",
    "axes",
    "axis",
    "excludes",
    "exclude",
}
_PARAMETER_TYPES = {
    "string": "string",
    "text": "string",
    "booleanParam": "boolean",
    "choice": "choice",
    "password": "password",
}


def _literal(expression: str) -> dict[str, Any]:
    """Keep expressions unresolved unless the bounded value grammar proves them."""

    def unknown(name: str) -> Any:
        raise UnsupportedSyntax("source value is not a literal: " + name)

    try:
        value = evaluate_expression(parse_expression(expression), unknown)
        return {"expression": expression, "resolved": True, "value": value}
    except (ValueError, KeyError, TypeError, IndexError):
        return {"expression": expression, "resolved": False}


def _source_literal(
    expression: str, index: LibraryIndex, owner: str, seen: frozenset[str] = frozenset()
) -> dict[str, Any]:
    """Resolve only source-declared static final initializers, never live values."""
    try:
        tree = parse_expression(expression)

        def field_value(class_name: str, field_name: str) -> Any:
            key = class_name + "." + field_name
            if key in seen or len(seen) >= 16:
                raise UnsupportedSyntax("constant dependency cycle or depth limit")
            cls = index.classes[class_name]
            field = next(
                (
                    f
                    for f in cls.fields
                    if f.name == field_name and {"static", "final"} <= set(f.modifiers)
                ),
                None,
            )
            if field is None or field.default_value is None:
                raise UnsupportedSyntax("not a source constant")
            value = _source_literal(field.default_value, index, class_name, seen | {key})
            if not value["resolved"]:
                raise UnsupportedSyntax("constant initializer is unresolved")
            return value["value"]

        def rewrite(node: Any) -> None:
            if not isinstance(node, dict):
                if isinstance(node, list):
                    for child in node:
                        rewrite(child)
                return
            if (
                node.get("kind") == "access"
                and node["receiver"].get("kind") == "ref"
                and node["key"].get("kind") == "literal"
            ):
                name = node["receiver"]["name"]
                cls = index.class_name(name, owner)
                result = field_value(cls, str(node["key"]["value"]))
                node.clear()
                node.update(kind="literal", value=result)
                return
            if node.get("kind") == "ref":
                name = node["name"]
                if owner in index.classes:
                    try:
                        result = field_value(owner, name)
                        node.clear()
                        node.update(kind="literal", value=result)
                        return
                    except (ValueError, KeyError):
                        pass
                source = index.sources.get(owner)
                for imp in source.imports if source else []:
                    if imp.is_static and (imp.alias or imp.path.rsplit(".", 1)[-1]) == name:
                        cls, member = imp.path.rsplit(".", 1)
                        result = field_value(index.class_name(cls, owner), member)
                        node.clear()
                        node.update(kind="literal", value=result)
                        return
            for child in node.values():
                rewrite(child)

        rewrite(tree)

        def unknown(name: str) -> Any:
            raise UnsupportedSyntax("unresolved source reference: " + name)

        result = evaluate_expression(tree, unknown)
        return {"expression": expression, "resolved": True, "value": result}
    except (ValueError, KeyError, TypeError, IndexError):
        return {"expression": expression, "resolved": False}


def _span(body: str, start: int, end: int, method: MethodDecl) -> dict[str, Any]:
    line = method.original_body_line or method.location.start_line
    return {
        "start_line": line + body.count("\n", 0, start),
        "end_line": line + body.count("\n", 0, end),
        "start_column": start
        - body.rfind("\n", 0, start)
        + (method.original_body_column if "\n" not in body[:start] else 0),
        "end_column": end
        - body.rfind("\n", 0, end)
        + (method.original_body_column if "\n" not in body[:end] else 0),
        "span_kind": "source_operation" if method.original_body_line else "parsed_body",
    }


def _tree(body: str, method: MethodDecl) -> list[dict[str, Any]]:
    def scan(text: str, offset: int, parent: str, depth: int) -> list[dict[str, Any]]:
        if depth > 64:
            raise UnsupportedSyntax("Declarative nesting exceeds 64 levels")
        nodes = []
        cursor = 0
        for n, statement in enumerate(statements(text)):
            start = text.index(statement, cursor)
            cursor = start + len(statement)
            try:
                call = parse_call(statement)
            except UnsupportedSyntax:
                call = None
            kind = call.name if call and not call.receiver else "statement"
            identity = f"{parent}/{kind}[{n}]"
            node: dict[str, Any] = {
                "id": identity,
                "kind": kind,
                "source": statement,
                "arguments": call.args if call else [],
                "named_arguments": call.named if call else {},
                "children": [],
                "location": _span(body, offset + start, offset + cursor, method),
            }
            if call and call.body is not None:
                ts = tokens(statement)
                # The final brace closes the trailing closure, never a string or
                # a map in an argument. Skip complete argument groups first.
                i = 0
                while i < len(ts):
                    if ts[i].kind != "string" and ts[i].text in {"(", "["}:
                        i = closing(ts, i)
                    elif ts[i].kind != "string" and ts[i].text == "{":
                        break
                    i += 1
                if i < len(ts):
                    node["body"] = call.body
                    node["body_offset"] = offset + start + ts[i].end
                    # Capture unknown closures as source structure too. The
                    # directive visitor below does not interpret scripted bodies.
                    node["children"] = scan(call.body, node["body_offset"], identity, depth + 1)
            nodes.append(node)
        return nodes

    return scan(body, 0, "", 0)


def walk_nodes(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [child for node in nodes for child in [node, *walk_nodes(node["children"])]]


def _directive_nodes(nodes: list[dict[str, Any]], inside: bool = False) -> list[dict[str, Any]]:
    result = []
    for node in nodes:
        result.append(node)
        if not inside or node["kind"] in _SECTIONS - {"steps", "script"}:
            result.extend(_directive_nodes(node["children"], inside or node["kind"] == "pipeline"))
    return result


def analyze_declarative(
    index: LibraryIndex, owner: str, method: MethodDecl, image: str
) -> DeclarativePipeline | None:
    if len(index.methods.get((owner, method.name), [])) > 1:
        # Retain the existing overload blocker instead of emitting Python defs
        # that silently replace one another's structural models.
        return None
    body = method.original_body_text or method.body_text
    try:
        ts = tokens(body)
    except UnsupportedSyntax:
        return None
    if not any(
        t.kind != "string"
        and t.text == "pipeline"
        and ts[i + 1].text in {"{", "("}
        and (i == 0 or ts[i - 1].text not in {".", "?."})
        for i, t in enumerate(ts[:-1])
    ):
        return None
    # Respect source declarations, including inherited methods and vars calls.
    shadowed = {p.name for p in method.parameters} | {assignment(s)[0] for s in statements(body)}
    cls = index.classes.get(owner)
    if cls:
        shadowed.update(f.name for f in cls.fields if f.name in {"pipeline", "script", "container"})
    for name in {"pipeline", "script", "container"}:
        try:
            if index._find(owner, name) or name in index.vars_entrypoints:
                shadowed.add(name)
        except UnsupportedSyntax:
            return None
    if "pipeline" in shadowed:
        return None
    dependency_start = len(index.resolution_events)
    model = DeclarativePipeline(
        name=owner + "." + method.name,
        default_image=image,
        binding_profile=copy.deepcopy(index.binding_profile),
        source={
            "file": index.sources[owner].file_path,
            "method": method.name,
            "sha256": hashlib.sha256(body.encode()).hexdigest(),
            "body": body,
            "parameters": [
                {
                    "name": p.name,
                    "type": str(p.type_ref) if p.type_ref else None,
                    "default_expression": p.default_value,
                }
                for p in method.parameters
            ],
        },
    )
    try:
        model.structure = _tree(body, method)
    except UnsupportedSyntax as exc:
        model.diagnostics.append(
            {
                "message": str(exc),
                "reason_code": "declarative_structure",
                "location": _span(body, 0, len(body), method),
            }
        )
        model.structure = [{"id": "/unparsed", "kind": "unparsed", "source": body, "children": []}]
        return model
    if not any(n["kind"] == "pipeline" and "body" in n for n in walk_nodes(model.structure)):
        return None
    from tektonize.transformer.source_receivers import ReceiverResolver, SourceReceiver

    receivers: dict[str, SourceReceiver] = {}
    prefix = []
    for node in model.structure:
        if node["kind"] == "pipeline":
            break
        prefix.append(node["source"])
    # Complete execution analysis reports prerequisite failures; independent
    # stage bodies remain inspectable even when construction is unproven.
    with suppress(UnsupportedSyntax, ValueError, KeyError):
        _, receivers = ReceiverResolver(index, model.name).extract(";\n".join(prefix), owner)

    def diagnostic(node: dict[str, Any], message: str, reason: str) -> dict[str, Any]:
        item = {
            "node_id": node["id"],
            "message": message,
            "reason_code": reason,
            "location": node["location"],
        }
        model.diagnostics.append(item)
        return item

    directive_nodes = _directive_nodes(model.structure)
    parameter_nodes = {
        child["id"]
        for node in directive_nodes
        if node["kind"] == "parameters"
        for child in node["children"]
    }
    for node in directive_nodes:
        if node["id"] in parameter_nodes:
            continue
        kind = node["kind"]
        if kind == "parameters":
            for declaration in node["children"]:
                fields = {
                    k: _source_literal(v, index, owner)
                    for k, v in declaration["named_arguments"].items()
                }
                parameter_name = fields.get("name", {}).get("value")
                model.parameter_declarations.append(
                    {
                        "kind": declaration["kind"],
                        "name": parameter_name if isinstance(parameter_name, str) else None,
                        "type": _PARAMETER_TYPES.get(declaration["kind"]),
                        "fields": fields,
                        "source": declaration["source"],
                        "location": declaration["location"],
                    }
                )
                if not isinstance(parameter_name, str):
                    diagnostic(declaration, "Parameter name is unresolved", "parameter_declaration")
                elif declaration["kind"] not in _PARAMETER_TYPES:
                    diagnostic(
                        declaration,
                        "Parameter extension retained without assuming a value type",
                        "parameter_declaration",
                    )
                for key, value in fields.items():
                    if not value["resolved"]:
                        diagnostic(
                            declaration,
                            "Unresolved parameter " + key + ": " + value["expression"],
                            "parameter_expression_unresolved",
                        )
        if kind != "stage":
            if kind not in {"pipeline", "stages", "parameters", "steps", "script"}:
                diagnostic(
                    node,
                    "Retained source requires Declarative semantics: " + kind,
                    "declarative_semantics",
                )
            continue
        label = _literal(node["arguments"][0]) if len(node["arguments"]) == 1 else {}
        stage: dict[str, Any] = {
            "id": node["id"],
            "name": label.get("value"),
            "name_expression": node["arguments"],
            "location": node["location"],
            "status": "blocked",
            "blockers": [],
            "operations": [],
            "required_inputs": [],
            "requirements": [],
            "source_requirements": [],
            "task_name": task_name_for(node["id"], owner + "." + method.name),
        }
        model.stage_bodies.append(stage)
        steps = [c for c in node["children"] if c["kind"] == "steps"]
        if len(steps) != 1 or "body" not in steps[0]:
            stage["blockers"].append(
                diagnostic(
                    node,
                    "Stage requires exactly one steps body; nested stage graphs remain structural",
                    "stage_body_blocked",
                )
            )
            continue
        step = steps[0]
        try:
            code = step["body"]
            # Reuse lexical resolution and the bounded operation lowerer. This is
            # a synthetic body in the original owner, not a guessed service target.
            isolated = replace(
                method,
                body_text=code,
                original_body_text=code,
                original_body_line=step["location"]["start_line"],
            )
            ops = index._lower(owner, isolated, receivers=receivers)
            declared = {
                op.assign_to
                for op in walk_ops(ops)
                if getattr(op, "_declares", False) and getattr(op, "assign_to", "")
            }
            required = sorted(
                r
                for r in captured_refs(ops)
                if not r.startswith(("params.", "env.")) and r not in declared
            )
            occurrences: dict[str, int] = {}
            for op in walk_ops(ops):
                provenance = getattr(op, "provenance", {})
                if provenance.get("owning_method") == owner + "." + method.name:
                    statement = getattr(op, "_statement", "")
                    needle = [token.text for token in tokens(statement)]
                    matches = [
                        i
                        for i in range(len(ts) - len(needle) + 1)
                        if needle and [t.text for t in ts[i : i + len(needle)]] == needle
                    ]
                    local = [
                        n
                        for n, i in enumerate(matches)
                        if step["body_offset"]
                        <= ts[i].start
                        < step["body_offset"] + len(step["body"])
                    ]
                    occurrence = occurrences.get(statement, 0)
                    occurrences[statement] = occurrence + 1
                    if occurrence < len(local):
                        op.provenance = index.provenance(
                            owner, method, statement, local[occurrence]
                        )
                    else:
                        op.provenance = {
                            **provenance,
                            **step["location"],
                            "span_kind": "source_stage_body",
                        }
            from tektonize.tekton.binding_profile import apply_profile
            from tektonize.tekton.validation import validate_artifact
            from tektonize.transformer.artifact_builder import build_artifact

            artifact = build_artifact(
                ops_summary(ops),
                bindings={r: "$(params.input-" + str(i) + ")" for i, r in enumerate(required)},
                task_name=stage["task_name"],
                image=image,
            )
            if not isinstance(artifact, TaskDefinition):
                raise UnsupportedSyntax("Stage body expands to a graph; isolated Tasks only")
            stage["source_requirements"] = artifact.requirements
            artifact = apply_profile(artifact, index.binding_profile)
            validate_artifact(artifact)
            stage.update(
                status="supported",
                operations=ops_summary(ops),
                required_inputs=required,
                requirements=artifact.requirements,
            )
        except (UnsupportedSyntax, ValueError, KeyError) as exc:
            stage["blockers"].append(diagnostic(step, str(exc), "stage_body_blocked"))
    from tektonize.transformer.declarative_execution import analyze_execution

    analyze_execution(model, index, owner, method)
    if model.execution.get("status") == "supported":
        model.diagnostics = [
            d for d in model.diagnostics if d["reason_code"] != "declarative_semantics"
        ]
    for edge in index.resolution_events[dependency_start:]:
        if edge not in model.dependencies:
            model.dependencies.append(edge)
    for blocker in model.execution.get("blockers", []):
        model.dependencies.append(
            {"source": model.name, "status": "blocked", "kind": "execution", **blocker}
        )
    return model
