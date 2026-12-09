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
from math import isfinite
from pathlib import Path
from typing import Any

from knowledge_text import normalize_persian_text


_YES = {
    "بله", "اره", "آره", "بلی", "تایید", "تایید میکنم", "تایید می کنم", "بله رزرو کنید",
    "آره رزرو کن", "بله لطفا", "آره لطفا", "همین خوبه", "همون خوبه", "مناسبه", "yes", "confirm",
}
_NO = {
    "نه", "خیر", "لغو", "نه ممنون", "خیر ممنون", "نه لطفا", "نه فعلا", "نمیخوام", "نمی خوام",
    "رزرو نکنید", "لغوش کن", "no", "cancel",
}
_SELECTION_FIELDS = ("business_id", "doctor_id", "date", "time", "slot_id")
_PERSIAN_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
_MONTHS = ("ژانویه", "فوریه", "مارس", "آوریل", "مه", "ژوئن", "ژوئیه", "اوت", "سپتامبر", "اکتبر", "نوامبر", "دسامبر")
_CLOCK = re.compile(r"ساعت\s*(\d{1,2})(?::(\d{2}))?(?![\d:])|(?<!\d)(\d{1,2}):(\d{2})(?!\d)")
_MOBILE = re.compile(r"(?<!\d)(?:\+98|0098|98|0)9(?:[\s-]*\d){9}(?!\d)")
_NATIONAL_ID = re.compile(r"(?<![0-9])(?:[0-9][ -]?){9}[0-9](?![0-9])")
_DOCTOR_TITLE = re.compile(r"\b(?:دکتر|doctor|dr)\s+(?!(?:برای|چه|کدام|در|دارید|می)\b)\w+")
_PATIENT_STAGES = {"name", "national_id", "mobile", "confirm"}
_PENDING_STAGES = _PATIENT_STAGES | {"offer"}
_DATE = re.compile(r"\b[0-9]{4}-[0-9]{2}-[0-9]{2}\b")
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
    strategy: dict[str, Any] | None

    @property
    def label(self) -> str:
        date = self.start_at
        day = f"{date.day} {_MONTHS[date.month - 1]} {date.year}".translate(_PERSIAN_DIGITS)
        return f"ساعت {_display_time(date.strftime('%H:%M'))}، {day} با {self.doctor_name}"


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
                strategy = _booking_strategy(row["strategy"]) if "strategy" in row else None
                slots.append(Slot(*fields, starts, row.get("available", True), strategy))
            return sorted(slots, key=lambda slot: slot.start_at)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise ScheduleError("ببخشید، الان نمی‌تونم برنامهٔ نوبت‌ها رو ببینم. لطفاً کمی بعد دوباره امتحان کنید.") from exc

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

        patient = body.get("patient", {})
        if not isinstance(patient, dict):
            raise ReservationError("patient باید یک آبجکت JSON باشد.")
        for fields, keys in ((selection, _SELECTION_FIELDS), (patient, ("full_name", "national_id", "mobile"))):
            for key in keys:
                if key in fields and (not isinstance(fields[key], str) or not fields[key].strip() or len(fields[key]) > 200):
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
            if session_id:
                row = connection.execute("SELECT state FROM reservation_sessions WHERE id = ?", (session_id,)).fetchone()
                if row is None:
                    raise ReservationError("مکالمه پیدا نشد یا منقضی شده است.")
                state = json.loads(row[0])
            else:
                session_id = uuid.uuid4().hex
                state = {"stage": "search"}
            response = self._advance(
                state, session_id, message, decision, {key: value.strip() for key, value in selection.items()}, patient,
                structured="appointment" in body,
            )
            connection.execute(
                "INSERT INTO reservation_sessions VALUES (?, ?, ?) ON CONFLICT(id) DO UPDATE SET expires=excluded.expires, state=excluded.state",
                (session_id, now + _SESSION_TTL, json.dumps(state, ensure_ascii=False)),
            )
        return session_id, response

    def _advance(
        self, state: dict, session_id: str, message: str, decision: str, selection: dict, patient: dict, *, structured: bool,
    ) -> str | dict:
        text = normalize_persian_text(message)
        stage = state["stage"]
        if stage == "complete":
            if decision in _YES and not selection and not patient and "json" in state["payload"]:
                return state["payload"]
            return "درخواست این نوبت آماده‌ست. اگه نوبت دیگه‌ای می‌خواید، می‌تونید یه گفت‌وگوی تازه شروع کنید."
        if stage == "cancelled" or decision in _NO:
            state.clear()
            state["stage"] = "cancelled"
            return "باشه، فعلاً نوبتی براتون رزرو نمی‌کنیم."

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
                        return "چند تا پزشک با این اسم داریم. اسم کامل دکتر یا شناسه‌شون رو می‌گید؟"
                _, business, doctor, name = candidates[0]
                selection.update(business_id=business, doctor_id=doctor, doctor_name=name)
            elif _DOCTOR_TITLE.search(text) or stage == "doctor":
                state["stage"] = "doctor"
                return "ببخشید، با این اسم نتونستم دکتر رو پیدا کنم. اسم کامل یا شناسه‌شون رو می‌گید؟"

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
                return "لطفاً هم نام و هم نام خانوادگی بیمار رو بگید."
            patient_changed |= name != state.get("full_name")
            state["full_name"] = name
        if "national_id" in patient or (stage == "national_id" and decision not in _YES):
            national_id = _national_id(patient.get("national_id", text), strict="national_id" in patient)
            if not national_id:
                return "ببخشید، این کد ملی درست به نظر نمی‌رسه. لطفاً هر ۱۰ رقم رو دوباره بگید."
            patient_changed |= national_id != state.get("national_id")
            state["national_id"] = national_id
        if "mobile" in patient or (stage == "mobile" and text and decision not in _YES):
            mobile = _mobile(patient.get("mobile", text), strict="mobile" in patient)
            if not mobile:
                return "ببخشید، شمارهٔ موبایل کامل نیست یا اشتباهه. لطفاً دوباره بگید."
            patient_changed |= mobile != state.get("mobile")
            state["mobile"] = mobile
        name = re.sub(r"^(?:اسمم|نامم|اسم من|نام من|نام بیمار)\s*[:،]?\s*", "", message.strip())
        if stage == "name" and not patient.get("full_name") and decision not in _YES and _valid_name(name):
            state["full_name"] = name

        previous_offer = state.get("offer")
        offer = next((slot for slot in slots if slot.strategy is not None and _offer_key(slot) == previous_offer), None)
        if stage == "confirm" and decision in _YES and not patient_changed and offer is not None and state.get("national_id"):
            payload = {
                "request_id": session_id,
                "patient": {key: state[key] for key in ("full_name", "national_id", "mobile")},
                "json": [{
                    "businessId": offer.business_id,
                    "date": offer.start_at.date().isoformat(),
                    **offer.strategy,
                }],
            }
            state.clear()
            state.update(stage="complete", payload=payload)
            return payload

        if stage == "offer" and decision not in _YES and offer is not None:
            return f"وقت پیشنهادی {offer.label} هست. براتون مناسبه؟"
        if stage in _PENDING_STAGES and offer is not None:
            if not state.get("full_name"):
                state["stage"] = "name"
                return "حتماً. لطفاً نام و نام خانوادگی بیمار رو بگید."
            if not state.get("national_id"):
                state["stage"] = "national_id"
                return "ممنون. کد ملی ۱۰ رقمی بیمار رو هم می‌گید؟"
            if not state.get("mobile"):
                state["stage"] = "mobile"
                return "لطفاً شمارهٔ موبایل بیمار رو هم بگید."
            state["stage"] = "confirm"
            return _confirmation_prompt(offer, state["full_name"])
        if stage in _PENDING_STAGES:
            state.pop("offer", None)
            state.pop("slot_id", None)
            state["stage"] = "search"
            if previous_offer and any(slot.slot_id == previous_offer[0] for slot in slots):
                return "جزئیات اون نوبت عوض شده. لطفاً ساعت دلخواهتون رو دوباره بگید."
            return "متأسفم، اون وقت دیگه خالی نیست. چه روز یا ساعت دیگه‌ای براتون مناسبه؟"

        relevant = [slot for slot in slots if (not state.get("business_id") or slot.business_id == state["business_id"])
                    and (not state.get("doctor_id") or slot.doctor_id == state["doctor_id"])
                    and (not state.get("slot_id") or slot.slot_id == state["slot_id"])
                    and (not state.get("date") or slot.start_at.date().isoformat() == state["date"])]
        if len({slot.business_id for slot in relevant}) > 1:
            return "برای کدوم درمانگاه وقت می‌خواید؟ لطفاً شناسهٔ درمانگاه رو بگید."
        bookable = [slot for slot in relevant if slot.strategy is not None]
        if relevant and not bookable:
            return "ببخشید، الان اطلاعات ثبت این نوبت کامل نیست. لطفاً با پذیرش تماس بگیرید."
        requested = state.get("time")
        doctor = state.get("doctor_name") or directory.get((state.get("business_id"), state.get("doctor_id")))
        if not relevant:
            state["stage"] = "search"
            if state.get("doctor_id") and not doctor:
                doctor = "پزشک درخواستی"
            if doctor and requested:
                return f"متأسفم، برای ساعت {_display_time(requested)} با {doctor} وقت خالی نداریم. چه روز یا ساعت دیگه‌ای براتون مناسبه؟"
            if doctor:
                return f"متأسفم، برای اون زمان با {doctor} وقت خالی نداریم. چه روز یا ساعت دیگه‌ای براتون مناسبه؟"
            return "متأسفم، برای زمانی که گفتید وقت خالی نداریم. یه روز یا ساعت دیگه براتون مناسبه؟"
        exact = next((slot for slot in bookable if slot.start_at.strftime("%H:%M") == requested), None)
        offer = exact or bookable[0]
        state.update(stage="offer", offer=_offer_key(offer), doctor_id=offer.doctor_id,
                     doctor_name=offer.doctor_name, business_id=offer.business_id)
        prefix = ""
        if requested and exact is None:
            prefix = f"متأسفم، برای ساعت {_display_time(requested)} با {offer.doctor_name} وقت خالی نداریم. "
        if structured and all(state.get(key) for key in ("full_name", "national_id", "mobile")):
            state["stage"] = "confirm"
            return prefix + _confirmation_prompt(offer, state["full_name"])
        return f"{prefix}می‌تونم {offer.label} رو پیشنهاد بدم. براتون مناسبه؟"


def _display_time(value: str) -> str:
    return value.translate(_PERSIAN_DIGITS)


def _confirmation_prompt(offer: Slot, name: str) -> str:
    return f"برای {name}، {offer.label} وقت داریم. همین وقت رو رزرو کنم؟"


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
