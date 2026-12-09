"""YAML adapter: conformance against the independent YAML Test Suite, aliases, safety, ranges, limits."""
from __future__ import annotations

import threading
import time
import unittest
import warnings
from pathlib import Path

from applications.slai_writer.structured.model import Limits
from applications.slai_writer.structured.yaml_adapter import parse_yaml

SUITE = Path(__file__).parent / "fixtures" / "conformance" / "yaml-test-suite"

# The conformance level of the YAML engine (ruamel.yaml's composer), measured against yaml-test-suite and pinned exactly. A change in
# either direction fails the test: an improvement must be recorded here, a regression must be fixed. Most gaps are tab handling and
# exotic spec examples (empty keys, indentation indicators, document-end markers); see docs/STRUCTURED_DATA.md.
VALID_REJECTED = {
    "4MUZ/00", "4MUZ/01", "4MUZ/02", "4QFQ", "5MUD", "6BCT", "6CA3", "9MMW", "9SA2", "A2M4", "BEC7", "CFD4", "DC7X", "DK95/00", "DK95/03",
    "DK95/04", "DK95/05", "DK95/07", "DWX9", "HS5T", "HWV9", "J3BT", "K3WX", "K54U", "M7A3", "MUS6/03", "NB6Z", "NJ66", "P94K", "Q5MG",
    "QT73", "R4YG", "T26H", "UT92", "UV7Q", "VJP3/01", "WZ62", "Y79Y/010"}
VALID_STRUCTURE_DIFFERS = {"HM87/01"}
INVALID_ACCEPTED = {"9C9N", "9HCY", "9JBA", "CVW2", "DK95/01", "EB22", "G5U8", "MUS6/01", "QB6E", "RHX7", "SU5Z", "U99R", "Y79Y/003", "YJV2"}
KIND = {"mapping": "MAP", "sequence": "SEQ", "scalar": "VAL", "alias": "ALI"}


def cases():
    for d in sorted(SUITE.iterdir()):
        if not d.is_dir():
            continue
        subs = [d] if (d / "in.yaml").exists() else [s for s in sorted(d.iterdir()) if s.is_dir() and (s / "in.yaml").exists()]
        for s in subs:
            yield s.relative_to(SUITE).as_posix(), s


def shape(model):
    """Document-order sequence of MAP/SEQ/VAL/ALI, plain keys counted as scalars: comparable to the suite's expected event stream."""
    out = []
    roots = model.nodes[model.root].children if model.nodes[model.root].kind == "stream" else [model.root]
    stack = list(reversed(roots))
    while stack:
        ident = stack.pop()
        if ident == -1:
            out.append("VAL")
            continue
        node = model.nodes[ident]
        out.append(KIND[node.kind])
        items = []
        for c in node.children:
            child = model.nodes[c]
            key_node = (child.meta or {}).get("key_node")
            if key_node is not None:
                items.append(key_node)
            elif child.kstart >= 0 and node.kind == "mapping":
                items.append(-1)
            items.append(c)
        stack.extend(reversed(items))
    return out


def expected(path):
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        for prefix, kind in (("+SEQ", "SEQ"), ("+MAP", "MAP"), ("=VAL", "VAL"), ("=ALI", "ALI")):
            if line.startswith(prefix):
                out.append(kind)
    return out


class Conformance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        warnings.simplefilter("ignore")
        cls.rejected, cls.differs, cls.accepted_invalid = set(), set(), set()
        cls.valid = cls.invalid = 0
        for name, d in cases():
            result = parse_yaml((d / "in.yaml").read_text(encoding="utf-8", errors="replace"))
            if (d / "error").exists():
                cls.invalid += 1
                if result.ok:
                    cls.accepted_invalid.add(name)
            else:
                cls.valid += 1
                if not result.ok:
                    cls.rejected.add(name)
                elif shape(result.model) != expected(d / "test.event"):
                    cls.differs.add(name)

    def test_the_suite_is_present_and_complete(self):
        self.assertEqual((self.valid, self.invalid), (308, 94))

    def test_valid_documents_rejected_are_exactly_the_documented_gaps(self):
        self.assertEqual(self.rejected, VALID_REJECTED)

    def test_accepted_documents_have_the_structure_the_suite_expects(self):
        self.assertEqual(self.differs, VALID_STRUCTURE_DIFFERS)
        self.assertGreaterEqual(self.valid - len(self.rejected) - len(self.differs), 269)

    def test_invalid_documents_accepted_are_exactly_the_documented_gaps(self):
        self.assertEqual(self.accepted_invalid, INVALID_ACCEPTED)

    def test_every_rejection_is_located_in_the_source(self):
        for name, d in cases():
            text = (d / "in.yaml").read_text(encoding="utf-8", errors="replace")
            result = parse_yaml(text)
            if not result.ok:
                diag = result.diagnostics[0]
                self.assertEqual(diag.severity, "error", name)
                self.assertTrue(0 <= diag.start <= len(text) and diag.line >= 1 and diag.column >= 1, name)


class Aliases(unittest.TestCase):
    def test_an_alias_is_its_own_node_with_an_edge_and_the_tree_stays_a_tree(self):
        src = "base: &b {x: 1}\nuse: *b\nlist:\n  - *b\n"
        m = parse_yaml(src).model
        alias = m.resolve("/use")
        self.assertEqual((alias.kind, m.text(alias), alias.meta["name"]), ("alias", "*b", "b"))
        target = m.resolve("/base")
        self.assertEqual(target.meta["anchor"], "b")
        self.assertEqual({(e.source, e.target) for e in m.edges}, {(alias.id, target.id), (m.resolve("/list/0").id, target.id)})
        self.assertFalse(alias.children)                          # never expanded

    def test_recursive_structures_are_safe(self):
        m = parse_yaml("&a [*a, {k: *a}]").model
        self.assertEqual(len(m.edges), 2)
        self.assertIn("yaml.recursive_alias", {d.code for d in m.diagnostics})
        self.assertEqual(sum(1 for _ in m.walk()), len(m.nodes))   # the walk terminates

    def test_an_alias_bomb_is_flagged_and_costs_nothing(self):
        lines = ["a: &a [x, x, x, x, x, x, x, x, x, x]"]
        prev = "a"
        for i in range(1, 9):
            lines.append(f"{chr(97 + i)}: &{chr(97 + i)} [" + ", ".join([f"*{prev}"] * 10) + "]")
            prev = chr(97 + i)
        t = time.perf_counter()
        r = parse_yaml("\n".join(lines))
        self.assertLess(time.perf_counter() - t, 2.0)
        self.assertIn("yaml.alias_expansion", {d.code for d in r.model.diagnostics})

    def test_a_reused_anchor_is_allowed_and_noted(self):
        m = parse_yaml("a: &x 1\nb: *x\nc: &x 2\nd: *x\n").model
        self.assertIn("yaml.reused_anchor", {d.code for d in m.diagnostics})
        targets = {m.nodes[e.source].key: m.nodes[e.target] for e in m.edges}
        content = lambda n: m.source[n.meta["content_start"]:n.end]       # the span includes the &x property; the content follows it
        self.assertEqual(content(targets["b"]), "1")
        self.assertEqual(content(targets["d"]), "2")

    def test_an_anchored_or_alias_key_is_a_node_of_its_own(self):
        m = parse_yaml("&k key: 1\nother: *k\n? *k\n: 2\n").model
        key = m.resolve("/key").meta["key_node"]
        self.assertEqual(m.nodes[key].meta["role"], "key")
        self.assertIn(key, {e.target for e in m.edges})
        self.assertNotIn(key, m.nodes[m.root].children)

    def test_an_undefined_alias_is_an_error(self):
        r = parse_yaml("a: *missing")
        self.assertFalse(r.ok)
        self.assertEqual(r.diagnostics[0].code, "yaml.syntax")


class Safety(unittest.TestCase):
    def test_dangerous_tags_are_kept_as_text_and_never_executed(self):
        import os
        marker = Path(os.environ.get("TMPDIR", "/tmp")) / "slai_yaml_must_not_exist"
        marker.unlink(missing_ok=True)
        src = f"a: !!python/object/apply:os.system ['touch {marker}']\nb: !!python/name:os.system\nc: !custom\n  k: v\n"
        m = parse_yaml(src).model
        self.assertFalse(marker.exists())
        self.assertEqual(m.resolve("/a").meta["tag"], "!!python/object/apply:os.system")
        self.assertEqual([d.code for d in m.diagnostics].count("yaml.custom_tag"), 3)

    def test_depth_node_and_size_limits(self):
        deep = "[" * 500 + "]" * 500
        r = parse_yaml(deep)
        self.assertFalse(r.ok)
        self.assertEqual(r.diagnostics[0].code, "limit.depth")
        self.assertEqual(parse_yaml("[1,2,3,4,5]", Limits(max_nodes=3)).diagnostics[0].code, "limit.nodes")
        self.assertEqual(parse_yaml("x" * 100, Limits(max_source_chars=10)).diagnostics[0].code, "limit.source_size")
        self.assertEqual(parse_yaml("a: " + "x" * 100, Limits(max_scalar_chars=10)).diagnostics[0].code, "limit.scalar_size")

    def test_deeply_nested_block_mapping_is_a_diagnostic_not_a_crash(self):
        text = "".join("  " * i + f"k{i}:\n" for i in range(400)) + "  " * 400 + "x"
        r = parse_yaml(text)
        self.assertFalse(r.ok)
        self.assertEqual(r.diagnostics[0].code, "limit.depth")

    def test_parsing_is_thread_safe(self):
        errors = []

        def work(i):
            try:
                for _ in range(15):
                    m = parse_yaml(f"k{i}: [1, 2, {{a: v{i}}}]\n").model
                    assert m.resolve("/k%d/2/a" % i).key == "a"
                    assert parse_yaml("a: [").model is None
            except Exception as exc:       # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(errors, [])


class Structure(unittest.TestCase):
    def test_multiple_documents_markers_and_directives(self):
        src = "%YAML 1.2\n---\na: 1\n...\n---\n- x\n--- plain\n"
        m = parse_yaml(src).model
        self.assertEqual(m.nodes[m.root].kind, "stream")
        docs = m.meta["documents"]
        self.assertEqual([(d["explicit_start"], d["explicit_end"]) for d in docs], [(True, True), (True, False), (True, False)])
        self.assertEqual(docs[0]["version"], (1, 2))
        self.assertEqual(m.pointer_of(m.resolve("/0/a").id), "/0/a")
        self.assertEqual(m.text(m.resolve("/2")), "plain")

    def test_a_single_document_is_addressed_without_a_document_index(self):
        m = parse_yaml("a:\n  - 1\n  - 2\n").model
        self.assertEqual(m.nodes[m.root].kind, "mapping")
        self.assertEqual(m.text(m.resolve("/a/1")), "2")

    def test_an_empty_stream_is_valid(self):
        for src in ("", "# only a comment\n"):
            m = parse_yaml(src).model
            self.assertIsNotNone(m, src)
            self.assertEqual(m.nodes[m.root].children, [])

    def test_scalar_styles_and_types_are_reported_not_changed(self):
        m = parse_yaml("a: 'q'\nb: \"d\"\nc: |\n  lit\nd: >\n  fold\ne: 0o14\nf: yes\ng: ~\nh: 1.5e3\ni: !!str 12\n").model
        style = {k: m.resolve("/" + k).meta for k in "abcdefghi"}
        self.assertEqual([style[k]["style"] for k in "abcd"], ["single", "double", "literal", "folded"])
        self.assertEqual([style[k]["type"] for k in "efghi"], ["int", "str", "null", "float", "str"])   # 1.2: yes is a string

    def test_spans_cover_exactly_the_element(self):
        src = "# lead\na: &x  {p: 1}   # tail\nlist:\n  - one\n  - 'two'  \nt: |\n  body\n"
        m = parse_yaml(src).model
        self.assertEqual(m.text(m.resolve("/a")), "&x  {p: 1}")
        self.assertEqual(m.text(m.resolve("/list")), "- one\n  - 'two'")          # trailing blanks trimmed
        self.assertEqual(m.text(m.resolve("/list/1")), "'two'")
        self.assertEqual(m.key_text(m.resolve("/list/1")), "")
        self.assertEqual(m.key_text(m.resolve("/list")), "list")
        self.assertEqual(m.text(m.resolve("/t")), "|\n  body\n")

    def test_crlf_and_bom_offsets_are_character_offsets(self):
        for src in ("a: 1\r\nb: [2, 3]\r\n", "\ufeffa: 1\nb: [2, 3]\n"):
            m = parse_yaml(src).model
            self.assertEqual(m.text(m.resolve("/b")), "[2, 3]")
            self.assertEqual(m.text(m.resolve("/b/1")), "3")

    def test_duplicate_keys_complex_keys_and_merge_keys_are_reported(self):
        m = parse_yaml("a: 1\na: 2\n<<: {x: 1}\n? [c, d]\n: v\n").model
        codes = [d.code for d in m.diagnostics]
        self.assertIn("yaml.duplicate_key", codes)
        self.assertIn("yaml.merge_key", codes)
        self.assertEqual(m.resolve("/[c, d]").key, "[c, d]")

    def test_a_yaml_1_1_document_is_resolved_by_1_1_rules_and_says_so(self):
        m = parse_yaml("%YAML 1.1\n---\na: yes\n").model
        self.assertEqual(m.resolve("/a").meta["type"], "bool")
        self.assertIn("yaml.version_1_1", {d.code for d in m.diagnostics})

    def test_position_to_structure(self):
        src = "a:\n  b: [1, 22]\n"
        m = parse_yaml(src).model
        self.assertEqual(m.pointer_of(m.node_at(src.index("22")).id), "/a/b/1")


if __name__ == "__main__":
    unittest.main()
