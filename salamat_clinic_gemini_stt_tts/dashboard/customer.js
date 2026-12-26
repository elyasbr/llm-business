"use strict";

const byId = id => document.getElementById(id);
const callId = Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, "0")).join("");

let activePhone = sessionStorage.getItem("salamat_customer_phone") || "";
let stateData = null;
let writing = false;
let reading = false;
let refreshQueued = false;
let toastTimer = null;

const voiceState = {
  available: false,
  engine: "",
  phase: "idle",
  session: null,
};

function normalizeDigits(raw) {
  return String(raw || "")
    .replace(/[۰-۹٠-٩]/g, ch => String(ch.charCodeAt(0) & 15))
    .replace(/\D/g, "");
}

function escapeHTML(value) {
  const entities = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
  return String(value ?? "").replace(/[&<>"']/g, ch => entities[ch]);
}

function showToast(message, kind = "info") {
  const node = byId("customer-toast");
  node.textContent = message;
  node.dataset.kind = kind;
  node.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { node.hidden = true; }, 4800);
}

async function apiPost(path, payload) {
  const res = await fetch(path, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Clinic-Call-ID": callId,
      "X-Clinic-Source": "customer",
    },
    body: JSON.stringify({ ...payload, source: "customer" }),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.message || data.error || `HTTP ${res.status}`);
  return data;
}

function renderVoiceStage() {
  const stage = byId("voice-stage");
  const session = voiceState.session;
  const active = Boolean(session);
  const phase = active ? voiceState.phase : "idle";
  stage.dataset.phase = phase;

  const copy = {
    idle: [
      "آمادهٔ شروع تماس صوتی",
      voiceState.available
        ? "دکمهٔ «شروع تماس صوتی» را بزنید و پس از بوق آماده به فارسی صحبت کنید."
        : "در این حالت می‌توانید از گفت‌وگوی متنی زیر استفاده کنید.",
    ],
    connecting: ["در حال برقراری تماس…", "لطفاً چند لحظه صبر کنید تا میکروفون و منشی هوشمند متصل شوند."],
    generating: ["منشی در حال پاسخ‌گویی…", "لطفاً لحظه‌ای صبر کنید."],
    speaking: ["منشی در حال صحبت است", "می‌توانید برای توقف صحبت منشی شروع به حرف زدن کنید."],
    thinking: ["در حال پردازش صحبت شما…", "در حال بررسی نوبت‌ها و ثبت پاسخ."],
    listening: ["در حال شنیدن صدای شما…", "بلند و واضح صحبت کنید، یا پس از اتمام دکمهٔ «ارسال صحبت» / کلید Space را بزنید."],
  };

  const [title, hint] = copy[phase] || copy.idle;
  byId("voice-phase-title").textContent = title;
  byId("voice-phase-hint").textContent = hint;

  const toggleBtn = byId("customer-voice-toggle");
  toggleBtn.dataset.active = String(active);
  byId("customer-voice-label").textContent = active ? "پایان تماس صوتی" : "شروع تماس صوتی";

  const sendNowBtn = byId("customer-voice-send");
  sendNowBtn.hidden = !active || phase !== "listening";
  sendNowBtn.disabled = !session?.connected;

  const serverStatus = stateData?.session?.status || "";
  const busyElsewhere = !active && (serverStatus === "CONNECTED" || serverStatus === "CONNECTING");
  byId("voice-busy-note").hidden = !busyElsewhere;
  toggleBtn.disabled = !voiceState.available || (!active && (busyElsewhere || !stateData || writing));

  const badge = byId("voice-engine-badge");
  if (!voiceState.available) {
    badge.textContent = "سرویس تماس صوتی در این اجرا فعال نیست (چت متنی فعال است)";
  } else {
    badge.textContent = `موتور صوتی زنده: ${stateData?.session?.model || voiceState.engine || "DeepFA Gemini Live"}`;
  }
}

function renderPortal() {
  const conn = byId("customer-connection");
  if (!stateData) {
    conn.dataset.status = "loading";
    byId("customer-connection-text").textContent = "در حال اتصال به کلینیک";
    renderVoiceStage();
    return;
  }

  conn.dataset.status = "live";
  byId("customer-connection-text").textContent = "متصل به داشبورد کلینیک";

  const info = stateData.server_info || {};
  byId("portal-service-name").textContent = info.service_name || "کلینیک سلامت";
  byId("customer-service-summary").textContent = info.summary || "نوبت‌دهی هوشمند کلینیک سلامت";
  const caps = Array.isArray(info.capabilities) ? info.capabilities : [];
  byId("customer-service-caps").innerHTML = caps.map(c => `
    <div class="cap-card">
      <strong>${escapeHTML(c.title)}</strong>
      <span>${escapeHTML(c.description)}</span>
    </div>`).join("");

  const recognized = byId("recognized-patient");
  if (stateData.customer_patient) {
    const p = stateData.customer_patient;
    recognized.hidden = false;
    recognized.textContent = `بیمار شناخته‌شده: ${p.first_name} ${p.last_name}`;
  } else {
    recognized.hidden = true;
  }

  const bookings = stateData.customer_bookings || [];
  byId("customer-bookings-count").textContent = Number(bookings.length).toLocaleString("fa-IR");
  if (!activePhone) {
    byId("customer-bookings-list").innerHTML = '<p class="empty-note">برای مشاهدهٔ نوبت‌های خود، شماره تماس را در بالا وارد کنید.</p>';
  } else if (!bookings.length) {
    byId("customer-bookings-list").innerHTML = '<p class="empty-note">نوبتی با این شماره ثبت نشده است.</p>';
  } else {
    byId("customer-bookings-list").innerHTML = bookings.map(b => `
      <article class="booking-card">
        <div class="card-top">
          <span class="code-pill" dir="ltr">${escapeHTML(b.tracking_code)}</span>
          <span class="status-pill ${b.status === "CANCELLED" ? "cancelled" : ""}">
            ${b.status === "CONFIRMED" ? "قطعی" : "لغوشده"}
          </span>
        </div>
        <strong>${escapeHTML(b.doctor_name)}</strong>
        <div class="doc-meta">${escapeHTML(b.day_name)} ${escapeHTML(b.jalali_date)} — ساعت ${escapeHTML(b.time_str)}</div>
      </article>`).join("");
  }

  const doctors = stateData.doctors || [];
  byId("customer-doctors-count").textContent = Number(doctors.length).toLocaleString("fa-IR");
  byId("customer-doctors-list").innerHTML = doctors.map(d => {
    const fee = Number(d.visit_fee_toman || 0).toLocaleString("fa-IR");
    const slots = (d.open_slots || []).slice(0, 4);
    return `
      <article class="doctor-card">
        <div class="card-top">
          <strong>${escapeHTML(d.name)}</strong>
          <span class="code-pill" dir="ltr">${escapeHTML(d.business_code)}</span>
        </div>
        <div class="doc-meta">${escapeHTML(d.specialty)} · ${escapeHTML(d.branch)} · ${fee} تومان</div>
        <div class="doc-desc">${escapeHTML(d.specialty_description || "")}</div>
        <div class="slot-chips">
          ${slots.length
            ? slots.map(s => `<button type="button" class="slot-chip" data-slot-msg="نوبت ${escapeHTML(s.slot_id)} با ${escapeHTML(d.name)} را می‌خواهم">${escapeHTML(s.day_name)} ${escapeHTML(s.time_str)} (${escapeHTML(s.slot_id)})</button>`).join("")
            : '<span class="empty-note">نوبت آزادی ندارد</span>'}
        </div>
      </article>`;
  }).join("") || '<p class="empty-note">پزشکی ثبت نشده است.</p>';

  const box = byId("customer-chat-box");
  const history = stateData.chat_history || [];
  const markup = history.map(m => {
    const isCaller = m.role === "patient";
    const lines = String(m.text || "").split("\n")
      .map(line => `<div class="msg-line" dir="auto">${escapeHTML(line)}</div>`).join("");
    return `<div class="msg ${isCaller ? "caller" : "receptionist"}"><span class="msg-role">${isCaller ? "شما" : "منشی کلینیک"}</span>${lines}</div>`;
  }).join("");
  if (box.innerHTML !== markup) {
    box.innerHTML = markup || '<p class="empty-note">در حال آماده‌سازی تماس…</p>';
    box.scrollTop = box.scrollHeight;
  }

  const voiceActive = Boolean(voiceState.session);
  byId("customer-chat-input").disabled = voiceActive || writing;
  byId("customer-send-btn").disabled = voiceActive || writing;
  byId("customer-new-call").disabled = voiceActive || writing;
  byId("apply-phone-btn").disabled = voiceActive || writing;
  byId("preset-new-btn").disabled = voiceActive || writing;
  byId("preset-returning-btn").disabled = voiceActive || writing;
  for (const btn of byId("customer-chips").querySelectorAll("button")) btn.disabled = voiceActive || writing;
  for (const btn of byId("customer-doctors-list").querySelectorAll(".slot-chip")) btn.disabled = voiceActive || writing;

  renderVoiceStage();
}

async function refreshCustomerState() {
  if (reading) {
    refreshQueued = true;
    return;
  }
  reading = true;
  try {
    const query = activePhone ? `?phone=${encodeURIComponent(activePhone)}` : "";
    const res = await fetch(`/api/customer/state${query}`, {
      headers: {
        "X-Clinic-Call-ID": callId,
        "X-Clinic-Source": "customer",
        Accept: "application/json",
      },
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    stateData = await res.json();
    renderPortal();
  } catch {
    byId("customer-connection").dataset.status = "error";
    byId("customer-connection-text").textContent = "خطا در ارتباط با سرور";
  } finally {
    reading = false;
    if (refreshQueued) {
      refreshQueued = false;
      void refreshCustomerState();
    }
  }
}

async function sendTextMessage(message, clearInput = false) {
  const text = String(message || "").trim();
  if (!text || writing || voiceState.session) return;
  writing = true;
  renderPortal();
  try {
    const data = await apiPost("/api/chat", { message: text, caller_id: activePhone || "09129998877" });
    if (stateData) stateData.chat_history = data.history || [];
    if (clearInput) byId("customer-chat-input").value = "";
  } catch (err) {
    showToast(err?.message || "ارسال پیام انجام نشد.", "error");
  } finally {
    writing = false;
    await refreshCustomerState();
  }
}

async function resetCustomerCall(phoneOverride = null) {
  if (writing || voiceState.session) return;
  if (phoneOverride !== null) {
    activePhone = normalizeDigits(phoneOverride);
    if (activePhone) sessionStorage.setItem("salamat_customer_phone", activePhone);
    else sessionStorage.removeItem("salamat_customer_phone");
    byId("customer-phone").value = activePhone;
  }
  writing = true;
  renderPortal();
  try {
    const data = await apiPost("/api/call_reset", { caller_id: activePhone || "09129998877" });
    if (stateData) stateData.chat_history = data.history || [];
    showToast(activePhone ? `شماره ${activePhone} تنظیم و تماس جدید آغاز شد.` : "تماس جدید آغاز شد.");
  } catch (err) {
    showToast(err?.message || "شروع تماس انجام نشد.", "error");
  } finally {
    writing = false;
    await refreshCustomerState();
  }
}

// ---- Voice WebSocket + PCM Audio Handling ----
function stopSounds(session) {
  session.endingId = null;
  session.hadAudio = false;
  if (session.beep) {
    session.beep.onended = null;
    try { session.beep.stop(); } catch {}
    session.beep = null;
  }
  for (const src of session.sources) {
    src.onended = null;
    try { src.stop(); } catch {}
  }
  session.sources.clear();
  session.nextTime = 0;
}

function stopVoiceCall(session, error = "") {
  if (voiceState.session !== session) return;
  voiceState.session = null;
  voiceState.phase = "idle";
  byId("voice-stage").style.setProperty("--mic-level", "0");
  session.node?.disconnect();
  session.stream?.getTracks().forEach(t => t.stop());
  stopSounds(session);
  session.context?.close().catch(() => {});
  if (session.socket && session.socket.readyState < WebSocket.CLOSING) session.socket.close();
  renderPortal();
  void refreshCustomerState();
  if (error) showToast(error, "error");
}

function playReadyBeep(session, onDone) {
  try {
    const ctx = session.context;
    if (!ctx || ctx.state === "closed") { onDone(); return; }
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    const start = Math.max(session.nextTime, ctx.currentTime) + 0.03;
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

function playCommitTone(session) {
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
      if (voiceState.session === session && session.socket.readyState === WebSocket.OPEN) {
        session.socket.send(JSON.stringify({ type: "played", id }));
      }
    };
    if (shouldBeep) playReadyBeep(session, notify);
    else notify();
  }
}

function playAudioChunk(session, bufferData) {
  session.hadAudio = true;
  const view = new DataView(bufferData);
  const rate = view.getUint32(4, true);
  const count = (bufferData.byteLength - 8) / 2;
  const audioBuf = session.context.createBuffer(1, count, rate);
  const samples = audioBuf.getChannelData(0);
  for (let i = 0; i < count; i++) samples[i] = view.getInt16(8 + i * 2, true) / 32768;
  const src = session.context.createBufferSource();
  src.buffer = audioBuf;
  src.connect(session.context.destination);
  const start = Math.max(session.nextTime, session.context.currentTime + 0.02);
  session.nextTime = start + audioBuf.duration;
  src.onended = () => {
    session.sources.delete(src);
    reportPlayed(session);
  };
  session.sources.add(src);
  src.start(start);
}

function computePcmLevel(arrayBuffer) {
  const samples = new Int16Array(arrayBuffer);
  if (!samples.length) return 0;
  let sum = 0;
  for (let i = 0; i < samples.length; i++) {
    const norm = samples[i] / 32768;
    sum += norm * norm;
  }
  const rms = Math.sqrt(sum / samples.length);
  return Math.min(1, rms * 6);
}

async function startVoiceCall() {
  if (!stateData || writing || voiceState.session) return;
  if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia || !window.AudioContext) {
    showToast("برای استفاده از میکروفون، صفحه را با HTTPS یا localhost باز کنید.", "error");
    return;
  }

  const phoneVal = normalizeDigits(byId("customer-phone").value);
  if (phoneVal) {
    activePhone = phoneVal;
    sessionStorage.setItem("salamat_customer_phone", activePhone);
  }

  const session = { sources: new Set(), nextTime: 0, endingId: null, hadAudio: false, beep: null };
  voiceState.session = session;
  voiceState.phase = "connecting";
  renderPortal();

  try {
    session.context = new AudioContext();
    await session.context.resume();
    if (!session.context.audioWorklet || session.context.sampleRate < 16000) throw new Error("audio unavailable");
    await session.context.audioWorklet.addModule("/assets/pcm-worklet.js");
    if (voiceState.session !== session) return;

    const stream = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: false },
    });
    if (voiceState.session !== session) {
      stream.getTracks().forEach(t => t.stop());
      return;
    }

    session.stream = stream;
    const source = session.context.createMediaStreamSource(stream);
    const node = new AudioWorkletNode(session.context, "clinic-pcm", { outputChannelCount: [1] });
    session.node = node;

    const wsUrl = new URL("/api/local-voice", location.href);
    wsUrl.protocol = location.protocol === "https:" ? "wss:" : "ws:";
    const socket = new WebSocket(wsUrl);
    session.socket = socket;
    socket.binaryType = "arraybuffer";

    socket.onopen = () => {
      socket.send(JSON.stringify({
        call_id: callId,
        caller_id: activePhone || "09129998877",
        returning: false,
        source: "customer",
      }));
    };

    socket.onmessage = ({ data }) => {
      if (voiceState.session !== session) return;
      if (typeof data !== "string") {
        playAudioChunk(session, data);
        return;
      }
      const msg = JSON.parse(data);
      if (msg.type === "ready") {
        session.connected = true;
        source.connect(node).connect(session.context.destination);
        renderVoiceStage();
      } else if (msg.type === "call") {
        if (stateData && msg.data?.history) stateData.chat_history = msg.data.history;
        renderPortal();
        void refreshCustomerState();
      } else if (msg.type === "phase") {
        voiceState.phase = msg.status;
        renderVoiceStage();
      } else if (msg.type === "stop_audio") {
        stopSounds(session);
      } else if (msg.type === "speech_captured") {
        playCommitTone(session);
      } else if (msg.type === "speech_end") {
        session.endingId = msg.id;
        reportPlayed(session);
      } else if (msg.type === "speech_error") {
        showToast(`خطا در سرویس صوتی (${msg.detail})`, "error");
      }
    };

    socket.onclose = event => {
      const msg = event.code === 1000
        ? ""
        : "تماس صوتی قطع شد. اتصال سرور یا اشغال نبودن خط صوتی را بررسی کنید.";
      stopVoiceCall(session, msg);
    };

    node.port.onmessage = ({ data }) => {
      if (!session.connected || socket.readyState !== WebSocket.OPEN) return;
      if (voiceState.phase === "listening") {
        byId("voice-stage").style.setProperty("--mic-level", computePcmLevel(data).toFixed(3));
      }
      if (socket.bufferedAmount > 512 * 1024) {
        stopVoiceCall(session, "ارتباط صوتی کند است.");
      } else if (socket.bufferedAmount <= 64 * 1024) {
        socket.send(data);
      }
    };
  } catch {
    stopVoiceCall(session, "میکروفون در دسترس نیست. مجوز مرورگر را بررسی کنید.");
  }
}

// ---- Events ----
const headerDashLink = document.querySelector(".header-link");
if (headerDashLink && location.hostname !== "127.0.0.1" && location.hostname !== "localhost") {
  headerDashLink.hidden = true;
}

byId("customer-phone").value = activePhone;

byId("caller-form").addEventListener("submit", event => {
  event.preventDefault();
  const raw = normalizeDigits(byId("customer-phone").value);
  if (raw && (raw.length < 7 || raw.length > 15)) {
    showToast("شماره تماس معتبر وارد کنید (۷ تا ۱۵ رقم).", "error");
    return;
  }
  void resetCustomerCall(raw || "");
});

byId("preset-new-btn").addEventListener("click", () => { void resetCustomerCall("09129998877"); });
byId("preset-returning-btn").addEventListener("click", () => { void resetCustomerCall("09121112233"); });
byId("customer-new-call").addEventListener("click", () => { void resetCustomerCall(null); });

byId("customer-voice-toggle").addEventListener("click", () => {
  if (voiceState.session) stopVoiceCall(voiceState.session);
  else void startVoiceCall();
});

byId("customer-voice-send").addEventListener("click", () => {
  const socket = voiceState.session?.socket;
  if (socket && socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ type: "commit" }));
});

window.addEventListener("keydown", event => {
  if (event.code !== "Space" || event.repeat || event.ctrlKey || event.altKey || event.metaKey) return;
  const tag = document.activeElement?.tagName;
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "BUTTON") return;
  const socket = voiceState.session?.socket;
  if (socket && socket.readyState === WebSocket.OPEN && voiceState.phase === "listening") {
    event.preventDefault();
    socket.send(JSON.stringify({ type: "commit" }));
  }
});

byId("customer-chat-form").addEventListener("submit", event => {
  event.preventDefault();
  void sendTextMessage(byId("customer-chat-input").value, true);
});

byId("customer-chips").addEventListener("click", event => {
  const btn = event.target.closest("[data-msg]");
  if (btn) void sendTextMessage(btn.dataset.msg);
});

byId("customer-doctors-list").addEventListener("click", event => {
  const btn = event.target.closest("[data-slot-msg]");
  if (btn) void sendTextMessage(btn.dataset.slotMsg);
});

window.addEventListener("pagehide", () => {
  if (voiceState.session) stopVoiceCall(voiceState.session);
});

fetch("/api/voice-capabilities").then(r => r.json()).then(data => {
  voiceState.available = data.local_voice === true;
  voiceState.engine = data.engine || "";
  renderVoiceStage();
}).catch(() => {});

void refreshCustomerState();
setInterval(() => { if (!document.hidden) void refreshCustomerState(); }, 1500);
document.addEventListener("visibilitychange", () => { if (!document.hidden) void refreshCustomerState(); });
