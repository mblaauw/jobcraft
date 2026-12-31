// The synthetic administrator has a separate browser context from the seeker.
const assert = require("node:assert/strict");

async function checkAdmin(browser, baseURL, password) {
  const page = await browser.newPage({ baseURL });
  page.setDefaultTimeout(5000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.route("**/*", route => new URL(route.request().url()).origin === baseURL ?
    route.continue() : route.abort());
  async function visit(path) {
    const response = await page.goto(path);
    assert.equal(response.status(), 200, path);
    await page.evaluate(() => document.fonts.ready);
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), "overflow on " + path);
  }
  try {
    await visit("/login");
    await page.fill("#username", "fixtureadmin");
    await page.fill("#password", password);
    await Promise.all([page.waitForURL(url => url.pathname !== "/login"), page.press("#password", "Enter")]);
    for (const [width, height] of [[1440, 900], [375, 812]]) {
      await page.setViewportSize({ width, height });
      for (const tab of ["modellen", "gebruik", "logboek"]) {
        await visit("/admin/ai?tab=" + tab);
        const selected = page.locator('.status-tabs [aria-current="page"]');
        assert.equal((await selected.innerText()).toLowerCase(), tab);
        if (width === 1440) {
          assert(await page.evaluate(() => document.documentElement.scrollHeight <= innerHeight * 2), tab);
        }
        if (tab === "modellen") {
          await page.locator(".route-group summary").last().click();
          await page.evaluate(() => window.scrollTo(0, document.documentElement.scrollHeight));
          const save = await page.locator(".model-save button").boundingBox();
          assert(save.y >= 0 && save.y + save.height <= height, "save outside viewport");
        }
      }
      await visit("/users");
      assert.equal(await page.locator("#new-password").getAttribute("type"), "password");
      const menu = page.locator(".row-menu").first();
      const row = page.locator(".table tbody tr").first();
      const trigger = menu.locator("summary");
      const before = (await row.boundingBox()).height;
      await trigger.click();
      await menu.locator(".row-menu-pop").waitFor();
      assert.equal((await row.boundingBox()).height, before);
      await page.keyboard.press("Escape");
      assert(!(await menu.evaluate(element => element.open)));
      assert(await trigger.evaluate(element => element === document.activeElement));
      await trigger.click();
      await page.click("h1");
      assert(!(await menu.evaluate(element => element.open)));
      await visit("/admin");
      if (width === 375) {
        assert(await page.locator("main .panel a").evaluateAll(links =>
          links.length > 0 && links.every(link => link.getBoundingClientRect().height >= 44)));
      }
    }
    // A personal search must not follow someone else into the same browser tab.
    await visit("/sources");
    await page.fill("#source-search", "voorbeeldzoekterm");
    await Promise.all([
      page.waitForURL(url => url.pathname === "/login"),
      page.locator('form[action="/logout"]').first().evaluate(form => form.requestSubmit())
    ]);
    await page.fill("#username", "fixture");
    await page.fill("#password", password);
    await Promise.all([page.waitForURL(url => url.pathname !== "/login"), page.press("#password", "Enter")]);
    await visit("/sources");
    assert.equal(await page.inputValue("#source-search"), "");
    const first = page.locator(".source-row[data-source-name]").first();
    const name = await first.getAttribute("data-source-name");
    await page.fill("#source-search", name);
    await Promise.all([page.waitForNavigation(), first.locator("form button").first().click()]);
    assert.equal(await page.inputValue("#source-search"), name);
    assert.deepEqual(errors, []);
  } finally {
    await page.close();
  }
}

module.exports = { checkAdmin };
