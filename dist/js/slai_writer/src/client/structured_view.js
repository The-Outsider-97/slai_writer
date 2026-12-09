import * as A from "./actions.js";
import { announce, clear, h, labelled, openDialog, s, toast } from "./kit.js";
import { errorText } from "./net.js";
import * as D from "./structured_data.js";
const THEME_COLOURS = { light: { paper: "#ffffff" }, dark: { paper: "#1e1e1e" }, print: { paper: "#ffffff" } };
const HEADER = 22;
const LINE = 16;
const TREE_PAGE = 300;
export class StructuredWorkspace {
    ctx;
    el;
    head;
    tabs;
    status;
    stage;
    inspector;
    problems;
    title;
    block = null;
    payload = null;
    selected = null;
    viewports = new Map();
    treeOffset = 0;
    busy = Promise.resolve();
    seq = 0;
    listeners = new Set();
    pendingSource = null;
    svgRoot = null;
    frame = 0;
    offEditor = () => undefined;
    constructor(ctx) {
        this.ctx = ctx;
        this.title = h("strong", { class: "sd-title" });
        this.status = h("span", { class: "sd-status", attrs: { role: "status", "aria-live": "polite" } });
        this.tabs = h("div", { class: "sd-tabs", attrs: { role: "tablist", "aria-label": "Views of the structured data" } });
        const close = h("button", { type: "button", class: "btn plain sd-close", text: "Close editor", attrs: { "aria-label": "Close the structured data editor" } });
        close.addEventListener("click", () => this.close());
        this.head = h("div", { class: "sd-head" }, this.title, this.tabs, this.status, close);
        this.stage = h("div", { class: "sd-stage" });
        this.inspector = h("aside", { class: "sd-inspector", attrs: { "aria-label": "Selected element" } });
        this.problems = h("div", { class: "sd-problems", attrs: { "aria-label": "Validation" } });
        this.el = h("section", { class: "sd-dock", hidden: true, attrs: { "aria-label": "Structured data editor", role: "region" } }, this.head, h("div", { class: "sd-main" }, this.stage, this.inspector), this.problems);
        this.el.addEventListener("keydown", (e) => { if (e.key === "Escape" && !(e.target instanceof HTMLTextAreaElement) && !(e.target instanceof HTMLInputElement) && !(e.target instanceof HTMLSelectElement)) {
            e.stopPropagation();
            this.close();
        } });
    }
    /* --------------------------------------------------------------------------------------------------------------------------- state */
    get blockId() { return this.block; }
    get isOpen() { return this.block !== null; }
    get ext() { return this.block ? D.structuredOf(this.ctx.ed.model.block(this.block)) : null; }
    get view() { return this.payload?.view ?? this.ext?.view ?? "diagram"; }
    get readOnly() { return this.ctx.ed.readOnly; }
    get stale() { return this.payload?.stale === true; }
    on(fn) { this.listeners.add(fn); return () => { this.listeners.delete(fn); }; }
    changed() { for (const fn of [...this.listeners])
        fn(); }
    fail(error) { toast(errorText(error), { kind: "error", timeoutMs: 8000 }); }
    /** The element commands act on: the one in the editor, else the structured element selected on the page. */
    target() {
        if (this.block)
            return this.block;
        const id = this.ctx.ed.selectedBlock;
        return id && D.structuredOf(this.ctx.ed.model.block(id)) ? id : null;
    }
    /** Open the editor on the target element if it is not open. Resolves false when there is no element to work on. */
    async ensure() {
        if (this.block)
            return true;
        const id = this.target();
        if (!id) {
            toast("Select a structured data element on the page, or insert one from the Data group.", { kind: "info" });
            return false;
        }
        await this.open(id);
        return true;
    }
    /** The selection resolved against the current picture: the box and row it stands for, and the box above it. */
    selection() {
        const g = this.payload?.geometry;
        if (this.selected === null || !g || this.view !== "diagram")
            return this.selected === null ? null : { path: this.selected, box: null, row: null, parent: null };
        const box = g.boxes.find((b) => b.path === this.selected) ?? null;
        const owner = box ?? D.boxFor(g, this.selected);
        const row = owner?.rows.find((r) => r.path === this.selected) ?? null;
        return { path: this.selected, box, row, parent: box ? D.parentOf(g, box) : owner };
    }
    /* --------------------------------------------------------------------------------------------------------------------------- open, close */
    async open(block, view) {
        if (this.block !== block) {
            this.block = block;
            this.selected = null;
            this.treeOffset = 0;
            this.pendingSource = null;
            this.offEditor();
            this.offEditor = this.ctx.ed.events.on((e) => {
                if (e.type === "patch" || e.type === "reloaded") {
                    if (!D.structuredOf(this.ctx.ed.model.block(block)))
                        this.close();
                    else
                        void this.refresh();
                }
            });
        }
        this.el.hidden = false;
        if (view && view !== this.ext?.view)
            await this.act([{ kind: "view", view }], "Change view").catch(() => undefined);
        await this.refresh();
        this.changed();
        this.focusStage();
    }
    close() {
        if (!this.block)
            return;
        this.flushSource();
        const was = this.block;
        this.block = null;
        this.payload = null;
        this.selected = null;
        this.offEditor();
        this.offEditor = () => undefined;
        this.el.hidden = true;
        clear(this.stage);
        this.changed();
        window.setTimeout(() => this.ctx.ed.page.el.querySelector(`[data-id="${CSS.escape(was)}"]`)?.scrollIntoView({ block: "nearest" }), 0);
        announce("Structured data editor closed.");
        this.ctx.ed.page.redecorate();
    }
    focusStage() { (this.stage.querySelector("[tabindex='0']") ?? this.stage).focus({ preventScroll: true }); }
    /** Read the element again from the server and draw it. Requests that arrive while one is running are folded into one more read afterwards, so a burst of
     *  patch events (an edit announces itself more than once) draws once or twice, in order, and never moves focus mid-gesture. */
    refresh() {
        if (this.refreshing) {
            this.refreshAgain = true;
            return this.refreshing;
        }
        const run = (async () => { do {
            this.refreshAgain = false;
            await this.refreshOnce();
        } while (this.refreshAgain); })();
        this.refreshing = run.finally(() => { this.refreshing = null; });
        return this.refreshing;
    }
    refreshing = null;
    refreshAgain = false;
    async refreshOnce() {
        const block = this.block;
        if (!block)
            return;
        const mine = ++this.seq;
        try {
            const payload = await D.fetchView(this.ctx.sid, block, { view: this.ext?.view ?? "diagram", offset: this.treeOffset, limit: TREE_PAGE, depth: 2 });
            if (mine !== this.seq || this.block !== block)
                return;
            this.payload = payload;
            if (this.selected !== null && payload.geometry && this.view === "diagram") {
                const hit = D.carrySelection(payload.geometry, this.selected);
                if (hit && hit.path !== this.selected && !D.boxFor(payload.geometry, this.selected))
                    this.selected = hit.path;
            }
            this.paint();
            this.changed();
        }
        catch (error) {
            if (mine === this.seq)
                this.fail(error);
        }
    }
    /** One operation, one undo step. The answer is applied to the document before the view is read again. */
    async act(actions, label) {
        const block = this.block;
        if (!block || this.readOnly)
            return false;
        const run = async () => {
            try {
                await this.ctx.ed.op(D.setOp(block, actions, label));
                return true;
            }
            catch (error) {
                this.fail(error);
                return false;
            }
        };
        const next = this.busy.then(run);
        this.busy = next.catch(() => undefined);
        const ok = await next;
        if (ok) {
            await this.refresh();
            this.ctx.ui.refreshStatus();
        }
        return ok;
    }
    async edit(op, label) { this.flushSource(); return this.act([{ kind: "edit", op }], label); }
    /* --------------------------------------------------------------------------------------------------------------------------- views */
    async setView(view) { this.flushSource(); if (view !== this.view) {
        this.treeOffset = 0;
        await this.act([{ kind: "view", view }], "Change view");
    } }
    paint() {
        const p = this.payload;
        const ext = this.ext;
        if (!p || !ext)
            return;
        this.title.textContent = `${D.FORMAT_LABEL[ext.format]}${ext.source.name ? `: ${ext.source.name}` : ""}${ext.source.mode === "linked" ? " (linked)" : ""}`;
        this.paintTabs();
        this.status.textContent = p.stale ? "Source has errors: showing the last valid picture" : p.report.counts.error ? `${p.report.counts.error} error${p.report.counts.error === 1 ? "" : "s"}` : p.report.counts.warning ? `${p.report.counts.warning} warning${p.report.counts.warning === 1 ? "" : "s"}` : "Valid";
        this.status.dataset["state"] = p.stale || p.report.counts.error ? "bad" : p.report.counts.warning ? "warn" : "ok";
        const focusInside = this.stage.contains(document.activeElement);
        const focusedPath = focusInside ? document.activeElement?.dataset?.["path"] : undefined;
        clear(this.stage);
        this.svgRoot = null;
        if (p.view === "source")
            this.paintSource(p);
        else if (p.empty && !p.geometry && !p.tree)
            this.stage.appendChild(h("p", { class: "sd-empty", text: p.empty + " Switch to Source code to fix it." }));
        else if (p.view === "tree" && p.tree)
            this.paintTree(p.tree);
        else if (p.geometry)
            this.paintDiagram(p.geometry, p.view === "schema");
        this.paintInspector();
        this.paintProblems(p);
        if (focusInside) {
            const same = focusedPath !== undefined && p.view === "tree" ? [...this.stage.querySelectorAll("[role=treeitem]")].find((n) => n.dataset["path"] === focusedPath) : undefined;
            if (same) {
                this.stage.querySelectorAll("[role=treeitem]").forEach((n) => n.setAttribute("tabindex", "-1"));
                same.setAttribute("tabindex", "0");
                same.focus({ preventScroll: true });
            }
            else
                this.focusStage();
        }
    }
    paintTabs() {
        clear(this.tabs);
        for (const [id, label] of D.VIEWS) {
            const b = h("button", { type: "button", class: "sd-tab", text: label, attrs: { role: "tab", "aria-selected": String(id === this.view), tabindex: id === this.view ? "0" : "-1" } });
            b.addEventListener("click", () => { void this.setView(id); });
            this.tabs.appendChild(b);
        }
        this.tabs.onkeydown = (e) => {
            if (e.key !== "ArrowRight" && e.key !== "ArrowLeft")
                return;
            const ids = D.VIEWS.map(([id]) => id);
            const next = ids[(ids.indexOf(this.view) + (e.key === "ArrowRight" ? 1 : ids.length - 1)) % ids.length];
            if (next) {
                void this.setView(next).then(() => this.tabs.querySelector("[aria-selected=true]")?.focus());
            }
        };
    }
    /* ------------------------------------------------------------------------------------------------------ the node and schema diagrams */
    viewportKey() { return `${this.block}:${this.view}`; }
    get viewport() { return this.viewports.get(this.viewportKey()) ?? { zoom: 1, x: 16, y: 16 }; }
    stageSize() { return [Math.max(200, this.stage.clientWidth || 600), Math.max(120, this.stage.clientHeight || 300)]; }
    setViewport(v) { this.viewports.set(this.viewportKey(), { zoom: D.clampZoom(v.zoom), x: v.x, y: v.y }); this.applyViewport(); this.changed(); }
    fit() { const g = this.payload?.geometry; if (g) {
        const [w, hh] = this.stageSize();
        this.setViewport(D.fitViewport(g.bounds, w, hh));
    } }
    fitWidth() { const g = this.payload?.geometry; if (g) {
        const [w] = this.stageSize();
        this.setViewport(D.fitWidth(g.bounds, w));
    } }
    actualSize() { const v = this.viewport; const [w, hh] = this.stageSize(); this.setViewport(D.zoomAt(v, 1 / v.zoom, w / 2, hh / 2)); }
    zoomBy(factor) { const [w, hh] = this.stageSize(); this.setViewport(D.zoomAt(this.viewport, factor, w / 2, hh / 2)); }
    applyViewport() {
        const v = this.viewport;
        this.svgRoot?.setAttribute("transform", `translate(${v.x} ${v.y}) scale(${v.zoom})`);
        window.cancelAnimationFrame(this.frame);
        this.frame = window.requestAnimationFrame(() => this.drawVisible());
    }
    paintDiagram(g, schema) {
        const theme = this.payload?.theme ?? "light";
        const svg = s("svg", { class: `sd-svg theme-${theme}`, attrs: { role: "group", "aria-label": schema ? "Schema diagram" : "Node diagram", width: "100%", height: "100%", focusable: "false" }, data: { theme } });
        const root = s("g", { class: "sd-vp" });
        svg.appendChild(root);
        this.svgRoot = root;
        const stage = h("div", { class: "sd-canvas", tabindex: 0, attrs: { role: "application", "aria-roledescription": "diagram", "aria-label": `${schema ? "Schema diagram" : "Node diagram"} with ${g.boxes.length} boxes. Arrow keys move between boxes, Enter collapses or expands, F2 edits.` } }, svg);
        stage.dataset["theme"] = theme;
        this.stage.appendChild(stage);
        if (!this.viewports.has(this.viewportKey())) {
            const [w, hh] = this.stageSize();
            this.viewports.set(this.viewportKey(), D.fitViewport(g.bounds, w, hh));
        }
        this.bindDiagram(stage, svg, g, schema);
        this.applyViewport();
    }
    drawVisible() {
        const g = this.payload?.geometry;
        const root = this.svgRoot;
        if (!g || !root)
            return;
        const v = this.viewport;
        const [w, hh] = this.stageSize();
        const [x0, y0] = D.toDiagram(v, 0, 0);
        const [x1, y1] = D.toDiagram(v, w, hh);
        const pad = 80;
        const inView = (bx, by, bw, bh) => bx + bw >= x0 - pad && bx <= x1 + pad && by + bh >= y0 - pad && by <= y1 + pad;
        clear(root);
        const edges = s("g", { class: "sd-edges", attrs: { "aria-hidden": "true" } });
        const boxes = s("g", { class: "sd-boxes" });
        const shown = new Set();
        for (const b of g.boxes)
            if (inView(b.x, b.y, b.w, b.h) || b.path === this.selected)
                shown.add(b.id);
        for (const e of g.edges) {
            const xs = e.path.map((p) => p[0]), ys = e.path.map((p) => p[1]);
            const ex = Math.min(...xs), ey = Math.min(...ys);
            if (shown.has(e.from) || shown.has(e.to) || inView(ex, ey, Math.max(...xs) - ex, Math.max(...ys) - ey))
                edges.appendChild(this.edgeEl(e, g.orientation ?? "TB"));
        }
        for (const b of g.boxes)
            if (shown.has(b.id))
                boxes.appendChild(this.boxEl(b));
        root.append(edges, boxes);
    }
    edgeEl(e, orientation) {
        const pts = e.path;
        const first = pts[0], last = pts[pts.length - 1];
        let d;
        if (pts.length > 2)
            d = "M" + pts.map((p) => `${p[0]} ${p[1]}`).join(" L");
        else {
            const horizontal = orientation === "LR" || orientation === "RL";
            const mx = (first[0] + last[0]) / 2, my = (first[1] + last[1]) / 2;
            d = horizontal ? `M${first[0]} ${first[1]} C${mx} ${first[1]} ${mx} ${last[1]} ${last[0]} ${last[1]}` : `M${first[0]} ${first[1]} C${first[0]} ${my} ${last[0]} ${my} ${last[0]} ${last[1]}`;
        }
        const g = s("g", { class: `sd-edge ${e.kind}` });
        g.appendChild(s("path", { attrs: { d, fill: "none" } }));
        if (e.label && e.kind !== "child")
            g.appendChild(s("text", { class: "sd-edge-label", attrs: { x: (first[0] + last[0]) / 2, y: (first[1] + last[1]) / 2 - 3, "text-anchor": "middle" }, text: e.label }));
        return g;
    }
    boxEl(b) {
        const selected = b.path === this.selected;
        const g = s("g", { class: `sd-box k-${b.kind}${selected ? " selected" : ""}${b.dashed ? " dashed" : ""}${b.collapsed ? " collapsed" : ""}`,
            attrs: { transform: `translate(${b.x} ${b.y})`, "data-id": b.id, "data-path": b.path, role: "img", "aria-label": D.describeBox(b) } });
        g.appendChild(s("rect", { class: "sd-frame", attrs: { width: b.w, height: b.h, rx: 6 } }));
        g.appendChild(s("rect", { class: "sd-head", attrs: { width: b.w, height: HEADER, rx: 6 } }));
        g.appendChild(s("text", { class: "sd-ttl", attrs: { x: 8, y: 15 }, text: b.title }));
        if (b.badge)
            g.appendChild(s("text", { class: "sd-badge", attrs: { x: b.w - 8, y: 15, "text-anchor": "end" }, text: b.badge }));
        b.rows.forEach((r, i) => {
            const y = HEADER + i * LINE;
            const rowSel = r.path !== null && r.path === this.selected;
            const row = s("g", { class: `sd-row t-${r.t}${rowSel ? " selected" : ""}`, attrs: { "data-path": r.path ?? undefined } });
            row.appendChild(s("rect", { class: "sd-rowbg", attrs: { x: 1, y, width: b.w - 2, height: LINE } }));
            if (r.k)
                row.appendChild(s("text", { class: "sd-key", attrs: { x: 8, y: y + 12 }, text: r.k }));
            row.appendChild(s("text", { class: "sd-val", attrs: { x: r.k ? 8 + (r.k.length + 1) * 7.2 : 8, y: y + 12 }, text: r.v }));
            g.appendChild(row);
        });
        if (b.hidden)
            g.appendChild(s("text", { class: "sd-more", attrs: { x: 8, y: b.h - 5 }, text: `+${b.hidden} hidden` }));
        return g;
    }
    bindDiagram(stage, svg, g, schema) {
        let drag = null;
        const local = (e) => { const r = svg.getBoundingClientRect(); return [e.clientX - r.left, e.clientY - r.top]; };
        const hit = (e) => {
            const [px, py] = local(e);
            const [x, y] = D.toDiagram(this.viewport, px, py);
            const box = D.boxAt(g, x, y);
            return box ? { box, row: D.rowAt(box, y, HEADER, LINE) } : null;
        };
        svg.addEventListener("pointerdown", (e) => {
            if (e.button !== 0)
                return;
            const found = hit(e);
            const v = this.viewport;
            const [px, py] = local(e);
            if (found) {
                const path = found.row?.path ?? found.box.path;
                this.select(path, false);
                drag = { kind: "box", px, py, vx: v.x, vy: v.y, box: found.box, dx: 0, dy: 0, moved: false };
                if (this.readOnly || schema)
                    drag = { kind: "pan", px, py, vx: v.x, vy: v.y, moved: false };
            }
            else
                drag = { kind: "pan", px, py, vx: v.x, vy: v.y, moved: false };
            svg.setPointerCapture(e.pointerId);
            stage.focus({ preventScroll: true });
        });
        svg.addEventListener("pointermove", (e) => {
            if (!drag)
                return;
            const [px, py] = local(e);
            const dx = px - drag.px, dy = py - drag.py;
            if (Math.abs(dx) + Math.abs(dy) > 3)
                drag.moved = true;
            if (!drag.moved)
                return;
            if (drag.kind === "pan") {
                this.viewports.set(this.viewportKey(), { zoom: this.viewport.zoom, x: drag.vx + dx, y: drag.vy + dy });
                this.svgRoot?.setAttribute("transform", `translate(${this.viewport.x} ${this.viewport.y}) scale(${this.viewport.zoom})`);
            }
            else if (drag.box) {
                drag.dx = dx / this.viewport.zoom;
                drag.dy = dy / this.viewport.zoom;
                this.svgRoot?.querySelector(`.sd-box[data-id="${drag.box.id}"]`)?.setAttribute("transform", `translate(${drag.box.x + drag.dx} ${drag.box.y + drag.dy})`);
            }
        });
        const end = (e) => {
            const d = drag;
            drag = null;
            if (svg.hasPointerCapture(e.pointerId))
                svg.releasePointerCapture(e.pointerId);
            if (!d)
                return;
            if (d.kind === "pan") {
                if (d.moved) {
                    this.applyViewport();
                    this.changed();
                }
                else if (!hit(e))
                    this.select(null, false);
                return;
            }
            if (d.moved && d.box)
                void this.act([{ kind: "move_box", path: d.box.path, x: Math.round(d.box.x + (d.dx ?? 0)), y: Math.round(d.box.y + (d.dy ?? 0)) }], "Move box");
            else {
                this.drawVisible();
                this.paintInspector();
                this.changed();
            }
        };
        svg.addEventListener("pointerup", end);
        svg.addEventListener("pointercancel", end);
        svg.addEventListener("dblclick", (e) => {
            const found = hit(e);
            if (!found || schema)
                return;
            if (found.row?.path && found.row.t !== "more")
                this.focusInspector("value");
            else
                void this.toggleCollapse(found.box);
        });
        svg.addEventListener("wheel", (e) => {
            e.preventDefault();
            const [px, py] = local(e);
            if (e.ctrlKey || e.metaKey)
                this.setViewport(D.zoomAt(this.viewport, e.deltaY < 0 ? 1.1 : 1 / 1.1, px, py));
            else {
                const v = this.viewport;
                this.setViewport({ zoom: v.zoom, x: v.x - (e.shiftKey ? e.deltaY : e.deltaX), y: v.y - (e.shiftKey ? 0 : e.deltaY) });
            }
        }, { passive: false });
        stage.addEventListener("keydown", (e) => this.diagramKey(e, g, schema));
    }
    currentBox(g) { return this.selected === null ? null : D.boxFor(g, this.selected); }
    diagramKey(e, g, schema) {
        const dirs = { ArrowUp: "up", ArrowDown: "down", ArrowLeft: "left", ArrowRight: "right" };
        const cur = this.currentBox(g);
        if (e.ctrlKey || e.metaKey || e.altKey)
            return;
        const dir = dirs[e.key];
        if (dir) {
            e.preventDefault();
            const from = cur ?? g.boxes[0];
            if (!from)
                return;
            const to = cur ? (e.shiftKey ? null : D.neighbour(g, from, dir)) : from;
            const target = to ?? (dir === "down" || dir === "right" ? D.firstChild(g, from) : D.parentOf(g, from));
            if (target)
                this.select(target.path, true);
            return;
        }
        switch (e.key) {
            case "Enter":
            case " ":
                if (cur && !schema) {
                    e.preventDefault();
                    void this.toggleCollapse(cur);
                }
                break;
            case "F2":
                if (!schema) {
                    e.preventDefault();
                    this.focusInspector("value");
                }
                break;
            case "Delete":
                if (!schema && this.selected !== null && this.selected !== "") {
                    e.preventDefault();
                    void this.removeSelected();
                }
                break;
            case "+":
            case "=":
                e.preventDefault();
                this.zoomBy(1.2);
                break;
            case "-":
                e.preventDefault();
                this.zoomBy(1 / 1.2);
                break;
            case "0":
                e.preventDefault();
                this.fit();
                break;
            case "1":
                e.preventDefault();
                this.actualSize();
                break;
            case "Home": {
                const first = g.boxes[0];
                if (first) {
                    e.preventDefault();
                    this.select(first.path, true);
                }
                break;
            }
            default: break;
        }
    }
    /** Select a node by pointer; with `reveal` the diagram pans just enough to show it, and a screen reader is told what it is. */
    select(path, reveal) {
        this.selected = path;
        const g = this.payload?.geometry;
        if (g && this.view !== "tree" && this.view !== "source") {
            if (reveal && path !== null) {
                const b = D.boxFor(g, path);
                if (b) {
                    const [w, hh] = this.stageSize();
                    this.viewports.set(this.viewportKey(), D.revealBox(this.viewport, b, w, hh));
                    this.applyViewport();
                    announce(D.describeBox(b));
                }
            }
            this.svgRoot?.setAttribute("transform", `translate(${this.viewport.x} ${this.viewport.y}) scale(${this.viewport.zoom})`);
            this.drawVisible();
        }
        this.paintInspector();
        this.changed();
    }
    async toggleCollapse(b) {
        if (this.view !== "diagram")
            return;
        const hasKids = this.payload?.geometry?.edges.some((e) => e.kind === "child" && e.from === b.id) || b.collapsed || b.hidden > 0;
        if (!hasKids)
            return;
        await this.act([{ kind: "collapse", paths: [b.path], state: b.collapsed || b.hidden > 0 ? "expanded" : "collapsed" }], "Collapse or expand");
    }
    /* --------------------------------------------------------------------------------------------------------------------------- tree */
    paintTree(t) {
        const list = h("ul", { class: "sd-tree", attrs: { role: "tree", "aria-label": "Outline of the document", "aria-multiselectable": "false" } });
        const rows = t.rows;
        const focusIndex = Math.max(0, rows.findIndex((r) => r.path === this.selected));
        rows.forEach((r, i) => {
            const li = h("li", { class: `sd-node k-${r.kind}${r.path === this.selected ? " selected" : ""}`,
                attrs: { role: "treeitem", "aria-level": r.depth + 1, "aria-expanded": r.children ? String(r.open) : null, "aria-selected": String(r.path === this.selected), tabindex: i === focusIndex ? "0" : "-1", "data-path": r.path } });
            li.style.setProperty("--depth", String(r.depth));
            li.append(h("span", { class: "sd-twist", text: r.children ? (r.open ? "▾" : "▸") : "", attrs: { "aria-hidden": "true" } }), h("span", { class: "sd-label", text: r.label }), h("span", { class: "sd-sum", text: r.summary }));
            li.addEventListener("click", (e) => { e.stopPropagation(); this.select(r.path, false); this.refreshTreeSelection(list); if (e.target.classList.contains("sd-twist") && r.children)
                void this.treeToggle(r); });
            li.addEventListener("dblclick", () => { if (r.children)
                void this.treeToggle(r);
            else
                this.focusInspector("value"); });
            list.appendChild(li);
        });
        list.addEventListener("keydown", (e) => {
            const items = [...list.querySelectorAll("[role=treeitem]")];
            const at = items.indexOf(document.activeElement);
            const next = D.treeKey(rows, at, e.key);
            if (next) {
                e.preventDefault();
                if (next.focus !== undefined) {
                    const t2 = items[next.focus];
                    items.forEach((n) => n.setAttribute("tabindex", "-1"));
                    t2?.setAttribute("tabindex", "0");
                    t2?.focus();
                    const path = t2?.dataset["path"];
                    if (path !== undefined) {
                        this.selected = path;
                        this.paintInspector();
                        this.refreshTreeSelection(list);
                        this.changed();
                    }
                }
                if (next.toggle) {
                    const r = rows[at];
                    if (r)
                        void this.treeSet(r, next.toggle);
                }
            }
            else if (e.key === "Enter" || e.key === "F2") {
                e.preventDefault();
                this.focusInspector("value");
            }
            else if (e.key === "Delete" && this.selected) {
                e.preventDefault();
                void this.removeSelected();
            }
        });
        this.stage.appendChild(list);
        const pages = h("div", { class: "sd-pager" });
        if (t.total > TREE_PAGE) {
            const prev = h("button", { type: "button", class: "btn plain", text: "Previous rows", disabled: t.offset === 0 });
            const next = h("button", { type: "button", class: "btn plain", text: "Next rows", disabled: t.offset + TREE_PAGE >= t.total });
            prev.addEventListener("click", () => { this.treeOffset = Math.max(0, this.treeOffset - TREE_PAGE); void this.refresh(); });
            next.addEventListener("click", () => { this.treeOffset += TREE_PAGE; void this.refresh(); });
            pages.append(prev, h("span", { text: `Rows ${t.offset + 1}–${Math.min(t.total, t.offset + TREE_PAGE)} of ${t.total}` }), next);
            this.stage.appendChild(pages);
        }
    }
    refreshTreeSelection(list) {
        list.querySelectorAll("[role=treeitem]").forEach((n) => { const on = n.dataset["path"] === this.selected; n.classList.toggle("selected", on); n.setAttribute("aria-selected", String(on)); });
    }
    treeSet(r, state) { this.selected = r.path; return this.act([{ kind: "tree", paths: [r.path], state }], "Open or close"); }
    treeToggle(r) { return this.treeSet(r, r.open ? "closed" : "open"); }
    /* --------------------------------------------------------------------------------------------------------------------------- source */
    paintSource(p) {
        const area = h("textarea", { class: "sd-source", value: this.pendingSource ?? p.text ?? "", attrs: { spellcheck: "false", "aria-label": `Source code, ${D.FORMAT_LABEL[p.format]}`, wrap: "off", autocapitalize: "off", autocomplete: "off" } });
        area.readOnly = this.readOnly;
        area.addEventListener("input", () => { this.pendingSource = area.value; this.status.textContent = "Edited: press Ctrl+Enter or leave the field to apply"; });
        area.addEventListener("blur", () => { this.flushSource(); });
        area.addEventListener("keydown", (e) => {
            if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
                e.preventDefault();
                this.flushSource();
            }
            if (e.key === "Tab" && !e.shiftKey && !e.ctrlKey) {
                e.preventDefault();
                const at = area.selectionStart;
                area.setRangeText("  ", at, area.selectionEnd, "end");
                this.pendingSource = area.value;
            }
        });
        this.stage.appendChild(area);
    }
    /** Send what was typed in the source view (an unfinished or invalid text is kept as typed; the server marks the picture stale, it never drops text). */
    flushSource() {
        if (this.pendingSource === null || !this.block)
            return;
        const text = this.pendingSource;
        this.pendingSource = null;
        if (text === this.ext?.source.text)
            return;
        void this.act([{ kind: "source", text }], "Edit source");
    }
    /** Put the caret of the source view at a line and column (a finding the person chose). */
    async goToSource(line, column) {
        await this.setView("source");
        const area = this.stage.querySelector("textarea");
        if (!area)
            return;
        const lines = area.value.split("\n");
        let at = 0;
        for (let i = 0; i < Math.min(line - 1, lines.length - 1); i++)
            at += lines[i].length + 1;
        at += Math.max(0, column - 1);
        area.focus();
        area.setSelectionRange(at, at);
        area.scrollTop = Math.max(0, (line - 3) * 18);
    }
    /* --------------------------------------------------------------------------------------------------------------------------- inspector */
    focusInspector(what) { this.inspector.querySelector(`[data-field='${what}']`)?.focus(); }
    inspectorToken = 0;
    paintInspector() {
        clear(this.inspector);
        const p = this.payload;
        this.inspector.appendChild(h("h3", { text: "Selected element" }));
        if (!p || this.view === "schema") {
            this.inspector.appendChild(h("p", { class: "sd-hint", text: this.view === "schema" ? "The schema diagram is read-only. Edit the schema from the Validation group." : "Nothing is selected." }));
            return;
        }
        if (this.view === "source") {
            this.inspector.appendChild(h("p", { class: "sd-hint", text: "Edit the text directly. Changes apply when you press Ctrl+Enter or leave the field." }));
            return;
        }
        const path = this.selected;
        if (path === null) {
            this.inspector.appendChild(h("p", { class: "sd-hint", text: "Select a box or a row. Arrow keys move between boxes." }));
            return;
        }
        this.inspector.appendChild(h("p", { class: "sd-path" }, h("span", { text: "Path " }), h("code", { text: path === "" ? "(root)" : path })));
        if (p.stale)
            this.inspector.appendChild(h("p", { class: "sd-hint", text: "The source has errors, so structural edits are paused. Fix the source first." }));
        const slot = h("div", { class: "sd-detail", attrs: { "aria-live": "polite" } });
        this.inspector.appendChild(slot);
        const token = ++this.inspectorToken;
        const block = this.block;
        if (!block || p.stale)
            return;
        void D.fetchNode(this.ctx.sid, block, path).then((info) => { if (token === this.inspectorToken && this.selected === path)
            this.fillInspector(slot, info); })
            .catch((error) => { if (token === this.inspectorToken)
            slot.appendChild(h("p", { class: "sd-hint", text: errorText(error) })); });
    }
    /** The fields for one node, from the exact data the server returned (not the clipped text in the picture). */
    fillInspector(slot, info) {
        const p = this.payload;
        if (!p)
            return;
        const ro = this.readOnly || p.stale;
        const path = info.path;
        const parentIsArray = info.parent_kind === "array";
        const canRename = path !== "" && info.parent_kind === "object" && info.key !== null && p.format !== "markdown";
        if (canRename) {
            const key = h("input", { type: "text", value: info.key ?? "", disabled: ro, attrs: { "aria-label": "Name", "data-field": "key" } });
            let renamed = false;
            const apply = () => { if (!renamed && key.value !== info.key) {
                renamed = true;
                void this.rename(path, key.value);
            } };
            key.addEventListener("change", apply);
            key.addEventListener("keydown", (e) => { if (e.key === "Enter") {
                e.preventDefault();
                apply();
            } if (e.key === "Escape") {
                e.stopPropagation();
                this.focusStage();
            } });
            slot.appendChild(h("label", { class: "sd-field" }, h("span", { text: "Name" }), key));
        }
        const types = D.VALUE_TYPES;
        if (types.includes(info.type) && p.format !== "markdown") {
            const type = h("select", { disabled: ro || !info.editable, attrs: { "aria-label": "Type" } }, D.VALUE_TYPES.map((t) => h("option", { value: t, text: t })));
            type.value = info.type;
            type.addEventListener("change", () => { void this.edit(D.editChangeType(path, type.value), "Change type"); });
            slot.appendChild(h("label", { class: "sd-field" }, h("span", { text: "Type" }), type));
            if (!info.container) {
                const multi = /\n/.test(info.value) || info.value.length > 80;
                const value = multi ? h("textarea", { rows: 4, value: info.value, disabled: ro || !info.editable, attrs: { "aria-label": "Value", "data-field": "value", spellcheck: "false" } })
                    : h("input", { type: "text", value: info.value, disabled: ro || !info.editable, attrs: { "aria-label": "Value", "data-field": "value" } });
                const error = h("p", { class: "sd-error", attrs: { role: "alert" } });
                let sent = false;
                const commit = () => {
                    if (sent || value.value === info.value) {
                        error.textContent = "";
                        return;
                    } // Enter and the change event both arrive: one edit, and none when nothing changed
                    const r = D.valueSpec(info.type, value.value);
                    if ("error" in r) {
                        error.textContent = r.error;
                        return;
                    }
                    error.textContent = "";
                    sent = true;
                    void this.edit(D.editReplace(path, r.spec), "Edit value");
                };
                value.addEventListener("change", commit);
                value.addEventListener("keydown", (event) => {
                    const e = event;
                    if (e.key === "Enter" && (!multi || e.ctrlKey || e.metaKey)) {
                        e.preventDefault();
                        commit();
                    }
                    if (e.key === "Escape") {
                        e.stopPropagation();
                        this.focusStage();
                    }
                });
                slot.append(h("label", { class: "sd-field" }, h("span", { text: "Value" }), value), error);
                if (info.truncated)
                    slot.appendChild(h("p", { class: "sd-hint", text: "This value is too long to edit here. Edit it in the Source code view." }));
            }
        }
        else if (!info.container) {
            slot.appendChild(h("p", { class: "sd-hint", text: info.value || info.raw }));
        }
        const bar = h("div", { class: "sd-actions" });
        const act = (label, run, disabled = false) => { const b = h("button", { type: "button", class: "btn plain", text: label, disabled: disabled || ro }); b.addEventListener("click", run); bar.appendChild(b); };
        const editableData = p.format !== "markdown";
        if (info.container && editableData)
            act("Add member…", () => { void this.addMemberDialog(path, info.type === "array"); });
        act("Duplicate", () => { void this.duplicateSelected(); }, path === "" || !editableData);
        act("Move up", () => { void this.moveSelected(-1); }, path === "" || info.index <= 0 || !editableData);
        act("Move down", () => { void this.moveSelected(1); }, path === "" || info.index >= info.count - 1 || !editableData);
        act("Delete", () => { void this.removeSelected(); }, path === "" || !editableData);
        const copy = h("button", { type: "button", class: "btn plain", text: "Copy path" });
        copy.addEventListener("click", () => { void navigator.clipboard?.writeText(path).then(() => announce("Path copied.")).catch(() => undefined); });
        bar.appendChild(copy);
        slot.appendChild(bar);
        void parentIsArray;
    }
    /* --------------------------------------------------------------------------------------------------------------------------- structure commands */
    rename(path, key) { return this.edit(D.editRename(path, key), "Rename"); }
    async removeSelected() {
        const path = this.selected;
        if (path === null || path === "")
            return false;
        const sel = this.selection();
        const ok = await this.edit(D.editRemove(path), "Delete");
        if (ok) {
            this.selected = sel?.parent?.path ?? D.parentPointer(path);
            this.refreshSelection();
        }
        return ok;
    }
    async duplicateSelected() { return this.selected ? this.edit(D.editDuplicate(this.selected), "Duplicate") : false; }
    addMember(parent, spec, key) { return this.edit(D.editInsert(parent, spec, key), "Add"); }
    changeTypeSelected(type) { return this.selected ? this.edit(D.editChangeType(this.selected, type), "Change type") : Promise.resolve(false); }
    /** Move the selected member or item one place among its siblings (the server says where it is and how many there are). */
    async moveSelected(delta) {
        const path = this.selected;
        if (path === null || path === "" || !this.block)
            return false;
        let info;
        try {
            info = await D.fetchNode(this.ctx.sid, this.block, path);
        }
        catch (error) {
            this.fail(error);
            return false;
        }
        const to = info.index + delta;
        if (to < 0 || to >= info.count || info.parent === null) {
            announce("It is already at the end.");
            return false;
        }
        const parent = info.parent;
        const keyed = info.parent_kind === "object";
        const ok = await this.edit(D.editMove(path, parent, to, keyed ? (info.key ?? undefined) : undefined), "Move");
        if (ok) {
            this.selected = D.pointerOf([...D.partsOf(parent), keyed ? (info.key ?? "") : String(to)]);
            this.paintInspector();
            this.changed();
            this.paint();
        }
        return ok;
    }
    refreshSelection() { this.paintInspector(); this.changed(); }
    async addMemberDialog(parent, array) {
        const key = h("input", { type: "text", attrs: { "aria-label": "Name" } });
        const type = h("select", { attrs: { "aria-label": "Type" } }, D.VALUE_TYPES.map((t) => h("option", { value: t, text: t })));
        const value = h("input", { type: "text", attrs: { "aria-label": "Value" } });
        const error = h("p", { class: "sd-error", attrs: { role: "alert" } });
        const handle = openDialog({
            title: array ? "Add an item" : "Add a member", size: "narrow",
            body: h("div", { class: "stack" }, array ? null : labelled("Name", key), labelled("Type", type), labelled("Value (for text, number and boolean)", value), error),
            actions: [{ label: "Add", kind: "primary", run: async () => {
                        const r = D.valueSpec(type.value, type.value === "boolean" ? (value.value || "false") : value.value);
                        if ("error" in r) {
                            error.textContent = r.error;
                            return undefined;
                        }
                        if (!array && !key.value) {
                            error.textContent = "A member needs a name.";
                            return undefined;
                        }
                        const ok = await this.addMember(parent, r.spec, array ? undefined : key.value);
                        return ok ? true : undefined;
                    } }],
        });
        await handle.result;
        this.focusStage();
    }
    /* --------------------------------------------------------------------------------------------------------------------------- problems */
    paintProblems(p) {
        clear(this.problems);
        const list = p.report.diagnostics;
        const head = h("button", { type: "button", class: "sd-problems-head", attrs: { "aria-expanded": String(this.problemsOpen) } }, `Validation: ${list.length === 0 ? "no problems" : `${p.report.counts.error} errors, ${p.report.counts.warning} warnings, ${p.report.counts.info} notes`}`);
        head.addEventListener("click", () => { this.problemsOpen = !this.problemsOpen; this.paintProblems(p); });
        this.problems.appendChild(head);
        if (!this.problemsOpen || !list.length)
            return;
        const ul = h("ul", { class: "sd-findings" });
        for (const f of list.slice(0, 200)) {
            const b = h("button", { type: "button", class: `sd-finding ${f.severity}`, text: `${f.severity}  ${f.kind}  line ${f.line}: ${f.message}` });
            b.addEventListener("click", () => { if (f.path !== undefined && this.view !== "source")
                this.select(f.path, true);
            else
                void this.goToSource(f.line, f.column); });
            b.addEventListener("dblclick", () => { void this.goToSource(f.line, f.column); });
            ul.appendChild(h("li", {}, b));
        }
        if (list.length > 200)
            ul.appendChild(h("li", { text: `… and ${list.length - 200} more` }));
        this.problems.appendChild(ul);
    }
    problemsOpen = false;
    showProblems(on = true) { this.problemsOpen = on; if (this.payload)
        this.paintProblems(this.payload); this.changed(); }
    /* --------------------------------------------------------------------------------------------------------------------------- find, go to */
    /** Select the node at a JSON Pointer typed or pasted by the person; the view that shows it (diagram or outline) reveals it. */
    async goTo(pointer) {
        const g = this.payload?.geometry;
        if (this.view === "diagram" && g) {
            let p = pointer;
            const exact = D.boxFor(g, p);
            if (!exact) {
                // not drawn: it may be under a collapsed box; expand the nearest drawn ancestor and look again
                while (p !== "" && !D.boxFor(g, p))
                    p = D.parentPointer(p);
                const owner = D.boxFor(g, p);
                if (owner && (owner.collapsed || owner.hidden))
                    await this.act([{ kind: "collapse", paths: [owner.path], state: "expanded" }], "Collapse or expand");
            }
            const after = this.payload?.geometry;
            if (after && D.boxFor(after, pointer)) {
                this.select(pointer, true);
                return true;
            }
            return false;
        }
        this.select(pointer, true);
        return true;
    }
    /** Find text among the labels and values drawn in the diagram or listed in the outline; returns the pointers in reading order. */
    find(query) {
        const q = query.trim().toLowerCase();
        if (!q)
            return [];
        const out = [];
        for (const b of this.payload?.geometry?.boxes ?? []) {
            if (b.title.toLowerCase().includes(q) && !out.includes(b.path))
                out.push(b.path);
            for (const r of b.rows)
                if (r.path && ((r.k ?? "").toLowerCase().includes(q) || r.v.toLowerCase().includes(q)) && !out.includes(r.path))
                    out.push(r.path);
        }
        for (const r of this.payload?.tree?.rows ?? [])
            if ((r.label.toLowerCase().includes(q) || r.summary.toLowerCase().includes(q)) && !out.includes(r.path))
                out.push(r.path);
        return out;
    }
    /* --------------------------------------------------------------------------------------------------------------------------- document commands (used by the ribbon) */
    async undo() { await A.undoRedo(this.ctx.ed, "undo"); }
    async redo() { await A.undoRedo(this.ctx.ed, "redo"); }
    paper() { return THEME_COLOURS[this.payload?.theme ?? "light"].paper; }
    destroy() { this.offEditor(); this.listeners.clear(); window.cancelAnimationFrame(this.frame); }
}
