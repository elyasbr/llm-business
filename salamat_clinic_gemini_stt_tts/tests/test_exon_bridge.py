"""End-to-end tests for the Salamat <-> Exon (llm-business) bridge and voice readiness fixes."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

_LOCAL_OPENER = build_opener(ProxyHandler({}))

SALAMAT_DIR = Path(__file__).resolve().parents[1]
WORKSPACE_DIR = SALAMAT_DIR.parent
KNOWLEDGE_DIR = WORKSPACE_DIR / "llm-business"

if str(SALAMAT_DIR) not in sys.path:
    sys.path.insert(0, str(SALAMAT_DIR))

from clinic_ai import ClinicAIEngine
from clinic_db import ClinicDatabase, ReceptionistCallAgent
from deepfa_live import DeepFALiveEngine
from exon_bridge import ExonBridgeClient
from gemini_speech import GeminiSpeech
from local_voice_server import LocalCall, create_app
from web_dashboard import create_dashboard_server


class _FakeWS:
    pass


def _noop_api(_path, _payload):
    raise AssertionError("api should not be called during unit construction")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _knowledge_python() -> str:
    venv_py = KNOWLEDGE_DIR / ".venv" / "Scripts" / "python.exe"
    return str(venv_py) if venv_py.is_file() else sys.executable


class ExonBridgeIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp_path = Path(self._tmp.name)
        self.port = _free_port()
        self.patient_key = "test-patient-key"

        env = os.environ.copy()
        env.update({
            "PYTHONUTF8": "1",
            "HF_HUB_OFFLINE": "1",
            "CLINIC_CHROMA_PATH": str(self.tmp_path / "knowledge.chroma"),
            "CLINIC_RESERVATION_DB": str(self.tmp_path / "reservations.sqlite3"),
            "CLINIC_RESERVATION_SCHEDULE": str(KNOWLEDGE_DIR / "examples" / "appointment-slots.example.json"),
            "CLINIC_PATIENT_DB": str(self.tmp_path / "patients.sqlite3"),
            "CLINIC_PATIENT_API_KEY": self.patient_key,
            "CLINIC_API_KEY": "",
            "CLINIC_DEMO_SEED": "",
        })
        self._proc = subprocess.Popen(
            [_knowledge_python(), "knowledge_server.py", "--host", "127.0.0.1", "--port", str(self.port)],
            cwd=str(KNOWLEDGE_DIR),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.exon_url = f"http://127.0.0.1:{self.port}"
        self.bridge = ExonBridgeClient(
            self.exon_url,
            business_id="business-1001",
            patient_api_key=self.patient_key,
        )

        # Wait until /readyz responds (200 or 503) and background model prep settles
        deadline = time.monotonic() + 20.0
        settled = False
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                out = self._proc.stdout.read() if self._proc.stdout else ""
                raise RuntimeError(f"knowledge_server.py exited early ({self._proc.returncode}):\n{out}")
            h = self.bridge.health_check(force=True)
            if h["reachable"] and h["status"] != "MODEL_LOADING":
                settled = True
                break
            time.sleep(0.25)
        if not settled:
            raise RuntimeError("Timed out waiting for knowledge_server.py /readyz")

        self.db = ClinicDatabase(self.tmp_path / "clinic.db", exon_bridge=self.bridge)

    def tearDown(self) -> None:
        if self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=3)
        if self._proc.stdout:
            self._proc.stdout.close()
        self._tmp.cleanup()

    def test_readyz_reports_model_unavailable_and_ready_mock(self) -> None:
        h1 = self.bridge.health_check(force=True)
        self.assertTrue(h1["configured"])
        self.assertTrue(h1["reachable"])
        self.assertFalse(h1["model_ready"])
        self.assertEqual(h1["status"], "MODEL_UNAVAILABLE")

        class _ReadyHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                body = json.dumps({"status": "READY"}).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        mock_srv = ThreadingHTTPServer(("127.0.0.1", 0), _ReadyHandler)
        t = threading.Thread(target=mock_srv.serve_forever, daemon=True)
        t.start()
        try:
            mock_bridge = ExonBridgeClient(f"http://127.0.0.1:{mock_srv.server_address[1]}")
            h2 = mock_bridge.health_check(force=True)
            self.assertTrue(h2["reachable"])
            self.assertTrue(h2["model_ready"])
            self.assertEqual(h2["status"], "READY")
        finally:
            mock_srv.shutdown()
            mock_srv.server_close()
            t.join(timeout=3)

    def test_multiturn_booking_and_reschedule_flow_against_live_exon_server(self) -> None:
        agent = ReceptionistCallAgent(self.db, caller_id="09129998877")
        greeting = agent.start_call()
        self.assertIn("خوش آمدید", greeting)

        r1 = agent.handle_user_turn("چه پزشک‌هایی دارید؟")
        self.assertIn("دکتر علی محمدی", r1)
        self.assertIn("دکتر سارا احمدی", r1)
        self.assertIsNotNone(agent.exon_session_id)

        r2 = agent.handle_user_turn("دکتر محمدی")
        self.assertTrue(agent.awaiting_confirmation)
        self.assertIn("ثبت کنم", r2)

        r3 = agent.handle_user_turn("بله")
        self.assertIn("کد پیگیری:", r3)
        self.assertFalse(agent.awaiting_confirmation)
        first_booking_id = agent.exon_last_booking_id
        self.assertIsNotNone(first_booking_id)
        self.assertRegex(first_booking_id, r"^[a-f0-9]{32}$")

        r4 = agent.handle_user_turn("نوبت منو اشتباهی ثبت کردی")
        self.assertIn("چه روز یا ساعتی", r4)
        self.assertTrue(agent.exon_reschedule_active)

        r5 = agent.handle_user_turn("2030-01-04 09:00")
        self.assertTrue(agent.awaiting_confirmation)
        self.assertIn("عوض کنم", r5)

        r6 = agent.handle_user_turn("بله")
        self.assertIn("وقتتون عوض شد", r6)
        self.assertIn("کد پیگیری:", r6)
        self.assertFalse(agent.awaiting_confirmation)

    def test_patient_registration_and_lookup_in_exon(self) -> None:
        res = self.db.execute_tool(
            "exon_register_patient",
            {
                "full_name": "الهام رودکی",
                "national_id": "0012345679",
                "mobile": "09123456789",
            },
            "09123456789",
        )
        self.assertTrue(res["ok"])
        pid = res["patient_id"]
        self.assertTrue(pid)

        fetched = self.bridge.get_patient(pid)
        self.assertTrue(fetched["ok"])
        self.assertEqual(fetched["patient"]["full_name"], "الهام رودکی")
        self.assertEqual(fetched["patient"]["mobile"], "+989123456789")

    def test_knowledge_query_ready_and_unavailable_fallback(self) -> None:
        r_unavail = self.bridge.query_knowledge("قیمت ویزیت دکتر محمدی چقدره؟")
        self.assertFalse(r_unavail["ok"])
        self.assertEqual(r_unavail["status"], "MODEL_UNAVAILABLE")

        r_fallback = self.bridge.query_knowledge("دکتر محمدی")
        self.assertTrue(r_fallback["ok"])
        self.assertTrue(r_fallback["awaiting_confirmation"])

        class _QueryReadyHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or 0)
                _ = self.rfile.read(length)
                payload = {
                    "action": "TEXT",
                    "message": "ویزیت متخصص قلب نزد دکتر علی محمدی، ۳٬۵۰۰٬۰۰۰ ریال - ۱۱۰ دلار. طرف‌های قرارداد سازمان تأمین اجتماعی",
                }
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        mock_srv = ThreadingHTTPServer(("127.0.0.1", 0), _QueryReadyHandler)
        t = threading.Thread(target=mock_srv.serve_forever, daemon=True)
        t.start()
        try:
            mock_bridge = ExonBridgeClient(f"http://127.0.0.1:{mock_srv.server_address[1]}")
            r_ready = mock_bridge.query_knowledge("قیمت ویزیت دکتر محمدی چقدره؟")
            self.assertTrue(r_ready["ok"])
            self.assertTrue(r_ready["model_ready"])
            self.assertIn("دکتر علی محمدی", r_ready["message"])
            self.assertIn("تأمین اجتماعی", r_ready["message"])
        finally:
            mock_srv.shutdown()
            mock_srv.server_close()
            t.join(timeout=3)

    def test_clinic_ai_engine_uses_exon_tools_and_propagates_session(self) -> None:
        turn_calls: list[dict] = []

        def fake_deepfa(_api_key: str, payload: dict):
            turn_calls.append(payload)
            msgs = payload["messages"]
            if len(msgs) == 2:
                return 200, {
                    "choices": [{
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [{
                                "id": "tc-1",
                                "type": "function",
                                "function": {
                                    "name": "exon_reservation_turn",
                                    "arguments": json.dumps({"message": "دکتر محمدی"}, ensure_ascii=False),
                                },
                            }],
                        }
                    }]
                }
            return 200, {
                "choices": [{
                    "message": {
                        "role": "assistant",
                        "content": "برای دکتر محمدی وقت خالی هست؛ ثبت کنم؟",
                    }
                }]
            }

        engine = ClinicAIEngine(deepfa_api_keys=["fake-key"], deepfa_transport=fake_deepfa)
        try:
            agent = ReceptionistCallAgent(self.db, caller_id="09129998877", ai_engine=engine)
            reply = agent.handle_user_turn("برای دکتر محمدی وقت می‌خواهم")
            self.assertIn("ثبت کنم", reply)
            self.assertIsNotNone(agent.exon_session_id)
            self.assertTrue(agent.awaiting_confirmation)
            tool_names = {t["function"]["name"] for t in turn_calls[0]["tools"]}
            self.assertIn("exon_reservation_turn", tool_names)
            self.assertNotIn("search_doctors", tool_names)
        finally:
            engine.close()

    def test_web_dashboard_auth_and_exon_health_exposure(self) -> None:
        with patch.dict(os.environ, {"CLINIC_API_KEY": "secret-clinic-key"}):
            dash_server, port = create_dashboard_server(self.db, host="127.0.0.1", port=0, quiet=True)
            t = threading.Thread(target=dash_server.serve_forever, daemon=True)
            t.start()
            try:
                with _LOCAL_OPENER.open(f"http://127.0.0.1:{port}/api/v1/health", timeout=5) as resp:
                    health = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(health["exon_bridge"]["reachable"])

                # Spoofing Origin == Host must NOT bypass CLINIC_API_KEY
                spoof_req = Request(
                    f"http://127.0.0.1:{port}/api/v1/doctors",
                    headers={"Origin": f"http://127.0.0.1:{port}"},
                )
                with self.assertRaises(HTTPError) as ctx:
                    _LOCAL_OPENER.open(spoof_req, timeout=5)
                self.assertEqual(ctx.exception.code, 401)

                auth_req = Request(
                    f"http://127.0.0.1:{port}/api/v1/doctors",
                    headers={"X-API-Key": "secret-clinic-key"},
                )
                with _LOCAL_OPENER.open(auth_req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
            finally:
                dash_server.shutdown()
                dash_server.server_close()
                t.join(timeout=3)

    def test_voice_readiness_and_local_call_defaults(self) -> None:
        vad_path = SALAMAT_DIR / "models" / "silero_vad.onnx"
        self.assertTrue(vad_path.is_file())

        deepfa_engine = DeepFALiveEngine("dummy-deepfa-key", vad_path=vad_path)
        gemini_engine = GeminiSpeech("dummy-gemini-key", "gemini-3.8-flash-lite-tts", "Zephyr", vad_path)

        local_call = LocalCall(
            _FakeWS(),
            gemini_engine,
            _noop_api,
            {},
            barge_ms=416,
            noise_floor=0.004,
            end_silence_ms=600,
        )
        self.assertEqual(local_call.language, "fa")

        app = create_app(self.db, deepfa_engine, engine_type="deepfa-live")
        self.assertIsNotNone(app)


if __name__ == "__main__":
    unittest.main()
