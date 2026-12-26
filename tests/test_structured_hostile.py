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

    def test_a_pattern_that_takes_re_minutes_answers_at_once(self):
        started = time.monotonic()                      # Python's re needs over a minute for this one at 60 characters
        self.assertFalse(report({"properties": {"a": {"pattern": "a*a*a*a*a*a*a*a*b"}}}, json.dumps({"a": "a" * 80}))["valid"])
        self.assertLess(time.monotonic() - started, bounded_regex.BUDGET_SECONDS)

    def test_an_exponential_pattern_the_screen_does_not_recognise_is_stopped(self):
        self.assert_stopped({"properties": {"a": {"pattern": "^(a|a)*$"}}}, json.dumps({"a": "a" * 40 + "!"}))

    def test_an_exponential_property_pattern_the_screen_does_not_recognise_is_stopped(self):
        self.assert_stopped({"patternProperties": {"^(a|a)*$": {}}, "additionalProperties": False}, json.dumps({"a" * 40 + "!": 1}))

    def test_ordinary_patterns_still_decide_and_other_users_of_jsonschema_are_unchanged(self):
        schema = {"properties": {"a": {"pattern": "^[a-z]+$"}}, "patternProperties": {"^x-": {"type": "string"}}, "additionalProperties": False}
        self.assertTrue(report(schema, '{"a": "word", "x-note": "n"}')["valid"])
        self.assertFalse(report(schema, '{"a": "Word1", "other": 1}')["valid"])
        self.assertIsInstance(bounded_regex._search("a+", "aaa"), re.Match)

    def test_a_very_long_integer_is_kept_and_reported_not_raised(self):
        for digits in (4_301, 100_000):
            for data in ('{"a": %s}' % ("9" * digits), "-" + "9" * digits):
                loaded = S.load(S.new_ext("json", data))
                self.assertIsNotNone(loaded.model)
                self.assertIn("json.number_range", [d.code for d in loaded.model.diagnostics])
        self.assertFalse(report({"properties": {"a": {"type": "string"}}}, '{"a": %s}' % ("9" * 5_000))["valid"])
        for fmt in ("json", "yaml"):
            S.export_view(S.new_ext(fmt, '{"a": %s}' % ("9" * 5_000)), "svg")

    def test_schema_references_are_never_fetched_or_read_from_disk(self):
        for ref in ("http://example.invalid/s.json", "file:///etc/passwd", "../../secret.json"):
            self.assertFalse(report({"$ref": ref}, "{}")["valid"], ref)

    def test_markup_in_values_stays_text_in_the_svg_export(self):
        data = json.dumps({"</text><script>alert(1)</script>": '"><image href="http://example.invalid/x"/>', "u": "javascript:alert(1)"})
        svg = S.export_view(S.new_ext("json", data), "svg")[0].decode()
        self.assertEqual(re.findall(r'<script|<image|<foreignObject|\son\w+="|href="[^"#]', svg), [])


if __name__ == "__main__":
    unittest.main()
