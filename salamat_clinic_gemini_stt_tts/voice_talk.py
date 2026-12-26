"""AI Voice Medical Receptionist Showcase using Gemini Live API + SQLite Clinic Backend.

Upgrades the bidirectional Gemini Live voice showcase into the Phase 1 MVP defined in
first.docx and update.pdf:
- Connects Gemini 3.8 Live (native 16 kHz PCM in / 24 kHz PCM out) to deterministic
  SQLite clinic tools via function calling (search_doctors, get_available_slots,
  lookup_patient, validate_booking_info, book_appointment, cancel_booking).
- Serves a Persian/English web dashboard (default http://127.0.0.1:8080) displaying
  doctors, slot capacity (OPEN/FULL), confirmed bookings, tool latency SLA, and
  estimated per-call audio cost ($0.005/min input + $0.018/min output).

Usage:
    Set GEMINI_API_KEY (or GOOGLE_API_KEY) and run with headphones recommended:
        python voice_talk.py
    Test returning patient Caller ID recognition:
        python voice_talk.py --caller-id 09121112233
    Test via keyboard without microphone:
        python voice_talk.py --no-mic
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
from ctypes import wintypes
import json
import math
import os
import struct
import subprocess
import sys
import time
import traceback
from pathlib import Path
from typing import Any


_BASE_DIR = Path(__file__).resolve().parent
if str(_BASE_DIR) not in sys.path:
    sys.path.insert(0, str(_BASE_DIR))


def _inject_local_site_packages() -> None:
    """Allow any compatible system Python to reuse bundled .venv site-packages."""
    for venv_name in (".venv_local", ".venv"):
        sp = _BASE_DIR / venv_name / "Lib" / "site-packages"
        if sp.is_dir() and str(sp) not in sys.path:
            sys.path.append(str(sp))
            if hasattr(os, "add_dll_directory"):
                try:
                    os.add_dll_directory(str(sp))
                except OSError:
                    pass


def _ensure_venv() -> None:
    """Re-exec under a working local venv interpreter if launched from another Python."""
    exe_resolved = Path(sys.executable).resolve()
    for venv_name in (".venv", ".venv_local"):
        venv_root = (_BASE_DIR / venv_name).resolve()
        if venv_root in exe_resolved.parents:
            return
    candidates = (
        _BASE_DIR / ".venv" / "python.exe",
        _BASE_DIR / ".venv_local" / "Scripts" / "python.exe",
        _BASE_DIR / ".venv" / "Scripts" / "python.exe",
        _BASE_DIR / ".venv_local" / "bin" / "python",
        _BASE_DIR / ".venv" / "bin" / "python",
    )
    for venv_python in candidates:
        if venv_python.exists() and exe_resolved != venv_python.resolve():
            probe = subprocess.run(
                [str(venv_python), "-c", "import google.genai"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if probe.returncode == 0:
                raise SystemExit(subprocess.call([str(venv_python), *sys.argv]))


_inject_local_site_packages()


def _load_dotenv(env_paths: tuple[Path, ...] | None = None) -> dict[str, str]:
    """Load key=value settings from .env without external dependencies."""
    paths = env_paths or (_BASE_DIR / ".env", Path.cwd() / ".env")
    loaded: dict[str, str] = {}
    seen: set[Path] = set()
    for path in paths:
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        if resolved in seen or not path.is_file():
            continue
        seen.add(resolved)
        for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            if "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                val = val[1:-1]
            if key and val and not os.environ.get(key):
                os.environ[key] = val
                loaded[key] = val
    return loaded


try:
    from google import genai
    from google.genai import types

    HAS_GENAI = True
except Exception:
    _ensure_venv()
    try:
        from google import genai
        from google.genai import types

        HAS_GENAI = True
    except Exception:
        genai = None  # type: ignore[assignment]
        types = None  # type: ignore[assignment]
        HAS_GENAI = False

try:
    import pyaudio

    HAS_PYAUDIO = True
except Exception:
    pyaudio = None  # type: ignore[assignment]
    HAS_PYAUDIO = False

from clinic_ai import ClinicAIEngine
from clinic_db import (
    ClinicDatabase,
    DEFAULT_DB_PATH,
    ReceptionistCallAgent,
    get_clinic_tools,
    normalize_phone,
)
from clinic_i18n import LANGUAGE_PROMPT, Language, localized_record, parse_language, tr
from web_dashboard import start_dashboard_server

# --- Audio Configuration ---
FORMAT = pyaudio.paInt16 if HAS_PYAUDIO else 8
CHANNELS = 1
SEND_SAMPLE_RATE = 16000  # Live API expects 16 kHz raw 16-bit PCM input
RECEIVE_SAMPLE_RATE = 24000  # Live API returns 24 kHz raw 16-bit PCM output
CHUNK_SIZE = 512
DEFAULT_MIC_NOISE_FLOOR = 128
MIC_GATE_HOLD_CHUNKS = 2
DEFAULT_SILENCE_MS = 650


class MicrophoneNoiseGate:
    """Silence quiet PCM chunks while retaining the soft ends of words."""

    def __init__(self, noise_floor: int) -> None:
        self.floor_squared = noise_floor ** 2
        self.hold = 0

    def filter(self, pcm: bytes) -> bytes:
        if not pcm or not self.floor_squared:
            return pcm
        energy = sum(sample * sample for (sample,) in struct.iter_unpack("<h", pcm))
        if energy >= self.floor_squared * (len(pcm) // 2):
            self.hold = MIC_GATE_HOLD_CHUNKS
            return pcm
        if self.hold:
            self.hold -= 1
            return pcm
        # Preserve timing so the server still receives silence between words.
        return bytes(len(pcm))


# --- Native Windows winmm.dll Audio Backend (Zero PyAudio / C-Compiler Needed) ---
class _WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", wintypes.WORD),
        ("nChannels", wintypes.WORD),
        ("nSamplesPerSec", wintypes.DWORD),
        ("nAvgBytesPerSec", wintypes.DWORD),
        ("nBlockAlign", wintypes.WORD),
        ("wBitsPerSample", wintypes.WORD),
        ("cbSize", wintypes.WORD),
    ]


class _WAVEHDR(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("lpData", ctypes.c_char_p),
        ("dwBufferLength", wintypes.DWORD),
        ("dwBytesRecorded", wintypes.DWORD),
        ("dwUser", ctypes.c_size_t),
        ("dwFlags", wintypes.DWORD),
        ("dwLoops", wintypes.DWORD),
        ("lpNext", ctypes.c_void_p),
        ("reserved", ctypes.c_size_t),
    ]


_WINMM_LIB: Any = None


def _get_winmm() -> Any:
    """Load and configure Windows winmm.dll signatures for 64-bit safety."""
    global _WINMM_LIB
    if _WINMM_LIB is not None:
        return _WINMM_LIB
    if sys.platform != "win32":
        raise OSError("WinMM audio backend is only available on Windows.")
    lib = ctypes.WinDLL("winmm")
    hdr_ptr = ctypes.POINTER(_WAVEHDR)
    wfx_ptr = ctypes.POINTER(_WAVEFORMATEX)
    handle_ptr = ctypes.POINTER(ctypes.c_void_p)

    lib.waveInGetNumDevs.argtypes = []
    lib.waveInGetNumDevs.restype = wintypes.UINT
    lib.waveInOpen.argtypes = [handle_ptr, wintypes.UINT, wfx_ptr, ctypes.c_size_t, ctypes.c_size_t, wintypes.DWORD]
    lib.waveInOpen.restype = wintypes.UINT
    lib.waveInPrepareHeader.argtypes = [ctypes.c_void_p, hdr_ptr, wintypes.UINT]
    lib.waveInPrepareHeader.restype = wintypes.UINT
    lib.waveInUnprepareHeader.argtypes = [ctypes.c_void_p, hdr_ptr, wintypes.UINT]
    lib.waveInUnprepareHeader.restype = wintypes.UINT
    lib.waveInAddBuffer.argtypes = [ctypes.c_void_p, hdr_ptr, wintypes.UINT]
    lib.waveInAddBuffer.restype = wintypes.UINT
    lib.waveInStart.argtypes = [ctypes.c_void_p]
    lib.waveInStart.restype = wintypes.UINT
    lib.waveInStop.argtypes = [ctypes.c_void_p]
    lib.waveInStop.restype = wintypes.UINT
    lib.waveInReset.argtypes = [ctypes.c_void_p]
    lib.waveInReset.restype = wintypes.UINT
    lib.waveInClose.argtypes = [ctypes.c_void_p]
    lib.waveInClose.restype = wintypes.UINT

    lib.waveOutGetNumDevs.argtypes = []
    lib.waveOutGetNumDevs.restype = wintypes.UINT
    lib.waveOutOpen.argtypes = [handle_ptr, wintypes.UINT, wfx_ptr, ctypes.c_size_t, ctypes.c_size_t, wintypes.DWORD]
    lib.waveOutOpen.restype = wintypes.UINT
    lib.waveOutPrepareHeader.argtypes = [ctypes.c_void_p, hdr_ptr, wintypes.UINT]
    lib.waveOutPrepareHeader.restype = wintypes.UINT
    lib.waveOutUnprepareHeader.argtypes = [ctypes.c_void_p, hdr_ptr, wintypes.UINT]
    lib.waveOutUnprepareHeader.restype = wintypes.UINT
    lib.waveOutWrite.argtypes = [ctypes.c_void_p, hdr_ptr, wintypes.UINT]
    lib.waveOutWrite.restype = wintypes.UINT
    lib.waveOutReset.argtypes = [ctypes.c_void_p]
    lib.waveOutReset.restype = wintypes.UINT
    lib.waveOutClose.argtypes = [ctypes.c_void_p]
    lib.waveOutClose.restype = wintypes.UINT

    _WINMM_LIB = lib
    return lib


class WinMMInputStream:
    """Microphone PCM input stream using Windows winmm.dll waveIn APIs."""

    _WHDR_DONE = 0x00000001
    _WAVE_MAPPER = 0xFFFFFFFF

    def __init__(self, rate: int = 16000, channels: int = 1, frames_per_buffer: int = 1024) -> None:
        self._winmm = _get_winmm()
        if self._winmm.waveInGetNumDevs() == 0:
            raise OSError("No microphone input device detected by Windows.")
        self._block_align = channels * 2
        self._chunk_bytes = frames_per_buffer * self._block_align
        self._closed = False
        self._pending = bytearray()

        wfx = _WAVEFORMATEX(
            wFormatTag=1,
            nChannels=channels,
            nSamplesPerSec=rate,
            nAvgBytesPerSec=rate * self._block_align,
            nBlockAlign=self._block_align,
            wBitsPerSample=16,
            cbSize=0,
        )
        handle = ctypes.c_void_p()
        rc = self._winmm.waveInOpen(ctypes.byref(handle), self._WAVE_MAPPER, ctypes.byref(wfx), 0, 0, 0)
        if rc != 0:
            raise OSError(f"waveInOpen failed with MMRESULT {rc}")
        self._handle = handle
        self._buffers: list[tuple[ctypes.Array[ctypes.c_char], _WAVEHDR]] = []

        hdr_size = ctypes.sizeof(_WAVEHDR)
        for _ in range(8):
            buf = ctypes.create_string_buffer(self._chunk_bytes)
            hdr = _WAVEHDR(lpData=ctypes.cast(buf, ctypes.c_char_p), dwBufferLength=self._chunk_bytes)
            self._winmm.waveInPrepareHeader(self._handle, ctypes.byref(hdr), hdr_size)
            self._winmm.waveInAddBuffer(self._handle, ctypes.byref(hdr), hdr_size)
            self._buffers.append((buf, hdr))

        self._ring_idx = 0
        rc = self._winmm.waveInStart(self._handle)
        if rc != 0:
            self.close()
            raise OSError(f"waveInStart failed with MMRESULT {rc}")

    def read(self, num_frames: int, exception_on_overflow: bool = False) -> bytes:
        del exception_on_overflow
        need_bytes = num_frames * self._block_align
        hdr_size = ctypes.sizeof(_WAVEHDR)

        while not self._closed and len(self._pending) < need_bytes:
            buf, hdr = self._buffers[self._ring_idx]
            if not (hdr.dwFlags & self._WHDR_DONE):
                time.sleep(0.002)
                continue

            recorded = int(hdr.dwBytesRecorded)
            if recorded > 0:
                self._pending.extend(buf.raw[:recorded])

            self._winmm.waveInUnprepareHeader(self._handle, ctypes.byref(hdr), hdr_size)
            hdr.dwFlags = 0
            hdr.dwBytesRecorded = 0
            self._winmm.waveInPrepareHeader(self._handle, ctypes.byref(hdr), hdr_size)
            self._winmm.waveInAddBuffer(self._handle, ctypes.byref(hdr), hdr_size)
            self._ring_idx = (self._ring_idx + 1) % len(self._buffers)

        if self._closed and not self._pending:
            return b"\x00" * need_bytes
        out = bytes(self._pending[:need_bytes])
        del self._pending[:need_bytes]
        return out

    def stop_stream(self) -> None:
        if self._closed:
            return
        self._closed = True
        if getattr(self, "_handle", None):
            self._winmm.waveInStop(self._handle)
            self._winmm.waveInReset(self._handle)

    def close(self) -> None:
        self.stop_stream()
        if getattr(self, "_handle", None):
            hdr_size = ctypes.sizeof(_WAVEHDR)
            for _, hdr in self._buffers:
                self._winmm.waveInUnprepareHeader(self._handle, ctypes.byref(hdr), hdr_size)
            self._winmm.waveInClose(self._handle)
            self._handle = None


class WinMMOutputStream:
    """Speaker PCM output stream using Windows winmm.dll waveOut APIs."""

    _WHDR_DONE = 0x00000001
    _WAVE_MAPPER = 0xFFFFFFFF

    def __init__(self, rate: int = 24000, channels: int = 1) -> None:
        self._winmm = _get_winmm()
        if self._winmm.waveOutGetNumDevs() == 0:
            raise OSError("No speaker output device detected by Windows.")
        block_align = channels * 2
        self._closed = False

        wfx = _WAVEFORMATEX(
            wFormatTag=1,
            nChannels=channels,
            nSamplesPerSec=rate,
            nAvgBytesPerSec=rate * block_align,
            nBlockAlign=block_align,
            wBitsPerSample=16,
            cbSize=0,
        )
        handle = ctypes.c_void_p()
        rc = self._winmm.waveOutOpen(ctypes.byref(handle), self._WAVE_MAPPER, ctypes.byref(wfx), 0, 0, 0)
        if rc != 0:
            raise OSError(f"waveOutOpen failed with MMRESULT {rc}")
        self._handle = handle

    def write(self, data: bytes) -> None:
        if self._closed or not data or not self._handle:
            return
        hdr_size = ctypes.sizeof(_WAVEHDR)
        buf = ctypes.create_string_buffer(data, len(data))
        hdr = _WAVEHDR(lpData=ctypes.cast(buf, ctypes.c_char_p), dwBufferLength=len(data))
        rc = self._winmm.waveOutPrepareHeader(self._handle, ctypes.byref(hdr), hdr_size)
        if rc != 0:
            return
        try:
            rc = self._winmm.waveOutWrite(self._handle, ctypes.byref(hdr), hdr_size)
            if rc != 0:
                return
            deadline = time.monotonic() + 5.0
            while not self._closed and not (hdr.dwFlags & self._WHDR_DONE):
                if time.monotonic() > deadline:
                    break
                time.sleep(0.002)
        finally:
            self._winmm.waveOutUnprepareHeader(self._handle, ctypes.byref(hdr), hdr_size)

    def stop_stream(self) -> None:
        if self._closed:
            return
        self._closed = True
        if getattr(self, "_handle", None):
            self._winmm.waveOutReset(self._handle)

    def close(self) -> None:
        self.stop_stream()
        if getattr(self, "_handle", None):
            self._winmm.waveOutClose(self._handle)
            self._handle = None


class WinMMAudio:
    """Drop-in PyAudio replacement on Windows backed by built-in winmm.dll."""

    def get_default_input_device_info(self) -> dict[str, Any]:
        winmm = _get_winmm()
        if winmm.waveInGetNumDevs() == 0:
            raise OSError("No microphone input device detected by Windows.")
        return {"index": 0, "name": "Windows Default Microphone (winmm.dll)"}

    def open(
        self,
        format: int = 8,
        channels: int = 1,
        rate: int = 16000,
        input: bool = False,
        output: bool = False,
        input_device_index: int = 0,
        frames_per_buffer: int = 1024,
    ) -> WinMMInputStream | WinMMOutputStream:
        del format, input_device_index
        if input:
            return WinMMInputStream(rate=rate, channels=channels, frames_per_buffer=frames_per_buffer)
        if output:
            return WinMMOutputStream(rate=rate, channels=channels)
        raise ValueError("Either input=True or output=True must be specified.")

    def terminate(self) -> None:
        pass

# --- Pricing (Gemini 3.8 Live official audio rates from update.pdf p.13) ---
INPUT_AUDIO_USD_PER_MIN = 0.005
OUTPUT_AUDIO_USD_PER_MIN = 0.018

# --- Defaults ---
# Paste your Gemini API key below, or set the GEMINI_API_KEY environment variable:
API_KEY = ""
DEFAULT_MODEL = "gemini-3.8-live"
DEFAULT_VOICE = "Sulafat"
DEFAULT_CALLER_ID = "09129998877"
AVAILABLE_VOICES = ("Sulafat", "Zephyr", "Puck", "Charon", "Kore", "Fenrir", "Aoede")


def _configure_utf8_console() -> None:
    """Ensure Windows console stdout/stderr handle Persian UTF-8 output safely."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def build_system_instruction(custom_instruction: str | None = None) -> str:
    """Describe the bilingual opening and the receptionist's booking workflow."""
    language_rules = f"""Open each new call with exactly these two lines, then wait for the caller:
{LANGUAGE_PROMPT}

Ignore faint background noises, echo, and incidental sounds. Only respond to speech addressed to you.
If the caller tries to speak but their words are unclear, ask them to speak up in the chosen language.
Before the caller explicitly chooses, do not answer clinic questions, assume a language, look up the caller, or use any clinic tools.
Repeat the short menu if the caller attempts a choice you cannot understand. Persian, Farsi, فارسی, one, یک and 1 select fa.
English, انگلیسی, two, دو and 2 select en.
When a choice is explicit, call select_call_language with fa or en and wait for its result.
After selection, speak only in the chosen language throughout this call.
If the application states that a retried call already has a language, continue in that language.
Use English fields when available in English conversations. Read dates as Jalali dates with the provided day, month and time.
Preserve patient name spellings, slot IDs and tracking codes."""
    workflow = custom_instruction if custom_instruction is not None else """You are a warm, polite, natural-sounding human front-desk receptionist for Salamat Clinic (کلینیک سلامت).
Speak conversationally and concisely (1 to 2 crisp sentences per reply) as if answering a real clinic phone line—avoid stiff IVR phrasing, robotic bullet lists, or reading internal slot IDs aloud unless asked.
Keep your replies brief, clear, and courteous. When select_call_language returns patient_lookup for the default caller phone,
use that result directly to greet a returning patient (or ask a new patient which doctor/specialty they need) without calling lookup_patient again.
If a returning patient has an active appointment, give its actual date, time and tracking code.
Help with doctor information, appointment times, bookings and cancellations. For medical, medication or insurance questions, ask callers to contact the clinic.
Use search_doctors and get_available_slots to verify details. Never invent availability or identifiers.
If a slot is full, offer available alternatives. Ask a new patient for their name and 10-digit Iranian national ID.
Use validate_booking_info before booking. Read back the validated appointment and patient details, then obtain explicit confirmation.
Only then call book_appointment with confirmed_by_patient=true. Report a successful booking only when the tool returns booked=true,
and read the actual tracking code. Use cancel_booking only when the caller asks to cancel and gives a tracking code."""
    return f"{language_rules}\n\n{workflow}"


def build_config(
    voice_name: str,
    system_instruction: str,
    tools: list[Any] | None = None,
    silence_duration_ms: int = DEFAULT_SILENCE_MS,
) -> Any:
    """Build the LiveConnectConfig for native audio voice conversation with clinic tools."""
    if not HAS_GENAI or types is None:
        raise RuntimeError("google-genai is not available in this Python environment.")
    return types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        system_instruction=system_instruction,
        tools=tools if tools is not None else get_clinic_tools(),
        speech_config=types.SpeechConfig(
            voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice_name)
            )
        ),
        input_audio_transcription=types.AudioTranscriptionConfig(),
        output_audio_transcription=types.AudioTranscriptionConfig(),
        realtime_input_config=types.RealtimeInputConfig(
            automatic_activity_detection=types.AutomaticActivityDetection(
                start_of_speech_sensitivity="START_SENSITIVITY_HIGH",
                end_of_speech_sensitivity="END_SENSITIVITY_LOW",
                prefix_padding_ms=40,
                silence_duration_ms=silence_duration_ms,
            ),
            activity_handling="START_OF_ACTIVITY_INTERRUPTS",
        ),
        context_window_compression=types.ContextWindowCompressionConfig(
            trigger_tokens=25600,
            sliding_window=types.SlidingWindow(target_tokens=12800),
        ),
    )


def print_db_summary(db: ClinicDatabase, *, language: Language = "fa") -> None:
    """Print a compact summary of doctors, slot availability, and bookings."""
    state = db.get_dashboard_state()
    print(tr(language, "\n=== وضعیت دیتابیس کلینیک ===", "\n=== Clinic Database Snapshot ==="))
    slots = [localized_record(slot, language) for slot in state["slots"]]
    for doctor in state["doctors"]:
        doc = localized_record(doctor, language)
        doc_slots = [s for s in slots if s["doctor_id"] == doc["doctor_id"]]
        open_cnt = sum(1 for s in doc_slots if s["status"] == "OPEN")
        availability = tr(language, "نوبت آزاد", "slots open")
        print(
            f"  * {doc['name']} ({doc['specialty']}) — {open_cnt}/{len(doc_slots)} {availability}"
        )
        for s in doc_slots:
            tag = "OPEN" if s["status"] == "OPEN" else "FULL"
            print(
                f"      [{tag}] {s['slot_id']}: {s['day_name']} {s['jalali_date']} @ {s['time_str']}"
            )

    print(tr(language, "\n  نوبت‌های اخیر", "\n  Recent bookings"))
    if not state["bookings"]:
        print(tr(language, "      (بدون نوبت)", "      (none)"))
    for booking in state["bookings"]:
        b = localized_record(booking, language)
        print(
            f"      - {b['tracking_code']} [{b['status']}]: {b['first_name']} {b['last_name']} "
            f"(NID: {b['national_id']}, Tel: {b['phone']}) -> {b['doctor_name']} "
            f"({b['day_name']} {b['jalali_date']} @ {b['time_str']})"
        )
    print("================================\n")


def _make_ready_beep_pcm(
    rate: int = RECEIVE_SAMPLE_RATE, freq: float = 880.0, duration_ms: int = 110, peak: int = 2400
) -> bytes:
    """Generate a soft 16-bit mono PCM ready-to-listen tone with smooth fade-in/out."""
    total_samples = max(1, rate * duration_ms // 1000)
    fade_samples = max(1, min(total_samples // 4, rate * 12 // 1000))
    samples = bytearray()
    for i in range(total_samples):
        env = 1.0
        if i < fade_samples:
            env = i / fade_samples
        elif i >= total_samples - fade_samples:
            env = (total_samples - 1 - i) / fade_samples
        val = int(peak * env * math.sin(2.0 * math.pi * freq * i / rate))
        samples.extend(struct.pack("<h", val))
    return bytes(samples)


_READY_BEEP_PCM = _make_ready_beep_pcm()


class VoiceTalkSession:
    """Manages bidirectional PyAudio streaming and clinic tool execution with Gemini Live."""

    def __init__(
        self,
        client: genai.Client,
        db: ClinicDatabase,
        model: str = DEFAULT_MODEL,
        voice: str = DEFAULT_VOICE,
        caller_id: str = DEFAULT_CALLER_ID,
        system_instruction: str | None = None,
        enable_mic: bool = True,
        mic_noise_floor: int = DEFAULT_MIC_NOISE_FLOOR,
        silence_duration_ms: int = DEFAULT_SILENCE_MS,
    ) -> None:
        self.client = client
        self.db = db
        self.model = model
        self.caller_id = normalize_phone(caller_id) or caller_id
        self.enable_mic = enable_mic
        self.mic_noise_floor = mic_noise_floor
        self.language: Language = "fa"

        self.config = build_config(
            voice,
            build_system_instruction(system_instruction),
            tools=get_clinic_tools(include_language_selection=False),
            silence_duration_ms=silence_duration_ms,
        )
        if HAS_PYAUDIO:
            self.pya: Any = pyaudio.PyAudio()
        elif sys.platform == "win32":
            self.pya = WinMMAudio()
        else:
            self.pya = None
        if self.pya is None:
            self.enable_mic = False
        self.session = None
        self.audio_in_queue: asyncio.Queue[bytes] = asyncio.Queue()
        self.out_queue: asyncio.Queue[dict[str, object]] = asyncio.Queue(maxsize=3)

        self.status = "READY"
        self.status_label = "آماده اتصال"
        self.input_audio_bytes = 0
        self.output_audio_bytes = 0
        self._turn_had_audio = False

    def get_session_metrics(self) -> dict[str, Any]:
        """Return live telemetry for the web dashboard and /cost command."""
        in_sec = self.input_audio_bytes / (SEND_SAMPLE_RATE * 2)
        out_sec = self.output_audio_bytes / (RECEIVE_SAMPLE_RATE * 2)
        est_cost = (in_sec / 60.0) * INPUT_AUDIO_USD_PER_MIN + (
            out_sec / 60.0
        ) * OUTPUT_AUDIO_USD_PER_MIN
        return {
            "status": self.status,
            "status_label": self.status_label,
            "caller_id": self.caller_id,
            "model": self.model,
            "voice_language": self.language,
            "input_audio_seconds": round(in_sec, 2),
            "output_audio_seconds": round(out_sec, 2),
            "estimated_cost_usd": round(est_cost, 6),
        }

    def print_cost_summary(self) -> None:
        """Print audio duration, cost breakdown, and tool latency SLA stats."""
        m = self.get_session_metrics()
        sla = self.db.get_dashboard_state()["sla"]
        print("\n=== Live Call Telemetry & SLA ===")
        print(f"  Caller ID        : {m['caller_id']}")
        print(f"  Model            : {m['model']}")
        print(f"  Input Audio      : {m['input_audio_seconds']:.2f} s ($0.005/min)")
        print(f"  Output Audio     : {m['output_audio_seconds']:.2f} s ($0.018/min)")
        print(f"  Estimated Cost   : ${m['estimated_cost_usd']:.6f} USD")
        print(
            f"  Tool SLA (<2000ms): {sla['total_tool_calls']} calls, "
            f"avg {sla['avg_latency_ms']:.2f} ms, max {sla['max_latency_ms']:.2f} ms"
        )
        print("=================================\n")

    async def listen_audio(self) -> None:
        """Capture microphone audio and push 16 kHz PCM chunks to out_queue."""
        if self.pya is None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return
            return
        try:
            mic_info = await asyncio.to_thread(self.pya.get_default_input_device_info)
            audio_stream = await asyncio.to_thread(
                self.pya.open,
                format=FORMAT,
                channels=CHANNELS,
                rate=SEND_SAMPLE_RATE,
                input=True,
                input_device_index=mic_info["index"],
                frames_per_buffer=CHUNK_SIZE,
            )
        except Exception as exc:
            print(f"\n[Microphone unavailable: {exc} — continuing with text input]")
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return
            return

        noise_gate = MicrophoneNoiseGate(self.mic_noise_floor)
        try:
            while True:
                data = await asyncio.to_thread(
                    audio_stream.read, CHUNK_SIZE, exception_on_overflow=False
                )
                payload = {
                    "data": noise_gate.filter(data),
                    "mime_type": f"audio/pcm;rate={SEND_SAMPLE_RATE}",
                }
                if self.out_queue.full():
                    self.out_queue.get_nowait()
                self.out_queue.put_nowait(payload)
        except asyncio.CancelledError:
            pass
        finally:
            audio_stream.stop_stream()
            audio_stream.close()

    async def send_realtime(self) -> None:
        """Forward queued microphone PCM chunks to the Live API session."""
        try:
            while True:
                msg = await self.out_queue.get()
                chunk: bytes = msg["data"]  # type: ignore[assignment]
                self.input_audio_bytes += len(chunk)
                await self.session.send_realtime_input(
                    audio=types.Blob(data=chunk, mime_type=str(msg["mime_type"]))
                )
        except asyncio.CancelledError:
            pass

    def _select_call_language(self, args: dict[str, Any]) -> dict[str, Any]:
        choice = parse_language(str(args.get("language", "")))
        if choice is None:
            return {"status": "INVALID_LANGUAGE", "message": LANGUAGE_PROMPT}
        if self.language is not None and self.language != choice:
            return {"status": "LANGUAGE_ALREADY_SELECTED", "language": self.language}
        self.language = choice
        lookup = self.db.execute_tool("lookup_patient", {}, self.caller_id, language=choice)
        return {"status": "LANGUAGE_SELECTED", "language": choice, "patient_lookup": lookup}

    async def _handle_tool_calls(self, tool_call: types.LiveServerToolCall) -> None:
        """Execute backend clinic tools and send FunctionResponses back to Gemini Live."""
        function_responses: list[types.FunctionResponse] = []
        for call in tool_call.function_calls or []:
            call_name = call.name or ""
            call_args = dict(call.args or {})
            if call_name == "select_call_language":
                result = self._select_call_language(call_args)
            else:
                result = await asyncio.to_thread(
                    self.db.execute_tool,
                    call_name,
                    call_args,
                    self.caller_id,
                    language=self.language or "fa",
                )
            args_str = json.dumps(call_args, ensure_ascii=False)
            summary = result.get("status") or result.get("message") or "ok"
            print(
                f"\n[Tool Call] {call_name}({args_str}) -> {summary} "
                f"({result.get('latency_ms', 0)} ms)",
                flush=True,
            )
            function_responses.append(
                types.FunctionResponse(
                    id=call.id,
                    name=call_name,
                    response=result,
                )
            )

        if function_responses:
            await self.session.send_tool_response(function_responses=function_responses)

    async def receive_audio(self) -> None:
        """Receive model audio, tool calls, barge-in interruptions, and transcripts."""
        try:
            while True:
                async for response in self.session.receive():
                    if response.tool_call and response.tool_call.function_calls:
                        await self._handle_tool_calls(response.tool_call)

                    if response.tool_call_cancellation:
                        print("\n[Tool Call Cancelled due to interruption]", flush=True)

                    server_content = response.server_content
                    if server_content is None:
                        continue

                    if server_content.interrupted:
                        self._turn_had_audio = False
                        while not self.audio_in_queue.empty():
                            self.audio_in_queue.get_nowait()
                        print("\n[Interrupted]")

                    if server_content.model_turn:
                        for part in server_content.model_turn.parts:
                            if part.inline_data and part.inline_data.data:
                                self._turn_had_audio = True
                                self.output_audio_bytes += len(part.inline_data.data)
                                self.audio_in_queue.put_nowait(part.inline_data.data)

                    if server_content.turn_complete and self._turn_had_audio:
                        self._turn_had_audio = False
                        self.audio_in_queue.put_nowait(_READY_BEEP_PCM)

                    if (
                        server_content.input_transcription
                        and server_content.input_transcription.text
                    ):
                        print(
                            f"\nYou: {server_content.input_transcription.text}",
                            end="",
                            flush=True,
                        )

                    if (
                        server_content.output_transcription
                        and server_content.output_transcription.text
                    ):
                        print(
                            f"\nReceptionist: {server_content.output_transcription.text}",
                            end="",
                            flush=True,
                        )
        except asyncio.CancelledError:
            pass

    async def play_audio(self) -> None:
        """Play incoming 24 kHz PCM audio chunks through the default speaker."""
        if self.pya is None:
            try:
                while True:
                    await self.audio_in_queue.get()
            except asyncio.CancelledError:
                return
        try:
            output_stream = await asyncio.to_thread(
                self.pya.open,
                format=FORMAT,
                channels=CHANNELS,
                rate=RECEIVE_SAMPLE_RATE,
                output=True,
            )
        except Exception as exc:
            print(f"\n[Audio Output Disabled: {exc}]")
            try:
                while True:
                    await self.audio_in_queue.get()
            except asyncio.CancelledError:
                return

        try:
            while True:
                bytestream = await self.audio_in_queue.get()
                await asyncio.to_thread(output_stream.write, bytestream)
        except asyncio.CancelledError:
            pass
        finally:
            output_stream.stop_stream()
            output_stream.close()

    async def send_text(self) -> None:
        """Read text messages or showcase commands (/db, /cost, /reset, q) from stdin."""
        try:
            while True:
                text = await asyncio.to_thread(
                    input,
                    tr(
                        self.language,
                        "\nصحبت کنید یا متن را وارد کنید (/db, /cost, /reset, q) > ",
                        "\nSpeak or type (/db, /cost, /reset, q) > ",
                    ),
                )
                cmd = text.strip()
                lower = cmd.lower()
                if lower == "q":
                    print("Exiting voice session...")
                    break
                if lower in {"/db", "db"}:
                    print_db_summary(self.db, language=self.language or "fa")
                    continue
                if lower in {"/cost", "cost"}:
                    self.print_cost_summary()
                    continue
                if lower in {"/reset", "reset"}:
                    res = self.db.reset_demo_data(language=self.language or "fa")
                    print(f"\n[DB Reset] {res['message']}")
                    print_db_summary(self.db, language=self.language or "fa")
                    continue
                if cmd:
                    if self.language is None:
                        choice = parse_language(cmd)
                        if choice is None:
                            print(LANGUAGE_PROMPT, flush=True)
                            continue
                        self.language = choice
                        cmd = tr(choice, "فارسی", "English")
                    await self.session.send_realtime_input(text=cmd)
        except (asyncio.CancelledError, EOFError):
            pass

    async def run(self) -> bool:
        """Connect to the Live API and run all bidirectional audio and tool tasks.

        Returns True if the user exited normally, or False if connection failed so the
        caller can fall back to the persistent local phone-call engine.
        """
        candidate_models = [self.model]
        fallback_live = "gemini-2.5-flash-native-audio-preview-12-2025"
        if self.model == DEFAULT_MODEL and fallback_live not in candidate_models:
            candidate_models.append(fallback_live)

        try:
            for model_name in candidate_models:
                self.model = model_name
                self.status = "CONNECTING"
                self.status_label = f"در حال اتصال به {model_name}..."
                print(
                    f"Connecting to {model_name} (Caller ID: {self.caller_id})... "
                    "(Use headphones to prevent echo self-interruption.)"
                )
                try:
                    async with (
                        self.client.aio.live.connect(
                            model=model_name, config=self.config
                        ) as session,
                        asyncio.TaskGroup() as tg,
                    ):
                        self.session = session
                        self.audio_in_queue = asyncio.Queue()
                        self.out_queue = asyncio.Queue(maxsize=5)
                        self.status = "CONNECTED"
                        self.status_label = "متصل — مکالمه فعال"
                        print(
                            "Connected! Receptionist is picking up the call...\n"
                            "(Type /db, /cost, /reset anytime, or 'q' to hang up)"
                        )

                        if not self.enable_mic:
                            print(LANGUAGE_PROMPT, flush=True)
                        opening = (
                            "A new Persian call has connected. Speak ONLY in natural Persian and say this greeting warmly, then wait for the caller:\n"
                            f"{LANGUAGE_PROMPT}"
                        )
                        await session.send_client_content(
                            turns=types.Content(
                                role="user",
                                parts=[types.Part(text=opening)],
                            ),
                            turn_complete=True,
                        )

                        send_text_task = tg.create_task(self.send_text())
                        if self.enable_mic:
                            tg.create_task(self.send_realtime())
                            tg.create_task(self.listen_audio())
                        tg.create_task(self.receive_audio())
                        tg.create_task(self.play_audio())

                        await send_text_task
                        raise asyncio.CancelledError("User requested exit")
                except asyncio.CancelledError:
                    return True
                except Exception as exc:
                    print(f"\n[Gemini Live warning ({model_name})]: {exc}")
                    traceback.print_exc()
            return False
        finally:
            self.status = "DISCONNECTED"
            self.status_label = "تماس پایان یافت"
            if self.pya is not None:
                self.pya.terminate()


def _save_api_key_to_env(api_key: str) -> None:
    """Persist a user-provided Gemini API key into .env for future runs."""
    env_file = _BASE_DIR / ".env"
    if env_file.is_file():
        lines = env_file.read_text(encoding="utf-8").splitlines()
        replaced = False
        new_lines = []
        for line in lines:
            if line.strip().startswith("GEMINI_API_KEY="):
                new_lines.append(f"GEMINI_API_KEY={api_key}")
                replaced = True
            else:
                new_lines.append(line)
        if not replaced:
            new_lines.append(f"GEMINI_API_KEY={api_key}")
        env_file.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    else:
        env_file.write_text(f"GEMINI_API_KEY={api_key}\n", encoding="utf-8")
    print(f"[Saved GEMINI_API_KEY to {env_file}]")


def _looks_like_api_key(text: str) -> bool:
    """Heuristic distinguishing a Gemini API key from a conversational message."""
    stripped = text.strip()
    if not stripped or " " in stripped or len(stripped) < 20:
        return False
    return stripped.isascii()


def run_local_call_session(
    db: ClinicDatabase,
    caller_id: str,
    metrics_state: dict[str, Any],
    initial_user_text: str | None = None,
) -> None:
    """Run a persistent interactive phone-call session backed by ReceptionistCallAgent."""
    agent = ReceptionistCallAgent(db=db, caller_id=caller_id, ai_engine=ClinicAIEngine.from_env())
    metrics_state["status"] = "CONNECTED"
    metrics_state["status_label"] = "متصل — شبیه‌ساز تماس فعال"
    metrics_state["model"] = "ReceptionistCallAgent (Offline + SQLite)"

    print("\n" + "=" * 68)
    print(f"  📞 تماس تلفنی برقرار شد — کلینیک سلامت (Caller ID: {agent.caller_id})")
    print("  دستورات کمکی: /db (مشاهده دیتابیس) | /cost (آمار SLA) | /reset (ریست) | q (قطع تماس)")
    print("=" * 68)

    greeting = agent.start_call()
    print(f"\n{greeting}", flush=True)

    pending_inputs: list[str] = []
    if initial_user_text and initial_user_text.strip():
        pending_inputs.append(initial_user_text.strip())

    try:
        while True:
            if pending_inputs:
                raw = pending_inputs.pop(0)
                print(f"\n📞 شما / You > {raw}")
            else:
                raw = input(tr(agent.language, "\n📞 شما / You > ", "\n📞 You > "))

            cmd = raw.strip()
            lower = cmd.lower()
            if lower in {"q", "quit", "exit", "خروج", "خداحافظ"}:
                print(tr(agent.language, "\nخدانگهدار! روز خوبی داشته باشید.", "\nGoodbye! Have a nice day."))
                break
            if lower in {"/db", "db"}:
                print_db_summary(db, language=agent.language or "fa")
                continue
            if lower in {"/cost", "cost"}:
                sla = db.get_dashboard_state()["sla"]
                print(
                    f"\n[SLA] Total Tool Calls: {sla['total_tool_calls']} | "
                    f"Avg Latency: {sla['avg_latency_ms']:.2f} ms (Target < 2000 ms)"
                )
                continue
            if lower in {"/reset", "reset"}:
                res = db.reset_demo_data(language=agent.language or "fa")
                agent.reset_call(caller_id=caller_id)
                print(f"\n[DB Reset] {res['message']}")
                print_db_summary(db)
                print(f"\n{agent.start_call()}", flush=True)
                continue
            if not cmd:
                continue

            reply = agent.handle_user_turn(cmd)
            print(f"\n{reply}", flush=True)
    except (EOFError, KeyboardInterrupt):
        print(tr(agent.language, "\nتماس پایان یافت.", "\nCall ended."))
    finally:
        metrics_state["status"] = "DISCONNECTED"
        metrics_state["status_label"] = "تماس پایان یافت"


def parse_args() -> argparse.Namespace:
    """Parse command-line options for the AI Medical Receptionist showcase."""
    _load_dotenv()

    deepfa_active = bool(os.environ.get("DEEPFA_API_KEY", "").strip()) and os.environ.get("AI_PROVIDER", "auto").strip().lower() != "google"
    env_model = (
        (os.environ.get("DEEPFA_LIVE_MODEL", "").strip() if deepfa_active else "")
        or os.environ.get("GEMINI_MODEL", "").strip()
        or DEFAULT_MODEL
    )
    env_voice = (
        (os.environ.get("DEEPFA_LIVE_VOICE", "").strip() if deepfa_active else "")
        or os.environ.get("GEMINI_VOICE", "").strip()
    )
    if env_voice not in AVAILABLE_VOICES:
        env_voice = DEFAULT_VOICE
    env_caller_id = os.environ.get("CALLER_ID", "").strip() or DEFAULT_CALLER_ID
    env_host = os.environ.get("DASHBOARD_HOST", "").strip() or "127.0.0.1"
    try:
        env_port = int(os.environ.get("DASHBOARD_PORT", "").strip() or 8080)
    except ValueError:
        env_port = 8080

    parser = argparse.ArgumentParser(
        description="AI Voice Medical Receptionist showcase using Gemini Live API + SQLite."
    )
    parser.add_argument(
        "--model",
        default=env_model,
        help=(
            f"Gemini Live model ID (default: {env_model}, e.g. "
            "gemini-2.5-flash-native-audio-preview-12-2025)"
        ),
    )
    parser.add_argument(
        "--voice",
        default=env_voice,
        choices=AVAILABLE_VOICES,
        help=f"Prebuilt voice name (default: {env_voice})",
    )
    parser.add_argument(
        "--caller-id",
        default=env_caller_id,
        help=(
            f"Simulated incoming Caller ID phone number (default: {env_caller_id}; "
            "use 09121112233 to test returning patient recognition)"
        ),
    )
    parser.add_argument(
        "--host",
        default=env_host,
        help=f"Host interface for the live showcase web dashboard (default: {env_host})",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=env_port,
        help=f"Port for the live showcase web dashboard (default: {env_port})",
    )
    parser.add_argument(
        "--no-mic",
        action="store_true",
        help="Disable microphone streaming and test via typed text input only.",
    )
    parser.add_argument(
        "--mic-noise-floor",
        type=int,
        default=os.environ.get("GEMINI_MIC_NOISE_FLOOR", "").strip() or DEFAULT_MIC_NOISE_FLOOR,
        help=f"Microphone RMS cutoff in 16-bit PCM units (default: {DEFAULT_MIC_NOISE_FLOOR}; 0 disables the gate).",
    )
    parser.add_argument(
        "--silence-ms",
        type=int,
        default=int(os.environ.get("GEMINI_SILENCE_MS", "").strip() or DEFAULT_SILENCE_MS),
        help=f"Silence duration in ms before Gemini Live ends a user turn (default: {DEFAULT_SILENCE_MS}).",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Force built-in offline ReceptionistCallAgent mode without calling Gemini Live API.",
    )
    parser.add_argument(
        "--reset-db",
        action="store_true",
        help="Reset clinic.db to initial demo seed data on startup.",
    )
    parser.add_argument(
        "--reset-only",
        action="store_true",
        help="Reset clinic.db to initial demo seed data and exit without starting a call.",
    )
    parser.add_argument(
        "--db-path",
        default=str(DEFAULT_DB_PATH),
        help=f"Path to SQLite clinic database (default: {DEFAULT_DB_PATH})",
    )
    parser.add_argument(
        "--system-instruction",
        default=None,
        help="Optional custom system instruction overriding the default receptionist prompt.",
    )
    args = parser.parse_args()
    if not 0 <= args.mic_noise_floor <= 32768:
        parser.error("--mic-noise-floor must be between 0 and 32768")
    if not 100 <= args.silence_ms <= 2000:
        parser.error("--silence-ms must be between 100 and 2000")
    return args


def main() -> int:
    """Entry point for the AI Voice Medical Receptionist showcase."""
    _configure_utf8_console()
    _load_dotenv()
    args = parse_args()

    db = ClinicDatabase(args.db_path)
    if args.reset_db or args.reset_only:
        db.reset_demo_data()
        print("Database reset to initial showcase seed state.")
    if args.reset_only:
        print_db_summary(db)
        return 0

    print_db_summary(db)

    use_deepfa_live = (
        os.environ.get("AI_PROVIDER", "auto").strip().lower() != "google"
        and bool(os.environ.get("DEEPFA_API_KEY", "").strip())
    )
    deepfa_key = os.environ.get("DEEPFA_API_KEY", "").strip()
    deepfa_live_url = os.environ.get("DEEPFA_LIVE_URL", "").strip() or "https://live.deepfa.ir"
    if deepfa_live_url.startswith("wss://"):
        deepfa_live_url = "https://" + deepfa_live_url[len("wss://"):]
    elif deepfa_live_url.startswith("ws://"):
        deepfa_live_url = "http://" + deepfa_live_url[len("ws://"):]

    api_key = (
        API_KEY.strip()
        or os.environ.get("GEMINI_API_KEY", "").strip()
        or os.environ.get("GOOGLE_API_KEY", "").strip()
    )
    fallback_keys = [
        k.strip()
        for k in os.environ.get("GEMINI_FALLBACK_API_KEYS", "").replace(",", " ").replace(";", " ").split()
        if k.strip()
    ]
    api_keys: list[str] = []
    for k in (api_key, *fallback_keys):
        if k and k not in api_keys:
            api_keys.append(k)
    if use_deepfa_live:
        api_keys = [deepfa_key] + [k for k in api_keys if k != deepfa_key]
    initial_user_text: str | None = None

    if not api_keys and sys.stdin.isatty() and not args.offline:
        print(
            "\n[Notice] No GEMINI_API_KEY is set in .env.\n"
            "Paste your Gemini API key for live Gemini audio, or press Enter to start the local call simulator:"
        )
        entry = input("API key (or press Enter for call mode) > ").strip()
        if _looks_like_api_key(entry):
            api_key = entry
            api_keys = [api_key]
            _save_api_key_to_env(api_key)
        elif entry:
            initial_user_text = entry

    shared_metrics: dict[str, Any] = {
        "status": "READY",
        "status_label": "آماده تماس",
        "caller_id": normalize_phone(args.caller_id) or args.caller_id,
        "model": args.model,
        "input_audio_seconds": 0.0,
        "output_audio_seconds": 0.0,
        "estimated_cost_usd": 0.0,
    }
    active_voice_session: VoiceTalkSession | None = None

    def metrics_provider() -> dict[str, Any]:
        if active_voice_session is not None and active_voice_session.status != "DISCONNECTED":
            return active_voice_session.get_session_metrics()
        return dict(shared_metrics)

    dashboard_server, actual_port, _ = start_dashboard_server(
        db=db,
        metrics_provider=metrics_provider,
        host=args.host,
        port=args.port,
        quiet=True,
    )
    display_host = "127.0.0.1" if args.host == "0.0.0.0" else args.host
    print(f"Live Web Dashboard: http://{display_host}:{actual_port}")

    try:
        if api_keys and HAS_GENAI and not args.offline:
            if not HAS_PYAUDIO:
                if sys.platform == "win32":
                    print(
                        "[Notice] Using native Windows winmm.dll audio (PyAudio not needed)."
                    )
                else:
                    print(
                        "[Notice] PyAudio is unavailable on this system — "
                        "running Gemini Live in text + web dashboard mode."
                    )
            completed_cleanly = False
            for idx, key in enumerate(api_keys, start=1):
                if idx > 1:
                    print(f"\n[Switching to backup API key #{idx}...]")
                if key == deepfa_key and deepfa_key:
                    client = genai.Client(api_key=key, http_options={"base_url": deepfa_live_url})
                else:
                    client = genai.Client(api_key=key, http_options={"api_version": "v1beta"})
                active_voice_session = VoiceTalkSession(
                    client=client,
                    db=db,
                    model=args.model,
                    voice=args.voice,
                    caller_id=args.caller_id,
                    system_instruction=args.system_instruction,
                    enable_mic=not args.no_mic,
                    mic_noise_floor=args.mic_noise_floor,
                    silence_duration_ms=args.silence_ms,
                )
                try:
                    completed_cleanly = asyncio.run(active_voice_session.run())
                except KeyboardInterrupt:
                    completed_cleanly = True
                    print("\nSession interrupted by user.")
                finally:
                    active_voice_session.print_cost_summary()
                if completed_cleanly:
                    break

            if not completed_cleanly:
                print(
                    "\n[Switching to Persistent Local Receptionist Call Mode so the call stays active]"
                )
                run_local_call_session(
                    db=db,
                    caller_id=args.caller_id,
                    metrics_state=shared_metrics,
                    initial_user_text=initial_user_text,
                )
        else:
            if api_keys and not HAS_GENAI:
                print(
                    "[Notice] google-genai could not be installed on this machine yet — "
                    "starting Built-in Offline Call & Web Dashboard Mode."
                )
            run_local_call_session(
                db=db,
                caller_id=args.caller_id,
                metrics_state=shared_metrics,
                initial_user_text=initial_user_text,
            )
    finally:
        dashboard_server.shutdown()
        dashboard_server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
