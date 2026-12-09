import { api } from "./net.js";
export const STRUCT_KEY = "slai.writer.structured";
export const VIEWS = [["diagram", "Node diagram"], ["tree", "Hierarchical tree"], ["schema", "Schema diagram"], ["source", "Source code"]];
export const THEME_NAMES = [["light", "Light"], ["dark", "Dark"], ["print", "Print (black on white)"]];
export const ORIENTATIONS = [["TB", "Top to bottom"], ["LR", "Left to right"], ["BT", "Bottom to top"], ["RL", "Right to left"]];
/** The structured-data extension of a figure block, or null for any other block. */
export function structuredOf(block) {
    if (!block || block.type !== "figure")
        return null;
    const ext = block.extensions?.[STRUCT_KEY];
    return ext && typeof ext === "object" ? ext : null;
}
/* ------------------------------------------------------------------------------------------------------------------------------- server calls */
const base = (sid, block) => `/docs/${encodeURIComponent(sid)}/structured/${encodeURIComponent(block)}`;
export const fetchView = (sid, block, q = {}) => api.get(base(sid, block), q);
export const fetchNode = (sid, block, path) => api.get(`${base(sid, block)}/node`, { path });
export const fetchCapabilities = () => api.get("/structured/profiles");
export const checkSchema = (sid, block, trial) => api.post(`${base(sid, block)}/check`, trial);
export const inferredSchema = (sid, block) => api.get(`${base(sid, block)}/inferred-schema`);
export const previewSource = (sid, body) => api.post(`/docs/${encodeURIComponent(sid)}/structured/preview`, body);
export const exportView = (sid, block, q) => api.download(`${base(sid, block)}/export`, q);
export const ZOOM_MIN = 0.1;
export const ZOOM_MAX = 4;
export const clampZoom = (z) => Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, Number.isFinite(z) ? z : 1));
/** Zoom and pan that fit the whole diagram into a view of `w` x `h` pixels with a margin (never magnified past 100 %). */
export function fitViewport(bounds, w, h, margin = 16) {
    const bw = Math.max(1, bounds[2] - bounds[0]);
    const bh = Math.max(1, bounds[3] - bounds[1]);
    const zoom = clampZoom(Math.min(1, (Math.max(1, w) - 2 * margin) / bw, (Math.max(1, h) - 2 * margin) / bh));
    return { zoom, x: (w - bw * zoom) / 2 - bounds[0] * zoom, y: (h - bh * zoom) / 2 - bounds[1] * zoom };
}
/** Fit the width only (the diagram's top edge stays at the top). */
export function fitWidth(bounds, w, margin = 16) {
    const bw = Math.max(1, bounds[2] - bounds[0]);
    const zoom = clampZoom((Math.max(1, w) - 2 * margin) / bw);
    return { zoom, x: margin - bounds[0] * zoom, y: margin - bounds[1] * zoom };
}
/** Change the zoom keeping the diagram point under (cx, cy) (view pixels) where it is. */
export function zoomAt(v, factor, cx, cy) {
    const zoom = clampZoom(v.zoom * factor);
    const k = zoom / v.zoom;
    return { zoom, x: cx - (cx - v.x) * k, y: cy - (cy - v.y) * k };
}
/** Pan so that a box is inside the view (and as little as possible otherwise); used when the keyboard moves the selection. */
export function revealBox(v, box, w, h, margin = 24) {
    let { x, y } = v;
    const left = box.x * v.zoom + x, right = (box.x + box.w) * v.zoom + x, top = box.y * v.zoom + y, bottom = (box.y + box.h) * v.zoom + y;
    if (right - left > w - 2 * margin || left < margin)
        x += margin - left;
    else if (right > w - margin)
        x -= right - (w - margin);
    if (bottom - top > h - 2 * margin || top < margin)
        y += margin - top;
    else if (bottom > h - margin)
        y -= bottom - (h - margin);
    return { zoom: v.zoom, x, y };
}
export const toDiagram = (v, px, py) => [(px - v.x) / v.zoom, (py - v.y) / v.zoom];
/* ------------------------------------------------------------------------------------------------------------------------------- hit test, keyboard */
export function boxAt(g, x, y) {
    for (let i = g.boxes.length - 1; i >= 0; i--) {
        const b = g.boxes[i];
        if (x >= b.x && x <= b.x + b.w && y >= b.y && y <= b.y + b.h)
            return b;
    }
    return null;
}
/** The row of a box under a diagram y coordinate (rows are laid out under the header at the server's line height; the box carries them in order). */
export function rowAt(b, y, header = 22, line = 16) {
    const i = Math.floor((y - b.y - header) / line);
    return i >= 0 && i < b.rows.length ? b.rows[i] : null;
}
/** The box nearest to `from` in a direction, by the centre of its box; null when there is none that way. Ties go to the one closer to the axis. */
export function neighbour(g, from, dir) {
    const cx = from.x + from.w / 2, cy = from.y + from.h / 2;
    let best = null, bestScore = Infinity;
    for (const b of g.boxes) {
        if (b.id === from.id)
            continue;
        const dx = b.x + b.w / 2 - cx, dy = b.y + b.h / 2 - cy;
        const along = dir === "right" ? dx : dir === "left" ? -dx : dir === "down" ? dy : -dy;
        const across = dir === "left" || dir === "right" ? dy : dx;
        if (along <= 0.5)
            continue;
        const score = along + 2 * Math.abs(across);
        if (score < bestScore || (score === bestScore && best && b.id < best.id)) {
            best = b;
            bestScore = score;
        }
    }
    return best;
}
export const parentOf = (g, b) => { const e = g.edges.find((e) => e.kind === "child" && e.to === b.id); return e ? g.boxes.find((x) => x.id === e.from) ?? null : null; };
export const firstChild = (g, b) => {
    const kids = g.edges.filter((e) => e.kind === "child" && e.from === b.id).map((e) => g.boxes.find((x) => x.id === e.to)).filter((x) => !!x);
    kids.sort((p, q) => p.y - q.y || p.x - q.x || p.id - q.id);
    return kids[0] ?? null;
};
/** A sentence for a screen reader: what the box is, what it holds, whether it is collapsed. */
export function describeBox(b) {
    const rows = b.rows.slice(0, 4).map((r) => (r.k !== null ? `${r.k}: ${r.v}` : r.v)).join("; ");
    const more = b.rows.length > 4 ? `, and ${b.rows.length - 4} more` : "";
    return `${b.title || b.kind}${b.badge ? `, ${b.badge}` : ""}${b.collapsed ? ", collapsed" : ""}${b.hidden ? `, ${b.hidden} children not shown` : ""}${rows ? `. ${rows}${more}` : ""}`;
}
/* ------------------------------------------------------------------------------------------------------------------------------- tree keyboard */
/** Where the arrow keys take the focus in the outline: up/down move through the visible rows, left closes or goes to the parent, right opens or enters. */
export function treeKey(rows, index, key) {
    const row = rows[index];
    if (!row)
        return null;
    switch (key) {
        case "ArrowDown": return index + 1 < rows.length ? { focus: index + 1 } : null;
        case "ArrowUp": return index > 0 ? { focus: index - 1 } : null;
        case "Home": return { focus: 0 };
        case "End": return { focus: rows.length - 1 };
        case "ArrowRight":
            if (row.children > 0 && !row.open)
                return { toggle: "open" };
            return row.open && rows[index + 1] && rows[index + 1].depth > row.depth ? { focus: index + 1 } : null;
        case "ArrowLeft": {
            if (row.open)
                return { toggle: "closed" };
            for (let i = index - 1; i >= 0; i--)
                if (rows[i].depth < row.depth)
                    return { focus: i };
            return null;
        }
        default: return null;
    }
}
export const VALUE_TYPES = ["string", "number", "boolean", "null", "object", "array"];
const NUMBER = /^-?(0|[1-9]\d*)(\.\d+)?([eE][+-]?\d+)?$/;
/** What a value field says, as the server's value specification. A number is kept exactly as typed (precision is never lost); anything that is not
 *  a valid number is refused here, with a message the field can show. */
export function valueSpec(type, text) {
    switch (type) {
        case "string": return { spec: { type, value: text } };
        case "number": return NUMBER.test(text.trim()) ? { spec: { type, value: text.trim() } } : { error: `"${text}" is not a valid number (use digits, an optional minus sign, fraction and exponent).` };
        case "boolean": return text === "true" || text === "false" ? { spec: { type, value: text === "true" } } : { error: "A boolean is true or false." };
        default: return { spec: { type } };
    }
}
export const editReplace = (path, spec) => ({ op: "replace", path, value: spec });
export const editRename = (path, key) => ({ op: "rename", path, key });
export const editInsert = (parent, spec, key, index = -1) => ({ op: "insert", parent_path: parent, index, ...(key !== undefined ? { key } : {}), value: spec });
export const editRemove = (path) => ({ op: "remove", path });
export const editDuplicate = (path) => ({ op: "duplicate", path });
export const editMove = (path, parent, index, key) => ({ op: "move", path, parent_path: parent, index, ...(key !== undefined ? { key } : {}) });
export const editChangeType = (path, type) => ({ op: "change_type", path, type });
export const editBatch = (ops, label) => ({ op: "batch", ops, ...(label ? { label } : {}) });
/** The `ops` body for one or more actions on a figure block. */
export const setOp = (block, actions, label) => ({ op: "structured_set", block, actions, ...(label ? { label } : {}) });
export const insertOp = (fields) => ({ op: "structured_insert", ...fields });
/** JSON Pointer helpers (RFC 6901): the server addresses every node this way. */
export const pointerOf = (parts) => parts.map((p) => "/" + p.replaceAll("~", "~0").replaceAll("/", "~1")).join("");
export const partsOf = (ptr) => (ptr === "" ? [] : ptr.slice(1).split("/").map((p) => p.replaceAll("~1", "/").replaceAll("~0", "~")));
export const parentPointer = (ptr) => ptr.slice(0, Math.max(0, ptr.lastIndexOf("/")));
export const lastPart = (ptr) => partsOf(ptr).at(-1) ?? "";
/** Mental map: the box of the new geometry that stands for the node selected before the change (by pointer, else by the nearest ancestor). */
export function carrySelection(g, pointer) {
    if (pointer === null)
        return null;
    let p = pointer;
    for (;;) {
        const hit = g.boxes.find((b) => b.path === p || b.rows.some((r) => r.path === p && b.path === p));
        if (hit)
            return hit;
        if (p === "")
            return g.boxes[0] ?? null;
        p = parentPointer(p);
    }
}
/** The box that owns a pointer: the box itself or the box whose row it is. */
export const boxFor = (g, pointer) => g.boxes.find((b) => b.path === pointer) ?? g.boxes.find((b) => b.rows.some((r) => r.path === pointer)) ?? null;
export const FORMAT_LABEL = { json: "JSON", yaml: "YAML", markdown: "Markdown" };
export const EXTENSIONS = { json: "json", yaml: "yaml", markdown: "md" };
export function formatOfName(name) {
    const ext = name.toLowerCase().split(".").at(-1) ?? "";
    return ext === "json" ? "json" : ext === "yaml" || ext === "yml" ? "yaml" : ext === "md" || ext === "markdown" ? "markdown" : null;
}
