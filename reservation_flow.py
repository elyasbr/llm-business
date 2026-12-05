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
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from knowledge_text import normalize_persian_text


_YES = {"بله", "اره", "آره", "بلی", "تایید", "تایید میکنم", "تایید می کنم", "بله رزرو کنید", "آره رزرو کن", "yes", "confirm"}
_NO = {"نه", "خیر", "لغو", "نه ممنون", "نمیخوام", "نمی خوام", "رزرو نکنید", "no", "cancel"}
_CLOCK = re.compile(r"ساعت\s*(\d{1,2})(?::(\d{2}))?(?![\d:])|(?<!\d)(\d{1,2}):(\d{2})(?!\d)")
_MOBILE = re.compile(r"(?<!\d)(?:\+98|0098|98|0)9(?:[\s-]*\d){9}(?!\d)")
_NATIONAL_ID = re.compile(r"(?<![0-9])(?:[0-9][ -]?){9}[0-9](?![0-9])")
_DOCTOR_TITLE = re.compile(r"\b(?:دکتر|doctor|dr)\s+(?!(?:برای|چه|کدام|در|دارید|می)\b)\w+")
_PATIENT_STAGES = {"name", "national_id", "mobile", "confirm"}
_PENDING_STAGES = _PATIENT_STAGES | {"offer"}
_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_BOOKING_INQUIRY = re.compile(
    r"\b(?:(?:وقت|نوبت)\s+(?:خالی|آزاد)|(?:اولین|نزدیک\s*ترین)\s+(?:وقت|نوبت)|"
    r"(?:وقت|نوبت)(?:\s+ویزیت)?\s+(?:دارید|دارین|می\s*خوا(?:هم|م)|بگیرم)|"
    r"رزرو\s+(?:وقت|نوبت)|(?:وقت|نوبت)\s+رزرو)\b"
)
_PRICE_INQUIRY = re.compile(r"\b(?:قیمت|هزینه|تعرفه)\b")
_SESSION_TTL = 24 * 60 * 60


class ReservationError(ValueError):
    pass


class ScheduleError(RuntimeError):
    pass


def is_reservation_inquiry(message: str) -> bool:
    text = normalize_persian_text(message)
    return bool((_BOOKING_INQUIRY.search(text) or _CLOCK.search(text)) and not _PRICE_INQUIRY.search(text))


@dataclass(frozen=True)
class Slot:
    slot_id: str
    business_id: str
    doctor_id: str
    doctor_name: str
    start_at: datetime
    available: bool

    @property
    def label(self) -> str:
        return f"{self.doctor_name}، تاریخ {self.start_at:%Y-%m-%d} ساعت {self.start_at:%H:%M}"


class ReservationFlow:
    def __init__(
        self, database: Path, schedule: Path | None,
        doctor_directory: Callable[[str | None], dict[tuple[str, str], str]] | None = None,
    ) -> None:
        self.database = database
        self.schedule = schedule
        self.doctor_directory = doctor_directory
        self.database.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("CREATE TABLE IF NOT EXISTS reservation_sessions (id TEXT PRIMARY KEY, expires INTEGER NOT NULL, state TEXT NOT NULL)")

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
                slots.append(Slot(*fields, starts, row.get("available", True)))
            return sorted(slots, key=lambda slot: slot.start_at)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise ScheduleError("برنامهٔ نوبت‌دهی در دسترس نیست.") from exc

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
        if "session_id" in body and (not isinstance(session_id, str) or not re.fullmatch(r"[a-f0-9]{32}", session_id)):
            raise ReservationError("شناسهٔ مکالمه معتبر نیست.")
        message = body.get("message", "")
        if not isinstance(message, str) or len(message) > 2000:
            raise ReservationError("message باید متن با حداکثر ۲۰۰۰ نویسه باشد.")
        patient = body.get("patient", {})
        if not isinstance(patient, dict):
            raise ReservationError("patient باید یک شیء JSON باشد.")
        for fields, keys in ((body, ("business_id", "doctor_id", "date", "time", "slot_id")), (patient, ("full_name", "national_id", "mobile"))):
            for key in keys:
                if key in fields and (not isinstance(fields[key], str) or not fields[key].strip() or len(fields[key]) > 200):
                    raise ReservationError(f"مقدار {key} معتبر نیست.")
        try:
            if "date" in body:
                if not _DATE.fullmatch(body["date"]):
                    raise ValueError
                datetime.strptime(body["date"], "%Y-%m-%d")
            if "time" in body and not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", body["time"]):
                raise ValueError
        except ValueError as exc:
            raise ReservationError("تاریخ YYYY-MM-DD و ساعت HH:MM را وارد کنید.") from exc

        with closing(sqlite3.connect(self.database, timeout=10)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            now = int(time.time())
            connection.execute("DELETE FROM reservation_sessions WHERE expires <= ?", (now,))
            if session_id:
                row = connection.execute("SELECT state FROM reservation_sessions WHERE id = ?", (session_id,)).fetchone()
                if row is None:
                    raise ReservationError("مکالمه پیدا نشد یا منقضی شده است.")
                state = json.loads(row[0])
            else:
                session_id = uuid.uuid4().hex
                state = {"stage": "search"}
            response = self._advance(state, session_id, message, body, patient)
            connection.execute(
                "INSERT INTO reservation_sessions VALUES (?, ?, ?) ON CONFLICT(id) DO UPDATE SET expires=excluded.expires, state=excluded.state",
                (session_id, now + _SESSION_TTL, json.dumps(state, ensure_ascii=False)),
            )
        return session_id, response

    def _advance(self, state: dict, session_id: str, message: str, body: dict, patient: dict) -> str | dict:
        text = normalize_persian_text(message)
        decision = re.sub(r"[.!؟?،]+$", "", text).strip()
        selection = {key: body[key].strip() for key in ("business_id", "doctor_id", "date", "time", "slot_id") if key in body}
        stage = state["stage"]
        if stage == "complete":
            if decision in _YES and not selection and not patient and "national_id" in state["payload"]["patient"]:
                return state["payload"]
            return "درخواست رزرو این مکالمه آماده شده است. برای نوبت دیگری مکالمهٔ جدیدی شروع کنید."
        if stage == "cancelled" or decision in _NO:
            state.clear()
            state["stage"] = "cancelled"
            return "درخواست رزرو ثبت نشد."

        schedule = self._schedule()
        slots = [slot for slot in schedule if slot.available and slot.start_at > datetime.now(slot.start_at.tzinfo)]
        if stage not in _PATIENT_STAGES and (match := _DATE.search(text)):
            selection.setdefault("date", match.group())
        elif stage not in _PATIENT_STAGES and slots and re.search(r"\b(?:امروز|فردا)\b", text):
            days = int(bool(re.search(r"\bفردا\b", text)))
            selection.setdefault("date", (datetime.now(slots[0].start_at.tzinfo).date() + timedelta(days=days)).isoformat())
        if stage not in _PATIENT_STAGES and (match := _CLOCK.search(text)):
            hour, minute = (match[1], match[2] or "00") if match[1] else (match[3], match[4])
            if int(hour) < 24 and int(minute) < 60:
                selection.setdefault("time", f"{int(hour):02}:{int(minute):02}")
        scope = selection.get("business_id", state.get("business_id"))
        directory = {(slot.business_id, slot.doctor_id): slot.doctor_name for slot in schedule
                     if scope is None or slot.business_id == scope}
        if stage not in _PATIENT_STAGES and "doctor_id" not in selection:
            if self.doctor_directory is not None and (stage == "doctor" or not state.get("doctor_id") or _DOCTOR_TITLE.search(text)):
                directory = {**self.doctor_directory(scope), **directory}
            candidates = [(strength, business, doctor, name)
                          for (business, doctor), name in directory.items()
                          if (strength := _doctor_match(text, name))]
            if candidates:
                strength = max(candidate[0] for candidate in candidates)
                candidates = [candidate for candidate in candidates if candidate[0] == strength]
                previous = (state.get("business_id"), state.get("doctor_id"))
                if len(candidates) > 1:
                    candidates = [candidate for candidate in candidates if candidate[1:3] == previous]
                    if not candidates:
                        state["stage"] = "doctor"
                        return "چند پزشک با این نام پیدا شدند. نام کامل پزشک یا شناسهٔ او را بفرمایید."
                _, business, doctor, name = candidates[0]
                selection.update(business_id=business, doctor_id=doctor, doctor_name=name)
            elif _DOCTOR_TITLE.search(text) or stage == "doctor":
                state["stage"] = "doctor"
                return "پزشک درخواستی در برنامهٔ نوبت‌دهی پیدا نشد. نام کامل یا شناسهٔ پزشک را بفرمایید."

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

        patient_changed = False
        if "full_name" in patient:
            name = patient["full_name"].strip()
            if not _valid_name(name):
                return "نام و نام خانوادگی بیمار را کامل بفرمایید."
            patient_changed |= name != state.get("full_name")
            state["full_name"] = name
        if "national_id" in patient or (stage == "national_id" and decision not in _YES):
            national_id = _national_id(patient.get("national_id", text), strict="national_id" in patient)
            if not national_id:
                return "کد ملی ۱۰ رقمی معتبر بیمار را بفرمایید."
            patient_changed |= national_id != state.get("national_id")
            state["national_id"] = national_id
        if "mobile" in patient or (stage == "mobile" and _MOBILE.search(text)):
            mobile = _mobile(patient.get("mobile", text), strict="mobile" in patient)
            if not mobile:
                return "شمارهٔ موبایل معتبر بیمار را بفرمایید."
            patient_changed |= mobile != state.get("mobile")
            state["mobile"] = mobile
        name = re.sub(r"^(?:اسمم|نامم|اسم من|نام من|نام بیمار)\s*[:،]?\s*", "", message.strip())
        if stage == "name" and not patient.get("full_name") and decision not in _YES and _valid_name(name):
            state["full_name"] = name

        offer = next((slot for slot in slots if _offer_key(slot) == state.get("offer")), None)
        if stage == "confirm" and decision in _YES and not patient_changed and offer is not None and state.get("national_id"):
            payload = {"request_id": session_id, "business_id": offer.business_id,
                       "appointment": {"slot_id": offer.slot_id, "doctor_id": offer.doctor_id,
                                       "doctor_name": offer.doctor_name, "start_at": offer.start_at.isoformat(),
                                       "date": offer.start_at.date().isoformat(), "time": offer.start_at.strftime("%H:%M")},
                       "patient": {"full_name": state["full_name"], "national_id": state["national_id"],
                                   "mobile": state["mobile"]}}
            state.clear()
            state.update(stage="complete", payload=payload)
            return payload

        if stage == "offer" and decision not in _YES and offer is not None:
            return f"{offer.label}. این وقت برایتان مناسب است؟ بله یا خیر بفرمایید."
        if stage in _PENDING_STAGES and offer is not None:
            if not state.get("full_name"):
                state["stage"] = "name"
                return "نام و نام خانوادگی بیمار را بفرمایید."
            if not state.get("national_id"):
                state["stage"] = "national_id"
                return "کد ملی ۱۰ رقمی بیمار را بفرمایید."
            if not state.get("mobile"):
                state["stage"] = "mobile"
                return "شمارهٔ موبایل بیمار را بفرمایید."
            state["stage"] = "confirm"
            return f"{offer.label} برای {state['full_name']}. رزرو را تأیید می‌کنید؟ بله یا خیر بفرمایید."
        if stage in _PENDING_STAGES:
            state.pop("offer", None)
            state.pop("slot_id", None)
            state["stage"] = "search"
            return "وقت پیشنهادی دیگر خالی نیست. برای پیدا کردن وقت دیگری، ساعت یا تاریخ جدید را بفرمایید."

        relevant = [slot for slot in slots if (not state.get("business_id") or slot.business_id == state["business_id"])
                    and (not state.get("doctor_id") or slot.doctor_id == state["doctor_id"])
                    and (not state.get("slot_id") or slot.slot_id == state["slot_id"])
                    and (not state.get("date") or slot.start_at.date().isoformat() == state["date"])]
        if len({slot.business_id for slot in relevant}) > 1:
            return "کدام درمانگاه را در نظر دارید؟ شناسهٔ کسب‌وکار را بفرمایید."
        requested = state.get("time")
        doctor = state.get("doctor_name") or directory.get((state.get("business_id"), state.get("doctor_id")))
        if not relevant:
            state["stage"] = "search"
            if state.get("doctor_id") and not doctor:
                doctor = "پزشک درخواستی"
            if doctor and requested:
                return f"برای ساعت {requested} نزد {doctor} وقت خالی نداریم. ساعت یا تاریخ دیگری را بفرمایید."
            if doctor:
                return f"برای {doctor} در زمان درخواستی وقت خالی نداریم. ساعت یا تاریخ دیگری را بفرمایید."
            return "در محدودهٔ درخواستی وقت خالی پیدا نشد. تاریخ یا پزشک دیگری را بفرمایید."
        exact = next((slot for slot in relevant if slot.start_at.strftime("%H:%M") == requested), None)
        offer = exact or relevant[0]
        state.update(stage="offer", offer=_offer_key(offer), doctor_id=offer.doctor_id,
                     doctor_name=offer.doctor_name, business_id=offer.business_id)
        prefix = f"برای ساعت {requested} نزد {offer.doctor_name} وقت خالی نداریم. " if requested and exact is None else ""
        return f"{prefix}وقت پیشنهادی {offer.label} است. این وقت برایتان مناسب است؟ بله یا خیر بفرمایید."


def _offer_key(slot: Slot) -> list[str]:
    return [slot.slot_id, slot.business_id, slot.doctor_id, slot.doctor_name, slot.start_at.isoformat()]


def _valid_name(value: str) -> bool:
    words = value.strip().split()
    return 2 <= len(words) <= 8 and all(any(char.isalpha() for char in word) and not any(char.isdigit() for char in word) for word in words)


def _mobile(value: str, *, strict: bool) -> str | None:
    normalized = normalize_persian_text(value)
    match = _MOBILE.fullmatch(normalized) if strict else _MOBILE.search(normalized)
    if match is None:
        return None
    digits = re.sub(r"\D", "", match.group())
    return "+98" + digits[-10:]


def _national_id(value: str, *, strict: bool) -> str | None:
    text = normalize_persian_text(value)
    match = _NATIONAL_ID.fullmatch(text) if strict else _NATIONAL_ID.search(text)
    if match is None:
        return None
    digits = match.group().replace(" ", "").replace("-", "")
    if len(set(digits)) == 1:
        return None
    remainder = sum(int(digit) * weight for digit, weight in zip(digits[:9], range(10, 1, -1), strict=True)) % 11
    return digits if int(digits[-1]) == (remainder if remainder < 2 else 11 - remainder) else None


def _doctor_match(text: str, name: str) -> int:
    normalized = normalize_persian_text(name)
    full_name = re.sub(r"^(?:دکتر|doctor|dr)\s+", "", normalized)
    if re.search(rf"(?<!\w){re.escape(full_name)}(?!\w)", text):
        return 2
    surname = normalized.split()[-1]
    return int(bool(re.search(rf"(?<!\w){re.escape(surname)}(?!\w)", text)))
