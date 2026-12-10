/**
 * Browser audio for the retailer phone: one AudioContext, microphone capture, agent speech playback, the
 * ringtone and the screen wake lock.
 *
 * What this module owns:
 * - AudioEngine: the single AudioContext, created and resumed inside a user tap (autoplay rules on iOS/Android).
 * - MicCapture: getUserMedia (echo cancellation, noise suppression, auto gain, mono) -> AudioWorklet
 *   (pcm-worklet.js: low-pass + decimation) -> 20 ms PCM16 LE frames at 16 kHz -> onFrame(ArrayBuffer); each
 *   frame's loudness also goes to addLevelListener() listeners (the player's talk-over detector).
 * - PcmPlayer: PCM16 LE 24 kHz chunks -> AudioBuffers scheduled back to back after a small jitter buffer;
 *   interrupt() stops every scheduled source at once (barge-in). Given the MicCapture, it also lowers the agent's
 *   volume within ~0.2 s when the retailer talks over it (TalkOverDetector) and restores it when the server does not
 *   confirm an interruption (a "haan", noise): the retailer hears the agent yield at once, while the server alone
 *   decides whether the agent really stops.
 * - Ringtone: a looping call sound (phone ringtone with vibration, console ringback) played by a media element
 *   with a WebAudio fallback; WakeLock: keeps the screen on while waiting for a call.
 * What it must never do: touch the page's DOM tree or open sockets (retailer.js wires sockets and screens); the only
 * network reads are the worklet module and the sound files, both static assets.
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
    /** Extra listeners for the raw frame level (the player's talk-over detector); see addLevelListener(). */
    this.levelListeners = new Set();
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
      for (const listener of this.levelListeners) listener(level || 0, this.muted);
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

  /**
   * Receive every 20 ms frame's raw loudness (after the browser's echo canceller and noise suppressor).
   *
   * Args:
   *   listener: Function (level RMS 0..1, muted boolean), called on the main thread 50 times a second.
   * Returns:
   *   A function that removes the listener.
   */
  addLevelListener(listener) {
    this.levelListeners.add(listener);
    return () => this.levelListeners.delete(listener);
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

// ------------------------------------------------------------------------------------- talk-over detection
// The retailer talking over the agent is detected on the phone from the microphone's loudness, frame by frame
// (20 ms), while the agent's audio plays. It only lowers the agent's volume; the server decides a real stop.
//
// Decision: a loudness detector with an adaptive noise floor and an echo gate, over a neural VAD in the browser,
// because it needs no model download, runs in microseconds on any phone, and its only job is a reversible volume
// dip; telling a backchannel from a request needs words, which only the server's speech-to-text has.

/** Quietest frame RMS that can count as speech (about -36 dBFS; phone speech after auto gain is -30 to -15 dBFS). */
export const MIN_SPEECH_RMS = 0.015;
/** Speech must also be this many times louder than the background noise floor (about +10 dB). */
export const NOISE_SNR = 3.2;
/** Starting noise floor, and how fast it follows the background: fast down (a quiet moment), slow up (~5 s). */
const INITIAL_FLOOR = 0.003;
const FLOOR_FALL = 0.3;
const FLOOR_RISE = 0.004;
/**
 * Echo gate: speech must be this many times louder than the agent's own voice leaking back (coupling x playback).
 *
 * Decision: gate on the playback level, over trusting the browser's echo canceller alone, because on a loudspeaker
 * (speakerphone, laptop speakers) some echo survives it and would otherwise duck the agent on its own words.
 */
export const ECHO_MARGIN = 2.0;
/**
 * How much of the agent's playback is assumed to leak into the microphone before it has been measured, its cap,
 * and how fast the estimate follows: up quickly (~0.4 s), down slowly (~2 s), so it sits near the echo's peaks.
 */
const INITIAL_COUPLING = 0.15;
const COUPLING_MAX = 0.6;
const COUPLING_ATTACK = 0.05;
const COUPLING_RELEASE = 0.01;
/** Playback quieter than this (RMS) teaches the echo estimate nothing. */
const COUPLING_MIN_REF = 0.01;
/**
 * The background (noise floor, echo) is learned from frames below the threshold while at most this many of the last
 * ONSET_WINDOW frames were above it, and never during a duck.
 *
 * Decision: tolerate two loud frames, over learning only from fully quiet windows, because strong echo that crosses
 * the starting threshold now and then must still be learned, or the estimate would never rise to meet it; speech
 * runs well past two frames, so the retailer's own voice is not learned as echo.
 */
const LEARN_MAX_LOUD_FRAMES = 2;
/** The playback reference is the loudest agent audio of this many recent seconds (output and acoustic delay). */
export const ECHO_REF_WINDOW_S = 0.35;
/**
 * Onset: at least ONSET_FRAMES speech frames among the last ONSET_WINDOW (>= 160 ms of the last 200 ms).
 *
 * Decision: 160 ms, over a single loud frame, because clicks, a cough or a dropped object last well under that,
 * while it still lets the agent yield about 0.2 s after the retailer starts, before the server can know any words.
 */
export const ONSET_FRAMES = 8;
export const ONSET_WINDOW = 10;
/** The ducked volume (about -15 dB): heard as the agent pausing to listen, yet still intelligible if it was a "haan". */
export const DUCK_GAIN = 0.18;
/** Ramp into the duck (short, but long enough to avoid a click). */
export const DUCK_RAMP_S = 0.04;
/**
 * With no interrupt from the server this long after the duck, the volume comes back once the retailer is quiet.
 *
 * Decision: 1.2 s, because the server stops the agent ~0.6-1.0 s after the retailer starts when the words are a
 * request; a backchannel ("haan ji", ~0.5 s) gets no interrupt, so the agent is back at full volume soon after it.
 */
export const DUCK_HOLD_MS = 1200;
/** "Quiet" for the restore: no speech frame for this long. */
export const RELEASE_QUIET_MS = 250;
/** The volume always comes back after this long without an interrupt (steady noise, a long backchannel). */
export const MAX_DUCK_MS = 3000;
/** After a restore, the detector waits for this much quiet before it can duck again (no pumping on steady noise). */
export const REARM_QUIET_MS = 400;
/** Ramp back to full volume. */
export const RESTORE_RAMP_S = 0.25;

/**
 * Decides, frame by frame, whether the retailer is talking over the agent: pure logic, no audio APIs.
 *
 * Feed it one microphone frame at a time with update(); it answers "duck" when the retailer starts talking over the
 * playing agent, "restore" when the volume should come back, and null otherwise. The player resets it when the
 * server interrupts the agent or the agent's audio ends.
 */
export class TalkOverDetector {
  /** Start with the default noise floor and echo estimate. */
  constructor() {
    this.floor = INITIAL_FLOOR;
    this.coupling = INITIAL_COUPLING;
    this.recent = [];
    this.ducked = false;
    this.duckedAt = 0;
    this.lastSpeechAt = -Infinity;
    this.armed = true;
  }

  /**
   * The loudness a frame must exceed to count as the retailer's speech.
   *
   * Args:
   *   ref: The agent's recent playback RMS (0 when silent).
   * Returns:
   *   RMS threshold.
   */
  threshold(ref) {
    return Math.max(MIN_SPEECH_RMS, this.floor * NOISE_SNR, this.coupling * ref * ECHO_MARGIN);
  }

  /**
   * Take one microphone frame.
   *
   * Args:
   *   level: The frame's RMS (0..1; 0 when muted).
   *   ref: The agent's recent playback RMS as heard (after any duck).
   *   playing: Whether the agent's audio is playing.
   *   nowMs: Monotonic time of the frame in milliseconds.
   * Returns:
   *   "duck", "restore" or null.
   */
  update(level, ref, playing, nowMs) {
    const speech = level > this.threshold(ref);
    this.recent.push(speech);
    if (this.recent.length > ONSET_WINDOW) this.recent.shift();
    const speechFrames = this.recent.reduce((n, s) => n + (s ? 1 : 0), 0);
    if (speech) this.lastSpeechAt = nowMs;
    if (!speech && !this.ducked && speechFrames <= LEARN_MAX_LOUD_FRAMES) this.learn(level, ref, playing);
    if (!playing) return this.endSpurt() ? "restore" : null;
    if (!this.ducked) {
      if (!this.armed) {
        if (nowMs - this.lastSpeechAt < REARM_QUIET_MS) return null;
        this.armed = true;
      }
      if (speechFrames < ONSET_FRAMES) return null;
      this.ducked = true;
      this.duckedAt = nowMs;
      return "duck";
    }
    const held = nowMs - this.duckedAt;
    if (held >= MAX_DUCK_MS || (held >= DUCK_HOLD_MS && nowMs - this.lastSpeechAt >= RELEASE_QUIET_MS)) {
      this.ducked = false;
      this.armed = false;
      return "restore";
    }
    return null;
  }

  /**
   * Learn the background from a quiet frame (see LEARN_MAX_LOUD_FRAMES): the noise floor and, while the agent
   * plays, the echo.
   *
   * Args:
   *   level: The frame's RMS.
   *   ref: The agent's recent playback RMS.
   *   playing: Whether the agent's audio is playing.
   */
  learn(level, ref, playing) {
    this.floor += (level - this.floor) * (level < this.floor ? FLOOR_FALL : FLOOR_RISE);
    if (playing && ref >= COUPLING_MIN_REF) {
      const ratio = Math.min(COUPLING_MAX, level / ref);
      this.coupling += (ratio - this.coupling) * (ratio > this.coupling ? COUPLING_ATTACK : COUPLING_RELEASE);
    }
  }

  /**
   * The agent stopped (its line ended or the server interrupted it): forget the duck and the onset frames.
   *
   * Returns:
   *   True when a duck was in progress.
   */
  endSpurt() {
    const was = this.ducked;
    this.ducked = false;
    this.recent = [];
    return was;
  }
}

/** Plays the agent's PCM16 LE audio chunks gaplessly, with instant flush on barge-in. */
export class PcmPlayer {
  /**
   * Create the player and its output chain (gain -> analyser -> speakers).
   *
   * Args:
   *   engine: AudioEngine (already unlocked).
   *   opts: {sampleRate (default 24000), jitterS (initial buffer, default 0.06), onSpeaking(bool),
   *          mic (MicCapture: enables talk-over ducking), onDuck(bool), now (ms clock, default performance.now)}.
   */
  constructor(engine, opts = {}) {
    this.ctx = engine.ctx || engine.unlock();
    this.rate = opts.sampleRate || 24000;
    // Decision: a 60 ms jitter buffer at the start of each talk spurt, over scheduling at once, so network
    // jitter between the first chunks does not produce audible gaps; later chunks queue back to back.
    this.jitter = opts.jitterS ?? 0.06;
    this.onSpeaking = opts.onSpeaking || null;
    this.onDuck = opts.onDuck || null;
    this.now = opts.now || (() => performance.now());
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
    // Talk-over ducking: what was scheduled ({start, end, rms} per chunk, the echo reference) and the gain aimed at.
    this.playLog = [];
    this.gainTarget = 1;
    this.detector = null;
    this.unlistenMic = null;
    if (opts.mic && typeof opts.mic.addLevelListener === "function") {
      this.detector = new TalkOverDetector();
      this.unlistenMic = opts.mic.addLevelListener((level, muted) => this._onMicLevel(level, muted));
    }
  }

  /** True while the agent's volume is lowered because the retailer is talking over it. */
  get ducked() {
    return this.gainTarget < 1;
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
    let sumSq = 0;
    for (let i = 0; i < n; i += 1) {
      f32[i] = view.getInt16(i * 2, true) / 32768;
      sumSq += f32[i] * f32[i];
    }
    const buffer = this.ctx.createBuffer(1, n, this.rate);
    buffer.copyToChannel(f32, 0);
    const src = this.ctx.createBufferSource();
    src.buffer = buffer;
    src.connect(this.gain);
    const now = this.ctx.currentTime;
    if (this.nextTime < now + 0.005) this.nextTime = now + this.jitter; // the queue ran dry: re-buffer a little
    src.start(this.nextTime);
    if (this.detector) {
      this.playLog.push({ start: this.nextTime, end: this.nextTime + buffer.duration, rms: Math.sqrt(sumSq / n) });
    }
    this.nextTime += buffer.duration;
    this.sources.add(src);
    src.onended = () => {
      this.sources.delete(src);
      if (!this.sources.size) this._setSpeaking(false);
    };
    this._setSpeaking(true);
  }

  /**
   * Barge-in: stop everything scheduled and reset the queue immediately (the server's {"type": "interrupt"}).
   *
   * A talk-over duck in progress ends here too: the volume is reset to full at once (nothing is playing any more),
   * so the agent's next reply starts at normal volume.
   */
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
    this.playLog = [];
    this._setSpeaking(false);
  }

  /**
   * One microphone frame's loudness: feed the talk-over detector and duck or restore the agent's volume.
   *
   * Args:
   *   level: Frame RMS from the capture worklet.
   *   muted: Whether the retailer muted the microphone (a muted retailer cannot be talking over the agent).
   */
  _onMicLevel(level, muted) {
    const t = this.ctx.currentTime;
    const playing = this.speaking && this.nextTime > t;
    const action = this.detector.update(muted ? 0 : level, playing ? this._refLevel(t) : 0, playing, this.now());
    if (action === "duck") this._duckTo(DUCK_GAIN, DUCK_RAMP_S);
    else if (action === "restore") this._duckTo(1, RESTORE_RAMP_S);
  }

  /**
   * The agent's playback level as the microphone may hear it: the loudest chunk of the last ECHO_REF_WINDOW_S
   * seconds, times the current volume.
   *
   * Args:
   *   t: AudioContext time now.
   * Returns:
   *   RMS 0..1.
   */
  _refLevel(t) {
    const from = t - ECHO_REF_WINDOW_S;
    while (this.playLog.length && this.playLog[0].end < from) this.playLog.shift();
    let peak = 0;
    for (const chunk of this.playLog) {
      if (chunk.start > t) break; // scheduled, not yet audible
      if (chunk.rms > peak) peak = chunk.rms;
    }
    return peak * this.gainTarget;
  }

  /**
   * Ramp the agent's volume to a target (a talk-over duck or its restore) and announce the change.
   *
   * Args:
   *   target: Gain (DUCK_GAIN or 1).
   *   seconds: Ramp length (0 = at once).
   */
  _duckTo(target, seconds) {
    if (this.gainTarget === target) return;
    const from = this.gainTarget;
    this.gainTarget = target;
    const param = this.gain.gain;
    const t = this.ctx.currentTime;
    try {
      param.cancelScheduledValues(t);
      // Decision: start the ramp from the last target we set, over reading param.value, because older Safari reports
      // the value set before the automation; the ramps never overlap (a new duck needs REARM_QUIET_MS of quiet).
      param.setValueAtTime(from, t);
      if (seconds > 0) param.linearRampToValueAtTime(target, t + seconds);
      else param.setValueAtTime(target, t);
    } catch {
      param.value = target; // an engine without automation: jump instead of ramping
    }
    if (this.onDuck) this.onDuck(target < 1);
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
    if (!on && this.detector) {
      // The agent's audio ended (its line finished or the server interrupted it): no duck outlives it.
      this.detector.endSpurt();
      this._duckTo(1, 0);
    }
    if (this.speaking === on) return;
    this.speaking = on;
    if (this.onSpeaking) this.onSpeaking(on);
  }

  /** Stop playback and disconnect. */
  close() {
    this.interrupt();
    if (this.unlistenMic) this.unlistenMic();
    this.unlistenMic = null;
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

/** The retailer phone's incoming-call ringtone (synthesised by scripts/build_ringtones.py; 3.2 s loop). */
export const RINGTONE_URL = new URL("./sounds/ringtone.wav", import.meta.url).href;
/** The console's ringback while the retailer's phone rings (soft two-note chime; 3.0 s loop). */
export const RINGBACK_URL = new URL("./sounds/ringback.wav", import.meta.url).href;
/** Vibration pattern per ringtone loop (ms on/off), repeated every VIBRATE_EVERY_MS. */
const VIBRATE_PATTERN = [350, 180, 350];
const VIBRATE_EVERY_MS = 3200;

/**
 * A looping call sound (ringtone on the phone, ringback on the console), with optional vibration.
 *
 * Playback: an HTMLAudioElement first, and a WebAudio buffer from the page's unlocked AudioContext as the fallback.
 * Mobile browsers play media only after a tap, so prime() must be called inside a tap (Join, Accept, Call); after
 * that, start() works without a new gesture. When both paths are refused, onBlocked() lets the page ask for a tap.
 *
 * Decision: a media element over WebAudio oscillators, because a media element plays through the device's media
 * channel at full volume (iOS mutes WebAudio when the ring/silent switch is on until the microphone is in use),
 * and a recorded file can carry a pleasant, bright timbre that small phone speakers reproduce.
 */
export class Ringtone {
  /**
   * Create the sound.
   *
   * Args:
   *   engine: AudioEngine for the WebAudio fallback, or null (console: media element only).
   *   opts: {src (URL, default RINGTONE_URL), volume (0..1, default 1), vibrate (default true)}.
   */
  constructor(engine, opts = {}) {
    this.engine = engine;
    this.src = opts.src || RINGTONE_URL;
    this.volume = opts.volume === undefined ? 1 : opts.volume;
    this.vibrate = opts.vibrate !== false;
    this.el = null;
    this.primed = false;
    this.ringing = false;
    this.buffer = null;
    this.bufferLoading = null;
    this.source = null;
    this.vibeTimer = null;
    this.stopTimer = null;
    /** Called when the browser refused to play (no tap yet); the page can ask for a tap and call retry(). */
    this.onBlocked = null;
  }

  /**
   * The (lazily created) looping media element.
   *
   * Returns:
   *   HTMLAudioElement.
   */
  element() {
    if (!this.el) {
      const el = new Audio();
      el.src = this.src;
      el.loop = true;
      el.preload = "auto";
      el.volume = this.volume;
      el.setAttribute("playsinline", "");
      this.el = el;
    }
    return this.el;
  }

  /**
   * Unlock playback for later. Call synchronously inside a tap/click handler (idempotent).
   *
   * Plays the element muted for an instant and pauses it again (the standard iOS unlock), and decodes the
   * WebAudio fallback buffer when the page's AudioContext exists.
   */
  prime() {
    this.loadBuffer();
    if (this.primed) return;
    const el = this.element();
    el.muted = true;
    const settle = () => {
      if (!this.ringing) {
        el.pause();
        el.currentTime = 0;
      }
      el.muted = false;
    };
    try {
      const p = el.play();
      if (p && typeof p.then === "function") {
        p.then(() => {
          this.primed = true;
          settle();
        }).catch(() => {
          el.muted = false;
        });
      } else {
        this.primed = true;
        settle();
      }
    } catch {
      el.muted = false;
    }
  }

  /** Fetch and decode the sound into an AudioBuffer for the WebAudio fallback (once, when a context exists). */
  loadBuffer() {
    const ctx = this.engine && this.engine.ctx;
    if (!ctx || this.buffer || this.bufferLoading) return;
    this.bufferLoading = fetch(this.src)
      .then((r) => r.arrayBuffer())
      .then((data) => new Promise((resolve, reject) => ctx.decodeAudioData(data, resolve, reject)))
      .then((buf) => {
        this.buffer = buf;
      })
      .catch(() => {
        this.bufferLoading = null;
      });
  }

  /**
   * Start the looping sound (and vibration) until stop().
   *
   * Args:
   *   maxSeconds: Optional limit (used by "Play ringtone" tests); stops by itself after it.
   */
  start(maxSeconds = 0) {
    if (this.ringing) return;
    this.ringing = true;
    const el = this.element();
    el.muted = false;
    el.volume = this.volume;
    try {
      el.currentTime = 0;
    } catch {
      // not seekable yet (still loading): it starts from the beginning anyway
    }
    let p = null;
    try {
      p = el.play();
    } catch (err) {
      p = Promise.reject(err);
    }
    if (p && typeof p.catch === "function") {
      p.catch(() => {
        if (this.ringing && !this.playBuffer() && this.onBlocked) this.onBlocked();
      });
    }
    if (this.vibrate && canVibrate()) {
      navigator.vibrate(VIBRATE_PATTERN);
      this.vibeTimer = setInterval(() => {
        if (canVibrate()) navigator.vibrate(VIBRATE_PATTERN);
      }, VIBRATE_EVERY_MS);
    }
    if (maxSeconds > 0) this.stopTimer = setTimeout(() => this.stop(), maxSeconds * 1000);
  }

  /**
   * The WebAudio fallback: loop the decoded buffer through the page's running AudioContext.
   *
   * Returns:
   *   True when it started.
   */
  playBuffer() {
    const ctx = this.engine && this.engine.ctx;
    if (!ctx || ctx.state !== "running" || !this.buffer) return false;
    const src = ctx.createBufferSource();
    const gain = ctx.createGain();
    gain.gain.value = this.volume;
    src.buffer = this.buffer;
    src.loop = true;
    src.connect(gain).connect(ctx.destination);
    src.start();
    this.source = { src, gain };
    return true;
  }

  /** Try again after the page got a tap (call inside the tap handler while ringing). */
  retry() {
    if (!this.ringing) return;
    this.prime();
    const el = this.element();
    el.muted = false;
    el.play().catch(() => this.playBuffer());
  }

  /** Stop now: pause and rewind the element, stop the fallback source and the vibration. */
  stop() {
    this.ringing = false;
    clearInterval(this.vibeTimer);
    clearTimeout(this.stopTimer);
    this.vibeTimer = null;
    this.stopTimer = null;
    if (this.el) {
      this.el.pause();
      try {
        this.el.currentTime = 0;
      } catch {
        // not seekable yet
      }
    }
    if (this.source) {
      try {
        this.source.src.stop();
        this.source.gain.disconnect();
      } catch {
        // already stopped
      }
      this.source = null;
    }
    if (this.vibrate && canVibrate()) navigator.vibrate(0);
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
