"""Operations for the structured-data element: insert it, and change it.

The element is a figure block carrying ``slai.writer.structured`` (see :mod:`.structured_service`). Both operations go through Writer's normal operation
pipeline, so one change is one undo step, a batch (an accepted AI suggestion) can hold any number of them, and an edit that would produce an invalid
source is refused as a whole. The picture is re-rendered inside the operation and handed to the session through ``Tracker.assets``; undo puts the
previous picture back because the block's figure record goes back with it.
"""
from __future__ import annotations

import copy
from typing import Any

from ..tools import slai
from . import structured_service as S
from .opcore import OpError, Tracker, _inherit_section, _s, fresh_id, handler

STRUCT_KEY = S.STRUCT_KEY
PAGE_WIDTH_MM = 165.0
MIN_WIDTH_MM = 20.0
TEMPLATES = {"json": '{\n  "name": "example",\n  "items": [1, 2, 3]\n}\n', "yaml": "name: example\nitems:\n  - 1\n  - 2\n  - 3\n",
             "markdown": "# Title\n\nA first paragraph.\n\n## Section\n\n- one\n- two\n"}


def is_structured(block: dict[str, Any]) -> bool:
    return STRUCT_KEY in (block.get("extensions") or {})


def check_block(block: dict[str, Any]) -> None:
    """The rule every operation must keep: a structured element is a figure carrying a valid extension and nothing contradictory."""
    if block.get("type") != "figure":
        raise OpError("Structured data lives in a figure block")
    try:
        S.validate_ext(block["extensions"][STRUCT_KEY])
    except S.StructuredError as exc:
        raise OpError(str(exc)) from exc


def _fail(exc: S.StructuredError) -> OpError:
    return OpError(str(exc), details={"code": exc.code, **exc.details})


def _natural_width_mm(px: float) -> float:
    return max(MIN_WIDTH_MM, min(PAGE_WIDTH_MM, round(px * 25.4 / 96, 1)))


def _render_into(tr: Tracker, block: dict[str, Any], ext: dict[str, Any], *, first: bool = False) -> dict[str, Any]:
    """Render the element's picture, register it as an asset, point the figure at it and keep the alt text and proportions right."""
    try:
        data, record = S.picture(ext)
    except S.StructuredError as exc:
        raise _fail(exc) from exc
    asset = slai.sldc().make_asset(data)
    tr.assets[asset.id] = asset
    figure = block.setdefault("figure", {})
    old_record = (block.get("extensions", {}).get(STRUCT_KEY) or {}).get("render") or {}
    auto_alt = first or figure.get("alt") == old_record.get("alt") or not figure.get("alt")
    figure["asset"] = asset.id
    if auto_alt:
        figure["alt"] = record["alt"]
        figure.pop("decorative", None)
    width = figure.get("width_mm")
    if first or not isinstance(width, (int, float)):
        width = _natural_width_mm(record["width"])
    figure["width_mm"] = width
    figure.pop("height_mm", None)             # the height follows the width: the picture's own proportions are right, and a document without
    #                                           explicit heights stays readable by SLDC 1.0 programs
    figure.setdefault("align", "center")
    ext = dict(ext)
    ext["render"] = record
    return ext


@handler("structured_insert")
def op_structured_insert(tr: Tracker, op: dict[str, Any]) -> dict[str, Any]:
    name = op.get("name")
    text = op.get("text")
    fmt = op.get("format")
    if text is None:
        if fmt not in TEMPLATES:
            raise OpError("Choose a format (json, yaml or markdown) or give the source text")
        text = TEMPLATES[fmt]
    if not isinstance(text, str):
        raise OpError("The source must be text")
    try:
        if name is not None:
            S._label(name, "The name")
        fmt = fmt or S.detect_format(name, text)
        ext = S.new_ext(fmt, text, name=name, view=op.get("view", "diagram"), theme=op.get("theme", "light"), mode=op.get("mode", "embedded"),
                        uri=op.get("uri"), schema=op.get("schema"), profile=op.get("profile"))
    except S.StructuredError as exc:
        raise _fail(exc) from exc
    result = S.parsed(text, fmt)
    if result.model is None:
        d = result.diagnostics[0]
        raise OpError(f"The source is not valid {fmt.upper() if fmt != 'markdown' else 'Markdown'}: {d.message} (line {d.line}, column {d.column})",
                      details={"code": "invalid_source", "line": d.line, "column": d.column})
    after = op.get("after")
    where = 0 if after in (None, "") else tr.position(after) + 1
    caption = op.get("caption", "")
    if not isinstance(caption, str) or len(caption) > 5000:
        raise OpError("The caption must be text of at most 5000 characters")
    block: dict[str, Any] = {"id": op.get("id") or fresh_id(tr.doc), "type": "figure", "text": caption, "figure": {}, "extensions": {STRUCT_KEY: ext}}
    if "section" not in block:
        _inherit_section(tr, block, tr.doc["blocks"][where - 1] if where else (tr.doc["blocks"][0] if tr.doc["blocks"] else None))
    width = op.get("width_mm")
    if width is not None:
        if isinstance(width, bool) or not isinstance(width, (int, float)) or not 0.1 <= width <= 5000:
            raise OpError("width_mm must be a number between 0.1 and 5000")
        block["figure"]["width_mm"] = width
    block["extensions"][STRUCT_KEY] = _render_into(tr, block, ext, first=width is None)
    tr.insert(where, block)
    return {"block": block["id"], "format": fmt}


@handler("structured_set")
def op_structured_set(tr: Tracker, op: dict[str, Any]) -> dict[str, Any]:
    block = tr.get(op.get("block"))
    if block.get("type") != "figure" or not is_structured(block):
        raise OpError("This block is not structured data")
    actions = op.get("actions")
    if actions is None and "action" in op:
        actions = [op["action"]]
    old = block["extensions"][STRUCT_KEY]
    try:
        new, results = S.apply_actions(old, actions)
    except S.StructuredError as exc:
        raise _fail(exc) from exc
    comparable = lambda e: {k: v for k, v in e.items() if k != "render"}
    if comparable(new) == comparable(S.validate_ext(old)):
        return {"results": results, "unchanged": True}
    block["extensions"][STRUCT_KEY] = _render_into(tr, block, new)
    if results and results[-1].get("label") and not op.get("label"):
        op["label"] = results[-1]["label"]
    return {"results": results, "block": block["id"]}
