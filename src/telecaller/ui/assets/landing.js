/**
 * Landing page behaviour: theme toggle, brand mark, icons, the native-script language row, and role links that
 * keep ?mock=1 / ?theme= when the demo is reviewed without a backend.
 *
 * What it must never do: call the backend (the landing page works even when the API is down).
 */
import { $, LANGS, brandMark, h, icon, langBadge, pageHref, themeToggle } from "./common.js";

/**
 * Wire the static landing markup.
 */
function init() {
  $("#theme-slot").replaceWith(themeToggle());
  $("#brand-mark").replaceWith(brandMark());
  $("#mini-logo").replaceWith(brandMark());
  $("#brand-link").setAttribute("href", pageHref("home"));
  $("#role-team").setAttribute("href", pageHref("console"));
  $("#role-retailer").setAttribute("href", pageHref("retailer"));
  $("#icon-team").append(icon("headset"));
  $("#icon-retailer").append(icon("phone"));
  $("#arrow-1").replaceWith(icon("arrow"));
  $("#arrow-2").replaceWith(icon("arrow"));
  for (const el of document.querySelectorAll(".step-icon[data-icon]")) el.append(icon(el.dataset.icon));

  // Decision: show every language in its own script (not English names), because the point of the agent is
  // that a retailer hears and reads their own language.
  const row = $("#lang-row");
  for (const code of Object.keys(LANGS)) row.append(langBadge(code));
  row.append(h("span.lang-note", null, "11 languages, switch any time"));
}

init();
