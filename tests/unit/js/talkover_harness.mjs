// Node harness for talk-over ducking in ui/assets/audio.js (TalkOverDetector and PcmPlayer); run by
// tests/unit/test_ui_audio_js.py.
//
// Usage: node talkover_harness.mjs <file URI of audio.js> <scenario>
// Prints one JSON line with the scenario's measurements (see each scenario below).
//
// Detector scenarios feed synthetic 20 ms microphone frames: {level: frame RMS, ref: the agent's playback RMS,
// playing}. The levels are typical of a phone after the browser's echo canceller and auto gain: background noise
// ~0.003, residual echo a fraction of the playback level, the retailer's speech 0.03-0.1.
// Player scenarios run the real PcmPlayer on a stubbed AudioContext and a stubbed MicCapture.
//
// Decision: synthetic loudness sequences over recorded audio, because the detector sees only one RMS value per frame;
// sequences make each case (echo, a click, a backchannel, steady noise) explicit and deterministic.

const [audioUri, scenario] = process.argv.slice(2);
const { TalkOverDetector, PcmPlayer, DUCK_GAIN, ECHO_REF_WINDOW_S } = await import(audioUri);

const FRAME_MS = 20;

/**
 * A small deterministic random generator (LCG), so every run sees the same "random" envelope.
 *
 * Args:
 *   seed: Starting state.
 * Returns:
 *   A function returning numbers in [0, 1).
 */
function lcg(seed) {
  let s = seed >>> 0;
  return () => {
    s = (Math.imul(s, 1664525) + 1013904223) >>> 0;
    return s / 4294967296;
  };
}

/**
 * Run frames through a detector and collect its actions.
 *
 * The reference given to the detector is computed as PcmPlayer does: the loudest playback of the last
 * ECHO_REF_WINDOW_S seconds, scaled by the duck gain while ducked.
 *
 * Args:
 *   frames: [{level, ref, playing}] with ref the playback RMS of that frame.
 * Returns:
 *   [{action, ms}] with ms the frame time.
 */
function runDetector(frames) {
  const detector = new TalkOverDetector();
  const window = Math.round((ECHO_REF_WINDOW_S * 1000) / FRAME_MS);
  const events = [];
  let gain = 1;
  frames.forEach((f, i) => {
    const ms = i * FRAME_MS;
    const ref = Math.max(...frames.slice(Math.max(0, i - window + 1), i + 1).map((g) => g.ref));
    const action = detector.update(f.level, ref * gain, f.playing, ms);
    if (action) {
      events.push({ action, ms });
      gain = action === "duck" ? DUCK_GAIN : 1;
    }
  });
  return events;
}

/**
 * Frames of the agent playing with good echo cancellation: a syllable-like playback envelope, faint echo and noise.
 *
 * Args:
 *   seconds: Duration.
 *   rand: Random generator.
 *   echo: Echo as a share of the playback level (after the echo canceller).
 * Returns:
 *   Frames.
 */
function agentPlaying(seconds, rand, echo = 0.05) {
  const out = [];
  for (let i = 0; i < seconds * 50; i += 1) {
    const ref = 0.03 + 0.17 * rand();
    out.push({ level: 0.003 + echo * ref * rand(), ref, playing: true });
  }
  return out;
}

/**
 * Add the retailer's voice to frames from `start` for `count` frames.
 *
 * Args:
 *   frames: Frames to change in place.
 *   start: First frame index.
 *   count: Number of frames.
 *   rand: Random generator.
 *   low: Quietest speech RMS.
 *   high: Loudest speech RMS.
 */
function speak(frames, start, count, rand, low = 0.04, high = 0.09) {
  for (let i = start; i < start + count && i < frames.length; i += 1) {
    frames[i] = { ...frames[i], level: frames[i].level + low + (high - low) * rand() };
  }
}

/**
 * Frames of the agent playing on a loudspeaker whose echo survives the echo canceller, arriving 100 ms late.
 *
 * Args:
 *   seconds: Duration.
 *   rand: Random generator.
 *   share: Loudest echo as a share of the playback level.
 * Returns:
 *   Frames.
 */
function loudspeakerEcho(seconds, rand, share) {
  const refs = [];
  const frames = [];
  for (let i = 0; i < seconds * 50; i += 1) {
    const ref = 0.03 + 0.17 * rand();
    refs.push(ref);
    frames.push({ level: 0.003 + share * refs[Math.max(0, i - 5)] * (0.3 + 0.7 * rand()), ref, playing: true });
  }
  return frames;
}

/** Scenario results, keyed by name. */
const scenarios = {
  /** Speech over the playing agent: how long until the duck. */
  "speech-ducks-fast": () => {
    const rand = lcg(1);
    const frames = agentPlaying(4, rand);
    speak(frames, 100, 75, rand); // 1.5 s of speech starting at 2.0 s
    const events = runDetector(frames);
    const duck = events.find((e) => e.action === "duck");
    return { duckLatencyMs: duck ? duck.ms - 100 * FRAME_MS : null, events: events.length };
  },
  /** A quiet speaker (RMS 0.025-0.035) over the agent with good echo cancellation still ducks it. */
  "quiet-speaker-ducks": () => {
    const rand = lcg(2);
    const frames = agentPlaying(4, rand);
    speak(frames, 100, 50, rand, 0.025, 0.035);
    const duck = runDetector(frames).find((e) => e.action === "duck");
    return { duckLatencyMs: duck ? duck.ms - 100 * FRAME_MS : null };
  },
  /** Strong echo (a loudspeaker leaking up to 60% of the playback, 100 ms late) never ducks the agent. */
  "echo-never-ducks": () => {
    const frames = loudspeakerEcho(8, lcg(3), 0.6);
    return { ducks: runDetector(frames).filter((e) => e.action === "duck").length };
  },
  /** Over that strong echo, the retailer speaking close to the phone (RMS 0.12-0.2) still ducks the agent. */
  "speech-over-strong-echo-ducks": () => {
    const rand = lcg(8);
    const frames = loudspeakerEcho(8, rand, 0.3);
    speak(frames, 300, 50, rand, 0.12, 0.2);
    const duck = runDetector(frames).find((e) => e.action === "duck");
    return { duckLatencyMs: duck ? duck.ms - 300 * FRAME_MS : null };
  },
  /** A click (100 ms) and a cough (140 ms) are shorter than the onset: no duck. */
  "blip-no-duck": () => {
    const rand = lcg(4);
    const frames = agentPlaying(4, rand);
    speak(frames, 60, 5, rand, 0.2, 0.3);
    speak(frames, 120, 7, rand, 0.1, 0.2);
    return { ducks: runDetector(frames).filter((e) => e.action === "duck").length };
  },
  /** A backchannel (400 ms, no interrupt from the server): duck, then the volume comes back on its own. */
  "backchannel-restores": () => {
    const rand = lcg(5);
    const frames = agentPlaying(5, rand);
    speak(frames, 50, 20, rand);
    const events = runDetector(frames);
    const duck = events.find((e) => e.action === "duck");
    const restore = events.find((e) => e.action === "restore");
    return { duckLatencyMs: duck ? duck.ms - 50 * FRAME_MS : null,
      restoreAfterDuckMs: duck && restore ? restore.ms - duck.ms : null, actions: events.map((e) => e.action) };
  },
  /** Steady loud noise: one duck, a forced restore after the maximum, no pumping; after quiet, speech ducks again. */
  "steady-noise-bounded": () => {
    const rand = lcg(6);
    const frames = agentPlaying(9, rand);
    speak(frames, 50, 250, rand, 0.08, 0.09); // 5 s of noise from 1.0 s
    speak(frames, 350, 30, rand); // quiet from 6.0 s to 7.0 s, then 0.6 s of speech
    const events = runDetector(frames);
    const ducks = events.filter((e) => e.action === "duck");
    const restores = events.filter((e) => e.action === "restore");
    return { actions: events.map((e) => e.action),
      forcedRestoreAfterMs: ducks.length && restores.length ? restores[0].ms - ducks[0].ms : null,
      secondDuckAtMs: ducks.length > 1 ? ducks[1].ms : null };
  },
  /** The retailer speaking while the agent is silent is an ordinary turn: nothing to duck. */
  "not-playing-no-duck": () => {
    const rand = lcg(7);
    const frames = [];
    for (let i = 0; i < 200; i += 1) frames.push({ level: 0.003, ref: 0, playing: false });
    speak(frames, 50, 100, rand);
    return { events: runDetector(frames).length };
  },
};

// ---------------------------------------------------------------------------------------------- player scenarios
/** An AudioParam stub that records automation calls and jumps to each target. */
class Param {
  /**
   * Create the parameter.
   *
   * Args:
   *   value: Initial value.
   */
  constructor(value) {
    this.value = value;
    this.calls = [];
  }

  /**
   * Record a cancel.
   *
   * Args:
   *   t: Time.
   */
  cancelScheduledValues(t) {
    this.calls.push(["cancel", t]);
  }

  /**
   * Record and apply a set.
   *
   * Args:
   *   v: Value.
   *   t: Time.
   */
  setValueAtTime(v, t) {
    this.calls.push(["set", v, t]);
    this.value = v;
  }

  /**
   * Record and apply a ramp (the stub jumps to the target).
   *
   * Args:
   *   v: Target.
   *   t: End time.
   */
  linearRampToValueAtTime(v, t) {
    this.calls.push(["ramp", v, t]);
    this.value = v;
  }
}

/**
 * A stubbed AudioContext, MicCapture and PcmPlayer whose clock the scenario moves.
 *
 * Returns:
 *   {ctx, mic, player, sources, clock}.
 */
function makePlayer() {
  const sources = [];
  const clock = { ms: 0 };
  /**
   * A connectable node stub.
   *
   * Returns:
   *   Node with connect/disconnect.
   */
  const node = () => ({ connect() {}, disconnect() {} });
  const ctx = {
    currentTime: 0,
    destination: {},
    createGain: () => ({ ...node(), gain: new Param(1) }),
    createAnalyser: () => ({ ...node(), fftSize: 512, getFloatTimeDomainData() {} }),
    createBuffer: (ch, n, rate) => ({ duration: n / rate, copyToChannel() {} }),
    createBufferSource: () => {
      const src = { ...node(), buffer: null, startedAt: null, stopped: false, onended: null,
        start(when) { this.startedAt = when; }, stop() { this.stopped = true; } };
      sources.push(src);
      return src;
    },
  };
  const mic = {
    listeners: new Set(),
    /**
     * Register a level listener.
     *
     * Args:
     *   fn: Listener.
     * Returns:
     *   Unsubscribe function.
     */
    addLevelListener(fn) {
      this.listeners.add(fn);
      return () => this.listeners.delete(fn);
    },
  };
  const player = new PcmPlayer({ ctx, unlock: () => ctx }, { sampleRate: 24000, mic, now: () => clock.ms });
  return { ctx, mic, player, sources, clock };
}

/**
 * PCM16 LE of a 300 Hz tone (amplitude 0.15, RMS ~0.1, about -20 dBFS like the agent's voice), the agent's stand-in.
 *
 * Args:
 *   seconds: Duration at 24 kHz.
 * Returns:
 *   ArrayBuffer.
 */
function tone(seconds) {
  const n = Math.round(24000 * seconds);
  const view = new DataView(new ArrayBuffer(n * 2));
  for (let i = 0; i < n; i += 1) view.setInt16(i * 2, Math.round(0.15 * 32767 * Math.sin(2 * Math.PI * 300 * i / 24000)), true);
  return view.buffer;
}

/**
 * Advance the stub clocks by one mic frame and deliver the frame's level to the player.
 *
 * Args:
 *   env: makePlayer() result.
 *   level: Frame RMS.
 *   muted: Whether the microphone is muted.
 */
function micFrame(env, level, muted = false) {
  env.clock.ms += FRAME_MS;
  env.ctx.currentTime += FRAME_MS / 1000;
  for (const fn of env.mic.listeners) fn(level, muted);
}

Object.assign(scenarios, {
  /** The agent plays, the retailer talks over it: the volume ramps down; the server's interrupt then stops it all. */
  "player-duck-then-interrupt": () => {
    const env = makePlayer();
    for (let i = 0; i < 20; i += 1) env.player.enqueue(tone(0.1)); // 2 s of agent audio
    for (let i = 0; i < 50; i += 1) micFrame(env, 0.004); // 1 s of playback, background only
    let framesToDuck = null;
    for (let i = 1; i <= 15 && framesToDuck === null; i += 1) {
      micFrame(env, 0.07);
      if (env.player.ducked) framesToDuck = i;
    }
    const duckedGain = env.player.gain.gain.value;
    const ramp = env.player.gain.gain.calls.find((c) => c[0] === "ramp");
    env.player.interrupt();
    return { framesToDuck, duckedGain, rampS: ramp ? +(ramp[2] - env.ctx.currentTime).toFixed(3) : null,
      gainAfterInterrupt: env.player.gain.gain.value, duckedAfterInterrupt: env.player.ducked,
      allStopped: env.sources.every((s) => s.stopped), speaking: env.player.speaking };
  },
  /** A duck still on when the agent's line ends is dropped: the next line starts at full volume. */
  "player-line-end-restores": () => {
    const env = makePlayer();
    env.player.enqueue(tone(1.0));
    for (let i = 0; i < 10; i += 1) micFrame(env, 0.004);
    for (let i = 0; i < 12; i += 1) micFrame(env, 0.07);
    const duckedBefore = env.player.ducked;
    for (const src of env.sources) if (src.onended) src.onended(); // the line finished playing
    return { duckedBefore, duckedAfter: env.player.ducked, gainAfter: env.player.gain.gain.value };
  },
  /** A muted retailer cannot be talking over the agent: no duck, whatever the microphone level. */
  "player-muted-no-duck": () => {
    const env = makePlayer();
    env.player.enqueue(tone(1.0));
    for (let i = 0; i < 30; i += 1) micFrame(env, 0.1, true);
    return { ducked: env.player.ducked, gain: env.player.gain.gain.value };
  },
  /** Without a microphone the player behaves as before (no detector), and close() releases the mic listener. */
  "player-close-unsubscribes": () => {
    const env = makePlayer();
    const before = env.mic.listeners.size;
    env.player.close();
    const plain = new PcmPlayer({ ctx: env.ctx, unlock: () => env.ctx }, {});
    return { listenersBefore: before, listenersAfter: env.mic.listeners.size, plainHasDetector: plain.detector !== null };
  },
});

if (!scenarios[scenario]) throw new Error(`unknown scenario ${scenario}`);
console.log(JSON.stringify(scenarios[scenario]()));
