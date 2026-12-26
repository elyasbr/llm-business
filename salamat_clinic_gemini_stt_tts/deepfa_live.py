"""Direct bidirectional DeepFA Gemini Live (BidiGenerateContent) voice bridge over WebSocket."""
from __future__ import annotations

import asyncio
import base64
from collections import deque
import json
import logging
from pathlib import Path
import struct
import time
from typing import Any

import aiohttp

from clinic_db import ClinicDatabase
from clinic_i18n import LANGUAGE_PROMPT, Language, localized_record, parse_language
from local_speech import (
    SAMPLE_RATE,
    SileroStream,
    SpeechUnavailable,
    TurnDetector,
    load_silero,
)

LOG = logging.getLogger("salamat.live")

DEFAULT_LIVE_URL = "wss://live.deepfa.ir"
DEFAULT_LIVE_MODEL = "gemini-3.8-live"
DEFAULT_LIVE_VOICE = "Sulafat"
LIVE_SAMPLE_RATE = 24000
MIN_TURN_BYTES_16K = 4800  # 150 ms at 16 kHz PCM16
_LEGACY_OPENAI_VOICES = frozenset({
    "alloy",
    "ash",
    "ballad",
    "cedar",
    "coral",
    "echo",
    "marin",
    "sage",
    "shimmer",
    "verse",
})


def _gemini_live_tools(exon_enabled: bool = False) -> list[dict[str, Any]]:
    if exon_enabled:
        return [
            {
                "functionDeclarations": [
                    {
                        "name": "exon_query_knowledge",
                        "description": "Query the Exon Knowledge & Reservation service for clinic info, doctors, specialties, services, pricing (IRR/USD), contract parties, or natural-language booking inquiries.",
                        "behavior": "BLOCKING",
                        "parameters": {
                            "type": "OBJECT",
                            "properties": {
                                "query": {"type": "STRING", "description": "Caller's Persian or multilingual question or request."},
                                "business_id": {"type": "STRING", "description": "Optional business ID scope."},
                                "mode": {"type": "STRING", "description": "Optional 'knowledge' or 'reservation' mode."},
                                "session_id": {"type": "STRING", "description": "Optional existing reservation session_id."},
                            },
                            "required": ["query"],
                        },
                    },
                    {
                        "name": "exon_reservation_turn",
                        "description": "Advance an Exon appointment conversation: list doctors/days, propose a time slot, or pass confirmed=true/false when the caller responds to a slot offer.",
                        "behavior": "BLOCKING",
                        "parameters": {
                            "type": "OBJECT",
                            "properties": {
                                "message": {"type": "STRING", "description": "Caller's natural-language message or selection."},
                                "session_id": {"type": "STRING", "description": "Existing 32-hex reservation session_id."},
                                "doctor_id": {"type": "STRING", "description": "Optional doctor ID such as person-501."},
                                "date": {"type": "STRING", "description": "Optional Gregorian ISO date YYYY-MM-DD."},
                                "time": {"type": "STRING", "description": "Optional 24-hour time HH:MM."},
                                "slot_id": {"type": "STRING", "description": "Optional explicit slot_id."},
                                "confirmed": {"type": "BOOLEAN", "description": "Pass true only after explicit caller confirmation, or false to decline."},
                                "booking_id": {"type": "STRING", "description": "Optional existing booking_id when rescheduling."},
                            },
                        },
                    },
                    {
                        "name": "exon_book_appointment",
                        "description": "Finalize and commit an Exon booking or reschedule after exon_reservation_turn returns ready_to_book=true and request_id.",
                        "behavior": "BLOCKING",
                        "parameters": {
                            "type": "OBJECT",
                            "properties": {
                                "request_id": {"type": "STRING", "description": "32-hex request_id returned after patient confirmation."},
                            },
                            "required": ["request_id"],
                        },
                    },
                    {
                        "name": "exon_reschedule_booking",
                        "description": "Start or continue rescheduling an existing Exon booking by its booking_id (request_id).",
                        "behavior": "BLOCKING",
                        "parameters": {
                            "type": "OBJECT",
                            "properties": {
                                "booking_id": {"type": "STRING", "description": "32-hex tracking/booking_id of the existing appointment."},
                                "message": {"type": "STRING", "description": "Caller's message with requested new day or time."},
                                "session_id": {"type": "STRING", "description": "Optional reschedule session_id."},
                                "date": {"type": "STRING", "description": "Optional Gregorian ISO date YYYY-MM-DD."},
                                "time": {"type": "STRING", "description": "Optional 24-hour time HH:MM."},
                                "confirmed": {"type": "BOOLEAN", "description": "Pass true after explicit confirmation of the new slot."},
                            },
                            "required": ["booking_id"],
                        },
                    },
                    {
                        "name": "exon_register_patient",
                        "description": "Pre-register a patient's full_name, 10-digit national_id, and mobile in Exon's isolated patient store when requested.",
                        "behavior": "BLOCKING",
                        "parameters": {
                            "type": "OBJECT",
                            "properties": {
                                "full_name": {"type": "STRING", "description": "Patient's full first and last name."},
                                "national_id": {"type": "STRING", "description": "10-digit Iranian national ID."},
                                "mobile": {"type": "STRING", "description": "Mobile number (09... or +989...)."},
                            },
                            "required": ["full_name", "national_id"],
                        },
                    },
                ]
            }
        ]
    return [
        {
            "functionDeclarations": [
                {
                    "name": "lookup_patient",
                    "description": "Look up the caller's patient record and existing bookings by phone or 10-digit national ID.",
                    "behavior": "BLOCKING",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "phone": {"type": "STRING", "description": "Patient phone number."},
                            "national_id": {"type": "STRING", "description": "Optional 10-digit Iranian national ID."},
                        },
                    },
                },
                {
                    "name": "search_doctors",
                    "description": "Search clinic doctors by name, specialty, or branch; pass empty string for all doctors.",
                    "behavior": "BLOCKING",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "query": {"type": "STRING", "description": "Doctor name, specialty, branch, or empty string."}
                        },
                    },
                },
                {
                    "name": "get_available_slots",
                    "description": "Get open and full appointment slots for a doctor and optional weekday or Jalali date.",
                    "behavior": "BLOCKING",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "doctor_query": {"type": "STRING", "description": "Doctor ID, name, or specialty."},
                            "day_filter": {"type": "STRING", "description": "Optional weekday or Jalali date filter."},
                        },
                        "required": ["doctor_query"],
                    },
                },
                {
                    "name": "update_patient_info",
                    "description": "Update or correct an existing patient's stored first name and/or last name in SQLite.",
                    "behavior": "BLOCKING",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "first_name": {"type": "STRING", "description": "Corrected first name; leave empty to keep current."},
                            "last_name": {"type": "STRING", "description": "Corrected last name; leave empty to keep current."},
                            "national_id": {"type": "STRING", "description": "Optional 10-digit national ID."},
                            "phone": {"type": "STRING", "description": "Optional patient phone number."},
                        },
                    },
                },
                {
                    "name": "validate_booking_info",
                    "description": "Validate slot capacity, patient full name, phone, and 10-digit Iranian national ID before confirmation.",
                    "behavior": "BLOCKING",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "slot_id": {"type": "STRING", "description": "Exact slot ID such as SLOT-101."},
                            "first_name": {"type": "STRING", "description": "Patient first name."},
                            "last_name": {"type": "STRING", "description": "Patient last name."},
                            "national_id": {"type": "STRING", "description": "10-digit Iranian national ID."},
                            "phone": {"type": "STRING", "description": "11-digit mobile phone starting with 09."},
                        },
                        "required": ["slot_id", "first_name", "last_name", "national_id"],
                    },
                },
                {
                    "name": "book_appointment",
                    "description": "Finalize appointment ONLY AFTER validate_booking_info passed and patient explicitly confirmed.",
                    "behavior": "BLOCKING",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "slot_id": {"type": "STRING", "description": "Validated slot ID."},
                            "first_name": {"type": "STRING", "description": "Patient first name."},
                            "last_name": {"type": "STRING", "description": "Patient last name."},
                            "national_id": {"type": "STRING", "description": "Validated 10-digit national ID."},
                            "phone": {"type": "STRING", "description": "Patient phone number."},
                            "visit_type": {"type": "STRING", "description": "Visit type ('اول' or 'مجدد')."},
                            "confirmed_by_patient": {"type": "BOOLEAN", "description": "Must be true only after explicit patient confirmation."},
                        },
                        "required": ["slot_id", "first_name", "last_name", "national_id", "confirmed_by_patient"],
                    },
                },
                {
                    "name": "cancel_booking",
                    "description": "Cancel a confirmed appointment by its tracking code (e.g. NOBAT-1001) and release the slot.",
                    "behavior": "BLOCKING",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "tracking_code": {"type": "STRING", "description": "Appointment tracking code such as NOBAT-1001."},
                        },
                        "required": ["tracking_code"],
                    },
                },
            ]
        }
    ]


class DeepFALiveEngine:
    """DeepFA Gemini Live WebSocket voice engine (#ref-live)."""

    is_realtime = True

    def __init__(
        self,
        api_key: str,
        *,
        live_url: str = DEFAULT_LIVE_URL,
        model: str = DEFAULT_LIVE_MODEL,
        fallback_model: str | None = None,
        voice: str = DEFAULT_LIVE_VOICE,
        vad_path: Path,
        fallback_api_keys: list[str] | tuple[str, ...] = (),
    ) -> None:
        import numpy as np

        keys: list[str] = []
        for candidate in (api_key, *fallback_api_keys):
            cleaned = candidate.strip()
            if cleaned and cleaned not in keys:
                keys.append(cleaned)
        if not keys:
            raise ValueError("At least one DeepFA API key is required.")
        self.api_keys = keys
        self.api_key = keys[0]
        raw_url = (live_url or DEFAULT_LIVE_URL).strip().rstrip("/")
        if raw_url.startswith("https://"):
            raw_url = "wss://" + raw_url[len("https://"):]
        elif raw_url.startswith("http://"):
            raw_url = "ws://" + raw_url[len("http://"):]
        self.live_url = raw_url

        clean_model = (model or DEFAULT_LIVE_MODEL).strip()
        if clean_model.startswith("models/"):
            clean_model = clean_model[len("models/"):]
        self.model = clean_model or DEFAULT_LIVE_MODEL

        clean_fb = (fallback_model or "").strip()
        if clean_fb.startswith("models/"):
            clean_fb = clean_fb[len("models/"):]
        self.fallback_model = clean_fb if clean_fb and clean_fb != self.model else None

        clean_voice = (voice or DEFAULT_LIVE_VOICE).strip()
        if not clean_voice or clean_voice.lower() in _LEGACY_OPENAI_VOICES:
            clean_voice = DEFAULT_LIVE_VOICE
        self.voice = clean_voice
        self.np = np
        self.vad = load_silero(vad_path)
        self.client: aiohttp.ClientSession | None = None

    def new_vad(self) -> SileroStream:
        return SileroStream(self.vad, self.np)

    async def http_context(self, _app):
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=90)
        connector = aiohttp.TCPConnector(ttl_dns_cache=300, keepalive_timeout=60, limit=8)
        async with aiohttp.ClientSession(
            timeout=timeout,
            connector=connector,
            trust_env=False,
        ) as self.client:
            try:
                yield
            finally:
                self.client = None

    def create_call(
        self,
        ws,
        api,
        db: ClinicDatabase,
        metrics: dict[str, Any],
        *,
        barge_ms: int,
        noise_floor: float,
        end_silence_ms: int,
    ) -> DeepFALiveCall:
        return DeepFALiveCall(
            ws,
            self,
            api,
            db,
            metrics,
            barge_ms=barge_ms,
            noise_floor=noise_floor,
            end_silence_ms=end_silence_ms,
        )


class DeepFALiveCall:
    """Single browser call using local Silero turn detection + DeepFA Gemini 3.8 Live."""

    def __init__(
        self,
        ws,
        engine: DeepFALiveEngine,
        api,
        db: ClinicDatabase,
        metrics: dict[str, Any],
        *,
        barge_ms: int,
        noise_floor: float,
        end_silence_ms: int,
    ) -> None:
        self.ws = ws
        self.engine = engine
        self.api = api
        self.db = db
        self.metrics = metrics
        self.vad = engine.new_vad()
        self.detector = TurnDetector(
            barge_ms=barge_ms,
            noise_floor=max(0.0018, noise_floor * 0.6),
            end_silence_ms=end_silence_ms,
        )

        self.caller_id = "09129998877"
        self.language: Language = "fa"
        self.awaiting_confirmation = False
        self.exon_session_id: str | None = None
        self.exon_pending_request_id: str | None = None
        self.exon_last_booking_id: str | None = None
        self.exon_patient_id: str | None = None
        self.closed = False
        self.playback = False
        self.playback_deadline = 0.0
        self.thinking = False
        self._thinking_deadline = 0.0
        self.audio_id = 0

        self._rt_ws: aiohttp.ClientWebSocketResponse | None = None
        self._rt_task: asyncio.Task | None = None
        self._rt_lock = asyncio.Lock()
        self._recent_listening_frames: deque[bytes] = deque(maxlen=160)
        self._pcm_carry = bytearray()
        self._active_turn_audio_id = 0
        self._active_turn_had_audio = False
        self._active_turn_audio_sec = 0.0
        self._awaiting_tool_followup = False
        self._activity_started = False
        self._turn_started: float | None = None
        self._turns: list[dict[str, str]] = []
        self._input_tx_parts: list[str] = []
        self._output_tx_parts: list[str] = []
        self._sync_task: asyncio.Task | None = None

    async def phase(self, status: str) -> None:
        if not self.closed:
            await self.ws.send_json({"type": "phase", "status": status})

    async def speech_error(self, stage: str, detail: str) -> None:
        LOG.warning("%s error: %s", stage, detail)
        if not self.closed:
            await self.ws.send_json({"type": "speech_error", "stage": stage, "detail": detail})

    def _build_instructions(self, caller_id: str) -> str:
        recent_turns = [
            {"role": t["role"], "text": t["text"]}
            for t in self._turns[-10:]
            if (t.get("text") or "").strip()
        ]
        if self.db.exon_bridge is not None:
            exon_health = self.db.exon_bridge.health_check()
            exon_context = {
                "business_id": self.db.exon_bridge.business_id,
                "caller_phone": caller_id,
                "session_id": self.exon_session_id,
                "pending_request_id": self.exon_pending_request_id,
                "last_booking_id": self.exon_last_booking_id,
                "patient_id": self.exon_patient_id,
                "awaiting_confirmation": self.awaiting_confirmation,
                "exon_health": {
                    "reachable": exon_health.get("reachable"),
                    "model_ready": exon_health.get("model_ready"),
                    "status": exon_health.get("status"),
                },
            }
            return (
                "You are the warm, natural, polite AI phone receptionist connected to the Exon Knowledge & Reservation Backend.\n"
                "Speak ONLY fluent, natural Iranian Persian (فارسی) at all times. NEVER ask the caller to choose Persian or English.\n"
                "Keep spoken replies short, crisp, and phone-friendly (1 to 2 sentences).\n"
                "WORKFLOW RULES:\n"
                "1. Greeting: Greet the caller warmly in Persian.\n"
                "2. Discovery & Knowledge: Call `exon_query_knowledge` for questions about clinic info, doctors, specialties, services, pricing, or insurance.\n"
                "3. Booking & Availability: Call `exon_reservation_turn` (passing `session_id` when present) for doctor lists, open days/times, or slot selection.\n"
                "4. Confirmation & Commit: When `awaiting_confirmation` is true and the caller confirms, call `exon_reservation_turn(session_id=..., confirmed=true)` and then IMMEDIATELY call `exon_book_appointment(request_id=...)` once `ready_to_book` is true.\n"
                "5. Rescheduling: Use `exon_reschedule_booking` when the caller asks to move/fix a booked appointment, then commit with `exon_book_appointment`.\n"
                "6. Patient Registration: Use `exon_register_patient` only if requested.\n\n"
                f"PRIOR CONVERSATION TURNS: {json.dumps(recent_turns, ensure_ascii=False)}\n"
                f"EXON SESSION CONTEXT: {json.dumps(exon_context, ensure_ascii=False)}"
            )

        snapshot = self.db.get_dashboard_state()
        doctors = [
            {
                "doctor_id": d["doctor_id"],
                "business_code": d.get("business_code") or "",
                "name_fa": d["name"],
                "name_en": d.get("name_en") or d["name"],
                "specialty_fa": d["specialty"],
                "specialty_en": d.get("specialty_en") or d["specialty"],
                "specialty_description_fa": d.get("specialty_description") or "",
                "specialty_description_en": d.get("specialty_description_en") or d.get("specialty_description") or "",
                "branch_fa": d["branch"],
                "address_fa": d["address"],
                "visit_fee_toman": d["visit_fee_toman"],
            }
            for d in snapshot.get("doctors", [])
        ]
        server_info = snapshot.get("server_info") or {}
        open_slots = [
            {
                "slot_id": s["slot_id"],
                "doctor_id": s["doctor_id"],
                "day_fa": s["day_name"],
                "date_fa": s["jalali_date"],
                "time_fa": s["time_str"],
                "day_en": s.get("day_name_en"),
                "date_en": s.get("jalali_date_en"),
                "time_en": s.get("time_str_en"),
            }
            for s in snapshot.get("slots", [])
            if s.get("status") == "OPEN" and int(s.get("booked_count", 0)) < int(s.get("capacity", 1))
        ]
        lookup = self.db.lookup_patient(phone=caller_id, default_caller_phone=caller_id, language=self.language or "fa")
        return (
            "You are the warm, natural, polite AI phone receptionist for Salamat Clinic (کلینیک سلامت).\n"
            "Speak ONLY fluent, natural Iranian Persian (فارسی) at all times. NEVER ask the caller to choose Persian or English and NEVER speak English except codes like BIZ-DOC or NOBAT if read out.\n"
            "Keep spoken replies short, crisp, and phone-friendly (1 to 2 sentences).\n"
            "WORKFLOW RULES:\n"
            "1. Greeting & Language: The call is Persian-only. Never ask for language choice; greet the caller warmly in Persian using CALLER LOOKUP if known.\n"
            "2. Database grounding: Never guess doctors, hours, addresses, fees, or tracking codes. Always rely on the snapshot below and tool results.\n"
            "3. Booking: Once a slot is selected, if caller patient details (first_name, last_name, national_id) are already known from lookup_patient, call `validate_booking_info` right away; otherwise ask for missing details first. Read a concise summary (doctor, day, time, branch, name, fee) and ask for explicit confirmation before calling `book_appointment(confirmed_by_patient=True)`.\n"
            "4. Name updates: If the caller says their stored name or last name is wrong, call `update_patient_info` as soon as you know the corrected name.\n"
            "5. Cancellations: Cancel only after obtaining or confirming the tracking code via `cancel_booking`.\n"
            "6. Doctor & Server info: Share doctor business codes, specialty descriptions, and what this clinic server helps with directly from DOCTORS and SERVER INFO below when asked.\n\n"
            f"SERVER INFO: {json.dumps(server_info, ensure_ascii=False)}\n"
            "CURRENT LANGUAGE: fa\n"
            f"PRIOR CONVERSATION TURNS: {json.dumps(recent_turns, ensure_ascii=False)}\n"
            f"CALLER PHONE: {caller_id}\n"
            f"CALLER LOOKUP: {json.dumps(lookup, ensure_ascii=False)}\n"
            f"DOCTORS: {json.dumps(doctors, ensure_ascii=False)}\n"
            f"OPEN SLOTS: {json.dumps(open_slots, ensure_ascii=False)}"
        )

    def _schedule_sync(self) -> None:
        if self.closed:
            return
        if self._sync_task is not None and not self._sync_task.done():
            self._sync_task.cancel()
        self._sync_task = asyncio.create_task(self._sync_dashboard())

    async def _sync_dashboard(self) -> None:
        try:
            history = [
                {"role": t["role"], "text": t["text"]}
                for t in self._turns
                if (t.get("text") or "").strip()
            ]
            data = await self.api(
                "/api/call_sync",
                {
                    "history": history,
                    "call_language": self.language,
                    "awaiting_confirmation": self.awaiting_confirmation,
                },
            )
            if not self.closed:
                await self.ws.send_json({"type": "call", "data": data})
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            LOG.debug("Dashboard call sync failed: %s", type(exc).__name__)

    def _flush_input_transcript(self) -> bool:
        text = " ".join("".join(self._input_tx_parts).split()).strip()
        self._input_tx_parts.clear()
        if not text:
            return False
        if self.language is None:
            parsed = parse_language(text)
            if parsed:
                self.language = parsed
            elif any("\u0600" <= ch <= "\u06ff" for ch in text):
                self.language = "fa"
            if self.language:
                self.metrics["voice_language"] = self.language
        self._turns.append({"role": "patient", "text": text})
        return True

    def _flush_output_transcript(self) -> bool:
        text = " ".join("".join(self._output_tx_parts).split()).strip()
        self._output_tx_parts.clear()
        if not text:
            return False
        self._turns.append({"role": "receptionist", "text": text})
        return True

    async def finished_playback(self, audio_id: int) -> None:
        if self.playback and audio_id == self.audio_id:
            self.playback = False
            self.thinking = False
            await self.phase("listening")

    async def interrupt(self) -> None:
        self.audio_id += 1
        self.playback = False
        self.thinking = False
        self._active_turn_had_audio = False
        self._awaiting_tool_followup = False
        if self._flush_output_transcript():
            self._schedule_sync()
        await self.ws.send_json({"type": "stop_audio"})
        if self._rt_ws is not None and not self._rt_ws.closed and not self._activity_started:
            try:
                self._activity_started = True
                await self._rt_ws.send_json({"realtimeInput": {"activityStart": {}}})
            except (aiohttp.ClientError, ConnectionError, OSError):
                self._activity_started = False
        await self.phase("listening")

    async def _ensure_realtime(self) -> aiohttp.ClientWebSocketResponse:
        async with self._rt_lock:
            if self._rt_ws is not None and not self._rt_ws.closed:
                return self._rt_ws
            if self._rt_task is not None and not self._rt_task.done():
                self._rt_task.cancel()
                await asyncio.gather(self._rt_task, return_exceptions=True)
            rt_ws = await self._connect_realtime(self.caller_id)
            self._rt_ws = rt_ws
            self._activity_started = False
            self._rt_task = asyncio.create_task(self._realtime_loop(rt_ws))
            return rt_ws

    async def _send_turn_audio(self, pcm_16k: bytes) -> None:
        last_exc: Exception | None = None
        for attempt in range(2):
            rt_ws = await self._ensure_realtime()
            try:
                if not self._activity_started:
                    await rt_ws.send_json({"realtimeInput": {"activityStart": {}}})
                    self._activity_started = True
                chunk_size = 16384
                for offset in range(0, len(pcm_16k), chunk_size):
                    await rt_ws.send_json({
                        "realtimeInput": {
                            "audio": {
                                "mimeType": f"audio/pcm;rate={SAMPLE_RATE}",
                                "data": base64.b64encode(pcm_16k[offset:offset + chunk_size]).decode("ascii"),
                            }
                        }
                    })
                await rt_ws.send_json({"realtimeInput": {"activityEnd": {}}})
                self._activity_started = False
                return
            except (aiohttp.ClientError, ConnectionError, OSError) as exc:
                last_exc = exc
                self._activity_started = False
                async with self._rt_lock:
                    if self._rt_ws is rt_ws:
                        self._rt_ws = None
                if not rt_ws.closed:
                    await rt_ws.close()
                if attempt == 0:
                    LOG.info("Reconnecting DeepFA Gemini Live session before sending turn...")
        raise SpeechUnavailable("TTS", f"Could not send speech turn ({type(last_exc).__name__}).")

    async def _submit_turn(
        self,
        pcm_16k: bytes,
        *,
        during_playback: bool = False,
        manual: bool = False,
    ) -> None:
        if during_playback and not manual and len(pcm_16k) < 3200:
            return
        if len(pcm_16k) % 2:
            pcm_16k = pcm_16k[:-1]
        if not pcm_16k and not manual:
            return

        self.thinking = True
        self._thinking_deadline = time.monotonic() + 22.0
        self._turn_started = time.monotonic()
        self._recent_listening_frames.clear()
        await self.ws.send_json({"type": "speech_captured"})
        await self.phase("thinking")

        if len(pcm_16k) < MIN_TURN_BYTES_16K:
            pcm_16k = pcm_16k + (b"\x00" * (MIN_TURN_BYTES_16K - len(pcm_16k)))

        try:
            await self._send_turn_audio(pcm_16k)
        except SpeechUnavailable as exc:
            self.thinking = False
            await self.speech_error(exc.stage, str(exc))
            await self.phase("listening")

    async def _consume_mic(self, pcm_16k: bytes) -> None:
        self.metrics["input_audio_seconds"] += len(pcm_16k) / (2 * SAMPLE_RATE)
        if self.playback and time.monotonic() > self.playback_deadline:
            await self.finished_playback(self.audio_id)
        if self.thinking:
            if time.monotonic() > self._thinking_deadline:
                self.thinking = False
                self._awaiting_tool_followup = False
                await self.phase("listening")
            else:
                return

        probability, rms = self.vad(pcm_16k)
        if not self.playback:
            self._recent_listening_frames.append(pcm_16k)

        onset, turn = self.detector.push(pcm_16k, probability, rms, self.playback)
        if onset and self.playback:
            await self.interrupt()
        if turn is not None:
            await self._submit_turn(turn.pcm, during_playback=turn.during_playback)

    async def _browser_loop(self) -> None:
        async for message in self.ws:
            if message.type is aiohttp.WSMsgType.BINARY:
                await self._consume_mic(message.data)
            elif message.type is aiohttp.WSMsgType.TEXT:
                data = json.loads(message.data)
                if not isinstance(data, dict):
                    continue
                msg_type = data.get("type")
                if msg_type == "played":
                    await self.finished_playback(int(data.get("id", 0)))
                elif msg_type == "commit" and not self.thinking:
                    turn = self.detector.force_commit()
                    pcm = turn.pcm if turn is not None else b"".join(self._recent_listening_frames)
                    await self._submit_turn(pcm, during_playback=False, manual=True)

    def _execute_tool_call(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        lang: Language = "fa"
        clean_args = dict(args)
        if name == "exon_reservation_turn":
            if not clean_args.get("session_id") and self.exon_session_id and not clean_args.get("booking_id"):
                clean_args["session_id"] = self.exon_session_id
        elif name == "exon_book_appointment":
            if not clean_args.get("request_id") and self.exon_pending_request_id:
                clean_args["request_id"] = self.exon_pending_request_id
        elif name == "exon_reschedule_booking":
            if not clean_args.get("booking_id") and self.exon_last_booking_id:
                clean_args["booking_id"] = self.exon_last_booking_id
            if not clean_args.get("session_id") and self.exon_session_id:
                clean_args["session_id"] = self.exon_session_id
        elif name == "exon_register_patient":
            if not clean_args.get("mobile") and self.caller_id:
                clean_args["mobile"] = self.caller_id

        result = self.db.execute_tool(name, clean_args, self.caller_id, language=lang)
        if name in {"exon_query_knowledge", "exon_reservation_turn", "exon_reschedule_booking"}:
            if result.get("session_id"):
                self.exon_session_id = str(result["session_id"])
            self.awaiting_confirmation = bool(result.get("awaiting_confirmation"))
            if result.get("request_id"):
                self.exon_pending_request_id = str(result["request_id"])
        elif name == "exon_book_appointment":
            if result.get("booked"):
                self.awaiting_confirmation = False
                self.exon_pending_request_id = None
                self.exon_session_id = None
                tracking = str(result.get("booking_id") or result.get("request_id") or "")
                if tracking:
                    self.exon_last_booking_id = tracking
        elif name == "exon_register_patient":
            if result.get("ok") and result.get("patient_id"):
                self.exon_patient_id = str(result["patient_id"])
        elif name == "validate_booking_info":
            self.awaiting_confirmation = bool(result.get("valid"))
        elif name == "book_appointment" and result.get("booked"):
            self.awaiting_confirmation = False
        elif name == "lookup_patient" and result.get("patient"):
            result["patient"] = localized_record(result["patient"], lang)
        return result

    @staticmethod
    def _decode_ws_json(msg: aiohttp.WSMessage) -> dict[str, Any] | None:
        if msg.type == aiohttp.WSMsgType.TEXT:
            return json.loads(msg.data)
        if msg.type == aiohttp.WSMsgType.BINARY:
            return json.loads(msg.data.decode("utf-8"))
        return None

    async def _realtime_loop(self, rt_ws: aiohttp.ClientWebSocketResponse) -> None:
        try:
            async for msg in rt_ws:
                if self.closed or self._rt_ws is not rt_ws:
                    break
                if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED):
                    break
                event = self._decode_ws_json(msg)
                if not isinstance(event, dict):
                    continue

                if "error" in event:
                    err = event.get("error") or {}
                    self.thinking = False
                    self._awaiting_tool_followup = False
                    await self.speech_error("TTS", str(err.get("message") or "DeepFA Gemini Live error."))
                    if not self.playback:
                        await self.phase("listening")
                    continue

                if "toolCall" in event:
                    fcs = (event.get("toolCall") or {}).get("functionCalls") or []
                    if fcs:
                        self._awaiting_tool_followup = True
                        if self._flush_input_transcript():
                            self._schedule_sync()
                        await self.phase("thinking")
                        responses = []
                        for fc in fcs:
                            name = str(fc.get("name") or "")
                            call_id = str(fc.get("id") or "")
                            args = fc.get("args")
                            if not isinstance(args, dict):
                                args = {}
                            res = await asyncio.to_thread(self._execute_tool_call, name, args)
                            responses.append({
                                "id": call_id,
                                "name": name,
                                "response": {"result": res},
                            })
                        self._schedule_sync()
                        await rt_ws.send_json({"toolResponse": {"functionResponses": responses}})
                    continue

                sc = event.get("serverContent")
                if not isinstance(sc, dict):
                    continue

                in_tx = (sc.get("inputTranscription") or {}).get("text")
                if in_tx:
                    self._input_tx_parts.append(str(in_tx))

                if sc.get("interrupted"):
                    self.thinking = False
                    self.playback = False
                    self._active_turn_had_audio = False
                    self._awaiting_tool_followup = False
                    changed = self._flush_input_transcript() or self._flush_output_transcript()
                    if changed:
                        self._schedule_sync()
                    await self.ws.send_json({"type": "stop_audio"})
                    await self.phase("listening")
                    continue

                parts = (sc.get("modelTurn") or {}).get("parts") or []
                for part in parts:
                    if not isinstance(part, dict):
                        continue
                    inline = part.get("inlineData") or {}
                    b64 = inline.get("data")
                    if not b64:
                        continue
                    raw_pcm = base64.b64decode(b64)
                    if self._pcm_carry:
                        raw_pcm = bytes(self._pcm_carry) + raw_pcm
                        self._pcm_carry.clear()
                    if len(raw_pcm) % 2:
                        self._pcm_carry.append(raw_pcm[-1])
                        raw_pcm = raw_pcm[:-1]
                    if not raw_pcm:
                        continue

                    if not self._active_turn_had_audio:
                        self._active_turn_had_audio = True
                        self._awaiting_tool_followup = False
                        self.thinking = False
                        self.audio_id += 1
                        self._active_turn_audio_id = self.audio_id
                        self._active_turn_audio_sec = 0.0
                        self.playback = True
                        self.playback_deadline = time.monotonic() + 90.0
                        if self._flush_input_transcript():
                            self._schedule_sync()
                        if self._turn_started is not None:
                            self.metrics["last_response_ms"] = round((time.monotonic() - self._turn_started) * 1000)
                            LOG.info("Live voice turn: first audio in %d ms", self.metrics["last_response_ms"])
                            self._turn_started = None
                        await self.phase("speaking")

                    sec = len(raw_pcm) / (LIVE_SAMPLE_RATE * 2)
                    self._active_turn_audio_sec += sec
                    self.metrics["output_audio_seconds"] += sec
                    await self.ws.send_bytes(struct.pack("<II", self._active_turn_audio_id, LIVE_SAMPLE_RATE) + raw_pcm)

                out_tx = (sc.get("outputTranscription") or {}).get("text")
                if out_tx:
                    self._output_tx_parts.append(str(out_tx))

                if sc.get("turnComplete"):
                    self._pcm_carry.clear()
                    in_changed = self._flush_input_transcript()
                    out_changed = self._flush_output_transcript()
                    if in_changed or out_changed:
                        self._schedule_sync()
                    if self._active_turn_had_audio:
                        self.thinking = False
                        self._awaiting_tool_followup = False
                        self.playback_deadline = time.monotonic() + self._active_turn_audio_sec + 1.5
                        end_id = self._active_turn_audio_id
                        self._active_turn_had_audio = False
                        await self.ws.send_json({"type": "speech_end", "id": end_id})
                    elif not self._awaiting_tool_followup:
                        self.thinking = False
                        await self.phase("listening")
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            LOG.info("DeepFA Gemini Live WebSocket disconnected (%s); ready to reconnect on next turn.", type(exc).__name__)
        finally:
            self._activity_started = False
            self._awaiting_tool_followup = False
            async with self._rt_lock:
                if self._rt_ws is rt_ws:
                    self._rt_ws = None
            if not self.closed and self.thinking and not self._active_turn_had_audio:
                self.thinking = False
                await self.phase("listening")

    async def _connect_realtime(self, caller_id: str) -> aiohttp.ClientWebSocketResponse:
        if self.engine.client is None:
            raise SpeechUnavailable("TTS", "DeepFA Gemini Live HTTP session is not active.")
        models = [m for m in (self.engine.model, self.engine.fallback_model) if m]
        last_err = "Could not connect to DeepFA Gemini Live."
        for model in models:
            url = f"{self.engine.live_url}/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
            for key in self.engine.api_keys:
                try:
                    rt_ws = await self.engine.client.ws_connect(
                        url,
                        headers={"x-goog-api-key": key},
                        heartbeat=20,
                        timeout=15,
                    )
                    setup = {
                        "setup": {
                            "model": f"models/{model}",
                            "generationConfig": {
                                "responseModalities": ["AUDIO"],
                                "speechConfig": {
                                    "voiceConfig": {
                                        "prebuiltVoiceConfig": {"voiceName": self.engine.voice}
                                    }
                                },
                            },
                            "systemInstruction": {
                                "parts": [{"text": self._build_instructions(caller_id)}]
                            },
                            "inputAudioTranscription": {},
                            "outputAudioTranscription": {},
                            "realtimeInputConfig": {
                                "automaticActivityDetection": {"disabled": True}
                            },
                            "tools": _gemini_live_tools(exon_enabled=self.db.exon_bridge is not None),
                        }
                    }
                    await rt_ws.send_json(setup)
                    ack_msg = await asyncio.wait_for(rt_ws.receive(), timeout=10)
                    ack = self._decode_ws_json(ack_msg)
                    if not isinstance(ack, dict) or "setupComplete" not in ack:
                        err = (ack or {}).get("error") if isinstance(ack, dict) else None
                        last_err = str((err or {}).get("message") or f"DeepFA Gemini Live setup failed ({ack_msg.data or ack_msg.type}).")
                        await rt_ws.close()
                        continue
                    self.metrics["model"] = f"DeepFA Gemini Live · {model}"
                    return rt_ws
                except Exception as exc:
                    last_err = f"DeepFA Gemini Live unavailable ({type(exc).__name__})."
        raise SpeechUnavailable("TTS", last_err)

    async def run(self, caller_id: str) -> None:
        self.caller_id = caller_id
        self.language = "fa"
        self.metrics["voice_language"] = "fa"
        data = await self.api("/api/call_reset", {"caller_id": caller_id})
        await self.ws.send_json({"type": "call", "data": data})
        await self.ws.send_json({"type": "ready"})
        await self.phase("generating")

        try:
            rt_ws = await self._ensure_realtime()
        except SpeechUnavailable as exc:
            await self.speech_error(exc.stage, str(exc))
            await self.phase("listening")
            return

        greeting_hint = data.get("greeting") or "سلام، به کلینیک سلامت خوش آمدید. چطور می‌توانم کمکتان کنم؟"
        self.thinking = True
        self._thinking_deadline = time.monotonic() + 20.0
        self._turn_started = time.monotonic()
        await rt_ws.send_json({
            "realtimeInput": {
                "text": (
                    "Start the call now ONLY in Persian. Do NOT speak English and do NOT ask which language they prefer. "
                    f"Speak this greeting warmly and concisely in Persian: '{greeting_hint}'"
                ),
            }
        })

        try:
            await self._browser_loop()
        finally:
            await self.close()

    async def close(self) -> None:
        self.closed = True
        self.audio_id += 1
        if self._sync_task is not None and not self._sync_task.done():
            self._sync_task.cancel()
            await asyncio.gather(self._sync_task, return_exceptions=True)
        if self._rt_task is not None and not self._rt_task.done():
            self._rt_task.cancel()
            await asyncio.gather(self._rt_task, return_exceptions=True)
        if self._rt_ws is not None and not self._rt_ws.closed:
            await self._rt_ws.close()
