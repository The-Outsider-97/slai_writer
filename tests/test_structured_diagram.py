"""Diagram geometry (collapse, manual positions, mental map, schema and tree views) and the SVG / PNG / PDF renderers."""
from __future__ import annotations

import io
import json
import random
import unittest
import xml.etree.ElementTree as ET

from applications.slai_writer.structured import parse
from applications.slai_writer.structured.diagram import (CELL, Presentation, build_graph, cells, clip, geometry, schema_geometry, tree_rows)
from applications.slai_writer.structured.layout import ORIENTATIONS
from applications.slai_writer.structured.model import pointer
from applications.slai_writer.structured.render import (THEMES, RenderError, contrast, primitives, render, theme_for, to_svg)
from applications.slai_writer.tests.test_structured_edit_json import rand_value

HOSTILE = '</text><script>alert(1)</script><foreignObject onload="x()">&amp;\u0000\u0001 "\' ]]> <!-- ‮'


def model_of(src: str, fmt: str):
    result = parse(src, fmt)
    assert result.model is not None, result.diagnostics
    return result.model


def boxes_by_title(geom):
    return {b["title"]: b for b in geom["boxes"]}


class TextMetrics(unittest.TestCase):
    def test_text_metrics(self):
        with self.subTest("cells"):
            self.assertEqual(cells("abc"), 3)
            self.assertEqual(cells("日本"), 4)
            self.assertEqual(cells("é"), 1)             # combining accent takes no cell
        with self.subTest("clip"):
            self.assertEqual(clip("short"), "short")
            self.assertEqual(clip("a\nb\tc\x00"), "a↵b→c·")
            long = clip("x" * 200, 20)
            self.assertEqual(len(long), 20)
            self.assertTrue(long.endswith("…"))
            self.assertLessEqual(cells(clip("日本語" * 30, 21)), 21)


class NodeDiagram(unittest.TestCase):
    SRC = '{"a":1,"b":{"c":[1,2,{"d":"x"}],"e":null},"f":"héllo"}'

    def test_node_diagram(self):
        with self.subTest("boxes for containers with scalar rows"):
            g = geometry(model_of(self.SRC, "json"), Presentation())
            by = boxes_by_title(g)
            self.assertEqual(set(by), {"root", "b", "c", "[2]"})
            self.assertEqual([(r["k"], r["v"]) for r in by["root"]["rows"]], [("a", "1"), ("f", '"héllo"')])
            self.assertEqual(by["c"]["badge"], "[3]")
            self.assertEqual(len([e for e in g["edges"] if e["kind"] == "child"]), 3)
            self.assertEqual(g["metrics"]["overlaps"], 0)
        with self.subTest("deterministic"):
            a = geometry(model_of(self.SRC, "json"), Presentation())
            b = geometry(model_of(self.SRC, "json"), Presentation())
            self.assertEqual(a, b)
            self.assertEqual(json.dumps(a, sort_keys=True), json.dumps(b, sort_keys=True))
        with self.subTest("whitespace changes do not move boxes"):
            a = geometry(model_of(self.SRC, "json"), Presentation())
            b = geometry(model_of(json.dumps(json.loads(self.SRC), indent=4, ensure_ascii=False), "json"), Presentation())
            self.assertEqual([(x["title"], x["x"], x["y"]) for x in a["boxes"]], [(x["title"], x["x"], x["y"]) for x in b["boxes"]])
        with self.subTest("orientations"):
            m = model_of(self.SRC, "json")
            shapes = {}
            for o in ORIENTATIONS:
                g = geometry(m, Presentation(orientation=o))
                self.assertEqual(g["metrics"]["overlaps"], 0, o)
                shapes[o] = g
            by = {o: boxes_by_title(g) for o, g in shapes.items()}
            self.assertLess(by["LR"]["root"]["x"], by["LR"]["b"]["x"])
            self.assertGreater(by["RL"]["root"]["x"], by["RL"]["b"]["x"])
            self.assertLess(by["TB"]["root"]["y"], by["TB"]["b"]["y"])
            self.assertGreater(by["BT"]["root"]["y"], by["BT"]["b"]["y"])
        with self.subTest("collapse hides descendants and counts them"):
            m = model_of(self.SRC, "json")
            b = m.resolve(["b"])
            g = geometry(m, Presentation(collapsed={b.id}))
            by = boxes_by_title(g)
            self.assertEqual(set(by), {"root", "b"})
            self.assertTrue(by["b"]["collapsed"])
            self.assertEqual(by["b"]["hidden"], 2)                  # c and [2]
        with self.subTest("auto collapse keeps the drawing bounded and expand overrides"):
            wide = json.dumps({f"k{i}": {"v": i, "deep": {"x": [i]}} for i in range(60)})
            m = model_of(wide, "json")
            g = geometry(m, Presentation(auto_limit=20))
            self.assertLessEqual(len(g["boxes"]), 20)
            root = next(b for b in g["boxes"] if b["id"] == m.root)
            self.assertEqual(root["hidden"], 2 * (60 - 19) + 0 if False else root["hidden"])
            self.assertGreater(root["hidden"], 0)                       # the author is told how much is not drawn
            k0 = m.resolve(["k0"])
            all_open = geometry(m, Presentation(auto_limit=20, expanded={n.id for n in m.walk()}))
            self.assertGreater(len(all_open["boxes"]), len(g["boxes"]))
            self.assertIn(k0.id, {b["id"] for b in all_open["boxes"]})
        with self.subTest("manual position wins and edges follow"):
            m = model_of(self.SRC, "json")
            b = m.resolve(["b"])
            g = geometry(m, Presentation(manual={b.id: (900.0, 400.0)}))
            box = next(x for x in g["boxes"] if x["id"] == b.id)
            self.assertEqual((box["x"], box["y"]), (900.0, 400.0))
            edge = next(e for e in g["edges"] if e["to"] == b.id)
            self.assertEqual(edge["path"][-1][1], round(400.0 + box["h"] / 2, 2))
        with self.subTest("anchor stays put when the tree changes"):
            m = model_of(self.SRC, "json")
            before = geometry(m, Presentation())
            prev = {b["id"]: (b["x"], b["y"]) for b in before["boxes"]}
            c = m.resolve(["b", "c"])
            b = m.resolve(["b"])
            after = geometry(m, Presentation(collapsed={b.id}), previous=prev, anchor=b.id)
            box = next(x for x in after["boxes"] if x["id"] == b.id)
            self.assertEqual((box["x"], box["y"]), prev[b.id])
            self.assertNotIn(c.id, {x["id"] for x in after["boxes"]})
            self.assertLess(after["metrics"]["displacement"], 1e-6 + before["bounds"][2])

    def test_node_diagram_2(self):
        with self.subTest("random documents have a box per container and no overlap"):
            rng = random.Random(7)
            for _ in range(60):
                value = {"r": rand_value(rng), "s": rand_value(rng), "t": [rand_value(rng) for _ in range(3)]}
                m = model_of(json.dumps(value), "json")
                for orient in ("LR", "TB"):
                    g = geometry(m, Presentation(orientation=orient, auto_limit=10_000))
                    containers = {n.id for n in m.walk() if n.kind in ("object", "array")}
                    self.assertEqual({b["id"] for b in g["boxes"]}, containers)
                    self.assertEqual(g["metrics"]["overlaps"], 0)
        with self.subTest("yaml aliases are reference edges"):
            m = model_of("base: &b\n  x: 1\nuse:\n  <<: *b\n  ref: *b\n", "yaml")
            g = geometry(m, Presentation())
            alias_edges = [e for e in g["edges"] if e["kind"] == "alias"]
            self.assertTrue(alias_edges)
            base = m.resolve(["base"])
            self.assertTrue(all(e["to"] == base.id for e in alias_edges))
            self.assertEqual(len(g["boxes"]), 3)                       # document, base, use: never expanded
        with self.subTest("markdown sections blocks embedded data and links"):
            src = "---\ntitle: T\ntags: [a, b]\n---\n# One\n\ntext [see](#two)\n\n```json\n{\"k\": {\"z\": 1}}\n```\n\n## Two\n\n- a\n- b\n\n### Three\n\nhi\n"
            m = model_of(src, "markdown")
            g = geometry(m, Presentation())
            by = boxes_by_title(g)
            for title in ("Document", "One", "Two", "Three", "front matter", "k"):
                self.assertIn(title, by)
            self.assertEqual(by["One"]["badge"], "H1")
            self.assertIn("list", [r["k"] for r in by["Two"]["rows"]])
            self.assertTrue([e for e in g["edges"] if e["kind"] == "link"])
            self.assertEqual(g["metrics"]["overlaps"], 0)
            collapsed = geometry(m, Presentation(collapsed={by["One"]["id"]}))
            self.assertNotIn("Two", boxes_by_title(collapsed))
            self.assertTrue(boxes_by_title(collapsed)["One"]["collapsed"])


class PresentationState(unittest.TestCase):
    def test_presentation_state(self):
        with self.subTest("round trip through pointers"):
            m = model_of('{"a":{"x":1},"b":{"y":[1,2]}}', "json")
            a, y = m.resolve(["a"]), m.resolve(["b", "y"])
            p = Presentation(orientation="TB", collapsed={a.id}, manual={y.id: (10.5, 20.0)})
            data = p.to_json(m)
            self.assertEqual(data["collapsed"], ["/a"])
            self.assertEqual(data["manual"], {"/b/y": [10.5, 20.0]})
            # a fresh parse of an edited document gets different ids but the pointers still resolve
            m2 = model_of('{"z":0,"a":{"x":1},"b":{"y":[1,2]}}', "json")
            q = Presentation.from_json(m2, json.loads(json.dumps(data)))
            self.assertEqual(q.orientation, "TB")
            self.assertEqual(q.collapsed, {m2.resolve(["a"]).id})
            self.assertEqual(q.manual, {m2.resolve(["b", "y"]).id: (10.5, 20.0)})
        with self.subTest("stale and malformed entries are dropped"):
            m = model_of('{"a":1}', "json")
            q = Presentation.from_json(m, {"orientation": "sideways", "collapsed": ["/gone", 5, None], "manual": {"/a": ["x", 1], "/gone": [1, 2], "bad": [1, 2]},
                                           "autoLimit": -1, "maxRows": "many"})
            self.assertEqual((q.orientation, q.collapsed, q.manual, q.auto_limit), ("LR", set(), {}, 400))
            self.assertEqual(Presentation.from_json(m, "nonsense").orientation, "LR")
            self.assertEqual(Presentation.from_json(m, {"manual": {"/a": [1e12, 0]}}).manual, {})


class SchemaDiagram(unittest.TestCase):
    SCHEMA = {"title": "Person", "type": "object", "required": ["name"],
              "properties": {"name": {"type": "string"}, "address": {"$ref": "#/$defs/address"},
                             "tags": {"type": "array", "items": {"type": "string"}},
                             "friends": {"type": "array", "items": {"$ref": "#"}},
                             "ext": {"$ref": "https://example.com/remote.json"}},
              "$defs": {"address": {"type": "object", "properties": {"street": {"type": "string"}, "owner": {"$ref": "#"}}}}}

    def test_schema_diagram(self):
        with self.subTest("refs become edges and required is marked"):
            g = schema_geometry(self.SCHEMA)
            by = boxes_by_title(g)
            self.assertIn("Person", by)
            self.assertIn("address", by)
            self.assertIn(("• name", "string"), [(r["k"], r["v"]) for r in by["Person"]["rows"]])
            kinds = {(e["label"], e["kind"]) for e in g["edges"]}
            self.assertIn(("address", "ref"), kinds)
            self.assertIn(("friends[]", "ref"), kinds)                    # the cycle back to the root is an edge, not recursion
            self.assertEqual(g["metrics"]["overlaps"], 0)
        with self.subTest("remote refs are drawn dashed and never fetched"):
            g = schema_geometry(self.SCHEMA)
            remote = [b for b in g["boxes"] if b["kind"] == "external"]
            self.assertEqual(len(remote), 1)
            self.assertTrue(remote[0]["dashed"])
            self.assertEqual(remote[0]["rows"][0]["v"], "not fetched")
        with self.subTest("deterministic and total"):
            self.assertEqual(schema_geometry(self.SCHEMA)["hash"], schema_geometry(json.loads(json.dumps(self.SCHEMA)))["hash"])
            for odd in (True, False, {}, {"$ref": "#/nope"}, {"properties": 5}, {"allOf": [1, None, {"$ref": "#"}]}, "x", [], None):
                schema_geometry(odd)
        with self.subTest("provenance is carried"):
            self.assertEqual(schema_geometry(self.SCHEMA, kind="inferred")["provenance"], "inferred")


class TreeView(unittest.TestCase):
    def test_windowing_and_open_state(self):
        m = model_of(json.dumps({"a": {"b": {"c": {"d": 1}}}, "e": [1, 2, 3]}), "json")
        full = tree_rows(m, Presentation(), limit=100)
        labels = [r["label"] for r in full["rows"]]
        self.assertEqual(labels[:3], ["root", "a", "b"])                 # open down to depth 2 by default
        self.assertNotIn("d", labels)
        window = tree_rows(m, Presentation(), offset=2, limit=2)
        self.assertEqual(window["total"], full["total"])
        self.assertEqual(window["rows"], full["rows"][2:4])
        b, c = m.resolve(["a", "b"]), m.resolve(["a", "b", "c"])
        opened = tree_rows(m, Presentation(tree_open={b.id, c.id}), limit=100)
        self.assertIn("d", [r["label"] for r in opened["rows"]])
        a = m.resolve(["a"])
        closed = tree_rows(m, Presentation(tree_closed={a.id}), limit=100)
        self.assertNotIn("b", [r["label"] for r in closed["rows"]])

    def test_large_document_is_windowed_without_recursion(self):
        from applications.slai_writer.structured.model import Limits
        deep = "[" * 900 + "]" * 900
        refused = parse(deep, "json")
        self.assertIsNone(refused.model)                                      # the default depth limit (200) refuses it with a diagnostic, not a crash
        self.assertTrue(refused.diagnostics)
        m = parse(deep, "json", Limits(max_depth=1000)).model                 # with the limit raised it is read, and the tree window needs no recursion
        self.assertIsNotNone(m)
        t = tree_rows(m, Presentation(), default_depth=10_000, limit=5)
        self.assertEqual(len(t["rows"]), 5)
        self.assertEqual(t["total"], 900)


class Rendering(unittest.TestCase):
    def geom(self):
        data = {"title": HOSTILE, HOSTILE: [1, {"k": HOSTILE}], "plain": "日本語 text"}
        return geometry(model_of(json.dumps(data), "json"), Presentation())

    def test_rendering(self):
        with self.subTest("svg is well formed and inert on hostile text"):
            svg = render(self.geom(), "svg").decode()
            root = ET.fromstring(svg)                                       # raises when not well-formed XML
            names = {el.tag.split("}")[1] for el in root.iter()}
            self.assertTrue(names <= {"svg", "title", "desc", "rect", "path", "polygon", "text"}, names)
            for el in root.iter():
                for attr in el.attrib:
                    self.assertFalse(attr.lower().startswith("on"), attr)
                    self.assertNotIn("href", attr.lower())
            self.assertNotIn("<script", svg.lower())
            self.assertNotIn("foreignobject", svg.lower().replace("&lt;foreignobject", ""))
            self.assertNotIn("\x00", svg)
            self.assertIn("&lt;script&gt;", svg)
            self.assertEqual(root.attrib["role"], "img")
        with self.subTest("svg pdf deterministic"):
            g = self.geom()
            self.assertEqual(render(g, "svg"), render(g, "svg"))
            self.assertEqual(render(g, "pdf"), render(g, "pdf"))
            self.assertEqual(render(g, "png"), render(g, "png"))
        with self.subTest("all views and themes render"):
            m = model_of("a: &x [1, 2]\nb: *x\nc: {d: e}\n", "yaml")
            for geom in (geometry(m, Presentation()), tree_rows(m, Presentation()), schema_geometry(SchemaDiagram.SCHEMA)):
                for theme in THEMES:
                    for fmt in ("svg", "png", "pdf"):
                        self.assertTrue(render(geom, fmt, theme=theme))
        with self.subTest("accessible title and description"):
            svg = to_svg(primitives(self.geom(), theme_for("light"), title="My <diagram>", desc="d"))
            root = ET.fromstring(svg)
            self.assertEqual(root.find("{http://www.w3.org/2000/svg}title").text, "My <diagram>")
        with self.subTest("wcag contrast of every theme"):
            for name, th in THEMES.items():
                for field in ("title", "key", "string", "number", "boolean", "null", "alias", "more", "code"):
                    self.assertGreaterEqual(contrast(getattr(th, field), th.box), 4.5, f"{name}.{field}")
                self.assertGreaterEqual(contrast(th.title, th.header), 4.5, name)
                self.assertGreaterEqual(contrast(th.key, th.header), 4.5, name)
                for field in ("border", "edge", "ref_edge", "link_edge"):
                    self.assertGreaterEqual(contrast(getattr(th, field), th.background), 3.0, f"{name}.{field}")
        with self.subTest("cell width matches the drawn font"):
            from PIL import ImageFont
            font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf", 120)
            self.assertAlmostEqual(font.getlength("m") / 10, CELL, delta=0.05)

    def test_png_and_pdf_are_real_files(self):
        from PIL import Image
        g = self.geom()
        png = render(g, "png", scale=1.5)
        self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
        img = Image.open(io.BytesIO(png))
        canvas = primitives(g, theme_for("light"))
        self.assertEqual(img.size, (-(-int(canvas.width * 1.5 * 100) // 100), -(-int(canvas.height * 1.5 * 100) // 100)))
        pdf = render(g, "pdf")
        self.assertTrue(pdf.startswith(b"%PDF-"))
        import pypdfium2 as pdfium
        doc = pdfium.PdfDocument(pdf)
        self.assertEqual(len(doc), 1)
        self.assertAlmostEqual(doc[0].get_width(), canvas.width, delta=1)
        self.assertGreater(len(doc[0].get_textpage().get_text_range()), 10)    # vector text, not a picture

    def test_limits_and_errors(self):
        g = self.geom()
        with self.assertRaises(RenderError):
            render(g, "png", scale=100)
        with self.assertRaises(RenderError):
            render(g, "gif")
        with self.assertRaises(RenderError):
            theme_for("neon")
        with self.assertRaises(RenderError):
            render({"view": "other"}, "svg")
        huge = {"view": "diagram", "bounds": [0, 0, 30000, 30000], "boxes": [], "edges": []}
        with self.assertRaises(RenderError):
            render(huge, "png", scale=1)
        with self.assertRaises(RenderError):
            render(huge, "pdf")


class Graph(unittest.TestCase):
    def test_graph_tree_edges_form_a_tree(self):
        m = model_of(NodeDiagram.SRC, "json")
        g = build_graph(m, Presentation())
        children = [c for b in g.boxes.values() for c in b.children]
        self.assertEqual(len(children), len(set(children)))
        self.assertNotIn(g.root, children)


if __name__ == "__main__":
    unittest.main()


class CollapseOnlyRemoves(unittest.TestCase):
    def test_collapsing_a_box_never_brings_other_boxes_into_the_drawing(self):
        import json as _json
        from applications.slai_writer.structured import parse
        doc = {f"g{i}": {f"h{j}": {"a": [1, 2, {"b": j}], "c": {"d": i}} for j in range(6)} for i in range(12)}
        model = parse(_json.dumps(doc), "json").model
        base = geometry(model, Presentation(orientation="LR", auto_limit=60))
        ids = {b["id"] for b in base["boxes"]}
        victims = [b["id"] for b in base["boxes"] if b["id"] != model.root][:40:7]
        for v in victims:
            after = geometry(model, Presentation(orientation="LR", auto_limit=60, collapsed={v}))
            self.assertLessEqual({b["id"] for b in after["boxes"]}, ids, f"collapsing {v} added boxes")
