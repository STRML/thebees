// Zero-asset Web Audio API synthesizer for subtle office ambience & comedic slap SFX.

export class OfficeAudio {
  constructor() {
    this.ctx = null;
    this.muted = false;
    this.hvacGain = null;
    this._stepCooldown = 0;
  }

  unlock() {
    if (this.muted) return;
    try {
      if (!this.ctx) {
        const AudioCtx = window.AudioContext || window.webkitAudioContext;
        if (!AudioCtx) return;
        this.ctx = new AudioCtx();
        this._startAmbience();
      }
      if (this.ctx && this.ctx.state === "suspended") {
        this.ctx.resume().catch(() => {});
      }
    } catch {
      this.ctx = null;
    }
  }

  toggleMute() {
    this.muted = !this.muted;
    if (this.hvacGain && this.ctx) {
      this.hvacGain.gain.setTargetAtTime(this.muted ? 0 : 0.018, this.ctx.currentTime, 0.08);
    }
    return this.muted;
  }

  _startAmbience() {
    if (!this.ctx) return;
    // Soft low-passed pink-ish noise for Severance fluorescent/HVAC hum.
    const bufferSize = this.ctx.sampleRate * 2;
    const buffer = this.ctx.createBuffer(1, bufferSize, this.ctx.sampleRate);
    const data = buffer.getChannelData(0);
    let last = 0;
    for (let i = 0; i < bufferSize; i++) {
      const white = Math.random() * 2 - 1;
      last = (last + 0.03 * white) / 1.03;
      data[i] = last * 1.8;
    }
    const noise = this.ctx.createBufferSource();
    noise.buffer = buffer;
    noise.loop = true;

    const filter = this.ctx.createBiquadFilter();
    filter.type = "lowpass";
    filter.frequency.value = 180;

    const gain = this.ctx.createGain();
    gain.gain.value = this.muted ? 0 : 0.018;
    this.hvacGain = gain;

    noise.connect(filter);
    filter.connect(gain);
    gain.connect(this.ctx.destination);
    noise.start();
  }

  playFootstep() {
    if (this.muted || !this.ctx || this.ctx.state !== "running") return;
    const now = this.ctx.currentTime;
    if (now < this._stepCooldown) return;
    this._stepCooldown = now + 0.24;

    const osc = this.ctx.createOscillator();
    const gain = this.ctx.createGain();
    osc.type = "triangle";
    osc.frequency.setValueAtTime(92 + Math.random() * 18, now);
    osc.frequency.exponentialRampToValueAtTime(42, now + 0.065);
    gain.gain.setValueAtTime(0.032, now);
    gain.gain.exponentialRampToValueAtTime(0.0001, now + 0.07);
    osc.connect(gain);
    gain.connect(this.ctx.destination);
    osc.start(now);
    osc.stop(now + 0.075);
  }

  playInspect(open = true) {
    if (this.muted || !this.ctx || this.ctx.state !== "running") return;
    const now = this.ctx.currentTime;
    const osc = this.ctx.createOscillator();
    const gain = this.ctx.createGain();
    osc.type = "sine";
    osc.frequency.setValueAtTime(open ? 520 : 440, now);
    osc.frequency.exponentialRampToValueAtTime(open ? 780 : 300, now + 0.08);
    gain.gain.setValueAtTime(0.06, now);
    gain.gain.exponentialRampToValueAtTime(0.0001, now + 0.1);
    osc.connect(gain);
    gain.connect(this.ctx.destination);
    osc.start(now);
    osc.stop(now + 0.11);
  }

  playSwing(hit = false) {
    if (this.muted || !this.ctx || this.ctx.state !== "running") return;
    const now = this.ctx.currentTime;

    // Air whoosh
    const dur = 0.11;
    const buf = this.ctx.createBuffer(1, Math.floor(this.ctx.sampleRate * dur), this.ctx.sampleRate);
    const ch = buf.getChannelData(0);
    for (let i = 0; i < ch.length; i++) {
      ch[i] = (Math.random() * 2 - 1) * Math.sin((i / ch.length) * Math.PI);
    }
    const src = this.ctx.createBufferSource();
    src.buffer = buf;
    const filt = this.ctx.createBiquadFilter();
    filt.type = "bandpass";
    filt.frequency.setValueAtTime(750, now);
    filt.frequency.exponentialRampToValueAtTime(280, now + dur);
    const g = this.ctx.createGain();
    g.gain.setValueAtTime(0.11, now);
    g.gain.exponentialRampToValueAtTime(0.001, now + dur);
    src.connect(filt);
    filt.connect(g);
    g.connect(this.ctx.destination);
    src.start(now);

    if (!hit) return;

    // Juicy cartoon slap + bonk + swivel chair squeak!
    const slapBuf = this.ctx.createBuffer(1, Math.floor(this.ctx.sampleRate * 0.09), this.ctx.sampleRate);
    const sd = slapBuf.getChannelData(0);
    for (let i = 0; i < sd.length; i++) {
      sd[i] = (Math.random() * 2 - 1) * Math.exp((-i / sd.length) * 8);
    }
    const slap = this.ctx.createBufferSource();
    slap.buffer = slapBuf;
    const slapFilt = this.ctx.createBiquadFilter();
    slapFilt.type = "highpass";
    slapFilt.frequency.value = 900;
    const slapGain = this.ctx.createGain();
    slapGain.gain.setValueAtTime(0.28, now + 0.03);
    slapGain.gain.exponentialRampToValueAtTime(0.001, now + 0.12);
    slap.connect(slapFilt);
    slapFilt.connect(slapGain);
    slapGain.connect(this.ctx.destination);
    slap.start(now + 0.03);

    // Bass bonk
    const bonk = this.ctx.createOscillator();
    const bonkGain = this.ctx.createGain();
    bonk.type = "triangle";
    bonk.frequency.setValueAtTime(240, now + 0.03);
    bonk.frequency.exponentialRampToValueAtTime(72, now + 0.16);
    bonkGain.gain.setValueAtTime(0.24, now + 0.03);
    bonkGain.gain.exponentialRampToValueAtTime(0.001, now + 0.18);
    bonk.connect(bonkGain);
    bonkGain.connect(this.ctx.destination);
    bonk.start(now + 0.03);
    bonk.stop(now + 0.19);

    // Quick chair squeak
    const sq = this.ctx.createOscillator();
    const sqGain = this.ctx.createGain();
    sq.type = "sine";
    sq.frequency.setValueAtTime(980, now + 0.08);
    sq.frequency.exponentialRampToValueAtTime(1420, now + 0.17);
    sq.frequency.exponentialRampToValueAtTime(860, now + 0.25);
    sqGain.gain.setValueAtTime(0.04, now + 0.08);
    sqGain.gain.exponentialRampToValueAtTime(0.0001, now + 0.26);
    sq.connect(sqGain);
    sqGain.connect(this.ctx.destination);
    sq.start(now + 0.08);
    sq.stop(now + 0.27);
  }

  playCoffee() {
    if (this.muted || !this.ctx || this.ctx.state !== "running") return;
    const now = this.ctx.currentTime;
    const dur = 0.45;
    const buf = this.ctx.createBuffer(1, Math.floor(this.ctx.sampleRate * dur), this.ctx.sampleRate);
    const ch = buf.getChannelData(0);
    for (let i = 0; i < ch.length; i++) {
      ch[i] = (Math.random() * 2 - 1) * Math.sin((i / ch.length) * Math.PI);
    }
    const src = this.ctx.createBufferSource();
    src.buffer = buf;
    const filt = this.ctx.createBiquadFilter();
    filt.type = "bandpass";
    filt.frequency.setValueAtTime(1600, now);
    filt.frequency.linearRampToValueAtTime(2400, now + dur);
    const gain = this.ctx.createGain();
    gain.gain.setValueAtTime(0.07, now);
    gain.gain.exponentialRampToValueAtTime(0.001, now + dur);
    src.connect(filt);
    filt.connect(gain);
    gain.connect(this.ctx.destination);
    src.start(now);
  }
}
