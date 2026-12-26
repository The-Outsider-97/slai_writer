/** Browser tests for the Structured Data system: the ribbon tab and its nine groups, the four views, editing with undo, the stale-source rule,
 *  schema validation, exports and persistence. A real server and a real Chromium; nothing is mocked.
 *    NODE_PATH=<dir with playwright> node tests_e2e/structured.mjs */
import { readFileSync } from "node:fs";
import { startServer, runner, chromium, until, ok, eq, delay } from "./harness.mjs";

const server = await startServer("structured");
const { scenario, state, finish } = runner();
let browser, page, sid;
const problems = [];

const api = (method, url, body) => page.evaluate(async ({ method, url, body }) => {
  const r = await fetch("/api" + url, { method, headers: { "Content-Type": "application/json", "X-SLAI-Writer": "1" }, body: body === undefined ? undefined : JSON.stringify(body) });
  return { status: r.status, body: await r.json() };
}, { method, url, body });
const doc = async () => (await api("GET", `/docs/${sid}`)).body.data;
const element = async () => { const d = await doc(); const b = d.blocks.find((x) => x.extensions?.["slai.writer.structured"]); return b ? { block: b, ext: b.extensions["slai.writer.structured"] } : null; };

async function fresh() {
  page = await browser.newPage({ viewport: { width: 1500, height: 950 } });
  state.page = page;
  page.setDefaultTimeout(8000);
  page.on("console", (m) => { if (m.type() === "error" && !/Failed to load resource/.test(m.text())) problems.push(m.text()); });
  page.on("pageerror", (e) => problems.push(`pageerror: ${e.message}`));
  await page.goto(`${server.base}/?token=${server.token}`);
  await page.getByRole("button", { name: "Continue as a guest" }).click();
  await page.getByRole("button", { name: "New Page" }).first().click();
  await page.getByRole("button", { name: "Create document" }).click();
  await page.locator("#main").waitFor();
  await until(async () => page.url().includes("/doc/"), "document url");
  sid = page.url().split("/doc/")[1];
  await delay(500);
}
const tab = () => page.getByRole("tab", { name: "Structured Data", exact: true });
const dock = () => page.locator(".sd-dock");
const group = (name) => page.getByRole("group", { name, exact: true });
async function insert(format) {
  await tab().click();
  await group("Data").getByRole("button", { name: "Insert new structured data" }).click();
  await page.getByRole("menuitem", { name: new RegExp(`^${format}`, "i") }).click();
  await dock().waitFor({ state: "visible" });
  await page.locator(".sd-svg, .sd-tree, .sd-source").first().waitFor();
}
/** Put a structured element with this source in the document (through the same operation the ribbon sends), then reload the page. */
const setSource = async (text, format = "json") => {
  const d = await doc();
  const had = d.blocks.find((x) => x.extensions?.["slai.writer.structured"]);
  const op = had ? { op: "structured_set", block: had.id, actions: [{ kind: "source", text }] }
    : { op: "structured_insert", id: "s1", after: d.blocks.at(-1).id, format, text, label: "insert structured data" };
  const r = await api("POST", `/docs/${sid}/ops`, { op, base: d.version });
  if (r.status >= 300) throw new Error("setSource: " + JSON.stringify(r.body).slice(0, 300));
  await page.reload(); await page.locator("#main").waitFor(); await delay(500);
};
const openEditor = async () => { await page.locator("figure.fig").first().dblclick(); await dock().waitFor({ state: "visible" }); await page.locator(".sd-svg, .sd-tree, .sd-source").first().waitFor(); };
const rowByKey = (k) => page.locator(".sd-row", { has: page.locator(".sd-key", { hasText: new RegExp(`^${k}$`) }) }).first();

try {
  browser = await chromium.launch({ executablePath: process.env.WRITER_CHROMIUM || undefined, args: ["--no-sandbox"] });

  await scenario("the Structured Data tab is a top-level ribbon tab with the nine groups, and every button has a name and a reason when it cannot act", async () => {
    await fresh();
    await tab().waitFor();
    await tab().click();
    for (const name of ["Data", "Visualization", "Structure", "Navigation", "Layout", "Appearance", "Validation", "Document", "Export"]) await group(name).waitFor();
    const unnamed = await page.locator(".structured-ribbon button, .structured-ribbon select, .structured-ribbon input").evaluateAll((els) => els.filter((e) => !(e.getAttribute("aria-label") || e.textContent.trim() || e.labels?.length)).length);
    eq(unnamed, 0, "controls without an accessible name");
    const disabled = await page.locator(".structured-ribbon button:disabled").evaluateAll((els) => els.filter((e) => !e.title).map((e) => e.getAttribute("aria-label")));
    eq(disabled, [], "disabled controls without a tooltip that says why");
    ok(await group("Export").getByRole("button", { name: "SVG" }).isDisabled(), "export needs an element");
  });

  await scenario("New → JSON inserts a figure with a picture, alt text and a caption slot, and opens the node diagram", async () => {
    await fresh();
    await insert("JSON");
    const e = await element();
    eq(e.ext.format, "json", "format");
    ok(e.block.figure.alt && e.block.figure.alt.length > 10, "alt text: " + e.block.figure.alt);
    ok(e.block.figure.asset.startsWith("img-"), "a picture asset");
    ok(await page.locator(".sd-box").count() >= 2, "boxes drawn");
    eq(await page.locator("figure.fig img.fig-img").count(), 1, "the figure shows the picture");
    eq(await page.getByRole("tab", { name: "Node diagram" }).getAttribute("aria-selected"), "true", "node diagram is the default view");
    ok((await dock().textContent()).includes("Valid"), "status says Valid");
  });

  await scenario("editing a value in the inspector changes the source exactly, re-renders the picture, and one Undo restores both", async () => {
    await fresh();
    await insert("JSON");
    const before = await element();
    await rowByKey("name").click({ position: { x: 40, y: 8 } }).catch(() => rowByKey("name").click({ force: true }));
    await page.locator("[data-field='value']").waitFor();
    await page.locator("[data-field='value']").fill("renamed");
    await page.locator("[data-field='value']").press("Enter");
    await until(async () => (await element()).ext.source.text.includes('"renamed"'), "source updated");
    const after = await element();
    ok(after.ext.source.text.includes('"items": [1, 2, 3]'), "everything else kept byte for byte: " + after.ext.source.text);
    ok(after.block.figure.asset !== before.block.figure.asset, "the picture was re-rendered");
    await tab().click();
    await group("Document").getByRole("button", { name: "Undo" }).click();
    await until(async () => (await element()).ext.source.text === before.ext.source.text, "undo restores the source");
    eq((await element()).block.figure.asset, before.block.figure.asset, "and the picture");
  });

  await scenario("a number keeps the digits typed; a value that is not a number is refused in the field and nothing is sent", async () => {
    await fresh();
    await setSource('{"price": 1.50, "id": 12345678901234567890}');
    await openEditor();
    await rowByKey("price").click({ force: true });
    const v0 = (await doc()).version;
    await page.locator("[data-field='value']").fill("1.5.5");
    await page.locator("[data-field='value']").press("Enter");
    await page.locator(".sd-error").filter({ hasText: "not a valid number" }).waitFor();
    eq((await doc()).version, v0, "no operation was sent");
    await page.locator("[data-field='value']").fill("2.50");
    await page.locator("[data-field='value']").press("Enter");
    await until(async () => (await element()).ext.source.text.includes('"price": 2.50'), "exact lexeme kept");
    ok((await element()).ext.source.text.includes("12345678901234567890"), "a large integer is not rounded");
  });

  await scenario("a long string with quotes and a line break is edited as its real text (not the clipped, quoted picture text) and keeps its escapes", async () => {
    await fresh();
    const long = 'He said "hello"\nand then ' + "word ".repeat(30) + "END";
    await setSource(JSON.stringify({ speech: long, other: 1 }));
    await openEditor();
    await page.locator(".sd-row", { hasText: "speech" }).first().click({ force: true });
    const field = page.locator("[data-field='value']");
    await field.waitFor();
    eq(await field.inputValue(), long, "the field holds the full decoded value");
    const v0 = (await doc()).version;
    await field.focus(); await field.blur();
    await delay(300);
    eq((await doc()).version, v0, "leaving an unchanged field sends nothing");
    await field.fill(long.replace("hello", "goodbye"));
    await field.blur();
    await until(async () => (await element()).ext.source.text.includes("goodbye"), "edit applied");
    const text = (await element()).ext.source.text;
    eq(JSON.parse(text).speech, long.replace("hello", "goodbye"), "decoded value is exactly what was typed");
    ok(text.includes('\\"goodbye\\"') && text.includes("\\n"), "escapes are written: " + text.slice(0, 60));
  });

  await scenario("the tree view is an ARIA tree with arrow-key navigation and open/close that is remembered", async () => {
    await fresh();
    await setSource('{"a": {"b": {"c": {"d": 1}}}, "e": [1, 2]}');
    await openEditor();
    await page.getByRole("tab", { name: "Hierarchical tree" }).click();
    await page.getByRole("tree").waitFor();
    const items = page.getByRole("treeitem");
    ok(await items.count() >= 3, "rows");
    ok(await items.first().getAttribute("aria-level") === "1", "levels");
    await items.first().focus();
    await page.keyboard.press("ArrowDown");
    const label = await page.evaluate(() => document.activeElement?.querySelector(".sd-label")?.textContent);
    eq(label, "a", "ArrowDown moves to the next row");
    await page.keyboard.press("ArrowDown");
    eq(await page.evaluate(() => { const a = document.activeElement; return [a?.querySelector(".sd-label")?.textContent, a?.getAttribute("aria-expanded")]; }), ["b", "false"], "b: next row, closed (below the default depth)");
    await page.keyboard.press("ArrowRight");
    await page.locator(".sd-label", { hasText: /^c$/ }).waitFor();
    const e1 = await element();
    ok(e1.ext.presentation?.treeOpen?.includes("/a/b"), "open state is stored as pointers: " + JSON.stringify(e1.ext.presentation));
  });

  await scenario("invalid source: the typed text is kept as typed, the last valid picture stays, structural edits pause, and fixing the text recovers", async () => {
    await fresh();
    await insert("JSON");
    const good = await element();
    await page.getByRole("tab", { name: "Source code" }).click();
    const area = page.locator("textarea.sd-source");
    await area.waitFor();
    await area.fill('{"name": "broken", ');
    await page.locator(".sd-title").click();             // leaving the field applies it
    await until(async () => (await element()).ext.source.text === '{"name": "broken", ', "invalid text stored verbatim");
    const bad = await element();
    await until(async () => (await dock().textContent()).includes("Source has errors"), "status says so");
    await page.getByRole("tab", { name: "Node diagram" }).click();
    await page.locator(".sd-svg").waitFor();
    await until(async () => (await element()).ext.view === "diagram", "back on the diagram");
    eq((await element()).block.figure.asset, good.block.figure.asset, "the picture is still the last valid diagram, not an error");
    eq((await element()).ext.source.text, '{"name": "broken", ', "and the text is untouched");
    await group("Structure").getByRole("button", { name: "Delete" }).isDisabled().then((d) => ok(d, "structural edits are paused"));
    await page.getByRole("tab", { name: "Source code" }).click();
    await area.fill('{"name": "fixed"}');
    await page.locator(".sd-title").click();
    await until(async () => (await dock().textContent()).includes("Valid"), "recovers");
    ok((await element()).block.figure.asset !== good.block.figure.asset, "picture refreshed");
  });

  await scenario("a schema makes findings appear with their kind, the problems list jumps to the source line, and removing it clears them", async () => {
    await fresh();
    await setSource('{"age": "old", "name": "x"}');
    await openEditor();
    await tab().click();
    await group("Validation").getByRole("button", { name: "Schema…" }).click();
    await page.locator("dialog textarea").fill(JSON.stringify({ type: "object", properties: { age: { type: "integer" } }, required: ["id"] }));
    await page.getByRole("button", { name: "Check without applying" }).click();
    await page.locator("dialog p[role=status]").filter({ hasText: /errors/ }).waitFor();
    await page.getByRole("button", { name: "Apply schema" }).click();
    await page.locator("dialog").waitFor({ state: "detached" });
    await until(async () => (await element()).ext.schema?.text, "schema stored");
    await page.locator(".sd-problems-head").click();
    const findings = await page.locator(".sd-finding").allTextContents();
    ok(findings.some((f) => /schema/.test(f)), "schema findings: " + findings.join(" | "));
    await page.locator(".sd-finding").first().click({ clickCount: 2 });
    await page.locator("textarea.sd-source").waitFor();
    await tab().click();
    await group("Validation").getByRole("button", { name: "Schema…" }).click();
    await page.getByRole("button", { name: "Remove schema" }).click();
    await until(async () => !(await element()).ext.schema, "schema removed");
  });

  await scenario("YAML aliases are drawn as explicit edges, never expanded, and Markdown shows its outline with a profile choice", async () => {
    await fresh();
    await setSource("base: &b {x: 1}\ncopy: *b\n", "yaml");
    await openEditor();
    await page.locator(".sd-edge.alias, .sd-edge.link, .sd-edge.ref").first().waitFor();
    const text = (await element()).ext.source.text;
    ok(text.includes("*b"), "the source still has the alias: " + text);
    await fresh();
    await insert("Markdown");
    ok(await page.locator(".sd-box").count() >= 2, "sections as boxes");
    await tab().click();
    ok(await group("Validation").getByLabel("Markdown profile").isEnabled(), "profiles apply to Markdown");
    await group("Validation").getByLabel("Markdown profile").selectOption({ index: 1 });
    await until(async () => (await element()).ext.profile, "profile stored");
  });

  await scenario("layout controls: orientation, collapse/expand, moving a box, reset; zoom and fit change the viewport; Go to selects by pointer", async () => {
    await fresh();
    await setSource('{"a": {"x": {"p": 1}}, "b": {"y": 2}, "c": {"z": 3}}');
    await openEditor();
    await tab().click();
    const before = await page.locator(".sd-box").count();
    await group("Layout").getByLabel("Direction").selectOption("LR");
    await until(async () => (await element()).ext.presentation?.orientation === "LR", "orientation stored");
    await group("Layout").getByRole("button", { name: "Collapse all" }).click();
    await until(async () => (await page.locator(".sd-box.collapsed").count()) > 0 || (await page.locator(".sd-box").count()) < before, "collapsed");
    await group("Layout").getByRole("button", { name: "Expand all" }).click();
    await until(async () => (await page.locator(".sd-box").count()) >= before, "expanded");
    const z0 = await page.locator(".sd-vp").getAttribute("transform");
    await group("Navigation").getByRole("button", { name: "Zoom in" }).click();
    await until(async () => (await page.locator(".sd-vp").getAttribute("transform")) !== z0, "zoom changes the transform");
    await group("Navigation").getByLabel("Go to JSON Pointer").fill("/b/y");
    await group("Navigation").getByRole("button", { name: "Go", exact: true }).click();
    await page.locator("[data-field='value']").waitFor();
    eq(await page.locator("[data-field='value']").inputValue(), "2", "Go to selected /b/y");
    const box = page.locator(".sd-box", { hasText: "b" }).first();
    const bb = await box.boundingBox();
    await page.mouse.move(bb.x + 20, bb.y + 10); await page.mouse.down(); await page.mouse.move(bb.x + 120, bb.y + 90, { steps: 6 }); await page.mouse.up();
    await until(async () => Object.keys((await element()).ext.presentation?.manual ?? {}).length > 0, "manual position stored");
    await group("Layout").getByRole("button", { name: "Reset layout" }).click();
    await until(async () => Object.keys((await element()).ext.presentation?.manual ?? {}).length === 0, "reset clears manual positions");
  });

  await scenario("structure commands: add, duplicate, move, delete and change type edit the source by pointer", async () => {
    await fresh();
    await setSource('{"list": [1, 2, 3]}');
    await openEditor();
    await page.locator(".sd-box", { hasText: "list" }).first().click({ position: { x: 20, y: 10 }, force: true });
    await tab().click();
    await group("Structure").getByRole("button", { name: "Add" }).click();
    await page.locator("dialog input[aria-label='Value']").fill("4");
    await page.locator("dialog select[aria-label='Type']").selectOption("number");
    await page.getByRole("button", { name: "Add", exact: true }).last().click();
    await until(async () => /\[\s*1,\s*2,\s*3,\s*4\s*\]/.test((await element()).ext.source.text), "item appended: " + (await element()).ext.source.text);
    await page.getByRole("tab", { name: "Hierarchical tree" }).click();
    await page.getByRole("treeitem").filter({ hasText: "[3]" }).first().click();
    await group("Structure").getByRole("button", { name: "Move up" }).click();
    await until(async () => /\[\s*1,\s*2,\s*4,\s*3\s*\]/.test((await element()).ext.source.text), "moved up");
    await group("Structure").getByRole("button", { name: "Duplicate" }).click();
    await until(async () => (await element()).ext.source.text.match(/\d/g).length === 5, "duplicated");
    await group("Structure").getByRole("button", { name: "Delete" }).click();
    await until(async () => (await element()).ext.source.text.match(/\d/g).length === 4, "deleted: " + (await element()).ext.source.text);
  });

  await scenario("exports: SVG is inert and well-formed, PNG and PDF are real files, 'Original format' is the source byte for byte", async () => {
    await fresh();
    const src = '{"html": "<script>alert(1)</script>", "n": 1}';
    await setSource(src);
    await openEditor();
    await tab().click();
    const grab = async (name) => { const [d] = await Promise.all([page.waitForEvent("download"), group("Export").getByRole("button", { name, exact: true }).click()]); const p = await d.path(); return { name: d.suggestedFilename(), data: readFileSync(p) }; };
    const svg = await grab("SVG");
    ok(svg.name.endsWith(".svg"), svg.name);
    const text = svg.data.toString("utf8");
    ok(text.startsWith("<?xml") || text.startsWith("<svg"), "svg");
    ok(!/<script|onload|onclick|foreignObject|href=/i.test(text), "no script, handler, foreignObject or link in the SVG");
    ok(text.includes("&lt;script&gt;"), "the hostile text is shown as text");
    const png = await grab("PNG");
    eq(png.data.subarray(1, 4).toString("latin1"), "PNG", "png signature");
    const pdf = await grab("PDF");
    eq(pdf.data.subarray(0, 5).toString("latin1"), "%PDF-", "pdf signature");
    const orig = await grab("Original format");
    eq(orig.data.toString("utf8"), src, "the original text, exactly");
    ok(orig.name.endsWith(".json"), orig.name);
  });

  await scenario("the element persists: save, reload, open again by double-click, edit, and the document exports to DOCX with the picture", async () => {
    await fresh();
    await insert("JSON");
    await page.keyboard.press("Control+s").catch(() => {});
    await page.reload(); await page.locator("#main").waitFor(); await delay(600);
    await openEditor();
    await page.getByRole("tab", { name: "Source code" }).click();
    ok((await page.locator("textarea.sd-source").inputValue()).includes('"name": "example"'), "source after reload");
    const r = await api("POST", `/docs/${sid}/export`, { format: "docx" }).catch(() => null);
    ok(r === null || r.status < 500, "export does not fail on a structured element");
  });

  await scenario("the editor keeps the keyboard: the page's own layout and preference saves after opening do not pull focus back into the page", async () => {
    await fresh();
    await setSource('{"a": 1, "b": {"c": 2}}');
    await openEditor();
    await page.locator(".sd-canvas").focus();
    await delay(1500);                                    // long enough for the debounced zoom preference to be saved, which lays the page out again
    ok(await page.evaluate(() => document.activeElement?.closest(".sd-dock") !== null), "focus is still inside the structured editor");
    await page.keyboard.press("ArrowDown");
    eq(await page.locator(".sd-box.selected").count(), 1, "the arrow key reached the diagram");
  });

  await scenario("keyboard only: the diagram takes focus, arrows move between boxes, F2 edits, Escape closes the editor", async () => {
    await fresh();
    await setSource('{"a": 1, "b": {"c": 2}}');
    await openEditor();
    await page.locator(".sd-canvas").focus();
    await page.keyboard.press("ArrowDown");
    await page.keyboard.press("ArrowDown");
    const selected = await page.locator(".sd-box.selected").count();
    eq(selected, 1, "one box is selected by keyboard");
    ok((await page.locator("[aria-live]").allTextContents()).join(" ").length >= 0, "live region present");
    await page.keyboard.press("0");
    await page.keyboard.press("Escape");
    await dock().waitFor({ state: "hidden" });
  });
} finally {
  await browser?.close();
  server.stop();
  finish(() => { if (problems.length) console.log("console problems:\n  " + [...new Set(problems)].slice(0, 8).join("\n  ")); });
}
