/** The shipped plan switch (configs/plans.yaml) is "off" while testing: no plan, price or lock is shown anywhere. */
import { chromium, startServer, runner, ok, until } from "./harness.mjs";

const server = await startServer("plansoff");
const browser = await chromium.launch();
const { scenario, finish, state } = runner();

async function guest() {
  state.page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  state.page.setDefaultTimeout(8000);
  await state.page.goto(`${server.base}/?token=${server.token}`);
  await state.page.getByRole("button", { name: "Continue as a guest" }).click();
  await state.page.getByRole("button", { name: "New Page" }).first().waitFor();
  return state.page;
}
const text = (page) => page.locator("body").innerText();

await scenario("no Plans & Pricing entry, and the address of that page leads home", async () => {
  const page = await guest();
  ok(await page.getByRole("button", { name: "Plans & Pricing" }).count() === 0, "Plans & Pricing is still offered");
  await page.evaluate(() => { location.hash = "#/plans"; });
  await until(async () => !(await page.evaluate(() => location.hash)).includes("plans"), "leaving #/plans");
  ok(!/€\s?\d/.test(await text(page)), "a price is shown");
  await page.close();
});

await scenario("settings and help say nothing about billing or a paid plan", async () => {
  const page = await guest();
  for (const [hash, wait] of [["#/settings", /Appearance|Theme/i], ["#/help", /shortcut/i]]) {
    await page.evaluate((h) => { location.hash = h; }, hash);
    await page.getByText(wait).first().waitFor();
    ok(!/\bBilling\b|Plans & Pricing|paid plan|€\s?\d/i.test(await text(page)), `${hash} still mentions payment`);
  }
  await page.close();
});

await browser.close();
server.stop();
finish();
