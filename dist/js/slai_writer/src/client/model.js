/** The browser's copy of one open document. The server owns the truth; this mirrors it and applies the patches the server returns. */
import { isAutoCorrectLabel } from "./autocorrect.js";
import { api } from "./net.js";
import { shapeOf } from "./shape.js";
import { PAGE_MM } from "./textops.js";
import { bookOf, effectiveMargins } from "./book_layout.js";
/** The geometry of the sheet at this 1-based position in the document: its margins are those of its side of the spread. */
export function geometryFor(g, physical) { return { ...g, margins: effectiveMargins(g.stored, g.book, physical) }; }
/** Where header and footer text sit when the document says nothing: in the middle of the margin. */
export const defaultBand = (marginMm) => Math.max(2, marginMm / 2 - 3);
const DEFAULT_MARGIN = 25;
/** The two layers every document has. A block is on the layer of its kind unless the person moved it to one of their own. */
export const BUILT_IN_LAYERS = [
    { id: "text", name: "Text", what: "paragraphs, headings, lists, tables and equations" },
    { id: "illustrations", name: "Illustrations", what: "pictures and vector shapes" },
];
/** Every layer of the document in order: the built-in ones, then the person's own. */
export function layerList(ext) {
    const saved = ext.layers ?? [];
    const rows = BUILT_IN_LAYERS.map((l) => { const s = saved.find((x) => x.id === l.id); return { id: l.id, name: l.name, what: l.what, visible: s?.visible ?? true, locked: s?.locked ?? false, custom: false }; });
    for (const s of saved)
        if (s.custom && !rows.some((r) => r.id === s.id))
            rows.push({ id: s.id, name: s.name, visible: s.visible, locked: s.locked ?? false, custom: true });
    return rows;
}
export function layerOf(block, ext) {
    const own = ext.layer_of?.[block.id];
    if (own && (BUILT_IN_LAYERS.some((l) => l.id === own) || (ext.layers ?? []).some((l) => l.id === own)))
        return own;
    return block.type === "figure" || shapeOf(block) ? "illustrations" : "text";
}
export class DocModel {
    sid;
    version = 0;
    meta;
    blocks = new Map();
    order = [];
    state;
    comments = [];
    stats;
    constructor(state) { this.sid = state.sid; this.load(state); }
    /** Replace everything with a fresh state from the server (open, reload, restore, merge). */
    load(state) {
        this.state = state;
        this.sid = state.sid;
        this.version = state.version;
        this.meta = state.document;
        this.blocks = new Map(state.blocks.map((b) => [b.id, b]));
        this.order = state.blocks.map((b) => b.id);
        this.comments = state.comments;
        this.stats = state.stats;
    }
    list() { return this.order.map((id) => this.blocks.get(id)).filter((b) => b !== undefined); }
    block(id) { return this.blocks.get(id); }
    indexOf(id) { return this.order.indexOf(id); }
    get ext() { return ((this.meta.extensions ?? {})["slai.writer"] ?? {}); }
    get readOnly() { return this.state.readOnly || !this.state.access.canEdit; }
    /** Merge a server patch. Returns what changed so the view can update only that. */
    applyPatch(patch) {
        const changed = [];
        const removed = [];
        for (const [id, block] of Object.entries(patch.blocks)) {
            if (block === null) {
                if (this.blocks.delete(id))
                    removed.push(id);
            }
            else {
                this.blocks.set(id, block);
                changed.push(id);
            }
        }
        let reordered = false;
        if (patch.order) {
            this.order = patch.order.filter((id) => this.blocks.has(id));
            reordered = true;
        }
        else if (removed.length)
            this.order = this.order.filter((id) => this.blocks.has(id));
        let documentChanged = false;
        if (patch.document) {
            this.meta = { ...this.meta, ...patch.document };
            documentChanged = true;
        }
        this.version = patch.version;
        this.stats = patch.stats;
        this.state = { ...this.state, version: patch.version, dirty: patch.dirty, undo: patch.undo, redo: patch.redo, revision: patch.revision, signatures: patch.signatures, notices: patch.notices, stats: patch.stats, document: this.meta };
        return { changed, removed, reordered, documentChanged };
    }
    /** Geometry of the section a block belongs to (or the first section), in millimetres. */
    geometry(sectionId) {
        const sections = this.meta.sections ?? [];
        const section = sections.find((s) => s.id === sectionId) ?? sections[0] ?? { id: "s1" };
        const page = section.page ?? {};
        const size = PAGE_MM[page.size ?? "A4"] ?? PAGE_MM["A4"];
        let [w, h] = size;
        if (page.width_mm && page.height_mm) {
            w = page.width_mm;
            h = page.height_mm;
        }
        if (page.orientation === "landscape" && w < h)
            [w, h] = [h, w];
        const m = page.margins_mm ?? {};
        const stored = { top: m.top ?? DEFAULT_MARGIN, right: m.right ?? DEFAULT_MARGIN, bottom: m.bottom ?? DEFAULT_MARGIN, left: m.left ?? DEFAULT_MARGIN };
        const book = bookOf(this.meta, section.id);
        const margins = effectiveMargins(stored, book, 1);
        return {
            widthMm: w, heightMm: h, columns: section.columns ?? 1, section, margins, stored, book,
            headerMm: page.header_mm ?? defaultBand(margins.top), footerMm: page.footer_mm ?? defaultBand(margins.bottom),
        };
    }
    plainText() { return this.list().map((b) => b.type === "table" ? (b.table?.rows ?? []).map((r) => r.map((c) => c.text).join("\t")).join("\n") : b.text).join("\n"); }
    headings() {
        return this.list().filter((b) => b.type === "heading").map((b) => ({ id: b.id, level: b.attributes?.level ?? 1, text: b.text }));
    }
}
/* ------------------------------------------------------------------------------------------ the operation queue */
export class StaleVersion extends Error {
    constructor() { super("This document changed since your screen last updated."); this.name = "StaleVersion"; }
}
/** Operations that carry what the person typed: they are kept, in order, while the server cannot be reached. */
const TYPED = new Set(["text", "format", "table_cell", "table_cell_text", "caption"]);
/** Typing, and the corrections AutoCorrect makes to it (already on the page, so they must reach the server too). */
function keptForLater(op) {
    return TYPED.has(op.op) || (op.op === "batch" && isAutoCorrectLabel(op.label));
}
/** The request may or may not have reached the server, and nothing refused it. */
export function unreachable(error) {
    const failure = error;
    return failure?.code === "offline" || failure?.status === 0 || (typeof failure?.status === "number" && failure.status >= 502);
}
/** Queues with unconfirmed changes, including those of a document screen that has been left: the window must not close on them silently. */
const waiting = new Set();
export function holdingAnywhere() { return waiting.size > 0; }
/** Sends operations one at a time, each tagged with the version the browser last saw, and applies the patch that comes back.
 *
 *  A request whose reply never arrived may already have changed the document. It is kept and sent again, unchanged, with the same
 *  operation id (the server answers it once), before anything newer goes out. */
export class OpQueue {
    model;
    onPatch;
    onStale;
    post;
    chain = Promise.resolve();
    held = [];
    pending = 0;
    /** Told when a change sent again is answered with the whole document rather than a patch. */
    onState = null;
    constructor(model, onPatch, onStale, post = (path, body) => api.post(path, body)) {
        this.model = model;
        this.onPatch = onPatch;
        this.onStale = onStale;
        this.post = post;
    }
    /** Changes the server has not confirmed yet. */
    get holding() { return this.held.length; }
    /** True while an unconfirmed change concerns this block: what is on the page is ahead of the server's copy. */
    holds(block) {
        const touches = (op) => op.block === block
            || (op.ops?.some(touches) ?? false);
        return this.held.some((request) => touches(request.op));
    }
    /** `prepare` makes the operation anew from the document as it is when this operation's turn comes. */
    send(op, prepare) {
        return this.submit("ops", { op }, op, prepare);
    }
    /** A change sent to `/docs/{sid}/{action}` that the server applies at most once (operations, undo, redo). */
    submit(action, body, op, prepare) {
        return this.enqueue(async () => {
            const request = { path: `/docs/${encodeURIComponent(this.model.sid)}/${action}`, body: { ...body, opId: crypto.randomUUID() }, op, sent: false };
            try {
                await this.drain();
            }
            catch (error) {
                if (unreachable(error) && keptForLater(op))
                    this.hold(request);
                throw error;
            }
            if (prepare) {
                request.op = prepare();
                request.body["op"] = request.op;
            }
            try {
                return await this.deliver(request);
            }
            catch (error) {
                if (unreachable(error))
                    this.hold(request);
                else
                    this.refused(error);
                throw error;
            }
        });
    }
    /** Run other server work (citations, EMBED apply, AI apply...) in the same order as the edits, so versions never cross. */
    run(work) {
        return this.enqueue(async () => { await this.drain(); return work(); });
    }
    /** Send what is being held. Rejects while the server still cannot be reached. */
    resend() {
        return this.enqueue(() => this.drain());
    }
    /** Resolves when everything queued so far has been sent. */
    async idle() { await this.chain; }
    enqueue(work) {
        this.pending += 1;
        const go = async () => { try {
            return await work();
        }
        finally {
            this.pending -= 1;
        } };
        const next = this.chain.then(go, go);
        this.chain = next.catch(() => undefined);
        return next;
    }
    hold(request) { this.held.push(request); waiting.add(this); }
    async drain() {
        while (this.held.length) {
            const request = this.held[0];
            try {
                const reply = await this.deliver(request, () => { this.held.shift(); if (!this.held.length)
                    waiting.delete(this); });
                if (reply.state)
                    this.onState?.(reply.state);
            }
            catch (error) {
                if (!unreachable(error)) {
                    this.held = [];
                    waiting.delete(this);
                    this.refused(error);
                }
                throw error;
            }
        }
    }
    async deliver(request, confirmed = () => undefined) {
        // A request that has already left keeps the version it was made against; one that never left is made against the newest.
        if (!request.sent)
            request.body["base"] = this.model.version;
        request.sent = true;
        const reply = await this.post(request.path, request.body);
        confirmed();
        const nested = reply;
        const patch = nested.patch ?? (nested.state === undefined ? reply : undefined);
        if (patch)
            this.onPatch(patch, request.op);
        return reply;
    }
    refused(error) {
        const details = error.details;
        if (details?.kind === "stale_version")
            this.onStale();
    }
}
