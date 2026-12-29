// Jobs list: follow a running assessment round without reloading the page.
// Pending-form handling lives in ui.js.
(function () {
  const more = document.querySelector(".filters-more");
  if (more) {
    const form = more.closest("form");
    const toggle = () => {
      const open = !form.classList.contains("filters-fold");
      more.setAttribute("aria-expanded", String(open));
      more.querySelector("[data-label]").textContent = open ? "Sluiten" : "Filters";
    };
    more.hidden = false;
    toggle();
    more.addEventListener("click", () => {
      form.classList.toggle("filters-fold");
      toggle();
    });
  }
})();

// Reach slider: counts for every stop come with the page, so sliding answers at once;
// apply explicitly so using the arrow keys never navigates.
(function () {
  const slider = document.getElementById("reach-minutes");
  if (!slider) return;
  const counts = JSON.parse(slider.dataset.reachCounts || "{}");
  const count = document.querySelector("[data-reach-count]");
  const output = document.querySelector("[data-reach-minutes]");
  const hint = document.querySelector("[data-reach-hint]");
  const number = new Intl.NumberFormat("nl-NL");

  function show() {
    const minutes = Number(slider.value);
    output.textContent = minutes ? minutes + " min" : "Alle reistijden";
    slider.setAttribute("aria-valuetext", minutes ? minutes + " minuten" : "Alle reistijden");
    if (counts[minutes] !== undefined) {
      count.parentElement.hidden = false;
      count.textContent = number.format(counts[minutes]);
      document.querySelector("[data-reach-noun]").textContent = counts[minutes] === 1 ? "vacature" : "vacatures";
    }
    if (!minutes) {
      hint.textContent = "Alle reistijden. Schuif naar rechts om een maximum te kiezen.";
      return;
    }
    const next = minutes + 15;
    if (counts[next] === undefined) {
      hint.textContent = "Dit is de ruimste stand.";
      return;
    }
    const gain = counts[next] - counts[minutes];
    hint.textContent = gain <= 0
      ? "Met 15 minuten meer komen er geen vacatures bij."
      : "Met 15 minuten meer " + (gain === 1 ? "komt er 1 vacature" : "komen er " + number.format(gain) + " vacatures") + " bij.";
  }

  slider.addEventListener("input", show);
  slider.addEventListener("input", () => {
    const apply = document.getElementById("apply-reach");
    apply.hidden = false;
    apply.classList.add("primary");
    slider.form.querySelector(".filters-submit").classList.remove("primary");
    const saved = document.querySelector('[form="reach-save"]');
    if (saved) {
      saved.hidden = true;
      saved.classList.remove("primary");
    }
  });
})();

(function () {
  const listURL = window.location.href;
  const progress = document.getElementById("jobs-progress");
  if (!progress || progress.dataset.matchRunning !== "true") return;

  // While a round runs, ask only whether it still does: slower as it lasts, and not at all
  // from a tab nobody looks at. The list itself is loaded once, when the round is over.
  let wait = 4000;

  function later() {
    if (document.hidden) {
      document.addEventListener("visibilitychange", later, { once: true });
      return;
    }
    window.setTimeout(checkProgress, wait);
    wait = Math.min(wait * 1.5, 30000);
  }

  async function checkProgress() {
    if (document.hidden) return later();
    try {
      const sheet = document.querySelector('link[href*="static/app.css"]');
      const appRoot = sheet ? new URL(sheet.href).pathname.split("static/")[0] : "/";
      const state = await window.jobcraftFetch(appRoot + "api/beoordeling", { cache: "no-store", headers: { Accept: "application/json" } });
      if (!state.ok) throw new Error("status unavailable");
      if ((await state.json()).running) {
        later();
        return;
      }
      // Same URL retains all filters and also works behind a path-prefix proxy.
      const response = await window.jobcraftFetch(listURL, { cache: "no-store" });
      if (!response.ok) throw new Error("status unavailable");
      const next = new DOMParser().parseFromString(await response.text(), "text/html");
      const nextProgress = next.getElementById("jobs-progress");
      if (!nextProgress) throw new Error("status unavailable");
      if (nextProgress.dataset.matchRunning === "true") {
        later();
        return;
      }
      progress.dataset.matchRunning = "false";
      if (nextProgress.textContent.trim()) {
        progress.replaceChildren(...Array.from(nextProgress.childNodes));
      } else {
        const banner = document.createElement("div");
        banner.className = "banner ok";
        banner.append("De beoordeling is klaar. ");
        const link = document.createElement("a");
        link.href = listURL;
        link.textContent = "Toon de nieuwe volgorde";
        banner.append(link);
        progress.replaceChildren(banner);
      }
      const current = document.querySelector(".jobs-matching");
      const fresh = next.querySelector(".jobs-matching");
      if (current && fresh) current.replaceWith(fresh);
    } catch (_) {
      const note = document.createElement("p");
      note.className = "muted small";
      note.textContent = "De voortgang kan niet automatisch worden gevolgd. Vernieuw de pagina om het resultaat te zien.";
      progress.append(note);
    }
  }
  later();
})();

// Keys for going through many vacancies without the mouse: j and k move, Enter opens,
// s saves, x sets aside, / searches. Never while typing, and never under the open drawer.
(function () {
  const rows = () => Array.from(document.querySelectorAll(".vacancy-list .vacancy-row"));
  if (!rows().length) return;
  let current = -1;
  const keys = document.getElementById("enable-keys");
  try { keys.checked = localStorage.getItem("jobcraft-keys") !== "off"; } catch {}
  keys.addEventListener("change", () => {
    try { localStorage.setItem("jobcraft-keys", keys.checked ? "on" : "off"); } catch {}
  });
  const resume = new URLSearchParams(location.hash.slice(1));
  if (resume.has("triage")) {
    const next = rows().findIndex(row => row.id === resume.get("triage"));
    const at = next >= 0 ? next : Number(resume.get("at")) || 0;
    const target = rows()[Math.min(at, rows().length - 1)] || rows()[0];
    // Wait for native fragment scrolling and focus restoration to finish.
    window.addEventListener("pageshow", () => requestAnimationFrame(() => select(rows().indexOf(target))), { once: true });
    const message = document.createElement("p");
    message.setAttribute("role", "status");
    message.className = "small";
    message.textContent = "Vorige vacature bijgewerkt.";
    target.querySelector(".vacancy-main").append(message);
    history.replaceState(null, "", "#" + target.id);
  }

  document.addEventListener("focusin", (event) => {
    const all = rows();
    current = all.indexOf(event.target.closest(".vacancy-row"));
    all.forEach((row, at) => row.classList.toggle("is-current", at === current));
  });

  function select(index) {
    const all = rows();
    if (!all.length) return;
    current = Math.max(0, Math.min(all.length - 1, index));
    all.forEach((row, at) => row.classList.toggle("is-current", at === current));
    const row = all[current];
    row.scrollIntoView({ block: "nearest" });
    // Move focus with the highlight, so Tab continues from this vacancy.
    row.querySelector("[data-job-link]:not(.vacancy-score)")?.focus({ preventScroll: true });
  }

  document.addEventListener("keydown", (event) => {
    if (!keys.checked || event.defaultPrevented || event.metaKey || event.ctrlKey || event.altKey) return;
    if (document.querySelector("dialog[open]")) return;
    const target = event.target;
    if (target.closest("input, textarea, select, [contenteditable], details[data-menu]")) return;
    const key = event.key;
    if (key === "/") {
      const search = document.getElementById("job-search");
      if (search && search.offsetParent) {
        event.preventDefault();
        search.focus();
        search.select();
      }
      return;
    }
    if (key === "j" || key === "k") {
      event.preventDefault();
      // Start from the row that has focus, when the person tabbed into the list.
      const focused = rows().indexOf(target.closest(".vacancy-row"));
      if (focused >= 0) current = focused;
      select(current + (key === "j" ? 1 : -1));
      return;
    }
    const row = target.closest(".vacancy-row");
    if (!row || !rows().includes(row) || event.repeat) return;
    if (key === "s" || key === "x") {
      const button = row.querySelectorAll(".vacancy-save button")[key === "s" ? 0 : 1];
      if (button && !button.disabled) {
        event.preventDefault();
        const field = button.form.elements.namedItem("next");
        const at = rows().indexOf(row);
        const next = rows()[at + 1] || rows()[at - 1] || row;
        field.value = field.value.split("#")[0] + "#triage=" + next.id + "&at=" + at;
        button.click();
      }
    }
  });
})();
