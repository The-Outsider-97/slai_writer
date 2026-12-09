"""Drawing geometry as SVG, PNG and PDF.

``diagram.geometry`` / ``schema_geometry`` / ``tree_rows`` give plain data. This module turns it into a list of drawing primitives (rectangles, text,
polylines, arrowheads) once, and three backends paint the same list, so the three formats cannot disagree about what a diagram looks like.

Safety: nothing from the document is ever interpreted. Text is escaped for XML and stripped of characters XML forbids; the SVG has no script, no
``style`` element, no external reference, no ``foreignObject`` and no event attribute (``tests`` assert this on hostile input). Raster and PDF output are
bounded in size.
"""
from __future__ import annotations

import io
import math
import os
import re
from dataclasses import dataclass
from typing import Any
from xml.sax.saxutils import escape, quoteattr

from .diagram import CELL, HEADER, LINE, MAX_CHARS, PAD_X, cells, clip

MARGIN = 24.0
FONT_PX = 12.0
MAX_RASTER_PIXELS = 64_000_000
MAX_RASTER_SIDE = 16_384
MAX_PRIMITIVES = 400_000
_XML_BAD = re.compile("[^\u0009\u000a\u000d\u0020-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


class RenderError(ValueError):
    """The drawing cannot be produced (too large, unknown theme)."""


# -- themes --------------------------------------------------------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class Theme:
    name: str
    background: str
    box: str
    header: str
    border: str
    title: str
    key: str
    string: str
    number: str
    boolean: str
    null: str
    alias: str
    more: str
    code: str
    edge: str
    ref_edge: str
    link_edge: str
    dashed_border: str


THEMES = {
    "light": Theme("light", "#ffffff", "#f8fafc", "#e2e8f0", "#64748b", "#0f172a", "#475569", "#166534", "#1d4ed8", "#9a3412", "#6b21a8", "#86198f",
                   "#475569", "#0f172a", "#475569", "#b45309", "#0e7490", "#b45309"),
    "dark": Theme("dark", "#0f172a", "#1e293b", "#334155", "#94a3b8", "#f8fafc", "#cbd5e1", "#86efac", "#93c5fd", "#fdba74", "#d8b4fe", "#f0abfc",
                  "#cbd5e1", "#f8fafc", "#94a3b8", "#fbbf24", "#67e8f9", "#fbbf24"),
    "print": Theme("print", "#ffffff", "#ffffff", "#e5e5e5", "#000000", "#000000", "#333333", "#000000", "#000000", "#000000", "#000000", "#000000",
                   "#333333", "#000000", "#000000", "#000000", "#000000", "#000000"),
}


def contrast(a: str, b: str) -> float:
    def lum(c: str) -> float:
        r, g, bl = (int(c[i:i + 2], 16) / 255 for i in (1, 3, 5))
        f = lambda v: v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
        return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(bl)
    la, lb = sorted((lum(a), lum(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def theme_for(name: str) -> Theme:
    try:
        return THEMES[name]
    except KeyError:
        raise RenderError(f"unknown theme {name!r}; use one of {', '.join(THEMES)}") from None


# -- primitives ----------------------------------------------------------------------------------------------------------------------------
@dataclass(slots=True)
class Prim:
    kind: str                                  # rect | text | line | tri
    pts: tuple[float, ...]
    color: str = "#000000"
    fill: str = ""
    width: float = 1.0
    dash: tuple[float, ...] = ()
    text: str = ""
    bold: bool = False
    anchor: str = "start"
    radius: float = 0.0
    group: str = ""                            # data-id of the box / edge, for the client's hit testing and accessible labels


@dataclass(slots=True)
class Canvas:
    width: float
    height: float
    ox: float
    oy: float
    prims: list[Prim]
    title: str
    desc: str


def clean(text: str) -> str:
    return _XML_BAD.sub("\ufffd", text)


def _value_color(th: Theme, kind: str) -> str:
    return {"string": th.string, "number": th.number, "boolean": th.boolean, "null": th.null, "alias": th.alias, "more": th.more, "code": th.code}.get(kind, th.string)


def flatten(path: list[list[float]], radius: float = 8.0, steps: int = 14) -> list[tuple[float, float]]:
    """A smooth polyline for an edge: an S-curve for a straight connector, rounded corners for an elbow."""
    pts = [(float(x), float(y)) for x, y in path]
    if len(pts) == 2:
        (x0, y0), (x1, y1) = pts
        if abs(x1 - x0) < 1e-6 or abs(y1 - y0) < 1e-6:
            return [(round(x0, 2), round(y0, 2)), (round(x1, 2), round(y1, 2))]
        horizontal = abs(x1 - x0) >= abs(y1 - y0)
        c = ((x0 + x1) / 2, y0, (x0 + x1) / 2, y1) if horizontal else (x0, (y0 + y1) / 2, x1, (y0 + y1) / 2)
        out = []
        for i in range(steps + 1):
            t = i / steps
            u = 1 - t
            out.append((round(u ** 3 * x0 + 3 * u * u * t * c[0] + 3 * u * t * t * c[2] + t ** 3 * x1, 2),
                        round(u ** 3 * y0 + 3 * u * u * t * c[1] + 3 * u * t * t * c[3] + t ** 3 * y1, 2)))
        return out
    out = [pts[0]]
    for i in range(1, len(pts) - 1):
        (ax, ay), (bx, by), (cx, cy) = pts[i - 1], pts[i], pts[i + 1]
        l1, l2 = math.hypot(bx - ax, by - ay), math.hypot(cx - bx, cy - by)
        r = min(radius, l1 / 2, l2 / 2)
        if r < 0.5 or l1 == 0 or l2 == 0:
            out.append((bx, by))
            continue
        p = (bx + (ax - bx) * r / l1, by + (ay - by) * r / l1)
        q = (bx + (cx - bx) * r / l2, by + (cy - by) * r / l2)
        for j in range(steps // 2 + 1):
            t = j / (steps // 2)
            u = 1 - t
            out.append((u * u * p[0] + 2 * u * t * bx + t * t * q[0], u * u * p[1] + 2 * u * t * by + t * t * q[1]))
    out.append(pts[-1])
    return [(round(x, 2), round(y, 2)) for x, y in out]


def _arrow(points: list[tuple[float, float]], size: float = 7.0) -> tuple[float, ...]:
    (x0, y0), (x1, y1) = points[-2] if len(points) > 1 else points[-1], points[-1]
    d = math.hypot(x1 - x0, y1 - y0) or 1.0
    ux, uy = (x1 - x0) / d, (y1 - y0) / d
    bx, by = x1 - ux * size, y1 - uy * size
    return (round(x1, 2), round(y1, 2), round(bx - uy * size / 2, 2), round(by + ux * size / 2, 2), round(bx + uy * size / 2, 2), round(by - ux * size / 2, 2))


def primitives(geom: dict[str, Any], th: Theme, *, title: str = "", desc: str = "") -> Canvas:
    view = geom.get("view")
    if view == "tree":
        return _tree_canvas(geom, th, title, desc)
    if view == "source":
        return _source_canvas(geom, th, title, desc)
    if view == "message":
        return _message_canvas(geom, th, title, desc)
    if view not in ("diagram", "schema"):
        raise RenderError("nothing to draw")
    if len(geom["boxes"]) + len(geom["edges"]) > MAX_PRIMITIVES // 8:
        raise RenderError("the drawing is too large to export; collapse some boxes first")
    x0, y0, x1, y1 = geom["bounds"]
    ox, oy = MARGIN - x0, MARGIN - y0
    prims: list[Prim] = [Prim("rect", (0, 0, round(x1 - x0 + 2 * MARGIN, 2), round(y1 - y0 + 2 * MARGIN, 2)), fill=th.background, color=th.background, width=0, group="background")]
    for e in geom["edges"]:
        pts = [(x + ox, y + oy) for x, y in flatten(e["path"])]
        if len(pts) < 2:
            continue
        kind = e["kind"]
        color = th.edge if kind == "child" else th.link_edge if kind == "link" else th.ref_edge
        dash = () if kind == "child" else (4.0, 3.0) if kind != "link" else (1.5, 3.0)
        group = f"e{e['from']}-{e['to']}"
        prims.append(Prim("line", tuple(round(v, 2) for p in pts for v in p), color=color, width=1.4, dash=dash, group=group))
        if kind != "child":
            prims.append(Prim("tri", tuple(round(v, 2) for v in _arrow(pts)), color=color, fill=color, group=group))
        if e.get("label") and kind != "child":
            mx, my = pts[len(pts) // 2]
            prims.append(Prim("text", (round(mx + 4, 2), round(my - 4, 2)), color=color, text=clip(str(e["label"]), 24)))
    for b in geom["boxes"]:
        x, y, w, h = b["x"] + ox, b["y"] + oy, b["w"], b["h"]
        border = th.dashed_border if b.get("dashed") else th.border
        gid = f"b{b['id']}"
        prims.append(Prim("rect", (round(x, 2), round(y, 2), w, h), color=border, fill=th.box, width=1.4, radius=6, dash=(5.0, 3.0) if b.get("dashed") else (), group=gid))
        prims.append(Prim("rect", (round(x + 0.7, 2), round(y + 0.7, 2), round(w - 1.4, 2), round(HEADER - 1.4, 2)), color=th.header, fill=th.header, width=0, radius=5, group=gid))
        badge = b.get("badge") or ""
        title_text = clip(b["title"], max(4, MAX_CHARS - (cells(badge) + 1 if badge else 0)))
        prims.append(Prim("text", (round(x + PAD_X, 2), round(y + HEADER / 2 + 4.2, 2)), color=th.title, text=title_text, bold=True, group=gid))
        if badge:
            prims.append(Prim("text", (round(x + w - PAD_X, 2), round(y + HEADER / 2 + 4.2, 2)), color=th.key, text=badge, anchor="end", group=gid))
        ry = y + HEADER + 13.0
        if b.get("sub"):
            prims.append(Prim("text", (round(x + w - PAD_X, 2), round(y + h + 11, 2)), color=th.key, text=clip(b["sub"], 30), anchor="end", group=gid))
        for r in b["rows"]:
            kt = f"{r['k']}: " if r["k"] else ""
            vt = clip(r["v"], max(4, MAX_CHARS - cells(kt)))
            cx = x + PAD_X
            if kt:
                prims.append(Prim("text", (round(cx, 2), round(ry, 2)), color=th.key, text=kt, group=gid))
                cx += cells(kt) * CELL
            prims.append(Prim("text", (round(cx, 2), round(ry, 2)), color=_value_color(th, r["t"]), text=vt, group=gid))
            ry += LINE
        if b.get("hidden"):
            prims.append(Prim("text", (round(x + PAD_X, 2), round(ry, 2)), color=th.key, text=f"+{b['hidden']} hidden", bold=True, group=gid))
    cw, ch = round(x1 - x0 + 2 * MARGIN, 2), round(y1 - y0 + 2 * MARGIN, 2)
    return Canvas(cw, ch, ox, oy, prims, title or "Structured data diagram", desc or _describe(geom))


def _describe(geom: dict[str, Any]) -> str:
    kinds = {}
    for e in geom["edges"]:
        kinds[e["kind"]] = kinds.get(e["kind"], 0) + 1
    extra = ", ".join(f"{n} {k}" for k, n in sorted(kinds.items()) if k != "child")
    return f"{len(geom['boxes'])} boxes and {len(geom['edges'])} connections" + (f" ({extra})" if extra else "") + f", {geom.get('view', 'diagram')} view."


def _tree_canvas(geom: dict[str, Any], th: Theme, title: str, desc: str) -> Canvas:
    rows = geom["rows"]
    longest = 0
    prims: list[Prim] = []
    for i, r in enumerate(rows):
        marker = "▼ " if r["open"] else "▶ " if r["children"] else "  "
        label = clip(r["label"], 40)
        summary = clip(r["summary"], 40) if r["summary"] else ""
        x = MARGIN + r["depth"] * 2 * CELL * 2
        y = MARGIN + i * LINE + 13
        prims.append(Prim("text", (round(x, 2), y), color=th.key, text=marker, group=f"r{r['id']}"))
        lx = x + cells(marker) * CELL
        prims.append(Prim("text", (round(lx, 2), y), color=th.title, text=label, bold=bool(r["children"]), group=f"r{r['id']}"))
        end = lx + cells(label) * CELL
        if summary:
            prims.append(Prim("text", (round(end + CELL, 2), y), color=_value_color(th, "string" if r["kind"] in ("string", "scalar") else "number" if r["kind"] == "number"
                                                                                else "boolean" if r["kind"] == "boolean" else "null" if r["kind"] == "null" else "more"),
                              text=summary, group=f"r{r['id']}"))
            end += CELL + cells(summary) * CELL
        longest = max(longest, end)
    w = round(longest + MARGIN, 2)
    h = round(2 * MARGIN + max(1, len(rows)) * LINE, 2)
    prims.insert(0, Prim("rect", (0, 0, w, h), fill=th.background, color=th.background, width=0, group="background"))
    return Canvas(w, h, 0, 0, prims, title or "Structured data outline", desc or f"Outline of {geom['total']} rows, {len(rows)} shown.")


def _source_canvas(geom: dict[str, Any], th: Theme, title: str, desc: str) -> Canvas:
    """The source text as an image: line numbers and up to ``max_lines`` lines, long lines clipped. Colour carries nothing the text does not."""
    lines = geom["text"].split("\n")
    max_lines = geom.get("max_lines", 120)
    shown = lines[:max_lines]
    width_cells = max([cells(clip(l, 100)) for l in shown] + [10])
    gutter = len(str(len(lines))) + 2
    prims: list[Prim] = []
    for i, line in enumerate(shown):
        y = MARGIN + i * LINE + 13
        prims.append(Prim("text", (MARGIN, y), color=th.key, text=str(i + 1).rjust(gutter - 1)))
        prims.append(Prim("text", (round(MARGIN + gutter * CELL, 2), y), color=th.title, text=clip(line.replace("\t", "    "), 100)))
    if len(lines) > max_lines:
        prims.append(Prim("text", (round(MARGIN + gutter * CELL, 2), MARGIN + len(shown) * LINE + 13), color=th.key, text=f"… {len(lines) - max_lines} more lines", bold=True))
    rows = len(shown) + (1 if len(lines) > max_lines else 0)
    w = round(2 * MARGIN + (gutter + width_cells) * CELL, 2)
    h = round(2 * MARGIN + max(1, rows) * LINE, 2)
    prims.insert(0, Prim("rect", (0, 0, w, h), fill=th.background, color=th.background, width=0, group="background"))
    return Canvas(w, h, 0, 0, prims, title or "Source text", desc or f"Source text, {len(lines)} lines.")


def _message_canvas(geom: dict[str, Any], th: Theme, title: str, desc: str) -> Canvas:
    lines = [clip(l, 70) for l in geom["lines"]]
    w = round(2 * MARGIN + max(cells(l) for l in lines) * CELL, 2)
    h = round(2 * MARGIN + len(lines) * LINE, 2)
    prims = [Prim("rect", (0, 0, w, h), fill=th.background, color=th.background, width=0, group="background")]
    for i, l in enumerate(lines):
        prims.append(Prim("text", (MARGIN, MARGIN + i * LINE + 13), color=th.title if i == 0 else th.key, text=l, bold=i == 0))
    return Canvas(w, h, 0, 0, prims, title or lines[0], desc or " ".join(lines))


# -- SVG ---------------------------------------------------------------------------------------------------------------------------------------
FONT_FAMILY = "DejaVu Sans Mono, Menlo, Consolas, monospace"


def _n(v: float) -> str:
    s = f"{v:.2f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def to_svg(canvas: Canvas) -> str:
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{_n(canvas.width)}" height="{_n(canvas.height)}" viewBox="0 0 {_n(canvas.width)} {_n(canvas.height)}" '
           f'role="img" aria-labelledby="t d" font-family={quoteattr(FONT_FAMILY)} font-size="{_n(FONT_PX)}">',
           f"<title id=\"t\">{escape(clean(canvas.title))}</title><desc id=\"d\">{escape(clean(canvas.desc))}</desc>"]
    for p in canvas.prims:
        dash = f' stroke-dasharray="{" ".join(_n(d) for d in p.dash)}"' if p.dash else ""
        if p.kind == "rect":
            x, y, w, h = p.pts
            rx = f' rx="{_n(p.radius)}"' if p.radius else ""
            out.append(f'<rect x="{_n(x)}" y="{_n(y)}" width="{_n(w)}" height="{_n(h)}"{rx} fill="{p.fill}" stroke="{p.color}" stroke-width="{_n(p.width)}"{dash}/>' if p.width
                       else f'<rect x="{_n(x)}" y="{_n(y)}" width="{_n(w)}" height="{_n(h)}"{rx} fill="{p.fill}"/>')
        elif p.kind == "line":
            d = "M" + " L".join(f"{_n(p.pts[i])} {_n(p.pts[i + 1])}" for i in range(0, len(p.pts), 2))
            out.append(f'<path d="{d}" fill="none" stroke="{p.color}" stroke-width="{_n(p.width)}"{dash}/>')
        elif p.kind == "tri":
            out.append(f'<polygon points="{_n(p.pts[0])},{_n(p.pts[1])} {_n(p.pts[2])},{_n(p.pts[3])} {_n(p.pts[4])},{_n(p.pts[5])}" fill="{p.fill}"/>')
        elif p.kind == "text":
            weight = ' font-weight="bold"' if p.bold else ""
            anchor = f' text-anchor="{p.anchor}"' if p.anchor != "start" else ""
            out.append(f'<text x="{_n(p.pts[0])}" y="{_n(p.pts[1])}" fill="{p.color}"{weight}{anchor} xml:space="preserve">{escape(clean(p.text))}</text>')
    out.append("</svg>")
    return "\n".join(out)


# -- PNG ---------------------------------------------------------------------------------------------------------------------------------------
def _font_path(bold: bool) -> str | None:
    name = "DejaVuSansMono-Bold.ttf" if bold else "DejaVuSansMono.ttf"
    for base in ("/usr/share/fonts/truetype/dejavu", "/usr/share/fonts/dejavu", "/Library/Fonts", os.path.join(os.environ.get("WINDIR", "C:\\Windows"), "Fonts")):
        p = os.path.join(base, name)
        if os.path.exists(p):
            return p
    return None


def _rgb(color: str) -> tuple[int, int, int]:
    return int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)


def to_png(canvas: Canvas, scale: float = 2.0) -> bytes:
    from PIL import Image, ImageDraw, ImageFont
    if not 0.25 <= scale <= 8:
        raise RenderError("scale must be between 0.25 and 8")
    w, h = math.ceil(canvas.width * scale), math.ceil(canvas.height * scale)
    if w > MAX_RASTER_SIDE or h > MAX_RASTER_SIDE or w * h > MAX_RASTER_PIXELS:
        raise RenderError(f"the image would be {w}×{h} pixels; lower the scale or export SVG/PDF instead")
    img = Image.new("RGB", (w, h), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    fonts: dict[bool, Any] = {}

    def font(bold: bool) -> Any:
        if bold not in fonts:
            path = _font_path(bold)
            try:
                fonts[bold] = ImageFont.truetype(path, max(1, round(FONT_PX * scale))) if path else ImageFont.load_default()
            except OSError:
                fonts[bold] = ImageFont.load_default()
        return fonts[bold]

    def s(v: float) -> float:
        return v * scale

    for p in canvas.prims:
        if p.kind == "rect":
            x, y, rw, rh = p.pts
            box = (s(x), s(y), s(x + rw) - 1, s(y + rh) - 1)
            if p.radius:
                draw.rounded_rectangle(box, radius=s(p.radius), fill=_rgb(p.fill), outline=_rgb(p.color) if p.width else None, width=max(1, round(s(p.width))) if p.width else 0)
            else:
                draw.rectangle(box, fill=_rgb(p.fill))
        elif p.kind == "line":
            pts = [(s(p.pts[i]), s(p.pts[i + 1])) for i in range(0, len(p.pts), 2)]
            width = max(1, round(s(p.width)))
            if not p.dash:
                draw.line(pts, fill=_rgb(p.color), width=width, joint="curve")
            else:
                _dashed(draw, pts, [d * scale for d in p.dash], _rgb(p.color), width)
        elif p.kind == "tri":
            draw.polygon([(s(p.pts[0]), s(p.pts[1])), (s(p.pts[2]), s(p.pts[3])), (s(p.pts[4]), s(p.pts[5]))], fill=_rgb(p.fill))
        elif p.kind == "text":
            f = font(p.bold)
            x, y = s(p.pts[0]), s(p.pts[1])
            draw.text((x, y), p.text, fill=_rgb(p.color), font=f, anchor="rs" if p.anchor == "end" else "ls")
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=False, dpi=(round(96 * scale), round(96 * scale)))
    return buf.getvalue()


def _dashed(draw: Any, pts: list[tuple[float, float]], pattern: list[float], color: tuple[int, int, int], width: int) -> None:
    on, i, left = True, 0, pattern[0]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        d = math.hypot(x1 - x0, y1 - y0)
        pos = 0.0
        while pos < d:
            step = min(left, d - pos)
            if on:
                a, b = pos / d if d else 0, (pos + step) / d if d else 0
                draw.line([(x0 + (x1 - x0) * a, y0 + (y1 - y0) * a), (x0 + (x1 - x0) * b, y0 + (y1 - y0) * b)], fill=color, width=width)
            pos += step
            left -= step
            if left <= 1e-9:
                on = not on
                i = (i + 1) % len(pattern)
                left = pattern[i]


# -- PDF ---------------------------------------------------------------------------------------------------------------------------------------
def to_pdf(canvas: Canvas) -> bytes:
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.pdfgen import canvas as rl

    if canvas.width > 14400 or canvas.height > 14400:
        raise RenderError("the drawing exceeds the PDF page size limit (14,400 points); collapse some boxes first")
    names = {}
    for bold in (False, True):
        path = _font_path(bold)
        name = "SlaiMonoBold" if bold else "SlaiMono"
        if path:
            if name not in pdfmetrics.getRegisteredFontNames():
                pdfmetrics.registerFont(TTFont(name, path))
            names[bold] = name
        else:
            names[bold] = "Courier-Bold" if bold else "Courier"
    buf = io.BytesIO()
    c = rl.Canvas(buf, pagesize=(canvas.width, canvas.height), pageCompression=1, invariant=1)
    c.setTitle(canvas.title)
    c.setSubject(canvas.desc)
    c.setCreator("SLAI Writer")
    H = canvas.height

    def hexcolor(color: str) -> tuple[float, float, float]:
        r, g, b = _rgb(color)
        return r / 255, g / 255, b / 255

    for p in canvas.prims:
        if p.kind == "rect":
            x, y, rw, rh = p.pts
            c.setFillColorRGB(*hexcolor(p.fill))
            if p.width:
                c.setStrokeColorRGB(*hexcolor(p.color))
                c.setLineWidth(p.width)
                c.setDash(list(p.dash) if p.dash else [])
            else:
                c.setDash([])
            c.roundRect(x, H - y - rh, rw, rh, p.radius, stroke=1 if p.width else 0, fill=1) if p.radius else c.rect(x, H - y - rh, rw, rh, stroke=1 if p.width else 0, fill=1)
        elif p.kind == "line":
            c.setStrokeColorRGB(*hexcolor(p.color))
            c.setLineWidth(p.width)
            c.setDash(list(p.dash) if p.dash else [])
            path = c.beginPath()
            path.moveTo(p.pts[0], H - p.pts[1])
            for i in range(2, len(p.pts), 2):
                path.lineTo(p.pts[i], H - p.pts[i + 1])
            c.drawPath(path, stroke=1, fill=0)
        elif p.kind == "tri":
            c.setFillColorRGB(*hexcolor(p.fill))
            c.setDash([])
            path = c.beginPath()
            path.moveTo(p.pts[0], H - p.pts[1])
            path.lineTo(p.pts[2], H - p.pts[3])
            path.lineTo(p.pts[4], H - p.pts[5])
            path.close()
            c.drawPath(path, stroke=0, fill=1)
        elif p.kind == "text":
            c.setFillColorRGB(*hexcolor(p.color))
            c.setFont(names[p.bold], FONT_PX)
            text = clean(p.text)
            if p.anchor == "end":
                c.drawRightString(p.pts[0], H - p.pts[1], text)
            else:
                c.drawString(p.pts[0], H - p.pts[1], text)
    c.showPage()
    c.save()
    return buf.getvalue()


# -- entry points ----------------------------------------------------------------------------------------------------------------------------
def render(geom: dict[str, Any], fmt: str, *, theme: str = "light", title: str = "", desc: str = "", scale: float = 2.0) -> bytes:
    canvas = primitives(geom, theme_for(theme), title=title, desc=desc)
    if fmt == "svg":
        return to_svg(canvas).encode("utf-8")
    if fmt == "png":
        return to_png(canvas, scale)
    if fmt == "pdf":
        return to_pdf(canvas)
    raise RenderError(f"unknown export format {fmt!r}")
