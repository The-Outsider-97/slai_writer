"""Markdown adapter: CommonMark 0.31.2 / GFM conformance of the parser it uses, syntax tree vs outline, ranges, embedded data, lint."""
from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

from markdown_it import MarkdownIt

from applications.slai_writer.structured.md_adapter import build_outline, parse_markdown, slugify
from applications.slai_writer.structured.model import Limits

FIX = Path(__file__).parent / "fixtures" / "conformance" / "markdown"


def normalise(html: str) -> str:
    """Rendering conventions that are not parsing: markdown-it writes style="text-align:x", <s>, and an empty <blockquote> on one line."""
    html = re.sub(r' style="text-align:(\w+)"', r' align="\1"', html)
    html = html.replace("<s>", "<del>").replace("</s>", "</del>")
    return html.replace("<blockquote></blockquote>", "<blockquote>\n</blockquote>")


class Conformance(unittest.TestCase):
    def test_conformance(self):
        with self.subTest("every commonmark 0 31 2 example renders as the spec says"):
            md = MarkdownIt("commonmark")
            examples = json.loads((FIX / "commonmark-0.31.2-examples.json").read_text(encoding="utf-8"))
            self.assertEqual(len(examples), 652)
            wrong = [e["example"] for e in examples if normalise(md.render(e["markdown"])) != e["html"]]
            self.assertEqual(wrong, [])
        with self.subTest("the gfm table and strikethrough examples"):
            md = MarkdownIt("commonmark").enable(["table", "strikethrough"])
            examples = json.loads((FIX / "gfm-extension-examples.json").read_text(encoding="utf-8"))
            self.assertEqual(len(examples), 10)
            self.assertEqual([e["example"] for e in examples if normalise(md.render(e["markdown"])) != e["html"]], [])
        # Markdown has no syntax errors: all 662 inputs parse, and no node escapes the text or overlaps a sibling.
        with self.subTest("the adapter accepts every spec example and its ranges stay inside the source"):
            examples = (json.loads((FIX / "commonmark-0.31.2-examples.json").read_text(encoding="utf-8"))
                        + json.loads((FIX / "gfm-extension-examples.json").read_text(encoding="utf-8")))
            for e in examples:
                result = parse_markdown(e["markdown"])
                self.assertTrue(result.ok, e["example"])
                m = result.model
                for node in m.nodes.values():
                    self.assertTrue(0 <= node.start <= node.end <= len(e["markdown"]), (e["example"], node.kind))
                for node in m.nodes.values():
                    kids = [m.nodes[c] for c in node.children]
                    for a, b in zip(kids, kids[1:]):
                        self.assertLessEqual(a.end, b.start, (e["example"], a.kind, b.kind))


DOC = """---
title: Doc
tags: [a, b]
---
# Title

Intro with [link](#second-part) and [bad](#nope) and `code`.

## Second part

- item one
  - [x] done task
- [ ] open task

> quote

| a | b \\| c |
|---|:-:|
| 1 | 2 |

```json
{"k": [1, 2]}
```

#### Skipped

[ref]: http://x "t"

<div>raw</div>

```yaml
a: 1
```
```
unclosed
"""


class Structure(unittest.TestCase):
    def setUp(self):
        self.m = parse_markdown(DOC).model

    def kinds(self, parent=None):
        node = self.m.nodes[parent or self.m.root]
        return [self.m.nodes[c].kind for c in node.children]

    def test_the_syntax_tree_is_the_actual_document_structure(self):
        self.assertEqual(self.kinds(), ["front_matter", "heading", "paragraph", "heading", "list", "blockquote", "table", "code", "heading",
                                        "link_definition", "html", "code", "code"])

    def test_ranges_are_line_granular_and_exclude_the_trailing_newline(self):
        m = self.m
        h = m.nodes[m.nodes[m.root].children[1]]
        self.assertEqual(m.text(h), "# Title")
        lst = next(n for n in m.nodes.values() if n.kind == "list" and n.parent == m.root)
        self.assertEqual(m.text(lst), "- item one\n  - [x] done task\n- [ ] open task")
        self.assertFalse(m.text(lst).endswith("\n"))

    def test_front_matter_is_yaml_and_expanded_in_place(self):
        fm = self.m.nodes[self.m.nodes[self.m.root].children[0]]
        self.assertEqual(fm.kind, "front_matter")
        root = self.m.nodes[fm.children[0]]
        self.assertEqual(root.kind, "mapping")
        self.assertEqual(self.m.text(self.m.nodes[root.children[0]]), "Doc")
        self.assertEqual(self.m.key_text(self.m.nodes[root.children[0]]), "title")
        self.assertTrue(self.m.meta["front_matter"])

    def test_valid_embedded_json_and_yaml_blocks_are_expanded_and_the_unclosed_fence_is_not(self):
        blocks = [n for n in self.m.nodes.values() if n.kind == "code" and n.parent == self.m.root]
        by_lang = {(n.meta or {}).get("lang"): n for n in blocks}
        self.assertEqual(by_lang["json"].meta["embedded"], "json")
        arr = self.m.nodes[self.m.nodes[by_lang["json"].children[0]].children[0]]
        self.assertEqual(self.m.text(arr), "[1, 2]")                 # offsets point into the Markdown source
        self.assertEqual(by_lang["yaml"].meta["embedded"], "yaml")
        self.assertNotIn("embedded", by_lang[""].meta)

    def test_an_invalid_embedded_block_is_a_warning_not_a_failure(self):
        r = parse_markdown("```json\n{\"a\": }\n```\n")
        self.assertTrue(r.ok)
        d = [x for x in r.diagnostics if x.code == "md.embedded_invalid"]
        self.assertEqual(len(d), 1)
        self.assertEqual(d[0].line, 2)

    def test_task_items_tables_and_links(self):
        items = [n for n in self.m.nodes.values() if n.kind == "list_item"]
        self.assertEqual([(i.meta.get("task"), i.meta.get("checked")) for i in items], [(None, None), (True, True), (True, False)])
        table = next(n for n in self.m.nodes.values() if n.kind == "table")
        self.assertEqual(table.meta["align"], ["", "center"])
        cells = [self.m.text(self.m.nodes[c]) for r in table.children for c in self.m.nodes[r].children]
        self.assertEqual(cells, ["a", "b \\| c", "1", "2"])           # an escaped pipe does not split a cell
        self.assertEqual([(e.kind, self.m.nodes[e.target].meta["slug"]) for e in self.m.edges], [("link", "second-part")])
        defn = next(n for n in self.m.nodes.values() if n.kind == "link_definition")
        self.assertEqual((defn.meta["label"], defn.meta["href"]), ("ref", "http://x"))

    def test_the_outline_is_derived_and_nests_blocks_under_headings(self):
        doc = build_outline(self.m)
        self.assertEqual([c.title for c in doc.children], ["Title"])
        second = doc.children[0].children[0]
        self.assertEqual((second.level, second.title), (2, "Second part"))
        self.assertEqual(second.children[0].title, "Skipped")
        self.assertEqual(self.m.text(self.m.nodes[doc.blocks[0]])[:3], "---")             # the front matter sits in the preamble
        # derived: the syntax tree has no sections in it
        self.assertNotIn("section", {n.kind for n in self.m.nodes.values()})
        self.assertLess(doc.children[0].start, second.start)
        self.assertGreaterEqual(doc.children[0].end, second.end)

    def test_lint_is_separate_from_syntax(self):
        diags = {d.code: d for d in self.m.diagnostics}
        self.assertEqual({d.kind for d in diags.values()}, {"lint"})
        self.assertIn("md.broken_anchor", diags)
        self.assertIn("md.heading_skip", diags)
        self.assertIn("md.unclosed_fence", diags)
        self.assertFalse(self.m.errors)

    def test_duplicate_headings_get_github_style_anchors(self):
        m = parse_markdown("# A b!\n\n## Same\n\n## Same\n\n[x](#same-1)\n").model
        self.assertEqual([n.meta["slug"] for n in m.nodes.values() if n.kind == "heading"], ["a-b", "same", "same-1"])
        self.assertEqual(len(m.edges), 1)
        self.assertEqual(slugify("Ünï cödé & more"), "ünï-cödé--more")

    def test_position_to_structure_and_pointer(self):
        m = self.m
        node = m.node_at(DOC.index('"k"'))
        self.assertEqual((node.kind, m.key_text(node)), ("array", '"k"'))
        self.assertEqual(m.node_at(DOC.index("Intro")).kind, "paragraph")


class Robustness(unittest.TestCase):
    def test_robustness(self):
        with self.subTest("every input parses"):
            for src in ("", "\n", "\r\n\r\n", "﻿# t", "#", "```", "|a|", "> " * 200 + "x", "- " * 200 + "x", "[" * 5000, "<" * 5000, "\x00"):
                self.assertTrue(parse_markdown(src).ok, repr(src[:20]))
        with self.subTest("crlf ranges"):
            m = parse_markdown("# T\r\n\r\ntext\r\n").model
            self.assertEqual([m.text(m.nodes[c]) for c in m.nodes[m.root].children], ["# T", "text"])
        with self.subTest("limits"):
            self.assertEqual(parse_markdown("a\n\n" * 50, Limits(max_nodes=10)).diagnostics[0].code, "limit.nodes")
            self.assertEqual(parse_markdown("x" * 50, Limits(max_source_chars=10)).diagnostics[0].code, "limit.source_size")
        with self.subTest("html is data never interpreted"):
            m = parse_markdown("<script>alert(1)</script>\n\ntext <img src=x onerror=alert(1)>\n").model
            self.assertEqual([m.nodes[c].kind for c in m.nodes[m.root].children], ["html", "paragraph"])
            self.assertEqual(m.nodes[m.nodes[m.root].children[0]].meta["tag"], "script")


if __name__ == "__main__":
    unittest.main()
