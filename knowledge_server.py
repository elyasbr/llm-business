"""Standalone HTTP entry point for the Knowledge API and Swagger UI."""

from __future__ import annotations

import argparse
import hmac
import json
import logging
import os
import sqlite3
from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any
from urllib.parse import parse_qs, urlsplit


from knowledge_query import (
    DEFAULT_RESULT_LIMIT,
    MAX_QUERY_LENGTH,
    MAX_RESULT_LIMIT,
    doctor_directory,
    is_doctor_name_query,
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
    embedding_model,
)
from knowledge_text import is_greeting, looks_like_surname
from patient_store import InvalidPatient, PatientConflict, PatientStore
from reservation_flow import ReservationConflict, ReservationError, ReservationFlow, ScheduleError, is_reservation_inquiry


_LOG = logging.getLogger(__name__)
_ASSET_DIR = Path(__file__).resolve().parent / "dashboard" / "swagger"
_API_PREFIX = "/api/v1/knowledge"
_RESERVATION_TURN = "/api/v1/reservation/turn"
_RESERVATION_BOOKINGS = "/api/v1/reservation/bookings"
_RESERVATION_RESCHEDULE = "/api/v1/reservation/reschedule"
_PATIENTS_PATH = "/api/v1/patients"
_METHODS = "GET, POST, PUT, DELETE, OPTIONS"
_MODEL_MESSAGES = {
    "MODEL_LOADING": "مدل جست‌وجو در حال آماده‌شدن است. وضعیت را در مسیر /readyz بررسی کنید.",
    "MODEL_UNAVAILABLE": "مدل جست‌وجو آماده نشد. گزارش Docker و دسترسی به فایل‌های مدل را بررسی کنید.",
    "DEMO_DATA_UNAVAILABLE": "دادهٔ نمونه آماده نشد. گزارش Docker را بررسی کنید.",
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
    ) -> None:
        self.store = store
        self.patients = patients
        self.patient_api_key = patient_api_key
        self.demo_seed = demo_seed
        self.reservation = reservation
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
            embedding_model()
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

    def _send_model_status(self, status: str) -> None:
        if status == "READY":
            self._send_json({"status": status})
            return
        self._send_json({"status": status, "message": _MODEL_MESSAGES[status]}, HTTPStatus.SERVICE_UNAVAILABLE)

    def _send_json(
        self, payload: dict[str, Any], status: int = HTTPStatus.OK, *, headers: dict[str, str] | None = None,
    ) -> None:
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
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-API-Key, X-Patient-API-Key")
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
            if action in {("POST", "/create"), ("PUT", "/update"), ("POST", "/query")}:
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
        except Exception:
            _LOG.exception("Knowledge API operation failed: %s %s", method, path)
            self._send_json(
                {"status": "KNOWLEDGE_UNAVAILABLE", "message": "دسترسی به پایگاه دانش یا مدل Embedding ممکن نیست."},
                HTTPStatus.SERVICE_UNAVAILABLE,
            )

    def _handle_query(self, body: dict[str, Any]) -> None:
        structured = "appointment" in body or "confirmed" in body or "booking_id" in body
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
        if mode == "reservation" or (mode is None and (structured or "session_id" in body or is_reservation_inquiry(text))):
            self._reply_to_reservation({**body, "message": text})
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
        if "session_id" not in body and is_greeting(text):
            self._send_reservation(HTTPStatus.OK, "سلام، چطور می‌تونم کمکتون کنم؟")
            return

        model_status = self.server.model_status
        if model_status != "READY":
            self._send_model_status(model_status)
            return
        result = query_knowledge(self.server.store, text, max(limit, 2), business_id=business_id)
        hits = result["results"]
        if not hits and mode is None and looks_like_surname(text):
            self._reply_to_reservation({**body, "message": f"دکتر {text}"})
            return
        direct_doctors = [hit for hit in hits if result["action"] == "SHOW_DOCTOR" and is_doctor_name_query(text, hit)]
        if len(direct_doctors) > 1:
            self._send_reservation(HTTPStatus.OK, "چند تا پزشک با این اسم داریم. اسم کامل دکتر یا اسم کلینیک رو می‌گید؟")
            return

        session_id = None
        if direct_doctors:
            doctor = direct_doctors[0]
            session_id = self.server.reservation.start_for_doctor(doctor["business"]["id"], doctor["id"], doctor["name"])
        self._send_reservation(HTTPStatus.OK, knowledge_message(hits[:limit]), session_id)

    def _send_reservation(self, status: HTTPStatus, message: str | dict[str, Any], session_id: str | None = None) -> None:
        headers = {"X-Reservation-Session": session_id} if session_id else {}
        if isinstance(message, str):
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
                booking, created = self.server.reservation.save_booking(body.get("request_id"))
            except ReservationError as exc:
                self._send_reservation(HTTPStatus.BAD_REQUEST, str(exc))
            except ReservationConflict as exc:
                self._send_reservation(HTTPStatus.CONFLICT, str(exc))
            except ScheduleError as exc:
                self._send_reservation(HTTPStatus.SERVICE_UNAVAILABLE, str(exc))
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

    def _reply_to_reservation(self, body: dict[str, Any]) -> None:
        try:
            session_id, message = self.server.reservation.turn(body)
        except ReservationError as exc:
            self._send_reservation(HTTPStatus.BAD_REQUEST, str(exc))
            return
        except ScheduleError as exc:
            self._send_reservation(HTTPStatus.SERVICE_UNAVAILABLE, str(exc))
            return
        self._send_reservation(HTTPStatus.OK, message, session_id)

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


def main() -> None:
    parser = argparse.ArgumentParser(description="Exon Knowledge service")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()

    store = KnowledgeStore(
        Path(os.environ.get("CLINIC_CHROMA_PATH") or "knowledge.chroma"),
        os.environ.get("CLINIC_CHROMA_COLLECTION") or DEFAULT_COLLECTION,
    )
    logging.basicConfig(level=logging.INFO)
    schedule = os.environ.get("CLINIC_RESERVATION_SCHEDULE")
    reservation = ReservationFlow(
        Path(os.environ.get("CLINIC_RESERVATION_DB") or "reservations.sqlite3"),
        Path(schedule) if schedule else None,
        partial(doctor_directory, store),
    )
    demo_seed = os.environ.get("CLINIC_DEMO_SEED")
    patient_key = os.environ.get("CLINIC_PATIENT_API_KEY", "").strip()
    patients = PatientStore(Path(os.environ.get("CLINIC_PATIENT_DB") or "patients.sqlite3")) if patient_key else None
    with KnowledgeServer(
        (args.host, args.port), store, os.environ.get("CLINIC_API_KEY", "").strip(), reservation,
        demo_seed=Path(demo_seed) if demo_seed else None, patients=patients, patient_api_key=patient_key,
    ) as server:
        _LOG.info("Knowledge Swagger listening at http://%s:%s/docs/knowledge", *server.server_address)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
