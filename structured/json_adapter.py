"""JSON adapter: RFC 8259, with source ranges.

Why not ``json.loads``: the standard parser drops duplicate keys, turns every number into a float or int (losing the lexeme), and reports no
positions. This scanner is strict RFC 8259 (no comments, no trailing commas, no NaN, no leading zeros, control characters rejected), keeps
every member in source order including duplicates, never converts numbers, and records the code-point span of every value and key.

It is iterative: nesting depth is limited by :class:`Limits`, never by Python's recursion limit, so ``[[[[…`` a million deep is an ordinary
diagnostic. String values are decoded lazily, only when asked for, with the standard library on the exact lexeme.
"""
from __future__ import annotations

import json
import math
import re
from typing import Any

from .model import DEFAULT_LIMITS, LineIndex, Limits, Model, Node, ParseResult, fatal

_WS = re.compile(r"[ \t\n\r]*")
_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
# Unrolled loop: linear time, no ambiguity, so an unterminated string can never cause catastrophic backtracking.
_STRING = re.compile(r'"[^"\\\x00-\x1f]*(?:\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})[^"\\\x00-\x1f]*)*"')
_LONE_SURROGATE = re.compile(r"\\u[dD][89abAB][0-9a-fA-F]{2}(?!\\u[dD][c-fC-F][0-9a-fA-F]{2})|(?<!\\u[dD][89abAB][0-9a-fA-F]{2})\\u[dD][c-fC-F][0-9a-fA-F]{2}")
_ATOMS = {"t": ("true", "boolean"), "f": ("false", "boolean"), "n": ("null", "null")}
MAX_SAFE_INTEGER = 2 ** 53
LONG_INTEGER = 4_000                      # digits; Python refuses to convert more than 4,300 to an int


def _bad_string(src: str, p: int) -> tuple[int, str, str]:
    """Slow, exact explanation of why the string starting at ``p`` is not valid. Only runs on the failure path."""
    i = p + 1
    n = len(src)
    while i < n:
        c = src[i]
        if c == '"':
            break
        if c == "\\":
            if i + 1 >= n:
                return i, "json.unterminated_string", "The string is not closed."
            e = src[i + 1]
            if e == "u":
                if not re.fullmatch(r"[0-9a-fA-F]{4}", src[i + 2:i + 6]):
                    return i, "json.bad_escape", "A \\u escape needs exactly four hexadecimal digits."
                i += 6
                continue
            if e not in '"\\/bfnrt':
                return i, "json.bad_escape", f"'\\{e}' is not a valid escape sequence."
            i += 2
            continue
        if ord(c) < 0x20:
            return i, "json.control_character", f"A raw control character (U+{ord(c):04X}) must be written as an escape inside a string."
        i += 1
    return p, "json.unterminated_string", "The string is not closed."


def parse_json(source: str, limits: Limits = DEFAULT_LIMITS, first_id: int = 1) -> ParseResult:
    n = len(source)
    if n > limits.max_source_chars:
        return fatal(source, "limit.source_size", f"The source has {n:,} characters; the limit is {limits.max_source_chars:,}.", 0, 0)
    ws = _WS.match
    nodes: dict[int, Node] = {}
    notes: list[tuple[str, str, str, int, int, int | None, str]] = []      # deferred interop/duplicate diagnostics
    ident = first_id
    bom = source.startswith("﻿")
    p = ws(source, 1 if bom else 0).end()

    stack: list[Node] = []                    # open containers
    seen: list[dict[str, int]] = []           # per open object: key text → first member id (duplicate detection)
    root: int | None = None
    need_key = False                          # inside an object, expecting a member name next

    def err(code: str, message: str, at: int, end: int | None = None) -> ParseResult:
        return fatal(source, code, message, at, end)

    def describe(at: int) -> str:
        if at >= n:
            return "the end of the text"
        c = source[at]
        return f"'{c}'" if c.isprintable() else f"U+{ord(c):04X}"

    pending_key: tuple[str, int, int] | None = None
    while True:
        # ------------------------------------------------------------------ a value (or, inside an object, a member name) is expected at p
        if p >= n:
            return err("json.unexpected_end", "The text ends where a value was expected." if root is None and not stack
                       else "The text ends before the structure is closed.", n, n)
        key: tuple[str, int, int] | None = None
        if need_key:
            if source[p] != '"':
                return err("json.expected_key", f"Expected a member name in double quotes, found {describe(p)}.", p)
            m = _STRING.match(source, p)
            if m is None:
                at, code, msg = _bad_string(source, p)
                return err(code, msg, at)
            if m.end() - m.start() > limits.max_scalar_chars:
                return err("limit.scalar_size", "A member name is longer than the limit.", p)
            raw_key = source[p:m.end()]
            q = ws(source, m.end()).end()
            if q >= n or source[q] != ":":
                return err("json.expected_colon", f"Expected ':' after the member name, found {describe(q)}.", q)
            key = (json.loads(raw_key) if "\\" in raw_key else raw_key[1:-1], p, m.end())
            p = ws(source, q + 1).end()
            if p >= n:
                return err("json.unexpected_end", "The text ends where a value was expected.", n, n)
            need_key = False
        c = source[p]
        parent = stack[-1] if stack else None
        if ident - first_id >= limits.max_nodes:
            return err("limit.nodes", f"The structure has more than {limits.max_nodes:,} elements.", p)

        def new(kind: str, start: int, end: int) -> Node:
            nonlocal ident
            node = Node(ident, kind, parent.id if parent else None, start, end)
            if key is not None:
                node.key, node.kstart, node.kend = key
            if parent is not None:
                node.index = len(parent.children)
                parent.children.append(node.id)
                if key is not None:
                    firsts = seen[-1]
                    if key[0] in firsts:
                        first = nodes[firsts[key[0]]]
                        notes.append(("warning", "json.duplicate_key",
                                      f"Duplicate member name {source[key[1]:key[2]]}: the first occurrence is at line {{first}}. "
                                      "RFC 8259 says names SHOULD be unique; parsers disagree on which value wins.",
                                      key[1], key[2], node.id, str(first.kstart)))
                    else:
                        firsts[key[0]] = node.id
            nodes[node.id] = node
            ident += 1
            return node

        finished: Node | None = None
        if c == "{" or c == "[":
            if len(stack) >= limits.max_depth:
                return err("limit.depth", f"Nesting is deeper than the limit of {limits.max_depth} levels.", p)
            node = new("object" if c == "{" else "array", p, p)
            stack.append(node)
            seen.append({})
            if root is None:
                root = node.id
            p = ws(source, p + 1).end()
            close = "}" if c == "{" else "]"
            if p < n and source[p] == close:                   # empty container
                node.end = p + 1
                stack.pop()
                seen.pop()
                finished = node
                p += 1
            else:
                need_key = c == "{"
                continue
        elif c == '"':
            m = _STRING.match(source, p)
            if m is None:
                at, code, msg = _bad_string(source, p)
                return err(code, msg, at)
            if m.end() - m.start() > limits.max_scalar_chars:
                return err("limit.scalar_size", "A string is longer than the limit.", p)
            finished = new("string", p, m.end())
            if "\\u" in source[p:m.end()] and _LONE_SURROGATE.search(source, p, m.end()):
                notes.append(("warning", "json.lone_surrogate", "The string contains an unpaired surrogate escape. It is legal JSON "
                              "but cannot be encoded as UTF-8, and parsers handle it differently.", p, m.end(), finished.id, ""))
            p = m.end()
        elif c == "-" or "0" <= c <= "9":
            m = _NUMBER.match(source, p)
            if m is None:
                return err("json.bad_number", "Not a valid JSON number (a digit must follow '-').", p)
            end = m.end()
            if end < n and source[end] in "0123456789.eE+-":
                return err("json.bad_number", "Not a valid JSON number (no leading zeros, no trailing '.', exponent needs digits).", p)
            finished = new("number", p, end)
            lexeme = source[p:end]
            if "." not in lexeme and "e" not in lexeme and "E" not in lexeme:
                if len(lexeme.lstrip("-")) > LONG_INTEGER:
                    notes.append(("warning", "json.number_range", f"This integer has more than {LONG_INTEGER:,} digits. Writer keeps the exact text; "
                                  "schema validation reads it as too large to hold.", p, end, finished.id, ""))
                elif abs(int(lexeme)) > MAX_SAFE_INTEGER:
                    notes.append(("info", "json.integer_precision", "This integer is outside ±2⁵³; parsers that read numbers as IEEE 754 "
                                  "doubles (JavaScript, for one) will round it. Writer keeps the exact text.", p, end, finished.id, ""))
            else:
                try:
                    if math.isinf(float(lexeme)):
                        notes.append(("warning", "json.number_range", "This number is outside the range of an IEEE 754 double.", p, end, finished.id, ""))
                except OverflowError:
                    notes.append(("warning", "json.number_range", "This number is outside the range of an IEEE 754 double.", p, end, finished.id, ""))
            p = end
        elif c in _ATOMS:
            word, kind = _ATOMS[c]
            if not source.startswith(word, p) or (p + len(word) < n and source[p + len(word)].isalnum()):
                return err("json.bad_literal", f"Expected '{word}' (JSON literals are lower-case).", p)
            finished = new(kind, p, p + len(word))
            p += len(word)
        else:
            return err("json.unexpected_character", f"Expected a value, found {describe(p)}.", p)

        # ------------------------------------------------------------------ a value is complete: what may follow?
        if root is None:
            root = finished.id
        while True:
            p = ws(source, p).end()
            if not stack:
                if p < n:
                    return err("json.trailing_content", f"Unexpected {describe(p)} after the end of the JSON value.", p)
                break
            top = stack[-1]
            closer = "}" if top.kind == "object" else "]"
            if p >= n:
                return err("json.unexpected_end", f"The text ends before the {'object' if top.kind == 'object' else 'array'} is closed "
                           f"(opened at line {LineIndex(source).locate(top.start)[0]}).", n, n)
            if source[p] == ",":
                comma = p
                p = ws(source, p + 1).end()
                if p < n and source[p] == closer:
                    return err("json.trailing_comma", "A trailing comma is not allowed in JSON.", comma)
                need_key = top.kind == "object"
                break
            if source[p] == closer:
                top.end = p + 1
                stack.pop()
                seen.pop()
                p += 1
                finished = top
                continue
            return err("json.expected_separator", f"Expected ',' or '{closer}', found {describe(p)}.", p)
        if not stack:
            break

    assert root is not None
    lines = LineIndex(source)
    model = Model("json", "rfc8259", source, root, nodes, lines, meta={"bom": bom}, next_id=ident)
    for severity, code, message, start, end, node, extra in notes:
        if code == "json.duplicate_key":
            message = message.replace("{first}", str(lines.locate(int(extra))[0]))
        model.diagnose(severity, code, message, start, end, kind="interop" if severity != "error" else "syntax", node=node,
                       limit=limits.max_diagnostics)
    if bom:
        model.diagnose("info", "json.bom", "The text starts with a byte-order mark. RFC 8259 forbids adding one; parsers may ignore it. "
                       "Writer keeps it.", 0, 1, kind="interop")
    return ParseResult(model, model.diagnostics)


def decode_scalar(model: Model, node: Node, exact: bool = False) -> Any:
    """The Python value of a JSON atom. Numbers are int/float by their lexeme; use ``model.text(node)`` for the exact original.

    With ``exact`` a number with a fraction or exponent that a float cannot hold without changing it (more than 17 significant digits, or beyond
    the float range) becomes a ``Decimal``, so comparisons in validation use what the author wrote."""
    text = model.source[node.start:node.end]
    if node.kind == "string":
        return json.loads(text)
    if node.kind == "number":
        if not any(c in text for c in ".eE") and len(text.lstrip("-")) <= LONG_INTEGER:
            return int(text)
        value = float(text)
        if exact:
            from decimal import Decimal, InvalidOperation
            try:
                dec = Decimal(text)
                if value in (float("inf"), float("-inf")) or Decimal(repr(value)) != dec:
                    return dec
            except InvalidOperation:
                pass
        return value
    if node.kind == "boolean":
        return text == "true"
    if node.kind == "null":
        return None
    raise ValueError(f"{node.kind} is not a scalar")


def to_python(model: Model, node: Node | None = None, exact: bool = False) -> Any:
    """The whole subtree as plain Python (last duplicate wins, as most parsers do). Iterative. For validation, not for serialising."""
    node = node or model.nodes[model.root]
    out: dict[int, Any] = {}
    order = list(model.walk(node.id))
    for current in reversed(order):                         # children are built before their parents
        if current.kind == "object":
            d: dict[str, Any] = {}
            for ident in current.children:
                child = model.nodes[ident]
                d[child.key or ""] = out.pop(ident)
            out[current.id] = d
        elif current.kind == "array":
            out[current.id] = [out.pop(i) for i in current.children]
        else:
            out[current.id] = decode_scalar(model, current, exact)
    return out[node.id]
