"""Multi-provider AI receptionist engine (DeepFA & Gemini) with SQLite tool calling."""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Any

try:
    import httpx
except ImportError:  # pragma: no cover - optional in pure-stdlib mode
    httpx = None

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - optional in pure-stdlib mode
    load_dotenv = None

from clinic_i18n import Language, localized_record, tr

if TYPE_CHECKING:
    from clinic_db import ReceptionistCallAgent


LOG = logging.getLogger("salamat.ai")

INTERACTIONS_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"
DEFAULT_CHAT_MODELS = (
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-4-hydrogen",
)
DEEPFA_BASE_URL = "https://deepfa.ir/api/v1"
DEFAULT_DEEPFA_CHAT_MODELS = (
    "claude-haiku-5-5",
    "deepseek-flash",
    "gemini-4-hydrogen",
    "gpt-6.1-terra",
)
REQUEST_TIMEOUT_SECONDS = 12.0
DEEPFA_TIMEOUT_SECONDS = 18.0
KEY_QUOTA_COOLDOWN_SECONDS = 60.0
KEY_TRANSIENT_COOLDOWN_SECONDS = 12.0
MODEL_MISSING_COOLDOWN_SECONDS = 300.0
MAX_TOOL_ROUNDS = 3
MAX_HISTORY_MESSAGES = 12

_SINGLE_TERMINAL_TOOLS = frozenset({
    "update_patient_info",
    "cancel_booking",
    "validate_booking_info",
    "book_appointment",
    "exon_book_appointment",
    "exon_register_patient",
})


def load_project_dotenv(dotenv_path: Path | None = None) -> None:
    """Load .env from the project root without overwriting already-set env vars."""
    path = dotenv_path or (Path(__file__).resolve().parent / ".env")
    if not path.is_file():
        return
    if load_dotenv is not None:
        load_dotenv(path, override=False)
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


def _split_keys(raw: str) -> list[str]:
    return [item.strip() for item in re.split(r"[\s,;]+", raw or "") if item.strip()]


def _collect_keys_from_env(primary_env: str, fallback_envs: tuple[str, ...]) -> list[str]:
    candidates: list[str] = []
    for env_name in (primary_env, *fallback_envs):
        for key in _split_keys(os.environ.get(env_name, "")):
            if key and key not in candidates:
                candidates.append(key)
    return candidates


def _openai_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": tool["name"],
                "description": tool["description"],
                "parameters": tool["parameters"],
            },
        }
        for tool in tools
    ]


def _thinking_level_for_model(model: str) -> str:
    lowered = model.lower()
    if "flash-lite" in lowered or "3.6-flash" in lowered:
        return "minimal"
    return "low"


def _interaction_tools() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "name": "search_doctors",
            "description": "Search clinic doctors by name, specialty, or branch; pass empty query to list all doctors.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Doctor name, specialty, branch, or empty string."}
                },
            },
        },
        {
            "type": "function",
            "name": "get_available_slots",
            "description": "Check open and full appointment slots for a doctor and optional Persian/English day or date.",
            "parameters": {
                "type": "object",
                "properties": {
                    "doctor_query": {"type": "string", "description": "Doctor ID, name, or specialty."},
                    "day_filter": {"type": "string", "description": "Optional weekday or Jalali date filter."},
                },
                "required": ["doctor_query"],
            },
        },
        {
            "type": "function",
            "name": "lookup_patient",
            "description": "Look up caller's patient record and existing CONFIRMED/CANCELLED bookings.",
            "parameters": {
                "type": "object",
                "properties": {
                    "phone": {"type": "string", "description": "Patient phone number."},
                    "national_id": {"type": "string", "description": "Optional 10-digit national ID."},
                },
            },
        },
        {
            "type": "function",
            "name": "update_patient_info",
            "description": "Update or correct the caller's stored first_name and/or last_name in the SQLite patients table.",
            "parameters": {
                "type": "object",
                "properties": {
                    "first_name": {"type": "string", "description": "Corrected first name; leave empty to keep existing first name."},
                    "last_name": {"type": "string", "description": "Corrected last name; leave empty to keep existing last name."},
                    "national_id": {"type": "string", "description": "Optional 10-digit national ID."},
                    "phone": {"type": "string", "description": "Optional patient phone number."},
                },
            },
        },
        {
            "type": "function",
            "name": "validate_booking_info",
            "description": "Validate slot availability, patient name, phone, and 10-digit Iranian national ID before confirmation.",
            "parameters": {
                "type": "object",
                "properties": {
                    "slot_id": {"type": "string", "description": "Exact slot ID such as SLOT-101."},
                    "first_name": {"type": "string", "description": "Patient first name."},
                    "last_name": {"type": "string", "description": "Patient last name."},
                    "national_id": {"type": "string", "description": "10-digit Iranian national ID."},
                    "phone": {"type": "string", "description": "11-digit mobile phone starting with 09."},
                },
                "required": ["slot_id", "first_name", "last_name", "national_id"],
            },
        },
        {
            "type": "function",
            "name": "book_appointment",
            "description": "Finalize booking ONLY AFTER validate_booking_info passed and patient explicitly confirmed.",
            "parameters": {
                "type": "object",
                "properties": {
                    "slot_id": {"type": "string", "description": "Validated slot ID."},
                    "first_name": {"type": "string", "description": "Patient first name."},
                    "last_name": {"type": "string", "description": "Patient last name."},
                    "national_id": {"type": "string", "description": "Validated 10-digit national ID."},
                    "phone": {"type": "string", "description": "Patient phone number."},
                    "visit_type": {"type": "string", "description": "Visit type ('اول' or 'مجدد')."},
                    "confirmed_by_patient": {"type": "boolean", "description": "Must be true only after explicit user confirmation."},
                },
                "required": ["slot_id", "first_name", "last_name", "national_id", "confirmed_by_patient"],
            },
        },
        {
            "type": "function",
            "name": "cancel_booking",
            "description": "Cancel an existing appointment by its tracking code (e.g. NOBAT-1002).",
            "parameters": {
                "type": "object",
                "properties": {
                    "tracking_code": {"type": "string", "description": "Tracking code such as NOBAT-1002."},
                },
                "required": ["tracking_code"],
            },
        },
    ]


def _exon_interaction_tools() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "name": "exon_query_knowledge",
            "description": "Query the Exon Knowledge & Reservation service for clinic info, doctors, specialties, services, pricing (IRR/USD), contract parties, or natural-language booking inquiries.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "User's Persian or multilingual question or request."},
                    "business_id": {"type": "string", "description": "Optional business ID scope (defaults to configured EXON_BUSINESS_ID)."},
                    "mode": {"type": "string", "description": "Optional 'knowledge' or 'reservation' mode override."},
                    "session_id": {"type": "string", "description": "Optional existing reservation session ID."},
                },
                "required": ["query"],
            },
        },
        {
            "type": "function",
            "name": "exon_reservation_turn",
            "description": "Advance an Exon appointment conversation: list doctors/days, propose a time slot, or pass confirmed=true/false when the caller responds to a slot offer.",
            "parameters": {
                "type": "object",
                "properties": {
                    "message": {"type": "string", "description": "Caller's natural-language message or selection."},
                    "session_id": {"type": "string", "description": "Existing 32-hex reservation session_id."},
                    "doctor_id": {"type": "string", "description": "Optional doctor ID such as person-501."},
                    "date": {"type": "string", "description": "Optional Gregorian ISO date YYYY-MM-DD."},
                    "time": {"type": "string", "description": "Optional 24-hour time HH:MM."},
                    "slot_id": {"type": "string", "description": "Optional explicit slot_id."},
                    "confirmed": {"type": "boolean", "description": "Pass true only after explicit caller confirmation, or false to decline."},
                    "booking_id": {"type": "string", "description": "Optional existing booking_id when rescheduling."},
                },
            },
        },
        {
            "type": "function",
            "name": "exon_book_appointment",
            "description": "Finalize and commit an Exon booking or reschedule after exon_reservation_turn returns action=BOOK_APPOINTMENT and request_id.",
            "parameters": {
                "type": "object",
                "properties": {
                    "request_id": {"type": "string", "description": "32-hex request_id returned after patient confirmation."},
                },
                "required": ["request_id"],
            },
        },
        {
            "type": "function",
            "name": "exon_reschedule_booking",
            "description": "Start or continue rescheduling an existing Exon booking by its booking_id (request_id).",
            "parameters": {
                "type": "object",
                "properties": {
                    "booking_id": {"type": "string", "description": "32-hex tracking/booking_id of the existing appointment."},
                    "message": {"type": "string", "description": "Caller's message with requested new day or time."},
                    "session_id": {"type": "string", "description": "Optional reschedule session_id."},
                    "date": {"type": "string", "description": "Optional Gregorian ISO date YYYY-MM-DD."},
                    "time": {"type": "string", "description": "Optional 24-hour time HH:MM."},
                    "confirmed": {"type": "boolean", "description": "Pass true after explicit confirmation of the new slot."},
                },
                "required": ["booking_id"],
            },
        },
        {
            "type": "function",
            "name": "exon_register_patient",
            "description": "Pre-register a patient's full_name, 10-digit national_id, and mobile in Exon's isolated patient store when requested.",
            "parameters": {
                "type": "object",
                "properties": {
                    "full_name": {"type": "string", "description": "Patient's full first and last name."},
                    "national_id": {"type": "string", "description": "10-digit Iranian national ID."},
                    "mobile": {"type": "string", "description": "Mobile number (09... or +989...)."},
                },
                "required": ["full_name", "national_id"],
            },
        },
    ]


class ClinicAIEngine:
    """Stateless DeepFA / Gemini receptionist engine grounded in live clinic SQLite state."""

    def __init__(
        self,
        api_keys: list[str] | tuple[str, ...] = (),
        models: list[str] | tuple[str, ...] = DEFAULT_CHAT_MODELS,
        *,
        transport: Any = None,
        timeout_seconds: float = REQUEST_TIMEOUT_SECONDS,
        deepfa_api_keys: list[str] | tuple[str, ...] = (),
        deepfa_models: list[str] | tuple[str, ...] = DEFAULT_DEEPFA_CHAT_MODELS,
        deepfa_base_url: str = DEEPFA_BASE_URL,
        deepfa_transport: Any = None,
        prefer_provider: str = "auto",
    ) -> None:
        self._api_keys = [k for k in api_keys if k]
        deduped_models: list[str] = []
        for m in models:
            clean = (m or "").strip()
            if clean and clean not in deduped_models:
                deduped_models.append(clean)
        self._models = deduped_models or list(DEFAULT_CHAT_MODELS)
        self._transport = transport
        self._timeout = timeout_seconds
        self._http = (
            httpx.Client(timeout=timeout_seconds)
            if self._api_keys and transport is None and httpx is not None
            else None
        )

        self._deepfa_keys = [k for k in deepfa_api_keys if k]
        deduped_deepfa_models: list[str] = []
        for m in deepfa_models:
            clean = (m or "").strip()
            if clean and clean not in deduped_deepfa_models:
                deduped_deepfa_models.append(clean)
        self._deepfa_models = deduped_deepfa_models or list(DEFAULT_DEEPFA_CHAT_MODELS)
        self._deepfa_base_url = (deepfa_base_url or DEEPFA_BASE_URL).rstrip("/")
        self._deepfa_transport = deepfa_transport
        self._deepfa_http = (
            httpx.Client(timeout=httpx.Timeout(DEEPFA_TIMEOUT_SECONDS, connect=6.0), trust_env=False)
            if self._deepfa_keys and deepfa_transport is None and httpx is not None
            else None
        )
        self._prefer_provider = (prefer_provider or "auto").strip().lower()
        self._cooldowns: dict[tuple[str, str], float] = {}
        self._lock = threading.Lock()
        self._tools = _interaction_tools()
        self._openai_tools_list = _openai_tools(self._tools)
        self._exon_tools = _exon_interaction_tools()
        self._exon_openai_tools_list = _openai_tools(self._exon_tools)

    @classmethod
    def from_env(cls) -> ClinicAIEngine | None:
        """Create a configured engine from .env / environment, or return None if unconfigured."""
        if os.environ.get("CLINIC_DISABLE_AI_CHAT", "").strip().lower() in {"1", "true", "yes"}:
            return None
        load_project_dotenv()
        prefer_provider = os.environ.get("AI_PROVIDER", "auto").strip().lower() or "auto"
        deepfa_keys = _collect_keys_from_env("DEEPFA_API_KEY", ("DEEPFA_FALLBACK_API_KEYS",))
        gemini_keys = _collect_keys_from_env("GEMINI_API_KEY", ("GEMINI_FALLBACK_API_KEYS", "GEMINI_BACKUP_API_KEYS"))
        if not deepfa_keys and not gemini_keys:
            return None
        custom_deepfa_model = os.environ.get("DEEPFA_CHAT_MODEL", "").strip()
        deepfa_models = ([custom_deepfa_model] if custom_deepfa_model else []) + list(DEFAULT_DEEPFA_CHAT_MODELS)
        custom_gemini_model = os.environ.get("GEMINI_CHAT_MODEL", "").strip()
        gemini_models = ([custom_gemini_model] if custom_gemini_model else []) + list(DEFAULT_CHAT_MODELS)
        return cls(
            api_keys=gemini_keys,
            models=gemini_models,
            deepfa_api_keys=deepfa_keys,
            deepfa_models=deepfa_models,
            deepfa_base_url=os.environ.get("DEEPFA_BASE_URL", DEEPFA_BASE_URL),
            prefer_provider=prefer_provider,
        )

    def close(self) -> None:
        if self._http is not None:
            self._http.close()
        if self._deepfa_http is not None:
            self._deepfa_http.close()

    def _is_cooled_down(self, key: str, model: str) -> bool:
        now = time.monotonic()
        with self._lock:
            until = self._cooldowns.get((key, model), 0.0)
            if until <= now:
                self._cooldowns.pop((key, model), None)
                return False
            return True

    def _set_cooldown(self, key: str, model: str, seconds: float) -> None:
        with self._lock:
            self._cooldowns[(key, model)] = max(self._cooldowns.get((key, model), 0.0), time.monotonic() + seconds)

    def _post_interaction(self, api_key: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if self._transport is not None:
            return self._transport(api_key, payload)
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        }
        if self._http is not None:
            response = self._http.post(INTERACTIONS_URL, headers=headers, json=payload)
            try:
                body = response.json()
            except ValueError:
                body = {}
            return response.status_code, body if isinstance(body, dict) else {}

        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(INTERACTIONS_URL, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            try:
                body = json.loads(err.read().decode("utf-8"))
            except Exception:
                body = {}
            return err.code, body if isinstance(body, dict) else {}

    def _call_with_failover(
        self,
        *,
        model_override: str | None = None,
        payload_without_model: dict[str, Any],
    ) -> tuple[str | None, dict[str, Any] | None]:
        """Try active (model, api_key) pairs, preferring fast available combinations."""
        model_candidates = [model_override] if model_override else list(self._models)
        attempts: list[tuple[str, str]] = []
        for model in model_candidates:
            for key in self._api_keys:
                if not self._is_cooled_down(key, model):
                    attempts.append((model, key))
        if not attempts:
            attempts = [(model, key) for model in model_candidates for key in self._api_keys]

        for model, key in attempts:
            payload = dict(payload_without_model)
            payload["model"] = model
            payload["generation_config"] = {"thinking_level": _thinking_level_for_model(model)}
            try:
                status, data = self._post_interaction(key, payload)
            except Exception as exc:
                LOG.warning("Clinic AI request error on %s (%s).", model, type(exc).__name__)
                self._set_cooldown(key, model, KEY_TRANSIENT_COOLDOWN_SECONDS)
                continue

            if 200 <= status < 300 and isinstance(data, dict) and data.get("steps") is not None:
                return model, data

            if status == 404:
                self._set_cooldown(key, model, MODEL_MISSING_COOLDOWN_SECONDS)
            elif status == 429:
                self._set_cooldown(key, model, KEY_QUOTA_COOLDOWN_SECONDS)
            elif status in (500, 502, 503, 504):
                self._set_cooldown(key, model, KEY_TRANSIENT_COOLDOWN_SECONDS)
            else:
                LOG.warning("Clinic AI HTTP %s on %s.", status, model)
                self._set_cooldown(key, model, KEY_TRANSIENT_COOLDOWN_SECONDS)
        return None, None

    def _post_deepfa_chat(self, api_key: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if self._deepfa_transport is not None:
            return self._deepfa_transport(api_key, payload)
        url = f"{self._deepfa_base_url}/chat/completions"
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        }
        if self._deepfa_http is not None:
            response = self._deepfa_http.post(url, headers=headers, json=payload)
            try:
                body = response.json()
            except ValueError:
                body = {}
            return response.status_code, body if isinstance(body, dict) else {}

        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=DEEPFA_TIMEOUT_SECONDS) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            try:
                body = json.loads(err.read().decode("utf-8"))
            except Exception:
                body = {}
            return err.code, body if isinstance(body, dict) else {}

    def _call_deepfa_with_failover(
        self,
        *,
        model_override: str | None = None,
        payload_without_model: dict[str, Any],
    ) -> tuple[str | None, dict[str, Any] | None]:
        """Try active DeepFA (model, api_key) pairs with quota/error cooldowns."""
        model_candidates = [model_override] if model_override else list(self._deepfa_models)
        attempts: list[tuple[str, str]] = []
        for model in model_candidates:
            for key in self._deepfa_keys:
                cd_key = f"deepfa:{key}"
                if not self._is_cooled_down(cd_key, model):
                    attempts.append((model, key))
        if not attempts:
            attempts = [(model, key) for model in model_candidates for key in self._deepfa_keys]

        for model, key in attempts:
            cd_key = f"deepfa:{key}"
            payload = dict(payload_without_model)
            payload["model"] = model
            try:
                status, data = self._post_deepfa_chat(key, payload)
            except Exception as exc:
                LOG.warning("DeepFA chat request error on %s (%s).", model, type(exc).__name__)
                self._set_cooldown(cd_key, model, KEY_TRANSIENT_COOLDOWN_SECONDS)
                continue

            if 200 <= status < 300 and isinstance(data, dict) and isinstance(data.get("choices"), list) and data["choices"]:
                return model, data

            if status == 404:
                self._set_cooldown(cd_key, model, MODEL_MISSING_COOLDOWN_SECONDS)
            elif status in (402, 429):
                self._set_cooldown(cd_key, model, KEY_QUOTA_COOLDOWN_SECONDS)
            elif status in (400, 401, 403):
                LOG.warning("DeepFA chat HTTP %s on %s.", status, model)
                self._set_cooldown(cd_key, model, MODEL_MISSING_COOLDOWN_SECONDS)
            else:
                LOG.warning("DeepFA chat HTTP %s on %s.", status, model)
                self._set_cooldown(cd_key, model, KEY_TRANSIENT_COOLDOWN_SECONDS)
        return None, None

    @staticmethod
    def _extract_outputs(steps: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
        texts: list[str] = []
        calls: list[dict[str, Any]] = []
        for step in steps:
            if not isinstance(step, dict):
                continue
            step_type = step.get("type")
            if step_type == "model_output":
                for part in step.get("content") or ():
                    if isinstance(part, dict) and part.get("type") == "text" and part.get("text"):
                        texts.append(str(part["text"]).strip())
            elif step_type == "text" and step.get("text"):
                texts.append(str(step["text"]).strip())
            elif step_type == "function_call":
                calls.append(step)
        return "\n".join(t for t in texts if t).strip(), calls

    def _build_system_instruction(self, agent: ReceptionistCallAgent) -> str:
        if agent.db.exon_bridge is not None:
            exon_health = agent.db.exon_bridge.health_check()
            exon_context = {
                "business_id": agent.db.exon_bridge.business_id,
                "caller_phone": agent.caller_id,
                "session_id": getattr(agent, "exon_session_id", None),
                "pending_request_id": getattr(agent, "exon_pending_request_id", None),
                "last_booking_id": getattr(agent, "exon_last_booking_id", None),
                "patient_id": getattr(agent, "exon_patient_id", None),
                "awaiting_confirmation": agent.awaiting_confirmation,
                "exon_health": {
                    "reachable": exon_health.get("reachable"),
                    "model_ready": exon_health.get("model_ready"),
                    "status": exon_health.get("status"),
                },
            }
            return (
                "You are the AI phone receptionist connected to the Exon Knowledge & Reservation Backend.\n"
                "Respond ONLY in natural, polite, spoken Persian (Farsi). Keep every reply warm, helpful, and concise (1 to 3 short sentences, suitable to read aloud over the phone). Never invent doctors, schedules, prices, insurances, or tracking IDs.\n"
                "WORKFLOW RULES:\n"
                "1. Discovery & Knowledge: For questions about clinic info, doctors, specialties, services, prices, or contract parties, call `exon_query_knowledge`. If `exon_health.model_ready` is false, explain politely if semantic knowledge search is unavailable while doctor listing and booking remain active.\n"
                "2. Booking & Availability: For appointment inquiries, doctor lists, open days/hours, or selecting a slot, call `exon_reservation_turn` (passing `session_id` from EXON SESSION CONTEXT whenever present).\n"
                "3. Confirmation & Final Commit: When `awaiting_confirmation` is true and the caller confirms (e.g. بله، تأیید، باشه، ثبت کن), call `exon_reservation_turn(session_id=..., confirmed=true)`. Whenever `exon_reservation_turn` (or `exon_reschedule_booking`) returns `ready_to_book=true` / `request_id`, IMMEDIATELY call `exon_book_appointment(request_id=...)` in the next step so the booking is saved in SQLite and you can read the tracking ID to the caller.\n"
                "4. Rescheduling: If the caller wants to change/fix a booked appointment, call `exon_reschedule_booking` using `last_booking_id` (or ask for the 32-char booking_id if none is known), then confirm and commit with `exon_book_appointment`.\n"
                "5. Patient Profile: Only if the caller explicitly asks to register their patient profile (or provides full name + 10-digit national ID for registration), call `exon_register_patient`.\n\n"
                f"EXON SESSION CONTEXT:\n{json.dumps(exon_context, ensure_ascii=False)}"
            )

        lang: Language = "fa"
        snapshot = agent.db.get_dashboard_state()
        doctors = []
        for raw_d in snapshot.get("doctors", []):
            d = localized_record(raw_d, lang)
            doctors.append({
                "doctor_id": d["doctor_id"],
                "business_code": d.get("business_code") or "",
                "name": d["name"],
                "specialty": d["specialty"],
                "specialty_description": d.get("specialty_description") or d.get("bio") or "",
                "branch": d["branch"],
                "address": d["address"],
                "visit_fee_toman": d["visit_fee_toman"],
            })
        server_info = localized_record(snapshot.get("server_info") or {}, lang)
        doctor_names = {d["doctor_id"]: d["name"] for d in doctors}
        open_slots = []
        for raw_s in snapshot.get("slots", []):
            if raw_s.get("status") != "OPEN" or int(raw_s.get("booked_count", 0)) >= int(raw_s.get("capacity", 1)):
                continue
            s = localized_record(raw_s, lang)
            open_slots.append({
                "slot_id": s["slot_id"],
                "doctor": doctor_names.get(s["doctor_id"], s["doctor_id"]),
                "day": s["day_name"],
                "date": s["jalali_date"],
                "time": s["time_str"],
            })

        lookup = agent.db.lookup_patient(phone=agent.caller_id, default_caller_phone=agent.caller_id, language=lang)
        patient_raw = lookup.get("patient")
        patient = localized_record(patient_raw, lang) if patient_raw else None
        confirmed_bookings = [
            {
                "tracking_code": b["tracking_code"],
                "doctor": b["doctor_name"],
                "date": f"{b['day_name']} {b['jalali_date']}",
                "time": b["time_str"],
                "slot_id": b["slot_id"],
            }
            for b in lookup.get("bookings", [])
            if b.get("status") == "CONFIRMED"
        ]

        caller_context = {
            "caller_phone": agent.caller_id,
            "known_patient": {
                "first_name": (patient or {}).get("first_name") or agent.first_name,
                "last_name": (patient or {}).get("last_name") or agent.last_name,
                "national_id": (patient or {}).get("national_id") or agent.national_id,
            },
            "active_bookings": confirmed_bookings,
            "draft_selected_slot_id": agent.selected_slot["slot_id"] if agent.selected_slot else None,
            "awaiting_booking_confirmation": agent.awaiting_confirmation,
            "pending_validated_booking": getattr(agent, "pending_booking", None),
        }

        lang_rule = (
            "Respond ONLY in natural, polite, spoken Persian (Farsi). Keep every reply warm, helpful, and concise (1 to 3 short sentences, suitable to read aloud over the phone). Never use English except tracking/slot IDs when needed."
            if lang == "fa"
            else "Respond ONLY in natural, polite, spoken English. Keep every reply warm, helpful, and concise (1 to 3 short sentences, suitable for phone speech)."
        )

        return (
            "You are the AI phone receptionist for Salamat Clinic (کلینیک سلامت).\n"
            f"{lang_rule}\n"
            "Rules:\n"
            "1. Ground EVERY answer strictly in the Live Database Snapshot below and tool outputs. Never invent doctors, dates, hours, fees, addresses, or tracking codes.\n"
            "2. Patient name corrections: If the patient says their stored name or last name is wrong, call `update_patient_info` as soon as you know the corrected first_name and/or last_name. If they say their name is wrong without giving the new spelling yet, warmly ask them to say the correct first and last name.\n"
            "3. Booking workflow:\n"
            "   - When `awaiting_booking_confirmation` is `false`: once the slot is chosen, if `known_patient` already has non-empty `first_name`, `last_name`, and `national_id`, use them directly to call `validate_booking_info` immediately (do NOT ask a returning caller for their name/ID again unless they ask to change it); otherwise collect slot + full name + 10-digit national ID and call `validate_booking_info` BEFORE `book_appointment`.\n"
            "   - When `awaiting_booking_confirmation` is `true` and `pending_validated_booking` is present: if the patient confirms (e.g., «بله», «بله لطفاً», «تأیید», «ثبت نهایی کن», «اره», «باشه», «yes», «confirm»), you MUST immediately call `book_appointment` with `confirmed_by_patient=True` and the exact fields from `pending_validated_booking` — do NOT call `validate_booking_info` again.\n"
            "4. Cancellations: If the caller wants to cancel and only has one active booking (or asks to cancel their appointment), you can either confirm which tracking code from active_bookings to cancel or cancel directly when unambiguous.\n"
            "5. Voice STT resilience & unclear turns: Speech-to-text may mishear words (for example 'دکتر برای خطر نداریم' or partial phrases). Do NOT repeat a generic robotic menu; briefly clarify what they meant or answer from the closest clinic data.\n"
            "6. If the user simply says 'نه' / 'no' with nothing pending, respond politely and ask if there is anything else you can help with.\n"
            "7. If asked about a doctor's business code, specialty details/description, or what this server does, answer directly from DOCTORS and SERVER INFO below.\n\n"
            f"SERVER INFO:\n{json.dumps(server_info, ensure_ascii=False)}\n\n"
            f"CALLER CONTEXT:\n{json.dumps(caller_context, ensure_ascii=False)}\n\n"
            f"DOCTORS:\n{json.dumps(doctors, ensure_ascii=False)}\n\n"
            f"OPEN SLOTS:\n{json.dumps(open_slots, ensure_ascii=False)}"
        )

    @staticmethod
    def _build_user_prompt(agent: ReceptionistCallAgent, raw_user_text: str) -> str:
        # Exclude the just-appended latest user message when building prior dialogue turns.
        prior = agent.history[:-1]
        recent = prior[-MAX_HISTORY_MESSAGES:]
        if not recent:
            return raw_user_text
        lines = []
        for item in recent:
            speaker = "بیمار" if item.get("role") == "patient" else "منشی"
            text = (item.get("text") or "").strip().replace("\n", " ")
            if text:
                lines.append(f"{speaker}: {text}")
        if not lines:
            return raw_user_text
        transcript = "\n".join(lines)
        return (
            f"گفت‌وگوی قبلی تماس:\n{transcript}\n\n"
            f"پیام جدید بیمار (همین مورد را پاسخ بده):\n{raw_user_text}"
        )

    def _sync_agent_and_format(
        self,
        agent: ReceptionistCallAgent,
        tool_name: str,
        args: dict[str, Any],
        result: dict[str, Any],
    ) -> str | None:
        """Update agent draft fields after tool execution and optionally format instant reply."""
        lang: Language = "fa"

        if tool_name == "update_patient_info":
            agent.awaiting_name_correction = False
            if result.get("updated") and result.get("patient"):
                p = result["patient"]
                agent.first_name = p["first_name"]
                agent.last_name = p["last_name"]
                agent.known_patient = True
                if getattr(agent, "pending_booking", None) is not None:
                    agent.pending_booking["first_name"] = p["first_name"]
                    agent.pending_booking["last_name"] = p["last_name"]
                return f"✅ {result['message']}"
            return f"⚠️ {result.get('message', '')}".strip()

        if tool_name == "cancel_booking":
            if result.get("cancelled"):
                agent.awaiting_cancellation_code = False
                return f"✅ {result['message']}"
            if result.get("status") == "NOT_FOUND":
                return f"⚠️ {result['message']}"
            return None

        if tool_name == "validate_booking_info":
            if result.get("valid") and result.get("summary"):
                s = result["summary"]
                agent.selected_slot = {
                    "slot_id": s["slot_id"],
                    "doctor_name": s["doctor_name"],
                    "date": s["date"],
                    "time": s["time"],
                }
                agent.first_name = str(args.get("first_name") or agent.first_name)
                agent.last_name = str(args.get("last_name") or agent.last_name)
                agent.national_id = str(args.get("national_id") or s.get("national_id") or agent.national_id)
                agent.awaiting_confirmation = True
                agent.pending_booking = {
                    "slot_id": s["slot_id"],
                    "first_name": agent.first_name,
                    "last_name": agent.last_name,
                    "national_id": agent.national_id,
                    "phone": str(args.get("phone") or s.get("phone") or agent.caller_id),
                    "visit_type": str(args.get("visit_type") or "اول"),
                }
                return tr(
                    lang,
                    "📋 خلاصه نوبت:\n"
                    f"• پزشک: {s['doctor_name']} ({s['specialty']})\n"
                    f"• زمان: {s['date']} ساعت {s['time']}\n"
                    f"• شعبه: {s['branch']} — {s['address']}\n"
                    f"• بیمار: {s['patient_name']} | کد ملی: {s['national_id']}\n"
                    f"• ویزیت: {int(s['visit_fee_toman']):,} تومان\n"
                    "نوبت را ثبت نهایی کنم؟",
                    "📋 Booking summary:\n"
                    f"• Doctor: {s['doctor_name']} ({s['specialty']})\n"
                    f"• Time: {s['date']} at {s['time']}\n"
                    f"• Branch: {s['branch']} — {s['address']}\n"
                    f"• Patient: {s['patient_name']} | National ID: {s['national_id']}\n"
                    f"• Fee: {int(s['visit_fee_toman']):,} Toman\n"
                    "Shall I confirm this appointment?",
                )
            return None

        if tool_name == "book_appointment":
            if result.get("booked"):
                agent.awaiting_confirmation = False
                agent.selected_slot = None
                agent.pending_booking = None
                agent.known_patient = True
                return (
                    f"✅ {result['message']}\n"
                    + tr(lang, "در صورت نیاز به راهنمایی دیگر در خدمتم.", "Let me know if you need anything else.")
                )
            if result.get("status") in ("NEEDS_CONFIRMATION", "FAILED_CONFIRMATION_REQUIRED"):
                agent.awaiting_confirmation = True
                return None
            return None

        if tool_name == "exon_query_knowledge":
            if result.get("session_id"):
                agent.exon_session_id = str(result["session_id"])
            agent.awaiting_confirmation = bool(result.get("awaiting_confirmation"))
            if result.get("request_id"):
                agent.exon_pending_request_id = str(result["request_id"])
            return None

        if tool_name in {"exon_reservation_turn", "exon_reschedule_booking"}:
            if result.get("session_id"):
                agent.exon_session_id = str(result["session_id"])
            agent.awaiting_confirmation = bool(result.get("awaiting_confirmation"))
            if result.get("request_id"):
                agent.exon_pending_request_id = str(result["request_id"])
            if tool_name == "exon_reschedule_booking" and result.get("ok"):
                agent.exon_reschedule_active = True
            return None

        if tool_name == "exon_book_appointment":
            if result.get("booked"):
                agent.awaiting_confirmation = False
                agent.exon_pending_request_id = None
                agent.exon_reschedule_active = False
                tracking = str(result.get("booking_id") or result.get("request_id") or "")
                if tracking:
                    agent.exon_last_booking_id = tracking
                agent.exon_session_id = None
                msg = str(result.get("message") or "نوبت شما ثبت شد.")
                return f"✅ {msg}\nکد پیگیری: {tracking}" if tracking else f"✅ {msg}"
            return None

        if tool_name == "exon_register_patient":
            if result.get("ok") and result.get("patient_id"):
                agent.exon_patient_id = str(result["patient_id"])
                return f"✅ {result.get('message', 'پرونده بیمار ثبت شد.')} (شناسه: {agent.exon_patient_id})"
            return None

        if tool_name == "get_available_slots" and result.get("found_doctor"):
            agent.selected_doctor = result.get("doctor")
        return None

    @staticmethod
    def _extract_openai_text(content: Any) -> str:
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            parts = [
                str(part.get("text") or "").strip()
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            ]
            return "\n".join(p for p in parts if p).strip()
        return ""

    @staticmethod
    def _prepare_exon_args(agent: ReceptionistCallAgent, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        clean = dict(args)
        if tool_name == "exon_reservation_turn":
            if not clean.get("session_id") and getattr(agent, "exon_session_id", None) and not clean.get("booking_id"):
                clean["session_id"] = agent.exon_session_id
        elif tool_name == "exon_book_appointment":
            if not clean.get("request_id") and getattr(agent, "exon_pending_request_id", None):
                clean["request_id"] = agent.exon_pending_request_id
        elif tool_name == "exon_reschedule_booking":
            if not clean.get("booking_id") and getattr(agent, "exon_last_booking_id", None):
                clean["booking_id"] = agent.exon_last_booking_id
            if not clean.get("session_id") and getattr(agent, "exon_session_id", None):
                clean["session_id"] = agent.exon_session_id
        elif tool_name == "exon_register_patient":
            if not clean.get("mobile") and agent.caller_id:
                clean["mobile"] = agent.caller_id
        return clean

    def _generate_reply_deepfa(self, agent: ReceptionistCallAgent, raw_user_text: str) -> str:
        if not self._deepfa_keys:
            return ""
        lang: Language = "fa"
        use_exon = agent.db.exon_bridge is not None
        active_tools = self._exon_openai_tools_list if use_exon else self._openai_tools_list
        system_instruction = self._build_system_instruction(agent)
        user_prompt = self._build_user_prompt(agent, raw_user_text)
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_instruction},
            {"role": "user", "content": user_prompt},
        ]
        was_awaiting_confirmation = bool(agent.awaiting_confirmation and getattr(agent, "pending_booking", None))
        pinned_model: str | None = None
        last_text = ""

        for round_index in range(MAX_TOOL_ROUNDS):
            payload = {
                "messages": messages,
                "tools": active_tools,
                "tool_choice": "auto",
            }
            used_model, response = self._call_deepfa_with_failover(
                model_override=pinned_model,
                payload_without_model=payload,
            )
            if not response or not used_model:
                return ""
            pinned_model = used_model

            choice_msg = ((response.get("choices") or [{}])[0]).get("message") or {}
            text_reply = self._extract_openai_text(choice_msg.get("content"))
            if text_reply:
                last_text = text_reply
            tool_calls = choice_msg.get("tool_calls") or []
            if not tool_calls:
                if text_reply and not text_reply.startswith(("⚠️", "✅", "📋")):
                    lower_raw = raw_user_text.lower()
                    if any(w in lower_raw for w in ("لغو", "انصراف", "نه", "خیر", "cancel", "no")) and round_index == 0:
                        agent.awaiting_confirmation = False
                        agent.pending_booking = None
                return text_reply

            messages.append({
                "role": "assistant",
                "content": choice_msg.get("content") if choice_msg.get("content") is not None else "",
                "tool_calls": tool_calls,
            })

            executed: list[tuple[str, dict[str, Any], dict[str, Any], str | None]] = []
            for call in tool_calls:
                fn = call.get("function") if isinstance(call, dict) else {}
                fn = fn if isinstance(fn, dict) else {}
                tool_name = str(fn.get("name") or "")
                raw_args = fn.get("arguments")
                if isinstance(raw_args, dict):
                    call_args = raw_args
                elif isinstance(raw_args, str) and raw_args.strip():
                    try:
                        parsed = json.loads(raw_args)
                        call_args = parsed if isinstance(parsed, dict) else {}
                    except ValueError:
                        call_args = {}
                else:
                    call_args = {}
                if use_exon:
                    call_args = self._prepare_exon_args(agent, tool_name, call_args)
                result = agent.db.execute_tool(tool_name, call_args, agent.caller_id, language=lang)
                fast_text = self._sync_agent_and_format(agent, tool_name, call_args, result)
                executed.append((tool_name, call_args, result, fast_text))
                messages.append({
                    "role": "tool",
                    "tool_call_id": str(call.get("id") or ""),
                    "content": json.dumps(result, ensure_ascii=False),
                })

            if not text_reply:
                if len(executed) == 1:
                    only_name, _, _, fast_text = executed[0]
                    if only_name in _SINGLE_TERMINAL_TOOLS and fast_text:
                        if not (only_name == "validate_booking_info" and was_awaiting_confirmation):
                            return fast_text
                else:
                    for tool_name, _, result, fast_text in executed:
                        if tool_name == "book_appointment" and result.get("booked") and fast_text:
                            return fast_text

        return last_text

    def _generate_reply_gemini(self, agent: ReceptionistCallAgent, raw_user_text: str) -> str:
        """Generate a database-grounded receptionist reply via Gemini Interactions API."""
        if not self._api_keys:
            return ""
        lang: Language = "fa"
        use_exon = agent.db.exon_bridge is not None
        active_tools = self._exon_tools if use_exon else self._tools
        system_instruction = self._build_system_instruction(agent)
        user_prompt = self._build_user_prompt(agent, raw_user_text)
        conversation: list[dict[str, Any]] = [
            {
                "type": "user_input",
                "content": [{"type": "text", "text": user_prompt}],
            }
        ]

        was_awaiting_confirmation = bool(agent.awaiting_confirmation and getattr(agent, "pending_booking", None))
        pinned_model: str | None = None
        for round_index in range(MAX_TOOL_ROUNDS):
            payload = {
                "store": False,
                "system_instruction": system_instruction,
                "input": conversation,
                "tools": active_tools,
            }
            used_model, response = self._call_with_failover(
                model_override=pinned_model,
                payload_without_model=payload,
            )
            if not response or not used_model:
                return ""
            pinned_model = used_model

            steps = response.get("steps") or []
            if not isinstance(steps, list):
                return ""
            conversation.extend(steps)

            text_reply, calls = self._extract_outputs(steps)
            if not calls:
                if text_reply and not text_reply.startswith(("⚠️", "✅", "📋")):
                    lower_raw = raw_user_text.lower()
                    if any(w in lower_raw for w in ("لغو", "انصراف", "نه", "خیر", "cancel", "no")) and round_index == 0:
                        agent.awaiting_confirmation = False
                        agent.pending_booking = None
                return text_reply

            # Execute all tool calls requested in this step.
            executed: list[tuple[str, dict[str, Any], dict[str, Any], str | None]] = []
            for call in calls:
                tool_name = str(call.get("name") or "")
                call_args = call.get("arguments")
                if not isinstance(call_args, dict):
                    call_args = {}
                if use_exon:
                    call_args = self._prepare_exon_args(agent, tool_name, call_args)
                result = agent.db.execute_tool(tool_name, call_args, agent.caller_id, language=lang)
                fast_text = self._sync_agent_and_format(agent, tool_name, call_args, result)
                executed.append((tool_name, call_args, result, fast_text))
                conversation.append({
                    "type": "function_result",
                    "name": tool_name,
                    "call_id": call.get("id", ""),
                    "result": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                })

            # Save an extra LLM round-trip when the model issued a terminal mutation/validation tool.
            if not text_reply:
                if len(executed) == 1:
                    only_name, _, _, fast_text = executed[0]
                    if only_name in _SINGLE_TERMINAL_TOOLS and fast_text:
                        if only_name == "validate_booking_info" and was_awaiting_confirmation:
                            pass
                        else:
                            return fast_text
                else:
                    for tool_name, _, result, fast_text in executed:
                        if tool_name == "book_appointment" and result.get("booked") and fast_text:
                            return fast_text

        # If model exceeded tool rounds, synthesize fallback from final model output if any text appeared.
        last_text, _ = self._extract_outputs([s for s in conversation if s.get("type") in ("model_output", "text")])
        return last_text

    def generate_reply(self, agent: ReceptionistCallAgent, raw_user_text: str) -> str:
        """Generate a database-grounded receptionist reply using the configured AI provider."""
        use_deepfa_first = bool(self._deepfa_keys) and self._prefer_provider != "google"
        providers = (
            (self._generate_reply_deepfa, self._generate_reply_gemini)
            if use_deepfa_first
            else (self._generate_reply_gemini, self._generate_reply_deepfa)
        )
        for fn in providers:
            reply = fn(agent, raw_user_text)
            if reply:
                return reply
        return ""
