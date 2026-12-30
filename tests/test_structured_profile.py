"""Markdown structural profiles: distinct from lint, defined as data, validated by JSON Schema; and the combined validation report."""
from __future__ import annotations

import unittest

from applications.slai_writer.structured import parse
from applications.slai_writer.structured.md_profile import BUILTIN, check_profile, evaluate, list_profiles
from applications.slai_writer.structured.report import collect
from applications.slai_writer.structured.validate import infer_schema

ADR = """# 1. Use PostgreSQL

## Status

Accepted

## Context

We need a database.

## Decision

Use PostgreSQL.

## Consequences

Operations must run it.
"""


def md(text):
    return parse(text, "markdown").model


class Profiles(unittest.TestCase):
    def test_profiles(self):
        with self.subTest("builtin profiles are valid definitions"):
            for profile in BUILTIN.values():
                self.assertEqual(check_profile(profile), [], profile["name"])
            self.assertEqual({p["name"] for p in list_profiles()}, {"readme", "adr", "article"})
        with self.subTest("conforming adr has no findings"):
            self.assertEqual(evaluate(md(ADR), "adr"), [])
        with self.subTest("adr violations"):
            text = ADR.replace("## Status\n\nAccepted\n\n", "").replace("## Decision", "## Decision\n\n## Consequences")
            found = evaluate(md(text), "adr")
            codes = [d.code for d in found]
            self.assertIn("profile.require_heading", codes)
            self.assertTrue(all(d.kind == "profile" for d in found))
            self.assertTrue(all(d.code.startswith("profile.") for d in found))
            self.assertTrue(any("Status" in d.message for d in found))
        with self.subTest("order and single title and depth"):
            text = "# A\n\n# B\n\n## Decision\n\ntext\n\n## Context\n\ntext\n\n##### Deep\n\ntext\n"
            found = {d.code: d for d in evaluate(md(text), {"name": "t", "rules": [
                {"rule": "single_h1"}, {"rule": "heading_order", "titles": ["Context", "Decision"]}, {"rule": "max_depth", "level": 3}]})}
            self.assertEqual(set(found), {"profile.single_h1", "profile.heading_order", "profile.max_depth"})
            self.assertEqual(found["profile.single_h1"].line, 3)
            self.assertEqual(found["profile.heading_order"].line, 9)
        with self.subTest("empty section and required blocks"):
            text = "# T\n\n## Empty\n\n## Usage\n\nSome text.\n"
            found = evaluate(md(text), {"name": "t", "rules": [{"rule": "no_empty_section", "severity": "warning"},
                                                               {"rule": "require_block", "kind": "code", "under": "Usage"},
                                                               {"rule": "require_block", "kind": "table"}]})
            self.assertEqual([(d.code, d.severity) for d in found if d.code == "profile.no_empty_section"], [("profile.no_empty_section", "warning")])
            self.assertEqual(len([d for d in found if d.code == "profile.require_block"]), 2)
            ok = "# T\n\n## Usage\n\n```sh\nrun\n```\n\n| a |\n|---|\n| 1 |\n"
            self.assertEqual([d for d in evaluate(md(ok), {"name": "t", "rules": [{"rule": "require_block", "kind": "code", "under": "Usage"},
                                                                                  {"rule": "require_block", "kind": "table"}]})], [])
        with self.subTest("front matter rule uses a json schema"):
            rule = {"name": "t", "rules": [{"rule": "front_matter", "required": ["title"], "schema": {"properties": {"draft": {"type": "boolean"}}}}]}
            self.assertEqual(evaluate(md("---\ntitle: X\ndraft: false\n---\n# H\n"), rule), [])
            bad = evaluate(md("---\ndraft: 1\n---\n# H\n"), rule)
            self.assertEqual({d.kind for d in bad}, {"profile"})
            self.assertEqual(len(bad), 2)
            self.assertEqual(evaluate(md("# H\n"), rule)[0].code, "profile.front_matter")
        with self.subTest("invalid profile definitions are refused"):
            self.assertTrue(check_profile({"name": "x", "rules": [{"rule": "nope"}]}))
            self.assertTrue(check_profile({"name": "x", "rules": [{"rule": "max_depth"}]}))
            self.assertTrue(check_profile({"rules": []}))
            with self.assertRaises(ValueError):
                evaluate(md("# T\n"), {"name": "x", "rules": [{"rule": "max_depth", "level": 9}]})
            with self.assertRaises(ValueError):
                evaluate(md("# T\n"), "unknown")
            with self.assertRaises(ValueError):
                evaluate(parse("{}", "json").model, "adr")

    def test_profile_and_lint_are_independent(self):
        # lint-dirty (skipped heading level, broken anchor) but profile-clean; profile-dirty but lint-clean
        dirty = "# T\n\n### Skipped\n\ntext [x](#nowhere)\n"
        model = md(dirty)
        self.assertTrue(any(d.code.startswith("md.") for d in model.diagnostics))
        self.assertEqual(evaluate(model, {"name": "t", "rules": [{"rule": "single_h1"}]}), [])
        clean = md("# T\n\n## A\n\ntext\n")
        self.assertFalse(any(d.kind == "lint" for d in clean.diagnostics))
        self.assertTrue(evaluate(clean, "adr"))


class Report(unittest.TestCase):
    def test_report(self):
        with self.subTest("everything is reported by kind"):
            model = md("---\nname: 5\n---\n# T\n\n### Skipped\n\ntext\n")
            report = collect(model, schema={"type": "object", "properties": {"name": {"type": "string"}}}, profile="adr")
            kinds = report["by_kind"]
            self.assertIn("lint", kinds)
            self.assertIn("schema", kinds)
            self.assertIn("profile", kinds)
            order = [d["kind"] for d in report["diagnostics"]]
            self.assertEqual(order, sorted(order, key=["syntax", "structure", "interop", "lint", "schema", "profile", "inferred"].index))
            self.assertFalse(report["valid"])
            self.assertEqual(report["ran"]["profile"]["name"], "adr")
        with self.subTest("inferred drift never makes a document invalid"):
            base = parse('{"a": 1}', "json").model
            info = infer_schema(base)
            changed = parse('{"a": "x"}', "json").model
            report = collect(changed, inferred=info)
            self.assertTrue(report["valid"])
            self.assertEqual(report["by_kind"], {"inferred": 1})
            self.assertEqual(report["counts"]["info"], 1)
        with self.subTest("parser diagnostics are included"):
            model = parse('{"a": 1, "a": 2}', "json").model
            report = collect(model)
            self.assertEqual([d["code"] for d in report["diagnostics"]], ["json.duplicate_key"])
            self.assertTrue(report["valid"])                                # a duplicate key is a warning, not an error
            with self.assertRaises(ValueError):
                collect(model, profile="adr")


if __name__ == "__main__":
    unittest.main()
