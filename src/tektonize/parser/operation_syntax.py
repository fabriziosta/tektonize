"""Small, lossless scanner for the supported operation grammar.

This is not a Groovy evaluator. Strings and comments are atomic, delimiters must
balance, and callers reject syntax outside their explicitly supported subset.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


class UnsupportedSyntax(ValueError):
    """An operation cannot be lowered without changing its meaning."""

    def __init__(self, message: str, *, blockers: list[dict[str, object]] | None = None) -> None:
        super().__init__(message)
        self.blockers = blockers or []


@dataclass(frozen=True)
class Token:
    text: str
    start: int
    end: int
    kind: str = "code"


def tokens(text: str) -> list[Token]:
    out: list[Token] = []
    i = 0
    while i < len(text):
        start = i
        if text[i].isspace():
            i += 1
            continue
        if text.startswith("//", i):
            end = text.find("\n", i)
            i = len(text) if end < 0 else end
            continue
        if text.startswith("/*", i):
            end = text.find("*/", i + 2)
            if end < 0:
                raise UnsupportedSyntax("unterminated comment")
            i = end + 2
            continue
        if text[i] in "\"'":
            quote = text[i] * (3 if text.startswith(text[i] * 3, i) else 1)
            i += len(quote)
            while i < len(text):
                if text[i] == "\\":
                    i += 2
                elif text.startswith(quote, i):
                    i += len(quote)
                    break
                else:
                    i += 1
            else:
                raise UnsupportedSyntax("unterminated string")
            out.append(Token(text[start:i], start, i, "string"))
            continue
        match = re.match(
            r"[A-Za-z_$][\w$]*|\d+(?:\.\d+)?|==|!=|<=|>=|->|&&|\|\||\?\.|\?:|\.\.|<<", text[i:]
        )
        i += len(match.group()) if match else 1
        out.append(Token(text[start:i], start, i))
    return out


def closing(ts: list[Token], start: int) -> int:
    pairs = {"(": ")", "[": "]", "{": "}"}
    stack: list[str] = []
    for i in range(start, len(ts)):
        t = ts[i]
        if t.kind == "string":
            continue
        if t.text in pairs:
            stack.append(pairs[t.text])
        elif t.text in pairs.values():
            if not stack or stack.pop() != t.text:
                raise UnsupportedSyntax("unbalanced delimiters")
            if not stack:
                return i
    raise UnsupportedSyntax("unclosed delimiter")


def strip_block(text: str) -> str:
    ts = tokens(text)
    if ts and ts[0].text == "{" and closing(ts, 0) == len(ts) - 1:
        return text[ts[0].end : ts[-1].start]
    return text


def split_top(text: str, separator: str = ",", *, statements: bool = False) -> list[str]:
    ts = tokens(text)
    if not ts:
        return []
    out: list[str] = []
    start = 0
    i = 0
    while i < len(ts):
        token = ts[i]
        if token.kind != "string" and token.text in "([{":
            i = closing(ts, i)
            token = ts[i]
        split = token.text == separator and token.kind != "string"
        next_token = ts[i + 1] if i + 1 < len(ts) else None
        if statements and next_token:
            newline = "\n" in text[token.end : next_token.start]
            continuation = token.text in {"=", ",", ".", "+", "?", ":", "->", "&&", "||"}
            continuation |= next_token.text in {".", "else", "catch", "finally"}
            split |= newline and not continuation
        if split:
            end = i if token.text == separator else i + 1
            if end > start:
                # Reconstruct using original gaps, excluding comments only at edges.
                out.append(text[ts[start].start : ts[end - 1].end].strip())
            start = i + 1
        i += 1
    if start < len(ts):
        out.append(text[ts[start].start : ts[-1].end].strip())
    return out


def statements(body: str) -> list[str]:
    return split_top(strip_block(body), ";", statements=True)


@dataclass
class Call:
    name: str
    receiver: str
    args: list[str]
    named: dict[str, str]
    body: str | None = None


def parse_call(text: str) -> Call | None:
    ts = tokens(text.strip().rstrip(";"))
    if not ts or ts[0].kind == "string":
        return None
    i = 0
    names: list[str] = []
    while i < len(ts) and re.fullmatch(r"[A-Za-z_]\w*", ts[i].text):
        names.append(ts[i].text)
        i += 1
        if i < len(ts) and ts[i].text == ".":
            i += 1
        else:
            break
    if not names or i == len(ts):
        return None
    if ts[i].text in {
        "+",
        "-",
        "*",
        "/",
        "%",
        "==",
        "!=",
        "<=",
        ">=",
        "<",
        ">",
        "&&",
        "||",
        "?:",
        "?",
        "?.",
        "..",
        "in",
        "as",
        "instanceof",
        "=",
        "<<",
    }:
        return None
    # A subscript immediately after a name is an access, not a command argument.
    if ts[i].text == "[" and ts[i - 1].end == ts[i].start:
        return None
    # Token offsets refer to the stripped input.
    text = text.strip().rstrip(";")
    arg_text = ""
    body = None
    if i < len(ts) and ts[i].text == "(":
        end = closing(ts, i)
        arg_text = text[ts[i].end : ts[end].start]
        i = end + 1
    elif i < len(ts) and ts[i].text != "{":
        # Command-style call. A closure, if present, starts at top level.
        start = i
        while i < len(ts):
            if ts[i].text == "{" and ts[i].kind != "string":
                break
            if ts[i].text in {"[", "("} and ts[i].kind != "string":
                i = closing(ts, i)
            i += 1
        arg_text = text[ts[start].start : ts[i - 1].end] if i > start else ""
    if i < len(ts) and ts[i].text == "{":
        end = closing(ts, i)
        body = text[ts[i].end : ts[end].start]
        i = end + 1
    if i != len(ts):
        return None
    args: list[str] = []
    named: dict[str, str] = {}
    for arg in split_top(arg_text):
        ats = tokens(arg)
        if (
            len(ats) >= 3
            and ats[1].text == ":"
            and (ats[0].kind == "string" or re.fullmatch(r"[A-Za-z_]\w*", ats[0].text))
        ):
            key = ats[0].text.strip("'\"")
            if key in named:
                raise UnsupportedSyntax("duplicate named argument")
            named[key] = arg[ats[1].end :].strip()
        else:
            args.append(arg)
    return Call(names[-1], ".".join(names[:-1]), args, named, body)


def literal_string(text: str) -> tuple[str, bool]:
    """Decode a Groovy quoted literal; retain escaped dollars for interpolation."""
    ts = tokens(text)
    if len(ts) != 1 or ts[0].kind != "string":
        raise UnsupportedSyntax("expected a complete string literal")
    raw = ts[0].text
    quote = raw[0] * (3 if raw.startswith(raw[0] * 3) else 1)
    body = raw[len(quote) : -len(quote)]

    def decode(m: re.Match[str]) -> str:
        c = m.group(1)
        return {
            "n": "\n",
            "r": "\r",
            "t": "\t",
            "b": "\b",
            "f": "\f",
            "\\": "\\",
            "'": "'",
            '"': '"',
            "$": "\x00$",
        }.get(c, "\\" + c)

    return re.sub(r"\\(.)", decode, body, flags=re.DOTALL), quote[0] == '"'
