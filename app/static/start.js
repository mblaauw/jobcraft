// Quick choices: keep the job count in step with what is tapped. The form works without this.
(function () {
  const form = document.getElementById("start-choices");
  const count = document.getElementById("start-count");
  const note = document.getElementById("choice-place-note");
  if (!form || !count) return;
  // Under a path prefix the proxy rewrites links in pages, but not addresses in scripts.
  const appRoot = new URL(document.querySelector('link[href*="static/app.css"]').href).pathname.split("static/")[0];
  let timer = null;
  let latest = 0;
  let active = false;
  let queued = 0;

  async function refresh(ticket) {
    if (active) {
      queued = ticket;
      return;
    }
    active = true;
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 10000);
    try {
      const response = await window.jobcraftFetch(appRoot + "start/keuzes/teller", {
        method: "POST",
        signal: controller.signal,
        body: new URLSearchParams(new FormData(form)),
      });
      if (!response.ok) throw new Error("count unavailable");
      const data = await response.json();
      if (ticket !== latest) return;
      if (!Number.isInteger(data.count)) throw new Error("invalid count");
      count.textContent = data.count;
      const noun = document.getElementById("start-count-noun");
      if (noun) noun.textContent = data.count === 1 ? "vacature kan passen" : "vacatures kunnen passen";
      const typed = form.elements.place ? form.elements.place.value.trim() : "";
      if (note) note.textContent = typed && !data.place_known ? "Kies een plaats uit de lijst, dan rekenen we reistijden uit." : "";
    } catch (_) {
      if (ticket !== latest) return;
      count.textContent = "Onbekend hoeveel";
      if (note) note.textContent = "Tellen lukt nu niet. Je kunt je keuzes wel opslaan.";
    } finally {
      window.clearTimeout(timeout);
      active = false;
      const next = queued;
      queued = 0;
      if (next && next === latest) refresh(next);
    }
  }

  function later() {
    const salary = form.elements.salary?.value;
    const pay = document.getElementById("salary-summary");
    const travel = document.getElementById("travel-summary");
    if (pay) pay.textContent = salary ? "· vanaf € " + (Number(salary) ? Number(salary).toLocaleString("nl-NL") : salary) : "";
    if (travel && form.elements.minutes) travel.textContent = Number(form.elements.minutes.value) ? form.elements.minutes.value + " min" : "Alle reistijden";
    window.clearTimeout(timer);
    count.textContent = "…";
    timer = window.setTimeout(refresh, 350, ++latest);
  }

  form.addEventListener("change", later);
  form.addEventListener("input", later);
})();
