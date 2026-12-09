"""The structured-data element of a Writer document, as plain functions on its stored form.

An element is a *figure* block (so caption, numbering, alt text, size, alignment and every export path work as for any picture) that carries the
extension ``slai.writer.structured``: the **source text** (authoritative), which view is shown, presentation state and the validation settings. The
picture is a cached rendering of that source; it is never the other way round. Everything here is stateless: the extension goes in, an extension (and a
view or a file) comes out, and elements inside a document are addressed by JSON Pointer, because node ids only live as long as one parse.

Nothing here touches the network or the file system. Linked sources keep a name, a display path and a snapshot; refreshing one needs the new text to be
handed in by the caller (the user chooses the file; the document never makes Writer read a path).
"""
from __future__ import annotations

import dataclasses
import hashlib
import io
import json
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from ruamel.yaml import YAML

from .structured import DEFAULT_LIMITS, FORMATS, Limits, Model, format_for, parse
from .structured.diagram import Presentation, build_graph, geometry, schema_geometry, tree_rows
from .structured.edit import apply_edit
from .structured.md_profile import BUILTIN as BUILTIN_PROFILES, check_profile, list_profiles
from .structured.model import Diagnostic, parse_pointer, pointer
from .structured.patch import EditError
from .structured.render import MARGIN, RenderError, THEMES, primitives, render, theme_for, to_png, to_svg
from .structured.report import collect
from .structured.validate import SchemaInfo, infer_schema

STRUCT_KEY = "slai.writer.structured"
VERSION = 1
VIEWS = ("diagram", "tree", "schema", "source")
THEMES_AVAILABLE = tuple(THEMES)
MAX_TEXT = 2_000_000
MAX_SCHEMA_TEXT = 1_000_000
MAX_STATE = 5_000                  # entries of one presentation list
MAX_NAME = 255
MAX_ACTIONS = 200
EXT_LIMITS = Limits(max_source_chars=MAX_TEXT, max_nodes=200_000, max_depth=64)
_CONTROL = re.compile(r"[\x00-\x1f\x7f  ]")
_ASCII_NAME = re.compile(r"^[^\x00-\x1f\x7f/\\<>:\"|?*]{1,255}$")


class StructuredError(ValueError):
    """The element or the request is not acceptable; the message is meant for the person editing."""

    def __init__(self, message: str, code: str = "invalid", *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details or {}


# -- validation of the stored form ----------------------------------------------------------------------------------------------------------
def _text(value: Any, what: str, limit: int) -> str:
    if not isinstance(value, str):
        raise StructuredError(f"{what} must be text")
    if len(value) > limit:
        raise StructuredError(f"{what} is longer than {limit:,} characters")
    return value


def _label(value: Any, what: str, limit: int = MAX_NAME) -> str:
    text = _text(value, what, limit)
    if _CONTROL.search(text):
        raise StructuredError(f"{what} contains control characters")
    return text


def _plist(value: Any, what: str) -> list[str]:
    if not isinstance(value, list) or len(value) > MAX_STATE or not all(isinstance(x, str) and len(x) <= 4096 for x in value):
        raise StructuredError(f"{what} must be a list of at most {MAX_STATE} pointers")
    return value


def validate_ext(ext: Any) -> dict[str, Any]:
    """A normalised copy of the stored element, or :class:`StructuredError`. Unknown keys are refused: the format is versioned."""
    if not isinstance(ext, dict):
        raise StructuredError("Structured data must be an object")
    unknown = set(ext) - {"version", "format", "source", "last_valid", "view", "theme", "presentation", "schema", "profile", "inferred", "render"}
    if unknown:
        raise StructuredError(f"Unknown structured-data setting: {sorted(unknown)[0]}")
    if ext.get("version") != VERSION:
        raise StructuredError(f"Structured data version {ext.get('version')!r} is not supported")
    fmt = ext.get("format")
    if fmt not in FORMATS:
        raise StructuredError(f"The format must be one of {', '.join(FORMATS)}")
    src = ext.get("source")
    if not isinstance(src, dict) or set(src) - {"mode", "text", "name", "uri", "sha256", "synced"} or src.get("mode") not in ("embedded", "linked"):
        raise StructuredError("The source must say whether it is embedded or linked")
    source: dict[str, Any] = {"mode": src["mode"], "text": _text(src.get("text"), "The source", MAX_TEXT)}
    for key, limit in (("name", MAX_NAME), ("uri", 1024), ("synced", 40)):
        if key in src:
            source[key] = _label(src[key], f"The source {key}", limit)
    if "name" in source and not _ASCII_NAME.match(source["name"]):
        raise StructuredError("The source name must be a file name without path characters")
    if "sha256" in src:
        if not isinstance(src["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", src["sha256"]):
            raise StructuredError("The source hash must be a SHA-256 in hexadecimal")
        source["sha256"] = src["sha256"]
    if source["mode"] == "linked" and "name" not in source:
        raise StructuredError("A linked source needs the file name")
    out: dict[str, Any] = {"version": VERSION, "format": fmt, "source": source}
    if "last_valid" in ext:
        out["last_valid"] = _text(ext["last_valid"], "The last valid source", MAX_TEXT)
    out["view"] = ext.get("view", "diagram")
    if out["view"] not in VIEWS:
        raise StructuredError(f"The view must be one of {', '.join(VIEWS)}")
    out["theme"] = ext.get("theme", "light")
    if out["theme"] not in THEMES:
        raise StructuredError(f"The theme must be one of {', '.join(THEMES)}")
    pres = ext.get("presentation", {})
    if not isinstance(pres, dict) or set(pres) - {"orientation", "collapsed", "expanded", "manual", "treeOpen", "treeClosed", "autoLimit", "maxRows"}:
        raise StructuredError("The presentation settings are not valid")
    clean: dict[str, Any] = {}
    if "orientation" in pres:
        if pres["orientation"] not in ("LR", "RL", "TB", "BT"):
            raise StructuredError("The orientation must be LR, RL, TB or BT")
        clean["orientation"] = pres["orientation"]
    for key in ("collapsed", "expanded", "treeOpen", "treeClosed"):
        if key in pres:
            clean[key] = _plist(pres[key], key)
    if "manual" in pres:
        manual = pres["manual"]
        if not isinstance(manual, dict) or len(manual) > MAX_STATE:
            raise StructuredError("The manual positions are not valid")
        for ptr, xy in manual.items():
            if not (isinstance(ptr, str) and len(ptr) <= 4096 and isinstance(xy, list) and len(xy) == 2
                    and all(isinstance(v, (int, float)) and not isinstance(v, bool) and abs(v) <= 100_000 for v in xy)):
                raise StructuredError("A manual position must be two numbers within ±100,000")
        clean["manual"] = manual
    for key, low, high in (("autoLimit", 10, 20_000), ("maxRows", 1, 50)):
        if key in pres:
            if not isinstance(pres[key], int) or isinstance(pres[key], bool) or not low <= pres[key] <= high:
                raise StructuredError(f"{key} must be a whole number from {low} to {high}")
            clean[key] = pres[key]
    out["presentation"] = clean
    schema = ext.get("schema")
    if schema is not None:
        if not isinstance(schema, dict) or set(schema) - {"text", "name"} or "text" not in schema:
            raise StructuredError("A schema needs its text")
        out["schema"] = {"text": _text(schema["text"], "The schema", MAX_SCHEMA_TEXT)}
        if "name" in schema:
            out["schema"]["name"] = _label(schema["name"], "The schema name")
    if "profile" in ext and ext["profile"] is not None:
        if fmt != "markdown":
            raise StructuredError("Profiles apply to Markdown documents")
        prof = ext["profile"]
        if isinstance(prof, str):
            if prof not in BUILTIN_PROFILES:
                raise StructuredError(f"There is no profile named {prof!r}")
        else:
            problems = check_profile(prof)
            if problems:
                raise StructuredError("The profile is not valid: " + problems[0])
            if len(json.dumps(prof)) > 100_000:
                raise StructuredError("The profile is too large")
        out["profile"] = prof
    if "inferred" in ext:
        if not isinstance(ext["inferred"], bool):
            raise StructuredError("inferred must be true or false")
        out["inferred"] = ext["inferred"]
    if "render" in ext:
        r = ext["render"]
        if not isinstance(r, dict) or set(r) - {"hash", "width", "height", "alt", "error", "view", "theme"}:
            raise StructuredError("The render record is not valid")
        out["render"] = {k: v for k, v in r.items() if isinstance(v, (str, int, float))}
    return out


def new_ext(fmt: str, text: str, *, name: str | None = None, view: str = "diagram", theme: str = "light", mode: str = "embedded",
            uri: str | None = None, schema: str | None = None, profile: str | dict[str, Any] | None = None) -> dict[str, Any]:
    source: dict[str, Any] = {"mode": mode, "text": text}
    if name:
        source["name"] = name
    if uri:
        source["uri"] = uri
    if mode == "linked":
        source["sha256"] = text_hash(text)
    ext: dict[str, Any] = {"version": VERSION, "format": fmt, "source": source, "view": view, "theme": theme, "presentation": {}}
    if schema:
        ext["schema"] = {"text": schema}
    if profile:
        ext["profile"] = profile
    return validate_ext(ext)


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def detect_format(name: str | None, text: str) -> str:
    """The format a file is: by extension when it has one of ours, otherwise by looking at it (JSON if it parses, Markdown if it starts like it)."""
    if name:
        fmt = format_for(name)
        if fmt:
            return fmt
    stripped = text.lstrip()
    if stripped[:1] in ("{", "["):
        return "json"                                  # it looks like JSON: if it is broken, say so as JSON rather than guess another format
    if stripped.startswith(("#", "---\n", "---\r\n")) and not stripped.startswith("---\n- "):
        return "markdown"
    if parse(text, "yaml", EXT_LIMITS).model is not None and re.search(r"^\s*[\w\"'-][^\n:]*:\s", text, re.M):
        return "yaml"
    return "markdown"


# -- loading ----------------------------------------------------------------------------------------------------------------------------------
_CACHE: "OrderedDict[tuple[str, str], Any]" = OrderedDict()
_CACHE_LOCK = threading.Lock()
_CACHE_MAX = 16


def parsed(text: str, fmt: str):
    """A parse result for ``text``, shared between requests. Models are read-only here; editing builds a new one."""
    key = (fmt, text_hash(text))
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit is not None:
            _CACHE.move_to_end(key)
            return hit
    result = parse(text, fmt, EXT_LIMITS)
    with _CACHE_LOCK:
        _CACHE[key] = result
        while len(_CACHE) > _CACHE_MAX:
            _CACHE.popitem(last=False)
    return result


@dataclass(slots=True)
class Loaded:
    model: Model | None            # the model the views show: the current text when it is valid, otherwise the last valid text
    stale: bool                    # the current text does not parse; ``model`` is from ``last_valid``
    text: str                      # the current text, exactly as the person has it
    diagnostics: list[Diagnostic]  # of the current text


def load(ext: dict[str, Any]) -> Loaded:
    text, fmt = ext["source"]["text"], ext["format"]
    result = parsed(text, fmt)
    if result.model is not None:
        return Loaded(result.model, False, text, list(result.model.diagnostics))
    last = ext.get("last_valid")
    model = parsed(last, fmt).model if last is not None else None
    return Loaded(model, True, text, list(result.diagnostics))


def presentation(ext: dict[str, Any], model: Model | None) -> Presentation:
    return Presentation.from_json(model, ext.get("presentation") or {}) if model is not None else Presentation()


def source_state(ext: dict[str, Any]) -> dict[str, Any]:
    src = ext["source"]
    out = {"mode": src["mode"], "name": src.get("name"), "uri": src.get("uri"), "chars": len(src["text"]), "lines": src["text"].count("\n") + 1,
           "synced": src.get("synced")}
    if src["mode"] == "linked":
        out["modified"] = src.get("sha256") != text_hash(src["text"])
    return out


# -- schema and validation -----------------------------------------------------------------------------------------------------------------
def schema_info(ext: dict[str, Any]) -> SchemaInfo | None:
    s = ext.get("schema")
    if not s:
        return None
    return SchemaInfo("authoritative", s["text"], s.get("name") or "embedded")


def validation_report(ext: dict[str, Any], loaded: Loaded) -> dict[str, Any]:
    """Every kind of finding in one list, kept apart by ``kind``. A stale source reports its syntax errors and nothing else is run."""
    if loaded.model is None or loaded.stale:
        syntax = [d.as_dict() for d in loaded.diagnostics]
        counts = {"error": sum(d["severity"] == "error" for d in syntax), "warning": 0, "info": 0}
        return {"diagnostics": syntax, "counts": counts, "by_kind": {"syntax": len(syntax)}, "ran": {}, "valid": False, "stale": True}
    model = loaded.model
    inferred = infer_schema(model) if ext.get("inferred") and model.format != "markdown" else None
    report = collect(model, schema=schema_info(ext), inferred=inferred, profile=ext.get("profile") if model.format == "markdown" else None,
                     limits=EXT_LIMITS)
    report["stale"] = False
    return report


# -- views ------------------------------------------------------------------------------------------------------------------------------------
def _schema_view(ext: dict[str, Any], model: Model, pres: Presentation) -> dict[str, Any]:
    if model.format == "markdown":
        prof = ext.get("profile")
        if isinstance(prof, str):
            prof = BUILTIN_PROFILES[prof]
        rows = ([f"{i + 1}. {r.get('rule')}" + (f" {r.get('title') or r.get('level') or ''}".rstrip()) for i, r in enumerate(prof["rules"])]
                if prof else ["No structural profile is selected.", "Choose one in the Validation group:"] + [p["name"] for p in list_profiles()])
        return {"view": "message", "lines": [f"Profile: {prof.get('title', prof.get('name'))}" if prof else "Markdown structure"] + rows, "provenance": "profile"}
    info = schema_info(ext)
    kind = "authoritative"
    schema: Any
    if info is not None:
        try:
            schema = json.loads(info.schema)
        except (ValueError, RecursionError):
            return {"view": "message", "lines": ["The schema is not valid JSON.", "Fix it in the Validation group."], "provenance": "authoritative"}
    else:
        schema, kind = infer_schema(model).schema, "inferred"
    out = schema_geometry(schema, Presentation(orientation=pres.orientation, max_rows=pres.max_rows), kind=kind)
    return out


def view_payload(ext: dict[str, Any], *, view: str | None = None, offset: int = 0, limit: int = 200, depth: int = 2) -> dict[str, Any]:
    """Everything the client needs to draw one view: geometry (diagram, schema), rows (tree) or the text (source), with the validation report."""
    loaded = load(ext)
    which = view or ext["view"]
    if which not in VIEWS:
        raise StructuredError("Unknown view")
    report = validation_report(ext, loaded)
    out: dict[str, Any] = {"format": ext["format"], "view": which, "stale": loaded.stale, "source": source_state(ext), "report": report,
                           "theme": ext["theme"], "settings": {"schema": bool(ext.get("schema")), "inferred": bool(ext.get("inferred")),
                                                               "profile": ext.get("profile") if isinstance(ext.get("profile"), str) else bool(ext.get("profile"))}}
    if which == "source":
        out["text"] = loaded.text
        return out
    if loaded.model is None:
        out["empty"] = "The source cannot be shown until it is valid."
        return out
    pres = presentation(ext, loaded.model)
    out["presentation"] = pres.to_json(loaded.model)
    if which == "diagram":
        out["geometry"] = geometry(loaded.model, pres)
    elif which == "tree":
        out["tree"] = tree_rows(loaded.model, pres, offset=max(0, offset), limit=max(1, min(limit, 1000)), default_depth=depth)
    else:
        out["geometry"] = _schema_view(ext, loaded.model, pres)
    return out


NODE_TEXT_LIMIT = 20_000
_CONTAINERS = {"object": "object", "mapping": "object", "array": "array", "sequence": "array"}


def _yaml_scalar_type(node: Any) -> str:
    t = (node.meta or {}).get("type", "str")
    return {"str": "string", "int": "number", "float": "number", "bool": "boolean", "null": "null"}.get(t, "string")


def node_info(ext: dict[str, Any], pointer: str) -> dict[str, Any]:
    """What an editing field needs about one node: its full value (decoded, never clipped), its type, its place among its siblings and what it is
    inside. The diagram shows clipped source text; this is the exact data. A string is returned without its quotes."""
    loaded = load(ext)
    if loaded.model is None:
        raise StructuredError("The source is not valid, so there is nothing to select.", "stale")
    model = loaded.model
    try:
        node = model.resolve(pointer)
    except ValueError as exc:
        raise StructuredError(str(exc), "bad_path") from exc
    if node is None:
        raise StructuredError(f"There is nothing at {pointer!r}", "no_such_path")
    parent = model.nodes.get(node.parent) if node.parent is not None else None
    raw = model.source[node.start:node.end]
    kind = node.kind
    editable = model.format != "markdown"
    if kind in _CONTAINERS:
        vtype, value = _CONTAINERS[kind], ""
    elif model.format == "json" and kind in ("string", "number", "boolean", "null"):
        vtype = kind
        value = json.loads(raw) if kind == "string" else raw
    elif model.format == "yaml" and kind == "scalar":
        vtype = _yaml_scalar_type(node)
        value = raw
        try:
            decoded = YAML(typ="safe", pure=True).load(raw)
            value = decoded if isinstance(decoded, str) else raw
        except Exception:                                                  # a block scalar that needs its context: show the text as written
            value = raw
    else:
        vtype, value, editable = kind, raw, False                          # alias, markdown blocks, anything else: read-only here
    truncated = len(raw) > NODE_TEXT_LIMIT
    return {"path": pointer, "kind": kind, "type": vtype, "value": value[:NODE_TEXT_LIMIT] if isinstance(value, str) else "", "raw": raw[:NODE_TEXT_LIMIT],
            "truncated": truncated, "container": kind in _CONTAINERS, "editable": editable and not truncated and kind not in ("alias",),
            "key": node.key, "index": node.index, "count": len(parent.children) if parent is not None else 1,
            "parent": pointer.rsplit("/", 1)[0] if pointer else None, "parent_kind": _CONTAINERS.get(parent.kind, parent.kind) if parent is not None else None}


def picture_geometry(ext: dict[str, Any]) -> dict[str, Any]:
    """The geometry that becomes the picture in the page for the element's current view."""
    loaded = load(ext)
    which = ext["view"]
    if which == "source":
        return {"view": "source", "text": loaded.text, "max_lines": 60}
    if loaded.model is None:
        lines = ["Structured data", "The source is not valid yet."] + [clip_line(d.message) for d in loaded.diagnostics[:3]]
        return {"view": "message", "lines": lines}
    pres = presentation(ext, loaded.model)
    if which == "diagram":
        # The picture in the page is an overview: a drawing of hundreds of boxes is a ribbon too tall to read at page width. The editor shows more
        # (its own limit); boxes left out are counted on their parent ("+N hidden"), and expanding a box in the editor includes it here.
        return geometry(loaded.model, dataclasses.replace(pres, auto_limit=min(pres.auto_limit, PICTURE_BOXES)))
    if which == "tree":
        return tree_rows(loaded.model, pres, limit=80)
    g = _schema_view(ext, loaded.model, pres)
    return g


def clip_line(text: str, n: int = 70) -> str:
    text = _CONTROL.sub(" ", text)
    return text if len(text) <= n else text[:n - 1] + "…"


PICTURE_PIXELS = 12_000_000
PICTURE_BOXES = 80
PICTURE_SIDE = 16_000  # below the renderer's own limit on either side of a PNG


def picture(ext: dict[str, Any]) -> tuple[bytes, dict[str, Any]]:
    """The picture for the page: a PNG at a resolution that suits print, bounded in size. Returns the bytes and the record kept in ``render``."""
    geom = picture_geometry(ext)
    theme = theme_for(ext["theme"])
    try:
        canvas = primitives(geom, theme, title=title_for(ext, geom))
    except RenderError as exc:
        note = {"view": "message", "lines": ["Too large to preview", "Collapse some boxes, or export SVG or PDF."]}
        canvas = primitives(note, theme)
        geom = note
        error = str(exc)
    else:
        error = ""
    scale = 3.0
    if canvas.width * canvas.height * scale * scale > PICTURE_PIXELS:
        scale = max(0.25, (PICTURE_PIXELS / (canvas.width * canvas.height)) ** 0.5)
    longest = max(canvas.width, canvas.height)
    if longest * scale > PICTURE_SIDE:
        scale = max(0.25, PICTURE_SIDE / longest)
    record: dict[str, Any] = {"hash": hashlib.sha256(json.dumps(geom, sort_keys=True, default=str).encode()).hexdigest()[:24],
                              "width": round(canvas.width), "height": round(canvas.height), "alt": alt_for(ext, geom), "view": ext["view"], "theme": ext["theme"]}
    if error:
        record["error"] = error
    try:
        return to_png(canvas, scale), record
    except RenderError as exc:
        record["error"] = str(exc)
        note = {"view": "message", "lines": ["Too large to preview", "Collapse some boxes, or export SVG or PDF."]}
        return to_png(primitives(note, theme), 2.0), record


def title_for(ext: dict[str, Any], geom: dict[str, Any]) -> str:
    name = ext["source"].get("name")
    base = {"diagram": "Node diagram", "tree": "Outline", "schema": "Schema diagram", "source": "Source"}[ext["view"]]
    return f"{base} of {name}" if name else f"{base} of {ext['format'].upper() if ext['format'] != 'markdown' else 'Markdown'} data"


def alt_for(ext: dict[str, Any], geom: dict[str, Any]) -> str:
    title = title_for(ext, geom)
    if geom.get("view") in ("diagram", "schema"):
        return f"{title}: {len(geom['boxes'])} boxes and {len(geom['edges'])} connections."[:1900]
    if geom.get("view") == "tree":
        return f"{title}: {geom['total']} rows."
    if geom.get("view") == "source":
        return f"{title}: {geom['text'].count(chr(10)) + 1} lines of text."
    return f"{title}."


# -- exports ----------------------------------------------------------------------------------------------------------------------------------
def export_view(ext: dict[str, Any], fmt: str, *, view: str | None = None, theme: str | None = None, scale: float = 2.0) -> tuple[bytes, str, str]:
    """SVG, PNG or PDF of a view, or the source in its original format. Returns (bytes, file name, media type)."""
    name = ext["source"].get("name") or {"json": "data.json", "yaml": "data.yaml", "markdown": "document.md"}[ext["format"]]
    stem = name.rsplit(".", 1)[0] if "." in name else name
    if fmt == "source":
        media = {"json": "application/json", "yaml": "application/yaml", "markdown": "text/markdown"}[ext["format"]]
        return ext["source"]["text"].encode("utf-8"), name, media + "; charset=utf-8"
    sub = dict(ext)
    if view:
        if view not in VIEWS:
            raise StructuredError("Unknown view")
        sub["view"] = view
    if theme:
        sub["theme"] = theme
    geom = picture_geometry(sub)
    if geom.get("view") == "tree":
        geom = tree_rows(load(sub).model, presentation(sub, load(sub).model), limit=100_000) if load(sub).model else geom
    elif geom.get("view") == "source":
        geom = {**geom, "max_lines": 100_000}
    try:
        data = render(geom, fmt, theme=sub["theme"], title=title_for(sub, geom), scale=scale)
    except RenderError as exc:
        raise StructuredError(str(exc), "too_large") from exc
    media = {"svg": "image/svg+xml", "png": "image/png", "pdf": "application/pdf"}[fmt]
    return data, f"{stem}-{sub['view']}.{fmt}", media


# -- editing ----------------------------------------------------------------------------------------------------------------------------------
def _with_text(ext: dict[str, Any], text: str, previous: Loaded | None = None) -> dict[str, Any]:
    """The element with new source text. The last valid text is kept while the current one does not parse; it is dropped as soon as it does."""
    out = json.loads(json.dumps(ext))
    out["source"]["text"] = text
    ok = parsed(text, ext["format"]).model is not None
    if ok:
        out.pop("last_valid", None)
    else:
        prior = previous or load(ext)
        if prior.model is not None:
            out["last_valid"] = prior.model.source
    return out


_ID_KEYS = ("node", "parent")


def _structural_op(op: Any) -> dict[str, Any]:
    if not isinstance(op, dict):
        raise StructuredError("An edit must be an object")
    bad = [k for k in _ID_KEYS if k in op]
    if bad:
        raise StructuredError("Edits address elements by JSON Pointer ('path', 'parent_path'), not by id")
    if op.get("op") == "batch":
        subs = op.get("ops")
        if not isinstance(subs, list):
            raise StructuredError("A batch needs a list of operations")
        return {**op, "ops": [_structural_op(s) for s in subs]}
    return op


def _bulk(model: Model, mode: str, level: int | None, pres: Presentation) -> None:
    containers = [n for n in model.walk() if n.kind in ("object", "array", "mapping", "sequence", "stream", "section") or (model.format == "markdown" and n.kind == "heading")]
    if mode == "collapse_all":
        pres.collapsed = {n.id for n in containers if n.parent is not None and any(model.nodes[c].kind in ("object", "array", "mapping", "sequence") for c in n.children)}
        pres.expanded.clear()
    elif mode == "expand_all":
        pres.collapsed.clear()
        pres.expanded = {n.id for n in containers}
    elif mode == "expand_level":
        depth = max(0, level or 0)
        pres.expanded.clear()
        pres.collapsed = {n.id for n in containers if model.depth(n) >= depth and any(model.nodes[c].kind in ("object", "array", "mapping", "sequence") for c in n.children)}
    elif mode == "reset":
        pres.collapsed.clear()
        pres.expanded.clear()


def apply_action(ext: dict[str, Any], action: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """One change to the element. Returns (new element, result); the result carries what the interface needs next (the pointer to select, the undo label).
    Raises :class:`StructuredError`; the element is never changed in place."""
    if not isinstance(action, dict):
        raise StructuredError("An action must be an object")
    kind = action.get("kind")
    ext = validate_ext(ext)
    out = json.loads(json.dumps(ext))
    result: dict[str, Any] = {"label": "Edit structured data"}
    loaded = load(ext)
    pres = presentation(ext, loaded.model)

    if kind == "source":
        text = _text(action.get("text"), "The source", MAX_TEXT)
        if text == ext["source"]["text"]:
            return ext, {"label": "Edit structured data", "unchanged": True}
        out = _with_text(ext, text, loaded)
        result["label"] = "Edit source"
        result["valid"] = parsed(text, ext["format"]).model is not None
        return validate_ext(out), result

    if kind == "edit":
        if loaded.stale or loaded.model is None:
            raise StructuredError("Fix the source first: it is not valid, so structural edits are paused.", "stale")
        op = _structural_op(action.get("op"))
        try:
            res = apply_edit(loaded.model, op, EXT_LIMITS)
        except EditError as exc:
            raise StructuredError(exc.message, "edit." + exc.code) from exc
        for key in ("collapsed", "expanded", "tree_open", "tree_closed"):
            setattr(pres, key, {i for i in getattr(pres, key) if i in res.model.nodes})
        pres.manual = {i: xy for i, xy in pres.manual.items() if i in res.model.nodes}
        out["source"]["text"] = res.source
        out.pop("last_valid", None)
        out["presentation"] = pres.to_json(res.model)
        if res.select is not None and res.select in res.model.nodes:
            result["select"] = pointer(res.model.path_of(res.select))
        result["label"] = res.label
        result["changed"] = list(res.changed)
        return validate_ext(out), result

    if loaded.model is None and kind in ("collapse", "bulk", "move_box", "tree", "orientation", "reset_layout"):
        raise StructuredError("The source is not valid, so there is nothing to lay out.", "stale")

    if kind == "view":
        out["view"] = action.get("view")
        result["label"] = "Change view"
    elif kind == "theme":
        out["theme"] = action.get("theme")
        result["label"] = "Change theme"
    elif kind == "orientation":
        pres.orientation = action.get("orientation")
        out["presentation"] = pres.to_json(loaded.model)
        result["label"] = "Change orientation"
    elif kind == "collapse":
        paths = action.get("paths")
        state = action.get("state")
        if not isinstance(paths, list) or len(paths) > 1000 or state not in ("collapsed", "expanded", "default"):
            raise StructuredError("Collapse needs a list of pointers and a state")
        for ptr in paths:
            try:
                node = loaded.model.resolve(parse_pointer(ptr)) if isinstance(ptr, str) else None
            except ValueError:
                node = None
            if node is None:
                raise StructuredError(f"There is nothing at {ptr!r}", "no_such_path")
            pres.collapsed.discard(node.id)
            pres.expanded.discard(node.id)
            if state == "collapsed":
                pres.collapsed.add(node.id)
            elif state == "expanded":
                pres.expanded.add(node.id)
        out["presentation"] = pres.to_json(loaded.model)
        result["label"] = "Collapse or expand"
    elif kind == "bulk":
        if action.get("mode") not in ("collapse_all", "expand_all", "expand_level", "reset"):
            raise StructuredError("Unknown bulk action")
        _bulk(loaded.model, action["mode"], action.get("level") if isinstance(action.get("level"), int) else None, pres)
        out["presentation"] = pres.to_json(loaded.model)
        result["label"] = "Collapse or expand"
    elif kind == "tree":
        paths = action.get("paths")
        state = action.get("state")
        if not isinstance(paths, list) or len(paths) > 1000 or state not in ("open", "closed", "default"):
            raise StructuredError("The tree action needs a list of pointers and a state")
        for ptr in paths:
            node = loaded.model.resolve(parse_pointer(ptr)) if isinstance(ptr, str) else None
            if node is None:
                raise StructuredError(f"There is nothing at {ptr!r}", "no_such_path")
            pres.tree_open.discard(node.id)
            pres.tree_closed.discard(node.id)
            if state == "open":
                pres.tree_open.add(node.id)
            elif state == "closed":
                pres.tree_closed.add(node.id)
        out["presentation"] = pres.to_json(loaded.model)
        result["label"] = "Open or close"
    elif kind == "move_box":
        ptr, x, y = action.get("path"), action.get("x"), action.get("y")
        node = loaded.model.resolve(parse_pointer(ptr)) if isinstance(ptr, str) else None
        if node is None or not all(isinstance(v, (int, float)) and not isinstance(v, bool) and abs(v) <= 100_000 for v in (x, y)):
            raise StructuredError("Moving a box needs the pointer of an existing box and two coordinates")
        pres.manual[node.id] = (float(x), float(y))
        out["presentation"] = pres.to_json(loaded.model)
        result["label"] = "Move box"
    elif kind == "reset_layout":
        pres.manual.clear()
        out["presentation"] = pres.to_json(loaded.model)
        result["label"] = "Reset layout"
    elif kind == "schema":
        if action.get("text") is None:
            out.pop("schema", None)
        else:
            out["schema"] = {"text": action.get("text")}
            if action.get("name") is not None:
                out["schema"]["name"] = action["name"]
        result["label"] = "Change schema"
    elif kind == "infer_schema":
        if loaded.model is None:
            raise StructuredError("The source is not valid, so nothing can be inferred.", "stale")
        info = infer_schema(loaded.model)
        out["schema"] = {"text": json.dumps(info.schema, indent=2, ensure_ascii=False), "name": "inferred-schema.json"} if action.get("adopt") else out.get("schema")
        out["inferred"] = True
        result["label"] = "Infer schema"
        result["inferred"] = info.schema
    elif kind == "inferred":
        out["inferred"] = bool(action.get("value"))
        result["label"] = "Inferred schema"
    elif kind == "profile":
        prof = action.get("profile")
        if prof is None:
            out.pop("profile", None)
        else:
            out["profile"] = prof
        result["label"] = "Change profile"
    elif kind == "relink":
        text = _text(action.get("text"), "The source", MAX_TEXT)
        src = out["source"]
        src.update({"mode": "linked", "name": action.get("name") or src.get("name") or {"json": "data.json", "yaml": "data.yaml", "markdown": "document.md"}[ext["format"]]})
        if action.get("uri") is not None:
            src["uri"] = action["uri"]
        if action.get("synced") is not None:
            src["synced"] = action["synced"]
        src["sha256"] = text_hash(text)
        out = _with_text({**out, "source": src}, text, loaded)
        result["label"] = "Update from file"
    elif kind == "unlink":
        out["source"] = {"mode": "embedded", "text": out["source"]["text"], **({"name": out["source"]["name"]} if out["source"].get("name") else {})}
        result["label"] = "Embed source"
    elif kind == "format":
        raise StructuredError("The format of a source cannot change; insert a new element for another format.")
    else:
        raise StructuredError(f"Unknown action {kind!r}")
    return validate_ext(out), result


def apply_actions(ext: dict[str, Any], actions: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not isinstance(actions, list) or not actions or len(actions) > MAX_ACTIONS:
        raise StructuredError(f"Send between 1 and {MAX_ACTIONS} actions")
    results = []
    for a in actions:
        ext, r = apply_action(ext, a)
        results.append(r)
    return ext, results
