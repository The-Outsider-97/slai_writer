import { describe, it } from "node:test";
import assert from "node:assert/strict";
import * as D from "../src/client/structured_data.js";
import type { DBox, Geometry, TreeRow } from "../src/client/structured_data.js";

const box = (id: number, path: string, x: number, y: number, extra: Partial<DBox> = {}): DBox =>
  ({ id, path, x, y, w: 100, h: 40, kind: "object", title: path || "root", badge: null, sub: null, collapsed: false, hidden: 0, dashed: false, rows: [], ...extra });
const geom = (): Geometry => ({
  view: "diagram", bounds: [0, 0, 400, 300], orientation: "TB",
  boxes: [box(1, "", 150, 0), box(2, "/a", 0, 100), box(3, "/b", 150, 100), box(4, "/c", 300, 100), box(5, "/b/x", 150, 200, { rows: [{ node: 6, path: "/b/x/k", k: "k", v: "1", t: "number" }] })],
  edges: [{ from: 1, to: 2, kind: "child", label: null, path: [[200, 40], [50, 100]] }, { from: 1, to: 3, kind: "child", label: null, path: [[200, 40], [200, 100]] },
    { from: 1, to: 4, kind: "child", label: null, path: [[200, 40], [350, 100]] }, { from: 3, to: 5, kind: "child", label: null, path: [[200, 140], [200, 200]] }],
});

describe("viewport", () => {
  it("fits the whole diagram, centred, never magnified", () => {
    const v = D.fitViewport([0, 0, 400, 300], 800, 600);
    assert.equal(v.zoom, 1);
    assert.equal(v.x, 200); assert.equal(v.y, 150);
    const small = D.fitViewport([0, 0, 4000, 3000], 800, 600);
    assert.ok(small.zoom < 0.2 && small.zoom >= D.ZOOM_MIN);
    assert.ok(small.x >= 0 && small.y >= 0);
  });
  it("keeps the point under the pointer fixed when zooming", () => {
    const v = { zoom: 1, x: 10, y: 20 };
    const z = D.zoomAt(v, 2, 100, 100);
    const before = D.toDiagram(v, 100, 100), after = D.toDiagram(z, 100, 100);
    assert.ok(Math.abs(before[0] - after[0]) < 1e-9 && Math.abs(before[1] - after[1]) < 1e-9);
    assert.equal(D.zoomAt({ zoom: 4, x: 0, y: 0 }, 10, 0, 0).zoom, D.ZOOM_MAX);
    assert.equal(D.zoomAt({ zoom: 0.1, x: 0, y: 0 }, 0.01, 0, 0).zoom, D.ZOOM_MIN);
  });
  it("pans only as far as needed to reveal a box", () => {
    const inside = D.revealBox({ zoom: 1, x: 0, y: 0 }, { x: 100, y: 100, w: 50, h: 20 }, 800, 600);
    assert.deepEqual(inside, { zoom: 1, x: 0, y: 0 });
    const right = D.revealBox({ zoom: 1, x: 0, y: 0 }, { x: 900, y: 100, w: 50, h: 20 }, 800, 600);
    assert.ok(right.x < 0 && 900 + right.x + 50 <= 800 - 24 + 1e-9);
    assert.equal(right.y, 0);
  });
  it("fits the width and keeps the top edge", () => {
    const v = D.fitWidth([0, 0, 1600, 100], 800);
    assert.ok(Math.abs(v.zoom - (800 - 32) / 1600) < 1e-9);
    assert.equal(v.y, 16);
  });
});

describe("hit testing and keyboard navigation", () => {
  it("finds the topmost box at a point and none in the gaps", () => {
    const g = geom();
    assert.equal(D.boxAt(g, 160, 10)?.path, "");
    assert.equal(D.boxAt(g, 120, 60), null);
  });
  it("maps a y coordinate to the row", () => {
    const b = geom().boxes[4] as DBox;
    assert.equal(D.rowAt(b, 200 + 22 + 3)?.k, "k");
    assert.equal(D.rowAt(b, 200 + 5), null);
  });
  it("moves to the nearest box in each direction", () => {
    const g = geom();
    const b = g.boxes[2] as DBox;
    assert.equal(D.neighbour(g, b, "left")?.path, "/a");
    assert.equal(D.neighbour(g, b, "right")?.path, "/c");
    assert.equal(D.neighbour(g, b, "up")?.path, "");
    assert.equal(D.neighbour(g, b, "down")?.path, "/b/x");
    assert.equal(D.neighbour(g, g.boxes[0] as DBox, "up"), null);
  });
  it("walks the tree edges for parent and first child", () => {
    const g = geom();
    assert.equal(D.parentOf(g, g.boxes[4] as DBox)?.path, "/b");
    assert.equal(D.firstChild(g, g.boxes[0] as DBox)?.path, "/a");
    assert.equal(D.parentOf(g, g.boxes[0] as DBox), null);
  });
  it("describes a box for a screen reader without losing what matters", () => {
    const text = D.describeBox(box(1, "/a", 0, 0, { title: "user", badge: "{3}", collapsed: true, hidden: 2, rows: [1, 2, 3, 4, 5].map((n) => ({ node: n, path: `/a/${n}`, k: `k${n}`, v: String(n), t: "number" })) }));
    assert.match(text, /user, \{3\}, collapsed, 2 children not shown/);
    assert.match(text, /k1: 1; k2: 2; k3: 3; k4: 4, and 1 more/);
  });
  it("carries the selection to the box that stands for it after an edit", () => {
    const g = geom();
    assert.equal(D.carrySelection(g, "/b/x")?.id, 5);
    assert.equal(D.carrySelection(g, "/b/x/k")?.id, 5);               // a row's pointer finds the box through its parent
    assert.equal(D.carrySelection(g, "/b/gone/deeper")?.id, 3);       // gone: the nearest ancestor that is still drawn
    assert.equal(D.carrySelection(g, null), null);
    assert.equal(D.boxFor(g, "/b/x/k")?.id, 5);
  });
});

describe("the outline keyboard (WAI-ARIA tree)", () => {
  const rows: TreeRow[] = [
    { id: 1, depth: 0, kind: "object", label: "root", summary: "{2}", children: 2, open: true, path: "" },
    { id: 2, depth: 1, kind: "object", label: "a", summary: "{1}", children: 1, open: false, path: "/a" },
    { id: 3, depth: 1, kind: "string", label: "b", summary: "x", children: 0, open: false, path: "/b" },
  ];
  it("moves, opens and closes", () => {
    assert.deepEqual(D.treeKey(rows, 0, "ArrowDown"), { focus: 1 });
    assert.deepEqual(D.treeKey(rows, 2, "ArrowUp"), { focus: 1 });
    assert.equal(D.treeKey(rows, 2, "ArrowDown"), null);
    assert.deepEqual(D.treeKey(rows, 1, "ArrowRight"), { toggle: "open" });
    assert.deepEqual(D.treeKey(rows, 0, "ArrowRight"), { focus: 1 });
    assert.deepEqual(D.treeKey(rows, 0, "ArrowLeft"), { toggle: "closed" });
    assert.deepEqual(D.treeKey(rows, 2, "ArrowLeft"), { focus: 0 });
    assert.deepEqual(D.treeKey(rows, 1, "End"), { focus: 2 });
    assert.deepEqual(D.treeKey(rows, 1, "Home"), { focus: 0 });
    assert.equal(D.treeKey(rows, 1, "x"), null);
    assert.equal(D.treeKey(rows, 9, "ArrowDown"), null);
  });
});

describe("values and edits", () => {
  it("keeps a number exactly as typed and refuses what is not a JSON number", () => {
    assert.deepEqual(D.valueSpec("number", " 1.50 "), { spec: { type: "number", value: "1.50" } });
    assert.deepEqual(D.valueSpec("number", "12345678901234567890"), { spec: { type: "number", value: "12345678901234567890" } });
    for (const bad of ["", "01", "1.", ".5", "NaN", "0x10", "1e", "+1"]) assert.ok("error" in D.valueSpec("number", bad), bad);
    assert.ok("spec" in D.valueSpec("number", "-0.5e-3"));
  });
  it("converts booleans, strings and containers", () => {
    assert.deepEqual(D.valueSpec("boolean", "true"), { spec: { type: "boolean", value: true } });
    assert.ok("error" in D.valueSpec("boolean", "yes"));
    assert.deepEqual(D.valueSpec("string", "  keep spaces "), { spec: { type: "string", value: "  keep spaces " } });
    assert.deepEqual(D.valueSpec("object", "ignored"), { spec: { type: "object" } });
  });
  it("builds the structural operations the server expects (paths, never ids)", () => {
    const spec = { type: "string" as const, value: "x" };
    assert.deepEqual(D.editReplace("/a", spec), { op: "replace", path: "/a", value: spec });
    assert.deepEqual(D.editInsert("/a", spec, "k"), { op: "insert", parent_path: "/a", index: -1, key: "k", value: spec });
    assert.deepEqual(D.editInsert("/a", spec), { op: "insert", parent_path: "/a", index: -1, value: spec });
    assert.deepEqual(D.editMove("/a/0", "/a", 2), { op: "move", path: "/a/0", parent_path: "/a", index: 2 });
    assert.deepEqual(D.setOp("b1", [{ kind: "view", view: "tree" }], "Change view"), { op: "structured_set", block: "b1", actions: [{ kind: "view", view: "tree" }], label: "Change view" });
    for (const op of [D.editRemove("/a"), D.editDuplicate("/a"), D.editRename("/a", "b"), D.editChangeType("/a", "null")]) assert.ok(!("node" in op) && !("parent" in op));
  });
  it("round-trips JSON Pointers with escaped characters", () => {
    for (const parts of [[], ["a"], ["a/b", "c~d"], ["", "0"], ["~1"]]) assert.deepEqual(D.partsOf(D.pointerOf(parts)), parts);
    assert.equal(D.pointerOf(["a/b", "c~d"]), "/a~1b/c~0d");
    assert.equal(D.parentPointer("/a/b"), "/a"); assert.equal(D.parentPointer("/a"), ""); assert.equal(D.lastPart("/a~1b"), "a/b");
  });
  it("recognises the format of a file by its name", () => {
    assert.equal(D.formatOfName("x.JSON"), "json"); assert.equal(D.formatOfName("x.yml"), "yaml"); assert.equal(D.formatOfName("notes.md"), "markdown");
    assert.equal(D.formatOfName("x.txt"), null); assert.equal(D.formatOfName("json"), "json");
  });
  it("finds the structured extension of a figure and nothing else", () => {
    const fig = { id: "b", type: "figure", text: "", figure: { asset: "img-0" }, extensions: { [D.STRUCT_KEY]: { version: 1, format: "json" } } } as never;
    assert.equal(D.structuredOf(fig)?.format, "json");
    assert.equal(D.structuredOf({ id: "p", type: "paragraph", text: "" } as never), null);
    assert.equal(D.structuredOf(undefined), null);
  });
});
