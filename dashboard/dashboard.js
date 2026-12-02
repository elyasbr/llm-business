"use strict";

const byId = id => document.getElementById(id);
const pages = [...document.querySelectorAll("[data-page]")];
const navigation = [...document.querySelectorAll("[data-route]")];
const localeButtons = [...document.querySelectorAll("[data-locale]")];
const languageButtons = [...document.querySelectorAll("[data-choice]")];
const staticCopy = [
  ...[...document.querySelectorAll("[data-en]")].map(node => ({
    fa: node.textContent.trim(),
    en: node.dataset.en,
    apply: text => { node.textContent = text; },
  })),
  ...[...document.querySelectorAll("[data-en-label]")].map(node => ({
    fa: node.getAttribute("aria-label"),
    en: node.dataset.enLabel,
    apply: text => node.setAttribute("aria-label", text),
  })),
  ...[...document.querySelectorAll("[data-en-placeholder]")].map(node => ({
    fa: node.placeholder,
    en: node.dataset.enPlaceholder,
    apply: text => { node.placeholder = text; },
  })),
];

const callId = Array.from(crypto.getRandomValues(new Uint8Array(16)),
  byte => byte.toString(16).padStart(2, "0")).join("");
const demoCallers = { new: "09129998877", returning: "09121112233" };
const lastMarkup = new Map();
const persianMonths = "فروردین اردیبهشت خرداد تیر مرداد شهریور مهر آبان آذر دی بهمن اسفند".split(" ");
const englishMonths = "farvardin ordibehesht khordad tir mordad shahrivar mehr aban azar dey bahman esfand".split(" ");
const initialCall = { language: "fa", history: [] };

let locale;
let route = "overview";
let snapshot = null;
let call = initialCall;
let activeScenario = "new";
let connection = "loading";
let reading = false;
let refreshQueued = false;
let writing = false;
let writeVersion = 0;
let recognition = null;
let toastTimer;

const t = (fa, en) => locale === "en" ? en : fa;
const ietfLocale = () => t("fa-IR", "en-US");
const num = (value, digits = 0) => Number(value).toLocaleString(ietfLocale(), { maximumFractionDigits: digits });
const count = (value, faUnit, enOne, enMany) => `${num(value)} ${t(faUnit, value === 1 ? enOne : enMany)}`;
const milliseconds = value => `${num(value, 2)} ms`;
const valueFor = (record, field, language = locale) =>
  (language === "en" ? record[`${field}_en`] || record[field] : record[field]) ?? "";
const isOpen = slot => slot.status === "OPEN" && Number(slot.booked_count) < Number(slot.capacity);
const statusCopy = new Map([
  ["OPEN", ["آزاد", "Open", "positive"]],
  ["FULL", ["تکمیل", "Full", "neutral"]],
  ["CONFIRMED", ["قطعی", "Confirmed", "positive"]],
  ["CANCELLED", ["لغوشده", "Cancelled", "cancelled"]],
]);

function escapeHTML(value) {
  const entities = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
  return String(value ?? "").replace(/[&<>"']/g, character => entities[character]);
}

function paint(id, markup) {
  if (lastMarkup.get(id) === markup) return false;
  byId(id).innerHTML = markup;
  lastMarkup.set(id, markup);
  return true;
}

function showText(id, text) {
  const node = byId(id);
  if (node.textContent !== String(text)) node.textContent = text;
}

function normalizeSearch(value) {
  return String(value ?? "").toLowerCase()
    .replace(/[۰-۹٠-٩]/g, digit => String(digit.charCodeAt(0) & 15))
    .replace(/ي/g, "ی").replace(/ك/g, "ک").replace(/\u200c/g, " ").trim();
}

function jalaliSortKey(value) {
  const date = normalizeSearch(value);
  const numericDate = date.match(/^(\d{4})[\/-](\d{1,2})[\/-](\d{1,2})$/);
  if (numericDate) return Number(numericDate[1]) * 10000 + Number(numericDate[2]) * 100 + Number(numericDate[3]);
  const words = date.match(/^(\d{1,2})\s+(\S+)\s+(\d{4})$/);
  if (!words) return Infinity;
  const month = Math.max(persianMonths.indexOf(words[2]), englishMonths.indexOf(words[2])) + 1;
  return month ? Number(words[3]) * 10000 + month * 100 + Number(words[1]) : Infinity;
}

function orderedSlots(slots) {
  return [...slots].sort((a, b) =>
    (jalaliSortKey(a.jalali_date) - jalaliSortKey(b.jalali_date)) ||
    normalizeSearch(a.jalali_date).localeCompare(normalizeSearch(b.jalali_date), "fa", { numeric: true }) ||
    normalizeSearch(a.time_str).localeCompare(normalizeSearch(b.time_str), "en", { numeric: true }) ||
    String(a.slot_id).localeCompare(String(b.slot_id), "en", { numeric: true }));
}

function setLocale() {
  if (locale === "fa") return;
  locale = "fa";
  const root = document.documentElement;
  root.lang = "fa";
  root.dir = "rtl";
  document.title = "داشبورد کلینیک سلامت";
  for (const content of staticCopy) content.apply(content.fa);
}

function savedLocale() {
  return "fa";
}

function showRoute(initial = false) {
  const hash = location.hash.slice(1);
  if (hash === "main") return;
  const requested = pages.some(page => page.dataset.page === hash) ? hash : "overview";
  const changed = route !== requested;
  route = requested;
  for (const page of pages) page.hidden = page.dataset.page !== route;
  for (const item of navigation) {
    if (item.dataset.route === route) item.setAttribute("aria-current", "page");
    else item.removeAttribute("aria-current");
  }
  const host = byId(route === "call" ? "call-host" : "overview-call-host");
  const callPanel = byId("call-panel");
  if (callPanel.parentElement !== host) host.append(callPanel, byId("voice-title").closest(".voice-panel"));
  render();
  if (changed && !initial) {
    window.scrollTo(0, 0);
    byId("main").focus({ preventScroll: true });
  }
}

function badge(status) {
  const [fa, en, style] = statusCopy.get(status) ?? [status || "—", status || "—", "neutral"];
  return `<span class="badge ${style}">${escapeHTML(t(fa, en))}</span>`;
}

function emptyRow(columns, message) {
  return `<tr><td class="empty-state" colspan="${columns}">${escapeHTML(message)}</td></tr>`;
}

function metric(id, measure, unit = "") {
  if (measure == null) {
    paint(id, "—");
    return;
  }
  paint(id, escapeHTML(measure) + (unit ? `<small>${escapeHTML(unit)}</small>` : ""));
}

function patientName(booking) {
  return [valueFor(booking, "first_name"), valueFor(booking, "last_name")].filter(Boolean).join(" ");
}

function appointmentDate(record) {
  return [valueFor(record, "day_name"), valueFor(record, "jalali_date")].filter(Boolean).join(" ");
}

function dateAndTimeCell(record) {
  return `<bdi class="strong-text">${escapeHTML(valueFor(record, "time_str"))}</bdi>
          <span class="detail-line">${escapeHTML(appointmentDate(record))}</span>`;
}

function doctorInitials(name) {
  const initials = name.replace(/^(?:دکتر|dr\.?)\s+/i, "").trim().split(/\s+/)
    .filter(Boolean).slice(0, 2).map(word => [...word][0]).join("");
  return initials.toUpperCase();
}

function renderAvailability(doctors, slots) {
  const rows = doctors.map(doctor => {
    const clinicianSlots = slots.filter(slot => slot.doctor_id === doctor.doctor_id);
    const open = clinicianSlots.filter(isOpen).length;
    const total = clinicianSlots.length;
    const percent = total ? 100 * open / total : 0;
    const name = valueFor(doctor, "name");
    const specDesc = valueFor(doctor, "specialty_description");
    const capacity = t(`${num(open)} نوبت آزاد از ${num(total)}`, `${num(open)} of ${num(total)} slots open`);
    return `<button type="button" class="availability-row" data-schedule-doctor="${escapeHTML(doctor.doctor_id)}"
      aria-label="${escapeHTML(`${name} · ${capacity}`)}">
      <span class="doctor-label">
        <span class="avatar" aria-hidden="true">${escapeHTML(doctorInitials(name))}</span>
        <span><strong><bdi>${escapeHTML(name)}</bdi></strong>
          <span class="detail-line"><code dir="ltr">${escapeHTML(doctor.business_code || "")}</code> · <bdi>${escapeHTML(valueFor(doctor, "specialty"))}</bdi></span>
          ${specDesc ? `<span class="detail-line"><bdi>${escapeHTML(specDesc)}</bdi></span>` : ""}</span>
      </span>
      <span class="availability-track ${total ? "" : "empty"}" aria-hidden="true"><span style="--fill:${percent}%"></span></span>
      <bdi class="availability-count" aria-hidden="true">${num(open)} / ${num(total)}</bdi>
    </button>`;
  }).join("");
  paint("availability-list", rows || `<p class="empty-state">${t("پزشکی در دیتابیس ثبت نشده است.", "No doctors are listed.")}</p>`);
}

function renderBookingsTable(bookings, compact = false) {
  const rows = bookings.map(booking => {
    const name = escapeHTML(patientName(booking) || "—");
    const doctor = escapeHTML(valueFor(booking, "doctor_name"));
    const key = escapeHTML(booking.tracking_code);
    const patient = compact
      ? `<button class="text-link table-button" type="button" data-booking="${key}"><bdi>${name}</bdi></button>
        <span class="detail-line"><bdi>${doctor}</bdi></span>`
      : `<bdi class="strong-text">${name}</bdi>`;
    return `<tr><td>${patient}</td>
      ${compact ? "" : `<td><bdi>${doctor}</bdi><span class="detail-line"><bdi>${escapeHTML(valueFor(booking, "specialty"))}</bdi></span></td>`}
      <td>${dateAndTimeCell(booking)}</td>
      <td>${badge(booking.status)}</td>
      ${compact ? "" : `<td><button class="tracking-button" type="button" data-booking="${key}"><code dir="ltr">${key}</code></button></td>`}
    </tr>`;
  }).join("");
  const message = compact
    ? t("هنوز رزروی ثبت نشده است.", "No bookings yet.")
    : t("رزروی مطابق جستجو یا فیلترها پیدا نشد.", "No bookings match these filters.");
  paint(compact ? "recent-bookings" : "booking-rows", rows || emptyRow(compact ? 3 : 5, message));
}

function toolLabel(tool) {
  const labels = {
    search_doctors: ["جستجوی پزشکان", "Search doctors"],
    get_available_slots: ["بررسی زمان‌های آزاد", "Check availability"],
    lookup_patient: ["جستجوی بیمار", "Look up patient"],
    validate_booking_info: ["اعتبارسنجی رزرو", "Validate booking"],
    book_appointment: ["ثبت رزرو", "Book appointment"],
    cancel_booking: ["لغو رزرو", "Cancel booking"],
    update_patient_info: ["اصلاح نام بیمار", "Update patient name"],
  };
  return Object.prototype.hasOwnProperty.call(labels, tool) ? t(...labels[tool]) : String(tool || "—");
}

function renderOverview(data) {
  const { doctors, slots, bookings, sla } = data;
  const open = slots.filter(isOpen).length;
  const confirmed = bookings.filter(booking => booking.status === "CONFIRMED").length;
  const cancelled = bookings.filter(booking => booking.status === "CANCELLED").length;
  const branches = new Set(doctors.map(doctor => doctor.branch).filter(Boolean)).size;
  const sorted = orderedSlots(slots);
  const first = sorted[0] && valueFor(sorted[0], "jalali_date");
  const lastSlot = sorted[sorted.length - 1];
  const last = lastSlot && valueFor(lastSlot, "jalali_date");
  const period = first && last && first !== last ? `${first} – ${last}` : first;
  showText("schedule-period", period ? `${t("بازهٔ برنامه", "Schedule")} · ${period}` : t("برنامهٔ نوبت‌ها خالی است.", "No slots scheduled."));
  metric("open-count", num(open));
  metric("booking-count", num(confirmed));
  metric("doctor-count", num(doctors.length));
  metric("latency-count", sla.total_tool_calls ? num(sla.avg_latency_ms, 2) : null, "ms");
  showText("open-caption", count(slots.length, "نوبت در برنامه", "scheduled slot", "scheduled slots"));
  showText("booking-caption", count(cancelled, "لغوشده", "cancelled", "cancelled"));
  showText("doctor-caption", count(branches, "شعبه", "branch", "branches"));
  showText("latency-caption", sla.total_tool_calls
    ? t(`هدف کمتر از ${milliseconds(sla.target_ms)}`, `Target under ${milliseconds(sla.target_ms)}`)
    : t("هنوز ابزاری اجرا نشده است", "No tool calls yet"));
  renderAvailability(doctors, slots);
  renderBookingsTable(bookings.slice(0, 5), true);
}

function setOptions(id, options, emptyLabel) {
  const select = byId(id);
  const selected = select.value;
  const entries = [["", emptyLabel], ...options];
  const markup = entries.map(([key, label]) =>
    `<option value="${escapeHTML(key)}">${escapeHTML(label)}</option>`).join("");
  if (paint(id, markup)) select.value = entries.some(([key]) => key === selected) ? selected : "";
}

function renderSchedule(data) {
  const { doctors, slots } = data;
  const dateOptions = new Map(orderedSlots(slots).map(slot => [slot.jalali_date, valueFor(slot, "jalali_date")]));
  setOptions("doctor-filter", doctors.map(doctor => [doctor.doctor_id, valueFor(doctor, "name")]), t("همهٔ پزشکان", "All doctors"));
  setOptions("date-filter", [...dateOptions], t("همهٔ تاریخ‌ها", "All dates"));
  const doctorId = byId("doctor-filter").value;
  const date = byId("date-filter").value;
  const availability = byId("slot-status-filter").value;
  const results = orderedSlots(slots.filter(slot =>
    (!doctorId || doctorId === slot.doctor_id) &&
    (!date || date === slot.jalali_date) &&
    (!availability || availability === (isOpen(slot) ? "OPEN" : "FULL"))));
  showText("schedule-summary", count(slots.filter(isOpen).length, "نوبت آزاد", "open slot", "open slots"));
  showText("slot-count", t(`${num(results.length)} از ${num(slots.length)} نوبت`, `${num(results.length)} of ${num(slots.length)} slots`));
  const doctorById = new Map(doctors.map(doctor => [doctor.doctor_id, doctor]));
  const rows = results.map(slot => {
    const doctor = doctorById.get(slot.doctor_id) || {};
    const fee = doctor.visit_fee_toman == null ? "" : `${num(doctor.visit_fee_toman)} ${t("تومان", "toman")}`;
    const detail = [valueFor(doctor, "branch"), fee].filter(Boolean).join(" · ");
    return `<tr>
      <td>${dateAndTimeCell(slot)}</td>
      <td><bdi class="strong-text">${escapeHTML(valueFor(slot, "doctor_name"))}</bdi>
        <span class="detail-line"><bdi>${escapeHTML(detail)}</bdi></span></td>
      <td><code dir="ltr">${escapeHTML(slot.slot_id)}</code></td>
      <td><bdi>${num(slot.booked_count)} / ${num(slot.capacity)}</bdi></td>
      <td>${badge(isOpen(slot) ? "OPEN" : "FULL")}</td>
    </tr>`;
  }).join("");
  paint("schedule-rows", rows || emptyRow(5, t("نوبتی مطابق فیلترها پیدا نشد.", "No slots match these filters.")));
}

function renderBookings(data) {
  const { bookings } = data;
  const status = byId("booking-status-filter").value;
  const query = normalizeSearch(byId("booking-search").value);
  const results = bookings.filter(booking => {
    if (status && booking.status !== status) return false;
    if (!query) return true;
    const nameFa = `${booking.first_name} ${booking.last_name}`;
    const nameEn = `${booking.first_name_en || booking.first_name} ${booking.last_name_en || booking.last_name}`;
    return [nameFa, nameEn, booking.phone, booking.national_id, booking.tracking_code, booking.doctor_name, booking.doctor_name_en]
      .some(value => normalizeSearch(value).includes(query));
  });
  showText("bookings-summary", count(bookings.filter(entry => entry.status === "CONFIRMED").length, "رزرو قطعی", "confirmed booking", "confirmed bookings"));
  showText("booking-result-count", t(`${num(results.length)} از ${num(bookings.length)} رزرو`, `${num(results.length)} of ${num(bookings.length)} bookings`));
  renderBookingsTable(results);
}

function renderActivity(data) {
  const { sla, tool_logs: logs } = data;
  const used = sla.total_tool_calls > 0;
  metric("total-tools", num(sla.total_tool_calls));
  metric("average-tools", used ? num(sla.avg_latency_ms, 2) : null, "ms");
  metric("max-tools", used ? num(sla.max_latency_ms, 2) : null, "ms");
  showText("tool-result-count", count(logs.length, "فراخوانی", "call", "calls"));
  const rows = logs.map(log => {
    const time = String(log.created_at || "").match(/\d\d:\d\d:\d\d/)?.[0] || "—";
    const slow = log.latency_ms >= sla.target_ms;
    const result = statusCopy.has(log.result_summary)
      ? badge(log.result_summary) : `<bdi>${escapeHTML(log.result_summary)}</bdi>`;
    return `<tr>
      <td><bdi class="mono">${time}</bdi></td>
      <td><span class="strong-text">${escapeHTML(toolLabel(log.tool_name))}</span>
          <code dir="ltr" class="detail-line">${escapeHTML(log.tool_name)}</code></td>
      <td class="tool-result">${result}</td>
      <td><span class="badge ${slow ? "warning" : "neutral"}">${milliseconds(log.latency_ms)}</span></td>
      <td><button class="text-link table-button" type="button" data-log="${escapeHTML(log.log_id)}">${t("جزئیات", "Details")}</button></td>
    </tr>`;
  }).join("");
  paint("tool-rows", rows || emptyRow(5, t("هنوز ابزاری اجرا نشده است.", "No tools have run yet.")));
}

function renderDoctorsPage(data) {
  const { doctors, server_info: info = {} } = data;
  showText("doctors-page-summary", count(doctors.length, "پزشک ثبت‌شده با کد یکتا و شرح تخصص", "registered doctor with unique code", "registered doctors with unique codes"));
  showText("server-info-name", valueFor(info, "service_name") || "—");
  showText("server-info-summary", valueFor(info, "summary") || "—");
  const caps = Array.isArray(info.capabilities) ? info.capabilities : [];
  paint("server-capabilities", caps.map(item => `
    <article class="capability-card">
      <strong><bdi>${escapeHTML(valueFor(item, "title"))}</bdi></strong>
      <span><bdi>${escapeHTML(valueFor(item, "description"))}</bdi></span>
    </article>`).join(""));

  showText("doctor-list-count", count(doctors.length, "پزشک", "doctor", "doctors"));
  const rows = doctors.map(doc => {
    const fee = doc.visit_fee_toman == null ? "—" : `${num(doc.visit_fee_toman)} ${t("تومان", "toman")}`;
    const desc = valueFor(doc, "specialty_description") || valueFor(doc, "bio");
    return `<tr>
      <td><span class="code-pill" dir="ltr">${escapeHTML(doc.business_code || "—")}</span></td>
      <td><bdi class="strong-text">${escapeHTML(valueFor(doc, "name"))}</bdi>
          <code dir="ltr" class="detail-line">${escapeHTML(doc.doctor_id)}</code></td>
      <td><bdi class="strong-text">${escapeHTML(valueFor(doc, "specialty"))}</bdi>
          <span class="detail-line"><bdi>${escapeHTML(desc)}</bdi></span></td>
      <td><bdi>${escapeHTML(valueFor(doc, "branch"))}</bdi>
          <span class="detail-line"><bdi>${escapeHTML(fee)}</bdi></span></td>
      <td><button class="text-link table-button" type="button" data-edit-doctor="${escapeHTML(doc.doctor_id)}">${t("ویرایش", "Edit")}</button></td>
    </tr>`;
  }).join("");
  paint("doctor-rows", rows || emptyRow(5, t("پزشکی ثبت نشده است.", "No doctors stored yet.")));

  const endpoints = [
    ["GET", "/api/v1/health", "وضعیت سلامت سرور و آمار لحظه‌ای"],
    ["GET", "/api/v1/openapi.json", "مشخصات OpenAPI 3.0 وب‌سرویس"],
    ["GET|PUT", "/api/v1/service-info", "دریافت یا ویرایش کاربردهای سرور"],
    ["GET|POST", "/api/v1/doctors", "جستجو (?q=) و ثبت پزشک با کد کسب‌وکار یکتا"],
    ["GET|PUT|DELETE", "/api/v1/doctors/{code}", "دریافت، ویرایش یا حذف با شناسه/کد"],
    ["GET|POST", "/api/v1/slots", "مشاهده یا ثبت نوبت جدید"],
    ["DELETE", "/api/v1/slots/{slot_id}", "حذف نوبت آزاد"],
    ["GET|POST", "/api/v1/bookings", "فهرست یا ثبت قطعی نوبت با کد ملی"],
    ["POST", "/api/v1/bookings/{code}/cancel", "لغو نوبت با کد پیگیری NOBAT"],
    ["GET", "/api/v1/patients", "فهرست بیماران ثبت‌شده"],
    ["PUT", "/api/v1/patients/{phone}", "اصلاح نام بیمار در دیتابیس"],
    ["POST", "/api/v1/chat", "گفت‌وگو با منشی هوشمند فارسی از طریق API"],
  ];
  paint("api-endpoints-list", endpoints.map(([method, path, desc]) => `
    <div class="endpoint-row">
      <span class="code-pill" dir="ltr">${escapeHTML(method)}</span>
      <code dir="ltr">${escapeHTML(path)}</code>
      <span class="endpoint-desc"><bdi>${escapeHTML(desc)}</bdi></span>
    </div>`).join(""));
}

function renderVoice(session = {}, customerCall = null) {
  const status = session.status;
  const model = session.model || "";
  const local = /^ReceptionistCallAgent\b/.test(model);
  const localAudio = session.engine === "local-voice";
  const geminiSpeech = session.engine === "gemini-speech";
  const standalone = status === "STANDALONE";
  const sessionCopy = {
    STANDALONE: ["بدون تماس", "No session", "neutral"],
    READY: ["آمادهٔ اتصال", "Ready", "neutral"],
    CONNECTING: ["در حال اتصال", "Connecting", "warning"],
    CONNECTED: local ? ["شبیه‌ساز ترمینال", "Terminal simulator", "neutral"]
      : localAudio ? ["تماس محلی", "Local call", "positive"] : ["متصل", "Connected", "positive"],
    DISCONNECTED: ["قطع‌شده", "Disconnected", "neutral"],
  };
  const [fa, en, color] = sessionCopy[status] || ["—", "—", "neutral"];
  showText("voice-state", t(fa, en));
  byId("voice-state").className = `badge ${color}`;
  showText("voice-model", standalone ? "—" : model || "—");
  const hasAudioMetrics = Boolean(status && !standalone && !local);
  const audio = seconds => `${Number(seconds || 0).toFixed(1)} s`;
  showText("voice-audio", hasAudioMetrics ? `${audio(session.input_audio_seconds)} / ${audio(session.output_audio_seconds)}` : "—");
  showText("voice-cost", hasAudioMetrics && !localAudio && !geminiSpeech ? `$${Number(session.estimated_cost_usd || 0).toFixed(5)}` : "—");
  showText("voice-caller", standalone ? "—" : session.caller_id || "—");
  const sourceEl = byId("voice-source");
  if (sourceEl) {
    const srcText = standalone || local ? "—"
      : session.source === "customer" ? "پرتال مشتری (/customer)"
        : session.source === "dashboard" ? "شبیه‌ساز داشبورد" : "—";
    showText("voice-source", srcText);
  }
  const remoteBox = byId("remote-access-box");
  if (remoteBox) {
    const urls = session.remote_urls || {};
    const items = [];
    if (urls.public_customer_url) {
      items.push(["لینک اینترنتی (موبایل / دستگاه دیگر)", urls.public_customer_url]);
    }
    if (Array.isArray(urls.lan_https)) {
      for (const u of urls.lan_https.slice(0, 2)) {
        items.push(["لینک شبکه داخلی (Wi-Fi HTTPS)", u]);
      }
    }
    remoteBox.hidden = !items.length && urls.tunnel_status !== "starting";
    showText(
      "remote-tunnel-status",
      urls.tunnel_status === "ready" ? "تونل آنلاین آماده است"
        : urls.tunnel_status === "starting" ? "در حال ساخت لینک اینترنتی…"
          : "",
    );
    const listMarkup = items.map(([label, url]) => `
      <div class="remote-url-row">
        <span class="detail-line">${escapeHTML(label)}</span>
        <div class="remote-url-actions">
          <a class="remote-url-code" href="${escapeHTML(url)}" target="_blank" rel="noopener" dir="ltr">${escapeHTML(url)}</a>
          <button class="button button-small button-secondary" type="button" data-copy-url="${escapeHTML(url)}">کپی</button>
        </div>
      </div>`).join("");
    paint("remote-url-list", listMarkup);
  }
  const liveBox = byId("customer-live-box");
  if (liveBox) {
    const custHistory = Array.isArray(customerCall?.history) ? customerCall.history : [];
    liveBox.hidden = !custHistory.length;
    if (custHistory.length) {
      showText("customer-live-meta", `${customerCall.caller_id || ""} · ${customerCall.updated_at || ""}`);
      const recent = custHistory.slice(-6).map(item => {
        const isCaller = item.role === "patient";
        return `<div class="customer-live-item ${isCaller ? "caller" : ""}">
          <strong>${isCaller ? "بیمار" : "منشی"}:</strong>
          <span><bdi>${escapeHTML(item.text)}</bdi></span>
        </div>`;
      }).join("");
      if (paint("customer-live-log", recent)) {
        const logNode = byId("customer-live-log");
        logNode.scrollTop = logNode.scrollHeight;
      }
    }
  }
}

function renderExamples() {
  if (!call.language || !snapshot) return;
  const inCall = (fa, en) => call.language === "en" ? en : fa;
  const slot = orderedSlots(snapshot.slots).find(isOpen);
  const doctor = snapshot.doctors.find(entry => entry.doctor_id === slot?.doctor_id) || snapshot.doctors[0];
  const name = doctor && valueFor(doctor, "name", call.language);
  const examples = [
    [t("زمان‌های آزاد", "Check availability"), name
      ? inCall(`برای ${name} وقت می‌خواهم`, `I need an appointment with ${name}`)
      : inCall("نوبت آزاد دارید؟", "What appointments are open?")],
  ];
  if (slot) examples.push([`${t("انتخاب", "Choose")} ${slot.slot_id}`, slot.slot_id]);
  examples.push(
    [t("اطلاعات بیمار نمونه", "Use demo patient"), inCall("سارا احمدی کد ملی 0098765432", "Sara Ahmadi, national ID 0098765432")],
    [t("تأیید رزرو", "Confirm booking"), inCall("بله، تأیید می‌کنم", "Yes, I confirm")],
  );
  paint("example-chips", examples.map(([label, message]) =>
    `<button type="button" data-example="${escapeHTML(message)}">${escapeHTML(label)}</button>`).join(""));
}

function renderCall() {
  const language = "fa";
  const voice = window.clinicLocalVoice;
  const voiceActive = Boolean(voice?.session);
  byId("call-examples").hidden = voiceActive;
  byId("mic-btn").hidden = Boolean(voice?.available);
  byId("chat-input").placeholder = "پیام خود را بنویسید";

  const listening = "در حال شنیدن. لطفاً بلند و واضح صحبت کنید.";
  const active = "پاسخ‌گویی به زبان فارسی";
  const voicePhases = {
    connecting: "در حال اتصال میکروفون",
    thinking: "در حال پردازش صوت",
    generating: "در حال آماده‌سازی پاسخ صوتی",
    speaking: "منشی در حال صحبت است",
    listening,
  };
  showText("call-status", voiceActive ? voicePhases[voice.phase] || listening
    : writing ? "در حال پردازش" : recognition ? listening : active);
  byId("call-status").parentElement.dataset.ready = String(Boolean(snapshot));
  const microphone = byId("mic-btn");
  const micCopy = recognition ? "توقف میکروفون" : "صحبت با میکروفون";
  microphone.title = micCopy;
  microphone.setAttribute("aria-label", micCopy);
  microphone.setAttribute("aria-pressed", String(Boolean(recognition)));

  const history = call.history;
  const markup = history.map(message => {
    const caller = message.role === "patient";
    const speaker = caller ? "شما" : "منشی";
    const lines = String(message.text).split("\n")
      .map(line => `<div class="message-line" dir="auto">${escapeHTML(line)}</div>`).join("");
    return `<div class="message${caller ? " caller" : ""}"><span class="message-role">${speaker}</span><div class="message-body">${lines}</div></div>`;
  }).join("");
  if (paint("chat-box", markup || '<p class="empty-state">در حال آماده‌سازی تماس…</p>')) {
    const log = byId("chat-box");
    log.scrollTop = log.scrollHeight;
  }

  renderExamples();
  byId("chat-input").disabled = !snapshot || voiceActive;
  for (const id of ["send-message", "mic-btn", "new-call", "scenario", "confirm-reset", "run-self-test"]) {
    byId(id).disabled = !snapshot || writing || voiceActive;
  }
  for (const element of byId("example-chips").querySelectorAll("button")) element.disabled = writing;
  if (voice?.available) paintVoiceButton();
}

function renderConnection() {
  const states = {
    loading: t("در حال اتصال", "Connecting"),
    live: t("به‌روزرسانی زنده", "Live updates"),
    error: t("ارتباط قطع است", "Updates paused"),
  };
  byId("dashboard-connection").dataset.status = connection;
  showText("connection-text", states[connection]);
  byId("connection-error").hidden = connection !== "error";
  if (connection === "error") {
    showText("connection-message", snapshot
      ? t("ارتباط قطع است. آخرین داده‌های دریافت‌شده نمایش داده می‌شوند.", "Connection lost. Showing the last loaded data.")
      : t("ارتباط با داشبورد برقرار نشد.", "Could not connect to the dashboard."));
  }
}

function render() {
  showText("breadcrumb", navigation.find(item => item.dataset.route === route).textContent.trim());
  renderConnection();
  if (snapshot) {
    if (route === "overview") renderOverview(snapshot);
    if (route === "overview" || route === "call") renderVoice(snapshot.session, snapshot.customer_call);
    if (route === "schedule") renderSchedule(snapshot);
    if (route === "bookings") renderBookings(snapshot);
    if (route === "doctors") renderDoctorsPage(snapshot);
    if (route === "activity") renderActivity(snapshot);
  }
  renderCall();
}

async function request(path, body, methodOverride) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 8000);
  const headers = { "X-Clinic-Call-ID": callId, "X-Clinic-Language": locale, "Accept": "application/json" };
  const options = { headers, signal: controller.signal };
  if (body !== undefined) {
    options.method = methodOverride || "POST";
    options.body = JSON.stringify(body);
    headers["Content-Type"] = "application/json";
  } else if (methodOverride) {
    options.method = methodOverride;
  }
  try {
    const response = await fetch(path, options);
    const parsed = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(parsed.message || parsed.error || `HTTP ${response.status}`);
    return parsed;
  } finally {
    clearTimeout(timeout);
  }
}

function acceptCall(data) {
  call = { language: "fa", history: data.chat_history || data.history || [] };
}

async function refreshState() {
  if (reading) {
    refreshQueued = true;
    return;
  }
  if (writing) return;
  const version = writeVersion;
  reading = true;
  try {
    const data = await request("/api/state");
    if (version !== writeVersion || writing) return;
    snapshot = data;
    acceptCall(data);
    connection = "live";
  } catch (error) {
    if (version !== writeVersion || writing) return;
    connection = "error";
  } finally {
    reading = false;
    render();
    if (refreshQueued) {
      refreshQueued = false;
      void refreshState();
    }
  }
}

function showToast(message, kind = "info") {
  const toast = byId("toast");
  toast.dataset.kind = kind;
  toast.textContent = message;
  toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { toast.hidden = true; }, 4800);
}

async function write(path, body, failure, apply, methodOverride) {
  if (writing || !snapshot) return;
  writing = true;
  writeVersion += 1;
  renderCall();
  try {
    const response = await request(path, body, methodOverride);
    apply(response);
  } catch (error) {
    showToast(error?.message || failure, "error");
  } finally {
    writing = false;
    render();
    void refreshState();
  }
}

function sendMessage(message, clearComposer = false) {
  const text = message.trim();
  if (!text) return;
  const input = byId("chat-input");
  const draft = input.value;
  return write("/api/chat", { message: text }, t("ارسال پیام انجام نشد.", "Could not send the message."), data => {
    acceptCall(data);
    if (clearComposer && input.value === draft) input.value = "";
  });
}

async function newCall() {
  const scenario = byId("scenario").value;
  stopMicrophone();
  await write("/api/call_reset", { caller_id: demoCallers[scenario] }, t("شروع تماس انجام نشد.", "Could not start a new call."), data => {
    activeScenario = scenario;
    byId("chat-input").value = "";
    acceptCall(data);
  });
  byId("scenario").value = activeScenario;
}

function stopMicrophone() {
  if (!recognition) return;
  const previous = recognition;
  recognition = null;
  previous.abort();
}

function toggleMicrophone() {
  if (!call.language || writing) return;
  if (recognition) {
    recognition.stop();
    return;
  }
  const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SpeechRecognition) {
    showToast(t("تشخیص گفتار در این مرورگر در دسترس نیست. پیام را تایپ کنید.", "Speech recognition is unavailable in this browser. You can type instead."));
    return;
  }
  const active = new SpeechRecognition();
  recognition = active;
  active.interimResults = false;
  active.lang = call.language === "en" ? "en-US" : "fa-IR";
  active.onresult = event => {
    if (recognition === active) void sendMessage(event.results[0][0].transcript);
  };
  active.onend = () => {
    if (recognition !== active) return;
    recognition = null;
    renderCall();
  };
  active.onerror = () => {
    if (recognition !== active) return;
    active.onend();
    showToast(t("دریافت صدا انجام نشد. دوباره تلاش کنید یا پیام را تایپ کنید.", "No speech was captured. Try again or type your message."));
  };
  try { active.start(); } catch { active.onerror(); }
  renderCall();
}

function detailList(fields) {
  return `<dl class="detail-list">${fields.map(([term, value]) =>
    `<div><dt>${escapeHTML(term)}</dt><dd><bdi>${escapeHTML(value || "—")}</bdi></dd></div>`).join("")}</dl>`;
}

function showBooking(trackingCode) {
  const booking = snapshot?.bookings.find(row => row.tracking_code === trackingCode);
  if (!booking) return;
  const status = statusCopy.get(booking.status);
  showText("detail-title", t("جزئیات رزرو", "Booking details"));
  byId("detail-content").innerHTML = detailList([
    [t("کد پیگیری", "Tracking code"), booking.tracking_code],
    [t("بیمار", "Patient"), patientName(booking)],
    [t("پزشک", "Doctor"), valueFor(booking, "doctor_name")],
    [t("زمان نوبت", "Appointment time"), `${appointmentDate(booking)} · ${valueFor(booking, "time_str")}`],
    [t("وضعیت", "Status"), status ? t(status[0], status[1]) : booking.status],
    [t("نوع مراجعه", "Visit type"), valueFor(booking, "visit_type")],
    [t("شمارهٔ تماس", "Phone"), booking.phone],
    [t("کد ملی", "National ID"), booking.national_id],
  ]);
  byId("detail-dialog").showModal();
}

function showToolLog(logId) {
  const log = snapshot?.tool_logs.find(row => String(row.log_id) === logId);
  if (!log) return;
  showText("detail-title", toolLabel(log.tool_name));
  byId("detail-content").innerHTML = detailList([
    [t("ابزار", "Tool"), log.tool_name],
    [t("زمان (UTC)", "Time (UTC)"), log.created_at],
    [t("نتیجه", "Result"), log.result_summary],
    [t("مدت اجرا", "Latency"), milliseconds(log.latency_ms)],
  ]);
  let args = log.args_json || "";
  try { args = JSON.stringify(JSON.parse(args), null, 2); } catch { /* Keep the original log entry. */ }
  if (args) {
    const pre = document.createElement("pre");
    pre.className = "tool-arguments";
    pre.dir = "ltr";
    pre.textContent = args;
    byId("detail-content").append(pre);
  }
  byId("detail-dialog").showModal();
}

for (const button of localeButtons) button.addEventListener("click", () => {
  setLocale("fa");
  render();
});

window.addEventListener("hashchange", () => showRoute());
byId("retry").addEventListener("click", refreshState);
byId("new-call").addEventListener("click", newCall);
byId("scenario").addEventListener("change", newCall);
byId("mic-btn").addEventListener("click", toggleMicrophone);
byId("chat-form").addEventListener("submit", event => {
  event.preventDefault();
  void sendMessage(byId("chat-input").value, true);
});
byId("example-chips").addEventListener("click", event => {
  const button = event.target.closest("[data-example]");
  if (button) void sendMessage(button.dataset.example, true);
});
byId("availability-list").addEventListener("click", event => {
  const button = event.target.closest("[data-schedule-doctor]");
  if (!button || !snapshot) return;
  renderSchedule(snapshot);
  byId("doctor-filter").value = button.dataset.scheduleDoctor;
  byId("date-filter").value = "";
  byId("slot-status-filter").value = "";
  location.hash = "schedule";
});
for (const id of ["doctor-filter", "date-filter", "slot-status-filter"]) {
  byId(id).addEventListener("change", () => { if (snapshot) renderSchedule(snapshot); });
}
byId("clear-schedule").addEventListener("click", () => {
  for (const id of ["doctor-filter", "date-filter", "slot-status-filter"]) byId(id).value = "";
  if (snapshot) renderSchedule(snapshot);
});
byId("booking-search").addEventListener("input", () => { if (snapshot) renderBookings(snapshot); });
byId("booking-status-filter").addEventListener("change", () => { if (snapshot) renderBookings(snapshot); });
byId("clear-bookings").addEventListener("click", () => {
  byId("booking-search").value = "";
  byId("booking-status-filter").value = "";
  if (snapshot) renderBookings(snapshot);
});
for (const id of ["recent-bookings", "booking-rows"]) byId(id).addEventListener("click", event => {
  const button = event.target.closest("[data-booking]");
  if (button) showBooking(button.dataset.booking);
});
byId("tool-rows").addEventListener("click", event => {
  const button = event.target.closest("[data-log]");
  if (button) showToolLog(button.dataset.log);
});

function clearDoctorForm() {
  byId("doc-edit-id").value = "";
  byId("doc-business-code").value = "";
  byId("doc-name").value = "";
  byId("doc-specialty").value = "";
  byId("doc-spec-desc").value = "";
  byId("doc-branch").value = "";
  byId("doc-address").value = "";
  byId("doc-fee").value = "400000";
}

byId("doctor-rows").addEventListener("click", event => {
  const button = event.target.closest("[data-edit-doctor]");
  const doc = button && snapshot?.doctors.find(d => d.doctor_id === button.dataset.editDoctor);
  if (!doc) return;
  byId("doc-edit-id").value = doc.doctor_id;
  byId("doc-business-code").value = doc.business_code || "";
  byId("doc-name").value = doc.name || "";
  byId("doc-specialty").value = doc.specialty || "";
  byId("doc-spec-desc").value = doc.specialty_description || "";
  byId("doc-branch").value = doc.branch || "";
  byId("doc-address").value = doc.address || "";
  byId("doc-fee").value = String(doc.visit_fee_toman ?? 400000);
  byId("doc-name").focus();
});

byId("reset-doctor-form").addEventListener("click", clearDoctorForm);
byId("doctor-form").addEventListener("submit", event => {
  event.preventDefault();
  const editId = byId("doc-edit-id").value.trim();
  const payload = {
    business_code: byId("doc-business-code").value.trim(),
    name: byId("doc-name").value.trim(),
    specialty: byId("doc-specialty").value.trim(),
    specialty_description: byId("doc-spec-desc").value.trim(),
    branch: byId("doc-branch").value.trim(),
    address: byId("doc-address").value.trim(),
    visit_fee_toman: Number(byId("doc-fee").value || 0),
  };
  const path = editId ? `/api/v1/doctors/${encodeURIComponent(editId)}` : "/api/v1/doctors";
  const method = editId ? "PUT" : "POST";
  void write(path, payload, "ذخیره پزشک انجام نشد.", data => {
    clearDoctorForm();
    showToast(data.message || "اطلاعات پزشک ذخیره شد.");
  }, method);
});

byId("toggle-service-edit").addEventListener("click", () => {
  const form = byId("service-info-form");
  const info = snapshot?.server_info || {};
  if (form.hidden) {
    byId("svc-name-fa").value = info.service_name || "";
    byId("svc-summary-fa").value = info.summary || "";
  }
  form.hidden = !form.hidden;
});
byId("cancel-service-edit").addEventListener("click", () => { byId("service-info-form").hidden = true; });
byId("service-info-form").addEventListener("submit", event => {
  event.preventDefault();
  const name = byId("svc-name-fa").value.trim();
  const summary = byId("svc-summary-fa").value.trim();
  const payload = { service_name: name, service_name_en: name, summary, summary_en: summary };
  void write("/api/v1/service-info", payload, "ذخیره کاربرد سرور انجام نشد.", data => {
    byId("service-info-form").hidden = true;
    showToast(data.message || "ذخیره شد.");
  }, "PUT");
});
byId("remote-url-list")?.addEventListener("click", async event => {
  const btn = event.target.closest("[data-copy-url]");
  if (!btn) return;
  try {
    await navigator.clipboard.writeText(btn.dataset.copyUrl);
    showToast("لینک تماس مشتری کپی شد.");
  } catch {
    showToast("کپی خودکار انجام نشد؛ لینک را انتخاب و کپی کنید.", "error");
  }
});
byId("detail-dialog").addEventListener("close", () => { byId("detail-content").textContent = ""; });
byId("open-demo").addEventListener("click", () => byId("demo-dialog").showModal());
byId("run-self-test").addEventListener("click", () => {
  byId("demo-dialog").close();
  void write("/api/simulate_booking", {}, t("رزرو آزمایشی انجام نشد.", "Could not run the test booking."), data => {
    showToast(data.message || t("آزمایش رزرو انجام شد.", "Test booking completed."), data.booked ? "info" : "error");
  });
});
byId("request-reset").addEventListener("click", () => {
  byId("demo-dialog").close();
  byId("reset-dialog").showModal();
});
byId("confirm-reset").addEventListener("click", () => {
  byId("reset-dialog").close();
  void write("/api/reset", {}, t("بازنشانی انجام نشد.", "Could not reset the database."), data => {
    stopMicrophone();
    call = initialCall;
    showToast(data.message || t("داده‌ها بازنشانی شدند.", "Demo data reset."));
  });
});

setLocale(savedLocale());
showRoute(true);
void refreshState();
setInterval(() => { if (!document.hidden) void refreshState(); }, 1500);
document.addEventListener("visibilitychange", () => { if (!document.hidden) void refreshState(); });
