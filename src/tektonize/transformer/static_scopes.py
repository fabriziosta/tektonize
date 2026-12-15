"""Materialize finite credential and parallel builders from source data only.

Task parameters, runtime IO, environment and controller values are never inputs to
this pass. The same bounded helper interpreter evaluates source-known builders.
"""

from __future__ import annotations

import copy
import re
from typing import Any

from tektonize.parser.operation_syntax import UnsupportedSyntax
from tektonize.transformer.pure_executor import capture_result, evaluate_pure
from tektonize.transformer.value_expressions import evaluate_expression


def _binding(descriptor: Any) -> dict[str, Any]:
    if not isinstance(descriptor, dict) or "__credential__" not in descriptor:
        raise UnsupportedSyntax("credential builder must return explicit binding descriptors")
    kind, fields = descriptor["__credential__"], descriptor["fields"]
    required = {
        "string": {"variable"},
        "file": {"variable"},
        "usernamePassword": {"usernameVariable", "passwordVariable"},
        "sshUserPrivateKey": {"keyFileVariable"},
    }.get(kind)
    roles = set(fields) - {"credentialsId"}
    optional = {"usernameVariable", "passphraseVariable"} if kind == "sshUserPrivateKey" else set()
    if (
        required is None
        or "credentialsId" not in fields
        or not required <= roles
        or roles - required - optional
    ):
        raise UnsupportedSyntax("incomplete credential variables")
    if not all(isinstance(v, str) for v in fields.values()) or not fields["credentialsId"]:
        raise UnsupportedSyntax("credential identifiers and variables must be source-known strings")
    if any(not re.fullmatch(r"[A-Za-z_]\w*", fields[role]) for role in roles):
        raise UnsupportedSyntax("invalid credential variable")
    return {
        "credential_id": fields["credentialsId"],
        "binding_kind": kind,
        "variables": {role: fields[role] for role in sorted(roles)},
    }


def _descriptor(value: Any, seen: set[int] | None = None) -> bool:
    seen = set(seen or ())
    if isinstance(value, (list, dict)):
        if id(value) in seen:
            return False
        seen.add(id(value))
    if isinstance(value, dict):
        return (
            value.get("kind") == "closure"
            or "__credential__" in value
            or any(_descriptor(v, seen) for v in value.values())
        )
    return isinstance(value, list) and any(_descriptor(v, seen) for v in value)


def materialize_scopes(ops: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def visit(items: list[dict[str, Any]], known: dict[str, Any]) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        structural: set[str] = set()
        evaluated: set[int] = set()

        def evaluate(spec: dict[str, Any]) -> Any:
            return evaluate_expression(
                spec["expr"],
                known.__getitem__,
                lambda plan, arguments: evaluate_pure(
                    plan, {**known, **arguments}, capture_closures=True
                ),
            )

        for op in items:
            kind = op.get("kind")
            if kind in {"static_parallel", "static_credentials"}:
                previous = copy.deepcopy(known)
                try:
                    entries = evaluate(op["values"]["entries"])
                except (ValueError, KeyError, TypeError) as exc:
                    raise UnsupportedSyntax(
                        "scope builder must be source-known: " + str(exc)
                    ) from exc
                if known != previous:
                    raise UnsupportedSyntax("scope builder mutates external data")
                if kind == "static_credentials":
                    if not isinstance(entries, list) or len(entries) > 1000:
                        raise UnsupportedSyntax("credential builder requires at most 1000 bindings")
                    op = {
                        "op": "CredentialScopeOp",
                        "bindings": [_binding(e) for e in entries],
                        "body": op["body"],
                        "location": op["location"],
                        "provenance": op.get("provenance", {}),
                    }
                else:
                    if (
                        not isinstance(entries, dict)
                        or not entries
                        or len(entries) > 1000
                        or "failFast" in entries
                    ):
                        raise UnsupportedSyntax(
                            "parallel builder requires a finite named closure map without failFast"
                        )
                    branches = []
                    for name, closure in entries.items():
                        if (
                            not isinstance(name, str)
                            or not isinstance(closure, dict)
                            or closure.get("kind") != "closure"
                        ):
                            raise UnsupportedSyntax(
                                "parallel builder requires named source closures"
                            )
                        captures = capture_result(closure, known).get("captures", {})
                        body = [
                            {
                                "op": "ScopeOp",
                                "kind": "bindings",
                                "assign_to": "",
                                "branches": [],
                                "values": {
                                    k: {
                                        "text": "",
                                        "is_literal": True,
                                        "expr": {"kind": "literal", "value": v},
                                    }
                                    for k, v in captures.items()
                                },
                                "body": copy.deepcopy(closure["plan"]),
                            }
                        ]
                        branches.append((name, body))
                    op = {**op, "kind": "parallel", "values": {}, "branches": branches}
            elif kind == "assign" or op.get("assign_to"):
                previous = copy.deepcopy(known)
                try:
                    computed = (
                        evaluate(op["values"]["value"])
                        if kind == "assign"
                        else evaluate_pure([op], known, capture_closures=True)
                    )
                except (ValueError, KeyError, TypeError, AssertionError):
                    # Unknown calls may mutate any alias in the source scope.
                    known.clear()
                else:
                    changed = {
                        key for key in previous if key in known and previous[key] != known[key]
                    }
                    structural.update(key for key in changed if _descriptor(known[key]))
                    if op.get("assign_to"):
                        known[op["assign_to"]] = computed
                        evaluated.add(id(op))
                        if _descriptor(computed):
                            structural.add(op["assign_to"])
                    if _descriptor(computed) or changed & structural:
                        if changed - structural:
                            raise UnsupportedSyntax(
                                "scope builder mutates external data: "
                                + ", ".join(sorted(changed - structural))
                            )
                        # Descriptors have no runtime meaning. Any non-structural use is
                        # rejected later as an unresolved producer.
                        continue
            else:
                # Preserve constants across effects that cannot write source locals.
                if op["op"] == "ScopeOp" or op.get("assign_to"):
                    known.clear()
            inner = copy.deepcopy(known)
            if op.get("kind") == "bindings":
                for name, spec in op["values"].items():
                    try:
                        inner[name] = evaluate(spec)
                    except (ValueError, KeyError, TypeError):
                        inner.pop(name, None)
            op["body"] = visit(op.get("body", []), inner)
            op["branches"] = [
                (name, visit(body, copy.deepcopy(known))) for name, body in op.get("branches", [])
            ]
            result.append(op)
        return [
            op for op in result if not (id(op) in evaluated and op.get("assign_to") in structural)
        ]

    return visit(ops, {})
