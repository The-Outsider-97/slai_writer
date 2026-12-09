"""The canonical structured-data model that every format adapter fills in and every service reads.

One model serves JSON, YAML and Markdown. It is a *derived view of the source text*, never a second copy of the data: the source string is the
authority, the model records where each structural element sits in it (character offsets, counted in Unicode code points exactly as Writer's
server counts text) and what it is. Nothing in the model is persisted; it is rebuilt from the source, so it can never drift from it.

Presentation (positions, collapsed state, zoom, theme) is deliberately absent. It lives beside the source in the document element and
cannot change the source.
"""
from __future__ import annotations

import bisect
import re
from dataclasses import dataclass, field
from typing import Any, Iterator

FORMATS = ("json", "yaml", "markdown")
Segment = str | int


@dataclass(frozen=True, slots=True)
class Limits:
    """Resource limits applied to every parse and traversal. Exceeding one is a diagnostic, never a crash or an unbounded loop."""

    max_source_chars: int = 8_000_000
    max_nodes: int = 400_000
    max_depth: int = 200
    max_scalar_chars: int = 2_000_000
    max_alias_expansion: int = 1_000_000
    max_diagnostics: int = 200


DEFAULT_LIMITS = Limits()


@dataclass(slots=True)
class Diagnostic:
    """A problem found in the source or in the model, located precisely enough to put the caret on it."""

    severity: str                 # error | warning | info
    code: str                     # stable machine-readable id, e.g. json.duplicate_key
    message: str
    start: int                    # source offsets (code points), end exclusive
    end: int
    line: int                     # 1-based, of start
    column: int                   # 1-based, in code points, of start
    kind: str = "syntax"          # syntax | interop | structure | schema | lint
    node: int | None = None
    path: str | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"severity": self.severity, "code": self.code, "message": self.message, "kind": self.kind,
                               "start": self.start, "end": self.end, "line": self.line, "column": self.column}
        if self.node is not None:
            out["node"] = self.node
        if self.path is not None:
            out["path"] = self.path
        return out


class LineIndex:
    """Maps a code-point offset to (line, column), both 1-based, in O(log n)."""

    __slots__ = ("starts", "length")

    def __init__(self, source: str) -> None:
        starts = [0]
        find = source.find
        i = find("\n")
        while i != -1:
            starts.append(i + 1)
            i = find("\n", i + 1)
        self.starts = starts
        self.length = len(source)

    def locate(self, offset: int) -> tuple[int, int]:
        offset = max(0, min(offset, self.length))
        line = bisect.bisect_right(self.starts, offset) - 1
        return line + 1, offset - self.starts[line] + 1

    def offset(self, line: int, column: int) -> int:
        line = max(1, min(line, len(self.starts)))
        return min(self.starts[line - 1] + max(0, column - 1), self.length)

    def line_start(self, line: int) -> int:
        return self.starts[max(1, min(line, len(self.starts))) - 1]

    @property
    def lines(self) -> int:
        return len(self.starts)


@dataclass(slots=True)
class Node:
    """One structural element. ``start``/``end`` span the whole element in the source (for a member: its value); ``kstart``/``kend`` span its key."""

    id: int
    kind: str
    parent: int | None
    start: int
    end: int
    key: str | None = None                  # object key / mapping key text when the key is a plain string
    kstart: int = -1                        # span of the key (inclusive of quotes), -1 when the node has no key
    kend: int = -1
    index: int = -1                         # position among its parent's children
    children: list[int] = field(default_factory=list)
    meta: dict[str, Any] | None = None      # format-specific facts (yaml anchor/tag/style, markdown level/info, …)

    @property
    def is_container(self) -> bool:
        return bool(self.children) or self.kind in CONTAINER_KINDS


CONTAINER_KINDS = frozenset({
    "object", "array", "mapping", "sequence", "stream", "document", "pair",
    "root", "section", "list", "list_item", "table", "table_row", "blockquote", "front_matter",
})


@dataclass(slots=True)
class Edge:
    """A relationship that is not containment: a YAML alias, a Markdown link to a heading, a schema ``$ref``."""

    kind: str                     # alias | link | ref
    source: int                   # node id the reference starts at
    target: int                   # node id it points to
    label: str = ""


@dataclass(slots=True)
class Model:
    format: str
    dialect: str
    source: str
    root: int
    nodes: dict[int, Node]
    lines: LineIndex
    edges: list[Edge] = field(default_factory=list)
    diagnostics: list[Diagnostic] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)
    next_id: int = 1

    # -- access ---------------------------------------------------------------------------------------------------
    def node(self, ident: int) -> Node:
        return self.nodes[ident]

    def text(self, node: Node) -> str:
        return self.source[node.start:node.end]

    def key_text(self, node: Node) -> str:
        return self.source[node.kstart:node.kend] if node.kstart >= 0 else ""

    def child_nodes(self, node: Node) -> Iterator[Node]:
        for ident in node.children:
            yield self.nodes[ident]

    def walk(self, start: int | None = None) -> Iterator[Node]:
        """Pre-order, iterative (no recursion limit), in document order."""
        stack = [self.root if start is None else start]
        while stack:
            node = self.nodes[stack.pop()]
            yield node
            stack.extend(reversed(node.children))

    def depth(self, node: Node) -> int:
        d = 0
        while node.parent is not None:
            node = self.nodes[node.parent]
            d += 1
        return d

    def path_of(self, ident: int) -> list[Segment]:
        """The structural path of a node: object keys (text) and array indexes (int). Mutable: it changes when siblings move."""
        out: list[Segment] = []
        node = self.nodes[ident]
        while node.parent is not None:
            parent = self.nodes[node.parent]
            out.append(segment_of(parent, node))
            node = parent
        out.reverse()
        return out

    def pointer_of(self, ident: int) -> str:
        return pointer(self.path_of(ident))

    def resolve(self, path: list[Segment] | str) -> Node | None:
        """Follow a path (or an RFC 6901 pointer) from the root. For duplicate JSON keys the first matching member is returned."""
        segments = parse_pointer(path) if isinstance(path, str) else path
        node = self.nodes[self.root]
        for seg in segments:
            found: Node | None = None
            if isinstance(seg, int) and not isinstance(seg, bool):
                if 0 <= seg < len(node.children):
                    found = self.nodes[node.children[seg]]
            else:
                text = str(seg)
                if node.kind in INDEXED_KINDS:
                    if text.isdigit() and int(text) < len(node.children):
                        found = self.nodes[node.children[int(text)]]
                else:
                    for ident in node.children:
                        child = self.nodes[ident]
                        if child.key == text:
                            found = child
                            break
            if found is None:
                return None
            node = found
        return node

    def node_at(self, offset: int) -> Node:
        """The innermost node whose span contains ``offset`` (the source position → structure direction of the synchronisation)."""
        node = self.nodes[self.root]
        while True:
            hit: Node | None = None
            kids = node.children
            lo, hi = 0, len(kids)
            while lo < hi:                                    # children are in source order: binary search
                mid = (lo + hi) // 2
                child = self.nodes[kids[mid]]
                lo_edge = child.kstart if 0 <= child.kstart < child.start else child.start
                if offset < lo_edge:
                    hi = mid
                elif offset >= child.end:
                    lo = mid + 1
                else:
                    hit = child
                    break
            if hit is None:
                return node
            node = hit

    def diagnose(self, severity: str, code: str, message: str, start: int, end: int, *, kind: str = "syntax",
                 node: int | None = None, limit: int = DEFAULT_LIMITS.max_diagnostics) -> None:
        if len(self.diagnostics) >= limit:
            return
        line, column = self.lines.locate(start)
        self.diagnostics.append(Diagnostic(severity, code, message, start, end, line, column, kind, node))

    @property
    def errors(self) -> list[Diagnostic]:
        return [d for d in self.diagnostics if d.severity == "error"]


INDEXED_KINDS = frozenset({"array", "sequence", "stream", "list", "root", "section", "table", "table_row", "list_item", "blockquote",
                           "document", "front_matter"})


def segment_of(parent: Node, node: Node) -> Segment:
    if parent.kind in INDEXED_KINDS or node.key is None:
        return node.index
    return node.key


@dataclass(slots=True)
class ParseResult:
    """A model when the source parses, otherwise ``model`` is None and ``diagnostics`` holds the error. Diagnostics are never lost."""

    model: Model | None
    diagnostics: list[Diagnostic]

    @property
    def ok(self) -> bool:
        return self.model is not None


def fatal(source: str, code: str, message: str, start: int, end: int | None = None) -> ParseResult:
    """A syntax error that stops the parse, located at ``start`` (and, where useful, spanning to ``end``)."""
    line, column = LineIndex(source).locate(start)
    return ParseResult(None, [Diagnostic("error", code, message, start, start + 1 if end is None else end, line, column)])


# -- RFC 6901 JSON Pointer ------------------------------------------------------------------------------------------
_ESC = re.compile(r"~[01]")


def pointer(path: list[Segment]) -> str:
    return "".join("/" + str(s).replace("~", "~0").replace("/", "~1") for s in path)


def parse_pointer(text: str) -> list[Segment]:
    if text in ("", "#"):
        return []
    if text.startswith("#"):
        text = text[1:]
    if not text.startswith("/"):
        raise ValueError("A JSON Pointer is empty or starts with '/'.")
    return [_ESC.sub(lambda m: "~" if m.group() == "~0" else "/", part) for part in text[1:].split("/")]
