"""JSON edit planner: turns a structural operation into text patches that touch only what must change.

The operation vocabulary is the one in ``edit.py``. Addressing follows RFC 6901 (pointers) for paths; the semantics follow RFC 6902's
``add``/``remove``/``replace``/``move``/``copy`` (insert/remove/replace/move/duplicate here) but are applied to *text*, so the author's
formatting, key order and number lexemes are untouched everywhere else. Each planner returns patches against the *given* model's source.
"""
from __future__ import annotations

import json
import re
from typing import Any

from .model import Model, Node
from .patch import EditError, Patch

NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?\Z")
TYPES = ("object", "array", "string", "number", "boolean", "null")


def line_indent(source: str, offset: int) -> str:
    """The leading whitespace of the line holding ``offset``."""
    start = source.rfind("\n", 0, offset) + 1
    end = start
    while end < len(source) and source[end] in " \t":
        end += 1
    return source[start:end]


def member_start(node: Node) -> int:
    return node.kstart if node.kstart >= 0 else node.start


def style_of(model: Model) -> dict[str, str]:
    """The document's own layout: indent unit, ``": "`` vs ``":"``, inline separator. Read from the source, never imposed."""
    src = model.source
    unit, colon, inline = "  ", ": ", ", "
    seen_unit = seen_colon = seen_inline = False
    for node in model.nodes.values():
        if node.kind not in ("object", "array") or not node.children:
            continue
        first = model.nodes[node.children[0]]
        a, b = node.start, member_start(first)
        if "\n" in src[a:b] and not seen_unit:
            inner = line_indent(src, b)
            outer = line_indent(src, node.start)
            if inner.startswith(outer) and len(inner) > len(outer):
                unit, seen_unit = inner[len(outer):], True
        if first.kstart >= 0 and not seen_colon:
            colon, seen_colon = src[first.kend:first.start], True
        if len(node.children) > 1 and "\n" not in src[node.start:node.end] and not seen_inline:
            second = model.nodes[node.children[1]]
            gap = src[first.end:member_start(second)]
            if gap.startswith(","):
                inline, seen_inline = gap, True
        if seen_unit and seen_colon and seen_inline:
            break
    return {"unit": unit, "colon": colon if ":" in colon else ": ", "inline": inline if inline.startswith(",") else ", "}


def is_multiline(model: Model) -> bool:
    return "\n" in model.source.strip()


def emit(value: Any, st: dict[str, str], ml: bool, indent: str) -> str:
    """JSON text for a Python value in the document's own style (``indent`` is the indentation of the line it starts on)."""
    if isinstance(value, dict):
        if not value:
            return "{}"
        items = [f"{json.dumps(k, ensure_ascii=False)}{st['colon']}{emit(v, st, ml, indent + st['unit'])}" for k, v in value.items()]
        return _wrap("{", "}", items, st, ml, indent)
    if isinstance(value, list):
        if not value:
            return "[]"
        return _wrap("[", "]", [emit(v, st, ml, indent + st["unit"]) for v in value], st, ml, indent)
    return json.dumps(value, ensure_ascii=False)


def _wrap(open_: str, close: str, items: list[str], st: dict[str, str], ml: bool, indent: str) -> str:
    if ml:
        inner = indent + st["unit"]
        return open_ + "\n" + inner + (",\n" + inner).join(items) + "\n" + indent + close
    return open_ + st["inline"].join(items) + close


def spec_text(spec: dict[str, Any], st: dict[str, str], ml: bool, indent: str) -> str:
    """JSON text for a value specification: ``{"type": …, "value": …}``, ``{"raw": "1.50"}`` or ``{"json": <any JSON value>}``."""
    if not isinstance(spec, dict):
        raise EditError("bad_value", "A value needs a type.")
    if "raw" in spec:                                       # exact text, validated by re-parsing later; numbers keep their lexeme
        return str(spec["raw"])
    if "json" in spec:
        return emit(spec["json"], st, ml, indent)
    kind = spec.get("type")
    if kind == "object":
        return "{}"
    if kind == "array":
        return "[]"
    if kind == "null":
        return "null"
    if kind == "boolean":
        return "true" if spec.get("value") in (True, "true") else "false"
    if kind == "number":
        raw = str(spec.get("value", 0))
        if not NUMBER.match(raw):
            raise EditError("bad_number", f"'{raw}' is not a valid JSON number.")
        return raw
    if kind == "string":
        return json.dumps(str(spec.get("value", "")), ensure_ascii=False)
    raise EditError("bad_type", f"Unknown value type {kind!r}; use one of {', '.join(TYPES)}.")


def _need_container(model: Model, node: Node) -> None:
    if node.kind not in ("object", "array"):
        raise EditError("not_container", "Only an object or an array can hold members.", node=node.id)


def _key_check(model: Model, parent: Node, key: str | None, skip: int | None = None) -> None:
    if parent.kind == "object":
        if key is None:
            raise EditError("key_required", "A member of an object needs a name.", node=parent.id)
        for c in parent.children:
            if c != skip and model.nodes[c].key == key:
                raise EditError("duplicate_key", f"The object already has a member named '{key}'.", node=parent.id)
    elif key is not None:
        raise EditError("key_not_allowed", "An array item has no name.", node=parent.id)


def member_text(model: Model, node: Node, parent_kind: str | None = None) -> str:
    return model.source[member_start(node):node.end]


def reindent(text: str, old: str, new: str) -> str:
    """Shift the continuation lines of a multi-line snippet from one base indentation to another."""
    if "\n" not in text or old == new:
        return text
    head, *rest = text.split("\n")
    out = [head]
    for line in rest:
        if not line.strip():
            out.append(line)
        else:
            out.append(new + line[len(old):] if line.startswith(old) else new + line.lstrip(" \t"))
    return "\n".join(out)


def plan_insert(model: Model, parent: Node, index: int, key: str | None, value_text: str) -> list[Patch]:
    _need_container(model, parent)
    _key_check(model, parent, key)
    src = model.source
    st = style_of(model)
    n = len(parent.children)
    index = n if index < 0 or index > n else index
    member = (json.dumps(key, ensure_ascii=False) + st["colon"] if key is not None else "") + value_text
    if n == 0:
        ind = line_indent(src, parent.start)
        if is_multiline(model):
            inner = ind + st["unit"]
            member = reindent(member, "", "") if "\n" not in member else member
            return [Patch(parent.start + 1, parent.end - 1, "\n" + inner + member + "\n" + ind)]
        return [Patch(parent.start + 1, parent.end - 1, member)]
    first = model.nodes[parent.children[0]]
    ml = "\n" in src[parent.start:member_start(first)]
    if index == n:
        last = model.nodes[parent.children[-1]]
        gap = "\n" + line_indent(src, member_start(last)) if ml else _inline_gap(model, parent, st)
        return [Patch(last.end, last.end, "," + gap + member)]
    target = model.nodes[parent.children[index]]
    gap = "\n" + line_indent(src, member_start(target)) if ml else _inline_gap(model, parent, st)
    return [Patch(member_start(target), member_start(target), member + "," + gap)]


def _inline_gap(model: Model, parent: Node, st: dict[str, str]) -> str:
    kids = parent.children
    if len(kids) > 1:
        a, b = model.nodes[kids[0]], model.nodes[kids[1]]
        gap = model.source[a.end:member_start(b)]
        if gap.startswith(","):
            return gap[1:]
    return st["inline"][1:] if st["inline"].startswith(",") else " "


def plan_remove(model: Model, node: Node) -> list[Patch]:
    if node.parent is None:
        raise EditError("root", "The root value cannot be removed; replace it instead.", node=node.id)
    parent = model.nodes[node.parent]
    kids = parent.children
    j = kids.index(node.id)
    if len(kids) == 1:
        return [Patch(parent.start + 1, parent.end - 1, "")]
    if j < len(kids) - 1:
        return [Patch(member_start(node), member_start(model.nodes[kids[j + 1]]), "")]
    prev = model.nodes[kids[j - 1]]
    return [Patch(prev.end, node.end, "")]


def plan_replace(model: Model, node: Node, spec: dict[str, Any]) -> list[Patch]:
    st = style_of(model)
    ind = line_indent(model.source, member_start(node))
    return [Patch(node.start, node.end, spec_text(spec, st, is_multiline(model), ind))]


def plan_rename(model: Model, node: Node, new_key: str) -> list[Patch]:
    if node.parent is None or model.nodes[node.parent].kind != "object":
        raise EditError("not_member", "Only a member of an object has a name.", node=node.id)
    _key_check(model, model.nodes[node.parent], new_key, skip=node.id)
    return [Patch(node.kstart, node.kend, json.dumps(new_key, ensure_ascii=False))]


def plan_change_type(model: Model, node: Node, new_type: str, value: Any = None) -> list[Patch]:
    if new_type not in TYPES:
        raise EditError("bad_type", f"Unknown value type {new_type!r}.", node=node.id)
    if node.kind == new_type and value is None:
        return []
    if value is not None:
        spec: dict[str, Any] = {"type": new_type, "value": value} if new_type in ("string", "number", "boolean") else {"type": new_type}
    else:
        current = model.source[node.start:node.end]
        if new_type == "string":
            spec = {"type": "string", "value": json.loads(current) if node.kind == "string" else current if node.kind in ("number", "boolean", "null") else ""}
        elif new_type == "number":
            spec = {"type": "number", "value": current if node.kind == "number" else (json.loads(current) if node.kind == "string" and NUMBER.match(json.loads(current)) else 0)}
        elif new_type == "boolean":
            spec = {"type": "boolean", "value": current == "true" or (node.kind == "string" and json.loads(current).lower() == "true")}
        else:
            spec = {"type": new_type}
    if node.children and new_type not in ("object", "array"):
        pass                                                 # replacing a container with a scalar: the caller asked for it
    return plan_replace(model, node, spec)


# -- the dispatcher-facing API ---------------------------------------------------------------------------------------------------
def _child_indent(model: Model, parent: Node) -> str:
    """The indentation members of ``parent`` get: its first child's line when it has children, else one unit deeper than the parent."""
    st = style_of(model)
    if parent.children:
        first = model.nodes[parent.children[0]]
        if "\n" in model.source[parent.start:member_start(first)]:
            return line_indent(model.source, member_start(first))
        return ""
    return line_indent(model.source, parent.start) + st["unit"] if is_multiline(model) else ""


def plan_cut(model: Model, node: Node, op: dict[str, Any]):
    """(the value text, normalised to indentation 0, the patches that remove it, the member name)."""
    base = line_indent(model.source, member_start(node))
    return reindent(model.text(node), base, ""), plan_remove(model, node), node.key


def plan_paste(model: Model, parent: Node, index: int, key: str | None, raw: str, old_model: Model, old_node: Node) -> list[Patch]:
    return plan_insert(model, parent, index, key, reindent(raw, "", _child_indent(model, parent)))


def _unused_key(model: Model, parent: Node, base: str) -> str:
    taken = {model.nodes[c].key for c in parent.children}
    n, name = 1, f"{base}_copy"
    while name in taken:
        n += 1
        name = f"{base}_copy{n}"
    return name


def plan(model, op):
    from .edit import Plan, resolve
    kind = op.get("op")
    if kind == "replace":
        node = resolve(model, op)
        return Plan(plan_replace(model, node, op.get("value")), ("node", node.id, 0), "Change value")
    if kind == "set_text":
        node = resolve(model, op)
        return Plan([Patch(node.start, node.end, str(op.get("text", "")))], ("node", node.id, 0), "Edit value")
    if kind == "rename":
        node = resolve(model, op)
        return Plan(plan_rename(model, node, str(op.get("key", ""))), ("node", node.id, 0), "Rename")
    if kind == "change_type":
        node = resolve(model, op)
        return Plan(plan_change_type(model, node, str(op.get("type")), op.get("value")), ("node", node.id, 0), "Change type")
    if kind == "remove":
        node = resolve(model, op)
        parent = node.parent
        return Plan(plan_remove(model, node), ("node", parent, 0) if parent is not None else None, "Remove")
    if kind == "insert":
        parent = resolve(model, op, "parent", "parent_path")
        _need_container(model, parent)
        n = len(parent.children)
        index = op.get("index", -1)
        at = n if not isinstance(index, int) or index < 0 or index > n else index
        ind = _child_indent(model, parent)
        text = spec_text(op.get("value", {"type": "null"}), style_of(model), is_multiline(model), ind)
        return Plan(plan_insert(model, parent, at, op.get("key"), text), ("child", parent.id, at), "Insert")
    if kind == "duplicate":
        node = resolve(model, op)
        if node.parent is None:
            raise EditError("root", "The root value cannot be duplicated.", node=node.id)
        parent = model.nodes[node.parent]
        key = _unused_key(model, parent, node.key or "item") if parent.kind == "object" else None
        raw = reindent(model.text(node), line_indent(model.source, member_start(node)), _child_indent(model, parent))
        return Plan(plan_insert(model, parent, node.index + 1, key, raw), ("child", parent.id, node.index + 1), "Duplicate")
    raise EditError("unsupported", f"Unknown operation {kind!r} for JSON.")
