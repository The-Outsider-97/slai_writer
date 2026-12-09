"""From the structure model to drawings: boxes, edges, text metrics, collapse state, manual positions and the geometry the client and the exporters draw.

The model is never changed here. A drawing is a pure function of (model, presentation): the same input gives the same geometry, byte for byte
(``geometry['hash']``). Presentation state — which boxes are collapsed, where the author dragged a box, the orientation — is kept apart from the
source, and is persisted by JSON Pointer, not by node id, because ids only live as long as the parse.

Three drawings share the machinery:

* the **node diagram** (JSON, YAML, Markdown): a box for every container with its scalar members as rows and edges to its container children
  (YAML aliases and Markdown links are extra edges), laid out as a tidy tree;
* the **schema diagram**: a box for every (sub)schema that names properties, edges for ``$ref``, ``items``, ``allOf`` … laid out in layers;
* the **hierarchical tree**: rows of an outline, windowed for large documents.
"""
from __future__ import annotations

import dataclasses

import unicodedata
from dataclasses import dataclass, field
from typing import Any

from .layout import Layout, Placed, displacement, layered, layout_hash, tidy_tree, ORIENTATIONS
from .md_adapter import build_outline, Section
from .model import Model, Node, parse_pointer, pointer

CELL = 7.2                 # advance of one character cell at 12 px in the diagram's monospace face
LINE = 18.0
PAD_X = 10.0
PAD_Y = 6.0
HEADER = 26.0
MIN_W, MAX_W = 96.0, 340.0
MAX_CHARS = 44             # longest line drawn in a box before "…"
AUTO_LIMIT = 400           # boxes drawn before the rest starts collapsed

DATA_KINDS = {"object", "array", "mapping", "sequence", "stream", "string", "number", "boolean", "null", "scalar", "alias"}
VALUE_KINDS = {"string", "number", "boolean", "null", "scalar", "alias"}


# -- text metrics ----------------------------------------------------------------------------------------------------------------------
def cells(text: str) -> int:
    """Width of ``text`` in character cells: wide East Asian characters count 2, combining marks 0."""
    n = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        n += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return n


def clip(text: str, limit: int = MAX_CHARS) -> str:
    """One line of at most ``limit`` cells: line breaks and control characters are shown as symbols, the rest ends in an ellipsis."""
    flat = []
    for ch in text:
        if ch == "\n":
            ch = "↵"
        elif ch == "\t":
            ch = "→"
        elif ord(ch) < 32 or ord(ch) == 127:
            ch = "·"
        flat.append(ch)
    if cells("".join(flat)) <= limit:
        return "".join(flat)
    out, used = [], 0
    for ch in flat:
        w = cells(ch)
        if used + w > limit - 1:
            break
        out.append(ch)
        used += w
    return "".join(out) + "…"


# -- presentation state ------------------------------------------------------------------------------------------------------------------
@dataclass(slots=True)
class Presentation:
    orientation: str = "LR"
    collapsed: set[int] = field(default_factory=set)         # boxes the author collapsed
    expanded: set[int] = field(default_factory=set)          # boxes the author expanded although automatic collapsing would hide them
    manual: dict[int, tuple[float, float]] = field(default_factory=dict)
    tree_open: set[int] = field(default_factory=set)         # tree rows the author opened (beyond the default depth)
    tree_closed: set[int] = field(default_factory=set)
    auto_limit: int = AUTO_LIMIT
    max_rows: int = 10

    def to_json(self, model: Model) -> dict[str, Any]:
        def ptrs(ids: Any) -> list[str]:
            return sorted(pointer(model.path_of(i)) for i in ids if i in model.nodes)

        return {"orientation": self.orientation, "collapsed": ptrs(self.collapsed), "expanded": ptrs(self.expanded),
                "manual": {pointer(model.path_of(i)): [x, y] for i, (x, y) in sorted(self.manual.items()) if i in model.nodes},
                "treeOpen": ptrs(self.tree_open), "treeClosed": ptrs(self.tree_closed), "autoLimit": self.auto_limit, "maxRows": self.max_rows}

    @staticmethod
    def from_json(model: Model, data: Any) -> "Presentation":
        """Rebuild the state from its stored form; entries that no longer point at anything are dropped, malformed ones ignored."""
        p = Presentation()
        if not isinstance(data, dict):
            return p
        if data.get("orientation") in ORIENTATIONS:
            p.orientation = data["orientation"]

        def ids(key: str) -> set[int]:
            out = set()
            for ptr in data.get(key) or []:
                try:
                    node = model.resolve(parse_pointer(ptr)) if isinstance(ptr, str) else None
                except ValueError:
                    node = None
                if node is not None:
                    out.add(node.id)
            return out

        p.collapsed, p.expanded, p.tree_open, p.tree_closed = ids("collapsed"), ids("expanded"), ids("treeOpen"), ids("treeClosed")
        for ptr, xy in (data.get("manual") or {}).items() if isinstance(data.get("manual"), dict) else []:
            try:
                node = model.resolve(parse_pointer(ptr))
            except ValueError:
                node = None
            if node is not None and isinstance(xy, (list, tuple)) and len(xy) == 2 and all(isinstance(v, (int, float)) and abs(v) < 1e7 for v in xy):
                p.manual[node.id] = (float(xy[0]), float(xy[1]))
        if isinstance(data.get("autoLimit"), int) and 10 <= data["autoLimit"] <= 20000:
            p.auto_limit = data["autoLimit"]
        if isinstance(data.get("maxRows"), int) and 1 <= data["maxRows"] <= 50:
            p.max_rows = data["maxRows"]
        return p


# -- boxes ----------------------------------------------------------------------------------------------------------------------------------
@dataclass(slots=True)
class Row:
    node: int | None
    key: str
    value: str
    vkind: str = "string"


@dataclass(slots=True)
class Box:
    id: int
    kind: str
    title: str
    badge: str = ""
    rows: list[Row] = field(default_factory=list)
    children: list[int] = field(default_factory=list)
    collapsed: bool = False
    hidden: int = 0                       # boxes below this one that are not drawn
    dashed: bool = False
    w: float = 0.0
    h: float = 0.0
    sub: str = ""


@dataclass(slots=True)
class DEdge:
    source: int
    target: int
    kind: str                             # child | alias | link | ref
    label: str = ""


def measure_box(box: Box) -> None:
    lines = [clip(box.title, MAX_CHARS - len(box.badge) - 1 if box.badge else MAX_CHARS)]
    chars = cells(lines[0]) + (cells(box.badge) + 1 if box.badge else 0)
    for r in box.rows:
        text = clip(f"{r.key}: {r.value}" if r.key else r.value)
        chars = max(chars, cells(text))
    if box.hidden:
        chars = max(chars, cells(f"+{box.hidden} hidden"))
    box.w = max(MIN_W, min(MAX_W, round(chars * CELL + 2 * PAD_X, 2)))
    extra = 1 if box.hidden else 0
    box.h = round(HEADER + (len(box.rows) + extra) * LINE + (PAD_Y if box.rows or extra else 0), 2)


# -- the diagram graph -----------------------------------------------------------------------------------------------------------------
@dataclass(slots=True)
class Graph:
    boxes: dict[int, Box]
    edges: list[DEdge]
    root: int
    tree: bool = True                     # edges of kind "child" form a tree rooted at ``root``


def _scalar_text(model: Model, node: Node) -> tuple[str, str]:
    text = model.source[node.start:node.end]
    kind = node.kind
    if model.format == "yaml" and node.kind == "scalar":
        kind = (node.meta or {}).get("type", "str")
        kind = {"str": "string", "int": "number", "float": "number", "bool": "boolean", "null": "null"}.get(kind, "string")
        if (node.meta or {}).get("style") in ("literal", "folded"):
            text = text.split("\n", 1)[1] if "\n" in text else ""
            text = text.strip("\n")
    return clip(text), kind


def _is_container(node: Node) -> bool:
    return node.kind in ("object", "array", "mapping", "sequence", "stream")


def _label_of(model: Model, node: Node, parent: Node | None) -> str:
    if node.key is not None:
        return node.key
    if parent is not None and node.index >= 0:
        return f"[{node.index}]"
    return ""


def build_data_graph(model: Model, root: Node, pres: Presentation, *, title: str = "root", _baseline: set[int] | None = None) -> Graph:
    """Boxes for the containers below ``root`` (JSON / YAML data, or embedded data in Markdown), deciding collapse by the presentation.

    Collapsing a box only removes boxes. The automatic limit would otherwise hand the freed budget to boxes elsewhere in the drawing, and one click would
    rearrange the whole picture (the mental map is lost). So when something is collapsed, the drawing without that collapse is worked out first and the
    result may only be a subset of it.
    """
    if _baseline is None and pres.collapsed:
        _baseline = set(build_data_graph(model, root, dataclasses.replace(pres, collapsed=set()), title=title, _baseline=set()).boxes)
        if not _baseline:
            _baseline = None
    boxes: dict[int, Box] = {}
    edges: list[DEdge] = []
    queue: list[tuple[Node, str, int]] = [(root, title, 0)]
    owner: dict[int, int] = {}                           # model node id -> id of the box that draws it (itself or its container)
    for node, label, depth in queue:
        owner[node.id] = node.id if _is_container(node) or node.parent is None else owner.get(node.parent, node.id)
        kids = [model.nodes[c] for c in node.children]
        box = Box(node.id, node.kind, label or title)
        scalars = [k for k in kids if not _is_container(k)]
        containers = [k for k in kids if _is_container(k)]
        if node.kind in ("array", "sequence"):
            box.badge = f"[{len(kids)}]"
        elif node.kind in ("object", "mapping"):
            box.badge = f"{{{len(kids)}}}"
        elif node.kind == "stream":
            box.badge = f"{len(kids)} docs"
        elif not _is_container(node):
            text, vk = _scalar_text(model, node)
            box.rows.append(Row(node.id, "", text, vk if node.kind != "alias" else "alias"))
        if (node.meta or {}).get("anchor"):
            box.sub = "&" + node.meta["anchor"]                                           # type: ignore[index]
        if (node.meta or {}).get("tag"):
            box.sub = (box.sub + " " if box.sub else "") + node.meta["tag"]               # type: ignore[index]
        for s in scalars[:pres.max_rows]:
            if s.kind == "alias":
                box.rows.append(Row(s.id, _label_of(model, s, node), "*" + (s.meta or {}).get("name", ""), "alias"))
            else:
                text, vk = _scalar_text(model, s)
                box.rows.append(Row(s.id, _label_of(model, s, node), text, vk))
            owner[s.id] = node.id
        if len(scalars) > pres.max_rows:
            box.rows.append(Row(None, "", f"… +{len(scalars) - pres.max_rows} more", "more"))
            for s in scalars[pres.max_rows:]:
                owner[s.id] = node.id
        boxes[node.id] = box
        if containers:
            if node.id in pres.collapsed:
                shown = 0
            elif node.id in pres.expanded:
                shown = len(containers)
            else:                                           # automatic limit: breadth first, the first ``auto_limit`` boxes are drawn
                shown = max(0, min(len(containers), pres.auto_limit - len(queue)))
                if _baseline:                                # only boxes the drawing without the collapse also had
                    keep = 0
                    while keep < shown and containers[keep].id in _baseline:
                        keep += 1
                    shown = keep
            for c in containers[:shown]:
                box.children.append(c.id)
                edges.append(DEdge(node.id, c.id, "child", _label_of(model, c, node)))
                queue.append((c, _label_of(model, c, node), depth + 1))
            rest = containers[shown:]
            if rest:
                box.collapsed = shown == 0
                box.hidden = _count_boxes(model, rest)
                for c in rest:
                    _mark_owner(model, c, node.id, owner)
        measure_box(box)
    # aliases become reference edges between the boxes that hold them
    for e in model.edges:
        if e.kind == "alias" and e.source in owner and e.target in owner:
            a, b = owner[e.source], owner[e.target]
            if a in boxes and b in boxes and a != b:
                edges.append(DEdge(a, b, "alias", e.label))
    return Graph(boxes, edges, root.id)


def _count_boxes(model: Model, containers: list[Node]) -> int:
    n, stack = 0, list(containers)
    while stack:
        node = stack.pop()
        n += 1
        stack.extend(model.nodes[c] for c in node.children if _is_container(model.nodes[c]))
    return n


def _mark_owner(model: Model, node: Node, ident: int, owner: dict[int, int]) -> None:
    stack = [node]
    while stack:
        n = stack.pop()
        owner[n.id] = ident
        stack.extend(model.nodes[c] for c in n.children)


# -- Markdown ------------------------------------------------------------------------------------------------------------------------------
def _block_summary(model: Model, block: Node) -> Row:
    meta = block.meta or {}
    k = block.kind
    if k == "paragraph":
        return Row(block.id, "¶", clip(meta.get("text", "")), "string")
    if k == "list":
        return Row(block.id, "list", f"{len(block.children)} item{'s' if len(block.children) != 1 else ''}"
                   + (" (tasks)" if any((model.nodes[c].meta or {}).get("task") for c in block.children) else ""), "number")
    if k == "table":
        return Row(block.id, "table", f"{len(block.children) - 1} rows × {meta.get('columns', '?')}", "number")
    if k == "code":
        return Row(block.id, "code", meta.get("lang") or "text", "code")
    if k == "blockquote":
        return Row(block.id, "quote", clip(model.text(block).lstrip("> ")), "string")
    if k == "html":
        return Row(block.id, "html", clip(model.text(block)), "string")
    if k == "thematic_break":
        return Row(block.id, "rule", "—", "string")
    if k == "link_definition":
        return Row(block.id, "ref", clip(f"[{meta.get('label', '')}] {meta.get('href', '')}"), "string")
    if k == "front_matter":
        return Row(block.id, "front matter", meta.get("embedded") or meta.get("format", ""), "code")
    return Row(block.id, k, "", "string")


def build_markdown_graph(model: Model, pres: Presentation) -> Graph:
    """Document → sections (derived outline) as boxes; blocks as rows; embedded JSON/YAML as data sub-graphs; internal links as edges."""
    outline = build_outline(model)
    boxes: dict[int, Box] = {}
    edges: list[DEdge] = []
    section_box: dict[int, int] = {}                      # block id -> box id of the section that holds it
    root_node = model.nodes[model.root]
    next_synth = -1

    def make(sec: Section) -> int:
        nonlocal next_synth
        ident = sec.heading if sec.heading is not None else model.root
        title = sec.title if sec.heading is not None else "Document"
        box = Box(ident, "section" if sec.heading is not None else "document", title)
        if sec.heading is not None:
            box.badge = f"H{sec.level}"
        for b in sec.blocks[:pres.max_rows + 6]:
            box.rows.append(_block_summary(model, model.nodes[b]))
            section_box[b] = ident
        if len(sec.blocks) > pres.max_rows + 6:
            box.rows.append(Row(None, "", f"… +{len(sec.blocks) - pres.max_rows - 6} more", "more"))
            for b in sec.blocks[pres.max_rows + 6:]:
                section_box[b] = ident
        if sec.heading is not None:
            section_box[sec.heading] = ident
        boxes[ident] = box
        return ident

    order: list[tuple[Section, int | None]] = [(outline, None)]
    for sec, parent_box in order:
        ident = make(sec)
        box = boxes[ident]
        if parent_box is not None:
            boxes[parent_box].children.append(ident)
            edges.append(DEdge(parent_box, ident, "child", ""))
        # embedded data is a sub-graph hanging off the section that contains the block
        for b in sec.blocks:
            block = model.nodes[b]
            emb = (block.meta or {}).get("embedded_root")
            if emb is not None and block.id not in pres.collapsed:
                sub = build_data_graph(model, model.nodes[emb], pres, title=(block.meta or {}).get("lang") or "front matter" if block.kind == "code" else "front matter")
                for sid, sbox in sub.boxes.items():
                    boxes[sid] = sbox
                edges.extend(sub.edges)
                edges.append(DEdge(ident, sub.root, "child", "front matter" if block.kind == "front_matter" else (block.meta or {}).get("lang") or "data"))
                box.children.append(sub.root)
        if sec.children:
            if sec.heading in pres.collapsed:
                shown = 0
            elif sec.heading in pres.expanded:
                shown = len(sec.children)
            else:
                shown = max(0, min(len(sec.children), pres.auto_limit - len(order)))
            for child in sec.children[:shown]:
                order.append((child, ident))
            if shown < len(sec.children):
                box.collapsed = shown == 0
                box.hidden = sum(1 + _section_count(c) for c in sec.children[shown:])
    for sid in list(boxes):
        measure_box(boxes[sid])
    for e in model.edges:
        if e.kind == "link":
            src_block = model.nodes[e.source]
            a = section_box.get(e.source)
            b = section_box.get(e.target)
            if a in boxes and b in boxes and a != b:
                edges.append(DEdge(a, b, "link", e.label))
    del root_node
    return Graph(boxes, edges, model.root)


def _section_count(sec: Section) -> int:
    n, stack = 0, list(sec.children)
    while stack:
        s = stack.pop()
        n += 1
        stack.extend(s.children)
    return n


def build_graph(model: Model, pres: Presentation, scope: Node | None = None) -> Graph:
    if model.format == "markdown":
        return build_markdown_graph(model, pres)
    return build_data_graph(model, scope or model.nodes[model.root], pres, title="root" if model.format == "json" else "document")


# -- layout and geometry ------------------------------------------------------------------------------------------------------------------
def layout_graph(graph: Graph, pres: Presentation, *, previous: dict[int, tuple[float, float]] | None = None, anchor: int | None = None) -> tuple[Layout, float]:
    """Tidy-tree layout of the graph's tree edges, then manual positions, then keeping ``anchor`` where it was. Returns the layout and the
    mental-map displacement against ``previous`` (0 when there is none)."""
    size = {i: (b.w, b.h) for i, b in graph.boxes.items()}
    children = {i: list(b.children) for i, b in graph.boxes.items()}
    lay = tidy_tree(graph.root, children, size, orientation=pres.orientation)
    if previous and anchor in lay.nodes and anchor in previous:
        dx, dy = previous[anchor][0] - lay.nodes[anchor].x, previous[anchor][1] - lay.nodes[anchor].y
        for p in lay.nodes.values():
            p.x, p.y = round(p.x + dx, 2), round(p.y + dy, 2)
        lay.edges = {k: [(round(x + dx, 2), round(y + dy, 2)) for x, y in pts] for k, pts in lay.edges.items()}
    moved = apply_manual(lay, graph, pres)
    shift = 0.0
    if previous:
        before = {i: Placed(x, y, 1, 1) for i, (x, y) in previous.items() if i in lay.nodes}
        after = {i: Placed(lay.nodes[i].x, lay.nodes[i].y, 1, 1) for i in before}
        shift = displacement(before, after)
    del moved
    return lay, shift


def apply_manual(lay: Layout, graph: Graph, pres: Presentation) -> set[int]:
    """Move boxes the author dragged; edges touching them are redrawn as straight connectors between facing sides."""
    moved = {i for i in pres.manual if i in lay.nodes}
    for i in moved:
        p = lay.nodes[i]
        p.x, p.y = round(pres.manual[i][0], 2), round(pres.manual[i][1], 2)
    if moved:
        from .layout import _straight
        for key in list(lay.edges):
            if key[0] in moved or key[1] in moved:
                lay.edges[key] = _straight(lay.nodes[key[0]], lay.nodes[key[1]], pres.orientation)
    return moved


def geometry(model: Model, pres: Presentation, *, graph: Graph | None = None, previous: dict[int, tuple[float, float]] | None = None,
             anchor: int | None = None, scope: Node | None = None) -> dict[str, Any]:
    """Everything needed to draw the node diagram, as JSON-able data. Edges that are not part of the tree (aliases, links) are routed as curves
    between the facing sides of their boxes."""
    g = graph or build_graph(model, pres, scope)
    lay, shift = layout_graph(g, pres, previous=previous, anchor=anchor)
    edges_out: list[dict[str, Any]] = []
    for e in g.edges:
        if e.kind == "child":
            pts = lay.edges.get((e.source, e.target)) or []
        else:
            pts = _cross_edge(lay.nodes[e.source], lay.nodes[e.target], pres.orientation) if e.source in lay.nodes and e.target in lay.nodes else []
        if len(pts) >= 2:
            edges_out.append({"from": e.source, "to": e.target, "kind": e.kind, "label": e.label, "path": [[x, y] for x, y in pts]})
    boxes_out = []
    for i, b in g.boxes.items():
        p = lay.nodes.get(i)
        if p is None:
            continue
        boxes_out.append({"id": i, "path": pointer(model.path_of(i)), "x": p.x, "y": p.y, "w": p.w, "h": p.h, "kind": b.kind, "title": clip(b.title, MAX_CHARS), "badge": b.badge, "sub": b.sub,
                          "collapsed": b.collapsed, "hidden": b.hidden, "dashed": b.dashed,
                          "rows": [{"node": r.node, "path": pointer(model.path_of(r.node)) if r.node is not None and r.node in model.nodes else None,
                                    "k": r.key, "v": clip(r.value), "t": r.vkind} for r in b.rows]})
    x0, y0, x1, y1 = lay.bounds()
    out = {"view": "diagram", "orientation": pres.orientation, "bounds": [x0, y0, x1, y1], "boxes": boxes_out, "edges": edges_out,
           "metrics": {**lay.metrics, "boxes": float(len(boxes_out)), "displacement": shift}}
    out["hash"] = layout_hash(Layout(lay.nodes, {(e["from"], e["to"]): [tuple(p) for p in e["path"]] for e in edges_out if e["kind"] == "child"}))
    return out


def _cross_edge(a: Placed, b: Placed, orientation: str) -> list[tuple[float, float]]:
    """A reference edge between two boxes that need not be parent and child: from the nearer side of ``a`` to the nearer side of ``b``."""
    horizontal = orientation in ("LR", "RL")
    if horizontal:
        left_to_right = a.x + a.w <= b.x
        x0 = a.x + a.w if left_to_right else a.x
        x1 = b.x if left_to_right else b.x + b.w
        if abs(a.x - b.x) < 1e-6 and abs(a.w - b.w) < 1e-6:           # same column: leave and enter on the same side so the curve bulges out
            x0, x1 = a.x + a.w, b.x + b.w
        return [(round(x0, 2), round(a.y + a.h / 2, 2)), (round(x1, 2), round(b.y + b.h / 2, 2))]
    top_to_bottom = a.y + a.h <= b.y
    y0 = a.y + a.h if top_to_bottom else a.y
    y1 = b.y if top_to_bottom else b.y + b.h
    if abs(a.y - b.y) < 1e-6 and abs(a.h - b.h) < 1e-6:
        y0, y1 = a.y + a.h, b.y + b.h
    return [(round(a.x + a.w / 2, 2), round(y0, 2)), (round(b.x + b.w / 2, 2), round(y1, 2))]


# -- schema diagram ------------------------------------------------------------------------------------------------------------------------
def schema_geometry(schema: Any, pres: Presentation | None = None, *, kind: str = "authoritative") -> dict[str, Any]:
    """Boxes and edges for a JSON Schema: one box for every subschema that names properties (and for ``$defs``), edges for what they refer to.
    Remote ``$ref`` targets are drawn as dashed boxes with their URI; nothing is fetched."""
    pres = pres or Presentation(orientation="TB")
    boxes: dict[int, Box] = {}
    edges: list[DEdge] = []
    ids: dict[str, int] = {}
    todo: list[tuple[str, Any, str]] = []

    def box_for(ptr: str, sub: Any, title: str) -> int:
        if ptr in ids:
            return ids[ptr]
        ident = len(ids) + 1
        ids[ptr] = ident
        boxes[ident] = Box(ident, "schema", title)
        todo.append((ptr, sub, title))
        return ident

    if not isinstance(schema, dict):
        root = box_for("", schema, "Schema")
        boxes[root].rows.append(Row(None, "", "true" if schema is True else "false" if schema is False else "invalid", "boolean"))
    else:
        title = schema.get("title") if isinstance(schema.get("title"), str) else "Schema"
        root = box_for("", schema, title)
    external: dict[str, int] = {}

    def target_of(ref: str, here: str) -> int | None:
        if ref.startswith("#"):
            if ref == "#":
                return ids[""]
            try:
                path = parse_pointer(ref[1:])
            except ValueError:
                return None
            sub = schema
            for seg in path:
                if isinstance(sub, dict) and seg in sub:
                    sub = sub[seg]
                elif isinstance(sub, list) and str(seg).isdigit() and int(seg) < len(sub):
                    sub = sub[int(seg)]
                else:
                    return None
            return box_for(ref[1:], sub, str(path[-1]) if path else "Schema")
        if ref not in external:
            ident = len(ids) + len(external) + 1000000
            external[ref] = ident
            boxes[ident] = Box(ident, "external", clip(ref, 40), dashed=True)
            boxes[ident].rows.append(Row(None, "", "not fetched", "more"))
        return external[ref]

    def type_text(sub: Any) -> str:
        if not isinstance(sub, dict):
            return "any"
        t = sub.get("type")
        if isinstance(t, list):
            return "|".join(str(x) for x in t)
        if isinstance(t, str):
            if t == "array" and isinstance(sub.get("items"), dict) and isinstance(sub["items"].get("type"), str):
                return f"{sub['items']['type']}[]"
            return t
        if "$ref" in sub:
            return "→ " + str(sub["$ref"]).rsplit("/", 1)[-1]
        if "enum" in sub:
            return "enum"
        if "const" in sub:
            return "const"
        return "any"

    for ptr, sub, title in todo:                                 # todo grows while we iterate
        ident = ids[ptr]
        box = boxes[ident]
        if not isinstance(sub, dict):
            continue
        required = set(sub.get("required") or []) if isinstance(sub.get("required"), list) else set()
        props = sub.get("properties") if isinstance(sub.get("properties"), dict) else {}
        if sub.get("type"):
            box.badge = type_text(sub)
        for name, ps in list(props.items())[:pres.max_rows * 3]:
            label = ("• " if name in required else "") + str(name)
            box.rows.append(Row(None, label, type_text(ps), "string"))
            if isinstance(ps, dict):
                child_ptr = f"{ptr}/properties/{str(name).replace('~', '~0').replace('/', '~1')}"
                if "$ref" in ps and isinstance(ps["$ref"], str):
                    t = target_of(ps["$ref"], child_ptr)
                    if t is not None:
                        edges.append(DEdge(ident, t, "ref", str(name)))
                elif ps.get("properties") or (ps.get("type") == "array" and isinstance(ps.get("items"), dict) and (ps["items"].get("properties") or "$ref" in ps["items"])):
                    inner = ps if ps.get("properties") else ps["items"]
                    inner_ptr = child_ptr if ps.get("properties") else child_ptr + "/items"
                    if "$ref" in inner and isinstance(inner["$ref"], str):
                        t = target_of(inner["$ref"], inner_ptr)
                    else:
                        t = box_for(inner_ptr, inner, str(name))
                    if t is not None:
                        edges.append(DEdge(ident, t, "ref" if "$ref" in inner else "child", str(name) + ("[]" if inner is not ps else "")))
        if len(props) > pres.max_rows * 3:
            box.rows.append(Row(None, "", f"… +{len(props) - pres.max_rows * 3} more", "more"))
        for key in ("allOf", "anyOf", "oneOf", "prefixItems"):
            if isinstance(sub.get(key), list):
                for i, alt in enumerate(sub[key]):
                    if isinstance(alt, dict) and "$ref" in alt and isinstance(alt["$ref"], str):
                        t = target_of(alt["$ref"], f"{ptr}/{key}/{i}")
                    else:
                        t = box_for(f"{ptr}/{key}/{i}", alt, f"{key}[{i}]")
                    if t is not None:
                        edges.append(DEdge(ident, t, "ref" if isinstance(alt, dict) and "$ref" in alt else "child", f"{key}[{i}]"))
        for key in ("items", "additionalProperties", "not", "if", "then", "else", "contains", "propertyNames", "unevaluatedProperties"):
            alt = sub.get(key)
            if isinstance(alt, dict) and key != "items" or (key == "items" and isinstance(alt, dict) and not props):
                if "$ref" in alt and isinstance(alt["$ref"], str):
                    t = target_of(alt["$ref"], f"{ptr}/{key}")
                    kind_ = "ref"
                else:
                    t = box_for(f"{ptr}/{key}", alt, key)
                    kind_ = "child"
                if t is not None:
                    edges.append(DEdge(ident, t, kind_, key))
        if "$ref" in sub and isinstance(sub["$ref"], str) and not props:
            t = target_of(sub["$ref"], ptr)
            if t is not None:
                edges.append(DEdge(ident, t, "ref", "$ref"))
        for dkey in ("$defs", "definitions"):
            if isinstance(sub.get(dkey), dict):
                for name, d in sub[dkey].items():
                    if isinstance(d, dict):
                        t = box_for(f"{ptr}/{dkey}/{str(name).replace('~', '~0').replace('/', '~1')}", d, str(name))
                        edges.append(DEdge(ident, t, "child", f"{dkey}"))
    for b in boxes.values():
        measure_box(b)
    nodes = list(boxes)
    seen: set[tuple[int, int]] = set()
    plain = []
    for e in edges:
        if (e.source, e.target) not in seen:
            seen.add((e.source, e.target))
            plain.append(e)
    lay = layered(nodes, [(e.source, e.target) for e in plain], {i: (b.w, b.h) for i, b in boxes.items()}, orientation=pres.orientation)
    apply_manual(lay, Graph(boxes, plain, root), pres)
    ptr_of = {v: k for k, v in ids.items()}
    boxes_out = [{"id": i, "path": ptr_of.get(i), "x": lay.nodes[i].x, "y": lay.nodes[i].y, "w": lay.nodes[i].w, "h": lay.nodes[i].h, "kind": b.kind, "title": clip(b.title),
                  "badge": b.badge, "sub": "", "collapsed": False, "hidden": 0, "dashed": b.dashed,
                  "rows": [{"node": None, "k": r.key, "v": clip(r.value), "t": r.vkind} for r in b.rows]} for i, b in boxes.items()]
    edges_out = [{"from": e.source, "to": e.target, "kind": e.kind, "label": e.label, "path": [[x, y] for x, y in lay.edges[(e.source, e.target)]]}
                 for e in plain if (e.source, e.target) in lay.edges]
    x0, y0, x1, y1 = lay.bounds()
    for e in plain:                                              # a schema that refers to itself: a loop on the right-hand side of the box
        if e.source == e.target and e.source in lay.nodes:
            p = lay.nodes[e.source]
            edges_out.append({"from": e.source, "to": e.target, "kind": e.kind, "label": e.label,
                              "path": [[round(p.x + p.w, 2), round(p.y + p.h * 0.3, 2)], [round(p.x + p.w + 26, 2), round(p.y + p.h * 0.3, 2)],
                                       [round(p.x + p.w + 26, 2), round(p.y + p.h * 0.7, 2)], [round(p.x + p.w, 2), round(p.y + p.h * 0.7, 2)]]})
            x1 = max(x1, p.x + p.w + 26)
    return {"view": "schema", "provenance": kind, "orientation": pres.orientation, "bounds": [x0, y0, x1, y1], "boxes": boxes_out, "edges": edges_out,
            "metrics": {**lay.metrics, "boxes": float(len(boxes_out))}, "hash": layout_hash(lay)}


# -- hierarchical tree ---------------------------------------------------------------------------------------------------------------------
def tree_rows(model: Model, pres: Presentation, *, offset: int = 0, limit: int = 200, default_depth: int = 2, scope: Node | None = None) -> dict[str, Any]:
    """The outline as rows, windowed: ``total`` rows are visible, ``rows`` holds ``limit`` of them from ``offset``. A row's depth and open state follow
    the presentation (open by default down to ``default_depth``)."""
    root = scope or model.nodes[model.root]
    rows: list[dict[str, Any]] = []
    total = 0
    stack: list[tuple[Node, int]] = [(root, 0)]
    while stack:
        node, depth = stack.pop()
        kids = [model.nodes[c] for c in node.children]
        if node.id in pres.tree_open:
            opened = True
        elif node.id in pres.tree_closed:
            opened = False
        else:
            opened = depth < default_depth
        if offset <= total < offset + limit:
            rows.append({"id": node.id, "depth": depth, "kind": node.kind, "label": _tree_label(model, node), "summary": _tree_summary(model, node, kids),
                         "children": len(kids), "open": opened and bool(kids), "path": pointer(model.path_of(node.id))})
        total += 1
        if opened:
            for k in reversed(kids):
                stack.append((k, depth + 1))
    return {"view": "tree", "total": total, "offset": offset, "rows": rows}


def _tree_label(model: Model, node: Node) -> str:
    if node.parent is None:
        return "document" if model.format != "json" else "root"
    parent = model.nodes[node.parent]
    if node.key is not None:
        return node.key
    if model.format == "markdown" and node.kind not in DATA_KINDS:
        meta = node.meta or {}
        return clip(meta.get("text") or node.kind.replace("_", " "), 40) if node.kind != "heading" else "#" * meta.get("level", 1) + " " + clip(meta.get("text", ""), 36)
    return node.key if node.key is not None else f"[{node.index}]" if parent.kind in ("array", "sequence", "stream") else clip(model.text(node), 30)


def _tree_summary(model: Model, node: Node, kids: list[Node]) -> str:
    if node.kind in ("object", "mapping"):
        return f"{{{len(kids)}}}"
    if node.kind in ("array", "sequence"):
        return f"[{len(kids)}]"
    if model.format == "markdown" and node.kind not in DATA_KINDS:
        meta = node.meta or {}
        return clip(meta.get("text", "")) if node.kind in ("paragraph", "table_cell", "list_item") else ""
    if node.kind == "alias":
        return "*" + (node.meta or {}).get("name", "")
    return _scalar_text(model, node)[0]
