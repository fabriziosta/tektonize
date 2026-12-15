"""Execute bounded data helpers and mutations without filesystem or process effects."""

from __future__ import annotations

from typing import Any

from tektonize.transformer.value_expressions import evaluate_expression, plan_references


def capture_result(result: Any, values: dict[str, Any]) -> Any:
    """Capture escaping builder closures at scope exit, after local reassignments."""
    if isinstance(result, dict):
        if result.get("kind") == "closure":
            names = plan_references(result["plan"], set(result["parameters"]))
            return {
                **result,
                "captures": {
                    **{n: values[n] for n in names if n in values},
                    **result.get("captures", {}),
                },
            }
        copied = {key: capture_result(value, values) for key, value in result.items()}
        return result if all(copied[key] is value for key, value in result.items()) else copied
    if isinstance(result, list):
        copied_list = [capture_result(value, values) for value in result]
        return (
            result if all(a is b for a, b in zip(result, copied_list, strict=True)) else copied_list
        )
    return result


def evaluate_pure(
    plan: list[dict[str, Any]], inputs: dict[str, Any], *, capture_closures: bool = False
) -> Any:
    values = dict(inputs)
    remaining = 10000
    versions: dict[int, int] = {}
    pending: list[tuple[dict[str, Any], set[str]]] = []

    def capture(node: dict[str, Any]) -> dict[str, Any]:
        closure = {**node, "captures": {}}
        pending.append((closure, plan_references(node["plan"], set(node["parameters"]))))
        return closure

    def freeze(names: set[str]) -> None:
        for closure, unbound in pending:
            for name in unbound & names:
                if name in values:
                    closure["captures"][name] = values[name]
                    unbound.remove(name)

    class Returned(Exception):
        def __init__(self, value: Any) -> None:
            self.value = value

    def val(spec: dict[str, Any]) -> Any:
        expr = spec.get("expr")
        if expr is None:
            return spec["text"] if spec["is_literal"] else values[spec["text"]]
        return evaluate_expression(
            expr, values.__getitem__, invoke, capture if capture_closures else None, versions
        )

    def invoke(items: list[dict[str, Any]], arguments: dict[str, Any]) -> Any:
        saved = {key: values[key] for key in arguments if key in values}
        values.update(arguments)
        try:
            try:
                return scoped(items)
            except Returned as result:
                return result.value
        finally:
            freeze(set(arguments))
            for key in arguments:
                values.pop(key, None)
            values.update(saved)

    def scoped(items: list[dict[str, Any]]) -> Any:
        declarations = {
            op["assign_to"] for op in items if op.get("declares") and op.get("assign_to")
        }
        old = {key: values[key] for key in declarations if key in values}
        try:
            return run(items)
        finally:
            freeze(declarations)
            for key in declarations:
                values.pop(key, None)
            values.update(old)

    def run(items: list[dict[str, Any]]) -> Any:
        nonlocal remaining
        last: Any = None
        for op in items:
            remaining -= 1
            if remaining < 0:
                raise ValueError("Pure helper execution limit is 10000 operations")
            if op["op"] != "ScopeOp":
                raise ValueError("Effect in pure helper")
            kind, opts = op["kind"], op["values"]
            if kind == "return":
                raise Returned(val(opts["value"]))
            if kind == "assign":
                last = val(opts["value"])
            elif kind == "assert":
                if not val(opts["condition"]):
                    raise AssertionError(val(opts["message"]))
            elif kind == "if":
                last = scoped(
                    op["body"]
                    if val(opts["condition"])
                    else (op["branches"][0][1] if op["branches"] else [])
                )
            elif kind == "loop":
                collection = val(opts["iterable"])
                if not isinstance(collection, (list, dict)) or len(collection) > 1000:
                    raise ValueError("Loop requires at most 1000 list/map entries")
                names = [opts["variable"]] + (
                    [opts["value_variable"]] if opts.get("value_variable") else []
                )
                old = {key: values[key] for key in names if key in values}
                revision = versions.get(id(collection), 0)
                try:
                    for key in collection:
                        if isinstance(collection, dict):
                            values[names[0]] = (
                                key if len(names) == 2 else {"key": key, "value": collection[key]}
                            )
                            if len(names) == 2:
                                values[names[1]] = collection[key]
                        else:
                            if len(names) != 1:
                                raise ValueError("List each takes one argument")
                            values[names[0]] = key
                        last = scoped(op["body"])
                        if versions.get(id(collection), 0) != revision:
                            raise ValueError(
                                "Structural mutation during collection iteration is unsupported"
                            )
                        if opts.get("returns_iterable"):
                            freeze(set(names))
                finally:
                    freeze(set(names))
                    for key in names:
                        values.pop(key, None)
                    values.update(old)
                if opts.get("returns_iterable"):
                    last = collection
            elif kind == "bindings":
                old = dict(values)
                values.update({key: val(value) for key, value in opts.items()})
                try:
                    last = scoped(op["body"])
                except Returned as result:
                    last = result.value
                finally:
                    local_names = (
                        set(opts)
                        | set(op.get("local_names", []))
                        | {key for key in values if key.startswith("_wrapper_") and key not in old}
                    )
                    freeze(local_names)
                    for key in set(values) | set(old):
                        if key in local_names:
                            if key in old:
                                values[key] = old[key]
                            else:
                                values.pop(key, None)
            elif kind == "wrapper":
                try:
                    last = scoped(op["body"])
                except Returned as result:
                    if not opts.get("closure"):
                        raise
                    last = result.value
            else:
                raise ValueError("Unsupported pure helper operation: " + kind)
            if op.get("assign_to"):
                values[op["assign_to"]] = last
        return last

    try:
        return run(plan)
    except Returned as result:
        return result.value
    finally:
        freeze(set(values))
