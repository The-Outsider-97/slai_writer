/** Structured data (JSON, YAML, Markdown) in the Writer client: the shapes the server sends, the calls that read it, and the pure functions the
 *  views and the ribbon share (zoom and pan, hit testing, keyboard navigation between boxes, the edit operations a gesture becomes).
 *
 *  Nothing here touches the DOM. The server is authoritative for the source, the model, the layout and validation (applications/slai_writer/structured*);
 *  this file only asks for views and sends changes as `structured_set` operations, so every change is one undo step with the same version check as any
 *  other edit. */
import type { Block, Op } from "./types.js";
import { api } from "./net.js";

export const STRUCT_KEY = "slai.writer.structured";

export type SFormat = "json" | "yaml" | "markdown";
export type SView = "diagram" | "tree" | "schema" | "source";
export type STheme = "light" | "dark" | "print";
export type Orientation = "TB" | "BT" | "LR" | "RL";
export const VIEWS: ReadonlyArray<readonly [SView, string]> = [["diagram", "Node diagram"], ["tree", "Hierarchical tree"], ["schema", "Schema diagram"], ["source", "Source code"]];
export const THEME_NAMES: ReadonlyArray<readonly [STheme, string]> = [["light", "Light"], ["dark", "Dark"], ["print", "Print (black on white)"]];
export const ORIENTATIONS: ReadonlyArray<readonly [Orientation, string]> = [["TB", "Top to bottom"], ["LR", "Left to right"], ["BT", "Bottom to top"], ["RL", "Right to left"]];

export interface SourceInfo { mode: "embedded" | "linked"; name?: string; uri?: string; sha256?: string; synced?: boolean | null; text: string }
export interface Ext {
  version: number; format: SFormat; source: SourceInfo; view: SView; theme: STheme;
  presentation?: { orientation?: Orientation };
  schema?: { text: string; name?: string };
  profile?: string | Record<string, unknown>; inferred?: boolean;
  render?: { hash: string; width: number; height: number; alt: string; view: SView; theme: STheme; error?: string };
  last_valid?: unknown;
}

/** The structured-data extension of a figure block, or null for any other block. */
export function structuredOf(block: Block | undefined | null): Ext | null {
  if (!block || block.type !== "figure") return null;
  const ext = block.extensions?.[STRUCT_KEY];
  return ext && typeof ext === "object" ? (ext as Ext) : null;
}

export interface BoxRow { node: number | null; path: string | null; k: string | null; v: string; t: string }
export interface DBox { id: number; path: string; x: number; y: number; w: number; h: number; kind: string; title: string; badge: string | null; sub: string | null;
  collapsed: boolean; hidden: number; dashed: boolean; rows: BoxRow[] }
export interface DEdge { from: number; to: number; kind: string; label: string | null; path: Array<[number, number]> }
export interface Geometry { view: string; orientation?: Orientation; bounds: [number, number, number, number]; boxes: DBox[]; edges: DEdge[]; metrics?: Record<string, number>; hash?: string; kind?: string; lines?: string[]; text?: string }
export interface TreeRow { id: number; depth: number; kind: string; label: string; summary: string; children: number; open: boolean; path: string }
export interface TreePage { view: "tree"; total: number; offset: number; rows: TreeRow[] }
export interface Finding { severity: "error" | "warning" | "info"; code: string; message: string; kind: string; start: number; end: number; line: number; column: number; node?: number; path?: string }
export interface Report { diagnostics: Finding[]; counts: { error: number; warning: number; info: number }; by_kind: Record<string, number>; ran: Record<string, unknown>; valid: boolean }
export interface ViewPayload {
  format: SFormat; view: SView; stale: boolean; theme: STheme;
  source: { mode: string; name: string | null; uri: string | null; chars: number; lines: number; synced: boolean | null; modified?: boolean };
  report: Report; settings: { schema: boolean; inferred: boolean; profile: string | boolean };
  text?: string; empty?: string; presentation?: Record<string, unknown>; geometry?: Geometry; tree?: TreePage;
}
/** One node, exactly (server: structured_service.node_info): the full decoded value, its type and its place among its siblings. */
export interface NodeInfo { path: string; kind: string; type: string; value: string; raw: string; truncated: boolean; container: boolean; editable: boolean;
  key: string | null; index: number; count: number; parent: string | null; parent_kind: string | null }
export interface Profile { name: string; title?: string; description?: string; rules: string[] }
export interface Capabilities { profiles: Profile[]; views: SView[]; themes: STheme[]; limits: { sourceChars: number; schemaChars: number } }

/* ------------------------------------------------------------------------------------------------------------------------------- server calls */
const base = (sid: string, block: string): string => `/docs/${encodeURIComponent(sid)}/structured/${encodeURIComponent(block)}`;

export const fetchView = (sid: string, block: string, q: { view?: SView; offset?: number; limit?: number; depth?: number } = {}): Promise<ViewPayload> =>
  api.get<ViewPayload>(base(sid, block), q as Record<string, string | number>);
export const fetchNode = (sid: string, block: string, path: string): Promise<NodeInfo> => api.get<NodeInfo>(`${base(sid, block)}/node`, { path });
export const fetchCapabilities = (): Promise<Capabilities> => api.get<Capabilities>("/structured/profiles");
export const checkSchema = (sid: string, block: string, trial: { schema?: string; profile?: string | null; inferred?: boolean }): Promise<Report> =>
  api.post<Report>(`${base(sid, block)}/check`, trial);
export const inferredSchema = (sid: string, block: string): Promise<{ kind: string; schema: unknown; text: string }> =>
  api.get(`${base(sid, block)}/inferred-schema`);
export const previewSource = (sid: string, body: { name?: string; text?: string; format?: SFormat }): Promise<ViewPayload & { format: SFormat }> =>
  api.post(`/docs/${encodeURIComponent(sid)}/structured/preview`, body);
export const exportView = (sid: string, block: string, q: { format: "svg" | "png" | "pdf" | "source"; view?: SView; theme?: STheme; scale?: number }): Promise<{ blob: Blob; filename: string }> =>
  api.download(`${base(sid, block)}/export`, q as Record<string, string | number>);

/* ------------------------------------------------------------------------------------------------------------------------------- viewport */
export interface Viewport { zoom: number; x: number; y: number }
export const ZOOM_MIN = 0.1;
export const ZOOM_MAX = 4;
export const clampZoom = (z: number): number => Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, Number.isFinite(z) ? z : 1));

/** Zoom and pan that fit the whole diagram into a view of `w` x `h` pixels with a margin (never magnified past 100 %). */
export function fitViewport(bounds: [number, number, number, number], w: number, h: number, margin = 16): Viewport {
  const bw = Math.max(1, bounds[2] - bounds[0]);
  const bh = Math.max(1, bounds[3] - bounds[1]);
  const zoom = clampZoom(Math.min(1, (Math.max(1, w) - 2 * margin) / bw, (Math.max(1, h) - 2 * margin) / bh));
  return { zoom, x: (w - bw * zoom) / 2 - bounds[0] * zoom, y: (h - bh * zoom) / 2 - bounds[1] * zoom };
}
/** Fit the width only (the diagram's top edge stays at the top). */
export function fitWidth(bounds: [number, number, number, number], w: number, margin = 16): Viewport {
  const bw = Math.max(1, bounds[2] - bounds[0]);
  const zoom = clampZoom((Math.max(1, w) - 2 * margin) / bw);
  return { zoom, x: margin - bounds[0] * zoom, y: margin - bounds[1] * zoom };
}
/** Change the zoom keeping the diagram point under (cx, cy) (view pixels) where it is. */
export function zoomAt(v: Viewport, factor: number, cx: number, cy: number): Viewport {
  const zoom = clampZoom(v.zoom * factor);
  const k = zoom / v.zoom;
  return { zoom, x: cx - (cx - v.x) * k, y: cy - (cy - v.y) * k };
}
/** Pan so that a box is inside the view (and as little as possible otherwise); used when the keyboard moves the selection. */
export function revealBox(v: Viewport, box: Pick<DBox, "x" | "y" | "w" | "h">, w: number, h: number, margin = 24): Viewport {
  let { x, y } = v;
  const left = box.x * v.zoom + x, right = (box.x + box.w) * v.zoom + x, top = box.y * v.zoom + y, bottom = (box.y + box.h) * v.zoom + y;
  if (right - left > w - 2 * margin || left < margin) x += margin - left;
  else if (right > w - margin) x -= right - (w - margin);
  if (bottom - top > h - 2 * margin || top < margin) y += margin - top;
  else if (bottom > h - margin) y -= bottom - (h - margin);
  return { zoom: v.zoom, x, y };
}
export const toDiagram = (v: Viewport, px: number, py: number): [number, number] => [(px - v.x) / v.zoom, (py - v.y) / v.zoom];

/* ------------------------------------------------------------------------------------------------------------------------------- hit test, keyboard */
export function boxAt(g: Geometry, x: number, y: number): DBox | null {
  for (let i = g.boxes.length - 1; i >= 0; i--) { const b = g.boxes[i] as DBox; if (x >= b.x && x <= b.x + b.w && y >= b.y && y <= b.y + b.h) return b; }
  return null;
}
/** The row of a box under a diagram y coordinate (rows are laid out under the header at the server's line height; the box carries them in order). */
export function rowAt(b: DBox, y: number, header = 22, line = 16): BoxRow | null {
  const i = Math.floor((y - b.y - header) / line);
  return i >= 0 && i < b.rows.length ? (b.rows[i] as BoxRow) : null;
}

export type Direction = "up" | "down" | "left" | "right";
/** The box nearest to `from` in a direction, by the centre of its box; null when there is none that way. Ties go to the one closer to the axis. */
export function neighbour(g: Geometry, from: DBox, dir: Direction): DBox | null {
  const cx = from.x + from.w / 2, cy = from.y + from.h / 2;
  let best: DBox | null = null, bestScore = Infinity;
  for (const b of g.boxes) {
    if (b.id === from.id) continue;
    const dx = b.x + b.w / 2 - cx, dy = b.y + b.h / 2 - cy;
    const along = dir === "right" ? dx : dir === "left" ? -dx : dir === "down" ? dy : -dy;
    const across = dir === "left" || dir === "right" ? dy : dx;
    if (along <= 0.5) continue;
    const score = along + 2 * Math.abs(across);
    if (score < bestScore || (score === bestScore && best && b.id < best.id)) { best = b; bestScore = score; }
  }
  return best;
}
export const parentOf = (g: Geometry, b: DBox): DBox | null => { const e = g.edges.find((e) => e.kind === "child" && e.to === b.id); return e ? g.boxes.find((x) => x.id === e.from) ?? null : null; };
export const firstChild = (g: Geometry, b: DBox): DBox | null => {
  const kids = g.edges.filter((e) => e.kind === "child" && e.from === b.id).map((e) => g.boxes.find((x) => x.id === e.to)).filter((x): x is DBox => !!x);
  kids.sort((p, q) => p.y - q.y || p.x - q.x || p.id - q.id);
  return kids[0] ?? null;
};
/** A sentence for a screen reader: what the box is, what it holds, whether it is collapsed. */
export function describeBox(b: DBox): string {
  const rows = b.rows.slice(0, 4).map((r) => (r.k !== null ? `${r.k}: ${r.v}` : r.v)).join("; ");
  const more = b.rows.length > 4 ? `, and ${b.rows.length - 4} more` : "";
  return `${b.title || b.kind}${b.badge ? `, ${b.badge}` : ""}${b.collapsed ? ", collapsed" : ""}${b.hidden ? `, ${b.hidden} children not shown` : ""}${rows ? `. ${rows}${more}` : ""}`;
}

/* ------------------------------------------------------------------------------------------------------------------------------- tree keyboard */
/** Where the arrow keys take the focus in the outline: up/down move through the visible rows, left closes or goes to the parent, right opens or enters. */
export function treeKey(rows: TreeRow[], index: number, key: string): { focus?: number; toggle?: "open" | "closed" } | null {
  const row = rows[index];
  if (!row) return null;
  switch (key) {
    case "ArrowDown": return index + 1 < rows.length ? { focus: index + 1 } : null;
    case "ArrowUp": return index > 0 ? { focus: index - 1 } : null;
    case "Home": return { focus: 0 };
    case "End": return { focus: rows.length - 1 };
    case "ArrowRight":
      if (row.children > 0 && !row.open) return { toggle: "open" };
      return row.open && rows[index + 1] && (rows[index + 1] as TreeRow).depth > row.depth ? { focus: index + 1 } : null;
    case "ArrowLeft": {
      if (row.open) return { toggle: "closed" };
      for (let i = index - 1; i >= 0; i--) if ((rows[i] as TreeRow).depth < row.depth) return { focus: i };
      return null;
    }
    default: return null;
  }
}

/* ------------------------------------------------------------------------------------------------------------------------------- edits */
export type ValueType = "string" | "number" | "boolean" | "null" | "object" | "array";
export const VALUE_TYPES: readonly ValueType[] = ["string", "number", "boolean", "null", "object", "array"];
const NUMBER = /^-?(0|[1-9]\d*)(\.\d+)?([eE][+-]?\d+)?$/;

export type Spec = { type: ValueType; value?: string | boolean };
/** What a value field says, as the server's value specification. A number is kept exactly as typed (precision is never lost); anything that is not
 *  a valid number is refused here, with a message the field can show. */
export function valueSpec(type: ValueType, text: string): { spec: Spec } | { error: string } {
  switch (type) {
    case "string": return { spec: { type, value: text } };
    case "number": return NUMBER.test(text.trim()) ? { spec: { type, value: text.trim() } } : { error: `"${text}" is not a valid number (use digits, an optional minus sign, fraction and exponent).` };
    case "boolean": return text === "true" || text === "false" ? { spec: { type, value: text === "true" } } : { error: "A boolean is true or false." };
    default: return { spec: { type } };
  }
}
export type Edit = Record<string, unknown> & { op: string };
export const editReplace = (path: string, spec: Spec): Edit => ({ op: "replace", path, value: spec });
export const editRename = (path: string, key: string): Edit => ({ op: "rename", path, key });
export const editInsert = (parent: string, spec: Spec, key?: string, index = -1): Edit => ({ op: "insert", parent_path: parent, index, ...(key !== undefined ? { key } : {}), value: spec });
export const editRemove = (path: string): Edit => ({ op: "remove", path });
export const editDuplicate = (path: string): Edit => ({ op: "duplicate", path });
export const editMove = (path: string, parent: string, index: number, key?: string): Edit => ({ op: "move", path, parent_path: parent, index, ...(key !== undefined ? { key } : {}) });
export const editChangeType = (path: string, type: ValueType): Edit => ({ op: "change_type", path, type });
export const editBatch = (ops: Edit[], label?: string): Edit => ({ op: "batch", ops, ...(label ? { label } : {}) });

/** The `ops` body for one or more actions on a figure block. */
export const setOp = (block: string, actions: Array<Record<string, unknown>>, label?: string): Op => ({ op: "structured_set", block, actions, ...(label ? { label } : {}) });
export const insertOp = (fields: Record<string, unknown>): Op => ({ op: "structured_insert", ...fields });

/** JSON Pointer helpers (RFC 6901): the server addresses every node this way. */
export const pointerOf = (parts: string[]): string => parts.map((p) => "/" + p.replaceAll("~", "~0").replaceAll("/", "~1")).join("");
export const partsOf = (ptr: string): string[] => (ptr === "" ? [] : ptr.slice(1).split("/").map((p) => p.replaceAll("~1", "/").replaceAll("~0", "~")));
export const parentPointer = (ptr: string): string => ptr.slice(0, Math.max(0, ptr.lastIndexOf("/")));
export const lastPart = (ptr: string): string => partsOf(ptr).at(-1) ?? "";

/** Mental map: the box of the new geometry that stands for the node selected before the change (by pointer, else by the nearest ancestor). */
export function carrySelection(g: Geometry, pointer: string | null): DBox | null {
  if (pointer === null) return null;
  let p = pointer;
  for (;;) {
    const hit = g.boxes.find((b) => b.path === p || b.rows.some((r) => r.path === p && b.path === p));
    if (hit) return hit;
    if (p === "") return g.boxes[0] ?? null;
    p = parentPointer(p);
  }
}
/** The box that owns a pointer: the box itself or the box whose row it is. */
export const boxFor = (g: Geometry, pointer: string): DBox | null => g.boxes.find((b) => b.path === pointer) ?? g.boxes.find((b) => b.rows.some((r) => r.path === pointer)) ?? null;

export const FORMAT_LABEL: Record<SFormat, string> = { json: "JSON", yaml: "YAML", markdown: "Markdown" };
export const EXTENSIONS: Record<SFormat, string> = { json: "json", yaml: "yaml", markdown: "md" };
export function formatOfName(name: string): SFormat | null {
  const ext = name.toLowerCase().split(".").at(-1) ?? "";
  return ext === "json" ? "json" : ext === "yaml" || ext === "yml" ? "yaml" : ext === "md" || ext === "markdown" ? "markdown" : null;
}
