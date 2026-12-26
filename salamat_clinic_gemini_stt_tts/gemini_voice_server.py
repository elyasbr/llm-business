"""Run the bilingual clinic browser app with Gemini STT and streaming TTS over HTTP."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
from pathlib import Path
import re

from aiohttp import web
from dotenv import load_dotenv

from clinic_db import ClinicDatabase, DEFAULT_DB_PATH
from deepfa_live import (
    DEFAULT_LIVE_MODEL,
    DEFAULT_LIVE_URL,
    DEFAULT_LIVE_VOICE,
    DeepFALiveEngine,
)
from gemini_speech import DEFAULT_VOICE, GOOGLE_TTS_MODEL, GeminiSpeech
from local_speech import download_vad
from local_voice_server import create_app
from remote_access import (
    build_ssl_context,
    discover_lan_ips,
    ensure_tls_cert,
    start_cloudflare_tunnel,
    stop_cloudflare_tunnel,
)

ROOT = Path(__file__).resolve().parent


def main() -> None:
    load_dotenv(ROOT / ".env", interpolate=False)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--provider",
        choices=("auto", "deepfa", "google"),
        default=os.environ.get("AI_PROVIDER", "auto").strip().lower() or "auto",
        help="Speech/AI backend provider (auto selects DeepFA when DEEPFA_API_KEY is set).",
    )
    default_host = os.environ.get("DASHBOARD_HOST", "").strip() or "127.0.0.1"
    try:
        default_port = int(os.environ.get("DASHBOARD_PORT", "").strip() or 8080)
    except ValueError:
        default_port = 8080
    parser.add_argument("--host", default=default_host)
    parser.add_argument("--port", default=default_port, type=int)
    try:
        default_https_port = int(os.environ.get("DASHBOARD_HTTPS_PORT", "8443").strip() or 8443)
    except ValueError:
        default_https_port = 8443
    parser.add_argument(
        "--https-port",
        default=default_https_port,
        type=int,
        help="Optional HTTPS port for LAN/other-device mic access (0 disables HTTPS).",
    )
    parser.add_argument("--cert-dir", type=Path, default=ROOT / "certs")
    parser.add_argument(
        "--tunnel",
        action="store_true",
        default=os.environ.get("ENABLE_TUNNEL", "").strip().lower() in {"1", "true", "yes"},
        help="Start a Cloudflare Quick Tunnel so external devices get trusted HTTPS.",
    )
    parser.add_argument("--db-path", type=Path, default=Path(os.environ.get("CLINIC_DB_PATH") or DEFAULT_DB_PATH))
    parser.add_argument("--vad-model", type=Path, default=ROOT / "models" / "silero_vad.onnx")
    parser.add_argument("--prepare-vad", action="store_true", help="Download the local speech detector and exit.")
    parser.add_argument("--end-silence-ms", type=int, default=600, help="Pause before sending a speech turn to AI.")
    parser.add_argument("--barge-ms", type=int, default=416, help="Sustained speech required to interrupt playback.")
    parser.add_argument("--noise-floor", type=float, default=0.004, help="Minimum normalized microphone RMS.")
    args = parser.parse_args()
    if args.prepare_vad:
        try:
            download_vad(args.vad_model)
        except OSError as exc:
            parser.exit(1, f"Could not prepare the Silero model: {exc}\n")
        print(f"Speech detector ready at {args.vad_model}")
        return
    if not (256 <= args.end_silence_ms <= 2000 and 160 <= args.barge_ms <= 2000 and 0 <= args.noise_floor <= 0.1):
        parser.error("Use 256–2000 ms end silence, 160–2000 ms barge gate, and a noise floor of 0–0.1.")

    deepfa_key = os.environ.get("DEEPFA_API_KEY", "").strip()
    provider = "deepfa" if (args.provider == "deepfa" or (args.provider == "auto" and deepfa_key)) else "google"

    if provider == "deepfa":
        if not deepfa_key:
            parser.error("Set DEEPFA_API_KEY in .env or the environment.")
        fallback_keys = [
            k.strip()
            for k in re.split(r"[\s,;]+", os.environ.get("DEEPFA_FALLBACK_API_KEYS", ""))
            if k.strip()
        ]
        live_model = os.environ.get("DEEPFA_LIVE_MODEL", "").strip() or DEFAULT_LIVE_MODEL
        voice = os.environ.get("DEEPFA_LIVE_VOICE", "").strip() or DEFAULT_LIVE_VOICE
        live_url = os.environ.get("DEEPFA_LIVE_URL", "").strip() or DEFAULT_LIVE_URL
        try:
            engine = DeepFALiveEngine(
                deepfa_key,
                live_url=live_url,
                model=live_model,
                voice=voice,
                vad_path=args.vad_model,
                fallback_api_keys=fallback_keys,
            )
        except (ImportError, FileNotFoundError, ValueError) as exc:
            parser.exit(1, f"{exc}\n")
        label = f"DeepFA Gemini Live · {live_model}"
        engine_type = "deepfa-live"
        banner = (
            f"{label} · {engine.voice} "
            f"({len(engine.api_keys)} API key{'s' if len(engine.api_keys) != 1 else ''})"
        )
    else:
        api_key = os.environ.get("GEMINI_API_KEY", "").strip() or os.environ.get("GOOGLE_API_KEY", "").strip()
        if not api_key:
            parser.error("Set GEMINI_API_KEY or DEEPFA_API_KEY in .env or the environment.")
        fallback_keys = [
            k.strip()
            for k in re.split(r"[\s,;]+", os.environ.get("GEMINI_FALLBACK_API_KEYS", ""))
            if k.strip()
        ]
        model = os.environ.get("GEMINI_TTS_MODEL", "").strip() or GOOGLE_TTS_MODEL
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", model):
            parser.error("GEMINI_TTS_MODEL must be a Gemini model ID without the models/ prefix.")
        voice = os.environ.get("GEMINI_TTS_VOICE", "").strip() or DEFAULT_VOICE
        style = os.environ.get("GEMINI_TTS_STYLE", "").strip() or None
        try:
            engine = GeminiSpeech(
                api_key, model, voice, args.vad_model, style=style, fallback_api_keys=fallback_keys,
            )
        except (ImportError, FileNotFoundError, ValueError) as exc:
            parser.exit(1, f"{exc}\n")
        label = "Gemini STT/TTS · Google"
        engine_type = "gemini-speech"
        banner = f"{label} · {model} · {voice} ({len(engine.api_keys)} API key{'s' if len(engine.api_keys) != 1 else ''})"

    app = create_app(
        ClinicDatabase(args.db_path), engine, model=label, engine_type=engine_type,
        barge_ms=args.barge_ms, noise_floor=args.noise_floor, end_silence_ms=args.end_silence_ms,
    )
    app.cleanup_ctx.append(engine.http_context)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    print(banner, flush=True)

    async def _serve() -> None:
        lan_ips = discover_lan_ips()
        remote_urls = {
            "lan_https": [f"https://{ip}:{args.https_port}/customer" for ip in lan_ips] if args.https_port > 0 else [],
            "lan_http": [f"http://{ip}:{args.port}/customer" for ip in lan_ips],
            "public_customer_url": "",
            "tunnel_status": "starting" if args.tunnel else "disabled",
        }
        app["clinic_metrics"]["remote_urls"] = remote_urls

        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        tunnel_handle = None
        try:
            await web.TCPSite(runner, args.host, args.port).start()
            print(f"Dashboard: http://127.0.0.1:{args.port}/", flush=True)
            print(f"Customer (local): http://127.0.0.1:{args.port}/customer", flush=True)

            if args.https_port > 0:
                try:
                    cert_path, key_path = ensure_tls_cert(args.cert_dir, lan_ips)
                    ssl_ctx = build_ssl_context(cert_path, key_path)
                    await web.TCPSite(runner, args.host, args.https_port, ssl_context=ssl_ctx).start()
                    for url in remote_urls["lan_https"]:
                        print(f"Customer (LAN HTTPS): {url}", flush=True)
                except Exception as exc:
                    remote_urls["lan_https"] = []
                    logging.warning("HTTPS listener unavailable: %s", exc)

            if args.tunnel:
                def _on_tunnel_url(url: str) -> None:
                    remote_urls["public_customer_url"] = f"{url}/customer"
                    remote_urls["tunnel_status"] = "ready"
                    print(f"Public Customer URL: {url}/customer", flush=True)

                def _on_tunnel_err(err: str) -> None:
                    remote_urls["tunnel_status"] = "error"
                    logging.warning("Cloudflare tunnel unavailable: %s", err)

                tunnel_handle = await start_cloudflare_tunnel(args.port, _on_tunnel_url, _on_tunnel_err)

            await asyncio.Event().wait()
        finally:
            await stop_cloudflare_tunnel(tunnel_handle)
            await runner.cleanup()

    try:
        asyncio.run(_serve())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
