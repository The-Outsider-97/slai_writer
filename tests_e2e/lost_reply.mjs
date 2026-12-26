/** An edit that reaches the server while its reply is lost on the way back: it must appear exactly once, and nothing typed afterwards may be dropped.
 *  The server really applies the operation; only the answer is cut (network interception).
 *    NODE_PATH=<dir with playwright> node tests_e2e/lost_reply.mjs
 */
import { startServer, runner, chromium, until, ok, eq, delay } from "./harness.mjs";

const server = await startServer("lost");
const { scenario, state, finish } = runner();
let browser, context, page, sid;
const problems = [];
const api = (method, url, body) => page.evaluate(async ({ method, url, body }) => {
  const r = await fetch("/api" + url, { method, headers: { "Content-Type": "application/json", "X-SLAI-Writer": "1" }, body: body === undefined ? undefined : JSON.stringify(body) });
  return { status: r.status, body: await r.json() };
}, { method, url, body });
const doc = async () => (await api("GET", `/docs/${sid}`)).body.data;

async function fresh() {
  context?.close().catch(() => {});
  context = await browser.newContext({ viewport: { width: 1500, height: 950 } });
  page = await context.newPage();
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
  const first = (await doc()).blocks[0];
  await api("POST", `/docs/${sid}/ops`, { op: { op: "text", block: first.id, start: 0, end: first.text.length, insert: "" } });
  await page.reload(); await page.locator("#main").waitFor(); await delay(500);
  await page.locator("[data-edit='text']").first().click();
  return first.id;
}
const typeKeys = async (text) => { await page.keyboard.type(text, { delay: 25 }); await delay(700); };
const lastText = async () => { const d = await doc(); return d.blocks.map((b) => b.text).filter((t) => t !== undefined).join("\n").replace(/^\n+|\n+$/g, ""); };
const domText = () => page.evaluate(() => document.querySelector("[data-edit='text']").textContent);

/** Let the next `count` operations reach the server and lose their replies. */
async function loseReplies(count = 1) {
  const lost = [];
  await page.route("**/api/docs/*/ops", async (route) => {
    if (lost.length >= count) return route.continue();
    lost.push(route.request().postDataJSON());
    await route.fetch();
    await route.abort("connectionreset");
  });
  return lost;
}
const serverText = async () => (await doc()).blocks.map((b) => b.text ?? "").join("\n").replace(/^\n+|\n+$/g, "");

try {
  browser = await chromium.launch({ executablePath: process.env.WRITER_CHROMIUM || undefined, args: ["--no-sandbox"] });

  await scenario("typing on after a lost reply keeps every character, once", async () => {
    await fresh();
    const lost = await loseReplies();
    await page.keyboard.type("Alpha", { delay: 5 });
    await until(() => lost.length === 1, "the first edit was cut off");
    await page.keyboard.type(" bravo charlie", { delay: 30 });
    await until(async () => (await serverText()) === "Alpha bravo charlie", "the server has all of it", 8000).catch(async () => { throw new Error(`server=${JSON.stringify(await serverText())} page=${JSON.stringify(await domText())} lost=${JSON.stringify(lost)}`); });
    await delay(800);
    eq(await domText(), "Alpha bravo charlie", "page");
    eq(await serverText(), "Alpha bravo charlie", "server");
  });

  await scenario("several lost replies in a row still end with one copy of the text", async () => {
    await fresh();
    const lost = await loseReplies(3);
    await page.keyboard.type("One two three four five six", { delay: 60 });
    await until(() => lost.length === 3, "three replies were cut off", 30000);
    await until(async () => (await serverText()) === "One two three four five six", "the server has all of it", 40000);
    await delay(800);
    eq(await domText(), "One two three four five six", "page");
    eq(await serverText(), "One two three four five six", "server");
  });

  await scenario("an undo whose reply was lost takes back one step only", async () => {
    await fresh();
    await typeKeys("Keep this");
    await page.keyboard.press("Enter"); await delay(500);
    await typeKeys("Remove me");
    const before = (await serverText());
    let lost = 0;
    await page.route("**/api/docs/*/undo", async (route) => {
      if (lost++) return route.continue();
      await route.fetch();
      await route.abort("connectionreset");
    });
    await page.keyboard.press("Control+z");
    await until(() => lost >= 2, "the undo was sent again", 20000);
    await delay(1500);
    const after = await serverText();
    ok(before !== after && after.startsWith("Keep this"), `one step back from ${JSON.stringify(before)}, got ${JSON.stringify(after)}`);
    eq((await doc()).undo === null, false, "earlier steps are still there to undo");
    eq((await domText()).trim(), "Keep this", "page");
  });

  await scenario("an inserted block whose reply was lost is not inserted twice", async () => {
    const first = await fresh();
    await typeKeys("Before the rule");
    const count = (await doc()).blocks.length;
    const lost = await loseReplies();
    await page.keyboard.press("Enter");
    await until(() => lost.length === 1, "the insert was cut off");
    await delay(4000);
    await page.keyboard.type("After", { delay: 40 });
    await until(async () => (await serverText()).includes("After"), "what was typed next arrives", 20000);
    await delay(800);
    eq((await doc()).blocks.length, count + 1, "one new paragraph, not two");
    // The caret stays where the person saw it (the split was only confirmed later), so the words join the first paragraph; none are lost.
    eq(await serverText(), "Before the ruleAfter", "server");
    eq(await domText(), "Before the ruleAfter", "page");
  });
} finally {
  await browser?.close();
  server.stop();
  finish(() => { if (problems.length) console.log(problems.join("\n")); });
}
