/**
 * The live call model and view shared by the console's "Live calls" and "Text simulator" screens.
 *
 * What this module owns:
 * - CallStore: a reducer from the backend's call events (call.ringing / declined / no_answer / started / turn /
 *   caption / agent_speaking / ended, and the text-call "snapshot") to one in-memory state per call_id. It is
 *   idempotent: the same snapshot arriving twice (HTTP response and the bus copy of a text turn) renders once.
 * - CallPanel: the call screen: header (shop, language, status, timer, latency, hang up), the phase stepper,
 *   transcript bubbles with greyed interim captions, the pre-call brief (when ready), the cart with line values and a
 *   counting total, the events feed (callbacks, complaints, escalations, do-not-call), and the confirmed order
 *   (banner; JSON collapsed under it).
 * - briefCard: the "Pre-call brief" card, also used by the console's Text messages thread.
 * What it must never do: call the backend itself (the console passes callbacks), or render untrusted text with
 * innerHTML.
 *
 * Decision: one reducer for voice and text calls over two code paths, because both channels publish the same
 * call_snapshot shape; one panel then shows any call the same way, which is what the demo needs to prove.
 */
import {
  END_REASONS, STEPS, avatar, chip, copyText, countUp, fmtDuration, fmtINR, fmtWhen, h, humanize, icon, jsonView,
  langBadge, langInfo, mount, normText, outcomeInfo, phaseStep, reducedMotion, toast,
} from "./common.js";

/** Statuses after which a call never changes again. */
const TERMINAL = new Set(["ended", "declined", "no_answer"]);

/** Engine phases that leave the main line of the stepper (shown as an exit badge). */
const EXIT_PHASES = new Set(["NOT_INTERESTED", "WRONG_PARTY", "DNC", "COMPLAINT", "HUMAN_ESCALATION", "DROPPED",
  "BUSY", "CALLBACK"]);

/**
 * A fresh call state.
 *
 * Args:
 *   callId: The call ID.
 * Returns:
 *   The state object.
 */
function newCall(callId) {
  return {
    call_id: callId, retailer_id: null, retailer_name: null, city: null, channel: null, voice: null,
    agent_name: null, device_id: null, status: "ringing", phase: null, language: null, cart: null, order: null,
    outcome: null, ended: false, reason: null, summary: null,
    bubbles: [], bubbleKeys: new Set(), interim: { agent: null, retailer: null },
    feed: [], feedKeys: new Set(), startedAt: null, endedAt: null, ringExpiresAt: null, latency: null,
    agentSpeaking: false, step: -1, maxStep: -1, exit: null, turnIndex: 0, updatedAt: Date.now(),
    transcriptLoaded: false, brief: null,
  };
}

/**
 * Copy defined fields from a source object onto a call (never overwrite with null/undefined).
 *
 * Args:
 *   call: Call state.
 *   src: Source object.
 *   keys: Field names to copy.
 */
function copyDefined(call, src, keys) {
  for (const k of keys) {
    if (src[k] !== undefined && src[k] !== null) call[k] = src[k];
  }
}

/** Holds every call this console has seen, keyed by call_id; emits "change" events. */
export class CallStore extends EventTarget {
  /** Create an empty store. */
  constructor() {
    super();
    this.calls = new Map();
  }

  /**
   * A call by ID.
   *
   * Args:
   *   callId: Call ID.
   * Returns:
   *   The call state or null.
   */
  get(callId) {
    return this.calls.get(callId) || null;
  }

  /**
   * Get or create a call, merging seed fields.
   *
   * Args:
   *   callId: Call ID.
   *   seed: Fields to merge (undefined/null values ignored).
   * Returns:
   *   The call state.
   */
  ensure(callId, seed = {}) {
    let call = this.calls.get(callId);
    if (!call) {
      call = newCall(callId);
      this.calls.set(callId, call);
    }
    copyDefined(call, seed, Object.keys(seed));
    return call;
  }

  /**
   * Calls sorted with live ones first, then the most recently updated.
   *
   * Returns:
   *   Array of call states.
   */
  list() {
    return [...this.calls.values()].sort((a, b) => {
      const la = TERMINAL.has(a.status) ? 1 : 0;
      const lb = TERMINAL.has(b.status) ? 1 : 0;
      return la - lb || b.updatedAt - a.updatedAt;
    });
  }

  /**
   * Seed a call from a CallView (console hello or /api/live/calls).
   *
   * Args:
   *   view: {call_id, device_id, retailer_id, retailer_name, status, voice, started_at, ended_at, last_event}.
   * Returns:
   *   The call state.
   */
  seed(view) {
    const call = this.ensure(view.call_id, {
      device_id: view.device_id, retailer_id: view.retailer_id, retailer_name: view.retailer_name,
      status: view.status, voice: view.voice,
    });
    const started = Date.parse(view.started_at || "");
    // Server and browser clocks can differ; only trust the server start time when it looks plausible.
    if (!call.startedAt && Number.isFinite(started) && Math.abs(Date.now() - started) < 3600e3) call.startedAt = started;
    if (view.ended_at && !call.endedAt) {
      const ended = Date.parse(view.ended_at);
      call.endedAt = Number.isFinite(ended) ? ended : Date.now();
    }
    if (view.last_event && typeof view.last_event === "object") {
      applySnapshot(call, view.last_event, true);
      if (view.last_event.type === "call.ended") {
        call.reason = view.last_event.reason || call.reason;
        call.summary = view.last_event.summary || call.summary;
      }
    }
    if (view.status) call.status = view.status;
    call.updatedAt = Date.now();
    this._emit(call, { type: "seed" }, []);
    return call;
  }

  /**
   * Apply one bus event (or a text-call snapshot) and notify listeners.
   *
   * Args:
   *   ev: Event with "type" and "call_id".
   *   quiet: True when replaying history (no toasts).
   * Returns:
   *   The updated call state, or null for events without a call_id.
   */
  apply(ev, quiet = false) {
    if (!ev || !ev.call_id) return null;
    const call = this.ensure(ev.call_id);
    let notices = [];
    switch (ev.type) {
      case "call.ringing":
        copyDefined(call, ev, ["device_id", "retailer_id", "retailer_name", "voice"]);
        if (!TERMINAL.has(call.status)) call.status = "ringing";
        call.ringExpiresAt = Date.now() + Number(ev.expires_in || 30) * 1000;
        break;
      case "call.declined":
        copyDefined(call, ev, ["device_id", "retailer_id"]);
        call.status = "declined";
        call.reason = ev.reason || "declined";
        call.endedAt = Date.now();
        notices.push({ kind: "warn", icon: "hangup", title: `${call.retailer_name || ev.retailer_id} declined the call`,
          body: ev.reason === "busy" ? "The retailer was busy." : "The retailer pressed Decline." });
        break;
      case "call.no_answer":
        copyDefined(call, ev, ["device_id", "retailer_id"]);
        call.status = "no_answer";
        call.endedAt = Date.now();
        notices.push({ kind: "warn", icon: "phone", title: `No answer from ${call.retailer_name || ev.retailer_id}`,
          body: "The phone rang until the ring timed out." });
        break;
      case "call.caption":
        applyCaption(call, ev);
        break;
      case "call.agent_speaking":
        call.agentSpeaking = Boolean(ev.speaking);
        break;
      case "call.failover":
        // A backup speech provider took over mid-call (E45); the call goes on and is flagged for review.
        notices.push({ kind: "warn", icon: "escalation",
          title: ev.service === "stt" ? "Backup speech recognition took over" : "Backup voice took over",
          body: ev.detail || "Sarvam failed during the call; Gemini continues it. The call is flagged for review." });
        break;
      case "call.started":
      case "call.turn":
      case "snapshot":
        if (!call.startedAt) call.startedAt = Date.now();
        if (!TERMINAL.has(call.status)) call.status = "in_call";
        notices = applySnapshot(call, ev, quiet);
        if (ev.ended && ev.type !== "call.ended" && call.channel === "text_sim") {
          // A text call ends with the engine's last reply; the bus may not send call.ended for it.
          markEnded(call, ev.reason || "agent_closed", ev.summary);
        }
        break;
      case "call.ended":
        notices = applySnapshot(call, ev, quiet);
        markEnded(call, ev.reason, ev.summary);
        break;
      default:
        break;
    }
    call.updatedAt = Date.now();
    this._emit(call, ev, quiet ? [] : notices);
    return call;
  }

  /**
   * Dispatch a change event.
   *
   * Args:
   *   call: The call.
   *   ev: The event applied.
   *   notices: Toast-worthy notices produced by the event.
   */
  _emit(call, ev, notices) {
    this.dispatchEvent(new CustomEvent("change", { detail: { call, event: ev, notices } }));
  }
}

/**
 * Mark a call ended.
 *
 * Args:
 *   call: Call state.
 *   reason: End reason.
 *   summary: Summary dict from the backend.
 */
function markEnded(call, reason, summary) {
  call.status = "ended";
  call.ended = true;
  call.reason = reason || call.reason || "agent_closed";
  if (summary) call.summary = summary;
  if (!call.endedAt) call.endedAt = Date.now();
  call.agentSpeaking = false;
  call.interim = { agent: null, retailer: null };
}

/**
 * Apply a caption: interim or final text that is not yet a transcript bubble.
 *
 * Args:
 *   call: Call state.
 *   ev: {speaker, text, final, language}.
 */
function applyCaption(call, ev) {
  const speaker = ev.speaker === "agent" ? "agent" : "retailer";
  const text = String(ev.text || "").trim();
  if (!text) {
    call.interim[speaker] = null;
    return;
  }
  // A caption already present in the last bubble is dropped, so the same words never show twice.
  // Decision: bubbles come only from call.started/call.turn snapshots (the engine's record), over captions, which
  // drive only the greyed live line.
  const last = [...call.bubbles].reverse().find((b) => b.speaker === speaker);
  if (last && normText(last.text).includes(normText(text))) {
    call.interim[speaker] = null;
    return;
  }
  call.interim[speaker] = { text, final: Boolean(ev.final), language: ev.language || null, at: Date.now() };
}

/**
 * Merge a call snapshot (the shared call-event shape) into the call state.
 *
 * Args:
 *   call: Call state.
 *   ev: Snapshot event.
 *   quiet: When true, no notices are produced (history replay).
 * Returns:
 *   Notices for toasts.
 */
export function applySnapshot(call, ev, quiet = false) {
  copyDefined(call, ev, ["retailer_id", "retailer_name", "city", "channel", "voice", "agent_name", "device_id",
    "phase", "language", "outcome"]);
  if (ev.cart) call.cart = ev.cart;
  if (ev.order) call.order = ev.order;
  if (ev.brief) call.brief = ev.brief;
  if (ev.latency !== undefined && ev.latency !== null) call.latency = ev.latency;
  const turn = Number(ev.turn_index || 0);
  call.turnIndex = Math.max(call.turnIndex, turn);
  if (ev.user && ev.user.text) {
    addBubble(call, `u:${turn}`, "retailer", ev.user.text, ev.user.language || ev.language);
    call.interim.retailer = null;
  }
  if (ev.agent && ev.agent.text) {
    addBubble(call, `a:${turn}`, "agent", ev.agent.text, ev.agent.language || ev.language);
    if (call.interim.agent && normText(ev.agent.text).includes(normText(call.interim.agent.text))) {
      call.interim.agent = null;
    }
  }
  const step = phaseStep(ev.phase);
  if (step >= 0) {
    call.step = step;
    call.maxStep = Math.max(call.maxStep, step);
    if (ev.phase !== "CLOSE") call.exit = null;
  } else if (ev.phase && EXIT_PHASES.has(ev.phase)) {
    call.exit = ev.phase;
  }
  if (ev.order && ev.order.confirmation_status === "CONFIRMED") {
    call.maxStep = STEPS.length - 1;
    call.step = STEPS.length - 1;
  }
  return deriveFeed(call, ev, turn, quiet);
}

/**
 * Add a transcript bubble once.
 *
 * Args:
 *   call: Call state.
 *   key: Dedupe key ("u:<turn>" or "a:<turn>").
 *   speaker: "agent" or "retailer".
 *   text: Text.
 *   language: Language code.
 */
function addBubble(call, key, speaker, text, language) {
  if (call.bubbleKeys.has(key)) return;
  // A second copy of the same words from the same speaker (e.g. a seeded last_event, then the live event) is
  // also skipped.
  const last = call.bubbles[call.bubbles.length - 1];
  if (last && last.speaker === speaker && last.text === text && key.split(":")[0] === last.key.split(":")[0]) {
    call.bubbleKeys.add(key);
    return;
  }
  call.bubbleKeys.add(key);
  call.bubbles.push({ key, speaker, text, language, at: Date.now() });
}

/**
 * Add a feed item once.
 *
 * Args:
 *   call: Call state.
 *   key: Dedupe key.
 *   item: {icon, tone, title, detail}.
 * Returns:
 *   True when the item is new.
 */
function addFeed(call, key, item) {
  if (call.feedKeys.has(key)) return false;
  call.feedKeys.add(key);
  call.feed.push({ ...item, at: Date.now() });
  return true;
}

/**
 * Turn a snapshot's tool events, moves and outcome into feed items and toast notices.
 *
 * Args:
 *   call: Call state.
 *   ev: Snapshot.
 *   turn: Turn index.
 *   quiet: No notices when true.
 * Returns:
 *   Notices.
 */
function deriveFeed(call, ev, turn, quiet) {
  const notices = [];
  const who = call.retailer_name || call.retailer_id || "Retailer";
  const moves = Array.isArray(ev.moves) ? ev.moves : [];
  for (const [i, e] of (Array.isArray(ev.events) ? ev.events : []).entries()) {
    const key = `${turn}:e${i}:${e.tool || e.llm || "x"}`;
    if (e.tool === "confirm_order") {
      if (addFeed(call, key, { icon: "checkcircle", tone: "live", title: "Order confirmed",
        detail: `${fmtINR(e.total)} · ${String(e.order_id || "").slice(0, 8)}` })) {
        notices.push({ kind: "ok", icon: "checkcircle", title: `Order confirmed · ${fmtINR(e.total)}`,
          body: `${who} confirmed the read-back. The order is listed under Orders.` });
      }
    } else if (e.tool === "schedule_callback") {
      if (addFeed(call, key, { icon: "calendar", tone: "accent", title: "Callback booked", detail: fmtWhen(e.due_at) })) {
        notices.push({ kind: "info", icon: "calendar", title: "Callback booked", body: `${who} · ${fmtWhen(e.due_at)}` });
      }
    } else if (e.tool === "log_complaint") {
      if (addFeed(call, key, { icon: "flag", tone: "saffron", title: "Complaint logged",
        detail: `Order ref ${e.order_ref || "–"}` })) {
        notices.push({ kind: "warn", icon: "flag", title: "Complaint logged", body: `${who} · order ${e.order_ref || "–"}` });
      }
    } else if (e.tool === "get_last_order") {
      addFeed(call, key, { icon: "records", tone: "", title: "Checked the last order", detail: `${e.sku_id} · ${e.transaction_id}` });
    }
    // Decision: cart edits, read-back versions and LLM turns are not feed events (the cart, the stepper and the
    // latency chip already show them); the feed keeps what a supervisor acts on: confirmations, callbacks,
    // complaints, escalations, language switches, offers, blocked replies and do-not-call.
  }
  const moveFeed = {
    escalate: { icon: "headset", tone: "saffron", title: "Passed to a person", detail: "Escalation packet created" },
    switch_language: { icon: "globe", tone: "accent", title: "Language switched",
      detail: `Now ${langInfo(ev.language).name}` },
    offer_alternative: { icon: "refresh", tone: "", title: "Offered an in-stock alternative", detail: "Stock checked" },
    offer_cross_sell: { icon: "sparkles", tone: "", title: "Cross-sell offered", detail: "One offer per call" },
  };
  for (const m of moves) {
    if (moveFeed[m] && addFeed(call, `${turn}:m:${m}`, moveFeed[m]) && m === "escalate") {
      notices.push({ kind: "warn", icon: "headset", title: "Escalated to a person", body: `${who} · see Escalations` });
    }
    if (m.startsWith("rail_blocked")) {
      addFeed(call, `${turn}:m:${m}`, { icon: "shield", tone: "dnc", title: "Reply blocked by a safety rail",
        detail: m.split(":")[1] || "" });
    }
  }
  if (ev.outcome === "DNC" && addFeed(call, "outcome:DNC", { icon: "shield", tone: "dnc", title: "Do-not-call recorded",
    detail: "Effective immediately" })) {
    notices.push({ kind: "bad", icon: "shield", title: "Do-not-call recorded", body: `${who} will not be called again.` });
  }
  return quiet ? [] : notices;
}

// ======================================================================================== the panel
/**
 * Display name of the model that wrote a brief ("gemini-3.1-pro-preview" -> "Gemini 3.1 Pro").
 *
 * Args:
 *   model: Model ID.
 * Returns:
 *   Short label.
 */
function modelLabel(model) {
  const m = /^gemini-(\d+(?:\.\d+)?)-(pro|flash-lite|flash)/i.exec(String(model || ""));
  if (!m) return String(model || "");
  return `Gemini ${m[1]} ${m[2].split("-").map((w) => w[0].toUpperCase() + w.slice(1)).join("-")}`;
}

/**
 * The "Pre-call brief" card: what the strongest model suggests leading with, written before the call or message.
 *
 * Decision: a collapsible card that is hidden unless the brief is ready (or quietly "Preparing…"), over showing
 * failed or disabled briefs, because the brief is advice for the supervisor; the call never waits for it.
 *
 * Args:
 *   brief: snapshot.brief ({status, model, headline, lead_sku_id, lead_reason, talking_points, objections}) or null;
 *     an optional ``lead_name`` (product name) is preferred over looking the SKU up.
 *   nameFor: Optional function turning a SKU ID into a product name (falls back to the SKU ID).
 * Returns:
 *   Element, or null when there is nothing to show.
 */
export function briefCard(brief, nameFor = (sku) => sku) {
  if (!brief || (brief.status !== "ready" && brief.status !== "pending")) return null;
  const label = brief.model ? h("span.brief-model", null, icon("sparkles"), modelLabel(brief.model)) : null;
  if (brief.status === "pending") {
    return h("section.side-card.brief-card.is-pending", null,
      h("div.side-head", null, h("span.side-title", null, icon("bot"), "Pre-call brief"), label),
      h("p.faint.small.brief-wait", null, h("span.spinner", { "aria-hidden": "true" }), "Preparing brief…"));
  }
  const points = (brief.talking_points || []).slice(0, 4);
  const objections = (brief.objections || []).slice(0, 3);
  return h("details.side-card.brief-card", { open: true },
    h("summary.side-head", null, h("span.side-title", null, icon("bot"), "Pre-call brief"), label),
    brief.headline ? h("p.brief-headline", null, brief.headline) : null,
    brief.lead_sku_id ? h("p.brief-lead", null, h("b", null, `Lead with ${brief.lead_name || nameFor(brief.lead_sku_id)}`),
      brief.lead_reason ? `: ${brief.lead_reason}` : "") : null,
    points.length ? h("ul.brief-points", null, points.map((p) => h("li", null, p))) : null,
    objections.length ? h("ul.brief-objections", null, objections.map((o) => h("li", null,
      h("span.faint", null, "If "), `“${o.objection}”`, h("span.brief-arrow", { "aria-hidden": "true" }, " → "), o.answer))) : null);
}

/**
 * Format the latency field of a call event (a number of seconds, or an object of stage timings).
 *
 * Args:
 *   latency: Number or object.
 * Returns:
 *   {text, title} or null.
 */
export function formatLatency(latency) {
  if (latency === null || latency === undefined) return null;
  if (typeof latency === "number") return { text: `${latency.toFixed(2)} s`, title: "Response latency" };
  if (typeof latency !== "object") return null;
  const prefer = ["turn_s", "e2e_s", "total_s", "response_s", "first_audio_s", "agent_s", "llm_s", "turn_ms",
    "e2e_ms", "total_ms", "first_audio_ms", "response_ms"];
  const title = Object.entries(latency)
    .filter(([, v]) => typeof v === "number")
    .map(([k, v]) => `${humanize(k.replace(/_(s|ms)$/, ""))}: ${k.endsWith("_ms") ? (v / 1000).toFixed(2) : v.toFixed(2)} s`)
    .join("\n");
  for (const key of prefer) {
    const v = latency[key];
    if (typeof v === "number") {
      const s = key.endsWith("_ms") ? v / 1000 : v;
      return { text: `${s.toFixed(2)} s`, title: title || "Response latency" };
    }
  }
  const first = Object.entries(latency).find(([, v]) => typeof v === "number");
  if (!first) return null;
  const s = first[0].endsWith("_ms") ? first[1] / 1000 : first[1];
  return { text: `${s.toFixed(2)} s`, title };
}

/**
 * Status chip for a call.
 *
 * Args:
 *   call: Call state.
 * Returns:
 *   The chip element.
 */
export function callStatusChip(call) {
  if (call.status === "ringing") return chip("ringing", "Ringing", { dot: true });
  if (call.status === "in_call") return chip("live", call.channel === "text_sim" ? "Text call" : "Live", { dot: true });
  if (call.status === "declined") return chip("dnc", "Declined", { icon: "hangup" });
  if (call.status === "no_answer") return chip("ended", "No answer", { icon: "phone" });
  const info = outcomeInfo(call.outcome);
  return chip(call.outcome ? info.tone : "ended", call.outcome ? info.label : "Ended", { icon: info.icon });
}

/**
 * The call screen. Re-renders incrementally from a CallStore so animations (new cart lines, totals counting up,
 * new bubbles) only play for what actually changed.
 */
export class CallPanel {
  /**
   * Build the panel.
   *
   * Args:
   *   root: Container element.
   *   store: CallStore.
   *   opts: {mode: "live"|"text", onHangup(call), onSend(text) (text mode), onRedial(call),
   *     empty: () => Node (empty-state content), quickReplies: string[]}.
   */
  constructor(root, store, opts = {}) {
    this.root = root;
    this.store = store;
    this.opts = opts;
    this.callId = null;
    this.dom = null;
    this.rendered = { bubbles: 0, feed: 0, cart: new Map(), status: null };
    this.sending = false;
    store.addEventListener("change", (e) => {
      if (e.detail.call.call_id === this.callId) this.update();
    });
    this.timer = setInterval(() => this.tick(), 1000);
    this.showEmpty();
  }

  /**
   * Focus a call (or show the empty state for null).
   *
   * Args:
   *   callId: Call ID or null.
   */
  show(callId) {
    this.callId = callId;
    if (!callId || !this.store.get(callId)) {
      this.showEmpty();
      return;
    }
    this.build();
    this.update();
  }

  /** The empty state (no call focused). */
  showEmpty() {
    this.callId = null;
    this.dom = null;
    const content = this.opts.empty ? this.opts.empty() : h("div.empty", null, h("h3", null, "No call selected"));
    mount(this.root, h("section.callpanel.callpanel-empty", null, content));
  }

  /** Build the static skeleton of the panel for the focused call. */
  build() {
    const call = this.store.get(this.callId);
    const d = {};
    d.avatarWrap = h("div.cp-avatar.pulse", null,
      h("span.ring-wave"), h("span.ring-wave"), h("span.ring-wave"),
      avatar(call.retailer_id || call.call_id, call.retailer_name || "?", "lg"));
    d.name = h("div.cp-name");
    d.meta = h("div.cp-meta");
    d.status = h("span.cp-status");
    d.timer = h("span.chip.chip-outline.cp-timer", { title: "Call duration" }, icon("clock"), h("span.num", null, "0:00"));
    d.latency = h("span.chip.chip-outline.cp-latency.hidden", null, icon("zap"), h("span.num"));
    d.hangup = h("button.btn.btn-danger.btn-sm", { type: "button", onclick: () => this.opts.onHangup && this.opts.onHangup(call) },
      icon("hangup"), h("span", null, "Hang up"));
    d.redial = h("button.btn.btn-soft.btn-sm.hidden", { type: "button", onclick: () => this.opts.onRedial && this.opts.onRedial(this.store.get(this.callId)) },
      icon("phone"), h("span", null, "Call again"));
    d.stepper = h("ol.stepper", { "aria-label": "Call progress" });
    d.bubbles = h("div.bubbles", { role: "log", "aria-live": "polite", "aria-label": "Transcript" });
    d.interim = h("div.interim", { "aria-hidden": "true" });
    d.typing = h("div.bubble.agent.typing.hidden", { "aria-hidden": "true" }, h("span.dots", null, h("i"), h("i"), h("i")));
    d.scroller = h("div.cp-scroll", null, d.bubbles, d.typing, d.interim);
    d.ringStage = h("div.ring-stage.hidden");
    d.cartBody = h("tbody");
    d.cartEmpty = h("div.cart-empty", null, icon("orders"), h("span", null, "Cart is empty. Lines appear as the retailer orders."));
    d.cartTotal = h("span.cart-total-value", { dataset: { value: "0" } }, fmtINR(0));
    d.cartUnits = h("span.faint.num");
    d.cartStatus = h("span.cart-status");
    d.flags = h("div.cart-flags");
    d.feed = h("ol.feed", { "aria-label": "Call events" });
    d.feedEmpty = h("div.feed-empty.faint", null, "Callbacks, complaints, escalations and do-not-call requests appear here.");
    d.orderBox = h("div.order-box");
    d.briefBox = h("div.brief-box");
    let composer = null;
    if (this.opts.mode === "text") {
      d.input = h("input.input", {
        type: "text", autocomplete: "off", "aria-label": "Retailer's line",
        placeholder: "Type what the retailer says, e.g. Parachute 500 ml ke 10 bhej do",
      });
      d.send = h("button.btn.btn-primary", { type: "submit" }, icon("send"), h("span", null, "Send"));
      composer = h("form.composer", {
        onsubmit: (e) => {
          e.preventDefault();
          this.sendText(d.input.value);
        },
      }, d.input, d.send);
      const quick = (this.opts.quickReplies || []).map((t) => h("button.quick-chip", {
        type: "button", onclick: () => this.sendText(t),
      }, t));
      d.quick = h("div.quick", null, h("span.faint", null, "Try"), quick);
      composer = h("div.composer-wrap", null, composer, d.quick);
    }
    d.root = h("section.callpanel", null,
      h("header.cp-head", null,
        h("div.cp-who", null, d.avatarWrap, h("div.cp-id", null, d.name, d.meta)),
        h("div.cp-actions", null, d.status, d.timer, d.latency, d.redial, d.hangup)),
      d.stepper,
      h("div.cp-body", null,
        h("div.cp-convo", null, d.ringStage, d.scroller, composer),
        h("aside.cp-side", null,
          d.briefBox,
          h("section.side-card", null,
            h("div.side-head", null, h("span.side-title", null, icon("orders"), "Cart"), d.cartStatus),
            h("table.table.cart-table", null,
              h("thead", null, h("tr", null, h("th", null, "Item"), h("th.num", null, "Qty"), h("th.num", null, "Rate"),
                h("th.num", null, "Value"))),
              d.cartBody),
            d.cartEmpty,
            h("div.cart-total", null, h("div", null, h("span.label", null, "Order total"), d.cartUnits), d.cartTotal),
            d.flags),
          h("section.side-card", null,
            h("div.side-head", null, h("span.side-title", null, icon("flag"), "Events")),
            d.feed, d.feedEmpty),
          d.orderBox)));
    this.dom = d;
    this.rendered = { bubbles: 0, feed: 0, cart: new Map(), status: null, orderId: null, stepKey: null };
    mount(this.root, d.root);
  }

  /** Re-render whatever changed for the focused call. */
  update() {
    const call = this.store.get(this.callId);
    if (!call || !this.dom) return;
    const d = this.dom;
    d.root.dataset.status = call.status;
    mount(d.name, call.retailer_name || call.retailer_id || "Unknown shop",
      call.retailer_id ? h("span.faint.cp-rid", null, call.retailer_id) : null);
    mount(d.meta,
      call.city ? h("span", null, call.city) : null,
      call.language ? langBadge(call.language, { small: true }) : null,
      call.agent_name || call.voice ? h("span.cp-voice", null, icon("bot"), `${call.agent_name || humanize(call.voice)} (AI)`) : null,
      call.channel === "text_sim" ? chip("", "Text", { icon: "keyboard" }) : null);
    mount(d.status, callStatusChip(call));
    d.avatarWrap.classList.toggle("ringing", call.status === "ringing");
    d.avatarWrap.classList.toggle("speaking", Boolean(call.agentSpeaking) && call.status === "in_call");
    const live = call.status === "in_call" || call.status === "ringing";
    d.hangup.classList.toggle("hidden", !live);
    mount(d.hangup, icon("hangup"), h("span", null, call.status === "ringing" ? "Cancel" : "Hang up"));
    d.redial.classList.toggle("hidden", live || !this.opts.onRedial || call.channel === "text_sim");
    const lat = formatLatency(call.latency);
    d.latency.classList.toggle("hidden", !lat);
    if (lat) {
      d.latency.lastElementChild.textContent = lat.text;
      d.latency.title = lat.title;
    }
    this.renderStepper(call);
    this.renderRing(call);
    this.renderBubbles(call);
    this.renderCart(call);
    this.renderFeed(call);
    this.renderOrder(call);
    this.renderBrief(call);
    if (d.input) {
      const closed = TERMINAL.has(call.status);
      d.input.disabled = closed || this.sending;
      d.send.disabled = closed || this.sending;
      for (const b of d.quick.querySelectorAll("button")) b.disabled = closed || this.sending;
      d.input.placeholder = closed ? "The call has ended. Start a new text call above."
        : "Type what the retailer says, e.g. Parachute 500 ml ke 10 bhej do";
    }
    this.tick();
  }

  /**
   * The phase stepper (done / current / to-do, plus an exit badge).
   *
   * Args:
   *   call: Call state.
   */
  renderStepper(call) {
    const confirmed = Boolean(call.order && call.order.confirmation_status === "CONFIRMED");
    const key = `${call.step}|${call.maxStep}|${call.exit}|${call.status}|${confirmed}|${call.outcome}`;
    if (key === this.rendered.stepKey) return;
    this.rendered.stepKey = key;
    const ended = TERMINAL.has(call.status);
    const items = STEPS.map((label, i) => {
      let state = "todo";
      if (confirmed || (ended && call.step === STEPS.length - 1 && i <= call.maxStep)) state = "done";
      else if (i < call.step || i < call.maxStep) state = "done";
      else if (i === call.step && !ended) state = "current";
      else if (i === call.maxStep && ended) state = call.exit ? "done" : "done";
      // Confirm is only "done" when an order was actually confirmed.
      if (i === 5 && !confirmed && state === "done") state = ended ? "skipped" : state;
      return h("li", { class: `step-${state}`, "aria-current": state === "current" ? "step" : null },
        h("span.step-dot", null, state === "done" ? icon("check") : h("span", null, String(i + 1))),
        h("span.step-label", null, label));
    });
    const progress = Math.max(0, Math.min(1, (confirmed ? STEPS.length - 1 : Math.max(call.step, call.maxStep)) / (STEPS.length - 1)));
    const exit = call.exit || (ended && call.outcome && call.outcome !== "ORDER_PLACED" ? call.outcome : null);
    mount(this.dom.stepper,
      h("span.stepper-track", { "aria-hidden": "true" }, h("span.stepper-fill", { style: { "--p": progress } })),
      items,
      exit ? h("li.step-exit", null, chip(outcomeInfo(exit).tone || "ended", outcomeInfo(exit).label || humanize(exit),
        { icon: outcomeInfo(exit).icon })) : null);
  }

  /**
   * The ringing / declined / no-answer stage shown before (or instead of) the transcript.
   *
   * Args:
   *   call: Call state.
   */
  renderRing(call) {
    const d = this.dom;
    const show = call.status === "ringing" || ((call.status === "declined" || call.status === "no_answer") && !call.bubbles.length);
    d.ringStage.classList.toggle("hidden", !show);
    d.scroller.classList.toggle("hidden", show);
    if (!show) return;
    if (this.rendered.status === call.status) return;
    this.rendered.status = call.status;
    const ringing = call.status === "ringing";
    const title = ringing ? `Ringing ${call.retailer_name || "the retailer"}'s phone`
      : call.status === "declined" ? "The retailer declined" : "No answer";
    const sub = ringing ? "The phone shows an incoming call from Marico's AI sales assistant."
      : call.status === "declined" ? "Nothing was recorded. You can call again later."
        : "The ring timed out. Try again in the retailer's calling window.";
    mount(d.ringStage,
      h("div.ring-hero.pulse", { class: ringing ? "is-ringing" : "is-idle" },
        h("span.ring-wave"), h("span.ring-wave"), h("span.ring-wave"),
        avatar(call.retailer_id || call.call_id, call.retailer_name || "?", "xl")),
      h("h3", null, title),
      h("p.muted", null, sub),
      ringing ? h("p.ring-count.num", null, "") : null);
  }

  /**
   * Append new transcript bubbles and refresh the interim caption lines.
   *
   * Args:
   *   call: Call state.
   */
  renderBubbles(call) {
    const d = this.dom;
    const atBottom = d.scroller.scrollHeight - d.scroller.scrollTop - d.scroller.clientHeight < 80;
    for (let i = this.rendered.bubbles; i < call.bubbles.length; i += 1) {
      const b = call.bubbles[i];
      const info = langInfo(b.language);
      const who = b.speaker === "agent" ? `${call.agent_name || "Agent"} · AI` : call.retailer_name || "Retailer";
      // Decision: a language badge only on the first bubble and where the language changes (a switch the agent
      // followed), over a badge on every bubble, so the transcript stays clean and a switch stands out.
      const prev = i > 0 ? call.bubbles[i - 1].language : null;
      const showLang = b.language && (i === 0 || (prev && langInfo(prev).code !== info.code));
      d.bubbles.append(h("div.bubble", { class: b.speaker === "agent" ? "agent" : "user" },
        h("div.bubble-meta", null, h("span.who", null, who), showLang ? langBadge(b.language, { small: true }) : null),
        h("p", { lang: info.tag || null }, b.text)));
    }
    if (call.bubbles.length === 0 && this.rendered.bubbles === 0 && call.status === "in_call") {
      if (!d.bubbles.querySelector(".bubbles-hint")) {
        d.bubbles.append(h("div.bubbles-hint.faint", null, "Connecting the voice… the agent opens the call."));
      }
    } else {
      const hint = d.bubbles.querySelector(".bubbles-hint");
      if (hint) hint.remove();
    }
    this.rendered.bubbles = call.bubbles.length;
    // Mark the newest agent bubble as speaking while the agent's audio plays.
    const agentBubbles = d.bubbles.querySelectorAll(".bubble.agent");
    agentBubbles.forEach((el, idx) => el.classList.toggle("speaking",
      Boolean(call.agentSpeaking) && idx === agentBubbles.length - 1 && call.status === "in_call"));
    const lines = [];
    for (const speaker of ["agent", "retailer"]) {
      const cap = call.interim[speaker];
      if (!cap) continue;
      if (cap.final && Date.now() - cap.at > 9000) continue; // stale final caption that never became a turn
      lines.push(h("div.interim-line", { class: `${speaker === "agent" ? "agent" : "user"}${cap.final ? " final" : ""}` },
        h("span.interim-who", null, speaker === "agent" ? "Agent speaking" : "Retailer speaking", h("span.dots", null, h("i"), h("i"), h("i"))),
        h("p", { lang: langInfo(cap.language).tag || null }, cap.text)));
    }
    mount(d.interim, lines);
    d.typing.classList.toggle("hidden", !this.sending);
    if (atBottom || this.sending) d.scroller.scrollTop = d.scroller.scrollHeight;
  }

  /**
   * Render the cart: new lines slide in, changed lines flash, the total counts up.
   *
   * Args:
   *   call: Call state.
   */
  renderCart(call) {
    const d = this.dom;
    const cart = call.cart || { lines: [], total_inr: 0, total_units: 0, status: "OPEN", review_flags: [] };
    const prev = this.rendered.cart;
    const next = new Map();
    const rows = cart.lines.map((ln) => {
      next.set(ln.sku_id, ln.quantity);
      const isNew = !prev.has(ln.sku_id) && prev.size + this.rendered.bubbles > 0;
      const changed = prev.has(ln.sku_id) && prev.get(ln.sku_id) !== ln.quantity;
      const source = ln.source && ln.source !== "retailer" ? chip("accent", ln.source === "cross_sell" ? "cross-sell" : "suggested") : null;
      const pending = ln.state && ln.state !== "OK" ? chip("saffron", humanize(ln.state)) : null;
      return h("tr", { class: isNew ? "row-new" : changed ? "row-changed" : null },
        h("td", { title: ln.sku_id }, h("div.item-name", null, ln.name || ln.sku_id),
          source || pending ? h("div.item-sub.faint", null, source, source && pending ? " " : null, pending) : null),
        h("td.num", null, h("b", null, String(ln.quantity)), h("div.faint.unit", null, ln.selling_unit || "")),
        h("td.num", null, fmtINR(ln.unit_price_inr)),
        h("td.num", null, h("b", null, fmtINR(ln.line_value_inr))));
    });
    mount(d.cartBody, rows);
    this.rendered.cart = next;
    d.cartEmpty.classList.toggle("hidden", cart.lines.length > 0);
    d.cartUnits.textContent = cart.lines.length ? `${cart.total_units} units · ${cart.lines.length} line${cart.lines.length > 1 ? "s" : ""}` : "";
    countUp(d.cartTotal, cart.total_inr || 0, fmtINR);
    const status = call.order && call.order.confirmation_status === "CONFIRMED" ? chip("live", "Confirmed", { icon: "check" })
      : cart.lines.length ? chip("", `Draft v${cart.version ?? 0}`) : null;
    mount(d.cartStatus, status);
    mount(d.flags, (cart.review_flags || []).map((f) => chip("saffron", humanize(f), { icon: "escalation" })));
  }

  /**
   * Append new event-feed items.
   *
   * Args:
   *   call: Call state.
   */
  renderFeed(call) {
    const d = this.dom;
    for (let i = this.rendered.feed; i < call.feed.length; i += 1) {
      const f = call.feed[i];
      d.feed.prepend(h("li.feed-item", { class: f.tone ? `tone-${f.tone}` : null },
        h("span.feed-icon", null, icon(f.icon)),
        h("div.feed-text", null, h("b", null, f.title), f.detail ? h("span.faint", null, f.detail) : null)));
    }
    this.rendered.feed = call.feed.length;
    d.feedEmpty.classList.toggle("hidden", call.feed.length > 0);
  }

  /**
   * The confirmed order JSON (collapsible, with a copy button), or the end summary.
   *
   * Args:
   *   call: Call state.
   */
  renderOrder(call) {
    const d = this.dom;
    const orderId = call.order ? call.order.order_id : null;
    const key = `${orderId}|${call.status}|${call.reason}`;
    if (this.rendered.orderId === key) return;
    this.rendered.orderId = key;
    const parts = [];
    if (call.order) {
      const copy = h("button.btn.btn-sm.btn-ghost", { type: "button", onclick: async () => {
        const ok = await copyText(JSON.stringify(call.order, null, 2));
        toast({ kind: ok ? "ok" : "bad", title: ok ? "Order JSON copied" : "Copy failed", timeout: 2500 });
      } }, icon("copy"), "Copy");
      // Decision: the confirmation banner is always visible and the order JSON is collapsed under it, over an
      // open JSON block, because the operator needs "confirmed, how much" at a glance; the JSON (what the order
      // system receives) stays one click away for the technical review.
      parts.push(h("section.side-card.order-confirmed", null,
        h("div.order-banner", null, icon("checkcircle"),
          h("div", null, h("b", null, `Order confirmed · ${fmtINR(call.order.order_value_inr)}`),
            h("span.faint", null, `${call.order.lines.length} line${call.order.lines.length > 1 ? "s" : ""} · ${call.order.total_units} units · sent to the order system`))),
        h("details.order-json", null,
          h("summary", null, h("span", null, "Order JSON"), h("span.faint.mono", null, String(call.order.order_id || "").slice(0, 8)), copy),
          jsonView(call.order))));
    }
    if (TERMINAL.has(call.status) && call.status === "ended") {
      const info = outcomeInfo(call.outcome);
      const dur = call.summary && call.summary.duration_s !== undefined && call.summary.duration_s !== null ? call.summary.duration_s
        : call.startedAt && call.endedAt ? (call.endedAt - call.startedAt) / 1000 : null;
      parts.unshift(h("section.side-card.end-card", null,
        h("div.side-head", null, h("span.side-title", null, icon(info.icon), "Call ended")),
        h("div.end-grid", null,
          h("span.label", null, "Outcome"), h("span", null, call.outcome ? info.label : "–"),
          h("span.label", null, "Why it ended"), h("span", null, END_REASONS[call.reason] || humanize(call.reason) || "–"),
          h("span.label", null, "Duration"), h("span.num", null, dur !== null ? fmtDuration(dur) : "–"))));
    }
    mount(d.orderBox, parts);
  }

  /**
   * The pre-call brief card (re-rendered only when the brief changes, so an open/closed toggle survives turns).
   *
   * Args:
   *   call: Call state.
   */
  renderBrief(call) {
    const b = call.brief || null;
    const key = b ? `${b.status}|${b.headline}|${b.created_at}` : "none";
    if (this.rendered.briefKey === key) return;
    this.rendered.briefKey = key;
    const names = new Map(((call.cart && call.cart.lines) || []).map((l) => [l.sku_id, l.name]));
    mount(this.dom.briefBox, briefCard(b, (sku) => names.get(sku) || sku));
  }

  /** Once-a-second refresh of the timer and the ring countdown. */
  tick() {
    const call = this.callId ? this.store.get(this.callId) : null;
    if (!call || !this.dom) return;
    const d = this.dom;
    let seconds = 0;
    if (call.startedAt) seconds = ((call.endedAt || Date.now()) - call.startedAt) / 1000;
    d.timer.lastElementChild.textContent = fmtDuration(seconds);
    d.timer.classList.toggle("hidden", call.status === "ringing" || (!call.startedAt && TERMINAL.has(call.status)));
    const count = d.ringStage.querySelector(".ring-count");
    if (count && call.status === "ringing" && call.ringExpiresAt) {
      const left = Math.max(0, Math.round((call.ringExpiresAt - Date.now()) / 1000));
      count.textContent = `Ring times out in ${left} s`;
    }
    // Stale final captions fade out even without new events.
    if (call.status === "in_call") {
      for (const speaker of ["agent", "retailer"]) {
        const cap = call.interim[speaker];
        if (cap && cap.final && Date.now() - cap.at > 9000) {
          call.interim[speaker] = null;
          this.renderBubbles(call);
        }
      }
    }
  }

  /**
   * Send a typed retailer line (text mode).
   *
   * Args:
   *   text: The line.
   */
  async sendText(text) {
    const line = String(text || "").trim();
    const call = this.store.get(this.callId);
    if (!line || !call || TERMINAL.has(call.status) || this.sending || !this.opts.onSend) return;
    this.sending = true;
    this.dom.input.value = "";
    // Show the retailer's line immediately (optimistic), keyed like the server's next turn so it dedupes.
    call.interim.retailer = { text: line, final: true, language: call.language, at: Date.now() };
    this.update();
    try {
      await this.opts.onSend(call, line);
    } catch (err) {
      call.interim.retailer = null;
      toast({ kind: "bad", title: "Message not sent", body: err && err.message ? err.message : String(err) });
    } finally {
      this.sending = false;
      this.update();
      if (!reducedMotion()) this.dom.input.focus();
    }
  }
}
