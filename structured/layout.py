"""Deterministic graph layout: a tidy-tree layout for trees and a layered (Sugiyama) layout for directed graphs.

Both are pure functions of their input. They use no randomness, no hash-order iteration and no floating-point accumulation that depends on
the platform, so the same document, collapse state and options give the same coordinates every time (``layout_hash`` makes that checkable).

**Tidy tree** — Reingold & Tilford (1981) with the linear-time refinement of Walker (1990) and Buchheim, Jünger & Leipert (2002), here with
nodes of different sizes. Its aesthetic rules hold by construction and are tested: nodes of a level never overlap, a parent is centred over
its children, isomorphic subtrees are drawn identically, and mirroring the tree mirrors the drawing.

**Layered graph** — Sugiyama, Tagawa & Toda (1981): cycle removal, layer assignment, virtual nodes for long edges, crossing reduction
(barycentre sweeps with adjacent transposition), and coordinate assignment (a priority method that keeps chains of virtual nodes straight).
The steps are heuristics for NP-hard problems; the output is valid and reproducible, not optimal, and its crossing count is reported.

Orientation ``TB`` (top to bottom, the default for layered graphs), ``LR`` (the default for trees), ``BT`` and ``RL``.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Iterable, Mapping, Sequence

ORIENTATIONS = ("LR", "TB", "RL", "BT")


@dataclass(slots=True)
class Placed:
    """Top-left corner and size of a placed node."""

    x: float
    y: float
    w: float
    h: float


@dataclass(slots=True)
class Layout:
    nodes: dict[int, Placed]
    edges: dict[tuple[int, int], list[tuple[float, float]]] = field(default_factory=dict)       # polyline through the edge's virtual nodes
    reversed_edges: set[tuple[int, int]] = field(default_factory=set)
    metrics: dict[str, float] = field(default_factory=dict)

    def bounds(self) -> tuple[float, float, float, float]:
        if not self.nodes:
            return (0.0, 0.0, 0.0, 0.0)
        xs = [p.x for p in self.nodes.values()]
        ys = [p.y for p in self.nodes.values()]
        xe = [p.x + p.w for p in self.nodes.values()]
        ye = [p.y + p.h for p in self.nodes.values()]
        return (min(xs), min(ys), max(xe), max(ye))


def _r(v: float) -> float:
    return round(v, 2) + 0.0                              # +0.0 turns -0.0 into 0.0


# -- orientation ---------------------------------------------------------------------------------------------------------------------
def _axes(orientation: str) -> tuple[bool, bool]:
    """(horizontal main axis, reversed). In TB the depth axis is y and the breadth axis x; LR swaps them."""
    if orientation not in ORIENTATIONS:
        raise ValueError(f"orientation must be one of {ORIENTATIONS}")
    return orientation in ("LR", "RL"), orientation in ("RL", "BT")


def _to_screen(orientation: str, depth_pos: float, breadth_pos: float, w: float, h: float, total_depth: float) -> tuple[float, float]:
    """Map (depth start, breadth start) of a box with screen size (w, h) to its top-left corner."""
    horizontal, rev = _axes(orientation)
    size_along_depth = w if horizontal else h
    d = total_depth - depth_pos - size_along_depth if rev else depth_pos
    return (d, breadth_pos) if horizontal else (breadth_pos, d)


# -- tidy tree --------------------------------------------------------------------------------------------------------------------------
def tidy_tree(root: int, children: Mapping[int, Sequence[int]], size: Mapping[int, tuple[float, float]], *, orientation: str = "LR",
              gap: float = 14.0, level_gap: float = 56.0) -> Layout:
    """Lay out the tree below ``root``. ``size[v]`` is the (width, height) of the node's box on screen; ``children`` gives the left-to-right order."""
    horizontal, _ = _axes(orientation)

    def breadth(v: int) -> float:
        return size[v][1] if horizontal else size[v][0]

    def depth_size(v: int) -> float:
        return size[v][0] if horizontal else size[v][1]

    kids: dict[int, Sequence[int]] = {}
    parent: dict[int, int | None] = {root: None}
    number: dict[int, int] = {root: 0}
    level: dict[int, int] = {root: 0}
    order = [root]
    for v in order:                                        # breadth-first; ``order`` grows while we iterate it
        cs = children.get(v, ())
        kids[v] = cs
        for i, c in enumerate(cs):
            parent[c], number[c], level[c] = v, i, level[v] + 1
            order.append(c)

    prelim = dict.fromkeys(order, 0.0)
    mod = dict.fromkeys(order, 0.0)
    shift = dict.fromkeys(order, 0.0)
    change = dict.fromkeys(order, 0.0)
    thread: dict[int, int | None] = dict.fromkeys(order)
    ancestor = {v: v for v in order}

    def sep(a: int, b: int) -> float:
        return (breadth(a) + breadth(b)) / 2.0 + gap

    def left_sibling(v: int) -> int | None:
        p = parent[v]
        return None if p is None or number[v] == 0 else kids[p][number[v] - 1]

    def next_left(v: int) -> int | None:
        cs = kids[v]
        return cs[0] if cs else thread[v]

    def next_right(v: int) -> int | None:
        cs = kids[v]
        return cs[-1] if cs else thread[v]

    def move_subtree(wm: int, wp: int, amount: float) -> None:
        subtrees = number[wp] - number[wm]
        change[wp] -= amount / subtrees
        shift[wp] += amount
        change[wm] += amount / subtrees
        prelim[wp] += amount
        mod[wp] += amount

    def apportion(v: int, default_ancestor: int) -> int:
        w = left_sibling(v)
        if w is None:
            return default_ancestor
        vir = vor = v
        vil = w
        vol = kids[parent[v]][0]                           # type: ignore[index]
        sir, sor, sil, sol = mod[vir], mod[vor], mod[vil], mod[vol]
        while next_right(vil) is not None and next_left(vir) is not None:
            vil = next_right(vil)                          # type: ignore[assignment]
            vir = next_left(vir)                           # type: ignore[assignment]
            vol = next_left(vol)                           # type: ignore[assignment]
            vor = next_right(vor)                          # type: ignore[assignment]
            ancestor[vor] = v
            amount = (prelim[vil] + sil) - (prelim[vir] + sir) + sep(vil, vir)
            if amount > 0:
                a = ancestor[vil] if parent[ancestor[vil]] == parent[v] else default_ancestor
                move_subtree(a, v, amount)
                sir += amount
                sor += amount
            sil += mod[vil]
            sir += mod[vir]
            sol += mod[vol]
            sor += mod[vor]
        if next_right(vil) is not None and next_right(vor) is None:
            thread[vor] = next_right(vil)
            mod[vor] += sil - sor
        if next_left(vir) is not None and next_left(vol) is None:
            thread[vol] = next_left(vir)
            mod[vol] += sir - sol
            default_ancestor = v
        return default_ancestor

    # first walk: post-order with an explicit stack (frame = [node, next child index, default ancestor, waiting for a child])
    stack: list[list] = [[root, 0, kids[root][0] if kids[root] else root, False]]
    while stack:
        fr = stack[-1]
        v, cs = fr[0], kids[fr[0]]
        if fr[3]:                                          # the child at index fr[1] has just been finished
            fr[2] = apportion(cs[fr[1]], fr[2])
            fr[1] += 1
            fr[3] = False
        if fr[1] < len(cs):
            fr[3] = True
            c = cs[fr[1]]
            stack.append([c, 0, kids[c][0] if kids[c] else c, False])
            continue
        stack.pop()
        if not cs:
            ls = left_sibling(v)
            prelim[v] = prelim[ls] + sep(ls, v) if ls is not None else 0.0
            continue
        s = c_ = 0.0                                       # execute shifts
        for w in reversed(cs):
            prelim[w] += s
            mod[w] += s
            c_ += change[w]
            s += shift[w] + c_
        mid = (prelim[cs[0]] + prelim[cs[-1]]) / 2.0
        ls = left_sibling(v)
        if ls is not None:
            prelim[v] = prelim[ls] + sep(ls, v)
            mod[v] = prelim[v] - mid
        else:
            prelim[v] = mid

    # second walk: absolute breadth positions (centres)
    centre: dict[int, float] = {}
    todo = [(root, 0.0)]
    while todo:
        v, m = todo.pop()
        centre[v] = prelim[v] + m
        for c in kids[v]:
            todo.append((c, m + mod[v]))

    # depth positions: every level starts after the deepest box of the level before it
    levels = max(level.values()) + 1
    extent = [0.0] * levels
    for v in order:
        extent[level[v]] = max(extent[level[v]], depth_size(v))
    start = [0.0] * levels
    for i in range(1, levels):
        start[i] = start[i - 1] + extent[i - 1] + level_gap
    total_depth = start[-1] + extent[-1]
    left = min(centre[v] - breadth(v) / 2.0 for v in order)
    nodes: dict[int, Placed] = {}
    for v in order:
        w, h = size[v]
        x, y = _to_screen(orientation, start[level[v]], centre[v] - breadth(v) / 2.0 - left, w, h, total_depth)
        nodes[v] = Placed(_r(x), _r(y), _r(w), _r(h))
    edges = {(parent[v], v): _straight(nodes[parent[v]], nodes[v], orientation) for v in order if parent[v] is not None}   # type: ignore[index]
    lay = Layout(nodes, edges)
    lay.metrics = measure(lay)
    return lay


def _straight(a: Placed, b: Placed, orientation: str) -> list[tuple[float, float]]:
    """Connection points of a tree edge: from the side of ``a`` facing the drawing direction to the opposite side of ``b``."""
    horizontal, rev = _axes(orientation)
    if horizontal:
        x0 = a.x if rev else a.x + a.w
        x1 = b.x + b.w if rev else b.x
        return [(_r(x0), _r(a.y + a.h / 2)), (_r(x1), _r(b.y + b.h / 2))]
    y0 = a.y if rev else a.y + a.h
    y1 = b.y + b.h if rev else b.y
    return [(_r(a.x + a.w / 2), _r(y0)), (_r(b.x + b.w / 2), _r(y1))]


# -- layered graph ----------------------------------------------------------------------------------------------------------------------
TRANSPOSE_WORK = 2_500_000     # pair comparisons allowed for the transposition heuristic in one layered layout


def layered(nodes: Sequence[int], edges: Iterable[tuple[int, int]], size: Mapping[int, tuple[float, float]], *, orientation: str = "TB",
            gap: float = 24.0, level_gap: float = 64.0, sweeps: int = 24) -> Layout:
    """Layered layout of a directed graph (cycles allowed). Node order in ``nodes`` and edge order in ``edges`` are the tie-breakers."""
    horizontal, _ = _axes(orientation)

    def breadth(v: int) -> float:
        return size[v][1] if horizontal else size[v][0]

    def depth_size(v: int) -> float:
        return size[v][0] if horizontal else size[v][1]

    index = {v: i for i, v in enumerate(nodes)}
    seen: set[tuple[int, int]] = set()
    edge_list: list[tuple[int, int]] = []
    for a, b in edges:
        if a in index and b in index and a != b and (a, b) not in seen:
            seen.add((a, b))
            edge_list.append((a, b))

    # 1. cycle removal: depth-first from the nodes in order; an edge into a node still on the stack is reversed
    out: dict[int, list[int]] = {v: [] for v in nodes}
    for a, b in edge_list:
        out[a].append(b)
    state: dict[int, int] = {}
    back: set[tuple[int, int]] = set()
    for root in nodes:
        if root in state:
            continue
        state[root] = 1
        stack = [(root, iter(out[root]))]
        while stack:
            v, it = stack[-1]
            for w in it:
                if state.get(w) == 1:
                    back.add((v, w))
                elif w not in state:
                    state[w] = 1
                    stack.append((w, iter(out[w])))
                    break
            else:
                state[v] = 2
                stack.pop()
    dag = [(b, a) if (a, b) in back else (a, b) for a, b in edge_list]
    dag = list(dict.fromkeys(dag))                                    # a reversed edge may duplicate an existing one

    # 2. layers: longest path from the sources, then sources are pulled down next to their targets (shorter edges)
    succ: dict[int, list[int]] = {v: [] for v in nodes}
    pred: dict[int, list[int]] = {v: [] for v in nodes}
    for a, b in dag:
        succ[a].append(b)
        pred[b].append(a)
    indeg = {v: len(pred[v]) for v in nodes}
    layer = {v: 0 for v in nodes}
    queue = [v for v in nodes if indeg[v] == 0]
    topo: list[int] = []
    for v in queue:
        topo.append(v)
        for w in succ[v]:
            layer[w] = max(layer[w], layer[v] + 1)
            indeg[w] -= 1
            if indeg[w] == 0:
                queue.append(w)
    for v in reversed(topo):
        if not pred[v] and succ[v]:
            layer[v] = min(layer[w] for w in succ[v]) - 1
    base = min(layer.values()) if layer else 0
    for v in layer:
        layer[v] -= base

    # 3. virtual nodes on edges that span several layers
    virtual = -1
    lay_nodes: dict[int, list[int]] = {}
    for v in nodes:
        lay_nodes.setdefault(layer[v], []).append(v)
    chains: dict[tuple[int, int], list[int]] = {}
    up: dict[int, list[int]] = {}                                      # neighbours in the layer above / below, including virtual nodes
    down: dict[int, list[int]] = {}
    vsize: dict[int, tuple[float, float]] = dict(size)
    for a, b in dag:
        path = [a]
        for lv in range(layer[a] + 1, layer[b]):
            vn = virtual
            virtual -= 1
            vsize[vn] = (1.0, 1.0)
            lay_nodes.setdefault(lv, []).append(vn)
            path.append(vn)
        path.append(b)
        chains[(a, b)] = path
        for p, q in zip(path, path[1:]):
            down.setdefault(p, []).append(q)
            up.setdefault(q, []).append(p)
    depth_count = (max(lay_nodes) + 1) if lay_nodes else 0
    rows = [list(lay_nodes.get(i, [])) for i in range(depth_count)]

    def vbreadth(v: int) -> float:
        return (vsize[v][1] if horizontal else vsize[v][0]) if v >= 0 else 1.0

    # 4. crossing reduction: barycentre sweeps with transposition, keeping the best order seen
    def _count(pairs: list[tuple[int, int]], m: int) -> int:
        """Crossings of a bipartite drawing from its edges sorted by (upper position, lower position)."""
        tree = [0] * (m + 1)
        total = 0
        placed = 0
        for _, j in pairs:
            k = j + 1
            s = 0
            while k > 0:
                s += tree[k]
                k -= k & -k
            total += placed - s                                        # earlier edges whose lower end is to the right of this one's
            k = j + 1
            while k <= m:
                tree[k] += 1
                k += k & -k
            placed += 1
        return total

    def total_crossings(rs: list[list[int]]) -> int:
        total = 0
        for r in range(len(rs) - 1):
            pos = {v: j for j, v in enumerate(rs[r + 1])}
            total += _count(sorted((i, pos[w]) for i, v in enumerate(rs[r]) for w in down.get(v, ())), len(rs[r + 1]))
        return total

    def barycentre_sweep(rs: list[list[int]], downward: bool) -> None:
        rng = range(1, len(rs)) if downward else range(len(rs) - 2, -1, -1)
        for r in rng:
            ref = rs[r - 1] if downward else rs[r + 1]
            pos = {v: i for i, v in enumerate(ref)}
            nb = up if downward else down
            keyed = []
            for i, v in enumerate(rs[r]):
                ps = [pos[w] for w in nb.get(v, ()) if w in pos]
                keyed.append(((sum(ps) / len(ps)) if ps else float(i), i, v))
            # nodes without neighbours keep their place relative to the others
            keyed.sort(key=lambda t: (t[0], t[1]))
            rs[r] = [v for _, _, v in keyed]

    work_left = [TRANSPOSE_WORK]                                          # a fixed budget keeps the time bounded on very wide layers; it never depends on the clock

    def transpose(rs: list[list[int]]) -> None:
        improved = True
        rounds = 0
        while improved and rounds < 4 and work_left[0] > 0:
            improved = False
            rounds += 1
            for r in range(len(rs)):
                row = rs[r]
                # the neighbouring rows do not move while this row is being transposed, so their positions are computed once per row
                refs = []
                if r > 0:
                    refs.append(({v: i for i, v in enumerate(rs[r - 1])}, up))
                if r + 1 < len(rs):
                    refs.append(({v: i for i, v in enumerate(rs[r + 1])}, down))
                memo: dict[int, list[list[int]]] = {}

                def ends(v: int) -> list[list[int]]:
                    got = memo.get(v)
                    if got is None:
                        got = memo[v] = [[pos[w] for w in nb.get(v, ()) if w in pos] for pos, nb in refs]
                    return got

                for i in range(len(row) - 1):
                    a, b = row[i], row[i + 1]
                    ea, eb = ends(a), ends(b)
                    before = after = 0
                    for la, lb in zip(ea, eb):
                        if la and lb:
                            work_left[0] -= len(la) * len(lb) + 1
                            before += sum(1 for x in la for y in lb if x > y)   # a placed first
                            after += sum(1 for x in lb for y in la if x > y)    # b placed first
                    if work_left[0] <= 0:
                        return
                    if after < before:
                        row[i], row[i + 1] = b, a
                        improved = True

    best = [list(r) for r in rows]
    best_c = total_crossings(best)
    work = [list(r) for r in rows]
    stale = 0
    for i in range(sweeps):
        if best_c == 0:
            break
        barycentre_sweep(work, downward=(i % 2 == 0))
        transpose(work)
        c = total_crossings(work)
        if c < best_c:
            best, best_c, stale = [list(r) for r in work], c, 0
        else:
            stale += 1
            if stale >= 4:
                break
    rows = best

    # 5. coordinates: pack each layer, then pull nodes towards their neighbours' mean, in priority order, keeping the separation
    pos_x: dict[int, float] = {}
    for row in rows:
        cursor = 0.0
        for v in row:
            b = vbreadth(v)
            pos_x[v] = cursor + b / 2.0
            cursor += b + gap
    widest = max((max(pos_x[v] + vbreadth(v) / 2 for v in row) for row in rows if row), default=0.0)
    for row in rows:                                                      # centre each layer on the widest one
        if row:
            extent = pos_x[row[-1]] + vbreadth(row[-1]) / 2
            for v in row:
                pos_x[v] += (widest - extent) / 2.0

    def priority(v: int) -> int:
        if v < 0:
            return 10_000                                                 # virtual nodes first: long edges stay straight
        return len(up.get(v, ())) + len(down.get(v, ()))

    def place_row(row: list[int], refs: dict[int, list[int]]) -> None:
        wanted: dict[int, float] = {}
        for v in row:
            ns = [pos_x[w] for w in refs.get(v, ())]
            if ns:
                ns.sort()
                m = len(ns) // 2
                wanted[v] = ns[m] if len(ns) % 2 else (ns[m - 1] + ns[m]) / 2.0
        index = {u: j for j, u in enumerate(row)}                          # the order within the row does not change here, only the coordinates
        for v in sorted(wanted, key=lambda u: (-priority(u), index[u])):
            i = index[v]
            lo = float("-inf")
            hi = float("inf")
            if i > 0:                                                     # stay right of the left neighbour, left of the right one
                p = row[i - 1]
                lo = pos_x[p] + vbreadth(p) / 2 + gap + vbreadth(v) / 2
            if i + 1 < len(row):
                q = row[i + 1]
                hi = pos_x[q] - vbreadth(q) / 2 - gap - vbreadth(v) / 2
            target = wanted[v]
            pos_x[v] = min(max(target, lo), hi) if lo <= hi else pos_x[v]

    for _ in range(4):
        for r in range(1, len(rows)):
            place_row(rows[r], up)
        for r in range(len(rows) - 2, -1, -1):
            place_row(rows[r], down)

    shift_x = min((pos_x[v] - vbreadth(v) / 2 for row in rows for v in row), default=0.0)
    extent_d = [max((depth_size(v) if v >= 0 else 0.0 for v in row), default=0.0) for row in rows]
    start_d = [0.0] * depth_count
    for i in range(1, depth_count):
        start_d[i] = start_d[i - 1] + extent_d[i - 1] + level_gap
    total_depth = (start_d[-1] + extent_d[-1]) if depth_count else 0.0
    placed: dict[int, Placed] = {}
    centre_d: dict[int, tuple[float, float]] = {}                         # (depth centre, breadth centre) of every node, real and virtual
    for r, row in enumerate(rows):
        for v in row:
            bc = pos_x[v] - shift_x
            if v >= 0:
                w, h = size[v]
                dpos = start_d[r] + (extent_d[r] - depth_size(v)) / 2.0
                x, y = _to_screen(orientation, dpos, bc - breadth(v) / 2.0, w, h, total_depth)
                placed[v] = Placed(_r(x), _r(y), _r(w), _r(h))
                centre_d[v] = (dpos + depth_size(v) / 2.0, bc)
            else:
                centre_d[v] = (start_d[r] + extent_d[r] / 2.0, bc)
    horizontal_axis, rev = _axes(orientation)

    layer_of_virtual = {v: r for r, row in enumerate(rows) for v in row if v < 0}

    def screen(depth: float, breadth_c: float) -> tuple[float, float]:
        d = total_depth - depth if rev else depth
        return (_r(d), _r(breadth_c)) if horizontal_axis else (_r(breadth_c), _r(d))

    def points(v: int, side: str) -> list[tuple[float, float]]:
        dc, bc = centre_d[v]
        if v >= 0:
            half = depth_size(v) / 2.0
            return [screen(dc + half if side == "out" else dc - half, bc)]
        r = layer_of_virtual[v]                                           # a virtual node: straight through its whole layer
        return [screen(start_d[r], bc), screen(start_d[r] + extent_d[r], bc)]

    poly: dict[tuple[int, int], list[tuple[float, float]]] = {}
    for (a, b), path in chains.items():
        pts = points(a, "out")
        for v in path[1:]:
            pts += points(v, "in")
        if (a, b) in seen and (a, b) not in back:
            poly[(a, b)] = pts
        if (b, a) in back:                                                # an edge drawn against its direction: report it under the author's
            poly[(b, a)] = list(reversed(pts))
    layout = Layout(placed, poly, {e for e in back})
    layout.metrics = measure(layout)
    layout.metrics["crossings_estimate"] = float(best_c)
    layout.metrics["layers"] = float(depth_count)
    return layout


# -- measures -----------------------------------------------------------------------------------------------------------------------------
def overlaps(nodes: Mapping[int, Placed]) -> int:
    """Number of pairs of boxes whose interiors intersect. Exact; a uniform grid keeps it close to linear for ordinary drawings."""
    if len(nodes) < 2:
        return 0
    sizes = sorted(max(p.w, p.h) for p in nodes.values())
    cell = max(sizes[len(sizes) // 2], 1.0)
    grid: dict[tuple[int, int], list[int]] = {}
    large: list[int] = []
    for ident, p in nodes.items():
        x0, x1 = int(p.x // cell), int((p.x + p.w) // cell)
        y0, y1 = int(p.y // cell), int((p.y + p.h) // cell)
        if (x1 - x0 + 1) * (y1 - y0 + 1) > 64:
            large.append(ident)
            continue
        for gx in range(x0, x1 + 1):
            for gy in range(y0, y1 + 1):
                grid.setdefault((gx, gy), []).append(ident)

    def hit(a: Placed, b: Placed) -> bool:
        return a.x < b.x + b.w - 1e-6 and b.x < a.x + a.w - 1e-6 and a.y < b.y + b.h - 1e-6 and b.y < a.y + a.h - 1e-6

    pairs: set[tuple[int, int]] = set()
    for members in grid.values():
        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                a, b = members[i], members[j]
                if hit(nodes[a], nodes[b]):
                    pairs.add((a, b) if a < b else (b, a))
    for a in large:
        for b, q in nodes.items():
            if b != a and hit(nodes[a], q):
                pairs.add((a, b) if a < b else (b, a))
    return len(pairs)


def edge_crossings(layout: Layout) -> int:
    """Pairs of edge segments that properly cross (edges sharing an end point are not counted). Segment-pair test with a bounding-box sweep."""
    geo = []
    for e, pts in layout.edges.items():
        for p, q in zip(pts, pts[1:]):
            geo.append((min(p[0], q[0]), max(p[0], q[0]), p, q, e))
    geo.sort(key=lambda t: (t[0], t[4]))
    count = 0
    active: list[tuple[float, float, tuple[float, float], tuple[float, float], tuple[int, int]]] = []
    for g in geo:
        active = [a for a in active if a[1] >= g[0] - 1e-9]
        for a in active:
            if a[4] == g[4]:
                continue
            if _cross(a[2], a[3], g[2], g[3]):
                count += 1
        active.append(g)
    return count


def _cross(p1: tuple[float, float], p2: tuple[float, float], p3: tuple[float, float], p4: tuple[float, float]) -> bool:
    def o(a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]) -> float:
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])

    d1, d2, d3, d4 = o(p3, p4, p1), o(p3, p4, p2), o(p1, p2, p3), o(p1, p2, p4)
    return ((d1 > 1e-9 and d2 < -1e-9) or (d1 < -1e-9 and d2 > 1e-9)) and ((d3 > 1e-9 and d4 < -1e-9) or (d3 < -1e-9 and d4 > 1e-9))


def measure(layout: Layout) -> dict[str, float]:
    x0, y0, x1, y1 = layout.bounds()
    length = sum(abs(q[0] - p[0]) + abs(q[1] - p[1]) for pts in layout.edges.values() for p, q in zip(pts, pts[1:]))
    return {"nodes": float(len(layout.nodes)), "edges": float(len(layout.edges)), "width": _r(x1 - x0), "height": _r(y1 - y0),
            "overlaps": float(overlaps(layout.nodes)), "edge_length": _r(length)}


def displacement(before: Mapping[int, Placed], after: Mapping[int, Placed]) -> float:
    """Mental-map displacement: mean distance a node present in both drawings moved, after removing the average shift of the whole drawing."""
    common = [v for v in before if v in after]
    if not common:
        return 0.0
    dx = sum(after[v].x - before[v].x for v in common) / len(common)
    dy = sum(after[v].y - before[v].y for v in common) / len(common)
    return _r(sum(((after[v].x - before[v].x - dx) ** 2 + (after[v].y - before[v].y - dy) ** 2) ** 0.5 for v in common) / len(common))


def layout_hash(layout: Layout) -> str:
    """A digest of the geometry, for checking that a layout is reproducible."""
    data = {"n": sorted((v, p.x, p.y, p.w, p.h) for v, p in layout.nodes.items()),
            "e": sorted((list(k), v) for k, v in layout.edges.items())}
    return hashlib.sha256(json.dumps(data, separators=(",", ":"), sort_keys=True).encode()).hexdigest()
