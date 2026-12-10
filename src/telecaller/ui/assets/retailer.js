/**
 * The retailer phone app ("/retailer"): join as a shop, wait online, take the AI agent's call, see the summary.
 *
 * What this module owns:
 * - The screen flow: join -> waiting -> ringing -> in call -> ended (one screen at a time, rebuilt on change), plus
 *   the Messages screen (the shop's text chat with the AI assistant, assets/messages.js), reachable from the waiting
 *   screen's card and the header. A ring takes over any screen; afterwards the phone returns to the screen it was on
 *   (waiting or Messages).
 * - The presence socket /ws/device (reconnecting with backoff; answers "ping" with "pong"; handles welcome, ring,
 *   ring_cancelled, the call.ended call_event, and the text channel's "message" and "typing" frames).
 * - The voice socket /ws/voice/{call_id}?token=... (not reconnecting: a dropped socket ends the call): microphone
 *   frames out, agent audio in (PcmPlayer), captions, state (phase, language, cart), interrupt (barge-in) and end.
 * What it must never do: decide anything about the order (the server's engine does); keep the microphone open
 * outside a call or a user-started microphone test; insert untrusted text with innerHTML.
 *
 * Decision: the AudioContext is created/resumed and the ringtone primed inside the Join and Accept taps (and any
 * later tap), never on page load, because mobile browsers only allow audio to start from a user gesture; priming
 * at Join lets the ringtone sound when the call arrives.
 */
import {
  $, END_REASONS, MOCK, ReconnectingSocket, api, avatar, brandMark, chip, errorReason, fmtDuration, fmtINR, h, humanize,
  icon, langBadge, langInfo, mount, normText, openSocket, outcomeInfo, pageHref, phaseStep, STEPS, themeToggle, toast,
} from "./common.js";
import { AudioEngine, MicCapture, PcmPlayer, Ringtone, WakeLock, micErrorMessage } from "./audio.js";
import { Inbox } from "./messages.js";

const app = $("#app");
const params = new URLSearchParams(window.location.search);
/** Mock-mode scene for demos and screenshots: waiting | ringing | incall | ended (see mock.js). */
const SCENE = MOCK ? params.get("scene") || "" : "";
const audio = new AudioEngine();
const ringtone = new Ringtone(audio);
/** Seconds after the ring's own timeout before the phone gives up waiting for the server's ring_cancelled. */
const RING_GRACE_S = 5;
const wake = new WakeLock();
// Decision: unlock audio on every tap anywhere (not only Join), so a phone that reloaded the page or joined from a
// restored tab still rings: mobile browsers only play sound after a tap, and both calls below are idempotent.
document.addEventListener("pointerdown", () => {
  audio.unlock();
  ringtone.prime();
}, { capture: true, passive: true });
// If the browser still refuses to ring (no tap since the page loaded), ask for one tap on the ringing screen.
ringtone.onBlocked = () => {
  if (dom.ringHint && state.screen === "ringing") dom.ringHint.classList.remove("hidden");
};

const state = {
  screen: "join",
  retailers: [],
  loadError: null,
  query: "",
  selected: params.get("rid") || null,
  device: null,
  retailer: null,
  conn: "connecting",
  ring: null,
  call: null,
  summary: null,
  micTest: null,
  joinError: null,
  wakeHeld: false,
  // Device ID from the presence welcome frame: the phone's credential for its own shop's messages.
  deviceId: null,
  // The screen to return to after a ring or a call: "waiting" or "messages".
  idleScreen: "waiting",
};
const dom = {};
/** The shop's text chat with Marico; its state survives screen changes (rings, calls). See messages.js. */
const inbox = new Inbox({
  getDeviceId: () => state.deviceId,
  getRetailerId: () => (state.retailer ? state.retailer.retailer_id : null),
});
let ringTimer = null;
let levelLoop = null;

// ============================================================================================ helpers
/**
 * A public retailer row by ID.
 *
 * Args:
 *   rid: Retailer ID.
 * Returns:
 *   The row or null.
 */
function byId(rid) {
  return state.retailers.find((r) => r.retailer_id === rid) || null;
}

/**
 * Five-bar audio level indicator.
 *
 * Args:
 *   cls: Extra class.
 * Returns:
 *   Element (set --lvl 0..1 on it).
 */
function levels(cls = "") {
  return h("span.levels.idle", { class: cls || null, "aria-hidden": "true" }, h("i"), h("i"), h("i"), h("i"), h("i"));
}

/**
 * Set a level indicator's value.
 *
 * Args:
 *   el: Element from levels().
 *   value: 0..1.
 */
function setLevel(el, value) {
  if (!el) return;
  const v = Math.max(0, Math.min(1, value || 0));
  el.style.setProperty("--lvl", v.toFixed(3));
  el.classList.toggle("idle", v < 0.02);
}

/**
 * The page header (brand, optional connection chip, Messages button with its unread badge, theme toggle).
 *
 * Args:
 *   withConn: Include the live connection chip.
 *   withInbox: Include the Messages button (default: with the connection chip, i.e. once joined).
 * Returns:
 *   Element.
 */
function topBar(withConn = false, withInbox = withConn) {
  dom.conn = withConn ? h("span.conn", { role: "status" }) : null;
  const inboxBtn = withInbox && state.retailer
    ? h("button.btn.btn-soft.btn-icon.msg-btn", { type: "button", onclick: renderMessages, "aria-label": "Messages from Marico",
      title: "Messages" }, icon("message"), inbox.badge())
    : null;
  return h("header.ph-top", null,
    h("a.brand", { href: pageHref("home") }, brandMark(), h("span.brand-name", null, "Marico", h("small", null, "Retailer phone"))),
    h("div.ph-top-actions", null, dom.conn, inboxBtn, themeToggle()));
}

/**
 * The slim mock-mode banner.
 *
 * Returns:
 *   Element or null.
 */
function mockBanner() {
  return MOCK ? h("div.mock-banner", { role: "note" }, icon("info"), h("span", null, h("b", null, "Mock mode"), " · scripted call, no audio, no server.")) : null;
}

/**
 * Replace the whole screen.
 *
 * Args:
 *   name: Screen name (for state and styling).
 *   children: Screen content.
 */
function show(name, ...children) {
  state.screen = name;
  document.body.dataset.screen = name;
  mount(app, mockBanner(), h("div.phone", { class: `screen-${name}` }, children));
}

/** Show the presence socket's state in the header chip. */
function updateConn() {
  if (!dom.conn) return;
  const map = { open: ["live", "Online"], connecting: ["ringing", "Connecting…"], retrying: ["ringing", "Reconnecting…"], closed: ["dnc", "Offline"] };
  const [tone, text] = map[state.conn] || map.connecting;
  mount(dom.conn, chip(tone, text, { dot: true }));
  if (dom.waitStatus) renderWaitStatus();
}

// ============================================================================================ join
/** The join screen: search and pick a shop, then Join. */
function renderJoin() {
  stopMicTest();
  dom.list = h("ul.shop-list", { role: "listbox", "aria-label": "Shops" });
  // A live count makes it obvious that the whole list is there (and how many shops a search matched).
  dom.count = h("p.shop-count.faint", { "aria-live": "polite" });
  dom.picked = h("div.picked");
  dom.joinBtn = h("button.btn.btn-primary.btn-lg.join-btn", { type: "button", onclick: join, disabled: true }, icon("phone"), "Join");
  const search = h("input.input", { type: "search", value: state.query, placeholder: "Search shop, city or ID (e.g. R059)",
    "aria-label": "Search shops", autocomplete: "off",
    oninput: (e) => {
      state.query = e.target.value;
      renderShopList();
    } });
  show("join",
    topBar(false),
    h("main.screen", { id: "main" },
      h("section.join-hero", null,
        h("span.eyebrow-chip", null, icon("store"), "Retailer"),
        h("h1", null, "Join as a retailer"),
        h("p.muted", null, "Pick your shop. Marico's AI sales assistant will call this phone and speak your language.")),
      h("div.search.join-search", null, icon("search"), search),
      dom.count,
      dom.list,
      state.joinError ? h("p.join-error", { role: "alert" }, state.joinError) : null,
      h("p.fine.faint", null, "Every shop here is synthetic demo data. The microphone is used only during a call.")),
    h("footer.join-bar", null, dom.picked, dom.joinBtn));
  renderShopList();
}

/** Render the shop list and the picked-shop bar. */
function renderShopList() {
  if (!dom.list) return;
  if (dom.count) dom.count.textContent = "";
  if (state.loadError) {
    mount(dom.list, h("li.shop-empty", null, h("p", null, state.loadError),
      h("button.btn.btn-soft.btn-sm", { type: "button", onclick: loadRetailers }, icon("refresh"), "Try again")));
  } else if (!state.retailers.length) {
    mount(dom.list, h("li.shop-empty.faint", null, h("span.spinner", { "aria-hidden": "true" }), "Loading shops…"));
  } else {
    const q = state.query.trim().toLowerCase();
    const rows = state.retailers.filter((r) => !q || [r.retailer_id, r.name, r.city, r.state, r.language, langInfo(r.language).native]
      .some((x) => String(x || "").toLowerCase().includes(q)));
    if (dom.count) {
      dom.count.textContent = q ? `${rows.length} of ${state.retailers.length} shops match`
        : `${state.retailers.length} shops · scroll to see all`;
    }
    mount(dom.list, rows.length ? rows.map((r) => {
      const sel = r.retailer_id === state.selected;
      // Select this retailer as the identity to join with.
      const pick = () => {
        state.selected = r.retailer_id;
        state.joinError = null;
        renderShopList();
      };
      return h("li.shop", {
        role: "option", tabindex: "0", "aria-selected": String(sel), class: r.do_not_call ? "is-dnc" : null,
        onclick: pick,
        onkeydown: (e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            pick();
          }
        },
      },
      avatar(r.retailer_id, r.name),
      h("span.shop-main", null, h("b", null, r.name), h("span.faint", null, `${r.retailer_id} · ${r.city}, ${r.state}`)),
      h("span.shop-side", null, langBadge(r.language, { small: true }),
        r.do_not_call ? chip("dnc", "Never called", { icon: "shield" }) : null),
      sel ? h("span.shop-check", { "aria-hidden": "true" }, icon("checkcircle")) : null);
    }) : h("li.shop-empty.faint", null, "No shop matches. Try a city, a language or an ID like R059."));
  }
  const r = byId(state.selected);
  if (dom.joinBtn) dom.joinBtn.disabled = !r;
  mount(dom.picked, r
    ? h("div.picked-row", null, avatar(r.retailer_id, r.name, "sm"),
      h("div.picked-text", null, h("b", null, r.name),
        r.do_not_call ? h("span.picked-warn", null, "On the do-not-call list: the agent will never call this shop.")
          : h("span.faint", null, `${r.city} · ${langInfo(r.language).native}`)))
    : h("span.faint", null, "Pick a shop to join."));
}

/** Load the shop list from the public API. */
async function loadRetailers() {
  state.loadError = null;
  renderShopList();
  try {
    state.retailers = await api("/api/public/retailers");
  } catch (err) {
    state.loadError = `Could not load the shops: ${errorReason(err).message}`;
  }
  renderShopList();
}

/** Join as the selected shop: unlock audio (inside the tap), open presence, keep the screen awake. */
function join() {
  const r = byId(state.selected);
  if (!r) return;
  audio.unlock();
  ringtone.prime();
  state.retailer = { retailer_id: r.retailer_id, name: r.name, city: r.city, language: r.language,
    language_code: r.language_code, do_not_call: r.do_not_call };
  connectDevice(r.retailer_id);
  wake.onChange = (held) => {
    state.wakeHeld = held;
    if (dom.wakeRow) renderWakeRow();
  };
  wake.acquire();
  renderWaiting();
}

/** Leave: close presence, release the wake lock, back to the join screen. */
function leave() {
  if (state.device) state.device.close();
  state.device = null;
  wake.release();
  ringtone.stop();
  state.ring = null;
  state.deviceId = null;
  state.idleScreen = "waiting";
  inbox.reset();
  renderJoin();
}

// ============================================================================================ presence
/**
 * Open the reconnecting presence socket for a retailer.
 *
 * Args:
 *   rid: Retailer ID.
 */
function connectDevice(rid) {
  if (state.device) state.device.close();
  state.conn = "connecting";
  state.device = new ReconnectingSocket(`/ws/device?retailer_id=${encodeURIComponent(rid)}`, {
    onMessage: onDeviceMessage,
    onStatus: (status) => {
      state.conn = status;
      updateConn();
    },
    shouldReconnect: (ev) => {
      if (ev && ev.code === 4404) {
        state.joinError = "The server does not know this shop. Pick another one.";
        setTimeout(leave, 0);
        return false;
      }
      return true;
    },
  });
  state.device.connect();
}

/**
 * Handle one presence message.
 *
 * Args:
 *   msg: Parsed JSON.
 */
function onDeviceMessage(msg) {
  switch (msg.type) {
    case "welcome":
      if (msg.retailer) state.retailer = { ...state.retailer, ...msg.retailer };
      // Every (re)connect issues a new device ID; reload the chat so messages sent meanwhile are not missed.
      state.deviceId = msg.device_id || null;
      inbox.load();
      if (state.screen === "waiting") renderWaiting();
      break;
    case "message":
    case "typing": {
      const fresh = inbox.onFrame(msg);
      // Decision: a toast only on calm screens (waiting, summary), over every screen, because a ring or a call must
      // keep the whole screen; the unread badge still counts the message.
      if (fresh && ["waiting", "ended", "error"].includes(state.screen)) {
        toast({ kind: "info", icon: "message", title: "New message from Marico", body: fresh.text,
          action: { label: "Open", onClick: renderMessages } });
      }
      break;
    }
    case "ring":
      if (state.call || state.screen === "ringing") {
        // Already busy: tell the server at once instead of letting the second ring time out.
        state.device.send({ type: "decline", call_id: msg.call_id, reason: "busy" });
        return;
      }
      stopMicTest();
      state.ring = { ...msg, receivedAt: Date.now() };
      renderRinging();
      if (SCENE === "incall" || SCENE === "ended") setTimeout(accept, 900);
      break;
    case "ring_cancelled":
      if (state.ring && state.ring.call_id === msg.call_id) {
        state.ring = null;
        ringtone.stop();
        renderIdle();
        toast({ kind: "info", icon: "phone", title: msg.reason === "timeout" ? "Missed call from Marico" : "Marico cancelled the call",
          body: msg.reason === "timeout" ? "The call rang out. You will be called again later." : "Stay on this screen for the next call." });
      }
      break;
    case "call_event":
      if (msg.event && msg.event.type === "call.ended") mergeEndEvent(msg.event);
      break;
    case "ping":
      state.device.send({ type: "pong" });
      break;
    default:
      break;
  }
}

// ============================================================================================ waiting
/** The waiting screen: online pulse, shop identity, microphone test, tips, leave. */
function renderWaiting() {
  const r = state.retailer || {};
  state.idleScreen = "waiting";
  dom.waitStatus = h("p.wait-status", { role: "status" });
  dom.testLevels = levels("test-levels");
  dom.testMsg = h("span.faint.test-msg");
  dom.testBtn = h("button.btn.btn-soft.btn-sm", { type: "button", onclick: toggleMicTest }, icon("mic"), "Test microphone");
  dom.wakeRow = h("div.tip");
  show("waiting",
    topBar(true),
    h("main.screen", { id: "main" },
      h("section.wait-hero", null,
        h("div.wait-avatar.pulse", { class: r.do_not_call ? "is-dnc" : null },
          h("span.ring-wave"), h("span.ring-wave"), h("span.ring-wave"), avatar(r.retailer_id, r.name, "xl")),
        h("h1", null, r.name || "Your shop"),
        h("p.muted.wait-id", null, `${r.retailer_id || ""} · ${r.city || ""}`),
        langBadge(r.language_code || r.language, { withName: true }),
        dom.waitStatus),
      inbox.card(renderMessages),
      h("section.card.wait-card", null,
        h("div.tip", null, h("span.tip-icon", null, icon("mic")),
          h("div.tip-text", null, h("b", null, "Microphone check"), h("div.test-row", null, dom.testLevels, dom.testMsg)),
          dom.testBtn),
        h("div.tip", null, h("span.tip-icon", null, icon("volume")),
          h("div.tip-text", null, h("b", null, "Ringtone and volume"),
            h("span.faint", null, "Turn the volume up. The phone rings here; the assistant speaks through the speaker or earphones.")),
          h("button.btn.btn-soft.btn-sm", { type: "button", onclick: testRingtone }, icon("volume"), "Play ringtone")),
        dom.wakeRow),
      h("button.btn.btn-ghost.leave-btn", { type: "button", onclick: leave }, "Leave and pick another shop")));
  updateConn();
  renderWakeRow();
  renderWaitStatus();
  document.title = `${r.name || "Waiting"} · Marico retailer phone`;
}

// ============================================================================================ messages
/** The Messages screen: the shop's text chat with Marico's AI assistant (built by the inbox, messages.js). */
function renderMessages() {
  if (state.ring || state.call) return; // a ring or a call keeps the screen
  stopMicTest();
  state.idleScreen = "messages";
  show("messages", topBar(true, false), inbox.view({ onBack: renderWaiting }));
  updateConn();
  inbox.opened();
  // The chat now shows what the "new message" toasts announced, so dismiss them instead of covering the header.
  document.querySelectorAll(".toast-stack .toast").forEach((el) => el.remove());
  const r = state.retailer || {};
  document.title = `Messages · ${r.name || "Marico retailer phone"}`;
}

/** Back to the screen the retailer was on before a ring or a call (waiting or Messages). */
function renderIdle() {
  if (state.idleScreen === "messages") renderMessages();
  else renderWaiting();
}

/** The status line under the shop name (online / connecting / do-not-call). */
function renderWaitStatus() {
  if (!dom.waitStatus || state.screen !== "waiting") return;
  const r = state.retailer || {};
  let text;
  if (r.do_not_call) text = "This shop is on the do-not-call list. The agent never calls it, so no call will come.";
  else if (state.conn === "open") text = "You're online. Keep this screen open: Marico's AI assistant will call you here.";
  else if (state.conn === "retrying") text = "Connection lost. Reconnecting…";
  else text = "Connecting to Marico…";
  dom.waitStatus.textContent = text;
  dom.waitStatus.classList.toggle("is-online", state.conn === "open" && !r.do_not_call);
}

/** The wake-lock tip row. */
function renderWakeRow() {
  if (!dom.wakeRow) return;
  mount(dom.wakeRow, h("span.tip-icon", null, icon(state.wakeHeld ? "checkcircle" : "sun")),
    h("div.tip-text", null, h("b", null, state.wakeHeld ? "Screen stays on" : "Keep the screen on"),
      h("span.faint", null, state.wakeHeld ? "This page keeps the screen awake while you wait."
        : wake.supported ? "Tap anywhere if the screen dims." : "This browser cannot keep the screen awake; keep it on yourself.")));
}

/** Play one ringtone loop (sound check, and it unlocks playback for the real ring on strict browsers). */
function testRingtone() {
  audio.unlock();
  ringtone.prime();
  if (ringtone.ringing) {
    ringtone.stop();
    return;
  }
  ringtone.start(3.2);
}

/** Start or stop the microphone test (level meter for 10 s). */
async function toggleMicTest() {
  if (state.micTest) {
    stopMicTest();
    return;
  }
  audio.unlock();
  const mic = new MicCapture(audio, { onLevel: (l) => setLevel(dom.testLevels, l) });
  state.micTest = mic;
  mount(dom.testBtn, icon("micoff"), "Stop test");
  dom.testMsg.textContent = "Starting…";
  try {
    await mic.start();
    if (state.micTest !== mic) {
      mic.stop();
      return;
    }
    dom.testMsg.textContent = "Say something: the bars should move.";
    mic.timer = setTimeout(stopMicTest, 10000);
  } catch (err) {
    // Stopped (or replaced by a new test) while starting: stopMicTest() already cleaned up and MicCapture released
    // the late stream; touching state here would orphan a newer test's microphone.
    if (state.micTest !== mic) return;
    state.micTest = null;
    mic.stop();
    dom.testMsg.textContent = micErrorMessage(err);
    mount(dom.testBtn, icon("mic"), "Test microphone");
  }
}

/** Stop the microphone test and release the microphone. */
function stopMicTest() {
  const mic = state.micTest;
  if (!mic) return;
  clearTimeout(mic.timer);
  mic.stop();
  state.micTest = null;
  setLevel(dom.testLevels, 0);
  if (dom.testBtn && dom.testBtn.isConnected) {
    mount(dom.testBtn, icon("mic"), "Test microphone");
    dom.testMsg.textContent = "Microphone works? Then you are ready.";
  }
}

// ============================================================================================ ringing
/** The full-screen incoming call (ringtone, vibration, countdown, Accept/Decline). */
function renderRinging() {
  const ring = state.ring;
  const r = state.retailer || {};
  dom.ringCount = h("span.ring-count.num");
  dom.ringHint = h("button.ring-hint.hidden", { type: "button", onclick: () => {
    audio.unlock();
    ringtone.retry();
    dom.ringHint.classList.add("hidden");
  } }, icon("volume"), "Tap to hear the ringtone");
  ringtone.stop(); // a test ring may still be playing: the call ring starts from the beginning
  show("ringing",
    h("main.screen.ring-screen", { id: "main", role: "alertdialog", "aria-labelledby": "ring-title", "aria-describedby": "ring-sub" },
      h("div.ring-top", null, h("span.ring-label", null, h("span.ring-dot"), "Incoming call"), dom.ringCount),
      dom.ringHint,
      h("div.ring-center", null,
        h("div.ring-logo.pulse", null, h("span.ring-wave"), h("span.ring-wave"), h("span.ring-wave"), h("span.ring-mark", null, brandMark())),
        h("h1", { id: "ring-title" }, "Marico"),
        h("p.ring-sub", { id: "ring-sub" }, `AI sales assistant · ${ring.agent_name || "Sanchita"}`),
        h("p.ring-for", null, icon("store"), `Calling ${r.name || "your shop"}`)),
      h("div.ring-actions", null,
        h("div.ring-btn", null,
          h("button.round.round-decline", { type: "button", "aria-label": "Decline the call", onclick: decline }, icon("hangup")),
          h("span", null, "Decline")),
        h("div.ring-btn", null,
          h("button.round.round-accept", { type: "button", "aria-label": "Accept the call", onclick: accept }, icon("phone")),
          h("span", null, "Accept")))));
  ringtone.start();
  clearInterval(ringTimer);
  // Count the ring down once a second; stop when the ring ends or the screen changes.
  const tick = () => {
    if (!state.ring || state.screen !== "ringing") {
      clearInterval(ringTimer);
      return;
    }
    const elapsed = (Date.now() - state.ring.receivedAt) / 1000;
    const expires = Number(state.ring.expires_in || 30);
    const left = Math.max(0, Math.round(expires - elapsed));
    dom.ringCount.textContent = `${left} s`;
    // Safety net: if the server's ring_cancelled never arrives (presence socket dropped), stop ringing on our own
    // a few seconds after the ring time is up, so the phone never rings forever.
    if (elapsed > expires + RING_GRACE_S) {
      clearInterval(ringTimer);
      ringtone.stop();
      state.ring = null;
      renderIdle();
      toast({ kind: "info", icon: "phone", title: "Missed call from Marico", body: "The call rang out. You will be called again later." });
    }
  };
  tick();
  ringTimer = setInterval(tick, 1000);
  document.title = "Incoming call · Marico";
}

/** Decline the ringing call. */
function decline() {
  const ring = state.ring;
  ringtone.stop();
  state.ring = null;
  if (ring && state.device) state.device.send({ type: "decline", call_id: ring.call_id, reason: "declined" });
  renderIdle();
  toast({ kind: "info", icon: "hangup", title: "Call declined", body: "Marico can call you again later.", timeout: 3000 });
}

/** Accept: unlock audio (in the tap), open the microphone, then the voice socket. */
async function accept() {
  const ring = state.ring;
  if (!ring) return;
  audio.unlock();
  ringtone.stop();
  clearInterval(ringTimer);
  state.ring = null;
  const call = {
    callId: ring.call_id, agentName: ring.agent_name || "Sanchita", voice: ring.voice, startedAt: null, endedAt: null,
    captions: [], interim: { agent: null, retailer: null }, phase: "OPENING",
    language: (state.retailer && (state.retailer.language_code || state.retailer.language)) || null,
    cart: null, muted: false, ended: false, ws: null, mic: null, player: null, agentSpeaking: false, meLevel: 0,
    endTimer: null, hangupSent: false, mockSpeakUntil: 0, mockMeUntil: 0,
  };
  state.call = call;
  renderInCall();
  if (!MOCK) {
    // Decision: open the microphone before the voice socket, so the agent never starts talking to a phone that
    // cannot answer (a blocked microphone declines the call instead).
    try {
      call.mic = new MicCapture(audio, {
        onFrame: (pcm) => {
          if (call.ws && call.ws.readyState === 1 && !call.ended) call.ws.send(pcm);
        },
        onLevel: (l) => {
          call.meLevel = l;
        },
      });
      await call.mic.start();
    } catch (err) {
      if (call.mic) call.mic.stop();
      call.mic = null;
      if (state.device) state.device.send({ type: "decline", call_id: ring.call_id, reason: "declined" });
      if (call.hangupSent || call.ended) {
        // Decision: hung up while the microphone was starting: end quietly, over a microphone error, and never open
        // the voice socket, or the server would run a whole call for a phone that shows "call ended".
        finishCall(call, "retailer_hung_up", null);
        return;
      }
      state.call = null;
      renderMicError(micErrorMessage(err));
      return;
    }
    try {
      // The microphone lets the player lower the agent's voice as soon as the retailer talks over it (barge-in).
      call.player = new PcmPlayer(audio, { sampleRate: 24000, mic: call.mic, onSpeaking: (on) => {
        call.agentSpeaking = on;
        renderSpeaking();
      } });
    } catch {
      call.player = null;
    }
  }
  openVoice(ring, call);
}

/**
 * The microphone could not start: explain how to fix it.
 *
 * Args:
 *   message: Readable reason.
 */
function renderMicError(message) {
  show("error",
    topBar(true),
    h("main.screen.center-screen", { id: "main" },
      h("div.end-icon.tone-dnc", null, icon("micoff")),
      h("h1", null, "Microphone not available"),
      h("p.muted", null, message),
      h("p.faint.fine", null, "The call was declined so Marico knows. Fix the microphone, then wait for the next call."),
      h("button.btn.btn-primary.btn-lg", { type: "button", onclick: renderWaiting }, "Back to waiting")));
  updateConn();
}

// ============================================================================================ in call
/**
 * Open the voice socket for an accepted call.
 *
 * Args:
 *   ring: The ring message (call_id, token).
 *   call: The call state.
 */
async function openVoice(ring, call) {
  let ws;
  try {
    ws = await openSocket(`/ws/voice/${encodeURIComponent(ring.call_id)}?token=${encodeURIComponent(ring.token || "")}`);
  } catch {
    finishCall(call, "error", null);
    return;
  }
  // Binary frames must arrive as ArrayBuffer (not Blob) so they can be decoded without an extra async step.
  ws.binaryType = "arraybuffer";
  call.ws = ws;
  ws.onopen = () => {
    call.startedAt = Date.now();
    renderInCallState();
  };
  ws.onmessage = (ev) => onVoiceMessage(call, ev);
  ws.onclose = (ev) => {
    if (call.ended) return;
    finishCall(call, ev && ev.code === 4401 ? "expired" : call.hangupSent ? "retailer_hung_up" : "error", null);
  };
}

/**
 * Handle one voice-socket frame.
 *
 * Args:
 *   call: Call state.
 *   ev: MessageEvent (binary audio or JSON text).
 */
function onVoiceMessage(call, ev) {
  if (call.ended) return;
  if (typeof ev.data !== "string") {
    if (call.player) call.player.enqueue(ev.data);
    return;
  }
  let msg;
  try {
    msg = JSON.parse(ev.data);
  } catch {
    return;
  }
  switch (msg.type) {
    case "hello":
      call.agentName = msg.agent_name || call.agentName;
      if (call.player && msg.out_rate) call.player.rate = msg.out_rate;
      break;
    case "interrupt":
      // Barge-in: the retailer started speaking, so stop the agent's queued audio at once.
      if (call.player) call.player.interrupt();
      break;
    case "caption":
      addCaption(call, msg);
      break;
    case "state":
      call.phase = msg.phase || call.phase;
      call.language = msg.language || call.language;
      if (msg.cart) call.cart = msg.cart;
      break;
    case "end":
      finishCall(call, msg.reason || "agent_closed", msg.summary || null);
      return;
    case "mock_speaking":
      if (MOCK) call.mockSpeakUntil = Date.now() + Number(msg.ms || 1500);
      break;
    default:
      return;
  }
  renderInCallState();
}

/**
 * Add a caption: finals become lines, interims update the greyed live line.
 *
 * Args:
 *   call: Call state.
 *   msg: {speaker, text, final, language}.
 */
function addCaption(call, msg) {
  const speaker = msg.speaker === "agent" ? "agent" : "retailer";
  const text = String(msg.text || "").trim();
  if (!text) {
    call.interim[speaker] = null;
    return;
  }
  if (MOCK && speaker === "retailer") call.mockMeUntil = Date.now() + 900;
  if (!msg.final) {
    call.interim[speaker] = { text, language: msg.language };
    return;
  }
  call.interim[speaker] = null;
  const last = [...call.captions].reverse().find((c) => c.speaker === speaker);
  if (last && normText(last.text) === normText(text)) return;
  call.captions.push({ speaker, text, language: msg.language || call.language, at: Date.now() });
  if (call.captions.length > 40) call.captions.splice(0, call.captions.length - 40);
}

/** Build the in-call screen skeleton. */
function renderInCall() {
  const call = state.call;
  dom.timer = h("span.call-timer.num", null, "Connecting…");
  dom.agentLevels = levels("agent-levels");
  dom.meLevels = levels("me-levels");
  dom.agentState = h("span.spk-state");
  dom.meState = h("span.spk-state");
  dom.captions = h("div.captions", { role: "log", "aria-live": "polite", "aria-label": "Live captions" });
  dom.order = h("section.call-order.hidden", { "aria-label": "Your order so far" });
  dom.phase = h("div.call-phase");
  dom.muteBtn = h("button.ctl", { type: "button", onclick: toggleMute, "aria-pressed": "false" });
  dom.endBtn = h("button.ctl.ctl-end", { type: "button", onclick: hangUp, "aria-label": "End the call" }, icon("hangup"), h("span", null, "End"));
  show("incall",
    h("main.screen.call-screen", { id: "main" },
      h("header.call-head", null,
        h("span.call-mark", null, brandMark()),
        h("div.call-who", null, h("b", null, `${call.agentName} · Marico`), h("span.faint", null, "AI sales assistant")),
        dom.timer),
      dom.phase,
      h("div.speakers", null,
        h("div.spk.spk-agent", null, h("span.spk-name", null, call.agentName), dom.agentLevels, dom.agentState),
        h("div.spk.spk-me", null, h("span.spk-name", null, "You"), dom.meLevels, dom.meState)),
      dom.captions,
      dom.order,
      h("div.controls", null, dom.muteBtn, dom.endBtn)));
  renderInCallState();
  startLevelLoop();
  document.title = `On a call with ${call.agentName} · Marico`;
}

/** Refresh the dynamic parts of the in-call screen. */
function renderInCallState() {
  const call = state.call;
  if (!call || state.screen !== "incall") return;
  dom.timer.textContent = call.startedAt ? fmtDuration((Date.now() - call.startedAt) / 1000) : "Connecting…";
  // Phase: a compact stepper (same steps as the console).
  const step = phaseStep(call.phase);
  mount(dom.phase, call.language ? langBadge(call.language, { small: true }) : null,
    h("ol.mini-steps", { "aria-label": "Call progress" }, STEPS.map((label, i) => h("li", {
      class: i < step ? "done" : i === step ? "current" : null, title: label, "aria-current": i === step ? "step" : null,
    }))),
    h("span.phase-label", null, step >= 0 ? STEPS[step] : humanize(call.phase)));
  // Captions: the last lines plus greyed interim text.
  const lines = call.captions.slice(-8).map((c) => h("p.cap", { class: c.speaker === "agent" ? "cap-agent" : "cap-me" },
    h("span.cap-who", null, c.speaker === "agent" ? call.agentName : "You"),
    h("span.cap-text", { lang: langInfo(c.language).tag || null }, c.text)));
  for (const speaker of ["agent", "retailer"]) {
    const cap = call.interim[speaker];
    if (cap) {
      lines.push(h("p.cap.cap-interim", { class: speaker === "agent" ? "cap-agent" : "cap-me" },
        h("span.cap-who", null, speaker === "agent" ? call.agentName : "You"),
        h("span.cap-text", { lang: langInfo(cap.language).tag || null }, cap.text)));
    }
  }
  if (!lines.length) {
    lines.push(h("p.cap-hint.faint", null, call.startedAt ? `${call.agentName} is about to speak…` : "Connecting the call…"));
  }
  mount(dom.captions, lines);
  dom.captions.scrollTop = dom.captions.scrollHeight;
  // Order so far (helps the retailer follow the read-back).
  const cart = call.cart;
  const hasLines = cart && Array.isArray(cart.lines) && cart.lines.length > 0;
  dom.order.classList.toggle("hidden", !hasLines);
  if (hasLines) {
    mount(dom.order,
      h("div.order-head", null, h("b", null, icon("orders"), "Your order"), h("span.faint.num", null, `${cart.total_units} units`)),
      h("ul.order-lines", null, cart.lines.map((l) => h("li", null,
        h("span.ol-name", null, l.name || l.sku_id), h("span.ol-qty.num", null, `× ${l.quantity}`),
        h("span.ol-val.num", null, fmtINR(l.line_value_inr))))),
      h("div.order-total", null, h("span", null, "Total"), h("b.num", null, fmtINR(cart.total_inr))));
  }
  mount(dom.muteBtn, icon(call.muted ? "micoff" : "mic"), h("span", null, call.muted ? "Unmute" : "Mute"));
  dom.muteBtn.setAttribute("aria-pressed", String(call.muted));
  dom.muteBtn.classList.toggle("is-on", call.muted);
  renderSpeaking();
}

/** Update the speaking labels (levels are animated by the level loop). */
function renderSpeaking() {
  const call = state.call;
  if (!call || !dom.agentState) return;
  const agentTalking = call.agentSpeaking || (MOCK && Date.now() < call.mockSpeakUntil);
  dom.agentState.textContent = agentTalking ? "Speaking" : "Listening";
  dom.agentState.classList.toggle("on", agentTalking);
  dom.meState.textContent = call.muted ? "Muted" : "";
  dom.meState.classList.toggle("muted", call.muted);
}

/** Animate the two level meters (agent playback loudness; microphone level) while a call is on screen. */
function startLevelLoop() {
  cancelAnimationFrame(levelLoop);
  let lastTick = 0;
  // One animation frame: update both meters, then schedule the next frame while the call is on screen.
  const step = (now) => {
    const call = state.call;
    if (!call || state.screen !== "incall") return;
    let agent = call.player ? call.player.level() : 0;
    let me = call.muted ? 0 : call.meLevel;
    if (MOCK) {
      // Mock mode has no audio: animate the meters from the scripted speaking windows.
      if (Date.now() < call.mockSpeakUntil) agent = 0.35 + 0.35 * Math.abs(Math.sin(now / 140));
      if (Date.now() < call.mockMeUntil) me = 0.3 + 0.3 * Math.abs(Math.sin(now / 120));
    }
    setLevel(dom.agentLevels, agent);
    setLevel(dom.meLevels, me);
    if (now - lastTick > 500) {
      lastTick = now;
      dom.timer.textContent = call.startedAt ? fmtDuration((Date.now() - call.startedAt) / 1000) : "Connecting…";
      renderSpeaking();
    }
    levelLoop = requestAnimationFrame(step);
  };
  levelLoop = requestAnimationFrame(step);
}

/** Mute or unmute the microphone (muted frames are not sent). */
function toggleMute() {
  const call = state.call;
  if (!call) return;
  call.muted = !call.muted;
  if (call.mic) call.mic.setMuted(call.muted);
  renderInCallState();
}

/** End the call from the phone: send hangup, then wait briefly for the server's summary. */
function hangUp() {
  const call = state.call;
  if (!call || call.ended) return;
  call.hangupSent = true;
  if (call.ws && call.ws.readyState === 1) call.ws.send(JSON.stringify({ type: "hangup" }));
  if (call.mic) call.mic.stop();
  if (call.player) call.player.interrupt();
  dom.endBtn.disabled = true;
  mount(dom.endBtn, h("span.spinner", { "aria-hidden": "true" }), h("span", null, "Ending…"));
  // The server answers with an "end" frame (and stores the call); if it does not within 2.5 s, end locally.
  call.endTimer = setTimeout(() => finishCall(call, "retailer_hung_up", null), 2500);
}

/**
 * Finish the call: stop the microphone, let the last words play out, show the summary.
 *
 * Args:
 *   call: Call state.
 *   reason: End reason (agent_closed | retailer_hung_up | console_hung_up | timeout | error | expired).
 *   summary: {outcome, order_id, total_inr, duration_s} or null.
 */
function finishCall(call, reason, summary) {
  if (call.ended) return;
  call.ended = true;
  call.endedAt = Date.now();
  clearTimeout(call.endTimer);
  cancelAnimationFrame(levelLoop);
  if (call.mic) call.mic.stop();
  if (call.player) {
    // Decision: let the agent's closing line finish (it is queued just before "end") over cutting it off.
    const player = call.player;
    const left = player.ctx ? Math.max(0, player.nextTime - player.ctx.currentTime) : 0;
    setTimeout(() => player.close(), left * 1000 + 300);
  }
  try {
    if (call.ws && call.ws.readyState <= 1) call.ws.close(1000, "call ended");
  } catch {
    // already closed
  }
  state.summary = {
    callId: call.callId, reason, summary, cart: call.cart, agentName: call.agentName, language: call.language,
    duration: summary && summary.duration_s !== undefined && summary.duration_s !== null ? summary.duration_s
      : call.startedAt ? (call.endedAt - call.startedAt) / 1000 : 0,
  };
  state.call = null;
  renderEnded();
}

/**
 * Merge the call.ended event (from the presence socket) into the summary when it adds detail.
 *
 * Args:
 *   ev: call.ended event (snapshot with summary and order).
 */
function mergeEndEvent(ev) {
  const s = state.summary;
  if (!s || (ev.call_id && s.callId && ev.call_id !== s.callId)) return;
  s.summary = { ...(ev.summary || {}), ...(s.summary || {}) };
  if (!s.summary.outcome && ev.outcome) s.summary.outcome = ev.outcome;
  if (ev.cart && (!s.cart || !s.cart.lines || !s.cart.lines.length)) s.cart = ev.cart;
  if (ev.order) s.order = ev.order;
  if (state.screen === "ended") renderEnded();
}

// ============================================================================================ ended
/** The call summary screen. */
function renderEnded() {
  const s = state.summary || {};
  const sum = s.summary || {};
  const info = outcomeInfo(sum.outcome);
  const placed = sum.outcome === "ORDER_PLACED";
  const lines = placed && s.cart && Array.isArray(s.cart.lines) ? s.cart.lines : [];
  const reasonText = s.reason === "expired" ? "The call link expired" : END_REASONS[s.reason] || humanize(s.reason) || "Call ended";
  show("ended",
    topBar(true),
    h("main.screen.center-screen", { id: "main" },
      h("div.end-icon", { class: `tone-${sum.outcome ? info.tone : "ended"}` }, icon(sum.outcome ? info.icon : "hangup")),
      h("h1", null, sum.outcome ? info.phone : "Call ended"),
      h("p.muted", null, `${reasonText} · ${fmtDuration(s.duration || 0)}`),
      h("section.card.end-summary", null,
        h("div.sum-row", null, h("span.faint", null, "Spoke with"), h("b", null, `${s.agentName || "Marico assistant"} (AI)`)),
        s.language ? h("div.sum-row", null, h("span.faint", null, "Language"), langBadge(s.language, { small: true, withName: true })) : null,
        lines.length ? h("ul.order-lines", null, lines.map((l) => h("li", null, h("span.ol-name", null, l.name || l.sku_id),
          h("span.ol-qty.num", null, `× ${l.quantity}`), h("span.ol-val.num", null, fmtINR(l.line_value_inr))))) : null,
        sum.total_inr !== undefined && sum.total_inr !== null
          ? h("div.order-total", null, h("span", null, "Order total"), h("b.num", null, fmtINR(sum.total_inr))) : null,
        sum.order_id ? h("div.sum-row", null, h("span.faint", null, "Order reference"), h("span.mono", null, String(sum.order_id).slice(0, 8))) : null,
        placed ? h("p.fine.faint", null, "Your distributor delivers as usual. Prices are the distributor billing rates.") : null),
      h("button.btn.btn-primary.btn-lg", { type: "button", onclick: () => {
        state.summary = null;
        renderIdle();
      } }, "Done")));
  updateConn();
  document.title = "Call ended · Marico";
}

// ============================================================================================ boot
/** Load shops and show the first screen (mock scenes auto-join for demos and screenshots). */
async function boot() {
  renderJoin();
  await loadRetailers();
  if (SCENE && ["waiting", "ringing", "incall", "ended", "messages"].includes(SCENE)) {
    state.selected = state.selected || "R059";
    renderShopList();
    join();
    if (SCENE === "messages") renderMessages();
  }
}

boot();
