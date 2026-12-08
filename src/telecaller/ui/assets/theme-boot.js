/*
 * Theme bootstrap: sets <html data-theme="light|dark"> before the first paint, so a page never flashes the
 * wrong theme. Loaded as a classic, render-blocking script in <head> of every page.
 *
 * Order of precedence:
 *   1. ?theme=dark|light in the URL (forces a theme for that page load only; used by screenshots and demos),
 *   2. the visitor's saved choice in localStorage ("mgt-theme"),
 *   3. the operating system preference (prefers-color-scheme).
 *
 * Decision: a tiny synchronous classic script over an ES module, because modules are deferred and would run
 * after the first paint (visible flash of the wrong theme); an external file over an inline <script> so a
 * strict Content-Security-Policy without 'unsafe-inline' can be added later without touching the pages.
 * Decision: the ?theme= override is not persisted, so a forced screenshot never changes a visitor's choice.
 */
(function bootTheme() {
  "use strict";
  var root = document.documentElement;
  var theme = "light";
  try {
    var forced = new URLSearchParams(window.location.search).get("theme");
    var saved = window.localStorage.getItem("mgt-theme");
    if (forced === "dark" || forced === "light") {
      theme = forced;
      root.setAttribute("data-theme-forced", "1");
    } else if (saved === "dark" || saved === "light") {
      theme = saved;
    } else if (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches) {
      theme = "dark";
    }
  } catch (err) {
    // Private mode or blocked storage: fall back to the light theme rather than failing the page.
    theme = "light";
  }
  root.setAttribute("data-theme", theme);
})();
