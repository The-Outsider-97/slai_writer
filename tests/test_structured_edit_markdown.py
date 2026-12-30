"""Markdown editing: whole-block patches that leave everything else byte-identical, section and list operations, embedded data, identity."""
from __future__ import annotations

import random
import unittest

from applications.slai_writer.structured import parse
from applications.slai_writer.structured.edit import apply_edit
from applications.slai_writer.structured.patch import EditError
from applications.slai_writer.tests.test_structured_edit_json import check_model

DOC = """---
title: Guide
---
# Title

Intro with *emphasis* and a [link](#usage).

## Usage

- [ ] write
- [x] test
  more text

> a quote

| a | b |
|---|---|
| 1 | 2 |

```json
{"a": 1}
```

## Notes

Last paragraph.

[ref]: https://example.com
"""


def load(source: str = DOC):
    result = parse(source, "markdown")
    assert result.ok, result.diagnostics
    return result.model


def blocks(model):
    root = model.nodes[model.root]
    return [model.source[model.nodes[c].start:model.nodes[c].end] for c in root.children]


def norm(texts):
    """Block texts with list bullets normalised (the editor may change a bullet so two neighbouring lists stay two lists)."""
    import re
    return [re.sub(r"(?m)^([ \t]*)[-*+] ", r"\1- ", t) for t in texts]


def first(model, kind, pred=lambda n: True):
    return next(n for n in model.walk() if n.kind == kind and pred(n))


class Preservation(unittest.TestCase):
    def test_preservation(self):
        with self.subTest("unmodified source is byte identical"):
            self.assertEqual(load().source, DOC)
        with self.subTest("edit leaves other blocks byte identical"):
            m = load()
            before = blocks(m)
            r = apply_edit(m, {"op": "replace", "node": first(m, "paragraph").id, "value": {"markdown": "Changed *text*."}})
            after = blocks(r.model)
            self.assertEqual(after[:2] + after[3:], before[:2] + before[3:])
            self.assertEqual(after[2], "Changed *text*.")
        with self.subTest("crlf is kept"):
            src = "# T\r\n\r\ntext\r\n"
            r = apply_edit(load(src), {"op": "insert", "parent": 1, "value": {"type": "paragraph", "value": "more"}})
            self.assertEqual(r.source.count("\n"), r.source.count("\r\n"))


class Operations(unittest.TestCase):
    def test_operations(self):
        with self.subTest("insert remove duplicate at the document level"):
            m = load()
            n0 = len(blocks(m))
            r = apply_edit(m, {"op": "insert", "parent": m.root, "index": 1, "value": {"type": "heading", "value": "Intro", "level": 2}})
            self.assertEqual(blocks(r.model)[1], "## Intro")
            self.assertEqual(len(blocks(r.model)), n0 + 1)
            r = apply_edit(m, {"op": "remove", "node": first(m, "table").id})
            self.assertNotIn("| 1 | 2 |", r.source)
            self.assertEqual(len(blocks(r.model)), n0 - 1)
            r = apply_edit(m, {"op": "duplicate", "node": first(m, "paragraph").id})
            self.assertEqual(blocks(r.model)[2], blocks(r.model)[3])
        with self.subTest("remove first and last blocks keep the spacing tidy"):
            r = apply_edit(load("a\n\nb\n\nc\n"), {"op": "remove", "path": "/2"})
            self.assertEqual(r.source, "a\n\nb\n")
            r = apply_edit(load("a\n\nb\n\nc\n"), {"op": "remove", "path": "/0"})
            self.assertEqual(r.source, "b\n\nc\n")
            r = apply_edit(load("a\n\nb\n\nc"), {"op": "remove", "path": "/2"})
            self.assertEqual(r.source, "a\n\nb\n")
        with self.subTest("task toggle and list items"):
            m = load()
            lst = first(m, "list")
            r = apply_edit(m, {"op": "toggle_task", "node": lst.children[0]})
            self.assertIn("- [x] write", r.source)
            r = apply_edit(m, {"op": "toggle_task", "node": lst.children[1]})
            self.assertIn("- [ ] test", r.source)
            r = apply_edit(m, {"op": "insert", "parent": lst.id, "index": 1, "value": {"type": "task", "value": "review"}})
            self.assertIn("- [ ] write\n- [ ] review\n- [x] test", r.source)
            r = apply_edit(m, {"op": "remove", "node": lst.children[0]})
            self.assertNotIn("write", r.source)
            self.assertIn("- [x] test", r.source)
            r = apply_edit(load("- only\n"), {"op": "remove", "path": "/0/0"})
            self.assertEqual(blocks(r.model), [])
        with self.subTest("ordered list item insert uses a valid marker"):
            r = apply_edit(load("3. a\n4. b\n"), {"op": "insert", "parent": 2, "index": 1, "value": "x"})
            self.assertEqual(r.source, "3. a\n4. x\n4. b\n")
        with self.subTest("table cell and rows"):
            m = load()
            tab = first(m, "table")
            cell = m.nodes[m.nodes[tab.children[1]].children[1]]
            r = apply_edit(m, {"op": "set_cell", "node": cell.id, "text": "a|b"})
            self.assertIn("| 1 | a\\|b |", r.source)
            r = apply_edit(m, {"op": "insert", "parent": tab.id, "value": {"json": ["3"]}})
            self.assertIn("| 1 | 2 |\n| 3 |  |", r.source)
            with self.assertRaises(EditError):
                apply_edit(m, {"op": "remove", "node": tab.children[0]})
        with self.subTest("move block and list item"):
            m = load()
            para = first(m, "paragraph")
            r = apply_edit(m, {"op": "move", "node": para.id, "parent": m.root, "index": len(blocks(m))})
            self.assertTrue(blocks(r.model)[-1].startswith("Intro with"))
            self.assertEqual(r.model.nodes[para.id].kind, "paragraph")
            lst = first(m, "list")
            r = apply_edit(m, {"op": "move", "node": lst.children[1], "parent": lst.id, "index": 0})
            self.assertTrue(r.source.index("- [x] test") < r.source.index("- [ ] write"))
            with self.assertRaises(EditError):
                apply_edit(m, {"op": "move", "node": lst.children[1], "parent": m.root, "index": 0})

    def test_headings(self):
        m = load()
        h = first(m, "heading", lambda n: n.meta["text"] == "Usage")
        r = apply_edit(m, {"op": "rename", "node": h.id, "key": "How to use"})
        self.assertIn("## How to use\n", r.source)
        r = apply_edit(m, {"op": "shift_heading", "node": h.id, "delta": 1, "section": False})
        self.assertIn("### Usage\n", r.source)
        self.assertIn("## Notes", r.source)
        title = first(m, "heading", lambda n: n.meta["level"] == 1)
        r = apply_edit(m, {"op": "shift_heading", "node": title.id, "delta": 1})
        self.assertIn("## Title", r.source)
        self.assertIn("### Usage", r.source)
        self.assertIn("### Notes", r.source)
        with self.assertRaises(EditError):
            apply_edit(m, {"op": "shift_heading", "node": h.id, "delta": 5})
        setext = load("Title\n=====\n\ntext\n")
        r = apply_edit(setext, {"op": "shift_heading", "node": first(setext, "heading").id, "delta": 1})
        self.assertTrue(r.source.startswith("## Title"))

    def test_move_section_keeps_identities(self):
        m = load()
        notes = first(m, "heading", lambda n: n.meta["text"] == "Notes")
        usage = first(m, "heading", lambda n: n.meta["text"] == "Usage")
        ids = {"usage": usage.id, "list": first(m, "list").id, "table": first(m, "table").id, "notes": notes.id}
        r = apply_edit(m, {"op": "move_section", "node": notes.id, "index": usage.index})
        self.assertLess(r.source.index("## Notes"), r.source.index("## Usage"))
        for name, ident in ids.items():
            self.assertIn(ident, r.model.nodes, name)
        self.assertEqual(r.model.nodes[ids["notes"]].meta["text"], "Notes")
        self.assertEqual(r.model.nodes[ids["usage"]].meta["text"], "Usage")
        self.assertEqual(r.model.nodes[ids["table"]].kind, "table")
        check_model(self, r.model, "markdown")
        with self.assertRaises(EditError):
            apply_edit(m, {"op": "move_section", "node": usage.id, "index": usage.index + 2})


class Embedded(unittest.TestCase):
    def test_embedded(self):
        with self.subTest("json in a code block and yaml front matter are edited structurally"):
            m = load()
            obj = first(m, "object")
            r = apply_edit(m, {"op": "insert", "parent": obj.id, "key": "b", "value": {"json": [1, 2]}})
            self.assertIn('```json\n{"a": 1, "b": [1, 2]}\n```', r.source)
            self.assertEqual(r.model.nodes[r.select].key if r.select else None, "b")
            mapping = first(m, "mapping")
            r = apply_edit(m, {"op": "replace", "node": mapping.children[0], "value": {"type": "string", "value": "New"}})
            self.assertTrue(r.source.startswith("---\ntitle: New\n---\n"))
            a = m.resolve("/2/0") if False else None
            r = apply_edit(m, {"op": "remove", "node": first(m, "number").id})
            self.assertIn("{}", r.source)
        with self.subTest("invalid embedded result is refused"):
            m = load()
            with self.assertRaises(EditError):
                apply_edit(m, {"op": "replace", "node": first(m, "number").id, "value": {"raw": "{bad"}})


class Refusals(unittest.TestCase):
    def test_refusals(self):
        m = load()
        for op in ({"op": "remove", "node": m.root},
                   {"op": "insert", "parent": first(m, "paragraph").id, "value": "x"},
                   {"op": "rename", "node": first(m, "paragraph").id, "key": "x"},
                   {"op": "toggle_task", "node": first(m, "paragraph").id},
                   {"op": "bogus"}):
            with self.assertRaises(EditError, msg=str(op)):
                apply_edit(m, op)


# -- random block-level edits against an oracle list of block texts ---------------------------------------------------------------------
class RandomEdits(unittest.TestCase):
    def run_seed(self, seed: int) -> int:
        rng = random.Random(seed)
        oracle = ["# Top", "Intro paragraph.", "## A", "- one\n- two", "text a", "## B", "> quote", "last"]
        model = load("\n\n".join(oracle) + "\n")
        done = 0
        for step in range(20):
            kind = rng.choice(["insert", "remove", "duplicate", "move", "rename", "shift", "replace"])
            n = len(oracle)
            i = rng.randrange(n) if n else 0
            new = list(oracle)
            root = model.nodes[model.root]
            if kind == "insert":
                at = rng.randint(0, n)
                text = rng.choice(["fresh words", "### H3", "```\ncode\n```", "- a\n- b", "***"])
                op = {"op": "insert", "parent": model.root, "index": at, "value": {"markdown": text}}
                new.insert(at, text)
            elif not n:
                continue
            elif kind == "remove":
                op = {"op": "remove", "node": root.children[i]}
                del new[i]
            elif kind == "duplicate":
                op = {"op": "duplicate", "node": root.children[i]}
                new.insert(i + 1, new[i])
            elif kind == "move":
                at = rng.randint(0, n)
                op = {"op": "move", "node": root.children[i], "parent": model.root, "index": at}
                text = new.pop(i)
                new.insert(at - 1 if at > i else at, text)
            elif kind == "rename" and oracle[i].startswith("#"):
                op = {"op": "rename", "node": root.children[i], "key": "Renamed"}
                new[i] = oracle[i].split(" ", 1)[0] + " Renamed"
            elif kind == "shift" and oracle[i].startswith("#"):
                level = len(oracle[i].split(" ", 1)[0])
                if not 1 <= level + 1 <= 6:
                    continue
                op = {"op": "shift_heading", "node": root.children[i], "delta": 1, "section": False}
                new[i] = "#" + oracle[i]
            elif kind == "replace":
                op = {"op": "replace", "node": root.children[i], "value": {"markdown": "replaced"}}
                new[i] = "replaced"
            else:
                continue
            try:
                result = apply_edit(model, op)
            except EditError as exc:
                self.fail(f"seed {seed} step {step} {op}: {exc}\n{model.source!r}")
            self.assertEqual(norm(blocks(result.model)), norm(new), f"seed {seed} step {step} {op}\n{model.source!r}\n{result.source!r}")
            model, oracle = result.model, new
            check_model(self, model, "markdown")
            done += 1
        return done

    def test_many_sequences(self):
        self.assertGreater(sum(self.run_seed(s) for s in range(60)), 500)


if __name__ == "__main__":
    unittest.main()
