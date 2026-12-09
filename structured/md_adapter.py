"""Markdown adapter: CommonMark 0.31.2 plus the GitHub Flavored Markdown tables, strikethrough and task lists.

Two different structures are kept apart on purpose:

* the **syntax tree** (this module's ``parse_markdown``): what the document actually is - headings, paragraphs, lists, tables, code, HTML,
  link definitions, with the YAML front matter and valid embedded JSON/YAML code blocks expanded into their own nodes. This is the model.
* the **outline** (:func:`build_outline`): a *derived* view that nests blocks under the headings above them. It is computed from the tree,
  never stored, and never replaces it.

Block ranges are line-granular and start at the first character of the first line (so a list item range includes its marker and indent,
and a block quote line its ``>``). Inline structure is summarised in ``meta`` (links, images, text), not modelled as nodes. A Markdown
document has no syntax errors: every input parses. Problems are *lint*, reported separately and never confused with the grammar.

The parser is markdown-it-py. It reproduces all 652 CommonMark 0.31.2 examples (three differ only in the whitespace of an empty
``<blockquote>``); see ``tests/test_structured_markdown.py``. GFM *autolink* extension examples are not supported (they need ``linkify``).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from markdown_it import MarkdownIt

from .json_adapter import parse_json
from .model import DEFAULT_LIMITS, Edge, LineIndex, Limits, Model, Node, ParseResult, fatal
from .yaml_adapter import parse_yaml

_FRONT = re.compile(r"\A(﻿?)---[ \t]*\r?\n(.*?)(?:\r?\n)(?:---|\.\.\.)[ \t]*(?:\r?\n|\Z)", re.S)
_TASK = re.compile(r"^[ \t>]*(?:[-+*]|\d{1,9}[.)])[ \t]+\[([ xX])\](?=[ \t]|$)")
_SLUG_DROP = re.compile(r"[^\w\- ]", re.U)
_EMBED_LANGS = {"json": "json", "jsonc": None, "yaml": "yaml", "yml": "yaml"}
_BLOCKS = {"heading_open": "heading", "paragraph_open": "paragraph", "bullet_list_open": "list", "ordered_list_open": "list",
           "list_item_open": "list_item", "blockquote_open": "blockquote", "table_open": "table", "tr_open": "table_row"}
_LEAVES = {"fence": "code", "code_block": "code", "html_block": "html", "hr": "thematic_break"}


def _markdown() -> MarkdownIt:
    md = MarkdownIt("commonmark").enable(["table", "strikethrough"])
    md.options["maxNesting"] = 30
    return md


def slugify(text: str) -> str:
    """GitHub's heading anchor: lower-case, drop punctuation, spaces to hyphens."""
    return _SLUG_DROP.sub("", text.strip().lower()).replace(" ", "-")


def parse_markdown(source: str, limits: Limits = DEFAULT_LIMITS, first_id: int = 1) -> ParseResult:
    if len(source) > limits.max_source_chars:
        return fatal(source, "limit.source_size", f"The source has {len(source):,} characters; the limit is {limits.max_source_chars:,}.", 0, 0)
    lines = LineIndex(source)
    nodes: dict[int, Node] = {}
    ident = first_id
    root = Node(ident, "root", None, 0, len(source))
    nodes[ident] = root
    ident += 1
    notes: list[tuple[str, str, str, int, int, int | None, str]] = []

    def line_start(line: int) -> int:
        return lines.starts[line] if line < len(lines.starts) else len(source)

    def line_end(line: int) -> int:
        """Offset just after the last character of ``line`` (its newline excluded)."""
        if line + 1 < len(lines.starts):
            end = lines.starts[line + 1] - 1
            return end - 1 if end > lines.starts[line] and source[end - 1] == "\r" else end
        return len(source)

    # -- front matter: masked out (keeping its line count) so Markdown never sees it, then expanded as YAML ----------------
    masked = source
    front = _FRONT.match(source)
    front_node: Node | None = None
    if front:
        end = front.end()
        masked = re.sub(r"[^\n]", " ", source[:end]) + source[end:]
        front_node = Node(ident, "front_matter", root.id, front.start(), _strip_nl(source, end), index=0)
        front_node.meta = {"format": "yaml", "content_start": front.start(2), "content_end": front.end(2)}
        nodes[ident] = front_node
        root.children.append(ident)
        ident += 1

    env: dict[str, Any] = {}
    try:
        tokens = _markdown().parse(masked, env)
    except RecursionError:
        return fatal(source, "limit.depth", "The document is nested too deeply to read safely.", 0)

    stack: list[Node] = [root]
    inline_of: dict[int, dict[str, Any]] = {}
    links: list[tuple[Node, str, int]] = []          # (block node, href, index)
    closers: dict[int, str] = {}
    for tok in tokens:
        if len(nodes) - 0 > limits.max_nodes:
            return fatal(source, "limit.nodes", f"The document has more than {limits.max_nodes:,} blocks.", 0)
        parent = stack[-1]
        kind = _BLOCKS.get(tok.type) if tok.nesting == 1 else _LEAVES.get(tok.type)
        if tok.nesting == -1:
            if tok.type.replace("_close", "_open") in _BLOCKS and len(stack) > 1:
                stack.pop()
            continue
        if tok.type == "inline":
            info = inline_of.setdefault(parent.id, {"text": "", "links": [], "images": [], "emphasis": 0, "code": 0, "html": 0})
            info["text"] = (info["text"] + " " + _plain(tok)).strip() if info["text"] else _plain(tok)
            for child in tok.children or []:
                if child.type == "link_open":
                    info["links"].append(child.attrGet("href") or "")
                elif child.type == "image":
                    info["images"].append(child.attrGet("src") or "")
                elif child.type in ("em_open", "strong_open", "s_open"):
                    info["emphasis"] += 1
                elif child.type == "code_inline":
                    info["code"] += 1
                elif child.type == "html_inline":
                    info["html"] += 1
            continue
        if kind is None:
            continue                                 # thead/tbody/th/td: their rows carry the structure
        if not tok.map:
            continue
        start = line_start(tok.map[0])
        node = Node(ident, kind, parent.id, start, max(start, _strip_nl(source, line_end(tok.map[1] - 1))))
        node.index = len(parent.children)
        parent.children.append(ident)
        nodes[ident] = node
        ident += 1
        meta: dict[str, Any] = {"line": tok.map[0] + 1, "end_line": tok.map[1]}
        if kind == "heading":
            meta["level"] = int(tok.tag[1])
            meta["style"] = "setext" if tok.markup in ("=", "-") else "atx"
        elif kind == "list":
            meta["ordered"] = tok.type == "ordered_list_open"
            meta["marker"] = tok.markup
        elif kind == "list_item":
            first = source[node.start:line_end(tok.map[0])]
            task = _TASK.match(first)
            if task:
                meta["task"] = True
                meta["checked"] = task.group(1) in "xX"
        elif kind == "code":
            info = (tok.info or "").strip()
            meta["fenced"] = tok.type == "fence"
            meta["info"] = info
            meta["lang"] = info.split()[0] if info else ""
            if tok.type == "fence":
                meta["fence"] = tok.markup
                last = source[line_start(tok.map[1] - 1):line_end(tok.map[1] - 1)].strip()
                meta["closed"] = tok.map[1] - tok.map[0] >= 2 and last.startswith(tok.markup) and set(last) <= set(tok.markup[0])
            meta["lines"] = max(0, (tok.map[1] - tok.map[0]) - (2 if meta.get("closed") else 1 if tok.type == "fence" else 0))
        elif kind == "html":
            meta["tag"] = (re.match(r"\s*<\s*/?\s*([A-Za-z][A-Za-z0-9-]*|!--)", tok.content) or [None, ""])[1]
        elif kind == "table":
            meta["delimiter_line"] = tok.map[0] + 2
        node.meta = meta
        if tok.nesting == 1:
            stack.append(node)
        # a block (or leaf) that is a table row gets its cells below, once the whole table is known

    for owner_id, info in inline_of.items():
        owner = nodes[owner_id]
        meta = owner.meta if owner.meta is not None else {}
        owner.meta = meta
        meta["text"] = info["text"][:240]
        for key in ("links", "images", "emphasis", "code", "html"):
            if info[key]:
                meta[key] = info[key]
        for i, href in enumerate(info["links"]):
            links.append((owner, href, i))

    # -- link reference definitions: markdown-it consumes them, but reports where they were ---------------------------------
    for label, ref in sorted((env.get("references") or {}).items(), key=lambda kv: kv[1].get("map", [0])[0]):
        span = ref.get("map")
        if not span:
            continue
        start = line_start(span[0])
        end = max(start, _strip_nl(source, line_end(span[1] - 1)))
        container = _container_for(nodes, root, start, end)
        node = Node(ident, "link_definition", container.id, start, end)
        node.meta = {"label": label.lower(), "href": ref.get("href", ""), "title": ref.get("title", ""), "line": span[0] + 1}
        nodes[ident] = node
        ident += 1
        _insert_in_order(container, node, nodes)
    # -- table cells: split each row line on unescaped pipes ---------------------------------------------------------------
    for node in list(nodes.values()):
        if node.kind == "table":
            _table_cells(source, node, nodes, lines, ident_box := [ident])
            ident = ident_box[0]
    _renumber(nodes)

    # -- headings: anchors, derived structure ---------------------------------------------------------------------------------
    slugs: dict[str, int] = {}
    anchors: dict[str, int] = {}
    for node in _in_order(nodes, root.id):
        if node.kind == "heading":
            base = slugify((node.meta or {}).get("text", ""))
            n = slugs.get(base, 0)
            slugs[base] = n + 1
            slug = base if n == 0 else f"{base}-{n}"
            (node.meta or {})["slug"] = slug
            anchors[slug] = node.id

    model = Model("markdown", "commonmark-0.31.2+gfm", source, root.id, nodes, lines, [], [], {"front_matter": front is not None}, next_id=ident)
    ident = _expand_embedded(model, source, limits, front_node, notes)
    model.next_id = ident

    # -- relationships: internal links to headings --------------------------------------------------------------------------------
    for owner, href, _ in links:
        if href.startswith("#") and len(href) > 1:
            target = anchors.get(href[1:].lower()) or anchors.get(href[1:])
            if target is not None:
                model.edges.append(Edge("link", owner.id, target, href))
            else:
                notes.append(("warning", "md.broken_anchor", f"The link {href} does not match any heading.", owner.start, owner.end, owner.id, "lint"))
    _lint(model, notes)
    for severity, code, message, start, end, node_id, kind in notes:
        model.diagnose(severity, code, message, start, end, kind=kind or "lint", node=node_id, limit=limits.max_diagnostics)
    return ParseResult(model, model.diagnostics)


# -- helpers -----------------------------------------------------------------------------------------------------------------------
def _strip_nl(source: str, end: int) -> int:
    """Move ``end`` back over trailing line breaks, so a range never includes the newline after its last line."""
    while end > 0 and source[end - 1] in "\r\n":
        end -= 1
    return end


def _plain(token: Any) -> str:
    out = []
    for child in token.children or []:
        if child.type in ("text", "code_inline"):
            out.append(child.content)
        elif child.type in ("softbreak", "hardbreak"):
            out.append(" ")
        elif child.type == "image":
            out.append(child.content)
    return "".join(out).strip() if token.children else token.content.strip()


def _container_for(nodes: dict[int, Node], root: Node, start: int, end: int) -> Node:
    """The innermost container block (document, quote, list item) whose range holds [start, end]: where a consumed definition belongs."""
    best = root
    stack = [root]
    while stack:
        node = stack.pop()
        for cid in node.children:
            child = nodes[cid]
            if child.kind in ("blockquote", "list", "list_item") and child.start <= start and end <= child.end:
                best = child if child.kind != "list" else best
                stack.append(child)
    return best


def _insert_in_order(parent: Node, node: Node, nodes: dict[int, Node]) -> None:
    pos = 0
    for i, c in enumerate(parent.children):
        if nodes[c].start < node.start:
            pos = i + 1
    parent.children.insert(pos, node.id)


def _renumber(nodes: dict[int, Node]) -> None:
    for node in nodes.values():
        for i, c in enumerate(node.children):
            nodes[c].index = i


def _in_order(nodes: dict[int, Node], root: int):
    stack = [root]
    while stack:
        node = nodes[stack.pop()]
        yield node
        stack.extend(reversed(node.children))


_PIPE = re.compile(r"(?<!\\)\|")


def _table_cells(source: str, table: Node, nodes: dict[int, Node], lines: LineIndex, ident_box: list[int]) -> None:
    aligns: list[str] = []
    delim_line = (table.meta or {}).get("delimiter_line", 0)
    if delim_line:
        row = source[lines.starts[delim_line - 1]:lines.starts[delim_line] - 1 if delim_line < len(lines.starts) else len(source)]
        for part in row.strip().strip("|").split("|"):
            p = part.strip()
            aligns.append("center" if p.startswith(":") and p.endswith(":") else "left" if p.startswith(":") else "right" if p.endswith(":") else "")
        table.meta = {**(table.meta or {}), "align": aligns, "columns": len(aligns)}
    for rid in table.children:
        row = nodes[rid]
        if row.kind != "table_row":
            continue
        text = source[row.start:row.end]
        cuts = [m.start() for m in _PIPE.finditer(text)]
        bounds: list[tuple[int, int]] = []
        prev = -1
        for cut in cuts + [len(text)]:
            bounds.append((prev + 1, cut))
            prev = cut
        if cuts and text[: cuts[0]].strip() == "":
            bounds = bounds[1:]
        if cuts and text[cuts[-1] + 1:].strip() == "" and bounds:
            bounds = bounds[:-1]
        for s, e in bounds:
            raw = text[s:e]
            lead = len(raw) - len(raw.lstrip())
            cs, ce = row.start + s + lead, row.start + e - (len(raw) - len(raw.rstrip()))
            cell = Node(ident_box[0], "table_cell", row.id, cs, max(cs, ce), index=len(row.children))
            cell.meta = {"text": source[cs:max(cs, ce)].replace("\\|", "|")}
            nodes[ident_box[0]] = cell
            ident_box[0] += 1
            row.children.append(cell.id)
        if row.meta:
            row.meta.pop("text", None)


def _expand_embedded(model: Model, source: str, limits: Limits, front_node: Node | None, notes: list) -> int:
    """Parse the YAML front matter and valid JSON/YAML code blocks with their own adapters and hang the result under the block."""
    ident = model.next_id
    targets: list[tuple[Node, str, int, int]] = []
    if front_node is not None:
        targets.append((front_node, "yaml", front_node.meta["content_start"], front_node.meta["content_end"]))
    for node in model.nodes.values():
        if node.kind != "code" or not (node.meta or {}).get("fenced"):
            continue
        fmt = _EMBED_LANGS.get((node.meta or {}).get("lang", "").lower())
        parent = model.nodes[node.parent] if node.parent is not None else None
        if fmt is None or parent is None or parent.kind != "root" or source[node.start:node.start + 1] == " ":
            continue                                         # nested in a list or quote, or indented: the lines carry a container prefix
        first_nl = source.find("\n", node.start)
        if first_nl == -1 or first_nl >= node.end:
            continue
        cs = first_nl + 1
        ce = node.end
        if (node.meta or {}).get("closed"):
            ce = source.rfind("\n", cs, node.end)
            ce = cs if ce == -1 else ce
        targets.append((node, fmt, cs, max(cs, ce)))
    for owner, fmt, cs, ce in targets:
        text = source[cs:ce]
        if not text.strip():
            continue
        result = parse_json(text, limits, ident) if fmt == "json" else parse_yaml(text, limits, ident)
        if result.model is None:
            d = result.diagnostics[0]
            what = "front matter" if owner.kind == "front_matter" else f"{fmt.upper()} block"
            model.diagnose("warning", "md.embedded_invalid", f"The {what} is not valid {fmt.upper()}: {d.message}", cs + d.start, cs + d.end,
                           kind="embedded", node=owner.id, limit=limits.max_diagnostics)
            continue
        sub = result.model
        for n in sub.nodes.values():
            n.start += cs
            n.end += cs
            if n.kstart >= 0:
                n.kstart += cs
                n.kend += cs
            if n.meta and "content_start" in n.meta:
                n.meta["content_start"] += cs
            if n.parent is None and n.id == sub.root:
                n.parent = owner.id
                n.index = 0
        model.nodes.update(sub.nodes)
        model.edges.extend(sub.edges)
        owner.children = [sub.root]
        owner.meta = {**(owner.meta or {}), "embedded": fmt, "embedded_root": sub.root}
        for d in sub.diagnostics:
            model.diagnose(d.severity, d.code, d.message, d.start + cs, d.end + cs, kind=d.kind if d.kind != "syntax" else "embedded",
                           node=d.node, limit=limits.max_diagnostics)
        ident = sub.next_id
    return ident


def _lint(model: Model, notes: list) -> None:
    """Optional rules, reported as lint. None of these is a Markdown syntax error."""
    previous = 0
    h1: list[Node] = []
    seen: dict[tuple[int | None, str], Node] = {}
    root = model.nodes[model.root]
    for node in _in_order(model.nodes, root.id):
        meta = node.meta or {}
        if node.kind == "heading":
            level = meta.get("level", 1)
            if previous and level > previous + 1:
                notes.append(("warning", "md.heading_skip", f"The heading level jumps from H{previous} to H{level}.", node.start, node.end, node.id, "lint"))
            previous = level
            if level == 1:
                h1.append(node)
            key = (node.parent, meta.get("text", "").lower())
            if key in seen and meta.get("text"):
                notes.append(("info", "md.duplicate_heading", f"The heading \"{meta['text']}\" is repeated (also at line {seen[key].meta['line']}); its "
                              f"link anchor becomes #{meta.get('slug')}.", node.start, node.end, node.id, "lint"))
            else:
                seen[key] = node
        elif node.kind == "code" and meta.get("fenced") and not meta.get("closed"):
            notes.append(("warning", "md.unclosed_fence", "The code fence is never closed; the rest of the document is code.", node.start, node.start + 3,
                          node.id, "lint"))
    for extra in h1[1:]:
        notes.append(("info", "md.multiple_h1", "The document has more than one level-1 heading.", extra.start, extra.end, extra.id, "lint"))


def embedded_span(model: Model, anchor: Node) -> tuple[int, int]:
    """Source offsets of the JSON/YAML text Writer expanded inside a code block or front matter (``anchor``)."""
    meta = anchor.meta or {}
    if "content_start" in meta:
        return meta["content_start"], meta["content_end"]
    src = model.source
    start = src.find("\n", anchor.start) + 1
    last = src.rfind("\n", anchor.start, anchor.end)
    end = last + 1 if meta.get("closed", True) and last >= start else anchor.end
    return start, max(start, end)


# -- the derived outline ----------------------------------------------------------------------------------------------------------------
@dataclass(slots=True)
class Section:
    """A heading and everything under it up to the next heading of the same or a higher level. Derived; the syntax tree stays the authority."""

    heading: int | None            # syntax node id of the heading (None for the preamble before the first heading)
    level: int                     # 0 for the document, 1-6 for headings
    title: str
    start: int
    end: int
    blocks: list[int] = field(default_factory=list)       # syntax node ids of the blocks directly under this heading
    children: list["Section"] = field(default_factory=list)


def build_outline(model: Model) -> Section:
    root_node = model.nodes[model.root]
    doc = Section(None, 0, "Document", root_node.start, root_node.end)
    stack = [doc]
    for cid in root_node.children:
        node = model.nodes[cid]
        if node.kind == "heading":
            level = (node.meta or {}).get("level", 1)
            while stack[-1].level >= level:
                stack.pop()
            sec = Section(node.id, level, (node.meta or {}).get("text", ""), node.start, node.end)
            stack[-1].children.append(sec)
            stack.append(sec)
        else:
            stack[-1].blocks.append(cid)
            for s in stack:
                s.end = max(s.end, node.end)
        if node.kind == "heading":
            for s in stack:
                s.end = max(s.end, node.end)
    return doc
