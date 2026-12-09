"""YAML adapter: YAML 1.2 through ruamel.yaml's *composer* only.

The composer builds the representation graph (nodes with tag, style, anchor and source marks) and never constructs Python objects, so no tag
can run a constructor: ``!!python/object/apply:os.system`` is just a node whose tag is that text. Writer keeps it, shows it, and never
interprets it.

What this adapter adds over the bare composer:

* **Aliases stay aliases.** The composer returns the very same node object for ``*a`` as for ``&a``; here every alias becomes its own
  ``alias`` node (with the span of ``*a``) plus a reference :class:`Edge` to the anchored node. The tree is therefore always a tree, and
  recursive structures (``&a [*a]``) are ordinary: nothing is ever expanded.
* **Source ranges** for every node, key and document, trimmed of the trailing whitespace the composer includes for block collections.
* **Multiple documents**, directives, explicit ``---``/``...`` markers.
* **Resource limits** (depth, nodes, scalar size, alias expansion) reported as diagnostics.
* **Interoperability diagnostics**: duplicate keys, custom tags, ``<<`` merge keys, YAML 1.1 documents.

Comments are not modelled as nodes. They are preserved because edits are made as text patches on the original source (see ``edit.py``).
"""
from __future__ import annotations

import re
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.composer import Composer
from ruamel.yaml.error import MarkedYAMLError
from ruamel.yaml.events import AliasEvent, DocumentEndEvent, DocumentStartEvent
from ruamel.yaml.nodes import MappingNode, ScalarNode, SequenceNode

from .model import DEFAULT_LIMITS, Edge, LineIndex, Limits, Model, Node, ParseResult, fatal

CORE = "tag:yaml.org,2002:"
_PROPS = re.compile(r"(?:(?:&[^\s,\[\]{}]+|![^\s,\[\]{}]*|!<[^>]*>)[ \t\r\n]+)*")
_SAFE_TAG = re.compile(r"^tag:yaml\.org,2002:(map|seq|str|null|bool|int|float|binary|timestamp|set|omap|pairs|merge|value)$")


class _AliasRef:
    """What the composer returns for ``*name``: the target plus where the alias was written."""

    __slots__ = ("target", "name", "start", "end")

    def __init__(self, target: Any, name: str, start: int, end: int) -> None:
        self.target, self.name, self.start, self.end = target, name, start, end


class _Composer(Composer):
    """ruamel's composer with three additions: alias positions, document markers and the resource limits."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.limits: Limits = DEFAULT_LIMITS
        self.documents: list[dict[str, Any]] = []
        self.node_count = 0
        self._pending_alias: AliasEvent | None = None
        self.reused_anchors: list[tuple[str, int, int]] = []
        self.too_big: tuple[str, int] | None = None

    def compose_document(self) -> Any:
        start = self.parser.get_event()               # DocumentStartEvent
        self.anchors = {}
        info: dict[str, Any] = {"start": start.start_mark.index, "explicit_start": bool(getattr(start, "explicit", False)),
                                "version": getattr(start, "version", None), "tags": dict(getattr(start, "tags", None) or {})}
        node = self.compose_node(None, None)
        end = self.parser.get_event()                 # DocumentEndEvent
        info["explicit_end"] = bool(getattr(end, "explicit", False))
        info["end"] = end.end_mark.index
        self.documents.append(info)
        return node

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.parser.check_event(AliasEvent):
            self._pending_alias = self.parser.peek_event()
            return super().compose_node(parent, index)
        event = self.parser.peek_event()
        self.node_count += 1
        if self.node_count > self.limits.max_nodes:
            self.too_big = ("limit.nodes", event.start_mark.index)
            raise _LimitExceeded("nodes")
        anchor = getattr(event, "anchor", None)
        if anchor is not None and anchor in self.anchors:
            self.reused_anchors.append((anchor, event.start_mark.index, event.start_mark.index + len(anchor) + 1))
        value = getattr(event, "value", None)
        if isinstance(value, str) and len(value) > self.limits.max_scalar_chars:
            self.too_big = ("limit.scalar_size", event.start_mark.index)
            raise _LimitExceeded("scalar")
        return super().compose_node(parent, index)

    def return_alias(self, target: Any) -> Any:
        ev = self._pending_alias
        assert ev is not None
        return _AliasRef(target, ev.anchor, ev.start_mark.index, ev.end_mark.index)


class _LimitExceeded(Exception):
    pass


def _loader(limits: Limits, holder: list[_Composer]) -> YAML:
    """A loader whose composer class is private to this call, so concurrent parses (Writer is multi-threaded) share nothing."""

    class Composer_(_Composer):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.limits = limits
            self.warn_double_anchors = False          # reported as a diagnostic by this adapter, not as a Python warning
            holder.append(self)

    y = YAML(typ="rt")
    y.Composer = Composer_
    y.max_depth = limits.max_depth
    y.warn_double_anchors = False
    y.allow_duplicate_keys = True
    return y


def _short(tag: Any) -> str:
    text = str(tag)
    return text[len(CORE):] if text.startswith(CORE) else text


def parse_yaml(source: str, limits: Limits = DEFAULT_LIMITS, first_id: int = 1) -> ParseResult:
    if len(source) > limits.max_source_chars:
        return fatal(source, "limit.source_size", f"The source has {len(source):,} characters; the limit is {limits.max_source_chars:,}.", 0, 0)
    holder: list[_Composer] = []
    y = _loader(limits, holder)
    try:
        roots = list(y.compose_all(source))
    except MarkedYAMLError as exc:
        mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
        at = mark.index if mark is not None else 0
        text = " ".join(x for x in (getattr(exc, "context", None), getattr(exc, "problem", None)) if x) or "Invalid YAML."
        code = "limit.depth" if type(exc).__name__ == "MaxDepthExceededError" else "yaml.syntax"
        return fatal(source, code, text.strip().rstrip(".") + ".", at)
    except _LimitExceeded:
        code, at = (holder[0].too_big if holder and holder[0].too_big else ("limit.nodes", 0))
        return fatal(source, code, "The structure has more elements than the limit." if code == "limit.nodes"
                     else "A scalar is longer than the limit.", at)
    except RecursionError:
        return fatal(source, "limit.depth", "The structure is nested too deeply to read safely.", 0)
    except Exception as exc:                                                 # noqa: BLE001 - a parser bug must not take Writer down
        return fatal(source, "yaml.internal", f"The YAML reader failed unexpectedly ({type(exc).__name__}).", 0)
    composer = holder[0] if holder else None
    return _build(source, roots, composer, limits, first_id)


def _trim_end(source: str, start: int, end: int) -> int:
    """The composer's end mark for block collections runs on over trailing blank space; end the span at the last real character."""
    while end > start and source[end - 1] in " \t\r\n":
        end -= 1
    return end


def _build(source: str, roots: list[Any], composer: _Composer | None, limits: Limits, first_id: int) -> ParseResult:
    lines = LineIndex(source)
    nodes: dict[int, Node] = {}
    edges: list[Edge] = []
    ident = first_id
    seen: dict[int, int] = {}                  # id(ruamel node) → model id (anchored targets are looked up here)
    key_nodes: dict[int, int] = {}             # mapping id → id of the key node waiting for its value
    pending: list[tuple[Node, int]] = []       # (alias node, id(target)): resolved after the walk, when every id exists
    notes: list[tuple[str, str, str, int, int, int | None, str]] = []
    documents = composer.documents if composer else []

    stream: Node | None = None
    if len(roots) != 1:
        stream = Node(ident, "stream", None, 0, len(source))
        nodes[ident] = stream
        ident += 1

    def make(kind: str, parent: Node | None, start: int, end: int, key: tuple[str, int, int] | None = None) -> Node:
        nonlocal ident
        node = Node(ident, kind, parent.id if parent else None, start, end)
        if key is not None:
            node.key, node.kstart, node.kend = key
        if parent is not None:
            node.index = len(parent.children)
            parent.children.append(node.id)
        nodes[ident] = node
        ident += 1
        return node

    # Depth-first, iterative, in document order. Each stack entry: (ruamel node or alias ref, parent, key info, is_key_node)
    for doc_index, rnode in enumerate(roots):
        stack: list[tuple[Any, Node | None, tuple[str, int, int] | None, Node | None]] = [(rnode, stream, None, None)]
        while stack:
            current, parent, key, key_owner = stack.pop()
            if isinstance(current, _AliasRef):
                a = make("alias", parent, current.start, current.end, key)
                a.meta = {"name": current.name}
                if parent is not None and parent.id in key_nodes and key_owner is None:
                    a.meta["key_node"] = key_nodes.pop(parent.id)
                pending.append((a, id(current.target)))
                if key_owner is not None:
                    _detach_key(nodes, a, key_owner)
                    key_nodes[key_owner.id] = a.id
                continue
            start, end = current.start_mark.index, current.end_mark.index if current.end_mark else current.start_mark.index
            props = _PROPS.match(source, start)
            if props and props.end() > start and isinstance(current, (SequenceNode, MappingNode)) and not current.flow_style \
                    and "\n" not in source[start:props.end()]:
                props = None                      # `&a key: v` / `- &a x`: on the same line as the first entry, the property is the *entry's*
            content_start = props.end() if props else start
            tag = _short(current.tag)
            explicit_tag = False
            meta: dict[str, Any] = {}
            if isinstance(current, ScalarNode):
                kind = "scalar"
                meta["type"] = tag if _SAFE_TAG.match(CORE + tag) else "custom"
                meta["style"] = {None: "plain", "'": "single", '"': "double", "|": "literal", ">": "folded"}.get(current.style, str(current.style))
            elif isinstance(current, SequenceNode):
                kind = "sequence"
                meta["style"] = "flow" if current.flow_style else "block"
                if not current.flow_style:
                    end = _trim_end(source, start, end)
            else:
                kind = "mapping"
                meta["style"] = "flow" if current.flow_style else "block"
                if not current.flow_style:
                    end = _trim_end(source, start, end)
            if props and props.end() > start:
                text = source[start:props.end()]
                explicit_tag = "!" in text
                anchor = re.search(r"&([^\s,\[\]{}]+)", text)
                if anchor:
                    meta["anchor"] = anchor.group(1)
                if explicit_tag:
                    meta["tag"] = re.search(r"(!<[^>]*>|![^\s,\[\]{}]*)", text).group(1)    # type: ignore[union-attr]
            meta["content_start"] = content_start
            if kind != "scalar" and not _SAFE_TAG.match(CORE + tag):
                meta["type"] = "custom"
            node = make(kind, parent, start, end, key)
            node.meta = meta
            if parent is not None and parent.id in key_nodes and key_owner is None:
                meta["key_node"] = key_nodes.pop(parent.id)
            seen[id(current)] = node.id
            tag_text = meta.get("tag", "")
            if tag_text and not _SAFE_TAG.match(CORE + tag):
                notes.append(("info", "yaml.custom_tag", f"The tag {tag_text} is kept as written and never interpreted; Writer does not "
                              "construct objects from YAML tags.", start, content_start, node.id, ""))
            if composer and ident - first_id > limits.max_nodes:
                return fatal(source, "limit.nodes", f"The structure has more than {limits.max_nodes:,} elements.", start)
            if isinstance(current, SequenceNode):
                for child in reversed(current.value):
                    stack.append((child, node, None, None))
            elif isinstance(current, MappingNode):
                first_seen: dict[tuple[str, str], int] = {}
                entries: list[tuple[Any, Node | None, tuple[str, int, int] | None, Node | None]] = []
                for k, v in current.value:
                    key_info, needs_node = _key_of(source, k)
                    ident_key = (key_info[0], meta_type(k))
                    if ident_key in first_seen:
                        notes.append(("warning", "yaml.duplicate_key", f"Duplicate mapping key '{key_info[0]}': YAML 1.2 requires unique keys, and "
                                      f"parsers disagree on which value wins (first at line {lines.locate(first_seen[ident_key])[0]}).",
                                      key_info[1], key_info[2], None, ""))
                    else:
                        first_seen[ident_key] = key_info[1]
                    if key_info[0] == "<<":
                        notes.append(("info", "yaml.merge_key", "'<<' is a YAML 1.1 merge key. YAML 1.2 does not define it; tools differ.",
                                      key_info[1], key_info[2], None, ""))
                    if needs_node:                                   # anchored / complex / alias key: a node of its own (role = key)
                        entries.append((k, None, None, node))
                    entries.append((v, node, key_info, None))
                for entry in reversed(entries):
                    stack.append(entry)
            if key_owner is not None:
                # this entry is a *key node*: it hangs off the mapping (parent id) without being one of its children
                _detach_key(nodes, node, key_owner)
                key_nodes[key_owner.id] = node.id
                continue

    for alias, target in pending:
        target_id = seen.get(target)
        if target_id is None:
            continue
        alias.meta = {**(alias.meta or {}), "target": target_id}
        edges.append(Edge("alias", alias.id, target_id, (alias.meta or {}).get("name", "")))

    root = first_id
    model = Model("yaml", "yaml1.2", source, root, nodes, lines, edges, [], {"documents": documents, "streams": len(roots)}, next_id=ident)
    if stream is not None and not roots:
        stream.end = len(source)
    for severity, code, message, start, end, node_id, _ in notes:
        model.diagnose(severity, code, message, start, end, kind="interop" if severity != "error" else "syntax", node=node_id, limit=limits.max_diagnostics)
    if composer:
        for name, start, end in composer.reused_anchors:
            model.diagnose("info", "yaml.reused_anchor", f"The anchor &{name} is defined again; an alias refers to the most recent definition "
                           "before it (YAML 1.2).", start, end, kind="structure", limit=limits.max_diagnostics)
    _alias_checks(model, limits)
    for doc in documents:
        if doc.get("version") and tuple(doc["version"]) == (1, 1):
            model.diagnose("info", "yaml.version_1_1", "This document declares %YAML 1.1: plain scalars such as yes/no or 0777 are resolved by the "
                           "1.1 rules.", doc["start"], doc["start"] + 1, kind="interop", limit=limits.max_diagnostics)
    return ParseResult(model, model.diagnostics)


def meta_type(rnode: Any) -> str:
    if isinstance(rnode, _AliasRef):
        return "alias"
    return _short(rnode.tag) if isinstance(rnode, ScalarNode) else "complex"


def _key_of(source: str, k: Any) -> tuple[tuple[str, int, int], bool]:
    """(key text and span, whether the key needs a node of its own). Plain scalar keys without an anchor need none."""
    if isinstance(k, _AliasRef):
        return (f"*{k.name}", k.start, k.end), True
    s, e = k.start_mark.index, k.end_mark.index
    if isinstance(k, ScalarNode):
        return (k.value, s, e), getattr(k, "anchor", None) is not None
    return (_trim(source, s, e), s, _trim_end(source, s, e)), True


def _trim(source: str, s: int, e: int) -> str:
    return " ".join(source[s:_trim_end(source, s, e)].split())


def _detach_key(nodes: dict[int, Node], node: Node, mapping: Node) -> None:
    """A key subtree is stored as a node (so aliases can target it and the diagram can show it) but is not a child of the mapping."""
    if node.parent is not None:
        parent = nodes[node.parent]
        if node.id in parent.children:
            parent.children.remove(node.id)
    node.parent = mapping.id
    node.index = -1
    node.meta = {**(node.meta or {}), "role": "key"}


def _alias_checks(model: Model, limits: Limits) -> None:
    """Size of the structure if every alias were expanded, without expanding anything. Flags bombs and recursion."""
    if not model.edges:
        return
    targets = {e.source: e.target for e in model.edges}
    memo: dict[int, int | None] = {}                      # None = infinite (recursive)
    visiting: set[int] = set()

    def size(ident: int) -> int | None:
        # iterative post-order with an explicit stack so deep documents cannot hit the recursion limit
        stack = [(ident, False)]
        while stack:
            current, done = stack.pop()
            if current in memo and not done:
                continue
            node = model.nodes[current]
            if not done:
                if current in visiting:
                    memo[current] = None
                    continue
                visiting.add(current)
                stack.append((current, True))
                for child in node.children:
                    stack.append((child, False))
                if current in targets:
                    stack.append((targets[current], False))
                continue
            visiting.discard(current)
            if current in memo and memo[current] is None:
                continue
            total: int | None = 1
            parts = list(node.children) + ([targets[current]] if current in targets else [])
            for part in parts:
                s = memo.get(part)
                if s is None:
                    total = None
                    break
                total += s                                                       # type: ignore[operator]
                if total > limits.max_alias_expansion * 4:
                    total = limits.max_alias_expansion * 4
            memo[current] = total
        return memo.get(ident)

    expanded = size(model.root)
    recursive = [e for e in model.edges if memo.get(e.target, 0) is None]
    for edge in recursive[:3]:
        a = model.nodes[edge.source]
        model.diagnose("info", "yaml.recursive_alias", f"*{edge.label} refers to a structure that contains it. This is legal YAML; Writer draws it as a "
                       "reference and never expands it.", a.start, a.end, kind="structure", node=a.id, limit=limits.max_diagnostics)
    if expanded is not None and expanded > limits.max_alias_expansion:
        root = model.nodes[model.root]
        model.diagnose("warning", "yaml.alias_expansion", f"Expanding every alias would produce more than {limits.max_alias_expansion:,} elements "
                       "(an 'alias bomb'). Writer shows the references and does not expand them; do not load this file elsewhere.",
                       root.start, min(root.end, root.start + 1), kind="structure", node=root.id, limit=limits.max_diagnostics)
