// Run with uv run --frozen node scripts/browser_regression.cjs, see README for dev dependencies.
// The child has a temporary workspace, no providers, no workers and no inherited credentials.
const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const { randomUUID } = require("node:crypto");
const { once } = require("node:events");
const { mkdtempSync, rmSync } = require("node:fs");
const { tmpdir } = require("node:os");
const { join } = require("node:path");
const { chromium } = require("playwright-core");
const axe = require("axe-core");

const seed = `
import socket, uvicorn
from app import application_plan, applications, docs, document_pipeline, profile, store, tenancy
from app.util import now_local

with tenancy.legacy_scope():
    profile.ensure_dirs()
    store.init_db()
    store.WEB_WALK_LIMIT = 10  # exercise a large-catalogue vote while the worker is paused
    store.meta_set("start_finished_at", "2026-01-01")
    profile.write_profile("## Over mij\\nPlanner", "browser")
    for n, status in enumerate(["new"] * 8 + ["saved", "interview", "rejected", "ignored", "offer"]):
        title = f"Planner {n}"
        job, _ = store.upsert_job(dict(source_id="test", url=f"https://example.test/{n}",
            title=title, company=f"Testbedrijf {n}", location="Utrecht", hours="24 uur",
            description="Plan de dag en begeleid het team. " * 25, content_hash=title))
        store.set_rank_scores({job: 90 - n})
        if status != "new":
            store.update_job_status(job, status)
        if status == "saved":
            applications.save_details(job, now_local().date().isoformat(), "", status)
    docs.convert_pdf = lambda path: None
    application_plan.save(7, {"research": {"language": "nl"}, "strategy": {}, "angle": "",
                              "answers": {}, "note": "", "pages": []})
    document_pipeline.save_version(dict(store.get_job(7)), "motivatie",
        {"salutation": "Beste team,", "paragraphs": ["Een.", "Twee."]})
with socket.socket() as sock:
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config("app.main:app", log_level="error"))
    on_start = server.startup
    async def ready(sockets=None):
        await on_start(sockets=sockets)
        print(sock.getsockname()[1], flush=True)
    server.startup = ready
    server.run(sockets=[sock])
`;

async function checkDraft(page, visit) {
  await visit("/jobs/7/sollicitatie?tab=brief");
  await page.click(".rail-edit summary");
  const draft = page.locator("#e-text");
  const saved = await draft.inputValue();
  await draft.fill("Onopgeslagen wijziging");
  let posts = 0;
  await page.route("**/opmaak", route => {
    posts++;
    return route.fulfill({ status: 204 });
  });
  const warnings = [];
  const dismiss = dialog => {
    warnings.push(dialog.message());
    return dialog.dismiss();
  };
  page.on("dialog", dismiss);
  await page.locator(".look-option:has(input:not(:checked))").first().click();
  assert.deepEqual(warnings, []);
  const apply = page.locator(".look-form button[type=submit]");
  await apply.click();
  assert.equal(warnings.length, 1);
  assert.equal(posts, 0);
  assert.equal(await draft.inputValue(), "Onopgeslagen wijziging");
  await draft.fill(saved);
  await Promise.all([page.waitForResponse("**/opmaak"), apply.click()]);
  assert.equal(posts, 1);
  assert.equal(warnings.length, 1, "reverted edits should not prompt");
  page.off("dialog", dismiss);
  await page.unroute("**/opmaak");
}

async function holdAssessment(page) {
  await page.evaluate(() => {
    const part = document.querySelector("#detail-assessment");
    const id = part.dataset.assessmentJob;
    const path = "/jobs/" + id + "/oordeel";
    part.setAttribute("data-swap", "");
    part.insertAdjacentHTML("afterbegin", '<a hidden data-swap-link href="' + path + '"></a>');
    window.finishAssessment = null;
    const fetch = window.fetch;
    window.fetch = (url, options) => {
      if (!String(url).endsWith(path)) return fetch(url, options);
      window.fetch = fetch;
      return new Promise(resolve => {
        window.finishAssessment = () => resolve(new Response(
          '<section id="detail-assessment" data-assessment-job="' + id + '">Result ' + id + '</section>' +
          '<template data-swap-also><div id="detail-stamp">Score ' + id + '</div></template>'));
      });
    };
    window.jobcraftWatchSwaps();
  });
  await page.waitForFunction(() => !!window.finishAssessment);
}

async function checkDrawer(page, visit) {
  await visit("/jobs?status=new");
  let visits = 0;
  const second = /\/jobs\/2\?return_to=/;
  await page.route(second, async route => {
    const response = await route.fetch();
    const html = await response.text();
    const progress = ++visits === 1 ? '<div data-auto-refresh="4000">Bezig</div>' : '<div id="ready">Klaar</div>';
    const heading = '<h2 id="inzicht-title">';
    await route.fulfill({ response, body: html.replace(heading, progress + heading) });
  });
  await page.click("#job-1 h3 a");
  await page.locator('#job-drawer [data-assessment-job="1"]').waitFor();
  await holdAssessment(page);
  await page.keyboard.press("Escape");
  await page.click("#job-2 h3 a");
  await page.locator("#job-drawer #inzicht [data-auto-refresh]").waitFor();
  const stamp = page.locator("#job-drawer #detail-stamp");
  const score = await stamp.innerText();
  await page.evaluate(() => window.finishAssessment());
  assert.equal(await stamp.innerText(), score);
  await page.locator("#job-drawer #inzicht #ready").waitFor({ timeout: 7000 });
  assert.equal(visits, 2);
  await holdAssessment(page);
  await page.evaluate(() => window.finishAssessment());
  await stamp.filter({ hasText: "Score 2" }).waitFor();
  assert.equal(await page.innerText("#detail-assessment"), "Result 2");
  await page.keyboard.press("Escape");
  await page.unroute(second);
}

async function check(browser, baseURL, password) {
  const page = await browser.newPage({ baseURL, viewport: { width: 1440, height: 900 } });
  page.setDefaultTimeout(5000);
  const errors = [];
  page.on("pageerror", e => errors.push(e.message));
  await page.route("**/*", route => new URL(route.request().url()).origin === baseURL ?
    route.continue() : route.abort());
  await page.route("**/__axe.js", route => route.fulfill({ contentType: "application/javascript", body: axe.source }));
  async function visit(path) {
    const response = await page.goto(path);
    assert.equal(response.status(), 200, path);
    await page.evaluate(() => document.fonts.ready);
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), "overflow on " + path);
  }

  await visit("/login");
  await page.fill("#username", "fixture");
  await page.fill("#password", password);
  await Promise.all([page.waitForURL(url => url.pathname !== "/login"), page.press("#password", "Enter")]);
  await checkDraft(page, visit);
  await checkDrawer(page, visit);
  await visit("/jobs?status=new");
  await page.keyboard.press("j");
  await page.keyboard.press("Enter");
  await page.locator("#job-drawer[open] [data-job-detail]").waitFor();
  await page.keyboard.press("Escape");
  await page.locator(".vacancy-row:first-child h3 a:focus").waitFor();
  await page.keyboard.press("j");
  const rows = page.locator(".vacancy-row");
  assert(await rows.nth(1).locator("h3 a:focus").count());
  for (let i = 0; i < 10 && !await rows.nth(2).locator("h3 a:focus").count(); i++) {
    await page.keyboard.press("Tab");
    assert.equal(await page.locator(".vacancy-score:focus").count(), 0);
  }
  assert(await rows.nth(2).locator("h3 a:focus").count());
  const id = (await rows.nth(2).getAttribute("id")).slice(4);
  const [request] = await Promise.all([
    page.waitForRequest(r => r.url().endsWith("/status")),
    page.keyboard.press("x")
  ]);
  assert.equal(new URL(request.url()).pathname, "/jobs/" + id + "/status");
  assert.equal(new URLSearchParams(request.postData()).get("status"), "ignored");
  await visit("/jobs");
  await rows.first().locator(".vote-choice").first().click();
  await rows.first().locator(".vote-impact a").waitFor();
  await rows.first().locator(".vote-impact a").click();
  await page.locator(".vote-impact").filter({ hasText: "minstens 80" }).first().waitFor();
  await page.locator('.jobs-insights [role="status"]').filter({ hasText: "worden bijgewerkt" }).waitFor();

  for (const [width, height] of [[375, 700], [390, 844], [1024, 768], [1440, 900]]) {
    await page.setViewportSize({ width, height });
    for (const theme of ["light", "dark"]) {
      await page.context().addCookies([{ name: "theme", value: theme, url: baseURL }]);
      await visit("/jobs?status=ignored");
      assert.equal(await page.getAttribute("html", "data-theme"), theme);
      const box = await page.locator('.jobs-tabs [aria-current="page"]').boundingBox();
      assert(box.x >= 0 && box.x + box.width <= width + 1, "active tab clipped at " + width);
      await visit("/");
      assert.match(await page.innerText(".next-step"), /Planner 8/);
      assert((await page.locator(".next-step").boundingBox()).y < height);
      const labels = await page.locator(".week-numbers dt").evaluateAll(els =>
        els.map(el => el.getBoundingClientRect().toJSON()));
      assert.equal(labels.length, 3);
      assert(labels[0].right < labels[1].left && labels[1].right < labels[2].left);
      await visit("/start/keuzes");
      const pay = page.locator("#start-pay");
      assert(await page.locator("#start-choices .choice:visible").count() <= 8);
      await pay.locator("summary").press("Enter");
      await pay.locator(".choice").last().click();
      assert.match(await pay.locator("summary").innerText(), /6000/);
      await page.locator("#start-other summary").press("Enter");
      await page.locator('input[name="salary"]').last().evaluate(el => el.scrollIntoView({block: "center"}));
      if (width < 900) {
        const counter = await page.locator(".start-count").boundingBox();
        const header = await page.locator(".topbar").boundingBox();
        assert(counter.y >= header.y + header.height, "counter behind header");
      }
      await visit("/sollicitaties");
      await page.click('[href="#fase-rejected"]');
      await page.locator("#fase-rejected h3").first().waitFor();
      await page.addScriptTag({ url: "/__axe.js" });
      const violations = await page.evaluate(async () => (await window.axe.run({
        runOnly: ["label-content-name-mismatch"]
      })).violations.map(v => v.id));
      assert.deepEqual(violations, []);
      await visit("/jobs/1");
      await page.click('[href="#detail-text-title"]');
      assert(await page.locator("#detail-text-title").evaluate(el => el.getBoundingClientRect().top < innerHeight));
      await visit("/profile?tab=notities");
      await visit("/sources");
      console.log(width, theme, "OK");
    }
  }
  await visit("/");
  await page.locator("#vijf h3 a").first().press("Enter");
  await page.locator('.detail-back a[href="/#vijf"]').press("Enter");
  await page.waitForURL("**/#vijf");
  await page.locator("#vijf").waitFor();
  // Profile and onboarding share the counter. Only onboarding has travel inputs.
  await visit("/profile?tab=zoek");
  const requested = [];
  let release;
  const stalled = new Promise(resolve => { release = resolve; });
  const countPath = "**/start/keuzes/teller";
  await page.route(countPath, async route => {
    requested.push(new URLSearchParams(route.request().postData()).get("roles"));
    if (requested.length === 1) await stalled;
    await route.fulfill({ json: { count: requested.length, place_known: true } });
  });
  const firstCount = page.waitForRequest(r => r.url().endsWith("/teller"));
  await page.fill("#wish-roles", "Planner");
  await firstCount;
  await page.fill("#wish-roles", "Analist");
  await page.waitForTimeout(425);  // past the debounce, with the first request still open
  await page.fill("#wish-roles", "Adviseur");
  await page.waitForTimeout(425);
  assert.deepEqual(requested, ["Planner"]);
  release();
  await page.waitForFunction(() => document.querySelector("#start-count").textContent === "2");
  assert.deepEqual(requested, ["Planner", "Adviseur"]);
  // An unresponsive preview must eventually yield to the latest edit.
  await page.evaluate(() => {
    const fetch = window.fetch;
    window.fetch = (url, options) => {
      if (!String(url).endsWith("/teller")) return fetch(url, options);
      window.fetch = fetch;
      window.countStalled = true;
      return new Promise((_, reject) => {
        options.signal.addEventListener("abort", () => reject(new Error("timeout")));
      });
    };
  });
  await page.fill("#wish-roles", "Analist");
  await page.waitForFunction(() => window.countStalled);
  await page.fill("#wish-roles", "Beheerder");
  await page.waitForFunction(() => document.querySelector("#start-count").textContent === "3",
    null, { timeout: 15000 });  // allow the application's 10-second timeout to fire
  assert.deepEqual(requested, ["Planner", "Adviseur", "Beheerder"]);
  await page.unroute(countPath);
  await visit("/start/keuzes");
  await page.route("**/start/keuzes/teller", route => route.fulfill({ status: 503 }));
  await page.fill("#choice-roles", "Analist");
  await page.waitForFunction(() => document.querySelector("#start-count").textContent === "Onbekend hoeveel");
  assert.deepEqual(errors, []);
}

async function main() {
  const dir = mkdtempSync(join(tmpdir(), "jobcraft-browser-"));
  const password = randomUUID();
  const server = spawn("python", ["-c", seed], { stdio: ["ignore", "pipe", "inherit"], env: {
    PATH: process.env.PATH, HOME: dir, APP_DATA_DIR: join(dir, "data"), APP_RUNTIME_DIR: join(dir, "run"),
    APP_SEED_DIR: join(dir, "seed"), APP_ROLE: "web", APP_SKIP_LLM: "1", SCAN_TIMES: "",
    APP_USER: "fixture", APP_PASSWORD: password
  }});
  let browser;
  const exited = once(server, "exit");
  try {
    const [port] = await Promise.race([once(server.stdout, "data"), exited]);
    assert(Number(port) > 1024, "test server failed to start");
    browser = await chromium.launch({ executablePath: process.env.CHROMIUM || undefined });
    await check(browser, "http://127.0.0.1:" + Number(port), password);
  } finally {
    if (browser) await browser.close();
    if (server.exitCode === null) server.kill("SIGTERM");
    await exited;
    rmSync(dir, { recursive: true, force: true });
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
