"""Track an appointment conversation and emit a booking request after consent."""

from __future__ import annotations

import json
import re
import sqlite3
import time
import uuid
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from math import isfinite
from pathlib import Path
from typing import Any

from jdatetime import date as jalali_date

from knowledge_text import DoctorProfile, KnowledgeTopic, contains_phrase, doctor_label, format_prices, looks_like_surname, normalize_persian_text
from patient_store import InvalidPatient, PatientConflict, PatientStore


_YES = {
    "بله", "اره", "آره", "بلی", "تایید", "تایید میکنم", "تایید می کنم", "بله رزرو کنید",
    "آره رزرو کن", "بله لطفا", "آره لطفا", "همین خوبه", "همون خوبه", "مناسبه", "yes", "confirm",
}
_NO = {
    "نه", "خیر", "لغو", "نه ممنون", "خیر ممنون", "نه لطفا", "نه فعلا", "نمیخوام", "نمی خوام",
    "رزرو نکنید", "لغوش کن", "no", "cancel",
}
_THANKS = {"مرسی", "ممنون", "ممنونم", "خیلی ممنون", "متشکرم", "تشکر", "سپاس", "سپاسگزارم", "دستتون درد نکنه"}
_PATIENT_PROMPT = (
    "برای ثبت نوبت، لطفاً نام و نام خانوادگی، کد ملی ۱۰ رقمی و شماره موبایل بیمار رو "
    "در یک پیام بفرستید و با ویرگول از هم جدا کنید. نام پدر رو هم می‌تونید قبل از کد ملی اضافه کنید."
)
_UNKNOWN_DOCTOR = "ما همچین دکتری توی این کلینیک نداریم. شما چه مشکلی دارید که من دکتر مربوط رو بهتون معرفی کنم؟"
_SELECTION_FIELDS = ("business_id", "doctor_id", "date", "time", "slot_id")
_PERSIAN_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
_JALALI_MONTHS = ("فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور", "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند")
_WEEKDAYS = ("دوشنبه", "سه‌شنبه", "چهارشنبه", "پنج‌شنبه", "جمعه", "شنبه", "یک‌شنبه")
_CLOCK = re.compile(r"ساعت\s*(\d{1,2})(?::(\d{2}))?(?![\d:])|(?<!\d)(\d{1,2}):(\d{2})(?!\d)")
_DOCTOR_TITLE = re.compile(r"\b(?:دکتر|doctor|dr)\s+(?!(?:برای|چه|کدام|در|دارید|می|میخوا\w*)\b)\w+")
_OFFER_STAGES = {"offer", "confirm", "name", "national_id", "mobile"}
_DATE = re.compile(r"\b[0-9]{4}-[0-9]{2}-[0-9]{2}\b")
_BOOKING_REQUEST = re.compile(
    r"\b(?:وقت|نوبت)(?:\s+(?:ویزیت|دکتر|پزشک)(?:\s+[\w-]+){0,3})?\s+(?:می\s*خوا(?:هم|م|ستم|ستیم|هیم|یم)|بگیر(?:م|یم)|می\s*گیرم|بدید|بدهید)\b"
    r"|\b(?:رزرو\s+(?:وقت|نوبت)|(?:وقت|نوبت)\s+رزرو)\b"
    r"|^(?:نوبت|وقت ویزیت)(?:\s+لطفا)?[.!؟?]*$"
)
_BOOKING_INQUIRY = re.compile(
    r"\b(?:(?:وقت|نوبت|زمان|ساعت)\s+(?:خالی|آزاد)|(?:اولین|نزدیک\s*ترین)\s+(?:وقت|نوبت)|"
    r"(?:وقت|نوبت)(?:\s+ویزیت)?\s+(?:دارید|دارین))\b"
)
_TIME_QUESTION = re.compile(
    r"\b(?:چه|کدوم|کدام)\s+ساعت(?:ی|هایی)?(?:\s+\w+){0,4}\s+(?:وقت|نوبت)\b"
)
_RELATIVE_DAY_WORDS = r"پس\s*فردا|امروز|فردا"
_RELATIVE_DAY = re.compile(rf"\b(?:{_RELATIVE_DAY_WORDS})\b")
_RELATIVE_DAYS = {"امروز": (0, "امروز"), "فردا": (1, "فردا"), "پسفردا": (2, "پس‌فردا")}
_NEXT_WEEK_WORDS = r"هفته(?:ٔ|\s+ی)?\s+(?:آینده|بعد(?:ی)?|دیگه(?:\s*ای)?)"
_NEXT_WEEK = re.compile(rf"\b{_NEXT_WEEK_WORDS}\b")
_MORNING = re.compile(r"\bصبح\b(?!\s+بخیر\b)")
_SHORT_BOOKING_REQUEST = re.compile(
    r"^(?:من\s+)?(?:(?:برای|دکتر|پزشک)\s+)*[آ-ی]{2,30}(?:\s+رو)?\s+"
    rf"می\s*خوا(?:هم|م|ستم|ستیم|هیم|یم)\s+(?:برای\s+)?(?:{_RELATIVE_DAY_WORDS}|{_NEXT_WEEK_WORDS})\b"
)
_DAYS_INQUIRY = re.compile(
    r"\b(?:(?:چه|کدوم|کدام)\s+روز(?:ی|ا|ایی|ها|های|هایی)?(?:\s+\w+){0,4}\s+(?:وقت|نوبت)"
    r"|روزهای\s+(?:خالی|آزاد)(?:\s+(?:ویزیت|دکتر|نوبت))?)\b"
)
_OTHER_DAY = re.compile(r"\b(?:دیگه(?:\s*ای)?|دیگر(?:ی)?)\b")
_DOCTOR_LIST_INQUIRY = re.compile(
    r"\b(?:(?:چه|کدوم|کدام)\s+(?:دکتر|پزشک)(?:\s*(?:ها(?:یی)?|ا(?:یی)?)|ان)\b"
    r"|(?:لیست|فهرست|اسم)\s+(?:دکتر|پزشک)(?:\s*(?:ها(?:یی)?|ا(?:یی)?)|ان)?\b)"
)
_RESCHEDULE_REQUEST = re.compile(
    r"\b(?:وقت|نوبت|رزرو)(?:م|مو|مون)?(?=\W|$)"
    r"(?:(?![.!؟?]).){0,65}\b(?:اشتباه\w*|عوض|جابه\s*جا|تغییر|اصلاح)\b"
    r"|\b(?:اصلاح|تغییر|جابه\s*جایی)\s+(?:وقت|نوبت|رزرو)\b"
)
_REQUEST_ID = re.compile(r"[a-f0-9]{32}")
_PRICE_INQUIRY = re.compile(r"\b(?:قیمت|هزینه|تعرفه)\b")
_SESSION_TTL = 24 * 60 * 60


class ReservationError(ValueError):
    pass


class ReservationConflict(RuntimeError):
    pass


class ScheduleError(RuntimeError):
    pass


def is_reservation_inquiry(message: str) -> bool:
    text = normalize_persian_text(message)
    return bool(_RESCHEDULE_REQUEST.search(text) or (not _PRICE_INQUIRY.search(text) and (
        _booking_requested(text) or _DAYS_INQUIRY.search(text)
        or _DOCTOR_LIST_INQUIRY.search(text) or _CLOCK.search(text)
    )))


def _booking_requested(text: str) -> bool:
    return bool(_BOOKING_REQUEST.search(text) or _BOOKING_INQUIRY.search(text)
                or _TIME_QUESTION.search(text) or _SHORT_BOOKING_REQUEST.search(text))


@dataclass(frozen=True)
class Slot:
    slot_id: str
    business_id: str
    doctor_id: str
    doctor_name: str
    start_at: datetime
    available: bool
    strategy: dict[str, Any] | None

    @property
    def label(self) -> str:
        day = _display_date(self.start_at.date())
        return f"ساعت {_display_time(self.start_at.strftime('%H:%M'))}، {day} با {self.doctor_name}"


class ReservationFlow:
    def __init__(
        self, database: Path, schedule: Path | None,
        doctor_directory: Callable[[str | None], dict[tuple[str, str], DoctorProfile]] | None = None,
        *, patients: PatientStore | None = None,
    ) -> None:
        self.database = database
        self.schedule = schedule
        self.doctor_directory = doctor_directory
        self.patients = patients
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.database, timeout=10)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("CREATE TABLE IF NOT EXISTS reservation_sessions (id TEXT PRIMARY KEY, expires INTEGER NOT NULL, state TEXT NOT NULL)")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS knowledge_chats (
                    id TEXT PRIMARY KEY, session_id TEXT, business_id TEXT, topic TEXT,
                    off_topic_count INTEGER NOT NULL DEFAULT 0
                )
            """)
            chat_columns = {row[1] for row in connection.execute("PRAGMA table_info(knowledge_chats)")}
            if "topic" not in chat_columns:
                connection.execute("ALTER TABLE knowledge_chats ADD COLUMN topic TEXT")
            if "off_topic_count" not in chat_columns:
                connection.execute("ALTER TABLE knowledge_chats ADD COLUMN off_topic_count INTEGER NOT NULL DEFAULT 0")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS active_conversation_turns (
                    turn_id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, transcript TEXT NOT NULL
                )
            """)
            connection.execute("""
                CREATE INDEX IF NOT EXISTS active_conversation_turns_chat
                ON active_conversation_turns (chat_id)
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS reservation_bookings (
                    request_id TEXT PRIMARY KEY,
                    slot_id TEXT NOT NULL UNIQUE,
                    business_id TEXT NOT NULL,
                    doctor_id TEXT NOT NULL,
                    starts_at REAL NOT NULL,
                    response TEXT NOT NULL,
                    revision INTEGER NOT NULL DEFAULT 0,
                    patient_id TEXT,
                    UNIQUE (business_id, doctor_id, starts_at)
                )
            """)
            columns = {row[1] for row in connection.execute("PRAGMA table_info(reservation_bookings)")}
            if "revision" not in columns:
                connection.execute("ALTER TABLE reservation_bookings ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")
            if "patient_id" not in columns:
                connection.execute("ALTER TABLE reservation_bookings ADD COLUMN patient_id TEXT")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS reservation_reschedules (
                    request_id TEXT PRIMARY KEY,
                    response TEXT NOT NULL
                )
            """)
            connection.execute("CREATE INDEX IF NOT EXISTS reservation_bookings_time ON reservation_bookings (starts_at)")

    def _schedule(self) -> list[Slot]:
        if self.schedule is None:
            return []
        try:
            rows = json.loads(self.schedule.read_text(encoding="utf-8-sig"))
            if not isinstance(rows, list):
                raise ValueError("slot list required")
            slots = []
            seen = set()
            for row in rows:
                starts = datetime.fromisoformat(row["start_at"])
                fields = [row[key] for key in ("slot_id", "business_id", "doctor_id", "doctor_name")]
                if any(not isinstance(field, str) or not field.strip() for field in fields):
                    raise ValueError("invalid slot metadata")
                if starts.utcoffset() is None or fields[0] in seen or type(row.get("available", True)) is not bool:
                    raise ValueError("invalid or duplicate slot")
                seen.add(fields[0])
                strategy = _booking_strategy(row["strategy"]) if "strategy" in row else None
                slots.append(Slot(*fields, starts, row.get("available", True), strategy))
            return sorted(slots, key=lambda slot: slot.start_at)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise ScheduleError("ببخشید، الان نمی‌تونم برنامهٔ نوبت‌ها رو ببینم. لطفاً کمی بعد دوباره امتحان کنید.") from exc

    def get_chat(self, chat_id: str) -> tuple[str | None, str | None, KnowledgeTopic | None, int] | None:
        with closing(sqlite3.connect(self.database, timeout=10)) as connection:
            row = connection.execute(
                "SELECT session_id, business_id, topic, off_topic_count FROM knowledge_chats WHERE id = ?", (chat_id,),
            ).fetchone()
        if row is None:
            return None
        session_id, business_id, topic, off_topic_count = row
        return session_id, business_id, KnowledgeTopic(*json.loads(topic)) if topic is not None else None, off_topic_count

    def save_chat(
        self, chat_id: str, session_id: str | None, business_id: str | None, topic: KnowledgeTopic | None,
    ) -> None:
        with closing(sqlite3.connect(self.database, timeout=10)) as connection, connection:
            connection.execute("""
                INSERT INTO knowledge_chats (id, session_id, business_id, topic) VALUES (?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET session_id=excluded.session_id, business_id=excluded.business_id,
                    topic=excluded.topic
            """, (chat_id, session_id, business_id, json.dumps(topic) if topic is not None else None))

    def record_off_topic(
        self, chat_id: str, session_id: str | None, business_id: str | None, maximum: int,
    ) -> int:
        with closing(sqlite3.connect(self.database, timeout=10)) as connection, connection:
            connection.execute("""
                INSERT INTO knowledge_chats (id, session_id, business_id, off_topic_count) VALUES (?, ?, ?, 1)
                ON CONFLICT(id) DO UPDATE SET off_topic_count=MIN(knowledge_chats.off_topic_count + 1, ?)
            """, (chat_id, session_id, business_id, maximum))
            return connection.execute(
                "SELECT off_topic_count FROM knowledge_chats WHERE id = ?", (chat_id,),
            ).fetchone()[0]

    def save_active_turn(self, chat_id: str, turn_id: str, transcript: str) -> None:
        with closing(sqlite3.connect(self.database, timeout=10)) as connection, connection:
            connection.execute("""
                INSERT INTO active_conversation_turns (turn_id, chat_id, transcript) VALUES (?, ?, ?)
                ON CONFLICT(turn_id) DO UPDATE SET transcript=excluded.transcript
            """, (turn_id, chat_id, transcript))

    def delete_active_chat(self, chat_id: str) -> None:
        with closing(sqlite3.connect(self.database, timeout=10)) as connection, connection:
            connection.execute("DELETE FROM active_conversation_turns WHERE chat_id = ?", (chat_id,))
            connection.execute("DELETE FROM knowledge_chats WHERE id = ?", (chat_id,))

    def selected_doctor(self, session_id: str) -> KnowledgeTopic | None:
        state = self._active_session_state(session_id)
        if state.get("business_id") and state.get("doctor_id"):
            return KnowledgeTopic(state["business_id"], "doctor", state["doctor_id"])
        return None

    def _active_session_state(self, session_id: str) -> dict:
        with closing(sqlite3.connect(self.database, timeout=10)) as connection:
            row = connection.execute(
                "SELECT state FROM reservation_sessions WHERE id = ? AND expires > ?", (session_id, int(time.time())),
            ).fetchone()
        return json.loads(row[0]) if row else {}

    def conversation_stage(self, session_id: str) -> str | None:
        return self._active_session_state(session_id).get("stage")

    def chat_for_booking(self, request_id: str) -> str | None:
        with closing(sqlite3.connect(self.database, timeout=10)) as connection:
            row = connection.execute("SELECT id FROM knowledge_chats WHERE session_id = ? LIMIT 2", (request_id,)).fetchall()
        return row[0][0] if len(row) == 1 else None

    def start_for_doctor(self, business_id: str, doctor_id: str, doctor_name: str) -> str:
        session_id = uuid.uuid4().hex
        state = {"stage": "search", "business_id": business_id, "doctor_id": doctor_id, "doctor_name": doctor_name}
        with closing(sqlite3.connect(self.database, timeout=10)) as connection, connection:
            now = int(time.time())
            connection.execute("DELETE FROM reservation_sessions WHERE expires <= ?", (now,))
            connection.execute("INSERT INTO reservation_sessions VALUES (?, ?, ?)",
                               (session_id, now + _SESSION_TTL, json.dumps(state, ensure_ascii=False)))
        return session_id

    def turn(self, body: dict[str, Any]) -> tuple[str, str | dict[str, Any]]:
        session_id = body.get("session_id")
        if "session_id" in body and (not isinstance(session_id, str) or not _REQUEST_ID.fullmatch(session_id)):
            raise ReservationError("شناسهٔ مکالمه معتبر نیست.")
        booking_id = body.get("booking_id")
        if "booking_id" in body and (not isinstance(booking_id, str) or not _REQUEST_ID.fullmatch(booking_id)):
            raise ReservationError("لطفاً کد پیگیری رزرو رو بررسی کنید و دوباره بفرستید.")
        message = body.get("message", "")
        if not isinstance(message, str) or len(message) > 2000:
            raise ReservationError("message باید متن با حداکثر ۲۰۰۰ نویسه باشد.")
        selection = {key: body[key] for key in _SELECTION_FIELDS if key in body}
        if "appointment" in body:
            appointment = body["appointment"]
            if not isinstance(appointment, dict) or not appointment or appointment.keys() - set(_SELECTION_FIELDS):
                raise ReservationError("appointment باید یک آبجکت JSON با فیلدهای زمان یا پزشک باشد.")
            if any(key in selection and selection[key] != value for key, value in appointment.items()):
                raise ReservationError("اطلاعات نوبت داخل appointment و بیرونش باید یکی باشند.")
            selection.update(appointment)

        decision = re.sub(r"[.!؟?،؛\u064b-\u0652]", "", normalize_persian_text(message)).strip()
        if "confirmed" in body:
            if not session_id:
                raise ReservationError("برای تأیید یا رد نوبت، session_id هم باید فرستاده شود.")
            confirmed = body["confirmed"]
            if type(confirmed) is not bool:
                raise ReservationError("confirmed باید true یا false باشد.")
            if (confirmed and decision in _NO) or (not confirmed and decision in _YES):
                raise ReservationError("متن و مقدار confirmed دو پاسخ متفاوت می‌دهند.")
            decision = "بله" if confirmed else "خیر"

        for key, value in selection.items():
            if not isinstance(value, str) or not value.strip() or len(value) > 200:
                raise ReservationError(f"مقدار {key} معتبر نیست.")
        try:
            if "date" in selection:
                if not _DATE.fullmatch(selection["date"]):
                    raise ValueError
                datetime.strptime(selection["date"], "%Y-%m-%d")
            if "time" in selection and not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", selection["time"]):
                raise ValueError
        except ValueError as exc:
            raise ReservationError("تاریخ YYYY-MM-DD و ساعت HH:MM را وارد کنید.") from exc

        with closing(sqlite3.connect(self.database, timeout=10)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            now = int(time.time())
            connection.execute("DELETE FROM reservation_sessions WHERE expires <= ?", (now,))
            row = connection.execute("SELECT state FROM reservation_sessions WHERE id = ?", (session_id,)).fetchone() if session_id else None
            state = json.loads(row[0]) if row else {"stage": "search"}
            if session_id and decision in _THANKS and self._saved_response(connection, session_id):
                return session_id, "خواهش می‌کنم، خدانگهدار."
            correction = bool(booking_id or _RESCHEDULE_REQUEST.search(normalize_persian_text(message)))
            response = None
            if state["stage"] == "reschedule_reference" and decision in _NO:
                state, response = {"stage": "reschedule_cancelled"}, "باشه، نوبت قبلی‌تون سر جاش می‌مونه."
            elif (correction and "reschedule" not in state) or state["stage"] == "reschedule_reference":
                if state["stage"] == "reschedule_reference":
                    candidate = normalize_persian_text(message).strip(" .!؟?،؛…")
                    reference = booking_id or (candidate if _REQUEST_ID.fullmatch(candidate) else None)
                else:
                    reference = booking_id or session_id
                    session_id = uuid.uuid4().hex
                scope = selection.get("business_id", state.get("business_id"))
                state, response = self._start_reschedule(connection, reference, scope, now)
            elif session_id and row is None:
                raise ReservationError("این گفت‌وگو پیدا نشد یا مهلتش گذشته. لطفاً دوباره شروع کنید.")

            if session_id is None:
                session_id = uuid.uuid4().hex
            if response is None:
                if "reschedule" in state and (
                    ("business_id" in selection and selection["business_id"] != state.get("business_id"))
                    or (booking_id and booking_id != state["reschedule"]["booking_id"])
                ):
                    raise ReservationError("برای اصلاح یک رزرو دیگه، لطفاً گفت‌وگوی تازه‌ای شروع کنید.")
                for key in ("full_name", "national_id", "mobile"):
                    state.pop(key, None)
                if "payload" in state:
                    state["payload"].pop("patient", None)
                booked = connection.execute(
                    "SELECT slot_id, business_id, doctor_id, starts_at FROM reservation_bookings WHERE starts_at >= ?", (now,),
                ).fetchall()
                booked_ids = {row[0] for row in booked}
                booked_times = {row[1:] for row in booked}
                response = self._advance(
                    state, session_id, message, decision, {key: value.strip() for key, value in selection.items()},
                    booked_ids, booked_times, patient=body.get("patient"),
                )
            connection.execute(
                "INSERT INTO reservation_sessions VALUES (?, ?, ?) ON CONFLICT(id) DO UPDATE SET expires=excluded.expires, state=excluded.state",
                (session_id, now + _SESSION_TTL, json.dumps(state, ensure_ascii=False)),
            )
        return session_id, response

    def _start_reschedule(
        self, connection: sqlite3.Connection, reference: str | None, scope: str | None, now: int,
    ) -> tuple[dict[str, Any], str]:
        row = connection.execute("""
            SELECT business_id, doctor_id, revision FROM reservation_bookings
            WHERE request_id = ? AND starts_at > ?
        """, (reference, now)).fetchone() if reference else None
        if row is not None and (scope is None or row[0] == scope):
            business_id, doctor_id, revision = row
            return {
                "stage": "search", "business_id": business_id, "doctor_id": doctor_id,
                "reschedule": {"booking_id": reference, "revision": revision},
            }, "ببخشید که نوبت درست ثبت نشده. چه روز یا ساعتی براتون بهتره؟"

        state = {"stage": "reschedule_reference"}
        if scope is not None:
            state["business_id"] = scope
        if reference:
            return state, "ببخشید، نوبت قابل‌اصلاحی با این کد پیدا نکردم. کد پیگیری‌ای که موقع ثبت گرفتید رو دوباره می‌گید؟"
        return state, "ببخشید که نوبت درست ثبت نشده. کد پیگیری رزرو رو می‌گید تا وقتتون رو عوض کنیم؟"

    @staticmethod
    def _saved_response(connection: sqlite3.Connection, request_id: str) -> tuple[str] | None:
        return connection.execute("""
            SELECT response FROM reservation_bookings WHERE request_id = ?
            UNION ALL
            SELECT response FROM reservation_reschedules WHERE request_id = ?
        """, (request_id, request_id)).fetchone()

    def save_booking(self, request_id: Any) -> tuple[dict[str, Any], bool]:
        if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
            raise ReservationError("شناسهٔ درخواست رزرو رو از پاسخ تأیید بردارید و دوباره بفرستید.")

        with closing(sqlite3.connect(self.database, timeout=10)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = self._saved_response(connection, request_id)
            if existing is not None:
                return json.loads(existing[0]), False

            row = connection.execute(
                "SELECT state FROM reservation_sessions WHERE id = ? AND expires > ?", (request_id, int(time.time())),
            ).fetchone()
            if row is None:
                raise ReservationConflict("این درخواست پیدا نشد یا مهلتش گذشته. لطفاً دوباره یه وقت انتخاب کنید.")
            state = json.loads(row[0])
            if state["stage"] == "patient":
                raise ReservationConflict(_PATIENT_PROMPT)
            if state["stage"] != "complete" or "offer" not in state:
                raise ReservationConflict("لطفاً اول وقت پیشنهادی رو تأیید کنید تا ثبتش کنم.")
            slot = next((
                item for item in self._schedule()
                if item.available and item.strategy is not None and _offer_key(item) == state["offer"]
                and item.start_at > datetime.now(item.start_at.tzinfo)
            ), None)
            if slot is None:
                if "reschedule" in state:
                    raise ReservationConflict("اون وقت دیگه در دسترس نیست. نوبت قبلی‌تون سر جاشه. یه وقت دیگه رو بررسی کنیم؟")
                raise ReservationConflict("شرایط این وقت عوض شده. لطفاً دوباره یه وقت انتخاب کنید.")

            response = {
                "request_id": request_id, "status": "BOOKED",
                "message": f"وقت شما ثبت شد. {slot.label}.",
                "json": state["payload"]["json"],
            }
            if "reschedule" in state:
                return self._save_reschedule(connection, request_id, slot, state["reschedule"], response), True

            saved = connection.execute("""
                INSERT INTO reservation_bookings (request_id, slot_id, business_id, doctor_id, starts_at, response, patient_id)
                VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING
            """, (request_id, slot.slot_id, *_slot_time(slot), json.dumps(response, ensure_ascii=False), state.get("patient_id")))
            if saved.rowcount == 0:
                raise ReservationConflict("متأسفم، اون وقت همین الان پر شد. دوست دارید یه ساعت دیگه رو بررسی کنیم؟")
            return response, True

    def booking_export(self, booking: dict[str, Any]) -> tuple[str, dict[str, Any], int] | None:
        booking_id = booking.get("booking_id") or booking["request_id"]
        with closing(sqlite3.connect(self.database, timeout=10)) as connection:
            row = connection.execute(
                "SELECT business_id, patient_id, revision FROM reservation_bookings WHERE request_id = ?", (booking_id,),
            ).fetchone()
        if row is None:
            return None
        business_id, patient_id, revision = row
        identity = self.patients.booking_identity(patient_id) if self.patients and patient_id else None
        patient = dict.fromkeys(("full_name", "first_name", "last_name", "father_name", "national_id", "mobile"))
        if identity:
            patient.update(identity)
        reservation_date = booking["json"][0]["date"]
        patient["reservation_date"] = _display_date(date.fromisoformat(reservation_date))
        patient["reservation_date_iso"] = reservation_date
        return business_id, patient, revision

    def _save_reschedule(
        self, connection: sqlite3.Connection, request_id: str, slot: Slot, original: dict[str, Any], response: dict[str, Any],
    ) -> dict[str, Any]:
        booking_id = original["booking_id"]
        current = {**response, "request_id": booking_id}
        try:
            updated = connection.execute("""
                UPDATE reservation_bookings
                SET slot_id = ?, business_id = ?, doctor_id = ?, starts_at = ?, response = ?, revision = revision + 1
                WHERE request_id = ? AND revision = ? AND business_id = ? AND starts_at > ?
            """, (slot.slot_id, *_slot_time(slot), json.dumps(current, ensure_ascii=False),
                  booking_id, original["revision"], slot.business_id, time.time()))
        except sqlite3.IntegrityError as exc:
            raise ReservationConflict("متأسفم، اون وقت پر شد. نوبت قبلی‌تون سر جاشه. یه وقت دیگه رو بررسی کنیم؟") from exc
        if updated.rowcount != 1:
            raise ReservationConflict("اطلاعات نوبت قبلی عوض شده. لطفاً اصلاح نوبت رو دوباره شروع کنید.")
        result = {**response, "request_id": request_id, "booking_id": booking_id, "status": "RESCHEDULED",
                  "message": f"وقتتون عوض شد. وقت جدیدتون {slot.label} هست."}
        connection.execute("INSERT INTO reservation_reschedules VALUES (?, ?)", (request_id, json.dumps(result, ensure_ascii=False)))
        return result

    def _collect_patient(self, state: dict, message: str, patient: Any) -> str | dict:
        if self.patients is None:
            return "ثبت مشخصات بیمار در دسترس نیست. لطفاً بعداً دوباره امتحان کنید."
        if patient is None:
            fields = re.split(r"[,،؛;\n]+", message.strip())
            if len(fields) not in (3, 4):
                return _PATIENT_PROMPT
            names = ("full_name", "father_name", "national_id", "mobile") if len(fields) == 4 else (
                "full_name", "national_id", "mobile",
            )
            patient = dict(zip(names, fields, strict=True))
        if not isinstance(patient, dict):
            return _PATIENT_PROMPT
        try:
            patient_id, _ = self.patients.save(patient)
        except (InvalidPatient, PatientConflict) as exc:
            return f"{exc} لطفاً هر سه مشخصه رو دوباره بفرستید."
        state.update(stage="complete", patient_id=patient_id)
        return state["payload"]

    @staticmethod
    def _recommend_doctor(state: dict, text: str, profiles: dict[tuple[str, str], DoctorProfile]) -> str | None:
        matches = [
            (key, profile) for key, profile in profiles.items()
            if any(contains_phrase(text, normalize_persian_text(topic)) for topic in profile.appointment_topics)
        ]
        if not matches:
            return None
        if len(matches) > 1:
            names = "\n".join(dict.fromkeys(doctor_label(profile.name, profile.specialties) for _, profile in matches))
            return f"برای بررسی مواردی که گفتید، این پزشک‌ها در کلینیک هستن:\n{names}\nوقت کدوم پزشک رو بررسی کنم؟"
        (business_id, doctor_id), profile = matches[0]
        state.update(stage="search", business_id=business_id, doctor_id=doctor_id,
                     doctor_name=profile.name, availability_only=True)
        label = doctor_label(profile.name, profile.specialties)
        return f"برای بررسی این مشکل می‌تونم {label} رو معرفی کنم. می‌خواید وقت‌های خالی‌شون رو بررسی کنم؟"

    def _advance(
        self, state: dict, session_id: str, message: str, decision: str, selection: dict,
        booked_ids: set[str], booked_times: set[tuple[str, str, float]],
        *, patient: Any = None,
    ) -> str | dict:
        text = normalize_persian_text(message)
        stage = state["stage"]
        waiting_for_problem = stage == "problem"
        waiting_for_doctor = stage in {"doctor", "problem"}
        if stage == "complete":
            if decision in _YES and not selection and "offer" in state:
                return state["payload"]
            return "درخواست این نوبت آماده‌ست. اگه نوبت دیگه‌ای می‌خواید، می‌تونید یه گفت‌وگوی تازه شروع کنید."
        if stage == "reschedule_cancelled" or ("reschedule" in state and decision in _NO):
            state.clear()
            state["stage"] = "reschedule_cancelled"
            return "باشه، نوبت قبلی‌تون سر جاش می‌مونه."
        if stage == "cancelled" or decision in _NO:
            state.clear()
            state["stage"] = "cancelled"
            return "باشه، فعلاً نوبتی براتون رزرو نمی‌کنیم."
        if stage == "patient":
            return self._collect_patient(state, message, patient)

        asking_price = bool(_PRICE_INQUIRY.search(text))
        booking_requested = _booking_requested(text) and not asking_price
        asking_days = bool(_DAYS_INQUIRY.search(text) and not asking_price)
        clock = _CLOCK.search(text)
        relative_day = _RELATIVE_DAY.search(text)
        next_week = bool(_NEXT_WEEK.search(text))
        morning = bool(_MORNING.search(text))
        if not asking_price and (booking_requested or asking_days or clock or relative_day or next_week
                                 or morning or (waiting_for_doctor and text)):
            state["availability_only"] = True
        show_price = asking_price or not state.get("availability_only", False)
        if asking_days:
            previous_offer = state.get("offer")
            state.pop("excluded_day", None)
            if previous_offer and _OTHER_DAY.search(text):
                state["excluded_day"] = previous_offer[4][:10]
            for key in ("date", "time", "morning", "slot_id", "offer", "listed_days"):
                state.pop(key, None)
            state["list_days"] = True
            if not waiting_for_doctor:
                state["stage"] = stage = "search"
        listing_days = state.get("list_days", False)

        schedule = self._schedule()
        slots = [slot for slot in schedule if slot.available and slot.slot_id not in booked_ids
                 and _slot_time(slot) not in booked_times and slot.start_at > datetime.now(slot.start_at.tzinfo)]
        scope = selection.get("business_id", state.get("business_id"))
        reference_slot = next((slot for slot in schedule if scope is None or slot.business_id == scope), None) \
            if relative_day or next_week else None
        today = datetime.now(reference_slot.start_at.tzinfo).date() if reference_slot else None
        day_offset, day_label = _RELATIVE_DAYS["".join(relative_day.group().split())] if relative_day else (0, "")
        if (match := _DATE.search(text)):
            selection.setdefault("date", match.group())
        elif relative_day and "date" not in selection:
            if today is not None:
                selection["date"] = (today + timedelta(days=day_offset)).isoformat()
        elif not next_week:
            listed_days = state.get("listed_days", [])
            if "reschedule" in state and not listed_days:
                listed_days = list(dict.fromkeys(slot.start_at.date().isoformat() for slot in slots
                                                 if slot.business_id == state.get("business_id")
                                                 and slot.doctor_id == selection.get("doctor_id", state.get("doctor_id"))))
            if listed_days and (chosen := _choose_listed_day(text, listed_days)):
                selection.setdefault("date", chosen)
        if next_week and today is not None:
            # Python counts from Monday. The clinic's week starts on Saturday.
            days_until_saturday = (5 - today.weekday()) % 7 or 7
            selection["week_start"] = (today + timedelta(days=days_until_saturday)).isoformat()
            selection.setdefault("date", None)
            if not clock:
                selection.setdefault("time", None)
        elif selection.get("date") and state.get("week_start"):
            selection["week_start"] = None
        if clock:
            hour, minute = (clock[1], clock[2] or "00") if clock[1] else (clock[3], clock[4])
            if int(hour) < 24 and int(minute) < 60:
                selection.setdefault("time", f"{int(hour):02}:{int(minute):02}")
        if morning:
            selection["morning"] = True
            if state.get("time") and "time" not in selection:
                selection["time"] = None
        elif "time" in selection and state.get("morning"):
            selection["morning"] = False
        directory = {(slot.business_id, slot.doctor_id): slot.doctor_name for slot in schedule
                     if scope is None or slot.business_id == scope}
        asking_doctors = bool(_DOCTOR_LIST_INQUIRY.search(text) and not asking_price)
        profiles = {}
        if self.doctor_directory is not None and (
            asking_doctors or ("doctor_id" not in selection and (waiting_for_doctor or not state.get("doctor_id") or _DOCTOR_TITLE.search(text)))
        ):
            profiles = self.doctor_directory(scope)
            directory = {**{key: profile.name for key, profile in profiles.items()}, **directory}

        if asking_doctors:
            for key in ("doctor_id", "doctor_name", "slot_id", "offer", "list_days", "listed_days", "excluded_day"):
                state.pop(key, None)
            state.update({key: value for key, value in selection.items() if key in ("business_id", "date", "time", "morning", "week_start")})
            state["stage"] = "doctor"
            if scope is None and len({business for business, _ in directory}) > 1:
                return "حتماً. پزشک‌های کدوم کلینیک رو براتون بگم؟"
            if not directory:
                return "متأسفم، فهرست پزشک‌های این کلینیک الان در دسترسم نیست."
            labels = []
            for key, name in directory.items():
                profile = profiles.get(key)
                labels.append(doctor_label(name, profile.specialties) if profile else name)
            names = "\n".join(dict.fromkeys(labels))
            return f"پزشک‌های این کلینیک این‌ها هستن.\n{names}\nبرای کدوم دکتر نوبت می‌خواید؟"

        if "doctor_id" not in selection:
            candidates = [(strength, business, doctor, name)
                          for (business, doctor), name in directory.items()
                          if (strength := 3 if text == doctor.casefold() else _doctor_match(text, name))]
            if candidates:
                strength = max(candidate[0] for candidate in candidates)
                candidates = [candidate for candidate in candidates if candidate[0] == strength]
                previous = (state.get("business_id"), state.get("doctor_id"))
                if len(candidates) > 1:
                    candidates = [candidate for candidate in candidates if candidate[1:3] == previous]
                    if not candidates:
                        state["stage"] = "doctor"
                        return "چند تا پزشک با این اسم داریم. اسم کامل دکتر یا شناسه‌شون رو می‌گید؟"
                _, business, doctor, name = candidates[0]
                selection.update(business_id=business, doctor_id=doctor, doctor_name=name)
            elif waiting_for_problem and not asking_price and (recommendation := self._recommend_doctor(state, text, profiles)):
                return recommendation
            elif _DOCTOR_TITLE.search(text):
                for key in ("doctor_id", "doctor_name", "slot_id", "offer"):
                    state.pop(key, None)
                if scope is not None:
                    state["business_id"] = scope
                state.update({key: value for key, value in selection.items() if key in ("date", "time", "morning", "week_start")})
                state["stage"] = "problem"
                return _UNKNOWN_DOCTOR

        if "doctor_id" in selection and selection["doctor_id"] != state.get("doctor_id"):
            state.pop("doctor_name", None)

        if selection and any(state.get(key) != value for key, value in selection.items()):
            for key in ("doctor_id", "slot_id"):
                if "business_id" in selection and selection["business_id"] != state.get("business_id"):
                    state.pop(key, None)
            if "business_id" in selection and selection["business_id"] != state.get("business_id") and "doctor_name" not in selection:
                state.pop("doctor_name", None)
            if "slot_id" not in selection:
                state.pop("slot_id", None)
            state.update(selection)
            state["stage"] = stage = "search"
            state.pop("offer", None)

        if not (state.get("doctor_id") or state.get("slot_id")) and (booking_requested or waiting_for_doctor or listing_days):
            state["stage"] = "problem" if waiting_for_problem else "doctor"
            if waiting_for_doctor and text and not selection and not (booking_requested or asking_days) and decision not in _YES:
                if looks_like_surname(text):
                    state["stage"] = "problem"
                    return _UNKNOWN_DOCTOR
                if waiting_for_problem:
                    return "میشه بگید مشکلتون مربوط به کدوم قسمت بدنه تا پزشک مرتبط رو معرفی کنم؟"
                return "ببخشید، با این اسم نتونستم دکتر رو پیدا کنم. اسم کامل یا شناسه‌شون رو می‌گید؟"
            return "حتماً. برای کدوم دکتر نوبت می‌خواید؟"

        previous_offer = state.get("offer")
        offer = next((slot for slot in slots if slot.strategy is not None and _offer_key(slot) == previous_offer), None)
        if stage in _OFFER_STAGES and decision in _YES and offer is not None:
            payload = {
                "request_id": session_id,
                "json": [{
                    "businessId": offer.business_id,
                    "date": offer.start_at.date().isoformat(),
                    **offer.strategy,
                }],
            }
            correction = state.get("reschedule")
            state.clear()
            if correction:
                payload["booking_id"] = correction["booking_id"]
                state["reschedule"] = correction
                state["business_id"] = offer.business_id
            state.update(stage="complete", offer=_offer_key(offer), payload=payload)
            if self.patients is not None and not correction:
                state["stage"] = "patient"
                return _PATIENT_PROMPT if patient is None else self._collect_patient(state, "", patient)
            return payload

        if stage in _OFFER_STAGES and offer is not None:
            return _offer_prompt(offer, show_price=show_price, rescheduling="reschedule" in state)
        if stage in _OFFER_STAGES:
            state.pop("offer", None)
            state.pop("slot_id", None)
            state["stage"] = "search"
            if previous_offer and any(slot.slot_id == previous_offer[0] for slot in slots):
                return "جزئیات اون نوبت عوض شده. لطفاً ساعت دلخواهتون رو دوباره بگید."
            return "متأسفم، اون وقت دیگه خالی نیست. چه روز یا ساعت دیگه‌ای براتون مناسبه؟"

        week_start = state.get("week_start")
        week_end = (date.fromisoformat(week_start) + timedelta(days=7)).isoformat() if week_start else None
        relevant = [slot for slot in slots if (not state.get("business_id") or slot.business_id == state["business_id"])
                    and (not state.get("doctor_id") or slot.doctor_id == state["doctor_id"])
                    and (not state.get("slot_id") or slot.slot_id == state["slot_id"])
                    and (not state.get("date") or slot.start_at.date().isoformat() == state["date"])
                    and (not week_start or week_start <= slot.start_at.date().isoformat() < week_end)
                    and (not state.get("morning") or slot.start_at.hour < 12)]
        if len({slot.business_id for slot in relevant}) > 1:
            return "برای کدوم درمانگاه وقت می‌خواید؟ لطفاً شناسهٔ درمانگاه رو بگید."
        bookable = [slot for slot in relevant if slot.strategy is not None]
        if relevant and not bookable:
            return "ببخشید، الان اطلاعات ثبت این نوبت کامل نیست. لطفاً با پذیرش تماس بگیرید."
        requested = state.get("time")
        doctor = state.get("doctor_name") or directory.get((state.get("business_id"), state.get("doctor_id")))
        if self.schedule is None:
            state["stage"] = "search"
            return "ببخشید، الان به برنامهٔ نوبت‌دهی دسترسی ندارم. لطفاً کمی بعد دوباره امتحان کنید."
        if not relevant and (next_week or week_start) and doctor:
            state["stage"] = "search"
            state.pop("list_days", None)
            when = "صبح‌های هفتهٔ آینده" if state.get("morning") else "هفتهٔ آینده"
            return f"برای {when} با {doctor} وقت خالی نداریم. چه روز دیگه‌ای براتون مناسبه؟"
        if listing_days:
            state.pop("list_days", None)
            state["stage"] = "search"
            excluded_day = state.pop("excluded_day", None)
            days = list(dict.fromkeys(slot.start_at.date() for slot in bookable
                                     if slot.start_at.date().isoformat() != excluded_day))
            if not days:
                doctor = doctor or "پزشک درخواستی"
                if excluded_day:
                    return f"متأسفم، فعلاً روز دیگه‌ای با {doctor} وقت خالی نداریم. اگه دوست دارید، اسم پزشک دیگه‌ای رو بگید."
                return f"متأسفم، فعلاً با {doctor} وقت خالی نداریم."
            shown_days = days[:5]
            state["listed_days"] = [day.isoformat() for day in shown_days]
            days_label = "، ".join(f"{_WEEKDAYS[day.weekday()]} {_display_date(day)}" for day in shown_days)
            doctor = doctor or bookable[0].doctor_name
            if len(days) > len(shown_days):
                return f"نزدیک‌ترین روزهای خالی {doctor} {days_label} هستن. کدوم تاریخ براتون مناسبه؟"
            return f"برای {days_label} با {doctor} وقت خالی داریم. کدوم تاریخ براتون مناسبه؟"

        if not relevant:
            state["stage"] = "search"
            if state.get("doctor_id") and not doctor:
                doctor = "پزشک درخواستی"
            if doctor and relative_day and not requested:
                if state.get("morning"):
                    return f"برای صبحِ {day_label} با {doctor} وقت خالی نداریم. ساعت دیگه‌ای براتون مناسبه؟"
                return f"متأسفم، برای {day_label} با {doctor} وقت خالی نداریم. یه روز دیگه براتون مناسبه؟"
            if doctor and requested:
                return f"متأسفم، برای ساعت {_display_time(requested)} با {doctor} وقت خالی نداریم. چه روز یا ساعت دیگه‌ای براتون مناسبه؟"
            if doctor and state.get("morning"):
                when = "صبحِ اون روز" if state.get("date") else "صبح"
                return f"برای {when} با {doctor} وقت خالی نداریم. ساعت دیگه‌ای براتون مناسبه؟"
            if doctor and state.get("date"):
                return f"برای اون تاریخ با {doctor} وقت خالی نداریم. یه روز دیگه براتون مناسبه؟"
            if doctor:
                return f"فعلاً با {doctor} وقت خالی نداریم."
            return "متأسفم، برای زمانی که گفتید وقت خالی نداریم. یه روز یا ساعت دیگه براتون مناسبه؟"
        exact = next((slot for slot in bookable if slot.start_at.strftime("%H:%M") == requested), None)
        offer = exact or bookable[0]
        state.update(stage="offer", offer=_offer_key(offer), doctor_id=offer.doctor_id,
                     doctor_name=offer.doctor_name, business_id=offer.business_id)
        prefix = ""
        if requested and exact is None:
            prefix = f"متأسفم، برای ساعت {_display_time(requested)} با {offer.doctor_name} وقت خالی نداریم. "
        return prefix + _offer_prompt(offer, show_price=show_price, rescheduling="reschedule" in state)


def _offer_prompt(offer: Slot, *, show_price: bool, rescheduling: bool) -> str:
    costs = offer.strategy["reserve"]["cost"] if show_price and offer.strategy is not None else []
    price = format_prices((item["asset"], item["price"]) for item in costs)
    price_line = f" هزینهٔ این نوبت {price} است." if price else ""
    question = "وقت قبلی‌تون رو با همین ساعت عوض کنم؟" if rescheduling else "همین وقت رو براتون ثبت کنم؟"
    return f"برای {offer.label} وقت داریم.{price_line} {question}"


def _display_date(value: date) -> str:
    iranian_date = jalali_date.fromgregorian(date=value)
    return f"{iranian_date.day} {_JALALI_MONTHS[iranian_date.month - 1]} {iranian_date.year}".translate(_PERSIAN_DIGITS)


def _choose_listed_day(text: str, values: list[str]) -> str | None:
    weekday_text = text.split("،", 1)[0].removeprefix("روز ").removesuffix(" لطفا").strip("؟.! ").replace(" ", "")
    matches = []
    for value in values:
        day = date.fromisoformat(value)
        iranian_date = jalali_date.fromgregorian(date=day)
        month = _JALALI_MONTHS[iranian_date.month - 1]
        spoken_date = re.search(rf"(?<!\w){iranian_date.day}\s+{month}(?!\w)(?:\s+([0-9]{{4}}))?", text)
        numeric_date = re.search(rf"(?<!\d){iranian_date.year}/0?{iranian_date.month}/0?{iranian_date.day}(?!\d)", text)
        weekday = normalize_persian_text(_WEEKDAYS[day.weekday()]).replace(" ", "")
        if weekday == weekday_text or numeric_date or (spoken_date and spoken_date.group(1) in (None, str(iranian_date.year))):
            matches.append(value)
    return matches[0] if len(matches) == 1 else None


def _display_time(value: str) -> str:
    return value.translate(_PERSIAN_DIGITS)


def _slot_time(slot: Slot) -> tuple[str, str, float]:
    return slot.business_id, slot.doctor_id, slot.start_at.timestamp()


def _offer_key(slot: Slot) -> list[Any]:
    return [slot.slot_id, slot.business_id, slot.doctor_id, slot.doctor_name, slot.start_at.isoformat(), slot.strategy]


def _required_string(data: dict[str, Any], key: str) -> str:
    value = data[key]
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} must be a non-empty string")
    return value


def _booking_strategy(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or not isinstance(value.get("timeTemplate"), dict) or not isinstance(value.get("reserve"), dict):
        raise ValueError("strategy must have timeTemplate and reserve objects")
    time_template, reserve = value["timeTemplate"], value["reserve"]
    time = time_template["time"]
    if type(time) not in (int, float) or (type(time) is float and not isfinite(time)):
        raise ValueError("timeTemplate.time must be a finite number")
    use_voucher, costs = reserve["useVoucher"], reserve["cost"]
    if type(use_voucher) is not bool or not isinstance(costs, list) or not all(isinstance(item, dict) for item in costs):
        raise ValueError("reserve must have a cost array and a boolean useVoucher")
    return {
        "timeTemplate": {"timeId": _required_string(time_template, "timeId"), "time": time},
        "reserve": {
            "branchStaffId": _required_string(reserve, "branchStaffId"),
            "serviceId": _required_string(reserve, "serviceId"),
            "cost": [{"price": _required_string(item, "price"), "asset": _required_string(item, "asset")} for item in costs],
            "useVoucher": use_voucher,
        },
    }


def _doctor_match(text: str, name: str) -> int:
    normalized = normalize_persian_text(name)
    full_name = re.sub(r"^(?:دکتر|doctor|dr)\s+", "", normalized)
    if re.search(rf"(?<!\w){re.escape(full_name)}(?!\w)", text):
        return 2
    surname = normalized.split()[-1]
    return int(bool(re.search(rf"(?<!\w){re.escape(surname)}(?!\w)", text)))
