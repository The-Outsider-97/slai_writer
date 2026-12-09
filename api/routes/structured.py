"""Structured-data routes: the views, exports and checks of an element, and a preview of a file before it is inserted.

Editing is not here: every change is the ``structured_insert`` / ``structured_set`` operation sent to ``/api/docs/{sid}/ops``, so it has a version
check, one undo step and the same validation as every other edit. These routes only read.
"""
from __future__ import annotations

import json
from typing import Any

from ....tools.errors import BadRequest, NotFound
from ....tools.server import Request, file_response
from ... import structured_ops as SO
from ... import structured_service as SV
from ...structured.md_profile import BUILTIN, list_profiles
from ...structured.validate import infer_schema
from ..routing import router, session_of, text


def _error(exc: SV.StructuredError) -> BadRequest:
    return BadRequest(str(exc), details={"code": exc.code, **exc.details})


def element(app: Any, req: Request) -> tuple[Any, dict[str, Any], dict[str, Any]]:
    session = session_of(app, req)
    block = next((b for b in session.doc["blocks"] if b["id"] == req.params["block"]), None)
    if block is None or not SO.is_structured(block):
        raise NotFound("That block is not structured data.")
    try:
        return session, block, SV.validate_ext(block["extensions"][SV.STRUCT_KEY])
    except SV.StructuredError as exc:
        raise _error(exc) from exc


@router.route("GET", "/api/structured/profiles")
def profiles(app, req: Request):
    return {"profiles": [{**p, "rules": [r["rule"] for r in BUILTIN[p["name"]]["rules"]]} for p in list_profiles()],
            "views": list(SV.VIEWS), "themes": list(SV.THEMES_AVAILABLE), "limits": {"sourceChars": SV.MAX_TEXT, "schemaChars": SV.MAX_SCHEMA_TEXT}}


@router.route("GET", "/api/docs/{sid}/structured/{block}")
def view(app, req: Request):
    _, _, ext = element(app, req)
    try:
        return SV.view_payload(ext, view=req.str_query("view", max_len=10) or None, offset=req.int_query("offset", 0, 0, 10**7),
                               limit=req.int_query("limit", 200, 1, 1000), depth=req.int_query("depth", 2, 0, 64))
    except SV.StructuredError as exc:
        raise _error(exc) from exc


@router.route("GET", "/api/docs/{sid}/structured/{block}/node")
def node(app, req: Request):
    """One node, exactly: its full decoded value, type and place among its siblings. The picture shows clipped text; editing fields use this."""
    _, _, ext = element(app, req)
    try:
        return SV.node_info(ext, req.str_query("path", max_len=4000) or "")
    except SV.StructuredError as exc:
        raise _error(exc) from exc


@router.route("GET", "/api/docs/{sid}/structured/{block}/export")
def export(app, req: Request):
    _, _, ext = element(app, req)
    fmt = req.str_query("format", max_len=10)
    if fmt not in ("svg", "png", "pdf", "source"):
        raise BadRequest("Export as svg, png, pdf or source.")
    try:
        data, name, media = SV.export_view(ext, fmt, view=req.str_query("view", max_len=10) or None, theme=req.str_query("theme", max_len=10) or None,
                                           scale=float(req.int_query("scale", 2, 1, 8)))
    except SV.StructuredError as exc:
        raise _error(exc) from exc
    return file_response(data, name, media)


@router.route("POST", "/api/docs/{sid}/structured/{block}/check")
def check(app, req: Request):
    """Validate the element's source against a schema that is not stored (yet): the Validation group's 'try this schema'. Changes nothing."""
    _, _, ext = element(app, req)
    body = req.json()
    trial = json.loads(json.dumps(ext))
    if body.get("schema") is not None:
        trial["schema"] = {"text": text(body, "schema", max_len=SV.MAX_SCHEMA_TEXT)}
    if "profile" in body:
        trial["profile"] = body["profile"]
    if "inferred" in body:
        trial["inferred"] = bool(body["inferred"])
    try:
        trial = SV.validate_ext(trial)
        return SV.validation_report(trial, SV.load(trial))
    except SV.StructuredError as exc:
        raise _error(exc) from exc


@router.route("GET", "/api/docs/{sid}/structured/{block}/inferred-schema")
def inferred(app, req: Request):
    """The schema Writer infers from the data, labelled as inferred. Adopting it as the schema is a separate, explicit edit."""
    _, _, ext = element(app, req)
    loaded = SV.load(ext)
    if loaded.model is None or loaded.model.format == "markdown":
        raise BadRequest("A schema can be inferred from valid JSON or YAML data.")
    info = infer_schema(loaded.model)
    return {"kind": "inferred", "schema": info.schema, "text": json.dumps(info.schema, indent=2, ensure_ascii=False)}


@router.route("POST", "/api/docs/{sid}/structured/preview")
def preview(app, req: Request):
    """What a file would look like as an element, before it is inserted: format, findings and a small diagram. Nothing is stored."""
    session_of(app, req)
    body = req.json()
    name = text(body, "name", required=False, max_len=255) or None
    source = text(body, "text", required=False, max_len=SV.MAX_TEXT)
    try:
        fmt = body.get("format") or SV.detect_format(name, source)
        ext = SV.new_ext(fmt, source or SO.TEMPLATES[fmt], name=name)
        payload = SV.view_payload(ext, view="diagram")
    except (SV.StructuredError, KeyError) as exc:
        raise BadRequest(str(exc)) from exc
    payload["format"] = fmt
    return payload
