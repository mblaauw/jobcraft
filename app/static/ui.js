// Small progressive enhancements shared by every page. Everything works without
// this file; it replaces the inline scripts and onchange attributes that used to
// live in the templates (which also keeps a strict Content-Security-Policy possible).
(function () {
  document.documentElement.classList.add("js");

  const jobsActions = document.querySelector(".jobs-links");
  const jobsFilters = document.getElementById("job-filters");
  if (jobsActions && jobsFilters) {
    const phone = matchMedia("(max-width: 640px)");
    const parent = jobsActions.parentElement;
    const note = document.querySelector(".jobs-results-note");
    const results = note.parentElement;
    const position = () => {
      jobsActions.classList.toggle("filters-group", phone.matches);
      (phone.matches ? jobsFilters : parent).append(jobsActions);
      note.classList.toggle("filters-group", phone.matches);
      (phone.matches ? jobsFilters : results).append(note);
    };
    phone.addEventListener("change", position);
    position();
  }
  document.addEventListener("reset", event => {
    const panel = event.target.closest("details.cv-edit");
    if (panel) {
      panel.open = false;
      panel.querySelector("summary").focus();
    }
  });
  if (location.hash && document.querySelector("[data-cv-saved]")) {
    const role = document.getElementById(location.hash.slice(1));
    if (role?.matches(".cv-role, #cv-summary")) {
      const note = document.querySelector("[data-cv-saved]");
      role.prepend(note);
      note.tabIndex = -1;
      note.focus();
    }
  }
  // Filters and selects that apply themselves: <form data-autosubmit>.
  // A control may sit outside its form (the sort beside the list), so listen on the page.
  document.addEventListener("change", (event) => {
    const target = event.target;
    const form = target.form;
    if (form && form.matches("form[data-autosubmit]") && target.matches("select, input[type=checkbox], input[type=radio]")) form.requestSubmit();
  });

  // What the server would refuse is held back by the browser, so nothing typed is lost:
  // data-lines or data-blocks ("min-max" lines, or blank-line separated paragraphs),
  // data-parts (longest "a | b | c" parts of each line, the first required) and
  // data-trimmed (minlength counts without the spaces around the text).
  const refusal = (field) => {
    const { blocks, lines, parts, trimmed } = field.dataset;
    const value = field.value;
    if (trimmed !== undefined && value && value.trim().length < field.minLength) {
      return `Gebruik minstens ${field.minLength} tekens. Nu: ${value.trim().length}.`;
    }
    const range = blocks || lines;
    if (!range) return "";
    const [min, max] = range.split("-").map(Number);
    const filled = value.split(blocks ? /\n\n/ : /\n/).filter((part) => part.trim());
    if (filled.length < min || filled.length > max) {
      const what = blocks ? "alinea's, met een lege regel ertussen" : "regels";
      const rule = min ? `Gebruik ${min} tot ${max} ${what}.` : `Gebruik hoogstens ${max} ${what}.`;
      return `${rule} Nu: ${filled.length}.`;
    }
    const limits = parts ? parts.split(",").map(Number) : [];
    for (const [index, line] of value.split("\n").entries()) {
      if (!line.trim()) continue;
      const found = line.split("|").map((part) => part.trim());
      if (limits.length && !found[0]) return `Regel ${index + 1}: begin met de naam, vóór de eerste |.`;
      const long = limits.findIndex((limit, at) => (found[at] || "").length > limit);
      if (long >= 0) return `Regel ${index + 1}: deel ${long + 1} mag hoogstens ${limits[long]} tekens zijn.`;
    }
    return "";
  };
  const checked = "[data-lines], [data-blocks], [data-trimmed]";
  const check = (field) => field.matches?.(checked) && field.setCustomValidity(refusal(field));
  document.querySelectorAll(checked).forEach(check);
  document.addEventListener("input", (event) => check(event.target));

  // A cv over 5 MB is refused by the server with a page that cannot say why; say it here.
  document.addEventListener("change", (event) => {
    const field = event.target;
    if (field.type !== "file") return;
    const big = [...field.files].some((file) => file.size > 5 * 1024 * 1024);
    field.setCustomValidity(big ? "Het bestand mag maximaal 5 MB zijn." : "");
    if (big) field.reportValidity();
  });

  // Sending one form must not throw away what was typed in another: <form data-carry="id">
  // takes the fields of that form along.
  document.addEventListener("submit", (event) => {
    const form = event.target;
    const source = form.dataset.carry && document.getElementById(form.dataset.carry);
    if (!source) return;
    form.querySelectorAll("input[data-carried]").forEach((input) => input.remove());
    new FormData(source).forEach((value, name) => {
      if (form.elements.namedItem(name)) return;
      const input = document.createElement("input");
      input.type = "hidden";
      input.name = name;
      input.value = value;
      input.dataset.carried = "";
      form.append(input);
    });
  });

  // Each part of the profile saves on its own and reloads the page: ask before that throws
  // away what was typed in another part. Before the handlers below, so a "no" leaves nothing busy.
  document.addEventListener("submit", (event) => {
    const form = event.target;
    const area = form.closest("[data-guard-typed]");
    if (!area) return;
    const typed = (other) => other.hasAttribute("data-unsaved") || [...other.elements].some((field) => {
      if (field.disabled || field.matches("button, [type=hidden], [type=submit]")) return false;
      if (field.matches("input[type=checkbox], input[type=radio]")) return field.checked !== field.defaultChecked;
      if (field.matches("select")) {
        const options = [...field.options];
        const fallback = !field.multiple && !options.some(o => o.defaultSelected);
        return options.some((o, i) => o.selected !== (o.defaultSelected || (fallback && i === 0)));
      }
      return field.matches("textarea,input") && field.value !== field.defaultValue;
    });
    const lost = [...area.querySelectorAll("form")].some((other) => other !== form && typed(other));
    if (lost && !window.confirm("Je hebt in een ander deel van deze pagina iets gewijzigd dat nog niet is opgeslagen. Dat gaat verloren. Wil je toch doorgaan?")) {
      event.preventDefault();
      event.stopImmediatePropagation();
    }
  }, true);

  // Prevent double posts and show that a change is being saved.
  const announcement = document.getElementById("jobs-action-status");
  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (!form.matches("[data-pending-form]") || event.defaultPrevented) return;
    if (form.getAttribute("aria-busy") === "true") {
      event.preventDefault();
      return;
    }
    const draft = form.dataset.protectDraft && document.getElementById(form.dataset.protectDraft);
    if (draft) {
      const dirty = [...draft.querySelectorAll("textarea, input:not([type=hidden])")]
        .some(field => field.matches("[type=checkbox],[type=radio]") ? field.checked !== field.defaultChecked : field.value !== field.defaultValue);
      if (dirty && !window.confirm("Je tekstwijzigingen zijn nog niet opgeslagen. Wil je ze weggooien en verdergaan met de opgeslagen tekst?")) {
        event.preventDefault();
        draft.closest("details").open = true;
        return;
      }
    }
    // Don't disable named controls: their values must still reach the server.
    form.setAttribute("aria-busy", "true");
    if (event.submitter) event.submitter.classList.add("is-saving");
    if (announcement) {
      announcement.textContent = "Wijziging wordt opgeslagen…";
      announcement.classList.remove("visually-hidden");
    }
  });
  window.addEventListener("pageshow", () => {
    document.querySelectorAll('[data-pending-form][aria-busy="true"]').forEach((form) => form.removeAttribute("aria-busy"));
    document.querySelectorAll(".is-saving").forEach((button) => button.classList.remove("is-saving"));
    if (announcement) {
      announcement.textContent = "";
      announcement.classList.add("visually-hidden");
    }
  });

  // Under a path prefix the proxy rewrites links in pages, but not addresses in JSON.
  const appRoot = new URL(document.querySelector('link[href*="static/app.css"]').href).pathname.split("static/")[0];

  // Every background request is bounded, including reads of the response body.
  window.jobcraftFetch = async (url, options = {}) => {
    const timeout = AbortSignal.timeout(15000);
    const signal = options.signal ? AbortSignal.any([options.signal, timeout]) : timeout;
    const response = await fetch(url, { ...options, signal });
    if (response.status === 401 || (response.redirected && new URL(response.url).pathname.endsWith("/login"))) {
      if (!window.jobcraftSessionExpired?.()) location.assign(appRoot + "login?next=" + encodeURIComponent(location.pathname + location.search));
      throw new Error("signed out");
    }
    return response;
  };

  function pollLater(check, delay) {
    window.setTimeout(() => {
      if (document.hidden) document.addEventListener("visibilitychange", check, { once: true });
      else check();
    }, delay);
  }

  // Parts that improve once the AI is done (a tidy vacancy text, an assessment) carry
  // data-swap and a hidden link to their own address; swap the ready version in place.
  // The job drawer calls this again after it renders a vacancy.
  function watchSwaps() {
    document.querySelectorAll("[data-swap]:not([data-swap-watched])").forEach((part) => {
      part.setAttribute("data-swap-watched", "");
      const detail = part.closest("[data-job-detail]");
      let tries = 0;
      // Counted from when the work was asked for, so a reload does not start the wait over.
      const asked = Date.parse(part.querySelector("[data-elapsed]")?.dataset.elapsed ?? "");
      const started = Number.isNaN(asked) ? Date.now() : asked;
      const check = async () => {
        if (!part.isConnected) return;
        const slow = part.querySelector("[data-swap-slow]");
        if (slow && slow.hidden && Date.now() - started > 60000) {
          // A minute without a result: say so instead of promising it still comes.
          part.querySelectorAll("[data-swap-wait]").forEach((line) => { line.hidden = true; });
          part.querySelector(".work-dot")?.classList.add("is-still");
          slow.hidden = false;
        }
        if (tries++ > 40) return;
        try {
          const response = await window.jobcraftFetch(part.querySelector("[data-swap-link]").href, { cache: "no-store" });
          if (response.ok) {
            const page = new DOMParser().parseFromString(await response.text(), "text/html");
            // The drawer can close or move to another job during either await.
            if (!part.isConnected || (detail && !detail.contains(part))) return;
            const next = page.getElementById(part.id);
            const assessment = part.dataset.assessmentJob;
            const sameJob = !assessment || (assessment === detail?.dataset.jobId && assessment === next?.dataset.assessmentJob);
            if (next && sameJob && !next.hasAttribute("data-swap")) {
              part.replaceWith(next);
              if (assessment) {
                const stamp = page.querySelector("template[data-swap-also]")?.content.querySelector("#detail-stamp");
                if (stamp) detail.querySelector("#detail-stamp")?.replaceWith(stamp);
              }
              return;
            }
          }
        } catch (error) { /* What is on screen stays readable. */ }
        pollLater(check, Math.min(30000, 3000 * 1.4 ** tries));
      };
      pollLater(check, 3000);
    });
  }
  window.jobcraftWatchSwaps = watchSwaps;
  watchSwaps();

  // Work in the background: visible on every page, announced when it is done.
  const strips = document.querySelectorAll("[data-work-strip]");
  function dismissButton() {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "button small";
    button.textContent = "Meldingen verbergen";
    button.addEventListener("click", () => strips.forEach(strip => { strip.hidden = true; }));
    return button;
  }
  strips.forEach(strip => { if (strip.childElementCount) strip.append(dismissButton()); });
  if (strips.length && document.querySelector("[data-work-running]")) {
    let interval = 8000;
    const poll = async () => {
      if ([...strips].every(strip => strip.hidden)) return;
      try {
        const response = await window.jobcraftFetch(appRoot + "api/werk");
        if (response.ok) {
          const work = await response.json();
          strips.forEach((strip) => {
            const items = [...work.running.map((item) => [item, true]), ...work.done.map((item) => [item, false])];
            const links = items.map(([item, running]) => {
              const link = document.createElement("a");
              link.className = "work-item " + (running ? "is-running" : item.failed ? "is-failed" : "is-done");
              link.href = appRoot + item.href.slice(1);
              const text = document.createElement("span");
              const strong = document.createElement("strong");
              strong.textContent = item.what;
              const title = document.createElement("span");
              title.className = "work-for";
              title.textContent = item.title;
              text.append(strong, " " + item.verb, title);
              if (running) {
                const dot = document.createElement("span");
                dot.className = "work-dot";
                link.append(dot);
              }
              link.append(text);
              return link;
            });
            const previous = [...strip.querySelectorAll("a")];
            if (previous.length === links.length && previous.every((link, i) =>
              link.textContent === links[i].textContent && link.href === links[i].href)) return;
            strip.replaceChildren(...links);
            if (links.length) strip.append(dismissButton());
          });
          if (!work.running.length) return;
        }
      } catch (error) { /* Try again at the next tick. */ }
      interval = Math.min(30000, interval * 1.5);
      pollLater(poll, interval);
    };
    pollLater(poll, interval);
  }

  // Old links into the profile point at parts that now live on another tab.
  if (document.querySelector("[data-profile-tabs]") && location.hash.length > 1 && !document.getElementById(location.hash.slice(1))) {
    const tab = { "#versies": "versies", "#positie": "positie", "#reisbereik": "zoek", "#voorkeuren": "zoek", "#overzicht": "cv" }[location.hash] || "notities";
    if (new URLSearchParams(location.search).get("tab") !== tab) location.replace(document.querySelector("[data-profile-tabs] a").pathname + "?tab=" + tab + location.hash);
  }

  // Text boxes that grow with what is in them, up to most of the screen.
  const grow = (box) => {
    box.style.height = "auto";
    box.style.height = Math.min(box.scrollHeight + 2, window.innerHeight * 0.75) + "px";
  };
  document.querySelectorAll("textarea[data-autogrow]").forEach((box) => {
    box.addEventListener("input", () => grow(box));
    const details = box.closest("details");
    if (details) details.addEventListener("toggle", () => { if (details.open) grow(box); });
    if (box.offsetParent) grow(box);
  });

  // Profile editor: live character and line count.
  const editor = document.getElementById("profile-editor");
  const stats = document.getElementById("editor-stats");
  if (editor && stats) {
    const update = () => {
      const lines = editor.value ? editor.value.split("\n").length : 0;
      stats.textContent = `${editor.value.length} tekens · ${lines} regels`;
    };
    editor.addEventListener("input", update);
    update();
  }

  // Copy buttons: <button data-copy="#target">.
  document.querySelectorAll("[data-copy]").forEach((button) => {
    button.hidden = false;
    button.addEventListener("click", async () => {
      const target = document.querySelector(button.dataset.copy);
      if (!target) return;
      try {
        await navigator.clipboard.writeText(target.textContent.trim());
        button.textContent = "Gekopieerd";
      } catch (_) {
        button.textContent = "Kopiëren lukte niet";
      }
    });
  });

  // Live refresh for long-running tasks: instead of <meta http-equiv="refresh">
  // we poll the current page once and reload when nothing on it is running any more.
  const waiting = document.querySelector("[data-auto-refresh]");
  const touched = new WeakSet();
  document.addEventListener("input", event => touched.add(event.target));
  if (waiting) {
    let interval = parseInt(waiting.dataset.autoRefresh, 10) || 4000;
    const url = window.location.href;
    async function check() {
      try {
        const response = await window.jobcraftFetch(url, { cache: "no-store" });
        if (!response.ok) throw new Error("unavailable");
        const next = new DOMParser().parseFromString(await response.text(), "text/html");
        const fresh = next.querySelector("[data-auto-refresh]");
        if (!fresh) {
          const editing = Array.from(document.querySelectorAll("textarea, input:not([type=hidden]), select"))
            .some(field => {
              if (field.matches("select")) return touched.has(field) || ([...field.options].some(o => o.selected !== o.defaultSelected) &&
                [...field.options].some(o => o.defaultSelected));
              if (field.matches("[type=checkbox],[type=radio]")) return field.checked !== field.defaultChecked;
              return field.value !== field.defaultValue;
            });
          if (editing || window.jobcraftStudioDirty?.() || document.querySelector("form[aria-busy=true]")) {
            waiting.removeAttribute("data-auto-refresh");
            waiting.setAttribute("role", "status");
            const message = document.createElement("p");
            message.textContent = "De taak is afgerond. Sla je wijzigingen op en vernieuw de pagina om het resultaat te zien.";
            if (waiting.querySelector("input,textarea,select,form")) waiting.prepend(message);
            else waiting.replaceChildren(message);
            return;
          }
          window.location.reload();
          return;
        }
        // Still running: bring over what moved (the step the work is on), not the clock.
        const parts = fresh.querySelectorAll("[data-wait-sync]");
        waiting.querySelectorAll("[data-wait-sync]").forEach((part, index) => {
          if (parts[index] && parts[index].innerHTML !== part.innerHTML) part.innerHTML = parts[index].innerHTML;
        });
      } catch (_) {
        // Keep trying; a transient failure should not stop the wait.
      }
      interval = Math.min(30000, interval * 1.5);
      pollLater(check, interval);
    }
    pollLater(check, interval);
  }

  // How long running work has been going, so a wait never looks like a hang.
  // Also started by the job drawer, whose waits arrive after the page has loaded.
  let clockTimer = null;
  function startClocks() {
    if (clockTimer || !document.querySelector("[data-elapsed]")) return;
    const opened = Date.now();
    const tick = () => {
      document.querySelectorAll("[data-elapsed]").forEach((clock) => {
        const since = Date.parse(clock.dataset.elapsed);
        const seconds = Math.max(0, Math.round((Date.now() - (Number.isNaN(since) ? opened : since)) / 1000));
        const minutes = Math.floor(seconds / 60);
        clock.textContent = "Bezig: " + (minutes ? minutes + " min " : "") + (seconds % 60) + " s.";
      });
    };
    tick();
    clockTimer = window.setInterval(tick, 1000);
  }
  window.jobcraftStartClocks = startClocks;
  startClocks();

  // Apply the saved theme without discarding changes elsewhere on Account.
  const themeSelect = document.getElementById("theme-select");
  if (themeSelect) {
    themeSelect.addEventListener("change", () => {
      const value = themeSelect.value;
      if (value === "system") {
        document.cookie = "theme=; path=/; max-age=0; SameSite=Lax";
      } else {
        document.cookie = "theme=" + encodeURIComponent(value) + "; path=/; max-age=31536000; SameSite=Lax";
      }
      if (value === "system") delete document.documentElement.dataset.theme;
      else document.documentElement.dataset.theme = value;
      for (const option of themeSelect.options) option.defaultSelected = option.value === value;
    });
  }

  // Bronnen: type to find a source; an administrator can show only the ones with a problem.
  const sourceFilter = document.querySelector("[data-source-filter]");
  if (sourceFilter) {
    sourceFilter.hidden = false;
    const list = sourceFilter.parentElement.querySelector(".source-list");
    const rows = Array.from(list.querySelectorAll(".source-row[data-source-name]"));
    const search = sourceFilter.querySelector("input[type=search]");
    const troubleOnly = sourceFilter.querySelector("[data-source-trouble-only]");
    const none = sourceFilter.parentElement.querySelector("[data-source-none]");
    const count = sourceFilter.parentElement.querySelector("[data-source-count]");
    const total = count ? count.textContent : "";
    const apply = () => {
      const words = search.value.trim().toLowerCase();
      const narrowed = Boolean(words) || Boolean(troubleOnly && troubleOnly.checked);
      let shown = 0;
      rows.forEach((row) => {
        const match = row.dataset.sourceName.includes(words) && (!troubleOnly || !troubleOnly.checked || row.hasAttribute("data-source-trouble"));
        row.hidden = !match;
        if (match) shown += 1;
      });
      if (none) none.hidden = shown > 0;
      // The line above the list says what the list shows now.
      if (count) count.textContent = narrowed ? shown + " van " + rows.length + " bronnen" : total;
    };
    search.addEventListener("input", apply);
    if (troubleOnly) troubleOnly.addEventListener("change", apply);
    // Carry a filter only across its own form redirect, never across sign-ins.
    const key = "jobcraft-source-search";
    const scope = sourceFilter.dataset.sourceFilter;
    try {
      const previous = sessionStorage.getItem(key);
      sessionStorage.removeItem(key);
      if (previous && scope) {
        const saved = JSON.parse(previous);
        if (saved?.scope === scope) {
          search.value = saved.text;
          apply();
        }
      }
    } catch (_error) { /* unavailable storage or a plain string from an old tab */ }
    list.addEventListener("submit", () => {
      if (!scope || !search.value) return;
      try {
        sessionStorage.setItem(key, JSON.stringify({ scope, text: search.value }));
      } catch (_error) { /* the filter starts empty when storage is disabled */ }
    });
  }

  // Menus that open in place (the phone's "Meer"): close on a tap elsewhere or on Escape.
  const menus = () => document.querySelectorAll("details[data-menu]");
  {
    document.addEventListener("click", (event) => {
      menus().forEach((menu) => { if (menu.open && !menu.contains(event.target)) menu.open = false; });
    });
    document.addEventListener("keydown", (event) => {
      if (event.key !== "Escape") return;
      menus().forEach((menu) => {
        if (!menu.open) return;
        menu.open = false;
        menu.querySelector("summary").focus();
      });
    });
  }
})();

// Reveal the selected tab without moving the page or changing keyboard focus.
document.querySelectorAll(".status-tabs, .studio-tabs").forEach((tabs) => {
  const active = tabs.querySelector('[aria-current="page"]');
  if (!active) return;
  const parent = tabs.getBoundingClientRect();
  const link = active.getBoundingClientRect();
  if (link.right > parent.right || link.left < parent.left) {
    tabs.scrollLeft += link.left - parent.left - (parent.width - link.width) / 2;
  }
});
