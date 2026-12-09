"""Markdown structural profiles.

A *profile* says what shape a kind of document must have (an ADR has Status, Context, Decision and Consequences, in that order; a README has
exactly one top-level title, …). It is **not** lint: lint (``md_adapter``: broken anchors, skipped heading levels, unclosed fences) reports
mistakes that are wrong in any document, with codes ``md.*``; a profile reports departures from a *chosen* structure, with codes
``profile.*`` and kind ``profile``. The two are never mixed, so a document can be lint-clean and profile-violating, or the reverse.

A profile is plain data, validated with JSON Schema by the same library as every other schema (see ``PROFILE_SCHEMA``)::

    {"name": "adr", "title": "Architecture decision record",
     "rules": [{"rule": "single_h1"}, {"rule": "heading_order", "titles": ["Status", "Context", "Decision", "Consequences"]}, …]}

Rules: ``single_h1``, ``first_heading`` (level), ``require_heading`` (title, level?, severity?), ``heading_order`` (titles), ``max_depth`` (level),
``no_empty_section``, ``require_block`` (kind, under?), ``front_matter`` (required keys and/or a JSON Schema for the front matter).
"""
from __future__ import annotations

import json
from typing import Any

from .md_adapter import Section, build_outline
from .model import Diagnostic, Model, Node
from .validate import SchemaInfo, validate

RULES = ("single_h1", "first_heading", "require_heading", "heading_order", "max_depth", "no_empty_section", "require_block", "front_matter")
BLOCK_KINDS = ("table", "code", "list", "blockquote", "paragraph", "html", "thematic_break")

PROFILE_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "SLAI Writer Markdown profile",
    "type": "object",
    "required": ["name", "rules"],
    "additionalProperties": False,
    "properties": {
        "name": {"type": "string", "minLength": 1, "maxLength": 80},
        "title": {"type": "string", "maxLength": 200},
        "description": {"type": "string", "maxLength": 1000},
        "rules": {"type": "array", "maxItems": 100, "items": {"$ref": "#/$defs/rule"}},
    },
    "$defs": {
        "severity": {"enum": ["error", "warning", "info"]},
        "rule": {
            "type": "object",
            "required": ["rule"],
            "properties": {"rule": {"enum": list(RULES)}, "severity": {"$ref": "#/$defs/severity"}},
            "allOf": [
                {"if": {"properties": {"rule": {"const": "first_heading"}}}, "then": {"required": ["level"], "properties": {"level": {"$ref": "#/$defs/level"}}}},
                {"if": {"properties": {"rule": {"const": "max_depth"}}}, "then": {"required": ["level"], "properties": {"level": {"$ref": "#/$defs/level"}}}},
                {"if": {"properties": {"rule": {"const": "require_heading"}}},
                 "then": {"required": ["title"], "properties": {"title": {"type": "string", "minLength": 1}, "level": {"$ref": "#/$defs/level"}}}},
                {"if": {"properties": {"rule": {"const": "heading_order"}}},
                 "then": {"required": ["titles"], "properties": {"titles": {"type": "array", "minItems": 2, "items": {"type": "string", "minLength": 1}}}}},
                {"if": {"properties": {"rule": {"const": "require_block"}}},
                 "then": {"required": ["kind"], "properties": {"kind": {"enum": list(BLOCK_KINDS)}, "under": {"type": "string"}}}},
                {"if": {"properties": {"rule": {"const": "front_matter"}}},
                 "then": {"properties": {"required": {"type": "array", "items": {"type": "string"}}, "schema": {"type": ["object", "boolean"]}}}},
            ],
        },
        "level": {"type": "integer", "minimum": 1, "maximum": 6},
    },
}

BUILTIN: dict[str, dict[str, Any]] = {
    "readme": {"name": "readme", "title": "README", "description": "One title, an introduction before the first section, shallow headings.",
               "rules": [{"rule": "single_h1"}, {"rule": "first_heading", "level": 1}, {"rule": "max_depth", "level": 4, "severity": "warning"},
                         {"rule": "no_empty_section", "severity": "warning"}]},
    "adr": {"name": "adr", "title": "Architecture decision record", "description": "Status, Context, Decision and Consequences, in that order.",
            "rules": [{"rule": "single_h1"}, {"rule": "first_heading", "level": 1},
                      {"rule": "require_heading", "title": "Status"}, {"rule": "require_heading", "title": "Context"},
                      {"rule": "require_heading", "title": "Decision"}, {"rule": "require_heading", "title": "Consequences"},
                      {"rule": "heading_order", "titles": ["Status", "Context", "Decision", "Consequences"]},
                      {"rule": "no_empty_section", "severity": "warning"}]},
    "article": {"name": "article", "title": "Article", "description": "A title and sections no deeper than level 3, with no empty sections.",
                "rules": [{"rule": "single_h1"}, {"rule": "max_depth", "level": 3, "severity": "warning"}, {"rule": "no_empty_section", "severity": "warning"}]},
}


def list_profiles() -> list[dict[str, str]]:
    return [{"name": p["name"], "title": p.get("title", p["name"]), "description": p.get("description", "")} for p in BUILTIN.values()]


def check_profile(profile: Any) -> list[str]:
    """Problems with a profile definition (empty when valid), found with the same JSON Schema library as every other schema."""
    from jsonschema import Draft202012Validator
    validator = Draft202012Validator(PROFILE_SCHEMA)
    return [f"{'/'.join(str(p) for p in e.absolute_path) or '(profile)'}: {e.message}" for e in sorted(validator.iter_errors(profile), key=lambda e: list(map(str, e.path)))][:20]


# -- evaluation ---------------------------------------------------------------------------------------------------------------------
def _diag(model: Model, rule: dict[str, Any], code: str, message: str, node: Node | None, default: str = "error") -> Diagnostic:
    node = node or model.nodes[model.root]
    start = node.start
    end = max(node.end, start + 1) if node.id != model.root else min(len(model.source), start + max(1, len(model.source.split("\n", 1)[0])))
    line, col = model.lines.locate(start)
    return Diagnostic(rule.get("severity", default), f"profile.{code}", message, start, end, line, col, "profile", node.id, None)


def _walk_sections(sec: Section):
    yield sec
    for child in sec.children:
        yield from _walk_sections(child)


def evaluate(model: Model, profile: dict[str, Any] | str) -> list[Diagnostic]:
    """Check a Markdown model against a profile (a built-in name or a definition). Returns diagnostics of kind ``profile``."""
    if model.format != "markdown":
        raise ValueError("Profiles apply to Markdown documents.")
    if isinstance(profile, str):
        if profile not in BUILTIN:
            raise ValueError(f"Unknown profile {profile!r}.")
        profile = BUILTIN[profile]
    problems = check_profile(profile)
    if problems:
        raise ValueError("The profile is not valid: " + "; ".join(problems[:3]))
    outline = build_outline(model)
    sections = [s for s in _walk_sections(outline) if s.heading is not None]
    headings = [model.nodes[s.heading] for s in sections]                       # type: ignore[index]
    by_title: dict[str, list[Section]] = {}
    for s in sections:
        by_title.setdefault(s.title.strip().casefold(), []).append(s)
    out: list[Diagnostic] = []
    for rule in profile["rules"]:
        kind = rule["rule"]
        if kind == "single_h1":
            h1 = [h for h in headings if (h.meta or {}).get("level") == 1]
            if not h1:
                out.append(_diag(model, rule, "single_h1", "The document needs one top-level heading (# Title).", None))
            for extra in h1[1:]:
                out.append(_diag(model, rule, "single_h1", "A document has one top-level heading; this is another.", extra))
        elif kind == "first_heading":
            first = headings[0] if headings else None
            want = rule["level"]
            if first is None or (first.meta or {}).get("level") != want:
                out.append(_diag(model, rule, "first_heading", f"The first heading should be level {want}.", first))
        elif kind == "require_heading":
            title = rule["title"].strip().casefold()
            found = [s for s in by_title.get(title, []) if "level" not in rule or s.level == rule["level"]]
            if not found:
                out.append(_diag(model, rule, "require_heading", f"Missing section “{rule['title']}”" + (f" at level {rule['level']}." if "level" in rule else "."), None))
        elif kind == "heading_order":
            wanted = [t.strip().casefold() for t in rule["titles"]]
            seen = [(wanted.index(h.meta["text"].strip().casefold()), h) for h in headings if h.meta["text"].strip().casefold() in wanted]
            top = -1
            for rank, h in seen:
                if rank < top:
                    out.append(_diag(model, rule, "heading_order", f"“{h.meta['text']}” should come before “{rule['titles'][top]}”.", h))
                top = max(top, rank)
        elif kind == "max_depth":
            for h in headings:
                if h.meta["level"] > rule["level"]:
                    out.append(_diag(model, rule, "max_depth", f"Headings should not go deeper than level {rule['level']}.", h))
        elif kind == "no_empty_section":
            for s in sections:
                if not s.blocks and not s.children:
                    out.append(_diag(model, rule, "no_empty_section", f"The section “{s.title}” has no content.", model.nodes[s.heading]))       # type: ignore[index]
        elif kind == "require_block":
            scopes = sections if "under" not in rule else by_title.get(rule["under"].strip().casefold(), [])
            if "under" in rule and not scopes:
                out.append(_diag(model, rule, "require_block", f"There is no section “{rule['under']}” to hold a {rule['kind']}.", None))
                continue
            pool = [model.nodes[b] for s in (scopes or [build_outline(model)]) for b in s.blocks]
            if not any(b.kind == rule["kind"] for b in pool):
                where = f" under “{rule['under']}”" if "under" in rule else ""
                out.append(_diag(model, rule, "require_block", f"Expected a {rule['kind'].replace('_', ' ')}{where}.", None))
        elif kind == "front_matter":
            fm = next((model.nodes[c] for c in model.nodes[model.root].children if model.nodes[c].kind == "front_matter"), None)
            if fm is None:
                out.append(_diag(model, rule, "front_matter", "The document needs YAML front matter.", None))
                continue
            if (fm.meta or {}).get("embedded") != "yaml":
                out.append(_diag(model, rule, "front_matter", "The front matter is not valid YAML.", fm))
                continue
            data = validate(model, SchemaInfo("authoritative", {"type": "object", **({"required": rule["required"]} if rule.get("required") else {}),
                                                                 **({"allOf": [rule["schema"]]} if "schema" in rule else {})}, "profile"), scope=fm)
            for d in data.diagnostics:
                out.append(Diagnostic(rule.get("severity", "error"), "profile.front_matter", d.message, d.start, d.end, d.line, d.column, "profile", d.node, d.path))
    out.sort(key=lambda d: (d.start, d.code))
    return out
