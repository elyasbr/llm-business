"""Zero-dependency Persian and English dashboard for the AI Medical Receptionist.

Serves the clinic dashboard, call simulator, and SQLite-backed API.
The frontend assets live in dashboard/ and the browser polls /api/state for updates.

Can be launched as a background daemon thread from voice_talk.py or run standalone:
    python web_dashboard.py
"""

from __future__ import annotations

import argparse
import hmac
import json
import logging
import os
import re
import threading
import time
import uuid
from collections import OrderedDict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlsplit

from clinic_ai import ClinicAIEngine
from clinic_db import ClinicDatabase, DEFAULT_DB_PATH, ReceptionistCallAgent
from clinic_i18n import contains_phrase, normalize_persian_text, tr
from knowledge_query import DEFAULT_RESULT_LIMIT, MAX_QUERY_LENGTH, MAX_RESULT_LIMIT, query_knowledge
from knowledge_store import (
    DEFAULT_COLLECTION,
    MAX_DOCUMENT_BYTES,
    DocumentExists,
    DocumentNotFound,
    InvalidDocument,
    KnowledgeStore,
    document_id,
)

MetricsProvider = Callable[[], dict[str, Any]]
_LOG = logging.getLogger(__name__)

_DIGIT_MAP = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def _normalize_phone(raw: str) -> str:
    digits = "".join(ch for ch in str(raw or "").translate(_DIGIT_MAP) if ch.isdigit())
    return digits if 7 <= len(digits) <= 15 else ""


_ASSET_DIR = Path(__file__).resolve().parent / "dashboard"
SWAGGER_ASSETS = {
    "/docs": ("swagger/index.html", "text/html; charset=utf-8"),
    "/docs/assistant": ("swagger/index.html", "text/html; charset=utf-8"),
    "/docs/knowledge": ("swagger/index.html", "text/html; charset=utf-8"),
    "/assets/swagger/swagger-ui.css": ("swagger/swagger-ui.css", "text/css; charset=utf-8"),
    "/assets/swagger/swagger-ui-bundle.js": ("swagger/swagger-ui-bundle.js", "text/javascript; charset=utf-8"),
    "/assets/swagger/swagger-initializer.js": ("swagger/swagger-initializer.js", "text/javascript; charset=utf-8"),
    "/assets/swagger/favicon-32x32.png": ("swagger/favicon-32x32.png", "image/png"),
}
_ASSISTANT_API = "/api/v1/assistant"
_KNOWLEDGE_API = "/api/v1/knowledge"
_ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/customer": ("customer.html", "text/html; charset=utf-8"),
    "/assets/dashboard.css": ("dashboard.css", "text/css; charset=utf-8"),
    "/assets/dashboard.js": ("dashboard.js", "text/javascript; charset=utf-8"),
    "/assets/local-voice.js": ("local_voice.js", "text/javascript; charset=utf-8"),
    "/assets/customer.css": ("customer.css", "text/css; charset=utf-8"),
    "/assets/customer.js": ("customer.js", "text/javascript; charset=utf-8"),
    **SWAGGER_ASSETS,
}


def _default_metrics_provider() -> dict[str, Any]:
    return {
        "status": "STANDALONE",
        "status_label": "نمای مستقل دیتابیس",
        "caller_id": "09129998877",
        "model": "ReceptionistCallAgent (Offline + SQLite)",
        "input_audio_seconds": 0.0,
        "output_audio_seconds": 0.0,
        "estimated_cost_usd": 0.0,
    }


def _assistant_text(value: str) -> str:
    """Match whole words across punctuation and Persian spelling variants."""
    return " ".join(re.sub(r"[^\w]+", " ", normalize_persian_text(value)).split())


def _make_handler(
    db: ClinicDatabase,
    metrics_provider: MetricsProvider,
    quiet: bool = True,
) -> type[BaseHTTPRequestHandler]:
    openapi_spec = json.loads((_ASSET_DIR / "swagger" / "openapi.json").read_text(encoding="utf-8"))
    assistant_spec = json.loads((_ASSET_DIR / "swagger" / "assistant.openapi.json").read_text(encoding="utf-8"))
    knowledge_spec = json.loads((_ASSET_DIR / "swagger" / "knowledge.openapi.json").read_text(encoding="utf-8"))
    call_lock = threading.Lock()
    initial_caller = metrics_provider().get("caller_id", "09129998877")
    ai_engine = ClinicAIEngine.from_env()
    knowledge = KnowledgeStore(
        Path(os.environ.get("CLINIC_CHROMA_PATH") or db.db_path.with_suffix(".chroma")),
        os.environ.get("CLINIC_CHROMA_COLLECTION") or DEFAULT_COLLECTION,
    )
    default_agent = ReceptionistCallAgent(db=db, caller_id=str(initial_caller), ai_engine=ai_engine)
    browser_calls: OrderedDict[str, ReceptionistCallAgent] = OrderedDict()
    latest_customer_call: dict[str, Any] | None = None

    def record_customer_call(call_id: str, agent: ReceptionistCallAgent, source: str) -> None:
        nonlocal latest_customer_call
        if source == "customer" or (
            latest_customer_call is not None and call_id and latest_customer_call.get("call_id") == call_id
        ):
            latest_customer_call = {
                "call_id": call_id,
                "caller_id": agent.caller_id,
                "source": "customer",
                "history": list(agent.history),
                "awaiting_confirmation": agent.awaiting_confirmation,
                "updated_at": time.strftime("%H:%M:%S"),
            }

    def agent_for(call_id: str) -> ReceptionistCallAgent:
        """Use a separate language and booking draft for each browser tab."""
        if not re.fullmatch(r"[0-9a-f]{32}", call_id):
            return default_agent
        if call_id not in browser_calls:
            browser_calls[call_id] = ReceptionistCallAgent(db, caller_id=str(initial_caller), ai_engine=ai_engine)
            if len(browser_calls) > 128:
                browser_calls.popitem(last=False)
        browser_calls.move_to_end(call_id)
        return browser_calls[call_id]

    class DashboardHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            if not quiet:
                super().log_message(format, *args)

        def _send_json(self, payload: dict[str, Any], status: int = HTTPStatus.OK, *, cors: bool = False) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if cors:
                self._send_cors_headers()
            self.end_headers()
            self.wfile.write(body)

        def _send_cors_headers(self) -> None:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-API-Key, X-Clinic-Call-ID")

        def _send_asset(self, filename: str, content_type: str) -> None:
            body = (_ASSET_DIR / filename).read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any]:
            content_len = int(self.headers.get("Content-Length", "0") or 0)
            if content_len <= 0:
                return {}
            raw = self.rfile.read(content_len)
            try:
                data = json.loads(raw.decode("utf-8"))
                return data if isinstance(data, dict) else {}
            except Exception:
                return {}

        def _read_json_body_strict(self) -> tuple[dict[str, Any] | None, str | None]:
            raw_len = (self.headers.get("Content-Length") or "0").strip()
            try:
                content_len = int(raw_len)
            except ValueError:
                return None, "مقدار Content-Length نامعتبر است."
            if content_len <= 0:
                return {}, None
            raw = self.rfile.read(content_len)
            try:
                data = json.loads(raw.decode("utf-8"))
            except Exception:
                return None, "بدنه درخواست باید JSON معتبر باشد."
            if not isinstance(data, dict):
                return None, "بدنه JSON باید یک آبجکت باشد."
            return data, None

        def _is_v1_authorized(self, *, allow_dashboard_origin: bool = True) -> bool:
            configured = os.environ.get("CLINIC_API_KEY", "").strip()
            if not configured:
                return True
            auth = (self.headers.get("Authorization") or "").strip()
            supplied = ""
            if auth.lower().startswith("bearer "):
                supplied = auth[7:].strip()
            elif self.headers.get("X-API-Key"):
                supplied = (self.headers.get("X-API-Key") or "").strip()
            if supplied:
                return hmac.compare_digest(supplied.encode("utf-8"), configured.encode("utf-8"))
            if not allow_dashboard_origin:
                return False
            origin = (self.headers.get("Origin") or "").strip()
            host = (self.headers.get("Host") or "").strip().lower()
            if origin and host and urlsplit(origin).netloc.lower() == host:
                return True
            return False

        def _handle_assistant(self, method: str, path: str, body: dict[str, Any]) -> None:
            if path == "/reply" and method == "POST":
                text = body.get("text")
                if not isinstance(text, str) or len(text.strip()) > 4000 or not _assistant_text(text):
                    self._send_json(
                        {"status": "INVALID_INPUT", "message": "یک متن غیرخالی تا ۴۰۰۰ نویسه وارد کنید."},
                        HTTPStatus.BAD_REQUEST, cors=True,
                    )
                    return

                search = _assistant_text(text)
                best = None
                best_length = 0
                for rule in db.list_assistant_rules():
                    for keyword in rule["keywords"]:
                        phrase = _assistant_text(keyword)
                        if len(phrase) > best_length and contains_phrase(search, phrase):
                            best = {"status": "matched", "answer": rule["answer"], "matched_keyword": keyword, "rule_id": rule["id"]}
                            best_length = len(phrase)
                self._send_json(
                    best or {"status": "no_match", "answer": None, "matched_keyword": None, "rule_id": None},
                    cors=True,
                )
                return

            match = re.fullmatch(r"/rules/([1-9][0-9]{0,18})", path)
            rule_id = int(match[1]) if match else None
            if rule_id is not None and rule_id > 2**63 - 1:
                rule_id = None
            if path == "/rules" and method == "GET":
                rules = db.list_assistant_rules()
                self._send_json({"count": len(rules), "rules": rules}, cors=True)
                return
            if rule_id is not None and method == "GET":
                rule = db.get_assistant_rule(rule_id)
                if rule is not None:
                    self._send_json(rule, cors=True)
                    return
            if rule_id is not None and method == "DELETE":
                if db.delete_assistant_rule(rule_id):
                    self._send_json({"id": rule_id, "deleted": True}, cors=True)
                    return

            if (path == "/rules" and method == "POST") or (rule_id is not None and method == "PUT"):
                keywords = body.get("keywords")
                answer = body.get("answer")
                valid_keywords = isinstance(keywords, list) and 1 <= len(keywords) <= 30 and all(
                    isinstance(word, str) and len(word.strip()) <= 100 and _assistant_text(word) for word in keywords
                )
                if valid_keywords:
                    valid_keywords = len({_assistant_text(word) for word in keywords}) == len(keywords)
                if not valid_keywords or not isinstance(answer, str) or not 1 <= len(answer.strip()) <= 4000:
                    self._send_json(
                        {"status": "INVALID_INPUT", "message": "یک تا ۳۰ کلیدواژهٔ معتبر و غیرتکراری و یک پاسخ متنی وارد کنید."},
                        HTTPStatus.BAD_REQUEST, cors=True,
                    )
                    return
                cleaned = [word.strip() for word in keywords]
                if method == "POST":
                    self._send_json(db.create_assistant_rule(cleaned, answer.strip()), HTTPStatus.CREATED, cors=True)
                    return
                updated = db.update_assistant_rule(rule_id, cleaned, answer.strip())
                if updated is not None:
                    self._send_json(updated, cors=True)
                    return
            self._send_json(
                {"status": "NOT_FOUND", "message": "مسیر یا قانون پاسخ پیدا نشد."},
                HTTPStatus.NOT_FOUND, cors=True,
            )

        def _handle_knowledge(self, method: str, path: str, query: dict[str, list[str]]) -> None:
            action = method, path
            try:
                if action in {("POST", "/create"), ("PUT", "/update"), ("POST", "/query")}:
                    raw_length = (self.headers.get("Content-Length") or "").strip()
                    if raw_length.isdecimal() and int(raw_length) > MAX_DOCUMENT_BYTES:
                        self._send_json(
                            {"status": "DOCUMENT_TOO_LARGE", "message": "اندازهٔ بدنه نباید از ۶۴ کیلوبایت بیشتر باشد."},
                            HTTPStatus.REQUEST_ENTITY_TOO_LARGE, cors=True,
                        )
                        return
                    body, error = self._read_json_body_strict()
                    if body is None:
                        self._send_json({"status": "INVALID_JSON", "message": error}, HTTPStatus.BAD_REQUEST, cors=True)
                        return
                    if path == "/query":
                        text = body.get("query")
                        limit = body.get("limit", DEFAULT_RESULT_LIMIT)
                        if not isinstance(text, str) or len(text.strip()) > MAX_QUERY_LENGTH or not any(ch.isalnum() for ch in text):
                            raise InvalidDocument("فیلد query باید متن معنادار و حداکثر ۱۰۰۰ نویسه باشد.")
                        if type(limit) is not int or not 1 <= limit <= MAX_RESULT_LIMIT:
                            raise InvalidDocument("فیلد limit باید عدد صحیح بین ۱ تا ۱۰ باشد.")
                        self._send_json(query_knowledge(knowledge, text.strip(), limit), cors=True)
                        return
                    replace = method == "PUT"
                    knowledge.save(body, replace=replace)
                    self._send_json(body, HTTPStatus.OK if replace else HTTPStatus.CREATED, cors=True)
                    return

                if action in {("GET", "/document"), ("DELETE", "/delete")}:
                    identifiers = query.get("id", [])
                    if len(identifiers) != 1:
                        raise InvalidDocument("یک شناسهٔ سند در پارامتر id بفرستید.")
                    identifier = document_id(identifiers[0])
                    if method == "GET":
                        self._send_json(knowledge.get(identifier), cors=True)
                    else:
                        knowledge.delete(identifier)
                        self._send_json({"id": identifier, "deleted": True}, cors=True)
                    return

                self._send_json(
                    {"status": "NOT_FOUND", "message": "مسیر پایگاه دانش پیدا نشد."},
                    HTTPStatus.NOT_FOUND, cors=True,
                )
            except InvalidDocument as exc:
                self._send_json({"status": "INVALID_DOCUMENT", "message": str(exc)}, HTTPStatus.BAD_REQUEST, cors=True)
            except DocumentExists:
                self._send_json(
                    {"status": "ALREADY_EXISTS", "message": "سندی با این شناسه وجود دارد. برای جایگزینی از update استفاده کنید."},
                    HTTPStatus.CONFLICT, cors=True,
                )
            except DocumentNotFound:
                self._send_json(
                    {"status": "NOT_FOUND", "message": "سندی با این شناسه پیدا نشد."},
                    HTTPStatus.NOT_FOUND, cors=True,
                )
            except Exception:
                _LOG.exception("Knowledge API operation failed: %s %s", method, path)
                self._send_json(
                    {"status": "KNOWLEDGE_UNAVAILABLE", "message": "دسترسی به پایگاه دانش یا مدل Embedding ممکن نیست."},
                    HTTPStatus.SERVICE_UNAVAILABLE, cors=True,
                )

        def _handle_v1(self, method: str, raw_path: str) -> None:
            parsed = urlsplit(raw_path)
            subpath = parsed.path.rstrip("/") or "/"
            query = parse_qs(parsed.query)
            lang = "fa"

            if subpath == "/api/v1/health" and method == "GET":
                state = db.get_dashboard_state()
                open_slots = sum(1 for s in state["slots"] if s["status"] == "OPEN")
                confirmed = sum(1 for b in state["bookings"] if b["status"] == "CONFIRMED")
                self._send_json({
                    "status": "ok",
                    "language": "fa",
                    "service": state["server_info"]["service_name"],
                    "doctors_count": len(state["doctors"]),
                    "open_slots_count": open_slots,
                    "confirmed_bookings_count": confirmed,
                }, cors=True)
                return

            if subpath == "/api/v1/openapi.json" and method == "GET":
                self._send_json(openapi_spec, cors=True)
                return

            if subpath == f"{_ASSISTANT_API}/openapi.json" and method == "GET":
                self._send_json(assistant_spec, cors=True)
                return

            if subpath == f"{_KNOWLEDGE_API}/openapi.json" and method == "GET":
                self._send_json(knowledge_spec, cors=True)
                return

            is_assistant = subpath.startswith(f"{_ASSISTANT_API}/")
            is_knowledge = subpath.startswith(f"{_KNOWLEDGE_API}/")
            if not self._is_v1_authorized(allow_dashboard_origin=not (is_assistant or is_knowledge)):
                self._send_json(
                    {"error": "Unauthorized", "status": "UNAUTHORIZED", "message": "کلید دسترسی وب‌سرویس معتبر نیست."},
                    status=HTTPStatus.UNAUTHORIZED,
                    cors=True,
                )
                return

            if is_knowledge:
                self._handle_knowledge(method, subpath[len(_KNOWLEDGE_API):], query)
                return

            body: dict[str, Any] = {}
            if method in {"POST", "PUT", "PATCH"}:
                parsed_body, err_msg = self._read_json_body_strict()
                if parsed_body is None:
                    self._send_json({"status": "INVALID_JSON", "message": err_msg}, status=HTTPStatus.BAD_REQUEST, cors=True)
                    return
                body = parsed_body

            if is_assistant:
                self._handle_assistant(method, subpath[len(_ASSISTANT_API):], body)
                return

            if subpath in {"/api/v1", "/api/v1/service-info"}:
                if method == "GET":
                    self._send_json({
                        "language": "fa",
                        "server_info": db.get_server_info(),
                        "endpoints": [
                            {"method": "GET", "path": "/api/v1/health", "summary": "وضعیت سلامت سرور و آمار دیتابیس"},
                            {"method": "GET", "path": "/api/v1/openapi.json", "summary": "مشخصات OpenAPI 3.0 وب‌سرویس"},
                            {"method": "GET", "path": "/docs", "summary": "مستندات تعاملی Swagger UI"},
                            {"method": "GET", "path": "/docs/knowledge", "summary": "مستندات پایگاه دانش معنایی ChromaDB"},
                            {"method": "GET", "path": "/api/v1/service-info", "summary": "کاربردهای این سرور و لیست امکانات"},
                            {"method": "PUT", "path": "/api/v1/service-info", "summary": "به‌روزرسانی کاربردهای سرور در دیتابیس"},
                            {"method": "GET", "path": "/api/v1/doctors", "summary": "جستجو و فهرست پزشکان با کد کسب‌وکار و شرح تخصص (?q=)"},
                            {"method": "POST", "path": "/api/v1/doctors", "summary": "ثبت پزشک جدید با کد کسب‌وکار یکتا"},
                            {"method": "GET/PUT/DELETE", "path": "/api/v1/doctors/{id}", "summary": "دریافت، ویرایش یا حذف پزشک"},
                            {"method": "GET/POST", "path": "/api/v1/slots", "summary": "فهرست یا ثبت زمان نوبت جدید"},
                            {"method": "DELETE", "path": "/api/v1/slots/{slot_id}", "summary": "حذف زمان نوبت بدون رزرو قطعی"},
                            {"method": "GET/POST", "path": "/api/v1/bookings", "summary": "فهرست رزروها یا ثبت قطعی نوبت"},
                            {"method": "POST", "path": "/api/v1/bookings/{code}/cancel", "summary": "لغو نوبت با کد پیگیری"},
                            {"method": "GET", "path": "/api/v1/patients", "summary": "فهرست بیماران"},
                            {"method": "PUT", "path": "/api/v1/patients/{phone}", "summary": "اصلاح نام بیمار"},
                            {"method": "POST", "path": "/api/v1/chat", "summary": "ارسال پیام به منشی هوشمند فارسی"},
                        ],
                    }, cors=True)
                    return
                if method in {"PUT", "POST", "PATCH"} and subpath == "/api/v1/service-info":
                    res = db.update_server_info(body, language=lang)
                    status = HTTPStatus.OK if res.get("updated") else HTTPStatus.BAD_REQUEST
                    self._send_json(res, status=status, cors=True)
                    return

            if subpath == "/api/v1/doctors":
                if method == "GET":
                    q = (query.get("q") or [""])[0]
                    docs = db.list_doctors(q)
                    self._send_json({"count": len(docs), "doctors": docs}, cors=True)
                    return
                if method == "POST":
                    res = db.create_doctor(body, language=lang)
                    status_key = res.get("status")
                    status = (
                        HTTPStatus.CREATED
                        if res.get("created")
                        else (HTTPStatus.CONFLICT if status_key in {"DUPLICATE_BUSINESS_CODE", "DUPLICATE_DOCTOR_ID"} else HTTPStatus.BAD_REQUEST)
                    )
                    self._send_json(res, status=status, cors=True)
                    return

            if subpath.startswith("/api/v1/doctors/"):
                ident = unquote(subpath[len("/api/v1/doctors/"):]).strip("/")
                if ident and "/" not in ident:
                    if method == "GET":
                        doc = db.get_doctor(ident)
                        if not doc:
                            self._send_json({"error": "Doctor not found", "status": "NOT_FOUND", "message": "پزشک یافت نشد."}, status=HTTPStatus.NOT_FOUND, cors=True)
                            return
                        self._send_json({"doctor": doc}, cors=True)
                        return
                    if method in {"PUT", "PATCH"}:
                        res = db.update_doctor(ident, body, language=lang)
                        st = res.get("status")
                        http_status = (
                            HTTPStatus.OK if res.get("updated")
                            else HTTPStatus.NOT_FOUND if st == "NOT_FOUND"
                            else HTTPStatus.CONFLICT if st == "DUPLICATE_BUSINESS_CODE"
                            else HTTPStatus.BAD_REQUEST
                        )
                        self._send_json(res, status=http_status, cors=True)
                        return
                    if method == "DELETE":
                        res = db.delete_doctor(ident, language=lang)
                        st = res.get("status")
                        http_status = (
                            HTTPStatus.OK if res.get("deleted")
                            else HTTPStatus.NOT_FOUND if st == "NOT_FOUND"
                            else HTTPStatus.CONFLICT
                        )
                        self._send_json(res, status=http_status, cors=True)
                        return

            if subpath == "/api/v1/slots":
                if method == "GET":
                    doc_q = (query.get("doctor") or [""])[0]
                    st_q = (query.get("status") or [""])[0]
                    slots = db.list_slots(doctor_identifier=doc_q, status=st_q)
                    self._send_json({"count": len(slots), "slots": slots}, cors=True)
                    return
                if method == "POST":
                    res = db.create_slot(body, language=lang)
                    st = res.get("status")
                    http_status = (
                        HTTPStatus.CREATED if res.get("created")
                        else HTTPStatus.NOT_FOUND if st == "DOCTOR_NOT_FOUND"
                        else HTTPStatus.CONFLICT if st == "DUPLICATE_SLOT_ID"
                        else HTTPStatus.BAD_REQUEST
                    )
                    self._send_json(res, status=http_status, cors=True)
                    return

            if subpath.startswith("/api/v1/slots/") and method == "DELETE":
                slot_id = unquote(subpath[len("/api/v1/slots/"):]).strip("/")
                if slot_id and "/" not in slot_id:
                    res = db.delete_slot(slot_id, language=lang)
                    st = res.get("status")
                    http_status = HTTPStatus.OK if res.get("deleted") else (HTTPStatus.NOT_FOUND if st == "NOT_FOUND" else HTTPStatus.CONFLICT)
                    self._send_json(res, status=http_status, cors=True)
                    return

            if subpath == "/api/v1/patients" and method == "GET":
                patients = db.list_patients()
                self._send_json({"count": len(patients), "patients": patients}, cors=True)
                return

            if subpath.startswith("/api/v1/patients/") and method in {"PUT", "PATCH"}:
                ident = unquote(subpath[len("/api/v1/patients/"):]).strip("/")
                if ident and "/" not in ident:
                    phone = str(body.get("phone") or (ident if ident.startswith("09") or len(ident) >= 11 else ""))
                    nid = str(body.get("national_id") or (ident if len(ident) == 10 and not ident.startswith("09") else ""))
                    res = db.update_patient_info(
                        first_name=str(body.get("first_name") or ""),
                        last_name=str(body.get("last_name") or ""),
                        national_id=nid,
                        phone=phone,
                        language=lang,
                    )
                    st = res.get("status")
                    http_status = HTTPStatus.OK if res.get("updated") else (HTTPStatus.NOT_FOUND if st == "NOT_FOUND" else HTTPStatus.BAD_REQUEST)
                    self._send_json(res, status=http_status, cors=True)
                    return

            if subpath == "/api/v1/bookings":
                if method == "GET":
                    st_q = (query.get("status") or [""])[0]
                    bookings = db.list_bookings(status=st_q)
                    self._send_json({"count": len(bookings), "bookings": bookings}, cors=True)
                    return
                if method == "POST":
                    slot_id = str(body.get("slot_id") or "")
                    first_name = str(body.get("first_name") or "")
                    last_name = str(body.get("last_name") or "")
                    national_id = str(body.get("national_id") or "")
                    phone = str(body.get("phone") or body.get("caller_phone") or "")
                    visit_type = str(body.get("visit_type") or "اول")
                    val = db.validate_booking_info(
                        slot_id=slot_id, first_name=first_name, last_name=last_name,
                        national_id=national_id, phone=phone, language=lang,
                    )
                    if not val.get("valid"):
                        self._send_json({"booked": False, "status": "VALIDATION_ERROR", **val}, status=HTTPStatus.BAD_REQUEST, cors=True)
                        return
                    booked = db.book_appointment(
                        slot_id=slot_id, first_name=first_name, last_name=last_name,
                        national_id=national_id, phone=phone, visit_type=visit_type,
                        confirmed_by_patient=True, language=lang,
                    )
                    st = booked.get("status")
                    http_status = HTTPStatus.CREATED if booked.get("booked") else (HTTPStatus.CONFLICT if "FULL" in str(st) or "DUPLICATE" in str(st) else HTTPStatus.BAD_REQUEST)
                    self._send_json(booked, status=http_status, cors=True)
                    return

            if subpath.startswith("/api/v1/bookings/"):
                rest = unquote(subpath[len("/api/v1/bookings/"):]).strip("/")
                if method == "POST" and rest.endswith("/cancel"):
                    code = rest[:-len("/cancel")].strip("/")
                    res = db.cancel_booking(tracking_code=code, language=lang)
                    http_status = HTTPStatus.OK if res.get("cancelled") else HTTPStatus.NOT_FOUND
                    self._send_json(res, status=http_status, cors=True)
                    return
                if method == "DELETE" and rest and "/" not in rest:
                    res = db.cancel_booking(tracking_code=rest, language=lang)
                    http_status = HTTPStatus.OK if res.get("cancelled") else HTTPStatus.NOT_FOUND
                    self._send_json(res, status=http_status, cors=True)
                    return

            if subpath == "/api/v1/chat" and method == "POST":
                msg = str(body.get("message") or "").strip()
                if not msg:
                    self._send_json({"status": "VALIDATION_ERROR", "message": "فیلد message الزامی است."}, status=HTTPStatus.BAD_REQUEST, cors=True)
                    return
                req_sid = str(body.get("session_id") or "").strip()
                sid = req_sid if re.fullmatch(r"[0-9a-f]{32}", req_sid) else uuid.uuid4().hex
                caller_param = str(body.get("caller_id") or "").strip()
                with call_lock:
                    is_new = sid not in browser_calls
                    agent = agent_for(sid)
                    if caller_param and (is_new or caller_param != agent.caller_id):
                        agent.reset_call(caller_id=caller_param)
                    reply = agent.handle_user_turn(msg)
                    self._send_json({
                        "session_id": sid,
                        "caller_id": agent.caller_id,
                        "language": "fa",
                        "reply": reply,
                        "awaiting_confirmation": agent.awaiting_confirmation,
                        "history": list(agent.history),
                    }, cors=True)
                return

            self._send_json({"error": "Not found", "status": "NOT_FOUND"}, status=HTTPStatus.NOT_FOUND, cors=True)

        def do_OPTIONS(self) -> None:
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Allow", "GET, POST, PUT, PATCH, DELETE, OPTIONS")
            self._send_cors_headers()
            self.end_headers()

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            norm_path = path.rstrip("/") or "/"
            if path == "/api/v1" or path.startswith("/api/v1/"):
                self._handle_v1("GET", self.path)
                return
            if norm_path in _ASSETS:
                self._send_asset(*_ASSETS[norm_path])
                return
            if norm_path == "/api/voice-capabilities":
                self._send_json({"local_voice": False})
                return
            if norm_path == "/api/customer/state":
                phone = _normalize_phone((parse_qs(urlsplit(self.path).query).get("phone") or [""])[0])
                call_id = self.headers.get("X-Clinic-Call-ID", "")
                with call_lock:
                    agent = agent_for(call_id)
                    if phone and len(agent.history) <= 1 and agent.caller_id != phone:
                        agent.reset_call(caller_id=phone)
                    agent.start_call()
                    history = list(agent.history)
                    active_caller = agent.caller_id
                state = db.get_dashboard_state()
                slots_by_doc: dict[str, list[dict[str, Any]]] = {}
                for slot in state["slots"]:
                    if slot["status"] == "OPEN" and int(slot.get("booked_count", 0)) < int(slot.get("capacity", 1)):
                        slots_by_doc.setdefault(slot["doctor_id"], []).append({
                            "slot_id": slot["slot_id"],
                            "day_name": slot["day_name"],
                            "jalali_date": slot["jalali_date"],
                            "time_str": slot["time_str"],
                        })
                public_doctors = [
                    {
                        **doc,
                        "open_slots": slots_by_doc.get(doc["doctor_id"], []),
                        "open_slots_count": len(slots_by_doc.get(doc["doctor_id"], [])),
                    }
                    for doc in state["doctors"]
                ]
                customer_patient = None
                customer_bookings: list[dict[str, Any]] = []
                if phone:
                    for p in state["patients"]:
                        if _normalize_phone(p.get("phone", "")) == phone:
                            customer_patient = {
                                "first_name": p["first_name"],
                                "last_name": p["last_name"],
                                "phone": p["phone"],
                            }
                            break
                    for b in state["bookings"]:
                        if _normalize_phone(b.get("phone", "")) == phone:
                            customer_bookings.append({
                                "tracking_code": b["tracking_code"],
                                "doctor_name": b["doctor_name"],
                                "day_name": b["day_name"],
                                "jalali_date": b["jalali_date"],
                                "time_str": b["time_str"],
                                "status": b["status"],
                                "visit_type": b["visit_type"],
                            })
                self._send_json({
                    "language": "fa",
                    "server_info": state["server_info"],
                    "doctors": public_doctors,
                    "customer_patient": customer_patient,
                    "customer_bookings": customer_bookings,
                    "chat_history": history,
                    "caller_id": active_caller,
                    "session": metrics_provider(),
                })
                return
            if norm_path == "/api/state":
                with call_lock:
                    agent = agent_for(self.headers.get("X-Clinic-Call-ID", ""))
                    agent.start_call()
                    history, language = list(agent.history), agent.language
                    cust_snapshot = dict(latest_customer_call) if latest_customer_call else None
                state = db.get_dashboard_state()
                state["session"] = metrics_provider()
                state["chat_history"] = history
                state["call_language"] = language
                state["customer_call"] = cust_snapshot
                self._send_json(state)
                return
            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            nonlocal latest_customer_call
            path = self.path.split("?", 1)[0]
            if path == "/api/v1" or path.startswith("/api/v1/"):
                self._handle_v1("POST", self.path)
                return
            body = self._read_json_body()
            call_id = self.headers.get("X-Clinic-Call-ID", "")
            source = (self.headers.get("X-Clinic-Source") or str(body.get("source") or "")).strip().lower()
            ui_language = "fa"

            if path == "/api/chat":
                msg = str(body.get("message", "")).strip()
                norm_phone = _normalize_phone(str(body.get("caller_id") or ""))
                with call_lock:
                    agent = agent_for(call_id)
                    if norm_phone and agent.caller_id != norm_phone:
                        agent.caller_id = norm_phone
                    reply = agent.handle_user_turn(msg)
                    record_customer_call(call_id, agent, source)
                    result = {
                        "reply": reply, "history": list(agent.history), "call_language": "fa",
                        "awaiting_confirmation": agent.awaiting_confirmation,
                    }
                self._send_json(result)
                return

            if path == "/api/call_reset":
                with call_lock:
                    agent = agent_for(call_id)
                    norm_caller = _normalize_phone(str(body.get("caller_id") or ""))
                    caller = norm_caller or agent.caller_id
                    agent.reset_call(caller_id=caller)
                    greeting = agent.start_call()
                    record_customer_call(call_id, agent, source)
                    history = list(agent.history)
                self._send_json({"greeting": greeting, "history": history, "call_language": "fa"})
                return

            if path == "/api/call_sync":
                with call_lock:
                    agent = agent_for(call_id)
                    if isinstance(body.get("history"), list):
                        agent.history = [
                            {
                                "role": "patient" if item.get("role") == "patient" else "receptionist",
                                "text": str(item.get("text") or ""),
                            }
                            for item in body["history"]
                            if isinstance(item, dict) and str(item.get("text") or "").strip()
                        ]
                    agent.language = "fa"
                    if "awaiting_confirmation" in body:
                        agent.awaiting_confirmation = bool(body.get("awaiting_confirmation"))
                    record_customer_call(call_id, agent, source)
                    result = {
                        "history": list(agent.history),
                        "call_language": "fa",
                        "awaiting_confirmation": agent.awaiting_confirmation,
                    }
                self._send_json(result)
                return

            if path == "/api/reset":
                with call_lock:
                    result = db.reset_demo_data(language=ui_language)
                    latest_customer_call = None
                    default_agent.reset_call()
                    for agent in browser_calls.values():
                        agent.reset_call()
                self._send_json(result)
                return

            if path == "/api/simulate_booking":
                state = db.get_dashboard_state()
                open_slots = [s for s in state["slots"] if s["status"] == "OPEN"]
                if not open_slots:
                    self._send_json(
                        {
                            "booked": False,
                            "message": tr(
                                ui_language,
                                "همه نوبت‌ها پر شده‌اند. برای تست مجدد روی «بازنشانی دیتابیس دمو» کلیک کنید.",
                                "All slots are full. Reset the demo database to run the test again.",
                            ),
                        }
                    )
                    return

                target_slot = open_slots[0]
                idx = len(state["bookings"]) + 1
                demo_nid = f"008877{1000 + idx:04d}"[-10:]
                demo_phone = f"0912333{4000 + idx:04d}"[-11:]
                details = {
                    "slot_id": target_slot["slot_id"],
                    "first_name": tr(ui_language, "مریم", "Maryam"),
                    "last_name": tr(ui_language, f"علوی-{idx}", f"Alavi-{idx}"),
                    "national_id": demo_nid,
                    "phone": demo_phone,
                }

                val = db.execute_tool(
                    "validate_booking_info",
                    details,
                    language=ui_language,
                )
                if not val.get("valid"):
                    self._send_json(val)
                    return

                booked = db.execute_tool(
                    "book_appointment",
                    {**details, "confirmed_by_patient": True},
                    language=ui_language,
                )
                self._send_json(booked)
                return

            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

        def do_PUT(self) -> None:
            self._handle_v1("PUT", self.path)

        def do_PATCH(self) -> None:
            self._handle_v1("PATCH", self.path)

        def do_DELETE(self) -> None:
            self._handle_v1("DELETE", self.path)

    return DashboardHandler


def create_dashboard_server(
    db: ClinicDatabase,
    metrics_provider: MetricsProvider | None = None,
    host: str = "127.0.0.1",
    port: int = 8080,
    quiet: bool = True,
) -> tuple[ThreadingHTTPServer, int]:
    """Bind ThreadingHTTPServer to the requested port or next available port."""
    provider = metrics_provider or _default_metrics_provider
    handler_cls = _make_handler(db, provider, quiet=quiet)

    last_err: OSError | None = None
    for candidate_port in range(port, port + 20):
        try:
            server = ThreadingHTTPServer((host, candidate_port), handler_cls)
            return server, candidate_port
        except OSError as exc:
            last_err = exc
    raise RuntimeError(f"Could not bind dashboard server near port {port}: {last_err}")


def start_dashboard_server(
    db: ClinicDatabase,
    metrics_provider: MetricsProvider | None = None,
    host: str = "127.0.0.1",
    port: int = 8080,
    quiet: bool = True,
) -> tuple[ThreadingHTTPServer, int, threading.Thread]:
    """Start the web showcase dashboard in a background daemon thread."""
    server, actual_port = create_dashboard_server(
        db=db,
        metrics_provider=metrics_provider,
        host=host,
        port=port,
        quiet=quiet,
    )
    thread = threading.Thread(
        target=server.serve_forever,
        name="clinic-dashboard",
        daemon=True,
    )
    thread.start()
    return server, actual_port, thread


def main() -> int:
    """Run the showcase web dashboard standalone to inspect or test the database."""
    default_host = os.environ.get("DASHBOARD_HOST", "").strip() or "127.0.0.1"
    try:
        default_port = int(os.environ.get("DASHBOARD_PORT", "").strip() or 8080)
    except ValueError:
        default_port = 8080

    parser = argparse.ArgumentParser(
        description="Standalone web dashboard for the AI Medical Receptionist database."
    )
    parser.add_argument("--host", default=default_host)
    parser.add_argument("--port", type=int, default=default_port)
    parser.add_argument("--db-path", default=str(DEFAULT_DB_PATH))
    args = parser.parse_args()

    db = ClinicDatabase(args.db_path)
    server, actual_port = create_dashboard_server(
        db=db,
        host=args.host,
        port=args.port,
        quiet=False,
    )
    print(f"Clinic dashboard running at http://{args.host}:{actual_port}")
    print(f"Swagger UI available at http://{args.host}:{actual_port}/docs")
    print(f"Keyword assistant Swagger UI available at http://{args.host}:{actual_port}/docs/assistant")
    print(f"Knowledge Swagger UI available at http://{args.host}:{actual_port}/docs/knowledge")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nDashboard stopped.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
