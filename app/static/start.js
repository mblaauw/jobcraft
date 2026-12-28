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

  async function refresh(ticket) {
    try {
      const response = await fetch(appRoot + "start/keuzes/teller", {
        method: "POST",
        body: new URLSearchParams(new FormData(form)),
      });
      if (!response.ok) throw new Error("count unavailable");
      const data = await response.json();
      if (ticket !== latest) return;
      if (!Number.isInteger(data.count)) throw new Error("invalid count");
      count.textContent = data.count;
      const typed = form.elements.place ? form.elements.place.value.trim() : "";
      if (note) note.textContent = typed && !data.place_known ? "Kies een plaats uit de lijst, dan rekenen we reistijden uit." : "";
    } catch (_) {
      if (ticket !== latest) return;
      count.textContent = "Onbekend hoeveel";
      if (note) note.textContent = "Tellen lukt nu niet. Je kunt je keuzes wel opslaan.";
    }
  }

  function later() {
    const salary = form.elements.salary.value;
    document.getElementById("salary-summary").textContent = salary ? "· vanaf € " + salary : "";
    document.getElementById("travel-summary").textContent = form.elements.minutes.value + " min";
    window.clearTimeout(timer);
    count.textContent = "…";
    timer = window.setTimeout(refresh, 350, ++latest);
  }

  form.addEventListener("change", later);
  form.addEventListener("input", later);
})();
