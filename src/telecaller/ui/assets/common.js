/**
 * Shared browser helpers for every page of the Marico GT Voice Agent demo.
 *
 * What this module owns: safe DOM building, icons, formatting (Indian digit grouping, times, durations),
 * language badges in native script, deterministic avatars, the HTTP/WebSocket clients (with the ?mock=1 switch),
 * reconnecting sockets with backoff, toasts, the theme toggle, count-up numbers, a JSON viewer, and the
 * phase/outcome vocabularies the console and the phone share.
 * What it must never do: hold page state, or insert untrusted text with innerHTML (transcripts, shop names and
 * API strings always go through text nodes).
 *
 * Decision: plain ES modules with no framework or bundler, because the pages must run with no build step and
 * offline; a ~40-line hyperscript helper (h) keeps DOM code readable without a templating library.
 */

/** True when the page runs against the built-in fake backend (?mock=1). */
export const MOCK = new URLSearchParams(window.location.search).get("mock") === "1";

/**
 * True when the page was opened as a static file path (e.g. /console.html under a plain file server) instead of
 * the backend's clean routes (/console). Used only to build links between pages that work in both setups.
 */
export const STATIC = window.location.pathname.endsWith(".html");

/** Query parameters that carry over between pages (mock mode and a forced theme). */
const CARRY_PARAMS = ["mock", "theme"];

/**
 * Build a link to another page of the demo that works on the backend and under a static file server.
 *
 * Args:
 *   name: "home", "console" or "retailer".
 *   extra: Optional extra query parameters.
 * Returns:
 *   A relative URL string.
 */
export function pageHref(name, extra = {}) {
  // Decision: detect static serving from the ".html" suffix rather than a config flag, so the same files work
  // behind FastAPI (/console) and under "python -m http.server" for visual review (/console.html).
  const base = STATIC
    ? { home: "/index.html", console: "/console.html", retailer: "/retailer.html" }[name]
    : { home: "/", console: "/console", retailer: "/retailer" }[name];
  const here = new URLSearchParams(window.location.search);
  const params = new URLSearchParams();
  for (const key of CARRY_PARAMS) {
    if (here.get(key)) params.set(key, here.get(key));
  }
  for (const [key, value] of Object.entries(extra)) params.set(key, value);
  const query = params.toString();
  return query ? `${base}?${query}` : base;
}

// ============================================================================================ DOM helpers
/**
 * Create a DOM element (tiny hyperscript). Strings become text nodes, so untrusted text can never inject HTML.
 *
 * Args:
 *   tag: Tag name, optionally with classes: "div.card.card-pad".
 *   attrs: Attributes; "class", "style" (string or object), "dataset" (object), "on<event>" handlers,
 *     booleans (true sets an empty attribute, false/null skips it), everything else via setAttribute.
 *   children: Nodes, strings, numbers, arrays (flattened); null/undefined/false are skipped.
 * Returns:
 *   The element.
 */
export function h(tag, attrs = null, ...children) {
  const [name, ...classes] = tag.split(".");
  const el = name === "svg" || name === "path" ? document.createElementNS("http://www.w3.org/2000/svg", name)
    : document.createElement(name || "div");
  if (classes.length) el.classList.add(...classes);
  if (attrs) {
    for (const [key, value] of Object.entries(attrs)) {
      if (value === null || value === undefined || value === false) continue;
      if (key === "class") {
        for (const c of String(value).split(/\s+/).filter(Boolean)) el.classList.add(c);
      } else if (key === "style" && typeof value === "object") {
        for (const [prop, v] of Object.entries(value)) {
          if (prop.startsWith("--")) el.style.setProperty(prop, String(v));
          else el.style[prop] = v;
        }
      } else if (key === "dataset") {
        Object.assign(el.dataset, value);
      } else if (key.startsWith("on") && typeof value === "function") {
        el.addEventListener(key.slice(2).toLowerCase(), value);
      } else if (value === true) {
        el.setAttribute(key, "");
      } else {
        el.setAttribute(key, String(value));
      }
    }
  }
  append(el, children);
  return el;
}

/**
 * Append children to an element (flattening arrays, converting primitives to text nodes).
 *
 * Args:
 *   el: Parent element.
 *   children: Child values as accepted by h().
 * Returns:
 *   The parent element.
 */
export function append(el, children) {
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return el;
}

/**
 * Replace all children of an element.
 *
 * Args:
 *   el: Parent element.
 *   children: New children as accepted by h().
 * Returns:
 *   The parent element.
 */
export function mount(el, ...children) {
  el.replaceChildren();
  return append(el, children);
}

/**
 * Query one element (throws early when a page template and its script disagree).
 *
 * Args:
 *   sel: CSS selector.
 *   root: Root to search from.
 * Returns:
 *   The element.
 */
export function $(sel, root = document) {
  const el = root.querySelector(sel);
  if (!el) throw new Error(`missing element ${sel}`);
  return el;
}

// ============================================================================================ icons
/*
 * Line icons on a 24x24 grid, drawn for this project (simple geometric strokes; no icon font or CDN).
 * Only these constant strings ever go through innerHTML.
 */
const ICONS = {
  phone: '<path d="M22 16.9v3a2 2 0 0 1-2.2 2 19.8 19.8 0 0 1-8.6-3.1 19.5 19.5 0 0 1-6-6A19.8 19.8 0 0 1 2.1 4.2 2 2 0 0 1 4.1 2h3a2 2 0 0 1 2 1.7c.1.9.4 1.8.7 2.7a2 2 0 0 1-.5 2.1L8 9.8a16 16 0 0 0 6 6l1.3-1.3a2 2 0 0 1 2.1-.4c.9.3 1.8.6 2.7.7a2 2 0 0 1 1.7 2z"/>',
  hangup: '<path d="M3.6 14.6 2.3 13.3a1.6 1.6 0 0 1 0-2.3C5.2 8.2 8.5 7 12 7s6.8 1.2 9.7 4a1.6 1.6 0 0 1 0 2.3l-1.3 1.3a1.6 1.6 0 0 1-2.1.2l-2-1.4a1.6 1.6 0 0 1-.7-1.3v-2a12 12 0 0 0-7.2 0v2c0 .5-.3 1-.7 1.3l-2 1.4a1.6 1.6 0 0 1-2.1-.2z"/>',
  mic: '<rect x="9" y="2" width="6" height="12" rx="3"/><path d="M5 10v1a7 7 0 0 0 14 0v-1M12 18v4M8 22h8"/>',
  micoff: '<path d="m2 2 20 20M9 9v2a3 3 0 0 0 5.1 2.1M15 9.3V5a3 3 0 0 0-5.9-.6"/><path d="M17 16.9A7 7 0 0 1 5 11v-1m14 0v1a7 7 0 0 1-.1 1.2M12 18v4M8 22h8"/>',
  search: '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/>',
  sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/>',
  moon: '<path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/>',
  live: '<path d="M4.9 19.1a10 10 0 0 1 0-14.2M19.1 4.9a10 10 0 0 1 0 14.2M7.8 16.2a6 6 0 0 1 0-8.4M16.2 7.8a6 6 0 0 1 0 8.4"/><circle cx="12" cy="12" r="2"/>',
  planner: '<path d="M8 2v4M16 2v4"/><rect x="3" y="4" width="18" height="18" rx="2"/><path d="M3 10h18M8 14h3M8 18h6"/>',
  orders: '<path d="M6 2 3 6v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V6l-3-4z"/><path d="M3 6h18M16 10a4 4 0 0 1-8 0"/>',
  escalation: '<path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/><path d="M12 9v4M12 17h.01"/>',
  records: '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6M8 13h8M8 17h5"/>',
  insights: '<path d="M3 3v18h18"/><path d="M7 15v2M11 11v6M15 7v10M19 12v5"/>',
  keyboard: '<rect x="2" y="5" width="20" height="14" rx="2"/><path d="M6 9h.01M10 9h.01M14 9h.01M18 9h.01M6 13h.01M18 13h.01M9 15.5h6"/>',
  check: '<path d="M20 6 9 17l-5-5"/>',
  checkcircle: '<circle cx="12" cy="12" r="10"/><path d="m8 12 3 3 5-6"/>',
  x: '<path d="M18 6 6 18M6 6l12 12"/>',
  chevron: '<path d="m9 18 6-6-6-6"/>',
  chevdown: '<path d="m6 9 6 6 6-6"/>',
  copy: '<rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>',
  refresh: '<path d="M21 12a9 9 0 0 1-15.3 6.4L3 16M3 12a9 9 0 0 1 15.3-6.4L21 8"/><path d="M21 3v5h-5M3 21v-5h5"/>',
  logout: '<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4M16 17l5-5-5-5M21 12H9"/>',
  calendar: '<rect x="3" y="4" width="18" height="18" rx="2"/><path d="M16 2v4M8 2v4M3 10h18M8 15h2"/>',
  message: '<path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/>',
  shield: '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><path d="m4.9 4.9 14.2 14.2"/>',
  lock: '<rect x="4" y="11" width="16" height="11" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/>',
  sparkles: '<path d="M12 3l1.8 4.7L18.5 9.5l-4.7 1.8L12 16l-1.8-4.7L5.5 9.5l4.7-1.8zM19 15l.8 2.2L22 18l-2.2.8L19 21l-.8-2.2L16 18l2.2-.8z"/>',
  headset: '<path d="M3 18v-6a9 9 0 0 1 18 0v6"/><path d="M21 19a2 2 0 0 1-2 2h-1v-6h3zM3 19a2 2 0 0 0 2 2h1v-6H3z"/>',
  store: '<path d="M3 9l1.5-5h15L21 9"/><path d="M3 9h18v2a3 3 0 0 1-6 0 3 3 0 0 1-6 0 3 3 0 0 1-6 0z"/><path d="M5 13v8h14v-8M10 21v-5h4v5"/>',
  arrow: '<path d="M5 12h14M13 6l6 6-6 6"/>',
  zap: '<path d="M13 2 3 14h9l-1 8 10-12h-9z"/>',
  inbox: '<path d="M22 12h-6l-2 3h-4l-2-3H2"/><path d="M5.5 5.1 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.5-6.9A2 2 0 0 0 16.8 4H7.2a2 2 0 0 0-1.7 1.1z"/>',
  globe: '<circle cx="12" cy="12" r="10"/><path d="M2 12h20M12 2a15 15 0 0 1 0 20M12 2a15 15 0 0 0 0 20"/>',
  user: '<circle cx="12" cy="8" r="4"/><path d="M4 21a8 8 0 0 1 16 0"/>',
  users: '<circle cx="9" cy="8" r="4"/><path d="M2 21a7 7 0 0 1 14 0M16 3.1a4 4 0 0 1 0 7.8M22 21a7 7 0 0 0-4-6.3"/>',
  info: '<circle cx="12" cy="12" r="10"/><path d="M12 16v-4M12 8h.01"/>',
  send: '<path d="m22 2-7 20-4-9-9-4z"/><path d="M22 2 11 13"/>',
  wave: '<path d="M4 10v4M8 6v12M12 3v18M16 7v10M20 10v4"/>',
  clock: '<circle cx="12" cy="12" r="10"/><path d="M12 6v6l4 2"/>',
  flag: '<path d="M4 22V4a1 1 0 0 1 1-1h12l-2 4 2 4H5"/>',
  package: '<path d="m7.5 4.3 9 5.2M21 16V8a2 2 0 0 0-1-1.7l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.7l7 4a2 2 0 0 0 2 0l7-4a2 2 0 0 0 1-1.7z"/><path d="M3.3 7 12 12l8.7-5M12 22V12"/>',
  trend: '<path d="m22 7-8.5 8.5-5-5L2 17"/><path d="M16 7h6v6"/>',
  pause: '<rect x="6" y="4" width="4" height="16" rx="1"/><rect x="14" y="4" width="4" height="16" rx="1"/>',
  volume: '<path d="M11 5 6 9H2v6h4l5 4z"/><path d="M15.5 8.5a5 5 0 0 1 0 7M19 5a10 10 0 0 1 0 14"/>',
  table: '<rect x="3" y="3" width="18" height="18" rx="2"/><path d="M3 9h18M3 15h18M9 3v18"/>',
  chart: '<path d="M3 3v18h18"/><rect x="7" y="12" width="3" height="5" rx="1"/><rect x="12" y="8" width="3" height="9" rx="1"/><rect x="17" y="5" width="3" height="12" rx="1"/>',
  reset: '<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/>',
  bot: '<rect x="4" y="8" width="16" height="12" rx="3"/><path d="M12 4v4M8 14h.01M16 14h.01M9 17.5h6"/><circle cx="12" cy="3" r="1"/>',
};

/**
 * An inline SVG icon element.
 *
 * Args:
 *   name: Key of ICONS.
 *   label: Optional accessible label; without it the icon is decorative (aria-hidden).
 * Returns:
 *   An <svg class="icon"> element.
 */
export function icon(name, label = null) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("class", "icon");
  if (label) {
    svg.setAttribute("role", "img");
    svg.setAttribute("aria-label", label);
  } else {
    svg.setAttribute("aria-hidden", "true");
  }
  svg.innerHTML = ICONS[name] || ICONS.info; // constant markup only
  return svg;
}

/**
 * The product's brand mark (a voice wave on a teal tile with a saffron "on air" dot); original artwork.
 *
 * Returns:
 *   The mark element.
 */
export function brandMark() {
  const mark = h("span.brand-mark", { "aria-hidden": "true" });
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.innerHTML = '<g fill="none" stroke="#ffffff" stroke-width="2.4" stroke-linecap="round">'
    + '<path d="M5 10v4"/><path d="M9 7v10"/><path d="M13 4v16"/><path d="M17 8v8"/><path d="M21 11v2"/></g>';
  mark.append(svg);
  return mark;
}

// ============================================================================================ formatting
const INR = new Intl.NumberFormat("en-IN", { maximumFractionDigits: 0 });
const NUM = new Intl.NumberFormat("en-IN", { maximumFractionDigits: 2 });

/**
 * Rupees with Indian digit grouping, e.g. 123456 -> "₹1,23,456".
 *
 * Args:
 *   value: Amount in rupees (null/undefined -> "–").
 * Returns:
 *   The formatted amount.
 */
export function fmtINR(value) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "–";
  return `₹${INR.format(Math.round(Number(value)))}`;
}

/**
 * A number with Indian digit grouping (up to 2 decimals).
 *
 * Args:
 *   value: Number (null/undefined -> "–").
 * Returns:
 *   The formatted number.
 */
export function fmtNum(value) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "–";
  return NUM.format(Number(value));
}

/**
 * Compact number for tiles and axes (1,284 / 12.9K / 4.2L-free international compact).
 *
 * Args:
 *   value: Number.
 * Returns:
 *   The compact string.
 */
export function fmtCompact(value) {
  if (value === null || value === undefined) return "–";
  const n = Number(value);
  if (Math.abs(n) < 10000) return NUM.format(Math.round(n * 10) / 10);
  // Decision: K/M compact over lakh/crore on axes so labels stay short; full Indian grouping is used in tables.
  return new Intl.NumberFormat("en-IN", { notation: "compact", maximumFractionDigits: 1 }).format(n);
}

/**
 * A ratio as a whole percentage.
 *
 * Args:
 *   ratio: 0..1 (null -> "–").
 * Returns:
 *   E.g. "36%".
 */
export function fmtPct(ratio) {
  if (ratio === null || ratio === undefined || Number.isNaN(Number(ratio))) return "–";
  return `${Math.round(Number(ratio) * 100)}%`;
}

/**
 * Seconds as m:ss (or h:mm:ss).
 *
 * Args:
 *   seconds: Duration in seconds.
 * Returns:
 *   The clock string.
 */
export function fmtDuration(seconds) {
  const s = Math.max(0, Math.floor(Number(seconds) || 0));
  const hh = Math.floor(s / 3600);
  const mm = Math.floor((s % 3600) / 60);
  const ss = String(s % 60).padStart(2, "0");
  return hh ? `${hh}:${String(mm).padStart(2, "0")}:${ss}` : `${mm}:${ss}`;
}

/**
 * Parse an ISO date-time as wall-clock parts without timezone conversion.
 *
 * The backend's demo clock and record times are naive local times ("2026-11-20T17:30:00"); parsing them by hand
 * avoids browser differences in Date parsing.
 *
 * Args:
 *   iso: ISO string.
 * Returns:
 *   A Date in local time, or null.
 */
export function parseIso(iso) {
  if (!iso) return null;
  const m = String(iso).match(/^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2}))?)?/);
  if (!m) return null;
  const [, y, mo, d, hh = "0", mi = "0", ss = "0"] = m;
  if (/[zZ]|[+-]\d{2}:?\d{2}$/.test(String(iso))) return new Date(iso); // has an offset: real instant
  return new Date(Number(y), Number(mo) - 1, Number(d), Number(hh), Number(mi), Number(ss));
}

/**
 * "Fri 20 Nov, 17:30" from an ISO string.
 *
 * Args:
 *   iso: ISO string.
 *   withDay: Include the weekday and date.
 * Returns:
 *   The formatted text ("–" when missing).
 */
export function fmtWhen(iso, withDay = true) {
  const d = parseIso(iso);
  if (!d) return "–";
  const time = d.toLocaleTimeString("en-IN", { hour: "2-digit", minute: "2-digit", hour12: false });
  if (!withDay) return time;
  const day = d.toLocaleDateString("en-IN", { weekday: "short", day: "numeric", month: "short" });
  return `${day}, ${time}`;
}

/**
 * A short, human label for a snake/upper-case enum ("ORDER_CAPTURE" -> "Order capture").
 *
 * Args:
 *   value: Enum string.
 * Returns:
 *   Sentence-case text.
 */
export function humanize(value) {
  const s = String(value ?? "").replace(/[_-]+/g, " ").trim().toLowerCase();
  return s ? s[0].toUpperCase() + s.slice(1) : "";
}

// ============================================================================================ languages
/*
 * Native-script names for the 11 languages the agent speaks. Codes follow the backend (Sarvam uses od-IN for
 * Odia; or-IN is accepted as an alias).
 */
export const LANGS = {
  "hi-IN": { native: "हिन्दी", name: "Hindi", tag: "hi" },
  "en-IN": { native: "English", name: "English", tag: "en" },
  "ta-IN": { native: "தமிழ்", name: "Tamil", tag: "ta" },
  "te-IN": { native: "తెలుగు", name: "Telugu", tag: "te" },
  "kn-IN": { native: "ಕನ್ನಡ", name: "Kannada", tag: "kn" },
  "ml-IN": { native: "മലയാളം", name: "Malayalam", tag: "ml" },
  "mr-IN": { native: "मराठी", name: "Marathi", tag: "mr" },
  "gu-IN": { native: "ગુજરાતી", name: "Gujarati", tag: "gu" },
  "bn-IN": { native: "বাংলা", name: "Bengali", tag: "bn" },
  "od-IN": { native: "ଓଡ଼ିଆ", name: "Odia", tag: "or" },
  "as-IN": { native: "অসমীয়া", name: "Assamese", tag: "as" },
};

/**
 * Look up a language by code ("hi-IN", "hi") or English name ("Hindi").
 *
 * Args:
 *   key: Code or name.
 * Returns:
 *   {code, native, name, tag}; unknown values fall back to showing the raw key.
 */
export function langInfo(key) {
  const k = String(key ?? "").trim();
  if (!k) return { code: "", native: "–", name: "Unknown", tag: "" };
  const alias = k === "or-IN" ? "od-IN" : k;
  if (LANGS[alias]) return { code: alias, ...LANGS[alias] };
  const lower = alias.toLowerCase();
  for (const [code, info] of Object.entries(LANGS)) {
    if (info.name.toLowerCase() === lower || code.slice(0, 2) === lower || info.tag === lower) {
      return { code, ...info };
    }
  }
  return { code: k, native: k, name: k, tag: "" };
}

/**
 * A language badge in native script (with the English name for screen readers and tooltips).
 *
 * Args:
 *   key: Code or name.
 *   opts: {small: boolean, withName: boolean (also show the English name)}.
 * Returns:
 *   A <span class="lang"> element.
 */
export function langBadge(key, opts = {}) {
  const info = langInfo(key);
  const badge = h("span.lang", {
    class: opts.small ? "lang-sm" : null,
    title: `${info.name}${info.code ? ` (${info.code})` : ""}`,
    "aria-label": `Language: ${info.name}`,
  });
  badge.append(h("span", { lang: info.tag || null }, info.native));
  if (opts.withName && info.name !== info.native) badge.append(h("small", null, info.name.toUpperCase()));
  return badge;
}

// ============================================================================================ avatars
/**
 * A deterministic hue (0-359) for an ID, so a retailer keeps its colour on every screen and every visit.
 *
 * Args:
 *   id: Stable ID, e.g. "R059".
 * Returns:
 *   Hue in degrees.
 */
export function hueFor(id) {
  // Decision: FNV-1a over a lookup table, because it spreads neighbouring IDs (R058, R059) far apart on the
  // colour wheel with no data to maintain.
  let hash = 0x811c9dc5;
  for (const ch of String(id ?? "")) {
    hash ^= ch.charCodeAt(0);
    hash = Math.imul(hash, 0x01000193) >>> 0;
  }
  return hash % 360;
}

/**
 * Two-letter initials of a shop name ("Sharma Agency" -> "SA").
 *
 * Args:
 *   name: Display name.
 * Returns:
 *   Initials (uppercase).
 */
export function initials(name) {
  const words = String(name ?? "").replace(/[^\p{L}\p{N}\s]/gu, " ").split(/\s+/).filter(Boolean);
  if (!words.length) return "?";
  const first = [...words[0]][0] || "";
  const second = words.length > 1 ? [...words[1]][0] : [...words[0]][1] || "";
  return (first + second).toUpperCase();
}

/**
 * A retailer avatar with initials and its deterministic colour.
 *
 * Args:
 *   id: Retailer ID.
 *   name: Shop name.
 *   size: "", "sm", "lg" or "xl".
 * Returns:
 *   The avatar element (decorative; the name is always shown next to it).
 */
export function avatar(id, name, size = "") {
  return h("span.avatar", {
    class: size ? `avatar-${size}` : null,
    style: { "--h": hueFor(id) },
    "aria-hidden": "true",
  }, initials(name));
}

// ============================================================================================ vocabularies
/** The phase stepper shown on the console and phone: a fixed, readable line through the call. */
export const STEPS = ["Opening", "Identity", "Purpose", "Order", "Read-back", "Confirm", "Close"];

/**
 * The stepper position for an engine phase.
 *
 * Args:
 *   phase: Engine phase (OPENING, PURPOSE, ORDER_CAPTURE, ..., CLOSE).
 * Returns:
 *   Index into STEPS of the step in progress, or -1 for exits/unknown.
 */
export function phaseStep(phase) {
  // OPENING: the greeting, AI disclosure and recording notice are done once the call starts and the identity
  // question is pending, so the step in progress is "Identity".
  const map = {
    OPENING: 1, IDENTITY_VERIFIED: 2, PURPOSE: 2, ORDER_CAPTURE: 3, CLARIFY: 3, REPLENISH: 3,
    CROSS_SELL: 3, READ_BACK: 4, CONFIRM: 5, CLOSE: 6,
  };
  return phase in map ? map[phase] : -1;
}

/** Plain-words outcomes with a tone (chip colour) and an icon. */
export const OUTCOMES = {
  ORDER_PLACED: { label: "Order placed", tone: "live", icon: "checkcircle", phone: "Your order is placed" },
  CALLBACK_SCHEDULED: { label: "Callback booked", tone: "accent", icon: "calendar", phone: "We will call you back" },
  NOT_INTERESTED: { label: "Not interested today", tone: "ended", icon: "x", phone: "No order today" },
  NO_ORDER: { label: "No order", tone: "ended", icon: "x", phone: "No order this time" },
  COMPLAINT_LOGGED: { label: "Complaint logged", tone: "saffron", icon: "flag", phone: "Your complaint is noted" },
  ESCALATED: { label: "Passed to a person", tone: "saffron", icon: "headset", phone: "A Marico person will call you" },
  DNC: { label: "Do not call", tone: "dnc", icon: "shield", phone: "We will not call you again" },
  WRONG_PARTY: { label: "Wrong number", tone: "ended", icon: "user", phone: "Sorry for the trouble" },
  DROPPED: { label: "Call dropped", tone: "ended", icon: "hangup", phone: "The call dropped" },
  NO_RESPONSE: { label: "No response", tone: "ended", icon: "phone", phone: "We will try again later" },
  // A speech or engine outage with no backup: the engine logs a system_failure escalation and a person calls back.
  SYSTEM_FAILURE: { label: "Technical problem", tone: "saffron", icon: "headset", phone: "A Marico person will call you back" },
};

/**
 * Outcome info with a safe default for unknown values.
 *
 * Args:
 *   outcome: Outcome enum.
 * Returns:
 *   {label, tone, icon, phone}.
 */
export function outcomeInfo(outcome) {
  return OUTCOMES[outcome] || { label: humanize(outcome) || "Ended", tone: "ended", icon: "info", phone: "Call ended" };
}

/** Why a call ended, in plain words (call.ended reason / voice "end" frame). */
export const END_REASONS = {
  agent_closed: "Call completed",
  retailer_hung_up: "Retailer hung up",
  console_hung_up: "Ended from the console",
  timeout: "Time limit reached",
  error: "Connection problem",
};

/**
 * A status chip element.
 *
 * Args:
 *   tone: live | ringing | ended | dnc | accent | saffron | (anything else = neutral).
 *   text: Label.
 *   opts: {dot: boolean, icon: string}.
 * Returns:
 *   The chip.
 */
export function chip(tone, text, opts = {}) {
  return h("span.chip", { class: tone ? `chip-${tone}` : null },
    opts.dot ? h("span.dot", { "aria-hidden": "true" }) : null,
    opts.icon ? icon(opts.icon) : null,
    text);
}

// ============================================================================================ HTTP
/** An HTTP error with the backend's status code and "detail" payload. */
export class ApiError extends Error {
  /**
   * Build the error.
   *
   * Args:
   *   status: HTTP status.
   *   detail: Parsed "detail" (string or object) or the raw body.
   */
  constructor(status, detail) {
    super(typeof detail === "string" ? detail : `HTTP ${status}`);
    this.status = status;
    this.detail = detail;
  }
}

/**
 * Call a JSON endpoint of the backend (or the built-in fake backend in mock mode).
 *
 * Args:
 *   path: URL path, e.g. "/api/plan".
 *   opts: {method, body (JSON-serialisable)}.
 * Returns:
 *   The parsed JSON response.
 * Raises:
 *   ApiError for non-2xx responses (with status and detail).
 */
export async function api(path, opts = {}) {
  const method = opts.method || (opts.body !== undefined ? "POST" : "GET");
  if (MOCK) {
    const mock = await import("./mock.js");
    return mock.mockApi(path, { method, body: opts.body });
  }
  const init = { method, credentials: "same-origin", headers: { Accept: "application/json" } };
  if (opts.body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(opts.body);
  }
  const res = await fetch(path, init);
  let data = null;
  const text = await res.text();
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = text;
    }
  }
  if (!res.ok) throw new ApiError(res.status, data && typeof data === "object" && "detail" in data ? data.detail : data);
  return data;
}

/**
 * The machine reason inside an API error ("do_not_call", "busy", ...), or a readable message.
 *
 * Args:
 *   err: ApiError or any error.
 * Returns:
 *   {reason, message}.
 */
export function errorReason(err) {
  const detail = err && err.detail;
  if (detail && typeof detail === "object" && detail.reason) return { reason: detail.reason, message: detail.reason };
  if (typeof detail === "string") return { reason: null, message: detail };
  return { reason: null, message: (err && err.message) || "Something went wrong" };
}

// ============================================================================================ WebSockets
/**
 * Absolute ws:// or wss:// URL for a backend path (wss on https pages, as browsers require).
 *
 * Args:
 *   path: Path with query, e.g. "/ws/console".
 * Returns:
 *   The URL.
 */
export function wsUrl(path) {
  const scheme = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${scheme}//${window.location.host}${path}`;
}

/**
 * Open a WebSocket to the backend, or a scripted fake one in mock mode.
 *
 * Args:
 *   path: Path with query.
 * Returns:
 *   A WebSocket (or a compatible mock object).
 */
export async function openSocket(path) {
  if (MOCK) {
    const mock = await import("./mock.js");
    return mock.mockSocket(path);
  }
  return new WebSocket(wsUrl(path));
}

/**
 * A JSON WebSocket that reconnects with exponential backoff and jitter.
 *
 * Used for the console feed (/ws/console) and the phone's presence socket (/ws/device). The voice socket is NOT
 * reconnecting: a dropped call ends the call.
 */
export class ReconnectingSocket {
  /**
   * Configure the socket (call connect() to open it).
   *
   * Args:
   *   path: Path with query, or a function returning it (re-evaluated on every reconnect).
   *   opts: {onMessage(obj), onStatus("connecting"|"open"|"closed"|"retrying", info), onOpen(),
   *     shouldReconnect(closeEvent) -> bool, maxDelayMs}.
   */
  constructor(path, opts = {}) {
    this.path = path;
    this.opts = opts;
    this.ws = null;
    this.attempt = 0;
    this.stopped = false;
    this.timer = null;
  }

  /**
   * Open the socket (no-op when already open or connecting).
   *
   * Returns:
   *   A promise that resolves once the open attempt has been started.
   */
  async connect() {
    if (this.ws && (this.ws.readyState === 0 || this.ws.readyState === 1)) return;
    this.stopped = false;
    this._status("connecting");
    const path = typeof this.path === "function" ? this.path() : this.path;
    let ws;
    try {
      ws = await openSocket(path);
    } catch (err) {
      this._retry({ code: 0, reason: String(err) });
      return;
    }
    this.ws = ws;
    ws.onopen = () => {
      this.attempt = 0;
      this._status("open");
      if (this.opts.onOpen) this.opts.onOpen();
    };
    ws.onmessage = (ev) => {
      if (typeof ev.data !== "string") return;
      let msg;
      try {
        msg = JSON.parse(ev.data);
      } catch {
        return; // ignore malformed frames instead of breaking the feed
      }
      if (this.opts.onMessage) this.opts.onMessage(msg);
    };
    ws.onclose = (ev) => {
      if (this.ws !== ws) return;
      this.ws = null;
      if (this.stopped) {
        this._status("closed", ev);
        return;
      }
      const again = this.opts.shouldReconnect ? this.opts.shouldReconnect(ev) : true;
      if (again) this._retry(ev);
      else this._status("closed", ev);
    };
  }

  /**
   * Schedule the next reconnect with exponential backoff (0.8 s, 1.6 s, ... capped) and +-25% jitter.
   *
   * Args:
   *   ev: The close event (for status reporting).
   */
  _retry(ev) {
    // Decision: jittered exponential backoff over a fixed retry interval, so many phones reconnecting after a
    // server restart do not all hit the single Cloud Run instance in the same second.
    const cap = this.opts.maxDelayMs || 15000;
    const delay = Math.min(cap, 800 * 2 ** this.attempt) * (0.75 + Math.random() * 0.5);
    this.attempt += 1;
    this._status("retrying", { delay, code: ev && ev.code });
    clearTimeout(this.timer);
    this.timer = setTimeout(() => this.connect(), delay);
  }

  /**
   * Report a status change.
   *
   * Args:
   *   status: New status.
   *   info: Extra details.
   */
  _status(status, info) {
    if (this.opts.onStatus) this.opts.onStatus(status, info);
  }

  /**
   * Send a JSON message when open.
   *
   * Args:
   *   obj: Message.
   * Returns:
   *   True when sent.
   */
  send(obj) {
    if (!this.ws || this.ws.readyState !== 1) return false;
    this.ws.send(JSON.stringify(obj));
    return true;
  }

  /** True when the socket is open. */
  get connected() {
    return Boolean(this.ws && this.ws.readyState === 1);
  }

  /** Close for good (no reconnect). */
  close() {
    this.stopped = true;
    clearTimeout(this.timer);
    if (this.ws) this.ws.close(1000, "bye");
  }
}

// ============================================================================================ toasts
let toastStack = null;

/**
 * Show a toast (top-right; announced politely to screen readers).
 *
 * Args:
 *   opts: {kind: "ok"|"warn"|"bad"|"info", title, body, icon, timeout (ms; 0 = sticky), action: {label, onClick}}.
 * Returns:
 *   The toast element.
 */
export function toast(opts) {
  if (!toastStack) {
    toastStack = h("div.toast-stack", { role: "region", "aria-label": "Notifications", "aria-live": "polite" });
    document.body.append(toastStack);
  }
  const kind = opts.kind || "info";
  const defaultIcon = { ok: "checkcircle", warn: "escalation", bad: "x", info: "info" }[kind];
  // Animate the toast out, then remove it (safe to call twice).
  const close = () => {
    if (!el.isConnected) return;
    el.classList.add("leaving");
    setTimeout(() => el.remove(), 260);
  };
  const el = h("div.toast", { class: `toast-${kind}`, role: "status" },
    h("span.toast-icon", null, icon(opts.icon || defaultIcon)),
    h("div", null,
      h("div.toast-title", null, opts.title || ""),
      opts.body ? h("div.toast-body", null, opts.body) : null,
      opts.action ? h("button.btn.btn-sm.btn-soft", { style: { marginTop: "8px" }, onclick: () => {
        opts.action.onClick();
        close();
      } }, opts.action.label) : null),
    h("button.toast-close", { "aria-label": "Dismiss notification", onclick: close }, icon("x")));
  toastStack.prepend(el);
  while (toastStack.children.length > 4) toastStack.lastElementChild.remove();
  const timeout = opts.timeout === undefined ? 6500 : opts.timeout;
  if (timeout) setTimeout(close, timeout);
  return el;
}

// ============================================================================================ theme
/**
 * The light/dark theme switch (persisted in localStorage; the boot script applied it before first paint).
 *
 * Returns:
 *   A button element.
 */
export function themeToggle() {
  const root = document.documentElement;
  const btn = h("button.theme-toggle", { type: "button" }, h("span.knob", null));
  const knob = btn.firstElementChild;
  // Mirror the current theme in the button's label and knob.
  const sync = () => {
    const dark = root.getAttribute("data-theme") === "dark";
    btn.setAttribute("aria-label", dark ? "Switch to light theme" : "Switch to dark theme");
    btn.setAttribute("aria-pressed", String(dark));
    btn.title = btn.getAttribute("aria-label");
    knob.replaceChildren(icon(dark ? "moon" : "sun"));
  };
  btn.addEventListener("click", () => {
    const next = root.getAttribute("data-theme") === "dark" ? "light" : "dark";
    root.setAttribute("data-theme", next);
    try {
      window.localStorage.setItem("mgt-theme", next);
    } catch {
      // storage blocked: the switch still works for this page view
    }
    sync();
    window.dispatchEvent(new CustomEvent("themechange", { detail: next }));
  });
  // Follow OS changes only while the visitor has not chosen a theme explicitly.
  if (window.matchMedia) {
    window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", (e) => {
      let saved = null;
      try {
        saved = window.localStorage.getItem("mgt-theme");
      } catch {
        saved = null;
      }
      if (saved || root.hasAttribute("data-theme-forced")) return;
      root.setAttribute("data-theme", e.matches ? "dark" : "light");
      sync();
    });
  }
  sync();
  return btn;
}

// ============================================================================================ motion
/**
 * True when the visitor prefers reduced motion.
 *
 * Returns:
 *   Boolean.
 */
export function reducedMotion() {
  return Boolean(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
}

/**
 * Animate a number counting up (or down) to a new value in an element.
 *
 * Args:
 *   el: Element whose text shows the number.
 *   to: Target value.
 *   format: Formatter (default fmtNum).
 *   duration: Milliseconds.
 */
export function countUp(el, to, format = fmtNum, duration = 650) {
  const from = Number(el.dataset.value || 0);
  const target = Number(to) || 0;
  el.dataset.value = String(target);
  if (reducedMotion() || from === target || !el.isConnected) {
    el.textContent = format(target);
    return;
  }
  const start = performance.now();
  // Decision: a timer backstop sets the final value even when animation frames are paused (background tab,
  // headless capture), so a total never stays stale; the animation itself is cosmetic.
  setTimeout(() => {
    if (el.dataset.value === String(target)) el.textContent = format(target);
  }, duration + 80);
  // One animation frame of the count-up (cubic ease-out from the start value to the target).
  const step = (now) => {
    // Clamp: a frame timestamp can precede performance.now() taken at scheduling time (negative progress would
    // overshoot the cubic easing far below the start value).
    const t = Math.min(1, Math.max(0, (now - start) / duration));
    const eased = 1 - (1 - t) ** 3;
    el.textContent = format(from + (target - from) * eased);
    if (t < 1 && el.dataset.value === String(target)) requestAnimationFrame(step);
    else if (t >= 1) el.textContent = format(target);
  };
  requestAnimationFrame(step);
}

// ============================================================================================ JSON + clipboard
/**
 * A syntax-highlighted, read-only JSON block built from text nodes (never innerHTML).
 *
 * Args:
 *   value: Any JSON-serialisable value.
 * Returns:
 *   A <pre class="json"> element.
 */
export function jsonView(value) {
  const text = JSON.stringify(value, null, 2) ?? "null";
  const pre = h("pre.json", { tabindex: "0", "aria-label": "JSON" });
  const re = /("(?:\\.|[^"\\])*")(\s*:)?|\b(true|false|null)\b|(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)/g;
  let last = 0;
  for (const m of text.matchAll(re)) {
    if (m.index > last) pre.append(text.slice(last, m.index));
    if (m[1] && m[2]) {
      pre.append(h("span.k", null, m[1]), m[2]);
    } else if (m[1]) {
      pre.append(h("span.s", null, m[1]));
    } else if (m[3]) {
      pre.append(h("span.l", null, m[3]));
    } else {
      pre.append(h("span.n", null, m[4]));
    }
    last = m.index + m[0].length;
  }
  if (last < text.length) pre.append(text.slice(last));
  return pre;
}

/**
 * Copy text to the clipboard (with a fallback for non-secure contexts).
 *
 * Args:
 *   text: Text to copy.
 * Returns:
 *   True on success.
 */
export async function copyText(text) {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // fall through to the legacy path
  }
  const ta = h("textarea", { style: { position: "fixed", opacity: "0" } });
  ta.value = text;
  document.body.append(ta);
  ta.select();
  let ok = false;
  try {
    ok = document.execCommand("copy");
  } catch {
    ok = false;
  }
  ta.remove();
  return ok;
}

/**
 * Promise-based delay.
 *
 * Args:
 *   ms: Milliseconds.
 * Returns:
 *   A promise resolved after the delay.
 */
export function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/**
 * Debounce a function.
 *
 * Args:
 *   fn: Function.
 *   ms: Quiet period.
 * Returns:
 *   The debounced function.
 */
export function debounce(fn, ms) {
  let t = null;
  return (...args) => {
    clearTimeout(t);
    t = setTimeout(() => fn(...args), ms);
  };
}

/**
 * Normalise text for loose comparisons (captions vs final transcripts).
 *
 * Args:
 *   text: Text.
 * Returns:
 *   Lower-case text without punctuation or extra spaces.
 */
export function normText(text) {
  return String(text ?? "").toLowerCase().replace(/[\p{P}\p{S}]+/gu, " ").replace(/\s+/g, " ").trim();
}
