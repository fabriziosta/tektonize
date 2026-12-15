"""Prove immutable receiver identities from source, without instantiating Groovy.

Only source-known data, field-assignment constructor chains, and proven pure or
lazy getters are accepted. Declared types alone never grant dispatch.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from tektonize.parser.ast_nodes import InterfaceDecl
from tektonize.parser.operation_syntax import (
    UnsupportedSyntax,
    parse_call,
    statements,
    strip_block,
    tokens,
)
from tektonize.transformer.factory_contracts import factory_contract, lazy_initializer
from tektonize.transformer.operations import assignment, value
from tektonize.transformer.value_expressions import evaluate_expression

if TYPE_CHECKING:
    from tektonize.transformer.library_index import LibraryIndex


@dataclass
class SourceReceiver:
    owner: str
    fields: dict[str, Any] = field(default_factory=dict)


class ReceiverResolver:
    def __init__(self, index: LibraryIndex, origin: str) -> None:
        self.index = index
        self.origin = origin

    def edge(self, target: str, kind: str, source: str) -> None:
        self.index.resolution_events.append(
            {
                "source": self.origin,
                "target": target,
                "kind": kind,
                "status": "resolved",
                "expression": source,
            }
        )

    def expression(self, text: str, owner: str, context: dict[str, Any], depth: int = 0) -> Any:
        if depth >= 16:
            raise UnsupportedSyntax("Source receiver cycle or depth limit")
        text = text.strip()
        if text.startswith("new "):
            return self.construct(text, owner, context, depth + 1)
        if re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", text):
            parts = text.split(".")
            if parts[0] in context:
                current = context[parts[0]]
                for position, name in enumerate(parts[1:]):
                    if not isinstance(current, SourceReceiver):
                        raise UnsupportedSyntax(
                            "Receiver property is not a proven source object: " + text
                        )
                    # An owning-class this.field read addresses the backing
                    # field, even when the class also declares a getter.
                    if position == 0 and parts[0] == "this" and name in self.members(owner):
                        current = self.field(current, name)
                    else:
                        current = self.property(current, name, depth + 1)
                return current

        def lookup(name: str) -> Any:
            if "." in name and name.split(".", 1)[0] in context:
                resolved = self.expression(name, owner, context, depth + 1)
                if not isinstance(resolved, SourceReceiver):
                    return resolved
            if name not in context or isinstance(context[name], SourceReceiver):
                raise UnsupportedSyntax("Constructor/getter requires a source-known value: " + name)
            return context[name]

        return evaluate_expression(value(text).expr or {}, lookup)

    def compatible(self, provided: Any, expected: str, owner: str) -> bool:
        expected = expected.split("<", 1)[0]
        if expected in {"Object", "def", "java.lang.Object"}:
            return True
        if provided is None:
            return expected not in {"int", "boolean", "long", "double", "float"}
        names = {
            str: {"String", "java.lang.String"},
            bool: {"boolean", "Boolean"},
            int: {"int", "Integer", "long", "Long"},
            float: {"double", "Double", "float", "Float"},
            dict: {"Map", "LinkedHashMap"},
            list: {"List", "ArrayList"},
        }
        if isinstance(provided, SourceReceiver):
            if expected in set().union(*names.values()):
                return False
            try:
                identity = self.type_identity(expected, owner)
            except UnsupportedSyntax:
                return False
            for base in self.hierarchy(provided.owner):
                if identity == base:
                    return True
                for interface in self.index.classes[base].implements:
                    try:
                        if identity == self.type_identity(interface, base):
                            return True
                    except UnsupportedSyntax:
                        continue
            return False
        return expected in names.get(type(provided), set())

    def type_identity(self, name: str, owner: str) -> str:
        if name in self.index.sources:
            return name
        source = self.index.sources[owner]
        imported = [
            i.path for i in source.imports if (i.alias or i.path.rsplit(".", 1)[-1]) == name
        ]
        candidates = [*imported, source.package + "." + name, name]
        matches = {n for n in candidates if n in self.index.sources}
        if len(matches) == 1:
            return matches.pop()
        return self.index.class_name(name, owner)

    def hierarchy(self, owner: str, seen: tuple[str, ...] = ()) -> list[str]:
        if owner in seen or len(seen) >= 16:
            raise UnsupportedSyntax("Source receiver inheritance cycle or depth limit")
        cls = self.index.classes[owner]
        return [
            owner,
            *(
                self.hierarchy(self.index.class_name(cls.extends, owner), (*seen, owner))
                if cls.extends
                else []
            ),
        ]

    def members(self, owner: str) -> dict[str, Any]:
        result = {}
        for base in self.hierarchy(owner):
            for member in self.index.classes[base].fields:
                if "static" in member.modifiers:
                    continue
                if member.name in result:
                    raise UnsupportedSyntax(
                        "Shadowed receiver field requires qualified state: " + member.name
                    )
                result[member.name] = member
        return result

    def stable(self, owner: str, name: str, *, getter: Any = None) -> bool:
        member = self.members(owner).get(name)
        if not member:
            return False
        if "final" not in member.modifiers and not (
            {"private", "protected"} & set(member.modifiers)
        ):
            return False
        for base in self.hierarchy(owner):
            for method in self.index.classes[base].methods:
                if method is getter:
                    continue
                if method.name in {
                    "set" + name[:1].upper() + name[1:],
                    "setProperty",
                    "propertyMissing",
                    "methodMissing",
                    "invokeMethod",
                    "getProperty",
                }:
                    return False
                ts = tokens(method.original_body_text or method.body_text)
                if any(
                    t.kind != "string"
                    and t.text == name
                    and (
                        (
                            any(
                                "".join(t.text for t in ts[i + 1 : i + 1 + width])
                                in {
                                    "=",
                                    "+=",
                                    "-=",
                                    "++",
                                    "--",
                                    "*=",
                                    "/=",
                                    "%=",
                                    "&=",
                                    "|=",
                                    "^=",
                                    "<<=",
                                    ">>=",
                                    ">>>=",
                                    "**=",
                                }
                                for width in range(1, 5)
                            )
                        )
                        or (i > 1 and "".join(t.text for t in ts[i - 2 : i]) in {"++", "--"})
                    )
                    for i, t in enumerate(ts)
                ):
                    return False
        return True

    def validate_class(self, owner: str, *, concrete: bool = True) -> None:
        cls = self.index.classes[owner]
        if (
            not cls.original_body_text
            or cls.annotations
            or (concrete and "abstract" in cls.modifiers)
        ):
            raise UnsupportedSyntax(
                "Receiver requires complete, unannotated concrete class source: " + owner
            )
        for interface in cls.implements:
            self.validate_interface(interface, owner)
        constructor_bodies = []
        for statement in statements(cls.original_body_text):
            ts = tokens(statement)
            start = 0
            while start < len(ts) and ts[start].text in {"public", "protected", "private"}:
                start += 1
            if start + 1 < len(ts) and ts[start].text == cls.name and ts[start + 1].text == "(":
                declaration = parse_call(statement[ts[start].start :])
                if declaration and declaration.body is not None:
                    constructor_bodies.append(
                        [t.text for t in tokens(strip_block(declaration.body))]
                    )
            prefix = [t.text for t in tokens(statement)[:2]]
            if prefix[:1] == ["{"] or prefix == ["static", "{"]:
                raise UnsupportedSyntax(
                    "Source class initializer effects require lowering: " + owner
                )
        parsed_bodies = [
            [t.text for t in tokens(strip_block(c.original_body_text or c.body_text))]
            for c in cls.constructors
        ]
        if sorted(constructor_bodies) != sorted(parsed_bodies) or any(
            c.annotations for c in cls.constructors
        ):
            raise UnsupportedSyntax("Source constructors are incomplete or annotated: " + owner)
        constants: dict[str, Any] = {}
        for member in cls.fields:
            if "static" in member.modifiers and member.default_value:
                try:
                    constants[member.name] = evaluate_expression(
                        value(member.default_value).expr or {}, constants.__getitem__
                    )
                except (ValueError, KeyError, TypeError) as exc:
                    raise UnsupportedSyntax(
                        "Static initializer is not proven pure: " + owner + "." + member.name
                    ) from exc

    def validate_interface(self, name: str, owner: str, seen: tuple[str, ...] = ()) -> None:
        try:
            identity = self.type_identity(name, owner)
        except UnsupportedSyntax as exc:
            raise UnsupportedSyntax("Unproven interface/trait initialization: " + name) from exc
        declarations = [
            c for c in self.index.sources[identity].classes if c.name == identity.rsplit(".", 1)[-1]
        ]
        declaration = declarations[0] if len(declarations) == 1 else None
        if (
            identity in seen
            or len(seen) >= 16
            or not isinstance(declaration, InterfaceDecl)
            or declaration.annotations
            or declaration.fields
            or any(
                strip_block(m.original_body_text or m.body_text).strip()
                for m in declaration.methods
            )
        ):
            raise UnsupportedSyntax("Unproven interface/trait initialization: " + name)
        for parent in declaration.extends:
            self.validate_interface(parent, identity, (*seen, identity))

    def select_constructor(self, owner: str, provided: list[Any], text: str, unknown: Any) -> Any:
        cls = self.index.classes[owner]
        candidates = [
            c
            for c in cls.constructors
            if sum(p.default_value is None for p in c.parameters)
            <= len(provided)
            <= len(c.parameters)
        ]
        matches = [
            c
            for c in candidates
            if all(
                arg is unknown or self.compatible(arg, str(param.type_ref or "Object"), owner)
                for arg, param in zip(provided, c.parameters, strict=False)
            )
        ]
        if (cls.constructors and len(matches) != 1) or (not cls.constructors and provided):
            message = "No unique source constructor signature for " + text
            raise UnsupportedSyntax(
                message,
                blockers=[
                    {
                        "message": message,
                        "statement": text,
                        "target": owner,
                        "reason_code": "constructor_signature",
                        "candidates": [
                            [
                                {
                                    "name": p.name,
                                    "type": str(p.type_ref or "Object"),
                                    "default_expression": p.default_value,
                                }
                                for p in c.parameters
                            ]
                            for c in cls.constructors
                        ],
                        "provided_types": [
                            (
                                "unknown"
                                if arg is unknown
                                else (
                                    arg.owner
                                    if isinstance(arg, SourceReceiver)
                                    else type(arg).__name__
                                )
                            )
                            for arg in provided
                        ],
                    }
                ],
            )
        return matches[0] if matches else None

    def construct(
        self, text: str, owner: str, context: dict[str, Any], depth: int
    ) -> SourceReceiver:
        call = parse_call(text.removeprefix("new "))
        if not call or call.named or call.body is not None:
            raise UnsupportedSyntax("Unsupported source constructor: " + text)
        target = self.index.class_name(".".join(p for p in [call.receiver, call.name] if p), owner)
        contract = factory_contract(self.index, target)
        if contract:
            self.index.resolution_events.append({"source": self.origin, **contract})
        self.validate_class(target)
        provided, errors = [], []
        unknown = object()
        for argument in call.args:
            try:
                provided.append(self.expression(argument, owner, context, depth))
            except (UnsupportedSyntax, KeyError) as exc:
                provided.append(unknown)
                errors.append(exc)
        # Known mismatches take priority over an earlier dynamic argument.
        self.select_constructor(target, provided, text, unknown)
        if errors:
            raise UnsupportedSyntax(
                "Constructor dependency for " + text + ": " + str(errors[0]),
                blockers=getattr(errors[0], "blockers", []),
            ) from errors[0]
        instance = SourceReceiver(target)
        self.members(target)  # Reject ambiguous inherited field identities early.
        self.initialize(instance, target, provided, depth, ())
        self.edge(target + ".<init>", "constructor", text)
        return instance

    def initialize(
        self,
        instance: SourceReceiver,
        owner: str,
        provided: list[Any],
        depth: int,
        stack: tuple[int, ...],
    ) -> None:
        if depth >= 16:
            raise UnsupportedSyntax("Source constructor delegation cycle or depth limit")
        self.validate_class(owner, concrete=owner == instance.owner)
        cls = self.index.classes[owner]
        constructor = self.select_constructor(owner, provided, owner, object())
        if constructor and id(constructor) in stack:
            raise UnsupportedSyntax("Source constructor delegation cycle: " + owner)
        stack = (*stack, id(constructor)) if constructor else stack
        arguments: dict[str, Any] = {}
        if constructor:
            for position, param in enumerate(constructor.parameters):
                arguments[param.name] = (
                    provided[position]
                    if position < len(provided)
                    else self.expression(param.default_value or "null", owner, arguments, depth + 1)
                )
                if not self.compatible(
                    arguments[param.name], str(param.type_ref or "Object"), owner
                ):
                    raise UnsupportedSyntax(
                        "Constructor argument type is not proven: " + param.name
                    )
        body = (
            statements(constructor.original_body_text or constructor.body_text)
            if constructor
            else []
        )
        delegation = parse_call(body[0]) if body else None
        delegated = delegation and not delegation.receiver and delegation.name in {"this", "super"}
        if delegated:
            assert delegation is not None
            if delegation.named or delegation.body is not None:
                raise UnsupportedSyntax("Unsupported constructor delegation")
            delegated_args = [
                self.expression(arg, owner, arguments, depth + 1) for arg in delegation.args
            ]
            delegated_owner = (
                owner
                if delegation.name == "this"
                else self.index.class_name(cls.extends or "Object", owner)
            )
            self.initialize(instance, delegated_owner, delegated_args, depth + 1, stack)
            self.edge(delegated_owner + ".<init>", "constructor_delegation", body[0])
            body = body[1:]
        elif cls.extends:
            parent = self.index.class_name(cls.extends, owner)
            self.initialize(instance, parent, [], depth + 1, stack)
            self.edge(parent + ".<init>", "constructor_delegation", "implicit super()")
        if not delegated or (delegation is not None and delegation.name != "this"):
            for member in cls.fields:
                if "static" in member.modifiers:
                    continue
                default = (
                    "false"
                    if str(member.type_ref) == "boolean"
                    else (
                        "0"
                        if str(member.type_ref) in {"int", "long", "double", "float"}
                        else "null"
                    )
                )
                initial = self.expression(
                    member.default_value or default,
                    owner,
                    {**instance.fields, "this": instance},
                    depth + 1,
                )
                if not self.compatible(initial, str(member.type_ref or "Object"), owner):
                    raise UnsupportedSyntax("Receiver field type is not proven: " + member.name)
                instance.fields[member.name] = initial
        fields = self.members(instance.owner)
        for statement in body:
            match = re.fullmatch(
                r"(?:this\.)?([A-Za-z_]\w*)\s*(=|\+=)\s*(.+)", statement, re.DOTALL
            )
            if (
                not match
                or match[1] not in fields
                or (not statement.startswith("this.") and match[1] in arguments)
            ):
                raise UnsupportedSyntax(
                    "Source constructor has unsupported effects: " + owner + ": " + statement
                )
            result = self.expression(
                match[3], owner, {**instance.fields, **arguments, "this": instance}, depth + 1
            )
            if match[2] == "+=":
                previous = instance.fields.get(match[1])
                if not isinstance(previous, dict) or not isinstance(result, dict):
                    raise UnsupportedSyntax(
                        "Constructor compound assignment requires source-known maps"
                    )
                result = {**previous, **result}
            if not self.compatible(result, str(fields[match[1]].type_ref or "Object"), owner):
                raise UnsupportedSyntax("Receiver field type is not proven: " + match[1])
            instance.fields[match[1]] = result

    def property(self, instance: SourceReceiver, name: str, depth: int) -> Any:
        if depth >= 16:
            raise UnsupportedSyntax("Source getter dependency cycle or depth limit")
        getters = self.index._find(instance.owner, "get" + name[:1].upper() + name[1:])
        if getters:
            owner, methods = getters
            if len(methods) != 1 or methods[0].parameters:
                raise UnsupportedSyntax("Ambiguous source getter: " + instance.owner + "." + name)
            body = statements(methods[0].original_body_text or methods[0].body_text)
            lazy = lazy_initializer(methods[0])
            if lazy:
                cache, expression = lazy
                member = self.members(instance.owner).get(cache)
                if (
                    not member
                    or "private" not in member.modifiers
                    or not self.stable(instance.owner, cache, getter=methods[0])
                ):
                    raise UnsupportedSyntax(
                        "Lazy cache has other writers or is not private: "
                        + instance.owner
                        + "."
                        + cache
                    )
                cached = instance.fields.get(cache)
                if cached is not None and not isinstance(cached, SourceReceiver):
                    raise UnsupportedSyntax("Lazy cache is not null or a source receiver: " + cache)
                if cached is None:
                    # All accepted constructors are free of runtime effects;
                    # proving identity here never hoists a command out of a guard.
                    context = self.context(instance)
                    cached = self.expression(expression, owner, context, depth + 1)
                    if not isinstance(cached, SourceReceiver) or not self.compatible(
                        cached, str(member.type_ref or "Object"), owner
                    ):
                        raise UnsupportedSyntax(
                            "Lazy cache constructor disagrees with field type: " + cache
                        )
                    instance.fields[cache] = cached
                if self.index._find(cached.owner, "asBoolean"):
                    raise UnsupportedSyntax(
                        "Lazy cache truth requires custom object semantics: " + cache
                    )
                self.edge(owner + "." + methods[0].name, "lazy_getter", expression)
                return cached
            if len(body) != 1:
                raise UnsupportedSyntax(
                    "Getter requires a pure source expression: " + instance.owner + "." + name
                )
            expression = body[0].removeprefix("return ").strip()
            # Groovy this.field inside its owning class addresses its backing
            # field; do not recursively invoke this getter for that read.
            match = re.fullmatch(r"(?:this\.)?([A-Za-z_]\w*)", expression)
            if match and match[1] in instance.fields:
                result = self.field(instance, match[1])
            else:
                context = self.context(instance)
                result = self.expression(expression, owner, context, depth)
            self.edge(owner + "." + methods[0].name, "getter", name)
            return result
        return self.field(instance, name)

    def context(self, instance: SourceReceiver) -> dict[str, Any]:
        return {
            **{
                name: content
                for name, content in instance.fields.items()
                if self.stable(instance.owner, name)
            },
            "this": instance,
        }

    def field(self, instance: SourceReceiver, name: str) -> Any:
        if not self.stable(instance.owner, name) or name not in instance.fields:
            raise UnsupportedSyntax(
                "Receiver field is not proven immutable: " + instance.owner + "." + name
            )
        return instance.fields[name]

    def extract(
        self, body: str, owner: str, inherited: dict[str, SourceReceiver] | None = None
    ) -> tuple[str, dict[str, SourceReceiver]]:
        receivers = dict(inherited or {})
        output = []
        for statement in statements(body):
            match = re.fullmatch(
                r"(?:final\s+)?(def|[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)(?:<[^>]+>)?\s+([A-Za-z_]\w*)\s*=\s*(new\s+.+)",
                statement,
                re.DOTALL,
            )
            if match:
                name = match[2]
                if name in receivers:
                    raise UnsupportedSyntax("Source receiver redeclaration: " + name)
                # No rebinding or shadowing inside closures is accepted. This
                # check inspects tokens, so shell strings cannot create aliases.
                ts = tokens(body)
                prefix = body[: body.index(statement)]
                if any(t.text == name and t.kind != "string" for t in tokens(prefix)):
                    raise UnsupportedSyntax("Source receiver used before construction: " + name)
                writes = sum(
                    t.text == name and i + 1 < len(ts) and ts[i + 1].text == "="
                    for i, t in enumerate(ts)
                    if t.kind != "string"
                )
                if writes != 1:
                    raise UnsupportedSyntax("Source receiver reassignment: " + name)
                result = self.expression(match[3], owner, receivers)
                if not isinstance(result, SourceReceiver):
                    raise UnsupportedSyntax("Unproven source receiver: " + name)
                if not self.compatible(result, match[1], owner):
                    raise UnsupportedSyntax(
                        "Declared receiver type disagrees with constructor: " + name
                    )
                receivers[name] = result
            else:
                name, _ = assignment(statement)
                if name in receivers:
                    raise UnsupportedSyntax("Source receiver reassignment: " + name)
                output.append(statement)
        # A closure parameter can shadow a captured receiver even without an
        # assignment. Refuse that ambiguity rather than dispatch to the outer one.
        ts = tokens(body)
        closure_start = 0
        for i, token in enumerate(ts):
            if token.text == "{" and token.kind != "string":
                closure_start = i
            if token.text == "->" and token.kind != "string":
                names = {t.text for t in ts[closure_start:i] if t.kind != "string"}
                if names & receivers.keys():
                    raise UnsupportedSyntax("Source receiver is shadowed by a closure parameter")
        for name in inherited or {}:
            if any(
                t.text == name and t.kind != "string" and i + 1 < len(ts) and ts[i + 1].text == "="
                for i, t in enumerate(ts)
            ):
                raise UnsupportedSyntax("Source receiver reassignment: " + name)
        return ";\n".join(output), receivers
