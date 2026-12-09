/**
 * The Marico console ("/console"): sign-in, app shell, live call control and the review views.
 *
 * What this module owns:
 * - Auth gate: GET /api/auth/me; a sign-in card (POST /api/auth/login) when the backend requires the passcode;
 *   any 401 later (expired session) returns to the card.
 * - The live feed: one reconnecting /ws/console socket (hello -> devices + calls, then device.* / call.* /
 *   records.changed events) feeding a CallStore (callview.js) that both call panels render from.
 * - Views (hash routes): #live, #planner, #orders, #escalations, #records, #insights, #text.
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
import { CallPanel, CallStore, callStatusChip } from "./callview.js";
import { meter, rankedBars, statTile } from "./charts.js";

const app = $("#app");
const store = new CallStore();
/** Call statuses that never change again. */
const TERMINAL = new Set(["ended", "declined", "no_answer"]);

/** The console's navigation: one entry per view, in sidebar order. */
const VIEWS = [
  { id: "live", label: "Live calls", icon: "live", title: "Live calls",
    sub: "Phones that joined as retailers. Ring one and follow the call as it happens." },
  { id: "planner", label: "Call planner", icon: "planner", title: "Call planner",
    sub: "Who to call in each window, and why now: due SKUs, order value, opportunity and stock." },
  { id: "orders", label: "Orders", icon: "orders", title: "Orders",
    sub: "Orders the retailer confirmed after the read-back, as sent to the order system." },
  { id: "escalations", label: "Escalations", icon: "escalation", title: "Escalations",
    sub: "Calls the agent passed to a person. Assign, resolve or close each one." },
  { id: "records", label: "Records", icon: "records", title: "Records",
    sub: "Callbacks, complaints, demand gaps, do-not-call requests, consent and call logs." },
  { id: "insights", label: "Insights", icon: "insights", title: "Insights",
    sub: "Headline results from every call recorded so far." },
  { id: "text", label: "Text simulator", icon: "keyboard", title: "Text simulator",
    sub: "Play the retailer by typing. Same engine, rules and safety rails as the voice call." },
];

/** Typed retailer lines offered as one-tap chips in the text simulator (Hindi, Hinglish and English). */
const QUICK_REPLIES = [
  "haan ji", "haan boliye", "Parachute 200 ml ke 10 bhej do", "Livon serum 50 ml ke 10", "10 nahi, 15 kar do",
  "bas, itna hi", "haan, confirm karo", "Let's talk in English", "kal shaam 6 baje call karna",
  "kisi insaan se baat karao",
];

/** Preferred display order for record kinds on the Records view. */
const KIND_ORDER = ["CallbackTask", "ComplaintTicket", "Escalation", "DemandGap", "MarketInsight", "DNCUpdate",
  "RetailerStockNote", "RecommendationEvent", "ClarificationEvent", "ConsentRecord", "CallAuditRecord"];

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
  textRid: "R059",
  textQuery: "",
  listening: false,
};
let feed = null;
let livePanel = null;
let textPanel = null;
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
  for (const panel of [livePanel, textPanel]) if (panel) clearInterval(panel.timer);
  livePanel = null;
  textPanel = null;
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
    h("div.side-foot", null,
      fact("Data as of", fmtDate(state.config.as_of)),
      fact("Demo clock", state.config.demo_clock ? fmtWhen(state.config.demo_clock) : "–"),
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
}

// ============================================================================================ routing
/** Show the view named in the URL hash (default: live). */
function route() {
  const id = (window.location.hash || "#live").slice(1).split("?")[0];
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
  text: { build: buildText, show: () => renderPickList() },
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
      onRecordsChanged();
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
    renderPickList();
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
 * Build the Live calls view: voice picker, online phones, calls this session, and the call panel.
 *
 * Args:
 *   el: View element.
 */
function buildLive(el) {
  dom.liveVoice = h("div.voice-slot");
  dom.devList = h("ul.device-list", { "aria-label": "Online retailers" });
  dom.devCount = h("span.count-pill.num", null, "0");
  dom.callList = h("ul.call-list", { "aria-label": "Calls this session" });
  const panelRoot = h("div.live-panel");
  mount(el, h("div.live-grid", null,
    h("div.live-left", null,
      h("section.card.side-section", null,
        h("div.card-head", null, h("div", null, h("h2.card-title", null, "Agent voice"),
          h("p.card-sub", null, "Used for the next call you place"))),
        dom.liveVoice),
      h("section.card.side-section.devices-card", null,
        h("div.card-head", null, h("h2.card-title", null, icon("users"), "Online retailers", dom.devCount)),
        dom.devList),
      h("section.card.side-section", null,
        h("div.card-head", null, h("h2.card-title", null, icon("phone"), "Calls this session")),
        dom.callList)),
    panelRoot));
  mount(dom.liveVoice, voicePicker());
  livePanel = new CallPanel(panelRoot, store, {
    mode: "live", onHangup: hangUp, onRedial: redial, empty: liveEmpty,
  });
  autoFocusActive();
}

/**
 * The voice picker (radio group): Sanchita (female) / Aditya (male), synced across views.
 *
 * Returns:
 *   Element.
 */
function voicePicker() {
  const list = voices();
  const group = h("div.voice-picker", { role: "radiogroup", "aria-label": "Agent voice" });
  if (!list.length) return h("p.faint", null, "Voice list unavailable; the server default is used.");
  const desc = h("p.voice-desc.faint", { "aria-live": "polite" });
  // Decision: one description line for the selected voice under the two options, over squeezing each
  // description into a narrow card, so the long provider descriptions stay readable.
  const sync = () => {
    for (const b of document.querySelectorAll(".voice-opt")) {
      const on = b.dataset.voice === state.voice;
      b.setAttribute("aria-checked", String(on));
      b.tabIndex = on ? 0 : -1;
    }
    for (const d of document.querySelectorAll(".voice-desc")) {
      const v = list.find((x) => x.id === state.voice);
      d.textContent = v && v.desc ? `${v.name}: ${v.desc}` : "";
    }
  };
  for (const v of list) {
    const btn = h("button.voice-opt", { type: "button", role: "radio", dataset: { voice: v.id }, title: v.desc || v.name },
      h("span.voice-ico", { class: v.gender === "male" ? "male" : "female" }, icon("wave")),
      h("span.voice-text", null, h("b", null, v.name), h("small", null, v.gender ? `${humanize(v.gender)} voice` : "Voice")));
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
  return h("div", null, group, desc);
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
 * The status chip for a device.
 *
 * Args:
 *   d: DeviceView.
 * Returns:
 *   Chip element.
 */
function deviceChip(d) {
  if (d.status === "ringing") return chip("ringing", "Ringing", { dot: true });
  if (d.status === "in_call") return chip("accent", "On a call", { icon: "phone" });
  return chip("live", "Online", { dot: true });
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
    return h("button.btn.btn-soft.btn-sm.btn-dnc", { type: "button", disabled: true, title: "This shop asked not to be called. The agent never calls it." },
      icon("shield"), "Do not call");
  }
  const placing = state.placing.has(d.device_id);
  const busy = d.status !== "idle";
  if (busy && !placing && d.call_id) {
    return h("button.btn.btn-soft", { class: small ? "btn-sm" : null, type: "button", "aria-label": `Open the call with ${d.retailer_name}`,
      onclick: () => {
        if (state.view !== "live") window.location.hash = "#live";
        if (livePanel && store.get(d.call_id)) livePanel.show(d.call_id);
        renderCalls();
      } }, icon("live"), "Open call");
  }
  const label = placing ? "Calling…" : d.status === "ringing" ? "Ringing…" : d.status === "in_call" ? "On a call" : "Call";
  return h("button.btn.btn-primary", { class: small ? "btn-sm" : null, type: "button", disabled: busy || placing,
    onclick: () => placeCall(d), "aria-label": `Call ${d.retailer_name}` },
  placing ? h("span.spinner", { "aria-hidden": "true" }) : icon("phone"), label);
}

/** Render the online retailer cards (sorted: calls in progress, then by priority, do-not-call last). */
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
      let why;
      if (d.do_not_call) {
        why = h("p.why.why-dnc", null, icon("shield"), "Never called: this shop is on the do-not-call list.");
      } else if (plan) {
        why = h("p.why", { title: plan.reasons.map(rupees).join("\n") },
          h("span.why-label", null, "Why now"), h("span.why-text", null, rupees(plan.reasons[0] || "")),
          h("span.score.num", { title: `Priority score ${plan.score} of 100 (${plan.window} window)` }, String(Math.round(plan.score))));
      } else if (suppressed) {
        why = h("p.why.faint", null, suppressed === "NO_DUE_SKU_IN_STOCK" ? "No due SKU in stock today: not in the plan." : humanize(suppressed));
      } else {
        why = null;
      }
      return h("li.device", { class: `is-${d.status}${d.do_not_call ? " is-dnc" : ""}`, dataset: { device: d.device_id } },
        avatar(d.retailer_id, d.retailer_name),
        h("div.device-main", null,
          h("div.device-top", null, h("b.device-name", null, d.retailer_name), h("span.rid.mono", null, d.retailer_id)),
          h("div.device-meta", null, d.city ? h("span", null, d.city) : null, langBadge(d.language, { small: true }),
            h("span.faint", { title: `Joined ${fmtWhen(d.joined_at)}` }, `online ${since(d.joined_at)}`),
            d.label ? h("span.faint", null, d.label) : null),
          why),
        h("div.device-cta", null, deviceChip(d), callButton(d)));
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
        if (c.channel === "text_sim") {
          window.location.hash = "#text";
          setTimeout(() => textPanel && textPanel.show(c.call_id), 0);
        } else if (livePanel) {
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
      ? "The phone rings with Marico's AI sales assistant. Captions, the cart and the confirmed order JSON appear here as the call happens."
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
        h("td.why-cell", null, h("ul.reasons", null, (row.reasons || []).map((r) => h("li", null, rupees(r))))),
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
        h("div.chip-row", null, sup.map((s) => {
          const r = who(s.retailer);
          const dnc = s.reason === "DO_NOT_CALL";
          return chip(dnc ? "dnc" : "ended", `${s.retailer} · ${r.name} · ${dnc ? "Do not call" : "No due SKU in stock"}`,
            { icon: dnc ? "shield" : "package" });
        }))) : null);
  });
}

// ============================================================================================ orders
/**
 * Download a JSON file built in the browser.
 *
 * Args:
 *   name: File name.
 *   value: JSON value.
 */
function downloadJson(name, value) {
  const url = URL.createObjectURL(new Blob([JSON.stringify(value, null, 2)], { type: "application/json" }));
  const a = h("a", { href: url, download: name });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 2000);
}

/**
 * Render the confirmed orders table (rows expand to the order lines and JSON).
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
    if (!orders.length) {
      mount(el, h("div.empty.card", null, h("div.empty-art", null, icon("orders")), h("h3", null, "No confirmed orders yet"),
        h("p", null, "An order appears here once the retailer confirms the read-back on a call.")));
      return;
    }
    const rows = [];
    for (const o of orders) {
      const r = who(o.retailer_id);
      const detail = h("tr.detail-row.hidden", null, h("td", { colspan: "8" }, orderDetail(o)));
      const row = h("tr.click-row", { tabindex: "0", "aria-expanded": "false" },
        h("td.nowrap", null, fmtWhen(o.created_at)),
        h("td", null, h("div.who", null, avatar(o.retailer_id, o.retailer_name || r.name, "sm"),
          h("div", null, h("b", null, o.retailer_name || r.name), h("div.faint", null, o.retailer_id)))),
        h("td.items", null, h("span.clamp-2", null, o.lines.map((l) => `${l.product_name} ${l.pack_size} × ${l.quantity_units}`).join(", "))),
        h("td.num", null, String(o.total_units)),
        h("td.num", null, h("b", null, fmtINR(o.order_value_inr))),
        h("td", null, langBadge(o.language, { small: true })),
        h("td", null, chip("", o.channel === "text_sim" ? "Text" : "Voice", { icon: o.channel === "text_sim" ? "keyboard" : "phone" })),
        h("td", null, chip(o.confirmation_status === "CONFIRMED" ? "live" : "ended", humanize(o.confirmation_status), { icon: "check" })));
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
          h("span.sep", { "aria-hidden": "true" }), h("span.big-num.num", null, fmtINR(total)), h("span.muted", null, "billing value")),
        h("button.btn.btn-soft.btn-sm", { type: "button", onclick: () => downloadJson("marico-orders.json", orders) }, icon("copy"), "Download JSON")),
      h("section.card.table-card", null, h("div.table-wrap", null, h("table.table.orders-table", null,
        h("thead", null, h("tr", null, h("th", null, "Time"), h("th", null, "Retailer"), h("th", null, "Items"), h("th.num", null, "Units"),
          h("th.num", null, "Value"), h("th", null, "Language"), h("th", null, "Channel"), h("th", null, "Status"))),
        h("tbody", null, rows)))));
  });
}

/**
 * The expanded order: lines with prices and margins, plus the JSON with a copy button.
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
  return h("div.order-detail", null,
    h("div.order-lines", null,
      h("table.table.lines-table", null,
        h("thead", null, h("tr", null, h("th", null, "SKU"), h("th.num", null, "Qty"), h("th.num", null, "Rate"), h("th.num", null, "MRP"),
          h("th.num", null, "Value"), h("th", null, "Source"))),
        h("tbody", null, o.lines.map((l) => h("tr", null,
          h("td", null, h("b", null, `${l.product_name} ${l.pack_size}`), h("div.faint", null, `${l.sku_id} · ${l.brand}`)),
          h("td.num", null, `${l.quantity_units} ${l.selling_unit || ""}`),
          h("td.num", null, fmtINR(l.unit_price_inr)), h("td.num", null, fmtINR(l.mrp_inr)),
          h("td.num", null, h("b", null, fmtINR(l.line_value_inr))),
          h("td", null, chip(l.source === "retailer" ? "" : "accent", humanize(l.source))))))),
      h("dl.order-facts", null,
        h("dt", null, "Order ID"), h("dd.mono", null, o.order_id),
        h("dt", null, "Idempotency key"), h("dd.mono", null, o.idempotency_key),
        h("dt", null, "Distributor"), h("dd", null, o.distributor_id),
        h("dt", null, "Confirmed by"), h("dd", null, o.confirmation ? `“${o.confirmation.utterance}” (read-back v${o.confirmation.read_back_version})` : "–"))),
    h("div.order-json-wrap", null, h("div.row.between", null, h("span.section-title", null, "Order JSON"), copyBtn), jsonView(o)));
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
    case "DNCUpdate":
      return `Do-not-call: ${r.reason || "requested"}${r.utterance ? ` (“${r.utterance}”)` : ""}`;
    case "RecommendationEvent":
      return `${humanize(r.kind)} · ${r.sku_id} · ${humanize(r.outcome)}`;
    case "ConsentRecord":
      return `${humanize(r.purpose)} · ${r.granted === true || r.granted === "True" ? "notice given" : "declined"} · ${langInfo(r.language).name}`;
    case "Escalation":
      return `${humanize(r.reason)} · ${r.urgency} urgency · ${humanize(r.status)}`;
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
    return { records: data.records || [], calls };
  };
  return load(el, fetcher, ({ records, calls }) => {
    const counts = new Map();
    for (const r of records) counts.set(r._kind, (counts.get(r._kind) || 0) + 1);
    const kinds = [...counts.keys()].sort((a, b) => {
      const ia = KIND_ORDER.indexOf(a);
      const ib = KIND_ORDER.indexOf(b);
      return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib) || a.localeCompare(b);
    });
    const filters = [["all", "All", records.length], ...kinds.map((k) => [k, humanize(k.replace(/([a-z])([A-Z])/g, "$1 $2")), counts.get(k)]),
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
        h("td", null, chip(kindTone(rec._kind), humanize(rec._kind.replace(/([a-z])([A-Z])/g, "$1 $2")))),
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
 * Render the KPI tiles and the two ranked bar charts.
 *
 * Args:
 *   el: View element.
 * Returns:
 *   Promise.
 */
function renderInsights(el) {
  // KPIs and confirmed orders, fetched together.
  const fetcher = async () => {
    const [k, rec] = await Promise.all([capi("/api/kpis"), capi("/api/records")]);
    return { k, orders: rec.orders || [] };
  };
  return load(el, fetcher, ({ k, orders }) => {
    const offered = Number(k.cross_sell_offered || 0);
    const accepted = Number(k.cross_sell_accepted || 0);
    const byLang = new Map();
    for (const o of orders) {
      const key = langInfo(o.language).name;
      byLang.set(key, (byLang.get(key) || 0) + Number(o.order_value_inr || 0));
    }
    // Value formatter for the percentage charts.
    const pct = (v) => fmtPct(v);
    mount(el,
      h("div.kpi-row", null,
        statTile({ label: "Calls", value: k.calls, icon: "phone", note: "Voice and text, all outcomes" }),
        statTile({ label: "Orders placed", value: k.orders, icon: "orders", note: "Confirmed after the read-back" }),
        statTile({ label: "Conversion", value: k.conversion, format: pct, ratio: k.conversion, ratioLabel: "Conversion",
          icon: "trend", note: "Orders per call" }),
        statTile({ label: "Average order value", value: k.avg_order_value_inr, format: fmtINR, icon: "package",
          note: "Billing price (distributor rate)" }),
        statTile({ label: "Lines per order", value: k.lines_per_order, format: (v) => fmtNum(Math.round(v * 100) / 100),
          icon: "table", note: "SKUs in a confirmed order" }),
        statTile({ label: "Cross-sell accepted", value: accepted, format: (v) => fmtNum(Math.round(v)), icon: "sparkles",
          ratio: offered ? accepted / offered : 0, ratioLabel: "Cross-sell acceptance",
          note: offered ? `${accepted} of ${offered} offers (${fmtPct(accepted / offered)})` : "No offers yet" })),
      h("div.chart-grid", null,
        rankedBars({ title: "Call outcomes", sub: "How each call ended", shareOf: "calls", tableHeaders: ["Outcome", "Calls"],
          rows: Object.entries(k.outcomes || {}).map(([o, n]) => ({ label: outcomeInfo(o).label, value: n })),
          emptyText: "No calls yet. Place a call or run a text call." }),
        rankedBars({ title: "Order value by language", sub: "Confirmed orders, billing value", shareOf: "order value",
          tableHeaders: ["Language", "Order value"], format: fmtINR,
          rows: [...byLang.entries()].map(([label, value]) => ({ label, value })),
          emptyText: "No confirmed orders yet." })),
      h("p.faint.footnote", null, "Counts come from the call logs, orders and recommendation events stored by the agent. "
        + "Every retailer, product and price in this demo is synthetic."));
  });
}

// ============================================================================================ text simulator
/**
 * Build the Text simulator: retailer picker, voice picker, start button, and a text-mode call panel.
 *
 * Args:
 *   el: View element.
 */
function buildText(el) {
  dom.pickSearch = h("input.input", { type: "search", placeholder: "Search shop, city, ID or language", "aria-label": "Search retailers",
    oninput: (e) => {
      state.textQuery = e.target.value;
      renderPickList();
    } });
  dom.pickList = h("ul.pick-list", { role: "listbox", "aria-label": "Retailers" });
  dom.textStart = h("button.btn.btn-primary.btn-block", { type: "button", onclick: () => startTextCall() }, icon("message"), "Start text call");
  dom.textVoice = h("div");
  const panelRoot = h("div.text-panel");
  mount(el, h("div.text-grid", null,
    h("section.card.card-pad.setup-card", null,
      h("div.setup-step", null, h("span.step-n", null, "1"), h("span", null, "Pick a retailer")),
      h("div.search", null, icon("search"), dom.pickSearch),
      dom.pickList,
      h("div.setup-step", null, h("span.step-n", null, "2"), h("span", null, "Pick the agent's voice")),
      dom.textVoice,
      h("div.setup-step", null, h("span.step-n", null, "3"), h("span", null, "Start and type as the retailer")),
      dom.textStart,
      h("p.faint.small", null, "The agent answers with the same rules, templates and safety rails as on a voice call. Orders you confirm here are real records in this demo.")),
    panelRoot));
  mount(dom.textVoice, voicePicker());
  if (MOCK && new URLSearchParams(window.location.search).get("scene") === "text") {
    // Mock-only demo scene: start a scripted text call and type three retailer lines, so the text panel can be
    // reviewed without clicking (the scripted replies come from mock-data.js).
    setTimeout(async () => {
      await startTextCall();
      for (const line of ["haan ji", "haan boliye", "Parachute 500 ml ke 10 bhej do"]) await textPanel.sendText(line);
    }, 400);
  }
  textPanel = new CallPanel(panelRoot, store, {
    mode: "text", onSend: sendTextLine, quickReplies: QUICK_REPLIES,
    // A text call has no server-side hang-up route: ending it here just closes it in this console (the engine
    // session is dropped with the process; nothing is confirmed without the retailer's read-back "yes").
    onHangup: (call) => store.apply({ type: "call.ended", call_id: call.call_id, reason: "console_hung_up" }),
    empty: () => h("div.empty", null, h("div.empty-art.big", null, icon("keyboard")),
      h("h3", null, "Start a text call"),
      h("p", null, "Pick a retailer on the left. The agent opens in the shop's language; type the retailer's replies in Hindi, English or a mix."),
      h("div.chip-row.center", null, ["haan ji", "Parachute 200 ml ke 10 bhej do", "Let's talk in English"].map((t) => chip("", t, { icon: "message" })))),
  });
  renderPickList();
}

/** Render the retailer picker list (filtered by the search box; do-not-call shops shown but not selectable). */
function renderPickList() {
  if (!dom.pickList) return;
  const q = state.textQuery.trim().toLowerCase();
  const list = state.retailers.filter((r) => !q || [r.retailer_id, r.name, r.city, r.state, r.language, langInfo(r.language).native]
    .some((x) => String(x || "").toLowerCase().includes(q))).slice(0, 60);
  if (!state.retailers.length) {
    mount(dom.pickList, h("li.faint.pick-empty", null, "Loading retailers…"));
    return;
  }
  if (!list.length) {
    mount(dom.pickList, h("li.faint.pick-empty", null, "No retailer matches. Try a city, a language or an ID like R059."));
    return;
  }
  mount(dom.pickList, list.map((r) => {
    const sel = r.retailer_id === state.textRid;
    return h("li.pick", {
      role: "option", "aria-selected": String(sel), "aria-disabled": r.do_not_call ? "true" : null, tabindex: r.do_not_call ? "-1" : "0",
      class: r.do_not_call ? "is-dnc" : null,
      onclick: () => selectTextRetailer(r),
      onkeydown: (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          selectTextRetailer(r);
        }
      },
    },
    avatar(r.retailer_id, r.name, "sm"),
    h("span.pick-main", null, h("b", null, r.name), h("span.faint", null, `${r.retailer_id} · ${r.city}`)),
    r.do_not_call ? chip("dnc", "Do not call", { icon: "shield" }) : langBadge(r.language, { small: true }));
  }));
  const current = state.retailerById.get(state.textRid);
  dom.textStart.disabled = !current || current.do_not_call;
  const selected = dom.pickList.querySelector('[aria-selected="true"]');
  if (selected && !state.textQuery) selected.scrollIntoView({ block: "nearest" });
}

/**
 * Select the retailer for the next text call.
 *
 * Args:
 *   r: Public retailer row.
 */
function selectTextRetailer(r) {
  if (r.do_not_call) {
    toast({ kind: "warn", icon: "shield", title: `${r.name} is on the do-not-call list`, body: "The agent never calls this shop, by voice or text.", timeout: 3500 });
    return;
  }
  state.textRid = r.retailer_id;
  renderPickList();
}

/**
 * Start a text call for the selected retailer and show it in the text panel.
 *
 * Args:
 *   override: Confirmed despite pre-call warnings (sent after the operator chose "Call anyway").
 */
async function startTextCall(override = false) {
  const r = state.retailerById.get(state.textRid);
  if (!r) return;
  dom.textStart.disabled = true;
  mount(dom.textStart, h("span.spinner", { "aria-hidden": "true" }), "Starting…");
  let retry = false;
  try {
    const body = { voice: state.voice };
    if (override === true) body.override = true;
    const res = await capi(`/api/text-call/${encodeURIComponent(r.retailer_id)}`, { body });
    const snap = res.snapshot || {
      call_id: res.call_id, retailer_id: r.retailer_id, retailer_name: r.name, city: r.city, channel: "text_sim",
      phase: res.phase, language: res.language, turn_index: 1, user: null,
      agent: { text: res.agent, language: res.language }, moves: [], events: [],
    };
    store.apply({ ...snap, call_id: res.call_id, channel: "text_sim", type: "call.started" });
    textPanel.show(res.call_id);
  } catch (err) {
    const warnings = precallWarnings(err);
    if (warnings && override !== true) {
      retry = await confirmPrecall(r.name, warnings);
    } else if (errorReason(err).reason === "outside_calling_hours") {
      toast({ kind: "warn", icon: "clock", title: "Outside calling hours", body: "Calls are placed only between 09:00 and 21:00." });
    } else if (err.status === 403) {
      toast({ kind: "bad", icon: "shield", title: `${r.name} is on the do-not-call list`, body: "The server refused the call." });
    } else if (err.status !== 401) {
      toast({ kind: "bad", title: "Could not start the text call", body: errorReason(err).message });
    }
  } finally {
    mount(dom.textStart, icon("message"), "Start text call");
    renderPickList();
  }
  if (retry) await startTextCall(true);
}

/**
 * Send one typed retailer line and apply the engine's snapshot.
 *
 * Args:
 *   call: Call state.
 *   text: The retailer's line.
 * Returns:
 *   Promise.
 * Raises:
 *   Error so the panel restores the input on failure.
 */
async function sendTextLine(call, text) {
  let res;
  try {
    res = await capi(`/api/text-call/${encodeURIComponent(call.retailer_id)}/${encodeURIComponent(call.call_id)}`, { body: { text } });
  } catch (err) {
    if (err.status === 404) {
      store.apply({ type: "call.ended", call_id: call.call_id, reason: "error" });
      throw new Error("This text call expired on the server (it restarted). Start a new one.");
    }
    throw err;
  }
  const snap = res.snapshot || {
    call_id: call.call_id, phase: res.phase, language: res.language, turn_index: call.turnIndex + 2,
    user: { text, language: res.language }, agent: { text: res.agent, language: res.language }, moves: res.moves || [],
    events: [], order: res.order || null, ended: Boolean(res.end), channel: "text_sim",
  };
  const type = snap.type && snap.type !== "call.started" ? snap.type : "call.turn";
  store.apply({ ...snap, call_id: call.call_id, channel: "text_sim", type });
}

boot();
