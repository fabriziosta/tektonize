"""Source-based library resolution with bounded recursion and lexical bindings."""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tektonize.parser.ast_nodes import ClassDecl, GroovySourceFile, MethodDecl
from tektonize.parser.operation_syntax import (
    Call,
    UnsupportedSyntax,
    parse_call,
    statements,
    tokens,
)
from tektonize.transformer.operations import (
    ScopeOp,
    ScriptValue,
    ShellOp,
    UnresolvedOp,
    assignment,
    closure_parameters,
    lower_body,
    lower_statement,
    operation_refs,
    ops_summary,
    value,
    walk_ops,
)
from tektonize.transformer.source_receivers import ReceiverResolver, SourceReceiver


@dataclass
class MethodSummary:
    class_name: str
    method_name: str
    file_path: str = ""
    ops: list[Any] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)
    invokes_closure: bool = False
    forwards_to_sh: bool = False


@dataclass
class LibraryIndex:
    classes: dict[str, ClassDecl] = field(default_factory=dict)
    methods: dict[tuple[str, str], list[MethodDecl]] = field(default_factory=dict)
    sources: dict[str, GroovySourceFile] = field(default_factory=dict)
    vars_entrypoints: dict[str, MethodDecl] = field(default_factory=dict)
    analyses: dict[int, list[Any] | None] = field(default_factory=dict)
    pure_analyses: dict[int, list[Any]] = field(default_factory=dict)
    errors: dict[int, str] = field(default_factory=dict)
    requirements: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    blockers: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    binding_profile: dict[str, Any] = field(default_factory=dict)
    source_requirements: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    instance_values: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    declarative: dict[int, Any] = field(default_factory=dict)
    resolution_events: list[dict[str, Any]] = field(default_factory=list)
    _serial: int = 0

    def add_source(self, source: GroovySourceFile) -> None:
        for cls in source.classes:
            owner = source.package + "." + cls.name if source.package else cls.name
            if isinstance(cls, ClassDecl):
                self.classes[owner] = cls
            self.sources[owner] = source
            for method in cls.methods:
                self.methods.setdefault((owner, method.name), []).append(method)
        owner = "vars:" + Path(source.file_path).stem
        self.sources[owner] = source
        for method in source.top_level_methods:
            self.methods.setdefault((owner, method.name), []).append(method)
            if method.name == "call":
                self.vars_entrypoints[Path(source.file_path).stem] = method

    def class_name(self, name: str, owner: str = "") -> str:
        if name in self.classes:
            return name
        source = self.sources.get(owner)
        if source:
            imported = [
                i.path for i in source.imports if (i.alias or i.path.rsplit(".", 1)[-1]) == name
            ]
            imported += [i.path[:-1] + name for i in source.imports if i.is_wildcard]
            imported += [source.package + "." + name]
            matches = [n for n in imported if n in self.classes]
            if len(set(matches)) == 1:
                return matches[0]
        matches = [n for n in self.classes if n.rsplit(".", 1)[-1] == name]
        if len(matches) == 1:
            return matches[0]
        raise UnsupportedSyntax("unknown or ambiguous library class: " + name)

    def _find(
        self, owner: str, name: str, seen: frozenset[str] = frozenset()
    ) -> tuple[str, list[MethodDecl]] | None:
        if owner in seen:
            raise UnsupportedSyntax("inheritance cycle: " + owner)
        if (owner, name) in self.methods:
            return owner, self.methods[owner, name]
        cls = self.classes.get(owner)
        if cls and cls.extends:
            try:
                parent = self.class_name(cls.extends, owner)
            except UnsupportedSyntax:
                return None
            return self._find(parent, name, seen | {owner})
        return None

    def _target(self, owner: str, call: Call) -> tuple[str, list[MethodDecl]] | None:
        receiver = call.receiver
        if receiver in {"", "this", "self"}:
            local = self._find(owner, call.name)
            if local:
                return local
            if not receiver and call.name in self.vars_entrypoints:
                key = "vars:" + call.name
                return key, [self.vars_entrypoints[call.name]]
            return None
        cls = self.classes.get(owner)
        if receiver == "super" and cls and cls.extends:
            return self._find(self.class_name(cls.extends, owner), call.name)
        if receiver in {"script", "this.script", "self.script"}:
            return None
        field_name = receiver.removeprefix("this.").removeprefix("self.")
        if cls:
            fields = [f for f in cls.fields if f.name == field_name and f.type_ref]
            if fields:
                field = fields[0]
                initializer = field.default_value or ""
                if "final" not in field.modifiers:
                    raise UnsupportedSyntax(
                        "mutable/injected receiver has no proven target: " + receiver
                    )
                if not initializer:
                    assigned = []
                    for constructor in cls.constructors:
                        matches = re.findall(
                            r"(?:this\.)?"
                            + re.escape(field_name)
                            + r"\s*=\s*(new\s+[A-Za-z_]\w*\s*\([^)]*\))",
                            constructor.original_body_text or constructor.body_text,
                        )
                        if len(matches) != 1:
                            raise UnsupportedSyntax(
                                "constructor receiver is not source-known: " + receiver
                            )
                        assigned.extend(matches)
                    if assigned and len(set(assigned)) == 1:
                        initializer = assigned[0]
                created = (
                    parse_call(initializer.removeprefix("new "))
                    if initializer.startswith("new ")
                    else None
                )
                if not created or created.receiver or created.named or created.body:
                    raise UnsupportedSyntax(
                        "receiver requires a proven source constructor: " + receiver
                    )
                target_owner = self.class_name(created.name, owner)
                target_class = self.classes[target_owner]
                from tektonize.transformer.value_expressions import evaluate_expression

                state: dict[str, Any] = {}
                for member in target_class.fields:
                    if member.default_value:
                        state[member.name] = evaluate_expression(
                            value(member.default_value).expr or {}, state.__getitem__
                        )
                if target_class.constructors:
                    constructors = [
                        constructor
                        for constructor in target_class.constructors
                        if sum(param.default_value is None for param in constructor.parameters)
                        <= len(created.args)
                        <= len(constructor.parameters)
                    ]
                    if len(constructors) != 1:
                        raise UnsupportedSyntax("ambiguous constructor")
                    constructor = constructors[0]
                    arguments: dict[str, Any] = {}
                    for position, param in enumerate(constructor.parameters):
                        argument = (
                            created.args[position]
                            if position < len(created.args)
                            else param.default_value
                        )
                        arguments[param.name] = evaluate_expression(
                            value(argument or "null").expr or {}, arguments.__getitem__
                        )
                    for statement in statements(
                        constructor.original_body_text or constructor.body_text
                    ):
                        assignment_match = re.fullmatch(
                            r"(?:this\.)?([A-Za-z_]\w*)\s*=\s*(.+)", statement, re.DOTALL
                        )
                        if not assignment_match or assignment_match[1] not in {
                            field.name for field in target_class.fields
                        }:
                            raise UnsupportedSyntax(
                                "receiver constructor effects are unsupported: " + receiver
                            )
                        state[assignment_match[1]] = evaluate_expression(
                            value(assignment_match[2]).expr or {}, arguments.__getitem__
                        )
                elif created.args:
                    raise UnsupportedSyntax("constructor arguments have no source declaration")
                self.instance_values[owner, receiver] = state
                return self._find(target_owner, call.name)
        # Only static calls may use a class-name receiver.
        try:
            target = self._find(self.class_name(receiver, owner), call.name)
        except UnsupportedSyntax:
            return None
        if target and all("static" in m.modifiers for m in target[1]):
            return target
        return None

    def _lower(
        self,
        owner: str,
        method: MethodDecl,
        stack: tuple[int, ...] = (),
        closures: dict[str, list[Any]] | None = None,
        receivers: dict[str, SourceReceiver] | None = None,
        instance: SourceReceiver | None = None,
    ) -> list[Any]:
        if (
            "abstract" in method.modifiers
            or not (method.original_body_text or method.body_text).strip()
        ):
            raise UnsupportedSyntax("unimplemented wrapper: " + owner + "." + method.name)
        if id(method) in stack:
            raise UnsupportedSyntax("wrapper_cycle: " + owner + "." + method.name)
        if len(stack) >= 12:
            raise UnsupportedSyntax("wrapper_depth: analysis limit reached")
        stack = (*stack, id(method))
        closures = closures or {}
        source_body = method.original_body_text or method.body_text
        receiver_resolver = ReceiverResolver(self, owner + "." + method.name)
        source_body, local_receivers = receiver_resolver.extract(source_body, owner, receivers)
        aliases: dict[str, str] = {}
        cls = self.classes.get(owner)
        if cls and cls.constructors:
            for field in cls.fields:
                if "final" in field.modifiers and all(
                    re.search(
                        r"(?:this\.)?" + re.escape(field.name) + r"\s*=\s*context\.script\b",
                        constructor.original_body_text or constructor.body_text,
                    )
                    for constructor in cls.constructors
                ):
                    aliases[field.name] = "script"
        # A context.script access is the explicit script bridge used by this library API.
        # Arbitrary object aliases and parameter calls are never granted Jenkins dispatch.
        rewritten = []
        local_names = set()
        for statement in statements(source_body):
            target_name, expression = assignment(statement)
            resolved_alias = aliases.get(expression, expression)
            for alias, receiver in aliases.items():
                if expression in {alias + ".env", alias + ".params"}:
                    resolved_alias = receiver + expression[len(alias) :]
            if target_name:
                local_names.add(target_name)
            if target_name and resolved_alias in {
                "context.script",
                "this.script",
                "self.script",
                "script.env",
                "script.params",
            }:
                aliases[target_name] = {
                    "context.script": "script",
                    "this.script": "script",
                    "self.script": "script",
                    "script.env": "env",
                    "script.params": "params",
                }[resolved_alias]
                continue
            if target_name in aliases:
                raise UnsupportedSyntax("script alias reassignment: " + target_name)
            rewritten.append(statement)
        source_body = ";\n".join(rewritten)
        # Rewrite identifier tokens only, preserving literal shell text.
        for token in reversed(tokens(source_body)):
            if token.kind != "string" and token.text in aliases:
                source_body = (
                    source_body[: token.start] + aliases[token.text] + source_body[token.end :]
                )

        def closure_body(text: str) -> list[Any]:
            body = lower_body(text, resolver=resolve, strict=True) or []
            occurrences: dict[str, int] = {}
            for operation in walk_ops(body):
                if hasattr(operation, "provenance"):
                    continue
                statement = getattr(operation, "_statement", "")
                occurrence = occurrences.get(statement, 0)
                occurrences[statement] = occurrence + 1
                operation.provenance = self.provenance(owner, method, statement, occurrence)
            return body

        def resolve(call: Call) -> list[Any] | None:
            from tektonize.transformer.value_expressions import VALUE_METHODS, VALUE_TYPES

            root = call.receiver.removeprefix("this.").removeprefix("self.")
            if call.name in VALUE_METHODS and call.receiver:
                declared = next((p for p in method.parameters if p.name == root), None)
                member = next((f for f in cls.fields if f.name == root), None) if cls else None
                typed = declared or member
                if typed and str(typed.type_ref).split("<")[0] in VALUE_TYPES - {"Object"}:
                    return None
                if typed and str(typed.type_ref) in {"Object", "def"}:
                    raise UnsupportedSyntax(
                        "value method requires a data receiver: " + call.receiver
                    )
                if root in local_names and not member:
                    return None
            closure_name = call.receiver if call.name == "call" else call.name
            if closure_name in closures:
                if call.args or call.named or call.body is not None:
                    raise UnsupportedSyntax("closure arguments are unsupported")
                return [
                    ScopeOp(
                        "wrapper",
                        body=copy.deepcopy(closures[closure_name]),
                        values={"closure": True, "caller_closure": True},
                    )
                ]
            if not call.receiver and (
                any(p.name == call.name for p in method.parameters) or call.name in local_names
            ):
                raise UnsupportedSyntax("dynamic parameter call: " + call.name)
            receiver_instance = None
            receiver_root = call.receiver.split(".", 1)[0]
            receiver_context = dict(local_receivers)
            if instance:
                receiver_context.update({"this": instance, "self": instance})
                receiver_context.update(
                    {
                        key: receiver_resolver.field(instance, key)
                        for key, val in instance.fields.items()
                        if isinstance(val, SourceReceiver)
                        and receiver_resolver.stable(instance.owner, key)
                    }
                )
            if call.receiver and receiver_root in receiver_context:
                resolved_receiver = receiver_resolver.expression(
                    call.receiver, owner, receiver_context
                )
                if not isinstance(resolved_receiver, SourceReceiver):
                    raise UnsupportedSyntax(
                        "Method receiver is not a proven source object: " + call.receiver
                    )
                receiver_instance = resolved_receiver
                target = self._find(receiver_instance.owner, call.name)
                if target is None:
                    raise UnsupportedSyntax(
                        "Source receiver has no method: "
                        + receiver_instance.owner
                        + "."
                        + call.name
                    )
            elif instance and not call.receiver and self._find(instance.owner, call.name):
                # Inherited methods retain virtual dispatch on their concrete
                # source receiver; the declaring class alone cannot pick a body.
                receiver_instance = instance
                target = self._find(instance.owner, call.name)
            else:
                target = self._target(owner, call)
            if target is None:
                return None
            target_owner, methods = target
            receiver_values = dict(self.instance_values.get((owner, call.receiver), {}))
            if receiver_instance:
                receiver_values.update(receiver_instance.fields)
            arguments = list(call.args)
            if call.named:
                arguments.insert(
                    0, "[" + ", ".join(repr(k) + ": " + v for k, v in call.named.items()) + "]"
                )
            count = len(arguments) + (1 if call.body is not None else 0)
            matches = [
                m
                for m in methods
                if sum(p.default_value is None for p in m.parameters) <= count <= len(m.parameters)
            ]
            if len(matches) > 1:
                from tektonize.transformer.value_expressions import evaluate_expression

                def argument_type(argument: str) -> str:
                    parameter = next((p for p in method.parameters if p.name == argument), None)
                    if parameter and parameter.type_ref:
                        return str(parameter.type_ref)
                    try:
                        parsed = value(argument)
                        known = evaluate_expression(
                            parsed.expr or {},
                            lambda name: (_ for _ in ()).throw(UnsupportedSyntax("unknown type")),
                        )
                    except (ValueError, KeyError):
                        return ""
                    return {
                        str: "String",
                        bool: "boolean",
                        int: "int",
                        float: "Double",
                        dict: "Map",
                        list: "List",
                    }.get(type(known), "")

                types = [argument_type(argument) for argument in arguments] + (
                    ["Closure"] if call.body is not None else []
                )
                aliases = {"Integer": "int", "Boolean": "boolean", "java.lang.String": "String"}

                def matches_types(candidate: MethodDecl) -> bool:
                    for provided, param in zip(types, candidate.parameters, strict=False):
                        expected = str(param.type_ref) if param.type_ref else "Object"
                        if (
                            expected in {"Object", "def"}
                            or not provided
                            or aliases.get(expected, expected) != aliases.get(provided, provided)
                        ):
                            return False
                    return True

                matches = [candidate for candidate in matches if matches_types(candidate)]
            if len(matches) != 1:
                raise UnsupportedSyntax("ambiguous or dynamic wrapper arguments: " + call.name)
            callee = matches[0]
            self.resolution_events.append(
                {
                    "source": owner + "." + method.name,
                    "target": target_owner + "." + callee.name,
                    "kind": "call",
                    "status": "resolved",
                    "receiver": call.receiver,
                    "arguments": call.args,
                    "signature": [str(p.type_ref) for p in callee.parameters],
                }
            )
            substitutions: dict[str, str] = {}
            bindings: dict[str, ScriptValue] = {}
            bound_closures: dict[str, list[Any]] = {}
            self._serial += 1
            serial = self._serial
            for i, param in enumerate(callee.parameters):
                if call.body is not None and i == len(arguments):
                    bound_closures[param.name] = closure_body(call.body)
                    continue
                argument = arguments[i] if i < len(arguments) else param.default_value
                if argument is None:
                    raise UnsupportedSyntax("missing wrapper argument: " + param.name)
                if str(param.type_ref) == "Closure" and argument.strip().startswith("{"):
                    bound_closures[param.name] = closure_body(argument)
                    continue
                if str(param.type_ref) == "Closure" and argument in closures:
                    bound_closures[param.name] = copy.deepcopy(closures[argument])
                    continue
                renamed = f"_wrapper_{serial}_{param.name}"
                binding_value = value(argument)
                if i >= len(arguments) and argument in substitutions:
                    binding_value = copy.deepcopy(bindings[substitutions[argument]])
                substitutions[param.name] = renamed
                bindings[renamed] = binding_value
            try:
                ops = self._lower(
                    target_owner,
                    callee,
                    stack,
                    bound_closures,
                    instance=receiver_instance
                    or (
                        instance
                        if instance
                        and target_owner in receiver_resolver.hierarchy(instance.owner)
                        and call.receiver in {"", "this", "self", "super"}
                        else None
                    ),
                )
            except UnsupportedSyntax as exc:
                details = exc.blockers or [{"message": str(exc), "statement": ""}]
                for detail in details:
                    chain = detail.setdefault("dependency_chain", [])
                    if isinstance(chain, list):
                        chain.insert(
                            0, owner + "." + method.name + " -> " + target_owner + "." + callee.name
                        )
                raise UnsupportedSyntax(str(exc), blockers=details) from exc

            # Locals have callee identity; captures in the passed closure retain caller identity.
            def collect_locals(items: list[Any]) -> None:
                for item in items:
                    if isinstance(item, ScopeOp) and item.values.get("caller_closure"):
                        continue
                    assigned = getattr(item, "assign_to", "")
                    if assigned:
                        substitutions.setdefault(assigned, f"_wrapper_{serial}_{assigned}")
                    collect_locals(getattr(item, "body", []))
                    for _, branch in getattr(item, "branches", []):
                        collect_locals(branch)

            collect_locals(ops)
            # Rewrite only values belonging to the callee; closure bodies retain caller scope.
            closure_ids = {id(o) for body in bound_closures.values() for o in body}

            def rewrite(obj: Any) -> None:
                if id(obj) in closure_ids or (
                    isinstance(obj, ScopeOp) and obj.values.get("caller_closure")
                ):
                    return
                if isinstance(obj, ScriptValue):

                    def rewrite_expr(node: Any, bound: set[str] | None = None) -> None:
                        bound = set(bound or ())
                        if isinstance(node, dict):
                            if node.get("kind") == "closure":
                                bound.update(node["parameters"])
                            if node.get("declares") and node.get("assign_to"):
                                bound.add(node["assign_to"])
                            if (
                                node.get("kind") == "ref"
                                and node["name"] in substitutions
                                and node["name"] not in bound
                            ):
                                node["name"] = substitutions[node["name"]]
                            if (
                                node.get("assign_to") in substitutions
                                and node["assign_to"] not in bound
                            ):
                                node["assign_to"] = substitutions[node["assign_to"]]
                            for child in node.values():
                                rewrite_expr(child, bound)
                        elif isinstance(node, (list, tuple)):
                            # A declaration shadows captures for the rest of this block.
                            bound.update(
                                child["assign_to"]
                                for child in node
                                if isinstance(child, dict)
                                and child.get("declares")
                                and child.get("assign_to")
                            )
                            for child in node:
                                rewrite_expr(child, bound)

                    rewrite_expr(obj.expr)
                    if not obj.is_literal:
                        root, *tail = obj.text.split(".")
                        if root in substitutions:
                            obj.text = ".".join([substitutions[root], *tail])
                    elif obj.interpolate:
                        for old, new in substitutions.items():
                            obj.text = re.sub(
                                r"(?<!\x00)\$\{" + re.escape(old) + r"(?=[.}])",
                                "${" + new,
                                obj.text,
                            )
                            obj.text = re.sub(
                                r"(?<!\x00)\$" + re.escape(old) + r"\b", "$" + new, obj.text
                            )
                elif isinstance(obj, dict):
                    for v in obj.values():
                        rewrite(v)
                elif isinstance(obj, (list, tuple)):
                    for v in obj:
                        rewrite(v)
                elif hasattr(obj, "__dataclass_fields__"):
                    if getattr(obj, "assign_to", "") in substitutions:
                        obj.assign_to = substitutions[obj.assign_to]
                    for key in obj.__dataclass_fields__:
                        rewrite(getattr(obj, key))

            rewrite(ops)
            if call.receiver not in {"", "this", "self", "super"}:
                captures = [r for r in operation_refs(ops) if r.startswith(("this.", "self."))]
                target_class = self.classes.get(target_owner)
                for capture in captures:
                    if receiver_instance:
                        member_name = capture.split(".", 1)[1]
                        content = receiver_resolver.field(receiver_instance, member_name)
                        if isinstance(content, (SourceReceiver, dict, list)):
                            raise UnsupportedSyntax(
                                "Mutable source object requires runtime state: " + capture
                            )
                        bindings[capture] = ScriptValue(
                            "", expr={"kind": "literal", "value": content}
                        )
                        continue
                    fields = (
                        [
                            field
                            for field in target_class.fields
                            if field.name == capture.split(".", 1)[1]
                            and "final" in field.modifiers
                            and (field.default_value or field.name in receiver_values)
                        ]
                        if target_class
                        else []
                    )
                    if len(fields) != 1:
                        raise UnsupportedSyntax("wrapper instance state requires explicit binding")
                    member = fields[0]
                    if member.name in receiver_values:
                        if isinstance(receiver_values[member.name], (SourceReceiver, dict, list)):
                            raise UnsupportedSyntax(
                                "Mutable source object requires runtime state: " + capture
                            )
                        bindings[capture] = ScriptValue(
                            "", expr={"kind": "literal", "value": receiver_values[member.name]}
                        )
                    else:
                        bindings[capture] = value(member.default_value or "null")
            scope = ScopeOp("bindings", body=ops, values=bindings)
            scope._local_names = sorted(set(substitutions.values()))  # type: ignore[attr-defined]
            return [scope]

        def normalize_aliases(item: Any) -> None:
            if isinstance(item, ScriptValue):

                def rewrite(node: Any) -> None:
                    if isinstance(node, dict):
                        for child in list(node.values()):
                            rewrite(child)
                        if node.get("kind") == "ref" and node["name"] in aliases:
                            node["name"] = aliases[node["name"]]
                        if (
                            node.get("kind") == "access"
                            and node["receiver"] == {"kind": "ref", "name": "script"}
                            and node["key"].get("value") in {"env", "params"}
                        ):
                            name = node["key"]["value"]
                            node.clear()
                            node.update(kind="ref", name=name)
                    elif isinstance(node, list):
                        for child in node:
                            rewrite(child)

                rewrite(item.expr)
            elif isinstance(item, dict):
                for child in item.values():
                    normalize_aliases(child)
            elif isinstance(item, (tuple, list)):
                for child in item:
                    normalize_aliases(child)
            elif hasattr(item, "__dataclass_fields__"):
                for name in item.__dataclass_fields__:
                    normalize_aliases(getattr(item, name))

        def resolve_values(item: Any, bound: set[str] | None = None) -> None:
            bound = set(bound or ())
            if isinstance(item, ScriptValue):

                def visit(node: Any) -> None:
                    if isinstance(node, dict):
                        if node.get("kind") == "pure_call" and "source" in node:
                            parsed_value_call = parse_call(node.pop("source"))
                            if parsed_value_call:
                                resolved_value_call = resolve(parsed_value_call)
                                if resolved_value_call is not None:
                                    resolve_values(resolved_value_call, bound)
                                    node.clear()
                                    node.update(
                                        kind="invoke", plan=ops_summary(resolved_value_call)
                                    )
                                    return
                        if node.get("kind") == "closure" and "source" in node:
                            names, source = closure_parameters(node["source"])
                            plan = closure_body(source)
                            resolve_values(plan, bound | set(names))
                            node.clear()
                            node.update(kind="closure", parameters=names, plan=ops_summary(plan))
                            return
                        if node.get("kind") == "closure":
                            return
                        if node.get("kind") == "call":
                            expression = node["source"]
                            parsed = parse_call(expression)
                            if (
                                parsed
                                and parsed.name
                                in {"string", "usernamePassword", "file", "sshUserPrivateKey"}
                                and parsed.receiver in {"", "script", "this.script", "self.script"}
                                and self._target(owner, parsed) is None
                            ):
                                if parsed.args or parsed.body is not None:
                                    raise UnsupportedSyntax("unsupported credential descriptor")
                                fields = {key: value(val).expr for key, val in parsed.named.items()}
                                node.clear()
                                node.update(kind="credential", name=parsed.name, fields=fields)
                                for child in fields.values():
                                    visit(child)
                                return
                            producer = lower_statement(
                                "_expression_result = " + expression, resolver=resolve
                            )
                            if producer is None or (
                                isinstance(producer, ScopeOp)
                                and producer.kind == "assign"
                                and producer.values["value"].expr == node
                            ):
                                raise UnsupportedSyntax("unresolved value call: " + expression)
                            producer.assign_to = ""
                            resolve_values(producer, bound)
                            node.clear()
                            node.update(kind="invoke", plan=ops_summary([producer]))
                            return
                        if node.get("kind") == "ref" and cls:
                            name = node["name"]
                            if (
                                name not in bound
                                and name not in local_names
                                and name not in {p.name for p in method.parameters}
                                and any(f.name == name for f in cls.fields)
                            ):
                                node.clear()
                                node.update(
                                    kind="access",
                                    receiver={"kind": "ref", "name": "this"},
                                    key={"kind": "literal", "value": name},
                                    property=True,
                                )
                                return
                        for child in list(node.values()):
                            visit(child)
                    elif isinstance(node, (list, tuple)):
                        for child in node:
                            visit(child)

                visit(item.expr)
            elif isinstance(item, dict):
                for child in item.values():
                    resolve_values(child, bound)
            elif isinstance(item, (tuple, list)):
                for child in item:
                    resolve_values(child, bound)
                    if getattr(child, "_declares", False) and getattr(child, "assign_to", ""):
                        bound.add(child.assign_to)
            elif hasattr(item, "__dataclass_fields__"):
                for name in item.__dataclass_fields__:
                    inner = set(bound)
                    if name == "body" and isinstance(item, ScopeOp) and item.kind == "loop":
                        inner.update(
                            {item.values["variable"], item.values.get("value_variable", "")}
                        )
                    resolve_values(getattr(item, name), inner)

        def finalize(operation: Any) -> None:
            if (
                cls
                and not getattr(operation, "_declares", False)
                and getattr(operation, "assign_to", "") not in {p.name for p in method.parameters}
                and any(f.name == getattr(operation, "assign_to", "") for f in cls.fields)
            ):
                raise UnsupportedSyntax(
                    "instance field reassignment requires a modeled object setter"
                )
            normalize_aliases(operation)
            resolve_values(operation)

        try:
            result = lower_body(source_body, resolver=resolve, strict=True, finalize=finalize)
        except UnsupportedSyntax as exc:
            details = exc.blockers or [{"message": str(exc), "statement": ""}]
            for detail in details:
                if "source_file" not in detail:
                    detail.update(self.provenance(owner, method, str(detail.get("statement", ""))))
            raise UnsupportedSyntax(str(exc), blockers=details) from exc

        occurrence: dict[str, int] = {}

        def annotate(items: list[Any], parent: dict[str, Any] | None = None) -> None:
            for item in items:
                if hasattr(item, "provenance"):
                    if parent:
                        item.provenance = {
                            **item.provenance,
                            "call_sites": [
                                *item.provenance.get("call_sites", []),
                                parent["operation_id"],
                            ],
                        }
                    continue
                statement = getattr(item, "_statement", "")
                count = occurrence.get(statement, 0)
                occurrence[statement] = count + 1
                item.provenance = self.provenance(owner, method, statement, count)
                if not statement and parent:
                    item.provenance = {**parent, "synthetic": True}
                annotate(getattr(item, "body", []), item.provenance)
                for _, branch in getattr(item, "branches", []):
                    annotate(branch, item.provenance)

        annotate(result or [])
        if any(ref.split(".", 1)[0] in local_receivers for ref in operation_refs(result or [])):
            raise UnsupportedSyntax("Source receiver escapes into runtime data")
        return result or []

    def provenance(
        self, owner: str, method: MethodDecl, statement: str, occurrence: int = 0
    ) -> dict[str, Any]:
        import hashlib

        body = method.original_body_text or method.body_text
        source_tokens = tokens(body)
        needle = [token.text for token in tokens(statement)] if statement else []
        positions = [
            i
            for i in range(len(source_tokens) - len(needle) + 1)
            if needle and [token.text for token in source_tokens[i : i + len(needle)]] == needle
        ]
        location = method.original_location
        line, end_line = location.start_line, location.end_line
        column = end_column = 0
        span_kind = "source_method"
        if positions:
            offset = positions[min(occurrence, len(positions) - 1)]
            start, end = source_tokens[offset].start, source_tokens[offset + len(needle) - 1].end
            line = method.original_body_line + body.count("\n", 0, start)
            end_line = method.original_body_line + body.count("\n", 0, end)
            column = start - body.rfind("\n", 0, start)
            end_column = end - body.rfind("\n", 0, end)
            if line == method.original_body_line:
                column += method.original_body_column
            if end_line == method.original_body_line:
                end_column += method.original_body_column
            span_kind = "source_operation"
        signature = (
            owner
            + "."
            + method.name
            + "("
            + ",".join(str(p.type_ref) for p in method.parameters)
            + ")"
        )
        source = self.sources[owner].file_path
        stable = signature + ":" + repr(needle) + ":" + str(occurrence)
        return {
            "operation_id": hashlib.sha256(stable.encode()).hexdigest()[:24],
            "source_file": source,
            "owning_method": owner + "." + method.name,
            "signature": signature,
            "start_line": line,
            "end_line": end_line,
            "start_column": column,
            "end_column": end_column,
            "span_kind": span_kind,
        }

    def analyze(self, owner: str, method: MethodDecl, image: str) -> list[Any] | None:
        if id(method) in self.analyses:
            return self.analyses[id(method)]
        from tektonize.transformer.declarative import analyze_declarative

        declarative = analyze_declarative(self, owner, method, image)
        if declarative is not None:
            self.declarative[id(method)] = declarative
            self.analyses[id(method)] = None
            self.requirements[id(method)] = [
                requirement
                for stage in declarative.stage_bodies
                for requirement in stage["requirements"]
            ] + declarative.execution.get("requirements", [])
            self.source_requirements[id(method)] = [
                requirement
                for stage in declarative.stage_bodies
                for requirement in stage["source_requirements"]
            ] + declarative.execution.get("source_requirements", [])
            return None
        from tektonize.transformer.artifact_builder import build_artifact
        from tektonize.transformer.operations import ops_summary

        try:
            if len(self.methods.get((owner, method.name), [])) > 1:
                raise UnsupportedSyntax(
                    "overloaded entry point requires explicit signature selection"
                )
            ops = self._lower(owner, method)
            from tektonize.transformer.artifact_builder import _walk

            if not ops or all(
                o["op"] == "ScopeOp"
                and o["kind"] in {"return", "bindings", "wrapper", "assign", "if", "assert", "loop"}
                for o in _walk(ops_summary(ops))
            ):
                if ops:
                    from tektonize.transformer.artifact_builder import _validate_values

                    _validate_values(
                        ops_summary(ops),
                        {p.name for p in method.parameters}
                        | {r for r in operation_refs(ops) if r.startswith(("this.", "self."))},
                    )
                    if any(
                        r.startswith(("env.", "params.", "currentBuild."))
                        for r in operation_refs(ops)
                    ):
                        raise UnsupportedSyntax("pure helper reads runtime context")
                    self.pure_analyses[id(method)] = ops
                self.analyses[id(method)] = None
                return None
            refs = operation_refs(ops)
            bound = {p.name: "$(params." + p.name + ")" for p in method.parameters}
            bound.update(
                {
                    r: "$(params." + r.replace(".", "-") + ")"
                    for r in refs
                    if r.startswith(("this.", "self."))
                }
            )
            artifact = build_artifact(
                ops_summary(ops), bindings=bound, task_name="validate", image=image
            )
            from tektonize.tekton.binding_profile import apply_profile
            from tektonize.tekton.validation import validate_artifact

            self.source_requirements[id(method)] = artifact.requirements
            artifact = apply_profile(artifact, self.binding_profile)
            validate_artifact(artifact)
            self.requirements[id(method)] = artifact.requirements
            self.analyses[id(method)] = ops
        except (UnsupportedSyntax, ValueError, KeyError) as exc:
            self.errors[id(method)] = str(exc)
            details = exc.blockers if isinstance(exc, UnsupportedSyntax) else []
            self.blockers[id(method)] = [
                dict(detail)
                for detail in (
                    details or [{"message": str(exc), **self.provenance(owner, method, "")}]
                )
            ]
            self.analyses[id(method)] = None
        return self.analyses[id(method)]

    def lookup(self, class_name: str, method_name: str) -> MethodSummary | None:
        owner = self.class_name(class_name)
        target = self._find(owner, method_name)
        if not target or len(target[1]) != 1:
            return None
        method = target[1][0]
        try:
            ops = self._lower(target[0], method)
            return MethodSummary(
                owner,
                method_name,
                self.sources[owner].file_path,
                ops,
                forwards_to_sh=bool(ops) and all(isinstance(o, ShellOp) for o in ops),
            )
        except UnsupportedSyntax as exc:
            return MethodSummary(owner, method_name, unresolved=[str(exc)])

    def resolve_wrapper_call(self, class_name: str, method_name: str) -> list[Any] | UnresolvedOp:
        summary = self.lookup(class_name, method_name)
        if summary is None or summary.unresolved:
            return UnresolvedOp(
                "wrapper_unresolved",
                "; ".join(summary.unresolved) if summary else "unknown wrapper",
            )
        return summary.ops


def build_library_index(sources: list[GroovySourceFile]) -> LibraryIndex:
    index = LibraryIndex()
    for source in sources:
        index.add_source(source)
    return index
