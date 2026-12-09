// Node harness for MicCapture (ui/assets/audio.js) with stubbed browser audio APIs; run by tests/unit/test_ui_audio_js.py.
//
// Usage: node mic_capture_harness.mjs <path to audio.js> <scenario>
//   scenario "stop-during-start": stop() is called while getUserMedia() is still pending (the retailer taps Hang up
//                                 while the permission prompt is open);
//   scenario "normal":            start() completes, then stop() releases the microphone.
// Prints one JSON line: {"start": "resolved" | "rejected (<error name>)", "trackStopped", "streamHeld"}.
//
// Decision: stub navigator.mediaDevices, AudioWorkletNode and the AudioContext nodes over a headless browser,
// because MicCapture only needs these few calls and Node runs the real ES module unchanged in milliseconds.

const [audioPath, scenario] = process.argv.slice(2);
const tracks = [];

globalThis.window = { isSecureContext: true };
// Node 21+ defines a read-only global navigator, so it is replaced with defineProperty.
Object.defineProperty(globalThis, "navigator", {
  configurable: true,
  value: {
    mediaDevices: {
      // The permission prompt: the stream arrives 50 ms later.
      getUserMedia: () => new Promise((resolve) => setTimeout(() => {
        const track = { stopped: false, enabled: true, stop() { this.stopped = true; } };
        tracks.push(track);
        resolve({ getTracks: () => [track], getAudioTracks: () => [track] });
      }, 50)),
    },
  },
});
globalThis.AudioWorkletNode = class {
  /** A worklet node stub with a message port. */
  constructor() {
    this.port = {};
  }

  /** No-op connect. */
  connect() {}

  /** No-op disconnect. */
  disconnect() {}
};

/**
 * An audio node stub (source, gain).
 *
 * Returns:
 *   An object with connect/disconnect and a gain param.
 */
const audioNode = () => ({ gain: {}, connect() {}, disconnect() {} });
const ctx = { createMediaStreamSource: audioNode, createGain: audioNode, destination: {} };
const engine = { ctx, unlock: () => ctx, loadWorklet: async () => {} };

const { MicCapture } = await import(audioPath);
const mic = new MicCapture(engine, {});
const started = mic.start();
if (scenario === "stop-during-start") mic.stop();
let outcome = "resolved";
try {
  await started;
} catch (err) {
  outcome = `rejected (${err.name})`;
}
const streamHeld = mic.stream !== null;
const liveAfterStart = tracks.length > 0 && !tracks[0].stopped;
if (scenario === "normal") mic.stop();
console.log(JSON.stringify({ start: outcome, trackStopped: tracks.length > 0 && tracks[0].stopped, streamHeld,
  liveAfterStart }));
