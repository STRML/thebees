// Zero-asset Web Audio API synthesizer for subtle office ambience & comedic slap SFX.

export class OfficeAudio {
  constructor() {
    this.ctx = null;
    this.muted = false;
    this.hvacGain = null;
    this._stepCooldown = 0;
    this._cueTimer = null;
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
        this.ctx.resume().then(() => this._scheduleAmbientCue()).catch(() => {});
      } else if (this.ctx) {
        this._scheduleAmbientCue();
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
    if (this.muted) {
      if (this._cueTimer) {
        clearTimeout(this._cueTimer);
        this._cueTimer = null;
      }
    } else if (this.ctx && this.ctx.state === "running") {
      this._scheduleAmbientCue();
    }
    return this.muted;
  }

  _startAmbience() {
    if (!this.ctx) return;
    const ctx = this.ctx;
    const sr = ctx.sampleRate;

    // Single master gain so toggleMute fades every continuous layer together.
    const master = ctx.createGain();
    master.gain.value = this.muted ? 0 : 0.018;
    master.connect(ctx.destination);
    this.hvacGain = master;

    const bus = ctx.createGain();
    bus.gain.value = 1;
    bus.connect(master);

    // Slow air drift LFO (~0.17Hz).
    const lfo = ctx.createOscillator();
    lfo.type = "sine";
    lfo.frequency.value = 0.17;
    const lfoDepth = ctx.createGain();
    lfoDepth.gain.value = 0.14;
    lfo.connect(lfoDepth);
    lfoDepth.connect(bus.gain);
    lfo.start();

    // Low-passed brown/pink noise HVAC rumble.
    const bufferSize = Math.floor(sr * 2);
    const buffer = ctx.createBuffer(1, bufferSize, sr);
    const data = buffer.getChannelData(0);
    let last = 0;
    for (let i = 0; i < bufferSize; i++) {
      const white = Math.random() * 2 - 1;
      last = (last + 0.03 * white) / 1.03;
      data[i] = last * 1.8;
    }
    const noise = ctx.createBufferSource();
    noise.buffer = buffer;
    noise.loop = true;

    const noiseFilter = ctx.createBiquadFilter();
    noiseFilter.type = "lowpass";
    noiseFilter.frequency.value = 140;
    const noiseGain = ctx.createGain();
    noiseGain.gain.value = 0.85;

    noise.connect(noiseFilter);
    noiseFilter.connect(noiseGain);
    noiseGain.connect(bus);
    noise.start();

    // Dual-harmonic fluorescent ballast hum: 60Hz sine + quiet 120Hz triangle.
    const hum60 = ctx.createOscillator();
    hum60.type = "sine";
    hum60.frequency.value = 60;
    const hum60Gain = ctx.createGain();
    hum60Gain.gain.value = 0.42;
    hum60.connect(hum60Gain);

    const hum120 = ctx.createOscillator();
    hum120.type = "triangle";
    hum120.frequency.value = 120;
    const hum120Gain = ctx.createGain();
    hum120Gain.gain.value = 0.1;
    hum120.connect(hum120Gain);

    const humFilter = ctx.createBiquadFilter();
    humFilter.type = "lowpass";
    humFilter.frequency.value = 240;
    humFilter.Q.value = 0.7;
    const humGain = ctx.createGain();
    humGain.gain.value = 0.32;

    hum60Gain.connect(humFilter);
    hum120Gain.connect(humFilter);
    humFilter.connect(humGain);
    humGain.connect(bus);
    hum60.start();
    hum120.start();

    this._scheduleAmbientCue();
  }

  _scheduleAmbientCue() {
    if (this._cueTimer || this.muted || !this.ctx) return;
    const delay = 18000 + Math.random() * 20000;
    this._cueTimer = setTimeout(() => {
      this._cueTimer = null;
      if (this.muted || !this.ctx || this.ctx.state !== "running") return;
      if (Math.random() < 0.5) this._playBallastSputter();
      else this._playDuctCreak();
      this._scheduleAmbientCue();
    }, delay);
  }

  _playBallastSputter() {
    const ctx = this.ctx;
    const now = ctx.currentTime;
    const dur = 0.09;
    const buf = ctx.createBuffer(1, Math.max(1, Math.floor(ctx.sampleRate * dur)), ctx.sampleRate);
    const ch = buf.getChannelData(0);
    for (let i = 0; i < ch.length; i++) {
      const t = i / ch.length;
      const env = t < 0.2 ? 1 - t * 3 : Math.max(0, 0.35 * (1 - t));
      ch[i] = (Math.random() * 2 - 1) * env;
    }
    const src = ctx.createBufferSource();
    src.buffer = buf;
    const filt = ctx.createBiquadFilter();
    filt.type = "bandpass";
    filt.frequency.value = 1800;
    filt.Q.value = 1.5;
    const gain = ctx.createGain();
    gain.gain.setValueAtTime(0.014, now);
    gain.gain.exponentialRampToValueAtTime(0.0004, now + dur);
    src.connect(filt);
    filt.connect(gain);
    gain.connect(ctx.destination);
    src.start(now);

    const buzz = ctx.createOscillator();
    const buzzGain = ctx.createGain();
    buzz.type = "triangle";
    buzz.frequency.setValueAtTime(120, now);
    buzzGain.gain.setValueAtTime(0.006, now);
    buzzGain.gain.exponentialRampToValueAtTime(0.0003, now + dur);
    buzz.connect(buzzGain);
    buzzGain.connect(ctx.destination);
    buzz.start(now);
    buzz.stop(now + dur);
  }

  _playDuctCreak() {
    const ctx = this.ctx;
    const now = ctx.currentTime;
    const dur = 0.7;
    const creak = ctx.createOscillator();
    creak.type = "sawtooth";
    const base = 78 + Math.random() * 34;
    creak.frequency.setValueAtTime(base, now);
    creak.frequency.exponentialRampToValueAtTime(base * 0.62, now + dur);
    const filt = ctx.createBiquadFilter();
    filt.type = "lowpass";
    filt.frequency.value = 180;
    filt.Q.value = 0.8;
    const gain = ctx.createGain();
    gain.gain.setValueAtTime(0.0004, now);
    gain.gain.exponentialRampToValueAtTime(0.012, now + 0.12);
    gain.gain.exponentialRampToValueAtTime(0.0004, now + dur);
    creak.connect(filt);
    filt.connect(gain);
    gain.connect(ctx.destination);
    creak.start(now);
    creak.stop(now + dur);

    const thud = ctx.createOscillator();
    const thudGain = ctx.createGain();
    thud.type = "sine";
    thud.frequency.setValueAtTime(64, now + 0.02);
    thud.frequency.exponentialRampToValueAtTime(36, now + 0.24);
    thudGain.gain.setValueAtTime(0.01, now + 0.02);
    thudGain.gain.exponentialRampToValueAtTime(0.0003, now + 0.26);
    thud.connect(thudGain);
    thudGain.connect(ctx.destination);
    thud.start(now + 0.02);
    thud.stop(now + 0.27);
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

    // Short band-passed fabric/grit scuff.
    const scuffDur = 0.045;
    const scuffStart = now + 0.01;
    const scuffBuf = this.ctx.createBuffer(1, Math.max(1, Math.floor(this.ctx.sampleRate * scuffDur)), this.ctx.sampleRate);
    const sd = scuffBuf.getChannelData(0);
    for (let i = 0; i < sd.length; i++) {
      sd[i] = (Math.random() * 2 - 1) * (1 - i / sd.length);
    }
    const scuff = this.ctx.createBufferSource();
    scuff.buffer = scuffBuf;
    const scuffFilter = this.ctx.createBiquadFilter();
    scuffFilter.type = "bandpass";
    scuffFilter.frequency.setValueAtTime(1500 + Math.random() * 900, scuffStart);
    scuffFilter.Q.value = 1.2;
    const scuffGain = this.ctx.createGain();
    scuffGain.gain.setValueAtTime(0.014, scuffStart);
    scuffGain.gain.exponentialRampToValueAtTime(0.0004, scuffStart + scuffDur);
    scuff.connect(scuffFilter);
    scuffFilter.connect(scuffGain);
    scuffGain.connect(this.ctx.destination);
    scuff.start(scuffStart);
  }

  playFlashlightClick() {
    if (this.muted || !this.ctx || this.ctx.state !== "running") return;
    const now = this.ctx.currentTime;
    const clickDur = 0.012;
    const clickBuf = this.ctx.createBuffer(1, Math.max(1, Math.floor(this.ctx.sampleRate * clickDur)), this.ctx.sampleRate);
    const cd = clickBuf.getChannelData(0);
    for (let i = 0; i < cd.length; i++) {
      cd[i] = (Math.random() * 2 - 1) * Math.exp(-(i / cd.length) * 9);
    }

    // First detent: crisp high-passed transient.
    const click = this.ctx.createBufferSource();
    click.buffer = clickBuf;
    const clickFilter = this.ctx.createBiquadFilter();
    clickFilter.type = "highpass";
    clickFilter.frequency.value = 2200;
    const clickGain = this.ctx.createGain();
    clickGain.gain.setValueAtTime(0.09, now);
    clickGain.gain.exponentialRampToValueAtTime(0.001, now + clickDur);
    click.connect(clickFilter);
    clickFilter.connect(clickGain);
    clickGain.connect(this.ctx.destination);
    click.start(now);

    // Second detent: muted metal spring resonance.
    const second = this.ctx.createBufferSource();
    second.buffer = clickBuf;
    const secondFilter = this.ctx.createBiquadFilter();
    secondFilter.type = "highpass";
    secondFilter.frequency.value = 1600;
    const secondGain = this.ctx.createGain();
    secondGain.gain.setValueAtTime(0.05, now + 0.026);
    secondGain.gain.exponentialRampToValueAtTime(0.001, now + 0.044);
    second.connect(secondFilter);
    secondFilter.connect(secondGain);
    secondGain.connect(this.ctx.destination);
    second.start(now + 0.026);

    const spring = this.ctx.createOscillator();
    const springGain = this.ctx.createGain();
    spring.type = "triangle";
    spring.frequency.setValueAtTime(1180, now + 0.018);
    spring.frequency.exponentialRampToValueAtTime(620, now + 0.05);
    springGain.gain.setValueAtTime(0.018, now + 0.018);
    springGain.gain.exponentialRampToValueAtTime(0.0005, now + 0.05);
    spring.connect(springGain);
    springGain.connect(this.ctx.destination);
    spring.start(now + 0.018);
    spring.stop(now + 0.055);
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
