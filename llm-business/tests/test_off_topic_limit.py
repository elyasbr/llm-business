import json
import tempfile
import unittest
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import Mock

from bson import ObjectId

from knowledge_server import KnowledgeServer
from knowledge_store import KnowledgeStore
from knowledge_text import is_off_topic_query
from reservation_flow import ReservationFlow


class ConversationRecorder:
    def __init__(self):
        self.responses = []
        self._chat_ids = {}

    def start_turn(self, chat_id, request):
        turn_id = ObjectId()
        self._chat_ids[turn_id] = chat_id
        return turn_id

    def close_state(self, chat_id):
        return None

    def finish_turn(self, turn_id, status, response, **context):
        self.responses.append((self._chat_ids[turn_id], status, response))


class ChatLimitServer(KnowledgeServer):
    def _prepare_model(self):
        self.model_status = "MODEL_UNAVAILABLE"


class ChatLimitTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.reservation = ReservationFlow(root / "reservations.sqlite3", None)
        self.recorder = ConversationRecorder()
        self.server = ChatLimitServer(
            ("127.0.0.1", 0), KnowledgeStore(root / "knowledge.chroma"), "", self.reservation,
            conversations=self.recorder, active_chroma=Mock(),
        )
        self.addCleanup(self.server.server_close)
        thread = Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.shutdown)

    def post(self, text, chat_id=None):
        payload = {"query": text}
        if chat_id is not None:
            payload["chat-id"] = chat_id
        url = f"http://127.0.0.1:{self.server.server_port}/api/v1/knowledge/query"
        request = Request(url, method="POST", headers={"Content-Type": "application/json"},
                          data=json.dumps(payload).encode())
        try:
            response = urlopen(request, timeout=5)
        except HTTPError as error:
            response = error
        with response:
            return response.status, json.load(response)

    def test_warns_twice_then_restricts_only_that_chat(self):
        status, first = self.post("نتیجه فوتبال چی شد؟")
        self.assertEqual((status, first["status"], first["remaining_attempts"]), (422, "OFF_TOPIC_QUERY", 2))
        self.assertTrue(first["message"].startswith("سلام، فکر کنم اشتباه گرفتید. اینجا کلینیک سلامته."))
        chat_id = first["chat-id"]
        self.assertEqual(self.post("سلام", chat_id)[0], 200)

        status, warning = self.post("آب و هوا چطوره؟", chat_id)
        self.assertEqual((status, warning["status"], warning["remaining_attempts"]), (422, "OFF_TOPIC_QUERY", 1))
        self.assertFalse(warning["message"].startswith("سلام"))
        self.assertIn("اخطار آخر", warning["message"])

        status, blocked = self.post("پایتخت فرانسه کجاست؟", chat_id)
        self.assertEqual((status, blocked["status"], blocked["off_topic_count"]), (429, "CHAT_RESTRICTED", 3))
        self.assertEqual(self.post("سلام", chat_id)[0], 429)
        self.assertEqual(self.reservation.get_chat(chat_id)[-1], 3)
        self.assertEqual([status for saved_id, status, _ in self.recorder.responses if saved_id == chat_id],
                         [422, 200, 422, 429, 429])

        status, new = self.post("سلام")
        self.assertEqual(status, 200)
        self.assertNotEqual(new["chat-id"], chat_id)

    def test_clinic_questions_are_exempt_even_with_an_off_topic_word(self):
        for text in ("برای آسیب فوتبال کدوم پزشک وقت داره؟", "هزینه ویزیتش چقدره؟", "دکتر ناصری", "گوشم درد می‌کنه"):
            with self.subTest(text=text):
                self.assertFalse(is_off_topic_query(text))
