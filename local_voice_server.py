"""Serve the clinic dashboard and a fully local browser microphone session."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import aclosing
from pathlib import Path
import json
import logging
import re
import struct
import time
from urllib.parse import urlsplit

from aiohttp import ClientSession, ClientTimeout, WSMsgType, web

from clinic_db import ClinicDatabase, DEFAULT_DB_PATH
from clinic_i18n import LANGUAGE_PROMPT, tr
from local_speech import (
    FRAME_BYTES, SAMPLE_RATE, LocalSpeech, SpeechUnavailable, Turn, TurnDetector,
    download_models, voice_confirmation,
)
from web_dashboard import SWAGGER_ASSETS, start_dashboard_server

ROOT = Path(__file__).resolve().parent
CALL_ID = re.compile(r"[0-9a-f]{32}")
LOG = logging.getLogger(__name__)
GET_ROUTES = {
    "/",
    "/customer",
    "/customer/",
    "/assets/dashboard.css",
    "/assets/dashboard.js",
    "/assets/customer.css",
    "/assets/customer.js",
    "/api/state",
    "/api/customer/state",
}
POST_ROUTES = {"/api/chat", "/api/call_reset", "/api/reset", "/api/simulate_booking"}


def same_origin(request: web.Request) -> bool:
    try:
        origin = urlsplit(request.headers.get("Origin", ""))
        if origin.scheme not in {"http", "https"}:
            return False
        allowed_hosts = {request.host.lower()}
        fwd_host = (request.headers.get("X-Forwarded-Host") or "").split(",", 1)[0].strip().lower()
        if fwd_host:
            allowed_hosts.add(fwd_host)
        return origin.netloc.lower() in allowed_hosts
    except ValueError:
        return False


class LocalCall:
    def __init__(
        self,
        ws,
        engine,
        api,
        metrics,
        *,
        barge_ms: int,
        noise_floor: float,
        end_silence_ms: int,
        allow_freeform_confirmation: bool = False,
    ) -> None:
        self.ws, self.engine, self.api, self.metrics = ws, engine, api, metrics
        self.vad = engine.new_vad()
        self.detector = TurnDetector(barge_ms=barge_ms, noise_floor=noise_floor, end_silence_ms=end_silence_ms)
        self.allow_freeform_confirmation = allow_freeform_confirmation
        self.language = None
        self.awaiting_confirmation = False
        self.audio_id = 0
        self.playback = False
        self.playback_deadline = 0.0
        self.speech_job: asyncio.Task | None = None
        self.thinking = False
        self.closed = False
        self.jobs: set[asyncio.Task] = set()

    def start_job(self, coroutine) -> None:
        task = asyncio.create_task(self.run_job(coroutine))
        self.jobs.add(task)
        task.add_done_callback(self.jobs.discard)

    async def run_job(self, coroutine) -> None:
        try:
            await coroutine
        except Exception as exc:
            LOG.error("Speech turn failed (%s).", type(exc).__name__)
            if not self.closed:
                await self.ws.close(code=1011, message=b"speech error")

    async def phase(self, status: str) -> None:
        await self.ws.send_json({"type": "phase", "status": status})

    async def speech_error(self, error: SpeechUnavailable) -> None:
        LOG.warning("%s unavailable: %s", error.stage, error)
        await self.ws.send_json({"type": "speech_error", "stage": error.stage, "detail": str(error)})

    async def say(self, text: str, turn_started: float | None = None) -> None:
        self.audio_id += 1
        audio_id = self.audio_id
        self.playback = True
        self.playback_deadline = time.monotonic() + 90
        self.speech_job = asyncio.current_task()
        await self.phase("generating")
        seconds = 0.0
        tts_started = time.monotonic()
        try:
            async with aclosing(self.engine.speak(text, self.language)) as chunks:
                async for rate, pcm in chunks:
                    if self.closed or self.audio_id != audio_id:
                        return
                    if not pcm:
                        continue
                    if not seconds:
                        if turn_started is not None:
                            now = time.monotonic()
                            self.metrics["last_response_ms"] = round((now - turn_started) * 1000)
                            LOG.info(
                                "Voice turn: STT %d ms, TTS first audio %d ms, end of turn to audio %d ms",
                                self.metrics["last_stt_ms"], round((now - tts_started) * 1000),
                                self.metrics["last_response_ms"],
                            )
                        await self.phase("speaking")
                    seconds += len(pcm) / (rate * 2)
                    self.metrics["output_audio_seconds"] += len(pcm) / (rate * 2)
                    await self.ws.send_bytes(struct.pack("<II", audio_id, rate) + pcm)
        except SpeechUnavailable as exc:
            if not self.closed and self.audio_id == audio_id:
                await self.speech_error(exc)
        if not self.closed and self.audio_id == audio_id:
            self.playback_deadline = time.monotonic() + seconds + 1.0
            await self.ws.send_json({"type": "speech_end", "id": audio_id})
            if not seconds:
                await self.finished_playback(audio_id)

    async def finished_playback(self, audio_id: int) -> None:
        if self.playback and audio_id == self.audio_id:
            self.playback = False
            await self.phase("listening")

    async def interrupt(self) -> None:
        self.audio_id += 1
        self.playback = False
        if self.speech_job is not None:
            self.speech_job.cancel()
            self.speech_job = None
        await self.ws.send_json({"type": "stop_audio"})
        await self.phase("listening")

    def retry_prompt(self, *, confirmation: bool = False) -> str:
        if self.language is None:
            return LANGUAGE_PROMPT
        if confirmation:
            return tr(
                self.language,
                "ببخشید متوجه نشدم، «بله، تأیید می‌کنم» یا «خیر»؟",
                "Sorry, didn't catch that — yes, I confirm, or no?",
            )
        return tr(
            self.language,
            "ببخشید، صداتون واضح نبود. دوباره می‌فرمایید؟",
            "Sorry, I didn't catch that. Could you repeat?",
        )

    async def respond(self, turn: Turn) -> None:
        started = time.monotonic()
        try:
            text = "" if turn.truncated else await self.engine.transcribe_turn(turn.pcm, self.language)
            self.metrics["last_stt_ms"] = round((time.monotonic() - started) * 1000)
            if self.closed:
                return
            if self.awaiting_confirmation:
                # Speech captured during a readback can contain the receptionist's own words.
                if turn.during_playback:
                    text = None
                elif not self.allow_freeform_confirmation:
                    text = voice_confirmation(text, self.language)
            if not text:
                reply = self.retry_prompt(confirmation=self.awaiting_confirmation)
            else:
                data = await self.api("/api/chat", {"message": text})
                self.language = data["call_language"]
                self.awaiting_confirmation = bool(data.get("awaiting_confirmation"))
                self.metrics["voice_language"] = self.language
                reply = data["reply"]
                if not self.closed:
                    await self.ws.send_json({"type": "call", "data": data})
        except SpeechUnavailable as exc:
            if not self.closed:
                await self.speech_error(exc)
                await self.phase("listening")
            return
        finally:
            self.thinking = False

        if not self.closed:
            await self.say(reply, turn_started=started)

    async def consume(self, pcm: bytes) -> None:
        self.metrics["input_audio_seconds"] += FRAME_BYTES / (2 * SAMPLE_RATE)
        probability, rms = self.vad(pcm)
        if self.thinking:
            return
        if self.playback and time.monotonic() > self.playback_deadline:
            await self.finished_playback(self.audio_id)
        onset, turn = self.detector.push(pcm, probability, rms, self.playback)
        if onset and self.playback:
            await self.interrupt()
        if turn is not None:
            self.thinking = True
            await self.ws.send_json({"type": "speech_captured"})
            await self.phase("thinking")
            self.start_job(self.respond(turn))

    async def run(self, caller_id: str) -> None:
        data = await self.api("/api/call_reset", {"caller_id": caller_id})
        await self.ws.send_json({"type": "call", "data": data})
        await self.ws.send_json({"type": "ready"})
        self.start_job(self.say(data["greeting"]))

        async for message in self.ws:
            if message.type is WSMsgType.BINARY:
                if len(message.data) != FRAME_BYTES:
                    await self.ws.close(code=1003, message=b"expected 512 PCM16 samples")
                    break
                await self.consume(message.data)
            elif message.type is WSMsgType.TEXT:
                try:
                    data = json.loads(message.data)
                    if isinstance(data, dict) and data.get("type") == "played":
                        await self.finished_playback(int(data["id"]))
                    elif isinstance(data, dict) and data.get("type") == "commit" and not self.thinking:
                        turn = self.detector.force_commit()
                        if turn is not None:
                            self.thinking = True
                            await self.ws.send_json({"type": "speech_captured"})
                            await self.phase("thinking")
                            self.start_job(self.respond(turn))
                except (ValueError, KeyError, TypeError, OverflowError):
                    await self.ws.close(code=1003, message=b"invalid playback message")
                    break

    async def close(self) -> None:
        self.closed = True
        self.audio_id += 1
        if self.jobs:
            for job in self.jobs:
                job.cancel()
            await asyncio.gather(*self.jobs, return_exceptions=True)


def create_app(
    database: ClinicDatabase, engine, *, barge_ms: int = 416, noise_floor: float = 0.004,
    end_silence_ms: int = 544, model: str = "Faster-Whisper · Piper", engine_type: str = "local-voice",
) -> web.Application:
    """Run the existing API on a private loopback port behind the voice server."""
    app = web.Application(client_max_size=64 * 1024)
    metrics = {"status": "STANDALONE", "model": model, "engine": engine_type}
    app["clinic_metrics"] = metrics
    active = False
    upstream = None
    client = None

    async def manage_backend(_app):
        nonlocal upstream, client
        server, _, thread = start_dashboard_server(database, lambda: dict(metrics), port=0)
        upstream = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            async with ClientSession(timeout=ClientTimeout(total=25)) as client:
                yield
        finally:
            await asyncio.to_thread(server.shutdown)
            server.server_close()
            await asyncio.to_thread(thread.join)

    async def proxy(request):
        is_v1 = request.path == "/api/v1" or request.path.startswith("/api/v1/")
        if not is_v1 and request.method in {"POST", "PUT", "PATCH", "DELETE"} and request.headers.get("Origin") and not same_origin(request):
            raise web.HTTPForbidden()
        headers = {key: request.headers[key] for key in (
            "X-Clinic-Call-ID", "X-Clinic-Language", "X-Clinic-Source", "Content-Type", "Authorization", "X-API-Key", "Origin",
        ) if key in request.headers}
        target_path = request.rel_url.path_qs
        body = await request.read() if request.method in {"POST", "PUT", "PATCH"} else None
        needs_embedding = request.path.startswith("/api/v1/knowledge/") and request.method in {"POST", "PUT"}
        timeout = ClientTimeout(total=120) if needs_embedding else client.timeout
        async with client.request(request.method, upstream + target_path, headers=headers, data=body, timeout=timeout) as result:
            response_headers = {key: result.headers[key] for key in (
                "Content-Type",
                "Cache-Control",
                "X-Content-Type-Options",
                "Access-Control-Allow-Origin",
                "Access-Control-Allow-Methods",
                "Access-Control-Allow-Headers",
                "Allow",
            ) if key in result.headers}
            return web.Response(status=result.status, body=await result.read(), headers=response_headers)

    async def socket(request):
        nonlocal active
        if not same_origin(request):
            raise web.HTTPForbidden()
        if active:
            raise web.HTTPServiceUnavailable(text="One voice call is already active.")
        active = True
        ws = web.WebSocketResponse(heartbeat=20, receive_timeout=35, max_msg_size=4096)
        call = None
        try:
            await ws.prepare(request)
            try:
                start = await asyncio.wait_for(ws.receive_json(), timeout=8)
                if not isinstance(start, dict):
                    raise ValueError
                call_id = start.get("call_id")
                if not isinstance(call_id, str) or not CALL_ID.fullmatch(call_id):
                    raise ValueError
            except (ValueError, TypeError, asyncio.TimeoutError):
                await ws.close(code=1003, message=b"invalid call setup")
                return ws
            raw_caller = "".join(
                ch for ch in str(start.get("caller_id") or "").translate(
                    str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
                )
                if ch.isdigit()
            )
            if 7 <= len(raw_caller) <= 15:
                caller = raw_caller
            else:
                caller = "09121112233" if start.get("returning") is True else "09129998877"
            source = "customer" if start.get("source") == "customer" else "dashboard"
            headers = {"X-Clinic-Call-ID": call_id, "X-Clinic-Source": source}

            async def api(path, payload):
                async with client.post(upstream + path, headers=headers, json=payload) as result:
                    result.raise_for_status()
                    return await result.json()

            metrics.update(status="CONNECTED", caller_id=caller, source=source, voice_language="fa",
                           input_audio_seconds=0.0, output_audio_seconds=0.0, last_stt_ms=0, last_response_ms=None)
            if getattr(engine, "is_realtime", False):
                call = engine.create_call(
                    ws,
                    api,
                    database,
                    metrics,
                    barge_ms=barge_ms,
                    noise_floor=noise_floor,
                    end_silence_ms=end_silence_ms,
                )
            else:
                call = LocalCall(
                    ws,
                    engine,
                    api,
                    metrics,
                    barge_ms=barge_ms,
                    noise_floor=noise_floor,
                    end_silence_ms=end_silence_ms,
                    allow_freeform_confirmation=(engine_type in {"gemini-speech", "deepfa-speech"}),
                )
            await call.run(caller)
        except (ConnectionError, asyncio.TimeoutError):
            pass
        finally:
            if call is not None:
                await call.close()
                metrics["status"] = "DISCONNECTED"
            active = False
        return ws

    async def capabilities(_request):
        return web.json_response({"local_voice": True, "engine": engine_type})

    async def asset(request):
        filename = "local_voice.js" if request.path.endswith("/local-voice.js") else "pcm_worklet.js"
        return web.FileResponse(ROOT / "dashboard" / filename, headers={"Content-Type": "text/javascript"})

    app.cleanup_ctx.append(manage_backend)
    app.router.add_get("/api/voice-capabilities", capabilities)
    app.router.add_get("/api/local-voice", socket)
    app.router.add_get("/assets/local-voice.js", asset)
    app.router.add_get("/assets/pcm-worklet.js", asset)
    app.router.add_route("*", "/api/v1", proxy)
    app.router.add_route("*", "/api/v1/{tail:.*}", proxy)
    for path in sorted(GET_ROUTES | SWAGGER_ASSETS.keys() | {"/docs/", "/docs/assistant/", "/docs/knowledge/"}):
        app.router.add_get(path, proxy)
    for path in sorted(POST_ROUTES):
        app.router.add_post(path, proxy)
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--models-dir", type=Path, default=ROOT / "models")
    parser.add_argument("--prepare-models", action="store_true", help="Download model assets and exit.")
    parser.add_argument("--whisper-size", choices=("base", "small", "medium"), default="small")
    parser.add_argument("--device", choices=("cpu", "cuda"), default="cpu")
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--barge-ms", type=int, default=416)
    parser.add_argument("--noise-floor", type=float, default=0.004)
    parser.add_argument("--fa-voice", type=Path, help="Override the Persian Piper .onnx file.")
    parser.add_argument("--en-voice", type=Path, help="Override the English Piper .onnx file.")
    args = parser.parse_args()
    if args.threads < 1 or not 160 <= args.barge_ms <= 2000 or not 0 <= args.noise_floor <= 0.1:
        parser.error("Use at least 1 thread, a barge gate from 160 to 2000 ms and a noise floor from 0 to 0.1.")
    if args.prepare_models:
        download_models(args.models_dir, args.whisper_size)
        return
    try:
        engine = LocalSpeech(args.models_dir, args.device, args.threads, fa_voice=args.fa_voice, en_voice=args.en_voice)
    except ImportError as exc:
        parser.exit(1, f"{exc}. Install requirements-local.txt.\n")
    except (FileNotFoundError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    app = create_app(ClinicDatabase(args.db_path), engine, barge_ms=args.barge_ms, noise_floor=args.noise_floor)
    web.run_app(app, host=args.host, port=args.port, access_log=None)


if __name__ == "__main__":
    main()
