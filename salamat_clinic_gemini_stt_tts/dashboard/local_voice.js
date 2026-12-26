"use strict";

window.clinicLocalVoice = { available: false, session: null, phase: "idle", engine: "" };
const localVoice = window.clinicLocalVoice;
const voiceToggle = byId("local-voice-toggle");
const voiceSend = byId("local-voice-send");

function paintVoiceButton() {
  showText("local-voice-label", localVoice.session ? "پایان تماس صوتی" : "شروع تماس صوتی زنده");
  voiceToggle.disabled = !snapshot || writing;
  voiceSend.hidden = !localVoice.session || localVoice.phase !== "listening";
  voiceSend.disabled = !localVoice.session?.connected;
}

function stopSounds(session) {
  session.endingId = null;
  session.hadAudio = false;
  if (session.beep) {
    session.beep.onended = null;
    try { session.beep.stop(); } catch {}
    session.beep = null;
  }
  for (const source of session.sources) {
    source.onended = null;
    source.stop();
  }
  session.sources.clear();
  session.nextTime = 0;
}

function stopLocalVoice(session, error = "") {
  if (localVoice.session !== session) return;
  localVoice.session = null;
  localVoice.phase = "idle";
  session.node?.disconnect();
  session.stream?.getTracks().forEach(track => track.stop());
  stopSounds(session);
  session.context?.close().catch(() => {});
  if (session.socket && session.socket.readyState < WebSocket.CLOSING) session.socket.close();
  renderCall();
  void refreshState();
  if (error) showToast(error, "error");
}

function playReadyBeep(session, onDone) {
  try {
    const ctx = session.context;
    if (!ctx || ctx.state === "closed") {
      onDone();
      return;
    }
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    const start = Math.max(session.nextTime, ctx.currentTime) + 0.030;
    const duration = 0.11;
    osc.type = "sine";
    osc.frequency.setValueAtTime(880, start);
    gain.gain.setValueAtTime(0.0001, start);
    gain.gain.linearRampToValueAtTime(0.08, start + 0.012);
    gain.gain.exponentialRampToValueAtTime(0.0001, start + duration);
    osc.connect(gain);
    gain.connect(ctx.destination);
    session.beep = osc;
    osc.onended = () => {
      if (session.beep === osc) session.beep = null;
      gain.disconnect();
      onDone();
    };
    osc.start(start);
    osc.stop(start + duration + 0.01);
  } catch {
    onDone();
  }
}

function playTurnCommitTone(session) {
  try {
    const ctx = session.context;
    if (!ctx || ctx.state === "closed") return;
    const now = ctx.currentTime + 0.01;
    [523.25, 659.25].forEach((freq, idx) => {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      const start = now + idx * 0.055;
      osc.type = "sine";
      osc.frequency.setValueAtTime(freq, start);
      gain.gain.setValueAtTime(0.0001, start);
      gain.gain.linearRampToValueAtTime(0.07, start + 0.01);
      gain.gain.exponentialRampToValueAtTime(0.0001, start + 0.055);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.onended = () => gain.disconnect();
      osc.start(start);
      osc.stop(start + 0.06);
    });
  } catch {}
}

function reportPlayed(session) {
  if (session.endingId !== null && !session.sources.size && session.socket.readyState === WebSocket.OPEN) {
    const id = session.endingId;
    const shouldBeep = session.hadAudio;
    session.endingId = null;
    session.hadAudio = false;
    const notify = () => {
      if (localVoice.session === session && session.socket.readyState === WebSocket.OPEN) {
        session.socket.send(JSON.stringify({type: "played", id}));
      }
    };
    if (shouldBeep) playReadyBeep(session, notify);
    else notify();
  }
}

function playLocalAudio(session, data) {
  session.hadAudio = true;
  const view = new DataView(data);
  const rate = view.getUint32(4, true);
  const count = (data.byteLength - 8) / 2;
  const buffer = session.context.createBuffer(1, count, rate);
  const samples = buffer.getChannelData(0);
  for (let i = 0; i < count; i++) samples[i] = view.getInt16(8 + i * 2, true) / 32768;
  const source = session.context.createBufferSource();
  source.buffer = buffer;
  source.connect(session.context.destination);
  const start = Math.max(session.nextTime, session.context.currentTime + 0.020);
  session.nextTime = start + buffer.duration;
  source.onended = () => {
    session.sources.delete(source);
    reportPlayed(session);
  };
  session.sources.add(source);
  source.start(start);
}

async function startLocalVoice() {
  if (!snapshot || writing) return;
  if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia || !window.AudioContext) {
    showToast(t("برای میکروفون، داشبورد را با HTTPS یا localhost باز کنید.", "Open the dashboard over HTTPS or localhost to use the microphone."), "error");
    return;
  }

  stopMicrophone();
  const session = {sources: new Set(), nextTime: 0, endingId: null, hadAudio: false, beep: null};
  const returning = byId("scenario").value === "returning";
  localVoice.session = session;
  localVoice.phase = "connecting";
  renderCall();
  try {
    session.context = new AudioContext();
    await session.context.resume();
    if (!session.context.audioWorklet || session.context.sampleRate < 16000) throw new Error("audio unavailable");
    await session.context.audioWorklet.addModule("/assets/pcm-worklet.js");
    if (localVoice.session !== session) return;
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: {channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: false},
    });
    if (localVoice.session !== session) {
      stream.getTracks().forEach(track => track.stop());
      return;
    }
    session.stream = stream;
    const source = session.context.createMediaStreamSource(stream);
    const node = new AudioWorkletNode(session.context, "clinic-pcm", {outputChannelCount: [1]});
    session.node = node;
    const url = new URL("/api/local-voice", location.href);
    url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
    const socket = new WebSocket(url);
    session.socket = socket;
    socket.binaryType = "arraybuffer";
    socket.onopen = () => socket.send(JSON.stringify({call_id: callId, returning}));
    socket.onmessage = ({data}) => {
      if (localVoice.session !== session) return;
      if (typeof data !== "string") {
        playLocalAudio(session, data);
        return;
      }
      const message = JSON.parse(data);
      if (message.type === "ready") {
        session.connected = true;
        source.connect(node).connect(session.context.destination);
      } else if (message.type === "call") {
        writeVersion += 1;
        acceptCall(message.data);
        render();
        void refreshState();
      } else if (message.type === "phase") {
        localVoice.phase = message.status;
        renderCall();
      } else if (message.type === "stop_audio") {
        stopSounds(session);
      } else if (message.type === "speech_captured") {
        playTurnCommitTone(session);
      } else if (message.type === "speech_end") {
        session.endingId = message.id;
        reportPlayed(session);
      } else if (message.type === "speech_error") {
        const label = message.stage === "STT"
          ? t("خطا در تبدیل گفتار به متن", "Transcription failed")
          : t("خطا در تولید صدا", "Speech generation failed");
        showToast(`${label} (${message.detail})`, "error");
      }
    };
    socket.onclose = event => stopLocalVoice(
      session,
      event.code === 1000 ? "" : t(
        "تماس صوتی قطع شد. اتصال و وضعیت سرور را بررسی کنید.",
        "The voice call ended unexpectedly. Check the connection and server.",
      ),
    );
    node.port.onmessage = ({data}) => {
      if (!session.connected || socket.readyState !== WebSocket.OPEN) return;
      if (socket.bufferedAmount > 48 * 1024) {
        stopLocalVoice(session, t("ارتباط صوتی کند است.", "The audio connection is too slow."));
      } else {
        socket.send(data);
      }
    };
  } catch {
    stopLocalVoice(session, t("میکروفون در دسترس نیست. مجوز مرورگر را بررسی کنید.", "Microphone unavailable. Check browser permissions and audio support."));
  }
}

voiceToggle.addEventListener("click", () => {
  if (localVoice.session) stopLocalVoice(localVoice.session);
  else void startLocalVoice();
});

voiceSend.addEventListener("click", () => {
  const socket = localVoice.session?.socket;
  if (socket && socket.readyState === WebSocket.OPEN) {
    socket.send(JSON.stringify({type: "commit"}));
  }
});

window.addEventListener("keydown", event => {
  if (event.code !== "Space" || event.repeat || event.ctrlKey || event.altKey || event.metaKey) return;
  const tag = document.activeElement?.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || tag === "BUTTON") return;
  const socket = localVoice.session?.socket;
  if (socket && socket.readyState === WebSocket.OPEN && localVoice.phase === "listening") {
    event.preventDefault();
    socket.send(JSON.stringify({type: "commit"}));
  }
});

window.addEventListener("pagehide", () => {
  if (localVoice.session) stopLocalVoice(localVoice.session);
});

fetch("/api/voice-capabilities").then(response => response.json()).then(data => {
  localVoice.available = data.local_voice === true;
  localVoice.engine = data.engine || "";
  byId("local-voice-controls").hidden = !localVoice.available;
  renderCall();
}).catch(() => {});
