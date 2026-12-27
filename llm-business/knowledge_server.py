"""Standalone HTTP entry point for the Knowledge API and Swagger UI."""

from __future__ import annotations

import argparse
import hmac
import json
import logging
import os
import re
import sqlite3
import uuid
from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock, Thread
from typing import Any
from urllib.parse import parse_qs, urlsplit

from bson import ObjectId
from pymongo import MongoClient

from conversation_store import ActiveConversationChroma, ConversationStorageError, ConversationStore
from knowledge_query import (
    DEFAULT_RESULT_LIMIT,
    MAX_QUERY_LENGTH,
    MAX_RESULT_LIMIT,
    contextual_knowledge_message,
    doctor_directory,
    doctor_surname_query,
    is_doctor_name_query,
    knowledge_follow_up,
    knowledge_message,
    query_knowledge,
)
from knowledge_store import (
    DEFAULT_COLLECTION,
    MAX_DOCUMENT_BYTES,
    DocumentExists,
    DocumentNotFound,
    InvalidDocument,
    KnowledgeStore,
    document_id,
    embedding_backend,
    prepare_embedding_model,
)
from knowledge_text import KnowledgeTopic, is_greeting, is_off_topic_query
from patient_store import InvalidPatient, PatientConflict, PatientStore
from reservation_flow import ReservationConflict, ReservationError, ReservationFlow, ScheduleError, is_reservation_inquiry


_LOG = logging.getLogger(__name__)
_BASE_DIR = Path(__file__).resolve().parent
_ASSET_DIR = _BASE_DIR / "dashboard" / "swagger"
_API_PREFIX = "/api/v1/knowledge"
_RESERVATION_TURN = "/api/v1/reservation/turn"
_RESERVATION_BOOKINGS = "/api/v1/reservation/bookings"
_RESERVATION_RESCHEDULE = "/api/v1/reservation/reschedule"
_PATIENTS_PATH = "/api/v1/patients"
_MANAGER_CONVERSATION_PATH = "/api/v1/management/conversations"
_METHODS = "GET, POST, PUT, DELETE, OPTIONS"
_OFF_TOPIC_LIMIT = 3
_MODEL_MESSAGES = {
    "MODEL_LOADING": "مدل جست‌وجو در حال آماده‌شدن است. وضعیت را در مسیر /readyz بررسی کنید.",
    "MODEL_UNAVAILABLE": "مدل جست‌وجو آماده نشد. گزارش Docker و دسترسی به فایل‌های مدل را بررسی کنید.",
    "DEMO_DATA_UNAVAILABLE": "دادهٔ نمونه آماده نشد. گزارش Docker را بررسی کنید.",
}
_CHAT_STORAGE_ERROR = {
    "status": "CHAT_STORAGE_UNAVAILABLE",
    "message": "الان دسترسی به تاریخچهٔ گفت‌وگو ممکن نیست. لطفاً کمی بعد دوباره امتحان کنید.",
}
_KNOWLEDGE_ERROR = {
    "status": "KNOWLEDGE_UNAVAILABLE",
    "message": "دسترسی به پایگاه دانش یا مدل Embedding ممکن نیست.",
}
_SWAGGER_INDEX = ("index.html", "text/html; charset=utf-8")
_ASSETS = {
    "/docs": _SWAGGER_INDEX,
    "/docs/knowledge": _SWAGGER_INDEX,
    "/assets/swagger/swagger-ui.css": ("swagger-ui.css", "text/css; charset=utf-8"),
    "/assets/swagger/swagger-ui-bundle.js": ("swagger-ui-bundle.js", "text/javascript; charset=utf-8"),
    "/assets/swagger/swagger-initializer.js": ("swagger-initializer.js", "text/javascript; charset=utf-8"),
    "/assets/swagger/favicon-32x32.png": ("favicon-32x32.png", "image/png"),
}


class KnowledgeServer(ThreadingHTTPServer):
    def __init__(
        self, address: tuple[str, int], store: KnowledgeStore, api_key: str, reservation: ReservationFlow,
        demo_seed: Path | None = None, patients: PatientStore | None = None, patient_api_key: str = "",
        *, conversations: ConversationStore, active_chroma: ActiveConversationChroma, manager_api_key: str = "",
    ) -> None:
        self.store = store
        self.patients = patients
        self.patient_api_key = patient_api_key
        self.manager_api_key = manager_api_key
        self.demo_seed = demo_seed
        self.reservation = reservation
        self.conversations = conversations
        self.active_chroma = active_chroma
        self.chat_locks = tuple(Lock() for _ in range(64))
        self.api_key = api_key
        self.model_status = "MODEL_LOADING"
        self.openapi = json.loads((_ASSET_DIR / "knowledge.openapi.json").read_text(encoding="utf-8"))
        if demo_seed and patients and patient_api_key == "clinic-patient-demo-key":
            self.openapi["x-local-patient-demo"] = True
        super().__init__(address, KnowledgeHandler)
        Thread(target=self._prepare_model, name="embedding-model", daemon=True).start()

    def _prepare_model(self) -> None:
        _LOG.info("Preparing embedding model before serving Knowledge requests")
        try:
            prepare_embedding_model()
            if embedding_backend() == "ollama":
                self.store.check_collection()
        except Exception:
            self.model_status = "MODEL_UNAVAILABLE"
            _LOG.exception("Embedding model preparation failed")
            return

        if self.demo_seed is not None:
            try:
                document = json.loads(self.demo_seed.read_text(encoding="utf-8"))
                self.store.save(document, replace=False)
            except DocumentExists:
                _LOG.info("Demo document is already in ChromaDB")
            except Exception:
                self.model_status = "DEMO_DATA_UNAVAILABLE"
                _LOG.exception("Demo document seeding failed")
                return
            else:
                _LOG.info("Demo document seeded in ChromaDB")

        self.model_status = "READY"
        _LOG.info("Embedding model ready")


class KnowledgeHandler(BaseHTTPRequestHandler):
    server: KnowledgeServer
    _query_chat: tuple[str, str | None, str | None] | None = None
    _knowledge_topic: KnowledgeTopic | None = None
    _conversation_turn: ObjectId | None = None
    _conversation_request: dict[str, Any] | None = None
    _conversation_action: str | None = None

    def _send_model_status(self, status: str) -> None:
        if status == "READY":
            self._send_json({"status": status})
            return
        self._send_json({"status": status, "message": _MODEL_MESSAGES[status]}, HTTPStatus.SERVICE_UNAVAILABLE)

    def _send_json(
        self, payload: dict[str, Any], status: int = HTTPStatus.OK, *, headers: dict[str, str] | None = None,
    ) -> None:
        if self._query_chat and (status < HTTPStatus.BAD_REQUEST or status == HTTPStatus.SERVICE_UNAVAILABLE):
            chat_id, session_id, business_id = self._query_chat
            session_id = (headers or {}).get("X-Reservation-Session", session_id)
            self.server.reservation.save_chat(chat_id, session_id, business_id, self._knowledge_topic)
            payload = {**payload, "chat-id": chat_id}
        if self._conversation_turn is not None and self._query_chat is not None:
            chat_id, conversation_session, conversation_scope = self._query_chat
            conversation_session = (headers or {}).get("X-Reservation-Session", conversation_session)
            if self._knowledge_topic is not None:
                conversation_scope = self._knowledge_topic.business_id
            conversation_scope = conversation_scope if isinstance(conversation_scope, str) else None
            conversation_session = conversation_session if isinstance(conversation_session, str) else None
            turn_id = str(self._conversation_turn)
            transcript = json.dumps({
                "chat_id": chat_id,
                "request": self._conversation_request,
                "response": payload,
                "http_status": int(status),
            }, ensure_ascii=False)
            try:
                self.server.reservation.save_active_turn(chat_id, turn_id, transcript)
                self.server.active_chroma.save_turn(chat_id, turn_id, transcript)
            except (sqlite3.Error, ConversationStorageError):
                _LOG.error("Could not save an active copy of Exon conversation turn %s", turn_id)
                payload = {**_CHAT_STORAGE_ERROR, "chat-id": chat_id}
                status = HTTPStatus.SERVICE_UNAVAILABLE
                headers = None
            try:
                self.server.conversations.finish_turn(
                    self._conversation_turn, status, payload, business_id=conversation_scope,
                    session_id=conversation_session, action=self._conversation_action,
                )
            except ConversationStorageError:
                _LOG.error("MongoDB could not finish Exon conversation turn %s", self._conversation_turn)
                chat_id = payload.get("chat-id")
                payload = dict(_CHAT_STORAGE_ERROR)
                status = HTTPStatus.SERVICE_UNAVAILABLE
                headers = None
                if chat_id:
                    payload["chat-id"] = chat_id
            finally:
                self._conversation_turn = None
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self._send_cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", _METHODS)
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-API-Key, X-Patient-API-Key, X-Manager-API-Key")
        self.send_header("Access-Control-Expose-Headers", "X-Reservation-Session, Content-Disposition")

    def _send_asset(self, filename: str, content_type: str) -> None:
        body = (_ASSET_DIR / filename).read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self, length: int) -> tuple[dict[str, Any] | None, str | None]:
        if length == 0:
            return {}, None
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeError, ValueError, RecursionError):
            return None, "بدنه درخواست باید JSON معتبر باشد."
        if not isinstance(body, dict):
            return None, "بدنه JSON باید یک آبجکت باشد."
        return body, None

    def _is_authorized(self) -> bool:
        if not self.server.api_key:
            return True
        auth = self.headers.get("Authorization", "").strip()
        supplied = auth[7:].strip() if auth.lower().startswith("bearer ") else self.headers.get("X-API-Key", "").strip()
        return hmac.compare_digest(supplied.encode("utf-8"), self.server.api_key.encode("utf-8"))

    def _handle_knowledge(self, method: str, path: str, query: dict[str, list[str]]) -> None:
        action = method, path
        try:
            if action in {("POST", "/create"), ("PUT", "/update"), ("POST", "/query"), ("POST", "/chat/close")}:
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length < 0:
                        raise ValueError
                except ValueError:
                    self._send_json(
                        {"status": "INVALID_JSON", "message": "مقدار Content-Length نامعتبر است."},
                        HTTPStatus.BAD_REQUEST,
                    )
                    return
                if length > MAX_DOCUMENT_BYTES:
                    self._send_json(
                        {"status": "DOCUMENT_TOO_LARGE", "message": "اندازهٔ بدنه نباید از ۶۴ کیلوبایت بیشتر باشد."},
                        HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    )
                    return
                body, error = self._read_json_body(length)
                if body is None:
                    self._send_json({"status": "INVALID_JSON", "message": error}, HTTPStatus.BAD_REQUEST)
                    return
                if path == "/query":
                    self._handle_query(body)
                    return
                if path == "/chat/close":
                    self._close_chat(body)
                    return
                model_status = self.server.model_status
                if model_status != "READY":
                    self._send_model_status(model_status)
                    return
                replace = method == "PUT"
                self.server.store.save(body, replace=replace)
                self._send_json(body, HTTPStatus.OK if replace else HTTPStatus.CREATED)
                return

            if action in {("GET", "/document"), ("DELETE", "/delete")}:
                identifiers = query.get("id", [])
                if len(identifiers) != 1:
                    raise InvalidDocument("یک شناسهٔ سند در پارامتر id بفرستید.")
                identifier = document_id(identifiers[0])
                if method == "GET":
                    self._send_json(self.server.store.get(identifier))
                else:
                    self.server.store.delete(identifier)
                    self._send_json({"id": identifier, "deleted": True})
                return

            self._send_json(
                {"status": "NOT_FOUND", "message": "مسیر پایگاه دانش پیدا نشد."},
                HTTPStatus.NOT_FOUND,
            )
        except InvalidDocument as exc:
            self._send_json({"status": "INVALID_DOCUMENT", "message": str(exc)}, HTTPStatus.BAD_REQUEST)
        except DocumentExists:
            self._send_json(
                {"status": "ALREADY_EXISTS", "message": "سندی با این شناسه وجود دارد. برای جایگزینی از update استفاده کنید."},
                HTTPStatus.CONFLICT,
            )
        except DocumentNotFound:
            self._send_json(
                {"status": "NOT_FOUND", "message": "سندی با این شناسه پیدا نشد."},
                HTTPStatus.NOT_FOUND,
            )
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:
            _LOG.exception("Knowledge API operation failed: %s %s", method, path)
            self._send_json(_KNOWLEDGE_ERROR, HTTPStatus.SERVICE_UNAVAILABLE)

    def _close_chat(self, body: dict[str, Any]) -> None:
        chat_id = body.get("chat-id")
        if not isinstance(chat_id, str) or not re.fullmatch(r"[a-f0-9]{32}", chat_id):
            raise InvalidDocument("chat-id باید همان شناسهٔ ۳۲ کاراکتری باشد که سرویس برمی‌گرداند.")
        if body.keys() != {"chat-id"}:
            raise InvalidDocument("برای پایان دادن به گفت‌وگو فقط chat-id را بفرستید.")

        lock = self.server.chat_locks[hash(chat_id) % len(self.server.chat_locks)]
        with lock:
            try:
                state = self.server.conversations.close_state(chat_id)
                if state != "closed":
                    if state is None and not self.server.conversations.begin_close(chat_id):
                        self._send_json({"status": "CHAT_NOT_FOUND", "message": "تاریخچهٔ این گفت‌وگو پیدا نشد."},
                                        HTTPStatus.NOT_FOUND)
                        return
                    self.server.active_chroma.delete_chat(chat_id)
                    self.server.reservation.delete_active_chat(chat_id)
                    self.server.conversations.finish_close(chat_id)
            except (sqlite3.Error, ConversationStorageError):
                _LOG.error("Exon conversation cleanup could not finish for %s", chat_id)
                self._send_json({
                    "status": "CHAT_CLEANUP_UNAVAILABLE",
                    "message": "پاک‌سازی گفت‌وگو کامل نشد. درخواست پایان را دوباره بفرستید.",
                    "chat-id": chat_id,
                }, HTTPStatus.SERVICE_UNAVAILABLE)
                return
            self._send_json({
                "status": "CHAT_CLOSED",
                "message": "گفت‌وگو پایان یافت. تاریخچه در MongoDB ثبت شده است.",
                "chat-id": chat_id,
            })

    def _handle_query(self, body: dict[str, Any]) -> None:
        continuing = "chat-id" in body
        chat_id = body.get("chat-id") if continuing else uuid.uuid4().hex
        if not isinstance(chat_id, str) or not re.fullmatch(r"[a-f0-9]{32}", chat_id):
            raise InvalidDocument("chat-id باید همان شناسهٔ ۳۲ کاراکتری باشد که سرویس برمی‌گرداند.")

        lock = self.server.chat_locks[hash(chat_id) % len(self.server.chat_locks)]
        with lock:
            original_request = body
            body = dict(body)
            off_topic_count = 0
            if not continuing and body.keys() <= {"business_id"}:
                body["query"] = "سلام"
            if continuing:
                try:
                    close_state = self.server.conversations.close_state(chat_id)
                except ConversationStorageError:
                    self._send_json(_CHAT_STORAGE_ERROR, HTTPStatus.SERVICE_UNAVAILABLE)
                    return
                if close_state is not None:
                    self._send_json({
                        "status": "CHAT_CLOSED",
                        "message": "این گفت‌وگو پایان یافته و قابل ادامه نیست.",
                        "chat-id": chat_id,
                    }, HTTPStatus.GONE)
                    return
                saved = self.server.reservation.get_chat(chat_id)
                if saved is None:
                    self._send_json({"status": "CHAT_NOT_FOUND", "message": "گفت‌وگو با این chat-id پیدا نشد."}, HTTPStatus.NOT_FOUND)
                    return
                session_id, business_id, self._knowledge_topic, off_topic_count = saved
                if "session_id" in body and body["session_id"] != session_id:
                    raise InvalidDocument("session_id با chat-id ارسال‌شده مطابقت ندارد.")
                if session_id is not None:
                    body["session_id"] = session_id
                    if self._knowledge_topic is None:
                        self._knowledge_topic = self.server.reservation.selected_doctor(session_id)
                if business_id is not None:
                    body.setdefault("business_id", business_id)

            try:
                self._conversation_turn = self.server.conversations.start_turn(chat_id, original_request)
            except ConversationStorageError:
                _LOG.error("MongoDB could not start Exon conversation turn")
                self._send_json(_CHAT_STORAGE_ERROR, HTTPStatus.SERVICE_UNAVAILABLE)
                return

            self._query_chat = (chat_id, body.get("session_id"), body.get("business_id"))
            self._conversation_request = original_request
            try:
                if off_topic_count >= _OFF_TOPIC_LIMIT:
                    self._send_off_topic_status(chat_id, off_topic_count)
                else:
                    self._handle_chat_query(body, chat_id)
            except InvalidDocument as exc:
                self._send_json({"status": "INVALID_DOCUMENT", "message": str(exc)}, HTTPStatus.BAD_REQUEST)
            except (BrokenPipeError, ConnectionResetError):
                raise
            except Exception:
                _LOG.exception("Knowledge query failed for conversation %s", chat_id)
                self._send_json(_KNOWLEDGE_ERROR, HTTPStatus.SERVICE_UNAVAILABLE)
            finally:
                self._query_chat = None
                self._knowledge_topic = None
                self._conversation_turn = None
                self._conversation_request = None
                self._conversation_action = None

    def _send_off_topic_status(self, chat_id: str, count: int, *, opening: bool = False) -> None:
        remaining = max(0, _OFF_TOPIC_LIMIT - count)
        if remaining == 0:
            self._conversation_action = "REJECTED"
            code = "CHAT_RESTRICTED"
            message = "سه تا سؤال خارج از موضوع پرسیدید. این گفت‌وگو محدود شده."
            http_status = HTTPStatus.TOO_MANY_REQUESTS
        else:
            code = "OFF_TOPIC_QUERY"
            warning = (
                "این اخطار آخره. اگه یه سؤال دیگه خارج از موضوع بپرسید، این گفت‌وگو محدود می‌شه."
                if remaining == 1
                else "بعد از سه تا سؤال خارج از موضوع، این گفت‌وگو محدود می‌شه."
            )
            greeting = "سلام، فکر کنم اشتباه گرفتید. " if opening else ""
            message = f"{greeting}اینجا کلینیک سلامته. اگه دربارهٔ دکترها، خدمات یا نوبت سؤال دارید، بپرسید. {warning}"
            http_status = HTTPStatus.UNPROCESSABLE_ENTITY
        self._send_json({
            "status": code,
            "message": message,
            "chat-id": chat_id,
            "off_topic_count": count,
            "off_topic_limit": _OFF_TOPIC_LIMIT,
            "remaining_attempts": remaining,
        }, http_status)

    def _handle_chat_query(self, body: dict[str, Any], chat_id: str) -> None:
        structured = any(key in body for key in ("appointment", "confirmed", "booking_id", "patient"))
        text = body.get("query", "" if structured else None)
        if not isinstance(text, str) or len(text.strip()) > MAX_QUERY_LENGTH or (
            ("query" in body or not structured) and not any(ch.isalnum() for ch in text)
        ):
            raise InvalidDocument("فیلد query باید متن معنادار و حداکثر ۱۰۰۰ نویسه باشد.")
        text = text.strip()
        mode = body.get("mode")
        if "mode" in body and mode not in ("knowledge", "reservation"):
            raise InvalidDocument("فیلد mode باید knowledge یا reservation باشد.")
        if mode == "knowledge" and structured:
            raise InvalidDocument("برای فرستادن اطلاعات رزرو، mode را reservation بگذارید یا حذفش کنید.")
        opening = "chat-id" not in body and "session_id" not in body
        follow_up = None
        if "chat-id" in body and mode != "reservation" and not structured:
            follow_up = knowledge_follow_up(text, has_topic=self._knowledge_topic is not None)
        off_topic = follow_up is None and not structured and is_off_topic_query(text)
        if follow_up is None and not off_topic and (
            mode == "reservation" or (mode is None and (structured or "session_id" in body or is_reservation_inquiry(text)))
        ):
            self._reply_to_reservation({**body, "message": text}, opening=opening)
            return

        business_id = None
        if "business_id" in body:
            try:
                business_id = document_id(body["business_id"])
            except InvalidDocument as exc:
                raise InvalidDocument("اگر business_id ارسال می‌شود، باید یک شناسهٔ معتبر باشد.") from exc
        limit = body.get("limit", DEFAULT_RESULT_LIMIT)
        if type(limit) is not int or not 1 <= limit <= MAX_RESULT_LIMIT:
            raise InvalidDocument("فیلد limit باید عدد صحیح بین ۱ تا ۱۰ باشد.")
        if off_topic:
            session_id = body.get("session_id")
            if "session_id" in body and (not isinstance(session_id, str) or not re.fullmatch(r"[a-f0-9]{32}", session_id)):
                raise InvalidDocument("شناسهٔ session_id معتبر نیست.")
            count = self.server.reservation.record_off_topic(chat_id, session_id, business_id, _OFF_TOPIC_LIMIT)
            self._send_off_topic_status(chat_id, count, opening=opening)
            return
        if follow_up is not None:
            message = contextual_knowledge_message(self.server.store, follow_up, self._knowledge_topic, business_id=business_id)
            self._send_reservation(HTTPStatus.OK, message)
            return
        if "session_id" not in body and is_greeting(text):
            message = "سلام، چطور می‌تونم کمکتون کنم؟" if opening else "چطور می‌تونم کمکتون کنم؟"
            self._send_reservation(HTTPStatus.OK, message)
            return

        model_status = self.server.model_status
        if model_status != "READY":
            self._send_model_status(model_status)
            return
        result = query_knowledge(self.server.store, text, max(limit, 2), business_id=business_id)
        if missing_doctor := result.get("missing_doctor"):
            self._knowledge_topic = None
            message = f"ما دکتر {missing_doctor} رو توی این کلینیک نداریم. اگه دکتر دیگه‌ای مدنظرتونه، بگید."
            self._send_reservation(HTTPStatus.OK, message, greet=opening)
            return
        hits = result["results"]
        direct_doctors = [hit for hit in hits if result["action"] == "SHOW_DOCTOR" and is_doctor_name_query(text, hit)]
        if not direct_doctors and mode is None and (not hits or result["action"] == "SHOW_DOCTOR"):
            if surname := doctor_surname_query(text):
                self._reply_to_reservation({**body, "message": f"دکتر {surname}"}, opening=opening)
                return
        if len(direct_doctors) > 1:
            message = "چند تا پزشک با این اسم داریم. اسم کامل دکتر یا اسم کلینیک رو می‌گید؟"
            self._send_reservation(HTTPStatus.OK, message, greet=opening)
            return

        session_id = None
        self._knowledge_topic = None
        if len(hits) == 1:
            hit = hits[0]
            self._knowledge_topic = KnowledgeTopic(
                hit["business"]["id"], hit["type"], hit["id"], (hit.get("asset") or {}).get("doctor_id"),
            )
        if direct_doctors:
            doctor = direct_doctors[0]
            session_id = self.server.reservation.start_for_doctor(doctor["business"]["id"], doctor["id"], doctor["name"])
        message = knowledge_message(hits[:limit], include_prices=result.get("include_prices", False))
        self._send_reservation(HTTPStatus.OK, message, session_id, greet=opening)

    def _send_reservation(
        self, status: HTTPStatus, message: str | dict[str, Any], session_id: str | None = None, *, greet: bool = False,
    ) -> None:
        headers = {"X-Reservation-Session": session_id} if session_id else {}
        if isinstance(message, str):
            if greet:
                message = f"سلام. {message}"
            self._send_json({"action": "TEXT", "message": message}, status, headers=headers)
            return
        headers["Content-Disposition"] = 'attachment; filename="reservation.json"'
        self._send_json({
            "action": "BOOK_APPOINTMENT",
            "message": "باشه، الان وقتتون رو عوض می‌کنم." if "booking_id" in message else "باشه، الان نوبت رو براتون ثبت می‌کنم.",
            **message,
        }, status, headers=headers)

    def _handle_reservation(self, path: str) -> None:
        if self.command != "POST":
            self._send_reservation(HTTPStatus.METHOD_NOT_ALLOWED, "برای این مسیر از POST استفاده کنید.")
            return
        if not self._is_authorized():
            self._send_reservation(HTTPStatus.UNAUTHORIZED, "کلید دسترسی معتبر نیست.")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                raise ReservationError("بدنهٔ JSON لازم است.")
            if length > MAX_DOCUMENT_BYTES:
                self._send_reservation(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "اندازهٔ بدنه بیش از حد مجاز است.")
                return
            body, error = self._read_json_body(length)
            if body is None:
                raise ReservationError(error)
        except ValueError as exc:
            self._send_reservation(HTTPStatus.BAD_REQUEST, str(exc))
            return
        if path == _RESERVATION_BOOKINGS:
            try:
                request_id = body.get("request_id")
                booking, created = self.server.reservation.save_booking(request_id)
                details = self.server.reservation.booking_export(booking)
                if details is not None:
                    business_id, patient, revision = details
                    self.server.conversations.record_booking(
                        request_id, booking, business_id, patient, revision,
                        chat_id=self.server.reservation.chat_for_booking(request_id),
                    )
            except ReservationError as exc:
                self._send_reservation(HTTPStatus.BAD_REQUEST, str(exc))
            except ReservationConflict as exc:
                self._send_reservation(HTTPStatus.CONFLICT, str(exc))
            except ScheduleError as exc:
                self._send_reservation(HTTPStatus.SERVICE_UNAVAILABLE, str(exc))
            except ConversationStorageError:
                _LOG.error("Could not export a confirmed Exon booking %s to MongoDB", request_id)
                self._send_json({
                    "status": "BOOKING_EXPORT_UNAVAILABLE",
                    "message": "نوبت ثبت شد. برای تکمیل ثبت نتیجه در MongoDB همان request_id را دوباره بفرستید.",
                    "request_id": request_id,
                }, HTTPStatus.SERVICE_UNAVAILABLE)
            except sqlite3.Error:
                _LOG.exception("Reservation booking persistence failed")
                self._send_reservation(HTTPStatus.SERVICE_UNAVAILABLE, "ببخشید، الان نتونستم نوبت رو ثبت کنم. لطفاً دوباره امتحان کنید.")
            else:
                self._send_json(booking, HTTPStatus.CREATED if created else HTTPStatus.OK)
            return
        if path == _RESERVATION_RESCHEDULE and "booking_id" not in body:
            self._send_reservation(HTTPStatus.BAD_REQUEST, "لطفاً کد پیگیری رزرو رو در booking_id بفرستید.")
            return
        self._reply_to_reservation(body)

    def _reply_to_reservation(self, body: dict[str, Any], *, opening: bool | None = None) -> None:
        try:
            session_id, message = self.server.reservation.turn(body)
        except ReservationError as exc:
            self._send_reservation(HTTPStatus.BAD_REQUEST, str(exc))
            return
        except ScheduleError as exc:
            self._send_reservation(HTTPStatus.SERVICE_UNAVAILABLE, str(exc))
            return
        except sqlite3.Error:
            _LOG.exception("Reservation conversation persistence failed")
            self._send_reservation(HTTPStatus.SERVICE_UNAVAILABLE, "الان نتونستم اطلاعات نوبت رو ذخیره کنم. لطفاً دوباره امتحان کنید.")
            return
        if opening is None:
            opening = "session_id" not in body
        if self._query_chat and session_id:
            self._knowledge_topic = self.server.reservation.selected_doctor(session_id)
            if self.server.reservation.conversation_stage(session_id) in {"cancelled", "reschedule_cancelled"}:
                self._conversation_action = "REJECTED"
        self._send_reservation(HTTPStatus.OK, message, session_id, greet=opening and "booking_id" not in body)

    def _handle_manager_conversation(self, path: str) -> None:
        key = self.server.manager_api_key
        if not key:
            self._send_json({"status": "MANAGER_API_UNAVAILABLE"}, HTTPStatus.SERVICE_UNAVAILABLE)
            return
        supplied = self.headers.get("X-Manager-API-Key", "")
        if not hmac.compare_digest(supplied.encode("utf-8"), key.encode("utf-8")):
            self._send_json({"status": "UNAUTHORIZED"}, HTTPStatus.UNAUTHORIZED)
            return
        if self.command != "GET":
            self._send_json({"status": "METHOD_NOT_ALLOWED"}, HTTPStatus.METHOD_NOT_ALLOWED, headers={"Allow": "GET"})
            return
        chat_id = path.removeprefix(f"{_MANAGER_CONVERSATION_PATH}/")
        if not re.fullmatch(r"[a-f0-9]{32}", chat_id):
            self._send_json({"status": "INVALID_CHAT_ID"}, HTTPStatus.BAD_REQUEST)
            return
        try:
            data = self.server.conversations.get_conversation(chat_id)
        except ConversationStorageError:
            self._send_json(_CHAT_STORAGE_ERROR, HTTPStatus.SERVICE_UNAVAILABLE)
            return
        if data is None:
            self._send_json({"status": "CHAT_NOT_FOUND"}, HTTPStatus.NOT_FOUND)
            return
        self._send_json(data)

    def _handle_patients(self, path: str) -> None:
        store = self.server.patients
        if store is None:
            self._send_json({"message": "بخش پروندهٔ بیماران هنوز فعال نشده."}, HTTPStatus.SERVICE_UNAVAILABLE)
            return
        supplied_key = self.headers.get("X-Patient-API-Key", "")
        if not hmac.compare_digest(supplied_key.encode("utf-8"), self.server.patient_api_key.encode("utf-8")):
            self._send_json({"message": "کلید دسترسی به پروندهٔ بیماران معتبر نیست."}, HTTPStatus.UNAUTHORIZED)
            return
        try:
            if self.command == "POST" and path == _PATIENTS_PATH:
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError as exc:
                    raise InvalidPatient("اندازهٔ درخواست معتبر نیست.") from exc
                if length <= 0:
                    raise InvalidPatient("مشخصات بیمار رو در بدنهٔ JSON بفرستید.")
                if length > MAX_DOCUMENT_BYTES:
                    self._send_json({"message": "اندازهٔ درخواست بیش از حد مجازه."}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                    return
                body, error = self._read_json_body(length)
                if body is None:
                    raise InvalidPatient(error)
                patient_id, created = store.save(body)
                self._send_json(
                    {"patient_id": patient_id}, HTTPStatus.CREATED if created else HTTPStatus.OK,
                    headers={"Location": f"{_PATIENTS_PATH}/{patient_id}"},
                )
                return
            if self.command == "GET" and path.startswith(f"{_PATIENTS_PATH}/"):
                patient_id = path.removeprefix(f"{_PATIENTS_PATH}/")
                record = store.get(patient_id)
                if record is None:
                    self._send_json({"message": "پروندهٔ بیمار پیدا نشد."}, HTTPStatus.NOT_FOUND)
                    return
                self._send_json(record)
                return
            self._send_json({"message": "این روش برای مسیر پروندهٔ بیمار پشتیبانی نمی‌شه."}, HTTPStatus.METHOD_NOT_ALLOWED)
        except InvalidPatient as exc:
            self._send_json({"message": str(exc)}, HTTPStatus.BAD_REQUEST)
        except PatientConflict as exc:
            self._send_json({"message": str(exc)}, HTTPStatus.CONFLICT)
        except sqlite3.Error:
            _LOG.exception("Patient database operation failed")
            self._send_json({"message": "الان دسترسی به پروندهٔ بیماران ممکن نیست."}, HTTPStatus.SERVICE_UNAVAILABLE)

    def _dispatch(self) -> None:
        url = urlsplit(self.path)
        path = url.path.rstrip("/") or "/"
        if self.command == "GET":
            if path == "/readyz":
                self._send_model_status(self.server.model_status)
                return
            if path == "/":
                self.send_response(HTTPStatus.FOUND)
                self.send_header("Location", "/docs/knowledge")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if path in _ASSETS:
                self._send_asset(*_ASSETS[path])
                return
            if path == f"{_API_PREFIX}/openapi.json":
                self._send_json(self.server.openapi)
                return
        if path == _PATIENTS_PATH or path.startswith(f"{_PATIENTS_PATH}/"):
            self._handle_patients(path)
            return
        if path.startswith(f"{_MANAGER_CONVERSATION_PATH}/"):
            self._handle_manager_conversation(path)
            return
        if path in {_RESERVATION_TURN, _RESERVATION_BOOKINGS, _RESERVATION_RESCHEDULE}:
            self._handle_reservation(path)
            return
        if path.startswith(f"{_API_PREFIX}/"):
            if self._is_authorized():
                self._handle_knowledge(self.command, path[len(_API_PREFIX):], parse_qs(url.query, keep_blank_values=True))
                return
            self._send_json(
                {"error": "Unauthorized", "status": "UNAUTHORIZED", "message": "کلید دسترسی وب‌سرویس معتبر نیست."},
                HTTPStatus.UNAUTHORIZED,
            )
            return
        self._send_json({"status": "NOT_FOUND", "message": "مسیر پایگاه دانش پیدا نشد."}, HTTPStatus.NOT_FOUND)

    do_GET = _dispatch
    do_POST = _dispatch
    do_PUT = _dispatch
    do_DELETE = _dispatch

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Allow", _METHODS)
        self._send_cors_headers()
        self.end_headers()


def _load_dotenv(path: Path) -> None:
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


def _resolve_path(value: str | None, default_rel: str | None = None) -> Path | None:
    raw = (value or "").strip()
    if not raw:
        if default_rel is None:
            return None
        return _BASE_DIR / default_rel
    candidate = Path(raw)
    return candidate if candidate.is_absolute() else (_BASE_DIR / candidate)


def main() -> None:
    _load_dotenv(_BASE_DIR / ".env")
    default_host = os.environ.get("KNOWLEDGE_HOST", "").strip() or "127.0.0.1"
    try:
        default_port = int(os.environ.get("KNOWLEDGE_PORT", "").strip() or "8080")
    except ValueError:
        default_port = 8080

    parser = argparse.ArgumentParser(description="Exon Knowledge service")
    parser.add_argument("--host", default=default_host)
    parser.add_argument("--port", type=int, default=default_port)
    args = parser.parse_args()

    chroma_path = _resolve_path(os.environ.get("CLINIC_CHROMA_PATH"), "knowledge.chroma")
    assert chroma_path is not None
    store = KnowledgeStore(
        chroma_path,
        os.environ.get("CLINIC_CHROMA_COLLECTION") or DEFAULT_COLLECTION,
    )
    logging.basicConfig(level=logging.INFO)
    schedule_path = _resolve_path(os.environ.get("CLINIC_RESERVATION_SCHEDULE"))
    reservation_db = _resolve_path(os.environ.get("CLINIC_RESERVATION_DB"), "reservations.sqlite3")
    assert reservation_db is not None
    demo_seed_path = _resolve_path(os.environ.get("CLINIC_DEMO_SEED"))
    patient_key = os.environ.get("CLINIC_PATIENT_API_KEY", "").strip()
    patient_db = _resolve_path(os.environ.get("CLINIC_PATIENT_DB"), "patients.sqlite3")
    assert patient_db is not None
    patients = PatientStore(patient_db) if patient_key else None
    reservation = ReservationFlow(
        reservation_db,
        schedule_path,
        partial(doctor_directory, store),
        patients=patients,
    )
    mongo_uri = os.environ.get("CLINIC_MONGODB_URI", "").strip() or "mongodb://127.0.0.1:27017"
    mongo_db = os.environ.get("CLINIC_MONGODB_DATABASE", "").strip() or "elham"
    active_chroma_path = _resolve_path(os.environ.get("CLINIC_CONVERSATION_CHROMA_PATH"), "conversation.chroma")
    assert active_chroma_path is not None
    if active_chroma_path.resolve() == chroma_path.resolve():
        parser.error("CLINIC_CONVERSATION_CHROMA_PATH must differ from CLINIC_CHROMA_PATH")
    with MongoClient(mongo_uri, timeoutMS=5000, appname="exon-knowledge") as mongo, KnowledgeServer(
        (args.host, args.port), store, os.environ.get("CLINIC_API_KEY", "").strip(), reservation,
        demo_seed=demo_seed_path, patients=patients, patient_api_key=patient_key,
        conversations=ConversationStore(mongo[mongo_db]["conversation_turns"]),
        active_chroma=ActiveConversationChroma(active_chroma_path),
        manager_api_key=os.environ.get("CLINIC_MANAGER_API_KEY", "").strip(),
    ) as server:
        _LOG.info("Knowledge Swagger listening at http://%s:%s/docs/knowledge", *server.server_address)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
