/**
 * Small, dependency-free chart components for the console's Insights and planner views.
 *
 * What this module owns: the stat tile (label, value, optional meter and note), the meter, and the ranked
 * horizontal bar chart (one hue, largest first, value at the bar tip, hover/focus tooltip, table view toggle).
 * What it must never do: fetch data, invent values, or colour text with the series colour (labels and values use
 * the text tokens; only the bars carry --chart-1).
 *
 * Decision: HTML/CSS bars over SVG or a chart library, because a handful of ranked parts needs no build step, and
 * HTML rows give keyboard focus, screen-reader text and the table view for free.
 * Decision: ranked horizontal bars over a donut, because readers compare and rank the parts (there can be more than
 * six); one hue, because the bars share one measure.
 *
 * Palette check: --chart-1 passes the lightness band, chroma floor and >= 3:1 contrast on --surface in both
 * themes (validated with the dataviz palette validator; light #00897b on #fffcf6, dark #25a896 on #131a2e).
 */
import { countUp, fmtNum, fmtPct, h, icon, mount, reducedMotion } from "./common.js";

/**
 * A stat tile: label, a big value that counts up, and an optional meter and note.
 *
 * Args:
 *   opts: {label (sentence case), value (number|null), format (number -> string), note (string|Node),
 *     ratio (0..1 for a meter, optional), ratioLabel (accessible text for the meter), icon (name)}.
 * Returns:
 *   The tile element.
 */
export function statTile(opts) {
  const valueEl = h("div.stat-value", { dataset: { value: "0" } }, "–");
  const tile = h("article.stat-tile", null,
    h("div.stat-label", null, opts.icon ? icon(opts.icon) : null, opts.label),
    valueEl,
    opts.ratio !== undefined && opts.ratio !== null ? meter(opts.ratio, opts.ratioLabel || opts.label) : null,
    opts.note ? h("div.stat-note", null, opts.note) : null);
  if (opts.value === null || opts.value === undefined || Number.isNaN(Number(opts.value))) {
    valueEl.textContent = "–";
    valueEl.title = "No data yet";
  } else {
    // Decision: start the count-up from a timer (after the tile is attached) over requestAnimationFrame, because
    // frames are paused in background tabs and the tile must still end on the right value.
    setTimeout(() => countUp(valueEl, Number(opts.value), opts.format || fmtNum, 700), 0);
  }
  return tile;
}

/**
 * A meter: one ratio against its whole (track = lighter step of the same hue).
 *
 * Args:
 *   ratio: 0..1 (clamped).
 *   label: Accessible name, e.g. "Conversion".
 * Returns:
 *   The meter element (role=meter).
 */
export function meter(ratio, label) {
  const v = Math.max(0, Math.min(1, Number(ratio) || 0));
  return h("div.meter", {
    role: "meter", "aria-label": label, "aria-valuemin": "0", "aria-valuemax": "100",
    "aria-valuenow": String(Math.round(v * 100)), style: { "--v": v },
  }, h("span"));
}

/**
 * A ranked horizontal bar chart in a card, with a per-row tooltip and a table view.
 *
 * Args:
 *   opts: {title, sub, rows: [{label, value, detail?}], format (value -> string), shareOf ("calls", "order value"),
 *     emptyText, tableHeaders: [labelHeader, valueHeader]}.
 * Returns:
 *   The chart card element.
 */
export function rankedBars(opts) {
  const rows = [...(opts.rows || [])].filter((r) => Number(r.value) > 0).sort((a, b) => b.value - a.value);
  const total = rows.reduce((sum, r) => sum + Number(r.value), 0);
  const max = rows.length ? Number(rows[0].value) : 0;
  const format = opts.format || fmtNum;
  const tip = h("div.chart-tip", { role: "presentation", "aria-hidden": "true" });
  const plot = h("div.rb", { role: "list", "aria-label": opts.title });
  const table = h("table.table.chart-table.hidden", null,
    h("thead", null, h("tr", null, h("th", null, (opts.tableHeaders || [])[0] || "Item"),
      h("th.num", null, (opts.tableHeaders || [])[1] || "Value"), h("th.num", null, "Share"))),
    h("tbody", null, rows.map((r) => h("tr", null, h("td", null, r.label), h("td.num", null, format(r.value)),
      h("td.num", null, fmtPct(total ? r.value / total : 0))))));
  const grow = !reducedMotion();
  for (const r of rows) {
    const share = total ? r.value / total : 0;
    const row = h("div.rb-row", {
      role: "listitem", tabindex: "0",
      "aria-label": `${r.label}: ${format(r.value)} (${fmtPct(share)} of ${opts.shareOf || "total"})`,
    },
    h("span.rb-label", { title: r.label }, r.label),
    h("span.rb-track", null,
      h("span.rb-bar", { class: grow ? "rb-anim" : null, style: { "--v": max ? r.value / max : 0 } }),
      h("span.rb-value", null, format(r.value))));
    // Fill the tooltip for this bar and place it at the bar's tip.
    const show = () => {
      mount(tip, h("b", null, format(r.value)), h("span", null, r.label),
        h("span.faint", null, `${fmtPct(share)} of ${opts.shareOf || "total"}`), r.detail ? h("span.faint", null, r.detail) : null);
      tip.classList.add("show");
      const bar = row.querySelector(".rb-bar");
      const host = plot.getBoundingClientRect();
      const b = bar.getBoundingClientRect();
      tip.style.left = `${Math.max(0, b.right - host.left + 12)}px`;
      tip.style.top = `${b.top - host.top + b.height / 2}px`;
    };
    // Hide the tooltip when the pointer or focus leaves the row.
    const hide = () => tip.classList.remove("show");
    row.addEventListener("pointerenter", show);
    row.addEventListener("pointerleave", hide);
    row.addEventListener("focus", show);
    row.addEventListener("blur", hide);
    plot.append(row);
  }
  plot.append(tip);
  const toggle = h("button.btn.btn-sm.btn-ghost", { type: "button", "aria-pressed": "false" }, icon("table"), "Table");
  toggle.addEventListener("click", () => {
    const tableOn = toggle.getAttribute("aria-pressed") !== "true";
    toggle.setAttribute("aria-pressed", String(tableOn));
    mount(toggle, icon(tableOn ? "chart" : "table"), tableOn ? "Chart" : "Table");
    plot.classList.toggle("hidden", tableOn);
    table.classList.toggle("hidden", !tableOn);
  });
  const body = rows.length ? [plot, table]
    : [h("div.chart-empty.faint", null, opts.emptyText || "No data yet.")];
  return h("section.card.chart-card", null,
    h("div.card-head", null,
      h("div", null, h("h3.card-title", null, opts.title), opts.sub ? h("p.card-sub", null, opts.sub) : null),
      rows.length ? toggle : null),
    body);
}
