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
 *   console: "call" auto-dials R059 so a live call is on screen (with a pre-call brief); "signin" (or `signin=1`)
 *            shows the sign-in card; "messages" (or the old "text") opens Text messages.
 *   phone:   "waiting" auto-joins R059; "ringing" rings at once; "incall" also accepts; "ended" plays fast to the end;
 *            "messages" never rings (for the Messages screen).
 *
 * Text messages: three seeded threads (R059 Hindi order confirmed after a reply an hour later, with a pre-call brief;
 * R050 Tamil waiting for the retailer; R064 closed with a follow-up), every /api/messages and /api/device/messages
 * route, the console's message.new events and the phone's {"type": "message"} frames; replies come from a small
 * scripted responder (STOP, a quantity, yes, no). Do-not-call admin: GET/POST /api/retailers/{id}/do-not-call and
 * GET /api/do-not-call update the retailer list, the phones and the plan, and emit the same events as the server.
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
    // The main order scene carries a pre-call brief, so the brief card can be reviewed in mock mode.
    if (name === "order") s.brief = mockBrief();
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

// ============================================================================================ pre-call brief
/**
 * The pre-call brief shown on the R059 call scene and the R059 message thread (shape of snapshot.brief).
 *
 * Returns:
 *   A "ready" brief; every fact in it comes from the scripted R059 call (last order, stock, margin, the offer).
 */
function mockBrief() {
  return {
    retailer_id: "R059", status: "ready", model: "gemini-3.1-pro-preview",
    headline: "Livon Serum 50 ml is due: 38 days since the last 8 pieces. Lead with it, keep the call short.",
    lead_sku_id: "P013", lead_reason: "the most overdue SKU, in stock at the mapped distributor (D006)",
    talking_points: ["Last order: 8 pieces of Livon Serum 50 ml, 38 days ago", "Margin ₹21 a piece (MRP ₹105, rate ₹84)",
      "Parachute 500 ml is out of stock at D006: offer 200 ml and ask the quantity", "One cross-sell at most: Set Wet Hair Gel 250 g"],
    objections: [{ objection: "Stock abhi pada hai", answer: "note the stock and offer a callback near the due date" },
      { objection: "Koi scheme hai?", answer: "promise nothing; quote rate, MRP and margin" }],
    avoid: ["Inventing discounts or delivery dates"], latency_s: 4.2, error: null, created_at: new Date().toISOString(),
  };
}

// ============================================================================================ text messages
/** Message threads: thread_id -> {thread, messages, snapshot, offer, stage}. */
const threads = new Map();

/**
 * Products the mock knows prices for (from the recorded orders and call carts), keyed by lower-case display name.
 *
 * Returns:
 *   Map name -> {sku_id, name, brand, pack_size, selling_unit, price, mrp}.
 */
function catalog() {
  if (catalog.cache) return catalog.cache;
  const map = new Map();
  for (const o of D.orders) {
    for (const l of o.lines) {
      const name = `${l.product_name} ${l.pack_size}`;
      map.set(name.toLowerCase(), { sku_id: l.sku_id, name, brand: l.brand, pack_size: l.pack_size, selling_unit: l.selling_unit,
        price: l.unit_price_inr, mrp: l.mrp_inr });
    }
  }
  for (const snaps of Object.values(D.calls)) {
    for (const s of snaps) {
      for (const l of (s.cart && s.cart.lines) || []) {
        if (!map.has(l.name.toLowerCase())) {
          map.set(l.name.toLowerCase(), { sku_id: l.sku_id, name: l.name, brand: l.brand, pack_size: l.pack_size,
            selling_unit: l.selling_unit, price: l.unit_price_inr, mrp: l.mrp_inr });
        }
      }
    }
  }
  catalog.cache = map;
  return map;
}

/**
 * The product the AI offers a retailer by text: its most overdue product the mock has a price for.
 *
 * Args:
 *   rid: Retailer ID.
 * Returns:
 *   {p: product, qty}.
 */
function offerFor(rid) {
  const cat = catalog();
  for (const win of Object.values(D.plan.windows)) {
    const row = win.plan.find((r) => r.retailer === rid);
    for (const name of (row && row.facts && row.facts.top_due) || []) {
      if (cat.has(name.toLowerCase())) return { p: cat.get(name.toLowerCase()), qty: 10 };
    }
  }
  return { p: cat.get("livon serum 50 ml") || [...cat.values()][0], qty: 10 };
}

/**
 * Which canned language a retailer's thread uses (the mock speaks Hindi, Tamil and English).
 *
 * Args:
 *   r: Public retailer row.
 * Returns:
 *   "hi" | "ta" | "en".
 */
function lang(r) {
  return r.language === "Hindi" ? "hi" : r.language === "Tamil" ? "ta" : "en";
}

/** Canned agent lines per language for the scripted text responder (mock only; the server runs the engine). */
const LINES = {
  hi: {
    offer: (r, a, o) => `Namaste ${r.name} ji! Main ${a}, Marico ki AI sales assistant. ${o.p.name} ka stock shayad khatam hone wala hai. ${o.qty} piece bhej doon? Rate ₹${o.p.price}, MRP ₹${o.p.mrp}. Aise message nahi chahiye to STOP likhiye.`,
    nudge: (r, a, o) => `${r.name} ji, ${o.p.name} ke ${o.qty} piece bhej doon? Bas number likh dijiye.`,
    readback: (o, q) => `Theek hai. ${o.p.name}, ${q} piece, kul ₹${q * o.p.price}. Confirm karoon? 'haan' likh dijiye.`,
    confirmed: (o, q) => `Order confirm ho gaya: ${o.p.name} × ${q}, ₹${q * o.p.price}. Distributor se delivery hogi. Dhanyavaad!`,
    no: () => "Koi baat nahi. Zaroorat ho to yahin message kijiye.",
    stop: () => "Theek hai, ab aapko Marico se aise message nahi aayenge.",
    unclear: (o) => `Maaf kijiye, samajh nahi aaya. ${o.p.name} ke kitne piece bhejoon?`,
    hello: (r, a, o) => `Namaste ${r.name} ji! Main ${a}, Marico ki AI sales assistant. ${o.p.name} ke ${o.qty} piece bhej doon?`,
  },
  ta: {
    offer: (r, a, o) => `வணக்கம் ${r.name}! நான் Marico-விலிருந்து ${a}, ஒரு AI assistant. ${o.p.name} தீர்ந்திருக்கலாம். ${o.qty} பீஸ் அனுப்பட்டுமா? உங்கள் விலை ₹${o.p.price}. வேண்டாம் என்றால் STOP என்று அனுப்புங்கள்.`,
    nudge: (r, a, o) => `${o.p.name} ${o.qty} பீஸ் அனுப்பட்டுமா? எண்ணிக்கையை மட்டும் அனுப்புங்கள்.`,
    readback: (o, q) => `${o.p.name}, ${q} பீஸ், மொத்தம் ₹${q * o.p.price}. Confirm செய்யட்டுமா?`,
    confirmed: () => "Order confirm ஆகிவிட்டது. நன்றி!",
    no: () => "பரவாயில்லை. தேவைப்பட்டால் இங்கே message செய்யுங்கள்.",
    stop: () => "சரி, இனி இதுபோன்ற message வராது.",
    unclear: (o) => `மன்னிக்கவும், புரியவில்லை. ${o.p.name} எத்தனை பீஸ்?`,
    hello: (r, a, o) => `வணக்கம் ${r.name}! நான் Marico-விலிருந்து ${a}. ${o.p.name} ${o.qty} பீஸ் அனுப்பட்டுமா?`,
  },
  en: {
    offer: (r, a, o) => `Hello ${r.name}! I'm ${a}, Marico's AI sales assistant. ${o.p.name} may be running low. Shall I send ${o.qty} pieces? Rate ₹${o.p.price}, MRP ₹${o.p.mrp}. Reply STOP to opt out.`,
    nudge: (r, a, o) => `Shall I send ${o.qty} pieces of ${o.p.name}? Just reply with a number.`,
    readback: (o, q) => `${o.p.name}, ${q} pieces, total ₹${q * o.p.price}. Shall I confirm? Reply yes.`,
    confirmed: (o, q) => `Order confirmed: ${o.p.name} × ${q}, ₹${q * o.p.price}. Thank you!`,
    no: () => "No problem. Message here whenever you need stock.",
    stop: () => "Done. You will not get these messages again.",
    unclear: (o) => `Sorry, I did not get that. How many pieces of ${o.p.name}?`,
    hello: (r, a, o) => `Hello ${r.name}! I'm ${a}, Marico's AI sales assistant. Shall I send ${o.qty} pieces of ${o.p.name}?`,
  },
};

/** Spoken number words the scripted responder understands (Hindi, English, Tamil). */
const NUMBER_WORDS = { ek: 1, do: 2, teen: 3, char: 4, paanch: 5, panch: 5, chhe: 6, saat: 7, aath: 8, nau: 9, das: 10,
  pandrah: 15, bees: 20, pachees: 25, tees: 30, five: 5, ten: 10, fifteen: 15, twenty: 20, "பத்து": 10, "ஐந்து": 5, "இருபது": 20 };

/**
 * A quantity in a retailer's text ("haan 10 bhej do", "das", "பத்து"), or null.
 *
 * Args:
 *   text: The text.
 * Returns:
 *   Number or null.
 */
function quantityIn(text) {
  const m = /\d+/.exec(text);
  if (m) return Number(m[0]);
  for (const w of text.toLowerCase().split(/[\s,.!?]+/)) if (w !== "do" && NUMBER_WORDS[w]) return NUMBER_WORDS[w];
  return null;
}

/**
 * The agent's name in mock threads (the default voice's persona).
 *
 * Returns:
 *   Name.
 */
function agentName() {
  const preset = (D.config.voices || []).find((v) => v.id === D.config.default_voice);
  return preset ? preset.agent_name : "Sanchita";
}

/**
 * A cart view (snapshot.cart shape) for one product line.
 *
 * Args:
 *   o: Offer {p}.
 *   qty: Quantity (0 = empty cart).
 *   status: Cart status.
 * Returns:
 *   Cart.
 */
function cartOf(o, qty, status = "OPEN") {
  const lines = qty ? [{ sku_id: o.p.sku_id, name: o.p.name, brand: o.p.brand, pack_size: o.p.pack_size, selling_unit: o.p.selling_unit,
    quantity: qty, state: "OK", source: "recommendation", unit_price_inr: o.p.price, mrp_inr: o.p.mrp, line_value_inr: qty * o.p.price }] : [];
  return { version: qty ? 1 : 0, status, lines, total_units: qty, total_inr: qty * o.p.price, review_flags: [] };
}

/**
 * Create a thread with no messages yet.
 *
 * Args:
 *   rid: Retailer ID.
 *   origin: "outreach" | "console" | "retailer".
 *   at: ISO start time.
 * Returns:
 *   The thread entry.
 */
function newThread(rid, origin, at) {
  const r = retailer(rid);
  const id = newId("thr");
  const entry = {
    offer: offerFor(rid), stage: "offer", qty: 0, messages: [],
    thread: { thread_id: id, retailer_id: rid, retailer_name: r.name, city: r.city, language: r.language_code, status: "active",
      started_at: at, last_at: at, last_from: "agent", last_text: "", phase: "PURPOSE", cart_total: 0, outcome: null,
      needs_reply: false, origin },
    snapshot: { call_id: id, retailer_id: rid, retailer_name: r.name, channel: "text_message", agent_name: agentName(), phase: "PURPOSE",
      language: r.language_code, cart: null, order: null, events: [], outcome: null, brief: null },
  };
  entry.snapshot.cart = cartOf(entry.offer, 0);
  threads.set(id, entry);
  return entry;
}

/**
 * Append a message to a thread and update the thread's summary fields.
 *
 * Decision (mock): needs_reply is true while the AI waits for the retailer's answer to an open offer, because
 * that is when a supervisor may want to nudge or type the demo reply; the server owns the real definition.
 *
 * Args:
 *   entry: Thread entry.
 *   from: "agent" | "retailer".
 *   text: Text.
 *   at: ISO time (default now).
 * Returns:
 *   The message.
 */
function addMessage(entry, from, text, at = new Date().toISOString()) {
  const t = entry.thread;
  const m = { id: newId("msg"), thread_id: t.thread_id, retailer_id: t.retailer_id, from, text, at, language: t.language };
  entry.messages.push(m);
  Object.assign(t, { last_at: at, last_from: from, last_text: text });
  t.needs_reply = t.status === "active" && from === "agent";
  return m;
}

/**
 * Tell the consoles (and the retailer's phone, when it is joined) about a new message.
 *
 * Args:
 *   entry: Thread entry.
 *   m: Message.
 *   toPhone: Also push the message to the phone (false for the phone's own POST, which gets it in the response).
 */
function notifyMessage(entry, m, toPhone = true) {
  broadcast({ type: "message.new", thread: copy(entry.thread), message: copy(m) });
  if (toPhone && server.phone && server.phone.rid === entry.thread.retailer_id) {
    server.phone.sock._deliver({ type: "message", message: copy(m), thread: copy(entry.thread) });
  }
}

/**
 * Close a thread with an outcome.
 *
 * Args:
 *   entry: Thread entry.
 *   outcome: Outcome code.
 *   phase: Final phase.
 */
function closeThread(entry, outcome, phase = "CLOSE") {
  Object.assign(entry.thread, { status: "closed", outcome, phase, needs_reply: false });
  Object.assign(entry.snapshot, { outcome, phase });
}

/**
 * The scripted AI reply to a retailer's text (mock only: a few rules, not the dialogue engine).
 *
 * Decision: a tiny rule set (STOP, a number, yes, no) over replaying a fixed script, so the phone's Messages screen
 * and the console's demo reply both answer what was typed with the right cart and order; the real server runs the
 * engine with every rail.
 *
 * Args:
 *   entry: Thread entry (its offer, stage and quantity).
 *   text: The retailer's text.
 * Returns:
 *   The agent's reply text.
 */
function respond(entry, text) {
  const r = retailer(entry.thread.retailer_id);
  const L = LINES[lang(r)];
  const o = entry.offer;
  const low = text.trim().toLowerCase();
  entry.snapshot.events = [];
  if (/\bstop\b|mat bhejo|band karo|message mat/.test(low)) {
    closeThread(entry, "DNC");
    setMockDnc(r.retailer_id, true, { reason: "retailer asked", utterance: text, source: "message", actor: "Retailer, by text message" });
    return L.stop();
  }
  if (entry.thread.status === "closed") {
    Object.assign(entry.thread, { status: "active", outcome: null, phase: "PURPOSE" });
    Object.assign(entry.snapshot, { outcome: null, order: null, phase: "PURPOSE", cart: cartOf(o, 0) });
    entry.stage = "offer";
  }
  const q = quantityIn(low);
  if (q) {
    entry.qty = q;
    entry.stage = "confirm";
    Object.assign(entry.snapshot, { phase: "READ_BACK", cart: cartOf(o, q) });
    entry.thread.phase = "READ_BACK";
    entry.thread.cart_total = q * o.p.price;
    return L.readback(o, q);
  }
  if (/^(haan|han|ha|yes|ok|okay|theek|thik|ji|confirm|bhej|ஆமா|சரி|ஆம்)/.test(low)) {
    if (entry.stage === "offer") {
      entry.qty = o.qty;
      entry.stage = "confirm";
      Object.assign(entry.snapshot, { phase: "READ_BACK", cart: cartOf(o, o.qty) });
      entry.thread.phase = "READ_BACK";
      entry.thread.cart_total = o.qty * o.p.price;
      return L.readback(o, o.qty);
    }
    return confirmOrder(entry, L);
  }
  if (/nahi|nahin|\bno\b|mat\b|वेंडा|வேண்டாம்/.test(low)) {
    closeThread(entry, "NOT_INTERESTED");
    return L.no();
  }
  return L.unclear(o);
}

/**
 * Confirm the thread's cart as an order: order JSON, the Orders list, the thread outcome and the console notice.
 *
 * Args:
 *   entry: Thread entry.
 *   L: Canned lines of the thread's language.
 * Returns:
 *   The agent's confirmation text.
 */
function confirmOrder(entry, L) {
  const o = entry.offer;
  const q = entry.qty;
  const r = retailer(entry.thread.retailer_id);
  const now = new Date().toISOString();
  const order = {
    schema_version: "1.0", order_id: globalThis.crypto && crypto.randomUUID ? crypto.randomUUID() : newId("ord"), idempotency_key: `${entry.thread.thread_id}:1`, call_id: entry.thread.thread_id,
    retailer_id: r.retailer_id, retailer_name: r.name, distributor_id: "D006", created_at: now, data_as_of: D.config.as_of, currency: "INR",
    lines: [{ sku_id: o.p.sku_id, brand: o.p.brand, product_name: o.p.name.replace(` ${o.p.pack_size}`, ""), pack_size: o.p.pack_size,
      selling_unit: o.p.selling_unit, quantity_units: q, unit_price_inr: o.p.price, mrp_inr: o.p.mrp, line_value_inr: q * o.p.price,
      stock_checked_units: q + 40, stock_snapshot_date: D.config.as_of, source: "recommendation" }],
    total_units: q, order_value_inr: q * o.p.price, confirmation_status: "CONFIRMED",
    confirmation: { utterance: entry.messages[entry.messages.length - 1].text, turn_index: entry.messages.length, timestamp: now, read_back_version: 1 },
    language: r.language_code, channel: "text_message", agent_version: "0.1.0", notes: "", review_flags: [],
  };
  entry.stage = "done";
  Object.assign(entry.snapshot, { cart: cartOf(o, q, "CONFIRMED"), order,
    events: [{ tool: "confirm_order", order_id: order.order_id, created: true, total: order.order_value_inr }] });
  entry.thread.cart_total = order.order_value_inr;
  closeThread(entry, "ORDER_PLACED");
  server.orders.unshift(order);
  broadcast({ type: "records.changed", kinds: ["Order"] });
  return L.confirmed(o, q);
}

/**
 * A retailer's text on a thread: store it, answer it, and announce both messages.
 *
 * Args:
 *   entry: Thread entry.
 *   text: The retailer's text.
 *   fromPhone: True when the phone sent it (it receives the messages in its HTTP response, not as frames).
 * Returns:
 *   [retailer message, agent message].
 */
function retailerTurn(entry, text, fromPhone) {
  const mine = addMessage(entry, "retailer", text);
  notifyMessage(entry, mine, !fromPhone);
  const reply = addMessage(entry, "agent", respond(entry, text), new Date(Date.now() + 1200).toISOString());
  notifyMessage(entry, reply, !fromPhone);
  return [mine, reply];
}

/**
 * Seed three realistic threads once: R059 (Hindi, order confirmed after a reply an hour later, with a pre-call
 * brief), R050 (Tamil, waiting for the retailer) and R064 (Hindi, closed with a follow-up next week).
 */
function seedThreads() {
  if (threads.size) return;
  const min = 60e3;
  const ago = (m) => new Date(Date.now() - m * min).toISOString();
  const a = agentName();
  const r059 = newThread("R059", "outreach", ago(190));
  r059.offer = { p: catalog().get("livon serum 50 ml") || r059.offer.p, qty: 10 };
  r059.snapshot.brief = mockBrief();
  addMessage(r059, "agent", `Namaste Sharma Agency ji! Main ${a}, Marico ki AI sales assistant. Livon Serum 50 ml shayad khatam hone wala hai: pichhli baar 8 liye the, 38 din ho gaye. 10 piece bhej doon? Rate ₹84, MRP ₹105. Aise message nahi chahiye to STOP likhiye.`, ago(190));
  addMessage(r059, "retailer", "haan 10 bhej do", ago(128));
  r059.qty = 10;
  addMessage(r059, "agent", "Theek hai. Livon Serum 50 ml, 10 piece, kul ₹840. Confirm karoon? 'haan' likh dijiye.", ago(127.9));
  addMessage(r059, "retailer", "haan", ago(126));
  const text = confirmOrder(r059, LINES.hi);
  addMessage(r059, "agent", text, ago(125.9));
  r059.snapshot.order.created_at = ago(126);
  const r050 = newThread("R050", "outreach", ago(25));
  r050.offer = { p: catalog().get("parachute coconut oil 500 ml") || r050.offer.p, qty: 10 };
  addMessage(r050, "agent", `வணக்கம் Gupta Traders! நான் Marico-விலிருந்து ${a}, ஒரு AI assistant. Parachute Coconut Oil 500 ml தீர்ந்திருக்கலாம்; போன முறை 7 வாங்கினீர்கள், 32 நாள் ஆகிறது. 10 பீஸ் அனுப்பட்டுமா? உங்கள் விலை ₹176. வேண்டாம் என்றால் STOP என்று அனுப்புங்கள்.`, ago(25));
  const r064 = newThread("R064", "outreach", ago(26 * 60));
  addMessage(r064, "agent", `Namaste Mahalaxmi Agency ji! Main ${a}, Marico ki AI sales assistant. ${r064.offer.p.name} ka stock shayad khatam hone wala hai. ${r064.offer.qty} piece bhej doon?`, ago(26 * 60));
  addMessage(r064, "retailer", "abhi stock hai, agle hafte message karna", ago(25 * 60));
  addMessage(r064, "agent", "Theek hai, main agle Somvar subah message karungi. Dhanyavaad!", ago(25 * 60 - 0.1));
  r064.snapshot.events = [{ tool: "schedule_callback", due_at: "2026-11-23T10:00:00" }];
  closeThread(r064, "CALLBACK_SCHEDULED");
}

/**
 * Threads sorted newest first (copies).
 *
 * Returns:
 *   Thread list.
 */
function threadList() {
  return [...threads.values()].map((e) => copy(e.thread)).sort((x, y) => y.last_at.localeCompare(x.last_at));
}

/**
 * The retailer's open thread, else its newest one, else null.
 *
 * Args:
 *   rid: Retailer ID.
 * Returns:
 *   Thread entry or null.
 */
function latestThread(rid) {
  const mine = [...threads.values()].filter((e) => e.thread.retailer_id === rid)
    .sort((x, y) => y.thread.last_at.localeCompare(x.thread.last_at));
  return mine.find((e) => e.thread.status === "active") || mine[0] || null;
}

/**
 * Send the AI's first message (or a nudge in an open thread) to a retailer.
 *
 * Args:
 *   rid: Retailer ID.
 *   origin: "console" | "outreach".
 * Returns:
 *   {entry, message}.
 */
function sendFirstMessage(rid, origin) {
  const r = retailer(rid);
  const L = LINES[lang(r)];
  const open = latestThread(rid);
  if (open && open.thread.status === "active") {
    const m = addMessage(open, "agent", L.nudge(r, agentName(), open.offer));
    notifyMessage(open, m);
    return { entry: open, message: m };
  }
  const entry = newThread(rid, origin, new Date().toISOString());
  const m = addMessage(entry, "agent", L.offer(r, agentName(), entry.offer));
  notifyMessage(entry, m);
  return { entry, message: m };
}

// ============================================================================================ do-not-call admin
/** Retailers flagged in the workbook (flagged in the public list but with no runtime record). */
const SHEET_DNC = new Set(D.retailers.filter((r) => r.do_not_call).map((r) => r.retailer_id)
  .filter((rid) => !D.records.some((x) => x._kind === "DNCUpdate" && x.retailer_id === rid)));
/** The window each do-not-call retailer was suppressed in (to put it back there when marked again). */
const DNC_WINDOW = new Map();
for (const [w, p] of Object.entries(D.plan.windows)) for (const s of p.suppressed) DNC_WINDOW.set(s.retailer, w);

/**
 * One do-not-call record as a decision (same shape as the server's).
 *
 * Args:
 *   x: DNCUpdate record.
 * Returns:
 *   Decision.
 */
function decision(x) {
  const source = x.source || (x.call_id ? "call" : "console");
  return { action: x.action === "removed" ? "removed" : "added", source, actor: x.actor || (source === "call" ? "Retailer, on a call" : "Marico console"),
    reason: x.reason || "", utterance: x.utterance || null, created_at: x.created_at || null, call_id: x.call_id || null, record_id: x._id || null };
}

/**
 * A retailer's do-not-call state (same shape as GET /api/retailers/{id}/do-not-call).
 *
 * Args:
 *   rid: Retailer ID.
 * Returns:
 *   State.
 */
function dncState(rid) {
  const r = retailer(rid);
  const history = SHEET_DNC.has(rid) ? [{ action: "added", source: "sheet", actor: "Retailer master (workbook)",
    reason: "Do_Not_Call_Flag is Yes in the retailer master", utterance: null, created_at: null, call_id: null, record_id: null }] : [];
  for (const x of [...server.records].reverse()) if (x._kind === "DNCUpdate" && x.retailer_id === rid) history.push(decision(x));
  const latest = history[history.length - 1] || null;
  return { retailer_id: rid, do_not_call: Boolean(latest && latest.action === "added"), sheet_flag: SHEET_DNC.has(rid), latest, history,
    name: r.name, city: r.city, language: r.language };
}

/**
 * Change a retailer's do-not-call flag in the mock: record, retailer list, phones, plan, and console events.
 *
 * Args:
 *   rid: Retailer ID.
 *   dnc: New flag.
 *   fields: Record fields (actor, reason, utterance, call_id, source).
 */
function setMockDnc(rid, dnc, fields) {
  const rec = { retailer_id: rid, call_id: null, action: dnc ? "added" : "removed", utterance: null, created_at: new Date().toISOString(),
    ...fields, _id: 5000 + server.seq++, _kind: "DNCUpdate" };
  server.records.unshift(rec);
  const r = retailer(rid);
  r.do_not_call = dnc;
  for (const p of Object.values(D.plan.windows)) p.suppressed = p.suppressed.filter((s) => !(s.retailer === rid && s.reason === "DO_NOT_CALL"));
  if (dnc) {
    const w = DNC_WINDOW.get(rid) || Object.keys(D.plan.windows).find((k) => D.plan.windows[k].plan.some((x) => x.retailer === rid)) || Object.keys(D.plan.windows)[0];
    D.plan.windows[w].plan = D.plan.windows[w].plan.filter((x) => x.retailer !== rid);
    D.plan.windows[w].suppressed.push({ retailer: rid, reason: "DO_NOT_CALL" });
    DNC_WINDOW.set(rid, w);
  }
  broadcast({ type: "dnc.changed", retailer_id: rid, do_not_call: dnc, latest: decision(rec) });
  broadcast({ type: "records.changed", kinds: ["DNCUpdate"] });
  for (const d of server.devices.values()) {
    if (d.retailer_id === rid) {
      d.do_not_call = dnc;
      broadcast({ type: "device.status", device: copy(d) });
    }
  }
}

/**
 * The plan with each do-not-call row's deciding record (like GET /api/plan).
 *
 * Returns:
 *   The plan (a copy).
 */
function planView() {
  const plan = copy(D.plan);
  for (const p of Object.values(plan.windows)) {
    for (const s of p.suppressed) if (s.reason === "DO_NOT_CALL") s.dnc = dncState(s.retailer).latest;
  }
  return plan;
}

/**
 * Serve the messaging and do-not-call routes of the fake backend (null when the path is not one of them).
 *
 * Args:
 *   p: URL path.
 *   method: HTTP method.
 *   body: JSON body.
 *   url: Parsed URL.
 * Returns:
 *   The JSON response, or undefined when the route is not handled here.
 */
function messagingRoutes(p, method, body, url) {
  let m;
  seedThreads();
  if (p === "/api/device/messages") {
    const rid = url.searchParams.get("retailer_id") || (server.phone && server.phone.rid);
    if (!rid || !retailer(rid)) fail(404, { reason: "unknown_device" });
    if (method === "POST") {
      const text = String(body.text || "").trim();
      if (!text) fail(422, "text required");
      let entry = latestThread(rid);
      if (!entry) {
        entry = newThread(rid, "retailer", new Date().toISOString());
      }
      return copy({ messages: retailerTurn(entry, text, true), thread: entry.thread });
    }
    const entry = latestThread(rid);
    return copy({ thread: entry ? entry.thread : null, messages: entry ? entry.messages : [] });
  }
  if (!p.startsWith("/api/messages/") && !p.startsWith("/api/retailers/") && p !== "/api/do-not-call") return undefined;
  if (!server.loggedIn) fail(401, "sign in required");
  if (p === "/api/messages/threads") return { threads: threadList() };
  if ((m = p.match(/^\/api\/messages\/threads\/([^/]+)$/))) {
    const entry = threads.get(decodeURIComponent(m[1]));
    if (!entry) fail(404, { reason: "unknown_thread" });
    return copy({ thread: entry.thread, messages: entry.messages, snapshot: entry.snapshot });
  }
  if ((m = p.match(/^\/api\/messages\/threads\/([^/]+)\/reply$/)) && method === "POST") {
    const entry = threads.get(decodeURIComponent(m[1]));
    if (!entry) fail(404, { reason: "unknown_thread" });
    const text = String(body.text || "").trim();
    if (!text) fail(422, "text required");
    return copy({ messages: retailerTurn(entry, text, false) });
  }
  if (p === "/api/messages/send" && method === "POST") {
    const r = retailer(body.retailer_id);
    if (!r) fail(404, { reason: "unknown_retailer" });
    if (r.do_not_call) fail(409, { reason: "do_not_call" });
    const { entry, message } = sendFirstMessage(r.retailer_id, "console");
    return copy({ thread: entry.thread, message });
  }
  if (p === "/api/messages/outreach" && method === "POST") {
    const clock = String(D.config.demo_clock || "").slice(11, 16);
    const win = Object.keys(D.plan.windows).find((w) => w.split("-")[0] <= clock && clock < w.split("-")[1]) || Object.keys(D.plan.windows)[0];
    const sent = [];
    const skipped = D.plan.windows[win].suppressed.filter((s) => s.reason === "DO_NOT_CALL").map((s) => ({ retailer_id: s.retailer, reason: "do_not_call" }));
    for (const row of D.plan.windows[win].plan) {
      const open = latestThread(row.retailer);
      if (open && open.thread.status === "active") skipped.push({ retailer_id: row.retailer, reason: "active_thread" });
      else if (sent.length < 3 && !retailer(row.retailer).do_not_call) sent.push(sendFirstMessage(row.retailer, "outreach").entry.thread);
    }
    return copy({ sent, skipped });
  }
  if (p === "/api/do-not-call") {
    const ids = new Set([...SHEET_DNC, ...server.records.filter((x) => x._kind === "DNCUpdate").map((x) => x.retailer_id)]);
    const list = [...ids].map(dncState).sort((x, y) => Number(y.do_not_call) - Number(x.do_not_call) || x.retailer_id.localeCompare(y.retailer_id));
    return copy({ retailers: list });
  }
  if ((m = p.match(/^\/api\/retailers\/(R\d+)\/do-not-call$/))) {
    if (!retailer(m[1])) fail(404, { reason: "unknown_retailer" });
    if (method !== "POST") return copy(dncState(m[1]));
    const reason = String(body.reason || "").trim();
    const actor = String(body.actor || "").trim();
    if (reason.length < 3 || reason.length > 300 || !actor || typeof body.do_not_call !== "boolean") fail(422, "reason (3-300 chars), actor and do_not_call are required");
    const changed = dncState(m[1]).do_not_call !== body.do_not_call;
    if (changed) setMockDnc(m[1], body.do_not_call, { actor, reason, source: "console" });
    return copy({ ...dncState(m[1]), changed });
  }
  return undefined;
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

/**
 * One CSV cell, quoted when needed.
 *
 * Args:
 *   v: Value.
 * Returns:
 *   Text.
 */
function csvCell(v) {
  const text = v === null || v === undefined ? "" : String(v);
  return /[",\r\n]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text;
}

/**
 * Build a download in the browser for mock mode (no server): a CSV of the mock orders or the mock insights.
 *
 * Decision: mock mode always produces CSV (also for the Excel button, with a note), over bundling an .xlsx
 * writer into the page, because a real Excel file comes from the server; the preview only proves the flow.
 *
 * Args:
 *   path: Export path, e.g. "/api/export/insights.xlsx".
 * Returns:
 *   {blob, name, note}.
 */
export function mockExport(path) {
  const what = path.includes("insights") ? "insights" : "orders";
  const lines = [];
  if (what === "orders") {
    lines.push(["Time", "Order ID", "Retailer ID", "Retailer", "SKU", "Product", "Qty", "Rate (Rs)", "Value (Rs)", "Added by"]);
    for (const o of server.orders) {
      for (const l of o.lines) {
        lines.push([o.created_at.replace("T", " ").slice(0, 16), o.order_id, o.retailer_id, o.retailer_name, l.sku_id,
          `${l.product_name} ${l.pack_size}`, l.quantity_units, l.unit_price_inr, l.line_value_inr, l.source]);
      }
    }
  } else {
    lines.push(["Marico GT telecalling: sales and operations insights (mock preview)"]);
    for (const t of Object.values(D.insights.tables)) {
      lines.push([], [t.title, t.note || ""], t.columns.map((c) => c.label));
      for (const r of t.rows) lines.push(t.columns.map((c) => (c.kind === "pct" && r[c.key] !== null ? `${Math.round(r[c.key] * 100)}%` : r[c.key])));
    }
  }
  const text = "\ufeff" + lines.map((row) => row.map(csvCell).join(",")).join("\r\n");
  return { blob: new Blob([text], { type: "text/csv;charset=utf-8" }), name: `marico-${what}-mock.csv`,
    note: path.endsWith(".xlsx") ? "Mock mode builds a CSV in the browser; the live server sends a real Excel file." : null };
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
  const routed = messagingRoutes(p, method, body, url);
  if (routed !== undefined) return routed;
  if (!server.loggedIn && p.startsWith("/api/")) fail(401, "sign in required");
  if (p === "/api/plan") return planView();
  if (p === "/api/records") {
    const kind = url.searchParams.get("kind");
    return copy({ orders: server.orders, records: kind ? server.records.filter((r) => r._kind === kind) : server.records });
  }
  if (p === "/api/calls") return copy(server.callLogs);
  if (p === "/api/kpis") return kpis();
  if (p === "/api/insights") return copy(D.insights);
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
    if (r.do_not_call || SCENE === "messages") return; // never ring a do-not-call shop; the Messages scene stays quiet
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
