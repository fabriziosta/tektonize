"""Build executable, unbound Tekton artifacts from serialized operation data."""

from __future__ import annotations

import copy
import hashlib
import inspect
import json
import posixpath
import re
from typing import Any

from tektonize.parser.operation_syntax import UnsupportedSyntax
from tektonize.tekton.pipeline_fragment import PipelineFragment, TaskRef, WhenCondition
from tektonize.tekton.task_definition import TaskDefinition, TaskStep
from tektonize.transformer.runtime_executor import execute_operations
from tektonize.transformer.value_expressions import (
    MUTATING_METHODS,
    evaluate_expression,
    expression_references,
)
from tektonize.transformer.value_transport import decode_values, encode_values

_INTERPOLATION = re.compile(r"(?<!\x00)\$(?:\{([^}]+)\}|([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*))")
_WORKSPACE = "$(workspaces.shared-workspace.path)"


def _name(text: str) -> str:
    name = re.sub(r"[^a-z0-9-]+", "-", text.lower()).strip("-") or "operation"
    return (
        name
        if len(name) <= 50
        else name[:39].rstrip("-") + "-" + hashlib.sha256(text.encode()).hexdigest()[:10]
    )


def _walk(ops: list[dict[str, Any]]) -> Any:
    for op in ops:
        yield op
        yield from _walk(op.get("body", []))
        for _, branch in op.get("branches", []):
            yield from _walk(branch)
        for node in _expression_nodes(
            {k: v for k, v in op.items() if k not in {"body", "branches"}}
        ):
            if node.get("kind") in {"invoke", "closure"}:
                yield from _walk(node.get("plan", []))


def _expression_nodes(obj: Any) -> Any:
    if isinstance(obj, dict):
        if "kind" in obj and "op" not in obj:
            yield obj
        for key, child in obj.items():
            if key != "plan":
                yield from _expression_nodes(child)
    elif isinstance(obj, (list, tuple)):
        for child in obj:
            yield from _expression_nodes(child)


def _mutates(ops: list[dict[str, Any]]) -> bool:
    return any(
        node.get("kind") == "set"
        or (
            node.get("kind") == "pure_call"
            and (
                node.get("name") in MUTATING_METHODS
                or (node.get("name") == "get" and len(node["args"]) == 2)
            )
        )
        for op in _walk(ops)
        for node in _expression_nodes(op)
    )


def _references(obj: Any) -> set[str]:
    if isinstance(obj, dict):
        if "is_literal" in obj:
            if obj.get("expr") is not None:
                return expression_references(obj["expr"])
            if not obj["is_literal"]:
                return {obj["text"]}
            if obj.get("interpolate"):
                return {m[1] or m[2] for m in _INTERPOLATION.finditer(obj["text"])}
            return set()
        return set().union(*(_references(v) for v in obj.values()))
    if isinstance(obj, (list, tuple)):
        return set().union(*(_references(v) for v in obj))
    return set()


def _resolve(name: str, bindings: dict[str, Any]) -> Any:
    if name in bindings:
        return bindings[name]
    if name.startswith("params."):
        return "$(params." + name[7:] + ")"
    if name.startswith("env."):
        return "${" + name[4:] + "}"
    raise UnsupportedSyntax(f"unresolved value: {name}")


def _value(spec: dict[str, Any], bindings: dict[str, Any]) -> str:
    if spec.get("expr") is not None:
        result = evaluate_expression(spec["expr"], lambda name: _resolve(name, bindings))
        return str(result) if not isinstance(result, bool) else str(result).lower()
    if not spec["is_literal"]:
        return str(_resolve(spec["text"], bindings))
    text = str(spec["text"])
    if spec.get("interpolate"):
        text = _INTERPOLATION.sub(lambda m: str(_resolve(m[1] or m[2], bindings)), text)
    return text.replace("\x00$", "$")


def _runtime(ops: list[dict[str, Any]]) -> bool:
    if any(
        node.get("kind")
        in {"pure_call", "cast", "type_test", "set", "invoke", "binary", "unary", "conditional"}
        for node in _expression_nodes(ops)
    ):
        return True
    return any(
        (op["op"] == "EnvScopeOp" and any(r.startswith("env.") for r in _references(op["env"])))
        or (
            op.get("kind") == "echo"
            and any(r.startswith("env.") for r in _references(op.get("values", {})))
        )
        or op["op"] == "FileOp"
        or op.get("return_stdout")
        or op.get("return_status")
        or op.get("kind")
        in {
            "if",
            "try",
            "return",
            "error",
            "assign",
            "assert",
            "loop",
            "retry",
            "timeout",
            "catch",
            "environment",
            "declarative_inputs",
            "declarative_lifecycle",
            "declarative_stage",
        }
        or (
            op["op"] == "EnvScopeOp"
            and any("+" in k or v.get("text") == "" for k, v in op["env"].items())
        )
        for op in _walk(ops)
    )


def _native_condition(op: dict[str, Any]) -> bool:
    values = op.get("values", {})
    left, right = values.get("left", {}), values.get("right", {})
    return (
        values.get("operator") in {"==", "!="}
        and str(left.get("text", "")).startswith("params.")
        and (right.get("expr") or {}).get("kind") == "literal"
        and isinstance(right["expr"].get("value"), str)
    )


def _graph(ops: list[dict[str, Any]]) -> bool:
    for op in ops:
        kind = op.get("kind")
        children = list(_walk(op.get("body", []))) + [
            child for _, branch in op.get("branches", []) for child in _walk(branch)
        ]
        parallel = any(child.get("kind") == "parallel" for child in children)
        if kind == "try" and op.get("values", {}).get("exception") and not parallel:
            continue
        if (
            kind in {"if", "loop", "catch"}
            and not parallel
            and (
                kind != "if"
                or not _native_condition(op)
                or any(child.get("assign_to") for child in children)
            )
        ):
            continue  # Keep typed control flow and joins inside one interpreter.
        if kind in {"retry", "timeout"} and not parallel:
            policies = [
                child for child in children if child.get("kind") in {"retry", "timeout", "stage"}
            ]
            if (
                any(
                    child.get("kind") == kind
                    or (kind == "timeout" and child.get("kind") == "retry")
                    for child in policies
                )
                or len([child for child in policies if child.get("kind") == "stage"]) > 1
            ):
                continue
        if kind in {"stage", "parallel", "retry", "timeout"}:
            return True
        if _graph(op.get("body", [])) or any(
            _graph(branch) for _, branch in op.get("branches", [])
        ):
            return True
    return False


def _caller_returns(items: list[dict[str, Any]]) -> bool:
    return any(
        op.get("kind") == "return"
        or (
            op.get("kind") != "bindings"
            and (
                _caller_returns(op.get("body", []))
                or any(_caller_returns(branch) for _, branch in op.get("branches", []))
            )
        )
        for op in items
    )


def _terminates(items: list[dict[str, Any]]) -> bool:
    if not items:
        return False
    last = items[-1]
    if last.get("kind") in {"return", "error"}:
        return True
    if last.get("kind") == "wrapper" and not last.get("values", {}).get("closure"):
        return _terminates(last.get("body", []))
    if last.get("kind") == "if":
        return (
            _terminates(last.get("body", []))
            and bool(last.get("branches"))
            and all(_terminates(branch) for _, branch in last["branches"])
        )
    return False


def _scope_after(items: list[dict[str, Any]], available: set[str]) -> set[str]:
    after = _validate_values(items, available)
    declarations = {
        item["assign_to"] for item in items if item.get("declares") and item.get("assign_to")
    }
    return (after - declarations) | (available & declarations)


def _validate_values(ops: list[dict[str, Any]], available: set[str]) -> set[str]:
    """Reject unbound and conditional-only producers before emitting live code."""
    known = set(available)
    for op in ops:
        own = {k: v for k, v in op.items() if k not in {"body", "branches"}}
        for node in _expression_nodes(own):
            if node.get("kind") == "call":
                raise UnsupportedSyntax("unresolved value call: " + node["source"])
            if node.get("kind") in {"invoke", "closure"}:
                if "plan" not in node:
                    raise UnsupportedSyntax("unresolved closure")
                plan = node["plan"]
                if any(
                    child.get("kind") in {"stage", "parallel", "container", "podTemplate"}
                    for child in _walk(plan)
                ):
                    raise UnsupportedSyntax("graph/image scope inside a value call is unsupported")
                _validate_values(plan, known | set(node.get("parameters", [])))
        for ref in _references(own):
            if (
                ref not in known
                and ref.split(".")[0] not in known
                and not ref.startswith(("params.", "env."))
            ):
                raise UnsupportedSyntax(f"unresolved producer: {ref}")
        inner = set(known)
        if op.get("kind") == "try" and op.get("values", {}).get("exception"):
            inner.add(op["values"]["exception"])
        if op.get("kind") == "bindings":
            inner.update(op["values"])
        if op.get("kind") == "loop":
            inner.update({op["values"]["variable"], op["values"].get("value_variable", "")})
        after = _scope_after(op.get("body", []), inner)
        branches = [_scope_after(branch, inner) for _, branch in op.get("branches", [])]
        if op.get("kind") == "if":
            reachable = [] if _terminates(op.get("body", [])) else [after]
            reachable.extend(
                result
                for (_, branch), result in zip(op.get("branches", []), branches, strict=True)
                if not _terminates(branch)
            )
            if not branches:
                reachable.append(inner)
            if reachable:
                known.update(set.intersection(*reachable))
        elif op.get("kind") == "declarative_stage" and "condition" in op.get("values", {}):
            # A skipped producer cannot introduce a downstream binding.
            pass
        elif op.get("kind") in {"declarative_stage", "declarative_lifecycle"}:
            known.update(after)
            for (condition, _), result in zip(op.get("branches", []), branches, strict=True):
                if condition in {"always", "cleanup"}:
                    known.update(result)
        elif op.get("kind") in {"parallel", "loop", "catch"}:
            # Shared mutable Groovy variables between parallel branches are ambiguous.
            pass
        elif op.get("kind") == "try" and any(name == "catch" for name, _ in op.get("branches", [])):
            known.update(
                set.intersection(after, *(branches or [inner])) - {op["values"]["exception"]}
            )
        elif op.get("kind") == "bindings":
            pass
        else:
            known.update(after)
            for result in branches:
                known.update(result)
        if op.get("assign_to"):
            known.add(op["assign_to"])
    return known


def _task(
    ops: list[dict[str, Any]],
    name: str,
    image: str,
    bindings: dict[str, Any],
    source_class: str,
    source_method: str,
    json_inputs: set[str] | None = None,
    exports: set[str] | None = None,
    workspace_inputs: set[str] | None = None,
    state_path: str = "",
) -> TaskDefinition:
    if any(op.get("kind") in {"catch", "declarative_inputs"} for op in _walk(ops)):
        bindings = {
            "currentBuild.result": None,
            "currentBuild.currentResult": "SUCCESS",
            "stage_result": "SUCCESS",
            **bindings,
        }
    _validate_values(ops, set(bindings))
    task = TaskDefinition(
        name=name,
        source_class=source_class,
        source_method=source_method,
        workspaces=[{"name": "shared-workspace"}],
    )
    params = sorted({ref[7:] for ref in _references(ops) if ref.startswith("params.")})
    params = sorted(
        set(params)
        | {
            name
            for ref in _references(ops)
            if ref in bindings and isinstance(bindings[ref], str)
            for name in re.findall(r"\$\(params\.([^)]+)\)", bindings[ref])
        }
    )
    task.params = [{"name": p, "type": "string"} for p in params]
    if state_path or _runtime(ops) or bool((workspace_inputs or set()) & _references(ops)):
        # A single interpreter retains lexical scopes, values, cleanup and failures.
        runtime_ops = copy.deepcopy(ops)
        selected_images: set[str] = set()

        def runtime_images(
            items: list[dict[str, Any]], current: str, containers: dict[str, str]
        ) -> None:
            for item in items:
                kind = item.get("kind")
                inner = dict(containers)
                selected = current
                if kind == "podTemplate":
                    inner.update(item["values"]["images"])
                if kind == "container":
                    logical = item["values"]["name"]
                    selected = inner.get(logical, "")
                    if not selected:
                        param = "container-image-" + _name(logical)
                        selected = "$(params." + param + ")"
                        requirement = {
                            "kind": "container_image",
                            "container": logical,
                            "param": param,
                        }
                        if requirement not in task.requirements:
                            task.params.append({"name": param, "type": "string"})
                            task.requirements.append(requirement)
                if (
                    not item.get("body")
                    and not item.get("branches")
                    and kind not in {"assign", "return"}
                ):
                    selected_images.add(selected)
                runtime_images(item.get("body", []), selected, inner)
                for _, branch in item.get("branches", []):
                    runtime_images(branch, selected, inner)
                for expression in _expression_nodes(
                    {k: v for k, v in item.items() if k not in {"body", "branches"}}
                ):
                    if expression.get("kind") in {"invoke", "closure"}:
                        runtime_images(expression.get("plan", []), selected, inner)

        runtime_images(ops, image, {})
        if len(selected_images) > 1:
            return _partition_task(
                ops,
                name,
                image,
                bindings,
                source_class,
                source_method,
                json_inputs,
                exports,
                workspace_inputs,
            )
        if selected_images:
            image = next(iter(selected_images))
        env: dict[str, str] = {"WORKSPACE": _WORKSPACE}
        inputs: dict[str, str] = {}
        concrete_inputs: dict[str, Any] = {}
        encoded_inputs: list[str] = []
        for ref in sorted(_references(ops)):
            if ref in bindings or ref.startswith("params."):
                key = "TEKTONIZE_INPUT_" + str(len(inputs))
                resolved = _resolve(ref, bindings)
                if ref not in (json_inputs or set()) and not isinstance(resolved, str):
                    concrete_inputs[ref] = resolved
                    continue
                inputs[ref] = key
                if ref in (json_inputs or set()):
                    encoded_inputs.append(ref)
                    env[key] = str(resolved)
                else:
                    env[key] = resolved
        if concrete_inputs:
            env["TEKTONIZE_TYPED_INPUTS"] = json.dumps(encode_values(concrete_inputs))
        for op in _walk(runtime_ops):
            if op["op"] == "CredentialScopeOp":
                for binding in op["bindings"]:
                    binding["env_names"] = {
                        v: "TEKTONIZE_SECRET_" + str(len(task.requirements)) + "_" + v
                        for v in binding["variables"].values()
                    }
                    task.requirements.append(
                        {"kind": "credential", **binding, "steps": [0], "runtime": True}
                    )
        assigned = {op["assign_to"] for op in _walk(ops) if op.get("assign_to")}
        if state_path:
            assigned.update(bindings)
        produced = sorted(assigned & (exports or set()) & _validate_values(ops, set(bindings)))

        def returns_value(items: list[dict[str, Any]]) -> bool:
            if not items:
                return False
            last = items[-1]
            if last.get("kind") in {"return", "assign"}:
                return True
            if last.get("kind") == "loop" and last["values"].get("returns_iterable"):
                return True
            if last["op"] == "ShellOp":
                return bool(last["return_stdout"] or last["return_status"])
            if last["op"] == "FileOp":
                return not last["kind"].startswith("write")
            return returns_value(last.get("body", []))

        if (
            exports is None
            and (returns_value(ops) or _caller_returns(ops))
            and "return_value" not in produced
        ):
            produced.append("return_value")
        json_results = {
            op["assign_to"]
            for op in _walk(ops)
            if op.get("kind") in {"readJSON", "readYaml"} and op.get("assign_to")
        }

        def json_return(items: list[dict[str, Any]]) -> bool:
            if not items:
                return False
            last = items[-1]
            if last.get("kind") in {"readJSON", "readYaml"}:
                return True
            if last.get("kind") == "return":
                return last["values"]["value"]["text"] in json_results
            return json_return(last.get("body", []))

        if json_return(ops):
            json_results.add("return_value")
        json_results.intersection_update(produced)
        if any(op.get("kind") == "catch" for op in _walk(ops)):
            produced.extend(["currentBuild.currentResult", "stage_result"])
            task.requirements.append(
                {
                    "kind": "status_policy",
                    "statuses": ["SUCCESS", "UNSTABLE", "FAILURE"],
                    "scope": "task",
                    "description": "Consume modeled Jenkins build and stage results; UNSTABLE has no native Tekton equivalent",
                }
            )
        bounded = {"currentBuild.currentResult", "stage_result"} | {
            op.get("assign_to")
            for op in _walk(ops)
            if op.get("return_status") or op.get("kind") == "fileExists"
        }
        bounded.update(
            op.get("assign_to")
            for op in _walk(ops)
            if op.get("kind") == "assign"
            and (op.get("values", {}).get("value", {}).get("expr") or {}).get("operator")
            in {"==", "!=", "<", "<=", ">", ">=", "!", "&&", "||"}
        )
        if ops and (ops[-1].get("return_status") or ops[-1].get("kind") == "fileExists"):
            bounded.add("return_value")
        json_results.update(
            (set(produced) & bounded) - {"currentBuild.currentResult", "stage_result"}
        )
        workspace_outputs = sorted(set(produced) - bounded)
        task.annotations["tektonize.dev/workspace-results"] = json.dumps(workspace_outputs)
        task.annotations["tektonize.dev/value-flow"] = json.dumps(
            [
                {
                    "name": key,
                    "transport": "workspace-json" if key in workspace_outputs else "result",
                    "scope": name,
                    "producer_ids": [
                        op.get("provenance", {}).get("operation_id", "")
                        for op in _walk(ops)
                        if op.get("assign_to") == key
                    ],
                    "consumed_downstream": key in (exports or set()),
                }
                for key in produced
            ],
            sort_keys=True,
        )
        task.annotations["tektonize.dev/json-results"] = json.dumps(sorted(json_results))
        # Result names are independent of Groovy identifier casing/underscores.
        result_names = {key: _name(key) + "-" + str(i) for i, key in enumerate(produced)}
        task.results = [{"name": result, "type": "string"} for result in result_names.values()]
        task.annotations["tektonize.dev/runtime-results"] = json.dumps(result_names)
        outputs = {key: "TEKTONIZE_RESULT_" + str(i) for i, key in enumerate(produced)}
        for key, env_key in outputs.items():
            env[env_key] = "$(results." + result_names[key] + ".path)"
        function = (
            inspect.getsource(decode_values)
            + "\n"
            + inspect.getsource(evaluate_expression)
            + "\n"
            + inspect.getsource(execute_operations)
        )
        source = (
            "#!/usr/bin/env python3\nfrom __future__ import annotations\nimport os, json\n"
            + function
        )
        if state_path:
            env["TEKTONIZE_STATE_PATH"] = state_path
        if workspace_outputs:
            env["TEKTONIZE_DATA_DIRECTORY"] = (
                _WORKSPACE + "/.tektonize-data/$(context.taskRun.uid)/" + name
            )
        source += (
            "\nexecute_operations("
            + repr(runtime_ops)
            + ", {k: json.load(open(os.environ[v], encoding='utf-8')) if k in "
            + repr(sorted(workspace_inputs or set()))
            + " else json.loads(os.environ[v]) if k in "
            + repr(encoded_inputs)
            + " else os.environ[v] for k, v in "
            + repr(inputs)
            + ".items()} | (decode_values(json.loads(os.environ['TEKTONIZE_TYPED_INPUTS'])) if "
            + repr(bool(concrete_inputs))
            + " else {}), {k: os.environ[v] for k, v in "
            + repr(outputs)
            + ".items()}, "
            + repr(sorted(json_results))
            + ", "
            + repr(workspace_outputs)
            + ", os.environ.get('TEKTONIZE_STATE_PATH', '')"
            + ")\n"
        )
        task.steps.append(TaskStep(name="operations", image=image, script=source, env=env))
        capabilities = ["python3"]
        if any(op.get("kind") in {"readYaml", "writeYaml"} for op in _walk(ops)):
            capabilities.append("PyYAML")
        task.requirements.append(
            {"kind": "runtime_capabilities", "image": image, "requires": capabilities}
        )
        return task

    def emit(
        items: list[dict[str, Any]],
        env: dict[str, str],
        directory: str,
        current_image: str,
        containers: dict[str, str],
        current_bindings: dict[str, Any],
    ) -> None:
        for op in items:
            kind = op["op"]
            if kind == "EnvScopeOp":
                emit(
                    op["body"],
                    {**env, **{k: _value(v, current_bindings) for k, v in op["env"].items()}},
                    directory,
                    current_image,
                    containers,
                    current_bindings,
                )
            elif kind == "DirScopeOp":
                emit(
                    op["body"],
                    env,
                    posixpath.join(directory, op["path"]),
                    current_image,
                    containers,
                    current_bindings,
                )
            elif kind == "CredentialScopeOp":
                start = len(task.steps)
                requirement_start = len(task.requirements)
                scoped_env = {
                    k: v
                    for k, v in env.items()
                    if all(k not in b["variables"].values() for b in op["bindings"])
                }
                emit(op["body"], scoped_env, directory, current_image, containers, current_bindings)
                requirements = [
                    {"kind": "credential", **binding, "steps": list(range(start, len(task.steps)))}
                    for binding in op["bindings"]
                ]
                task.requirements[requirement_start:requirement_start] = requirements
            elif kind == "ScopeOp" and op["kind"] in {
                "wrapper",
                "bindings",
                "podTemplate",
                "container",
            }:
                scope = op["kind"]
                extra = dict(current_bindings)
                images = dict(containers)
                selected = current_image
                if scope == "bindings":
                    extra.update(
                        {
                            k: (
                                evaluate_expression(
                                    v["expr"], lambda name: _resolve(name, current_bindings)
                                )
                                if v.get("expr") is not None
                                else _value(v, current_bindings)
                            )
                            for k, v in op["values"].items()
                        }
                    )
                if scope == "podTemplate":
                    images.update(op["values"]["images"])
                if scope == "container":
                    logical = op["values"]["name"]
                    selected = images.get(logical, "")
                    if not selected:
                        param = "container-image-" + _name(logical)
                        selected = "$(params." + param + ")"
                        task.params.append({"name": param, "type": "string"})
                        task.requirements.append(
                            {"kind": "container_image", "container": logical, "param": param}
                        )
                emit(op["body"], env, directory, selected, images, extra)
            else:
                if kind == "ShellOp":
                    script = _value(op["script"], current_bindings)
                elif kind == "SleepOp":
                    script = "sleep " + op["seconds"]
                elif kind == "ScopeOp" and op["kind"] == "echo":
                    script = "printf '%s\\n' \"$TEKTONIZE_MESSAGE\""
                    env = {
                        **env,
                        "TEKTONIZE_MESSAGE": _value(op["values"]["value"], current_bindings),
                    }
                else:
                    raise UnsupportedSyntax("unsupported task operation: " + str(op))
                task.steps.append(
                    TaskStep(
                        name="step-" + str(len(task.steps) + 1),
                        image=current_image,
                        script=script,
                        env=dict(env),
                        working_dir=directory,
                    )
                )

    emit(ops, {}, _WORKSPACE, image, {}, bindings)
    if not task.steps:
        raise UnsupportedSyntax("operation has no executable body")
    return task


def _partition_task(
    ops: list[dict[str, Any]],
    name: str,
    image: str,
    bindings: dict[str, Any],
    source_class: str,
    source_method: str,
    json_inputs: set[str] | None,
    exports: set[str] | None,
    workspace_inputs: set[str] | None,
) -> TaskDefinition:
    """Partition sequential image scopes; keep control/lifecycle boundaries intact."""
    if any(op.get("kind") == "catch" for op in _walk(ops)):
        raise UnsupportedSyntax("build-status handling across different images is unsupported")
    if _mutates(ops):
        raise UnsupportedSyntax(
            "mutable aliases across different images require identity-preserving transport"
        )
    parts: list[tuple[str, list[dict[str, Any]]]] = []

    def split(
        items: list[dict[str, Any]],
        selected: str,
        containers: dict[str, str],
        envelopes: list[dict[str, Any]],
    ) -> None:
        for op in items:
            kind = op.get("kind")
            if kind == "podTemplate":
                split(op["body"], selected, {**containers, **op["values"]["images"]}, envelopes)
            elif kind == "container":
                if op["values"]["name"] not in containers:
                    raise UnsupportedSyntax(
                        "multi-container partition requires source-known images"
                    )
                split(op["body"], containers[op["values"]["name"]], containers, envelopes)
            elif op["op"] in {"EnvScopeOp", "DirScopeOp", "CredentialScopeOp"}:
                # A dynamic environment expression must be evaluated once at entry.
                if op["op"] == "EnvScopeOp" and _references(op["env"]):
                    raise UnsupportedSyntax(
                        "dynamic environment across image boundaries is unsupported"
                    )
                split(op["body"], selected, containers, [*envelopes, op])
            else:
                if any(
                    child.get("kind") == "container" for child in _walk(op.get("body", []))
                ) or any(
                    child.get("kind") == "container"
                    for _, branch in op.get("branches", [])
                    for child in _walk(branch)
                ):
                    raise UnsupportedSyntax(
                        "control or wrapper scope across different images cannot preserve lifecycle semantics"
                    )
                wrapped = op
                for envelope in reversed(envelopes):
                    wrapped = {**envelope, "body": [wrapped]}
                if parts and parts[-1][0] == selected:
                    parts[-1][1].append(wrapped)
                else:
                    parts.append((selected, [wrapped]))

    split(ops, image, {}, [])
    if len(parts) < 2:
        raise UnsupportedSyntax("unrepresentable container partition")
    state_path = _WORKSPACE + "/.tektonize-data/$(context.taskRun.uid)/" + name + "/state.json"
    merged = TaskDefinition(
        name=name,
        source_class=source_class,
        source_method=source_method,
        workspaces=[{"name": "shared-workspace"}],
    )
    known = dict(bindings)
    if exports is None and _caller_returns(ops):
        exports = {"return_value"}
        known["return_value"] = None
    for index, (selected, items) in enumerate(parts):
        final = index == len(parts) - 1
        part = _task(
            items,
            name,
            selected,
            known,
            source_class,
            source_method,
            json_inputs,
            exports if final else set(),
            workspace_inputs,
            state_path,
        )
        for step in part.steps:
            step.name = "operations-" + str(len(merged.steps) + 1)
            merged.steps.append(step)
        for param in part.params:
            if param not in merged.params:
                merged.params.append(param)
        for requirement in part.requirements:
            if "steps" in requirement:
                requirement["steps"] = [index]
            merged.requirements.append(requirement)
        if final:
            merged.results = part.results
            merged.annotations = part.annotations
        known.update(
            {
                variable: None
                for variable in _validate_values(items, set(known))
                if variable not in known
            }
        )
    merged.annotations["tektonize.dev/state-transport"] = (
        "task-local workspace JSON; keyed by TaskRun UID; retained for the workspace lifetime"
    )
    return merged


def _expand_graph_loops(
    ops: list[dict[str, Any]], bindings: dict[str, Any]
) -> list[dict[str, Any]]:
    output = []
    for op in ops:
        if op.get("kind") == "loop" and any(
            child.get("kind") in {"stage", "parallel"} for child in _walk(op.get("body", []))
        ):
            expr = op["values"]["iterable"]["expr"]
            if expression_references(expr):
                raise UnsupportedSyntax("runtime-sized graph loop is unsupported")
            collection = evaluate_expression(expr, bindings.__getitem__)
            if not isinstance(collection, (list, dict)) or len(collection) > 1000:
                raise UnsupportedSyntax("graph expansion limit is 1000 list/map entries")
            for key in collection:
                values = {op["values"]["variable"]: key}
                if isinstance(collection, dict):
                    if op["values"].get("value_variable"):
                        values[op["values"]["value_variable"]] = collection[key]
                    else:
                        values[op["values"]["variable"]] = {"key": key, "value": collection[key]}
                body = copy.deepcopy(op["body"])

                def substitute(item: Any, values: dict[str, Any] = values) -> None:
                    if isinstance(item, dict):
                        if item.get("kind") == "ref" and item.get("name") in values:
                            replacement = {"kind": "literal", "value": values[item["name"]]}
                            item.clear()
                            item.update(replacement)
                        for child in item.values():
                            substitute(child)
                    elif isinstance(item, (list, tuple)):
                        for child in item:
                            substitute(child)

                substitute(body)
                output.extend(_expand_graph_loops(body, bindings))
                if len(list(_walk(output))) > 10000:
                    raise UnsupportedSyntax("expanded operation limit is 10000")
        else:
            op["body"] = _expand_graph_loops(op.get("body", []), bindings)
            op["branches"] = [
                (name, _expand_graph_loops(branch, bindings))
                for name, branch in op.get("branches", [])
            ]
            output.append(op)
        if len(list(_walk(output))) > 10000:
            raise UnsupportedSyntax("expanded operation limit is 10000")
    if len(list(_walk(output))) > 10000:
        raise UnsupportedSyntax("expanded operation limit is 10000")
    return output


def build_artifact(
    ops: list[dict[str, Any]],
    *,
    bindings: dict[str, Any],
    task_name: str,
    image: str,
    source_class: str = "",
    source_method: str = "",
) -> TaskDefinition | PipelineFragment:
    """Factories construct descriptions only; no subprocess or workspace IO occurs."""
    from tektonize.transformer.static_scopes import materialize_scopes

    ops = _expand_graph_loops(materialize_scopes(copy.deepcopy(ops)), bindings)
    if any(op.get("kind") == "declarative_inputs" for op in _walk(ops)):
        return _task(ops, task_name, image, bindings, source_class, source_method)
    if _mutates(ops):
        if any(op.get("kind") == "parallel" for op in _walk(ops)):
            raise UnsupportedSyntax("mutable aliases across parallel tasks are unsupported")
        return _task(ops, task_name, image, bindings, source_class, source_method)
    if _caller_returns(ops) and _graph(ops):
        if any(op.get("kind") == "parallel" for op in _walk(ops)):
            raise UnsupportedSyntax("caller return across parallel tasks is unsupported")
        return _task(ops, task_name, image, bindings, source_class, source_method)
    if not _graph(ops):
        return _task(ops, task_name, image, bindings, source_class, source_method)
    _validate_values(ops, set(bindings))
    fragment = PipelineFragment(
        name=task_name, workspaces=["shared-workspace"], source_class=source_class
    )
    fragment.required_params = sorted(
        {ref[7:] for ref in _references(ops) if ref.startswith("params.")}
    )
    available = dict(bindings)
    available_json: set[str] = set()
    available_workspace: set[str] = set()
    envelopes: list[dict[str, Any]] = []

    def add_task(
        items: list[dict[str, Any]],
        label: str,
        frontier: list[str],
        conditions: list[WhenCondition],
        retries: int,
        timeout: str,
        final: bool,
        extra_exports: set[str] | None = None,
    ) -> list[str]:
        name = _name(task_name + "-" + label) + "-" + str(len(fragment.task_definitions) + 1)
        for envelope in reversed(envelopes):
            items = [{**envelope, "body": items}]
        local_ids = {id(op) for op in _walk(items)}
        needed = set().union(
            *(
                _references({k: v for k, v in op.items() if k not in {"body", "branches"}})
                for op in _walk(ops)
                if id(op) not in local_ids
            )
        )
        task = _task(
            items,
            name,
            image,
            available,
            source_class,
            source_method,
            available_json,
            needed | (extra_exports or set()),
            available_workspace,
        )
        ref = TaskRef(
            name=name,
            task_ref=name,
            run_after=[] if final else list(frontier),
            when=list(conditions),
            retries=retries,
            timeout=timeout,
            workspaces=[{"name": "shared-workspace", "workspace": "shared-workspace"}],
        )
        for param in task.params:
            p = param["name"]
            if p not in fragment.required_params:
                fragment.required_params.append(p)
            ref.params[p] = "$(params." + p + ")"
        # Upstream result substitutions embedded in steps must instead cross the task parameter boundary.
        for key, val in available.items():
            if isinstance(val, str) and val.startswith("$(tasks.") and key in _references(items):
                pname = "input-" + _name(key)
                for step in task.steps:
                    step.script = step.script.replace(val, "$(params." + pname + ")")
                    step.env = {
                        k: v.replace(val, "$(params." + pname + ")") for k, v in step.env.items()
                    }
                task.params.append({"name": pname, "type": "string"})
                ref.params[pname] = val
        fragment.task_definitions.append(task)
        (fragment.finally_tasks if final else fragment.tasks).append(ref)
        result_names = json.loads(task.annotations.get("tektonize.dev/runtime-results", "{}"))
        available_workspace.difference_update(result_names)
        available_workspace.update(
            json.loads(task.annotations.get("tektonize.dev/workspace-results", "[]"))
        )
        available_json.difference_update(result_names)
        available_json.update(json.loads(task.annotations.get("tektonize.dev/json-results", "[]")))
        available.update(
            {
                key: "$(tasks." + name + ".results." + result + ")"
                for key, result in result_names.items()
            }
        )
        return [name]

    def wire(
        items: list[dict[str, Any]],
        frontier: list[str],
        label: str = "task",
        conditions: list[WhenCondition] | None = None,
        retries: int = 0,
        timeout: str = "",
        final: bool = False,
    ) -> list[str]:
        conditions = conditions or []
        if not _graph(items):
            return (
                add_task(items, label, frontier, conditions, retries, timeout, final)
                if items
                else frontier
            )
        if (retries or timeout) and len(items) > 1:
            raise UnsupportedSyntax("retry/timeout spanning multiple tasks cannot preserve scope")
        pending: list[dict[str, Any]] = []
        for op in items:
            kind = op.get("kind")
            if not _graph([op]):
                pending.append(op)
                continue
            if pending:
                frontier = add_task(pending, label, frontier, conditions, retries, timeout, final)
                pending = []
            if kind == "stage":
                frontier = wire(
                    op["body"],
                    frontier,
                    (
                        _value(op["values"]["name"], available)
                        if isinstance(op["values"]["name"], dict)
                        else op["values"]["name"]
                    ),
                    conditions,
                    retries,
                    timeout,
                    final,
                )
            elif kind == "parallel":
                if final:
                    raise UnsupportedSyntax("parallel cleanup ordering is not modeled")
                leaves = []
                saved = dict(available)
                saved_json = set(available_json)
                saved_workspace = set(available_workspace)
                for branch, body in op["branches"]:
                    available.clear()
                    available.update(saved)
                    available_json.clear()
                    available_json.update(saved_json)
                    available_workspace.clear()
                    available_workspace.update(saved_workspace)
                    leaves.extend(wire(body, frontier, branch, conditions, retries, timeout, final))
                available.clear()
                available.update(saved)
                available_json.clear()
                available_json.update(saved_json)
                available_workspace.clear()
                available_workspace.update(saved_workspace)
                frontier = leaves
            elif op["op"] in {"EnvScopeOp", "DirScopeOp", "CredentialScopeOp"} or kind in {
                "container",
                "podTemplate",
                "bindings",
            }:
                envelopes.append(op)
                try:
                    frontier = wire(
                        op["body"], frontier, label, conditions, retries, timeout, final
                    )
                finally:
                    envelopes.pop()
            elif kind in {"retry", "timeout"}:
                if (kind == "retry" and retries) or (kind == "timeout" and timeout):
                    raise UnsupportedSyntax(
                        "nested retry/timeout scope requires a separate boundary"
                    )
                if _graph(op["body"]) and (
                    len(op["body"]) != 1 or op["body"][0].get("kind") == "parallel"
                ):
                    raise UnsupportedSyntax("retry/timeout scope requires one task boundary")
                frontier = wire(
                    op["body"],
                    frontier,
                    label,
                    conditions,
                    op["values"]["attempts"] - 1 if kind == "retry" else retries,
                    op["values"]["duration"] if kind == "timeout" else timeout,
                    final,
                )
            elif kind == "if":
                saved_values = dict(available)
                saved_json = set(available_json)
                saved_workspace = set(available_workspace)
                if _native_condition(op) and not (
                    _references(op["values"]) & (available_json | available_workspace)
                ):
                    left = _value(op["values"]["left"], available)
                    right = _value(op["values"]["right"], available)
                    operator = "in" if op["values"]["operator"] == "==" else "notin"
                else:
                    key = "_predicate_" + str(len(fragment.task_definitions))
                    condition = copy.deepcopy(op["values"]["condition"])
                    condition["expr"] = {
                        "kind": "unary",
                        "operator": "!",
                        "value": {"kind": "unary", "operator": "!", "value": condition["expr"]},
                    }
                    predicate = {
                        "op": "ScopeOp",
                        "kind": "assign",
                        "values": {"value": condition},
                        "assign_to": key,
                    }
                    frontier = add_task(
                        [predicate],
                        label + "-predicate",
                        frontier,
                        conditions,
                        retries,
                        timeout,
                        final,
                        {key},
                    )
                    left, right, operator = str(available[key]), "true", "in"
                when = WhenCondition(input_value=left, operator=operator, values=[right])
                yes = wire(
                    op["body"], frontier, label, [*conditions, when], retries, timeout, final
                )
                available.clear()
                available.update(saved_values)
                available_json.clear()
                available_json.update(saved_json)
                available_workspace.clear()
                available_workspace.update(saved_workspace)
                no = list(frontier)
                if op["branches"]:
                    other = WhenCondition(
                        input_value=left,
                        operator="notin" if when.operator == "in" else "in",
                        values=[right],
                    )
                    no = wire(
                        op["branches"][0][1],
                        frontier,
                        label,
                        [*conditions, other],
                        retries,
                        timeout,
                        final,
                    )
                available.clear()
                available.update(saved_values)
                available_json.clear()
                available_json.update(saved_json)
                available_workspace.clear()
                available_workspace.update(saved_workspace)
                frontier = list(dict.fromkeys(yes + no))
            elif kind == "try":
                if len(items) != 1 or frontier or final:
                    raise UnsupportedSyntax("local cleanup cannot be promoted to pipeline finally")
                frontier = wire(op["body"], frontier, label, conditions, retries, timeout)
                cleanup = copy.deepcopy(op["branches"][0][1])
                if any(item.get("kind") == "parallel" for item in _walk(cleanup)):
                    raise UnsupportedSyntax("parallel cleanup ordering is not modeled")
                for item in _walk(cleanup):
                    if item.get("kind") == "stage":
                        item["kind"] = "wrapper"
                add_task(cleanup, "cleanup", [], [], 0, "", True)
            elif kind == "wrapper":
                frontier = wire(op["body"], frontier, label, conditions, retries, timeout, final)
            else:
                raise UnsupportedSyntax(
                    "scope across pipeline tasks is not yet representable: " + str(kind or op["op"])
                )
        if pending:
            frontier = add_task(pending, label, frontier, conditions, retries, timeout, final)
        return frontier

    wire(ops, [])
    return fragment
