"""HTTP client bridge connecting Salamat Clinic to the Exon Knowledge & Reservation service."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from clinic_i18n import normalize_persian_text

_BASE_DIR = Path(__file__).resolve().parent
_SELECTION_FIELDS = ("business_id", "doctor_id", "date", "time", "slot_id")
_CONFIRM_WORDS = frozenset({
    "بله", "اره", "آره", "بلی", "تایید", "تایید میکنم", "تایید می کنم",
    "بله رزرو کنید", "آره رزرو کن", "بله لطفا", "آره لطفا", "بله ثبت کن",
    "ثبت کن", "ثبت نهایی کن", "همین خوبه", "همون خوبه", "مناسبه", "باشه",
    "yes", "confirm", "yes i confirm", "ok", "okay",
})
_DECLINE_WORDS = frozenset({
    "نه", "خیر", "لغو", "نه ممنون", "خیر ممنون", "نه لطفا", "نه فعلا",
    "نمیخوام", "نمی خوام", "رزرو نکنید", "لغوش کن", "انصراف", "no", "cancel",
})
_KNOWLEDGE_ONLY_HINT = re.compile(
    r"\b(?:قیمت|هزینه|تعرفه|نرخ|چقدر|بیمه|طرف قرارداد|آدرس|نشانی|توضیح|تخصص‌های|خدمات)\b"
)
_CONFIRM_PROMPTS = (
    "همین وقت رو براتون ثبت کنم؟",
    "وقت قبلی‌تون رو با همین ساعت عوض کنم؟",
)


def _load_dotenv_file(dotenv_path: Path | None = None) -> None:
    path = dotenv_path or (_BASE_DIR / ".env")
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def is_confirmation_text(text: str) -> bool:
    cleaned = re.sub(r"[.!؟?،؛\u064b-\u0652]+", "", normalize_persian_text(text)).strip()
    return cleaned in _CONFIRM_WORDS


def is_decline_text(text: str) -> bool:
    cleaned = re.sub(r"[.!؟?،؛\u064b-\u0652]+", "", normalize_persian_text(text)).strip()
    return cleaned in _DECLINE_WORDS


def _is_awaiting_confirmation(action: str | None, message: str | None) -> bool:
    if action != "TEXT" or not message:
        return False
    return any(prompt in message for prompt in _CONFIRM_PROMPTS)


def _is_local_url(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1"}


class ExonBridgeClient:
    """Thread-safe stdlib HTTP client for llm-business Knowledge, Reservation, and Patient APIs."""

    def __init__(
        self,
        base_url: str,
        *,
        business_id: str = "business-1001",
        api_key: str = "",
        patient_api_key: str = "",
        timeout_seconds: float = 8.0,
    ) -> None:
        self.base_url = base_url.strip().rstrip("/")
        if not self.base_url:
            raise ValueError("EXON_KNOWLEDGE_URL must be a non-empty URL.")
        self.business_id = (business_id or "business-1001").strip()
        self.api_key = api_key.strip()
        self.patient_api_key = patient_api_key.strip()
        self.timeout = max(1.0, float(timeout_seconds))
        self._opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({}))
            if _is_local_url(self.base_url)
            else urllib.request.build_opener()
        )
        self._health_lock = threading.Lock()
        self._health_cache: tuple[float, dict[str, Any]] | None = None

    @classmethod
    def from_env(cls, dotenv_path: Path | None = None) -> ExonBridgeClient | None:
        """Build an ExonBridgeClient from environment/.env, or return None when disabled."""
        _load_dotenv_file(dotenv_path)
        mode = os.environ.get("EXON_BACKEND_MODE", "auto").strip().lower() or "auto"
        if mode in {"local", "off", "false", "0", "disabled"}:
            return None
        url = os.environ.get("EXON_KNOWLEDGE_URL", "").strip()
        if not url:
            return None
        business_id = os.environ.get("EXON_BUSINESS_ID", "business-1001").strip() or "business-1001"
        api_key = os.environ.get("EXON_API_KEY", "").strip()
        patient_api_key = os.environ.get("EXON_PATIENT_API_KEY", "").strip()
        try:
            timeout = float(os.environ.get("EXON_TIMEOUT_SECONDS", "8.0").strip() or "8.0")
        except ValueError:
            timeout = 8.0
        return cls(
            url,
            business_id=business_id,
            api_key=api_key,
            patient_api_key=patient_api_key,
            timeout_seconds=timeout,
        )

    def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        use_patient_key: bool = False,
    ) -> tuple[int, dict[str, Any], dict[str, str]]:
        url = f"{self.base_url}{path}"
        headers: dict[str, str] = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        else:
            data = None

        if use_patient_key:
            if self.patient_api_key:
                headers["X-Patient-API-Key"] = self.patient_api_key
        elif self.api_key:
            headers["X-API-Key"] = self.api_key
            headers["Authorization"] = f"Bearer {self.api_key}"

        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                parsed = json.loads(raw) if raw.strip() else {}
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                return resp.status, parsed if isinstance(parsed, dict) else {}, resp_headers
        except urllib.error.HTTPError as err:
            raw = err.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw) if raw.strip() else {}
            except ValueError:
                parsed = {"message": raw or str(err)}
            resp_headers = {k.lower(): v for k, v in err.headers.items()} if err.headers else {}
            return err.code, parsed if isinstance(parsed, dict) else {}, resp_headers
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return 0, {
                "status": "BRIDGE_UNREACHABLE",
                "message": f"ارتباط با سرویس Exon ({self.base_url}) برقرار نشد: {exc}",
            }, {}

    def health_check(self, *, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        with self._health_lock:
            if not force and self._health_cache is not None and (now - self._health_cache[0]) < 3.0:
                return dict(self._health_cache[1])

        status_code, data, _ = self._request("GET", "/readyz")
        if status_code == 0:
            snapshot = {
                "configured": True,
                "reachable": False,
                "model_ready": False,
                "status": "UNREACHABLE",
                "url": self.base_url,
                "business_id": self.business_id,
                "detail": str(data.get("message") or "Exon service unreachable."),
            }
        else:
            model_status = str(data.get("status") or ("READY" if status_code == 200 else f"HTTP_{status_code}"))
            snapshot = {
                "configured": True,
                "reachable": True,
                "model_ready": status_code == 200 and model_status == "READY",
                "status": model_status,
                "url": self.base_url,
                "business_id": self.business_id,
                "detail": str(data.get("message") or ("Ready" if status_code == 200 else model_status)),
            }

        with self._health_lock:
            self._health_cache = (time.monotonic(), snapshot)
        return dict(snapshot)

    def _format_turn_result(
        self,
        status_code: int,
        data: dict[str, Any],
        headers: dict[str, str],
        *,
        fallback_session_id: str | None = None,
    ) -> dict[str, Any]:
        session_id = headers.get("x-reservation-session") or fallback_session_id
        action = str(data.get("action") or "")
        message = str(data.get("message") or "")
        request_id = data.get("request_id")
        booking_id = data.get("booking_id")
        return {
            "ok": 200 <= status_code < 300,
            "status_code": status_code,
            "status": str(data.get("status") or ("OK" if 200 <= status_code < 300 else "ERROR")),
            "action": action,
            "message": message,
            "session_id": session_id,
            "request_id": request_id,
            "booking_id": booking_id,
            "json": data.get("json"),
            "awaiting_confirmation": _is_awaiting_confirmation(action, message),
            "ready_to_book": action == "BOOK_APPOINTMENT" and bool(request_id),
        }

    def query_knowledge(
        self,
        query: str,
        *,
        business_id: str | None = None,
        limit: int = 3,
        mode: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        text = (query or "").strip()
        if not text:
            return {"ok": False, "status": "INVALID_QUERY", "message": "متن پرس‌وجو نمی‌تواند خالی باشد."}

        payload: dict[str, Any] = {"query": text, "limit": max(1, min(int(limit or 3), 10))}
        resolved_biz = (business_id if business_id is not None else self.business_id).strip()
        if resolved_biz:
            payload["business_id"] = resolved_biz
        if mode in {"knowledge", "reservation"}:
            payload["mode"] = mode
        if session_id:
            payload["session_id"] = session_id

        status_code, data, headers = self._request("POST", "/api/v1/knowledge/query", payload)
        if status_code == 503 and data.get("status") in {"MODEL_LOADING", "MODEL_UNAVAILABLE"}:
            if mode != "knowledge" and not _KNOWLEDGE_ONLY_HINT.search(text):
                fallback = self.reservation_turn(
                    message=text,
                    session_id=session_id,
                    business_id=resolved_biz or None,
                )
                if fallback.get("ok"):
                    return fallback
            return {
                "ok": False,
                "status_code": status_code,
                "status": str(data.get("status")),
                "model_ready": False,
                "message": (
                    "مدل جست‌وجوی معنایی Exon (multilingual-e5-base) هنوز بارگذاری نشده است؛ "
                    "اما بررسی پزشکان، زمان‌های آزاد، رزرو و جابه‌جایی نوبت فعال است."
                ),
                "session_id": session_id,
                "awaiting_confirmation": False,
            }

        result = self._format_turn_result(status_code, data, headers, fallback_session_id=session_id)
        if status_code == 200:
            result["model_ready"] = True
        return result

    def reservation_turn(
        self,
        *,
        message: str = "",
        session_id: str | None = None,
        business_id: str | None = None,
        doctor_id: str | None = None,
        date: str | None = None,
        time_str: str | None = None,
        slot_id: str | None = None,
        confirmed: bool | None = None,
        booking_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if message:
            payload["message"] = message
        if session_id:
            payload["session_id"] = session_id
        if booking_id:
            payload["booking_id"] = booking_id
        if confirmed is not None:
            payload["confirmed"] = bool(confirmed)

        appointment: dict[str, str] = {}
        eff_business = (business_id or "").strip()
        if not eff_business and not session_id and not booking_id and self.business_id:
            eff_business = self.business_id
        candidates = {
            "business_id": eff_business,
            "doctor_id": (doctor_id or "").strip(),
            "date": (date or "").strip(),
            "time": (time_str or "").strip(),
            "slot_id": (slot_id or "").strip(),
        }
        for key in _SELECTION_FIELDS:
            if candidates[key]:
                appointment[key] = candidates[key]
        if appointment:
            payload["appointment"] = appointment

        status_code, data, headers = self._request("POST", "/api/v1/reservation/turn", payload)
        return self._format_turn_result(status_code, data, headers, fallback_session_id=session_id)

    def confirm_and_book(self, request_id: str) -> dict[str, Any]:
        req_id = (request_id or "").strip()
        if not req_id:
            return {
                "ok": False,
                "booked": False,
                "rescheduled": False,
                "status": "MISSING_REQUEST_ID",
                "message": "شناسهٔ درخواست رزرو (request_id) برای ثبت نهایی لازم است.",
            }
        status_code, data, _ = self._request("POST", "/api/v1/reservation/bookings", {"request_id": req_id})
        status = str(data.get("status") or "")
        booked = 200 <= status_code < 300 and status in {"BOOKED", "RESCHEDULED"}
        return {
            "ok": 200 <= status_code < 300,
            "status_code": status_code,
            "booked": booked,
            "rescheduled": status == "RESCHEDULED",
            "status": status or ("OK" if 200 <= status_code < 300 else "BOOKING_FAILED"),
            "request_id": data.get("request_id") or req_id,
            "booking_id": data.get("booking_id") or data.get("request_id") or req_id,
            "message": str(data.get("message") or ""),
            "json": data.get("json"),
        }

    def reschedule_booking(
        self,
        booking_id: str,
        *,
        message: str = "",
        session_id: str | None = None,
        business_id: str | None = None,
        date: str | None = None,
        time_str: str | None = None,
        confirmed: bool | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"booking_id": (booking_id or "").strip()}
        if message:
            payload["message"] = message
        if session_id:
            payload["session_id"] = session_id
        if confirmed is not None:
            payload["confirmed"] = bool(confirmed)
        appointment: dict[str, str] = {}
        for key, val in (("business_id", business_id), ("date", date), ("time", time_str)):
            if val and val.strip():
                appointment[key] = val.strip()
        if appointment:
            payload["appointment"] = appointment

        status_code, data, headers = self._request("POST", "/api/v1/reservation/reschedule", payload)
        return self._format_turn_result(status_code, data, headers, fallback_session_id=session_id)

    def register_patient(self, full_name: str, national_id: str, mobile: str) -> dict[str, Any]:
        if not self.patient_api_key:
            return {
                "ok": False,
                "status": "PATIENT_API_UNCONFIGURED",
                "message": "کلید دسترسی پروندهٔ بیماران (EXON_PATIENT_API_KEY) تنظیم نشده است.",
            }
        status_code, data, _ = self._request(
            "POST",
            "/api/v1/patients",
            {
                "full_name": (full_name or "").strip(),
                "national_id": (national_id or "").strip(),
                "mobile": (mobile or "").strip(),
            },
            use_patient_key=True,
        )
        ok = 200 <= status_code < 300 and bool(data.get("patient_id"))
        return {
            "ok": ok,
            "created": status_code == 201,
            "status_code": status_code,
            "patient_id": data.get("patient_id"),
            "status": "REGISTERED" if ok else str(data.get("status") or "PATIENT_ERROR"),
            "message": str(
                data.get("message")
                or ("پروندهٔ بیمار در Exon ثبت شد." if ok else "ثبت پروندهٔ بیمار انجام نشد.")
            ),
        }

    def get_patient(self, patient_id: str) -> dict[str, Any]:
        if not self.patient_api_key:
            return {
                "ok": False,
                "status": "PATIENT_API_UNCONFIGURED",
                "message": "کلید دسترسی پروندهٔ بیماران (EXON_PATIENT_API_KEY) تنظیم نشده است.",
            }
        clean_id = urllib.parse.quote((patient_id or "").strip(), safe="")
        status_code, data, _ = self._request("GET", f"/api/v1/patients/{clean_id}", use_patient_key=True)
        ok = 200 <= status_code < 300
        return {
            "ok": ok,
            "status_code": status_code,
            "patient": data if ok else None,
            "message": "" if ok else str(data.get("message") or "پروندهٔ بیمار پیدا نشد."),
        }
