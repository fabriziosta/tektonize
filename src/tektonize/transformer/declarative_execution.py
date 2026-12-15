"""Bounded sequential Declarative lowering; every unhandled directive blocks it.

One runtime owns the live values and ordered post actions. It deliberately does
not use result-dependent finally tasks, which could skip cleanup after a failed
producer. No Groovy code or external commands execute during analysis.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any

from tektonize.parser.operation_syntax import UnsupportedSyntax, statements
from tektonize.transformer.operations import (
    EnvScopeOp,
    ScopeOp,
    ScriptValue,
    captured_refs,
    ops_summary,
    task_name_for,
    value,
    walk_ops,
)
from tektonize.transformer.source_receivers import SourceReceiver

if TYPE_CHECKING:
    from tektonize.parser.ast_nodes import MethodDecl
    from tektonize.tekton.declarative_pipeline import DeclarativePipeline
    from tektonize.transformer.library_index import LibraryIndex


POST_ORDER = ("always", "aborted", "failure", "success", "unstable", "unsuccessful", "cleanup")


def analyze_execution(
    model: DeclarativePipeline, index: LibraryIndex, owner: str, method: MethodDecl
) -> None:
    """Collect independent blockers, then validate the complete producer/consumer flow."""
    blockers: list[dict[str, Any]] = []
    execution: dict[str, Any] = {
        "status": "blocked",
        "mode": "sequential-shared-state",
        "operations": [],
        "required_inputs": [],
        "blockers": blockers,
        "task_name": task_name_for(model.name, "declarative"),
    }
    model.execution = execution
    receivers: dict[str, SourceReceiver] = {}

    def block(node: dict[str, Any], message: str, details: Any = None) -> None:
        blockers.append(
            {
                "message": message,
                "node_id": node["id"],
                "location": node["location"],
                "reason_code": "declarative_execution_blocked",
                **({"dependencies": details} if details else {}),
            }
        )

    def lower(
        node: dict[str, Any], text: str | None = None, *, returning: bool = False
    ) -> list[Any]:
        code = node.get("body", "") if text is None else text
        try:
            isolated = replace(
                method,
                body_text=code,
                original_body_text=code,
                original_body_line=node["location"]["start_line"],
            )
            result = index._lower(owner, isolated, receivers=receivers)

            def escapes(items: list[Any]) -> bool:
                return any(
                    not (
                        isinstance(op, ScopeOp)
                        and (op.kind == "bindings" or op.values.get("closure"))
                    )
                    and (
                        getattr(op, "kind", "") == "return"
                        or escapes(getattr(op, "body", []))
                        or any(escapes(branch) for _, branch in getattr(op, "branches", []))
                    )
                    for op in items
                )

            if not returning and escapes(result):
                raise UnsupportedSyntax(
                    "Return outside a source helper or script closure requires lifecycle support"
                )
            # Pipeline-level return and graph policies need a separate lifecycle
            # contract. Returns inside value calls/source helpers remain scoped.
            for op in walk_ops(result):
                if isinstance(op, ScopeOp) and op.kind in {"parallel", "stage", "timeout"}:
                    raise UnsupportedSyntax("Unsupported lifecycle body scope: " + op.kind)
            return result
        except (UnsupportedSyntax, ValueError, KeyError) as exc:
            block(node, str(exc), getattr(exc, "blockers", []))
            return []

    def sections(node: dict[str, Any], allowed: set[str]) -> dict[str, dict[str, Any]]:
        found = {}
        for child in node["children"]:
            kind = child["kind"]
            if kind not in allowed:
                block(child, "Unsupported Declarative directive: " + kind)
            elif kind in found:
                block(child, "Duplicate Declarative directive: " + kind)
            else:
                found[kind] = child
                if kind != "agent" and (
                    "body" not in child or child["arguments"] or child["named_arguments"]
                ):
                    block(child, "Directive requires a body without arguments: " + kind)
        return found

    def posts(node: dict[str, Any] | None) -> list[tuple[str, list[Any]]]:
        if node is None:
            return []
        found = sections(node, set(POST_ORDER))
        return [(kind, lower(found[kind])) for kind in POST_ORDER if kind in found]

    def environment(node: dict[str, Any] | None, body: list[Any]) -> list[Any]:
        if node is None:
            return body
        from tektonize.transformer.operations import assignment

        values = {}
        for statement in statements(node["body"]):
            name, expression = assignment(statement)
            try:
                if not name or name in values:
                    raise UnsupportedSyntax("Environment requires unique NAME = value entries")
                spec = value(expression)
                # Dynamic environment setup can fail before the lifecycle body
                # starts; its fallback post semantics need a dedicated lowering.
                if (
                    not spec.expr
                    or spec.expr.get("kind") != "literal"
                    or not isinstance(spec.expr.get("value"), str)
                ):
                    raise UnsupportedSyntax(
                        "Computed Declarative environment requires initialization-failure support"
                    )
                values[name] = spec
            except UnsupportedSyntax as exc:
                block(node, str(exc))
        return [EnvScopeOp(env=values, body=body)]

    roots = [n for n in model.structure if n["kind"] == "pipeline"]
    if len(roots) != 1:
        block(model.structure[0], "Execution requires one top-level pipeline block")
        return
    root = roots[0]
    if root["arguments"] or root["named_arguments"]:
        block(root, "pipeline requires a body without arguments")
    position = model.structure.index(root)
    if model.structure[position + 1 :]:
        block(model.structure[position + 1], "Statements after pipeline require lifecycle support")
    preamble = []
    from tektonize.transformer.source_receivers import ReceiverResolver

    preamble_text = ";\n".join(node["source"] for node in model.structure[:position])
    try:
        preamble_text, receivers = ReceiverResolver(index, model.name).extract(preamble_text, owner)
        if preamble_text:
            preamble = lower(model.structure[0], preamble_text)
    except (UnsupportedSyntax, ValueError, KeyError) as exc:
        block(model.structure[0], str(exc), getattr(exc, "blockers", []))
    top = sections(root, {"agent", "parameters", "stages", "post", "environment"})
    agent = top.get("agent")
    if agent and (agent["arguments"] != ["any"] or "body" in agent or agent["named_arguments"]):
        block(agent, "Agent configuration requires an explicit execution adapter")
    declarations = {}
    for param in model.parameter_declarations:
        if not param.get("name") or param["type"] not in {"string", "boolean", "text", "choice"}:
            block(top.get("parameters", root), "Parameter extension requires an input adapter")
        elif param["name"] in declarations:
            block(top.get("parameters", root), "Duplicate parameter: " + param["name"])
        else:
            declarations[param["name"]] = param["type"]
    stages = []
    stage_section = top.get("stages")
    if stage_section is None or not stage_section["children"]:
        block(root, "Pipeline requires sequential stages")
    for stage in stage_section["children"] if stage_section else []:
        if stage["kind"] != "stage" or "body" not in stage:
            block(stage, "Only sequential stage blocks are executable")
            continue
        from tektonize.transformer.declarative import _literal

        label = _literal(stage["arguments"][0]) if len(stage["arguments"]) == 1 else {}
        if not isinstance(label.get("value"), str) or stage["named_arguments"]:
            block(stage, "Stage name must be a source-known string")
        parts = sections(stage, {"steps", "post", "when", "environment"})
        opts: dict[str, Any] = {"id": stage["id"], "name": label.get("value", "")}
        guard = parts.get("when")
        if guard:
            conditions = sections(guard, {"expression"})
            expression = conditions.get("expression")
            if expression is None:
                block(guard, "when requires one supported expression block")
            else:
                condition_ops = lower(expression, returning=True)
                opts["condition"] = ScriptValue(
                    "", expr={"kind": "invoke", "plan": ops_summary(condition_ops)}
                )
        steps = parts.get("steps")
        if steps is None:
            block(stage, "Stage requires one steps body")
        stage_op = ScopeOp(
            "declarative_stage",
            body=lower(steps) if steps else [],
            values=opts,
            branches=posts(parts.get("post")),
        )
        # The guard runs before stage environment, as in Declarative. Place the
        # environment around the body AND post, inside the guarded stage.
        if parts.get("environment"):
            stage_op.body = environment(
                parts["environment"],
                [
                    ScopeOp(
                        "declarative_lifecycle",
                        body=stage_op.body,
                        branches=stage_op.branches,
                        values={"stage": True},
                    )
                ],
            )
            stage_op.branches = []
        stages.append(stage_op)
    pipeline = ScopeOp("declarative_lifecycle", body=stages, branches=posts(top.get("post")))
    ops = [
        ScopeOp(
            "declarative_inputs",
            values={name: value("params." + name) for name in declarations},
            body=[*preamble, *environment(top.get("environment"), [pipeline])],
        ),
    ]
    # Serialize declared types separately from value expressions; no source
    # defaults become runtime values. Tekton transports Boolean params as strings.
    serialized = ops_summary(ops)
    serialized[-1]["parameter_types"] = declarations
    declared = {
        op.assign_to
        for op in walk_ops(ops)
        if getattr(op, "_declares", False) and getattr(op, "assign_to", "")
    }
    parameters = {p.name for p in method.parameters}
    required = sorted(
        r
        for r in captured_refs(ops)
        if not r.startswith(("params.", "env.", "currentBuild."))
        and r != "stage_result"
        and r not in declared
        and (r.split(".", 1)[0] in parameters or r.startswith(("this.", "self.")))
    )
    execution.update(operations=serialized, required_inputs=required)
    if blockers:
        return
    # Preflight does not require actual job inputs, but rejects invalid joins and
    # cleanup reads of values that may never have been initialized.
    execution["status"] = "supported"
    try:
        from tektonize.tekton.binding_profile import apply_profile
        from tektonize.tekton.validation import validate_artifact

        artifact = model.build(
            inputs={r: "$(params.input-" + str(i) + ")" for i, r in enumerate(required)},
            binding_profile={},
        )
        execution["source_requirements"] = artifact.requirements
        bound_artifact = apply_profile(artifact, index.binding_profile)
        validate_artifact(bound_artifact)
        execution["requirements"] = bound_artifact.requirements
    except (UnsupportedSyntax, ValueError, KeyError, NotImplementedError) as exc:
        block(root, str(exc))
        execution["status"] = "blocked"
