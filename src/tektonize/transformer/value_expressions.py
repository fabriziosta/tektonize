"""A bounded Groovy value grammar with explicit data operations and mutations.

The evaluator is also embedded in runtime Tasks. It never evaluates Python/Groovy
source, invokes arbitrary methods, or reads host state.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from tektonize.parser.operation_syntax import UnsupportedSyntax, closing, literal_string, tokens

VALUE_METHODS = frozenset(
    {
        "get",
        "getOrDefault",
        "size",
        "isEmpty",
        "contains",
        "containsKey",
        "startsWith",
        "endsWith",
        "trim",
        "toLowerCase",
        "toUpperCase",
        "join",
        "keySet",
        "values",
        "split",
        "tokenize",
        "substring",
        "replace",
        "toString",
        "clone",
        "capitalize",
        "add",
        "addAll",
        "put",
        "putAll",
        "remove",
        "removeAt",
        "removeElement",
        "clear",
        "collect",
        "findAll",
        "collectEntries",
        "any",
        "every",
        "find",
        "each",
        "leftShift",
    }
)
MUTATING_METHODS = frozenset(
    {
        "add",
        "addAll",
        "put",
        "putAll",
        "remove",
        "removeAt",
        "removeElement",
        "clear",
        "leftShift",
    }
)
VALUE_TYPES = frozenset(
    {
        "String",
        "Map",
        "List",
        "Collection",
        "Object",
        "Boolean",
        "boolean",
        "Integer",
        "int",
        "Number",
    }
)


class ValueParser:
    def __init__(self, text: str, *, allow_calls: bool = False) -> None:
        self.text = text
        self.ts = tokens(text)
        self.i = 0
        self.allow_calls = allow_calls

    def arguments(self) -> list[dict[str, Any]]:
        self.take("(")
        args = []
        while self.peek() != ")":
            args.append(self.expression())
            if self.peek() != ",":
                break
            self.take(",")
        self.take(")")
        return args

    def closure(self) -> dict[str, Any]:
        start = self.i
        end = closing(self.ts, start)
        source = self.text[self.ts[start].end : self.ts[end].start]
        self.i = end + 1
        return {"kind": "closure", "source": source}

    def peek(self) -> str:
        return self.ts[self.i].text if self.i < len(self.ts) else ""

    def take(self, expected: str = "") -> str:
        current = self.peek()
        if not current or (expected and current != expected):
            raise UnsupportedSyntax(f"expected {expected or 'value'}, got {current!r}")
        self.i += 1
        return current

    def expression(self, minimum: int = 0) -> dict[str, Any]:
        start = self.i
        token = self.ts[self.i] if self.i < len(self.ts) else None
        text = self.take()
        left: dict[str, Any]
        if text in {"!", "-", "+"}:
            left = {"kind": "unary", "operator": text, "value": self.expression(80)}
        elif text == "(":
            left = self.expression()
            self.take(")")
        elif text == "{":
            self.i -= 1
            left = self.closure()
        elif text == "[":
            entries: list[Any] = []
            mapping = self.peek() == ":"
            if mapping:
                self.take(":")
            while self.peek() != "]":
                if not self.peek():
                    raise UnsupportedSyntax("unclosed collection")
                if (
                    self.i + 1 < len(self.ts)
                    and self.ts[self.i + 1].text == ":"
                    and re.fullmatch(r"[A-Za-z_]\w*", self.ts[self.i].text)
                    and self.ts[self.i].text not in {"true", "false", "null"}
                ):
                    key = {"kind": "literal", "value": self.take()}
                else:
                    key = self.expression()
                if self.peek() == ":":
                    mapping = True
                    self.take(":")
                    entries.append([key, self.expression()])
                else:
                    if mapping:
                        raise UnsupportedSyntax("mixed map/list entries")
                    entries.append(key)
                if self.peek() != ",":
                    break
                self.take(",")
            self.take("]")
            left = {"kind": "map" if mapping else "list", "items": entries}
        elif token and token.kind == "string":
            string, interpolate = literal_string(text)
            parts: list[Any] = []
            offset = 0
            if interpolate:
                for match in re.finditer(
                    r"(?<!\x00)\$(?:\{([^}]+)\}|([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*))", string
                ):
                    parts.append(string[offset : match.start()].replace("\x00$", "$"))
                    parts.append(
                        parse_expression(match[1] or match[2], allow_calls=self.allow_calls)
                    )
                    offset = match.end()
            if parts:
                parts.append(string[offset:].replace("\x00$", "$"))
                left = {"kind": "interpolation", "parts": parts}
            else:
                left = {"kind": "literal", "value": string.replace("\x00$", "$")}
        elif text in {"true", "false", "null"}:
            left = {"kind": "literal", "value": {"true": True, "false": False, "null": None}[text]}
        elif re.fullmatch(r"\d+(?:\.\d+)?", text):
            left = {"kind": "literal", "value": float(text) if "." in text else int(text)}
        elif re.fullmatch(r"[A-Za-z_]\w*", text):
            left = {"kind": "ref", "name": text}
        else:
            raise UnsupportedSyntax("unsupported expression token: " + text)
        priorities = {
            "?:": 5,
            "?": 5,
            "||": 10,
            "&&": 20,
            "==": 30,
            "!=": 30,
            "<": 40,
            "<=": 40,
            ">": 40,
            ">=": 40,
            "in": 40,
            "as": 40,
            "instanceof": 40,
            "<<": 44,
            "..": 45,
            "+": 50,
            "-": 50,
            "*": 60,
            "/": 60,
            "%": 60,
        }
        while self.peek():
            op = self.peek()
            if op == "(" and left.get("kind") == "ref":
                if not self.allow_calls:
                    raise UnsupportedSyntax("unresolved value call: " + left["name"])
                self.i = closing(self.ts, self.i) + 1
                left = {
                    "kind": "call",
                    "source": self.text[self.ts[start].start : self.ts[self.i - 1].end],
                }
                continue
            if op in {".", "?.", "["}:
                self.take()
                if op == "[":
                    index = self.expression()
                    self.take("]")
                else:
                    index = {"kind": "literal", "value": self.take()}
                if self.peek() in {"(", "{"}:
                    name = index.get("value")
                    if name not in VALUE_METHODS and not self.allow_calls:
                        raise UnsupportedSyntax("unknown pure method: " + str(name))
                    if name not in VALUE_METHODS:
                        if self.peek() == "(":
                            self.i = closing(self.ts, self.i) + 1
                        if self.peek() == "{":
                            self.closure()
                        left = {
                            "kind": "call",
                            "source": self.text[self.ts[start].start : self.ts[self.i - 1].end],
                        }
                        continue
                    args = self.arguments() if self.peek() == "(" else []
                    if self.peek() == "{":
                        args.append(self.closure())
                    left = {
                        "kind": "pure_call",
                        "source": self.text[self.ts[start].start : self.ts[self.i - 1].end],
                        "receiver": left,
                        "name": name,
                        "args": args,
                        "safe": op == "?.",
                    }
                else:
                    left = {
                        "kind": "access",
                        "receiver": left,
                        "key": index,
                        "safe": op == "?.",
                        "property": op != "[",
                    }
                continue
            priority = priorities.get(op, -1)
            if priority < minimum:
                break
            self.take()
            if op in {"as", "instanceof"}:
                type_name = self.take()
                if type_name not in VALUE_TYPES:
                    raise UnsupportedSyntax("unsupported value type: " + type_name)
                if self.peek() == "<":
                    self.take("<")
                    while self.peek() != ">":
                        if self.take() not in VALUE_TYPES | {",", "?"}:
                            raise UnsupportedSyntax("unsupported generic value type")
                    self.take(">")
                left = {
                    "kind": "cast" if op == "as" else "type_test",
                    "value": left,
                    "type": type_name,
                }
            elif op == "<<":
                left = {
                    "kind": "pure_call",
                    "receiver": left,
                    "name": "leftShift",
                    "args": [self.expression(priority + 1)],
                }
            elif op == "?":
                yes = self.expression()
                self.take(":")
                left = {
                    "kind": "conditional",
                    "condition": left,
                    "yes": yes,
                    "no": self.expression(priority),
                }
            else:
                left = {
                    "kind": "binary",
                    "operator": op,
                    "left": left,
                    "right": self.expression(priority if op == "?:" else priority + 1),
                }
        return left


def parse_expression(text: str, *, allow_calls: bool = False) -> dict[str, Any]:
    parser = ValueParser(text, allow_calls=allow_calls)
    result = parser.expression()
    if parser.peek():
        raise UnsupportedSyntax("unsupported expression tail: " + parser.peek())

    def check_numeric(node: Any) -> bool:
        if not isinstance(node, dict):
            return False
        decimal = node.get("kind") == "literal" and isinstance(node.get("value"), float)
        children = [child for child in node.values() if isinstance(child, dict)]
        decimal = any([decimal, *(check_numeric(child) for child in children)])
        if node.get("kind") == "binary" and node["operator"] == "/":
            raise UnsupportedSyntax(
                "Groovy decimal division is outside the bounded integer grammar"
            )
        if node.get("kind") == "binary" and node["operator"] in {"+", "-", "*", "%"} and decimal:
            raise UnsupportedSyntax("decimal arithmetic is outside the bounded integer grammar")
        return decimal

    check_numeric(result)
    return result


def expression_references(node: Any) -> set[str]:
    if isinstance(node, dict):
        kind = node.get("kind")
        if kind in {"invoke", "closure"}:
            return plan_references(node.get("plan", []), set(node.get("parameters", [])))
        if (
            kind == "binary"
            and node["operator"] in {"&&", "||", "?:"}
            and constant_expression(node["left"])
        ):
            left = evaluate_expression(node["left"], lambda name: None)
            if (node["operator"] == "&&" and not left) or (
                node["operator"] in {"||", "?:"} and left
            ):
                return set()
        if kind == "conditional" and constant_expression(node["condition"]):
            selected = "yes" if evaluate_expression(node["condition"], lambda name: None) else "no"
            return expression_references(node[selected])
        if node.get("kind") == "ref":
            return {node["name"]}
        if (
            node.get("kind") == "access"
            and node["receiver"].get("kind") == "ref"
            and node["receiver"]["name"] in {"params", "env", "this", "self", "currentBuild"}
            and node["key"].get("kind") == "literal"
        ):
            return {node["receiver"]["name"] + "." + str(node["key"]["value"])}
        return set().union(*(expression_references(v) for v in node.values()))
    if isinstance(node, (list, tuple)):
        return set().union(*(expression_references(v) for v in node))
    return set()


def constant_expression(node: Any) -> bool:
    """Only evaluate proven data expressions during analysis, never effects or closures."""
    if isinstance(node, dict):
        if node.get("kind") in {"ref", "call", "invoke", "closure", "set"}:
            return False
        if node.get("kind") == "pure_call" and node.get("name") in MUTATING_METHODS:
            return False
        return all(constant_expression(v) for v in node.values())
    if isinstance(node, (list, tuple)):
        return all(constant_expression(v) for v in node)
    return True


def plan_references(plan: list[dict[str, Any]], bound: set[str] | None = None) -> set[str]:
    known = set(bound or ())
    free: set[str] = set()
    for op in plan:
        own = {k: v for k, v in op.items() if k not in {"body", "branches"}}
        free.update(expression_references(own) - known)
        inner = known | (set(op["values"]) if op.get("kind") == "bindings" else set())
        if op.get("kind") == "loop":
            inner.update({op["values"]["variable"], op["values"].get("value_variable", "")})
        free.update(plan_references(op.get("body", []), inner))
        for _, branch in op.get("branches", []):
            free.update(plan_references(branch, inner))
        if op.get("assign_to"):
            known.add(op["assign_to"])
    return free


def evaluate_expression(
    node: dict[str, Any],
    lookup: Callable[[str], Any],
    invoke: Callable[[list[dict[str, Any]], dict[str, Any]], Any] | None = None,
    capture: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    versions: dict[int, int] | None = None,
) -> Any:
    """Evaluate explicit data operations; calls use the supplied operation executor."""

    if versions is None:
        versions = {}

    def changed(obj: Any) -> None:
        assert versions is not None
        versions[id(obj)] = versions.get(id(obj), 0) + 1

    def truth(value: Any) -> bool:
        if value is None:
            return False
        if type(value) in (bool, int, float, str, list, dict, tuple):
            return bool(value)
        raise ValueError("Unknown Groovy truth coercion")

    def string(value: Any) -> str:
        if value is None:
            return "null"
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, list):
            return "[" + ", ".join(string(v) for v in value) + "]"
        if isinstance(value, dict):
            return "[" + ", ".join(string(k) + ":" + string(v) for k, v in value.items()) + "]"
        return str(value)

    def equal(a: Any, b: Any) -> bool:
        if isinstance(a, bool) or isinstance(b, bool):
            return type(a) is type(b) and a == b
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            return bool(a == b)
        if isinstance(a, list) and isinstance(b, list):
            return len(a) == len(b) and all(equal(x, y) for x, y in zip(a, b, strict=True))
        if isinstance(a, dict) and isinstance(b, dict):
            return len(a) == len(b) and all(
                any(equal(key, other) and equal(value, b[other]) for other in b)
                for key, value in a.items()
            )
        return type(a) is type(b) and bool(a == b)

    def ev(item: dict[str, Any]) -> Any:
        kind = item["kind"]
        if kind == "invoke":
            if invoke is None:
                raise ValueError("Call requires an operation executor")
            return invoke(item["plan"], {})
        if kind == "closure":
            return capture(item) if capture else item
        if kind == "credential":
            return {
                "__credential__": item["name"],
                "fields": {k: ev(v) for k, v in item["fields"].items()},
            }
        if kind in {"cast", "type_test"}:
            obj, name = ev(item["value"]), item["type"]
            matches = {
                "String": isinstance(obj, str),
                "Map": isinstance(obj, dict),
                "List": isinstance(obj, list),
                "Collection": isinstance(obj, list),
                "Object": obj is not None,
                "Boolean": type(obj) is bool,
                "boolean": type(obj) is bool,
                "Integer": type(obj) is int and -(2**31) <= obj < 2**31,
                "int": type(obj) is int and -(2**31) <= obj < 2**31,
                "Long": type(obj) is int,
                "long": type(obj) is int,
                "Number": type(obj) in (int, float),
            }
            if kind == "type_test":
                return matches[name]
            if obj is None and name in {"int", "boolean"}:
                raise ValueError("Cannot coerce null to a primitive")
            if matches[name] or obj is None:
                return obj
            if name == "String":
                return string(obj)
            if name in {"Boolean", "boolean"}:
                return truth(obj)
            if name in {"Integer", "int", "Long", "long"} and isinstance(obj, str):
                import re

                if re.fullmatch(r"[+-]?\d+", obj):
                    number = int(obj)
                    if not -(2**31) <= number < 2**31:
                        raise ValueError("Integer coercion is outside 32-bit bounds")
                    return number
            raise ValueError("Unsupported value coercion to " + name)
        if kind == "set":
            # Evaluate the receiver and key once, before the right hand side.
            target = item["target"]
            obj, key = ev(target["receiver"]), ev(target["key"])
            result = ev(item["value"])
            if isinstance(obj, dict):
                if key not in obj:
                    changed(obj)
                obj[key] = result
            elif isinstance(obj, list) and type(key) is int:
                index = key if key >= 0 else len(obj) + key
                if index < 0 or index > 10000:
                    raise ValueError("List assignment index outside supported bounds")
                if index >= len(obj):
                    changed(obj)
                    obj.extend([None] * (index + 1 - len(obj)))
                obj[index] = result
            else:
                raise ValueError(
                    "Assignment requires a map or list; custom setters are unsupported"
                )
            return result
        if kind == "literal":
            if isinstance(item["value"], (dict, list)):
                import copy

                return copy.deepcopy(item["value"])
            return item["value"]
        if kind == "ref":
            return lookup(item["name"])
        if kind == "list":
            return [ev(v) for v in item["items"]]
        if kind == "map":
            return {ev(k): ev(v) for k, v in item["items"]}
        if kind == "interpolation":
            return "".join(p if isinstance(p, str) else string(ev(p)) for p in item["parts"])
        if kind == "access":
            receiver, key = item["receiver"], item["key"]
            if (
                receiver.get("kind") == "ref"
                and receiver["name"] in {"params", "env", "this", "self", "currentBuild"}
                and key.get("kind") == "literal"
            ):
                return lookup(receiver["name"] + "." + str(key["value"]))
            obj = ev(receiver)
            if obj is None and item.get("safe"):
                return None
            if (
                isinstance(obj, (list, str))
                and key.get("kind") == "binary"
                and key.get("operator") == ".."
            ):
                start, end = ev(key["left"]), ev(key["right"])
                if type(start) is not int or type(end) is not int:
                    raise ValueError("Range index requires integers")
                start = start if start >= 0 else len(obj) + start
                end = end if end >= 0 else len(obj) + end
                if not 0 <= start < len(obj) or not 0 <= end < len(obj) or abs(start - end) > 1000:
                    raise ValueError("Range index outside supported bounds")
                k = list(range(start, end + (1 if end >= start else -1), 1 if end >= start else -1))
            else:
                k = ev(key)
            if isinstance(obj, dict):
                return obj.get(k)
            if isinstance(obj, (list, str)) and isinstance(k, int):
                return obj[k] if -len(obj) <= k < len(obj) else None
            if (
                isinstance(obj, (list, str))
                and isinstance(k, list)
                and all(type(i) is int for i in k)
            ):
                selected = [obj[i] for i in k]
                return "".join(selected) if isinstance(obj, str) else selected
            raise ValueError("Unsupported property/index access")
        if kind == "conditional":
            return ev(item["yes"] if truth(ev(item["condition"])) else item["no"])
        if kind == "unary":
            value = ev(item["value"])
            if item["operator"] == "!":
                return not truth(value)
            if type(value) not in (int, float):
                raise ValueError("Numeric unary operation requires a number")
            return -value if item["operator"] == "-" else value
        if kind == "binary":
            op = item["operator"]
            left = ev(item["left"])
            if op == "&&":
                return truth(left) and truth(ev(item["right"]))
            if op == "||":
                return truth(left) or truth(ev(item["right"]))
            if op == "?:":
                return left if truth(left) else ev(item["right"])
            right = ev(item["right"])
            if op in {"==", "!="}:
                return equal(left, right) if op == "==" else not equal(left, right)
            if op == "in":
                return left in right
            if op == "+" and (isinstance(left, str) or isinstance(right, str)):
                return string(left) + string(right)
            if op == "+" and isinstance(left, dict) and isinstance(right, dict):
                return {**left, **right}
            if op == "+" and isinstance(left, list) and isinstance(right, list):
                return left + right
            if op == "..":
                if type(left) is not int or type(right) is not int or abs(right - left) > 1000:
                    raise ValueError("Range expansion requires at most 1001 integers")
                return list(
                    range(left, right + (1 if right >= left else -1), 1 if right >= left else -1)
                )
            if op in {"<", "<=", ">", ">="}:
                if not (
                    (type(left) in (int, float) and type(right) in (int, float))
                    or (isinstance(left, str) and isinstance(right, str))
                ):
                    raise ValueError("Incompatible comparison types")
                return {
                    "<": lambda: left < right,
                    "<=": lambda: left <= right,
                    ">": lambda: left > right,
                    ">=": lambda: left >= right,
                }[op]()
            if type(left) is not int or type(right) is not int:
                raise ValueError("Bounded arithmetic requires integers")
            if op == "+":
                return left + right
            if op == "-":
                return left - right
            if op == "*":
                return left * right
            if op == "%":
                return (abs(left) % abs(right)) * (-1 if left < 0 else 1)
        if kind == "pure_call":
            obj = ev(item["receiver"])
            if obj is None and item.get("safe"):
                return None
            args = [ev(a) for a in item["args"]]
            name = item["name"]
            if isinstance(obj, list) and name in {
                "add",
                "addAll",
                "remove",
                "removeAt",
                "removeElement",
                "clear",
                "leftShift",
            }:
                changed(obj)
            if isinstance(obj, dict):
                if (
                    (name == "put" and len(args) == 2 and args[0] not in obj)
                    or (name == "remove" and len(args) == 1 and args[0] in obj)
                    or (name == "clear" and not args and obj)
                ):
                    changed(obj)
                if (
                    name in {"putAll", "leftShift"}
                    and len(args) == 1
                    and isinstance(args[0], dict)
                    and any(key not in obj for key in args[0])
                ):
                    changed(obj)
            if name in {"collect", "findAll", "collectEntries", "any", "every", "find", "each"}:
                if not isinstance(obj, (list, dict)) or len(obj) > 1000 or len(args) != 1:
                    raise ValueError("Collection closure requires at most 1000 list/map entries")
                closure = args[0]
                if (
                    not isinstance(closure, dict)
                    or closure.get("kind") != "closure"
                    or invoke is None
                ):
                    raise ValueError("Collection operation requires a source-known closure")
                names = closure["parameters"]
                revision = versions.get(id(obj), 0)
                results: Any = (
                    {}
                    if name == "collectEntries" or (name == "findAll" and isinstance(obj, dict))
                    else []
                )
                for key in list(obj):
                    entry = {"key": key, "value": obj[key]} if isinstance(obj, dict) else key
                    if isinstance(obj, dict) and len(names) == 2:
                        arguments = dict(zip(names, (key, obj[key]), strict=True))
                    elif len(names) == 1:
                        arguments = {names[0]: entry}
                    else:
                        raise ValueError("Closure arity does not match collection")
                    result = invoke(closure["plan"], arguments)
                    if versions.get(id(obj), 0) != revision:
                        raise ValueError(
                            "Structural mutation during collection iteration is unsupported"
                        )
                    if name == "collect":
                        results.append(result)
                    elif name == "collectEntries":
                        if isinstance(result, dict):
                            results.update(result)
                        elif isinstance(result, list) and len(result) == 2:
                            results[result[0]] = result[1]
                        else:
                            raise ValueError("collectEntries requires a map or key/value pair")
                    elif name == "findAll" and truth(result):
                        if isinstance(obj, dict):
                            results[key] = obj[key]
                        else:
                            results.append(key)
                    elif name in {"any", "find"} and truth(result):
                        return True if name == "any" else entry
                    elif name == "every" and not truth(result):
                        return False
                if name == "each":
                    return obj
                if name in {"any", "every", "find"}:
                    return {"any": False, "every": True, "find": None}[name]
                return results
            if name in {"put", "putAll", "remove", "clear", "leftShift"} and isinstance(obj, dict):
                if name == "put" and len(args) == 2:
                    old = obj.get(args[0])
                    obj[args[0]] = args[1]
                    return old
                if name in {"putAll", "leftShift"} and len(args) == 1 and isinstance(args[0], dict):
                    obj.update(args[0])
                    return obj if name == "leftShift" else None
                if name == "remove" and len(args) == 1:
                    return obj.pop(args[0], None)
                if name == "clear" and not args:
                    obj.clear()
                    return None
            if isinstance(obj, list):
                if name in {"add", "leftShift"} and len(args) == 1:
                    obj.append(args[0])
                    return obj if name == "leftShift" else True
                if (
                    name == "add"
                    and len(args) == 2
                    and type(args[0]) is int
                    and 0 <= args[0] <= len(obj)
                ):
                    obj.insert(args[0], args[1])
                    return None
                if name == "addAll" and len(args) in {1, 2} and isinstance(args[-1], list):
                    index = len(obj) if len(args) == 1 else args[0]
                    if type(index) is not int or not 0 <= index <= len(obj):
                        raise ValueError("Invalid insertion index")
                    incoming = list(args[-1])
                    obj[index:index] = incoming
                    return bool(incoming)
                if name in {"remove", "removeAt"} and len(args) == 1 and type(args[0]) is int:
                    if not 0 <= args[0] < len(obj):
                        raise ValueError("Invalid removal index")
                    return obj.pop(args[0])
                if name in {"remove", "removeElement"} and len(args) == 1:
                    for i, candidate in enumerate(obj):
                        if equal(candidate, args[0]):
                            obj.pop(i)
                            return True
                    return False
                if name == "clear" and not args:
                    obj.clear()
                    return None
            if name == "clone" and not args and isinstance(obj, (dict, list)):
                return obj.copy()
            if name == "toString" and not args and type(obj) in (str, bool, int, float, list, dict):
                return string(obj)
            if name == "capitalize" and not args and isinstance(obj, str):
                return obj[:1].upper() + obj[1:]
            if name == "substring" and isinstance(obj, str) and len(args) in {1, 2}:
                start, end = args[0], (
                    args[1] if len(args) == 2 else len(obj.encode("utf-16-le")) // 2
                )
                if (
                    type(start) is not int
                    or type(end) is not int
                    or not 0 <= start <= end <= len(obj.encode("utf-16-le")) // 2
                ):
                    raise ValueError("Invalid substring bounds")
                return obj.encode("utf-16-le")[start * 2 : end * 2].decode(
                    "utf-16-le", "surrogatepass"
                )
            if (
                name == "replace"
                and isinstance(obj, str)
                and len(args) == 2
                and all(isinstance(a, str) for a in args)
            ):
                return obj.replace(*args)
            if name in {"tokenize", "split"} and isinstance(obj, str):
                import re

                if not args or (name == "tokenize" and len(args) == 1 and isinstance(args[0], str)):
                    delimiters = args[0] if args else " \t\n\r\f"
                    return (
                        [part for part in re.split("[" + re.escape(delimiters) + "]+", obj) if part]
                        if delimiters
                        else ([obj] if obj else [])
                    )
                if name == "split" and len(args) in {1, 2} and isinstance(args[0], str):
                    # Only the shared Java/Python regex subset, validated during lowering.
                    pattern = args[0]
                    if not (
                        re.fullmatch(r"[A-Za-z0-9 ,;:/_=-]+", pattern)
                        or pattern in {r"\s+", r"\s*,\s*", r"\.", r"\|", "[,;]"}
                    ):
                        raise ValueError("Unsupported Java split regex")
                    limit = args[1] if len(args) == 2 else 0
                    if type(limit) is not int:
                        raise ValueError("split limit must be an integer")
                    if obj == "":
                        return [""]
                    result = re.split(
                        pattern, obj, maxsplit=limit - 1 if limit > 0 else 0, flags=re.ASCII
                    )
                    if limit == 1:
                        result = [obj]
                    if limit == 0:
                        while result and result[-1] == "":
                            result.pop()
                    return result
            if name in {"get", "getOrDefault"} and isinstance(obj, dict) and len(args) in (1, 2):
                if name == "get" and len(args) == 2 and args[0] not in obj:
                    changed(obj)
                    obj[args[0]] = args[1]
                return obj.get(args[0], args[1] if len(args) == 2 else None)
            if name == "get" and isinstance(obj, list) and len(args) == 1 and type(args[0]) is int:
                if not 0 <= args[0] < len(obj):
                    raise ValueError("Invalid list get index")
                return obj[args[0]]
            if name == "size" and not args and isinstance(obj, (dict, list, str)):
                return len(obj)
            if name == "isEmpty" and not args and isinstance(obj, (dict, list, str)):
                return len(obj) == 0
            if (
                name in {"contains", "containsKey"}
                and len(args) == 1
                and isinstance(obj, (dict, list, str))
            ):
                return args[0] in obj
            if name == "trim" and not args and isinstance(obj, str):
                return obj.strip("".join(chr(i) for i in range(33)))
            if name == "toLowerCase" and not args and isinstance(obj, str):
                return obj.lower()
            if name == "toUpperCase" and not args and isinstance(obj, str):
                return obj.upper()
            if name == "startsWith" and len(args) == 1 and isinstance(obj, str):
                return obj.startswith(args[0])
            if name == "endsWith" and len(args) == 1 and isinstance(obj, str):
                return obj.endswith(args[0])
            if name == "join" and len(args) == 1 and isinstance(obj, list):
                return str(args[0]).join(string(v) for v in obj)
            if name == "keySet" and not args and isinstance(obj, dict):
                return list(obj)
            if name == "values" and not args and isinstance(obj, dict):
                return list(obj.values())
            raise ValueError("Unsupported pure operation arguments: " + name)
        raise ValueError("Unsupported value expression: " + kind)

    return ev(node)
