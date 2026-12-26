"""Validation: JSON Schema (Draft 2020-12 by default) through the ``jsonschema`` library, plus schema inference.

Three kinds of schema knowledge stay apart, and every diagnostic says which one it came from:

* **authoritative** schemas are given by the user (a file, an embedded schema). Violations are ``error`` diagnostics, kind ``schema``.
* **inferred** schemas are Writer's own summary of what a document looks like. They are labelled as such, and a document that departs from
  one is only an ``info`` diagnostic, kind ``inferred`` — an inference is never a rule.
* Markdown **profiles** and lint rules live in ``md_profile`` / ``md_adapter`` and use their own codes and kinds.

Schemas never cause network access: ``$ref`` and ``$dynamicRef`` resolve inside the schema, against the standard meta-schemas bundled with
``jsonschema``, or against schemas the caller passes in; anything else is reported (``schema.remote_ref``) and never fetched.
A ``pattern`` that could backtrack catastrophically (nested unbounded repeats) is refused before any data meets it (``schema.unsafe_pattern``).
"""
from __future__ import annotations

import base64
import datetime as _dt
import itertools
import json
import re
import sys
from dataclasses import dataclass, field
from typing import Any

import jsonschema
from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.validators import validator_for
from referencing import Registry, Resource
from referencing.exceptions import NoSuchResource, Unresolvable
from referencing.jsonschema import DRAFT202012
from jsonschema_specifications import REGISTRY as _SPEC_REGISTRY
from ruamel.yaml import YAML

from . import bounded_regex
from .md_adapter import embedded_span
from .model import DEFAULT_LIMITS, Diagnostic, Limits, Model, Node

DIALECT_2020_12 = "https://json-schema.org/draft/2020-12/schema"
_REF_KEYS = ("$ref", "$dynamicRef", "$recursiveRef")
_FORMATS = re.compile(r"^(?:(date)|(date-time)|(email)|(uri))$")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}\Z")
_DATETIME = re.compile(r"\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})\Z")
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+\Z")
_URI = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s]+\Z")


@dataclass(slots=True)
class SchemaInfo:
    """A schema together with where it came from. ``kind`` is 'authoritative' or 'inferred'."""

    kind: str
    schema: Any
    origin: str = ""                              # a file name, "embedded", "inferred from …"
    dialect: str = DIALECT_2020_12


@dataclass(slots=True)
class Validation:
    diagnostics: list[Diagnostic] = field(default_factory=list)
    kind: str = "authoritative"
    dialect: str = DIALECT_2020_12
    checked: bool = True                          # False when validation could not run (see the diagnostics)

    @property
    def valid(self) -> bool:
        return self.checked and not any(d.severity == "error" for d in self.diagnostics)


# -- turning a document into plain data ---------------------------------------------------------------------------------------------
def _jsonable(value: Any, depth: int = 0) -> Any:
    """Plain JSON-compatible data from what ruamel's safe loader builds (dates, binary, sets, non-string keys)."""
    seen: set[int] = set()

    def conv(v: Any, d: int) -> Any:
        if d > DEFAULT_LIMITS.max_depth:
            raise ValueError("too deep")
        if isinstance(v, dict):
            if id(v) in seen:
                raise ValueError("recursive")
            seen.add(id(v))
            out = {(k if isinstance(k, str) else json.dumps(k, default=str) if not isinstance(k, (int, float, bool)) and k is not None
                    else str(k).lower() if isinstance(k, bool) or k is None else str(k)): conv(x, d + 1) for k, x in v.items()}
            seen.discard(id(v))
            return out
        if isinstance(v, (list, tuple)):
            if id(v) in seen:
                raise ValueError("recursive")
            seen.add(id(v))
            out_l = [conv(x, d + 1) for x in v]
            seen.discard(id(v))
            return out_l
        if isinstance(v, (set, frozenset)):
            return [conv(x, d + 1) for x in sorted(v, key=repr)]
        if isinstance(v, (_dt.datetime, _dt.date)):
            return v.isoformat()
        if isinstance(v, bytes):
            return base64.b64encode(v).decode("ascii")
        return v

    return conv(value, depth)


def _exact_float(text: str) -> Any:
    from decimal import Decimal
    value = float(text)
    dec = Decimal(text)
    return dec if value in (float("inf"), float("-inf")) or Decimal(repr(value)) != dec else value


class _Skip(Exception):
    """Validation cannot run on this document; the message says why."""


def _yaml_documents(text: str) -> list[Any]:
    yaml = YAML(typ="safe", pure=True)
    try:
        return [_jsonable(d) for d in yaml.load_all(text)]
    except _Skip:
        raise
    except Exception as exc:                                   # custom tags, recursion, undefined aliases …
        raise _Skip(f"The YAML cannot be turned into plain data ({type(exc).__name__}: {str(exc).splitlines()[0][:120]}).")


def _data_and_bases(model: Model, scope: Node | None) -> list[tuple[Any, Node]]:
    """[(plain data, node it came from)] for the scope: the document (one entry per YAML document) or an embedded block of a Markdown file."""
    if model.format == "markdown":
        anchor = scope
        if anchor is None:
            anchor = next((model.nodes[c] for c in model.nodes[model.root].children if model.nodes[c].kind == "front_matter"), None)
        if anchor is None or (anchor.meta or {}).get("embedded_root") is None:
            raise _Skip("This Markdown file has no JSON or YAML block to validate. Pick a code block or the front matter.")
        sub = model.nodes[anchor.meta["embedded_root"]]                                       # type: ignore[index]
        start, end = embedded_span(model, anchor)
        text = model.source[start:end]
        if anchor.meta["embedded"] == "json":                                                  # type: ignore[index]
            try:
                return [(json.loads(text, parse_float=_exact_float), sub)]
            except ValueError as exc:
                raise _Skip(f"The embedded JSON is not valid ({exc}).")
        docs = _yaml_documents(text)
        if len(docs) != 1:
            raise _Skip("The embedded YAML must hold exactly one document.")
        return [(docs[0], sub)]
    node = scope or model.nodes[model.root]
    if model.format == "json":
        from .json_adapter import to_python
        return [(to_python(model, node, exact=True), node)]
    blocked = [d for d in model.diagnostics if d.code in ("yaml.alias_expansion", "yaml.recursive_alias")]
    if blocked:
        raise _Skip("This YAML has recursive aliases or an alias expansion too large to materialise, so it cannot be validated against a "
                    "schema (Writer never expands it).")
    docs = _yaml_documents(model.source)
    roots = [model.nodes[c] for c in model.nodes[model.root].children] if model.nodes[model.root].kind == "stream" else [model.nodes[model.root]]
    if len(docs) != len(roots):
        raise _Skip("The YAML documents could not be matched with the structure view.")
    return list(zip(docs, roots))


# -- regexes in schemas -----------------------------------------------------------------------------------------------------------------
def _unsafe_regex(pattern: str) -> str | None:
    """A reason when ``pattern`` could backtrack catastrophically: a group repeated without bound that itself repeats without bound, or a repeated
    alternation whose branches can start with the same character. A conservative screen, not a proof: patterns it accepts are not guaranteed fast."""
    if sys.version_info >= (3, 11):
        import re._constants as c                       # type: ignore[import-not-found]
        import re._parser as parser                     # type: ignore[import-not-found]
    else:                                                # Python 3.10, the minimum Writer supports
        import sre_constants as c                       # type: ignore[no-redef]
        import sre_parse as parser                      # type: ignore[no-redef]
    if len(pattern) > 500:
        return "it is longer than 500 characters"
    try:
        tree = parser.parse(pattern)
    except Exception:
        return None                                      # an invalid pattern is reported by the schema check, not here
    repeats = (c.MAX_REPEAT, c.MIN_REPEAT)

    def big(hi: int) -> bool:
        return hi >= 1000

    def children(op: Any, av: Any) -> list[Any]:
        if op in repeats:
            return [av[2]]
        if op == c.SUBPATTERN:
            return [av[3]]
        if op == c.BRANCH:
            return list(av[1])
        return []

    def has_big_repeat(seq: Any) -> bool:
        for op, av in seq:
            if op in repeats and big(av[1]):
                return True
            if any(has_big_repeat(sub) for sub in children(op, av)):
                return True
        return False

    def firsts(seq: Any) -> set[Any]:
        for op, av in seq:
            if op == c.LITERAL:
                return {("L", av)}
            if op == c.IN:
                return {("I", repr(av))}
            if op == c.ANY:
                return {("ANY",)}
            if op == c.BRANCH:
                return set().union(*(firsts(b) for b in av[1]))
            if op == c.SUBPATTERN:
                return firsts(av[3])
            if op in repeats:
                return firsts(av[2])
            return {("?", id(av))}                       # unknown start: never counts as shared
        return set()

    def branches_overlap(seq: Any) -> bool:
        for op, av in seq:
            if op == c.BRANCH:
                sets = [firsts(b) for b in av[1]]
                if any(x & y or ("ANY",) in x or ("ANY",) in y for x, y in itertools.combinations(sets, 2)):
                    return True
            for sub in children(op, av):
                if op != c.BRANCH and branches_overlap(sub):
                    return True
        return False

    def walk(seq: Any) -> str | None:
        for op, av in seq:
            if op in repeats and big(av[1]):
                if has_big_repeat(av[2]):
                    return "it repeats a group that itself repeats without bound"
                if branches_overlap(av[2]):
                    return "it repeats an alternation whose branches can start alike"
            for sub in children(op, av):
                found = walk(sub)
                if found:
                    return found
        return None

    return walk(tree)


def _scan_schema(schema: Any) -> list[tuple[str, str, str]]:
    """Patterns that could backtrack catastrophically, found before any data meets them: [(code, message, where)]."""
    problems: list[tuple[str, str, str]] = []
    stack: list[tuple[Any, str]] = [(schema, "")]
    budget = 200_000
    while stack and budget > 0:
        node, where = stack.pop()
        budget -= 1
        if isinstance(node, dict):
            for k, v in node.items():
                here = f"{where}/{k}"
                if k == "pattern" and isinstance(v, str):
                    why = _unsafe_regex(v)
                    if why:
                        problems.append(("schema.unsafe_pattern", f"The pattern {v[:40]!r} is refused because {why}.", here))
                elif k == "patternProperties" and isinstance(v, dict):
                    for pat in v:
                        why = _unsafe_regex(str(pat))
                        if why:
                            problems.append(("schema.unsafe_pattern", f"The property pattern {str(pat)[:40]!r} is refused because {why}.", here))
                if isinstance(v, (dict, list)):
                    stack.append((v, here))
        elif isinstance(node, list):
            for i, v in enumerate(node):
                if isinstance(v, (dict, list)):
                    stack.append((v, f"{where}/{i}"))
    return problems


def _no_remote(uri: str):
    raise NoSuchResource(ref=uri)


def build_registry(schemas: dict[str, Any] | None) -> Registry:
    """The bundled meta-schemas plus the caller's local schemas; any other URI is unresolvable (never fetched)."""
    reg = Registry(retrieve=_no_remote).combine(_SPEC_REGISTRY)             # type: ignore[call-arg]
    for uri, contents in (schemas or {}).items():
        reg = reg.with_resource(uri, Resource.from_contents(contents, default_specification=DRAFT202012))
    return reg


# -- diagnostics ---------------------------------------------------------------------------------------------------------------------
def _diag(model: Model, severity: str, code: str, message: str, node: Node | None, kind: str, path: str | None = None, use_key: bool = False) -> Diagnostic:
    if node is None:
        node = model.nodes[model.root]
    start, end = (node.kstart, node.kend) if use_key and node.kstart >= 0 else (node.start, max(node.end, node.start))
    if end <= start:
        end = min(start + 1, len(model.source))
    line, col = model.lines.locate(start)
    return Diagnostic(severity, code, message, start, end, line, col, kind, node.id, path)


def _locate(model: Model, base: Node, path: list[Any]) -> tuple[Node, bool]:
    """The node an error path points at (the nearest one that exists, e.g. an alias in place of what it refers to) and whether it is exact."""
    node = base
    for seg in path:
        nxt = None
        if isinstance(seg, int):
            if 0 <= seg < len(node.children):
                nxt = model.nodes[node.children[seg]]
        else:
            nxt = next((model.nodes[c] for c in node.children if model.nodes[c].key == seg), None)
        if nxt is None:
            return node, False
        node = nxt
    return node, True


def _pointer(path: list[Any]) -> str:
    return "".join("/" + str(p).replace("~", "~0").replace("/", "~1") for p in path)


# -- validation -----------------------------------------------------------------------------------------------------------------------
def validate(model: Model, info: SchemaInfo | Any, *, scope: Node | None = None, schemas: dict[str, Any] | None = None,
             assert_formats: bool = False, limits: Limits = DEFAULT_LIMITS) -> Validation:
    """Validate the document (or ``scope``) against a schema. ``info`` may be a :class:`SchemaInfo` or a bare schema (taken as authoritative)."""
    if not isinstance(info, SchemaInfo):
        info = SchemaInfo("authoritative", info, "given")
    schema = info.schema
    sev = "error" if info.kind == "authoritative" else "info"
    kind = "schema" if info.kind == "authoritative" else "inferred"
    out = Validation(kind=info.kind)
    root = model.nodes[model.root]
    if isinstance(schema, str):
        try:
            schema = json.loads(schema, parse_float=_exact_float)
        except ValueError as exc:
            out.checked = False
            out.diagnostics.append(_diag(model, "error", "schema.not_json", f"The schema is not valid JSON ({exc}).", root, "schema"))
            return out
    if not isinstance(schema, (dict, bool)):
        out.checked = False
        out.diagnostics.append(_diag(model, "error", "schema.invalid", "A JSON Schema is an object or a boolean.", root, "schema"))
        return out
    cls = validator_for(schema, default=Draft202012Validator) if isinstance(schema, dict) else Draft202012Validator
    out.dialect = (schema.get("$schema") if isinstance(schema, dict) else None) or DIALECT_2020_12
    try:
        cls.check_schema(schema)
    except jsonschema.SchemaError as exc:
        out.checked = False
        out.diagnostics.append(_diag(model, "error", "schema.invalid", f"The schema itself is not valid: {exc.message}", root, "schema"))
        return out
    registry = build_registry(schemas)
    problems = _scan_schema(schema)
    if problems:
        out.checked = False
        for code, message, where in problems[:10]:
            out.diagnostics.append(_diag(model, "error", code, f"{message} (at schema {where or '/'})", root, "schema"))
        return out
    try:
        pairs = _data_and_bases(model, scope)
    except _Skip as exc:
        out.checked = False
        out.diagnostics.append(_diag(model, "info", "schema.skipped", str(exc), scope or root, "schema"))
        return out
    validator = cls(schema, registry=registry, format_checker=FormatChecker() if assert_formats else None)
    count = 0
    for data, base in pairs:
        prefix: list[Any] = []
        try:
            with bounded_regex.limited():
                errors = list(itertools.islice(validator.iter_errors(data), limits.max_diagnostics))
            for err in errors:
                path = list(err.absolute_path)
                node, exact = _locate(model, base, path)
                msg = err.message if len(err.message) < 300 else err.message[:297] + "…"
                where = _pointer(prefix + path)
                label = "" if info.kind == "authoritative" else " (inferred schema — a summary of the document, not a rule)"
                out.diagnostics.append(_diag(model, sev, f"{'schema' if kind == 'schema' else 'inferred'}.{err.validator}",
                                             (f"{where or '/'}: " if where else "") + msg + label, node, kind, where or None,
                                             use_key=exact and err.validator not in ("required", "minProperties", "maxProperties")))
                count += 1
        except (TypeError, ArithmeticError) as exc:
            out.checked = False
            out.diagnostics.append(_diag(model, "error", "schema.engine_error", f"The validator could not compare these values ({type(exc).__name__}: {exc}).", root,
                                         "schema"))
            return out
        except bounded_regex.PatternTimeout as exc:
            out.checked = False
            out.diagnostics.append(_diag(model, "error", "schema.pattern_timeout", f"The pattern {exc.pattern[:40]!r} took too long to match, so "
                                         "validation was stopped. Simplify the pattern (for example, avoid repeated parts that can match the same text).",
                                         root, "schema"))
            return out
        except RecursionError:
            out.checked = False
            out.diagnostics.append(_diag(model, "error", "schema.too_deep", "The schema or the data is nested too deeply to validate.", root, "schema"))
            return out
        except Unresolvable as exc:
            out.checked = False
            ref = str(getattr(exc, "ref", "") or exc)
            remote = bool(re.match(r"^https?://", ref))
            out.diagnostics.append(_diag(model, "error", "schema.remote_ref" if remote else "schema.unresolvable_ref",
                                         (f"The schema refers to {ref!r}, which is not available locally. Writer never fetches remote schemas; provide it as a "
                                          "local schema." if remote else f"A reference in the schema cannot be resolved: {ref}."), root, "schema"))
            return out
        if count >= limits.max_diagnostics:
            break
    return out


# -- inference ------------------------------------------------------------------------------------------------------------------------
_SAMPLE = 1000


def _scalar_format(s: str) -> str | None:
    if _DATETIME.match(s):
        return "date-time"
    if _DATE.match(s):
        return "date"
    if _EMAIL.match(s):
        return "email"
    if _URI.match(s):
        return "uri"
    return None


def _infer(value: Any, depth: int = 0) -> dict[str, Any]:
    if depth > DEFAULT_LIMITS.max_depth:
        return {}
    if value is None:
        return {"type": "null"}
    if isinstance(value, bool):
        return {"type": "boolean"}
    if isinstance(value, int):
        return {"type": "integer"}
    if isinstance(value, float):
        return {"type": "number"}
    if isinstance(value, str):
        fmt = _scalar_format(value)
        return {"type": "string", **({"format": fmt} if fmt else {})}
    if isinstance(value, list):
        sch: dict[str, Any] = {"type": "array"}
        items: dict[str, Any] | None = None
        for item in value[:_SAMPLE]:
            s = _infer(item, depth + 1)
            items = s if items is None else _merge(items, s)
        if items is not None:
            sch["items"] = items
        return sch
    if isinstance(value, dict):
        props = {str(k): _infer(v, depth + 1) for k, v in value.items()}
        sch = {"type": "object", "properties": props}
        if props:
            sch["required"] = sorted(props)
        return sch
    return {}


def _types(s: dict[str, Any]) -> list[str] | None:
    t = s.get("type")
    return [t] if isinstance(t, str) else list(t) if isinstance(t, list) else None


def _merge(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    if a == b:
        return a
    if "anyOf" in a or "anyOf" in b:
        parts = (a.get("anyOf") or [a]) + (b.get("anyOf") or [b])
        merged: list[dict[str, Any]] = []
        for p in parts:
            for i, q in enumerate(merged):
                if _types(p) == _types(q) and _types(p) in (["object"], ["array"]):
                    merged[i] = _merge(q, p)
                    break
            else:
                if p not in merged:
                    merged.append(p)
        return merged[0] if len(merged) == 1 else {"anyOf": merged}
    ta, tb = _types(a), _types(b)
    if ta == ["object"] and tb == ["object"]:
        pa, pb = a.get("properties", {}), b.get("properties", {})
        props = {k: (_merge(pa[k], pb[k]) if k in pa and k in pb else pa.get(k) or pb[k]) for k in list(pa) + [k for k in pb if k not in pa]}
        req = sorted(set(a.get("required", [])) & set(b.get("required", [])))
        out: dict[str, Any] = {"type": "object", "properties": props}
        if req:
            out["required"] = req
        return out
    if ta == ["array"] and tb == ["array"]:
        out = {"type": "array"}
        if "items" in a and "items" in b:
            out["items"] = _merge(a["items"], b["items"])
        elif "items" in a or "items" in b:
            out["items"] = a.get("items") or b["items"]
        return out
    scalars = {"null", "boolean", "integer", "number", "string"}
    if ta and tb and set(ta) | set(tb) <= scalars:
        types = set(ta) | set(tb)
        if "number" in types:
            types.discard("integer")
        fmt = a.get("format") if a.get("format") == b.get("format") else None
        out = {"type": sorted(types)[0] if len(types) == 1 else sorted(types)}
        if fmt:
            out["format"] = fmt
        return out
    return {"anyOf": [a, b]}


def infer_schema(model: Model, *, scope: Node | None = None) -> SchemaInfo:
    """A JSON Schema summarising the document's structure. Always labelled inferred: it describes what is there, it does not say what is allowed."""
    pairs = _data_and_bases(model, scope)
    merged: dict[str, Any] | None = None
    for data, _ in pairs:
        s = _infer(data)
        merged = s if merged is None else _merge(merged, s)
    body = merged or {}
    schema = {"$schema": DIALECT_2020_12, "title": "Inferred structure",
              "description": "Inferred by SLAI Writer from the document's current content. It summarises what is present and is not an authoritative schema.",
              **body, "x-slai-provenance": {"kind": "inferred"}}
    return SchemaInfo("inferred", schema, f"inferred from {model.format}")
