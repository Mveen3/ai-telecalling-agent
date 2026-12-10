/**
 * The retailer's text chat with Marico's AI assistant: the "Messages" screen of the phone page ("/retailer").
 *
 * What this module owns:
 * - The message history of the joined shop (GET /api/device/messages), merged with live frames from the presence
 *   socket ({"type": "message"} and {"type": "typing"}), de-duplicated by message ID.
 * - Sending (POST /api/device/messages): the retailer's bubble at once, a "typing…" indicator until the agent's
 *   reply arrives, opt-out and rate-limit states.
 * - Unread counting (badges on the header button and the waiting-screen card), remembered per shop in
 *   localStorage, so messages that arrived before the phone joined still show as new.
 * - The chat screen itself (bubbles: agent left, retailer right, times, a divider per conversation, auto-scroll)
 *   and the waiting-screen card.
 * What it must never do: decide anything about the conversation (the server's dialogue engine answers), or insert
 * message text with innerHTML (bubbles are built from text nodes by h()).
 *
 * Decision: one Inbox object that keeps its state across screen changes (waiting, ringing, call, messages) and
 * re-attaches its DOM when the Messages screen is shown again, over rebuilding state on every visit, because frames
 * keep arriving while the phone is ringing or on a call and must be counted as unread.
 * Decision: the phone authenticates with the device ID from the presence socket's welcome frame (a query parameter),
 * over a new token, because that ID already binds this page to one shop and dies with the socket.
 */
import { api, brandMark, chip, errorReason, fmtWhen, h, icon, langInfo, mount, parseIso } from "./common.js";

/** localStorage key prefix of the last message the retailer has seen, per shop. */
const READ_KEY = "mgt-msg-read-";
/** Pixels from the bottom within which the log follows new messages automatically. */
const STICK_PX = 120;
/** Seconds after which a "typing…" indicator without a reply is hidden (the request itself still completes). */
const TYPING_MAX_S = 45;

/**
 * Milliseconds since the epoch of a message time (for ordering; unknown times sort last).
 *
 * Args:
 *   iso: ISO time string.
 * Returns:
 *   A number.
 */
function timeOf(iso) {
  const d = parseIso(iso);
  return d ? d.getTime() : Number.MAX_SAFE_INTEGER;
}

/** The retailer phone's chat state and views (see the module comment). */
export class Inbox {
  /**
   * Create an empty inbox.
   *
   * Args:
   *   opts: {getDeviceId(): string|null, getRetailerId(): string|null, onChange(inbox)}.
   */
  constructor(opts) {
    this.opts = opts;
    this.badges = new Set();
    this.cards = new Set();
    this.reset();
  }

  /** Forget everything (the retailer left or picked another shop). */
  reset() {
    this.messages = [];
    this.byId = new Map();
    this.thread = null;
    this.doNotCall = false;
    this.loaded = false;
    this.loading = false;
    this.error = null;
    this.sending = false;
    this.pending = null;
    this.notice = null;
    this.typing = false;
    clearTimeout(this.typingTimer);
    this.typingTimer = null;
    this.unread = 0;
    this.dom = null;
    this.notifyChange();
  }

  /** True while the chat screen is on the page. */
  get visible() {
    return Boolean(this.dom && this.dom.root.isConnected);
  }

  /**
   * The device-scoped endpoint URL (null before the presence socket's welcome).
   *
   * Returns:
   *   The URL or null.
   */
  url() {
    const id = this.opts.getDeviceId();
    return id ? `/api/device/messages?device_id=${encodeURIComponent(id)}` : null;
  }

  // ================================================================================= state
  /**
   * Add a message unless it is already known; keeps the list in time order.
   *
   * Args:
   *   msg: Message {id, thread_id, retailer_id, from, text, at, language}.
   * Returns:
   *   True when the message was new.
   */
  upsert(msg) {
    if (!msg || !msg.id || this.byId.has(msg.id)) return false;
    this.byId.set(msg.id, msg);
    this.messages.push(msg);
    const n = this.messages.length;
    if (n > 1 && timeOf(this.messages[n - 2].at) > timeOf(msg.at)) {
      this.messages.sort((a, b) => timeOf(a.at) - timeOf(b.at));
    }
    // The server's copy of the message being sent replaces the local "sending" bubble.
    if (this.pending && msg.from === "retailer" && msg.text === this.pending.text) this.pending = null;
    if (msg.from === "agent") this.setTyping(false);
    return true;
  }

  /** Recount unread agent messages from the stored read marker (all of them when the shop has none). */
  recount() {
    const rid = this.opts.getRetailerId();
    let marker = null;
    try {
      marker = rid ? window.localStorage.getItem(READ_KEY + rid) : null;
    } catch {
      marker = null;
    }
    const idx = marker ? this.messages.findIndex((m) => m.id === marker) : -1;
    this.unread = this.messages.slice(idx + 1).filter((m) => m.from === "agent").length;
  }

  /** Mark everything as read (the chat is on screen). */
  markRead() {
    const last = this.messages[this.messages.length - 1];
    const rid = this.opts.getRetailerId();
    if (last && rid) {
      try {
        window.localStorage.setItem(READ_KEY + rid, last.id);
      } catch {
        // storage blocked: the count still resets for this page view
      }
    }
    this.unread = 0;
    this.notifyChange();
  }

  /**
   * Show or hide the "typing…" indicator (auto-hidden after TYPING_MAX_S).
   *
   * Args:
   *   on: Whether the agent is composing a reply.
   */
  setTyping(on) {
    clearTimeout(this.typingTimer);
    this.typing = Boolean(on);
    if (this.typing) {
      this.typingTimer = setTimeout(() => {
        this.typing = false;
        this.renderLog();
      }, TYPING_MAX_S * 1000);
    }
  }

  /** Update badges and cards, then tell the page. */
  notifyChange() {
    for (const el of [...this.badges]) {
      if (!el.isConnected) {
        this.badges.delete(el);
        continue;
      }
      el.textContent = this.unread > 9 ? "9+" : String(this.unread);
      el.classList.toggle("hidden", this.unread === 0);
    }
    for (const host of [...this.cards]) {
      if (!host.el.isConnected) this.cards.delete(host);
      else this.fillCard(host);
    }
    if (this.opts.onChange) this.opts.onChange(this);
  }

  // ================================================================================= server
  /** Load the shop's history (on join, and again after every reconnect of the presence socket). */
  async load() {
    const url = this.url();
    if (!url || this.loading) return;
    this.loading = true;
    this.error = null;
    this.renderLog();
    try {
      const data = await api(url);
      for (const m of data.messages || []) this.upsert(m);
      this.thread = data.thread || this.thread;
      this.doNotCall = Boolean(data.do_not_call);
      this.loaded = true;
      if (this.visible) this.markRead();
      else this.recount();
    } catch (err) {
      this.error = errorReason(err).message;
    } finally {
      this.loading = false;
    }
    this.notifyChange();
    this.renderLog(true);
    this.renderCompose();
  }

  /**
   * Send the retailer's message and merge the reply.
   *
   * Args:
   *   text: Message text (trimmed, non-empty).
   * Returns:
   *   True when the server accepted it.
   */
  async send(text) {
    const url = this.url();
    if (!url || this.sending || !text) return false;
    this.sending = true;
    this.pending = { text, at: new Date().toISOString() };
    this.setTyping(true);
    this.renderLog(true);
    this.renderCompose();
    let ok = false;
    try {
      const out = await api(url, { body: { text } });
      for (const m of out.messages || []) this.upsert(m);
      if (out.thread) this.thread = out.thread;
      ok = true;
    } catch (err) {
      const { reason, message } = errorReason(err);
      if (reason === "do_not_call") this.doNotCall = true;
      this.notice = reason === "do_not_call" ? null
        : reason === "too_many_messages" ? "Too many messages in a minute. Please wait a moment."
          : reason === "unknown_device" ? "Reconnecting to Marico… try again in a moment."
            : `Not sent: ${message}`;
    } finally {
      this.sending = false;
      this.pending = null;
      this.setTyping(false);
    }
    if (this.visible) this.markRead();
    this.renderLog(true);
    this.renderCompose();
    return ok;
  }

  /**
   * Handle a presence-socket frame ("message" or "typing").
   *
   * Args:
   *   frame: Parsed frame.
   * Returns:
   *   The new agent message (for a toast on other screens) or null.
   */
  onFrame(frame) {
    if (frame.type === "typing") {
      this.setTyping(frame.on);
      this.renderLog();
      return null;
    }
    if (frame.type !== "message") return null;
    const fresh = this.upsert(frame.message);
    if (frame.thread) this.thread = frame.thread;
    if (frame.thread && frame.thread.do_not_call) this.doNotCall = true;
    if (fresh && frame.message.from === "agent") {
      if (this.visible) this.markRead();
      else this.unread += 1;
    }
    this.notifyChange();
    this.renderLog(fresh && frame.message.from === "retailer");
    this.renderCompose();
    return fresh && frame.message.from === "agent" ? frame.message : null;
  }

  // ================================================================================= views
  /**
   * A small unread badge (kept up to date while it is on the page).
   *
   * Returns:
   *   Element.
   */
  badge() {
    const el = h("span.msg-badge.num", { "aria-hidden": "true" });
    this.badges.add(el);
    el.textContent = String(this.unread);
    el.classList.toggle("hidden", this.unread === 0);
    return el;
  }

  /**
   * The waiting-screen card "Messages from Marico" (preview of the last message and the unread count).
   *
   * Args:
   *   onOpen: Opens the Messages screen.
   * Returns:
   *   Element.
   */
  card(onOpen) {
    const host = { el: h("button.card.msg-card", { type: "button", onclick: onOpen }) };
    this.cards.add(host);
    this.fillCard(host);
    return host.el;
  }

  /**
   * Fill a waiting-screen card with the current state.
   *
   * Args:
   *   host: {el} from card().
   */
  fillCard(host) {
    const last = this.messages[this.messages.length - 1];
    const sub = this.doNotCall ? "This shop opted out of messages from Marico."
      : last ? `${last.from === "agent" ? "" : "You: "}${last.text}`
        : "Your AI sales assistant writes here when stock may run low. You can write too.";
    host.el.setAttribute("aria-label", `Messages from Marico${this.unread ? `, ${this.unread} unread` : ""}`);
    mount(host.el,
      h("span.msg-card-icon", null, icon("message")),
      h("span.msg-card-text", null,
        h("b", null, "Messages from Marico"),
        h("span.msg-card-sub", { lang: last ? langInfo(last.language).tag || null : null }, sub)),
      h("span.msg-card-side", null,
        last ? h("span.faint.msg-card-time", null, fmtWhen(last.at, false)) : null,
        this.unread ? h("span.msg-badge.num.is-inline", null, this.unread > 9 ? "9+" : String(this.unread)) : null,
        icon("chevron")));
  }

  /**
   * The chat screen's main element (re-created on every visit; state lives in the inbox).
   *
   * Args:
   *   opts: {onBack()}.
   * Returns:
   *   Element.
   */
  view(opts = {}) {
    const dom = {};
    dom.status = h("span.chat-status");
    dom.log = h("div.chat-log", { role: "log", "aria-live": "polite", "aria-label": "Messages with Marico" });
    dom.notice = h("div.chat-notice.hidden", { role: "status" });
    dom.input = h("textarea.input.chat-input", {
      rows: "1", maxlength: "1000", placeholder: "Type a message…", "aria-label": "Message to Marico",
      enterkeyhint: "send", autocomplete: "off",
      oninput: () => this.autosize(),
      onkeydown: (e) => {
        // Enter sends, Shift+Enter starts a new line (the usual chat-app behaviour on a laptop).
        if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
          e.preventDefault();
          this.submit();
        }
      },
    });
    dom.sendBtn = h("button.btn.btn-primary.chat-send", { type: "submit", "aria-label": "Send" }, icon("send"));
    dom.compose = h("form.chat-compose", { onsubmit: (e) => {
      e.preventDefault();
      this.submit();
    } }, dom.input, dom.sendBtn);
    dom.root = h("main.screen.chat-screen", { id: "main" },
      h("header.chat-head", null,
        h("button.btn.btn-ghost.btn-icon.chat-back", { type: "button", "aria-label": "Back", onclick: opts.onBack },
          h("span.flip", null, icon("chevron"))),
        h("span.chat-avatar", null, brandMark()),
        h("div.chat-who", null, h("b", null, "Marico"), h("span.faint", null, "AI sales assistant · replies instantly")),
        dom.status),
      dom.log,
      dom.notice,
      dom.compose);
    this.dom = dom;
    this.renderLog(true);
    this.renderCompose();
    return dom.root;
  }

  /** Called once the chat screen is on the page: mark read, load if needed, focus the input on wide screens. */
  opened() {
    this.markRead();
    if (!this.loaded) this.load();
    this.renderLog(true);
    if (this.dom && window.matchMedia && window.matchMedia("(min-width: 720px)").matches) this.dom.input.focus();
  }

  /** Grow the input with its content (up to about four lines). */
  autosize() {
    const el = this.dom && this.dom.input;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 112)}px`;
    // Show the scrollbar only once the text is taller than the field's limit (no stray arrows on an empty field).
    el.classList.toggle("chat-input-full", el.scrollHeight > 112);
  }

  /** Send what is in the input. */
  async submit() {
    if (!this.dom || this.sending || this.doNotCall) return;
    const text = this.dom.input.value.trim();
    if (!text) return;
    this.notice = null;
    this.dom.input.value = "";
    this.autosize();
    const ok = await this.send(text);
    if (!ok && this.dom && !this.dom.input.value && !this.doNotCall) {
      this.dom.input.value = text; // keep what the retailer typed, so nothing is lost
      this.autosize();
    }
  }

  /**
   * Re-render the message log.
   *
   * Args:
   *   forceBottom: Scroll to the newest message even when the retailer had scrolled up.
   */
  renderLog(forceBottom = false) {
    const dom = this.dom;
    if (!dom || !dom.root.isConnected && !forceBottom) return;
    const log = dom.log;
    const nearBottom = log.scrollHeight - log.scrollTop - log.clientHeight < STICK_PX;
    const rows = [];
    let prev = null;
    for (const m of this.messages) {
      if (!prev || prev.thread_id !== m.thread_id) {
        rows.push(h("div.chat-divider", { role: "separator" }, h("span", null, `Conversation · ${fmtWhen(m.at)}`)));
      }
      const first = !prev || prev.from !== m.from || prev.thread_id !== m.thread_id;
      rows.push(this.bubble(m, first));
      prev = m;
    }
    if (this.pending) {
      rows.push(h("div.bubble.from-me.is-sending", null,
        h("p.bubble-text", null, this.pending.text), h("span.bubble-meta", null, "Sending…")));
    }
    if (this.typing) {
      rows.push(h("div.bubble.from-agent.typing", { "aria-label": "Marico is typing" },
        h("span.dot"), h("span.dot"), h("span.dot")));
    }
    if (!rows.length) {
      rows.push(this.loading ? h("p.chat-empty.faint", null, h("span.spinner", { "aria-hidden": "true" }), "Loading messages…")
        : this.error ? h("div.chat-empty", null, h("p", null, `Could not load messages: ${this.error}`),
          h("button.btn.btn-soft.btn-sm", { type: "button", onclick: () => this.load() }, icon("refresh"), "Try again"))
          : h("div.chat-empty", null, h("span.chat-empty-icon", null, icon("message")),
            h("b", null, "No messages yet"),
            h("p.faint", null, "Marico's AI assistant writes here when your stock may be running low. You can also write first, for example “Parachute 200 ml ke 10 bhej do”.")));
    }
    mount(log, rows);
    if (forceBottom || nearBottom) log.scrollTop = log.scrollHeight;
    this.renderStatus();
  }

  /**
   * One chat bubble.
   *
   * Args:
   *   m: Message.
   *   first: First bubble of a group from the same sender (shows the sender label).
   * Returns:
   *   Element.
   */
  bubble(m, first) {
    const mine = m.from === "retailer";
    return h("div.bubble", { class: `${mine ? "from-me" : "from-agent"}${first ? " is-first" : ""}` },
      first && !mine ? h("span.bubble-who", null, "Marico AI") : null,
      h("p.bubble-text", { lang: langInfo(m.language).tag || null }, m.text),
      h("span.bubble-meta", null, h("time", { datetime: m.at || null }, fmtWhen(m.at, false))));
  }

  /** The header status chip (active conversation / closed / opted out). */
  renderStatus() {
    if (!this.dom) return;
    const t = this.thread;
    const tone = this.doNotCall ? chip("dnc", "Opted out", { icon: "shield" })
      : t && t.status === "active" ? chip("live", "Active", { dot: true })
        : t ? chip("", "Closed") : null;
    mount(this.dom.status, tone);
  }

  /** Enable or disable the composer and show the notice line (opt-out, errors). */
  renderCompose() {
    const dom = this.dom;
    if (!dom) return;
    const blocked = this.doNotCall;
    dom.input.disabled = blocked || !this.url();
    dom.sendBtn.disabled = blocked || this.sending || !this.url();
    mount(dom.sendBtn, this.sending ? h("span.spinner", { "aria-hidden": "true" }) : icon("send"));
    const text = blocked ? "This shop has opted out of messages from Marico, so the assistant will not write again."
      : !this.url() ? "Connecting to Marico…" : this.notice || "";
    dom.notice.textContent = text;
    dom.notice.classList.toggle("hidden", !text);
    dom.notice.classList.toggle("is-warn", Boolean(text) && !blocked && text !== "Connecting to Marico…");
    dom.compose.classList.toggle("hidden", blocked);
  }
}
