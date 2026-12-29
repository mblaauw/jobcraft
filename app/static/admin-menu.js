// A fixed popover can escape the scrolling table, including its last row.
for (const menu of document.querySelectorAll(".row-menu[data-menu]")) {
  const button = menu.querySelector("summary");
  const pop = menu.querySelector(".row-menu-pop");
  function place() {
    const rect = button.getBoundingClientRect();
    const bottom = document.querySelector(".tabbar")?.getBoundingClientRect().top || innerHeight;
    const top = document.querySelector(".topbar")?.getBoundingClientRect().bottom || 0;
    if (rect.bottom < top || rect.top > bottom) {
      menu.open = false;
      return;
    }
    const below = bottom - rect.bottom;
    const above = rect.top - top;
    pop.style.maxHeight = Math.max(above, below) + "px";
    pop.style.left = Math.max(0, Math.min(rect.right, innerWidth) - pop.offsetWidth) + "px";
    pop.style.top = (below >= pop.offsetHeight || below >= above ? rect.bottom : rect.top - pop.offsetHeight) + "px";
  }
  menu.addEventListener("toggle", () => {
    if (menu.open) {
      place();
      window.addEventListener("resize", place);
      document.addEventListener("scroll", place, true);
    } else {
      window.removeEventListener("resize", place);
      document.removeEventListener("scroll", place, true);
    }
  });
}
