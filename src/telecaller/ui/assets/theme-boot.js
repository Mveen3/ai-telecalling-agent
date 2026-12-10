/*
 * Theme bootstrap: sets <html data-theme="light|dark"> before the first paint, so a page never flashes the
 * wrong theme. Loaded as a classic, render-blocking script in <head> of every page.
 *
 * Order of precedence:
 *   1. ?theme=dark|light in the URL (forces a theme for that page load only; used by screenshots and demos),
 *   2. the visitor's own saved choice in localStorage (THEME_KEY), set only by the theme switch,
 *   3. otherwise the light theme.
 *
 * Decision: light by default, not the operating system's prefers-color-scheme, because the console is a daytime
 * sales tool shown on projectors and shared screens where the warm light palette reads best; dark stays one click
 * away and is remembered.
 * Decision: the storage key carries a version ("mgt-theme-v2"); the old key was also written when the OS was dark,
 * so renaming it resets every browser to the light default once without losing later explicit choices.
 * Decision: a tiny synchronous classic script over an ES module, because modules are deferred and would run after
 * the first paint (a flash of the wrong theme).
 * Decision: an external file over an inline <script>, so a strict Content-Security-Policy needs no 'unsafe-inline'.
 * Decision: the ?theme= override is not persisted, so a forced screenshot never changes a visitor's choice.
 */
(function bootTheme() {
  "use strict";
  var THEME_KEY = "mgt-theme-v2"; // keep in sync with THEME_KEY in common.js
  var root = document.documentElement;
  var theme = "light";
  try {
    var forced = new URLSearchParams(window.location.search).get("theme");
    var saved = window.localStorage.getItem(THEME_KEY);
    if (forced === "dark" || forced === "light") {
      theme = forced;
      root.setAttribute("data-theme-forced", "1");
    } else if (saved === "dark" || saved === "light") {
      theme = saved;
    }
  } catch (err) {
    // Private mode or blocked storage: fall back to the light theme rather than failing the page.
    theme = "light";
  }
  root.setAttribute("data-theme", theme);
})();
