"""The structured-data element inside Writer, against a real server: insert, edit with undo/redo, invalid sources, save and reopen, views, checks, exports,
the document exports that carry the picture, and what an AI batch can and cannot do."""
from __future__ import annotations

import io
import json
import unittest
import random
import zipfile
import xml.etree.ElementTree as ET

from .api_helpers import ApiCase
from applications.slai_writer import structured_service as SV

JSON_SRC = '{\n  "name": "Ada",\n  "tags": ["a", "b"],\n  "address": {"city": "London", "zip": "N1"},\n  "n": 12345678901234567890\n}\n'
YAML_SRC = "base: &b\n  x: 1  # keep me\nuse:\n  <<: *b\n  ref: *b\nlist:\n  - a\n  - k: v\n"
MD_SRC = "---\ntitle: T\ntags: [a, b]\n---\n# One\n\ntext [see](#two)\n\n```json\n{\"k\": {\"z\": 1}}\n```\n\n## Two\n\n- a\n- b\n"
SCHEMA = json.dumps({"type": "object", "required": ["name", "email"], "properties": {"name": {"type": "string"}, "n": {"type": "integer", "maximum": 10}}})


class Fixture(ApiCase):
    def start(self):
        state = self.new_doc("Structured", "blank")
        self.sid = state["sid"]
        self.version = state["version"]
        self.first = state["blocks"][0]["id"]
        return state

    def op(self, op, expect=200):
        status, body = self.web.api("POST", f"/api/docs/{self.sid}/ops", {"op": op, "base": self.version})
        if expect == 200:
            self.assertLess(status, 300, body)
            self.version = body["data"]["version"]
            return body["data"]
        self.assertEqual(status, expect, body)
        return body

    def insert(self, **kw):
        patch = self.op({"op": "structured_insert", "after": self.first, **kw})
        return patch["result"]["block"], patch

    def get(self, path):
        response, data = self.web.request("GET", path)
        return response, data

    def block(self, block_id):
        state = self.web.ok("GET", f"/api/docs/{self.sid}")
        return next(b for b in state["blocks"] if b["id"] == block_id), state

    def ext(self, block_id):
        return self.block(block_id)[0]["extensions"][SV.STRUCT_KEY]

    def asset(self, block_id):
        b, _ = self.block(block_id)
        response, data = self.get(f"/api/docs/{self.sid}/assets/{b['figure']['asset']}")
        self.assertEqual(response.status, 200)
        return data

    def edit(self, block_id, *actions, expect=200):
        return self.op({"op": "structured_set", "block": block_id, "actions": list(actions)}, expect)


class Insert(Fixture):
    def test_insert_json_makes_a_figure_with_source_picture_and_alt_text(self):
        self.start()
        bid, patch = self.insert(text=JSON_SRC, name="person.json", caption="The person record")
        block, state = self.block(bid)
        self.assertEqual(block["type"], "figure")
        self.assertEqual(block["text"], "The person record")                      # the ordinary figure caption
        ext = block["extensions"][SV.STRUCT_KEY]
        self.assertEqual((ext["format"], ext["view"], ext["source"]["text"]), ("json", "diagram", JSON_SRC))   # source kept exactly, big number included
        self.assertTrue(block["figure"]["alt"].startswith("Node diagram of person.json"))
        self.assertGreater(block["figure"]["width_mm"], 0)
        self.assertNotIn("height_mm", block["figure"])                           # keeps the document readable by SLDC 1.0 programs
        png = self.asset(bid)
        self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
        self.assertIn(block["figure"]["asset"], [a["id"] for a in state["assets"]])

    def test_each_format_inserts_and_is_detected(self):
        self.start()
        for src, name, fmt in ((JSON_SRC, "a.json", "json"), (YAML_SRC, "b.yml", "yaml"), (MD_SRC, "c.md", "markdown"), (JSON_SRC, None, "json"),
                               (YAML_SRC, None, "yaml"), (MD_SRC, None, "markdown")):
            bid, patch = self.insert(text=src, **({"name": name} if name else {}))
            self.assertEqual(patch["result"]["format"], fmt)
            self.assertEqual(self.ext(bid)["format"], fmt)

    def test_templates_when_no_text(self):
        self.start()
        for fmt in ("json", "yaml", "markdown"):
            bid, _ = self.insert(format=fmt)
            self.assertTrue(self.ext(bid)["source"]["text"])

    def test_refusals(self):
        self.start()
        bad = [{"text": '{"a": '}, {"text": "a: [1,", "format": "yaml"}, {"text": "x", "format": "toml"}, {"format": "nope"}, {"text": JSON_SRC, "view": "cube"},
               {"text": JSON_SRC, "theme": "neon"}, {"text": JSON_SRC, "mode": "remote"}, {"text": JSON_SRC, "name": "../etc/passwd.json"},
               {"text": JSON_SRC, "width_mm": -3}, {"text": 5}, {"text": JSON_SRC, "profile": "readme"}, {"text": "x" * 2_100_000, "format": "markdown"}]
        for spec in bad:
            body = self.op({"op": "structured_insert", "after": self.first, **spec}, expect=400)
            self.assertFalse(body["ok"], spec)
        # nothing was inserted
        self.assertEqual(len(self.web.ok("GET", f"/api/docs/{self.sid}")["blocks"]), 1)

    def test_invalid_source_is_explained_with_a_position(self):
        self.start()
        body = self.op({"op": "structured_insert", "after": self.first, "text": '{"a": 1,\n "b": }'}, expect=400)
        self.assertIn("line 2", json.dumps(body))


class Editing(Fixture):
    def test_edit_changes_only_what_it_touches_and_undo_redo_restore_source_and_picture(self):
        self.start()
        bid, _ = self.insert(text=YAML_SRC, name="c.yaml")
        before_pic, before_src = self.asset(bid), self.ext(bid)["source"]["text"]
        self.edit(bid, {"kind": "edit", "op": {"op": "replace", "path": "/base/x", "value": {"type": "number", "value": 2}}})
        after = self.ext(bid)["source"]["text"]
        self.assertEqual(after, before_src.replace("x: 1", "x: 2"))              # the comment and the layout are untouched
        self.assertNotEqual(self.asset(bid), before_pic)
        undone = self.web.ok("POST", f"/api/docs/{self.sid}/undo", {"base": self.version})
        self.version = undone["patch"]["version"]
        self.assertEqual(self.ext(bid)["source"]["text"], before_src)
        self.assertEqual(self.asset(bid), before_pic)
        redone = self.web.ok("POST", f"/api/docs/{self.sid}/redo", {"base": self.version})
        self.version = redone["patch"]["version"]
        self.assertEqual(self.ext(bid)["source"]["text"], after)

    def test_a_batch_is_one_undo_step(self):
        self.start()
        bid, _ = self.insert(text=JSON_SRC)
        ops = [{"op": "structured_set", "block": bid, "actions": [{"kind": "edit", "op": {"op": "replace", "path": "/name", "value": {"type": "string", "value": "Bob"}}}]},
               {"op": "structured_set", "block": bid, "actions": [{"kind": "edit", "op": {"op": "remove", "path": "/tags/0"}}]},
               {"op": "caption", "block": bid, "text": "Edited by suggestion"}]
        self.op({"op": "batch", "ops": ops, "label": "AI suggestion"})
        self.assertEqual(json.loads(self.ext(bid)["source"]["text"])["name"], "Bob")
        undone = self.web.ok("POST", f"/api/docs/{self.sid}/undo", {"base": self.version})
        self.version = undone["patch"]["version"]
        self.assertEqual(self.ext(bid)["source"]["text"], JSON_SRC)
        self.assertEqual(self.block(bid)[0]["text"], "")

    def test_an_edit_that_would_break_the_source_is_refused_whole(self):
        self.start()
        bid, _ = self.insert(text=JSON_SRC)
        before = self.ext(bid)
        pic = self.asset(bid)
        body = self.edit(bid, {"kind": "edit", "op": {"op": "replace", "path": "/nowhere/x", "value": {"type": "int", "value": 1}}}, expect=400)
        self.assertIn("edit.", json.dumps(body))
        self.assertEqual(self.ext(bid), before)
        self.assertEqual(self.asset(bid), pic)

    def test_invalid_text_is_kept_exactly_the_view_goes_stale_and_fixing_it_recovers(self):
        self.start()
        bid, _ = self.insert(text=JSON_SRC)
        pic = self.asset(bid)
        broken = JSON_SRC.replace('"Ada"', '"Ada"\n  "oops"')
        self.edit(bid, {"kind": "source", "text": broken})
        ext = self.ext(bid)
        self.assertEqual(ext["source"]["text"], broken)                          # the person's text, byte for byte
        self.assertEqual(ext["last_valid"], JSON_SRC)
        self.assertEqual(self.asset(bid), pic)                                   # the last valid picture stays on the page
        view = self.web.ok("GET", f"/api/docs/{self.sid}/structured/{bid}")
        self.assertTrue(view["stale"])
        self.assertFalse(view["report"]["valid"])
        self.assertEqual(view["report"]["diagnostics"][0]["kind"], "syntax")
        self.assertTrue(view["geometry"]["boxes"])                               # ... and so does the last valid diagram
        body = self.edit(bid, {"kind": "edit", "op": {"op": "remove", "path": "/n"}}, expect=400)
        self.assertIn("Fix the source first", json.dumps(body))
        self.edit(bid, {"kind": "source", "text": JSON_SRC.replace("Ada", "Eve")})
        ext = self.ext(bid)
        self.assertNotIn("last_valid", ext)
        self.assertFalse(self.web.ok("GET", f"/api/docs/{self.sid}/structured/{bid}")["stale"])
        self.assertNotEqual(self.asset(bid), pic)

    def test_requests_that_must_not_work(self):
        self.start()
        bid, _ = self.insert(text=JSON_SRC)
        for action in ({"kind": "edit", "op": {"op": "remove", "node": 3}}, {"kind": "edit", "op": {"op": "insert", "parent": 1, "value": {"raw": "1"}}},
                       {"kind": "view", "view": "hologram"}, {"kind": "theme", "theme": "x"}, {"kind": "orientation", "orientation": "up"},
                       {"kind": "move_box", "path": "/nope", "x": 1, "y": 1}, {"kind": "move_box", "path": "/address", "x": 1e9, "y": 1},
                       {"kind": "collapse", "paths": ["/zzz"], "state": "collapsed"}, {"kind": "schema", "text": "x" * 1_100_000},
                       {"kind": "profile", "profile": "readme"}, {"kind": "format", "format": "yaml"}, {"kind": "explode"}, "nonsense", {"kind": "source", "text": 5}):
            self.edit(bid, action, expect=400)
        self.assertEqual(self.ext(bid)["source"]["text"], JSON_SRC)
        status, _ = self.web.api("POST", f"/api/docs/{self.sid}/ops", {"op": {"op": "structured_set", "block": self.first, "actions": []}, "base": self.version})
        self.assertEqual(status, 400)
        status, _ = self.web.api("POST", f"/api/docs/{self.sid}/ops", {"op": {"op": "structured_set", "block": bid, "actions": []}, "base": self.version - 1})
        self.assertEqual(status, 409)

    def test_presentation_state_survives_edits_by_identity(self):
        self.start()
        bid, _ = self.insert(text=JSON_SRC)
        self.edit(bid, {"kind": "collapse", "paths": ["/address"], "state": "collapsed"}, {"kind": "move_box", "path": "/address", "x": 500, "y": 40},
                  {"kind": "orientation", "orientation": "TB"})
        pres = self.ext(bid)["presentation"]
        self.assertEqual((pres["collapsed"], pres["manual"], pres["orientation"]), (["/address"], {"/address": [500, 40]}, "TB"))
        # a new key in front shifts nothing for an object, but an array insert before the collapsed item moves its pointer: the state follows the node
        self.edit(bid, {"kind": "source", "text": '{"extra": 1,' + JSON_SRC.lstrip()[1:]})
        self.edit(bid, {"kind": "edit", "op": {"op": "rename", "path": "/address", "key": "home"}})
        pres = self.ext(bid)["presentation"]
        self.assertEqual((pres["collapsed"], list(pres["manual"])), (["/home"], ["/home"]))
        view = self.web.ok("GET", f"/api/docs/{self.sid}/structured/{bid}")
        box = next(b for b in view["geometry"]["boxes"] if b["path"] == "/home")
        self.assertEqual((box["x"], box["y"]), (500.0, 40.0))
        self.assertTrue(box["collapsed"] or box["hidden"] == 0)

    def test_figure_properties_and_caption_are_the_ordinary_ones(self):
        self.start()
        bid, _ = self.insert(text=JSON_SRC)
        self.op({"op": "caption", "block": bid, "text": "Figure caption"})
        self.op({"op": "figure_set", "block": bid, "props": {"width_mm": 90, "align": "left", "alt": "My own alt text"}})
        self.edit(bid, {"kind": "edit", "op": {"op": "replace", "path": "/name", "value": {"type": "string", "value": "Zed"}}})
        figure = self.block(bid)[0]["figure"]
        self.assertEqual((figure["width_mm"], figure["align"], figure["alt"]), (90, "left", "My own alt text"))   # a re-render keeps what the author set
        self.assertNotIn("height_mm", figure)


class Views(Fixture):
    def test_all_four_views_for_each_format(self):
        self.start()
        for src, name in ((JSON_SRC, "a.json"), (YAML_SRC, "b.yaml"), (MD_SRC, "c.md")):
            bid, _ = self.insert(text=src, name=name)
            for view in ("diagram", "tree", "schema", "source"):
                payload = self.web.ok("GET", f"/api/docs/{self.sid}/structured/{bid}?view={view}")
                self.assertEqual(payload["view"], view)
                self.assertEqual(payload["source"]["chars"], len(src))
                if view == "source":
                    self.assertEqual(payload["text"], src)
                elif view == "tree":
                    self.assertGreater(payload["tree"]["total"], 1)
                else:
                    self.assertTrue(payload["geometry"].get("boxes") or payload["geometry"].get("lines"))
            self.assertEqual(self.web.ok("GET", f"/api/docs/{self.sid}/structured/{bid}")["geometry"]["metrics"]["overlaps"], 0)

    def test_view_and_theme_are_part_of_the_element_and_change_the_picture(self):
        self.start()
        bid, _ = self.insert(text=JSON_SRC)
        diagram = self.asset(bid)
        self.edit(bid, {"kind": "view", "view": "tree"})
        self.assertEqual(self.ext(bid)["view"], "tree")
        tree = self.asset(bid)
        self.edit(bid, {"kind": "theme", "theme": "dark"})
        self.assertEqual(len({diagram, tree, self.asset(bid)}), 3)
        self.assertIn("Outline", self.block(bid)[0]["figure"]["alt"])

    def test_tree_is_windowed_and_collapse_commands_work(self):
        self.start()
        big = json.dumps({f"k{i}": {"a": i, "b": [i]} for i in range(300)})
        bid, _ = self.insert(text=big)
        window = self.web.ok("GET", f"/api/docs/{self.sid}/structured/{bid}?view=tree&offset=10&limit=5")
        self.assertEqual(len(window["tree"]["rows"]), 5)
        self.assertGreater(window["tree"]["total"], 300)
        diagram = self.web.ok("GET", f"/api/docs/{self.sid}/structured/{bid}")["geometry"]
        self.assertLessEqual(len(diagram["boxes"]), 400)                       # an automatic limit keeps a large document drawable
        self.assertTrue(any(b["hidden"] for b in diagram["boxes"]))
        self.edit(bid, {"kind": "bulk", "mode": "collapse_all"})
        collapsed = self.web.ok("GET", f"/api/docs/{self.sid}/structured/{bid}")["geometry"]
        self.assertLess(len(collapsed["boxes"]), len(diagram["boxes"]))
        self.edit(bid, {"kind": "bulk", "mode": "expand_level", "level": 1})
        self.edit(bid, {"kind": "bulk", "mode": "reset"})
        self.assertEqual(self.ext(bid)["presentation"]["collapsed"], [])

    def test_yaml_aliases_and_markdown_links_are_edges(self):
        self.start()
        y, _ = self.insert(text=YAML_SRC)
        self.assertTrue([e for e in self.web.ok("GET", f"/api/docs/{self.sid}/structured/{y}")["geometry"]["edges"] if e["kind"] == "alias"])
        m, _ = self.insert(text=MD_SRC)
        self.assertTrue([e for e in self.web.ok("GET", f"/api/docs/{self.sid}/structured/{m}")["geometry"]["edges"] if e["kind"] == "link"])


class Validation(Fixture):
    def test_authoritative_schema_errors_are_located_and_kept_apart_from_inferred(self):
        self.start()
        bid, _ = self.insert(text=JSON_SRC)
        self.edit(bid, {"kind": "schema", "text": SCHEMA, "name": "person.schema.json"}, {"kind": "inferred", "value": True})
        report = self.web.ok("GET", f"/api/docs/{self.sid}/structured/{bid}")["report"]
        kinds = {d["kind"] for d in report["diagnostics"]}
        self.assertIn("schema", kinds)
        schema_errors = [d for d in report["diagnostics"] if d["kind"] == "schema"]
        self.assertTrue(all(d["severity"] == "error" for d in schema_errors))
        self.assertTrue(any(d["code"] == "schema.required" for d in schema_errors))
        self.assertTrue(any(d["code"] == "schema.maximum" and d["path"] == "/n" for d in schema_errors))
        self.assertFalse(report["valid"])
        # the inferred schema never produces errors: it is only a summary
        sub = self.web.ok("POST", f"/api/docs/{self.sid}/structured/{bid}/check", {"schema": json.dumps({"type": "object"}), "inferred": True})
        self.assertTrue(sub["valid"])
        self.assertEqual(self.ext(bid)["schema"]["text"], SCHEMA)               # 'check' changes nothing

    def test_inferred_schema_is_labelled_and_adoptable(self):
        self.start()
        bid, _ = self.insert(text=JSON_SRC)
        got = self.web.ok("GET", f"/api/docs/{self.sid}/structured/{bid}/inferred-schema")
        self.assertEqual(got["schema"]["x-slai-provenance"], {"kind": "inferred"})
        view = self.web.ok("GET", f"/api/docs/{self.sid}/structured/{bid}?view=schema")
        self.assertEqual(view["geometry"]["provenance"], "inferred")
        self.edit(bid, {"kind": "schema", "text": got["text"], "name": "adopted.json"})
        self.assertEqual(self.web.ok("GET", f"/api/docs/{self.sid}/structured/{bid}?view=schema")["geometry"]["provenance"], "authoritative")

    def test_schema_never_fetches_remote_references(self):
        self.start()
        bid, _ = self.insert(text=JSON_SRC)
        self.edit(bid, {"kind": "schema", "text": json.dumps({"$ref": "https://example.invalid/schema.json"})})
        report = self.web.ok("GET", f"/api/docs/{self.sid}/structured/{bid}")["report"]
        self.assertTrue(any(d["code"].startswith("schema.") and d["code"] in ("schema.remote_ref", "schema.unresolvable_ref") for d in report["diagnostics"]), report)

    def test_markdown_profile_is_separate_from_lint(self):
        self.start()
        bid, _ = self.insert(text="# A\n\n# B\n\ntext\n")
        self.edit(bid, {"kind": "profile", "profile": "readme"})
        report = self.web.ok("GET", f"/api/docs/{self.sid}/structured/{bid}")["report"]
        self.assertIn("profile", report["by_kind"])
        self.assertTrue(any(d["code"] == "profile.single_h1" for d in report["diagnostics"]))
        listing = self.web.ok("GET", "/api/structured/profiles")
        self.assertEqual({p["name"] for p in listing["profiles"]}, {"readme", "adr", "article"})
        j, _ = self.insert(text=JSON_SRC)
        self.edit(j, {"kind": "profile", "profile": "readme"}, expect=400)       # profiles apply to Markdown only


class Persistence(Fixture):
    def test_save_close_reopen_keeps_source_view_state_and_picture_and_stays_editable(self):
        self.start()
        bid, _ = self.insert(text=YAML_SRC, name="c.yaml", caption="Config")
        self.edit(bid, {"kind": "collapse", "paths": ["/list"], "state": "collapsed"}, {"kind": "schema", "text": SCHEMA})
        ext, pic = self.ext(bid), self.asset(bid)
        saved = self.web.ok("POST", f"/api/docs/{self.sid}/save", {})
        self.web.ok("POST", f"/api/docs/{self.sid}/close", {})
        again = self.web.ok("POST", "/api/docs/open", {"path": saved["path"]})
        self.sid, self.version = again["sid"], again["version"]
        block = next(b for b in again["blocks"] if b["id"] == bid)
        self.assertEqual(block["extensions"][SV.STRUCT_KEY], ext)
        self.assertEqual(block["text"], "Config")
        self.assertEqual(self.asset(bid), pic)
        self.assertEqual(again["notices"], [])
        self.edit(bid, {"kind": "edit", "op": {"op": "replace", "path": "/base/x", "value": {"type": "number", "value": 9}}})
        self.assertIn("x: 9  # keep me", self.ext(bid)["source"]["text"])
        sldc = self.web.ok("POST", f"/api/docs/{self.sid}/export", {"format": "sldc", "directory": str(self.docs), "name": "copy"})
        self.assertTrue(sldc["verification"]["ok"])

    def test_orphan_pictures_do_not_travel_with_the_document(self):
        self.start()
        bid, _ = self.insert(text=JSON_SRC)
        for i in range(4):
            self.edit(bid, {"kind": "edit", "op": {"op": "replace", "path": "/name", "value": {"type": "string", "value": f"v{i}"}}})
        saved = self.web.ok("POST", f"/api/docs/{self.sid}/save", {})
        self.web.ok("POST", f"/api/docs/{self.sid}/close", {})
        again = self.web.ok("POST", "/api/docs/open", {"path": saved["path"]})
        self.assertEqual(len(again["assets"]), 1)                                # only the picture the figure uses

    def test_linked_source_keeps_a_snapshot_and_reports_local_changes(self):
        self.start()
        bid, _ = self.insert(text=JSON_SRC, name="people.json", mode="linked", uri="~/data/people.json")
        view = self.web.ok("GET", f"/api/docs/{self.sid}/structured/{bid}")
        self.assertEqual((view["source"]["mode"], view["source"]["name"], view["source"]["modified"]), ("linked", "people.json", False))
        self.edit(bid, {"kind": "edit", "op": {"op": "remove", "path": "/tags"}})
        self.assertTrue(self.web.ok("GET", f"/api/docs/{self.sid}/structured/{bid}")["source"]["modified"])
        new_file = json.dumps({"name": "From disk"}, indent=2) + "\n"
        self.edit(bid, {"kind": "relink", "text": new_file, "name": "people.json", "synced": "2026-12-09T10:00:00Z"})
        view = self.web.ok("GET", f"/api/docs/{self.sid}/structured/{bid}")
        self.assertFalse(view["source"]["modified"])
        self.assertEqual(self.ext(bid)["source"]["text"], new_file)
        self.edit(bid, {"kind": "unlink"})
        self.assertEqual(self.ext(bid)["source"]["mode"], "embedded")

    def test_the_stored_form_cannot_be_corrupted_through_other_operations(self):
        self.start()
        bid, _ = self.insert(text=JSON_SRC)
        ext = self.ext(bid)
        bad = [dict(ext, format="toml"), dict(ext, view="cube"), dict(ext, extra=1), dict(ext, version=2), dict(ext, source={"mode": "embedded", "text": 5}),
               {k: v for k, v in ext.items() if k != "source"}]
        for broken in bad:
            self.op({"op": "block_insert", "after": bid, "block": {"type": "figure", "text": "", "figure": {"asset": self.block(bid)[0]["figure"]["asset"], "alt": "x"},
                                                                   "extensions": {SV.STRUCT_KEY: broken}}}, expect=400)
        self.op({"op": "block_insert", "after": bid, "block": {"type": "paragraph", "text": "", "extensions": {SV.STRUCT_KEY: ext}}}, expect=400)
        self.assertEqual(len(self.web.ok("GET", f"/api/docs/{self.sid}")["blocks"]), 2)
        # a figure's picture cannot be swapped for another one behind the element's back
        self.op({"op": "figure_set", "block": bid, "props": {"asset": "img-0000000000000000"}}, expect=400)

    def test_a_document_that_arrives_with_a_corrupt_element_is_opened_with_a_notice(self):
        self.start()
        bid, _ = self.insert(text=JSON_SRC)
        session = self.app.sessions.get(self.sid)
        session.doc["blocks"][1]["extensions"][SV.STRUCT_KEY]["format"] = "toml"      # as a file from elsewhere might carry it
        saved = self.web.ok("POST", f"/api/docs/{self.sid}/save", {})
        self.web.ok("POST", f"/api/docs/{self.sid}/close", {})
        again = self.web.ok("POST", "/api/docs/open", {"path": saved["path"]})
        self.assertTrue([n for n in again["notices"] if "Structured data" in n])
        self.assertEqual(next(b for b in again["blocks"] if b["id"] == bid)["extensions"][SV.STRUCT_KEY]["format"], "toml")   # preserved, not repaired
        self.sid, self.version = again["sid"], again["version"]
        self.edit(bid, {"kind": "view", "view": "tree"}, expect=400)               # and not editable until it is valid again


class Exports(Fixture):
    def test_view_exports_svg_png_pdf_and_original_source(self):
        self.start()
        bid, _ = self.insert(text=YAML_SRC, name="settings.yaml")
        base = f"/api/docs/{self.sid}/structured/{bid}/export"
        response, svg = self.get(base + "?format=svg")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.getheader("Content-Type"), "image/svg+xml")
        ET.fromstring(svg)
        self.assertIn("settings-diagram.svg", response.getheader("Content-Disposition"))
        response, png = self.get(base + "?format=png&scale=2")
        self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
        response, pdf = self.get(base + "?format=pdf&view=tree&theme=print")
        self.assertTrue(pdf.startswith(b"%PDF-"))
        response, src = self.get(base + "?format=source")
        self.assertEqual(src.decode(), YAML_SRC)                                  # the original format, byte for byte
        self.assertIn("settings.yaml", response.getheader("Content-Disposition"))
        for bad in ("?format=gif", "?format=svg&view=x", "?format=svg&theme=x"):
            self.assertEqual(self.get(base + bad)[0].status, 400)

    def test_svg_export_of_hostile_text_is_inert(self):
        self.start()
        hostile = json.dumps({"</text><script>alert(1)</script>": "<foreignObject onload=x()>&amp;", "a": ["‮", "]]>"]})
        bid, _ = self.insert(text=hostile)
        response, svg = self.get(f"/api/docs/{self.sid}/structured/{bid}/export?format=svg")
        root = ET.fromstring(svg)
        self.assertFalse({el.tag.split("}")[1] for el in root.iter()} - {"svg", "title", "desc", "rect", "path", "polygon", "text"})
        self.assertNotIn(b"<script", svg)

    def test_the_picture_reaches_the_document_exports(self):
        self.start()
        bid, _ = self.insert(text=JSON_SRC, caption="Record")
        for fmt in ("docx", "html", "pdf", "odt"):
            out = self.web.ok("POST", f"/api/docs/{self.sid}/export", {"format": fmt, "directory": str(self.docs), "name": "doc-" + fmt})
            self.assertTrue(out["bytes"] > 1000, (fmt, out))
        docx = zipfile.ZipFile(self.docs / "doc-docx.docx")
        self.assertTrue([n for n in docx.namelist() if n.startswith("word/media/")])
        self.assertIn("Node diagram of", docx.read("word/document.xml").decode())     # the alt text travels

    def test_preview_of_a_file_before_inserting(self):
        self.start()
        preview = self.web.ok("POST", f"/api/docs/{self.sid}/structured/preview", {"name": "x.yaml", "text": YAML_SRC})
        self.assertEqual(preview["format"], "yaml")
        self.assertTrue(preview["geometry"]["boxes"])
        self.assertEqual(len(self.web.ok("GET", f"/api/docs/{self.sid}")["blocks"]), 1)
        status, _ = self.web.api("POST", f"/api/docs/{self.sid}/structured/preview", {"name": "x.json", "text": "{"})
        self.assertEqual(status, 200)                                             # a preview reports the error instead of failing
        status, _ = self.web.api("POST", f"/api/docs/{self.sid}/structured/preview", {"format": "toml", "text": "a=1"})
        self.assertEqual(status, 400)


class Robustness(Fixture):
    def test_random_action_sequences_keep_every_invariant(self):
        self.start()
        rng = random.Random(11)
        bid, _ = self.insert(text=JSON_SRC)
        paths = ["/name", "/tags", "/tags/0", "/address", "/address/city", "/n"]
        for step in range(40):
            kind = rng.choice(["replace", "remove", "insert", "collapse", "move", "view", "undo", "source", "bulk", "orient"])
            if kind == "undo":
                data = self.web.ok("POST", f"/api/docs/{self.sid}/undo", {"base": self.version})
                self.version = data["patch"]["version"]
            else:
                action = {
                    "replace": {"kind": "edit", "op": {"op": "replace", "path": rng.choice(paths), "value": {"json": rng.choice(["1", '"s"', "[1]", "null", '{"k": 1}'])}}},
                    "remove": {"kind": "edit", "op": {"op": "remove", "path": rng.choice(paths)}},
                    "insert": {"kind": "edit", "op": {"op": "insert", "parent_path": rng.choice(["", "/address", "/tags"]), "key": f"k{step}", "index": -1, "value": {"raw": "true"}}},
                    "collapse": {"kind": "collapse", "paths": [rng.choice(paths)], "state": rng.choice(["collapsed", "expanded", "default"])},
                    "move": {"kind": "move_box", "path": rng.choice(paths), "x": rng.randint(-50, 900), "y": rng.randint(-50, 900)},
                    "view": {"kind": "view", "view": rng.choice(list(SV.VIEWS))},
                    "source": {"kind": "source", "text": rng.choice([JSON_SRC, '{"a": [1, 2', '[]', '{"a":1}\n'])},
                    "bulk": {"kind": "bulk", "mode": rng.choice(["collapse_all", "expand_all", "reset"])},
                    "orient": {"kind": "orientation", "orientation": rng.choice(["LR", "TB", "RL", "BT"])},
                }[kind]
                status, body = self.web.api("POST", f"/api/docs/{self.sid}/ops", {"op": {"op": "structured_set", "block": bid, "actions": [action]}, "base": self.version})
                self.assertIn(status, (200, 400), (action, body))
                if status == 200:
                    self.version = body["data"]["version"]
            block, state = self.block(bid)
            ext = SV.validate_ext(block["extensions"][SV.STRUCT_KEY])
            self.assertIn(block["figure"]["asset"], [a["id"] for a in state["assets"]])
            self.assertEqual(self.asset(bid)[:4], b"\x89PNG")
            payload = self.web.ok("GET", f"/api/docs/{self.sid}/structured/{bid}?view={ext['view']}")
            self.assertEqual(payload["stale"], "last_valid" in ext)
        saved = self.web.ok("POST", f"/api/docs/{self.sid}/save", {})
        self.assertFalse(saved["dirty"])


if __name__ == "__main__":
    import unittest
    unittest.main()


class LargeDocumentPicture(unittest.TestCase):
    def test_a_large_document_still_gets_a_real_overview_picture_not_a_placeholder(self):
        rows = {f"key{i}": {"id": i, "name": f"n{i}", "tags": ["a", "b"]} for i in range(3000)}
        ext = SV.new_ext("json", json.dumps(rows, indent=1))
        png, record = SV.picture(ext)
        self.assertNotIn("error", record, record)
        self.assertTrue(png.startswith(b"\x89PNG"))
        self.assertLess(record["height"], 16384)
        geometry = SV.picture_geometry(ext)
        self.assertLessEqual(len(geometry["boxes"]), SV.PICTURE_BOXES + 1)


class NodeInfo(unittest.TestCase):
    """The node endpoint: the exact data behind a clipped box row, for editing fields and for Move up / Move down."""

    def test_node_info(self):
        with self.subTest("strings are decoded and numbers keep their text"):
            S = SV
            ext = S.new_ext("json", json.dumps({"s": 'a "q"\nline', "n": 1, "x": []}).replace('"n": 1', '"n": 1.50'))
            s = S.node_info(ext, "/s")
            self.assertEqual((s["type"], s["value"], s["editable"], s["parent_kind"]), ("string", 'a "q"\nline', True, "object"))
            n = S.node_info(ext, "/n")
            self.assertEqual((n["type"], n["value"]), ("number", "1.50"))
            self.assertEqual((n["index"], n["count"]), (1, 3))
            x = S.node_info(ext, "/x")
            self.assertTrue(x["container"] and x["type"] == "array")
        with self.subTest("long values are not clipped and huge ones are not editable here"):
            S = SV
            big = "x" * 30000
            info = S.node_info(S.new_ext("json", json.dumps({"k": big})), "/k")
            self.assertTrue(info["truncated"] and not info["editable"] and len(info["value"]) == S.NODE_TEXT_LIMIT)
            mid = "y" * 5000
            self.assertEqual(S.node_info(S.new_ext("json", json.dumps({"k": mid})), "/k")["value"], mid)
        with self.subTest("yaml scalars aliases and markdown"):
            S = SV
            y = S.new_ext("yaml", "a: 'it''s'\nb: &x 1\nc: *x\n")
            self.assertEqual(S.node_info(y, "/a")["value"], "it's")
            alias = S.node_info(y, "/c")
            self.assertEqual((alias["type"], alias["editable"]), ("alias", False))
            md = S.node_info(S.new_ext("markdown", "# T\n\ntext\n"), "")
            self.assertFalse(md["editable"])
        with self.subTest("a missing path and an invalid source say why"):
            S = SV
            with self.assertRaises(S.StructuredError) as e:
                S.node_info(S.new_ext("json", '{"a": 1}'), "/zz")
            self.assertEqual(e.exception.code, "no_such_path")
            with self.assertRaises(S.StructuredError) as e:
                S.node_info(S.new_ext("json", '{"a": 1}'), "bad")
            self.assertEqual(e.exception.code, "bad_path")
