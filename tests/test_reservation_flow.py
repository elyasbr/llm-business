import json
import tempfile
import unittest
from pathlib import Path

from reservation_flow import ReservationError, ReservationFlow


BUSINESS = "business-1001"
DOCTOR = "person-501"
DAY = "2099-01-02"
PATIENT = {"full_name": "بیمار آزمایشی", "national_id": "0012345679", "mobile": "09123456789"}


class ReservationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.schedule = root / "slots.json"
        self.slots = [
            self.slot("mh-1000", DOCTOR, "دکتر علی محمدی", "10:00", available=False),
            self.slot("ah-1000", "person-502", "دکتر سارا احمدی", "10:00", available=True),
            self.slot("mh-1030", DOCTOR, "دکتر علی محمدی", "10:30", available=True),
        ]
        self.write_schedule()
        self.flow = ReservationFlow(root / "sessions.sqlite3", self.schedule)

    def slot(self, slot_id, doctor_id, name, hour, *, available):
        return {
            "slot_id": slot_id, "business_id": BUSINESS, "doctor_id": doctor_id, "doctor_name": name,
            "start_at": f"{DAY}T{hour}:00+03:30", "available": available,
        }

    def write_schedule(self):
        self.schedule.write_text(json.dumps(self.slots, ensure_ascii=False), encoding="utf-8")

    def selection(self, **fields):
        return {"business_id": BUSINESS, "doctor_id": DOCTOR, "date": DAY, "time": "10:00", **fields}

    def start(self):
        return self.flow.turn({"appointment": self.selection(), "patient": PATIENT})

    def test_proposal_and_confirmation_preserve_doctor_and_patient(self):
        session, prompt = self.start()
        self.assertIn("ساعت ۱۰:۰۰", prompt)
        self.assertIn("ساعت ۱۰:۳۰", prompt)
        self.assertIn("دکتر علی محمدی", prompt)
        self.assertNotIn("احمدی", prompt)
        self.assertIn("همین وقت رو رزرو کنم؟", prompt)

        _, payload = self.flow.turn({"session_id": session, "confirmed": True})
        self.assertEqual(payload["request_id"], session)
        self.assertEqual(payload["business_id"], BUSINESS)
        self.assertEqual(payload["appointment"]["doctor_id"], DOCTOR)
        self.assertEqual(payload["appointment"]["time"], "10:30")
        self.assertEqual(payload["patient"], {**PATIENT, "mobile": "+989123456789"})
        self.assertEqual(self.flow.turn({"session_id": session, "confirmed": True})[1], payload)

    def test_declining_cannot_be_followed_by_booking(self):
        session, _ = self.start()
        _, reply = self.flow.turn({"session_id": session, "confirmed": False})
        self.assertIn("نوبتی براتون رزرو نمی‌کنیم", reply)
        self.assertEqual(self.flow.turn({"session_id": session, "confirmed": True})[1], reply)

    def test_structured_confirmation_requires_a_session_and_a_shown_offer(self):
        with self.assertRaisesRegex(ReservationError, "session_id"):
            self.flow.turn({"appointment": self.selection(), "patient": PATIENT, "confirmed": True})
        session = self.flow.start_for_doctor(BUSINESS, DOCTOR, "دکتر علی محمدی")
        _, first = self.flow.turn({
            "session_id": session, "appointment": self.selection(), "patient": PATIENT, "confirmed": True,
        })
        self.assertIsInstance(first, str)
        self.assertIn("همین وقت رو رزرو کنم؟", first)

    def test_no_fallback_to_another_doctor_when_no_slot_is_available(self):
        self.slots[-1]["available"] = False
        self.write_schedule()
        _, reply = self.start()
        self.assertIn("متأسفم", reply)
        self.assertIn("دکتر علی محمدی", reply)
        self.assertIn("وقت خالی نداریم", reply)
        self.assertNotIn("احمدی", reply)

    def test_slot_that_became_unavailable_cannot_be_confirmed(self):
        session, _ = self.start()
        self.slots[-1]["available"] = False
        self.write_schedule()
        _, reply = self.flow.turn({"session_id": session, "confirmed": True})
        self.assertIsInstance(reply, str)
        self.assertIn("اون وقت دیگه خالی نیست", reply)

    def test_invalid_or_conflicting_structured_fields(self):
        session, _ = self.start()
        for body in (
            {"appointment": None},
            {"appointment": {}},
            {"appointment": {"unexpected": True}},
            {"appointment": self.selection(), "doctor_id": "person-502"},
            {"appointment": self.selection(time="25:00")},
            {"appointment": self.selection(date="2099-02-31")},
            {"session_id": session, "confirmed": "true"},
            {"session_id": session, "message": "نه، ممنون", "confirmed": True},
        ):
            with self.subTest(body=body), self.assertRaises(ReservationError):
                self.flow.turn(body)

    def test_conversation_accepts_spoken_responses_and_flat_fields(self):
        session, offer = self.flow.turn({**self.selection(), "message": "سلام، وقت خالی دارید؟"})
        self.assertIn("براتون مناسبه", offer)
        for message, expected in (
            ("بله، لطفاً", "نام و نام خانوادگی"),
            ("بیمار آزمایشی", "کد ملی"),
            ("۰۰۱۲۳۴۵۶۷۹", "شمارهٔ موبایل"),
            ("123", "شمارهٔ موبایل کامل نیست"),
            ("۰۹۱۲۳۴۵۶۷۸۹", "همین وقت رو رزرو کنم"),
        ):
            self.assertIn(expected, self.flow.turn({"session_id": session, "message": message})[1])
        _, payload = self.flow.turn({"session_id": session, "message": "بله لطفاً"})
        self.assertEqual(payload["appointment"]["doctor_id"], DOCTOR)


if __name__ == "__main__":
    unittest.main()
