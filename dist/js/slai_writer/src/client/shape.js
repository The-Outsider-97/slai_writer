import { segments } from "./textops.js";
import { layoutContourText, shapeContourClip } from "./shape_contour.js";
import { paintTextBoxBody, textBoxOf } from "./textbox.js";
export const SHAPE_KEY = "slai.writer.shape";
export const SHAPE_KINDS = ["rectangle", "ellipse", "line", "triangle", "diamond", "pentagon", "hexagon", "star", "arrow", "plus"];
export { textBoxOf } from "./textbox.js";
export function shapeOf(block) {
    if (block?.type !== "paragraph" || block.text !== "")
        return null;
    const value = block.extensions?.[SHAPE_KEY];
    return value?.version === 1 && SHAPE_KINDS.includes(value.kind) ? value : null;
}
/** The shapes an operation replaces, as the page holds them now. */
export function shapesIn(op, find, basis = new Map()) {
    if (op.op === "batch")
        for (const inner of op["ops"] ?? [])
            shapesIn(inner, find, basis);
    else if (op.op === "shape_set" && typeof op["block"] === "string") {
        const shape = shapeOf(find(op["block"]));
        if (shape && !basis.has(op["block"]))
            basis.set(op["block"], shape);
    }
    return basis;
}
const plainObject = (v) => typeof v === "object" && v !== null && !Array.isArray(v);
/** `mine` was made from `basis`; `latest` is what the document holds by now. What `mine` changed is kept, everything else is `latest`. */
function rebased(basis, mine, latest) {
    if (JSON.stringify(mine) === JSON.stringify(basis))
        return latest;
    if (!plainObject(basis) || !plainObject(mine) || !plainObject(latest))
        return mine;
    const out = {};
    for (const key of new Set([...Object.keys(latest), ...Object.keys(mine)])) {
        const value = rebased(basis[key], mine[key], latest[key]);
        if (value !== undefined)
            out[key] = value;
    }
    return out;
}
/** A shape is replaced as a whole, so a change made while an earlier one was still on its way to the server would put the earlier one back.
 *  Just before it is sent, the change is moved onto the shape as the document holds it then. */
export function rebaseShapes(op, basis, find) {
    if (op.op === "batch" && Array.isArray(op["ops"]))
        return { ...op, ops: op["ops"].map(inner => rebaseShapes(inner, basis, find)) };
    if (op.op !== "shape_set" || typeof op["block"] !== "string")
        return op;
    const from = basis.get(op["block"]), latest = shapeOf(find(op["block"]));
    return from && latest && from !== latest ? { ...op, shape: rebased(from, op["shape"], latest) } : op;
}
export function defaultShape(kind) {
    return { version: 1, kind, width_mm: 60, height_mm: 40, rotation_deg: 0, opacity: 1,
        fill: { enabled: true, color: "#f1d24b", opacity: 1 },
        outline: { enabled: true, color: "#202020", opacity: 1, width_pt: 1.5, style: "solid" },
        corners_mm: [0, 0, 0, 0],
        text: { content: "", color: "#171717", font_size_pt: 12, bold: false, italic: false,
            align: "center", padding_mm: 2, spans: [], fit: "keep" },
        shadows: [], layout: { mode: "inline" }, z_index: 0, flip_horizontal: false, flip_vertical: false };
}
const ns = "http://www.w3.org/2000/svg";
let seq = 0;
function el(tag, attrs = {}) {
    const node = document.createElementNS(ns, tag);
    for (const [key, value] of Object.entries(attrs))
        node.setAttribute(key, String(value));
    return node;
}
function polygon(points) {
    return points.map(([x, y], i) => `${i ? "L" : "M"}${x.toFixed(5)} ${y.toFixed(5)}`).join(" ") + " Z";
}
function regular(n, rx, ry, turn = -Math.PI / 2) {
    return polygon(Array.from({ length: n }, (_, i) => [50 + rx * Math.cos(turn + i * 2 * Math.PI / n), 50 + ry * Math.sin(turn + i * 2 * Math.PI / n)]));
}
export function pathFor(kind) {
    switch (kind) {
        case "triangle": return polygon([[50, 0], [100, 100], [0, 100]]);
        case "diamond": return polygon([[50, 0], [100, 50], [50, 100], [0, 50]]);
        case "pentagon": return regular(5, 50, 50);
        case "hexagon": return regular(6, 50, 50);
        case "star": return polygon(Array.from({ length: 10 }, (_, i) => { const a = -Math.PI / 2 + i * Math.PI / 5, r = i % 2 ? 22 : 50; return [50 + r * Math.cos(a), 50 + r * Math.sin(a)]; }));
        case "arrow": return polygon([[0, 30], [62, 30], [62, 5], [100, 50], [62, 95], [62, 70], [0, 70]]);
        case "plus": return polygon([[35, 0], [65, 0], [65, 35], [100, 35], [100, 65], [65, 65], [65, 100], [35, 100], [35, 65], [0, 65], [0, 35], [35, 35]]);
        case "line": return "M0 50 L100 50";
        default: return "";
    }
}
export function roundedRect(corners) {
    const [a, b, c, d] = corners.map(v => Math.max(0, Math.min(50, v)));
    return `M${a} 0 H${100 - b} Q100 0 100 ${b} V${100 - c} Q100 100 ${100 - c} 100 H${d} Q0 100 0 ${100 - d} V${a} Q0 0 ${a} 0 Z`;
}
/** Conservative axis-aligned text containment region within each silhouette. */
export function textRegion(kind, corners = [0, 0, 0, 0]) {
    const regions = {
        rectangle: [.05, .07, .9, .86], ellipse: [.18, .18, .64, .64],
        line: [0, 0, 0, 0], triangle: [.35, .48, .3, .44], diamond: [.28, .28, .44, .44],
        pentagon: [.24, .34, .52, .5], hexagon: [.2, .18, .6, .64],
        star: [.33, .37, .34, .27], arrow: [.1, .36, .48, .28], plus: [.09, .37, .82, .26]
    };
    const [x, y, w, h] = regions[kind];
    if (kind !== "rectangle" || !corners.length)
        return { x, y, w, h };
    const radius = Math.max(...corners, 0);
    const inset = Math.min(.2, radius / 100);
    return { x: Math.max(x, inset), y: Math.max(y, inset), w: Math.min(w, 1 - 2 * inset), h: Math.min(h, 1 - 2 * inset) };
}
/** Physical corner radii: preserve a round mm radius on non-square shapes.
 * A square SVG viewBox is stretched to physical width/height, so separate X/Y
 * normalized radii must be used instead of scaling both by min(width,height).
 */
export function roundedRectPhysical(corners, w, h) {
    const [tl, tr, br, bl] = corners.map(r => Math.max(0, r));
    const x = (r) => Math.max(0, Math.min(50, r * 100 / w));
    const y = (r) => Math.max(0, Math.min(50, r * 100 / h));
    return `M${x(tl)} 0 H${100 - x(tr)} Q100 0 100 ${y(tr)} V${100 - y(br)} Q100 100 ${100 - x(br)} 100 H${x(bl)} Q0 100 0 ${100 - y(bl)} V${y(tl)} Q0 0 ${x(tl)} 0 Z`;
}
function primitive(shape) {
    if (shape.kind === "ellipse")
        return el("ellipse", { cx: 50, cy: 50, rx: 50, ry: 50 });
    if (shape.kind === "rectangle")
        return el("path", { d: roundedRectPhysical(shape.corners_mm, shape.width_mm, shape.height_mm) });
    return el("path", { d: pathFor(shape.kind) });
}
function paintRuns(shape) {
    const root = document.createElement("div");
    root.className = "writer-shape-text";
    root.style.left = "0";
    root.style.top = "0";
    root.style.width = "100%";
    root.style.height = "100%";
    root.style.overflow = "hidden";
    root.style.clipPath = shapeContourClip(shape);
    root.setAttribute("aria-hidden", "true");
    const all = segments({ text: shape.text.content, spans: shape.text.spans ?? [] });
    const metrics = document.createElement("canvas").getContext("2d");
    const decorated = (offset) => {
        return all.find(s => offset >= s.start && offset < s.end);
    };
    const measure = (piece, offset, scale) => {
        const seg = decorated(offset);
        const size = (seg?.font_size_pt ?? shape.text.font_size_pt) * scale *
            (seg?.flags.superscript || seg?.flags.subscript ? 0.75 : 1);
        const bold = Boolean(seg?.flags.bold || shape.text.bold), italic = Boolean(seg?.flags.italic || shape.text.italic);
        const family = seg?.font_family ?? "Arial";
        if (metrics) {
            metrics.font = `${italic ? "italic " : ""}${bold ? "bold " : ""}${size * 96 / 72}px "${family.replace(/"/g, "")}"`;
            const spacing = (seg?.letter_spacing_pt ?? 0) + (piece === " " ? (seg?.word_spacing_pt ?? 0) : 0);
            return metrics.measureText(piece).width * 25.4 / 96 + spacing * 25.4 / 72;
        }
        return piece.length * size * 25.4 / 72 * .53;
    };
    let scale = 1;
    let layout = layoutContourText(shape, measure, scale);
    if (shape.text.fit === "shrink" && layout.overflow) {
        for (let i = 0; i < 22 && layout.overflow && scale > .38; i++) {
            scale *= .95;
            layout = layoutContourText(shape, measure, scale);
        }
    }
    for (const line of layout.lines) {
        const lineEl = document.createElement("div");
        lineEl.className = "writer-shape-line";
        lineEl.style.left = `${line.x}mm`;
        lineEl.style.top = `${line.y}mm`;
        lineEl.style.width = `${line.width}mm`;
        lineEl.style.fontSize = `${shape.text.font_size_pt * scale}pt`;
        lineEl.style.fontWeight = shape.text.bold ? "700" : "400";
        lineEl.style.fontStyle = shape.text.italic ? "italic" : "normal";
        lineEl.style.color = shape.text.color;
        lineEl.style.textAlign = shape.text.align;
        for (const seg of all) {
            const left = Math.max(line.start, seg.start), right = Math.min(line.end, seg.end);
            if (right <= left)
                continue;
            const part = document.createElement("span");
            part.textContent = shape.text.content.slice(left, right);
            if (seg.flags.bold)
                part.style.fontWeight = "700";
            if (seg.flags.italic)
                part.style.fontStyle = "italic";
            if (seg.flags.underline || seg.flags.strike)
                part.style.textDecoration = [
                    seg.flags.underline ? "underline" : "", seg.flags.strike ? "line-through" : ""
                ].filter(Boolean).join(" ");
            if (seg.flags.superscript) {
                part.style.verticalAlign = "super";
                part.style.fontSize = "75%";
            }
            if (seg.flags.subscript) {
                part.style.verticalAlign = "sub";
                part.style.fontSize = "75%";
            }
            if (seg.background)
                part.style.backgroundColor = seg.background;
            if (seg.color)
                part.style.color = seg.color;
            if (seg.font_family)
                part.style.fontFamily = seg.font_family;
            if (seg.font_size_pt)
                part.style.fontSize = `${seg.font_size_pt * scale}pt`;
            if (seg.letter_spacing_pt !== undefined)
                part.style.letterSpacing = `${seg.letter_spacing_pt}pt`;
            if (seg.word_spacing_pt !== undefined)
                part.style.wordSpacing = `${seg.word_spacing_pt}pt`;
            lineEl.appendChild(part);
        }
        root.appendChild(lineEl);
    }
    if (layout.overflow)
        root.dataset["overflow"] = "true";
    return root;
}
export function paintShape(shape, styler) {
    const box = textBoxOf(shape);
    const host = document.createElement("div");
    host.className = "writer-shape";
    if (box) {
        host.setAttribute("contenteditable", "false");
        host.dataset["textbox"] = "true";
        if (box.pinned)
            host.dataset["pinned"] = "true";
        if (box.locked)
            host.dataset["locked"] = "true";
    }
    host.style.width = `${shape.width_mm}mm`;
    host.style.height = `${shape.height_mm}mm`;
    host.style.transform = `rotate(${shape.rotation_deg}deg)`;
    host.style.opacity = String(shape.opacity);
    host.style.zIndex = String(shape.z_index ?? 0);
    if (box) {
        host.setAttribute("role", "group");
        host.setAttribute("aria-label", box.name ? `Text box: ${box.name}` : "Text box");
    }
    else {
        host.setAttribute("role", "img");
        host.setAttribute("aria-label", shape.text.content ? `${shape.kind}: ${shape.text.content}` : `${shape.kind} shape`);
    }
    const svg = el("svg", { viewBox: "0 0 100 100", width: "100%", height: "100%", preserveAspectRatio: "none", "aria-hidden": "true" });
    svg.style.overflow = "visible";
    const defs = el("defs");
    svg.appendChild(defs);
    const group = el("g");
    const physicalStrokePx = 96 / 72;
    if (shape.flip_horizontal || shape.flip_vertical)
        group.setAttribute("transform", `translate(50 50) scale(${shape.flip_horizontal ? -1 : 1} ${shape.flip_vertical ? -1 : 1}) translate(-50 -50)`);
    [...shape.shadows].reverse().forEach((shadow, i) => {
        if (!shadow.enabled)
            return;
        const node = primitive(shape);
        const index = seq++;
        if (shadow.blur_mm > 0) {
            const filter = el("filter", { id: `wr-shadow-${index}`, x: "-100%", y: "-100%", width: "300%", height: "300%" });
            filter.appendChild(el("feGaussianBlur", { stdDeviation: shadow.blur_mm * 100 / shape.width_mm }));
            defs.appendChild(filter);
            node.setAttribute("filter", `url(#wr-shadow-${index})`);
        }
        node.setAttribute("fill", shadow.color);
        node.setAttribute("fill-opacity", String(shadow.opacity));
        node.setAttribute("stroke", shadow.color);
        node.setAttribute("stroke-opacity", String(shadow.opacity));
        node.setAttribute("stroke-width", String(Math.max(0, shadow.spread_mm) * 200 / shape.width_mm));
        node.setAttribute("transform", `translate(${shadow.offset_x_mm * 100 / shape.width_mm} ${shadow.offset_y_mm * 100 / shape.height_mm})`);
        group.appendChild(node);
        void i;
    });
    const body = primitive(shape);
    body.setAttribute("fill", shape.kind === "line" || !shape.fill.enabled ? "none" : shape.fill.color);
    body.setAttribute("fill-opacity", String(shape.fill.opacity));
    body.setAttribute("stroke", shape.outline.enabled ? shape.outline.color : "none");
    body.setAttribute("stroke-opacity", String(shape.outline.opacity));
    body.setAttribute("stroke-width", String(shape.outline.width_pt * physicalStrokePx));
    body.setAttribute("vector-effect", "non-scaling-stroke");
    if (shape.outline.style === "dashed" || shape.outline.style === "dotted")
        body.setAttribute("stroke-dasharray", shape.outline.style === "dotted" ? "1 3" : "5 3");
    group.appendChild(body);
    if (shape.outline.style === "double" && shape.outline.enabled && shape.kind === "rectangle") {
        // Two lines of the stated width with a gap of the same width between them (the export painter draws the same).
        const line = shape.outline.width_pt * 25.4 / 72, inset = 2 * line;
        const w = Math.max(1, shape.width_mm - 2 * inset), hh = Math.max(1, shape.height_mm - 2 * inset);
        const inner = el("path", { d: roundedRectPhysical(shape.corners_mm.map(r => Math.max(0, r - inset)), w, hh) });
        inner.setAttribute("transform", `translate(${inset * 100 / shape.width_mm} ${inset * 100 / shape.height_mm}) scale(${w / shape.width_mm} ${hh / shape.height_mm})`);
        inner.setAttribute("fill", "none");
        inner.setAttribute("stroke", shape.outline.color);
        inner.setAttribute("stroke-opacity", String(shape.outline.opacity));
        inner.setAttribute("stroke-width", String(shape.outline.width_pt * physicalStrokePx));
        inner.setAttribute("vector-effect", "non-scaling-stroke");
        group.appendChild(inner);
    }
    svg.appendChild(group);
    host.appendChild(svg);
    if (box) {
        host.appendChild(paintTextBoxBody(shape, box, styler));
        return host;
    }
    if (shape.text.content && shape.kind !== "line") {
        const text = paintRuns(shape);
        host.appendChild(text);
        if (text.dataset["overflow"] === "true") {
            host.setAttribute("data-text-overflow", "true");
            host.title = "Shape text overflows its geometric containment region. Resize, edit or shrink text.";
        }
    }
    return host;
}
