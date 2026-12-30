"""YAML editing: comments, anchors and styles survive; oracle-checked random edit sequences; refusals instead of guesses."""
from __future__ import annotations

import copy
import random
import unittest

from ruamel.yaml import YAML

from applications.slai_writer.structured import parse
from applications.slai_writer.structured.edit import apply_edit
from applications.slai_writer.structured.patch import EditError
from applications.slai_writer.tests.test_structured_edit_json import (check_model, move_case, del_at, last_key, parent_of, paths, rand_value, set_at, value_at,
                                                                      value_at_node)

SAFE = YAML(typ="safe", pure=True)

DOC = """# Service configuration
name: web  # the service
replicas: 3
tags:
  - alpha
  # second tag
  - beta
limits: {cpu: 2, memory: 512}
owner:
  name: Ada
  email: "ada@example.com"
notes: |
  line one
  line two
base: &base
  retries: 3
copy: *base
empty:
"""


def load(source: str):
    result = parse(source, "yaml")
    assert result.ok, result.diagnostics
    return result.model


def py(source: str):
    return SAFE.load(source)


class Preservation(unittest.TestCase):
    def test_preservation(self):
        with self.subTest("unmodified source is byte identical"):
            self.assertEqual(load(DOC).source, DOC)
        with self.subTest("only the edited line changes"):
            r = apply_edit(load(DOC), {"op": "replace", "path": "/replicas", "value": {"type": "number", "value": "5"}})
            self.assertEqual(r.source, DOC.replace("replicas: 3", "replicas: 5"))
        with self.subTest("quoting style is kept for strings"):
            r = apply_edit(load(DOC), {"op": "replace", "path": "/owner/email", "value": {"type": "string", "value": "b@example.com"}})
            self.assertIn('email: "b@example.com"', r.source)
        with self.subTest("trailing comment and comment lines survive neighbour edits"):
            r = apply_edit(load(DOC), {"op": "insert", "parent_path": "/tags", "index": 2, "value": {"type": "string", "value": "gamma"}})
            self.assertIn("  # second tag\n  - beta\n  - gamma\n", r.source)
            self.assertIn("name: web  # the service", r.source)
        with self.subTest("literal block scalar edit"):
            r = apply_edit(load(DOC), {"op": "replace", "path": "/notes", "value": {"json": "a\nb\n"}})
            self.assertEqual(py(r.source)["notes"], "a\nb\n")
            self.assertIn("base: &base", r.source)
            r2 = apply_edit(load(DOC), {"op": "replace", "path": "/notes", "value": {"json": "short"}})
            self.assertEqual(py(r2.source)["notes"], "short")
            self.assertIn("base: &base", r2.source)
        with self.subTest("crlf is kept"):
            src = "a: 1\r\nb:\r\n  - x\r\n"
            r = apply_edit(load(src), {"op": "insert", "parent_path": "/b", "value": {"type": "string", "value": "y"}})
            self.assertEqual(r.source.count("\n"), r.source.count("\r\n"))
            self.assertEqual(py(r.source), {"a": 1, "b": ["x", "y"]})
        with self.subTest("no trailing newline"):
            r = apply_edit(load("a: 1\nb: 2"), {"op": "insert", "parent_path": "", "key": "c", "value": {"type": "number", "value": "3"}})
            self.assertEqual(py(r.source), {"a": 1, "b": 2, "c": 3})


class Operations(unittest.TestCase):
    def check(self, op, mutate):
        expected = py(DOC)
        mutate(expected)
        r = apply_edit(load(DOC), op)
        self.assertEqual(py(r.source), expected, r.source)
        return r

    def test_operations(self):
        with self.subTest("each operation"):
            self.check({"op": "remove", "path": "/owner/email"}, lambda d: d["owner"].pop("email"))
            self.check({"op": "remove", "path": "/limits/cpu"}, lambda d: d["limits"].pop("cpu"))
            self.check({"op": "rename", "path": "/replicas", "key": "count"},
                       lambda d: d.update({k if k != "replicas" else "count": v for k, v in list(d.items())}) or d.pop("replicas"))
            self.check({"op": "insert", "parent_path": "/owner", "index": 0, "key": "id", "value": {"type": "number", "value": "9"}},
                       lambda d: d["owner"].update({"id": 9}))
            self.check({"op": "replace", "path": "/tags", "value": {"json": ["x"]}}, lambda d: d.update(tags=["x"]))
            self.check({"op": "change_type", "path": "/replicas", "type": "string", "value": "three"}, lambda d: d.update(replicas="three"))
            self.check({"op": "insert", "parent_path": "/limits", "key": "disk", "value": {"json": {"a": [1]}}}, lambda d: d["limits"].update(disk={"a": [1]}))
            self.check({"op": "remove", "path": "/empty"}, lambda d: d.pop("empty"))
        with self.subTest("removing the last entry leaves an empty collection"):
            r = apply_edit(load("a:\n  b: 1\nc: 2\n"), {"op": "remove", "path": "/a/b"})
            self.assertEqual(py(r.source), {"a": {}, "c": 2})
            r = apply_edit(load("- x\n"), {"op": "remove", "path": "/0"})
            self.assertEqual(py(r.source), [])
        with self.subTest("move inside a list"):
            m = load("l:\n  - a\n  - b\n  - c\n")
            r = apply_edit(m, {"op": "move", "node": m.resolve("/l/0").id, "parent_path": "/l", "index": 3})
            self.assertEqual(py(r.source)["l"], ["b", "c", "a"])
        with self.subTest("alias operations"):
            m = load(DOC)
            anchored = m.resolve("/base")
            r = apply_edit(m, {"op": "rename_anchor", "node": anchored.id, "name": "defaults"})
            self.assertIn("base: &defaults", r.source)
            self.assertIn("copy: *defaults", r.source)
            self.assertEqual(py(r.source), py(DOC))
            two = load("a: &x 1\nb: &y 2\nc: *x\n")
            r = apply_edit(two, {"op": "retarget_alias", "node": two.resolve("/c").id, "anchor": "y"})
            self.assertEqual(py(r.source)["c"], 2)
            with self.assertRaises(EditError):
                apply_edit(two, {"op": "retarget_alias", "node": two.resolve("/c").id, "anchor": "nope"})
        with self.subTest("removing an anchor target is refused"):
            with self.assertRaises(EditError):
                apply_edit(load("a: &x 1\nb: *x\n"), {"op": "remove", "path": "/a"})

    def test_operations_2(self):
        with self.subTest("list of mappings keeps the dash layout"):
            src = "items:\n  - id: 1\n    name: a\n  - id: 2\n    name: b\n"
            m = load(src)
            r = apply_edit(m, {"op": "remove", "path": "/items/0/id"})
            self.assertEqual(py(r.source)["items"][0], {"name": "a"})
            r = apply_edit(m, {"op": "insert", "parent_path": "/items/0", "index": 0, "key": "z", "value": {"type": "number", "value": "0"}})
            self.assertEqual(py(r.source)["items"][0], {"z": 0, "id": 1, "name": "a"})
            r = apply_edit(m, {"op": "insert", "parent_path": "/items", "index": 1, "value": {"json": {"id": 9, "tags": ["t"]}}})
            self.assertEqual([d["id"] for d in py(r.source)["items"]], [1, 9, 2])
            r = apply_edit(m, {"op": "remove", "path": "/items/1"})
            self.assertEqual(py(r.source), {"items": [{"id": 1, "name": "a"}]})
        with self.subTest("duplicate and move"):
            r = apply_edit(load(DOC), {"op": "duplicate", "path": "/owner"})
            d = py(r.source)
            self.assertEqual(d["owner_copy"], d["owner"])
            m = load(DOC)
            node = m.resolve("/owner")
            r = apply_edit(m, {"op": "move", "node": node.id, "parent_path": "/base", "key": "who"})
            self.assertEqual(py(r.source)["base"]["who"], {"name": "Ada", "email": "ada@example.com"})
            self.assertEqual(r.model.pointer_of(node.id), "/base/who")
            with self.assertRaises(EditError) as cm:                                    # a block mapping cannot be written inside `{…}`
                apply_edit(m, {"op": "move", "node": node.id, "parent_path": "/limits", "key": "who"})
            self.assertEqual(cm.exception.code, "layout")


class Refusals(unittest.TestCase):
    def refuse(self, source, op):
        m = load(source)
        with self.assertRaises(EditError):
            apply_edit(m, op)
        self.assertEqual(m.source, source)

    def test_refusals(self):
        self.refuse(DOC, {"op": "insert", "parent_path": "/owner", "key": "name", "value": {"type": "null"}})
        self.refuse(DOC, {"op": "replace", "path": "/name", "value": {"raw": "[unclosed"}})
        self.refuse(DOC, {"op": "duplicate", "path": "/base"})                      # would define the anchor twice
        self.refuse("? complex\n: v\nb: 1\n", {"op": "remove", "path": "/b/x"})
        self.refuse(DOC, {"op": "remove", "path": ""})
        self.refuse(DOC, {"op": "insert", "parent_path": "/name", "value": {"type": "null"}})
        self.refuse("a: 1\n---\nb: 2\n", {"op": "remove", "path": "/0"})


class Identity(unittest.TestCase):
    def test_ids_survive_neighbouring_edits(self):
        m = load(DOC)
        ids = {p: m.resolve(p).id for p in ("/name", "/owner", "/owner/email", "/base/retries", "/tags/1")}
        r = apply_edit(m, {"op": "insert", "parent_path": "/tags", "index": 0, "value": {"type": "string", "value": "zero"}})
        for p in ("/name", "/owner", "/owner/email", "/base/retries"):
            self.assertEqual(r.model.resolve(p).id, ids[p], p)
        self.assertEqual(r.model.resolve("/tags/2").id, ids["/tags/1"])


SEEDS = [
    "a0: 1\nb1:\n  - x\n  - y: 2\n    z: [1, 2]\nc2: {k: v}\n",
    "# lead\nitems:\n  - id: 1\n    tags: [a, b]\n  - id: 2\n    tags: []\nmeta:\n  name: n  # c\n  deep:\n    k: 'q'\n",
    "a0: {x: 1, y: [1, {z: 2}]}\nb1: [1, 2, 3]\nc2: text\n",
    "- a: 1\n  b: 2\n- - 1\n  - 2\n- plain\n",
]


class RandomEdits(unittest.TestCase):
    def run_seed(self, seed: int):
        rng = random.Random(seed)
        source = SEEDS[seed % len(SEEDS)]
        model = load(source)
        oracle = py(source)
        done = 0
        for step in range(25):
            target = rng.choice(list(paths(oracle)))
            node = value_at_node(oracle, target)
            kind = rng.choice(["replace", "insert", "remove", "rename", "duplicate", "move"])
            new = copy.deepcopy(oracle)
            par_ptr = parent_of(target) if target else None
            par = (value_at(oracle, par_ptr) if par_ptr else oracle) if target else None
            if kind == "move":
                case = move_case(rng, oracle)
                if case is None:
                    continue
                op, new = case
            elif kind == "replace":
                v = rand_value(rng)
                op = {"op": "replace", "path": target, "value": {"json": v}}
                if not target:
                    new = v
                else:
                    set_at(new, target, v)
            elif kind == "insert" and isinstance(node, (list, dict)):
                v = rand_value(rng)
                cont = value_at(new, target) if target else new
                if isinstance(cont, list):
                    i = rng.randint(0, len(cont))
                    op = {"op": "insert", "parent_path": target, "index": i, "value": {"json": v}}
                    cont.insert(i, v)
                else:
                    key = "k" + str(rng.randint(0, 40))
                    if key in cont:
                        continue
                    op = {"op": "insert", "parent_path": target, "key": key, "value": {"json": v}}
                    cont[key] = v
            elif kind == "remove" and target:
                op = {"op": "remove", "path": target}
                del_at(new, target)
            elif kind == "rename" and target and isinstance(par, dict):
                key = "r" + str(rng.randint(0, 40))
                if key in par:
                    continue
                op = {"op": "rename", "path": target, "key": key}
                np_ = value_at(new, par_ptr) if par_ptr else new
                renamed = {(key if k == last_key(target) else k): v for k, v in np_.items()}
                np_.clear()
                np_.update(renamed)
            elif kind == "duplicate" and target and isinstance(par, list):
                op = {"op": "duplicate", "path": target}
                np_ = value_at(new, par_ptr) if par_ptr else new
                i = int(last_key(target))
                np_.insert(i + 1, copy.deepcopy(np_[i]))
            else:
                continue
            try:
                result = apply_edit(model, op)
            except EditError as exc:
                # An honest refusal is acceptable only for layouts the planner declares unsupported; it must not be a wrong result.
                self.assertIn(exc.code, {"layout"}, f"seed {seed} step {step} {op}: {exc}\n{model.source}")
                continue
            self.assertEqual(py(result.source), new, f"seed {seed} step {step} {op}\n{model.source}\n--->\n{result.source}")
            model, oracle = result.model, new
            check_model(self, model, "yaml")
            done += 1
        return done

    def test_many_sequences(self):
        total = sum(self.run_seed(s) for s in range(80))
        self.assertGreater(total, 600)


if __name__ == "__main__":
    unittest.main()
