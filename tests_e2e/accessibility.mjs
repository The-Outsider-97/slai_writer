/** Accessibility of the real screens: axe-core (WCAG 2.x A and AA rules, contrast and accessible names included) on the start screen, Home, the editor
 *  with each ribbon tab, the side panels, the dialogs and the structured-data views, in the light and the dark look; then the keyboard alone.
 *    NODE_PATH=<dir with playwright and axe-core> node tests_e2e/accessibility.mjs */
import { createRequire } from "node:module";
import { join } from "node:path";
import { readFileSync } from "node:fs";
import { startServer, runner, chromium, until, ok, eq, delay } from "./harness.mjs";

const require = createRequire(import.meta.url);
const axeSource = readFileSync(process.env.NODE_PATH ? join(process.env.NODE_PATH, "axe-core", "axe.min.js") : require.resolve("axe-core/axe.min.js"), "utf8");
const server = await startServer("a11y");
const { scenario, state, finish } = runner();
const browser = await chromium.launch();
const page = await browser.newPage({ viewport: { width: 1500, height: 1000 }, reducedMotion: "reduce" });
state.page = page;
page.setDefaultTimeout(10000);

/** Every violation on the page, in the chosen look, as "rule: element - why", or an empty list. */
let look = null;                                         // the look that has to be on the screen while a screen is measured
async function violations() {
  for (let n = 0; n < 5; n++) {
    if (look) await page.evaluate((t) => { document.documentElement.dataset.theme = t; }, look);
    const found = await measure();
    if (!look || await page.evaluate(() => document.documentElement.dataset.theme) === look) return found;     // the page saves and re-applies its preferences now and then
  }
  throw new Error(`the ${look} look did not stay on the screen`);
}
async function measure() {
  await delay(500);                                        // opening transitions end, so no colour is measured half-way
  if (!await page.evaluate(() => "axe" in window)) await page.evaluate(axeSource);
  return page.evaluate(async () => {
    const found = await window.axe.run(document, { runOnly: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"] });
    const settled = (rule, node) => {
      const el = document.querySelector(node.target[0]);
      // a margin line is a hairline that is caught by a 10 px strip round it (a pseudo-element, which axe cannot see); Page setup and the ruler do the same by keyboard
      if (rule === "target-size") return el.classList.contains("mline");
      // "A↑" and "×" are symbols, not words a person could say; WCAG 2.5.3 asks for the words that are shown
      if (rule === "label-content-name-mismatch") return !/\p{L}{2}/u.test(el.textContent);
      return false;
    };
    return found.violations.flatMap((v) => v.nodes.filter((n) => !settled(v.id, n)).map((n) => `${v.id}: ${n.target.join(" ")} - ${n.failureSummary.split("\n").slice(1).join(";").trim().slice(0, 220)}`));
  });
}
const clean = async (where) => { const found = await violations(); ok(found.length === 0, `${where}: ${found.length} problem(s)\n${[...new Set(found)].slice(0, 40).join("\n")}`); };
const listOnly = process.env.REPORT;               // REPORT=1 prints everything instead of stopping at the first screen with a problem
const check = async (where) => { if (!listOnly) return clean(where); const found = await violations(); console.log(`## ${where}: ${found.length}`); for (const x of new Set(found)) console.log(`   ${x}`); };
const api = (method, url, body) => page.evaluate(async ({ method, url, body }) => {
  const r = await fetch("/api" + url, { method, headers: { "Content-Type": "application/json", "X-SLAI-Writer": "1" }, body: body === undefined ? undefined : JSON.stringify(body) });
  return { status: r.status, body: await r.json() };
}, { method, url, body });
const inBothLooks = async (where) => {
  for (const theme of ["light", "dark"]) {
    look = theme;
    await check(`${where}, ${theme}`);
  }
};
const tab = (name) => page.getByRole("tab", { name, exact: true });
let sid;

await scenario("the start screen and Home", async () => {
  await page.goto(`${server.base}/?token=${server.token}`);
  await page.getByRole("button", { name: "Continue as a guest" }).waitFor();
  await inBothLooks("start screen");
  await page.getByRole("button", { name: "Continue as a guest" }).click();
  await page.getByRole("button", { name: "New Page" }).first().waitFor();
  await inBothLooks("Home");
});

await scenario("the editor with a document that has text, a list, a table, a heading and structured data", async () => {
  await page.getByRole("button", { name: "New Page" }).first().click();
  await inBothLooks("New document dialog");
  await page.getByRole("button", { name: "Create document" }).click();
  await page.locator("#main").waitFor();
  sid = (await until(async () => page.url().includes("/doc/") && page.url(), "document url")).split("/doc/")[1];
  const d = (await api("GET", `/docs/${sid}`)).body.data;
  const cell = (text) => ({ text });
  const send = async (op) => { const r = await api("POST", `/docs/${sid}/ops`, { op }); ok(r.status < 300, `op ${op.op}: ${JSON.stringify(r.body).slice(0, 300)}`); };
  await send({ op: "batch", ops: [
    { op: "block_insert", after: d.blocks.at(-1).id, block: { id: "h1", type: "heading", text: "A heading", attributes: { level: 1 } } },
    { op: "block_insert", after: "h1", block: { id: "p1", type: "paragraph", text: "A paragraph with a mispeled word." } },
    { op: "block_insert", after: "p1", block: { id: "t1", type: "table", text: "", table: { columns: 2, header_rows: 1, rows: [[cell("Name"), cell("Value")], [cell("a"), cell("1")]] } } }] });
  await send({ op: "structured_insert", id: "s1", after: "t1", format: "json", text: '{"name": "x", "items": [1, 2, {"deep": true}]}', label: "insert" });
  await page.reload(); await page.locator("#main").waitFor(); await delay(800);
  await inBothLooks("editor");
});

await scenario("every ribbon tab", async () => {
  for (const name of ["Home", "Insert", "Layout", "References", "Structured Data"]) { await tab(name).click(); await inBothLooks(`ribbon tab ${name}`); }
});

await scenario("the structured-data views", async () => {
  await page.locator("figure.fig").first().dblclick();
  await page.locator(".sd-dock").waitFor({ state: "visible" });
  for (const name of ["Node diagram", "Tree", "Schema diagram", "Source"]) { await page.locator(".sd-dock").getByRole("tab", { name }).click(); await inBothLooks(`structured view ${name}`); }
  await page.keyboard.press("Escape");
});

await scenario("the side panels, every tab in them", async () => {
  for (const kind of ["red", "yellow", "embed"]) {
    const opener = page.locator(`.ptab.${kind}`).first();
    await opener.click();
    const panel = page.locator(`.ppanel.${kind}.open`).first();
    await panel.waitFor();
    const tabs = panel.getByRole("tab");
    for (let i = 0; i < Math.max(1, await tabs.count()); i++) { if (await tabs.count()) await tabs.nth(i).click(); await inBothLooks(`panel ${kind}, tab ${i + 1}`); }
    await opener.click();
  }
});

await scenario("dialogs", async () => {
  await tab("References").click();
  await page.getByRole("button", { name: "Add source" }).click();
  await page.getByRole("dialog").waitFor();
  await inBothLooks("Add source dialog");
  await page.keyboard.press("Escape");
  await until(async () => await page.getByRole("dialog").count() === 0, "Escape closes the dialog");
});
await scenario("the keyboard alone: ribbon, menu, dialog and the document are reached, focus is always visible, and Escape gives it back", async () => {
  /** The focused element, and whether the one before it looked different while it had the focus. Text in the document shows the caret instead. */
  const focused = () => page.evaluate(() => {
    const look = (el) => { const c = getComputedStyle(el); return [c.outlineStyle, c.outlineWidth, c.boxShadow, c.borderTopColor, c.borderLeftColor, c.borderTopStyle, c.borderLeftStyle, c.stroke, c.strokeWidth, c.fill, c.backgroundColor].join("|"); };
    const holder = (el) => el.closest(".pill") ?? el;
    const last = window.lastFocus;
    const unmarked = last && last.el.isConnected && !last.el.contains(document.activeElement) && !last.el.closest("[data-edit]") && last.look === look(holder(last.el)) ? last.name : null;
    const e = document.activeElement, r = e.getBoundingClientRect();
    const name = e.getAttribute("aria-label") ?? e.textContent.trim().slice(0, 40);
    window.lastFocus = e === document.body ? null : { el: e, look: look(holder(e)), name: `${e.getAttribute("role") ?? e.tagName.toLowerCase()} ${name}` };
    return { name, body: e === document.body, shown: r.width > 0 && r.height > 0, unmarked };
  });
  await page.locator("body").click({ position: { x: 2, y: 2 } }).catch(() => {});
  await page.evaluate(() => { document.activeElement?.blur(); });
  const seen = [], unringed = [];
  for (let i = 0; i < 70; i++) {
    await page.keyboard.press("Tab");
    const f = await focused();
    if (f.unmarked) unringed.push(f.unmarked);
    if (f.body) continue;
    ok(f.shown, `focus went to something that is not shown: ${JSON.stringify(f)}`);
    seen.push(f.name);
  }
  ok(seen.includes("Menu") && seen.some((n) => /^Save/.test(n)), `Tab reaches the menu and Save: ${seen.join(" | ")}`);
  eq([...new Set(unringed)], [], "controls that show nothing when they have the focus");
  await page.getByRole("button", { name: "Menu", exact: true }).focus();
  await page.keyboard.press("Enter");
  await until(async () => await page.getByRole("menu").count() > 0, "Enter opens the menu");
  await page.keyboard.press("Escape");
  await until(async () => (await focused()).name === "Menu", "Escape gives the focus back to the Menu button");
});

await scenario("the other screens: version history, settings, plans, support and profile, and the Export dialog", async () => {
  const document_ = page.url();
  const back = async () => { await page.goto(document_); await page.reload(); await page.locator("#main").waitFor(); await page.getByRole("button", { name: "Menu", exact: true }).click(); };
  for (const name of ["Export", "Version history", "Settings", "Profile / Login"]) {
    await back();
    await page.getByRole("menuitem", { name, exact: true }).click();
    if (name === "Export") await page.getByRole("dialog").waitFor(); else await until(async () => page.url() !== document_, `${name} opens`);
    await inBothLooks(name);
  }
  for (const name of ["Plans & Pricing", "Support SLAI Writer"]) {
    await back();
    await page.getByRole("menuitem", { name: "Home", exact: true }).click();
    await page.getByRole("button", { name: "Settings", exact: true }).first().waitFor();
    const item = page.getByRole("button", { name, exact: true });
    if (name.startsWith("Plans") && await item.count() === 0) continue;             // only there when plans are switched on in the configuration
    await item.click();
    await inBothLooks(name);
  }
});

await browser.close();
server.stop();
finish();
