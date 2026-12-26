import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from knowledge_text import DoctorProfile, format_prices, looks_like_surname
from patient_store import PatientStore
from reservation_flow import ReservationConflict, ReservationError, ReservationFlow, ScheduleError, is_reservation_inquiry


BUSINESS = "business-1001"
DOCTOR = "person-501"
DAY = "2099-01-02"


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
        self.database = root / "sessions.sqlite3"
        self.flow = ReservationFlow(self.database, self.schedule)

    def slot(self, slot_id, doctor_id, name, hour, *, available):
        return {
            "slot_id": slot_id, "business_id": BUSINESS, "doctor_id": doctor_id, "doctor_name": name,
            "start_at": f"{DAY}T{hour}:00+03:30", "available": available,
            "strategy": {
                "timeTemplate": {"timeId": f"time-{slot_id}", "time": int(hour.replace(":", ""))},
                "reserve": {"branchStaffId": f"branch-{doctor_id}", "serviceId": f"service-{doctor_id}",
                            "cost": [{"price": "12000.00", "asset": "IRR"}], "useVoucher": False},
            },
        }

    def write_schedule(self):
        self.schedule.write_text(json.dumps(self.slots, ensure_ascii=False), encoding="utf-8")

    def selection(self, **fields):
        return {"business_id": BUSINESS, "doctor_id": DOCTOR, "date": DAY, "time": "10:00", **fields}

    def start(self):
        return self.flow.turn({"appointment": self.selection()})

    def test_proposal_and_confirmation_preserve_doctor_and_structure(self):
        session, prompt = self.start()
        self.assertIn("ساعت ۱۰:۰۰", prompt)
        self.assertIn("ساعت ۱۰:۳۰", prompt)
        self.assertIn("دکتر علی محمدی", prompt)
        self.assertNotIn("احمدی", prompt)
        self.assertIn("همین وقت رو براتون ثبت کنم؟", prompt)
        self.assertIn("۱۳ دی ۱۴۷۷", prompt)

        _, payload = self.flow.turn({"session_id": session, "confirmed": True})
        self.assertEqual(payload["request_id"], session)
        self.assertEqual(payload["json"], [{
            "businessId": BUSINESS,
            "date": DAY,
            "timeTemplate": {"timeId": "time-mh-1030", "time": 1030},
            "reserve": {
                "branchStaffId": "branch-person-501", "serviceId": "service-person-501",
                "cost": [{"price": "12000.00", "asset": "IRR"}], "useVoucher": False,
            },
        }])
        self.assertEqual(set(payload), {"request_id", "json"})
        self.assertEqual(self.flow.turn({"session_id": session, "confirmed": True})[1], payload)

    def test_declining_cannot_be_followed_by_booking(self):
        session, _ = self.start()
        _, reply = self.flow.turn({"session_id": session, "confirmed": False})
        self.assertIn("نوبتی براتون رزرو نمی‌کنیم", reply)
        self.assertEqual(self.flow.turn({"session_id": session, "confirmed": True})[1], reply)

    def test_structured_confirmation_requires_a_session_and_a_shown_offer(self):
        with self.assertRaisesRegex(ReservationError, "session_id"):
            self.flow.turn({"appointment": self.selection(), "confirmed": True})
        session = self.flow.start_for_doctor(BUSINESS, DOCTOR, "دکتر علی محمدی")
        _, first = self.flow.turn({
            "session_id": session, "appointment": self.selection(), "confirmed": True,
        })
        self.assertIsInstance(first, str)
        self.assertIn("همین وقت رو براتون ثبت کنم؟", first)

    def test_no_fallback_to_another_doctor_when_no_slot_is_available(self):
        self.slots[-1]["available"] = False
        self.write_schedule()
        _, reply = self.start()
        self.assertIn("متأسفم", reply)
        self.assertIn("دکتر علی محمدی", reply)
        self.assertIn("وقت خالی نداریم", reply)
        self.assertNotIn("احمدی", reply)

    def test_general_availability_with_all_times_taken_does_not_imply_a_requested_time(self):
        self.slots[-1]["available"] = False
        self.write_schedule()
        _, reply = self.flow.turn({"business_id": BUSINESS, "message": "از دکتر محمدی چه زمان خالی دارید"})
        self.assertEqual(reply, "فعلاً با دکتر علی محمدی وقت خالی نداریم.")

    def test_unconfigured_schedule_does_not_report_times_as_unavailable(self):
        def profiles(scope):
            self.assertEqual(scope, BUSINESS)
            return {(BUSINESS, DOCTOR): DoctorProfile("دکتر علی محمدی", (), "")}

        flow = ReservationFlow(self.database, None, doctor_directory=profiles)
        for message in ("از دکتر محمدی چه زمان خالی دارید", "دکتر محمدی چه روزهایی وقت داره؟"):
            with self.subTest(message=message):
                _, reply = flow.turn({"business_id": BUSINESS, "message": message})
                self.assertIn("به برنامهٔ نوبت‌دهی دسترسی ندارم", reply)

    def test_slot_that_became_unavailable_cannot_be_confirmed(self):
        session, _ = self.start()
        self.slots[-1]["available"] = False
        self.write_schedule()
        _, reply = self.flow.turn({"session_id": session, "confirmed": True})
        self.assertIsInstance(reply, str)
        self.assertIn("اون وقت دیگه خالی نیست", reply)

    def test_changed_price_requires_a_new_confirmation(self):
        session, _ = self.start()
        self.slots[-1]["strategy"]["reserve"]["cost"][0]["price"] = "19000"
        self.write_schedule()
        _, reply = self.flow.turn({"session_id": session, "confirmed": True})
        self.assertIn("جزئیات اون نوبت عوض شده", reply)
        _, offer = self.flow.turn({"session_id": session, "appointment": self.selection()})
        self.assertIsInstance(offer, str)
        _, payload = self.flow.turn({"session_id": session, "confirmed": True})
        self.assertEqual(payload["json"][0]["reserve"]["cost"][0]["price"], "19000")

    def test_legacy_slot_without_required_destination_metadata_cannot_book(self):
        self.slots[-1].pop("strategy")
        self.write_schedule()
        session, reply = self.start()
        self.assertIn("اطلاعات ثبت این نوبت کامل نیست", reply)
        self.assertIsInstance(self.flow.turn({"session_id": session, "confirmed": True})[1], str)

    def test_destination_time_number_and_voucher_come_from_the_selected_slot(self):
        strategy = self.slots[-1]["strategy"]
        strategy["timeTemplate"]["time"] = 42.5
        strategy["reserve"]["useVoucher"] = True
        strategy["reserve"]["cost"].append({"price": "100", "asset": "USD"})
        self.write_schedule()
        session, _ = self.start()
        _, payload = self.flow.turn({"session_id": session, "confirmed": True})
        self.assertEqual(payload["json"], [{"businessId": BUSINESS, "date": DAY, **strategy}])

    def test_invalid_destination_types_are_rejected(self):
        strategy = self.slots[-1]["strategy"]
        for field, invalid_values in {
            "time": [True, float("nan"), "1030"], "useVoucher": ["true", 1], "price": [12000, ""],
        }.items():
            for value in invalid_values:
                with self.subTest(field=field, value=value):
                    node = (strategy["timeTemplate"] if field == "time" else
                            strategy["reserve"] if field == "useVoucher" else strategy["reserve"]["cost"][0])
                    previous = node[field]
                    node[field] = value
                    self.write_schedule()
                    with self.assertRaises(ScheduleError):
                        self.start()
                    node[field] = previous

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

    def test_asking_which_doctors_lists_the_scoped_clinic_and_waits_for_selection(self):
        other = self.slot("other-clinic-slot", "person-503", "دکتر پرهام کریمی", "08:00", available=True)
        other["business_id"] = "business-other"
        self.slots.append(other)
        self.write_schedule()
        message = "سلام یه نوبت میخواستم چه دکترهایی دارید"
        self.assertTrue(is_reservation_inquiry(message))
        self.assertTrue(is_reservation_inquiry("چه پزشک‌هایی دارین؟"))
        self.assertFalse(is_reservation_inquiry("چه دکتری متخصص قلب است؟"))
        session, directory = self.flow.turn({"business_id": BUSINESS, "message": message})
        self.assertIn("دکتر علی محمدی\nدکتر سارا احمدی", directory)
        self.assertIn("برای کدوم دکتر نوبت می‌خواید؟", directory)
        self.assertNotIn("کریمی", directory)
        with self.assertRaises(ReservationConflict):
            self.flow.save_booking(session)
        _, offer = self.flow.turn({"session_id": session, "message": "محمدی"})
        self.assertIn("۱۰:۳۰", offer)
        self.assertIn("دکتر علی محمدی", offer)

    def test_doctor_list_shows_specialties_from_the_matching_business_and_staff(self):
        def profiles(scope):
            self.assertEqual(scope, BUSINESS)
            return {
                (BUSINESS, DOCTOR): DoctorProfile("دکتر علی محمدی", ("قلب و عروق", "داخلی"), "۳٬۵۰۰٬۰۰۰ ریال - ۱۱۰ دلار"),
                (BUSINESS, "person-502"): DoctorProfile("دکتر سارا احمدی", ("پوست و مو",), "۲٬۸۰۰٬۰۰۰ ریال - ۸۰ دلار"),
                (BUSINESS, "person-503"): DoctorProfile("دکتر امید قاسمی", (), ""),
            }

        self.flow.doctor_directory = profiles
        session, listing = self.flow.turn({"business_id": BUSINESS, "message": "چه دکترهایی دارید؟"})
        self.assertIn("دکتر علی محمدی، تخصص قلب و عروق، داخلی\n", listing)
        self.assertIn("دکتر سارا احمدی، تخصص پوست و مو\n", listing)
        self.assertNotIn("هزینهٔ ویزیت", listing)
        self.assertIn("دکتر امید قاسمی\n", listing)
        _, offer = self.flow.turn({"session_id": session, "message": "احمدی"})
        self.assertIn("دکتر سارا احمدی", offer)


    def test_offer_shows_actual_slot_price_and_does_not_change_currency_values(self):
        strategy = self.slots[-1]["strategy"]["reserve"]
        strategy["cost"] = [{"price": "12000", "asset": "IRR"}, {"price": "10.50", "asset": "USD"}]
        self.write_schedule()
        session, offer = self.start()
        self.assertIn("هزینهٔ این نوبت ۱۲٬۰۰۰ ریال - ۱۰٫۵۰ دلار", offer)
        _, payload = self.flow.turn({"session_id": session, "confirmed": True})
        self.assertEqual(payload["json"][0]["reserve"]["cost"], strategy["cost"])
        self.assertEqual(format_prices([("EUR", "25"), ("USD", "1e999999"), ("USD", "۰")]), "۰ دلار")

    def test_generic_booking_requests_ask_for_a_doctor(self):
        for message in (
            "نوبت میخواستم", "من نوبت میخوام", "نوبت می‌خواستم", "می‌خواستم نوبت بگیرم", "وقت ویزیت می خواستم",
            "نوبت دکتر میخواستم", "رزرو نوبت",
        ):
            with self.subTest(message=message):
                self.assertTrue(is_reservation_inquiry(message))
                session, reply = self.flow.turn({"business_id": BUSINESS, "message": message})
                self.assertEqual(reply, "حتماً. برای کدوم دکتر نوبت می‌خواید؟")
                _, offer = self.flow.turn({"session_id": session, "message": "محمدی"})
                self.assertIn("دکتر علی محمدی", offer)
                self.assertIn("۱۰:۳۰", offer)
                self.assertNotIn("احمدی", offer)

    def test_requested_hour_and_date_are_kept_while_asking_for_a_doctor(self):
        session, reply = self.flow.turn({"business_id": BUSINESS, "message": f"نوبت میخواستم برای {DAY} ساعت ۱۰"})
        self.assertIn("برای کدوم دکتر", reply)
        _, offer = self.flow.turn({"session_id": session, "message": DOCTOR})
        self.assertIn("۱۰:۰۰", offer)
        self.assertIn("۱۰:۳۰", offer)
        self.assertIn("دکتر علی محمدی", offer)

    def test_lists_open_days_for_the_requested_doctor_without_offering_a_slot(self):
        new_slot = self.slot("mh-next-day", DOCTOR, "دکتر علی محمدی", "09:00", available=True)
        new_slot["start_at"] = "2099-01-04T09:00:00+03:30"
        other_slot = self.slot("other-day", "person-502", "دکتر سارا احمدی", "10:00", available=True)
        other_slot["start_at"] = "2099-01-06T10:00:00+03:30"
        self.slots.extend((new_slot, other_slot))
        self.write_schedule()
        message = "دکتر محمدی چه روزایی وقت داره؟"
        self.assertTrue(is_reservation_inquiry(message))
        session, days = self.flow.turn({"business_id": BUSINESS, "message": message})
        self.assertIn("۱۳ دی ۱۴۷۷", days)
        self.assertIn("۱۵ دی ۱۴۷۷", days)
        self.assertNotIn("۱۷ دی ۱۴۷۷", days)
        self.assertIn("دکتر علی محمدی", days)
        with self.assertRaises(ReservationConflict):
            self.flow.save_booking(session)
        _, offer = self.flow.turn({"session_id": session, "message": "۱۵ دی ۱۴۷۷"})
        self.assertIn("۰۹:۰۰", offer)
        self.assertIn("۱۵ دی ۱۴۷۷", offer)

    def test_days_query_asks_for_doctor_and_excludes_a_saved_slot(self):
        booking_id, _ = self.start()
        self.flow.turn({"session_id": booking_id, "confirmed": True})
        self.flow.save_booking(booking_id)
        session, prompt = self.flow.turn({"business_id": BUSINESS, "message": "چه روزهایی وقت دارید؟"})
        self.assertIn("کدوم دکتر", prompt)
        _, days = self.flow.turn({"session_id": session, "message": "محمدی"})
        self.assertIn("با دکتر علی محمدی وقت خالی نداریم", days)
        self.assertNotIn("احمدی", days)

    def test_asking_for_other_days_excludes_the_rejected_day_and_keeps_doctor(self):
        message = "نه چه روزهای دیگه ای وقت داره؟"
        self.assertTrue(is_reservation_inquiry(message))
        session, _ = self.start()
        _, reply = self.flow.turn({"session_id": session, "message": message})
        self.assertIn("روز دیگه‌ای با دکتر علی محمدی وقت خالی نداریم", reply)
        self.assertNotIn("۱۰:۳۰", reply)
        with self.assertRaises(ReservationConflict):
            self.flow.save_booking(session)

        duplicate_day = self.slot("mh-same-day", DOCTOR, "دکتر علی محمدی", "11:00", available=True)
        other_day = self.slot("mh-next-day", DOCTOR, "دکتر علی محمدی", "09:00", available=True)
        other_day["start_at"] = "2099-01-04T09:00:00+03:30"
        self.slots.extend((duplicate_day, other_day))
        self.write_schedule()
        session, _ = self.start()
        _, reply = self.flow.turn({"session_id": session, "message": "نه، چه روزهای دیگه‌ای وقت داره؟"})
        self.assertIn("۱۵ دی ۱۴۷۷", reply)
        self.assertNotIn("۱۳ دی ۱۴۷۷", reply)
        self.assertNotIn("احمدی", reply)
        self.assertIn("کدوم تاریخ", reply)

    def test_asking_what_time_without_a_doctor_starts_booking(self):
        message = "چه ساعتی وقت میتونید بدید"
        self.assertTrue(is_reservation_inquiry(message))
        session, reply = self.flow.turn({"business_id": BUSINESS, "message": message})
        self.assertEqual(reply, "حتماً. برای کدوم دکتر نوبت می‌خواید؟")
        _, offer = self.flow.turn({"session_id": session, "message": "محمدی"})
        self.assertIn("دکتر علی محمدی", offer)
        self.assertNotIn("هزینه", offer)

    def test_named_availability_omits_profile_and_fee_but_preserves_booking_cost(self):
        for message in ("وقت می‌خوام از دکتر محمدی", "از دکتر محمدی چه زمان خالی دارید"):
            with self.subTest(message=message):
                self.assertTrue(is_reservation_inquiry(message))
                session, offer = self.flow.turn({"business_id": BUSINESS, "message": message})
                _, repeated_offer = self.flow.turn({"session_id": session, "message": "دوباره بگید"})
                for reply in (offer, repeated_offer):
                    self.assertIn("دکتر علی محمدی", reply)
                    self.assertIn("۱۰:۳۰", reply)
                    for unrelated in ("احمدی", "تخصص", "هزینه", "ریال", "دلار"):
                        self.assertNotIn(unrelated, reply)
                _, payload = self.flow.turn({"session_id": session, "confirmed": True})
                self.assertEqual(payload["json"][0]["reserve"], self.slots[-1]["strategy"]["reserve"])

    def test_standalone_doctor_surname_and_tomorrow_stay_with_the_requested_doctor(self):
        message = "محمدی میخوام فردا"
        self.assertTrue(is_reservation_inquiry(message))
        self.assertFalse(is_reservation_inquiry("قیمت فردا چقدره؟"))
        _, reply = self.flow.turn({"business_id": BUSINESS, "message": message})
        self.assertIn("برای فردا با دکتر علی محمدی وقت خالی نداریم", reply)
        local = timezone(timedelta(hours=3, minutes=30))
        tomorrow = (datetime.now(local).date() + timedelta(days=1)).isoformat()
        for slot in self.slots:
            slot["start_at"] = tomorrow + slot["start_at"][10:]
        self.write_schedule()
        _, offer = self.flow.turn({"business_id": BUSINESS, "message": "محمدی می‌خوام فردا"})
        self.assertIn("دکتر علی محمدی", offer)
        self.assertIn("۱۰:۳۰", offer)
        self.assertNotIn("احمدی", offer)

    def test_day_after_tomorrow_morning_stays_with_the_requested_doctor(self):
        local = timezone(timedelta(hours=3, minutes=30))
        today = datetime.now(local).date()
        tomorrow = (today + timedelta(days=1)).isoformat()
        day_after = (today + timedelta(days=2)).isoformat()
        upcoming = [
            self.slot("mh-tomorrow-morning", DOCTOR, "دکتر علی محمدی", "08:00", available=True),
            self.slot("mh-afternoon", DOCTOR, "دکتر علی محمدی", "15:00", available=True),
            self.slot("ah-morning", "person-502", "دکتر سارا احمدی", "08:30", available=True),
            self.slot("mh-morning", DOCTOR, "دکتر علی محمدی", "09:15", available=True),
        ]
        for day, slot in zip((tomorrow, day_after, day_after, day_after), upcoming):
            slot["start_at"] = day + slot["start_at"][10:]
        self.slots = upcoming[:-1]
        self.write_schedule()

        query = "از دکتر محمدی برای پس‌فردا صبح وقت خالی دارید؟"
        _, empty = self.flow.turn({"business_id": BUSINESS, "message": query})
        self.assertIn("صبحِ پس‌فردا با دکتر علی محمدی وقت خالی نداریم", empty)
        self.assertNotIn("احمدی", empty)

        self.slots.append(upcoming[-1])
        self.write_schedule()
        for variant in (query, "محمدی میخوام پس فردا صبح", "محمدی میخوام پسفردا صبح"):
            with self.subTest(variant=variant):
                self.assertTrue(is_reservation_inquiry(variant))
                session, offer = self.flow.turn({"business_id": BUSINESS, "message": variant})
                self.assertIn("۰۹:۱۵", offer)
                self.assertIn("دکتر علی محمدی", offer)
                _, payload = self.flow.turn({"session_id": session, "confirmed": True})
                self.assertEqual(payload["json"][0]["date"], day_after)

        session, _ = self.flow.turn({"business_id": BUSINESS, "message": "برای پس فردا صبح وقت خالی دارید؟"})
        _, offer = self.flow.turn({"session_id": session, "message": "محمدی"})
        self.assertIn("۰۹:۱۵", offer)
        _, later = self.flow.turn({"session_id": session, "message": "ساعت ۱۵ چطور؟"})
        self.assertIn("۱۵:۰۰", later)

    def test_next_week_limits_availability_to_saturday_through_friday(self):
        local = timezone(timedelta(hours=3, minutes=30))
        today = datetime.now(local).date()
        saturday = today + timedelta(days=(5 - today.weekday()) % 7 or 7)
        friday = saturday + timedelta(days=6)
        slots = [
            (saturday - timedelta(days=1), self.slot("before-week", DOCTOR, "دکتر علی محمدی", "08:00", available=True)),
            (saturday, self.slot("other-doctor", "person-502", "دکتر سارا احمدی", "08:30", available=True)),
            (friday + timedelta(days=1), self.slot("after-week", DOCTOR, "دکتر علی محمدی", "09:00", available=True)),
            (friday, self.slot("last-day", DOCTOR, "دکتر علی محمدی", "11:45", available=True)),
            (saturday, self.slot("first-day", DOCTOR, "دکتر علی محمدی", "10:15", available=True)),
        ]
        for day, slot in slots:
            slot["start_at"] = day.isoformat() + slot["start_at"][10:]
        self.slots = [slot for _, slot in slots[:3]]
        self.write_schedule()
        question = "از دکتر محمدی هفتهٔ آینده وقت خالی دارید؟"
        _, empty = self.flow.turn({"business_id": BUSINESS, "message": question})
        self.assertEqual(empty, "برای هفتهٔ آینده با دکتر علی محمدی وقت خالی نداریم. چه روز دیگه‌ای براتون مناسبه؟")

        self.slots.append(slots[3][1])
        self.write_schedule()
        _, last = self.flow.turn({"business_id": BUSINESS, "message": question})
        self.assertIn("۱۱:۴۵", last)

        self.slots.append(slots[4][1])
        self.write_schedule()
        session, _ = self.flow.turn({"business_id": BUSINESS, "message": "هفته‌ی آینده وقت خالی دارید؟"})
        _, first = self.flow.turn({"session_id": session, "message": "محمدی"})
        self.assertIn("۱۰:۱۵", first)
        _, payload = self.flow.turn({"session_id": session, "confirmed": True})
        self.assertEqual(payload["json"][0]["date"], saturday.isoformat())

    def test_unknown_surname_prompt_preserves_the_original_business(self):
        self.assertTrue(looks_like_surname("مهنازی"))
        self.assertFalse(looks_like_surname("کلینیک سعیدی"))
        other = self.slot("other-clinic-slot", "person-503", "دکتر پرهام کریمی", "08:00", available=True)
        other["business_id"] = "business-other"
        self.slots.append(other)
        self.write_schedule()
        session, reply = self.flow.turn({"business_id": BUSINESS, "message": "دکتر مهنازی"})
        self.assertIn("ما همچین دکتری توی این کلینیک نداریم", reply)
        self.assertIn("شما چه مشکلی دارید", reply)
        _, wrong_clinic = self.flow.turn({"session_id": session, "message": "کریمی"})
        self.assertIn("ما همچین دکتری توی این کلینیک نداریم", wrong_clinic)
        _, correct = self.flow.turn({"session_id": session, "message": "محمدی"})
        self.assertIn("دکتر علی محمدی", correct)

    def test_unknown_doctor_can_be_followed_by_a_problem_and_a_matching_offer(self):
        doctor_id = "person-503"
        name = "دکتر لیلا رستگار"
        self.slots.append(self.slot("rastgar-1100", doctor_id, name, "11:00", available=True))
        self.write_schedule()
        self.flow.doctor_directory = lambda scope: {
            (BUSINESS, doctor_id): DoctorProfile(name, ("گوش، حلق و بینی",), "", ("گوشم درد",)),
        } if scope == BUSINESS else {}

        session, _ = self.flow.turn({"business_id": BUSINESS, "message": "دکتر ناصری"})
        _, clarification = self.flow.turn({"session_id": session, "message": "حالم خوب نیست"})
        self.assertIn("کدوم قسمت بدنه", clarification)
        _, recommendation = self.flow.turn({"session_id": session, "message": "چند روزه گوشم درد می‌کنه"})
        self.assertIn(f"{name}، تخصص گوش، حلق و بینی", recommendation)
        self.assertIn("وقت‌های خالی‌شون رو بررسی کنم", recommendation)
        _, offer = self.flow.turn({"session_id": session, "message": "بله"})
        self.assertIn("ساعت ۱۱:۰۰", offer)
        self.assertIn(name, offer)

    def test_booking_with_named_doctor_and_price_queries(self):
        _, offer = self.flow.turn({"message": "برای دکتر محمدی نوبت میخواستم"})
        self.assertIn("دکتر علی محمدی", offer)
        self.assertNotIn("برای کدوم دکتر", offer)
        self.assertTrue(is_reservation_inquiry("نوبت دکتر محمدی می‌خواستم"))
        self.assertFalse(is_reservation_inquiry("قیمت نوبت دکتر محمدی چقدره؟"))

    def test_conversation_accepts_spoken_confirmation_without_patient_details(self):
        session, offer = self.flow.turn({**self.selection(), "message": "سلام، وقت خالی دارید؟"})
        self.assertIn("همین وقت رو براتون ثبت کنم؟", offer)
        _, payload = self.flow.turn({"session_id": session, "message": "بله لطفاً"})
        self.assertEqual(payload["json"][0]["reserve"]["branchStaffId"], f"branch-{DOCTOR}")
        self.assertNotIn("patient", payload)

    def test_booking_requests_and_links_patient_details_before_saying_goodbye(self):
        patients = PatientStore(self.database.with_name("patients.sqlite3"))
        self.flow = ReservationFlow(self.database, self.schedule, patients=patients)
        session, _ = self.start()
        _, prompt = self.flow.turn({"session_id": session, "message": "بله"})
        self.assertIn("نام و نام خانوادگی، کد ملی ۱۰ رقمی و شماره موبایل", prompt)
        with self.assertRaisesRegex(ReservationConflict, "کد ملی"):
            self.flow.save_booking(session)
        _, invalid = self.flow.turn({"session_id": session, "message": "بیمار آزمایشی، ۰۰۱۲۳۴۵۶۷۰، ۰۹۰۰۰۰۰۰۰۰۰"})
        self.assertIn("کد ملی رو دوباره بررسی کنید", invalid)
        with self.assertRaises(ReservationConflict):
            self.flow.save_booking(session)

        _, payload = self.flow.turn({"session_id": session, "message": "بیمار آزمایشی، ۰۰۱۲۳۴۵۶۷۹، ۰۹۰۰۰۰۰۰۰۰۰"})
        self.assertEqual(payload["request_id"], session)
        self.assertNotIn("خواهش می‌کنم", self.flow.turn({"session_id": session, "message": "ممنونم"})[1])
        saved, created = self.flow.save_booking(session)
        self.assertTrue(created)
        self.assertIn("وقت شما ثبت شد.", saved["message"])
        self.assertEqual(self.flow.turn({"session_id": session, "message": "ممنونم"})[1], "خواهش می‌کنم، خدانگهدار.")
        with closing(sqlite3.connect(self.database)) as connection:
            patient_id, response = connection.execute("SELECT patient_id, response FROM reservation_bookings").fetchone()
            self.assertNotIn("0012345679", response)
        self.assertEqual(patients.get(patient_id), {
            "patient_id": patient_id, "full_name": "بیمار آزمایشی", "national_id": "0012345679", "mobile": "+989000000000",
        })

    def test_save_requires_confirmation_and_persists_across_restart(self):
        session, _ = self.start()
        with self.assertRaises(ReservationConflict):
            self.flow.save_booking(session)
        self.flow.turn({"session_id": session, "confirmed": True})
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM reservation_bookings").fetchone()[0], 0)
        saved, created = self.flow.save_booking(session)
        self.assertTrue(created)
        self.assertEqual(saved["status"], "BOOKED")
        self.assertIn("وقت شما ثبت شد.", saved["message"])
        self.assertIn("۱۳ دی ۱۴۷۷", saved["message"])
        self.assertEqual(saved["json"][0]["date"], DAY)
        reopened = ReservationFlow(self.database, self.schedule)
        self.assertEqual(reopened.save_booking(session), (saved, False))
        _, available = reopened.turn({"appointment": self.selection()})
        self.assertIn("وقت خالی نداریم", available)

    def test_save_revalidates_the_confirmed_slot(self):
        session, _ = self.start()
        self.flow.turn({"session_id": session, "confirmed": True})
        self.slots[-1]["available"] = False
        self.write_schedule()
        with self.assertRaises(ReservationConflict):
            self.flow.save_booking(session)

    def test_concurrent_saves_for_one_slot_create_only_one_booking(self):
        requests = [self.start()[0] for _ in range(2)]
        for request_id in requests:
            self.flow.turn({"session_id": request_id, "confirmed": True})

        def save_status(request_id):
            try:
                return self.flow.save_booking(request_id)[0]["status"]
            except ReservationConflict:
                return "CONFLICT"

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(save_status, requests), ["BOOKED", "CONFLICT"])

    def saved_with_alternatives(self):
        for hour in ("11:00", "12:00"):
            self.slots.append(self.slot(f"alternative-{hour}", DOCTOR, "دکتر علی محمدی", hour, available=True))
        self.write_schedule()
        booking, _ = self.start()
        self.flow.turn({"session_id": booking, "confirmed": True})
        original, _ = self.flow.save_booking(booking)
        return booking, original

    def choose_new_time(self, correction, time):
        _, offer = self.flow.turn({"session_id": correction, "appointment": self.selection(time=time)})
        self.assertIn("وقت قبلی‌تون رو با همین ساعت عوض کنم؟", offer)
        return self.flow.turn({"session_id": correction, "confirmed": True})[1]

    def test_reported_mistake_can_move_booking_without_creating_a_second_booking(self):
        booking, original = self.saved_with_alternatives()
        phrase = "نوبت منو اشتباهی ثبت کردی"
        self.assertTrue(is_reservation_inquiry(phrase))
        correction, prompt = self.flow.turn({"session_id": booking, "message": phrase})
        self.assertNotEqual(correction, booking)
        self.assertIn("چه روز یا ساعتی براتون بهتره", prompt)
        with self.assertRaises(ReservationConflict):
            self.flow.save_booking(correction)
        confirmed = self.choose_new_time(correction, "11:00")
        self.assertEqual(confirmed["booking_id"], booking)
        self.assertEqual(self.flow.save_booking(booking), (original, False))
        changed, created = self.flow.save_booking(correction)
        self.assertTrue(created)
        self.assertEqual(changed["status"], "RESCHEDULED")
        self.assertEqual(changed["json"][0]["timeTemplate"]["time"], 1100)
        self.assertIn("وقتتون عوض شد", changed["message"])
        self.assertEqual(self.flow.save_booking(correction), (changed, False))
        self.assertEqual(self.flow.save_booking(booking)[0]["json"], changed["json"])
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM reservation_bookings").fetchone()[0], 1)
        _, offer = self.flow.turn({"appointment": self.selection(time="10:30")})
        self.assertIn("ساعت ۱۰:۳۰", offer)

    def test_correction_can_find_an_existing_booking_by_reference(self):
        booking, _ = self.saved_with_alternatives()
        session, prompt = self.flow.turn({"message": "نوبتم رو عوض کنید"})
        self.assertIn("کد پیگیری", prompt)
        session_again, prompt = self.flow.turn({"session_id": session, "message": booking})
        self.assertEqual(session_again, session)
        self.assertIn("چه روز یا ساعتی", prompt)

    def test_declining_correction_preserves_the_original_booking(self):
        booking, original = self.saved_with_alternatives()
        correction, _ = self.flow.turn({"booking_id": booking})
        self.flow.turn({"session_id": correction, "appointment": self.selection(time="11:00")})
        _, prompt = self.flow.turn({"session_id": correction, "confirmed": False})
        self.assertIn("نوبت قبلی‌تون سر جاش می‌مونه", prompt)
        self.assertEqual(self.flow.save_booking(booking), (original, False))
        with self.assertRaises(ReservationConflict):
            self.flow.save_booking(correction)

    def test_correction_failure_does_not_remove_original_slot(self):
        booking, original = self.saved_with_alternatives()
        correction, _ = self.flow.turn({"booking_id": booking})
        self.choose_new_time(correction, "11:00")
        competitor, _ = self.flow.turn({"appointment": self.selection(time="11:00")})
        self.flow.turn({"session_id": competitor, "confirmed": True})
        self.flow.save_booking(competitor)
        with self.assertRaisesRegex(ReservationConflict, "نوبت قبلی‌تون سر جاشه"):
            self.flow.save_booking(correction)
        self.assertEqual(self.flow.save_booking(booking), (original, False))

    def test_second_correction_based_on_an_old_revision_cannot_override_the_first(self):
        booking, _ = self.saved_with_alternatives()
        first, _ = self.flow.turn({"booking_id": booking})
        second, _ = self.flow.turn({"booking_id": booking})
        self.choose_new_time(first, "11:00")
        self.choose_new_time(second, "12:00")
        self.flow.save_booking(first)
        with self.assertRaises(ReservationConflict):
            self.flow.save_booking(second)
        self.assertEqual(self.flow.save_booking(booking)[0]["json"][0]["timeTemplate"]["time"], 1100)

    def test_legacy_patient_fields_are_not_persisted_by_new_requests(self):
        session, _ = self.flow.turn({"appointment": self.selection(), "patient": {"full_name": "Legacy Input"}})
        _, confirmed = self.flow.turn({"session_id": session, "confirmed": True})
        saved, _ = self.flow.save_booking(session)
        self.assertNotIn("patient", confirmed)
        self.assertNotIn("patient", saved)
        with closing(sqlite3.connect(self.database)) as connection:
            state = connection.execute("SELECT state FROM reservation_sessions WHERE id = ?", (session,)).fetchone()[0]
            self.assertNotIn("Legacy Input", state)


if __name__ == "__main__":
    unittest.main()
