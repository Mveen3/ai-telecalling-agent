/**
 * Browser audio for the retailer phone: one AudioContext, microphone capture, agent speech playback, the
 * ringtone and the screen wake lock.
 *
 * What this module owns:
 * - AudioEngine: the single AudioContext, created and resumed inside a user tap (autoplay rules on iOS/Android).
 * - MicCapture: getUserMedia (echo cancellation, noise suppression, auto gain, mono) -> AudioWorklet
 *   (pcm-worklet.js: low-pass + decimation) -> 20 ms PCM16 LE frames at 16 kHz -> onFrame(ArrayBuffer).
 * - PcmPlayer: PCM16 LE 24 kHz chunks -> AudioBuffers scheduled back to back after a small jitter buffer;
 *   interrupt() stops every scheduled source at once (barge-in).
 * - Ringtone: a WebAudio double ring with vibration; WakeLock: keeps the screen on while waiting for a call.
 * What it must never do: touch the DOM or the network (retailer.js wires sockets and screens).
 *
 * Decision: raw PCM over WebSocket with WebAudio scheduling, over MediaRecorder/Opus or WebRTC, because Cloud Run
 * takes no inbound UDP and the speech services take PCM directly, so no codec runs and audio plays from chunk one.
 */

/** URL of the capture worklet (served next to this module). */
const WORKLET_URL = new URL("./pcm-worklet.js", import.meta.url).href;

/** Owns the page's single AudioContext. */
export class AudioEngine {
  /** Create the engine (the context itself is created lazily, inside a user gesture). */
  constructor() {
    this.ctx = null;
    this.workletReady = null;
  }

  /**
   * Create (once) and resume the AudioContext. Call synchronously inside a click/tap handler.
   *
   * Returns:
   *   The AudioContext, or null when Web Audio is unavailable.
   */
  unlock() {
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (!Ctx) return null;
    // Without any tap on the page the browser keeps a new context suspended (autoplay rules); wait for a tap.
    if (!this.ctx && navigator.userActivation && !navigator.userActivation.hasBeenActive) return null;
    if (!this.ctx) {
      // Decision: the device's native rate (no sampleRate option), so playback keeps the agent's full 24 kHz
      // band; the worklet resamples the microphone to 16 kHz.
      this.ctx = new Ctx({ latencyHint: "interactive" });
    }
    if (this.ctx.state === "suspended") this.ctx.resume().catch(() => {});
    return this.ctx;
  }

  /**
   * Load the capture worklet into the context (once).
   *
   * Returns:
   *   A promise resolved when the "pcm-capture" processor is registered.
   */
  loadWorklet() {
    if (!this.ctx || !this.ctx.audioWorklet) {
      return Promise.reject(new Error("This browser cannot process microphone audio (no AudioWorklet)."));
    }
    if (!this.workletReady) this.workletReady = this.ctx.audioWorklet.addModule(WORKLET_URL);
    return this.workletReady;
  }
}

/**
 * Turn a getUserMedia failure into a sentence a retailer can act on.
 *
 * Args:
 *   err: The DOMException or Error.
 * Returns:
 *   Message text.
 */
export function micErrorMessage(err) {
  const name = err && err.name;
  if (!window.isSecureContext) return "The microphone works only on a secure (https) page.";
  if (name === "NotAllowedError" || name === "SecurityError") {
    return "Microphone access is blocked. Allow the microphone for this site in the browser settings, then try again.";
  }
  if (name === "NotFoundError" || name === "OverconstrainedError") return "No microphone was found on this device.";
  if (name === "NotReadableError") return "Another app is using the microphone. Close it and try again.";
  return (err && err.message) || "The microphone could not be started.";
}

/** Microphone -> 16 kHz PCM16 LE frames (20 ms) via the capture worklet. */
export class MicCapture {
  /**
   * Configure capture (call start() to open the microphone).
   *
   * Args:
   *   engine: AudioEngine (already unlocked).
   *   opts: {onFrame(ArrayBuffer), onLevel(0..1)}.
   */
  constructor(engine, opts = {}) {
    this.engine = engine;
    this.onFrame = opts.onFrame || null;
    this.onLevel = opts.onLevel || null;
    this.muted = false;
    this.stream = null;
    this.node = null;
    this.source = null;
    this.sink = null;
    // Bumped by stop(): a start() still waiting for the microphone (permission prompt open) sees the change and
    // gives up instead of opening a microphone that nothing would ever close.
    this.generation = 0;
  }

  /**
   * Ask for the microphone and start producing frames.
   *
   * Returns:
   *   A promise resolved once frames flow.
   * Raises:
   *   Error/DOMException when the microphone is unavailable or blocked (see micErrorMessage); an "AbortError"
   *   DOMException when stop() was called before the microphone was ready (the call ended meanwhile).
   */
  async start() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      throw new Error(window.isSecureContext ? "This browser cannot use the microphone." : "The microphone works only on a secure (https) page.");
    }
    const ctx = this.engine.ctx || this.engine.unlock();
    if (!ctx) throw new Error("This browser cannot play or record audio.");
    const generation = ++this.generation;
    // The error thrown when the call ended while the microphone was still starting.
    const aborted = () => new DOMException("The call ended before the microphone started.", "AbortError");
    // Decision: let the browser's echo canceller, noise suppressor and auto gain run (a phone speaker plays the
    // agent while the mic is open), over raw capture plus our own DSP.
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
    });
    if (generation !== this.generation) {
      // Decision: release a stream that arrives after stop() (hung up during the permission prompt), over keeping it,
      // because stop() already ran and the browser would show the microphone as recording until the page closes.
      for (const t of stream.getTracks()) t.stop();
      throw aborted();
    }
    this.stream = stream;
    await this.engine.loadWorklet();
    if (generation !== this.generation) throw aborted(); // stop() during the worklet load already released it
    this.source = ctx.createMediaStreamSource(this.stream);
    this.node = new AudioWorkletNode(ctx, "pcm-capture", {
      numberOfInputs: 1, numberOfOutputs: 1, outputChannelCount: [1], channelCount: 1, channelCountMode: "explicit",
      processorOptions: { targetRate: 16000, frameMs: 20 },
    });
    this.node.port.onmessage = (e) => {
      const { pcm, level } = e.data || {};
      if (this.onLevel) this.onLevel(this.muted ? 0 : Math.min(1, Math.sqrt(level || 0) * 1.8));
      if (!this.muted && this.onFrame && pcm) this.onFrame(pcm);
    };
    // A silent sink keeps the worklet pulled by the audio graph in every browser (a node with no path to the
    // destination may never be processed).
    this.sink = ctx.createGain();
    this.sink.gain.value = 0;
    this.source.connect(this.node);
    this.node.connect(this.sink);
    this.sink.connect(ctx.destination);
  }

  /**
   * Mute or unmute: muted frames are not sent and the track is disabled.
   *
   * Args:
   *   muted: True to mute.
   */
  setMuted(muted) {
    this.muted = Boolean(muted);
    if (this.stream) for (const t of this.stream.getAudioTracks()) t.enabled = !this.muted;
  }

  /** Stop capture and release the microphone (also cancels a start() still waiting for the permission). */
  stop() {
    this.generation += 1;
    try {
      if (this.node) {
        this.node.port.onmessage = null;
        this.node.disconnect();
      }
      if (this.source) this.source.disconnect();
      if (this.sink) this.sink.disconnect();
    } catch {
      // already disconnected
    }
    if (this.stream) for (const t of this.stream.getTracks()) t.stop();
    this.stream = null;
    this.node = null;
    this.source = null;
    this.sink = null;
  }
}

/** Plays the agent's PCM16 LE audio chunks gaplessly, with instant flush on barge-in. */
export class PcmPlayer {
  /**
   * Create the player and its output chain (gain -> analyser -> speakers).
   *
   * Args:
   *   engine: AudioEngine (already unlocked).
   *   opts: {sampleRate (default 24000), jitterS (initial buffer, default 0.06), onSpeaking(bool)}.
   */
  constructor(engine, opts = {}) {
    this.ctx = engine.ctx || engine.unlock();
    this.rate = opts.sampleRate || 24000;
    // Decision: a 60 ms jitter buffer at the start of each talk spurt, over scheduling at once, so network
    // jitter between the first chunks does not produce audible gaps; later chunks queue back to back.
    this.jitter = opts.jitterS ?? 0.06;
    this.onSpeaking = opts.onSpeaking || null;
    this.sources = new Set();
    this.nextTime = 0;
    this.leftover = null;
    this.speaking = false;
    this.gain = this.ctx.createGain();
    this.analyser = this.ctx.createAnalyser();
    this.analyser.fftSize = 512;
    this.samples = new Float32Array(this.analyser.fftSize);
    this.gain.connect(this.analyser);
    this.analyser.connect(this.ctx.destination);
  }

  /**
   * Queue one binary chunk of PCM16 LE mono audio.
   *
   * Args:
   *   data: ArrayBuffer (any length; an odd trailing byte is kept for the next chunk).
   */
  enqueue(data) {
    let bytes = new Uint8Array(data);
    if (this.leftover) {
      const merged = new Uint8Array(this.leftover.length + bytes.length);
      merged.set(this.leftover, 0);
      merged.set(bytes, this.leftover.length);
      bytes = merged;
      this.leftover = null;
    }
    if (bytes.length % 2) {
      this.leftover = bytes.slice(bytes.length - 1);
      bytes = bytes.slice(0, bytes.length - 1);
    }
    const n = bytes.length / 2;
    if (!n) return;
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.length);
    const f32 = new Float32Array(n);
    for (let i = 0; i < n; i += 1) f32[i] = view.getInt16(i * 2, true) / 32768;
    const buffer = this.ctx.createBuffer(1, n, this.rate);
    buffer.copyToChannel(f32, 0);
    const src = this.ctx.createBufferSource();
    src.buffer = buffer;
    src.connect(this.gain);
    const now = this.ctx.currentTime;
    if (this.nextTime < now + 0.005) this.nextTime = now + this.jitter; // the queue ran dry: re-buffer a little
    src.start(this.nextTime);
    this.nextTime += buffer.duration;
    this.sources.add(src);
    src.onended = () => {
      this.sources.delete(src);
      if (!this.sources.size) this._setSpeaking(false);
    };
    this._setSpeaking(true);
  }

  /** Barge-in: stop everything scheduled and reset the queue immediately. */
  interrupt() {
    for (const src of this.sources) {
      src.onended = null;
      try {
        src.stop();
      } catch {
        // The source had not started or had already stopped: nothing to stop.
      }
    }
    this.sources.clear();
    this.nextTime = 0;
    this.leftover = null;
    this._setSpeaking(false);
  }

  /**
   * Current output loudness for the speaking indicator.
   *
   * Returns:
   *   0..1.
   */
  level() {
    if (!this.speaking) return 0;
    this.analyser.getFloatTimeDomainData(this.samples);
    let sum = 0;
    for (const s of this.samples) sum += s * s;
    return Math.min(1, Math.sqrt(sum / this.samples.length) * 4);
  }

  /**
   * Update and announce the speaking state.
   *
   * Args:
   *   on: Whether audio is playing.
   */
  _setSpeaking(on) {
    if (this.speaking === on) return;
    this.speaking = on;
    if (this.onSpeaking) this.onSpeaking(on);
  }

  /** Stop playback and disconnect. */
  close() {
    this.interrupt();
    try {
      this.gain.disconnect();
      this.analyser.disconnect();
    } catch {
      // already disconnected
    }
  }
}

/**
 * True when vibration is available and allowed (browsers block it until the visitor has tapped the page).
 *
 * Returns:
 *   Boolean.
 */
function canVibrate() {
  return Boolean(navigator.vibrate) && (!navigator.userActivation || navigator.userActivation.hasBeenActive);
}

/** A WebAudio ringtone (Indian-style double ring, 400 + 450 Hz) with vibration. */
export class Ringtone {
  /**
   * Create the ringtone.
   *
   * Args:
   *   engine: AudioEngine (unlocked in the Join tap so it can sound without a new gesture).
   */
  constructor(engine) {
    this.engine = engine;
    this.timer = null;
    this.gains = [];
  }

  /** Start ringing (every 3 s) until stop(). */
  start() {
    if (this.timer) return;
    // One double ring plus a vibration pulse; repeated by the interval below.
    const ring = () => {
      const ctx = this.engine.ctx;
      if (ctx && ctx.state === "running") {
        const t0 = ctx.currentTime + 0.02;
        for (const [on, off] of [[0, 0.4], [0.6, 1.0]]) {
          const g = ctx.createGain();
          g.gain.setValueAtTime(0, t0 + on);
          g.gain.linearRampToValueAtTime(0.16, t0 + on + 0.03);
          g.gain.setValueAtTime(0.16, t0 + off - 0.04);
          g.gain.linearRampToValueAtTime(0, t0 + off);
          g.connect(ctx.destination);
          this.gains.push(g);
          for (const f of [400, 450]) {
            const o = ctx.createOscillator();
            o.type = "sine";
            o.frequency.value = f;
            o.connect(g);
            o.start(t0 + on);
            o.stop(t0 + off + 0.02);
          }
        }
        if (this.gains.length > 8) this.gains.splice(0, this.gains.length - 8);
      }
      if (canVibrate()) navigator.vibrate([400, 200, 400]);
    };
    ring();
    this.timer = setInterval(ring, 3000);
  }

  /** Stop ringing now (scheduled tones are cut by disconnecting their gains). */
  stop() {
    clearInterval(this.timer);
    this.timer = null;
    for (const g of this.gains) {
      try {
        g.disconnect();
      } catch {
        // already gone
      }
    }
    this.gains = [];
    if (canVibrate()) navigator.vibrate(0);
  }
}

/** Keeps the screen awake while the phone waits for a call (re-acquired when the page becomes visible). */
export class WakeLock {
  /** Create the helper. */
  constructor() {
    this.lock = null;
    this.wanted = false;
    this.onChange = null;
    document.addEventListener("visibilitychange", () => {
      if (this.wanted && document.visibilityState === "visible" && !this.lock) this.acquire();
    });
  }

  /** True when the browser supports the Screen Wake Lock API. */
  get supported() {
    return Boolean(navigator.wakeLock && navigator.wakeLock.request);
  }

  /**
   * Request the lock (no-op when unsupported or denied).
   *
   * Returns:
   *   True when held.
   */
  async acquire() {
    this.wanted = true;
    if (!this.supported) return false;
    try {
      this.lock = await navigator.wakeLock.request("screen");
      this.lock.addEventListener("release", () => {
        this.lock = null;
        if (this.onChange) this.onChange(false);
      });
      if (this.onChange) this.onChange(true);
      return true;
    } catch {
      this.lock = null;
      if (this.onChange) this.onChange(false);
      return false;
    }
  }

  /** Release the lock and stop re-acquiring it. */
  release() {
    this.wanted = false;
    if (this.lock) this.lock.release().catch(() => {});
    this.lock = null;
  }
}
