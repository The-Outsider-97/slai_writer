"""One validation report for a document: everything the Validation group of the ribbon shows, from every source, kept apart by ``kind``.

``syntax`` (the source does not parse) · ``structure`` and ``interop`` (legal but notable: duplicate keys, aliases, YAML 1.1) · ``lint``
(Markdown mistakes) · ``schema`` (an authoritative schema) · ``profile`` (a Markdown structural profile) · ``inferred`` (drift from an
inferred schema, informational only).
"""
from __future__ import annotations

from typing import Any

from .model import Diagnostic, Limits, DEFAULT_LIMITS, Model, Node
from .validate import SchemaInfo, Validation, validate

KIND_ORDER = ("syntax", "structure", "interop", "lint", "schema", "profile", "inferred")


def collect(model: Model, *, schema: SchemaInfo | Any | None = None, schemas: dict[str, Any] | None = None, inferred: SchemaInfo | None = None,
            profile: dict[str, Any] | str | None = None, scope: Node | None = None, assert_formats: bool = False,
            limits: Limits = DEFAULT_LIMITS) -> dict[str, Any]:
    """Diagnostics from the parser, the authoritative schema, the Markdown profile and the inferred schema, ordered by kind then position."""
    diagnostics: list[Diagnostic] = list(model.diagnostics)
    ran: dict[str, Any] = {}
    if schema is not None:
        v: Validation = validate(model, schema, scope=scope, schemas=schemas, assert_formats=assert_formats, limits=limits)
        diagnostics += v.diagnostics
        ran["schema"] = {"checked": v.checked, "valid": v.valid, "dialect": v.dialect}
    if inferred is not None:
        v = validate(model, inferred, scope=scope, limits=limits)
        diagnostics += v.diagnostics
        ran["inferred"] = {"checked": v.checked, "drift": len(v.diagnostics)}
    if profile is not None:
        if model.format != "markdown":
            raise ValueError("Profiles apply to Markdown documents.")
        from .md_profile import evaluate
        found = evaluate(model, profile)
        diagnostics += found
        ran["profile"] = {"name": profile if isinstance(profile, str) else profile.get("name"), "violations": len(found)}
    rank = {k: i for i, k in enumerate(KIND_ORDER)}
    diagnostics.sort(key=lambda d: (rank.get(d.kind, 99), d.start, d.code))
    counts = {"error": 0, "warning": 0, "info": 0}
    by_kind: dict[str, int] = {}
    for d in diagnostics:
        counts[d.severity] = counts.get(d.severity, 0) + 1
        by_kind[d.kind] = by_kind.get(d.kind, 0) + 1
    return {"diagnostics": [d.as_dict() for d in diagnostics], "counts": counts, "by_kind": by_kind, "ran": ran,
            "valid": counts["error"] == 0}
