// Do not persist private drafts. Leave the form in place while the user copies it.
(() => {
  const expiry = Date.parse(document.currentScript.dataset.sessionExpires);
  if (!Number.isFinite(expiry)) return;
  const warning = 5 * 60 * 1000;
  let timer, banner;
  let expired = false;

  function show(message) {
    if (!banner) {
      banner = document.createElement("aside");
      banner.className = "banner warn";
      banner.setAttribute("role", "alert");
      banner.style.cssText = "position:fixed;inset:1rem 1rem auto;max-width:40rem;margin:auto;z-index:1000";
      document.body.append(banner);
    }
    const text = document.createElement("span");
    text.textContent = message;
    const dismiss = document.createElement("button");
    dismiss.className = "button small";
    dismiss.type = "button";
    dismiss.textContent = "Sluiten";
    dismiss.onclick = () => { banner.remove(); banner = null; };
    banner.replaceChildren(text, dismiss);
  }

  function ended() {
    expired = true;
    clearTimeout(timer);
    show("Je sessie is verlopen. Je wijzigingen zijn niet opgeslagen. Kopieer je tekst en laad de pagina opnieuw om in te loggen.");
  }

  function check() {
    clearTimeout(timer);
    const left = expiry - Date.now();
    if (expired || left <= 0) return ended();
    if (left <= warning) {
      show("Je sessie verloopt binnen vijf minuten. Sla je wijzigingen nu op of kopieer je tekst.");
      timer = setTimeout(ended, left);
    } else {
      timer = setTimeout(check, left - warning);
    }
  }

  // Background requests may report an early sign-out (for example on another device).
  window.jobcraftSessionExpired = () => {
    const fields = document.querySelectorAll("textarea, input, select, [contenteditable=true]");
    const dirty = [...fields].some(field => {
      if (field.isContentEditable) return true;
      if (field.disabled || field.matches("input[type=hidden],input[type=submit],input[type=button]")) return false;
      if (field.matches("input[type=radio],input[type=checkbox]")) return field.checked !== field.defaultChecked;
      if (field.matches("select")) {
        const options = [...field.options];
        const fallback = !field.multiple && !options.some(o => o.defaultSelected);
        return options.some((o, i) => o.selected !== (o.defaultSelected || (fallback && i === 0)));
      }
      if (field.matches("input[type=range]")) return false;
      return field.value !== field.defaultValue;
    });
    if (!dirty && !document.querySelector("form[data-unsaved]") && !window.jobcraftStudioDirty?.()) return false;
    ended();
    return true;
  };

  document.addEventListener("submit", event => {
    if (event.target.method !== "post" || (!expired && Date.now() < expiry)) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    ended();
  }, true);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) check(); });
  window.addEventListener("pageshow", check);
  check();
})();
