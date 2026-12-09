"""Structured data for SLAI Writer: JSON, YAML and Markdown sources as one canonical model.

``parse(source, format)`` is the single entry point; the adapters (``json_adapter``, ``yaml_adapter``, ``md_adapter``) are not meant to be
called directly by the rest of Writer. Nothing in this package imports Writer's server modules, so it can be tested and reused alone.
"""
from __future__ import annotations

from .model import DEFAULT_LIMITS, FORMATS, Diagnostic, Edge, Limits, Model, Node, ParseResult

EXTENSIONS = {".json": "json", ".yaml": "yaml", ".yml": "yaml", ".md": "markdown", ".markdown": "markdown"}


def format_for(name: str) -> str | None:
    """The format a file name stands for; ``.yaml`` and ``.yml`` are the same format."""
    dot = name.rfind(".")
    return EXTENSIONS.get(name[dot:].lower()) if dot != -1 else None


def parse(source: str, fmt: str, limits: Limits = DEFAULT_LIMITS, first_id: int = 1) -> ParseResult:
    if fmt == "json":
        from .json_adapter import parse_json
        return parse_json(source, limits, first_id)
    if fmt == "yaml":
        from .yaml_adapter import parse_yaml
        return parse_yaml(source, limits, first_id)
    if fmt == "markdown":
        from .md_adapter import parse_markdown
        return parse_markdown(source, limits, first_id)
    raise ValueError(f"Unsupported structured-data format: {fmt!r}")
