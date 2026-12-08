/**
 * AudioWorklet processor "pcm-capture": microphone audio -> 16 kHz PCM16 little-endian frames for the voice socket.
 *
 * What this module owns: anti-alias low-pass filtering, fractional-rate decimation from the AudioContext rate
 * (usually 48 kHz or 44.1 kHz) to the target rate, float -> int16 conversion, and framing (20 ms = 320 samples =
 * 640 bytes at 16 kHz). Each frame is posted to the main thread as {pcm: ArrayBuffer, level: RMS 0..1}.
 * What it must never do: touch the network or the DOM (worklets cannot), or allocate per sample.
 *
 * Decision: resample in an AudioWorklet over creating the AudioContext at 16 kHz, because the same context also
 * plays the agent's 24 kHz speech (a 16 kHz context would cut its upper band) and the worklet runs off the main
 * thread, so captions and animations never delay capture.
 * Decision: windowed-sinc FIR low-pass (Blackman, 63 taps, cutoff 0.45 x target rate) + linear interpolation
 * between filtered samples over naive sample dropping, because dropping samples folds 8-24 kHz noise into the
 * speech band (aliasing), which hurts speech recognition; linear interpolation handles 44.1 kHz's non-integer
 * ratio (2.75625) with negligible error once the signal is band-limited.
 */

/**
 * Design a normalised windowed-sinc low-pass FIR.
 *
 * Args:
 *   fs: Input sample rate (Hz).
 *   fc: Cutoff frequency (Hz), below fs / 2.
 *   n: Number of taps (odd).
 * Returns:
 *   Float32Array of taps with unity DC gain.
 */
function designLowpass(fs, fc, n) {
  const taps = new Float32Array(n);
  const m = (n - 1) / 2;
  const wc = (2 * Math.PI * fc) / fs;
  let sum = 0;
  for (let i = 0; i < n; i += 1) {
    const x = i - m;
    const sinc = x === 0 ? wc / Math.PI : Math.sin(wc * x) / (Math.PI * x);
    const w = 0.42 - 0.5 * Math.cos((2 * Math.PI * i) / (n - 1)) + 0.08 * Math.cos((4 * Math.PI * i) / (n - 1));
    taps[i] = sinc * w;
    sum += taps[i];
  }
  for (let i = 0; i < n; i += 1) taps[i] /= sum;
  return taps;
}

/** Captures mono input, band-limits and resamples it, and posts fixed-size PCM16 LE frames. */
class PcmCaptureProcessor extends AudioWorkletProcessor {
  /**
   * Set up the filter, resampler state and the first output frame.
   *
   * Args:
   *   options: {processorOptions: {targetRate (default 16000), frameMs (default 20)}}.
   */
  constructor(options) {
    super();
    const o = (options && options.processorOptions) || {};
    this.target = o.targetRate || 16000;
    // sampleRate is a global inside AudioWorkletGlobalScope (the context's rate).
    this.ratio = sampleRate / this.target;
    this.frameSamples = Math.round((this.target * (o.frameMs || 20)) / 1000);
    const cutoff = 0.45 * Math.min(this.target, sampleRate);
    this.taps = designLowpass(sampleRate, cutoff, 63);
    this.hist = new Float32Array(this.taps.length);
    this.hpos = 0;
    this.n = 0; // count of input samples seen (rebased periodically)
    this.next = this.ratio; // input-sample position of the next output sample
    this.prev = 0; // previous filtered sample (for interpolation)
    this.newFrame();
  }

  /** Start a new output frame buffer. */
  newFrame() {
    this.buf = new ArrayBuffer(this.frameSamples * 2);
    this.view = new DataView(this.buf);
    this.pos = 0;
    this.sumSq = 0;
  }

  /**
   * Append one output sample; post the frame when full.
   *
   * Args:
   *   y: Sample in [-1, 1] (clamped).
   */
  push(y) {
    const s = y > 1 ? 1 : y < -1 ? -1 : y;
    // Little-endian int16 written explicitly (the voice protocol is PCM16 LE on every platform).
    this.view.setInt16(this.pos * 2, s < 0 ? s * 0x8000 : s * 0x7fff, true);
    this.sumSq += s * s;
    this.pos += 1;
    if (this.pos === this.frameSamples) {
      const level = Math.sqrt(this.sumSq / this.frameSamples);
      this.port.postMessage({ pcm: this.buf, level }, [this.buf]);
      this.newFrame();
    }
  }

  /**
   * Process one render quantum (128 samples).
   *
   * Args:
   *   inputs: [[Float32Array channel 0, ...]].
   * Returns:
   *   true (keep the processor alive).
   */
  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (!ch) return true;
    const taps = this.taps;
    const hist = this.hist;
    const len = hist.length;
    for (let i = 0; i < ch.length; i += 1) {
      hist[this.hpos] = ch[i];
      this.hpos = this.hpos + 1 === len ? 0 : this.hpos + 1;
      // FIR at this input sample (taps are symmetric, so the history order does not matter).
      let acc = 0;
      let idx = this.hpos;
      for (let k = 0; k < len; k += 1) {
        acc += taps[k] * hist[idx];
        idx = idx + 1 === len ? 0 : idx + 1;
      }
      this.n += 1;
      // Emit every output sample whose time falls in (n - 1, n].
      while (this.next <= this.n) {
        const frac = this.next - (this.n - 1);
        this.push(this.prev + (acc - this.prev) * frac);
        this.next += this.ratio;
      }
      this.prev = acc;
    }
    if (this.n > 1e7) {
      // Rebase the counters so floating-point positions stay exact on long calls.
      this.n -= 1e7;
      this.next -= 1e7;
    }
    return true;
  }
}

registerProcessor("pcm-capture", PcmCaptureProcessor);
