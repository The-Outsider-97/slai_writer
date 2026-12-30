"""JSON editing: exact preservation of untouched text, oracle-checked random edit sequences, identity carry-over, atomic refusal."""
from __future__ import annotations

import copy
import json
import random
import unittest

from applications.slai_writer.structured import parse
from applications.slai_writer.structured.edit import apply_edit
from applications.slai_writer.structured.json_adapter import to_python
from applications.slai_writer.structured.patch import EditError

DOC = '{\n  "name": "x",\n  "list": [1, 2, 3],\n  "obj": {"a": 1, "b": [true, null]},\n  "last": "z"\n}\n'


def load(source: str):
    result = parse(source, "json")
    assert result.ok, result.diagnostics
    return result.model


def value_at(root, pointer: str):
    cur = root
    for part in [p for p in pointer.split("/")[1:]]:
        part = part.replace("~1", "/").replace("~0", "~")
        cur = cur[int(part)] if isinstance(cur, list) else cur[part]
    return cur


class Preservation(unittest.TestCase):
    def test_preservation(self):
        with self.subTest("untouched source is byte identical"):
            model = load(DOC)
            self.assertEqual(model.source, DOC)
            result = apply_edit(model, {"op": "replace", "path": "/name", "value": {"type": "string", "value": "y"}})
            self.assertEqual(result.source, DOC.replace('"x"', '"y"'))
        with self.subTest("edit touches only its own span"):
            model = load(DOC)
            result = apply_edit(model, {"op": "replace", "path": "/list/1", "value": {"raw": "2.50"}})
            start, end = result.changed
            self.assertEqual(result.source[:start], DOC[:start])
            tail = len(result.source) - end
            self.assertEqual(result.source[end:], DOC[len(DOC) - tail:])
            self.assertIn("2.50", result.source)
        with self.subTest("number precision is preserved verbatim"):
            model = load('{"n": 12345678901234567890.123456789e3, "m": 1}')
            result = apply_edit(model, {"op": "replace", "path": "/m", "value": {"raw": "2"}})
            self.assertIn("12345678901234567890.123456789e3", result.source)
        with self.subTest("compact and pretty styles are both kept"):
            compact = load('{"a":[1,2],"b":{"c":3}}')
            r = apply_edit(compact, {"op": "insert", "parent_path": "/a", "value": {"type": "number", "value": "9"}})
            self.assertEqual(r.source, '{"a":[1,2,9],"b":{"c":3}}')
            tabs = load('{\n\t"a": [\n\t\t1\n\t]\n}')
            r = apply_edit(tabs, {"op": "insert", "parent_path": "/a", "value": {"type": "number", "value": "2"}})
            self.assertEqual(r.source, '{\n\t"a": [\n\t\t1,\n\t\t2\n\t]\n}')
        with self.subTest("crlf is kept"):
            model = load('{\r\n  "a": 1\r\n}\r\n')
            r = apply_edit(model, {"op": "insert", "parent_path": "", "key": "b", "value": {"type": "number", "value": "2"}})
            self.assertEqual(r.source.count("\n"), r.source.count("\r\n"))
            self.assertEqual(json.loads(r.source), {"a": 1, "b": 2})


class Operations(unittest.TestCase):
    def check(self, source, op, expected):
        result = apply_edit(load(source), op)
        self.assertEqual(json.loads(result.source), expected)
        return result

    def test_operations(self):
        with self.subTest("each operation"):
            self.check(DOC, {"op": "remove", "path": "/obj/a"}, {"name": "x", "list": [1, 2, 3], "obj": {"b": [True, None]}, "last": "z"})
            self.check(DOC, {"op": "rename", "path": "/name", "key": "title"}, {"title": "x", "list": [1, 2, 3], "obj": {"a": 1, "b": [True, None]}, "last": "z"})
            self.check(DOC, {"op": "change_type", "path": "/list", "type": "string", "value": "s"}, {"name": "x", "list": "s", "obj": {"a": 1, "b": [True, None]}, "last": "z"})
            r = self.check(DOC, {"op": "duplicate", "path": "/list/0"}, {"name": "x", "list": [1, 1, 2, 3], "obj": {"a": 1, "b": [True, None]}, "last": "z"})
            self.assertEqual(r.model.pointer_of(r.select), "/list/1")
        with self.subTest("move between containers keeps identity"):
            model = load(DOC)
            node = model.resolve("/obj/b")
            r = apply_edit(model, {"op": "move", "node": node.id, "parent_path": "/list", "index": 0})
            self.assertEqual(json.loads(r.source)["list"][0], [True, None])
            self.assertEqual(r.model.pointer_of(node.id), "/list/0")
        with self.subTest("move within a list both directions"):
            model = load('{"l": [1, 2, 3, 4]}')
            n = model.resolve("/l/0")
            r = apply_edit(model, {"op": "move", "node": n.id, "parent_path": "/l", "index": 3})
            self.assertEqual(json.loads(r.source)["l"], [2, 3, 1, 4])
            r = apply_edit(model, {"op": "move", "node": model.resolve("/l/3").id, "parent_path": "/l", "index": 0})
            self.assertEqual(json.loads(r.source)["l"], [4, 1, 2, 3])
        with self.subTest("batch is atomic"):
            model = load(DOC)
            with self.assertRaises(EditError):
                apply_edit(model, {"op": "batch", "ops": [{"op": "remove", "path": "/name"}, {"op": "remove", "path": "/missing"}]})
            r = apply_edit(model, {"op": "batch", "ops": [{"op": "remove", "path": "/name"}, {"op": "remove", "path": "/last"}]})
            self.assertEqual(set(json.loads(r.source)), {"list", "obj"})


class Refusals(unittest.TestCase):
    def refuse(self, op, code=None):
        model = load(DOC)
        with self.assertRaises(EditError) as cm:
            apply_edit(model, op)
        if code:
            self.assertEqual(cm.exception.code, code)
        self.assertEqual(model.source, DOC)                  # the model is immutable evidence that nothing was touched

    def test_refusals(self):
        self.refuse({"op": "insert", "parent_path": "/obj", "key": "a", "value": {"type": "null"}})
        self.refuse({"op": "replace", "path": "/name", "value": {"raw": "{broken"}})
        self.refuse({"op": "remove", "path": "/nope"}, "no_such_path")
        self.refuse({"op": "remove", "node": 999999}, "no_such_node")
        self.refuse({"op": "move", "path": "/obj", "parent_path": "/obj/b", "index": 0}, "cycle")
        self.refuse({"op": "set_text", "path": "/name", "text": '"unterminated'})
        self.refuse({"op": "bogus", "path": "/name"})


class Identity(unittest.TestCase):
    def test_identity_keep_their_ids(self):
        with self.subTest("unaffected elements keep their ids"):
            model = load(DOC)
            ids = {p: model.resolve(p).id for p in ("/name", "/list", "/list/2", "/obj/b", "/last")}
            r = apply_edit(model, {"op": "insert", "parent_path": "/list", "index": 0, "value": {"type": "number", "value": "0"}})
            for p, i in ids.items():
                if p.startswith("/list/"):
                    continue
                self.assertEqual(r.model.resolve(p).id, i, p)
            self.assertEqual(r.model.resolve("/list/3").id, ids["/list/2"])
        with self.subTest("a changed value and a renamed key keep their ids"):
            model = load(DOC)
            n = model.resolve("/name").id
            r = apply_edit(model, {"op": "replace", "node": n, "value": {"type": "number", "value": "5"}})
            self.assertEqual(r.model.resolve("/name").id, n)
            r2 = apply_edit(model, {"op": "rename", "node": n, "key": "label"})
            self.assertEqual(r2.model.resolve("/label").id, n)


# -- random edit sequences against a Python oracle -------------------------------------------------------------------------------
def shape(model):
    """Everything about a model that must be consistent with its source (ids excluded)."""
    return [(n.kind, n.start, n.end, n.key, n.index, tuple(model.nodes[c].kind for c in n.children)) for n in model.walk()]


def check_model(testcase, model, fmt: str):
    fresh = parse(model.source, fmt).model
    testcase.assertEqual(shape(model), shape(fresh))
    testcase.assertEqual(len(model.nodes), len({n.id for n in model.nodes.values()}))
    for n in model.nodes.values():
        testcase.assertIs(model.nodes[n.id], n)
        for c in n.children:
            testcase.assertEqual(model.nodes[c].parent, n.id)


def rand_value(rng: random.Random, depth=0):
    kinds = ["null", "true", "false", "int", "float", "str"] + (["list", "dict"] if depth < 3 else [])
    k = rng.choice(kinds)
    if k == "null": return None
    if k == "true": return True
    if k == "false": return False
    if k == "int": return rng.randint(-1000, 1000)
    if k == "float": return rng.randint(-100, 100) / 8
    if k == "str": return "".join(rng.choice('ab "\\\n\té☃/') for _ in range(rng.randint(0, 6)))
    if k == "list": return [rand_value(rng, depth + 1) for _ in range(rng.randint(0, 3))]
    return {rng.choice("abcdefg") + str(i): rand_value(rng, depth + 1) for i in range(rng.randint(0, 3))}


def paths(value, prefix=""):
    yield prefix
    if isinstance(value, list):
        for i, v in enumerate(value):
            yield from paths(v, f"{prefix}/{i}")
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from paths(v, f"{prefix}/{k.replace('~', '~0').replace('/', '~1')}")


class RandomEdits(unittest.TestCase):
    def run_seed(self, seed: int, style: str):
        rng = random.Random(seed)
        oracle = {"a0": rand_value(rng), "b1": rand_value(rng), "c2": [rand_value(rng), rand_value(rng)]}
        source = json.dumps(oracle, indent=None if style == "compact" else 2, ensure_ascii=False)
        model = load(source)
        for step in range(25):
            ps = list(paths(oracle))
            target = rng.choice(ps)
            node = value_at_node(oracle, target)
            kind = rng.choice(["replace", "insert", "remove", "rename", "duplicate", "move"])
            try:
                if kind == "move":
                    case = move_case(rng, oracle)
                    if case is None:
                        continue
                    op, new = case
                elif kind == "replace":
                    v = rand_value(rng)
                    op = {"op": "replace", "path": target, "value": {"json": v}}
                    new = copy.deepcopy(oracle)
                    set_at(new, target, v)
                elif kind == "insert" and isinstance(node, (list, dict)):
                    v = rand_value(rng)
                    new = copy.deepcopy(oracle)
                    cont = value_at(new, target) if target else new
                    if isinstance(cont, list):
                        i = rng.randint(0, len(cont))
                        op = {"op": "insert", "parent_path": target, "index": i, "value": {"json": v}}
                        cont.insert(i, v)
                    else:
                        key = "k" + str(rng.randint(0, 99))
                        if key in cont:
                            continue
                        op = {"op": "insert", "parent_path": target, "key": key, "value": {"json": v}}
                        cont[key] = v
                elif kind == "remove" and target:
                    op = {"op": "remove", "path": target}
                    new = copy.deepcopy(oracle)
                    del_at(new, target)
                elif kind == "rename" and target and not isinstance(value_at(oracle, parent_of(target)) if parent_of(target) else oracle, list):
                    key = "r" + str(rng.randint(0, 99))
                    par = value_at(oracle, parent_of(target)) if parent_of(target) else oracle
                    if key in par:
                        continue
                    op = {"op": "rename", "path": target, "key": key}
                    new = copy.deepcopy(oracle)
                    np_ = value_at(new, parent_of(target)) if parent_of(target) else new
                    name = last_key(target)
                    np_2 = {(key if k == name else k): v for k, v in np_.items()}
                    np_.clear(); np_.update(np_2)
                elif kind == "duplicate" and target and isinstance(value_at(oracle, parent_of(target)) if parent_of(target) else oracle, list):
                    op = {"op": "duplicate", "path": target}
                    new = copy.deepcopy(oracle)
                    par = value_at(new, parent_of(target)) if parent_of(target) else new
                    i = int(last_key(target))
                    par.insert(i + 1, copy.deepcopy(par[i]))
                else:
                    continue
            except (KeyError, IndexError):
                continue
            result = apply_edit(model, op)
            self.assertEqual(to_python_safe(result.source), new, f"seed {seed} step {step} op {op}\n{model.source}\n--->\n{result.source}")
            model, oracle = result.model, new
            check_model(self, model, "json")
            self.assertEqual(model.source, result.source)
            self.assertEqual(parse(result.source, "json").model.pointer_of(parse(result.source, "json").model.root), "")
        return model

    def test_many_sequences(self):
        for seed in range(60):
            self.run_seed(seed, "compact" if seed % 2 else "pretty")


def move_case(rng: random.Random, oracle):
    """A random legal move and the resulting Python value, computed independently of the editor."""
    ps = [p for p in paths(oracle) if p]
    if not ps:
        return None
    target = rng.choice(ps)
    dests = [p for p in paths(oracle) if isinstance(value_at_node(oracle, p), (list, dict)) and not (p == target or p.startswith(target + "/"))]
    if not dests:
        return None
    dest = rng.choice(dests)
    new = copy.deepcopy(oracle)
    cont = value_at_node(new, dest)
    source_parent = value_at_node(new, parent_of(target)) if parent_of(target) else new
    v = value_at(new, target)
    name = last_key(target)
    if isinstance(cont, list):
        i = rng.randint(0, len(cont))
        op = {"op": "move", "path": target, "parent_path": dest, "index": i}
        if cont is source_parent and isinstance(cont, list) and i > int(name):
            i -= 1
        del_at(new, target)
        cont.insert(i, v)
    else:
        key = "m" + str(rng.randint(0, 40))
        if key in cont:
            return None
        op = {"op": "move", "path": target, "parent_path": dest, "key": key}
        del_at(new, target)
        cont[key] = v
    return op, new


def to_python_safe(source: str):
    return json.loads(source)


def parent_of(pointer: str) -> str:
    return pointer.rsplit("/", 1)[0]


def last_key(pointer: str) -> str:
    return pointer.rsplit("/", 1)[1].replace("~1", "/").replace("~0", "~")


def value_at_node(root, pointer: str):
    return value_at(root, pointer) if pointer else root


def set_at(root, pointer: str, v):
    if not pointer:
        raise KeyError
    par = value_at(root, parent_of(pointer)) if parent_of(pointer) else root
    k = last_key(pointer)
    if isinstance(par, list):
        par[int(k)] = v
    else:
        par[k] = v


def del_at(root, pointer: str):
    par = value_at(root, parent_of(pointer)) if parent_of(pointer) else root
    k = last_key(pointer)
    if isinstance(par, list):
        del par[int(k)]
    else:
        del par[k]


if __name__ == "__main__":
    unittest.main()
