// Light or dark, for every page. Loaded in <head> before the page is drawn, so it never flashes.
// Until someone uses the switch, the page follows their system.
(() => {
  const KEY = "tomato-theme";
  const system = matchMedia("(prefers-color-scheme: dark)");
  let chosen = null;
  try {
    chosen = localStorage.getItem(KEY);
  } catch { /* storage is blocked: the choice lasts until the page closes */ }

  function apply() {
    const dark = chosen ? chosen === "dark" : system.matches;
    document.documentElement.dataset.theme = dark ? "dark" : "light";
    document.querySelectorAll("theme-switch button").forEach((b) => b.setAttribute("aria-checked", String(dark)));
  }

  function toggle() {
    chosen = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    try {
      localStorage.setItem(KEY, chosen);
    } catch { /* as above */ }
    apply();
  }

  customElements.define("theme-switch", class extends HTMLElement {
    connectedCallback() {
      if (this.firstChild) return;
      this.innerHTML = `<button type="button" role="switch" aria-label="Dark mode" data-tip="Switch between light and dark mode. Every page remembers your choice.">
        <svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="4.5"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3M5 5l2 2M17 17l2 2M5 19l2-2M17 7l2-2"/></svg>
        <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M20 14.5A8.5 8.5 0 0 1 9.5 4a8.5 8.5 0 1 0 10.5 10.5z"/></svg></button>`;
      this.firstChild.addEventListener("click", toggle);
      apply();
    }
  });
  system.addEventListener("change", apply);
  // Other open tabs change too.
  addEventListener("storage", (e) => {
    if (e.key !== KEY) return;
    chosen = e.newValue;
    apply();
  });
  apply();
})();
