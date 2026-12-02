class ClinicPCM extends AudioWorkletProcessor {
  constructor() {
    super();
    this.buffer = new ArrayBuffer(1024);
    this.pcm = new DataView(this.buffer);
    this.length = 0;
    this.phase = 0;
    this.sum = 0;
    this.samples = 0;
  }

  process(inputs) {
    const channel = inputs[0]?.[0];
    if (!channel) return true;
    // Average hardware-rate samples into 16 kHz buckets, then frame 512 samples.
    for (const value of channel) {
      this.sum += value;
      this.samples += 1;
      this.phase += 16000;
      if (this.phase < sampleRate) continue;
      this.phase -= sampleRate;
      const scaled = Math.min(1, Math.max(-1, this.sum / this.samples));
      this.pcm.setInt16(this.length * 2, scaled * (scaled < 0 ? 32768 : 32767), true);
      this.sum = this.samples = 0;
      this.length += 1;
      if (this.length === 512) {
        this.port.postMessage(this.buffer, [this.buffer]);
        this.buffer = new ArrayBuffer(1024);
        this.pcm = new DataView(this.buffer);
        this.length = 0;
      }
    }
    return true;
  }
}
registerProcessor("clinic-pcm", ClinicPCM);
