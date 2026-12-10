/**
 * The Marico console ("/console"): sign-in, app shell, live call control and the review views.
 *
 * What this module owns:
 * - Auth gate: GET /api/auth/me; a sign-in card (POST /api/auth/login) when the backend requires the passcode;
 *   any 401 later (expired session) returns to the card.
 * - The live feed: one reconnecting /ws/console socket (hello -> devices + calls, then device.* / call.* /
 *   records.changed events) feeding a CallStore (callview.js) that both call panels render from.
 * - Views (hash routes): #live, #messages, #planner, #orders, #escalations, #records, #insights; Orders and Insights
 *   download Excel/CSV files from /api/export/... (built on the server from the same numbers the views show).
 *   Old #text links (the former Text simulator) land on #messages.
 * - Text messages: the asynchronous text channel between Marico's AI and retailers (/api/messages/...): thread list,
 *   chat, cart/order side card, "Message a retailer", "Run outreach now" and a demo-only "reply as the retailer".
 * - Do-not-call admin: "Allow calls again…" / "Mark do not call…" dialogs (POST /api/retailers/{id}/do-not-call),
 *   offered wherever a do-not-call shop is shown (Live calls cards, the planner, Records); each decision carries
 *   who, why and when and is stored by the server as an audited DNCUpdate record.
 * What it must never do: decide business rules (who may be called, prices, quantities): the server enforces them
 * and the console only explains its answers (403 do_not_call, 409 busy / too_many_calls); insert untrusted text
 * with innerHTML; store the passcode anywhere (the server sets an HttpOnly cookie).
 *
 * Decision: re-fetch a data view when it opens or when the feed says records changed, over polling on a timer,
 * because the bus already announces every change and a demo laptop should stay quiet on the network.
 */
import {
  $, MOCK, ReconnectingSocket, api, avatar, brandMark, chip, copyText, debounce, errorReason, fmtINR, fmtNum, fmtPct,
  fmtWhen, h, humanize, icon, jsonView, langBadge, langInfo, mount, outcomeInfo, pageHref, themeToggle, toast,
} from "./common.js";
import { RINGBACK_URL, Ringtone } from "./audio.js";
import { CallPanel, CallStore, briefCard, callStatusChip } from "./callview.js";
import { meter, rankedBars, statTile } from "./charts.js";

const app = $("#app");
const store = new CallStore();
/**
 * The ringback the console plays while a phone it called is ringing (soft chime; no vibration, no WebAudio).
 *
 * Decision: a quiet synthesised chime (scripts/build_ringtones.py) over silence or a telephone-style tone, so the
 * operator hears that the phone is ringing without a harsh sound in the room; it stops on answer, decline,
 * no-answer or cancel because it follows the call's status in the CallStore.
 */
const ringback = new Ringtone(null, { src: RINGBACK_URL, volume: 0.6, vibrate: false });
store.addEventListener("change", () => syncRingback());
/** Call statuses that never change again. */
const TERMINAL = new Set(["ended", "declined", "no_answer"]);

/**
 * The console's navigation: one entry per view, in sidebar order.
 *
 * Decision: "Text messages" replaces the Text simulator directly under Live calls, because the text channel is now a
 * real, asynchronous conversation with the retailer's phone (the same engine), so a separate typing playground
 * would duplicate it; the demo "reply as the retailer" box inside a thread keeps the no-phone rehearsal path.
 */
const VIEWS = [
  { id: "live", label: "Live calls", icon: "live", title: "Live calls",
    sub: "Ring a retailer's phone and follow the call as it happens." },
  { id: "messages", label: "Text messages", icon: "message", title: "Text messages",
    sub: "Marico's AI texts retailers when stock is due and answers their replies at once. Same engine as calls." },
  { id: "planner", label: "Call planner", icon: "planner", title: "Call planner",
    sub: "Who to call in each window, and why now." },
  { id: "orders", label: "Orders", icon: "orders", title: "Orders",
    sub: "Orders retailers confirmed after the read-back. Download them as Excel or CSV." },
  { id: "escalations", label: "Escalations", icon: "escalation", title: "Escalations",
    sub: "Calls the agent passed to a person. Assign, resolve or close each one." },
  { id: "records", label: "Records", icon: "records", title: "Records",
    sub: "Callbacks, complaints, demand gaps, do-not-call requests, consent and call logs." },
  { id: "insights", label: "Insights", icon: "insights", title: "Insights",
    sub: "Sales, suggestions, lost demand, the due pipeline and the service queue. Download as Excel or CSV." },
];

/** Preferred display order for record kinds on the Records view. */
const KIND_ORDER = ["CallbackTask", "ComplaintTicket", "Escalation", "DemandGap", "MarketInsight", "DNCUpdate",
  "RetailerStockNote", "RecommendationEvent", "ClarificationEvent", "ConsentRecord", "CallAuditRecord"];

// Display names for record kinds. Decision: a fixed map over splitting the class name, because
// acronyms ("DNCUpdate", "OMSAck") split into unreadable words; unknown kinds still fall back to the split.
const KIND_LABELS = {
  CallbackTask: "Callback", ComplaintTicket: "Complaint", Escalation: "Escalation", DemandGap: "Demand gap",
  MarketInsight: "Market insight", DNCUpdate: "Do not call", RetailerStockNote: "Stock note",
  RecommendationEvent: "Suggestion", ClarificationEvent: "Clarification", ConsentRecord: "Consent",
  CallAuditRecord: "Call audit", OMSAck: "OMS receipt", CallLog: "Call log",
};

/**
 * Human-readable name of a record kind.
 *
 * Args:
 *   kind: Record class name, e.g. "DNCUpdate".
 * Returns:
 *   Display label, e.g. "Do not call".
 */
function kindLabel(kind) {
  return KIND_LABELS[kind] || humanize(String(kind || "").replace(/([a-z])([A-Z])/g, "$1 $2"));
}

const state = {
  config: null,
  auth: null,
  retailers: [],
  retailerById: new Map(),
  devices: new Map(),
  plan: null,
  planByRid: new Map(),
  suppressedByRid: new Map(),
  currentWindow: null,
  plannerWindow: null,
  voice: null,
  view: null,
  conn: "connecting",
  ownCalls: new Set(),
  placing: new Set(),
  openEscalations: null,
  recordsKind: "all",
  escFilter: "open",
  threads: null,
  msgSel: null,
  msgDetail: null,
  msgFilter: "all",
  msgQuery: "",
  msgDemoOpen: false,
  listening: false,
};
let feed = null;
let livePanel = null;
const viewEls = new Map();
const dom = {};

// ============================================================================================ small helpers
/**
 * Read a saved preference.
 *
 * Args:
 *   key: localStorage key.
 *   fallback: Value when missing or storage is blocked.
 * Returns:
 *   The stored string or the fallback.
 */
function loadPref(key, fallback = null) {
  try {
    return window.localStorage.getItem(key) ?? fallback;
  } catch {
    return fallback;
  }
}

/**
 * Save a preference (ignored when storage is blocked).
 *
 * Args:
 *   key: localStorage key.
 *   value: String value.
 */
function savePref(key, value) {
  try {
    window.localStorage.setItem(key, value);
  } catch {
    // private mode: the choice lasts for this page view only
  }
}

/**
 * Call the backend and turn a 401 (expired session) into the sign-in card.
 *
 * Args:
 *   path: API path.
 *   opts: Options for api().
 * Returns:
 *   Parsed JSON.
 * Raises:
 *   ApiError (also after showing the sign-in card for 401).
 */
async function capi(path, opts = {}) {
  try {
    return await api(path, opts);
  } catch (err) {
    if (err && err.status === 401 && state.auth && state.auth.auth_required) {
      renderSignIn("Your session ended. Sign in again to continue.");
    }
    throw err;
  }
}

/**
 * "2 min", "1 h" since an ISO time (for "online for").
 *
 * Args:
 *   iso: ISO timestamp.
 * Returns:
 *   Short text.
 */
function since(iso) {
  const t = Date.parse(iso || "");
  if (!Number.isFinite(t)) return "";
  const min = Math.max(0, Math.round((Date.now() - t) / 60000));
  if (min < 1) return "just now";
  if (min < 60) return `${min} min`;
  return `${Math.round(min / 60)} h`;
}

/**
 * A calendar date ("20 Nov 2026") from an ISO date or timestamp.
 *
 * Args:
 *   iso: ISO date.
 * Returns:
 *   Text, or "–".
 */
function fmtDate(iso) {
  const m = String(iso || "").match(/^(\d{4})-(\d{2})-(\d{2})/);
  if (!m) return "–";
  return new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]))
    .toLocaleDateString("en-IN", { day: "numeric", month: "short", year: "numeric" });
}

/**
 * Show money written as "Rs 1,234" in planner reasons as "₹1,234".
 *
 * Args:
 *   text: Reason text from the planner.
 * Returns:
 *   Display text.
 */
function rupees(text) {
  return String(text || "").replace(/\bRs\.?\s?/g, "₹");
}

/**
 * A retailer's display name from the public list (falls back to the ID).
 *
 * Args:
 *   rid: Retailer ID.
 * Returns:
 *   {name, city, language}.
 */
function who(rid) {
  const r = state.retailerById.get(rid);
  return r ? { name: r.name, city: r.city, language: r.language } : { name: rid || "Unknown", city: "", language: "" };
}

/**
 * The agent voices from the public config (with readable parts of each label).
 *
 * Returns:
 *   [{id, name, gender, desc}].
 */
function voices() {
  return ((state.config && state.config.voices) || []).map((v) => {
    const [head, ...rest] = String(v.label || v.id).split(":");
    return { id: v.id, name: v.agent_name || head.trim(), gender: v.gender || "", desc: rest.join(":").trim() };
  });
}

/**
 * A loading placeholder for a data view's first render.
 *
 * Returns:
 *   Element.
 */
function loadingState() {
  return h("div.view-loading", { role: "status" }, h("span.spinner", { "aria-hidden": "true" }), "Loading…");
}

/**
 * An error placeholder with a retry button.
 *
 * Args:
 *   err: The error.
 *   retry: Function to call on retry.
 * Returns:
 *   Element.
 */
function errorState(err, retry) {
  return h("div.empty", null,
    h("div.empty-art", null, icon("info")),
    h("h3", null, "Could not load this view"),
    h("p", null, errorReason(err).message),
    h("button.btn.btn-soft", { type: "button", onclick: retry }, icon("refresh"), "Try again"));
}

/**
 * Load data into a view, keeping the previous render (dimmed) while a refresh is in flight.
 *
 * Args:
 *   el: View element.
 *   fetcher: Async function returning the data.
 *   render: Function rendering the data into the view.
 * Returns:
 *   A promise resolved when done.
 */
async function load(el, fetcher, render) {
  // Decision: keep the old frame at reduced opacity during a refetch (no skeleton flash, no layout jump).
  if (!el.childElementCount) mount(el, loadingState());
  el.classList.add("refreshing");
  try {
    render(await fetcher());
  } catch (err) {
    if (!(err && err.status === 401)) mount(el, errorState(err, () => load(el, fetcher, render)));
  } finally {
    el.classList.remove("refreshing");
  }
}

/**
 * A modal confirmation dialog, optionally with a note field.
 *
 * Args:
 *   opts: {title, body, confirmLabel, tone ("primary"|"danger"|"success"), note (bool), notePlaceholder}.
 * Returns:
 *   Promise of {note} when confirmed, or null when cancelled.
 */
function confirmDialog(opts) {
  return new Promise((resolve) => {
    const ta = opts.note ? h("textarea.textarea", { rows: "3", placeholder: opts.notePlaceholder || "Add a note (optional)",
      "aria-label": "Note" }) : null;
    const dlg = h("dialog.dialog", { "aria-labelledby": "dlg-title" },
      h("form", { method: "dialog" },
        h("div.dialog-body", null, h("h3#dlg-title", null, opts.title), opts.body ? h("p.muted", null, opts.body) : null, ta),
        h("div.dialog-actions", null,
          h("button.btn.btn-ghost", { value: "cancel", type: "submit" }, "Cancel"),
          h("button.btn", { class: `btn-${opts.tone || "primary"}`, value: "ok", type: "submit" }, opts.confirmLabel || "OK"))));
    dlg.addEventListener("close", () => {
      resolve(dlg.returnValue === "ok" ? { note: ta && ta.value.trim() ? ta.value.trim() : null } : null);
      dlg.remove();
    });
    document.body.append(dlg);
    dlg.showModal();
    if (ta) ta.focus();
  });
}

/**
 * The slim banner shown on every page in mock mode.
 *
 * Returns:
 *   Element.
 */
function mockBanner() {
  return h("div.mock-banner", { role: "note" }, icon("info"),
    h("span", null, h("b", null, "Mock mode"), " · fake phones and scripted calls replaying real engine output. No live calls, no audio."));
}

// ============================================================================================ boot + auth
/** Load the public config, check the session and show the sign-in card or the console. */
async function boot() {
  try {
    state.config = await api("/api/public/config");
  } catch {
    state.config = { voices: [], default_voice: null, languages: {}, demo_clock: null, as_of: null, ring_timeout_s: 30 };
  }
  const ids = voices().map((v) => v.id);
  const saved = loadPref("mgt-voice");
  state.voice = ids.includes(saved) ? saved : state.config.default_voice || ids[0] || null;
  try {
    state.auth = await api("/api/auth/me");
  } catch (err) {
    mount(app, h("main.signin", null, h("section.card.signin-card", null, errorState(err, () => window.location.reload()))));
    app.classList.remove("app-loading");
    return;
  }
  if (state.auth.auth_required && !state.auth.authenticated) renderSignIn();
  else startApp();
}

/**
 * The sign-in card.
 *
 * Args:
 *   note: Optional message shown above the form (e.g. "Your session ended").
 */
function renderSignIn(note = null) {
  if (feed) {
    feed.close();
    feed = null;
  }
  if (livePanel) clearInterval(livePanel.timer);
  livePanel = null;
  viewEls.clear();
  const input = h("input.input", { id: "passcode", type: "password", name: "passcode", autocomplete: "current-password",
    required: true, placeholder: "Shared passcode", "aria-describedby": "signin-msg" });
  const msg = h("p.signin-msg", { id: "signin-msg", role: "alert" }, note || "");
  const btn = h("button.btn.btn-primary.btn-lg.signin-btn", { type: "submit" }, icon("lock"), h("span", null, "Sign in"));
  // A hidden, fixed username lets password managers file the shared passcode under one entry (the server
  // checks only the passcode).
  const user = h("input", { type: "text", name: "username", autocomplete: "username", value: "Marico team", hidden: true,
    tabindex: "-1", "aria-hidden": "true" });
  const form = h("form.signin-form", null, user, h("label.label", { for: "passcode" }, "Passcode"), input, msg, btn);
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!input.value) return;
    btn.disabled = true;
    mount(btn, h("span.spinner", { "aria-hidden": "true" }), h("span", null, "Checking…"));
    msg.textContent = "";
    form.classList.remove("shake");
    try {
      await api("/api/auth/login", { body: { passcode: input.value } });
      state.auth = await api("/api/auth/me");
      startApp();
      return;
    } catch (err) {
      // Decision: say exactly what went wrong (wrong passcode vs rate limit vs network) without echoing input.
      if (err.status === 429) msg.textContent = "Too many attempts from this network. Wait about ten minutes, then try again.";
      else if (err.status === 401) msg.textContent = "That passcode is not right. Check it and try again.";
      else msg.textContent = "Could not reach the server. Check the connection and try again.";
      void form.offsetWidth; // restart the shake animation
      form.classList.add("shake");
      input.select();
    }
    btn.disabled = false;
    mount(btn, icon("lock"), h("span", null, "Sign in"));
  });
  mount(app, MOCK ? mockBanner() : null,
    h("main.signin", { id: "view-root" },
      h("section.card.signin-card", null,
        h("div.signin-brand", null, brandMark(), h("span.brand-name", null, "Marico", h("small", null, "GT Voice Agent"))),
        h("h1", null, "Marico team sign-in"),
        h("p.muted", null, "Enter the shared passcode to open the console. Retailers join from their phones without one."),
        form,
        MOCK ? h("p.faint.signin-hint", null, "Mock mode passcode: demo") : null,
        h("div.signin-links", null,
          h("a", { href: pageHref("home") }, "Start page"),
          h("span.faint", { "aria-hidden": "true" }, "·"),
          h("a", { href: pageHref("retailer") }, "Join as a retailer instead")))));
  app.classList.remove("app-loading");
  app.removeAttribute("aria-busy");
  document.title = "Sign in · Marico console";
  input.focus();
}

/** Sign out, close the feed and show the sign-in card. */
async function signOut() {
  try {
    await api("/api/auth/logout", { method: "POST", body: {} });
  } catch {
    // the cookie is cleared server-side when reachable; the card is shown either way
  }
  renderSignIn("You signed out.");
}

/** Build the console after a successful auth check. */
function startApp() {
  renderShell();
  connectFeed();
  loadRetailers();
  loadPlan().then(() => {
    renderDevices();
    if (state.view === "planner") showView("planner");
  });
  refreshEscalationCount();
  loadThreads().catch(() => {});
  if (!state.listening) {
    window.addEventListener("hashchange", route);
    state.listening = true;
  }
  route();
}

// ============================================================================================ shell
/**
 * A label/value fact row for the sidebar footer.
 *
 * Args:
 *   label: Label.
 *   value: Value text.
 * Returns:
 *   Element.
 */
function fact(label, value) {
  return h("div.fact", null, h("span.label", null, label), h("span.num", null, value || "–"));
}

/** Render the app shell: sidebar navigation, top bar (title, connection, demo clock, theme, sign out), views. */
function renderShell() {
  const nav = h("nav.nav", { "aria-label": "Console sections" });
  for (const v of VIEWS) {
    const badge = h("span.nav-badge.hidden", { "aria-hidden": "true" });
    dom[`badge_${v.id}`] = badge;
    nav.append(h("a.nav-item", { href: `#${v.id}`, dataset: { view: v.id } }, icon(v.icon), h("span.nav-label", null, v.label), badge));
  }
  dom.conn = h("span.conn", { role: "status", "aria-live": "polite" });
  dom.title = h("h1.view-title");
  dom.sub = h("p.view-sub");
  dom.views = h("main.views", { id: "view-root", tabindex: "-1" });
  const clock = state.config.demo_clock
    ? h("span.chip.chip-outline.clock-chip", { title: "Demo clock: the time the agent works with (calling windows, callbacks)" },
      icon("clock"), h("span.num", null, fmtWhen(state.config.demo_clock)))
    : null;
  const signOutBtn = state.auth && state.auth.auth_required
    ? h("button.btn.btn-ghost.btn-sm", { type: "button", onclick: signOut, title: "Sign out" }, icon("logout"), h("span.hide-sm", null, "Sign out"))
    : null;
  const side = h("aside.sidebar", null,
    h("a.brand.side-brand", { href: pageHref("home") }, brandMark(),
      h("span.brand-name", null, "Marico", h("small", null, "GT Voice Agent"))),
    nav,
    // Decision: the demo clock is shown once, in the top bar (visible on every view), not again in the sidebar.
    h("div.side-foot", null,
      fact("Data as of", fmtDate(state.config.as_of)),
      h("span.chip.chip-saffron", { title: "Every retailer, product, price and stock number is synthetic" }, "Synthetic data"),
      h("button.btn.btn-ghost.btn-sm.reset-btn", { type: "button", onclick: resetDemo }, icon("reset"), "Reset demo data")));
  const top = h("header.topbar", null,
    h("div.top-title", null, dom.title, dom.sub),
    h("div.top-actions", null, dom.conn, clock, themeToggle(), signOutBtn));
  mount(app, MOCK ? mockBanner() : null, h("div.shell", null, side, h("div.main-col", null, top, dom.views)));
  app.classList.remove("app-loading");
  app.removeAttribute("aria-busy");
  setConn(state.conn);
  updateBadges();
}

/** Re-seed the demo database (rehearsals), after a confirmation. */
async function resetDemo() {
  const ok = await confirmDialog({ title: "Reset the demo data?", tone: "danger", confirmLabel: "Reset",
    body: "Re-seeds the database from the workbook: orders, records, escalations and call logs from earlier runs are cleared. Live phones stay connected." });
  if (!ok) return;
  try {
    await capi("/api/reset", { method: "POST", body: {} });
    state.plan = null;
    await loadPlan();
    toast({ kind: "ok", title: "Demo data reset", body: "Stock, orders and records are back to the workbook state." });
    refreshEscalationCount();
    showView(state.view);
  } catch (err) {
    toast({ kind: "bad", title: "Reset failed", body: errorReason(err).message });
  }
}

/**
 * Show the connection state of the live feed in the top bar.
 *
 * Args:
 *   status: "connecting" | "open" | "retrying" | "closed".
 *   info: {delay} for retrying.
 */
function setConn(status, info = null) {
  state.conn = status;
  if (!dom.conn) return;
  const map = {
    connecting: ["ringing", "Connecting…"],
    open: ["live", "Live"],
    retrying: ["ringing", info && info.delay ? `Reconnecting in ${Math.max(1, Math.round(info.delay / 1000))} s` : "Reconnecting…"],
    closed: ["dnc", "Offline"],
  };
  const [tone, text] = map[status] || map.connecting;
  dom.conn.title = status === "open" ? "Live updates are connected" : "Live updates are not connected; data may be stale";
  mount(dom.conn, chip(tone, text, { dot: true }));
}

/** Update the sidebar badges (live calls / online phones; open escalations). */
function updateBadges() {
  const live = dom.badge_live;
  if (live) {
    const active = store.list().filter((c) => !TERMINAL.has(c.status) && c.channel !== "text_sim").length;
    const online = state.devices.size;
    live.classList.toggle("hidden", !active && !online);
    live.classList.toggle("badge-live", active > 0);
    live.textContent = active ? `${active} live` : String(online);
    live.title = active ? `${active} call(s) in progress` : `${online} phone(s) online`;
  }
  const esc = dom.badge_escalations;
  if (esc) {
    const n = state.openEscalations;
    esc.classList.toggle("hidden", !n);
    esc.classList.add("badge-warn");
    esc.textContent = String(n || 0);
    esc.title = `${n || 0} open escalation(s)`;
  }
  const msg = dom.badge_messages;
  if (msg) {
    const n = (state.threads || []).filter((t) => t.needs_reply && t.status !== "closed").length;
    msg.classList.toggle("hidden", !n);
    msg.classList.add("badge-warn");
    msg.textContent = String(n);
    msg.title = `${n} conversation(s) need a reply`;
  }
}

// ============================================================================================ routing
/** Show the view named in the URL hash (default: live). */
function route() {
  let id = (window.location.hash || "#live").slice(1).split("?")[0];
  if (MOCK && !window.location.hash && ["text", "messages"].includes(new URLSearchParams(window.location.search).get("scene"))) id = "messages";
  // Decision: old #text links (the former Text simulator) land on Text messages, over a dead link.
  if (id === "text") {
    id = "messages";
    window.history.replaceState(null, "", "#messages");
  }
  showView(VIEWS.some((v) => v.id === id) ? id : "live");
}

/** Per-view build (once) and show (every time it opens) functions. */
const BUILDERS = {
  live: { build: buildLive, show: () => { renderDevices(); renderCalls(); } },
  planner: { show: renderPlanner },
  orders: { show: renderOrders },
  escalations: { show: renderEscalations },
  records: { show: renderRecords },
  insights: { show: renderInsights },
  messages: { build: buildMessages, show: showMessages },
};

/**
 * Switch to a view: update the nav, title and visible section; build it on first use, then refresh it.
 *
 * Args:
 *   id: View ID.
 */
function showView(id) {
  if (!dom.views) return;
  state.view = id;
  const v = VIEWS.find((x) => x.id === id);
  for (const a of document.querySelectorAll(".nav-item")) {
    if (a.dataset.view === id) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  }
  dom.title.textContent = v.title;
  dom.sub.textContent = v.sub;
  document.title = `${v.title} · Marico console`;
  let el = viewEls.get(id);
  if (!el) {
    el = h("section.view", { id: `view-${id}`, "aria-label": v.title, dataset: { view: id } });
    viewEls.set(id, el);
    dom.views.append(el);
    if (BUILDERS[id].build) BUILDERS[id].build(el);
  }
  for (const [vid, section] of viewEls) section.hidden = vid !== id;
  if (BUILDERS[id].show) BUILDERS[id].show(el);
}

// ============================================================================================ live feed
/** Open the reconnecting console socket. */
function connectFeed() {
  if (feed) feed.close();
  feed = new ReconnectingSocket("/ws/console", {
    onMessage: onFeed,
    onStatus: setConn,
    shouldReconnect: (ev) => {
      // 4401/4403/1008 = the server refused the session: show the sign-in card instead of retrying forever.
      if (ev && (ev.code === 4401 || ev.code === 4403 || ev.code === 1008)) {
        api("/api/auth/me").then((me) => {
          state.auth = me;
          if (me.auth_required && !me.authenticated) renderSignIn("Your session ended. Sign in again to continue.");
        }).catch(() => {});
        return false;
      }
      return true;
    },
  });
  feed.connect();
}

/**
 * Handle one message from the console socket.
 *
 * Args:
 *   msg: Parsed JSON message.
 */
function onFeed(msg) {
  if (!msg || !msg.type) return;
  switch (msg.type) {
    case "hello":
      state.devices = new Map((msg.devices || []).map((d) => [d.device_id, d]));
      for (const view of [...((msg.calls && msg.calls.active) || []), ...((msg.calls && msg.calls.recent) || [])]) store.seed(view);
      renderDevices();
      renderCalls();
      autoFocusActive();
      break;
    case "device.joined":
    case "device.status": {
      const d = msg.device;
      if (!d) break;
      const isNew = !state.devices.has(d.device_id);
      state.devices.set(d.device_id, d);
      if (msg.type === "device.joined" && isNew) {
        toast({ kind: "info", icon: "phone", title: `${d.retailer_name} is online`, timeout: 3500,
          body: `${d.retailer_id} · ${d.city || ""} · ${langInfo(d.language).native}` });
      }
      renderDevices();
      break;
    }
    case "device.left":
      if (msg.device) state.devices.delete(msg.device.device_id);
      renderDevices();
      break;
    case "records.changed":
      if ((msg.kinds || []).includes("DNCUpdate")) refreshDnc();
      onRecordsChanged();
      break;
    case "dnc.changed":
      applyDncState(msg.retailer_id, Boolean(msg.do_not_call));
      break;
    case "message.new":
      onMessageNew(msg);
      break;
    case "ping":
      break;
    default:
      if (msg.type.startsWith("call.")) store.apply(msg);
  }
  updateBadges();
}

/** Refresh views that show records after the feed reports a change (debounced). */
const onRecordsChanged = debounce(() => {
  refreshEscalationCount();
  if (["orders", "escalations", "records", "insights"].includes(state.view)) showView(state.view);
}, 700);

/** Focus the live panel on an active voice call when nothing (or a finished call) is shown. */
function autoFocusActive() {
  if (!livePanel) return;
  const current = livePanel.callId ? store.get(livePanel.callId) : null;
  if (current && !TERMINAL.has(current.status)) return;
  const active = store.list().find((c) => !TERMINAL.has(c.status) && c.channel !== "text_sim");
  if (active) livePanel.show(active.call_id);
}

store.addEventListener("change", (e) => {
  const { call, event, notices } = e.detail;
  for (const n of notices) toast(n);
  if (livePanel && call.channel !== "text_sim" && (event.type === "call.ringing" || event.type === "call.started")) {
    const current = livePanel.callId ? store.get(livePanel.callId) : null;
    if (state.ownCalls.has(call.call_id) || !current || TERMINAL.has(current.status)) {
      if (livePanel.callId !== call.call_id) livePanel.show(call.call_id);
    }
  }
  scheduleCalls();
  updateBadges();
});

// ============================================================================================ data loads
/** Load the public retailer list (names for records, the text simulator picker). */
async function loadRetailers() {
  try {
    state.retailers = await api("/api/public/retailers");
    state.retailerById = new Map(state.retailers.map((r) => [r.retailer_id, r]));
  } catch {
    state.retailers = [];
  }
}

/**
 * Load the call plan and index "why now" per retailer (the current window's row wins).
 *
 * Returns:
 *   The plan or null.
 */
async function loadPlan() {
  try {
    state.plan = await capi("/api/plan");
  } catch {
    return null;
  }
  const windows = Object.keys(state.plan.windows || {});
  const clock = String(state.config.demo_clock || "").slice(11, 16);
  state.currentWindow = windows.find((w) => {
    const [a, b] = w.split("-");
    return clock && a <= clock && clock < b;
  }) || null;
  state.planByRid = new Map();
  state.suppressedByRid = new Map();
  for (const w of windows) {
    const win = state.plan.windows[w];
    for (const row of win.plan || []) {
      const prev = state.planByRid.get(row.retailer);
      if (!prev || w === state.currentWindow || (prev.window !== state.currentWindow && row.score > prev.score)) {
        state.planByRid.set(row.retailer, { ...row, window: w });
      }
    }
    for (const s of win.suppressed || []) state.suppressedByRid.set(s.retailer, s.reason);
  }
  return state.plan;
}

/** Count open escalations for the sidebar badge. */
async function refreshEscalationCount() {
  try {
    const items = await capi("/api/escalations");
    state.openEscalations = items.filter((e) => e.status === "OPEN" || e.status === "ASSIGNED").length;
  } catch {
    state.openEscalations = null;
  }
  updateBadges();
}

// ============================================================================================ live view
/**
 * Build the Live calls view: online phones (with the agent-voice switch), calls this session, and the call panel.
 *
 * Decision: the voice choice is a compact switch in the phones card header, over a separate "Agent voice" card
 * with a description line, because it is a one-click setting made before a call and the space is worth more for
 * the phones list; the full voice description stays in each option's tooltip.
 *
 * Args:
 *   el: View element.
 */
function buildLive(el) {
  dom.devList = h("ul.device-list", { "aria-label": "Online retailers" });
  dom.devCount = h("span.count-pill.num", null, "0");
  dom.callList = h("ul.call-list", { "aria-label": "Calls this session" });
  const panelRoot = h("div.live-panel");
  mount(el, h("div.live-grid", null,
    h("div.live-left", null,
      h("section.card.side-section.devices-card", null,
        h("div.card-head.devices-head", null, h("h2.card-title", null, icon("users"), "Online retailers", dom.devCount),
          h("div.voice-row", null, h("span.faint.small", null, "Agent voice"), voicePicker())),
        dom.devList),
      h("section.card.side-section", null,
        h("div.card-head", null, h("h2.card-title", null, icon("phone"), "Calls this session")),
        dom.callList)),
    panelRoot));
  livePanel = new CallPanel(panelRoot, store, {
    mode: "live", onHangup: hangUp, onRedial: redial, empty: liveEmpty,
  });
  autoFocusActive();
}

/**
 * The agent-voice switch (radio group): Sanchita (female) / Aditya (male), synced across views.
 *
 * Returns:
 *   Element.
 */
function voicePicker() {
  const list = voices();
  if (!list.length) return h("span.faint.small", null, "Default voice");
  const group = h("div.voice-switch", { role: "radiogroup", "aria-label": "Agent voice for the next call" });
  // Mirror the selected voice in every switch on the page (Live calls and Text simulator share the choice).
  const sync = () => {
    for (const b of document.querySelectorAll(".voice-opt")) {
      const on = b.dataset.voice === state.voice;
      b.setAttribute("aria-checked", String(on));
      b.tabIndex = on ? 0 : -1;
    }
  };
  for (const v of list) {
    const gender = v.gender ? humanize(v.gender).toLowerCase() : "";
    const btn = h("button.voice-opt", { type: "button", role: "radio", dataset: { voice: v.id },
      title: `${v.name}${gender ? ` (${gender} voice)` : ""}${v.desc ? `: ${v.desc}` : ""}` },
    h("span.voice-ico", { class: v.gender === "male" ? "male" : "female" }, icon("wave")), h("span", null, v.name));
    btn.addEventListener("click", () => {
      state.voice = v.id;
      savePref("mgt-voice", v.id);
      sync();
    });
    btn.addEventListener("keydown", (e) => {
      const keys = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 };
      if (!(e.key in keys)) return;
      e.preventDefault();
      const i = list.findIndex((x) => x.id === state.voice);
      const next = list[(i + keys[e.key] + list.length) % list.length];
      state.voice = next.id;
      savePref("mgt-voice", next.id);
      sync();
      const target = group.querySelector(`[data-voice="${next.id}"]`);
      if (target) target.focus();
    });
    group.append(btn);
  }
  requestAnimationFrame(sync);
  return group;
}

/**
 * A short "why now" line for a plan row: due SKUs and the most overdue product (details in the tooltip).
 *
 * Args:
 *   row: Plan row with ``facts`` (and the sentence ``reasons``).
 * Returns:
 *   Text.
 */
function whyShort(row) {
  const f = row.facts;
  if (!f) return rupees((row.reasons || [])[0] || "");
  const more = f.top_due.length > 1 ? ` +${f.due_skus - 1} more` : "";
  return `${f.due_skus} SKUs due · ${f.top_due[0] || ""}${more}`;
}

/**
 * The online device for a retailer, preferring an idle one.
 *
 * Args:
 *   rid: Retailer ID.
 * Returns:
 *   DeviceView or null.
 */
function deviceFor(rid) {
  const devs = [...state.devices.values()].filter((d) => d.retailer_id === rid);
  return devs.find((d) => d.status === "idle") || devs[0] || null;
}

/**
 * The Call button for a device (explains why it is disabled).
 *
 * Args:
 *   d: DeviceView.
 *   small: Compact variant for tables.
 * Returns:
 *   Button element.
 */
function callButton(d, small = true) {
  if (d.do_not_call) {
    // Decision: an enabled "Allow calls…" admin action over a disabled "Do not call" button, because staff must be
    // able to record a retailer's re-consent (e.g. "call me through an executive") where they see the shop.
    return h("button.btn.btn-soft.btn-sm.btn-dnc", { type: "button", "aria-label": `Allow calls to ${d.retailer_name} again`,
      title: "On the do-not-call list: the agent never calls this shop. Click to allow calls again (recorded with your name and reason).",
      onclick: () => openDncDialog(d.retailer_id, false) }, icon("shield"), "Allow calls…");
  }
  const placing = state.placing.has(d.device_id);
  const busy = d.status !== "idle";
  if (busy && !placing && d.call_id) {
    return h("button.btn.btn-soft", { class: small ? "btn-sm" : null, type: "button", "aria-label": `Open the call with ${d.retailer_name}`,
      onclick: () => {
        if (state.view !== "live") window.location.hash = "#live";
        if (livePanel && store.get(d.call_id)) livePanel.show(d.call_id);
        renderCalls();
      } }, icon("live"), "Open");
  }
  const label = placing ? "Calling…" : d.status === "ringing" ? "Ringing…" : d.status === "in_call" ? "On call" : "Call";
  return h("button.btn.btn-primary", { class: small ? "btn-sm" : null, type: "button", disabled: busy || placing,
    onclick: () => placeCall(d), "aria-label": `Call ${d.retailer_name}` },
  placing ? h("span.spinner", { "aria-hidden": "true" }) : icon("phone"), label);
}

/**
 * Render the online retailer cards (sorted: calls in progress, then by priority, do-not-call last).
 *
 * Decision: two lines per phone (name + language; city, why now and priority) with the call state carried by the
 * button and the card's edge colour, over a separate status chip, "online for" time and a boxed "why now" row,
 * so more phones fit on screen and the Call button is the only action to look for.
 */
function renderDevices() {
  if (!dom.devList) return;
  const devs = [...state.devices.values()].sort((a, b) => {
    // Sort key: calls in progress first, then idle phones, do-not-call retailers last.
    const rank = (d) => (d.do_not_call ? 3 : d.status === "idle" ? 1 : 0);
    const pa = state.planByRid.get(a.retailer_id);
    const pb = state.planByRid.get(b.retailer_id);
    return rank(a) - rank(b) || (pb ? pb.score : -1) - (pa ? pa.score : -1) || String(a.retailer_id).localeCompare(b.retailer_id);
  });
  dom.devCount.textContent = String(devs.length);
  if (!devs.length) {
    mount(dom.devList, h("li.device-empty", null,
      h("span.pulse.waiting-dot", null, h("span.ring-wave"), h("span.ring-wave"), h("span.dot-core")),
      h("div", null, h("b", null, "No phones online yet"),
        h("p.faint", null, "Open the retailer page on a phone and join as a shop. It appears here at once."))));
  } else {
    mount(dom.devList, devs.map((d) => {
      const plan = state.planByRid.get(d.retailer_id);
      const suppressed = state.suppressedByRid.get(d.retailer_id);
      let why = null;
      let tip = `${d.retailer_id}${d.city ? ` · ${d.city}` : ""} · online ${since(d.joined_at)}`;
      if (d.do_not_call) {
        why = h("span.why-dnc", null, "Do not call");
      } else if (plan) {
        why = h("span.why-text", null, whyShort(plan));
        tip += `\nPriority ${Math.round(plan.score)} of 100 (${plan.window})\n${plan.reasons.map(rupees).join("\n")}`;
      } else if (suppressed) {
        why = h("span.faint", null, suppressed === "NO_DUE_SKU_IN_STOCK" ? "No due SKU in stock" : humanize(suppressed));
      }
      return h("li.device", { class: `is-${d.status}${d.do_not_call ? " is-dnc" : ""}`, dataset: { device: d.device_id }, title: tip },
        avatar(d.retailer_id, d.retailer_name, "sm"),
        h("div.device-main", null,
          h("div.device-top", null, h("b.device-name", null, d.retailer_name), langBadge(d.language, { small: true })),
          h("div.device-meta", null, d.city ? h("span", null, d.city) : null, why)),
        h("div.device-cta", null, callButton(d)));
    }));
  }
  if (livePanel && !livePanel.callId) livePanel.showEmpty();
}

/** Re-render the calls list soon (many events can arrive in a burst). */
const scheduleCalls = debounce(() => renderCalls(), 120);

/** Render "Calls this session" (live ones first, then the most recent). */
function renderCalls() {
  if (!dom.callList) return;
  const calls = store.list().slice(0, 10);
  if (!calls.length) {
    mount(dom.callList, h("li.call-empty.faint", null, "Calls you place (and text calls) appear here."));
    return;
  }
  mount(dom.callList, calls.map((c) => {
    const focused = livePanel && livePanel.callId === c.call_id;
    const dur = c.startedAt ? Math.round(((c.endedAt || Date.now()) - c.startedAt) / 1000) : null;
    return h("li", null, h("button.call-row", {
      type: "button", "aria-current": focused ? "true" : null,
      onclick: () => {
        if (livePanel) {
          livePanel.show(c.call_id);
          renderCalls();
        }
      },
    },
    avatar(c.retailer_id || c.call_id, c.retailer_name || "?", "sm"),
    h("span.call-row-main", null, h("b", null, c.retailer_name || c.retailer_id || "Call"),
      h("span.faint", null, [c.channel === "text_sim" ? "Text" : "Voice", dur !== null && TERMINAL.has(c.status) ? `${Math.floor(dur / 60)}:${String(dur % 60).padStart(2, "0")}` : null].filter(Boolean).join(" · "))),
    callStatusChip(c)));
  }));
}

/**
 * The empty state of the live panel (changes with whether phones are online).
 *
 * Returns:
 *   Element.
 */
function liveEmpty() {
  const n = [...state.devices.values()].filter((d) => !d.do_not_call).length;
  const url = `${window.location.origin}${pageHref("retailer")}`;
  return h("div.empty.live-empty", null,
    h("div.empty-art.big", null, h("span.pulse", null, h("span.ring-wave"), h("span.ring-wave"), icon(n ? "phone" : "headset"))),
    h("h3", null, n ? "Pick a retailer and press Call" : "Waiting for a retailer's phone"),
    h("p", null, n
      ? "The phone rings with Marico's AI sales assistant. Captions, the cart and the confirmed order appear here as the call happens."
      : "Open the retailer page on a phone, pick a shop and keep the screen on. It shows up on the left the moment it joins."),
    h("div.join-hint", null, h("span.label", null, "Retailer page"), h("code.mono", null, url),
      h("button.btn.btn-ghost.btn-sm", { type: "button", onclick: async () => {
        const ok = await copyText(url);
        toast({ kind: ok ? "ok" : "bad", title: ok ? "Link copied" : "Copy failed", timeout: 2200 });
      } }, icon("copy"), "Copy")));
}

/**
 * Pre-call warnings (E03) from a 409 "precall_warning" answer, or null for any other error.
 *
 * Args:
 *   err: ApiError.
 * Returns:
 *   [{code, message}] or null.
 */
function precallWarnings(err) {
  const detail = err && err.detail;
  if (err && err.status === 409 && detail && detail.reason === "precall_warning" && Array.isArray(detail.warnings)) {
    return detail.warnings;
  }
  return null;
}

/**
 * Ask the operator whether to call despite pre-call warnings (outside the shop's preferred window, called recently).
 *
 * Decision: warn and let a person decide, over refusing outright, because a retailer may have asked for this call;
 * the override is stored on the call log as an audit flag (E03). Hard rules (do-not-call, 09:00-21:00) never ask.
 *
 * Args:
 *   name: Retailer name.
 *   warnings: [{code, message}] from the server.
 * Returns:
 *   Promise of true when the operator chose "Call anyway".
 */
async function confirmPrecall(name, warnings) {
  const body = `${warnings.map((w) => w.message).join(" ")} Calling anyway is recorded on the call log for audit.`;
  const ok = await confirmDialog({ title: `Call ${name} anyway?`, body, confirmLabel: "Call anyway", tone: "primary" });
  return Boolean(ok);
}

/**
 * Ring a phone: POST /api/live/call and explain refusals in plain words.
 *
 * Args:
 *   d: DeviceView.
 *   override: Confirmed despite pre-call warnings (sent after the operator chose "Call anyway").
 */
async function placeCall(d, override = false) {
  if (state.placing.has(d.device_id)) return;
  ringback.prime(); // inside the Call click: browsers then allow the ringback to start when the ring begins
  state.placing.add(d.device_id);
  renderDevices();
  let retry = false;
  try {
    const body = { device_id: d.device_id, voice: state.voice };
    if (override) body.override = true;
    const res = await capi("/api/live/call", { body });
    state.ownCalls.add(res.call_id);
    store.ensure(res.call_id, { city: d.city, language: langInfo(d.language).code || d.language, channel: "voice_ws" });
    store.apply({ type: "call.ringing", call_id: res.call_id, device_id: d.device_id, retailer_id: d.retailer_id,
      retailer_name: d.retailer_name, voice: state.voice, expires_in: state.config.ring_timeout_s || 30 });
    if (state.view !== "live") window.location.hash = "#live";
    if (livePanel && livePanel.callId !== res.call_id) livePanel.show(res.call_id);
  } catch (err) {
    const { reason, message } = errorReason(err);
    const name = d.retailer_name || d.retailer_id;
    const warnings = precallWarnings(err);
    if (warnings && !override) {
      retry = await confirmPrecall(name, warnings);
    } else if (reason === "outside_calling_hours") {
      toast({ kind: "warn", icon: "clock", title: "Outside calling hours", body: "Calls are placed only between 09:00 and 21:00. The server blocked the call." });
    } else if (err.status === 403 || reason === "do_not_call") {
      toast({ kind: "bad", icon: "shield", title: `${name} is on the do-not-call list`, body: "The agent never calls this shop. The server blocked the call." });
    } else if (reason === "busy") {
      toast({ kind: "warn", icon: "phone", title: `${name} is already on a call`, body: "Wait for that call to end, or ring another retailer." });
    } else if (reason === "too_many_calls") {
      toast({ kind: "warn", icon: "phone", title: "Too many calls at once", body: "The demo runs a few calls at a time. Wait for one to end, then try again." });
    } else if (err.status === 404) {
      toast({ kind: "warn", icon: "phone", title: "That phone went offline", body: "Ask the retailer to reopen the page and join again." });
    } else if (err.status !== 401) {
      toast({ kind: "bad", title: "Could not place the call", body: message });
    }
  } finally {
    state.placing.delete(d.device_id);
    renderDevices();
  }
  if (retry) await placeCall(d, true);
}

/** Play the ringback while any call this console placed is ringing; stop it otherwise. */
function syncRingback() {
  const ringing = store.list().some((c) => c.status === "ringing" && state.ownCalls.has(c.call_id));
  if (ringing) ringback.start();
  else if (ringback.ringing) ringback.stop();
}

/**
 * Hang up (or cancel a ringing call) from the console.
 *
 * Args:
 *   call: Call state.
 */
async function hangUp(call) {
  try {
    await capi(`/api/live/hangup/${encodeURIComponent(call.call_id)}`, { method: "POST", body: {} });
  } catch (err) {
    if (err.status === 404) {
      store.apply({ type: "call.ended", call_id: call.call_id, reason: "console_hung_up" });
    } else if (err.status !== 401) {
      toast({ kind: "bad", title: "Could not hang up", body: errorReason(err).message });
    }
  }
}

/**
 * Call the same phone again (if it is still online).
 *
 * Args:
 *   call: Finished call state.
 */
function redial(call) {
  const d = (call.device_id && state.devices.get(call.device_id)) || deviceFor(call.retailer_id);
  if (!d) {
    toast({ kind: "warn", icon: "phone", title: "That phone is offline", body: "Ask the retailer to reopen the page and join again." });
    return;
  }
  placeCall(d);
}

// ============================================================================================ planner
/**
 * The planner's compact "why now": due SKUs with the most overdue product, then the typical order, cross-sell
 * options and any blockers (out-of-stock due SKUs, a due callback, an open complaint).
 *
 * Decision: two short lines built from the plan row's structured facts, over the planner's full sentences with
 * due ratios (three wrapped bullets per row), so a sales rep can scan the list; the sentences stay in the tooltip.
 *
 * Args:
 *   row: Plan row.
 * Returns:
 *   Element.
 */
function whyNow(row) {
  const f = row.facts;
  if (!f) return h("span", null, rupees((row.reasons || [])[0] || ""));
  const flags = [];
  if (f.callback_due) flags.push(chip("accent", `Callback due ${fmtWhen(f.callback_due)}`, { icon: "calendar" }));
  if (f.open_complaint) flags.push(chip("saffron", "Open complaint", { icon: "flag" }));
  if (f.oos_due) flags.push(chip("saffron", `${f.oos_due} due SKU${f.oos_due > 1 ? "s" : ""} out of stock`, { icon: "package" }));
  const extra = f.top_due.length > 1 ? `, ${f.top_due[1]}${f.due_skus > 2 ? ` +${f.due_skus - 2}` : ""}` : "";
  return h("div.why-now", null,
    h("div.why-main", null, h("b", null, `${f.due_skus} of ${f.skus} SKUs due`), h("span", null, ` · ${f.top_due[0] || ""}${extra}`)),
    h("div.why-sub.faint", null, `Typical order ${fmtINR(f.typical_order_inr)}`,
      f.cross_sell_options ? ` · ${f.cross_sell_options} cross-sell option${f.cross_sell_options > 1 ? "s" : ""}` : ""),
    flags.length ? h("div.why-flags", null, flags) : null);
}

/**
 * Render the call planner for the selected window.
 *
 * Args:
 *   el: View element.
 * Returns:
 *   Promise.
 */
function renderPlanner(el) {
  return load(el, async () => state.plan || (await loadPlan()), (plan) => {
    if (!plan) throw new Error("The plan is unavailable.");
    const windows = Object.keys(plan.windows || {});
    const sel = windows.includes(state.plannerWindow) ? state.plannerWindow
      : windows.includes(state.currentWindow) ? state.currentWindow : windows[0];
    state.plannerWindow = sel;
    const w = plan.windows[sel] || { plan: [], suppressed: [], eligible: 0 };
    const tabs = h("div.seg", { role: "tablist", "aria-label": "Calling window" }, windows.map((win) => h("button.seg-btn", {
      type: "button", role: "tab", "aria-selected": String(win === sel),
      onclick: () => {
        state.plannerWindow = win;
        renderPlanner(el);
      },
    }, h("span.num", null, win.replace("-", " – ")), win === state.currentWindow ? h("span.seg-now", null, "now") : null,
    h("span.seg-count.num", null, String(plan.windows[win].eligible)))));
    const rows = w.plan.map((row, i) => {
      const d = deviceFor(row.retailer);
      const c = row.components || {};
      const parts = [["Urgency", c.urgency], ["Value", c.value], ["Opportunity", c.opportunity], ["Relationship", c.relationship],
        ["Recency", c.recency]].filter(([, v]) => typeof v === "number").map(([k, v]) => `${k} ${fmtPct(v)}`);
      if (c.oos_penalty_share) parts.push(`Out-of-stock share ${fmtPct(c.oos_penalty_share)}`);
      return h("tr", null,
        h("td.num.rank", null, String(i + 1)),
        h("td", null, h("div.who", null, avatar(row.retailer, row.name, "sm"),
          h("div", null, h("b", null, row.name), h("div.faint", null, `${row.retailer} · ${row.city}`)))),
        h("td", null, langBadge(row.language, { small: true })),
        h("td.prio", { title: parts.join("\n") }, h("div.prio-cell", null, meter(row.score / 100, `Priority ${row.score}`),
          h("b.num", null, String(Math.round(row.score))))),
        h("td.why-cell", { title: (row.reasons || []).map(rupees).join("\n") }, whyNow(row)),
        h("td.act", null, d ? callButton(d) : h("span.offline.faint", { title: "This retailer's phone has not joined the demo" }, "Offline")));
    });
    const sup = w.suppressed || [];
    mount(el,
      h("div.toolbar", null, tabs,
        h("p.toolbar-note.muted", null, `${w.eligible} to call · ${sup.length} not called · data as of ${plan.as_of}`)),
      h("section.card.table-card", null, rows.length ? h("div.table-wrap", null, h("table.table.plan-table", null,
        h("thead", null, h("tr", null, h("th.num", null, "#"), h("th", null, "Retailer"), h("th", null, "Language"),
          h("th", null, "Priority"), h("th", null, "Why now"), h("th", null, h("span.sr-only", null, "Action")))),
        h("tbody", null, rows)))
        : h("div.empty", null, h("h3", null, "Nobody to call in this window"), h("p", null, "Every retailer here is suppressed (see below)."))),
      sup.length ? h("section.card.card-pad.suppressed", null,
        h("div.section-title", null, "Not called in this window"),
        sup.some((s) => s.reason === "DO_NOT_CALL") ? h("ul.dnc-list", { "aria-label": "Do-not-call retailers" },
          sup.filter((s) => s.reason === "DO_NOT_CALL").map((s) => dncRow(s.retailer, s.dnc))) : null,
        h("div.chip-row", null, sup.filter((s) => s.reason !== "DO_NOT_CALL").map((s) => {
          const r = who(s.retailer);
          const label = s.reason === "NO_DUE_SKU_IN_STOCK" ? "No due SKU in stock" : humanize(s.reason);
          return chip("ended", `${s.retailer} · ${r.name} · ${label}`, { icon: s.reason === "RECENTLY_CALLED" ? "clock" : "package" });
        }))) : null);
  });
}

// ============================================================================================ orders
/**
 * Save a Blob as a download.
 *
 * Args:
 *   blob: File content.
 *   name: File name.
 */
function saveBlob(blob, name) {
  const url = URL.createObjectURL(blob);
  const a = h("a", { href: url, download: name });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 2000);
}

/**
 * Download an export file from the server (Excel or CSV), keeping the session rules of every other API call.
 *
 * Decision: fetch + Blob over a plain link, so an expired session shows the sign-in card (like any other call)
 * instead of downloading a JSON error page; the server names the file (Content-Disposition).
 * In mock mode (no server) the mock layer builds a CSV of the same tables in the browser.
 *
 * Args:
 *   path: Export URL, e.g. "/api/export/orders.xlsx".
 *   btn: The clicked button (disabled while the file is prepared).
 */
async function downloadExport(path, btn) {
  const ext = path.split(".").pop();
  btn.disabled = true;
  try {
    if (MOCK) {
      const mock = await import("./mock.js");
      const file = mock.mockExport(path);
      saveBlob(file.blob, file.name);
      if (file.note) toast({ kind: "info", title: "Mock mode", body: file.note, timeout: 4000 });
      return;
    }
    const res = await fetch(path, { credentials: "same-origin" });
    if (res.status === 401 && state.auth && state.auth.auth_required) {
      renderSignIn("Your session ended. Sign in again to continue.");
      return;
    }
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const cd = res.headers.get("Content-Disposition") || "";
    const m = /filename="([^"]+)"/.exec(cd);
    saveBlob(await res.blob(), m ? m[1] : `marico-export.${ext}`);
    toast({ kind: "ok", icon: "download", title: ext === "xlsx" ? "Excel file downloaded" : "CSV file downloaded", timeout: 2500 });
  } catch (err) {
    toast({ kind: "bad", title: "Download failed", body: errorReason(err).message });
  } finally {
    btn.disabled = false;
  }
}

/**
 * The "Excel" and "CSV" download buttons for an export.
 *
 * Args:
 *   base: Export path without the extension, e.g. "/api/export/orders".
 *   what: What is exported, for the tooltips ("orders", "insights").
 * Returns:
 *   Element.
 */
function exportButtons(base, what) {
  const make = (ext, label) => {
    const btn = h("button.btn.btn-soft.btn-sm", { type: "button", title: `Download the ${what} as ${label}` },
      icon("download"), label);
    btn.addEventListener("click", () => downloadExport(`${base}.${ext}`, btn));
    return btn;
  };
  return h("div.export-btns", { role: "group", "aria-label": `Download the ${what}` }, make("xlsx", "Excel"), make("csv", "CSV"));
}

/** Plain-words names of who added an order line. */
const LINE_SOURCES = { retailer: "Retailer asked", recommendation: "Agent suggestion", cross_sell: "Cross-sell" };

/**
 * Render the confirmed orders for a sales rep: who ordered what, for how much; rows expand to the lines.
 *
 * Decision: a sales view (shop, items, units, value, margin) with Excel/CSV downloads, over the raw order JSON,
 * because reps read and share orders in spreadsheets; the JSON stays one click away under "Technical details"
 * for the integration team (it is what the order system receives).
 *
 * Args:
 *   el: View element.
 * Returns:
 *   Promise.
 */
function renderOrders(el) {
  return load(el, () => capi("/api/records"), (data) => {
    const orders = [...(data.orders || [])].sort((a, b) => String(b.created_at).localeCompare(String(a.created_at)));
    const total = orders.reduce((s, o) => s + Number(o.order_value_inr || 0), 0);
    const units = orders.reduce((s, o) => s + Number(o.total_units || 0), 0);
    if (!orders.length) {
      mount(el, h("div.empty.card", null, h("div.empty-art", null, icon("orders")), h("h3", null, "No confirmed orders yet"),
        h("p", null, "An order appears here once the retailer confirms the read-back on a call.")));
      return;
    }
    const rows = [];
    for (const o of orders) {
      const r = who(o.retailer_id);
      const detail = h("tr.detail-row.hidden", null, h("td", { colspan: "6" }, orderDetail(o)));
      const agentLines = o.lines.filter((l) => l.source !== "retailer").length;
      const row = h("tr.click-row", { tabindex: "0", "aria-expanded": "false" },
        h("td.nowrap", null, fmtWhen(o.created_at)),
        h("td", null, h("div.who", null, avatar(o.retailer_id, o.retailer_name || r.name, "sm"),
          h("div", null, h("b", null, o.retailer_name || r.name), h("div.faint", null, [o.retailer_id, r.city].filter(Boolean).join(" · "))))),
        h("td.items", null, h("div.item-chips", null, o.lines.map((l) => h("span.item-chip", { class: l.source !== "retailer" ? "is-agent" : null,
          title: LINE_SOURCES[l.source] || l.source }, `${l.product_name} ${l.pack_size}`, h("b.num", null, `× ${l.quantity_units}`)))),
        agentLines ? h("div.faint.small", null, `${agentLines} line${agentLines > 1 ? "s" : ""} from agent suggestions`) : null),
        h("td.num", null, String(o.total_units)),
        h("td.num", null, h("b", null, fmtINR(o.order_value_inr))),
        h("td", null, h("span.chev", { "aria-hidden": "true" }, icon("chevdown"))));
      // Show or hide the order's detail row and keep aria-expanded in step.
      const toggle = () => {
        const open = detail.classList.toggle("hidden") === false;
        row.setAttribute("aria-expanded", String(open));
      };
      row.addEventListener("click", toggle);
      row.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          toggle();
        }
      });
      rows.push(row, detail);
    }
    mount(el,
      h("div.toolbar", null,
        h("div.toolbar-stats", null, h("span.big-num.num", null, String(orders.length)), h("span.muted", null, orders.length === 1 ? "order" : "orders"),
          h("span.sep", { "aria-hidden": "true" }), h("span.big-num.num", null, fmtINR(total)), h("span.muted", null, "at billing price"),
          h("span.sep", { "aria-hidden": "true" }), h("span.big-num.num", null, fmtNum(units)), h("span.muted", null, "units")),
        exportButtons("/api/export/orders", "orders")),
      h("section.card.table-card", null, h("div.table-wrap", null, h("table.table.orders-table", null,
        h("thead", null, h("tr", null, h("th", null, "Time"), h("th", null, "Retailer"), h("th", null, "Items"), h("th.num", null, "Units"),
          h("th.num", null, "Value"), h("th", null, h("span.sr-only", null, "Details")))),
        h("tbody", null, rows)))),
      h("p.faint.footnote", null, "Click an order to see its lines, margins and how the retailer confirmed it. "
        + "Excel has an Orders sheet and an Order lines sheet; the CSV has one row per order line."));
  });
}

/**
 * The expanded order: lines with rate, MRP, margin and who added them, the confirmation, and (collapsed) the JSON.
 *
 * Args:
 *   o: Order JSON.
 * Returns:
 *   Element.
 */
function orderDetail(o) {
  const copyBtn = h("button.btn.btn-ghost.btn-sm", { type: "button", onclick: async (e) => {
    e.stopPropagation();
    const ok = await copyText(JSON.stringify(o, null, 2));
    toast({ kind: ok ? "ok" : "bad", title: ok ? "Order JSON copied" : "Copy failed", timeout: 2200 });
  } }, icon("copy"), "Copy JSON");
  const margin = o.lines.reduce((s, l) => s + (l.mrp_inr - l.unit_price_inr) * l.quantity_units, 0);
  return h("div.order-detail", null,
    h("table.table.lines-table", null,
      h("thead", null, h("tr", null, h("th", null, "Product"), h("th.num", null, "Qty"), h("th.num", null, "Rate"), h("th.num", null, "MRP"),
        h("th.num", null, "Retailer margin"), h("th.num", null, "Value"), h("th", null, "Added by"))),
      h("tbody", null, o.lines.map((l) => h("tr", null,
        h("td", null, h("b", null, `${l.product_name} ${l.pack_size}`), h("div.faint", null, l.brand)),
        h("td.num", null, `${l.quantity_units} ${l.selling_unit || ""}`),
        h("td.num", null, fmtINR(l.unit_price_inr)), h("td.num", null, fmtINR(l.mrp_inr)),
        h("td.num", null, fmtINR((l.mrp_inr - l.unit_price_inr) * l.quantity_units)),
        h("td.num", null, h("b", null, fmtINR(l.line_value_inr))),
        h("td", null, chip(l.source === "retailer" ? "" : "accent", LINE_SOURCES[l.source] || humanize(l.source)))))),
      h("tfoot", null, h("tr", null, h("td", null, h("b", null, "Total")), h("td.num", null, h("b", null, String(o.total_units))),
        h("td"), h("td"), h("td.num", null, fmtINR(margin)), h("td.num", null, h("b", null, fmtINR(o.order_value_inr))), h("td")))),
    h("div.order-side", null,
      h("dl.order-facts", null,
        h("dt", null, "Confirmed by"), h("dd", null, o.confirmation ? `“${o.confirmation.utterance}”` : "–"),
        h("dt", null, "Language"), h("dd", null, langInfo(o.language).name || o.language || "–"),
        h("dt", null, "Channel"), h("dd", null, channelLabel(o.channel)),
        h("dt", null, "Distributor"), h("dd", null, o.distributor_id),
        h("dt", null, "Order ID"), h("dd.mono", null, String(o.order_id).slice(0, 8))),
      h("details.tech", null,
        h("summary", null, "Technical details (order JSON sent to the order system)"),
        h("div.row.between", null, h("span.faint.small", null, `Idempotency key ${o.idempotency_key}`), copyBtn),
        jsonView(o))));
}

// ============================================================================================ escalations
/**
 * The name of the person working the escalation queue (saved locally).
 *
 * Returns:
 *   Name.
 */
function actorName() {
  return loadPref("mgt-actor", "Marico reviewer") || "Marico reviewer";
}

/**
 * Render the escalation queue with filters and actions.
 *
 * Args:
 *   el: View element.
 * Returns:
 *   Promise.
 */
function renderEscalations(el) {
  return load(el, () => capi("/api/escalations"), (items) => {
    // An escalation still needs work while it is OPEN or ASSIGNED.
    const isOpen = (e) => e.status === "OPEN" || e.status === "ASSIGNED";
    state.openEscalations = items.filter(isOpen).length;
    updateBadges();
    const filters = [["open", "Open", items.filter(isOpen)], ["closed", "Resolved or closed", items.filter((e) => !isOpen(e))], ["all", "All", items]];
    const current = filters.find((f) => f[0] === state.escFilter) || filters[0];
    const actor = h("input.input.input-sm", { type: "text", value: actorName(), "aria-label": "Acting as", maxlength: "40",
      onchange: (e) => savePref("mgt-actor", e.target.value.trim() || "Marico reviewer") });
    const list = current[2].length ? current[2].map((e) => escalationCard(e, el))
      : [h("div.empty.card", null, h("div.empty-art", null, icon("checkcircle")),
        h("h3", null, state.escFilter === "open" ? "Nothing waiting for a person" : "No escalations here"),
        h("p", null, "When the agent hands a call to a person (a complaint, a human request, a mishearing it could not resolve), the packet lands here."))];
    mount(el,
      h("div.toolbar", null,
        h("div.seg", { role: "tablist", "aria-label": "Filter escalations" }, filters.map(([id, label, arr]) => h("button.seg-btn", {
          type: "button", role: "tab", "aria-selected": String(id === current[0]),
          onclick: () => {
            state.escFilter = id;
            renderEscalations(el);
          },
        }, label, h("span.seg-count.num", null, String(arr.length))))),
        h("label.actor", null, h("span.label", null, "Acting as"), actor)),
      h("div.esc-list", null, list));
  });
}

/**
 * One escalation packet as a card (summary, facts, last turns, history, actions).
 *
 * Args:
 *   e: Escalation record.
 *   el: View element (re-rendered after an action).
 * Returns:
 *   Element.
 */
function escalationCard(e, el) {
  const r = who(e.retailer_id);
  const urgency = { high: ["dnc", "High"], normal: ["saffron", "Normal"], low: ["ended", "Low"] }[e.urgency] || ["ended", humanize(e.urgency)];
  const statusTone = { OPEN: "ringing", ASSIGNED: "accent", RESOLVED: "live", CLOSED_NO_ACTION: "ended" }[e.status] || "ended";
  const statusText = e.status === "CLOSED_NO_ACTION" ? "Closed, no action" : humanize(e.status);
  // Assign, resolve or close this escalation (resolve and close ask for a note), then refresh the queue.
  const act = async (action) => {
    let note = null;
    if (action !== "assign") {
      const res = await confirmDialog({
        title: action === "resolve" ? "Resolve this escalation?" : "Close without action?",
        body: action === "resolve" ? "Record what was done for the retailer. The note is kept with the packet."
          : "Use this when nothing needs doing (e.g. the retailer sorted it out). Add a short reason.",
        confirmLabel: action === "resolve" ? "Resolve" : "Close", tone: action === "resolve" ? "success" : "primary", note: true,
        notePlaceholder: action === "resolve" ? "e.g. Called back, sent 2 missing bottles with the next delivery" : "e.g. Retailer confirmed the stock arrived",
      });
      if (!res) return;
      note = res.note;
    }
    try {
      await capi(`/api/escalations/${e._id}`, { body: { action, actor: actorName(), note } });
      toast({ kind: "ok", title: action === "assign" ? `Assigned to ${actorName()}` : action === "resolve" ? "Escalation resolved" : "Escalation closed", timeout: 3000 });
      renderEscalations(el);
    } catch (err) {
      if (err.status !== 401) toast({ kind: "bad", title: "Action failed", body: errorReason(err).message });
    }
  };
  const open = e.status === "OPEN" || e.status === "ASSIGNED";
  const turns = Array.isArray(e.last_turns) ? e.last_turns : [];
  return h("article.card.esc-card", { class: `${e.overdue ? "overdue" : ""} urg-${e.urgency}` },
    h("header.esc-head", null,
      avatar(e.retailer_id, r.name),
      h("div.esc-who", null, h("b", null, humanize(e.reason)), h("div.faint", null, `${r.name} · ${e.retailer_id}${r.city ? ` · ${r.city}` : ""}`)),
      h("div.esc-chips", null, chip(urgency[0], `${urgency[1]} urgency`), chip(statusTone, statusText),
        e.overdue ? chip("dnc", "Overdue", { icon: "clock" }) : null)),
    h("div.esc-body", null,
      h("ul.esc-summary", null, (e.summary || []).map((s) => h("li", null, s))),
      e.open_questions && e.open_questions.length ? h("div.esc-q", null, h("span.section-title", null, "Open questions"),
        h("ul", null, e.open_questions.map((q) => h("li", null, q)))) : null,
      h("dl.esc-facts", null,
        h("dt", null, "Created"), h("dd", null, fmtWhen(e.created_at)),
        h("dt", null, "Due"), h("dd", null, fmtWhen(e.due_at)),
        h("dt", null, "Language"), h("dd", null, langBadge(e.language, { small: true })),
        e.preferred_callback_time ? [h("dt", null, "Callback"), h("dd", null, fmtWhen(e.preferred_callback_time))] : null,
        e.assigned_to ? [h("dt", null, "Assigned to"), h("dd", null, e.assigned_to)] : null,
        e.resolution_note ? [h("dt", null, "Note"), h("dd", null, e.resolution_note)] : null,
        h("dt", null, "Call"), h("dd.mono", null, e.call_id)),
      turns.length ? h("details.esc-turns", null, h("summary", null, `Last ${turns.length} turns of the call`),
        h("div.mini-bubbles", null, turns.map((t) => {
          const agent = (t.role || t.speaker) === "agent";
          return h("div.mini-bubble", { class: agent ? "agent" : "user" },
            h("span.who", null, agent ? "Agent" : "Retailer"), h("p", { lang: langInfo(t.language).tag || null }, t.text));
        }))) : null,
      e.history && e.history.length ? h("ol.esc-history", null, e.history.map((x) => h("li", null,
        h("b", null, humanize(x.action)), ` by ${x.actor}`, h("span.faint", null, ` · ${fmtWhen(x.at)}`), x.note ? h("div.faint", null, x.note) : null))) : null),
    open ? h("footer.esc-actions", null,
      e.status === "OPEN" || e.assigned_to !== actorName()
        ? h("button.btn.btn-soft.btn-sm", { type: "button", onclick: () => act("assign") }, icon("user"), e.status === "OPEN" ? "Assign to me" : "Take over")
        : null,
      h("button.btn.btn-success.btn-sm", { type: "button", onclick: () => act("resolve") }, icon("checkcircle"), "Resolve…"),
      h("button.btn.btn-ghost.btn-sm", { type: "button", onclick: () => act("close") }, icon("x"), "Close, no action…")) : null);
}

// ============================================================================================ records
/**
 * A one-line summary of a record, by kind.
 *
 * Args:
 *   r: Record dict.
 * Returns:
 *   Text.
 */
function recordSummary(r) {
  switch (r._kind) {
    case "CallbackTask":
      return `Call back ${fmtWhen(r.due_at)} · ${humanize(r.reason)}${r.requested_text ? ` (“${r.requested_text}”)` : ""} · owner: ${r.owner}`;
    case "ComplaintTicket":
      return `${humanize(r.type)} · ${r.sku_id || "SKU ?"} · order ${r.order_ref || "–"} · expected ${r.expected_qty ?? "–"}, got ${r.reported_qty ?? "–"}`;
    case "DemandGap":
      return `${r.sku_id} · ${r.requested_qty ?? "?"} wanted · ${humanize(r.reason)}${r.distributor_id ? ` at ${r.distributor_id}` : ""}`;
    case "DNCUpdate": {
      const by = r.call_id ? " on a call" : r.actor ? ` by ${r.actor}` : "";
      const what = r.action === "removed" ? "Removed from the list: calls allowed again" : "Added to the do-not-call list";
      return `${what}${by} · ${r.reason || "requested"}${r.utterance ? ` (“${r.utterance}”)` : ""}`;
    }
    case "RecommendationEvent":
      return `${humanize(r.kind)} · ${r.sku_id} · ${humanize(r.outcome)}`;
    case "ConsentRecord":
      return `${humanize(r.purpose)} · ${r.granted === true || r.granted === "True" ? "notice given" : "declined"} · ${langInfo(r.language).name}`;
    case "Escalation":
      return `${humanize(r.reason)} · ${r.urgency} urgency · ${humanize(r.status)}`;
    case "OMSAck":
      return `${r.oms_order_id || "OMS order"} · ${humanize(r.status || "accepted")} · order ${String(r.order_id || "").slice(0, 8)}`;
    case "CallLog":
      return `${outcomeInfo(r.outcome).label} · ${langInfo(r.language_start).name}${r.language_end && r.language_end !== r.language_start ? ` → ${langInfo(r.language_end).name}` : ""}${r.cost_inr !== undefined && r.cost_inr !== null ? ` · ₹${Number(r.cost_inr).toFixed(2)} est. cost` : ""}`;
    default: {
      const parts = Object.entries(r).filter(([k, v]) => !k.startsWith("_") && !["retailer_id", "call_id"].includes(k)
        && v !== null && typeof v !== "object").slice(0, 4).map(([k, v]) => `${humanize(k)}: ${v}`);
      return parts.join(" · ");
    }
  }
}

/**
 * Render the records browser (kind filter chips + table; rows expand to JSON).
 *
 * Args:
 *   el: View element.
 * Returns:
 *   Promise.
 */
function renderRecords(el) {
  // Records of every kind, plus the call logs when the "calls" tab is selected.
  const fetcher = async () => {
    const data = await capi("/api/records");
    const calls = state.recordsKind === "calls" ? await capi("/api/calls") : null;
    const dnc = state.recordsKind === "DNCUpdate" ? (await capi("/api/do-not-call")).retailers || [] : null;
    return { records: data.records || [], calls, dnc };
  };
  return load(el, fetcher, ({ records, calls, dnc }) => {
    const counts = new Map();
    // The do-not-call filter is always offered: it also opens the do-not-call list (sheet-flagged shops have no record).
    counts.set("DNCUpdate", 0);
    for (const r of records) counts.set(r._kind, (counts.get(r._kind) || 0) + 1);
    const kinds = [...counts.keys()].sort((a, b) => {
      const ia = KIND_ORDER.indexOf(a);
      const ib = KIND_ORDER.indexOf(b);
      return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib) || a.localeCompare(b);
    });
    const filters = [["all", "All", records.length], ...kinds.map((k) => [k, kindLabel(k), counts.get(k)]),
      ["calls", "Call logs", null]];
    if (!filters.some((f) => f[0] === state.recordsKind)) state.recordsKind = "all";
    const shown = state.recordsKind === "calls" ? calls || []
      : state.recordsKind === "all" ? records : records.filter((r) => r._kind === state.recordsKind);
    const rows = [];
    for (const r of shown.slice(0, 300)) {
      const rec = state.recordsKind === "calls" ? { ...r, _kind: "CallLog" } : r;
      const p = who(rec.retailer_id);
      const detail = h("tr.detail-row.hidden", null, h("td", { colspan: "4" }, jsonView(Object.fromEntries(Object.entries(rec).filter(([k]) => k !== "_kind")))));
      const row = h("tr.click-row", { tabindex: "0", "aria-expanded": "false" },
        h("td", null, rec._kind === "DNCUpdate"
          ? chip(rec.action === "removed" ? "live" : "dnc", `Do not call · ${rec.action === "removed" ? "Removed" : "Added"}`)
          : chip(kindTone(rec._kind), kindLabel(rec._kind))),
        h("td", null, rec.retailer_id ? h("div.who", null, avatar(rec.retailer_id, p.name, "sm"), h("div", null, h("b", null, p.name), h("div.faint", null, rec.retailer_id))) : "–"),
        h("td.nowrap", null, fmtWhen(rec.created_at || rec.started_at || rec.at || rec.due_at)),
        h("td.rec-sum", null, recordSummary(rec)));
      // Show or hide the record's JSON detail row and keep aria-expanded in step.
      const toggle = () => row.setAttribute("aria-expanded", String(detail.classList.toggle("hidden") === false));
      row.addEventListener("click", toggle);
      row.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          toggle();
        }
      });
      rows.push(row, detail);
    }
    mount(el,
      h("div.toolbar", null, h("div.chip-filter", { role: "tablist", "aria-label": "Record kind" }, filters.map(([id, label, n]) => h("button.filter-chip", {
        type: "button", role: "tab", "aria-selected": String(id === state.recordsKind),
        onclick: () => {
          state.recordsKind = id;
          renderRecords(el);
        },
      }, label, n !== null ? h("span.num.faint", null, String(n)) : null)))),
      dnc ? dncListCard(dnc) : null,
      h("section.card.table-card", null, rows.length ? h("div.table-wrap", null, h("table.table.records-table", null,
        h("thead", null, h("tr", null, h("th", null, "Kind"), h("th", null, "Retailer"), h("th", null, "When"), h("th", null, "Details"))),
        h("tbody", null, rows)))
        : h("div.empty", null, h("div.empty-art", null, icon("inbox")), h("h3", null, "No records yet"),
          h("p", null, "Records are written by the agent during calls: consent, callbacks, complaints, demand gaps and more."))));
  });
}

/**
 * Chip tone for a record kind.
 *
 * Args:
 *   kind: Record kind.
 * Returns:
 *   Tone name.
 */
function kindTone(kind) {
  return { CallbackTask: "accent", ComplaintTicket: "saffron", Escalation: "saffron", DNCUpdate: "dnc", DemandGap: "ringing",
    CallLog: "live" }[kind] || "";
}

// ============================================================================================ insights
/**
 * Format one insights table cell by its column kind.
 *
 * Args:
 *   v: Value.
 *   kind: text | int | inr | pct | datetime | num.
 * Returns:
 *   Text.
 */
function cellText(v, kind) {
  if (v === null || v === undefined || v === "") return "–";
  if (kind === "inr") return fmtINR(v);
  if (kind === "pct") return fmtPct(v);
  if (kind === "int") return fmtNum(v);
  if (kind === "datetime") return fmtWhen(v);
  return String(v);
}

/**
 * One insights table in a card (the first ``limit`` rows; the export holds every row).
 *
 * Args:
 *   t: Table {id, title, note, columns, rows}.
 *   opts: {limit, keys (columns to show, default all), empty (text when no rows), wide (span both columns)}.
 * Returns:
 *   Element.
 */
function insightTable(t, opts = {}) {
  const cols = opts.keys ? t.columns.filter((c) => opts.keys.includes(c.key)) : t.columns;
  const limit = opts.limit || 8;
  const rows = t.rows.slice(0, limit);
  const numeric = (c) => ["inr", "pct", "int", "num"].includes(c.kind);
  return h("section.card.chart-card.insight-table", { class: opts.wide ? "is-wide" : null, dataset: { table: t.id } },
    h("div.card-head", null, h("div", null, h("h2.card-title", null, t.title), t.note ? h("p.card-sub.faint", null, t.note) : null),
      t.rows.length > limit ? h("span.faint.small.nowrap", null, `Top ${limit} of ${t.rows.length}`) : null),
    rows.length ? h("div.table-wrap", null, h("table.table.compact", null,
      h("thead", null, h("tr", null, cols.map((c) => h(numeric(c) ? "th.num" : "th", null, c.label)))),
      h("tbody", null, rows.map((r) => h("tr", null, cols.map((c) => h(numeric(c) ? "td.num" : "td", null, cellText(r[c.key], c.kind))))))))
      : h("p.faint.small.empty-line", null, opts.empty || "Nothing yet."));
}

/** Icons for the highlight tones. */
const HIGHLIGHT_ICONS = { accent: "trend", saffron: "package", live: "checkcircle", dnc: "shield" };

/**
 * Render the Insights view: actions, KPI tiles, charts and the ranked tables, with Excel/CSV downloads.
 *
 * Decision: lead with "What to do next" (push, restock, call, follow up) built from counted numbers, then the
 * results, then the detail tables, over a page of results only, because a sales rep opens Insights to decide the
 * next action; every section is also a sheet in the Excel export.
 *
 * Args:
 *   el: View element.
 * Returns:
 *   Promise.
 */
function renderInsights(el) {
  return load(el, () => capi("/api/insights"), (data) => {
    const k = data.kpis || {};
    const t = data.tables || {};
    const bars = (id, label, value, fmt, sub, opts = {}) => {
      const tab = t[id] || { rows: [], title: id };
      return rankedBars({ title: tab.title, sub: sub || tab.note, shareOf: opts.shareOf || "total",
        tableHeaders: [opts.head || "Item", opts.valueHead || "Value"], format: fmt,
        rows: tab.rows.map((r) => ({ label: r[label], value: r[value] })), emptyText: opts.empty || "No data yet." });
    };
    const acc = k.recommendation_acceptance;
    mount(el,
      h("div.toolbar", null,
        h("p.toolbar-note.muted", null, `Data as of ${fmtDate(data.as_of)}`,
          data.generated_at ? ` · demo time ${fmtWhen(data.generated_at)}` : "", " · synthetic demo data"),
        exportButtons("/api/export/insights", "complete insights")),
      (data.highlights || []).length ? h("section.card.card-pad.actions-card", null,
        h("h2.card-title", null, icon("sparkles"), "What to do next"),
        h("ul.actions", null, data.highlights.map((x) => h("li.action", { class: `tone-${x.tone}` },
          h("span.action-icon", null, icon(HIGHLIGHT_ICONS[x.tone] || "info")),
          h("div", null, h("b", null, rupees(x.title)), h("p.faint", null, rupees(x.body))))))) : null,
      h("div.kpi-row.kpi-4", null,
        statTile({ label: "Calls", value: k.calls, icon: "phone", note: `${fmtNum(k.orders || 0)} ended in an order` }),
        statTile({ label: "Conversion", value: k.conversion, format: fmtPct, ratio: k.conversion, ratioLabel: "Conversion",
          icon: "trend", note: "Calls that ended in an order" }),
        statTile({ label: "Order value", value: k.order_value_inr, format: fmtINR, icon: "orders",
          note: k.avg_order_value_inr ? `Average ${fmtINR(k.avg_order_value_inr)} per order` : "Billing price" }),
        statTile({ label: "From agent suggestions", value: k.agent_influenced_value_inr, format: fmtINR, icon: "sparkles",
          ratio: k.agent_influenced_share, ratioLabel: "Share of order value from agent suggestions",
          note: k.agent_influenced_share !== null && k.agent_influenced_share !== undefined ? `${fmtPct(k.agent_influenced_share)} of order value` : "No orders yet" }),
        statTile({ label: "Suggestions accepted", value: k.recommendations_accepted, format: (v) => fmtNum(Math.round(v)), icon: "checkcircle",
          ratio: acc, ratioLabel: "Suggestion acceptance",
          note: k.recommendations_offered ? `of ${k.recommendations_offered} offered (${fmtPct(acc)})` : "None offered yet" }),
        statTile({ label: "Lost demand", value: k.lost_demand_inr, format: fmtINR, icon: "package", note: "Asked for, not in stock" }),
        statTile({ label: "Open follow-ups", value: (k.callbacks_open || 0) + (k.escalations_open || 0), format: (v) => fmtNum(Math.round(v)),
          icon: "calendar", note: `${k.callbacks_open || 0} callbacks · ${k.escalations_open || 0} escalations` }),
        statTile({ label: "Due pipeline", value: k.pipeline_value_inr, format: fmtINR, icon: "planner",
          note: `In stock to order; due SKUs at ${k.retailers_due || 0} of ${k.callable_retailers || 0} callable retailers` })),
      h("h3.section-label", null, "Results from calls"),
      h("div.chart-grid", null,
        bars("outcomes", "outcome", "calls", (v) => fmtNum(v), "How each call ended",
          { shareOf: "calls", head: "Outcome", valueHead: "Calls", empty: "No calls yet. Place a call or run a text call." }),
        bars("sales_by_brand", "brand", "value_inr", fmtINR, "Confirmed orders at billing price",
          { shareOf: "order value", head: "Brand", valueHead: "Value", empty: "No confirmed orders yet." }),
        bars("order_source", "source", "value_inr", fmtINR, "Lines the retailer asked for versus agent suggestions",
          { shareOf: "order value", head: "Added by", valueHead: "Value", empty: "No confirmed orders yet." }),
        bars("languages", "language", "calls", (v) => fmtNum(v), "Language at the start of each call",
          { shareOf: "calls", head: "Language", valueHead: "Calls", empty: "No calls yet." })),
      h("div.chart-grid.tables-grid", null,
        t.recommendations ? insightTable(t.recommendations, { empty: "No suggestions offered yet." }) : null,
        t.top_skus ? insightTable(t.top_skus, { keys: ["product", "orders", "units", "value_inr"], empty: "No confirmed orders yet." }) : null),
      h("h3.section-label", null, "Pipeline and stock (from purchase history and distributor stock)"),
      h("div.chart-grid.tables-grid", null,
        t.push_list ? insightTable(t.push_list, { wide: true, keys: ["product", "brand", "retailers", "in_stock", "oos", "units", "value_inr"] }) : null,
        t.due_baskets ? insightTable(t.due_baskets, { keys: ["name", "city", "window", "due_skus", "value_inr"] }) : null,
        t.lost_demand ? insightTable(t.lost_demand, { keys: ["product", "reason", "requests", "units", "value_inr"], empty: "No unmet requests yet." }) : null,
        t.stock_risk ? insightTable(t.stock_risk, { wide: true, keys: ["distributor", "product", "retailers", "units_due", "available", "shortfall", "value_inr"] }) : null),
      h("h3.section-label", null, "Service and follow-up"),
      h("div.chart-grid.tables-grid", null,
        t.callbacks ? insightTable(t.callbacks, { keys: ["due_at", "name", "owner", "reason"], empty: "No open callbacks." }) : null,
        t.escalations ? insightTable(t.escalations, { keys: ["created_at", "name", "reason", "urgency", "status"], empty: "No escalations." }) : null,
        t.complaints ? insightTable(t.complaints, { keys: ["name", "type", "sku", "expected", "reported", "severity"], empty: "No complaints." }) : null,
        t.market ? insightTable(t.market, { keys: ["name", "kind", "details"], empty: "No market or competitor notes yet." }) : null,
        t.understanding ? insightTable(t.understanding, { empty: "The agent has not needed to ask again yet." }) : null,
        t.do_not_call ? insightTable(t.do_not_call, { keys: ["created_at", "name", "reason"], empty: "No do-not-call requests." }) : null),
      h("p.faint.footnote", null, "Counted from the call logs, orders and records the agent stores, and computed from the workbook with "
        + "the same due and stock rules the agent uses. The Excel download has every row of every table."));
  });
}

// ============================================================================================ do-not-call admin
/** Preset reasons offered in the do-not-call dialog (the first one is preselected). */
const DNC_REASONS = {
  allow: ["Retailer asked to be called by an executive", "Retailer asked to receive calls again",
    "The opt-out was recorded by mistake"],
  mark: ["Retailer asked not to be called", "Retailer asked on a visit or by phone to the office",
    "Wrong or inactive number"],
};

/**
 * One-line explanation of a do-not-call decision (where it came from, who, why).
 *
 * Args:
 *   d: Decision {action, source, actor, reason, utterance, created_at} or null.
 * Returns:
 *   Text ("" for null).
 */
function dncSourceText(d) {
  if (!d) return "";
  const when = d.created_at ? ` · ${fmtWhen(d.created_at)}` : "";
  if (d.source === "sheet") return "Flagged do-not-call in the retailer master";
  if (d.source === "call") return `Opted out on a call${d.utterance ? `: “${d.utterance}”` : ""}${when}`;
  if (d.source === "message") return `Opted out by text message${d.utterance ? `: “${d.utterance}”` : ""}${when}`;
  return `${d.action === "removed" ? "Calls allowed" : "Marked do not call"} by ${d.actor}${d.reason ? `: ${d.reason}` : ""}${when}`;
}

/**
 * Update every local copy of a retailer's do-not-call flag (retailer list, online phones) and refresh what shows it.
 *
 * Args:
 *   rid: Retailer ID.
 *   dnc: New flag.
 */
function applyDncState(rid, dnc) {
  const r = state.retailerById.get(rid);
  if (r) r.do_not_call = dnc;
  for (const d of state.devices.values()) if (d.retailer_id === rid) d.do_not_call = dnc;
  renderDevices();
  refreshDnc();
}

/** Reload the plan after a do-not-call change and re-render the views that show it (debounced). */
const refreshDnc = debounce(async () => {
  state.plan = null;
  await loadPlan();
  renderDevices();
  if (state.view === "planner") showView("planner");
}, 300);

/**
 * The admin dialog that allows calls to a retailer again or marks it do not call; it sends the decision itself.
 *
 * Decision: an in-page dialog with a required reason and the "Acting as" name, over window.confirm, because the
 * decision overrides (or records) an opt-out and the server keeps who, why and when as an audit record; errors
 * (validation, a lost session) show inside the dialog without losing what was typed.
 *
 * Args:
 *   opts: {rid (null = pick a retailer in the dialog), toDnc (true = mark do not call), latest (current decision)}.
 * Returns:
 *   Promise of the server's new state, or null when cancelled.
 */
function dncDialog({ rid = null, toDnc, latest = null }) {
  return new Promise((resolve) => {
    let result = null;
    const r = rid ? state.retailerById.get(rid) : null;
    const name = r ? r.name : rid;
    const presets = DNC_REASONS[toDnc ? "mark" : "allow"];
    const picker = rid ? null : h("select.select", { "aria-label": "Retailer", required: true },
      h("option", { value: "" }, "Choose a retailer…"),
      state.retailers.filter((x) => Boolean(x.do_not_call) === !toDnc)
        .map((x) => h("option", { value: x.retailer_id }, `${x.name} · ${x.retailer_id} · ${x.city}`)));
    const reasonSel = h("select.select", { "aria-label": "Reason" },
      presets.map((p) => h("option", { value: p }, p)), h("option", { value: "" }, "Other reason (write below)"));
    const details = h("textarea.textarea", { rows: "2", maxlength: "200", "aria-label": "Details",
      placeholder: "Details (optional), e.g. asked on the 12 Dec visit; call before 11 am" });
    const actor = h("input.input", { type: "text", value: actorName(), maxlength: "40", required: true, "aria-label": "Acting as" });
    const err = h("p.dlg-error", { role: "alert" });
    const ok = h("button.btn", { type: "submit", class: toDnc ? "btn-danger" : "btn-success" },
      icon(toDnc ? "shield" : "checkcircle"), toDnc ? "Mark do not call" : "Allow calls");
    const close = () => dlg.close();
    const form = h("form", { onsubmit: async (e) => {
      e.preventDefault();
      const target = rid || (picker && picker.value);
      const extra = details.value.trim();
      const reason = [reasonSel.value, extra].filter(Boolean).join(" · ").slice(0, 300);
      const who = actor.value.trim();
      if (!target) return void (err.textContent = "Choose a retailer.");
      if (reason.length < 3) return void (err.textContent = "Write the reason (at least 3 characters).");
      if (!who) return void (err.textContent = "Enter your name under Acting as.");
      err.textContent = "";
      ok.disabled = true;
      try {
        result = await capi(`/api/retailers/${encodeURIComponent(target)}/do-not-call`,
          { body: { do_not_call: toDnc, reason, actor: who } });
        savePref("mgt-actor", who);
        close();
      } catch (e2) {
        ok.disabled = false;
        if (e2.status === 401) return close();
        err.textContent = e2.status === 404 ? "That retailer is not in the dataset." : `Not saved: ${errorReason(e2).message}`;
      }
    } },
    h("div.dialog-body", null,
      h("h3#dlg-title", null, toDnc ? (name ? `Mark ${name} as do not call?` : "Mark a retailer as do not call")
        : (name ? `Allow calls to ${name} again?` : "Allow calls to a retailer again")),
      h("p.muted", null, toDnc
        ? "The agent stops calling and messaging this shop at once, until someone allows calls again."
        : "The agent may call and message this shop again. Do this only when the retailer asked for it. Your name, the reason and the time are recorded."),
      latest ? h("p.dnc-context", null, icon("shield"), h("span", null, dncSourceText(latest))) : null,
      picker ? h("label.field", null, h("span", null, "Retailer"), picker) : null,
      h("label.field", null, h("span", null, "Reason"), reasonSel),
      details,
      h("label.field", null, h("span", null, "Acting as"), actor),
      err),
    h("div.dialog-actions", null, h("button.btn.btn-ghost", { type: "button", onclick: close }, "Cancel"), ok));
    const dlg = h("dialog.dialog.dnc-dialog", { "aria-labelledby": "dlg-title" }, form);
    dlg.addEventListener("close", () => {
      resolve(result);
      dlg.remove();
    });
    document.body.append(dlg);
    dlg.showModal();
    (picker || reasonSel).focus();
  });
}

/**
 * Open the do-not-call dialog for a retailer, then apply the result locally and confirm it with a toast.
 *
 * Args:
 *   rid: Retailer ID (null = pick one in the dialog).
 *   toDnc: True to mark do not call, false to allow calls again.
 *   latest: The current decision (shown as context), if known.
 * Returns:
 *   Promise of the new state or null.
 */
async function openDncDialog(rid, toDnc, latest = null) {
  let current = latest;
  if (rid && !current) {
    try {
      current = (await capi(`/api/retailers/${encodeURIComponent(rid)}/do-not-call`)).latest;
    } catch {
      current = null; // the dialog still works without the context line
    }
  }
  const res = await dncDialog({ rid, toDnc, latest: current });
  if (!res) return null;
  applyDncState(res.retailer_id, res.do_not_call);
  const verb = res.do_not_call ? "is now on the do-not-call list" : "can be called again";
  toast({ kind: res.changed ? "ok" : "info", icon: "shield", title: res.changed ? `${res.name} ${verb}` : `${res.name} already ${verb.replace(/^is now /, "is ")}`,
    body: res.changed && res.latest ? `Recorded for ${res.latest.actor}: ${res.latest.reason}` : null });
  if (state.view === "records") showView("records");
  return res;
}

/**
 * A do-not-call retailer row with its reason and the "Allow calls again…" action (planner, Records).
 *
 * Args:
 *   rid: Retailer ID.
 *   latest: The decision that put it on the list, or null.
 * Returns:
 *   List item element.
 */
function dncRow(rid, latest) {
  const r = who(rid);
  return h("li.dnc-row", null,
    avatar(rid, r.name, "sm"),
    h("div.dnc-main", null, h("b", null, r.name), h("span.faint", null, [rid, r.city].filter(Boolean).join(" · ")),
      latest ? h("span.dnc-why", null, dncSourceText(latest)) : null),
    h("button.btn.btn-soft.btn-sm.btn-dnc", { type: "button", "aria-label": `Allow calls to ${r.name} again`,
      onclick: () => openDncDialog(rid, false, latest) }, icon("shield"), "Allow calls again…"));
}

/**
 * The do-not-call list card on Records: shops on the list now (with the deciding record) and "Mark do not call…".
 *
 * Args:
 *   list: States from GET /api/do-not-call.
 * Returns:
 *   Element.
 */
function dncListCard(list) {
  const on = list.filter((x) => x.do_not_call);
  return h("section.card.card-pad.dnc-card", null,
    h("div.card-head.dnc-head", null,
      h("div", null, h("h2.card-title", null, icon("shield"), "On the do-not-call list now", h("span.count-pill.num", null, String(on.length))),
        h("p.card-sub.faint", null, "The agent never calls or messages these shops. Allow calls only when the retailer asked; every decision is kept below.")),
      h("button.btn.btn-ghost.btn-sm", { type: "button", onclick: () => openDncDialog(null, true) }, icon("shield"), "Mark a shop do not call…")),
    on.length ? h("ul.dnc-list", null, on.map((x) => dncRow(x.retailer_id, x.latest)))
      : h("p.faint.small.empty-line", null, "Nobody is on the do-not-call list."));
}

/**
 * Plain-words name of an order or call channel.
 *
 * Args:
 *   ch: Channel code (voice_ws, voice_webrtc, text_sim, a text-message channel ...).
 * Returns:
 *   Label.
 */
function channelLabel(ch) {
  const c = String(ch || "");
  if (c === "text_sim") return "Text simulator";
  if (/message|sms|chat|whatsapp/.test(c)) return "Text message";
  return c ? "Voice call" : "–";
}

// ============================================================================================ text messages
/**
 * Load the message threads (newest first) and refresh the sidebar badge.
 *
 * Returns:
 *   Promise of the threads.
 */
async function loadThreads() {
  const res = await capi("/api/messages/threads");
  state.threads = sortThreads(res.threads || []);
  updateBadges();
  return state.threads;
}

/**
 * Threads sorted newest first by their last message.
 *
 * Args:
 *   list: Threads.
 * Returns:
 *   The same array, sorted.
 */
function sortThreads(list) {
  return list.sort((a, b) => String(b.last_at || "").localeCompare(String(a.last_at || "")));
}

/**
 * Insert or replace a thread in the local list.
 *
 * Args:
 *   t: Thread.
 */
function upsertThread(t) {
  const list = state.threads || [];
  const i = list.findIndex((x) => x.thread_id === t.thread_id);
  if (i >= 0) list[i] = t;
  else list.push(t);
  state.threads = sortThreads(list);
}

/**
 * Status chips for a thread: Needs reply, Order ₹X (or Cart ₹X), Closed.
 *
 * Args:
 *   t: Thread.
 * Returns:
 *   Chip elements.
 */
function threadChips(t) {
  const chips = [];
  if (t.needs_reply && t.status !== "closed") chips.push(chip("saffron", "Needs reply", { dot: true }));
  if (t.outcome === "ORDER_PLACED") chips.push(chip("live", `Order ${fmtINR(t.cart_total)}`, { icon: "check" }));
  else if (Number(t.cart_total) > 0) chips.push(chip("outline", `Cart ${fmtINR(t.cart_total)}`));
  if (t.status === "closed") {
    chips.push(chip("ended", t.outcome && t.outcome !== "ORDER_PLACED" ? `Closed · ${outcomeInfo(t.outcome).label || humanize(t.outcome)}` : "Closed"));
  }
  return chips;
}

/** How a thread started, in plain words. */
const ORIGINS = { outreach: "AI outreach", console: "Sent from the console", retailer: "Retailer wrote first" };

/**
 * Build the Text messages view: actions, thread list (search + filters) and the thread pane.
 *
 * Args:
 *   el: View element.
 */
function buildMessages(el) {
  dom.msgSearch = h("input.input.input-sm", { type: "search", placeholder: "Search shop, city or ID", "aria-label": "Search conversations",
    oninput: (e) => {
      state.msgQuery = e.target.value;
      renderThreadList();
    } });
  dom.msgFilters = h("div.chip-filter.msg-filters", { role: "tablist", "aria-label": "Filter conversations" });
  dom.msgList = h("ul.thread-list", { "aria-label": "Conversations" });
  dom.msgPane = h("div.msg-pane");
  dom.outreachBtn = h("button.btn.btn-soft.btn-sm", { type: "button", onclick: runOutreach,
    title: "Text every retailer in the current calling window who has stock due and no open conversation" }, icon("zap"), "Run outreach now");
  mount(el, h("div.msg-view", null,
    h("div.toolbar.msg-toolbar", null,
      h("p.toolbar-note.muted", null, "Conversations update live. Do-not-call shops are never messaged."),
      h("div.export-btns", null, dom.outreachBtn,
        h("button.btn.btn-primary.btn-sm", { type: "button", onclick: messageRetailer }, icon("send"), "Message a retailer"))),
    h("div.msg-grid", null,
      h("section.card.msg-side", null, h("div.msg-side-head", null, h("div.search", null, icon("search"), dom.msgSearch), dom.msgFilters),
        dom.msgList),
      dom.msgPane)));
}

/**
 * Show the Text messages view: (re)load the threads, then render the list and the selected thread.
 *
 * Returns:
 *   Promise.
 */
async function showMessages() {
  if (state.threads === null) mount(dom.msgList, h("li.thread-empty.faint", null, "Loading conversations…"));
  try {
    await loadThreads();
  } catch (err) {
    if (err && err.status === 401) return;
    mount(dom.msgList, h("li.thread-empty", null, errorState(err, showMessages)));
    mount(dom.msgPane, null);
    return;
  }
  renderThreadList();
  const sel = state.msgSel && state.threads.some((t) => t.thread_id === state.msgSel) ? state.msgSel : null;
  // Decision: open the newest conversation on wide screens, over an empty pane, so the view shows a chat at once.
  const first = sel || (window.matchMedia("(min-width: 961px)").matches && state.threads[0] ? state.threads[0].thread_id : null);
  if (first) selectThread(first, true);
  else renderThreadPane();
}

/** Render the thread list (filters with counts, search, rows). */
function renderThreadList() {
  if (!dom.msgList) return;
  const all = state.threads || [];
  const filters = [["active", "Active", all.filter((t) => t.status !== "closed")],
    ["reply", "Needs reply", all.filter((t) => t.needs_reply && t.status !== "closed")], ["all", "All", all]];
  // Decision: "All" by default, over "Active", because a confirmed order closes its thread and the newest result
  // should be on screen when the view opens.
  const current = filters.find((f) => f[0] === state.msgFilter) || filters[2];
  mount(dom.msgFilters, filters.map(([id, label, arr]) => h("button.filter-chip", { type: "button", role: "tab",
    "aria-selected": String(id === current[0]), onclick: () => {
      state.msgFilter = id;
      renderThreadList();
    } }, label, h("span.num.faint", null, String(arr.length)))));
  const q = state.msgQuery.trim().toLowerCase();
  const shown = current[2].filter((t) => !q || [t.retailer_id, t.retailer_name, t.city, t.language, langInfo(t.language).name]
    .some((x) => String(x || "").toLowerCase().includes(q)));
  if (!all.length) {
    mount(dom.msgList, h("li.thread-empty.faint", null, "No conversations yet."));
    return;
  }
  if (!shown.length) {
    mount(dom.msgList, h("li.thread-empty.faint", null, q ? "No conversation matches the search." : "Nothing in this filter."));
    return;
  }
  mount(dom.msgList, shown.map((t) => h("li", null, h("button.thread-row", {
    type: "button", "aria-current": t.thread_id === state.msgSel ? "true" : null, class: t.needs_reply && t.status !== "closed" ? "is-needs" : null,
    onclick: () => selectThread(t.thread_id),
  },
  avatar(t.retailer_id, t.retailer_name, "sm"),
  h("span.thread-main", null,
    h("span.thread-top", null, h("b", null, t.retailer_name || t.retailer_id), h("span.thread-time.faint.num", null, fmtWhen(t.last_at, false))),
    h("span.thread-meta.faint", null, [t.retailer_id, t.city].filter(Boolean).join(" · "), langBadge(t.language, { small: true })),
    h("span.thread-preview", null, h("span.faint", null, t.last_from === "agent" ? "AI: " : "Retailer: "), t.last_text || ""),
    threadChips(t).length ? h("span.thread-chips", null, threadChips(t)) : null)))));
}

/** Token of the newest thread request (an older answer arriving late is ignored). */
let threadReq = 0;

/**
 * Select a thread and load its messages and call snapshot.
 *
 * Args:
 *   id: Thread ID.
 *   quiet: Keep the current pane while loading (refresh) instead of showing a spinner.
 * Returns:
 *   Promise.
 */
async function selectThread(id, quiet = false) {
  const switched = state.msgSel !== id;
  state.msgSel = id;
  if (switched) {
    state.msgDemoOpen = false;
    renderThreadList();
    if (!quiet || !state.msgDetail) mount(dom.msgPane, h("section.card.msg-thread", null, loadingState()));
  }
  const token = ++threadReq;
  try {
    const res = await capi(`/api/messages/threads/${encodeURIComponent(id)}`);
    if (token !== threadReq) return;
    state.msgDetail = { thread: res.thread, messages: res.messages || [], snapshot: res.snapshot || null };
    upsertThread(res.thread);
    renderThreadPane();
    renderThreadList();
  } catch (err) {
    if (token !== threadReq || (err && err.status === 401)) return;
    mount(dom.msgPane, h("section.card.msg-thread", null, errorState(err, () => selectThread(id))));
  }
}

/** Refetch the selected thread soon (after live messages: the snapshot holds the cart and order). */
const refreshThreadSoon = debounce(() => {
  if (state.view === "messages" && state.msgSel) selectThread(state.msgSel, true);
}, 600);

/**
 * Apply a live "message.new" event: update the thread list, the open chat and the badge.
 *
 * Args:
 *   msg: {type: "message.new", thread, message}.
 */
function onMessageNew(msg) {
  const t = msg.thread;
  if (!t) return;
  upsertThread(t);
  const open = state.msgDetail && state.msgDetail.thread.thread_id === t.thread_id;
  if (open) {
    state.msgDetail.thread = t;
    if (msg.message && !state.msgDetail.messages.some((m) => m.id === msg.message.id)) state.msgDetail.messages.push(msg.message);
  }
  if (state.view === "messages") {
    renderThreadList();
    if (open) {
      renderThreadPane();
      refreshThreadSoon();
    }
  }
}

/**
 * The empty state of the Text messages view (no conversation selected, or none at all).
 *
 * Returns:
 *   Element.
 */
function messagesEmpty() {
  const none = !(state.threads || []).length;
  return h("section.card.msg-thread.msg-thread-empty", null, h("div.empty", null,
    h("div.empty-art.big", null, icon("message")),
    h("h3", null, none ? "No text conversations yet" : "Pick a conversation"),
    h("p", null, "Marico's AI messages retailers when stock is due; replies are answered instantly."),
    none ? h("div.chip-row.center", null,
      h("button.btn.btn-primary.btn-sm", { type: "button", onclick: messageRetailer }, icon("send"), "Message a retailer"),
      h("button.btn.btn-soft.btn-sm", { type: "button", onclick: runOutreach }, icon("zap"), "Run outreach now")) : null));
}

/** Render the selected thread: header, chat bubbles, the demo reply box, and the cart/order and activity cards. */
function renderThreadPane() {
  if (!dom.msgPane) return;
  const det = state.msgDetail;
  if (!det || det.thread.thread_id !== state.msgSel) {
    mount(dom.msgPane, messagesEmpty());
    return;
  }
  const t = det.thread;
  const snap = det.snapshot || {};
  const prevScroll = dom.msgScroll;
  const atBottom = !prevScroll || prevScroll.scrollHeight - prevScroll.scrollTop - prevScroll.clientHeight < 80;
  const draft = dom.msgDemoInput ? dom.msgDemoInput.value : "";
  const agentName = snap.agent_name || "Marico AI";
  const bubbles = det.messages.map((m, i) => {
    const agent = m.from === "agent";
    const prev = i > 0 ? det.messages[i - 1].language : null;
    // A language badge on the first message and where the language changes (as in the call transcript).
    const showLang = m.language && (i === 0 || (prev && langInfo(prev).code !== langInfo(m.language).code));
    return h("div.bubble", { class: agent ? "agent" : "user" },
      h("div.bubble-meta", null, h("span.who", null, agent ? `${agentName} · AI` : t.retailer_name || "Retailer"),
        showLang ? langBadge(m.language, { small: true }) : null, h("span.msg-time.num", null, fmtWhen(m.at, false))),
      h("p", { lang: langInfo(m.language).tag || null }, m.text));
  });
  dom.msgScroll = h("div.msg-scroll", { role: "log", "aria-label": "Messages", "aria-live": "polite" },
    h("div.bubbles", null, bubbles.length ? bubbles : h("div.bubbles-hint.faint", null, "No messages in this conversation yet.")));
  dom.msgDemoInput = h("input.input", { type: "text", autocomplete: "off", value: draft, maxlength: "500",
    "aria-label": "Retailer's reply (demo)", placeholder: "e.g. haan 10 bhej do" });
  const sendBtn = h("button.btn.btn-soft", { type: "submit" }, icon("send"), "Send as retailer");
  const demo = h("details.msg-demo", { open: state.msgDemoOpen || null, ontoggle: (e) => { state.msgDemoOpen = e.target.open; } },
    h("summary", null, icon("keyboard"), "Reply as the retailer (demo)"),
    h("p.faint.small", null, "Demo only: type what the retailer would text back. The AI answers at once, exactly as it would on the phone."),
    h("form.composer", { onsubmit: async (e) => {
      e.preventDefault();
      const text = dom.msgDemoInput.value.trim();
      if (!text) return;
      sendBtn.disabled = true;
      try {
        const res = await capi(`/api/messages/threads/${encodeURIComponent(t.thread_id)}/reply`, { body: { text } });
        dom.msgDemoInput.value = "";
        for (const m of res.messages || []) if (!det.messages.some((x) => x.id === m.id)) det.messages.push(m);
        renderThreadPane();
        selectThread(t.thread_id, true);
      } catch (err) {
        sendBtn.disabled = false;
        if (err.status !== 401) toast({ kind: "bad", title: "Reply not sent", body: errorReason(err).message });
      }
    } }, dom.msgDemoInput, sendBtn));
  mount(dom.msgPane, h("section.card.msg-thread", null,
    h("header.msg-head", null,
      avatar(t.retailer_id, t.retailer_name),
      h("div.msg-who", null, h("div.cp-name", null, t.retailer_name || t.retailer_id, h("span.faint.cp-rid", null, t.retailer_id)),
        h("div.cp-meta", null, t.city ? h("span", null, t.city) : null, langBadge(t.language, { small: true }),
          h("span.faint", null, ORIGINS[t.origin] || humanize(t.origin)), h("span.faint", null, `since ${fmtWhen(t.started_at)}`))),
      h("div.thread-chips", null, threadChips(t))),
    h("div.msg-body", null,
      h("div.msg-convo", null, dom.msgScroll, h("div.composer-wrap.msg-demo-wrap", null, demo)),
      h("aside.msg-aside", null, threadBrief(snap), threadCart(snap, t), threadActivity(snap, t)))));
  if (atBottom) dom.msgScroll.scrollTop = dom.msgScroll.scrollHeight;
}

/**
 * The pre-call brief card for a thread (hidden unless the brief is ready or pending).
 *
 * Args:
 *   snap: Thread snapshot.
 * Returns:
 *   Element or null.
 */
function threadBrief(snap) {
  const names = new Map(((snap.cart && snap.cart.lines) || []).map((l) => [l.sku_id, l.name]));
  return briefCard(snap.brief, (sku) => names.get(sku) || sku);
}

/**
 * The cart (or the confirmed order) of a thread, from its snapshot.
 *
 * Args:
 *   snap: Thread snapshot ({cart, order}).
 *   t: Thread.
 * Returns:
 *   Element.
 */
function threadCart(snap, t) {
  const cart = snap.cart || { lines: [], total_inr: t.cart_total || 0, total_units: 0 };
  const order = snap.order && snap.order.confirmation_status === "CONFIRMED" ? snap.order : null;
  return h("section.side-card", null,
    h("div.side-head", null, h("span.side-title", null, icon("orders"), order ? "Order" : "Cart"),
      order ? chip("live", "Confirmed", { icon: "check" }) : cart.lines.length ? chip("", `Draft v${cart.version ?? 0}`) : null),
    order ? h("div.order-banner", null, icon("checkcircle"), h("div", null, h("b", null, `Order confirmed · ${fmtINR(order.order_value_inr)}`),
      h("span.faint", null, `${order.lines.length} line${order.lines.length > 1 ? "s" : ""} · ${order.total_units} units · sent to the order system`))) : null,
    cart.lines.length ? h("table.table.cart-table", null,
      h("thead", null, h("tr", null, h("th", null, "Item"), h("th.num", null, "Qty"), h("th.num", null, "Value"))),
      h("tbody", null, cart.lines.map((ln) => h("tr", null,
        h("td", { title: ln.sku_id }, h("div.item-name", null, ln.name || ln.sku_id),
          ln.source && ln.source !== "retailer" ? h("div.item-sub.faint", null, chip("accent", ln.source === "cross_sell" ? "cross-sell" : "suggested")) : null),
        h("td.num", null, h("b", null, String(ln.quantity)), h("div.faint.unit", null, ln.selling_unit || "")),
        h("td.num", null, h("b", null, fmtINR(ln.line_value_inr)))))))
      : h("div.cart-empty", null, icon("orders"), h("span", null, "Nothing in the cart yet. Lines appear as the retailer replies.")),
    h("div.cart-total", null, h("div", null, h("span.label", null, "Order total"),
      cart.lines.length ? h("span.faint.num", null, `${cart.total_units} units`) : null), h("span.cart-total-value", null, fmtINR(cart.total_inr || 0))),
    order ? h("details.order-json", null, h("summary", null, h("span", null, "Order JSON"), h("span.faint.mono", null, String(order.order_id || "").slice(0, 8))),
      jsonView(order)) : null);
}

/**
 * The activity card of a thread: phase, outcome and the tool events of the latest reply.
 *
 * Args:
 *   snap: Thread snapshot.
 *   t: Thread.
 * Returns:
 *   Element.
 */
function threadActivity(snap, t) {
  const items = [];
  const phase = snap.phase || t.phase;
  if (phase) items.push(["info", "", "Step", humanize(phase)]);
  for (const e of Array.isArray(snap.events) ? snap.events : []) {
    if (e.tool === "confirm_order") items.push(["checkcircle", "live", "Order confirmed", `${fmtINR(e.total)} · ${String(e.order_id || "").slice(0, 8)}`]);
    else if (e.tool === "schedule_callback") items.push(["calendar", "accent", "Follow-up booked", fmtWhen(e.due_at)]);
    else if (e.tool === "log_complaint") items.push(["flag", "saffron", "Complaint logged", `Order ref ${e.order_ref || "–"}`]);
  }
  if (t.outcome) items.push([outcomeInfo(t.outcome).icon || "flag", outcomeInfo(t.outcome).tone || "", "Outcome", outcomeInfo(t.outcome).label || humanize(t.outcome)]);
  return h("section.side-card", null,
    h("div.side-head", null, h("span.side-title", null, icon("flag"), "Activity")),
    items.length ? h("ol.feed", null, items.map(([ic, tone, title, detail]) => h("li.feed-item", { class: tone ? `tone-${tone}` : null },
      h("span.feed-icon", null, icon(ic)), h("div.feed-text", null, h("b", null, title), detail ? h("span.faint", null, detail) : null))))
      : h("div.feed-empty.faint", null, "Confirmations, follow-ups and complaints appear here."));
}

/**
 * "Message a retailer": pick a callable retailer and send the AI's first message (POST /api/messages/send).
 *
 * Decision: warnings from the server (e.g. outside the shop's window) turn the button into "Send anyway" inside
 * the dialog, over a second stacked confirmation, so one dialog explains and decides; do-not-call shops are listed
 * but cannot be picked (the server refuses them with 409 as well).
 */
function messageRetailer() {
  let selected = null;
  let override = false;
  let query = "";
  const search = h("input.input", { type: "search", placeholder: "Search shop, city, ID or language", "aria-label": "Search retailers" });
  const list = h("ul.pick-list.msg-pick", { role: "listbox", "aria-label": "Retailers" });
  const err = h("p.dlg-error", { role: "alert" });
  const send = h("button.btn.btn-primary", { type: "submit", disabled: true }, icon("send"), "Send message");
  const close = () => dlg.close();
  // Render the retailer options for the current search (do-not-call shops shown but not selectable).
  const renderList = () => {
    const q = query.trim().toLowerCase();
    const rows = state.retailers.filter((r) => !q || [r.retailer_id, r.name, r.city, r.language].some((x) => String(x || "").toLowerCase().includes(q))).slice(0, 60);
    mount(list, rows.length ? rows.map((r) => h("li.pick", { role: "option", tabindex: r.do_not_call ? "-1" : "0",
      "aria-selected": String(r.retailer_id === selected), "aria-disabled": r.do_not_call ? "true" : null, class: r.do_not_call ? "is-dnc" : null,
      onclick: () => pick(r), onkeydown: (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          pick(r);
        }
      } },
    avatar(r.retailer_id, r.name, "sm"),
    h("span.pick-main", null, h("b", null, r.name), h("span.faint", null, `${r.retailer_id} · ${r.city}`)),
    r.do_not_call ? chip("dnc", "Do not call", { icon: "shield" }) : langBadge(r.language, { small: true })))
      : h("li.faint.pick-empty", null, "No retailer matches."));
  };
  // Select a retailer (refused for do-not-call shops) and reset any warning state.
  const pick = (r) => {
    if (r.do_not_call) {
      err.textContent = `${r.name} is on the do-not-call list and is never messaged.`;
      return;
    }
    selected = r.retailer_id;
    override = false;
    err.textContent = "";
    send.disabled = false;
    mount(send, icon("send"), `Send to ${r.name}`);
    renderList();
  };
  search.addEventListener("input", () => {
    query = search.value;
    renderList();
  });
  const form = h("form", { onsubmit: async (e) => {
    e.preventDefault();
    if (!selected) return;
    send.disabled = true;
    try {
      const res = await capi("/api/messages/send", { body: { retailer_id: selected, override } });
      close();
      if (res.thread) upsertThread(res.thread);
      toast({ kind: "ok", icon: "send", title: `Message sent to ${res.thread ? res.thread.retailer_name : selected}`, body: res.message ? res.message.text : null, timeout: 4500 });
      state.msgFilter = "all";
      if (state.view !== "messages") window.location.hash = "#messages";
      renderThreadList();
      if (res.thread) selectThread(res.thread.thread_id);
    } catch (e2) {
      send.disabled = false;
      if (e2.status === 401) return close();
      const detail = e2.detail || {};
      const warnings = precallWarnings(e2);
      if (warnings) {
        override = true;
        err.textContent = `${warnings.map((w) => w.message).join(" ")} Sending anyway is recorded for audit.`;
        mount(send, icon("send"), "Send anyway");
      } else if (detail.reason === "do_not_call") {
        err.textContent = "This shop is on the do-not-call list; the server refused the message.";
      } else {
        err.textContent = `Not sent: ${errorReason(e2).message}`;
      }
    }
  } },
  h("div.dialog-body", null,
    h("h3#dlg-title", null, "Message a retailer"),
    h("p.muted", null, "The AI opens in the shop's language with its due products and a suggested quantity. Replies are answered at once."),
    h("div.search", null, icon("search"), search), list, err),
  h("div.dialog-actions", null, h("button.btn.btn-ghost", { type: "button", onclick: close }, "Cancel"), send));
  const dlg = h("dialog.dialog.msg-dialog", { "aria-labelledby": "dlg-title" }, form);
  dlg.addEventListener("close", () => dlg.remove());
  document.body.append(dlg);
  renderList();
  dlg.showModal();
  search.focus();
}

/** Readable names of outreach skip reasons. */
const SKIP_REASONS = { do_not_call: "on the do-not-call list", active_thread: "already in a conversation",
  no_due_sku: "nothing due in stock", recent_contact: "contacted recently" };

/** "Run outreach now": the AI texts every due retailer of the current window (POST /api/messages/outreach). */
async function runOutreach() {
  const btn = dom.outreachBtn;
  if (btn) {
    btn.disabled = true;
    mount(btn, h("span.spinner", { "aria-hidden": "true" }), "Sending…");
  }
  try {
    const res = await capi("/api/messages/outreach", { body: {} });
    const sent = res.sent || [];
    const skipped = res.skipped || [];
    for (const t of sent) upsertThread(t);
    const counts = {};
    for (const s of skipped) counts[s.reason] = (counts[s.reason] || 0) + 1;
    const skipText = Object.entries(counts).map(([k, n]) => `${n} ${SKIP_REASONS[k] || humanize(k).toLowerCase()}`).join(", ");
    toast({ kind: sent.length ? "ok" : "warn", icon: "zap",
      title: sent.length ? `Outreach sent to ${sent.length} retailer${sent.length > 1 ? "s" : ""}` : "Nobody to message right now",
      body: [sent.slice(0, 3).map((t) => t.retailer_name).join(", ") + (sent.length > 3 ? ` +${sent.length - 3} more` : ""),
        skipped.length ? `Skipped ${skipped.length}: ${skipText}.` : ""].filter(Boolean).join(" · "), timeout: 7000 });
    if (state.view === "messages") {
      renderThreadList();
      if (!state.msgSel && sent[0]) selectThread(sent[0].thread_id);
    }
  } catch (err) {
    if (err.status !== 401) toast({ kind: "bad", title: "Outreach failed", body: errorReason(err).message });
  } finally {
    if (btn) {
      btn.disabled = false;
      mount(btn, icon("zap"), "Run outreach now");
    }
  }
}

boot();
