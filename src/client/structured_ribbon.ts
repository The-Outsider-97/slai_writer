/** The Structured Data ribbon tab: Data, Visualization, Structure, Navigation, Layout, Appearance, Validation, Document and Export.
 *  Every control is wired to the workspace (structured_view.ts), which sends one `structured_set` operation per gesture, or to a command Writer already
 *  has (undo and redo, picture details). A control that cannot act says why in its tooltip instead of being hidden. */
import type { DocCtx } from "./docctx.js";
import * as A from "./actions.js";
import { figureDialog } from "./dialogs.js";
import { announce, glyph, h, labelled, openDialog, openMenu, registerGlyph, saveBlob, toast } from "./kit.js";
import { errorText } from "./net.js";
import * as D from "./structured_data.js";
import type { SFormat, SView, STheme, Orientation, ValueType } from "./structured_data.js";
import { StructuredWorkspace } from "./structured_view.js";
import { pickFile } from "./widgets.js";

const ICONS: Record<string, string[]> = {
  "sd-diagram": ["M4 4h6v4H4z", "M14 4h6v4h-6z", "M9 16h6v4H9z", "M7 8v3h10V8", "M12 11v5"],
  "sd-tree": ["M4 5h5", "M8 10h5", "M8 15h5", "M12 20h6", "M5 5v10h3", "M8 10v10h4"],
  "sd-schema": ["M4 4h7v5H4z", "M13 15h7v5h-7z", "M7.5 9v4.5h9V15", "M13 6.5h7"],
  "sd-source": ["M9 7l-5 5 5 5", "M15 7l5 5-5 5"],
  "zoom-in": ["M10.5 4a6.5 6.5 0 1 0 0 13 6.5 6.5 0 0 0 0-13z", "M15.5 15.5L20 20", "M8 10.5h5", "M10.5 8v5"],
  "zoom-out": ["M10.5 4a6.5 6.5 0 1 0 0 13 6.5 6.5 0 0 0 0-13z", "M15.5 15.5L20 20", "M8 10.5h5"],
  "sd-fit": ["M4 9V4h5", "M20 9V4h-5", "M4 15v5h5", "M20 15v5h-5"],
  "sd-collapse": ["M5 9l7 6 7-6"], "sd-expand": ["M5 15l7-6 7 6"],
  "sd-up": ["M12 19V6", "M6 11l6-6 6 6"], "sd-down": ["M12 5v13", "M6 13l6 6 6-6"],
  "sd-copy": ["M8 8h11v12H8z", "M5 16V4h11"], "sd-export": ["M12 4v11", "M7 10l5 5 5-5", "M5 20h14"],
  "sd-import": ["M12 15V4", "M7 9l5-5 5 5", "M5 20h14"], "sd-shield": ["M12 3l7 3v5c0 5-3 8-7 10-4-2-7-5-7-10V6z", "M9 12l2 2 4-4"],
};
for (const [name, paths] of Object.entries(ICONS)) registerGlyph(name, paths);

const FORMAT_NAMES: Record<SFormat, string> = { json: "JSON", yaml: "YAML", markdown: "Markdown" };

/** Insert a new element (a template, or the given text) after the current block, and open it in the editor. */
export async function insertStructured(ctx: DocCtx, ws: StructuredWorkspace, fields: { format?: SFormat; text?: string; name?: string; mode?: "embedded" | "linked" }): Promise<boolean> {
  const { ed } = ctx;
  if (ed.readOnly) { toast("This document is read-only.", { kind: "info" }); return false; }
  await ed.flush();
  const id = ed.newId();
  try {
    await ed.op(D.insertOp({ id, after: A.anchorBlock(ed) ?? ed.model.order.at(-1) ?? null, ...fields, label: "insert structured data" }));
  } catch (error) { toast(errorText(error), { kind: "error", timeoutMs: 9000 }); return false; }
  ed.scrollToBlock(id);
  await ws.open(id);
  announce(`${fields.format ? FORMAT_NAMES[fields.format] : "Structured data"} element inserted.`);
  return true;
}

/** Choose a file, say whether to embed or link it, show what it looks like, and insert it. */
export async function importStructured(ctx: DocCtx, ws: StructuredWorkspace): Promise<void> {
  const [file] = await pickFile(".json,.yaml,.yml,.md,.markdown,application/json,text/yaml,text/markdown");
  if (!file) return;
  if (file.size > 2_000_000) { toast("That file is larger than 2 million characters, the most Writer will embed.", { kind: "error" }); return; }
  const text = await file.text();
  const format = D.formatOfName(file.name) ?? undefined;
  let preview: D.ViewPayload | null = null;
  let problem = "";
  try { preview = await D.previewSource(ctx.sid, { name: file.name, text, ...(format ? { format } : {}) }); } catch (error) { problem = errorText(error); }
  const mode = h("select", { attrs: { "aria-label": "Keep the data" } },
    h("option", { value: "embedded", text: "Embed a copy in the document (the document is self-contained)" }),
    h("option", { value: "linked", text: "Link to the file by name (a copy is still stored, and you choose when to update it)" }));
  const summary = h("p", { class: problem ? "sd-error" : "sd-hint", attrs: { role: problem ? "alert" : "status" },
    text: problem ? `This file cannot be inserted: ${problem}` : `${FORMAT_NAMES[preview?.format ?? "json"]}, ${preview?.source.lines ?? 0} lines. ${preview?.report.counts.warning ? `${preview.report.counts.warning} warnings. ` : ""}${preview?.geometry ? `${preview.geometry.boxes.length} boxes in the diagram.` : ""}` });
  const handle = openDialog<true>({
    title: `Insert ${file.name}`, size: "narrow", body: h("div", { class: "stack" }, summary, labelled("Source", mode)),
    actions: [{ label: "Insert", kind: "primary", run: async () => {
      if (problem) return undefined;
      const ok = await insertStructured(ctx, ws, { text, name: file.name, mode: mode.value as "embedded" | "linked", ...(format ? { format } : {}) });
      return ok ? true : undefined;
    } }],
  });
  await handle.result;
}

/** Update a linked element from a file (the same name is expected; a different name is allowed and replaces the link's name). */
export async function updateFromFile(ctx: DocCtx, ws: StructuredWorkspace): Promise<void> {
  if (!(await ws.ensure())) return;
  const ext = ws.ext;
  const [file] = await pickFile(ext?.format === "json" ? ".json" : ext?.format === "yaml" ? ".yaml,.yml" : ".md,.markdown");
  if (!file) return;
  const text = await file.text();
  await ws.act([{ kind: "relink", text, name: file.name, ...(ext?.source.uri ? {} : {}) }], "Update from file");
  announce(`Updated from ${file.name}.`);
  void ctx;
}

/** Edit, check, infer and remove the authoritative schema (JSON Schema 2020-12). Nothing is fetched from the network. */
export async function schemaDialog(ctx: DocCtx, ws: StructuredWorkspace): Promise<void> {
  if (!(await ws.ensure())) return;
  const block = ws.blockId as string;
  const ext = ws.ext as D.Ext;
  const area = h("textarea", { class: "sd-source small", rows: 14, value: ext.schema?.text ?? "", attrs: { spellcheck: "false", "aria-label": "JSON Schema text", wrap: "off" } });
  const result = h("p", { class: "sd-hint", attrs: { role: "status", "aria-live": "polite" } });
  const load = h("button", { type: "button", class: "btn plain", text: "Load from file…" });
  load.addEventListener("click", async () => { const [f] = await pickFile(".json,application/json"); if (f) { area.value = await f.text(); result.textContent = `Loaded ${f.name}. Check it, then apply.`; } });
  const check = h("button", { type: "button", class: "btn plain", text: "Check without applying" });
  check.addEventListener("click", async () => {
    try { const r = await D.checkSchema(ctx.sid, block, { schema: area.value }); result.textContent = r.valid ? "The data is valid against this schema." : `${r.counts.error} errors, ${r.counts.warning} warnings against this schema. First: ${r.diagnostics.find((d) => d.kind === "schema")?.message ?? r.diagnostics[0]?.message ?? ""}`; }
    catch (error) { result.textContent = errorText(error); }
  });
  const infer = h("button", { type: "button", class: "btn plain", text: "Infer from the data" });
  infer.addEventListener("click", async () => {
    try { const r = await D.inferredSchema(ctx.sid, block); area.value = r.text; result.textContent = "Inferred from the data (a guess, not a rule). Apply it to adopt it as the schema."; }
    catch (error) { result.textContent = errorText(error); }
  });
  const handle = openDialog<true>({
    title: "JSON Schema (2020-12)", size: "wide",
    body: h("div", { class: "stack" }, h("p", { class: "sd-hint", text: "A schema you add here is authoritative: findings against it are errors. References to other files or addresses are not fetched; they show as not available." }),
      area, h("div", { class: "sd-actions" }, load, check, infer), result),
    actions: [
      { label: "Apply schema", kind: "primary", run: async () => {
        if (!area.value.trim()) { result.textContent = "Type or load a schema, or use Remove schema."; return undefined; }
        const ok = await ws.act([{ kind: "schema", text: area.value, name: ext.schema?.name ?? "schema.json" }], "Change schema");
        return ok ? true : undefined;
      } },
      { label: "Remove schema", kind: "danger", run: async () => { const ok = await ws.act([{ kind: "schema", text: null }], "Change schema"); return ok ? true : undefined; } },
    ],
  });
  await handle.result;
}

export interface StructuredRibbon { el: HTMLElement; update(): void }

export function buildStructuredRibbon(ctx: DocCtx, ws: StructuredWorkspace): StructuredRibbon {
  const { ed } = ctx;
  const updaters: Array<() => void> = [];
  const run = (task: () => Promise<unknown> | unknown): void => { void Promise.resolve().then(task).catch((error: unknown) => toast(errorText(error), { kind: "error" })); };
  /** Why a control cannot act now, or null. */
  const why = (needs: "none" | "element" | "open" | "edit" | "diagram" | "markdown" | "data"): string | null => {
    if (needs === "none") return null;
    if (!ws.target()) return "Select a structured data element on the page first.";
    if (needs === "element") return null;
    if (needs === "open" && !ws.isOpen) return "Open the structured data editor first (Visualization group).";
    if (needs === "open") return null;
    if (ed.readOnly) return "This document is read-only.";
    const ext = ws.ext ?? D.structuredOf(ed.model.block(ws.target() as string));
    if (needs === "markdown") return ext?.format === "markdown" ? null : "This applies to Markdown documents.";
    if (needs === "data") return ext?.format === "markdown" ? "This applies to JSON and YAML data." : ws.stale ? "The source has errors. Fix it first." : null;
    if (needs === "diagram") return ws.stale ? "The source has errors. Fix it first." : null;
    return ws.stale ? "The source has errors, so structural edits are paused. Fix the source first." : null;
  };
  const control = (el: HTMLElement, needs: Parameters<typeof why>[0], tip: string): void => {
    updaters.push(() => {
      const reason = why(needs);
      (el as HTMLButtonElement).disabled = reason !== null;
      el.title = reason ?? tip;
    });
  };
  const button = (label: string, icon: string, tip: string, needs: Parameters<typeof why>[0], action: () => Promise<unknown> | unknown): HTMLButtonElement => {
    const b = h("button", { type: "button", class: "ribbon-action", attrs: { "aria-label": label } }, glyph(icon), h("span", { text: label }));
    b.addEventListener("click", () => run(async () => { if (needs !== "none" && !ws.isOpen && needs !== "element") { if (!(await ws.ensure())) return; } await action(); }));
    control(b, needs, tip);
    return b;
  };
  const choose = <T extends string>(label: string, options: ReadonlyArray<readonly [T, string]>, get: () => T | undefined, set: (v: T) => Promise<unknown> | unknown, needs: Parameters<typeof why>[0]): HTMLElement => {
    const sel = h("select", { attrs: { "aria-label": label } }, options.map(([v, t]) => h("option", { value: v, text: t })));
    sel.addEventListener("change", () => run(async () => { if (!ws.isOpen && !(await ws.ensure())) return; await set(sel.value as T); }));
    control(sel, needs, label);
    updaters.push(() => { const v = get(); if (v !== undefined && document.activeElement !== sel) sel.value = v; });
    return h("label", { class: "ribbon-field" }, h("span", { text: label }), sel);
  };
  const group = (label: string, ...children: HTMLElement[]): HTMLElement =>
    h("div", { class: "ribbon-group", attrs: { role: "group", "aria-label": label } }, h("span", { class: "ribbon-controls" }, ...children), h("span", { class: "ribbon-group-label", text: label }));

  /* -------------------------------------------------------------------------------------------------------------------------- Data */
  const newMenu = h("button", { type: "button", class: "ribbon-action", attrs: { "aria-haspopup": "menu", "aria-label": "Insert new structured data" } }, glyph("plus"), h("span", { text: "New" }), glyph("chevron-down"));
  newMenu.addEventListener("click", () => openMenu(newMenu, (["json", "yaml", "markdown"] as const).map((f) => ({ label: `${FORMAT_NAMES[f]} document`, run: () => run(() => insertStructured(ctx, ws, { format: f })) })), { label: "New structured data" }));
  control(newMenu, "none", "Insert a new JSON, YAML or Markdown element after the current block");
  updaters.push(() => { if (ed.readOnly) { newMenu.disabled = true; newMenu.title = "This document is read-only."; } });
  const importBtn = button("Import file…", "sd-import", "Insert a .json, .yaml, .yml or .md file", "none", () => importStructured(ctx, ws));
  updaters.push(() => { importBtn.disabled = ed.readOnly; });
  const updateBtn = button("Update from file…", "sd-import", "Replace the data with a newer copy of the linked file", "edit", () => updateFromFile(ctx, ws));
  const embedBtn = button("Embed copy", "sd-copy", "Stop treating the source as a linked file", "edit", () => ws.act([{ kind: "unlink" }], "Embed source"));
  updaters.push(() => { const linked = ws.ext?.source.mode === "linked"; updateBtn.hidden = embedBtn.hidden = !linked && ws.isOpen; });
  const editSource = button("Edit source", "sd-source", "Edit the text of the source", "element", () => ws.open(ws.target() as string, "source"));
  const dataGroup = group("Data", newMenu, importBtn, updateBtn, embedBtn, editSource);

  /* -------------------------------------------------------------------------------------------------------------------------- Visualization */
  const viewIcons: Record<SView, string> = { diagram: "sd-diagram", tree: "sd-tree", schema: "sd-schema", source: "sd-source" };
  const viewButtons = D.VIEWS.map(([id, label]) => {
    const b = button(label, viewIcons[id], `Show the ${label.toLowerCase()}`, "element", async () => { if (!ws.isOpen) await ws.open(ws.target() as string, id); else await ws.setView(id); });
    updaters.push(() => b.setAttribute("aria-pressed", String(ws.isOpen && ws.view === id)));
    return b;
  });
  const closeBtn = button("Close editor", "close", "Close the structured data editor", "open", () => ws.close());
  const visGroup = group("Visualization", ...viewButtons, closeBtn);

  /* -------------------------------------------------------------------------------------------------------------------------- Structure */
  const typeChoice = choose<ValueType>("Type", D.VALUE_TYPES.map((t) => [t, t] as const), () => (ws.selection()?.row?.t as ValueType | undefined) ?? "string", (v) => ws.changeTypeSelected(v), "data");
  const addBtn = button("Add", "plus", "Add a member or item inside the selected object or array", "data", async () => {
    const sel = ws.selection();
    const box = sel?.box;
    if (!sel || !box || !["object", "array", "mapping", "sequence"].includes(box.kind)) { toast("Select an object or array box first.", { kind: "info" }); return; }
    await ws.addMemberDialog(sel.path, box.kind === "array" || box.kind === "sequence");
  });
  const dupBtn = button("Duplicate", "sd-copy", "Copy the selected member or item right after itself", "data", () => ws.duplicateSelected());
  const delBtn = button("Delete", "trash", "Delete the selected member or item", "data", () => ws.removeSelected());
  const upBtn = button("Move up", "sd-up", "Move the selected element one place earlier", "data", () => ws.moveSelected(-1));
  const downBtn = button("Move down", "sd-down", "Move the selected element one place later", "data", () => ws.moveSelected(1));
  const renameBtn = button("Rename", "edit", "Rename the selected member", "data", () => ws.focusInspector("key"));
  const structGroup = group("Structure", addBtn, dupBtn, delBtn, upBtn, downBtn, renameBtn, typeChoice);
  const mdGroupItems: HTMLElement[] = [
    button("Shift heading", "sd-up", "Make the selected Markdown heading one level higher", "markdown", () => ws.edit({ op: "shift_heading", path: ws.selected ?? "", delta: -1 }, "Shift heading")),
    button("Demote heading", "sd-down", "Make the selected Markdown heading one level lower", "markdown", () => ws.edit({ op: "shift_heading", path: ws.selected ?? "", delta: 1 }, "Shift heading")),
    button("Toggle task", "check", "Tick or untick the selected task list item", "markdown", () => ws.edit({ op: "toggle_task", path: ws.selected ?? "" }, "Toggle task")),
  ];
  const mdGroup = group("Markdown", ...mdGroupItems);
  updaters.push(() => { mdGroup.hidden = (ws.ext?.format ?? D.structuredOf(ed.model.block(ws.target() ?? ""))?.format) !== "markdown"; });

  /* -------------------------------------------------------------------------------------------------------------------------- Navigation */
  const zoomIn = button("Zoom in", "zoom-in", "Zoom in (+)", "open", () => ws.zoomBy(1.25));
  const zoomOut = button("Zoom out", "zoom-out", "Zoom out (-)", "open", () => ws.zoomBy(1 / 1.25));
  const fit = button("Fit", "sd-fit", "Fit the whole diagram in view (0)", "open", () => ws.fit());
  const fitW = button("Fit width", "sd-fit", "Fit the width of the diagram", "open", () => ws.fitWidth());
  const actual = button("100%", "search", "Actual size (1)", "open", () => ws.actualSize());
  const zoomLabel = h("span", { class: "ribbon-style-label", attrs: { "aria-live": "off" } });
  updaters.push(() => { zoomLabel.textContent = ws.isOpen && (ws.view === "diagram" || ws.view === "schema") ? `${Math.round(ws.viewport.zoom * 100)}%` : ""; });
  const goInput = h("input", { type: "text", placeholder: "/path/to/node", attrs: { "aria-label": "Go to JSON Pointer", size: 14 } });
  const goBtn = button("Go", "arrow-right", "Select the node at this JSON Pointer", "open", async () => { const ok = await ws.goTo(goInput.value.trim()); if (!ok) toast(`There is nothing at "${goInput.value}" in this document.`, { kind: "info" }); });
  goInput.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); goBtn.click(); } });
  control(goInput, "open", "Type a JSON Pointer, for example /items/0/name");
  const findInput = h("input", { type: "search", placeholder: "Find in data", attrs: { "aria-label": "Find in the data", size: 12 } });
  let hits: string[] = []; let hitAt = -1; let lastQuery = "";
  const findNext = (step: 1 | -1): void => {
    if (findInput.value !== lastQuery) { lastQuery = findInput.value; hits = ws.find(lastQuery); hitAt = -1; }
    if (!hits.length) { toast(lastQuery ? `No match for "${lastQuery}".` : "Type what to find.", { kind: "info" }); return; }
    hitAt = (hitAt + step + hits.length) % hits.length;
    ws.select(hits[hitAt] as string, true);
    announce(`Match ${hitAt + 1} of ${hits.length}.`);
  };
  findInput.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); findNext(e.shiftKey ? -1 : 1); } });
  control(findInput, "open", "Find text in names and values");
  const findPrev = button("Previous", "chevron-up", "Previous match", "open", () => findNext(-1));
  const findNxt = button("Next", "chevron-down", "Next match (Enter)", "open", () => findNext(1));
  const parentBtn = button("Parent", "sd-up", "Select the box above the selection", "open", () => { const sel = ws.selection(); const g = ws.payload?.geometry; if (sel?.box && g) { const p = D.parentOf(g, sel.box); if (p) ws.select(p.path, true); } else if (sel?.parent) ws.select(sel.parent.path, true); });
  const childBtn = button("Child", "sd-down", "Select the first box below the selection", "open", () => { const sel = ws.selection(); const g = ws.payload?.geometry; if (sel?.box && g) { const c = D.firstChild(g, sel.box); if (c) ws.select(c.path, true); } });
  const navGroup = group("Navigation", zoomIn, zoomOut, fit, fitW, actual, zoomLabel, h("label", { class: "ribbon-field" }, h("span", { text: "Go to" }), goInput), goBtn,
    h("label", { class: "ribbon-field" }, h("span", { text: "Find" }), findInput), findPrev, findNxt, parentBtn, childBtn);

  /* -------------------------------------------------------------------------------------------------------------------------- Layout */
  const orientation = choose<Orientation>("Direction", D.ORIENTATIONS, () => (ws.payload?.geometry?.orientation as Orientation | undefined) ?? (ws.ext?.presentation?.orientation as Orientation | undefined) ?? "TB", (v) => ws.act([{ kind: "orientation", orientation: v }], "Change orientation"), "diagram");
  const resetLayout = button("Reset layout", "layers", "Return every box you moved to its computed place", "diagram", () => ws.act([{ kind: "reset_layout" }], "Reset layout"));
  const collapseAll = button("Collapse all", "sd-collapse", "Collapse every box that has boxes below it", "diagram", () => ws.act([{ kind: "bulk", mode: "collapse_all" }], "Collapse or expand"));
  const expandAll = button("Expand all", "sd-expand", "Show every box", "diagram", () => ws.act([{ kind: "bulk", mode: "expand_all" }], "Collapse or expand"));
  const level = h("input", { type: "number", min: 0, max: 64, step: 1, value: "2", attrs: { "aria-label": "Expand to level" } });
  control(level, "diagram", "How many levels to show");
  const toLevel = button("To level", "sd-expand", "Show this many levels and collapse the rest", "diagram", () => ws.act([{ kind: "bulk", mode: "expand_level", level: Math.max(0, Math.min(64, Math.trunc(Number(level.value) || 0))) }], "Collapse or expand"));
  const collapseSel = button("Collapse", "sd-collapse", "Collapse the selected box", "diagram", () => { const b = ws.selection()?.box; return b ? ws.act([{ kind: "collapse", paths: [b.path], state: "collapsed" }], "Collapse or expand") : toast("Select a box first.", { kind: "info" }); });
  const expandSel = button("Expand", "sd-expand", "Expand the selected box", "diagram", () => { const b = ws.selection()?.box; return b ? ws.act([{ kind: "collapse", paths: [b.path], state: "expanded" }], "Collapse or expand") : toast("Select a box first.", { kind: "info" }); });
  const defaultBtn = button("Default", "layers", "Forget every collapse and expand choice", "diagram", () => ws.act([{ kind: "bulk", mode: "reset" }], "Collapse or expand"));
  const layoutGroup = group("Layout", orientation, collapseSel, expandSel, collapseAll, expandAll, h("label", { class: "ribbon-field" }, h("span", { text: "Level" }), level), toLevel, defaultBtn, resetLayout);

  /* -------------------------------------------------------------------------------------------------------------------------- Appearance */
  const theme = choose<STheme>("Theme", D.THEME_NAMES, () => ws.ext?.theme ?? D.structuredOf(ed.model.block(ws.target() ?? ""))?.theme ?? "light", (v) => ws.act([{ kind: "theme", theme: v }], "Change theme"), "edit");
  const appearGroup = group("Appearance", theme);

  /* -------------------------------------------------------------------------------------------------------------------------- Validation */
  const schemaBtn = button("Schema…", "sd-shield", "Add, check, infer or remove a JSON Schema", "edit", () => schemaDialog(ctx, ws));
  const inferredToggle = h("label", { class: "ribbon-check" }, h("input", { type: "checkbox", attrs: { "aria-label": "Compare with an inferred schema" } }), h("span", { text: "Inferred schema" }));
  const inferredBox = inferredToggle.querySelector("input") as HTMLInputElement;
  inferredBox.addEventListener("change", () => run(async () => { if (!(await ws.ensure())) return; await ws.act([{ kind: "inferred", value: inferredBox.checked }], "Inferred schema"); }));
  control(inferredBox, "data", "Show where the data drifts from a schema Writer infers (information only)");
  updaters.push(() => { inferredBox.checked = ws.payload?.settings.inferred === true; });
  const profile = h("select", { attrs: { "aria-label": "Markdown profile" } }, h("option", { value: "", text: "No profile" }));
  let profilesLoaded = false;
  const loadProfiles = (): void => {
    if (profilesLoaded) return;
    profilesLoaded = true;
    void D.fetchCapabilities().then((c) => { for (const p of c.profiles) profile.appendChild(h("option", { value: p.name, text: p.title ?? p.name })); profile.value = typeof ws.payload?.settings.profile === "string" ? ws.payload.settings.profile : ""; }).catch(() => { profilesLoaded = false; });
  };
  profile.addEventListener("change", () => run(async () => { if (!(await ws.ensure())) return; await ws.act([{ kind: "profile", profile: profile.value || null }], "Change profile"); }));
  control(profile, "markdown", "Check the document against a structural profile (separate from lint)");
  updaters.push(() => { loadProfiles(); const v = ws.payload?.settings.profile; if (typeof v === "string" && document.activeElement !== profile) profile.value = v; else if (!v && document.activeElement !== profile) profile.value = ""; });
  const problemsBtn = button("Problems", "alert", "Show or hide the list of validation findings", "open", () => ws.showProblems(!ws.problemsOpen));
  const status = h("span", { class: "ribbon-style-label", attrs: { role: "status" } });
  updaters.push(() => { const p = ws.payload; status.textContent = !ws.isOpen || !p ? "" : p.stale ? "Source has errors" : p.report.valid ? (p.report.counts.warning ? `${p.report.counts.warning} warnings` : "Valid") : `${p.report.counts.error} errors`; });
  const validationGroup = group("Validation", schemaBtn, inferredToggle, h("label", { class: "ribbon-field" }, h("span", { text: "Profile" }), profile), problemsBtn, status);

  /* -------------------------------------------------------------------------------------------------------------------------- Document */
  const detailsBtn = button("Caption and alt text", "note", "Caption, alternative text, width and alignment of the figure", "element", async () => { const id = ws.target(); const b = id ? ed.model.block(id) : undefined; if (b) await figureDialog(ctx, b); });
  const undoBtn = button("Undo", "sd-up", "Undo the last change", "none", () => A.undoRedo(ed, "undo"));
  const redoBtn = button("Redo", "sd-down", "Redo", "none", () => A.undoRedo(ed, "redo"));
  const docGroup = group("Document", detailsBtn, undoBtn, redoBtn);

  /* -------------------------------------------------------------------------------------------------------------------------- Export */
  const exporter = (label: string, format: "svg" | "png" | "pdf" | "source", tip: string): HTMLButtonElement =>
    button(label, "sd-export", tip, "element", async () => {
      const id = ws.target() as string;
      const ext = D.structuredOf(ed.model.block(id));
      const r = await D.exportView(ctx.sid, id, { format, ...(ext ? { view: ext.view === "source" ? "diagram" : ext.view } : {}), ...(format === "png" ? { scale: 2 } : {}) });
      saveBlob(r.blob, r.filename);
      announce(`Exported ${r.filename}.`);
    });
  const exportGroup = group("Export", exporter("SVG", "svg", "Export the current view as a scalable picture"), exporter("PNG", "png", "Export the current view as an image"),
    exporter("PDF", "pdf", "Export the current view as a vector PDF"), exporter("Original format", "source", "Save the source exactly as it is, as a .json, .yaml or .md file"));

  const el = h("div", { class: "format-ribbon structured-ribbon", attrs: { role: "toolbar", "aria-label": "Structured Data ribbon" } },
    dataGroup, visGroup, structGroup, mdGroup, navGroup, layoutGroup, appearGroup, validationGroup, docGroup, exportGroup);
  const update = (): void => { for (const fn of updaters) fn(); };
  ws.on(update);
  ed.events.on((e) => { if (e.type === "selection" || e.type === "block-selected" || e.type === "patch" || e.type === "reloaded") update(); });
  update();
  return { el, update };
}
