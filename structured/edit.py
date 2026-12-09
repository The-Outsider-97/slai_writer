"""The editing service: one transactional entry point for every structural change, in every format.

``apply_edit(model, op)`` plans text patches (format-specific, in ``edit_json`` / ``edit_yaml`` / ``edit_md``), applies them to the source, parses the
result again and carries node identities over. It either returns the complete new state or raises :class:`EditError`; it never returns a
half-applied or unparseable document. The same function serves the node diagram, the tree, the schema view and programmatic callers, so
all of them edit identically and undo identically (Writer stores the source in the document element, so its ordinary undo restores it).

Operations (``op`` key)::

    replace      node|path, value            replace a value (value: {"type": …, "value": …} | {"raw": …} | {"json": …})
    rename       node|path, key              rename an object member / mapping key
    insert       parent, index, [key], value add a member or item (index -1 appends)
    remove       node|path                   remove a member or item
    duplicate    node|path                   copy it right after itself (a duplicated member gets an unused name)
    move         node|path, parent, index, [key]   move within or between containers; the node keeps its identity
    change_type  node|path, type, [value]    convert a value to another type
    set_text     node|path, text             replace the source text of a Markdown block (or any node) exactly as given
    batch        ops                         several operations, atomically; one undo step
    (YAML) retarget_alias, rename_anchor · (Markdown) toggle_task, shift_heading, move_section, set_cell
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .model import DEFAULT_LIMITS, Limits, Model, Node
from .patch import EditError, EditResult, Patch, apply_patches, carry_identities, changed_span


@dataclass(slots=True)
class Plan:
    patches: list[Patch]
    select: tuple[str, int, int] | None = None      # ("node", id, 0) | ("child", parent id, index): resolved against the new model
    label: str = "Edit structured data"
    forced: dict[int, int] | None = None
    moved: list[tuple[int, int]] | None = None      # (old node id, offset in the NEW source where that element now starts)


def resolve(model: Model, op: dict[str, Any], key: str = "node", path_key: str = "path") -> Node:
    ident = op.get(key)
    if ident is not None:
        node = model.nodes.get(ident) if isinstance(ident, int) else None
        if node is None:
            raise EditError("no_such_node", f"There is no element {ident!r} in this document.")
        return node
    if path_key in op:
        try:
            found = model.resolve(op[path_key])
        except ValueError as exc:
            raise EditError("bad_path", str(exc))
        if found is None:
            raise EditError("no_such_path", f"Nothing at {op[path_key]!r}.")
        return found
    raise EditError("no_target", f"The operation needs '{key}' (an element id) or '{path_key}' (a JSON Pointer).")


def _module(fmt: str):
    if fmt == "json":
        from . import edit_json as m
    elif fmt == "yaml":
        from . import edit_yaml as m                       # type: ignore[no-redef]
    elif fmt == "markdown":
        from . import edit_md as m                         # type: ignore[no-redef]
    else:
        raise EditError("bad_format", f"Unsupported format {fmt!r}.")
    return m


def apply_edit(model: Model, op: dict[str, Any], limits: Limits = DEFAULT_LIMITS) -> EditResult:
    from . import parse
    kind = op.get("op")
    if kind == "batch":
        ops = op.get("ops")
        if not isinstance(ops, list) or not ops or len(ops) > 500:
            raise EditError("bad_batch", "A batch needs between 1 and 500 operations.")
        current, source0, last = model, model.source, None
        for sub in ops:
            last = apply_edit(current, sub, limits)
            current = last.model
        assert last is not None
        return EditResult(current.source, [Patch(0, len(source0), current.source)], current, last.select, op.get("label") or last.label,
                          (0, len(current.source)))
    plan_fn: Callable[[Model, dict[str, Any]], Plan]
    mod = _module(model.format)
    if kind == "move":
        return _move(model, op, mod, limits)
    plan_fn = getattr(mod, "plan", None)  # type: ignore[assignment]
    if plan_fn is None:
        raise EditError("unsupported", f"{model.format} has no structural edits.")
    plan = plan_fn(model, op)
    return _commit(model, plan, limits)


def _match_newlines(source: str, patches: list[Patch]) -> list[Patch]:
    """Text a planner writes uses ``\\n``; a document whose line breaks are all CRLF keeps them that way."""
    n = source.count("\n")
    if not n or source.count("\r\n") != n:
        return patches
    return [Patch(p.start, p.end, p.text.replace("\r\n", "\n").replace("\n", "\r\n")) if "\n" in p.text else p for p in patches]


def _commit(model: Model, plan: Plan, limits: Limits) -> EditResult:
    from . import parse
    patches = _match_newlines(model.source, plan.patches)
    plan.patches = patches
    new_source = apply_patches(model.source, patches) if patches else model.source
    if len(new_source) > limits.max_source_chars:
        raise EditError("too_large", f"The result would exceed the limit of {limits.max_source_chars:,} characters.")
    result = parse(new_source, model.format, limits, first_id=model.next_id)
    if result.model is None:
        d = result.diagnostics[0]
        raise EditError("invalid_result", f"The change would make the source invalid ({d.message}) at line {d.line}, column {d.column}. Nothing was changed.")
    forced = dict(plan.forced or {})
    if plan.moved:
        by_start: dict[tuple[int, str], int] = {}
        for n in result.model.nodes.values():
            by_start.setdefault((n.start, n.kind), n.id)
        for old_id, offset in plan.moved:
            hit = by_start.get((offset, model.nodes[old_id].kind))
            if hit is not None:
                forced[hit] = old_id
    new = carry_identities(model, result.model, forced=forced)
    select: int | None = None
    if plan.select is not None:
        what, a, b = plan.select
        if what == "node":
            select = a if a in new.nodes else None
        elif what == "child" and a in new.nodes:
            kids = new.nodes[a].children
            select = kids[b] if 0 <= b < len(kids) else a
        elif what == "path" and a in new.nodes:                      # b is a list of path segments below node ``a``
            select = _walk(new, a, b)
    return EditResult(new_source, plan.patches, new, select, plan.label, changed_span(plan.patches, len(model.source)))


def _walk(model: Model, start: int, segments: Any) -> int | None:
    node = model.nodes[start]
    for seg in segments:
        found = None
        if isinstance(seg, int):
            if 0 <= seg < len(node.children):
                found = model.nodes[node.children[seg]]
        else:
            found = next((model.nodes[c] for c in node.children if model.nodes[c].key == seg), None)
        if found is None:
            return node.id
        node = found
    return node.id


def _move(model: Model, op: dict[str, Any], mod: Any, limits: Limits) -> EditResult:
    from .patch import align, reassign
    node = resolve(model, op)
    if "parent" in op or "parent_path" in op:
        target = resolve(model, op, "parent", "parent_path")
    else:
        raise EditError("no_such_node", "The move needs a destination ('parent' id or 'parent_path').")
    walk = target
    while True:                                   # a node cannot move into itself
        if walk.id == node.id:
            raise EditError("cycle", "An element cannot be moved into itself.", node=node.id)
        if walk.parent is None:
            break
        walk = model.nodes[walk.parent]
    raw, cut_patches, key = mod.plan_cut(model, node, op)
    index = op.get("index", -1)
    if node.parent == target.id and isinstance(index, int) and index > node.index:
        index -= 1                                # removing the node first shifts the later siblings down
    # The destination is found again by its path (corrected for the sibling the cut removed), because ids are only a best effort across the cut.
    dest_path = list(model.path_of(target.id))
    cut_path = model.path_of(node.id)
    d = len(cut_path) - 1
    if d < len(dest_path) and dest_path[:d] == cut_path[:d] and isinstance(cut_path[d], int) and isinstance(dest_path[d], int) \
            and dest_path[d] > cut_path[d]:
        dest_path[d] -= 1
    first = _commit(model, Plan(cut_patches, None, "Move"), limits)
    mid = first.model
    dest = mid.resolve(dest_path)
    if dest is None:
        raise EditError("no_such_node", "The destination disappeared while moving.", node=target.id)
    n_before = len(dest.children)
    at = n_before if not isinstance(index, int) or index < 0 or index > n_before else index
    if dest.kind not in ("object", "mapping"):
        key = None
    else:
        key = op.get("key", key)
        if key is None:
            raise EditError("key_required", "Moving into an object needs a member name ('key').", node=target.id)
    paste = mod.plan_paste(mid, dest, at, key, raw, model, node)
    second = _commit(mid, Plan(paste, ("child", dest.id, at), op.get("label") or "Move"), limits)
    # The moved element keeps its identity (and so does everything else): align the original tree directly with the final one.
    new, pasted = second.model, second.select
    if pasted is None:
        raise EditError("no_such_node", "The moved element could not be located afterwards.", node=node.id)
    reassign(new, align(model, new, [(new.root, model.root), (pasted, node.id)]), max(model.next_id, new.next_id))
    second.select = node.id
    second.patches = cut_patches + second.patches
    second.changed = (0, len(new.source))
    return second


def _within(model: Model, root: int, ident: int) -> bool:
    """Is ``ident`` the node ``root`` or one of its descendants?"""
    while True:
        if ident == root:
            return True
        parent = model.nodes[ident].parent
        if parent is None:
            return False
        ident = parent
