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
from app import application_plan, applications, docs, document_pipeline, onboarding, profile, store, tenancy
from app.util import now_local

with tenancy.legacy_scope():
    profile.ensure_dirs()
    store.init_db()
    store.WEB_WALK_LIMIT = 10  # exercise a large-catalogue vote while the worker is paused
    store.meta_set("start_finished_at", "2026-01-01")
    profile.write_profile("## Over mij\\nPlanner", "browser")
    profile.write_preferences({"home": onboarding.proposed_home("Utrecht", 60, ["ov"])})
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
    application_plan.add_story("Vraag", "Voorbeeld")
    application_plan.add_story("Nog een vraag", "Tweede voorbeeld")
    application_plan.save(7, {"research": {"language": "nl"}, "strategy": {}, "angle": "",
                              "answers": {}, "note": "", "pages": []})
    document_pipeline.save_version(dict(store.get_job(7)), "motivatie",
        {"salutation": "Beste team,", "paragraphs": ["Oud.", "Twee."]})
    document_pipeline.save_version(dict(store.get_job(7)), "motivatie",
        {"salutation": "Beste team,", "paragraphs": ["Een.", "Twee."]})
from app import auth
import os
auth.init_auth()
auth._insert_user("fixture-admin", "fixtureadmin", "Beheer", auth.ROLE_ADMIN, os.environ["APP_PASSWORD"])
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

async function checkWorkLines(page, visit) {
  await visit("/profile?tab=notities");
  await page.locator("#bewerken summary").click();
  await page.fill("#profile-editor", "## Werkervaring\n- Postcode Loterij, planner\n- Teamleider bij Bol\n- " + "x".repeat(180));
  await page.locator("#bewerken button[type=submit]").click();
  await page.waitForURL(/saved=profile/);
  for (const width of [1440, 1024, 375]) {
    await page.setViewportSize({width, height:812});
    await visit("/profile?tab=cv");
    await page.locator("#werkregels summary").press("Enter");
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    assert.equal(await page.locator("#werkregels input:checked").count(), 0);
  }
  await page.getByLabel("Werk: Postcode Loterij, planner").press("Space");
  await page.locator("#werkregels input[name=confirm]").check();
  await page.locator("#werkregels button").press("Enter");
  await page.getByText("Werkregels toegevoegd.", {exact:true}).waitFor();
  assert.equal(await page.locator("#werkregels input[name=line]").count(), 2);
}

async function checkContactTheme(page, visit) {
  await visit("/account");
  await page.fill("#contact-name", "Nog niet opgeslagen");
  for (const theme of ["dark", "light", "system"]) {
    await page.selectOption("#theme-select", theme);
    assert.equal(await page.getAttribute("html", "data-theme"), theme === "system" ? null : theme);
    assert.equal(await page.inputValue("#contact-name"), "Nog niet opgeslagen");
    const saved = (await page.context().cookies()).find(cookie => cookie.name === "theme");
    assert.equal(saved?.value, theme === "system" ? undefined : theme);
  }
}

async function checkRejectedDraft(page, visit) {
  await visit("/profile?tab=notities");
  await page.fill("#notes-text", "a".repeat(50001));
  await page.click(".notes-form button[type=submit]");
  await page.waitForSelector(".notes-form[data-unsaved]");
  assert.equal((await page.inputValue("#notes-text")).length, 50001);
  await page.locator("#bewerken summary").click();
  await page.fill("#profile-editor", "Gewijzigde tekst ".repeat(5));
  let warning;
  page.once("dialog", dialog => { warning = dialog.message(); return dialog.dismiss(); });
  await page.click("#bewerken button[type=submit]");
  assert.match(warning, /ander deel/);
  assert.match(await page.inputValue("#profile-editor"), /Gewijzigde tekst/);

  await visit("/jobs/7/sollicitatie?tab=plan");
  await page.locator("#contact-form").evaluate(form => {
    form.elements.email.value = "ongeldig";
    form.submit(); // Exercise a server validation error without native browser validation.
  });
  await page.waitForSelector("#c-email[aria-invalid=true]");
  await page.waitForFunction(() => window.jobcraftStudioDirty?.());
  await page.locator('.studio-tabs a[href$="?tab=cv"]').click();
  await page.locator("[data-studio-panel=cv]").waitFor();
  await page.locator('.studio-tabs a[href$="?tab=plan"]').click();
  assert.equal(await page.inputValue("#c-email"), "ongeldig");
  warning = undefined;
  page.once("dialog", dialog => { warning = dialog.message(); return dialog.dismiss(); });
  await page.locator(".detail-back a").click();
  assert.match(warning, /niet zijn opgeslagen/);
}

async function checkParkedDraft(page, visit) {
  await visit("/jobs/7/sollicitatie?tab=brief");
  await page.click(".rail-edit summary");
  await page.fill("#e-text", "Mijn geparkeerde tekst");
  await page.locator('.studio-tabs a[href="?tab=cv"]').click();
  await page.locator("[data-studio-panel=cv]").waitFor();

  let warning;
  page.once("dialog", dialog => { warning = dialog.message(); return dialog.dismiss(); });
  await page.locator(".detail-back a").click();
  assert.match(warning, /niet zijn opgeslagen/);
  const target = "**/sollicitatie?tab=plan";
  await page.route(target, route => route.fulfill({ status: 401 }));
  await page.locator('.studio-tabs a[href="?tab=plan"]').click();
  await page.locator("aside[role=alert]").filter({hasText: "sessie is verlopen"}).waitFor();
  await page.unroute(target);
  await page.locator('aside[role=alert] button').click();
  await page.locator('.studio-tabs a[href="?tab=brief"]').click();
  assert.equal(await page.inputValue("#e-text"), "Mijn geparkeerde tekst");
}

async function checkDraft(page, visit) {
  await visit("/jobs/7/sollicitatie?tab=brief");
  await page.click(".rail-edit summary");
  const draft = page.locator("#e-text");
  const saved = await draft.inputValue();
  await draft.fill("Onopgeslagen wijziging");
  await page.locator('.studio-tabs a[href="?tab=cv"]').click();
  await page.waitForURL("**/*?tab=cv");
  await page.locator("[data-studio-panel=cv]").waitFor();
  await page.goBack();
  await draft.waitFor();
  await page.locator("#letter-count").waitFor();
  assert.equal(await draft.inputValue(), "Onopgeslagen wijziging");
  await page.locator('.studio-tabs a[href="?tab=plan"]').click();
  await page.waitForURL("**/*?tab=plan");
  await page.locator('.studio-tabs a[href="?tab=brief"]').click();
  await draft.waitFor();
  assert.equal(await draft.inputValue(), "Onopgeslagen wijziging");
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

  await visit("/jobs/7/sollicitatie?tab=brief");
  await page.click(".rail-edit summary");
  await draft.fill("Bewerkte versie");
  await page.getByText("Eerdere versies", {exact:true}).click();
  const earlier = page.locator(".version-row a[data-version-link]").last();
  page.once("dialog", dismiss);
  await earlier.click();
  assert.equal(warnings.length, 2);
  assert.equal(await draft.inputValue(), "Bewerkte versie");
  page.once("dialog", dialog => dialog.accept());
  await earlier.click();
  await page.waitForURL("**/*versie=*");
  await page.click(".rail-edit summary");
  assert.match(await draft.inputValue(), /Oud/);
  await draft.fill("Opnieuw bewerkt");
  page.once("dialog", dialog => dialog.accept());
  await page.getByText("Naar de nieuwste").click();
  await page.waitForURL("**/*?tab=brief");
  assert.equal(await draft.inputValue(), saved);

  await visit("/jobs/7/sollicitatie?tab=plan");
  const story = page.locator("form[action*='/verhaal/']").first();
  let removals = 0;
  const removeURL = "**/verhaal/*/verwijderen";
  await page.route(removeURL, route => {
    removals++;
    return route.fulfill({ status: 204 });
  });
  const email = page.locator("#c-email");
  const original = await email.inputValue();
  await email.fill("wijziging@example.org");
  page.once("dialog", dismiss);
  await story.evaluate(form => form.requestSubmit());
  assert.equal(warnings.length, 3);
  assert.equal(await email.inputValue(), "wijziging@example.org");
  assert.equal(await story.getAttribute("aria-busy"), null);
  await email.fill(original);
  await Promise.all([
    page.waitForResponse(removeURL),
    story.evaluate(form => { form.requestSubmit(); form.requestSubmit(); }),
  ]);
  assert.equal(removals, 1);
  assert.equal(await story.getAttribute("aria-busy"), "true");
  await page.unroute(removeURL);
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
  let polls = 0;
  await page.route(second, async route => {
    const response = await route.fetch();
    const html = await response.text();
    const state = ++polls < 3 ? "running" : "error";
    const notice = state === "error" ? '<div data-document-notice><p id="doc-failed">Niet gelukt</p>' : "$&";
    await route.fulfill({response,body:html.replace(/data-document-state="[^"]*"/, 'data-document-state="'+state+'"').replace(/<div data-document-notice[^>]*>/, notice)});
  });
  await page.click("#job-2 h3 a");
  await page.locator('#job-drawer [data-document-state="running"]').waitFor();
  await page.evaluate(() => Object.defineProperty(document,"hidden",{configurable:true,value:true}));
  await page.waitForTimeout(4250);
  assert.equal(polls, 1);
  await page.evaluate(() => {
    delete document.hidden;
    const draft = document.createElement("textarea");
    draft.id = "drawer-draft";
    document.querySelector("#job-drawer [data-job-detail]").prepend(draft);
    draft.value = "Bewaar mij";
    draft.focus();
  });
  await page.locator('#job-drawer [data-document-state="error"]').waitFor({timeout:15000});
  assert.equal(polls, 3);
  await page.locator("#job-drawer #doc-failed").waitFor();
  assert.equal(await page.inputValue("#drawer-draft"), "Bewaar mij");
  assert(await page.locator("#drawer-draft").evaluate(el => el === document.activeElement));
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
  await checkContactTheme(page, visit);
  await checkRejectedDraft(page, visit);
  await checkParkedDraft(page, visit);
  await checkDraft(page, visit);
  await visit("/profile?tab=cv");
  await page.evaluate(() => {
    const chip = document.createElement("span");
    chip.className = "chip";
    chip.textContent = "a".repeat(200);
    document.querySelector("main").prepend(chip);
  });
  await page.setViewportSize({width:375,height:812});
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  await visit("/jobs");
  const y = (await page.locator(".vacancy-row").first().boundingBox()).y;
  assert(y < 300, "vacancy at " + y);
  const filters = page.locator(".filters-more");
  for (const expanded of ["true", "false"]) {
    await filters.click();
    assert.equal(await filters.getAttribute("aria-expanded"), expanded);
  }
  await filters.click();
  const slider = page.locator("#reach-minutes");
  assert.equal(await slider.count(), 1);
  {
    const original = page.url();
    await slider.press("ArrowRight");
    await page.locator("#apply-reach").waitFor();
    assert.equal(page.url(), original);
    assert(await slider.evaluate(el => el === document.activeElement));
    const action = page.locator("#job-filters .button.primary:visible");
    assert.equal(await action.getAttribute("id"), "apply-reach");
    await action.click();
    await page.waitForURL(url => url.searchParams.has("reis"));
    await page.locator('[form="reach-save"]:visible').waitFor();
    assert.equal(await action.getAttribute("form"), "reach-save");
  }
  await visit("/jobs?met=&reis=60");
  await page.getByText("Kies een vervoermiddel om je reisbereik op te slaan.").waitFor();
  assert.equal(await page.locator("#reach-save, [form=reach-save]").count(), 0);
  await page.getByText("Terug naar mijn reisbereik").click();
  await page.waitForURL(url => !url.searchParams.has("reis"));
  await visit("/jobs/7");
  const positions = await page.locator("[data-detail-section]").evaluateAll(els => els.map(el => el.getBoundingClientRect().top));
  assert.deepEqual(positions, [...positions].sort((a,b) => a-b));
  await page.setViewportSize({width:1440,height:900});
  // A background response must not replace an in-progress edit.
  let seen = 0;
  const waitingURL = "**/profile?tab=cv";
  await page.route(waitingURL, async route => {
    const response = await route.fetch();
    const html = await response.text();
    const wait = '<div id="probe" data-auto-refresh="900">Bezig</div><textarea id="typing"></textarea>';
    await route.fulfill({response,body:++seen === 1 ? html.replace("</main>",wait+"</main>") : html});
  });
  await visit("/profile?tab=cv");
  await page.fill("#typing", "Eigen tekst");
  await page.locator("#probe[role=status]").waitFor();
  assert.equal(await page.inputValue("#typing"), "Eigen tekst");
  await page.unroute(waitingURL);
  await visit("/profile?tab=cv");
  const warnings = [];
  const decline = d => { warnings.push(d.message()); return d.dismiss(); };
  page.on("dialog", decline);
  await page.evaluate(() => {
    const parent = document.querySelector("[data-guard-typed]");
    const first = document.createElement("form");
    const second = document.createElement("form");
    first.innerHTML = '<input type="checkbox"><select><option>A</option><option>B</option></select>';
    parent.append(first, second);
    second.onsubmit = () => false;
    first.elements[0].checked = true;
    second.requestSubmit();
    first.reset();
    first.elements[1].selectedIndex = 1;
    second.requestSubmit();
  });
  page.off("dialog", decline);
  assert.equal(warnings.length, 2);
  assert(await page.evaluate(() => {
    if (!window.jobcraftSessionExpired()) return false; // only the select was edited
    document.querySelectorAll("form").forEach(f => f.reset());
    const draft = document.createElement("textarea");
    document.body.append(draft);
    draft.value = "Nog niet opgeslagen";
    return window.jobcraftSessionExpired() && draft.value === "Nog niet opgeslagen";
  }));
  await checkDrawer(page, visit);
  await visit("/jobs?status=new");
  await page.locator(".keys-card summary").click();
  await page.uncheck("#enable-keys");
  await page.locator(".keys-card summary").click();
  await page.keyboard.press("j");
  assert.equal(await page.locator(".vacancy-row.is-current").count(),0);
  await page.locator(".keys-card summary").click();
  await page.check("#enable-keys");
  await page.locator(".keys-card summary").click();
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
  const following = await rows.nth(3).getAttribute("id");
  const id = (await rows.nth(2).getAttribute("id")).slice(4);
  const [request] = await Promise.all([
    page.waitForRequest(r => r.url().endsWith("/status")),
    page.keyboard.press("x")
  ]);
  assert.equal(new URL(request.url()).pathname, "/jobs/" + id + "/status");
  assert.equal(new URLSearchParams(request.postData()).get("status"), "ignored");
  await page.waitForURL("**/*#job-*");
  await page.locator("#" + following + " h3 a:focus").waitFor();
  await visit("/jobs");
  await rows.first().locator(".vote-choice").first().click();
  await rows.first().locator(".vote-impact a").waitFor();
  await rows.first().locator(".vote-impact a").click();
  await page.locator(".vote-impact").filter({ hasText: "minstens 80" }).first().waitFor();
  await page.locator('.jobs-insights [role="status"]').filter({ hasText: "worden bijgewerkt" }).waitFor();

  const voted = page.locator('.vacancy-row:has(.vote-choice[value="clear"])').first();
  const votedId = await voted.getAttribute("id");
  await voted.locator("h3 a").click();
  await page.click('#detail-vote-up[value="clear"]');
  await page.locator('#job-drawer [data-job-vote="0"]').waitFor();
  assert.equal(await page.locator("#" + votedId + " .vote-impact").count(), 0);
  // The vote reached the server but the browser lost the response.
  await page.route("**/vote", async route => {
    await route.fetch();
    await route.abort();
  }, {times: 1});
  await page.click("#detail-vote-down");
  await page.getByRole("button", {name: "Details opnieuw laden"}).click();
  await page.locator('#job-drawer [data-job-vote="-1"]').waitFor();
  await page.locator("#" + votedId + " .vote-impact").filter({hasText:"hoogstens 10"}).waitFor();
  const newScore = await page.locator("#detail-stamp .vacancy-score").textContent();
  assert.equal(await page.locator("#" + votedId + " .vacancy-score").textContent(), newScore);
  await page.keyboard.press("Escape");
  await page.locator("#job-drawer").waitFor({state:"hidden"});

  const undo = page.locator('.vote-choice[value="clear"]').first();
  await undo.click();
  await page.locator(".vote-impact").filter({hasText:"Stem gewist"}).first().waitFor();
  await page.reload();
  assert.equal(await page.locator('.vote-choice[value="clear"]').count(), 0);

  for (const width of [320, 901, 940, 980]) {
    await page.setViewportSize({width, height: 768});
    for (const tab of ["brief", "cv", "plan"]) await visit("/jobs/7/sollicitatie?tab=" + tab);
  }
  for (const [width, height] of [[375, 700], [390, 844], [768, 1024], [1024, 768], [1440, 900]]) {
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
      assert.match(await pay.locator("summary").innerText(), /6\.000/);
      await page.locator("#start-other summary").press("Enter");
      await page.locator('input[name="salary"]').last().evaluate(el => el.scrollIntoView({block: "center"}));
      assert.equal(await page.locator(".start-count").evaluate(el => getComputedStyle(el).position), "static");
      await visit("/jobs/7/sollicitatie?tab=brief");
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
  await checkWorkLines(page, visit);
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
  await visit("/jobs");
  const vote = rows.first().locator(".vote-choice").first();
  await page.evaluate(() => {
    const timeout = AbortSignal.timeout.bind(AbortSignal);
    AbortSignal.timeout = () => timeout(50);
    const fetch = window.fetch;
    window.fetch = (url, options) => {
      if (!String(url).endsWith("/vote")) return fetch(url, options);
      window.fetch = fetch;
      return new Promise((_, reject) => {
        options.signal.addEventListener("abort", () => reject(options.signal.reason));
      });
    };
  });
  await vote.click();
  await rows.first().locator(".row-alert").waitFor();
  assert(await vote.isEnabled());
  await page.route("**/vote", route => route.fulfill({ status: 401 }));
  await page.route("**/login?next=*", route => route.fulfill({ contentType: "text/html", body: "Login" }));
  await vote.click();
  await page.waitForURL("**/login?next=*");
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
    const baseURL = "http://127.0.0.1:" + Number(port);
    const {checkAdmin} = require("./browser_admin.cjs");
    await check(browser, baseURL, password);
    await checkAdmin(browser, baseURL, password);
  } finally {
    if (browser) await browser.close();
    if (server.exitCode === null) server.kill("SIGTERM");
    await exited;
    rmSync(dir, { recursive: true, force: true });
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
