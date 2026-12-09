"""YAML edit planner: structural operations as text patches, so comments, anchors, tags, quoting styles, key order and every untouched
line survive byte for byte.

Block collections are edited by whole lines; flow collections by tokens. A layout the planner cannot edit safely (an explicit ``? key``,
a comment between a ``-`` and its value, an anchored element that would be duplicated, …) is refused with :class:`EditError`
(``layout`` / ``anchor``) instead of being guessed at. Every result is re-parsed by ``edit._commit`` before it is accepted.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from ruamel.yaml import YAML

from .edit import Plan, resolve
from .edit_json import NUMBER, line_indent
from .model import Model, Node
from .patch import EditError, Patch

_NOPY = object()
_NUMBER = re.compile(r"[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?\Z")
_ANCHOR = re.compile(r"[^\s,\[\]{}*&]+\Z")
_safe = YAML(typ="safe", pure=True)


# -- scalar and collection text ---------------------------------------------------------------------------------------------------
def _resolves_to(text: str, value: Any) -> bool:
    try:
        got = _safe.load(text)
    except Exception:
        return False
    return type(got) is type(value) and got == value


def _printable(c: str) -> bool:
    o = ord(c)
    return o in (0x9,) or 0x20 <= o <= 0x7E or 0xA0 <= o <= 0xD7FF or 0xE000 <= o <= 0xFFFD and o not in (0xFEFF,) or o >= 0x10000


def _dq(v: str) -> str:
    out = ['"']
    for c in v:
        if c == '"':
            out.append('\\"')
        elif c == "\\":
            out.append("\\\\")
        elif c == "\n":
            out.append("\\n")
        elif c == "\t":
            out.append("\\t")
        elif c == "\r":
            out.append("\\r")
        elif not _printable(c) or ord(c) in (0x2028, 0x2029, 0x85):
            o = ord(c)
            out.append(f"\\u{o:04X}" if o <= 0xFFFF else f"\\U{o:08X}")
        else:
            out.append(c)
    out.append('"')
    return "".join(out)


def _plain_ok(v: str, flow: bool) -> bool:
    if not v or v != v.strip() or v[0] in "-?:,[]{}#&*!|>'\"%@`" or ": " in v or " #" in v or v.endswith(":"):
        return False
    if flow and any(c in v for c in ",[]{}"):
        return False
    return all(_printable(c) and c != "\t" for c in v) and _resolves_to(v, v)


def scalar_text(v: Any, *, flow: bool = False, style: str = "plain") -> str:
    if v is None:
        return "null"
    if v is True:
        return "true"
    if v is False:
        return "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if v != v:
            return ".nan"
        if v in (float("inf"), float("-inf")):
            return ".inf" if v > 0 else "-.inf"
        text = repr(v)
        return text if _resolves_to(text, v) else f"{v:.17g}"
    if not isinstance(v, str):
        raise EditError("bad_value", f"Cannot write a {type(v).__name__} as YAML.")
    if style == "double":
        return _dq(v)
    if style == "single" and "\n" not in v and all(_printable(c) and c != "\t" for c in v):
        return "'" + v.replace("'", "''") + "'"
    return v if _plain_ok(v, flow) else _dq(v)


def _is_block(v: Any) -> bool:
    return isinstance(v, (dict, list)) and len(v) > 0


def _inline(v: Any, flow: bool = False) -> str:
    if isinstance(v, dict) and not v:
        return "{}"
    if isinstance(v, list) and not v:
        return "[]"
    return scalar_text(v, flow=flow)


def flow_text(v: Any) -> str:
    if isinstance(v, dict):
        return "{" + ", ".join(f"{scalar_text(str(k), flow=True)}: {flow_text(x)}" for k, x in v.items()) + "}"
    if isinstance(v, list):
        return "[" + ", ".join(flow_text(x) for x in v) + "]"
    return scalar_text(v, flow=True)


def block_lines(v: Any, unit: str) -> list[str]:
    """Block-style lines (indentation 0) for a non-empty dict or list."""
    lines: list[str] = []
    if isinstance(v, dict):
        for k, x in v.items():
            kt = scalar_text(str(k))
            if _is_block(x):
                lines.append(f"{kt}:")
                lines += [unit + line for line in block_lines(x, unit)]
            else:
                lines.append(f"{kt}: {_inline(x)}")
    else:
        for x in v:
            if _is_block(x):
                sub = block_lines(x, unit)
                lines.append("- " + sub[0])
                lines += ["  " + line for line in sub[1:]]
            else:
                lines.append(f"- {_inline(x)}")
    return lines


@dataclass(slots=True)
class Val:
    """A value ready to be written: python data (``py``) or text taken from a source (``first`` + ``rest`` or a ``block`` of lines)."""

    py: Any = _NOPY
    raw: str | None = None
    block: list[str] | None = None            # lines at indentation 0 of a block collection
    first: str = ""
    rest: list[str] = field(default_factory=list)   # continuation lines relative to the entry's indentation
    props: str = ""                           # "&anchor !tag" written before the value
    style: str = "plain"


def spec_val(spec: Any, unit: str, style: str = "plain") -> Val:
    if isinstance(spec, dict) and ("raw" in spec or "json" in spec or "type" in spec):
        if "raw" in spec:
            text = str(spec["raw"])
            if "\n" in text:
                raise EditError("raw_multiline", "A raw value must fit on one line.")
            return Val(raw=text, first=text)
        if "json" in spec:
            return from_py(spec["json"], unit, style)
        t, v = spec.get("type"), spec.get("value")
        if t == "object":
            return from_py(v if isinstance(v, dict) else {}, unit, style)
        if t == "array":
            return from_py(v if isinstance(v, list) else [], unit, style)
        if t == "string":
            return from_py("" if v is None else str(v), unit, style)
        if t == "boolean":
            return from_py(v if isinstance(v, bool) else str(v).lower() == "true", unit, style)
        if t == "null":
            return from_py(None, unit, style)
        if t == "number":
            text = "0" if v is None else str(v)
            if not (_NUMBER.match(text) or NUMBER.match(text)):
                raise EditError("bad_value", f"{text!r} is not a number.")
            return Val(raw=text, first=text)
        raise EditError("bad_value", f"Unknown value type {t!r}.")
    return from_py(spec, unit, style)


def from_py(v: Any, unit: str, style: str = "plain") -> Val:
    if _is_block(v):
        lines = block_lines(v, unit)
        return Val(py=v, block=lines, first=lines[0])
    if isinstance(v, str) and "\n" in v and style == "literal" and v.strip("\n") and not v.startswith((" ", "\n")) and \
            all(_printable(c) or c == "\n" for c in v):
        body = v.rstrip("\n")
        chomp = "|" if v.endswith("\n") and not v.endswith("\n\n") else "|-" if "\n" not in v[len(body):] else "|+"
        rest = ["  " + line if line else "" for line in body.split("\n")] + [""] * max(0, len(v) - len(body) - 1)
        return Val(py=v, first=chomp, rest=rest, style="literal")
    text = _inline(v, False) if not isinstance(v, str) else scalar_text(v, style=style)
    return Val(py=v, first=text)


def from_source(model: Model, node: Node) -> Val:
    """The element's own text, dedented so it can be written somewhere else."""
    src = model.source
    meta = node.meta or {}
    start = meta.get("content_start", node.start)
    props = src[node.start:start].strip() if start > node.start else ""
    if node.kind in ("mapping", "sequence") and meta.get("style") == "block":
        col = _col(src, start)
        lines = src[start:node.end].rstrip("\n").split("\n")
        out = [lines[0]]
        for line in lines[1:]:
            if line.strip() == "":
                out.append("")
            elif len(line) - len(line.lstrip(" ")) < col:
                raise EditError("layout", "This element is indented in a way that cannot be moved safely.", node=node.id)
            else:
                out.append(line[col:])
        return Val(block=out, first=out[0], props=props)
    text = src[start:node.end]
    lines = text.rstrip("\n").split("\n")
    base = _entry_col(model, node)
    rest = []
    for line in lines[1:]:
        if line.strip() == "":
            rest.append("")
        else:
            rest.append(line[base:] if len(line) - len(line.lstrip(" ")) >= base else line.lstrip(" "))
    return Val(first=lines[0], rest=rest, props=props, style=meta.get("style", "plain"))


# -- positions ---------------------------------------------------------------------------------------------------------------------
def _col(src: str, offset: int) -> int:
    return offset - (src.rfind("\n", 0, offset) + 1)


def _line_start(src: str, offset: int) -> int:
    return src.rfind("\n", 0, offset) + 1


def _eol(src: str, end: int) -> int:
    """The offset just after the line holding the last character of an element ending at ``end`` (len(src) when it is the last line)."""
    e = end - 1 if end > 0 and src[end - 1] == "\n" else end
    nl = src.find("\n", e)
    return len(src) if nl < 0 else nl + 1


def _dash_before(src: str, pos: int, node: Node) -> int:
    i = pos - 1
    while i >= 0 and src[i] in " \t\r\n":
        i -= 1
    if i >= 0 and src[i] == "-":
        return i
    raise EditError("layout", "This list item has a comment or an unusual layout before its value, which Writer does not edit.", node=node.id)


def _is_flow(node: Node) -> bool:
    return (node.meta or {}).get("style") == "flow"


def member_start(model: Model, node: Node) -> int:
    parent = model.nodes[node.parent] if node.parent is not None else None
    if parent is None:
        return node.start
    if parent.kind == "mapping":
        _no_explicit_key(model, node)
        return node.kstart
    if _is_flow(parent):
        return node.start
    return _dash_before(model.source, node.start, node)


def _no_explicit_key(model: Model, node: Node) -> None:
    i = node.kstart - 1
    while i >= 0 and model.source[i] in " \t":
        i -= 1
    if i >= 0 and model.source[i] == "?" and (i + 1 >= len(model.source) or model.source[i + 1] in " \t\n"):
        raise EditError("layout", "This entry uses an explicit '? key' form, which Writer does not edit.", node=node.id)


def _entry_col(model: Model, node: Node) -> int:
    return _col(model.source, member_start(model, node)) if node.parent is not None else 0


def _attach(src: str, ls: int) -> int:
    """Start of the comment lines directly above the line starting at ``ls`` (blank lines end the comment)."""
    pos = ls
    while pos > 0:
        prev_start = src.rfind("\n", 0, pos - 1) + 1
        if src[prev_start:pos].strip().startswith("#"):
            pos = prev_start
        else:
            break
    return pos


def _unit(model: Model) -> str:
    """The indentation step the document uses for nested block mappings (two spaces when it has none)."""
    best = None
    for n in model.nodes.values():
        if n.kind == "mapping" and not _is_flow(n) and n.parent is not None and n.children:
            par = model.nodes[n.parent]
            if par.kind == "mapping" and not _is_flow(par) and n.kstart >= 0 and "\n" in model.source[n.kend:n.start]:
                diff = _col(model.source, n.start) - _col(model.source, n.kstart)
                if diff > 0:
                    best = diff
                    break
    return " " * (best or 2)


# -- building entries ---------------------------------------------------------------------------------------------------------------
def entry_lines(key: str | None, val: Val, unit: str, parent_is_mapping: bool) -> list[str]:
    head = f"{scalar_text(key)}:" if parent_is_mapping else "-"
    props = f" {val.props}" if val.props else ""
    if val.block is not None:
        if parent_is_mapping:
            return [head + props] + [unit + line for line in val.block]
        if props:
            return [head + props] + ["  " + line for line in val.block]
        return [f"{head} {val.block[0]}"] + ["  " + line for line in val.block[1:]]
    first = f"{val.props} {val.first}".strip() if val.props else val.first
    return [f"{head} {first}".rstrip()] + list(val.rest)


def _check_key(model: Model, parent: Node, key: str | None, skip: int | None = None) -> None:
    if parent.kind == "mapping":
        if key is None:
            raise EditError("key_required", "An entry of a mapping needs a key.", node=parent.id)
        for c in parent.children:
            if c != skip and model.nodes[c].key == key:
                raise EditError("duplicate_key", f"The mapping already has the key '{key}'.", node=parent.id)
    elif key is not None:
        raise EditError("key_not_allowed", "A list item has no key.", node=parent.id)


def _need_collection(parent: Node) -> None:
    if parent.kind not in ("mapping", "sequence"):
        raise EditError("not_container", "Only a mapping or a list can contain other elements.", node=parent.id)


def plan_insert(model: Model, parent: Node, index: int, key: str | None, val: Val) -> list[Patch]:
    _need_collection(parent)
    _check_key(model, parent, key)
    src = model.source
    n = len(parent.children)
    at = n if not isinstance(index, int) or index < 0 or index > n else index
    mapping = parent.kind == "mapping"
    if _is_flow(parent):
        return _flow_insert(model, parent, at, key, val)
    if n == 0:
        raise EditError("layout", "An empty block collection cannot be filled in place.", node=parent.id)
    unit = _unit(model)
    first = model.nodes[parent.children[0]]
    ind = " " * _col(src, member_start(model, first))
    lines = entry_lines(key, val, unit, mapping)
    if at < n:
        c = model.nodes[parent.children[at]]
        ms = member_start(model, c)
        ls = _line_start(src, ms)
        if src[ls:ms].strip() == "":
            pos = _attach(src, ls) if at > 0 else ls
            return [Patch(pos, pos, "".join(ind + line + "\n" for line in lines))]
        return [Patch(ms, ms, lines[0] + "\n" + "".join(ind + line + "\n" for line in lines[1:]) + ind)]
    prev = model.nodes[parent.children[-1]]
    pos = _eol(src, prev.end)
    if pos > 0 and src[pos - 1] != "\n":
        return [Patch(pos, pos, "\n" + "\n".join(ind + line for line in lines))]
    return [Patch(pos, pos, "".join(ind + line + "\n" for line in lines))]


def _flow_item(parent: Node, key: str | None, val: Val) -> str:
    if val.raw is not None:
        body = val.raw
    elif val.py is not _NOPY:
        body = flow_text(val.py)
    elif val.block is None and not val.rest:
        body = f"{val.props} {val.first}".strip()
    else:
        raise EditError("layout", "A multi-line value cannot be written into an inline collection.")
    return f"{scalar_text(key, flow=True)}: {body}" if parent.kind == "mapping" else body


def _flow_insert(model: Model, parent: Node, at: int, key: str | None, val: Val) -> list[Patch]:
    src = model.source
    item = _flow_item(parent, key, val)
    start = (parent.meta or {}).get("content_start", parent.start)
    if not parent.children:
        return [Patch(start + 1, parent.end - 1, item)]
    if at < len(parent.children):
        ms = member_start(model, model.nodes[parent.children[at]])
        return [Patch(ms, ms, item + ", ")]
    last = model.nodes[parent.children[-1]]
    j = last.end
    while j < len(src) and src[j] in " \t\r\n":
        j += 1
    if j < len(src) and src[j] == ",":
        return [Patch(j + 1, j + 1, " " + item)]
    return [Patch(last.end, last.end, ", " + item)]


def plan_remove(model: Model, node: Node) -> list[Patch]:
    if node.parent is None:
        raise EditError("root", "The root value cannot be removed.", node=node.id)
    parent = model.nodes[node.parent]
    src = model.source
    if parent.kind == "stream":
        raise EditError("layout", "Documents of a stream are edited as text.", node=node.id)
    if _is_flow(parent):
        kids = parent.children
        ms = member_start(model, node)
        if len(kids) == 1:
            start = (parent.meta or {}).get("content_start", parent.start)
            return [Patch(start + 1, parent.end - 1, "")]
        if node.index == len(kids) - 1:
            prev = model.nodes[kids[-2]]
            return [Patch(prev.end, node.end, "")]
        nxt = member_start(model, model.nodes[kids[node.index + 1]])
        return [Patch(ms, nxt, "")]
    member_start(model, node)                                 # raises on layouts that are not editable
    if len(parent.children) == 1:
        empty = "{}" if parent.kind == "mapping" else "[]"
        start = (parent.meta or {}).get("content_start", parent.start)
        return [Patch(start, parent.end, empty)]
    ms = member_start(model, node)
    ls = _line_start(src, ms)
    if src[ls:ms].strip() == "":
        start = _attach(src, ls) if node.index > 0 else ls
        return [Patch(start, _eol(src, node.end), "")]
    nxt = model.nodes[parent.children[node.index + 1]] if node.index + 1 < len(parent.children) else None
    if nxt is None:
        raise EditError("layout", "This entry shares its line with a list marker and cannot be removed in place.", node=node.id)
    return [Patch(ms, member_start(model, nxt), "")]


def plan_replace_val(model: Model, node: Node, val: Val) -> list[Patch]:
    src = model.source
    unit = _unit(model)
    meta = node.meta or {}
    parent = model.nodes[node.parent] if node.parent is not None else None
    tail = "\n" if node.end > node.start and src[node.end - 1] == "\n" else ""
    begin = meta.get("content_start", node.start)
    if node.start == node.end and parent is not None and parent.kind == "mapping":        # `key:` with no value: the empty node sits after the line
        colon = src.find(":", node.kend)
        begin = end = colon + 1
    else:
        end = node.end
    old_props = src[node.start:begin].strip() if begin > node.start else ""
    flow_parent = parent is not None and _is_flow(parent)
    if val.block is not None and not flow_parent:
        if val.props == "" and old_props:
            val.props = old_props
        props = f" {val.props}" if val.props else ""
        if parent is None:
            return [Patch(begin if not old_props else node.start, end, (props.strip() + "\n" if props else "") + "\n".join(val.block) + tail)]
        if parent.kind == "mapping":
            col = _col(src, parent_entry_col(model, node))
            pad = " " * col + unit
            start = node.start if old_props else (src.find(":", node.kend) + 1 if node.start != node.end else begin)
            return [Patch(start, end, props + "\n" + "\n".join(pad + line for line in val.block) + tail)]
        col = _col(src, node.start)
        if props:
            return [Patch(node.start, end, props.strip() + "\n" + "\n".join(" " * col + line for line in val.block) + tail)]
        return [Patch(node.start, end, val.block[0] + "\n" + "".join(" " * col + line + "\n" for line in val.block[1:]).rstrip("\n") + tail
                      if len(val.block) > 1 else val.block[0] + tail)]
    if flow_parent:
        text = _flow_item_value(val)
        return [Patch(begin, end, text)]
    text = " ".join(x for x in (old_props if not val.props and meta.get("anchor") else val.props, val.first) if x)
    if val.rest:
        col = " " * (_entry_col(model, node) if parent is not None else 0)
        text += "\n" + "\n".join((col + line) if line else "" for line in val.rest)
    if begin == end and begin > 0 and src[begin - 1] not in " \t\n":
        text = " " + text
    return [Patch(begin, end, text + (tail if not text.endswith("\n") else ""))]


def parent_entry_col(model: Model, node: Node) -> int:
    """An offset on the line/column where this entry's key starts (so ``_col`` of it is the entry's indentation)."""
    return node.kstart


def _flow_item_value(val: Val) -> str:
    if val.raw is not None:
        return val.raw
    if val.py is not _NOPY:
        return flow_text(val.py)
    if val.block is None and not val.rest:
        return f"{val.props} {val.first}".strip()
    raise EditError("layout", "A multi-line value cannot be written into an inline collection.")


# -- the dispatcher-facing API -------------------------------------------------------------------------------------------------------
def _unused_key(model: Model, parent: Node, base: str) -> str:
    taken = {model.nodes[c].key for c in parent.children}
    n, name = 1, f"{base}_copy"
    while name in taken:
        n += 1
        name = f"{base}_copy{n}"
    return name


def plan_cut(model: Model, node: Node, op: dict[str, Any]):
    return from_source(model, node), plan_remove(model, node), node.key


def plan_paste(model: Model, parent: Node, index: int, key: str | None, raw: Val, old_model: Model, old_node: Node) -> list[Patch]:
    return plan_insert(model, parent, index, key, raw)


def _subtree_anchors(model: Model, node: Node) -> bool:
    return any((model.nodes[i].meta or {}).get("anchor") for i in _descendants(model, node))


def _descendants(model: Model, node: Node):
    stack = [node.id]
    while stack:
        i = stack.pop()
        yield i
        stack.extend(model.nodes[i].children)


def plan(model: Model, op: dict[str, Any]) -> Plan:
    kind = op.get("op")
    unit = _unit(model)
    if kind in ("replace", "change_type"):
        node = resolve(model, op)
        style = (node.meta or {}).get("style", "plain") if node.kind == "scalar" else "plain"
        if kind == "replace":
            val = spec_val(op.get("value"), unit, style)
        else:
            val = spec_val({"type": op.get("type"), "value": op.get("value")}, unit, style)
        if node.parent is not None and model.nodes[node.parent].kind == "stream":
            raise EditError("layout", "Documents of a stream are edited as text.", node=node.id)
        return Plan(plan_replace_val(model, node, val), ("node", node.id, 0), "Change value" if kind == "replace" else "Change type")
    if kind == "set_text":
        node = resolve(model, op)
        return Plan([Patch(node.start, node.end, str(op.get("text", "")))], ("node", node.id, 0), "Edit value")
    if kind == "rename":
        node = resolve(model, op)
        parent = model.nodes[node.parent] if node.parent is not None else None
        if parent is None or parent.kind != "mapping" or node.kstart < 0 or (node.meta or {}).get("key_node") is not None:
            raise EditError("layout", "Only a plain key of a mapping can be renamed.", node=node.id)
        _no_explicit_key(model, node)
        new = str(op.get("key", ""))
        _check_key(model, parent, new, skip=node.id)
        q = model.source[node.kstart]
        text = scalar_text(new, flow=_is_flow(parent), style="double" if q == '"' else "single" if q == "'" else "plain")
        return Plan([Patch(node.kstart, node.kend, text)], ("node", node.id, 0), "Rename")
    if kind == "remove":
        node = resolve(model, op)
        return Plan(plan_remove(model, node), ("node", node.parent, 0) if node.parent is not None else None, "Remove")
    if kind == "insert":
        parent = resolve(model, op, "parent", "parent_path")
        n = len(parent.children)
        index = op.get("index", -1)
        at = n if not isinstance(index, int) or index < 0 or index > n else index
        val = spec_val(op.get("value", {"type": "null"}), unit)
        return Plan(plan_insert(model, parent, at, op.get("key"), val), ("child", parent.id, at), "Insert")
    if kind == "duplicate":
        return _duplicate(model, resolve(model, op))
    if kind == "retarget_alias":
        node = resolve(model, op)
        name = str(op.get("anchor", ""))
        if node.kind != "alias" or not _ANCHOR.match(name):
            raise EditError("bad_value", "Pick an alias and a valid anchor name.", node=node.id)
        return Plan([Patch(node.start, node.end, "*" + name)], ("node", node.id, 0), "Change alias target")
    if kind == "rename_anchor":
        node = resolve(model, op)
        old = (node.meta or {}).get("anchor")
        name = str(op.get("name", ""))
        if not old or not _ANCHOR.match(name):
            raise EditError("bad_value", "Pick an anchored element and a valid anchor name.", node=node.id)
        props = model.source[node.start:(node.meta or {})["content_start"]]
        m = re.search(r"&" + re.escape(old) + r"(?![^\s,\[\]{}])", props)
        if not m:
            raise EditError("layout", "The anchor could not be located.", node=node.id)
        patches = [Patch(node.start + m.start(), node.start + m.end(), "&" + name)]
        for e in model.edges:
            if e.kind == "alias" and e.target == node.id:
                a = model.nodes[e.source]
                patches.append(Patch(a.start, a.end, "*" + name))
        return Plan(patches, ("node", node.id, 0), "Rename anchor")
    raise EditError("unsupported", f"Unknown operation {kind!r} for YAML.")


def _duplicate(model: Model, node: Node) -> Plan:
    if node.parent is None:
        raise EditError("root", "The root value cannot be duplicated.", node=node.id)
    if _subtree_anchors(model, node):
        raise EditError("anchor", "Duplicating an element that defines an anchor would define the anchor twice; remove the anchor first.", node=node.id)
    parent = model.nodes[node.parent]
    if parent.kind == "stream":
        raise EditError("layout", "Documents of a stream are edited as text.", node=node.id)
    src = model.source
    ms = member_start(model, node)
    if _is_flow(parent):
        key = _unused_key(model, parent, node.key or "item") if parent.kind == "mapping" else None
        body = src[node.start:node.end]
        item = f"{scalar_text(key, flow=True)}: {body}" if key is not None else body
        return Plan([Patch(node.end, node.end, ", " + item)], ("child", parent.id, node.index + 1), "Duplicate")
    ls = _line_start(src, ms)
    if src[ls:ms].strip() != "":
        raise EditError("layout", "This entry shares its line with a list marker and cannot be duplicated in place.", node=node.id)
    eol = _eol(src, node.end)
    text = src[ls:eol]
    if parent.kind == "mapping":
        key = _unused_key(model, parent, node.key or "item")
        k0, k1 = node.kstart - ls, node.kend - ls
        text = text[:k0] + scalar_text(key) + text[k1:]
    if not text.endswith("\n"):
        return Plan([Patch(eol, eol, "\n" + text)], ("child", parent.id, node.index + 1), "Duplicate")
    return Plan([Patch(eol, eol, text)], ("child", parent.id, node.index + 1), "Duplicate")
