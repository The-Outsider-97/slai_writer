"""JSON adapter: RFC 8259 conformance (independent JSONTestSuite), source ranges, duplicate keys, limits."""
from __future__ import annotations

import unittest
from pathlib import Path

from applications.slai_writer.structured.json_adapter import parse_json, to_python
from applications.slai_writer.structured.model import Limits

SUITE = Path(__file__).parent / "fixtures" / "conformance" / "jsontestsuite"


def read(path: Path) -> str | None:
    """The file as text, or None when it is not valid UTF-8 (those cases cannot even reach a text parser)."""
    try:
        return path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        return None


class Conformance(unittest.TestCase):
    def test_every_must_accept_case_parses(self):
        failures = []
        for path in sorted(SUITE.glob("y_*.json")):
            text = read(path)
            self.assertIsNotNone(text, path.name)
            if not parse_json(text).ok:
                failures.append(path.name)
        self.assertEqual(failures, [])

    def test_every_must_reject_case_is_rejected_with_a_located_error(self):
        wrong = []
        for path in sorted(SUITE.glob("n_*.json")):
            text = read(path)
            if text is None:
                continue                                    # not UTF-8: refused before parsing, by the text decoder
            result = parse_json(text)
            if result.ok:
                wrong.append(path.name)
            else:
                d = result.diagnostics[0]
                self.assertEqual(d.severity, "error", path.name)
                self.assertTrue(0 <= d.start <= len(text) and d.line >= 1 and d.column >= 1, path.name)
        self.assertEqual(wrong, [])

    def test_implementation_defined_cases_never_crash(self):
        """i_* may be accepted or rejected; either is conforming. What matters: a result, never an exception."""
        outcome = {"accepted": 0, "rejected": 0}
        for path in sorted(SUITE.glob("i_*.json")):
            text = read(path)
            if text is None:
                continue
            outcome["accepted" if parse_json(text).ok else "rejected"] += 1
        self.assertGreater(sum(outcome.values()), 20)

    def test_accepted_documents_agree_with_the_standard_library(self):
        import json
        for path in sorted(SUITE.glob("y_*.json")):
            text = read(path)
            model = parse_json(text).model
            self.assertEqual(to_python(model), json.loads(text), path.name)


class Ranges(unittest.TestCase):
    def test_spans_point_at_the_exact_source_text(self):
        src = '{ "a" : [ 1 , 2.50 , {"b":null} ] , "é\\n": "x" }'
        m = parse_json(src).model
        arr = m.resolve("/a")
        self.assertEqual(m.text(arr), '[ 1 , 2.50 , {"b":null} ]')
        self.assertEqual(m.key_text(arr), '"a"')
        self.assertEqual(m.text(m.resolve("/a/1")), "2.50")
        self.assertEqual(m.text(m.resolve("/a/2/b")), "null")
        self.assertEqual(m.resolve("/é\n").key, "é\n")

    def test_numbers_keep_their_lexeme(self):
        m = parse_json("[1.0, 1e400, 12345678901234567890, -0, 0.10]").model
        self.assertEqual([m.text(n) for n in m.walk() if n.kind == "number"], ["1.0", "1e400", "12345678901234567890", "-0", "0.10"])
        codes = {d.code for d in m.diagnostics}
        self.assertEqual(codes, {"json.number_range", "json.integer_precision"})

    def test_duplicate_keys_are_kept_and_reported(self):
        m = parse_json('{"a":1,\n"a":2}').model
        self.assertEqual([m.text(c) for c in m.child_nodes(m.nodes[m.root])], ["1", "2"])
        d = [x for x in m.diagnostics if x.code == "json.duplicate_key"]
        self.assertEqual(len(d), 1)
        self.assertEqual((d[0].line, d[0].severity), (2, "warning"))
        self.assertIn("line 1", d[0].message)

    def test_root_may_be_any_value_and_pointer_addressing_round_trips(self):
        for src in ("42", '"s"', "null", "[]", "{}", "[[],{}]"):
            self.assertTrue(parse_json(src).ok, src)
        m = parse_json('{"a/b":{"~":[10,20]}}').model
        node = m.resolve("/a~1b/~0/1")
        self.assertEqual(m.text(node), "20")
        self.assertEqual(m.pointer_of(node.id), "/a~1b/~0/1")

    def test_position_to_structure(self):
        src = '{"a":[10,20],"b":"x"}'
        m = parse_json(src).model
        self.assertEqual(m.pointer_of(m.node_at(src.index("20")).id), "/a/1")
        self.assertEqual(m.pointer_of(m.node_at(src.index('"b"') + 1).id), "/b")     # inside a key selects the member
        self.assertEqual(m.node_at(0).id, m.root)

    def test_bom_is_kept_and_reported(self):
        m = parse_json("﻿[1]").model
        self.assertEqual(m.text(m.nodes[m.root]), "[1]")
        self.assertIn("json.bom", {d.code for d in m.diagnostics})


class Limit(unittest.TestCase):
    def test_deep_nesting_is_a_diagnostic_not_a_crash(self):
        r = parse_json("[" * 1_000_000)
        self.assertFalse(r.ok)
        self.assertEqual(r.diagnostics[0].code, "limit.depth")

    def test_depth_exactly_at_the_limit_parses(self):
        self.assertTrue(parse_json("[" * 200 + "]" * 200).ok)
        self.assertFalse(parse_json("[" * 201 + "]" * 201).ok)

    def test_node_and_size_limits(self):
        self.assertEqual(parse_json("[1,2,3,4]", Limits(max_nodes=3)).diagnostics[0].code, "limit.nodes")
        self.assertEqual(parse_json("[1,2,3,4]", Limits(max_source_chars=3)).diagnostics[0].code, "limit.source_size")
        self.assertEqual(parse_json('["' + "x" * 50 + '"]', Limits(max_scalar_chars=10)).diagnostics[0].code, "limit.scalar_size")

    def test_pathological_strings_are_linear(self):
        import time
        t = time.perf_counter()
        parse_json('["' + "\\" * 4001 + 'a')          # unterminated, ambiguous-looking
        parse_json('"' + "a" * 2_000_000)
        self.assertLess(time.perf_counter() - t, 3.0)


if __name__ == "__main__":
    unittest.main()
