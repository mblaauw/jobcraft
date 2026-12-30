// Keep drafts in this page alone. Changing tabs detaches the panel with its
// actual controls, so text never enters URLs, browser storage or a draft API.
(function () {
  const tabs = document.querySelector(".studio-tabs");
  let panel = document.querySelector("[data-studio-panel]");
  if (!tabs || !panel) return;

  const error = document.getElementById("studio-tab-error");
  const active = () => panel.dataset.studioPanel;
  const panes = new Map([[active(), { panel, title: document.title }]]);
  const changed = pane => !!pane.querySelector("input[name=review_contact]") || [...pane.querySelectorAll("textarea, input:not([type=hidden])")].some(
    field => field.matches("[type=radio],[type=checkbox]") ?
      field.checked !== field.defaultChecked : field.value !== field.defaultValue
  );

  // A parked tab is detached, so page-wide session and reload guards cannot inspect it.
  window.jobcraftStudioDirty = () => [...panes.values()].some(entry => changed(entry.panel));

  // An unrelated save navigates away from the whole workbench.
  document.addEventListener("submit", event => {
    const contact = panel.querySelector("#contact-form");
    const losingContact = contact && contact !== event.target &&
      event.target.dataset.carry !== contact.id && changed(contact);
    if ((losingContact || [...panes.values()].some(entry => entry.panel !== panel && changed(entry.panel))) &&
        !confirm("Je hebt elders in je sollicitatie wijzigingen die niet zijn opgeslagen. Wil je die weggooien en doorgaan?")) {
      event.preventDefault();
      event.stopImmediatePropagation();
    }
  }, true);

  const csrf = page => page.querySelector('meta[name=csrf-token]')?.content;
  let pending;
  async function activate(link, push) {
    pending?.abort();
    pending = null;
    error.hidden = true;
    const url = new URL(link.href);
    const tab = url.searchParams.get("tab");
    if (tab === active()) return;
    if (!panes.has(tab)) {
      const controller = new AbortController();
      pending = controller;
      try {
        const response = await window.jobcraftFetch(url, { signal: controller.signal, cache: "no-store" });
        if (!response.ok || response.redirected) throw new Error();
        const page = new DOMParser().parseFromString(await response.text(), "text/html");
        if (pending !== controller) return;
        const next = page.querySelector("[data-studio-panel]");
        if (next?.dataset.studioPanel !== tab || !csrf(page) || csrf(page) !== csrf(document)) {
          throw new Error();
        }
        panes.set(tab, { panel: next, title: page.title });
      } catch {
        if (pending === controller) {
          error.textContent = "Dit onderdeel kon niet laden. Bewaar eerst je wijzigingen en probeer het opnieuw.";
          error.hidden = false;
        }
        return;
      } finally {
        if (pending === controller) pending = null;
      }
    }
    const next = panes.get(tab);
    panel.replaceWith(next.panel);
    panel = next.panel;
    document.title = next.title;
    tabs.querySelector("[aria-current]")?.removeAttribute("aria-current");
    link.setAttribute("aria-current", "page");
    if (push) history.pushState({studio: tab}, "", url);
    link.focus();
    panel.querySelectorAll("[data-lines],[data-trimmed],[data-blocks]").forEach(
      field => field.dispatchEvent(new Event("input", { bubbles: true }))
    );
  }
  document.addEventListener("click", event => {
    const link = event.target.closest("a[href]");
    if (!link || event.button || event.ctrlKey || event.altKey || event.shiftKey || event.metaKey) return;
    if (panes.size === 1 && !changed(panel) && !pending) return; // Normal navigation until editing.
    if (link.hasAttribute("download") || link.target === "_blank") return;
    if (link.href.includes("#") && link.href.split("#")[0] === location.href.split("#")[0]) return;
    // A document revision is a separate page, even when its URL matches a tab.
    const tab = !link.hasAttribute("data-version-link") && [...tabs.querySelectorAll("a")].find(item => item.href === link.href);
    if (!tab) {
      if (window.jobcraftStudioDirty() &&
          !confirm("Je hebt nog wijzigingen die niet zijn opgeslagen. Wil je die weggooien en doorgaan?")) {
        event.preventDefault();
      }
      return;
    }
    event.preventDefault();
    if (!history.state?.studio) history.replaceState({studio: active()}, "");
    activate(tab, true);
  });
  window.addEventListener("popstate", event => {
    const link = [...tabs.querySelectorAll("a")].find(
      item => new URL(item.href).searchParams.get("tab") === event.state?.studio
    );
    if (link) activate(link, false);
  });

  document.addEventListener("toggle", event => {
    if (event.target.matches(".rail-edit")) {
      const download = panel.querySelector("#studio-pdf") || panel.querySelector("#studio-docx");
      download?.classList.toggle("primary", !event.target.open);
    }
  }, true);

  document.addEventListener("change", event => {
    if (!event.target.matches("[data-omit-role]")) return;
    const role = event.target.closest("fieldset");
    role.querySelectorAll(".field input, .field textarea").forEach(field => {
      field.disabled = event.target.checked;
    });
  });
  function countWords() {
    const letter = panel.querySelector("#e-text");
    if (!letter) return;
    const words = letter.value.match(/\S+/g)?.length || 0;
    panel.querySelector("#letter-count").textContent = words + (words === 1 ? " woord" : " woorden");
  }
  countWords();
  document.addEventListener("input", event => {
    if (event.target.id === "e-text") countWords();
  });
})();
