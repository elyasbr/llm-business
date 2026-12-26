"""Transcribe turns and stream spoken replies through the Gemini HTTP API."""

from __future__ import annotations

import asyncio
import base64
from collections import OrderedDict
from contextlib import aclosing, asynccontextmanager
import hashlib
import io
import json
import logging
from pathlib import Path
import re
import time
import wave

import aiohttp

from clinic_i18n import LANGUAGE_PROMPT
from local_speech import (
    SAMPLE_RATE,
    SileroStream,
    SpeechUnavailable,
    load_silero,
    normalize_transcript,
)

LOG = logging.getLogger(__name__)
INTERACTIONS_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"
STT_MODEL = "gemini-3.5-transcribe"
GOOGLE_TTS_MODEL = "gemini-3.8-flash-lite-tts"
FALLBACK_TTS_MODEL = "gemini-3.8-flash-tts"
TTS_COOLDOWN_SECONDS = 25.0
KEY_RPM_COOLDOWN_SECONDS = 30.0
KEY_DAILY_COOLDOWN_SECONDS = 600.0
KEY_SERVER_COOLDOWN_SECONDS = 10.0
DEFAULT_VOICE = "Zephyr"
DEFAULT_TTS_STYLES = {
    None: (
        "warm, polite, and concise clinic receptionist answering the phone "
        "with natural, crisp conversational pacing and no drawn-out pauses"
    ),
    "fa": (
        "warm, polite, and concise Iranian clinic receptionist speaking "
        "naturally and crisply on the phone with friendly conversational pacing"
    ),
    "en": (
        "warm, polite, and concise clinic receptionist speaking "
        "naturally and crisply on the phone with friendly conversational pacing"
    ),
}
OUTPUT_RATE = 24000
FIRST_CHUNK_BYTES = OUTPUT_RATE * 2 * 20 // 1000
BROWSER_CHUNK_BYTES = OUTPUT_RATE * 2 * 60 // 1000
CLINIC_VOCABULARY = [
    "فارسی",
    "English",
    "دکتر محمدی",
    "دکتر رضایی",
    "دکتر کریمی",
    "Dr. Mohammadi",
    "Dr. Rezaei",
    "Dr. Karimi",
    "کلینیک سلامت",
    "Salamat Clinic",
    "NOBAT",
    "SLOT",
    "بله تأیید می‌کنم",
    "Yes I confirm",
]


EXON_GREETING_PROMPT = "📞 سلام، به سامانهٔ نوبت‌دهی هوشمند خوش آمدید. چطور می‌توانم کمکتان کنم؟"
LOCAL_GREETING_PROMPT = "📞 سلام، به کلینیک سلامت خوش آمدید. برای کدام پزشک وقت می‌خواهید؟"


def wav_bytes(pcm: bytes, rate: int) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        wav.writeframes(pcm)
    return buffer.getvalue()


def _group_digits(match: re.Match[str]) -> str:
    digits = match[0]
    if len(digits) == 11:
        return f"{digits[:4]} {digits[4:7]} {digits[7:]}"
    return f"{digits[:3]} {digits[3:6]} {digits[6:]}"


def prepare_speech_text(text: str, language: str | None) -> str:
    """Turn UI-formatted clinic replies into natural spoken receptionist prose."""
    is_en = language == "en"
    comma = ", " if is_en else "، "
    cleaned_lines: list[str] = []
    for raw_line in text.splitlines():
        line = re.sub(r"^[^\w]+", "", raw_line.strip()).replace("*", "")
        if not line:
            continue
        line = re.sub(r"\s*\(SLOT-\d+\)", "", line, flags=re.I)
        line = re.sub(
            r"\bNOBAT-(\d+)\b",
            lambda m: f"{'Nobat' if is_en else 'نوبت'} {m[1]}",
            line,
            flags=re.I,
        )
        line = re.sub(
            r"\bSLOT-(\d+)\b",
            lambda m: f"{'slot' if is_en else 'کد'} {m[1]}",
            line,
            flags=re.I,
        )
        if not is_en:
            line = re.sub(r"(ساعت\s+[0-9۰-۹]{1,2})[:.](?:00|۰۰)\b", r"\1", line)
        line = re.sub(r"(?<!\d)\d{10,11}(?!\d)", _group_digits, line)
        line = re.sub(r"\s*\|\s*", comma, line)
        line = re.sub(r"(?<!\d):\s+", comma, line)
        line = re.sub(r":\s*$", ".", line)
        cleaned_lines.append(line)

    if not cleaned_lines:
        return text.strip()
    if language is None:
        return "\n".join(cleaned_lines)

    parts: list[str] = []
    for line in cleaned_lines:
        if line[-1] not in ".!?؟،":
            line += "."
        parts.append(line)
    return " ".join(parts)


class GeminiSpeech:
    """Use one HTTP connection pool for transcription and speech synthesis."""

    def __init__(
        self,
        api_key: str,
        tts_model: str,
        voice: str,
        vad_path: Path,
        *,
        style: str | None = None,
        fallback_api_keys: list[str] | tuple[str, ...] = (),
        cache_dir: Path | None = None,
    ) -> None:
        import numpy as np

        keys: list[str] = []
        for candidate in (api_key, *fallback_api_keys):
            cleaned = candidate.strip()
            if cleaned and cleaned not in keys:
                keys.append(cleaned)
        if not keys:
            raise ValueError("At least one Gemini API key is required.")
        self.api_keys = keys
        self.api_key = keys[0]
        self._key_cooldowns: dict[tuple[str, str, int], float] = {}
        self.tts_model = tts_model
        self.fallback_tts_model = FALLBACK_TTS_MODEL if tts_model == GOOGLE_TTS_MODEL else None
        self.voice = voice
        self.custom_style = style.strip() if style and style.strip() else None
        self.np = np
        self.vad = load_silero(vad_path)
        self.tts_cache: OrderedDict[tuple[str | None, str], bytes] = OrderedDict()
        self._tts_cache_max = 64
        self._inflight_tts: dict[tuple[str | None, str], asyncio.Future[bytes]] = {}
        self._primary_tts_cooldown_until = 0.0
        self._warmup_task: asyncio.Task | None = None
        self.cache_dir = cache_dir if cache_dir is not None else (Path(__file__).resolve().parent / ".tts_cache")
        self.client: aiohttp.ClientSession | None = None

    def new_vad(self) -> SileroStream:
        return SileroStream(self.vad, self.np)

    def _tts_style(self, language: str | None) -> str:
        return self.custom_style or DEFAULT_TTS_STYLES.get(language, DEFAULT_TTS_STYLES["fa"])

    def _cache_path(self, language: str | None, script: str, style: str) -> Path:
        digest = hashlib.sha256(
            f"v3\0{self.voice}\0{style}\0{language or ''}\0{script}".encode("utf-8")
        ).hexdigest()[:24]
        return self.cache_dir / f"{digest}.pcm"

    def _read_disk_cache(self, language: str | None, script: str, style: str) -> bytes | None:
        path = self._cache_path(language, script, style)
        try:
            if path.is_file():
                data = path.read_bytes()
                return data if data and len(data) % 2 == 0 else None
        except OSError:
            return None
        return None

    def _write_disk_cache(self, language: str | None, script: str, style: str, audio: bytes) -> None:
        if not audio or len(audio) > 1_500_000:
            return
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            target = self._cache_path(language, script, style)
            part = target.with_suffix(".part")
            part.write_bytes(audio)
            part.replace(target)
            files = sorted(self.cache_dir.glob("*.pcm"), key=lambda p: p.stat().st_mtime)
            for stale in files[:-self._tts_cache_max]:
                stale.unlink(missing_ok=True)
        except OSError:
            pass

    def _remember_tts(self, cache_key: tuple[str | None, str, str], audio: bytes) -> None:
        if not audio or len(audio) > 1_500_000:
            return
        self.tts_cache[cache_key] = audio
        self.tts_cache.move_to_end(cache_key)
        while len(self.tts_cache) > self._tts_cache_max:
            self.tts_cache.popitem(last=False)

    async def _warm_cache(self) -> None:
        """Load or pre-synthesize the Persian opening prompt in the background."""
        import os

        exon_mode = (
            os.environ.get("EXON_BACKEND_MODE", "auto").strip().lower() not in {"local", "off", "false", "0", "disabled"}
            and bool(os.environ.get("EXON_KNOWLEDGE_URL", "").strip())
        )
        greeting_text = EXON_GREETING_PROMPT if exon_mode else LOCAL_GREETING_PROMPT
        for lang, text in (("fa", greeting_text), (None, LANGUAGE_PROMPT)):
            script = prepare_speech_text(text, lang)
            style = self._tts_style(lang)
            cache_key = (lang, style, script)
            if cache_key in self.tts_cache:
                continue
            disk_audio = self._read_disk_cache(lang, script, style)
            if disk_audio is not None:
                self._remember_tts(cache_key, disk_audio)
                continue
            try:
                async with aclosing(self.speak(text, lang)) as chunks:
                    async for _ in chunks:
                        pass
            except (SpeechUnavailable, asyncio.CancelledError):
                pass

    async def http_context(self, _app):
        timeout = aiohttp.ClientTimeout(total=30, connect=8, sock_read=20)
        connector = aiohttp.TCPConnector(ttl_dns_cache=300, keepalive_timeout=60, limit=8)
        async with aiohttp.ClientSession(timeout=timeout, read_bufsize=2**20, connector=connector) as self.client:
            self._warmup_task = asyncio.create_task(self._warm_cache())
            try:
                yield
            finally:
                if self._warmup_task is not None and not self._warmup_task.done():
                    self._warmup_task.cancel()
                    await asyncio.gather(self._warmup_task, return_exceptions=True)
                self._warmup_task = None
                self.client = None

    @staticmethod
    def _retry_delay(response, attempt: int) -> float:
        raw = response.headers.get("Retry-After", "").strip()
        try:
            delay = float(raw)
        except ValueError:
            delay = 1.0 * (2 ** attempt)
        return min(max(delay, 0.5), 4.0 if raw else 3.0)

    def _ordered_key_indices(self, stage: str, model: str) -> list[int]:
        now = time.monotonic()
        ready = [idx for idx in range(len(self.api_keys)) if self._key_cooldowns.get((stage, model, idx), 0.0) <= now]
        cooled = sorted(
            (idx for idx in range(len(self.api_keys)) if idx not in ready),
            key=lambda idx: self._key_cooldowns.get((stage, model, idx), 0.0),
        )
        return ready + cooled

    @asynccontextmanager
    async def post(self, stage: str, payload: dict, *, retries: int = 1):
        model = str(payload.get("model", ""))
        for attempt in range(retries + 1):
            last_error: SpeechUnavailable | None = None
            should_retry_delay: float | None = None
            all_daily_or_auth = True
            for key_idx in self._ordered_key_indices(stage, model):
                try:
                    async with self.client.post(
                        INTERACTIONS_URL,
                        headers={"x-goog-api-key": self.api_keys[key_idx]},
                        allow_redirects=False,
                        json=payload,
                    ) as response:
                        if response.status == 200:
                            yield response
                            return
                        try:
                            error = (await response.json(content_type=None)).get("error") or {}
                        except (ValueError, AttributeError):
                            error = {}
                        code = error.get("status") if isinstance(error, dict) else None
                        message = error.get("message") if isinstance(error, dict) else None
                        detail = f"HTTP {response.status}"
                        if code == "FAILED_PRECONDITION":
                            detail += " — check your Gemini API account, billing, and supported-region access."
                        elif response.status in (401, 403) or code == "API_KEY_INVALID":
                            detail += " — check GEMINI_API_KEY and Google API access."
                        elif response.status == 429:
                            detail += " — check your Gemini API quota."
                        exc = SpeechUnavailable(stage, detail, status_code=response.status)
                        is_daily = "per day" in str(message or "").lower()
                        is_auth = response.status in (401, 403) or code == "API_KEY_INVALID"
                        if response.status in (429, 503) or is_auth:
                            if is_daily or is_auth:
                                cooldown = KEY_DAILY_COOLDOWN_SECONDS
                            elif response.status == 429:
                                cooldown = KEY_RPM_COOLDOWN_SECONDS
                            else:
                                cooldown = KEY_SERVER_COOLDOWN_SECONDS
                            self._key_cooldowns[(stage, model, key_idx)] = time.monotonic() + cooldown
                            if response.status in (429, 503) and not is_daily:
                                all_daily_or_auth = False
                                should_retry_delay = self._retry_delay(response, attempt)
                            msg_note = f": {str(message)[:160]}" if message else ""
                            LOG.warning(
                                "%s HTTP %d on key #%d (%s)%s",
                                stage, response.status, key_idx + 1, code or "rate_limit", msg_note,
                            )
                            last_error = exc
                            continue
                        if message:
                            LOG.warning("%s API error HTTP %d (%s): %s", stage, response.status, code or "error", str(message)[:200])
                        raise exc
                except SpeechUnavailable:
                    raise
                except TimeoutError:
                    raise SpeechUnavailable(stage, "Gemini request timed out.") from None
                except aiohttp.ClientError:
                    raise SpeechUnavailable(stage, "Could not reach the Gemini API.") from None
                except (ValueError, KeyError, TypeError, AttributeError, wave.Error):
                    raise SpeechUnavailable(stage, "Gemini returned an invalid speech response.") from None

            if attempt < retries and not all_daily_or_auth and should_retry_delay is not None:
                LOG.warning("%s retrying all keys in %.2fs", stage, should_retry_delay)
                await asyncio.sleep(should_retry_delay)
                continue
            assert last_error is not None
            raise last_error

    async def transcribe_turn(self, pcm: bytes, language: str | None) -> str:
        audio = wav_bytes(pcm, SAMPLE_RATE)
        language_code = {"fa": "fa-IR", "en": "en-US"}.get(language)
        request = {
            "model": STT_MODEL,
            "input": [{"type": "audio", "mime_type": "audio/wav", "data": base64.b64encode(audio).decode()}],
            "generation_config": {
                "transcription_config": {
                    "language_codes": [language_code] if language_code else ["fa-IR", "en-US"],
                    "custom_vocabulary": CLINIC_VOCABULARY,
                }
            },
            "store": False,
        }
        async with self.post("STT", request) as response:
            result = await response.json(content_type=None)
            if result.get("error") or result.get("status") in {"failed", "cancelled", "incomplete"}:
                raise SpeechUnavailable("STT", "Gemini could not complete the transcription.")
            text = " ".join(
                part["text"] for step in result.get("steps", []) if step.get("type") == "model_output"
                for part in step.get("content", []) if part.get("type") == "text"
            )
        return normalize_transcript(text)

    async def audio_events(self, text: str, *, style: str, model: str | None = None, retries: int = 1):
        if model is not None:
            candidates = [model]
        elif self.fallback_tts_model:
            if time.monotonic() < self._primary_tts_cooldown_until:
                candidates = [self.fallback_tts_model, self.tts_model]
            else:
                candidates = [self.tts_model, self.fallback_tts_model]
        else:
            candidates = [self.tts_model]

        for idx, candidate in enumerate(candidates):
            request = {
                "model": candidate,
                "input": [
                    {
                        "type": "user_input",
                        "content": [
                            {
                                "type": "text",
                                "text": text,
                                "annotations": [{"type": "speech_metadata", "style": style}],
                            }
                        ],
                    }
                ],
                "response_format": {"type": "audio", "mime_type": "audio/l16", "sample_rate": OUTPUT_RATE},
                "generation_config": {"speech_config": [{"voice": self.voice}]},
                "stream": True,
                "store": False,
            }
            yielded = False
            if len(self.api_keys) > 1:
                per_model_retries = 0 if idx == 0 and len(candidates) > 1 else 1
            else:
                per_model_retries = retries if idx == 0 and len(candidates) > 1 else 2
            try:
                async with self.post("TTS", request, retries=per_model_retries) as response:
                    async for line in response.content:
                        if not line.startswith(b"data:"):
                            continue
                        value = line[5:].strip()
                        if not value or value == b"[DONE]":
                            continue
                        message = json.loads(value)
                        if message.get("error") or message.get("event_type") == "error":
                            raise SpeechUnavailable("TTS", "Gemini could not finish the spoken reply.")
                        if message.get("event_type") == "step.delta":
                            delta = message.get("delta", {})
                            if delta.get("type") == "audio":
                                yielded = True
                                yield self.decode_pcm(delta["data"], delta.get("mime_type"))
                return
            except SpeechUnavailable as exc:
                is_quota_or_load = exc.status_code in (429, 503) or "HTTP 429" in str(exc) or "HTTP 503" in str(exc)
                has_next = idx + 1 < len(candidates)
                if not yielded and is_quota_or_load and has_next:
                    if candidate == self.tts_model:
                        self._primary_tts_cooldown_until = time.monotonic() + TTS_COOLDOWN_SECONDS
                    LOG.warning("TTS model %s hit quota/overload; switching to %s", candidate, candidates[idx + 1])
                    continue
                raise

    @staticmethod
    def decode_pcm(encoded: str, mime_type: str | None) -> bytes:
        audio = base64.b64decode(encoded, validate=True)
        if audio.startswith(b"RIFF"):
            with wave.open(io.BytesIO(audio), "rb") as wav:
                if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (OUTPUT_RATE, 1, 2):
                    raise SpeechUnavailable("TTS", "Gemini returned an unsupported WAV format.")
                return wav.readframes(wav.getnframes())
        if len(audio) % 2 or (mime_type and not mime_type.lower().startswith("audio/l16")):
            raise SpeechUnavailable("TTS", "Gemini returned an unsupported audio format.")
        return audio

    async def speak(self, text: str, language: str | None):
        script = prepare_speech_text(text, language)
        style = self._tts_style(language)
        cache_key = (language, style, script)
        cached_audio = self.tts_cache.get(cache_key)
        if cached_audio is not None:
            self.tts_cache.move_to_end(cache_key)
            yield OUTPUT_RATE, cached_audio
            return
        disk_audio = self._read_disk_cache(language, script, style)
        if disk_audio is not None:
            self._remember_tts(cache_key, disk_audio)
            yield OUTPUT_RATE, disk_audio
            return

        inflight = self._inflight_tts.get(cache_key)
        if inflight is not None:
            try:
                shared_audio = await asyncio.shield(inflight)
            except Exception:
                cached_audio = self.tts_cache.get(cache_key)
                if cached_audio is not None:
                    yield OUTPUT_RATE, cached_audio
                    return
            else:
                yield OUTPUT_RATE, shared_audio
                return

        future: asyncio.Future[bytes] = asyncio.get_running_loop().create_future()
        self._inflight_tts[cache_key] = future
        pending = bytearray()
        cached = bytearray()
        size = 0
        sent_first = False
        try:
            async with aclosing(self.audio_events(script, style=style)) as events:
                async for audio in events:
                    size += len(audio)
                    if size <= 1_500_000:
                        cached.extend(audio)
                    pending.extend(audio)
                    threshold = BROWSER_CHUNK_BYTES if sent_first else FIRST_CHUNK_BYTES
                    if len(pending) >= threshold:
                        yield OUTPUT_RATE, bytes(pending)
                        pending.clear()
                        sent_first = True
            if not size:
                raise SpeechUnavailable("TTS", "Gemini returned no audio for this reply.")
            if pending:
                yield OUTPUT_RATE, bytes(pending)
            full_audio = bytes(cached)
            if 0 < size <= 1_500_000:
                self._remember_tts(cache_key, full_audio)
                self._write_disk_cache(language, script, style, full_audio)
            if not future.done():
                future.set_result(full_audio)
        except BaseException as exc:
            if not future.done():
                future.set_exception(exc)
            raise
        finally:
            if self._inflight_tts.get(cache_key) is future:
                self._inflight_tts.pop(cache_key, None)
