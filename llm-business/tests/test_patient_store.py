import tempfile
import unittest
from pathlib import Path

from patient_store import InvalidPatient, PatientConflict, PatientStore


SAMPLE = {"full_name": "بیمار آزمایشی", "national_id": "۰۰۱۲۳۴۵۶۷۹", "mobile": "۰۹۱۲۳۴۵۶۷۸۹"}


class PatientStoreTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "patients.sqlite3"
        self.store = PatientStore(self.path)

    def test_create_and_read_after_reopening_the_database(self):
        patient_id, created = self.store.save(SAMPLE)
        self.assertTrue(created)
        self.assertEqual(PatientStore(self.path).get(patient_id), {
            "patient_id": patient_id, "full_name": SAMPLE["full_name"],
            "national_id": "0012345679", "mobile": "+989123456789",
        })

    def test_same_patient_is_not_registered_twice(self):
        patient_id, _ = self.store.save(SAMPLE)
        repeated = {**SAMPLE, "national_id": "0012345679", "mobile": "+98 912-345-6789"}
        self.assertEqual(self.store.save(repeated), (patient_id, False))

    def test_conflicting_profile_does_not_replace_the_existing_profile(self):
        patient_id, _ = self.store.save(SAMPLE)
        with self.assertRaises(PatientConflict):
            self.store.save({**SAMPLE, "full_name": "نام متفاوت"})
        self.assertEqual(self.store.get(patient_id)["full_name"], SAMPLE["full_name"])

    def test_invalid_profiles_are_rejected(self):
        for key, value in (("full_name", "تک‌نام"), ("national_id", "0012345674"), ("mobile", "123")):
            with self.subTest(key=key), self.assertRaises(InvalidPatient):
                self.store.save({**SAMPLE, key: value})
        self.assertIsNone(self.store.get("missing"))


if __name__ == "__main__":
    unittest.main()
