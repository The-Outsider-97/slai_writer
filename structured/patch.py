"""Text patches and stable node identity: what makes an edit *source-preserving*.

Every structural edit is expressed as a list of :class:`Patch` (replace ``source[start:end]`` with ``text``). Nothing outside a patch is touched,
so comments, whitespace, quoting, ordering and every formatting choice the author made survive an unrelated edit byte for byte. The edited
source is then parsed again; an edit whose result does not parse is refused and the document is left exactly as it was.

Identity: a node keeps its id across edits when the new tree can be aligned with the old one. :func:`carry_identities` does that alignment
for edits made through the structure *and* for free-form edits made in the source editor, with one mechanism.
"""
from __future__ import annotations

import difflib
import hashlib
from dataclasses import dataclass
from typing import Any

from .model import Model, Node, Segment


@dataclass(frozen=True, slots=True)
class Patch:
    start: int
    end: int
    text: str


class EditError(Exception):
    """An edit that cannot be made, with a stable code the interface can act on. The document is never changed when this is raised."""

    def __init__(self, code: str, message: str, *, node: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.node = node

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, **({"node": self.node} if self.node is not None else {})}


@dataclass(slots=True)
class EditResult:
    source: str
    patches: list[Patch]
    model: Model                          # the new model, identities carried over from the old one
    select: int | None                    # id of the node the interface should select afterwards
    label: str                            # the undo-step name
    changed: tuple[int, int]              # the span of the new source that differs (start, end): what the editor should flash / scroll to


def apply_patches(source: str, patches: list[Patch]) -> str:
    ordered = sorted(patches, key=lambda p: (p.start, p.end))
    out: list[str] = []
    cursor = 0
    for p in ordered:
        if p.start < cursor or p.end < p.start or p.end > len(source):
            raise EditError("overlap", "The edit would change overlapping parts of the source.")
        out.append(source[cursor:p.start])
        out.append(p.text)
        cursor = p.end
    out.append(source[cursor:])
    return "".join(out)


def changed_span(patches: list[Patch], old_len: int) -> tuple[int, int]:
    """Where the changed text sits in the *new* source."""
    ordered = sorted(patches, key=lambda p: p.start)
    delta = 0
    first = last = None
    for p in ordered:
        start = p.start + delta
        end = start + len(p.text)
        first = start if first is None else first
        last = end
        delta += len(p.text) - (p.end - p.start)
    return (first or 0, last or 0)


# -- identity ---------------------------------------------------------------------------------------------------------------------
def _signature(model: Model, node: Node) -> str:
    """What makes two siblings 'the same one' across an edit. Keyed members: their key (so a changed value keeps its identity)."""
    if node.key is not None:
        return "k:" + node.key
    if node.kind in ("scalar", "string", "number", "boolean", "null", "alias", "link_definition", "table_cell", "code", "html", "thematic_break"):
        text = model.text(node)
        return f"{node.kind}:{text if len(text) < 80 else hashlib.sha1(text.encode()).hexdigest()}"
    meta = node.meta or {}
    if node.kind == "heading":
        return f"heading:{meta.get('level')}:{meta.get('text', '')}"
    head = ",".join((model.nodes[c].key or model.nodes[c].kind) for c in node.children[:6])
    return f"{node.kind}:{head}"


def align(old: Model, new: Model, pairs: list[tuple[int, int]]) -> dict[int, int]:
    """Top-down alignment of two trees starting from ``pairs`` of (new id, old id) that are known to correspond.

    Each pair of matched parents has its children aligned with a sequence matcher over their signatures; equally long replaced runs are
    matched position by position, so an element whose value or key changed keeps its identity. Returns ``new id -> old id``.
    """
    mapping: dict[int, int] = {}
    seen: set[int] = set()
    taken: set[int] = set()                                # old ids already given to a new node
    pairs = list(pairs)
    while pairs:
        n_id, o_id = pairs.pop()
        if n_id in seen or o_id in taken:
            continue
        seen.add(n_id)
        taken.add(o_id)
        mapping[n_id] = o_id
        n_node, o_node = new.nodes[n_id], old.nodes[o_id]
        a = [_signature(old, old.nodes[c]) for c in o_node.children]
        b = [_signature(new, new.nodes[c]) for c in n_node.children]
        if len(a) * len(b) > 4_000_000:                   # huge sibling lists: align by signature only, in order
            used: dict[str, list[int]] = {}
            for c, sig in zip(o_node.children, a):
                used.setdefault(sig, []).append(c)
            for c, sig in zip(n_node.children, b):
                if used.get(sig):
                    pairs.append((c, used[sig].pop(0)))
            continue
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
            if tag == "equal" or (tag == "replace" and i2 - i1 == j2 - j1):
                for k in range(i2 - i1):
                    pairs.append((n_node.children[j1 + k], o_node.children[i1 + k]))
    # key nodes (YAML anchored / complex keys) hang off a mapping without being children: match them through their value's `key_node` link
    for n_id, o_id in list(mapping.items()):
        nk, ok = (new.nodes[n_id].meta or {}).get("key_node"), (old.nodes[o_id].meta or {}).get("key_node")
        if nk is not None and ok is not None and nk in new.nodes and ok in old.nodes and nk not in mapping and ok not in taken:
            mapping[nk] = ok
            taken.add(ok)
    return mapping


def carry_identities(old: Model, new: Model, *, forced: dict[int, int] | None = None) -> Model:
    """Give ``new`` the ids of the nodes in ``old`` that are the same elements, so selection, manual positions and collapsed state survive.
    ``forced`` pins ``new_id -> old_id`` pairs the caller knows. Unmatched nodes keep fresh ids (``new`` was parsed from ``old.next_id``)."""
    pairs = [(new.root, old.root)] + list((forced or {}).items())
    mapping = align(old, new, pairs)
    if not mapping:
        return new
    out = relabel(new, mapping)
    out.next_id = max(out.next_id, old.next_id)
    return out


def relabel(model: Model, mapping: dict[int, int]) -> Model:
    def f(i: int) -> int:
        return mapping.get(i, i)

    nodes: dict[int, Node] = {}
    for node in model.nodes.values():
        node.id = f(node.id)
        if node.parent is not None:
            node.parent = f(node.parent)
        node.children = [f(c) for c in node.children]
        if node.meta:
            for key in ("key_node", "target", "embedded_root"):
                if key in node.meta:
                    node.meta[key] = f(node.meta[key])
        nodes[node.id] = node
    for edge in model.edges:
        edge.source, edge.target = f(edge.source), f(edge.target)
    for d in model.diagnostics:
        if d.node is not None:
            d.node = f(d.node)
    model.nodes = nodes
    model.root = f(model.root)
    return model


def reassign(model: Model, mapping: dict[int, int], next_id: int) -> Model:
    """Give every node an id: matched nodes the id they had, all others a fresh one from ``next_id`` (so no two nodes can share an id)."""
    full = dict(mapping)
    fresh = next_id
    for ident in model.nodes:
        if ident not in full:
            full[ident] = fresh
            fresh += 1
    relabel(model, full)
    model.next_id = fresh
    return model


def path_of_segments(model: Model, ident: int) -> list[Segment]:
    return model.path_of(ident)
