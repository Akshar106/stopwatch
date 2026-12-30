// Capture the README screenshots from a running LateBy (real data, not fixtures).
//
//   npm run screenshots                                   # local stack at http://localhost:5173
//   SCREENSHOT_BASE_URL=https://<your-site> npm run screenshots
//
// Writes PNGs to ../docs/images/.
import { mkdir } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";

const BASE = process.env.SCREENSHOT_BASE_URL ?? "http://localhost:5173";
const STOP = process.env.SCREENSHOT_STOP ?? "place-harsq"; // Harvard
const ROUTE = process.env.SCREENSHOT_ROUTE ?? "Red";
const OUT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../docs/images");

async function settle(page) {
  await page.waitForLoadState("networkidle");
  await page.waitForTimeout(500); // let charts finish their first paint
}

async function shoot(target, name) {
  const file = path.join(OUT, name);
  await target.screenshot({ path: file });
  console.log(`saved docs/images/${name}`);
}

await mkdir(OUT, { recursive: true });
const browser = await chromium.launch();
try {
  const desktop = await browser.newContext({
    viewport: { width: 1280, height: 900 },
    deviceScaleFactor: 2,
    colorScheme: "light",
  });
  const page = await desktop.newPage();

  // 1. Forecast page: last night's error, next to the MBTA's own predictions.
  await page.goto(`${BASE}/forecast`);
  await settle(page);
  await page.screenshot({
    path: path.join(OUT, "forecast.png"),
    clip: { x: 0, y: 0, width: 1280, height: 700 },
  });
  console.log("saved docs/images/forecast.png");

  // 2. Stop page: day x hour heatmap and the selected cell's details.
  await page.goto(`${BASE}/s/mbta/${STOP}`);
  await settle(page);
  const reliability = page.locator("section", { has: page.locator("table") }).first();
  await reliability.scrollIntoViewIfNeeded();
  await page.waitForTimeout(1500); // live predictions load from the MBTA API
  await shoot(reliability, "stop-reliability.png");

  // 3. Route page: per-stop reliability along the line.
  await page.goto(`${BASE}/r/mbta/${ROUTE}`);
  await settle(page);
  await page.evaluate("window.scrollTo(0, 0)");
  await shoot(page, "route-page.png");
} finally {
  await browser.close();
}
