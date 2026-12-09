/**
 * The built-in fake backend for ?mock=1: every HTTP route and WebSocket the pages use, served in the browser.
 *
 * What this module owns: a tiny in-page "server" (devices, calls, records, escalations, auth) and scripted call
 * timelines that replay real dialogue-engine output (mock-data.js) as the same events the live backend sends:
 * call.ringing -> call.started -> captions -> call.turn ... -> call.ended on the console socket, and hello /
 * caption / state / end frames on the phone's voice socket.
 * What it must never do: reach the network, or pretend to be live (every page shows a "Mock mode" banner).
 *
 * Scenes (query parameter `scene`, for demos and screenshots):
 *   console: "call" auto-dials R059 so a live call is on screen; "signin" (or `signin=1`) shows the sign-in card.
 *   phone:   "waiting" auto-joins R059; "ringing" rings at once; "incall" also accepts; "ended" plays fast to the end.
 *
 * Decision: a fake backend behind the same api()/openSocket() calls over separate demo-only page code, because the
 * pages then run exactly the code paths they run in production, and visual review needs no server, keys or audio.
 */
import { ApiError } from "./common.js";
import { MOCK_DATA } from "./mock-data.js";

const params = new URLSearchParams(window.location.search);
/** The requested scene (see the module docstring). */
export const SCENE = params.get("scene") || "";
/** True when the scene asks for a fast-forwarded call (screenshots of the end state). */
const FAST = SCENE === "ended";
const D = structuredClone(MOCK_DATA);

/** Which scripted call each retailer plays (real engine runs; other retailers reuse the R059 order call). */
const SCRIPTS = { R059: "order", R050: "tamil", R064: "callback", R047: "complaint" };
/** Fake phones that are "online" on the mock console. */
const CONSOLE_DEVICES = ["R059", "R050", "R064", "R001"];

const server = {
  loggedIn: !(params.get("signin") === "1" || SCENE === "signin"),
  failures: 0,
  devices: new Map(),
  calls: new Map(),
  consoles: new Set(),
  phone: null,
  orders: [...D.orders],
  records: [...D.records],
  escalations: [...D.escalations],
  callLogs: [...D.call_logs],
  seq: 0,
};

// ============================================================================================ small helpers
/**
 * Look up a dataset retailer.
 *
 * Args:
 *   rid: Retailer ID.
 * Returns:
 *   The public retailer row or null.
 */
function retailer(rid) {
  return D.retailers.find((r) => r.retailer_id === rid) || null;
}

/**
 * A short random ID (enough for one page's fake calls).
 *
 * Args:
 *   prefix: Prefix.
 * Returns:
 *   The ID.
 */
function newId(prefix) {
  server.seq += 1;
  return `${prefix}-${Date.now().toString(36)}${server.seq.toString(36)}${Math.random().toString(36).slice(2, 6)}`;
}

/**
 * A JSON round-trip copy, so callers can never mutate the fake server's state.
 *
 * Args:
 *   value: Any JSON value.
 * Returns:
 *   A deep copy.
 */
function copy(value) {
  return value === undefined ? undefined : JSON.parse(JSON.stringify(value));
}

/**
 * How long the agent "speaks" a line (roughly the TTS duration), in milliseconds.
 *
 * Args:
 *   text: The agent's line.
 * Returns:
 *   Milliseconds.
 */
function speakMs(text) {
  if (FAST) return 120;
  return Math.max(1300, Math.min(5200, String(text || "").length * 42));
}

/**
 * Build the fake DeviceView for a retailer.
 *
 * Args:
 *   rid: Retailer ID.
 *   minutesAgo: How long ago the phone joined.
 * Returns:
 *   DeviceView.
 */
function makeDevice(rid, minutesAgo = 0) {
  const r = retailer(rid) || { retailer_id: rid, name: rid, city: "", language: "Hindi", do_not_call: false };
  return {
    device_id: newId("dev"), retailer_id: rid, retailer_name: r.name, city: r.city, language: r.language,
    do_not_call: Boolean(r.do_not_call), status: "idle", joined_at: new Date(Date.now() - minutesAgo * 60e3).toISOString(),
    call_id: null, label: null,
  };
}

/**
 * Send an event to every mock console socket.
 *
 * Args:
 *   ev: Event object.
 */
function broadcast(ev) {
  for (const sock of server.consoles) sock._deliver(ev);
}

/**
 * The CallView list the console's hello and /api/live/calls return.
 *
 * Returns:
 *   {active, recent}.
 */
function callViews() {
  const views = [...server.calls.values()].map((c) => c.view);
  return {
    active: views.filter((v) => v.status === "ringing" || v.status === "in_call"),
    recent: views.filter((v) => v.status !== "ringing" && v.status !== "in_call"),
  };
}

// ============================================================================================ scripted calls
/**
 * Snapshots of a scripted call, re-addressed to a new call ID, retailer and voice.
 *
 * Args:
 *   name: Script name in MOCK_DATA.calls.
 *   callId: New call ID.
 *   voice: Voice ID chosen on the console ("sanchita" | "aditya").
 *   deviceId: Device ID.
 * Returns:
 *   Snapshot list.
 */
function scriptFor(name, callId, voice, deviceId) {
  const snaps = copy(D.calls[name] || D.calls.order);
  const preset = (D.config.voices || []).find((v) => v.id === voice);
  const from = snaps[0].agent_name;
  const to = preset ? preset.agent_name : from;
  for (const s of snaps) {
    s.call_id = callId;
    s.device_id = deviceId;
    s.voice = preset ? preset.id : s.voice;
    s.agent_name = to;
    // The scripted lines were recorded with one agent persona; swap the spoken name to match the chosen voice.
    if (s.agent && s.agent.text && from && to) s.agent.text = s.agent.text.split(from).join(to);
    if (s.order) s.order.call_id = callId;
  }
  return snaps;
}

/**
 * Split a line into growing partial captions ("haan" -> "haan ji" -> ...), like streaming STT.
 *
 * Args:
 *   text: Final text.
 * Returns:
 *   Partial texts (the last one is the full text).
 */
function partials(text) {
  const words = String(text).split(/\s+/).filter(Boolean);
  if (words.length <= 2) return [text];
  const cut = Math.max(1, Math.ceil(words.length / 2));
  return [words.slice(0, cut).join(" "), text];
}

/**
 * Play a scripted call as timed events.
 *
 * Args:
 *   call: The fake call record ({id, snaps, timers, ...}).
 *   sink: {console(ev), phone(frame)} receivers (either may be null).
 */
function playScript(call, sink) {
  let t = FAST ? 50 : 300;
  // Schedule a step of the scripted call (timers are kept so a hang-up can cancel them).
  const at = (ms, fn) => call.timers.push(setTimeout(fn, ms));
  // Plausible per-turn timings for the preview's latency figures.
  const latency = () => ({ turn_s: Number((0.62 + Math.random() * 0.5).toFixed(2)), stt_s: 0.31, tts_first_audio_s: 0.28 });
  call.snaps.forEach((snap, i) => {
    if (i > 0 && snap.user && snap.user.text) {
      // The retailer speaks: growing interim captions, then the final one.
      t += FAST ? 60 : 900;
      for (const part of partials(snap.user.text)) {
        const cap = { type: "call.caption", call_id: call.id, speaker: "retailer", text: part, final: false,
          language: snap.user.language || snap.language };
        at(t, () => {
          if (sink.console) sink.console(cap);
          if (sink.phone) sink.phone({ type: "caption", speaker: "retailer", text: part, final: false, language: cap.language });
        });
        t += FAST ? 30 : 520;
      }
      at(t, () => {
        if (sink.phone) sink.phone({ type: "caption", speaker: "retailer", text: snap.user.text, final: true, language: snap.user.language || snap.language });
      });
      t += FAST ? 40 : 650; // end of turn + engine time
    }
    const ev = { ...snap, type: i === 0 ? "call.started" : "call.turn", latency: i === 0 ? null : latency() };
    const agentText = snap.agent ? snap.agent.text : "";
    at(t, () => {
      call.view.last_event = ev;
      if (sink.console) {
        sink.console({ type: "call.agent_speaking", call_id: call.id, speaking: true });
        sink.console(ev);
      }
      if (sink.phone) {
        sink.phone({ type: "caption", speaker: "agent", text: agentText, final: true, language: snap.language });
        sink.phone({ type: "state", phase: snap.phase, language: snap.language, cart: snap.cart });
        sink.phone({ type: "mock_speaking", speaking: true, ms: speakMs(agentText) });
      }
    });
    t += speakMs(agentText);
    at(t, () => {
      if (sink.console) sink.console({ type: "call.agent_speaking", call_id: call.id, speaking: false });
    });
    t += FAST ? 20 : 250;
  });
  const last = call.snaps[call.snaps.length - 1];
  at(t + (FAST ? 20 : 500), () => finishCall(call, last.ended ? "agent_closed" : "timeout", sink));
}

/**
 * End a fake call: final call.ended event, phone "end" frame, device back to idle, records updated.
 *
 * Args:
 *   call: Fake call record.
 *   reason: End reason.
 *   sink: Event receivers.
 */
function finishCall(call, reason, sink) {
  if (call.view.status === "ended") return;
  for (const timer of call.timers) clearTimeout(timer);
  call.timers = [];
  const shown = call.view.last_event || call.snaps[0];
  const scripted = call.snaps[call.snaps.length - 1];
  const done = reason === "agent_closed";
  const snap = done ? scripted : shown;
  const duration = Math.round((Date.now() - call.startedAt) / 1000);
  const outcome = done ? scripted.outcome : (snap.outcome || "DROPPED");
  const order = done ? scripted.order : null;
  const summary = { outcome, order_id: order ? order.order_id : null, total_inr: order ? order.order_value_inr : null,
    duration_s: duration };
  const ev = { ...snap, type: "call.ended", ended: true, outcome, order, reason, summary, user: null, agent: null };
  call.view.status = "ended";
  call.view.ended_at = new Date().toISOString();
  call.view.last_event = ev;
  if (sink.console) sink.console(ev);
  if (sink.phone) sink.phone({ type: "end", reason, summary }, true);
  const device = server.devices.get(call.view.device_id);
  if (device) {
    device.status = "idle";
    device.call_id = null;
    broadcast({ type: "device.status", device: copy(device) });
  }
  if (order && !server.orders.some((o) => o.order_id === order.order_id)) server.orders.unshift(copy(order));
  server.callLogs.unshift({ call_id: call.id, retailer_id: call.view.retailer_id, outcome, language: snap.language,
    channel: "voice_ws", _kind: "CallLog", _id: server.callLogs.length + 1000 });
  if (sink.console) sink.console({ type: "records.changed", kinds: ["CallLog", order ? "Order" : null].filter(Boolean) });
}

/**
 * Ring a fake device from the console, answer after a short delay and play its script.
 *
 * Args:
 *   device: DeviceView (mutable server copy).
 *   voice: Voice ID.
 * Returns:
 *   The fake call record.
 */
function dialDevice(device, voice) {
  const id = newId("call");
  const script = SCRIPTS[device.retailer_id] || "order";
  const call = {
    id, timers: [], startedAt: Date.now(), snaps: scriptFor(script, id, voice, device.device_id),
    view: { call_id: id, device_id: device.device_id, retailer_id: device.retailer_id, retailer_name: device.retailer_name,
      status: "ringing", voice, started_at: new Date().toISOString(), ended_at: null, last_event: null },
  };
  server.calls.set(id, call);
  device.status = "ringing";
  device.call_id = id;
  broadcast({ type: "device.status", device: copy(device) });
  broadcast({ type: "call.ringing", call_id: id, device_id: device.device_id, retailer_id: device.retailer_id,
    retailer_name: device.retailer_name, voice, expires_in: D.config.ring_timeout_s || 30 });
  call.timers.push(setTimeout(() => {
    call.view.status = "in_call";
    call.startedAt = Date.now();
    device.status = "in_call";
    broadcast({ type: "device.status", device: copy(device) });
    playScript(call, { console: broadcast, phone: null });
  }, FAST ? 200 : 2400));
  return call;
}

// ============================================================================================ HTTP routes
/**
 * Raise an HTTP-style error like the real backend.
 *
 * Args:
 *   status: HTTP status.
 *   detail: FastAPI-style detail.
 */
function fail(status, detail) {
  throw new ApiError(status, detail);
}

/**
 * Headline KPIs computed exactly like /api/kpis, from the mock call logs, orders and recommendation events.
 *
 * Returns:
 *   KPI dict.
 */
function kpis() {
  const logs = server.callLogs;
  const orders = server.orders;
  const recs = server.records.filter((r) => r._kind === "RecommendationEvent" && r.kind === "cross_sell");
  const n = logs.length;
  const outcomes = {};
  for (const c of logs) outcomes[c.outcome] = (outcomes[c.outcome] || 0) + 1;
  const sum = orders.reduce((a, o) => a + Number(o.order_value_inr || 0), 0);
  return {
    calls: n, orders: orders.length, conversion: n ? Math.round((orders.length / n) * 1000) / 1000 : null,
    avg_order_value_inr: orders.length ? Math.round((sum / orders.length) * 10) / 10 : null,
    lines_per_order: orders.length ? Math.round((orders.reduce((a, o) => a + o.lines.length, 0) / orders.length) * 100) / 100 : null,
    cross_sell_offered: recs.filter((r) => r.outcome === "offered").length,
    cross_sell_accepted: recs.filter((r) => r.outcome === "accepted").length,
    outcomes,
  };
}

/** Scripted text calls in progress: call_id -> {snaps, index}. */
const textCalls = new Map();

/**
 * Serve one fake HTTP request.
 *
 * Args:
 *   path: URL path with query.
 *   req: {method, body}.
 * Returns:
 *   The JSON response (a copy).
 * Raises:
 *   ApiError like the real backend.
 */
export async function mockApi(path, req = {}) {
  await new Promise((resolve) => setTimeout(resolve, FAST ? 10 : 140)); // a believable network delay
  const method = (req.method || "GET").toUpperCase();
  const body = req.body || {};
  const url = new URL(path, window.location.origin);
  const p = url.pathname;
  let m;
  if (p === "/api/auth/me") return { authenticated: server.loggedIn, auth_required: true, role: server.loggedIn ? "marico" : null };
  if (p === "/api/auth/login" && method === "POST") {
    if (server.failures >= 5) fail(429, "too many attempts");
    if (String(body.passcode || "") !== "demo") {
      server.failures += 1;
      fail(401, "wrong passcode");
    }
    server.loggedIn = true;
    return { ok: true };
  }
  if (p === "/api/auth/logout") {
    server.loggedIn = false;
    return { ok: true };
  }
  if (p === "/api/public/config") return copy({ ...D.config, auth_required: true });
  if (p === "/api/public/retailers") return copy(D.retailers);
  if (p === "/healthz") return { ok: true };
  if (!server.loggedIn && p.startsWith("/api/")) fail(401, "sign in required");
  if (p === "/api/plan") return copy(D.plan);
  if (p === "/api/records") {
    const kind = url.searchParams.get("kind");
    return copy({ orders: server.orders, records: kind ? server.records.filter((r) => r._kind === kind) : server.records });
  }
  if (p === "/api/calls") return copy(server.callLogs);
  if (p === "/api/kpis") return kpis();
  if (p === "/api/escalations") return copy(server.escalations);
  if ((m = p.match(/^\/api\/escalations\/(\d+)$/)) && method === "POST") {
    const item = server.escalations.find((e) => String(e._id) === m[1]);
    if (!item) fail(404, "escalation not found");
    const status = { assign: "ASSIGNED", resolve: "RESOLVED", close: "CLOSED_NO_ACTION" }[body.action];
    if (!status) fail(422, "action must be assign, resolve or close");
    item.status = status;
    if (body.action === "assign") item.assigned_to = body.actor;
    if (body.note) item.resolution_note = body.note;
    item.history = [...(item.history || []), { action: body.action, actor: body.actor, note: body.note || null,
      at: new Date().toISOString() }];
    broadcast({ type: "records.changed", kinds: ["Escalation"] });
    return copy(item);
  }
  if (p === "/api/live/devices") return copy([...server.devices.values()]);
  if (p === "/api/live/calls") return copy(callViews());
  if (p === "/api/live/call" && method === "POST") {
    const device = server.devices.get(body.device_id);
    if (!device) fail(404, "device not found");
    if (device.do_not_call) fail(403, { reason: "do_not_call" });
    if (device.status !== "idle") fail(409, { reason: "busy" });
    if (callViews().active.length >= 3) fail(409, { reason: "too_many_calls" });
    const call = dialDevice(device, body.voice || D.config.default_voice);
    return { call_id: call.id, status: "ringing" };
  }
  if ((m = p.match(/^\/api\/live\/hangup\/(.+)$/)) && method === "POST") {
    const call = server.calls.get(m[1]);
    if (!call) fail(404, "unknown call");
    finishCall(call, "console_hung_up", { console: broadcast, phone: null });
    return { ok: true };
  }
  if ((m = p.match(/^\/api\/text-call\/(R\d+)$/)) && method === "POST") {
    const r = retailer(m[1]);
    if (!r) fail(404, "unknown retailer");
    if (r.do_not_call) fail(403, `${m[1]} is on the do-not-call list`);
    const id = newId("text");
    const snaps = scriptFor(SCRIPTS[m[1]] || "order", id, body.voice || D.config.default_voice, null)
      .map((s) => ({ ...s, channel: "text_sim" }));
    textCalls.set(id, { snaps, index: 0 });
    const first = { ...snaps[0], type: "call.started" };
    return copy({ call_id: id, agent: first.agent.text, phase: first.phase, language: first.language, snapshot: first });
  }
  if ((m = p.match(/^\/api\/text-call\/(R\d+)\/(.+)$/)) && method === "POST") {
    const tc = textCalls.get(m[2]);
    if (!tc) fail(404, "unknown call");
    tc.index = Math.min(tc.index + 1, tc.snaps.length - 1);
    const snap = { ...tc.snaps[tc.index], type: "call.turn" };
    // Decision: the mock follows its recorded script whatever is typed (it shows the typed words as the
    // retailer's line), because a scripted preview cannot understand free text; the real backend runs the engine.
    if (snap.user) snap.user = { ...snap.user, text: String(body.text || snap.user.text) };
    return copy({ agent: snap.agent ? snap.agent.text : "", phase: snap.phase, language: snap.language, moves: snap.moves,
      end: Boolean(snap.ended), order: snap.order, snapshot: snap });
  }
  if (p === "/api/reset") return { status: "reseeded" };
  fail(404, "not found in mock mode");
  return null;
}

// ============================================================================================ WebSockets
/** A WebSocket look-alike whose frames come from the fake server. */
class MockSocket {
  /**
   * Create the socket and schedule its "open".
   *
   * Args:
   *   path: Path with query.
   *   onSend: Handler for frames the page sends.
   */
  constructor(path, onSend) {
    this.url = path;
    this.readyState = 0;
    this.binaryType = "arraybuffer";
    this.onopen = null;
    this.onmessage = null;
    this.onclose = null;
    this.onerror = null;
    this._onSend = onSend;
    setTimeout(() => {
      if (this.readyState !== 0) return;
      this.readyState = 1;
      if (this.onopen) this.onopen({ type: "open" });
      if (this._onOpen) this._onOpen();
    }, FAST ? 5 : 120);
  }

  /**
   * Deliver a server frame to the page.
   *
   * Args:
   *   obj: JSON-serialisable frame.
   */
  _deliver(obj) {
    if (this.readyState !== 1 || !this.onmessage) return;
    this.onmessage({ data: JSON.stringify(obj) });
  }

  /**
   * Page -> server frame (JSON text or binary audio).
   *
   * Args:
   *   data: String or ArrayBuffer.
   */
  send(data) {
    if (this.readyState !== 1) return;
    if (typeof data !== "string") return; // mock audio frames are dropped
    try {
      if (this._onSend) this._onSend(JSON.parse(data));
    } catch {
      // ignore malformed frames like the real server
    }
  }

  /**
   * Close the socket.
   *
   * Args:
   *   code: Close code.
   *   reason: Reason text.
   */
  close(code = 1000, reason = "") {
    if (this.readyState >= 2) return;
    this.readyState = 3;
    if (this._onClose) this._onClose();
    setTimeout(() => {
      if (this.onclose) this.onclose({ code, reason, wasClean: true });
    }, 0);
  }
}

/** Seed the fake phones that are online on the mock console (once per page). */
function seedConsoleDevices() {
  if (server.devices.size) return;
  CONSOLE_DEVICES.forEach((rid, i) => {
    const d = makeDevice(rid, 3 + i * 4);
    server.devices.set(d.device_id, d);
  });
  // Two finished calls from earlier in the session, so "Recent calls" is not empty.
  for (const name of ["complaint", "callback"]) {
    const snaps = D.calls[name];
    const last = copy(snaps[snaps.length - 1]);
    const id = last.call_id;
    const ev = { ...last, type: "call.ended", ended: true, reason: "agent_closed",
      summary: { outcome: last.outcome, order_id: null, total_inr: null, duration_s: 50 + snaps.length * 9 } };
    server.calls.set(id, { id, timers: [], snaps, startedAt: Date.now(), view: {
      call_id: id, device_id: null, retailer_id: last.retailer_id, retailer_name: last.retailer_name, status: "ended",
      voice: last.voice, started_at: new Date(Date.now() - 25 * 60e3).toISOString(),
      ended_at: new Date(Date.now() - 24 * 60e3).toISOString(), last_event: ev } });
  }
}

/**
 * The console feed socket (/ws/console): hello, then every bus event.
 *
 * Returns:
 *   MockSocket.
 */
function consoleSocket() {
  seedConsoleDevices();
  const sock = new MockSocket("/ws/console", null);
  sock._onOpen = () => {
    server.consoles.add(sock);
    sock._deliver({ type: "hello", devices: copy([...server.devices.values()]), calls: copy(callViews()) });
    if (SCENE === "call" && !server.autoDialed) {
      server.autoDialed = true;
      const device = [...server.devices.values()].find((d) => d.retailer_id === "R059");
      setTimeout(() => dialDevice(device, D.config.default_voice), 500);
    }
  };
  sock._onClose = () => server.consoles.delete(sock);
  return sock;
}

/**
 * The phone's presence socket (/ws/device): welcome, then a ring from "Marico" after a few seconds.
 *
 * Args:
 *   rid: Retailer ID from the query.
 * Returns:
 *   MockSocket.
 */
function deviceSocket(rid) {
  const r = retailer(rid);
  const sock = new MockSocket(`/ws/device?retailer_id=${rid}`, (msg) => {
    if (msg.type === "decline" && server.phone && server.phone.ring) {
      clearTimeout(server.phone.ring.timer);
      clearTimeout(server.phone.ring.expire);
      server.phone.ring = null;
    }
  });
  if (!r) {
    setTimeout(() => sock.close(4404, "unknown retailer"), 150);
    return sock;
  }
  sock._onOpen = () => {
    const deviceId = newId("dev");
    server.phone = { sock, deviceId, rid, ring: null };
    sock._deliver({ type: "welcome", device_id: deviceId, retailer: { retailer_id: rid, name: r.name, city: r.city,
      language: r.language, language_code: r.language_code, do_not_call: r.do_not_call } });
    if (r.do_not_call) return; // the agent never calls a do-not-call shop, even in the mock
    const delay = SCENE === "ringing" || SCENE === "incall" || SCENE === "ended" ? 400 : SCENE === "waiting" ? 600000 : 3500;
    const callId = newId("call");
    const voice = D.config.default_voice;
    const preset = (D.config.voices || []).find((v) => v.id === voice);
    const ring = { callId, voice, timer: null };
    ring.timer = setTimeout(() => {
      server.phone.ring = ring;
      sock._deliver({ type: "ring", call_id: callId, token: "mock-token", caller: "Marico · AI sales assistant",
        agent_name: preset ? preset.agent_name : "Sanchita", voice, expires_in: D.config.ring_timeout_s || 30 });
      ring.expire = setTimeout(() => {
        if (server.phone && server.phone.ring === ring) {
          server.phone.ring = null;
          sock._deliver({ type: "ring_cancelled", call_id: callId, reason: "timeout" });
        }
      }, (D.config.ring_timeout_s || 30) * 1000);
    }, delay);
  };
  sock._onClose = () => {
    if (server.phone && server.phone.sock === sock) {
      if (server.phone.ring) clearTimeout(server.phone.ring.timer);
      server.phone = null;
    }
  };
  return sock;
}

/**
 * The phone's voice socket (/ws/voice/{call_id}): hello, then the scripted call as caption/state/end frames.
 *
 * Args:
 *   callId: Call ID from the ring.
 * Returns:
 *   MockSocket.
 */
function voiceSocket(callId) {
  const phone = server.phone;
  const rid = phone ? phone.rid : "R059";
  const r = retailer(rid) || {};
  let call = null;
  const sock = new MockSocket(`/ws/voice/${callId}`, (msg) => {
    if (msg.type === "hangup" && call) finishCall(call, "retailer_hung_up", sinkFor());
  });
  /**
   * Event receivers for this call: the phone gets voice frames; the device socket gets call.ended.
   *
   * Returns:
   *   Sink object.
   */
  function sinkFor() {
    return {
      console: (ev) => {
        if (ev.type === "call.ended" && phone && phone.sock) phone.sock._deliver({ type: "call_event", event: ev });
      },
      phone: (frame, close) => {
        sock._deliver(frame);
        if (close) setTimeout(() => sock.close(1000, "call ended"), 60);
      },
    };
  }
  sock._onOpen = () => {
    if (phone) {
      if (phone.ring) clearTimeout(phone.ring.expire);
      phone.ring = null;
    }
    const voice = D.config.default_voice;
    call = { id: callId, timers: [], startedAt: Date.now(), snaps: scriptFor(SCRIPTS[rid] || "order", callId, voice, phone && phone.deviceId),
      view: { call_id: callId, device_id: phone && phone.deviceId, retailer_id: rid, retailer_name: r.name, status: "in_call",
        voice, started_at: new Date().toISOString(), ended_at: null, last_event: null } };
    sock._deliver({ type: "hello", in_rate: 16000, out_rate: 24000, agent_name: call.snaps[0].agent_name, voice });
    playScript(call, sinkFor());
  };
  sock._onClose = () => {
    if (call && call.view.status !== "ended") finishCall(call, "retailer_hung_up", { console: null, phone: null });
  };
  return sock;
}

/**
 * Open a fake WebSocket for a backend path.
 *
 * Args:
 *   path: Path with query.
 * Returns:
 *   A WebSocket look-alike.
 */
export function mockSocket(path) {
  const url = new URL(path, window.location.origin);
  if (url.pathname === "/ws/console") return consoleSocket();
  if (url.pathname === "/ws/device") return deviceSocket(url.searchParams.get("retailer_id") || "");
  const m = url.pathname.match(/^\/ws\/voice\/(.+)$/);
  if (m) return voiceSocket(m[1]);
  const sock = new MockSocket(path, null);
  setTimeout(() => sock.close(4404, "unknown socket"), 50);
  return sock;
}
