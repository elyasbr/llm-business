"""Store pre-registered patient profiles independently of appointment bookings."""

from __future__ import annotations

import re
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any

from knowledge_text import normalize_persian_text


class InvalidPatient(ValueError):
    pass


class PatientConflict(RuntimeError):
    pass


class PatientStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=10)) as connection, connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS patients (
                    patient_id TEXT PRIMARY KEY,
                    full_name TEXT NOT NULL,
                    national_id TEXT NOT NULL UNIQUE,
                    mobile TEXT NOT NULL
                )
            """)

    def save(self, body: dict[str, Any]) -> tuple[str, bool]:
        name, national_id, mobile = (body.get(key) for key in ("full_name", "national_id", "mobile"))
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 200 or len(name.split()) < 2:
            raise InvalidPatient("نام و نام خانوادگی بیمار رو کامل وارد کنید.")
        name = " ".join(name.split())
        if not all(any(char.isalpha() for char in word) and not any(char.isdigit() for char in word) for word in name.split()):
            raise InvalidPatient("نام و نام خانوادگی بیمار رو بررسی کنید.")
        national_id = _national_id(national_id)
        mobile = _mobile(mobile)

        with closing(sqlite3.connect(self.path, timeout=10)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT patient_id, full_name, mobile FROM patients WHERE national_id = ?", (national_id,),
            ).fetchone()
            if existing is not None:
                if existing[1:] != (name, mobile):
                    raise PatientConflict("برای این کد ملی قبلاً پرونده‌ای با مشخصات متفاوت ثبت شده.")
                return existing[0], False
            patient_id = uuid.uuid4().hex
            connection.execute(
                "INSERT INTO patients (patient_id, full_name, national_id, mobile) VALUES (?, ?, ?, ?)",
                (patient_id, name, national_id, mobile),
            )
            return patient_id, True

    def get(self, patient_id: str) -> dict[str, str] | None:
        with closing(sqlite3.connect(self.path, timeout=10)) as connection:
            row = connection.execute(
                "SELECT patient_id, full_name, national_id, mobile FROM patients WHERE patient_id = ?", (patient_id,),
            ).fetchone()
        return dict(zip(("patient_id", "full_name", "national_id", "mobile"), row, strict=True)) if row else None


def _national_id(value: Any) -> str:
    digits = normalize_persian_text(value) if isinstance(value, str) else ""
    if not re.fullmatch(r"[0-9]{10}", digits) or len(set(digits)) == 1:
        raise InvalidPatient("کد ملی رو به‌صورت رشتهٔ ۱۰ رقمی وارد کنید.")
    remainder = sum(int(digit) * weight for digit, weight in zip(digits[:9], range(10, 1, -1), strict=True)) % 11
    if int(digits[-1]) != (remainder if remainder < 2 else 11 - remainder):
        raise InvalidPatient("کد ملی رو دوباره بررسی کنید.")
    return digits


def _mobile(value: Any) -> str:
    text = normalize_persian_text(value) if isinstance(value, str) else ""
    digits = re.sub(r"[ -]", "", text)
    if not re.fullmatch(r"(?:\+98|0098|98|0)9[0-9]{9}", digits):
        raise InvalidPatient("شمارهٔ موبایل رو با قالب ۰۹ یا ‎+۹۸ وارد کنید.")
    return "+98" + digits[-10:]
