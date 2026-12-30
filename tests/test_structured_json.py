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
    def test_conformance(self):
        with self.subTest("every must accept case parses"):
            failures = []
            for path in sorted(SUITE.glob("y_*.json")):
                text = read(path)
                self.assertIsNotNone(text, path.name)
                if not parse_json(text).ok:
                    failures.append(path.name)
            self.assertEqual(failures, [])
        with self.subTest("every must reject case is rejected with a located error"):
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
        # i_* may be accepted or rejected; either is conforming. What matters: a result, never an exception.
        with self.subTest("implementation defined cases never crash"):
            outcome = {"accepted": 0, "rejected": 0}
            for path in sorted(SUITE.glob("i_*.json")):
                text = read(path)
                if text is None:
                    continue
                outcome["accepted" if parse_json(text).ok else "rejected"] += 1
            self.assertGreater(sum(outcome.values()), 20)
        with self.subTest("accepted documents agree with the standard library"):
            import json
            for path in sorted(SUITE.glob("y_*.json")):
                text = read(path)
                model = parse_json(text).model
                self.assertEqual(to_python(model), json.loads(text), path.name)


class Ranges(unittest.TestCase):
    def test_ranges(self):
        with self.subTest("spans point at the exact source text"):
            src = '{ "a" : [ 1 , 2.50 , {"b":null} ] , "é\\n": "x" }'
            m = parse_json(src).model
            arr = m.resolve("/a")
            self.assertEqual(m.text(arr), '[ 1 , 2.50 , {"b":null} ]')
            self.assertEqual(m.key_text(arr), '"a"')
            self.assertEqual(m.text(m.resolve("/a/1")), "2.50")
            self.assertEqual(m.text(m.resolve("/a/2/b")), "null")
            self.assertEqual(m.resolve("/é\n").key, "é\n")
        with self.subTest("numbers keep their lexeme"):
            m = parse_json("[1.0, 1e400, 12345678901234567890, -0, 0.10]").model
            self.assertEqual([m.text(n) for n in m.walk() if n.kind == "number"], ["1.0", "1e400", "12345678901234567890", "-0", "0.10"])
            codes = {d.code for d in m.diagnostics}
            self.assertEqual(codes, {"json.number_range", "json.integer_precision"})
        with self.subTest("duplicate keys are kept and reported"):
            m = parse_json('{"a":1,\n"a":2}').model
            self.assertEqual([m.text(c) for c in m.child_nodes(m.nodes[m.root])], ["1", "2"])
            d = [x for x in m.diagnostics if x.code == "json.duplicate_key"]
            self.assertEqual(len(d), 1)
            self.assertEqual((d[0].line, d[0].severity), (2, "warning"))
            self.assertIn("line 1", d[0].message)
        with self.subTest("root may be any value and pointer addressing round trips"):
            for src in ("42", '"s"', "null", "[]", "{}", "[[],{}]"):
                self.assertTrue(parse_json(src).ok, src)
            m = parse_json('{"a/b":{"~":[10,20]}}').model
            node = m.resolve("/a~1b/~0/1")
            self.assertEqual(m.text(node), "20")
            self.assertEqual(m.pointer_of(node.id), "/a~1b/~0/1")
        with self.subTest("position to structure"):
            src = '{"a":[10,20],"b":"x"}'
            m = parse_json(src).model
            self.assertEqual(m.pointer_of(m.node_at(src.index("20")).id), "/a/1")
            self.assertEqual(m.pointer_of(m.node_at(src.index('"b"') + 1).id), "/b")     # inside a key selects the member
            self.assertEqual(m.node_at(0).id, m.root)
        with self.subTest("bom is kept and reported"):
            m = parse_json("﻿[1]").model
            self.assertEqual(m.text(m.nodes[m.root]), "[1]")
            self.assertIn("json.bom", {d.code for d in m.diagnostics})


class Limit(unittest.TestCase):
    def test_limit(self):
        with self.subTest("deep nesting is a diagnostic not a crash"):
            r = parse_json("[" * 1_000_000)
            self.assertFalse(r.ok)
            self.assertEqual(r.diagnostics[0].code, "limit.depth")
        with self.subTest("depth exactly at the limit parses"):
            self.assertTrue(parse_json("[" * 200 + "]" * 200).ok)
            self.assertFalse(parse_json("[" * 201 + "]" * 201).ok)
        with self.subTest("node and size limits"):
            self.assertEqual(parse_json("[1,2,3,4]", Limits(max_nodes=3)).diagnostics[0].code, "limit.nodes")
            self.assertEqual(parse_json("[1,2,3,4]", Limits(max_source_chars=3)).diagnostics[0].code, "limit.source_size")
            self.assertEqual(parse_json('["' + "x" * 50 + '"]', Limits(max_scalar_chars=10)).diagnostics[0].code, "limit.scalar_size")
        with self.subTest("pathological strings are linear"):
            import time
            t = time.perf_counter()
            parse_json('["' + "\\" * 4001 + 'a')          # unterminated, ambiguous-looking
            parse_json('"' + "a" * 2_000_000)
            self.assertLess(time.perf_counter() - t, 3.0)


if __name__ == "__main__":
    unittest.main()
