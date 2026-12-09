"""Markdown edit planner. The syntax tree is authoritative: every operation is a whole-line text patch on a block, so prose, inline markup,
reference links, HTML and spacing elsewhere are untouched. Headings, sections, list items, task boxes and table cells have their own
operations; JSON and YAML that Writer expands inside code blocks and front matter are edited by the JSON/YAML planners and spliced back.

Supported parents for ``insert`` / ``remove`` / ``duplicate`` / ``move``: the document (blocks), a list (items) and a table (rows).
Anything else is refused with ``layout``. Ordered lists are not renumbered (CommonMark numbers them by position).
"""
from __future__ import annotations

import re
from typing import Any

from .edit import Plan, resolve
from .md_adapter import embedded_span
from .model import Model, Node
from .patch import EditError, Patch

_MARKER = re.compile(r"^([ \t]*)([-*+]|\d{1,9}[.)])([ \t]+)")
_TASK = re.compile(r"^([ \t]*(?:[-*+]|\d{1,9}[.)])[ \t]+\[)([ xX])(\])")
_BLOCKS = {"heading", "paragraph", "list", "blockquote", "table", "code", "html", "thematic_break", "link_definition", "front_matter"}


# -- line helpers -----------------------------------------------------------------------------------------------------------------
def _ls(src: str, offset: int) -> int:
    return src.rfind("\n", 0, offset) + 1


def _eol(src: str, end: int) -> int:
    e = end - 1 if end > 0 and src[end - 1] == "\n" else end
    nl = src.find("\n", e)
    return len(src) if nl < 0 else nl + 1


def _blank_after(src: str, pos: int) -> int:
    while pos < len(src):
        nl = src.find("\n", pos)
        line = src[pos:nl if nl >= 0 else len(src)]
        if line.strip() != "":
            break
        pos = len(src) if nl < 0 else nl + 1
    return pos


def _blank_before(src: str, pos: int) -> int:
    while pos > 0:
        ps = src.rfind("\n", 0, pos - 1) + 1
        if src[ps:pos].strip() != "":
            break
        pos = ps
    return pos


def _text(src: str, node: Node) -> str:
    return src[_ls(src, node.start):node.end].rstrip("\n")


def _kind_check(node: Node) -> None:
    if node.kind not in _BLOCKS | {"list_item", "table_row", "table_cell"}:
        raise EditError("layout", f"A {node.kind.replace('_', ' ')} cannot be edited on its own.", node=node.id)


def _cut_range(src: str, start: int, end: int) -> Patch:
    """Delete the lines [start, end) together with the blank lines that separated them from their neighbours (those after, else those before)."""
    after = _blank_after(src, end)
    if after > end:
        return Patch(start, after, "")
    if end >= len(src):
        return Patch(_blank_before(src, start), end, "")
    return Patch(start, end, "")


# -- block text from a value spec ---------------------------------------------------------------------------------------------------
def _cells(row: list[Any]) -> str:
    return "| " + " | ".join(str(c).replace("|", "\\|").replace("\n", " ") for c in row) + " |"


def block_text(spec: Any) -> str:
    if isinstance(spec, str):
        return spec.strip("\n")
    if not isinstance(spec, dict):
        raise EditError("bad_value", "A Markdown block is given as text or as {'type': …, 'value': …}.")
    if "markdown" in spec or "raw" in spec:
        return str(spec.get("markdown", spec.get("raw"))).strip("\n")
    t, v = spec.get("type", "paragraph"), spec.get("value", "")
    if t == "paragraph":
        return str(v).strip("\n")
    if t == "heading":
        level = int(spec.get("level", 2))
        if not 1 <= level <= 6:
            raise EditError("bad_value", "A heading level is between 1 and 6.")
        return "#" * level + " " + " ".join(str(v).split())
    if t == "code":
        body = str(v).rstrip("\n")
        fence = "```"
        while fence in body:
            fence += "`"
        return f"{fence}{spec.get('lang', '')}\n{body}\n{fence}"
    if t == "quote":
        return "\n".join("> " + line if line else ">" for line in str(v).split("\n"))
    if t == "rule":
        return "***"
    if t in ("bullet_list", "ordered_list"):
        items = [str(x) for x in (v if isinstance(v, list) else [v])]
        return "\n".join(f"- {x}" if t == "bullet_list" else f"{i + 1}. {x}" for i, x in enumerate(items))
    if t == "table":
        rows = v if isinstance(v, list) and v and all(isinstance(r, list) for r in v) else [["Column"]]
        width = len(rows[0])
        rows = [(list(r) + [""] * width)[:width] for r in rows]
        return "\n".join([_cells(rows[0]), "|" + "|".join(" --- " for _ in range(width)) + "|"] + [_cells(r) for r in rows[1:]])
    raise EditError("bad_value", f"Unknown block type {t!r}.")


# -- insert / remove ------------------------------------------------------------------------------------------------------------------
def _list_style(model: Model, lst: Node) -> tuple[str, str, bool]:
    first = model.nodes[lst.children[0]]
    m = _MARKER.match(_text(model.source, first))
    indent, marker = (m.group(1), m.group(2)) if m else ("", "-")
    loose = False
    for a, b in zip(lst.children, lst.children[1:]):
        if model.source[model.nodes[a].end:model.nodes[b].start].count("\n") > 1:
            loose = True
            break
    return indent, marker, loose


def _item_text(model: Model, lst: Node, at: int, spec: Any) -> str:
    indent, marker, _ = _list_style(model, lst)
    if isinstance(spec, dict) and spec.get("type") in ("task", "item"):
        body = str(spec.get("value", ""))
        if spec["type"] == "task":
            body = f"[{'x' if spec.get('checked') else ' '}] {body}"
    else:
        body = block_text(spec)
    if marker[0].isdigit():
        start = int(re.match(r"\d+", marker).group())          # type: ignore[union-attr]
        marker = f"{start + at}{marker[-1]}"
    pad = " " * (len(marker) + 1)
    lines = body.split("\n")
    return indent + f"{marker} {lines[0]}" + "".join("\n" + (indent + pad + line if line.strip() else "") for line in lines[1:])


def _marker_class(text: str) -> tuple[str, str] | None:
    """('bullet', char) / ('ordered', delimiter) of a list whose first line is ``text``'s first line, else None."""
    m = _MARKER.match(text)
    if not m:
        return None
    mk = m.group(2)
    return ("ordered", mk[-1]) if mk[0].isdigit() else ("bullet", mk)


def _list_class(model: Model, ident: int) -> tuple[str, str] | None:
    node = model.nodes[ident]
    return _marker_class(_text(model.source, node)) if node.kind == "list" else None


def _free_marker(mine: tuple[str, str], used: set) -> tuple[str, str]:
    options = [("bullet", "-"), ("bullet", "*"), ("bullet", "+")] if mine[0] == "bullet" else [("ordered", "."), ("ordered", ")")]
    return next((o for o in options if o not in used), options[-1])


def _keep_lists_apart(model: Model, parent: Node, neighbours: list[int], text: str) -> str:
    """Two lists with the same marker next to each other are one list in CommonMark; change the inserted list's marker so they stay two."""
    mine = _marker_class(text)
    if mine is None:
        return text
    used = {_list_class(model, c) for c in neighbours}
    if mine not in used:
        return text
    choice = _free_marker(mine, used)
    first_indent = _MARKER.match(text).group(1)                     # type: ignore[union-attr]
    out = []
    for line in text.split("\n"):
        m = _MARKER.match(line)
        if m and m.group(1) == first_indent and _marker_class(line) == mine:
            mk = m.group(2)
            line = m.group(1) + (mk[:-1] + choice[1] if mine[0] == "ordered" else choice[1]) + line[m.end(2):]
        out.append(line)
    return "\n".join(out)


def _retag_after_removal(model: Model, parent: Node, node: Node) -> list[Patch]:
    """Removing the block between two lists with the same marker would merge them: give the second list another marker."""
    i = node.index
    if i == 0 or i + 1 >= len(parent.children):
        return []
    left, right = parent.children[i - 1], parent.children[i + 1]
    cl, cr = _list_class(model, left), _list_class(model, right)
    if cl is None or cl != cr:
        return []
    after = _list_class(model, parent.children[i + 2]) if i + 2 < len(parent.children) else None
    choice = _free_marker(cl, {cl, after})
    out = []
    for item_id in model.nodes[right].children:
        item = model.nodes[item_id]
        ls = _ls(model.source, item.start)
        m = _MARKER.match(model.source[ls:item.end])
        if m:
            a, b = ls + m.end(1), ls + m.end(2)
            out.append(Patch(a, b, (model.source[a:b - 1] + choice[1]) if cl[0] == "ordered" else choice[1]))
    return out


def plan_insert(model: Model, parent: Node, index: int, key: str | None, val: Any) -> list[Patch]:
    src = model.source
    n = len(parent.children)
    at = n if not isinstance(index, int) or index < 0 or index > n else index
    if parent.kind == "root":
        text = _keep_lists_apart(model, parent, [parent.children[i] for i in (at - 1, at) if 0 <= i < n], block_text(val))
        if re.fullmatch(r" {0,3}(?:-[ \t]*){3,}", text) and (at == 0 or src.startswith("---")):
            text = "***"                                              # a dashed rule at the top would open (or close) front matter
        if at < n:
            c = model.nodes[parent.children[at]]
            pos = _ls(src, c.start)
            return [Patch(pos, pos, text + "\n\n")]
        if n == 0:
            return [Patch(len(src), len(src), text + "\n")]
        last = model.nodes[parent.children[-1]]
        pos = _eol(src, last.end)
        if pos > 0 and src[pos - 1] != "\n":
            return [Patch(pos, pos, "\n\n" + text)]
        return [Patch(pos, pos, "\n" + text + "\n")]
    if parent.kind == "list":
        text = _item_text(model, parent, at, val)
        _, _, loose = _list_style(model, parent)
        if at < n:
            pos = _ls(src, model.nodes[parent.children[at]].start)
            return [Patch(pos, pos, text + ("\n\n" if loose else "\n"))]
        last = model.nodes[parent.children[-1]]
        pos = _eol(src, last.end)
        if pos > 0 and src[pos - 1] != "\n":
            return [Patch(pos, pos, ("\n\n" if loose else "\n") + text)]
        return [Patch(pos, pos, ("\n" if loose else "") + text + "\n")]
    if parent.kind == "table":
        cols = (parent.meta or {}).get("columns", 1)
        row = val.get("json") if isinstance(val, dict) and "json" in val else val.get("value") if isinstance(val, dict) else val
        if not isinstance(row, list):
            raise EditError("bad_value", "A table row is a list of cell texts.")
        text = _cells((list(row) + [""] * cols)[:cols])
        at = max(1, min(at, n))                                    # the header stays first
        if at < n:
            pos = _ls(src, model.nodes[parent.children[at]].start)
            return [Patch(pos, pos, text + "\n")]
        pos = _eol(src, model.nodes[parent.children[-1]].end)
        if pos > 0 and src[pos - 1] != "\n":
            return [Patch(pos, pos, "\n" + text)]
        return [Patch(pos, pos, text + "\n")]
    raise EditError("layout", "Writer inserts into the document, lists and tables; edit this container as text.", node=parent.id)


def plan_remove(model: Model, node: Node) -> list[Patch]:
    if node.parent is None:
        raise EditError("root", "The document itself cannot be removed.", node=node.id)
    src = model.source
    parent = model.nodes[node.parent]
    _kind_check(node)
    if parent.kind == "root":
        return [_cut_range(src, _ls(src, node.start), _eol(src, node.end))] + _retag_after_removal(model, parent, node)
    if parent.kind == "list":
        if len(parent.children) == 1:
            return plan_remove(model, parent)
        start, end = _ls(src, node.start), _eol(src, node.end)
        if node.index < len(parent.children) - 1:
            end = _blank_after(src, end)
        else:
            start = _blank_before(src, start)
        return [Patch(start, end, "")]
    if parent.kind == "table":
        if node.index == 0:
            raise EditError("layout", "The header row of a table cannot be removed; remove the table instead.", node=node.id)
        return [Patch(_ls(src, node.start), _eol(src, node.end), "")]
    raise EditError("layout", "Writer removes blocks of the document, list items and table rows; edit this part as text.", node=node.id)


# -- moving -----------------------------------------------------------------------------------------------------------------------------
def plan_cut(model: Model, node: Node, op: dict[str, Any]):
    _kind_check(node)
    parent = model.nodes[node.parent] if node.parent is not None else None
    if parent is None or parent.kind not in ("root", "list", "table"):
        raise EditError("layout", "Only blocks of the document, list items and table rows can be moved.", node=node.id)
    src = model.source
    if parent.kind == "root":
        raw: Any = {"markdown": _text(src, node)}
    elif parent.kind == "list":
        text = _text(src, node)
        m = _MARKER.match(text)
        width = m.end() if m else 0
        lines = text.split("\n")
        body = [lines[0][width:]] + [line[width:] if line[:width].strip() == "" else line.lstrip() for line in lines[1:]]
        raw = {"markdown": "\n".join(body)}
    else:
        raw = {"json": [model.text(model.nodes[c]) for c in node.children]}
    return (parent.kind, raw), plan_remove(model, node), None


def plan_paste(model: Model, parent: Node, index: int, key: str | None, raw: Any, old_model: Model, old_node: Node) -> list[Patch]:
    kind, spec = raw
    if kind != parent.kind:
        raise EditError("layout", f"A {kind} element cannot be moved into a {parent.kind.replace('_', ' ')}.", node=parent.id)
    return plan_insert(model, parent, index, key, spec)


# -- planners ---------------------------------------------------------------------------------------------------------------------------
def _embedded_anchor(model: Model, node: Node) -> Node | None:
    """The code block / front matter whose expanded JSON/YAML contains ``node`` (or None)."""
    cur = node
    while cur.parent is not None:
        par = model.nodes[cur.parent]
        if (par.meta or {}).get("embedded_root") == cur.id:
            return par
        cur = par
    return None


def _delegate(model: Model, op: dict[str, Any], anchor: Node) -> Plan:
    from . import parse
    from .edit import _module
    meta = anchor.meta or {}
    fmt = meta["embedded"]
    cs, ce = embedded_span(model, anchor)
    sub = parse(model.source[cs:ce], fmt).model
    if sub is None:
        raise EditError("invalid_result", "The embedded data is not valid and cannot be edited structurally.", node=anchor.id)
    base = model.path_of(meta["embedded_root"])

    def rel(ident: int) -> list[Any]:
        full = model.path_of(ident)
        return full[len(base):]

    new = dict(op)
    for key, path_key in (("node", "path"), ("parent", "parent_path")):
        if isinstance(new.get(key), int):
            new[path_key] = rel(new.pop(key))
    if new.get("op") in ("move",):
        raise EditError("layout", "Embedded data is edited in place; move it with a text edit.", node=anchor.id)
    for k in ("path", "parent_path"):
        if isinstance(new.get(k), list):
            from .model import pointer
            new[k] = pointer(new[k])
    inner = _module(fmt).plan(sub, new)
    from .patch import apply_patches
    check = parse(apply_patches(model.source[cs:ce], inner.patches), fmt)
    if check.model is None:
        d = check.diagnostics[0]
        raise EditError("invalid_result", f"The change would make the embedded {fmt.upper()} invalid ({d.message}) at line {d.line}. Nothing was changed.",
                        node=anchor.id)
    patches = [Patch(p.start + cs, p.end + cs, p.text) for p in inner.patches]
    select = None
    if inner.select is not None:
        what, a, b = inner.select
        segs = sub.path_of(a) + ([b] if what == "child" else [])
        select = ("path", meta["embedded_root"], segs)
    return Plan(patches, select, inner.label)


def plan(model: Model, op: dict[str, Any]) -> Plan:
    kind = op.get("op")
    src = model.source
    if kind in ("replace", "rename", "remove", "duplicate", "change_type", "insert", "retarget_alias", "rename_anchor"):
        probe = op.get("parent") if kind == "insert" else op.get("node")
        if kind == "insert" and probe is None and "parent_path" in op:
            found = model.resolve(op["parent_path"])
            probe = found.id if found else None
        elif probe is None and "path" in op:
            found = model.resolve(op["path"])
            probe = found.id if found else None
        if isinstance(probe, int) and probe in model.nodes:
            anchor = _embedded_anchor(model, model.nodes[probe])
            if anchor is not None:
                return _delegate(model, op, anchor)
    if kind == "set_text":
        node = resolve(model, op)
        return Plan([Patch(node.start, node.end, str(op.get("text", "")))], ("node", node.id, 0), "Edit text")
    if kind == "replace":
        node = resolve(model, op)
        _kind_check(node)
        if node.kind in ("table_cell",):
            return _set_cell(model, node, op.get("value"))
        if node.kind == "list_item":
            lst = model.nodes[node.parent]                                      # type: ignore[index]
            text = _item_text(model, lst, node.index, op.get("value"))
            return Plan([Patch(_ls(src, node.start), node.end, text)], ("node", node.id, 0), "Change list item")
        parent = model.nodes[node.parent]                                      # type: ignore[index]
        text = block_text(op.get("value"))
        if parent.kind == "root":
            text = _keep_lists_apart(model, parent, [parent.children[i] for i in (node.index - 1, node.index + 1) if 0 <= i < len(parent.children)], text)
        return Plan([Patch(_ls(src, node.start), node.end, text)], ("node", node.id, 0), "Change block")
    if kind == "rename":
        node = resolve(model, op)
        if node.kind != "heading":
            raise EditError("layout", "Only a heading has a title to rename.", node=node.id)
        return _retitle(model, node, str(op.get("key", op.get("text", ""))))
    if kind == "remove":
        node = resolve(model, op)
        return Plan(plan_remove(model, node), ("node", node.parent, 0), "Remove")
    if kind == "insert":
        parent = resolve(model, op, "parent", "parent_path")
        n = len(parent.children)
        index = op.get("index", -1)
        at = n if not isinstance(index, int) or index < 0 or index > n else index
        patches = plan_insert(model, parent, at, op.get("key"), op.get("value", {"type": "paragraph", "value": "New paragraph"}))
        return Plan(patches, ("child", parent.id, at), "Insert")
    if kind == "duplicate":
        node = resolve(model, op)
        raw = plan_cut(model, node, op)[0]
        parent = model.nodes[node.parent]                                      # type: ignore[index]
        return Plan(plan_insert(model, parent, node.index + 1, None, raw[1]), ("child", parent.id, node.index + 1), "Duplicate")
    if kind == "shift_heading":
        return _shift(model, resolve(model, op), int(op.get("delta", 1)), bool(op.get("section", True)))
    if kind == "move_section":
        return _move_section(model, resolve(model, op), op)
    if kind == "toggle_task":
        node = resolve(model, op)
        return _toggle(model, node, op.get("checked"))
    if kind == "set_cell":
        node = resolve(model, op)
        if node.kind != "table_cell":
            raise EditError("layout", "Pick a table cell.", node=node.id)
        return _set_cell(model, node, op.get("text", op.get("value")))
    raise EditError("unsupported", f"Unknown operation {kind!r} for Markdown.")


def _set_cell(model: Model, node: Node, value: Any) -> Plan:
    if isinstance(value, dict):
        value = value.get("value", value.get("markdown", ""))
    text = str(value if value is not None else "").replace("\\|", "|").replace("|", "\\|").replace("\n", " ").strip()
    return Plan([Patch(node.start, node.end, text)], ("node", node.id, 0), "Edit cell")


def _toggle(model: Model, node: Node, checked: Any) -> Plan:
    if node.kind != "list_item" or not (node.meta or {}).get("task"):
        raise EditError("layout", "Pick a task list item.", node=node.id)
    src = model.source
    ls = _ls(src, node.start)
    m = _TASK.match(src[ls:node.end])
    if not m:
        raise EditError("layout", "The task marker could not be located.", node=node.id)
    now = m.group(2) in "xX"
    want = (not now) if checked is None else bool(checked)
    pos = ls + m.end(1)
    return Plan([Patch(pos, pos + 1, "x" if want else " ")], ("node", node.id, 0), "Toggle task")


def _retitle(model: Model, node: Node, title: str) -> Plan:
    title = " ".join(title.split())
    if not title:
        raise EditError("bad_value", "A heading needs a title.", node=node.id)
    src = model.source
    meta = node.meta or {}
    ls = _ls(src, node.start)
    if meta.get("style") == "atx":
        line = "#" * meta.get("level", 1) + " " + title
        end = node.end
        return Plan([Patch(ls, end, line)], ("node", node.id, 0), "Rename heading")
    first_end = src.find("\n", ls)
    return Plan([Patch(ls, first_end, title)], ("node", node.id, 0), "Rename heading")


def _heading_line(model: Model, node: Node, level: int) -> str:
    """The heading's source line(s) at another level: only the ``#`` run changes (a setext heading becomes ATX, joined onto one line)."""
    src = model.source
    ls = _ls(src, node.start)
    text = src[ls:node.end].rstrip("\n")
    if (node.meta or {}).get("style") == "atx":
        m = re.match(r"^( {0,3})#{1,6}(?=[ \t]|$)", text)
        if m:
            return m.group(1) + "#" * level + text[m.end():]
    lines = text.split("\n")
    body = " ".join(line.strip() for line in lines[:-1]) if len(lines) > 1 else text.strip()
    return "#" * level + " " + body


def _section_end(model: Model, heading: Node) -> int:
    """Index (into root children) just past the last block belonging to the heading's section."""
    root = model.nodes[heading.parent]                                         # type: ignore[index]
    level = (heading.meta or {}).get("level", 1)
    i = heading.index + 1
    while i < len(root.children):
        c = model.nodes[root.children[i]]
        if c.kind == "heading" and (c.meta or {}).get("level", 1) <= level:
            break
        i += 1
    return i


def _shift(model: Model, node: Node, delta: int, section: bool) -> Plan:
    if node.kind != "heading":
        raise EditError("layout", "Pick a heading.", node=node.id)
    root = model.nodes[node.parent]                                            # type: ignore[index]
    heads = [node]
    if section:
        for i in range(node.index + 1, _section_end(model, node)):
            c = model.nodes[root.children[i]]
            if c.kind == "heading":
                heads.append(c)
    patches = []
    for h in heads:
        level = (h.meta or {}).get("level", 1) + delta
        if not 1 <= level <= 6:
            raise EditError("bad_value", "Shifting would move a heading outside levels 1–6.", node=h.id)
        patches.append(Patch(_ls(model.source, h.start), h.end, _heading_line(model, h, level)))
    return Plan(patches, ("node", node.id, 0), "Shift heading")


def _move_section(model: Model, node: Node, op: dict[str, Any]) -> Plan:
    if node.kind != "heading" or model.nodes[node.parent].kind != "root":       # type: ignore[index]
        raise EditError("layout", "Pick a top-level heading.", node=node.id)
    src = model.source
    root = model.nodes[node.parent]                                            # type: ignore[index]
    last_i = _section_end(model, node)                                         # exclusive
    index = op.get("index", -1)
    n = len(root.children)
    at = n if not isinstance(index, int) or index < 0 or index > n else index
    if node.index <= at <= last_i:
        raise EditError("cycle", "A section cannot be moved into itself.", node=node.id)
    blocks = [model.nodes[c] for c in root.children[node.index:last_i]]
    start = _ls(src, blocks[0].start)
    end = _eol(src, blocks[-1].end)
    text = src[start:end].rstrip("\n")
    delta = int(op.get("shift", 0))
    heading_new_len = 0
    if delta:
        level = (node.meta or {}).get("level", 1) + delta
        if not 1 <= level <= 6:
            raise EditError("bad_value", "The new level is outside 1–6.", node=node.id)
    cut = _cut_range(src, start, end)
    if at < n:
        pos = _ls(src, model.nodes[root.children[at]].start)
        ins = Patch(pos, pos, text + "\n\n")
        lead = 0
    else:
        pos = _eol(src, model.nodes[root.children[-1]].end)
        if pos > 0 and src[pos - 1] != "\n":
            ins, lead = Patch(pos, pos, "\n\n" + text), 2
        else:
            ins, lead = Patch(pos, pos, "\n" + text + "\n"), 1
    if cut.start < ins.end and ins.start < cut.end and cut.start != cut.end:
        raise EditError("layout", "The destination touches the section being moved.", node=node.id)
    if delta:
        first_line_end = text.find("\n") if "\n" in text else len(text)
        new_line = _heading_line(model, node, (node.meta or {}).get("level", 1) + delta)
        old_len = first_line_end
        ins = Patch(ins.start, ins.end, ins.text.replace(text[:first_line_end], new_line, 1))
        heading_new_len = len(new_line) - old_len
    patches = sorted([cut, ins], key=lambda p: p.start)
    # where each moved block starts in the new source
    shift_before = sum(len(p.text) - (p.end - p.start) for p in patches if p.end <= ins.start and p is not ins)
    base = ins.start + shift_before + lead
    moved = []
    for i, b in enumerate(blocks):
        off = base + (_ls(src, b.start) - start) + (heading_new_len if i > 0 else 0)
        moved.append((b.id, off))
    return Plan(patches, ("node", node.id, 0), "Move section", moved=moved)
