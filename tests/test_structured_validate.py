"""Validation: the independent JSON Schema Test Suite run through Writer's own pipeline (JSON text -> structure model -> plain data -> validator),
remote-reference refusal, ReDoS screening, inference, and diagnostics located in the source."""
from __future__ import annotations

import json
import unittest
from decimal import Decimal
from pathlib import Path

from applications.slai_writer.structured import parse
from applications.slai_writer.structured.validate import SchemaInfo, _exact_float as exact, _unsafe_regex, infer_schema, validate

SUITE = Path(__file__).parent / "fixtures" / "conformance" / "jsonschema" / "tests"
DIALECT = 2020          # the draft under test (the suite names releases by year)


def compatible(spec: str | None, version: int = DIALECT) -> bool:
    """The suite's own compatibility algorithm (validation/README.md, 'Compatibility matching')."""
    if not spec:
        return True
    ok = True
    for term in spec.split(","):
        term = term.strip()
        if term.startswith("<="):
            op, v = "<=", int(term[2:])
        elif term.startswith("="):
            op, v = "=", int(term[1:])
        else:
            op, v = "", int(term)
        ok = version >= v if op == "" else version <= v if op == "<=" else version == v
        if version <= v:
            break
    return ok


def dumps(value) -> str:
    """JSON text for suite data loaded with Decimal numbers, keeping every number exactly as the suite wrote it."""
    from decimal import Decimal
    if isinstance(value, Decimal):
        return format(value, "f") if value.as_tuple().exponent > -1000 and abs(value) < Decimal(10) ** 60 else str(value)
    if isinstance(value, dict):
        return "{" + ",".join(json.dumps(k) + ":" + dumps(v) for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ",".join(dumps(v) for v in value) + "]"
    return json.dumps(value)


def run_case(case: dict) -> list[str]:
    """Failures of one suite test case, as strings. The instance goes through Writer's JSON adapter, the schema through ``validate``."""
    fails: list[str] = []
    external = {uri: json.loads(dumps(contents), parse_float=exact) for uri, contents in (case.get("externalSchemas") or {}).items()}
    for test in case["tests"]:
        model = parse(dumps(test["data"]), "json").model
        result = validate(model, SchemaInfo("authoritative", dumps(case["schema"]), "suite"), schemas=external)
        if not result.checked:
            fails.append(f"{case['description']} / {test['description']}: not checked: {result.diagnostics[0].code} {result.diagnostics[0].message[:90]}")
            continue
        if result.valid != test["valid"]:
            fails.append(f"{case['description']} / {test['description']}: expected valid={test['valid']}")
    return fails


def load_cases(folder: Path):
    for path in sorted(folder.glob("*.json")):
        for case in json.loads(path.read_text(encoding="utf-8"), parse_float=Decimal)["tests"]:
            yield path.name, case


# Cases the Python library cannot pass, pinned so that a regression *and* an improvement both show up as a test failure.
KNOWN_UNSUPPORTED = {
    ("pattern.json", "pattern with Unicode property escape requires unicode mode"):
        "ECMA-262 \\p{...} escapes: Python's re module does not implement them, so jsonschema rejects the regex",
    ("pattern.json", "pattern with Unicode property escape"): "same",
    ("patternProperties.json", "patternProperties with Unicode property escape"): "same",
    ("vocabulary.json", "schema that uses custom metaschema with no validation vocabulary"):
        "jsonschema does not switch vocabularies off for a custom meta-schema",
}


class SuiteConformance(unittest.TestCase):
    """The required (non-optional) tests applicable to Draft 2020-12. Cases tagged format-assertion need optional format libraries and
    are not run (2020-12 treats ``format`` as an annotation); counts are asserted so nothing disappears silently."""

    def test_required_suite_for_2020_12(self):
        failed, ran, skipped, tests = set(), 0, {}, 0
        for name, case in load_cases(SUITE):
            if not compatible(case.get("compatibility")):
                skipped["compatibility"] = skipped.get("compatibility", 0) + 1
                continue
            if "format-assertion" in (case.get("tags") or []):
                skipped["format-assertion"] = skipped.get("format-assertion", 0) + 1
                continue
            ran += 1
            tests += len(case["tests"])
            if run_case(case):
                failed.add((name, case["description"]))
        self.assertGreater(ran, 380)
        self.assertEqual(failed, set(KNOWN_UNSUPPORTED), f"ran {ran} cases / {tests} tests; skipped {skipped}")

    def test_optional_cases_that_do_not_depend_on_the_regex_engine(self):
        """Optional files whose behaviour is not engine specific: they must all pass."""
        failed = []
        for path in sorted((SUITE / "optional").glob("*.json")):
            if path.name in ("ecmascript-regex.json", "non-bmp-regex.json", "format-assertion.json", "format-regex.json", "float-overflow.json",
                             "format-time.json", "content.json", "cross-draft.json", "dependencies-compatibility.json"):
                continue
            for case in json.loads(path.read_text(encoding="utf-8"), parse_float=Decimal)["tests"]:
                if compatible(case.get("compatibility")) and "format-assertion" not in (case.get("tags") or []):
                    failed += [f"{path.name}: {f}" for f in run_case(case)]
        self.assertEqual(failed, [])


class Behaviour(unittest.TestCase):
    SCHEMA = {"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}, "age": {"type": "integer", "minimum": 0}},
              "additionalProperties": False}

    def test_behaviour(self):
        with self.subTest("json errors are located at the offending value"):
            src = '{\n  "name": 5,\n  "age": -1,\n  "x": true\n}'
            result = validate(parse(src, "json").model, self.SCHEMA)
            by_code = {d.code: d for d in result.diagnostics}
            self.assertEqual(src[by_code["schema.type"].start:by_code["schema.type"].end], '"name"')
            self.assertEqual(by_code["schema.type"].line, 2)
            self.assertEqual(by_code["schema.minimum"].line, 3)
            self.assertEqual(by_code["schema.type"].path, "/name")
            self.assertEqual({d.kind for d in result.diagnostics}, {"schema"})
            self.assertFalse(result.valid)
        with self.subTest("yaml documents and aliases"):
            text = "name: A\nage: &a 3\nother: *a\n"
            self.assertTrue(validate(parse(text, "yaml").model, {"type": "object", "properties": {"other": {"type": "integer"}}}).valid)
            bad = validate(parse("name: A\nage: -1\n", "yaml").model, self.SCHEMA)
            self.assertEqual([(d.code, d.line) for d in bad.diagnostics], [("schema.minimum", 2)])
            multi = validate(parse("name: A\n---\nname: 5\n", "yaml").model, self.SCHEMA)
            self.assertEqual([(d.code, d.line) for d in multi.diagnostics], [("schema.type", 3)])
        with self.subTest("invalid schema and non json schema text"):
            model = parse("{}", "json").model
            self.assertEqual(validate(model, {"type": "nonsense"}).diagnostics[0].code, "schema.invalid")
            self.assertEqual(validate(model, "{not json").diagnostics[0].code, "schema.not_json")
            self.assertEqual(validate(model, 5).diagnostics[0].code, "schema.invalid")
        with self.subTest("dangerous patterns are screened"):
            for pattern in ("(a+)+$", "(x+x+)+y", "(.*)*", "(a|ab)*c" if False else "(.+)+z"):
                self.assertIsNotNone(_unsafe_regex(pattern), pattern)
            for pattern in ("^[a-z]+$", "^(\\d{3})-(\\d{4})$", "(ab)*c", "^\\w+@\\w+\\.com$"):
                self.assertIsNone(_unsafe_regex(pattern), pattern)
            result = validate(parse('{"s": "aaaaaaaaaaaaaaaaaaaaaaaaaaaa!"}', "json").model, {"properties": {"s": {"pattern": "^(a+)+$"}}})
            self.assertFalse(result.checked)
            self.assertEqual(result.diagnostics[0].code, "schema.unsafe_pattern")
        with self.subTest("limits bound the number of diagnostics"):
            from applications.slai_writer.structured.model import Limits
            model = parse("[" + ",".join(["1"] * 500) + "]", "json").model
            result = validate(model, {"items": {"type": "string"}}, limits=Limits(max_diagnostics=25))
            self.assertEqual(len(result.diagnostics), 25)
        with self.subTest("dates and non json scalars become plain data"):
            model = parse("when: 2024-05-01\nraw: !!binary aGk=\nkeys:\n  1: a\n", "yaml").model
            schema = {"type": "object", "properties": {"when": {"type": "string"}, "raw": {"type": "string"}, "keys": {"type": "object"}}}
            self.assertTrue(validate(model, schema).valid)

    def test_markdown_front_matter_and_code_blocks(self):
        src = '---\nname: 5\n---\n# T\n\n```json\n{"name": "ok"}\n```\n'
        model = parse(src, "markdown").model
        self.assertEqual([d.code for d in validate(model, self.SCHEMA).diagnostics], ["schema.type"])
        code = next(n for n in model.walk() if n.kind == "code")
        self.assertTrue(validate(model, self.SCHEMA, scope=code).valid)
        self.assertEqual(validate(parse("# only text\n", "markdown").model, self.SCHEMA).diagnostics[0].code, "schema.skipped")

    def test_remote_references_are_refused_never_fetched(self):
        import urllib.request
        calls = []
        original = urllib.request.urlopen
        urllib.request.urlopen = lambda *a, **k: calls.append(a) or original(*a, **k)     # type: ignore[assignment]
        try:
            result = validate(parse("{}", "json").model, {"$ref": "https://example.com/schemas/person.json"})
        finally:
            urllib.request.urlopen = original
        self.assertEqual(calls, [])
        self.assertFalse(result.checked)
        self.assertEqual(result.diagnostics[0].code, "schema.remote_ref")
        local = validate(parse('{"a": 1}', "json").model, {"$ref": "https://example.com/p.json"},
                         schemas={"https://example.com/p.json": {"type": "object", "required": ["b"]}})
        self.assertEqual(local.diagnostics[0].code, "schema.required")

    def test_yaml_with_recursive_aliases_is_not_materialised(self):
        model = parse("a: &x [*x]\n", "yaml").model
        result = validate(model, {"type": "object"})
        self.assertFalse(result.checked)
        self.assertEqual(result.diagnostics[0].code, "schema.skipped")


class Inference(unittest.TestCase):
    def test_inferred_schemas_are_labelled_and_never_authoritative(self):
        model = parse('[{"id": 1, "name": "a", "at": "2024-01-02"}, {"id": 2, "name": null, "extra": [1]}]', "json").model
        info = infer_schema(model)
        self.assertEqual(info.kind, "inferred")
        self.assertEqual(info.schema["x-slai-provenance"], {"kind": "inferred"})
        item = info.schema["items"]
        self.assertEqual(item["required"], ["id", "name"])
        self.assertEqual(set(item["properties"]["name"]["type"]), {"string", "null"})
        self.assertEqual(item["properties"]["id"], {"type": "integer"})
        self.assertIn("extra", item["properties"])
        self.assertTrue(validate(model, info).valid)                          # the document always satisfies its own inference
        other = parse('[{"id": "x"}]', "json").model
        drift = validate(other, info)
        self.assertTrue(drift.diagnostics)
        self.assertEqual({d.severity for d in drift.diagnostics}, {"info"})
        self.assertEqual({d.kind for d in drift.diagnostics}, {"inferred"})
        self.assertTrue(all(d.code.startswith("inferred.") for d in drift.diagnostics))
        self.assertTrue(drift.valid)                                          # never a hard failure

    def test_inference_for_yaml_and_markdown_data(self):
        self.assertEqual(infer_schema(parse("a: 1\nb: [x, y]\n", "yaml").model).schema["properties"]["b"], {"type": "array", "items": {"type": "string"}})
        md = parse("---\ntitle: T\ntags: [a]\n---\n# H\n", "markdown").model
        self.assertIn("tags", infer_schema(md).schema["properties"])

    def test_the_inferred_schema_is_itself_a_valid_2020_12_schema(self):
        from jsonschema import Draft202012Validator
        for text, fmt in (('{"a": [1, "x", null, {"b": 1.5}]}', "json"), ("- a: 1\n- a: x\n  b: [1]\n", "yaml")):
            Draft202012Validator.check_schema(infer_schema(parse(text, fmt).model).schema)


if __name__ == "__main__":
    unittest.main()
