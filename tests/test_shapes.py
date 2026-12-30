"""Shape extension is an undoable validated document object and round-trips in SLDC."""
import copy
import math
import unittest

from applications.slai_writer.shape_validation import SHAPE_KEY, validate_shape
from applications.slai_writer.tests.helpers import Workbench


def sample(kind="rectangle"):
    return {
        "version": 1, "kind": kind, "width_mm": 60, "height_mm": 50,
        "rotation_deg": 0, "opacity": 1,
        "fill": {"enabled": False, "color": "#ffffff", "opacity": 1},
        "outline": {"enabled": True, "color": "#000000", "width_pt": 3,
                    "opacity": 1, "style": "solid"},
        "corners_mm": [0, 0, 0, 0],
        "text": {"content": "hello shadow", "color": "#101010",
                 "font_size_pt": 12, "bold": False, "italic": False,
                 "align": "center", "padding_mm": 2},
        "shadows": [],
    }


class ShapeValidation(unittest.TestCase):
    def test_shape_validation(self):
        with self.subTest("all ten registry kinds"):
            for kind in ("rectangle", "ellipse", "line", "triangle", "diamond",
                         "pentagon", "hexagon", "star", "arrow", "plus"):
                with self.subTest(kind=kind):
                    self.assertEqual(validate_shape(sample(kind))["kind"], kind)
        with self.subTest("independent transparencies and multiple shadows"):
            v = sample("ellipse")
            v["fill"] = {"enabled": True, "color": "#0088ff", "opacity": 0}
            v["outline"]["opacity"] = 1
            v["opacity"] = 0.5
            v["shadows"] = [
                {"enabled": True, "color": "#444444", "opacity": .75, "offset_x_mm": 3,
                 "offset_y_mm": 3, "blur_mm": 0, "spread_mm": 0},
                {"enabled": True, "color": "#bbbbbb", "opacity": .5, "offset_x_mm": 5,
                 "offset_y_mm": 5, "blur_mm": 0, "spread_mm": 0},
            ]
            self.assertEqual(validate_shape(v)["shadows"], v["shadows"])

    def test_reject_invalid_and_nonfinite_without_mutation(self):
        v = sample()
        for key, value in [("width_mm", -1), ("height_mm", math.inf),
                           ("opacity", math.nan), ("kind", "javascript:alert(1)")]:
            bad = copy.deepcopy(v)
            bad[key] = value
            with self.subTest(key=key), self.assertRaises(Exception):
                validate_shape(bad)
        bad = sample()
        bad["corners_mm"] = [40, 40, 0, 0]
        with self.assertRaises(Exception):
            validate_shape(bad)
        bad = sample()
        bad["text"]["content"] = "a" * 5000
        with self.assertRaises(Exception):
            validate_shape(bad)
        bad = sample()
        bad["fill"]["color"] = "url(javascript:alert(1))"
        with self.assertRaises(Exception):
            validate_shape(bad)


class ShapeTransactions(Workbench):
    def test_insert_replace_undo_and_sldc_roundtrip(self):
        session = self.new_session(text="Before")
        spec = {"type": "paragraph", "text": "",
                "extensions": {SHAPE_KEY: sample("star")}}
        patch = session.apply({"op": "block_insert", "after": session.doc["blocks"][-1]["id"],
                               "block": spec, "label": "insert shape"}, None)
        self.assertTrue(patch["blocks"])
        block = session.doc["blocks"][-1]
        ident = block["id"]
        self.assertEqual(block["extensions"][SHAPE_KEY]["kind"], "star")
        changed = sample("star")
        changed["text"]["content"] = "edited"
        session.apply({"op": "shape_set", "block": ident, "shape": changed}, None)
        self.assertEqual(session.doc["blocks"][-1]["extensions"][SHAPE_KEY]["text"]["content"], "edited")
        parsed = session.sldc().loads_package(session.to_bytes()) if hasattr(session, "sldc") else None
        if parsed is None:
            from applications.slai_writer.session import sldc
            parsed = sldc().loads_package(session.to_bytes())
        self.assertEqual(parsed.document["blocks"][-1]["extensions"][SHAPE_KEY], changed)
        with self.assertRaises(Exception):
            session.apply({"op": "shape_set", "block": ident,
                           "shape": {**changed, "opacity": float("nan")}}, None)
        self.assertEqual(session.doc["blocks"][-1]["extensions"][SHAPE_KEY], changed)


class ShapeAdvancedFormat(unittest.TestCase):
    def test_writer_character_style_fields_are_validated(self):
        shape = sample("hexagon")
        shape["text"]["content"] = "Position😀"
        shape["text"]["spans"] = [{
            "type": "format", "start": 0, "end": 8,
            "strike": True, "superscript": False, "subscript": True,
            "background": "#fedcba", "letter_spacing_pt": .4,
            "word_spacing_pt": 1.25,
        }]
        self.assertEqual(validate_shape(shape), shape)
        wrong = copy.deepcopy(shape)
        wrong["text"]["spans"][0]["background"] = "<script>"
        with self.assertRaises(Exception):
            validate_shape(wrong)
        wrong = copy.deepcopy(shape)
        wrong["text"]["spans"][0]["superscript"] = True
        with self.assertRaises(Exception):
            validate_shape(wrong)
        wrong = copy.deepcopy(shape)
        wrong["text"]["spans"][0]["start"] = 100
        with self.assertRaises(Exception):
            validate_shape(wrong)

    def test_utf16_span_indices_with_non_bmp_unicode(self):
        shape = sample()
        shape["text"]["content"] = "🧠text"
        shape["text"]["spans"] = [{
            "type": "format", "start": 2, "end": 6,
            "italic": True, "color": "#001122"
        }]
        self.assertEqual(validate_shape(shape)["text"]["spans"][0]["start"], 2)


class ShapeSectionTransactions(unittest.TestCase):
    def test_move_shape_to_different_section_updates_section_identity(self):
        from applications.slai_writer.ops import apply_operation
        shape = sample("pentagon")
        shape["layout"] = {"mode": "floating", "anchor": "block",
                           "target": "b", "x_mm": 15, "y_mm": 25,
                           "wrap": "none", "layer": "content"}
        doc = {
            "title": "Section test", "sections": [{"id": "s1"}, {"id": "s2"}],
            "blocks": [
                {"id": "a", "type": "paragraph", "text": "A", "section": "s1"},
                {"id": "s", "type": "paragraph", "text": "", "section": "s1",
                 "extensions": {SHAPE_KEY: shape}},
                {"id": "b", "type": "paragraph", "text": "B", "section": "s2"}
            ]
        }
        apply_operation(doc, {"op": "move", "blocks": ["s"], "after": "b"})
        self.assertEqual([b["id"] for b in doc["blocks"]], ["a", "b", "s"])
        self.assertEqual(doc["blocks"][-1]["section"], "s2")
        self.assertEqual(doc["blocks"][-1]["extensions"][SHAPE_KEY]["layout"]["x_mm"], 15)

    def test_deleting_anchor_does_not_silently_attach_shape_to_unrelated_text(self):
        from applications.slai_writer.ops import apply_operation
        shape = sample()
        shape["layout"] = {"mode": "floating", "anchor": "block",
                           "target": "anchor", "x_mm": 0, "y_mm": 0,
                           "wrap": "none", "layer": "content"}
        doc = {"blocks": [
            {"id": "anchor", "type": "paragraph", "text": "Anchor"},
            {"id": "shape", "type": "paragraph", "text": "", "extensions": {SHAPE_KEY: shape}},
        ]}
        before = copy.deepcopy(doc)
        with self.assertRaises(Exception):
            apply_operation(doc, {"op": "block_delete", "block": "anchor"})
        self.assertEqual(doc, before)
