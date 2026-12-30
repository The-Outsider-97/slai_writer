"""Layout: the tidy-tree aesthetic rules and the layered layout's validity, checked as properties on many random inputs; determinism."""
from __future__ import annotations

import random
import unittest

from applications.slai_writer.structured.layout import (ORIENTATIONS, displacement, edge_crossings, layered, layout_hash, overlaps, tidy_tree)


def random_tree(rng: random.Random, n: int, max_kids: int = 5):
    children: dict[int, list[int]] = {0: []}
    nodes = [0]
    for v in range(1, n):
        parent = rng.choice(nodes[-12:] if rng.random() < 0.6 else nodes)
        while len(children[parent]) >= max_kids:
            parent = rng.choice(nodes)
        children[parent].append(v)
        children[v] = []
        nodes.append(v)
    size = {v: (rng.choice([40, 80, 130, 200]), rng.choice([20, 34, 60])) for v in nodes}
    return children, size


def centres(lay, horizontal):
    return {v: ((p.y + p.h / 2) if horizontal else (p.x + p.w / 2)) for v, p in lay.nodes.items()}


class TidyTree(unittest.TestCase):
    def check_rules(self, children, size, orientation, gap=14.0):
        lay = tidy_tree(0, children, size, orientation=orientation, gap=gap)
        horizontal = orientation in ("LR", "RL")
        self.assertEqual(overlaps(lay.nodes), 0, orientation)
        c = centres(lay, horizontal)
        for v, kids in children.items():
            if kids:
                self.assertAlmostEqual(c[v], (c[kids[0]] + c[kids[-1]]) / 2, delta=0.02, msg=f"parent {v} is centred over its children")
                self.assertTrue(all(c[a] < c[b] for a, b in zip(kids, kids[1:])), "left-to-right order of siblings is kept")
        # nodes of one level keep the gap between them
        levels: dict[int, list[int]] = {}
        depth = {0: 0}
        for v in sorted(children):
            for k in children[v]:
                depth[k] = depth[v] + 1
        for v, d in depth.items():
            levels.setdefault(d, []).append(v)
        for vs in levels.values():
            vs.sort(key=lambda v: c[v])
            for a, b in zip(vs, vs[1:]):
                pa, pb = lay.nodes[a], lay.nodes[b]
                gap_between = (pb.y - (pa.y + pa.h)) if horizontal else (pb.x - (pa.x + pa.w))
                self.assertGreaterEqual(gap_between, gap - 0.05)
        return lay

    def test_tidy_tree(self):
        with self.subTest("rules hold on random trees in every orientation"):
            for seed in range(40):
                rng = random.Random(seed)
                children, size = random_tree(rng, rng.randint(1, 120))
                for o in ORIENTATIONS:
                    self.check_rules(children, size, o)
        with self.subTest("mirror image gives a mirrored drawing"):
            for seed in range(25):
                children, size = random_tree(random.Random(100 + seed), 60)
                mirrored = {v: list(reversed(k)) for v, k in children.items()}
                a = centres(tidy_tree(0, children, size, orientation="TB"), False)
                b = centres(tidy_tree(0, mirrored, size, orientation="TB"), False)
                const = a[0] + b[0]
                for v in a:
                    self.assertAlmostEqual(a[v] + b[v], const, delta=0.1, msg=f"seed {seed} node {v}")
        with self.subTest("identical subtrees are drawn identically"):
            # three copies of the same subtree under different parents, placed among differently shaped neighbours
            children = {0: [1, 2, 3], 1: [4, 5], 2: [6, 7, 8, 9], 3: [10, 11],
                        4: [12, 13], 5: [], 6: [14, 15], 7: [], 8: [16, 17], 9: [],
                        10: [18, 19], 11: [], 12: [], 13: [], 14: [], 15: [], 16: [], 17: [], 18: [], 19: []}
            size = {v: (60, 24) for v in children}
            lay = tidy_tree(0, children, size, orientation="TB")
            c = centres(lay, False)
            # nodes 1 and 3 have the same shape of subtree below them? 1:{4:{12,13},5}  3:{10:{18,19},11}  -> same shape
            rel1 = [c[v] - c[1] for v in (1, 4, 5, 12, 13)]
            rel3 = [c[v] - c[3] for v in (3, 10, 11, 18, 19)]
            for a, b in zip(rel1, rel3):
                self.assertAlmostEqual(a, b, delta=0.05)
        with self.subTest("a single node and a chain"):
            lay = tidy_tree(7, {7: []}, {7: (50, 20)})
            self.assertEqual((lay.nodes[7].x, lay.nodes[7].y), (0.0, 0.0))
            chain = {i: [i + 1] for i in range(30)}
            chain[30] = []
            lay = tidy_tree(0, chain, {i: (50, 20) for i in range(31)}, orientation="TB")
            self.assertEqual({p.x for p in lay.nodes.values()}, {0.0})
        with self.subTest("deterministic regardless of dictionary order"):
            children, size = random_tree(random.Random(3), 200)
            a = layout_hash(tidy_tree(0, children, size))
            shuffled_children = dict(reversed(list(children.items())))
            shuffled_size = dict(reversed(list(size.items())))
            self.assertEqual(a, layout_hash(tidy_tree(0, shuffled_children, shuffled_size)))
            self.assertEqual(a, layout_hash(tidy_tree(0, children, size)))
        with self.subTest("deep and wide trees do not recurse"):
            deep = {i: [i + 1] for i in range(5000)}
            deep[5000] = []
            tidy_tree(0, deep, {i: (40, 16) for i in range(5001)})
            wide = {0: list(range(1, 20001))}
            wide.update({i: [] for i in range(1, 20001)})
            lay = tidy_tree(0, wide, {i: (40, 16) for i in range(20001)})
            self.assertEqual(overlaps(lay.nodes), 0)
        with self.subTest("edges connect facing sides"):
            lay = tidy_tree(0, {0: [1], 1: []}, {0: (50, 20), 1: (50, 20)}, orientation="LR")
            (x0, _), (x1, _) = lay.edges[(0, 1)]
            self.assertEqual(x0, lay.nodes[0].x + lay.nodes[0].w)
            self.assertEqual(x1, lay.nodes[1].x)
            lay = tidy_tree(0, {0: [1], 1: []}, {0: (50, 20), 1: (50, 20)}, orientation="RL")
            (x0, _), (x1, _) = lay.edges[(0, 1)]
            self.assertEqual(x0, lay.nodes[0].x)
            self.assertEqual(x1, lay.nodes[1].x + lay.nodes[1].w)
        with self.subTest("bad orientation is refused"):
            with self.assertRaises(ValueError):
                tidy_tree(0, {0: []}, {0: (1, 1)}, orientation="UP")


def random_graph(rng: random.Random, n: int, m: int, cyclic: bool):
    edges = []
    for _ in range(m):
        a, b = rng.randrange(n), rng.randrange(n)
        if a == b:
            continue
        if not cyclic and a > b:
            a, b = b, a
        edges.append((a, b))
    return list(range(n)), edges, {v: (rng.choice([50, 90, 140]), rng.choice([24, 40])) for v in range(n)}


class Layered(unittest.TestCase):
    def test_layered(self):
        with self.subTest("valid on random graphs"):
            for seed in range(50):
                rng = random.Random(seed)
                nodes, edges, size = random_graph(rng, rng.randint(1, 40), rng.randint(0, 90), cyclic=seed % 2 == 0)
                for o in ("TB", "LR"):
                    lay = layered(nodes, edges, size, orientation=o)
                    self.assertEqual(overlaps(lay.nodes), 0, f"seed {seed} {o}")
                    self.assertEqual(set(lay.nodes), set(nodes))
                    wanted = {(a, b) for a, b in edges if a != b}
                    self.assertEqual(set(lay.edges), wanted)
                    for (a, b), pts in lay.edges.items():
                        self.assertGreaterEqual(len(pts), 2)
        with self.subTest("edges point forward unless reversed"):
            for seed in range(30):
                rng = random.Random(seed)
                nodes, edges, size = random_graph(rng, 20, 40, cyclic=True)
                lay = layered(nodes, edges, size, orientation="TB")
                for (a, b), pts in lay.edges.items():
                    if (a, b) in lay.reversed_edges:
                        self.assertGreaterEqual(pts[0][1], pts[-1][1] - 1e-6, f"reversed edge {a}->{b} runs against the layering")
                    else:
                        self.assertLessEqual(pts[0][1], pts[-1][1] + 1e-6, f"edge {a}->{b} runs forward")
        with self.subTest("reported crossings are the geometric crossings"):
            for seed in range(40):
                rng = random.Random(500 + seed)
                nodes, edges, _ = random_graph(rng, rng.randint(3, 25), rng.randint(3, 60), cyclic=False)
                lay = layered(nodes, edges, {v: (60, 30) for v in nodes})             # equal boxes: every edge spans exactly the gap between two layers
                self.assertEqual(int(lay.metrics["crossings_estimate"]), edge_crossings(lay), f"seed {seed}")
        with self.subTest("trees and simple dags have no crossings"):
            edges = [(0, 1), (0, 2), (1, 3), (1, 4), (2, 5), (2, 6)]
            lay = layered(list(range(7)), edges, {v: (60, 24) for v in range(7)})
            self.assertEqual(edge_crossings(lay), 0)
        with self.subTest("two cycle and self loop"):
            lay = layered([1, 2, 3], [(1, 2), (2, 1), (3, 3)], {1: (50, 20), 2: (50, 20), 3: (50, 20)})
            self.assertEqual(set(lay.edges), {(1, 2), (2, 1)})
            self.assertEqual(overlaps(lay.nodes), 0)
        with self.subTest("deterministic"):
            nodes, edges, size = random_graph(random.Random(9), 30, 70, cyclic=True)
            self.assertEqual(layout_hash(layered(nodes, edges, size)), layout_hash(layered(nodes, edges, size)))
        with self.subTest("crossing reduction beats the input order"):
            # K(3,3)-like bipartite drawing given in the worst order: the sweeps must reduce crossings
            top, bottom = [0, 1, 2, 3], [4, 5, 6, 7]
            edges = [(0, 7), (1, 6), (2, 5), (3, 4)]                              # a perfect "reversal": 6 crossings in input order
            lay = layered(top + bottom, edges, {v: (50, 20) for v in range(8)})
            self.assertEqual(edge_crossings(lay), 0)
        with self.subTest("empty and single"):
            self.assertEqual(layered([], [], {}).nodes, {})
            lay = layered([1], [], {1: (40, 20)})
            self.assertEqual(len(lay.nodes), 1)

    def test_a_wide_graph_is_laid_out_without_quadratic_work_and_the_budget_keeps_the_result_valid(self):
        from applications.slai_writer.structured import layout as L
        nodes, edges, size = random_graph(random.Random(5), 220, 420, cyclic=False)
        full = layered(nodes, edges, size)
        saved = L.TRANSPOSE_WORK
        try:
            L.TRANSPOSE_WORK = 1                                              # budget used up at once: no transposition, still a valid drawing
            capped = layered(nodes, edges, size)
            again = layered(nodes, edges, size)
        finally:
            L.TRANSPOSE_WORK = saved
        self.assertEqual(overlaps(capped.nodes), 0)
        self.assertEqual(layout_hash(capped), layout_hash(again))            # the budget is counted in operations, not time, so it is deterministic
        self.assertEqual(overlaps(full.nodes), 0)
        self.assertEqual(set(capped.edges), set(full.edges))
        self.assertLessEqual(edge_crossings(full), edge_crossings(capped) + 0)  # transposition never makes the result worse than not transposing


class Metrics(unittest.TestCase):
    def test_displacement_ignores_a_uniform_shift(self):
        a = tidy_tree(0, {0: [1, 2], 1: [], 2: []}, {0: (40, 20), 1: (40, 20), 2: (40, 20)})
        b = tidy_tree(0, {0: [1, 2], 1: [], 2: []}, {0: (40, 20), 1: (40, 20), 2: (40, 20)})
        for p in b.nodes.values():
            p.x += 100
            p.y += 7
        self.assertEqual(displacement(a.nodes, b.nodes), 0.0)


if __name__ == "__main__":
    unittest.main()
