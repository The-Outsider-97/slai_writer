"""Hostile input to structured data ends in a diagnostic, in bounded time: schema patterns that backtrack, very long integers, schemas
that point elsewhere, and markup inside values."""
import json
import re
import time
import unittest

from applications.slai_writer import structured_service as S
from applications.slai_writer.structured import bounded_regex


def report(schema, data):
    ext, _ = S.apply_action(S.new_ext("json", data), {"kind": "schema", "text": json.dumps(schema)})
    return S.validation_report(ext, S.load(ext))


class HostileStructuredInput(unittest.TestCase):
    def assert_stopped(self, schema, data):
        started = time.monotonic()
        found = report(schema, data)
        self.assertLess(time.monotonic() - started, bounded_regex.BUDGET_SECONDS + 3)
        self.assertFalse(found["valid"])
        self.assertIn("took too long", json.dumps(found))

    def test_hostile_structured_input(self):
        with self.subTest("a pattern that takes re minutes answers at once"):
            started = time.monotonic()                      # Python's re needs over a minute for this one at 60 characters
            self.assertFalse(report({"properties": {"a": {"pattern": "a*a*a*a*a*a*a*a*b"}}}, json.dumps({"a": "a" * 80}))["valid"])
            self.assertLess(time.monotonic() - started, bounded_regex.BUDGET_SECONDS)
        with self.subTest("an exponential pattern the screen does not recognise is stopped"):
            self.assert_stopped({"properties": {"a": {"pattern": "^(a|a)*$"}}}, json.dumps({"a": "a" * 40 + "!"}))
        with self.subTest("an exponential property pattern the screen does not recognise is stopped"):
            self.assert_stopped({"patternProperties": {"^(a|a)*$": {}}, "additionalProperties": False}, json.dumps({"a" * 40 + "!": 1}))
        with self.subTest("ordinary patterns still decide and other users of jsonschema are unchanged"):
            schema = {"properties": {"a": {"pattern": "^[a-z]+$"}}, "patternProperties": {"^x-": {"type": "string"}}, "additionalProperties": False}
            self.assertTrue(report(schema, '{"a": "word", "x-note": "n"}')["valid"])
            self.assertFalse(report(schema, '{"a": "Word1", "other": 1}')["valid"])
            self.assertIsInstance(bounded_regex._search("a+", "aaa"), re.Match)
        with self.subTest("a very long integer is kept and reported not raised"):
            for digits in (4_301, 100_000):
                for data in ('{"a": %s}' % ("9" * digits), "-" + "9" * digits):
                    loaded = S.load(S.new_ext("json", data))
                    self.assertIsNotNone(loaded.model)
                    self.assertIn("json.number_range", [d.code for d in loaded.model.diagnostics])
            self.assertFalse(report({"properties": {"a": {"type": "string"}}}, '{"a": %s}' % ("9" * 5_000))["valid"])
            for fmt in ("json", "yaml"):
                S.export_view(S.new_ext(fmt, '{"a": %s}' % ("9" * 5_000)), "svg")
        with self.subTest("schema references are never fetched or read from disk"):
            for ref in ("http://example.invalid/s.json", "file:///etc/passwd", "../../secret.json"):
                self.assertFalse(report({"$ref": ref}, "{}")["valid"], ref)
        with self.subTest("markup in values stays text in the svg export"):
            data = json.dumps({"</text><script>alert(1)</script>": '"><image href="http://example.invalid/x"/>', "u": "javascript:alert(1)"})
            svg = S.export_view(S.new_ext("json", data), "svg")[0].decode()
            self.assertEqual(re.findall(r'<script|<image|<foreignObject|\son\w+="|href="[^"#]', svg), [])


if __name__ == "__main__":
    unittest.main()
