"""Self-contained SQLite clinic database, seed data, and deterministic tool engine.

Implements the Phase 1 MVP relational backend described in update.pdf and first.docx:
- Stores doctors, appointment slots, patients, confirmed/cancelled bookings, and tool SLA logs.
- Enforces transactional capacity checks (BEGIN IMMEDIATE), duplicate-booking guards,
  idempotency, Iranian National ID normalization/validation, and mandatory patient
  confirmation before committing a booking.
- Exposes Gemini Live FunctionDeclarations and an execute_tool() dispatcher.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from clinic_i18n import (
    DAY_NAMES_EN,
    DOCTOR_ALIASES,
    JALALI_MONTHS_EN,
    LANGUAGE_PROMPT,
    Language,
    contains_phrase,
    english_jalali_date,
    english_weekday,
    localized_record,
    normalize_digits,
    normalize_persian_text,
    parse_language,
    tr,
)
from exon_bridge import ExonBridgeClient, is_confirmation_text, is_decline_text

_BASE_DIR = Path(__file__).resolve().parent
_UNSET = object()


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


_inject_local_site_packages()

try:
    from google.genai import types
except Exception:
    types = None  # type: ignore[assignment]

DEFAULT_DB_PATH = Path(os.environ.get("CLINIC_DB_PATH") or (_BASE_DIR / "clinic.db"))

def normalize_phone(phone: Any) -> str:
    """Normalize Iranian phone numbers (e.g. +98912..., 0098912..., ۹۱۲...) to 09... format."""
    raw = normalize_digits(phone)
    digits = re.sub(r"[^\d]", "", raw)
    if digits.startswith("0098") and len(digits) >= 14:
        digits = "0" + digits[4:]
    elif digits.startswith("98") and len(digits) == 12:
        digits = "0" + digits[2:]
    elif digits.startswith("9") and len(digits) == 10:
        digits = "0" + digits
    return digits


def validate_iranian_national_id(
    national_id: Any,
    strict_checksum: bool = False,
    *,
    language: Language = "fa",
) -> dict[str, Any]:
    """Normalize and validate an Iranian 10-digit National ID (کد ملی).

    In demo mode (strict_checksum=False), any non-repetitive 10-digit numeric string
    is accepted while still reporting whether the official mod-11 check digit matched.
    """
    normalized = re.sub(r"[\s\-_.]+", "", normalize_digits(national_id))
    if not normalized or not normalized.isdigit() or len(normalized) != 10:
        return {
            "valid": False,
            "normalized": normalized,
            "checksum_valid": False,
            "reason": tr(language, "کد ملی باید دقیقاً ۱۰ رقم عددی باشد.", "The Iranian national ID must have exactly 10 digits."),
        }

    if len(set(normalized)) == 1:
        return {
            "valid": False,
            "normalized": normalized,
            "checksum_valid": False,
            "reason": tr(language, "کد ملی نمی‌تواند شامل ده رقم یکسان باشد.", "The national ID cannot consist of ten identical digits."),
        }

    weighted_sum = sum(int(normalized[i]) * (10 - i) for i in range(9))
    remainder = weighted_sum % 11
    expected_check = remainder if remainder < 2 else 11 - remainder
    checksum_valid = int(normalized[9]) == expected_check

    if strict_checksum and not checksum_valid:
        return {
            "valid": False,
            "normalized": normalized,
            "checksum_valid": False,
            "reason": tr(language, "رقم کنترل کد ملی نامعتبر است. لطفاً کد ملی را دوباره بررسی کنید.", "The national ID check digit is invalid. Please check the number."),
        }

    reason = (
        tr(language, "کد ملی ۱۰ رقمی معتبر است.", "The 10-digit national ID is valid.")
        if checksum_valid
        else tr(language, "کد ملی ۱۰ رقمی ثبت شد (در حالت نمایشی بدون سخت‌گیری رقم کنترل پذیرفته شد).", "The 10-digit national ID was accepted under the demo checksum rules.")
    )
    return {
        "valid": True,
        "normalized": normalized,
        "checksum_valid": checksum_valid,
        "reason": reason,
    }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


SEED_DOCTORS = [
    (
        "dr-mohammadi",
        "BIZ-DOC-1001",
        "دکتر سارا محمدی",
        "متخصص قلب و عروق",
        "تشخیص، درمان و پیگیری بیماری‌های قلبی، فشار خون، تپش قلب، درد قفسه سینه، نوار قلب و اکوکاردیوگرافی.",
        "شعبه مرکزی ونک",
        "تهران، میدان ونک، خیابان ملاصدرا، پلاک ۴۲",
        450000,
        "متخصص قلب و عروق، اکوکاردیوگرافی و نوار قلب با ۱۵ سال سابقه درمانی",
    ),
    (
        "dr-rezaei",
        "BIZ-DOC-1002",
        "دکتر علی رضایی",
        "متخصص داخلی و گوارش",
        "بررسی و درمان بیماری‌های داخلی، معده، روده، کبد، رفلاکس و انجام آندوسکوپی تشخیصی.",
        "شعبه مرکزی ونک",
        "تهران، میدان ونک، خیابان ملاصدرا، پلاک ۴۲",
        400000,
        "فوق تخصص بیماری‌های گوارش، کبد و آندوسکوپی",
    ),
    (
        "dr-karimi",
        "BIZ-DOC-1003",
        "دکتر مریم کریمی",
        "متخصص پوست و مو",
        "درمان بیماری‌های پوستی، ریزش مو، آکنه، آلرژی پوستی و خدمات لیزر و زیبایی پزشکی.",
        "شعبه سعادت‌آباد",
        "تهران، سعادت‌آباد، بلوار دریا، پلاک ۱۸",
        420000,
        "متخصص پوست، مو، زیبایی و لیزر درمانی",
    ),
]

# English counterparts for the original demo clinic records.
DOCTOR_ENGLISH = {
    "dr-mohammadi": (
        "Dr. Sara Mohammadi",
        "Cardiology",
        "Diagnosis, treatment, and follow-up for heart disease, hypertension, palpitations, chest pain, ECG, and echocardiography.",
        "Vanak Main Branch",
        "No. 42, Molla Sadra Street, Vanak Square, Tehran",
        "Cardiologist with 15 years of clinical experience, including echocardiography and ECG.",
    ),
    "dr-rezaei": (
        "Dr. Ali Rezaei",
        "Internal Medicine and Gastroenterology",
        "Evaluation and care for internal medicine, stomach, digestive, liver, reflux disorders, and diagnostic endoscopy.",
        "Vanak Main Branch",
        "No. 42, Molla Sadra Street, Vanak Square, Tehran",
        "Gastroenterology and liver specialist with expertise in endoscopy.",
    ),
    "dr-karimi": (
        "Dr. Maryam Karimi",
        "Dermatology",
        "Medical treatment of skin conditions, hair loss, acne, dermatologic allergies, and clinical laser care.",
        "Saadat Abad Branch",
        "No. 18, Darya Boulevard, Saadat Abad, Tehran",
        "Dermatologist specializing in skin, hair, cosmetic care and laser treatment.",
    ),
}

DEFAULT_SERVER_INFO = {
    "service_name": "سرویس منشی هوشمند و وب‌سرویس کلینیک سلامت",
    "service_name_en": "سرویس منشی هوشمند و وب‌سرویس کلینیک سلامت",
    "summary": (
        "این سرور به پذیرش خودکار تماس‌های صوتی و متنی فارسی کلینیک، مدیریت پزشکان با کد کسب‌وکار یکتا و شرح تخصص، "
        "رزرو و لغو لحظه‌ای نوبت‌ها، اصلاح پرونده بیماران و ارائه وب‌سرویس REST (/api/v1) برای ذخیره و بازیابی داده‌های کلینیک کمک می‌کند."
    ),
    "summary_en": (
        "این سرور به پذیرش خودکار تماس‌های صوتی و متنی فارسی کلینیک، مدیریت پزشکان با کد کسب‌وکار یکتا و شرح تخصص، "
        "رزرو و لغو لحظه‌ای نوبت‌ها، اصلاح پرونده بیماران و ارائه وب‌سرویس REST (/api/v1) برای ذخیره و بازیابی داده‌های کلینیک کمک می‌کند."
    ),
    "capabilities": [
        {
            "title": "منشی صوتی و متنی هوشمند فارسی",
            "title_en": "منشی صوتی و متنی هوشمند فارسی",
            "description": "پاسخ‌گویی خودکار تلفنی و متنی به زبان فارسی متصل به اطلاعات زنده دیتابیس.",
            "description_en": "پاسخ‌گویی خودکار تلفنی و متنی به زبان فارسی متصل به اطلاعات زنده دیتابیس.",
        },
        {
            "title": "دفترچه پزشکان با کد یکتای کسب‌وکار و شرح تخصص",
            "title_en": "Doctor directory with unique business codes & specialty descriptions",
            "description": "ثبت کد کسب‌وکار یکتا (مانند BIZ-DOC-1001) و شرح دقیق تخصص هر پزشک برای ارجاع و جستجوی دقیق.",
            "description_en": "Maintains a unique business code (e.g. BIZ-DOC-1001) and detailed specialty descriptions for accurate triage.",
        },
        {
            "title": "رزرو، اعتبارسنجی و لغو تراکنشی نوبت‌ها",
            "title_en": "Transactional appointment booking & cancellation",
            "description": "کنترل ظرفیت، بررسی کد ملی ۱۰ رقمی، جلوگیری از نوبت تکراری و صدور کد پیگیری NOBAT.",
            "description_en": "Enforces atomic slot capacity, Iranian national ID validation, duplicate guards, and NOBAT tracking codes.",
        },
        {
            "title": "شناسایی بیمار و اصلاح مشخصات پرونده",
            "title_en": "Returning patient lookup & name updates",
            "description": "تشخیص تماس‌گیرنده از روی شماره موبایل یا کد ملی و امکان ویرایش نام در حین مکالمه.",
            "description_en": "Recognizes callers by phone/national ID and persists patient name corrections directly to SQLite.",
        },
        {
            "title": "وب‌سرویس REST JSON (/api/v1)",
            "title_en": "RESTful JSON Web Service (/api/v1)",
            "description": "ذخیره، جستجو، ویرایش و حذف اطلاعات پزشکان، نوبت‌ها، بیماران و کاربردهای سرور از طریق HTTP.",
            "description_en": "Stores, queries, updates, and manages doctors, slots, bookings, patients, and service metadata over HTTP.",
        },
    ],
}

_ENGLISH_COLUMNS = {
    "doctors": ("name", "specialty", "specialty_description", "branch", "address", "bio"),
    "slots": ("day_name", "jalali_date", "time_str"),
    "patients": ("first_name", "last_name"),
    "bookings": ("visit_type",),
}

_VISIT_TYPES = {
    "اول": "First visit",
    "مجدد": "Follow-up",
}


def _canonical_visit_type(visit_type: str) -> str:
    normalized = visit_type.casefold().replace("-", " ")
    if normalized in {"first", "first visit", "initial", "initial visit"}:
        return "اول"
    if normalized in {"follow up", "follow up visit", "returning"}:
        return "مجدد"
    return visit_type


def _latin_name(name: str) -> str | None:
    # Keep spellings supplied in Latin script, including accented letters.
    return name if re.search(r"[A-Za-z]", name) and not re.search(r"[\u0600-\u06ff]", name) else None


def _patient_name_fields(name: str, patient: sqlite3.Row | None, field: str) -> tuple[str, str | None]:
    english = _latin_name(name)
    if patient is None:
        return name, english
    stored = patient[field]
    stored_english = patient[f"{field}_en"] or _latin_name(stored)
    if english and not _latin_name(stored):
        return stored, english
    return name, english or stored_english


SEED_SLOTS = [
    # Dr. Mohammadi
    ("SLOT-101", "dr-mohammadi", "۲۷ آبان ۱۴۰۵", "شنبه", "۱۰:۰۰", 1, 0, "OPEN"),
    ("SLOT-102", "dr-mohammadi", "۲۷ آبان ۱۴۰۵", "شنبه", "۱۰:۳۰", 1, 1, "FULL"),
    ("SLOT-103", "dr-mohammadi", "۲۷ آبان ۱۴۰۵", "شنبه", "۱۱:۰۰", 1, 0, "OPEN"),
    ("SLOT-104", "dr-mohammadi", "۲۸ آبان ۱۴۰۵", "یکشنبه", "۱۶:۰۰", 1, 0, "OPEN"),
    ("SLOT-105", "dr-mohammadi", "۲۸ آبان ۱۴۰۵", "یکشنبه", "۱۷:۰۰", 1, 0, "OPEN"),
    ("SLOT-106", "dr-mohammadi", "۲۹ آبان ۱۴۰۵", "دوشنبه", "۰۹:۳۰", 1, 0, "OPEN"),
    # Dr. Rezaei
    ("SLOT-201", "dr-rezaei", "۲۷ آبان ۱۴۰۵", "شنبه", "۱۴:۰۰", 1, 0, "OPEN"),
    ("SLOT-202", "dr-rezaei", "۲۸ آبان ۱۴۰۵", "یکشنبه", "۱۵:۰۰", 1, 0, "OPEN"),
    ("SLOT-203", "dr-rezaei", "۳۰ آبان ۱۴۰۵", "سه‌شنبه", "۱۱:۳۰", 1, 0, "OPEN"),
    # Dr. Karimi
    ("SLOT-301", "dr-karimi", "۲۸ آبان ۱۴۰۵", "یکشنبه", "۱۰:۰۰", 1, 0, "OPEN"),
    ("SLOT-302", "dr-karimi", "۱ آذر ۱۴۰۵", "چهارشنبه", "۱۶:۳۰", 1, 0, "OPEN"),
]


class ClinicDatabase:
    """Thread-safe SQLite backend and deterministic tool dispatcher for clinic bookings."""

    def __init__(self, db_path: str | Path = DEFAULT_DB_PATH, *, exon_bridge: Any = _UNSET) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.Lock()
        self.exon_bridge = ExonBridgeClient.from_env() if exon_bridge is _UNSET else exon_bridge
        self._init_schema()
        self.seed_if_empty()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS doctors (
                        doctor_id TEXT PRIMARY KEY,
                        business_code TEXT UNIQUE NOT NULL,
                        name TEXT NOT NULL,
                        specialty TEXT NOT NULL,
                        specialty_description TEXT NOT NULL DEFAULT '',
                        branch TEXT NOT NULL,
                        address TEXT NOT NULL,
                        visit_fee_toman INTEGER NOT NULL,
                        bio TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS server_info (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        service_name TEXT NOT NULL,
                        service_name_en TEXT NOT NULL,
                        summary TEXT NOT NULL,
                        summary_en TEXT NOT NULL,
                        capabilities_json TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS slots (
                        slot_id TEXT PRIMARY KEY,
                        doctor_id TEXT NOT NULL,
                        jalali_date TEXT NOT NULL,
                        day_name TEXT NOT NULL,
                        time_str TEXT NOT NULL,
                        capacity INTEGER NOT NULL DEFAULT 1,
                        booked_count INTEGER NOT NULL DEFAULT 0,
                        status TEXT NOT NULL CHECK (status IN ('OPEN', 'FULL')),
                        FOREIGN KEY (doctor_id) REFERENCES doctors(doctor_id)
                    );

                    CREATE TABLE IF NOT EXISTS patients (
                        patient_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        first_name TEXT NOT NULL,
                        last_name TEXT NOT NULL,
                        national_id TEXT UNIQUE NOT NULL,
                        phone TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS bookings (
                        booking_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        tracking_code TEXT UNIQUE NOT NULL,
                        slot_id TEXT NOT NULL,
                        doctor_id TEXT NOT NULL,
                        patient_id INTEGER NOT NULL,
                        caller_phone TEXT NOT NULL,
                        visit_type TEXT NOT NULL,
                        status TEXT NOT NULL CHECK (status IN ('CONFIRMED', 'CANCELLED')),
                        created_at TEXT NOT NULL,
                        FOREIGN KEY (slot_id) REFERENCES slots(slot_id),
                        FOREIGN KEY (doctor_id) REFERENCES doctors(doctor_id),
                        FOREIGN KEY (patient_id) REFERENCES patients(patient_id)
                    );

                    CREATE TABLE IF NOT EXISTS tool_logs (
                        log_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        tool_name TEXT NOT NULL,
                        args_json TEXT NOT NULL,
                        result_summary TEXT NOT NULL,
                        latency_ms REAL NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    """
                )
                conn.execute("BEGIN IMMEDIATE")
                self._migrate_english_fields(conn)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    @staticmethod
    def _migrate_english_fields(conn: sqlite3.Connection) -> None:
        """Add English fields, unique business_code, specialty_description, and server_info safely."""
        doc_cols = {row["name"] for row in conn.execute("PRAGMA table_info(doctors)")}
        if "business_code" not in doc_cols:
            conn.execute("ALTER TABLE doctors ADD COLUMN business_code TEXT")
        if "specialty_description" not in doc_cols:
            conn.execute("ALTER TABLE doctors ADD COLUMN specialty_description TEXT NOT NULL DEFAULT ''")

        for table, fields in _ENGLISH_COLUMNS.items():
            columns = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
            for field in fields:
                if f"{field}_en" not in columns:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {field}_en TEXT")

        seed_code_by_id = {row[0]: row[1] for row in SEED_DOCTORS}
        for doctor_id, business_code, name, specialty, spec_desc, branch, address, _, bio in SEED_DOCTORS:
            conn.execute(
                "UPDATE doctors SET business_code = ? WHERE doctor_id = ? AND COALESCE(business_code, '') = ''",
                (business_code, doctor_id),
            )
            conn.execute(
                "UPDATE doctors SET specialty_description = ? WHERE doctor_id = ? AND COALESCE(specialty_description, '') = ''",
                (spec_desc, doctor_id),
            )
            for field, fa, en in zip(
                _ENGLISH_COLUMNS["doctors"],
                (name, specialty, spec_desc, branch, address, bio),
                DOCTOR_ENGLISH[doctor_id],
            ):
                conn.execute(
                    f"UPDATE doctors SET {field}_en = ? "
                    f"WHERE doctor_id = ? AND {field} = ? AND COALESCE({field}_en, '') = ''",
                    (en, doctor_id, fa),
                )

        existing_codes = {
            str(r["business_code"]).upper()
            for r in conn.execute("SELECT business_code FROM doctors WHERE COALESCE(business_code, '') != ''").fetchall()
        }
        next_seq = 1001
        for row in conn.execute("SELECT doctor_id FROM doctors WHERE COALESCE(business_code, '') = '' ORDER BY doctor_id").fetchall():
            candidate = seed_code_by_id.get(row["doctor_id"])
            while not candidate or candidate.upper() in existing_codes:
                candidate = f"BIZ-DOC-{next_seq}"
                next_seq += 1
            existing_codes.add(candidate.upper())
            conn.execute("UPDATE doctors SET business_code = ? WHERE doctor_id = ?", (candidate, row["doctor_id"]))

        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_doctors_business_code ON doctors(business_code)")

        if conn.execute("SELECT COUNT(*) FROM server_info").fetchone()[0] == 0:
            conn.execute(
                """
                INSERT INTO server_info (id, service_name, service_name_en, summary, summary_en, capabilities_json, updated_at)
                VALUES (1, ?, ?, ?, ?, ?, ?)
                """,
                (
                    DEFAULT_SERVER_INFO["service_name"],
                    DEFAULT_SERVER_INFO["service_name_en"],
                    DEFAULT_SERVER_INFO["summary"],
                    DEFAULT_SERVER_INFO["summary_en"],
                    json.dumps(DEFAULT_SERVER_INFO["capabilities"], ensure_ascii=False),
                    _utc_now_iso(),
                ),
            )

        slots = conn.execute(
            """
            SELECT * FROM slots WHERE COALESCE(day_name_en, '') = ''
                OR COALESCE(jalali_date_en, '') = '' OR COALESCE(time_str_en, '') = ''
            """
        ).fetchall()
        for slot in slots:
            days = slot["day_name_en"] or english_weekday(slot["day_name"])
            date = slot["jalali_date_en"] or english_jalali_date(slot["jalali_date"])
            hours = slot["time_str_en"] or normalize_digits(slot["time_str"])
            if (days, date, hours) != (slot["day_name_en"], slot["jalali_date_en"], slot["time_str_en"]):
                conn.execute(
                    "UPDATE slots SET day_name_en = ?, jalali_date_en = ?, time_str_en = ? WHERE slot_id = ?",
                    (days, date, hours, slot["slot_id"]),
                )

        patients = conn.execute(
            "SELECT * FROM patients WHERE COALESCE(first_name_en, '') = '' OR COALESCE(last_name_en, '') = ''"
        ).fetchall()
        for patient in patients:
            first = patient["first_name_en"] or _latin_name(patient["first_name"])
            last = patient["last_name_en"] or _latin_name(patient["last_name"])
            if patient["national_id"] == "0012345678" and (patient["first_name"], patient["last_name"]) == ("امیر", "حسینی"):
                first, last = first or "Amir", last or "Hosseini"
            if (first, last) != (patient["first_name_en"], patient["last_name_en"]):
                conn.execute(
                    "UPDATE patients SET first_name_en = ?, last_name_en = ? WHERE patient_id = ?",
                    (first, last, patient["patient_id"]),
                )

        for booking in conn.execute("SELECT booking_id, visit_type FROM bookings WHERE COALESCE(visit_type_en, '') = ''").fetchall():
            label = _VISIT_TYPES.get(_canonical_visit_type(booking["visit_type"]))
            if label:
                conn.execute(
                    "UPDATE bookings SET visit_type_en = ? WHERE booking_id = ?",
                    (label, booking["booking_id"]),
                )

    def _seed_locked(self, conn: sqlite3.Connection) -> None:
        now = _utc_now_iso()
        conn.executemany(
            """
            INSERT INTO doctors (doctor_id, business_code, name, specialty, specialty_description,
                                 branch, address, visit_fee_toman, bio,
                                 name_en, specialty_en, specialty_description_en, branch_en, address_en, bio_en)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [(*doctor, *DOCTOR_ENGLISH[doctor[0]]) for doctor in SEED_DOCTORS],
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO server_info (id, service_name, service_name_en, summary, summary_en, capabilities_json, updated_at)
            VALUES (1, ?, ?, ?, ?, ?, ?)
            """,
            (
                DEFAULT_SERVER_INFO["service_name"],
                DEFAULT_SERVER_INFO["service_name_en"],
                DEFAULT_SERVER_INFO["summary"],
                DEFAULT_SERVER_INFO["summary_en"],
                json.dumps(DEFAULT_SERVER_INFO["capabilities"], ensure_ascii=False),
                now,
            ),
        )
        conn.executemany(
            """
            INSERT INTO slots (slot_id, doctor_id, jalali_date, day_name, time_str, capacity,
                               booked_count, status, day_name_en, jalali_date_en, time_str_en)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [(*slot, english_weekday(slot[3]), english_jalali_date(slot[2]), normalize_digits(slot[4])) for slot in SEED_SLOTS],
        )
        cur = conn.execute(
            """
            INSERT INTO patients (first_name, last_name, national_id, phone, created_at, first_name_en, last_name_en)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            ("امیر", "حسینی", "0012345678", "09121112233", now, "Amir", "Hosseini"),
        )
        patient_id = cur.lastrowid
        conn.execute(
            """
            INSERT INTO bookings (tracking_code, slot_id, doctor_id, patient_id, caller_phone,
                                  visit_type, status, created_at, visit_type_en)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("NOBAT-1001", "SLOT-102", "dr-mohammadi", patient_id, "09121112233", "اول", "CONFIRMED", now, "First visit"),
        )

    def seed_if_empty(self) -> None:
        """Populate initial showcase clinic data if the doctors table is empty."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                count = conn.execute("SELECT COUNT(*) FROM doctors").fetchone()[0]
                if count == 0:
                    self._seed_locked(conn)
                conn.commit()
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def reset_demo_data(self, *, language: Language = "fa") -> dict[str, Any]:
        """Reset all clinic tables and tool logs back to the initial showcase state."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("DELETE FROM bookings")
                conn.execute("DELETE FROM patients")
                conn.execute("DELETE FROM slots")
                conn.execute("DELETE FROM doctors")
                conn.execute("DELETE FROM tool_logs")
                conn.execute(
                    "DELETE FROM sqlite_sequence WHERE name IN ('patients', 'bookings', 'tool_logs')"
                )
                self._seed_locked(conn)
                conn.execute("COMMIT")
                return {
                    "status": "RESET_OK",
                    "message": tr(language, "دیتابیس آزمایشی کلینیک به وضعیت اولیه بازنشانی شد.", "The clinic demo database has been reset."),
                }
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    @staticmethod
    def _row_to_slot(row: sqlite3.Row, language: Language = "fa") -> dict[str, Any]:
        d = localized_record(dict(row), language)
        at = tr(language, "ساعت", "at")
        d["full_date_label"] = f"{d['day_name']} {d['jalali_date']} {at} {d['time_str']}"
        d["remaining_capacity"] = max(0, int(d["capacity"]) - int(d["booked_count"]))
        return d

    def _find_matching_doctors(
        self,
        conn: sqlite3.Connection,
        query: str,
    ) -> list[dict[str, Any]]:
        rows = [dict(r) for r in conn.execute("SELECT * FROM doctors ORDER BY doctor_id").fetchall()]
        norm_query = normalize_persian_text(query)
        if not norm_query:
            return rows

        stripped = re.sub(r"^(?:دکتر|آقای دکتر|خانم دکتر|dr\.?|doctor)\s+", "", norm_query).strip()
        terms = {norm_query, stripped} - {""}

        matches: list[dict[str, Any]] = []
        for doc in rows:
            haystack = " ".join(
                normalize_persian_text(doc.get(field))
                for field in (
                    "doctor_id",
                    "business_code",
                    "name",
                    "name_en",
                    "specialty",
                    "specialty_en",
                    "specialty_description",
                    "specialty_description_en",
                    "branch",
                    "branch_en",
                )
            )
            if any(term in haystack for term in terms) or terms.intersection(DOCTOR_ALIASES.get(doc["doctor_id"], ())):
                matches.append(doc)
        return matches

    def search_doctors(self, query: str = "", *, language: Language = "fa") -> dict[str, Any]:
        """Search clinic doctors by name, specialty, or branch."""
        with self._lock:
            conn = self._connect()
            try:
                matches = [localized_record(doc, language) for doc in self._find_matching_doctors(conn, query)]
                if not matches and query:
                    all_docs = [localized_record(doc, language) for doc in self._find_matching_doctors(conn, "")]
                    return {
                        "found": False,
                        "query": query,
                        "doctors": [],
                        "available_doctors": all_docs,
                        "message": tr(language, f"پزشکی با مشخصات «{query}» یافت نشد. لیست پزشکان کلینیک پیوست شده است.", f"No doctor matched “{query}”. The clinic's doctor list is included."),
                    }
                return {
                    "found": len(matches) > 0,
                    "query": query,
                    "count": len(matches),
                    "doctors": matches,
                }
            finally:
                conn.close()

    def get_available_slots(
        self,
        doctor_query: str = "دکتر محمدی",
        day_filter: str = "",
        *,
        language: Language = "fa",
    ) -> dict[str, Any]:
        """Return open (and full, clearly marked) slots for the requested doctor."""
        with self._lock:
            conn = self._connect()
            try:
                effective_query = (doctor_query or "").strip() or tr(language, "دکتر محمدی", "Dr. Mohammadi")
                doctors = self._find_matching_doctors(conn, effective_query)
                if not doctors:
                    all_docs = [localized_record(doc, language) for doc in self._find_matching_doctors(conn, "")]
                    return {
                        "found_doctor": False,
                        "doctor_query": effective_query,
                        "available_doctors": all_docs,
                        "open_slots": [],
                        "full_slots": [],
                        "message": tr(language, f"پزشک «{effective_query}» در سیستم یافت نشد.", f"No doctor matched “{effective_query}”."),
                    }

                doctor = localized_record(doctors[0], language)
                rows = conn.execute(
                    "SELECT * FROM slots WHERE doctor_id = ? ORDER BY slot_id",
                    (doctor["doctor_id"],),
                ).fetchall()
                all_slots = [self._row_to_slot(row, language) for row in rows]

                norm_day = normalize_persian_text(english_weekday(day_filter) or day_filter)
                filtered_slots = all_slots
                filter_matched = True
                if norm_day:
                    day_matches = [
                        slot
                        for row, slot in zip(rows, all_slots)
                        if any(
                            contains_phrase(candidate, norm_day)
                            for candidate in (
                                normalize_persian_text(" ".join(row[field] or "" for field in fields))
                                for fields in (("day_name", "jalali_date", "time_str"), ("day_name_en", "jalali_date_en", "time_str_en"))
                            )
                            if candidate
                        )
                    ]
                    if day_matches:
                        filtered_slots = day_matches
                    else:
                        filter_matched = False

                open_slots = [s for s in filtered_slots if s["status"] == "OPEN" and s["remaining_capacity"] > 0]
                full_slots = [s for s in filtered_slots if s["status"] != "OPEN" or s["remaining_capacity"] <= 0]
                all_open = [s for s in all_slots if s["status"] == "OPEN" and s["remaining_capacity"] > 0]

                return {
                    "found_doctor": True,
                    "doctor": doctor,
                    "day_filter": day_filter,
                    "day_filter_matched": filter_matched,
                    "open_slots": open_slots,
                    "full_slots": full_slots,
                    "other_open_slots": all_open if not filter_matched else [],
                    "message": (
                        tr(language, f"{len(open_slots)} نوبت آزاد برای {doctor['name']} موجود است.", f"{len(open_slots)} open slots are available with {doctor['name']}.")
                        if filter_matched
                        else tr(language, f"در بازه «{day_filter}» نوبتی یافت نشد؛ سایر نوبت‌های آزاد {doctor['name']} در other_open_slots آمده است.", f"No slots matched “{day_filter}”. See other_open_slots for other times with {doctor['name']}.")
                    ),
                }
            finally:
                conn.close()

    def doctor_id_for_slot(self, slot_id: str) -> str:
        """Return the clinician for a quoted slot ID."""
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT doctor_id FROM slots WHERE UPPER(slot_id) = ?", (slot_id.upper(),)
                ).fetchone()
                return row["doctor_id"] if row is not None else ""
            finally:
                conn.close()

    def lookup_patient(
        self,
        phone: str = "",
        national_id: str = "",
        default_caller_phone: str = "",
        *,
        language: Language = "fa",
    ) -> dict[str, Any]:
        """Find a patient profile and existing bookings by Caller ID phone or National ID."""
        norm_phone = normalize_phone(phone or default_caller_phone)
        norm_nid = re.sub(r"[\s\-_.]+", "", normalize_digits(national_id))

        with self._lock:
            conn = self._connect()
            try:
                patient_row = None
                if norm_nid:
                    patient_row = conn.execute(
                        "SELECT * FROM patients WHERE national_id = ?",
                        (norm_nid,),
                    ).fetchone()
                if patient_row is None and norm_phone:
                    patient_row = conn.execute(
                        "SELECT * FROM patients WHERE phone = ?",
                        (norm_phone,),
                    ).fetchone()

                if patient_row is None:
                    return {
                        "found": False,
                        "searched_phone": norm_phone,
                        "searched_national_id": norm_nid,
                        "message": tr(language, "بیمار در سیستم ثبت نشده است (بیمار جدید).", "No patient record was found."),
                    }

                patient = localized_record(dict(patient_row), language)
                booking_rows = conn.execute(
                    """
                    SELECT b.tracking_code, b.status, b.visit_type, b.visit_type_en, b.created_at,
                           s.slot_id, s.day_name, s.jalali_date, s.time_str,
                           s.day_name_en, s.jalali_date_en, s.time_str_en,
                           d.doctor_id, d.name AS doctor_name, d.name_en AS doctor_name_en,
                           d.specialty, d.specialty_en, d.branch, d.branch_en
                    FROM bookings b
                    JOIN slots s ON s.slot_id = b.slot_id
                    JOIN doctors d ON d.doctor_id = b.doctor_id
                    WHERE b.patient_id = ?
                    ORDER BY b.booking_id DESC
                    """,
                    (patient["patient_id"],),
                ).fetchall()

                return {
                    "found": True,
                    "patient": patient,
                    "bookings": [localized_record(dict(row), language) for row in booking_rows],
                    "message": tr(
                        language,
                        f"پرونده بیمار قبلی یافت شد: {patient['first_name']} {patient['last_name']} (شماره {patient['phone']}).",
                        f"Patient record found for {patient['first_name']} {patient['last_name']} (phone {patient['phone']}).",
                    ),
                }
            finally:
                conn.close()

    def validate_booking_info(
        self,
        slot_id: str,
        first_name: str,
        last_name: str,
        national_id: str,
        phone: str = "",
        default_caller_phone: str = "",
        *,
        language: Language = "fa",
    ) -> dict[str, Any]:
        """Validate slot capacity, patient name, National ID, and duplicate booking constraints."""
        norm_slot_id = normalize_digits(slot_id).strip().upper()
        clean_first = (first_name or "").strip()
        clean_last = (last_name or "").strip()
        nid_check = validate_iranian_national_id(national_id, language=language)
        norm_phone = normalize_phone(phone or default_caller_phone)

        issues: list[str] = []
        if not clean_first or not clean_last:
            issues.append(tr(language, "نام و نام خانوادگی بیمار باید کامل وارد شود.", "Please provide the patient's first and last name."))
        if not nid_check["valid"]:
            issues.append(nid_check["reason"])
        if not norm_phone:
            issues.append(tr(language, "شماره تماس بیمار مشخص نیست.", "Please provide the patient's phone number."))

        with self._lock:
            conn = self._connect()
            try:
                slot_row = conn.execute(
                    """
                    SELECT s.*, d.name AS doctor_name, d.name_en AS doctor_name_en,
                           d.specialty, d.specialty_en, d.branch, d.branch_en,
                           d.address, d.address_en, d.visit_fee_toman
                    FROM slots s
                    JOIN doctors d ON d.doctor_id = s.doctor_id
                    WHERE UPPER(s.slot_id) = ?
                    """,
                    (norm_slot_id,),
                ).fetchone()

                if slot_row is None:
                    issues.append(tr(language, f"شناسه نوبت {norm_slot_id} در سیستم وجود ندارد.", f"Slot {norm_slot_id} was not found."))
                    return {
                        "valid": False,
                        "issues": issues,
                        "message": tr(language, "نوبت انتخاب‌شده معتبر نیست.", "The selected slot is invalid."),
                    }

                slot_info = self._row_to_slot(slot_row, language)
                if slot_info["status"] != "OPEN" or slot_info["remaining_capacity"] <= 0:
                    alt_rows = conn.execute(
                        "SELECT * FROM slots WHERE doctor_id = ? AND status = 'OPEN' ORDER BY slot_id",
                        (slot_info["doctor_id"],),
                    ).fetchall()
                    label = slot_info["full_date_label"]
                    issues.append(tr(language, f"ظرفیت نوبت {label} تکمیل شده است.", f"The slot on {label} is full."))
                    return {
                        "valid": False,
                        "issues": issues,
                        "slot": slot_info,
                        "alternative_open_slots": [self._row_to_slot(row, language) for row in alt_rows],
                        "message": tr(language, "این زمان قبلاً رزرو شده است؛ لطفاً یکی از زمان‌های جایگزین را پیشنهاد دهید.", "That slot is already booked. Please offer one of the alternative times."),
                    }

                if nid_check["valid"]:
                    dup_row = conn.execute(
                        """
                        SELECT b.tracking_code, s.slot_id, s.day_name, s.jalali_date, s.time_str
                        FROM bookings b
                        JOIN patients p ON p.patient_id = b.patient_id
                        JOIN slots s ON s.slot_id = b.slot_id
                        WHERE p.national_id = ? AND b.doctor_id = ? AND s.jalali_date = ? AND b.status = 'CONFIRMED'
                        """,
                        (nid_check["normalized"], slot_info["doctor_id"], slot_row["jalali_date"]),
                    ).fetchone()
                    if dup_row is not None:
                        date, code = slot_info["jalali_date"], dup_row["tracking_code"]
                        issues.append(tr(
                            language,
                            f"بیمار با این کد ملی در تاریخ {date} قبلاً نوبت فعال دارد (کد پیگیری: {code}).",
                            f"This patient already has an active appointment on {date} (tracking code {code}).",
                        ))

                if issues:
                    return {
                        "valid": False,
                        "issues": issues,
                        "national_id_check": nid_check,
                        "slot": slot_info,
                        "message": tr(language, "لطفاً موارد ناقص یا خطاها را برطرف کنید.", "Please correct the missing or invalid information."),
                    }

                summary = {
                    "slot_id": slot_info["slot_id"],
                    "doctor_name": slot_info["doctor_name"],
                    "specialty": slot_info["specialty"],
                    "branch": slot_info["branch"],
                    "address": slot_info["address"],
                    "date": f"{slot_info['day_name']} {slot_info['jalali_date']}",
                    "time": slot_info["time_str"],
                    "visit_fee_toman": slot_info["visit_fee_toman"],
                    "patient_name": f"{clean_first} {clean_last}",
                    "national_id": nid_check["normalized"],
                    "phone": norm_phone,
                }
                return {
                    "valid": True,
                    "ready_for_confirmation": True,
                    "national_id_check": nid_check,
                    "summary": summary,
                    "message": tr(
                        language,
                        "همه اطلاعات معتبر و ظرفیت آزاد است. حتماً خلاصه رزرو را برای بیمار بخوانید و "
                        "تأیید نهایی (بله/تأیید) بگیرید، سپس book_appointment را با confirmed_by_patient=True فراخوانی کنید.",
                        "The details are valid and the slot is open. Read back the summary and get explicit confirmation "
                        "before calling book_appointment with confirmed_by_patient=True.",
                    ),
                }
            finally:
                conn.close()

    def book_appointment(
        self,
        slot_id: str,
        first_name: str,
        last_name: str,
        national_id: str,
        phone: str = "",
        visit_type: str = "اول",
        confirmed_by_patient: bool = False,
        default_caller_phone: str = "",
        *,
        language: Language = "fa",
    ) -> dict[str, Any]:
        """Atomically verify capacity, upsert patient, and create a confirmed booking."""
        if not confirmed_by_patient:
            return {
                "booked": False,
                "status": "NEEDS_CONFIRMATION",
                "message": tr(
                    language,
                    "ثبت نوبت بدون تأیید نهایی بیمار مجاز نیست. ابتدا خلاصه نوبت را به بیمار اعلام کرده "
                    "و پس از تأیید صریح بیمار، دوباره با confirmed_by_patient=True درخواست ثبت را ارسال کنید.",
                    "Read back the booking summary and obtain explicit patient confirmation "
                    "before retrying with confirmed_by_patient=True.",
                ),
            }

        norm_slot_id = normalize_digits(slot_id).strip().upper()
        clean_first = (first_name or "").strip()
        clean_last = (last_name or "").strip()
        if not clean_first or not clean_last:
            return {
                "booked": False,
                "status": "FAILED_VALIDATION",
                "message": tr(language, "نام و نام خانوادگی بیمار الزامی است.", "The patient's first and last name are required."),
            }

        nid_check = validate_iranian_national_id(national_id, language=language)
        if not nid_check["valid"]:
            return {
                "booked": False,
                "status": "FAILED_INVALID_NATIONAL_ID",
                "message": nid_check["reason"],
            }
        norm_nid = nid_check["normalized"]
        norm_phone = normalize_phone(phone or default_caller_phone) or "09120000000"
        clean_visit_type = _canonical_visit_type((visit_type or "").strip() or "اول")
        visit_type_en = _VISIT_TYPES.get(clean_visit_type)

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")

                slot_row = conn.execute(
                    """
                    SELECT s.*, d.name AS doctor_name, d.name_en AS doctor_name_en,
                           d.specialty, d.specialty_en, d.branch, d.branch_en,
                           d.address, d.address_en, d.visit_fee_toman
                    FROM slots s
                    JOIN doctors d ON d.doctor_id = s.doctor_id
                    WHERE UPPER(s.slot_id) = ?
                    """,
                    (norm_slot_id,),
                ).fetchone()

                if slot_row is None:
                    conn.execute("ROLLBACK")
                    return {
                        "booked": False,
                        "status": "FAILED_SLOT_NOT_FOUND",
                        "message": tr(language, f"شناسه نوبت {norm_slot_id} یافت نشد.", f"Slot {norm_slot_id} was not found."),
                    }

                slot_info = self._row_to_slot(slot_row, language)
                existing_patient = conn.execute(
                    "SELECT * FROM patients WHERE national_id = ?",
                    (norm_nid,),
                ).fetchone()

                if existing_patient is not None:
                    patient_id = existing_patient["patient_id"]
                    # Idempotency check: same patient + same slot already confirmed.
                    same_slot_booking = conn.execute(
                        """
                        SELECT tracking_code, created_at
                        FROM bookings
                        WHERE patient_id = ? AND slot_id = ? AND status = 'CONFIRMED'
                        """,
                        (patient_id, slot_info["slot_id"]),
                    ).fetchone()
                    if same_slot_booking is not None:
                        conn.execute("ROLLBACK")
                        code = same_slot_booking["tracking_code"]
                        return {
                            "booked": True,
                            "status": "ALREADY_BOOKED_IDEMPOTENT",
                            "tracking_code": code,
                            "booking": {
                                "tracking_code": code,
                                "slot_id": slot_info["slot_id"],
                                "doctor_name": slot_info["doctor_name"],
                                "date": f"{slot_info['day_name']} {slot_info['jalali_date']}",
                                "time": slot_info["time_str"],
                                "patient_name": f"{clean_first} {clean_last}",
                                "national_id": norm_nid,
                                "phone": norm_phone,
                            },
                            "message": tr(
                                language,
                                f"این نوبت قبلاً برای همین بیمار با کد پیگیری {code} ثبت شده است.",
                                f"This appointment was already booked for the same patient (tracking code {code}).",
                            ),
                        }

                    # Prevent duplicate same-day booking with the same doctor.
                    same_day_booking = conn.execute(
                        """
                        SELECT b.tracking_code, s.time_str, s.time_str_en
                        FROM bookings b
                        JOIN slots s ON s.slot_id = b.slot_id
                        WHERE b.patient_id = ? AND b.doctor_id = ? AND s.jalali_date = ? AND b.status = 'CONFIRMED'
                        """,
                        (patient_id, slot_info["doctor_id"], slot_row["jalali_date"]),
                    ).fetchone()
                    if same_day_booking is not None:
                        conn.execute("ROLLBACK")
                        existing = localized_record(dict(same_day_booking), language)
                        code, hours = existing["tracking_code"], existing["time_str"]
                        date, doctor = slot_info["jalali_date"], slot_info["doctor_name"]
                        return {
                            "booked": False,
                            "status": "FAILED_DUPLICATE_SAME_DAY",
                            "existing_tracking_code": code,
                            "message": tr(
                                language,
                                f"بیمار در تاریخ {date} قبلاً نزد {doctor} ساعت {hours} نوبت فعال دارد (کد پیگیری: {code}).",
                                f"This patient already has an active appointment with {doctor} on {date} at {hours} (tracking code {code}).",
                            ),
                        }

                # Live capacity re-check before writing.
                if slot_info["status"] != "OPEN" or int(slot_info["booked_count"]) >= int(slot_info["capacity"]):
                    alt_rows = conn.execute(
                        "SELECT * FROM slots WHERE doctor_id = ? AND status = 'OPEN' AND booked_count < capacity ORDER BY slot_id",
                        (slot_info["doctor_id"],),
                    ).fetchall()
                    conn.execute("ROLLBACK")
                    return {
                        "booked": False,
                        "status": "FAILED_SLOT_FULL",
                        "alternative_open_slots": [self._row_to_slot(row, language) for row in alt_rows],
                        "message": tr(
                            language,
                            f"متأسفانه نوبت {slot_info['full_date_label']} هم‌اکنون تکمیل شد. "
                            "زمان‌های آزاد جایگزین در alternative_open_slots برگردانده شد.",
                            f"The slot on {slot_info['full_date_label']} just filled up. See alternative_open_slots for other times.",
                        ),
                    }

                now = _utc_now_iso()
                first, first_en = _patient_name_fields(clean_first, existing_patient, "first_name")
                last, last_en = _patient_name_fields(clean_last, existing_patient, "last_name")
                if existing_patient is None:
                    cur = conn.execute(
                        """
                        INSERT INTO patients (first_name, last_name, national_id, phone, created_at,
                                              first_name_en, last_name_en)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (first, last, norm_nid, norm_phone, now, first_en, last_en),
                    )
                    patient_id = cur.lastrowid
                else:
                    patient_id = existing_patient["patient_id"]
                    conn.execute(
                        """
                        UPDATE patients
                        SET first_name = ?, last_name = ?, phone = ?, first_name_en = ?, last_name_en = ?
                        WHERE patient_id = ?
                        """,
                        (first, last, norm_phone, first_en, last_en, patient_id),
                    )

                new_booked_count = int(slot_info["booked_count"]) + 1
                new_slot_status = "FULL" if new_booked_count >= int(slot_info["capacity"]) else "OPEN"
                conn.execute(
                    "UPDATE slots SET booked_count = ?, status = ? WHERE slot_id = ?",
                    (new_booked_count, new_slot_status, slot_info["slot_id"]),
                )

                next_num = 1001 + conn.execute("SELECT COUNT(*) FROM bookings").fetchone()[0]
                tracking_code = f"NOBAT-{next_num}"
                while conn.execute(
                    "SELECT 1 FROM bookings WHERE tracking_code = ?",
                    (tracking_code,),
                ).fetchone():
                    next_num += 1
                    tracking_code = f"NOBAT-{next_num}"

                conn.execute(
                    """
                    INSERT INTO bookings (tracking_code, slot_id, doctor_id, patient_id, caller_phone,
                                          visit_type, status, created_at, visit_type_en)
                    VALUES (?, ?, ?, ?, ?, ?, 'CONFIRMED', ?, ?)
                    """,
                    (
                        tracking_code,
                        slot_info["slot_id"],
                        slot_info["doctor_id"],
                        patient_id,
                        norm_phone,
                        clean_visit_type,
                        now,
                        visit_type_en,
                    ),
                )
                conn.execute("COMMIT")

                booking_record = {
                    "tracking_code": tracking_code,
                    "slot_id": slot_info["slot_id"],
                    "doctor_id": slot_info["doctor_id"],
                    "doctor_name": slot_info["doctor_name"],
                    "specialty": slot_info["specialty"],
                    "branch": slot_info["branch"],
                    "address": slot_info["address"],
                    "date": f"{slot_info['day_name']} {slot_info['jalali_date']}",
                    "time": slot_info["time_str"],
                    "visit_fee_toman": slot_info["visit_fee_toman"],
                    "patient_name": f"{clean_first} {clean_last}",
                    "national_id": norm_nid,
                    "phone": norm_phone,
                    "visit_type": tr(language, clean_visit_type, visit_type_en or clean_visit_type),
                    "visit_type_en": visit_type_en,
                    "status": "CONFIRMED",
                }
                return {
                    "booked": True,
                    "status": "CONFIRMED",
                    "tracking_code": tracking_code,
                    "booking": booking_record,
                    "message": tr(
                        language,
                        f"نوبت با موفقیت در دیتابیس ثبت قطعی شد. کد پیگیری: {tracking_code}",
                        f"Your appointment is confirmed. Tracking code: {tracking_code}.",
                    ),
                }
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def cancel_booking(self, tracking_code: str, *, language: Language = "fa") -> dict[str, Any]:
        """Cancel a confirmed booking by tracking code and release its slot capacity."""
        clean_code = normalize_digits(tracking_code).strip().upper()
        if not clean_code:
            return {
                "cancelled": False,
                "status": "INVALID_CODE",
                "message": tr(language, "کد پیگیری نامعتبر است.", "The tracking code is invalid."),
            }

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    """
                    SELECT b.*, s.capacity, s.booked_count, s.day_name, s.jalali_date, s.time_str,
                           s.day_name_en, s.jalali_date_en, s.time_str_en,
                           d.name AS doctor_name, d.name_en AS doctor_name_en
                    FROM bookings b
                    JOIN slots s ON s.slot_id = b.slot_id
                    JOIN doctors d ON d.doctor_id = b.doctor_id
                    WHERE UPPER(b.tracking_code) = ?
                    """,
                    (clean_code,),
                ).fetchone()

                if row is None:
                    conn.execute("ROLLBACK")
                    return {
                        "cancelled": False,
                        "status": "NOT_FOUND",
                        "message": tr(language, f"نوبتی با کد پیگیری {clean_code} یافت نشد.", f"No appointment was found with tracking code {clean_code}."),
                    }

                booking = localized_record(dict(row), language)
                code = booking["tracking_code"]
                if row["status"] == "CANCELLED":
                    conn.execute("ROLLBACK")
                    return {
                        "cancelled": True,
                        "status": "ALREADY_CANCELLED",
                        "tracking_code": code,
                        "message": tr(language, f"نوبت {code} قبلاً لغو شده است.", f"Appointment {code} was already cancelled."),
                    }

                conn.execute(
                    "UPDATE bookings SET status = 'CANCELLED' WHERE booking_id = ?",
                    (row["booking_id"],),
                )
                new_booked_count = max(0, int(row["booked_count"]) - 1)
                new_slot_status = "OPEN" if new_booked_count < int(row["capacity"]) else "FULL"
                conn.execute(
                    "UPDATE slots SET booked_count = ?, status = ? WHERE slot_id = ?",
                    (new_booked_count, new_slot_status, row["slot_id"]),
                )
                conn.execute("COMMIT")
                date = f"{booking['day_name']} {booking['jalali_date']}"
                doctor, hours = booking["doctor_name"], booking["time_str"]
                return {
                    "cancelled": True,
                    "status": "CANCELLED",
                    "tracking_code": code,
                    "slot_id": row["slot_id"],
                    "message": tr(
                        language,
                        f"نوبت {code} ({doctor} - {date} ساعت {hours}) لغو و ظرفیت آزاد شد.",
                        f"Appointment {code} with {doctor} on {date} at {hours} was cancelled.",
                    ),
                }
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def update_patient_info(
        self,
        first_name: str = "",
        last_name: str = "",
        national_id: str = "",
        phone: str = "",
        default_caller_phone: str = "",
        *,
        language: Language = "fa",
    ) -> dict[str, Any]:
        """Update an existing patient's stored first name and/or last name in SQLite."""
        clean_first = " ".join((first_name or "").split())
        clean_last = " ".join((last_name or "").split())
        if not clean_first and not clean_last:
            return {
                "updated": False,
                "status": "MISSING_NAME",
                "message": tr(
                    language,
                    "لطفاً نام یا نام خانوادگی صحیح را بفرمایید.",
                    "Please provide the corrected first or last name.",
                ),
            }

        for label_fa, label_en, value in (
            ("نام", "First name", clean_first),
            ("نام خانوادگی", "Last name", clean_last),
        ):
            if value and (len(value) < 2 or re.search(r"\d", value)):
                return {
                    "updated": False,
                    "status": "INVALID_NAME",
                    "message": tr(
                        language,
                        f"{label_fa} معتبر نیست؛ لطفاً با حروف و حداقل ۲ حرف بفرمایید.",
                        f"{label_en} is invalid; please use letters with at least 2 characters.",
                    ),
                }

        norm_phone = normalize_phone(phone or default_caller_phone)
        norm_nid = ""
        if national_id:
            nid_check = validate_iranian_national_id(national_id, language=language)
            if nid_check["valid"]:
                norm_nid = nid_check["normalized"]

        if not norm_nid and not norm_phone:
            return {
                "updated": False,
                "status": "MISSING_IDENTIFIER",
                "message": tr(
                    language,
                    "برای اصلاح نام به شماره تماس یا کد ملی پرونده نیاز است.",
                    "A phone number or national ID is needed to update the patient record.",
                ),
            }

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                patient = None
                if norm_nid:
                    patient = conn.execute(
                        "SELECT * FROM patients WHERE national_id = ?",
                        (norm_nid,),
                    ).fetchone()
                if patient is None and norm_phone:
                    patient = conn.execute(
                        "SELECT * FROM patients WHERE phone = ? ORDER BY patient_id DESC LIMIT 1",
                        (norm_phone,),
                    ).fetchone()

                if patient is None:
                    conn.execute("ROLLBACK")
                    return {
                        "updated": False,
                        "status": "NOT_FOUND",
                        "message": tr(
                            language,
                            "پرونده بیماری برای این شماره یا کد ملی در سیستم ثبت نشده است.",
                            "No patient record was found for this phone number or national ID.",
                        ),
                    }

                if clean_first:
                    new_first, new_first_en = _patient_name_fields(clean_first, patient, "first_name")
                    if not _latin_name(clean_first) and clean_first != patient["first_name"]:
                        new_first_en = None
                else:
                    new_first, new_first_en = patient["first_name"], patient["first_name_en"]

                if clean_last:
                    new_last, new_last_en = _patient_name_fields(clean_last, patient, "last_name")
                    if not _latin_name(clean_last) and clean_last != patient["last_name"]:
                        new_last_en = None
                else:
                    new_last, new_last_en = patient["last_name"], patient["last_name_en"]

                conn.execute(
                    """
                    UPDATE patients
                    SET first_name = ?, last_name = ?, first_name_en = ?, last_name_en = ?
                    WHERE patient_id = ?
                    """,
                    (new_first, new_last, new_first_en, new_last_en, patient["patient_id"]),
                )
                updated_row = conn.execute(
                    "SELECT * FROM patients WHERE patient_id = ?",
                    (patient["patient_id"],),
                ).fetchone()
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

        patient_data = localized_record(dict(updated_row), language)
        full_name = f"{patient_data['first_name']} {patient_data['last_name']}".strip()
        return {
            "updated": True,
            "status": "UPDATED",
            "patient": patient_data,
            "message": tr(
                language,
                f"نام شما در پرونده به «{full_name}» اصلاح و ذخیره شد.",
                f"Your name on file has been updated to {full_name}.",
            ),
        }

    def execute_tool(
        self,
        name: str,
        args: dict[str, Any] | None,
        default_caller_phone: str = "",
        *,
        language: Language = "fa",
    ) -> dict[str, Any]:
        """Dispatch a Gemini Live function call and record execution latency in tool_logs."""
        clean_args = dict(args or {})
        start = time.perf_counter()

        try:
            if name == "search_doctors":
                result = self.search_doctors(query=str(clean_args.get("query", "")), language=language)
            elif name == "get_available_slots":
                result = self.get_available_slots(
                    doctor_query=str(clean_args.get("doctor_query", "")),
                    day_filter=str(clean_args.get("day_filter", "")),
                    language=language,
                )
            elif name == "lookup_patient":
                result = self.lookup_patient(
                    phone=str(clean_args.get("phone", "")),
                    national_id=str(clean_args.get("national_id", "")),
                    default_caller_phone=default_caller_phone,
                    language=language,
                )
            elif name == "validate_booking_info":
                result = self.validate_booking_info(
                    slot_id=str(clean_args.get("slot_id", "")),
                    first_name=str(clean_args.get("first_name", "")),
                    last_name=str(clean_args.get("last_name", "")),
                    national_id=str(clean_args.get("national_id", "")),
                    phone=str(clean_args.get("phone", "")),
                    default_caller_phone=default_caller_phone,
                    language=language,
                )
            elif name == "book_appointment":
                confirmed_raw = clean_args.get("confirmed_by_patient", False)
                confirmed = (
                    confirmed_raw
                    if isinstance(confirmed_raw, bool)
                    else str(confirmed_raw).strip().lower() in {"true", "1", "yes"}
                )
                result = self.book_appointment(
                    slot_id=str(clean_args.get("slot_id", "")),
                    first_name=str(clean_args.get("first_name", "")),
                    last_name=str(clean_args.get("last_name", "")),
                    national_id=str(clean_args.get("national_id", "")),
                    phone=str(clean_args.get("phone", "")),
                    visit_type=str(clean_args.get("visit_type", "اول")),
                    confirmed_by_patient=confirmed,
                    default_caller_phone=default_caller_phone,
                    language=language,
                )
            elif name == "cancel_booking":
                result = self.cancel_booking(
                    tracking_code=str(clean_args.get("tracking_code", "")),
                    language=language,
                )
            elif name == "update_patient_info":
                result = self.update_patient_info(
                    first_name=str(clean_args.get("first_name", "")),
                    last_name=str(clean_args.get("last_name", "")),
                    national_id=str(clean_args.get("national_id", "")),
                    phone=str(clean_args.get("phone", "")),
                    default_caller_phone=default_caller_phone,
                    language=language,
                )
            elif name == "exon_query_knowledge":
                if self.exon_bridge is None:
                    result = {"ok": False, "status": "EXON_DISABLED", "message": "سرویس Exon فعال نیست."}
                else:
                    raw_limit = clean_args.get("limit", 3)
                    try:
                        limit_val = int(raw_limit)
                    except (TypeError, ValueError):
                        limit_val = 3
                    result = self.exon_bridge.query_knowledge(
                        str(clean_args.get("query", "")),
                        business_id=str(clean_args.get("business_id", "")) or None,
                        limit=limit_val,
                        mode=str(clean_args.get("mode", "")) or None,
                        session_id=str(clean_args.get("session_id", "")) or None,
                    )
            elif name == "exon_reservation_turn":
                if self.exon_bridge is None:
                    result = {"ok": False, "status": "EXON_DISABLED", "message": "سرویس Exon فعال نیست."}
                else:
                    confirmed_arg = clean_args.get("confirmed")
                    if confirmed_arg is not None and not isinstance(confirmed_arg, bool):
                        confirmed_arg = str(confirmed_arg).strip().lower() in {"true", "1", "yes"}
                    result = self.exon_bridge.reservation_turn(
                        message=str(clean_args.get("message", "")),
                        session_id=str(clean_args.get("session_id", "")) or None,
                        business_id=str(clean_args.get("business_id", "")) or None,
                        doctor_id=str(clean_args.get("doctor_id", "")) or None,
                        date=str(clean_args.get("date", "")) or None,
                        time_str=str(clean_args.get("time", "")) or None,
                        slot_id=str(clean_args.get("slot_id", "")) or None,
                        confirmed=confirmed_arg,
                        booking_id=str(clean_args.get("booking_id", "")) or None,
                    )
            elif name == "exon_book_appointment":
                if self.exon_bridge is None:
                    result = {"ok": False, "booked": False, "status": "EXON_DISABLED", "message": "سرویس Exon فعال نیست."}
                else:
                    result = self.exon_bridge.confirm_and_book(str(clean_args.get("request_id", "")))
            elif name == "exon_reschedule_booking":
                if self.exon_bridge is None:
                    result = {"ok": False, "status": "EXON_DISABLED", "message": "سرویس Exon فعال نیست."}
                else:
                    confirmed_arg = clean_args.get("confirmed")
                    if confirmed_arg is not None and not isinstance(confirmed_arg, bool):
                        confirmed_arg = str(confirmed_arg).strip().lower() in {"true", "1", "yes"}
                    result = self.exon_bridge.reschedule_booking(
                        str(clean_args.get("booking_id", "")),
                        message=str(clean_args.get("message", "")),
                        session_id=str(clean_args.get("session_id", "")) or None,
                        business_id=str(clean_args.get("business_id", "")) or None,
                        date=str(clean_args.get("date", "")) or None,
                        time_str=str(clean_args.get("time", "")) or None,
                        confirmed=confirmed_arg,
                    )
            elif name == "exon_register_patient":
                if self.exon_bridge is None:
                    result = {"ok": False, "status": "EXON_DISABLED", "message": "سرویس Exon فعال نیست."}
                else:
                    result = self.exon_bridge.register_patient(
                        full_name=str(clean_args.get("full_name", "")),
                        national_id=str(clean_args.get("national_id", "")),
                        mobile=str(clean_args.get("mobile") or default_caller_phone or ""),
                    )
            else:
                result = {
                    "error": f"Unknown tool: {name}",
                    "message": tr(language, f"ابزار {name} در بک‌اند تعریف نشده است.", f"Tool {name} is not available."),
                }
        except Exception as exc:
            result = {
                "error": str(exc),
                "message": tr(language, f"خطا در اجرای ابزار {name}: {exc}", f"Error running tool {name}: {exc}"),
            }

        latency_ms = round((time.perf_counter() - start) * 1000.0, 2)
        result["latency_ms"] = latency_ms
        summary = str(
            result.get("status")
            or result.get("message")
            or ("valid" if result.get("valid") else "")
            or ("found" if result.get("found") else "ok")
        )
        self._record_tool_log(name, clean_args, summary[:240], latency_ms)
        return result

    def _record_tool_log(
        self,
        tool_name: str,
        args: dict[str, Any],
        result_summary: str,
        latency_ms: float,
    ) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO tool_logs (tool_name, args_json, result_summary, latency_ms, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        tool_name,
                        json.dumps(args, ensure_ascii=False),
                        result_summary,
                        latency_ms,
                        _utc_now_iso(),
                    ),
                )
            finally:
                conn.close()

    def get_dashboard_state(self) -> dict[str, Any]:
        """Return a complete snapshot of clinic tables and tool SLA metrics."""
        with self._lock:
            conn = self._connect()
            try:
                doctors = [
                    dict(r)
                    for r in conn.execute("SELECT * FROM doctors ORDER BY doctor_id").fetchall()
                ]
                slots = [
                    self._row_to_slot(r)
                    for r in conn.execute(
                        """
                        SELECT s.*, d.name AS doctor_name, d.name_en AS doctor_name_en
                        FROM slots s
                        JOIN doctors d ON d.doctor_id = s.doctor_id
                        ORDER BY s.slot_id
                        """
                    ).fetchall()
                ]
                patients = [
                    dict(r)
                    for r in conn.execute("SELECT * FROM patients ORDER BY patient_id DESC").fetchall()
                ]
                bookings = [
                    dict(r)
                    for r in conn.execute(
                        """
                        SELECT b.*, p.first_name, p.last_name, p.first_name_en, p.last_name_en,
                               p.national_id, p.phone, d.name AS doctor_name, d.name_en AS doctor_name_en,
                               d.specialty, d.specialty_en, d.branch, d.branch_en,
                               s.day_name, s.jalali_date, s.time_str, s.day_name_en, s.jalali_date_en, s.time_str_en
                        FROM bookings b
                        JOIN patients p ON p.patient_id = b.patient_id
                        JOIN doctors d ON d.doctor_id = b.doctor_id
                        JOIN slots s ON s.slot_id = b.slot_id
                        ORDER BY b.booking_id DESC
                        """
                    ).fetchall()
                ]
                tool_logs = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM tool_logs ORDER BY log_id DESC LIMIT 25"
                    ).fetchall()
                ]
                sla_row = conn.execute(
                    """
                    SELECT COUNT(*) AS total_calls,
                           COALESCE(AVG(latency_ms), 0) AS avg_latency_ms,
                           COALESCE(MAX(latency_ms), 0) AS max_latency_ms
                    FROM tool_logs
                    """
                ).fetchone()
                return {
                    "doctors": doctors,
                    "slots": slots,
                    "patients": patients,
                    "bookings": bookings,
                    "tool_logs": tool_logs,
                    "server_info": self._read_server_info(conn),
                    "sla": {
                        "total_tool_calls": int(sla_row["total_calls"]),
                        "avg_latency_ms": round(float(sla_row["avg_latency_ms"]), 2),
                        "max_latency_ms": round(float(sla_row["max_latency_ms"]), 2),
                        "target_ms": 2000,
                    },
                }
            finally:
                conn.close()

    @staticmethod
    def _read_server_info(conn: sqlite3.Connection) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM server_info WHERE id = 1").fetchone()
        if row is None:
            return dict(DEFAULT_SERVER_INFO)
        try:
            caps = json.loads(row["capabilities_json"] or "[]")
        except ValueError:
            caps = list(DEFAULT_SERVER_INFO["capabilities"])
        return {
            "service_name": row["service_name"],
            "service_name_en": row["service_name_en"],
            "summary": row["summary"],
            "summary_en": row["summary_en"],
            "capabilities": caps if isinstance(caps, list) else list(DEFAULT_SERVER_INFO["capabilities"]),
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _normalize_business_code(raw_code: Any) -> str:
        clean = re.sub(r"\s+", "-", normalize_digits(raw_code).strip()).upper()
        if not clean:
            return ""
        return clean if re.fullmatch(r"[A-Z0-9][A-Z0-9_-]{1,39}", clean) else ""

    @staticmethod
    def _generate_business_code(conn: sqlite3.Connection) -> str:
        existing = {
            str(r["business_code"]).upper()
            for r in conn.execute("SELECT business_code FROM doctors").fetchall()
        }
        seq = 1001
        while f"BIZ-DOC-{seq}" in existing:
            seq += 1
        return f"BIZ-DOC-{seq}"

    @staticmethod
    def _generate_doctor_id(conn: sqlite3.Connection, business_code: str, requested_id: str = "") -> str:
        existing = {
            str(r["doctor_id"]).lower()
            for r in conn.execute("SELECT doctor_id FROM doctors").fetchall()
        }
        clean_req = re.sub(r"[^a-z0-9-]+", "-", requested_id.strip().lower()).strip("-")
        if clean_req:
            return clean_req
        base = "dr-" + re.sub(r"[^a-z0-9]+", "-", business_code.lower()).strip("-")
        candidate = base
        idx = 2
        while candidate in existing:
            candidate = f"{base}-{idx}"
            idx += 1
        return candidate

    @staticmethod
    def _resolve_doctor_row(conn: sqlite3.Connection, identifier: str) -> sqlite3.Row | None:
        ident = normalize_digits(identifier).strip()
        if not ident:
            return None
        return conn.execute(
            "SELECT * FROM doctors WHERE LOWER(doctor_id) = LOWER(?) OR UPPER(business_code) = UPPER(?)",
            (ident, ident),
        ).fetchone()

    def get_server_info(self) -> dict[str, Any]:
        """Return stored server purpose and capability metadata."""
        with self._lock:
            conn = self._connect()
            try:
                return self._read_server_info(conn)
            finally:
                conn.close()

    def update_server_info(self, payload: dict[str, Any], *, language: Language = "fa") -> dict[str, Any]:
        """Update and persist what this server helps with in SQLite."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                current = self._read_server_info(conn)
                service_name = str(payload.get("service_name", current["service_name"])).strip()
                service_name_en = str(payload.get("service_name_en", current["service_name_en"])).strip() or service_name
                summary = str(payload.get("summary", current["summary"])).strip()
                summary_en = str(payload.get("summary_en", current["summary_en"])).strip() or summary
                if not service_name or not summary:
                    conn.execute("ROLLBACK")
                    return {
                        "updated": False,
                        "status": "VALIDATION_ERROR",
                        "message": tr(language, "عنوان و شرح کاربرد سرور الزامی است.", "Service name and summary are required."),
                    }

                raw_caps = payload.get("capabilities", current["capabilities"])
                if not isinstance(raw_caps, list):
                    conn.execute("ROLLBACK")
                    return {
                        "updated": False,
                        "status": "VALIDATION_ERROR",
                        "message": tr(language, "فهرست قابلیت‌ها باید آرایه باشد.", "Capabilities must be a list."),
                    }
                clean_caps = []
                for item in raw_caps:
                    if isinstance(item, dict) and str(item.get("title") or "").strip():
                        clean_caps.append({
                            "title": str(item["title"]).strip(),
                            "title_en": str(item.get("title_en") or item["title"]).strip(),
                            "description": str(item.get("description") or "").strip(),
                            "description_en": str(item.get("description_en") or item.get("description") or "").strip(),
                        })
                    elif isinstance(item, str) and item.strip():
                        clean_caps.append({
                            "title": item.strip(),
                            "title_en": item.strip(),
                            "description": "",
                            "description_en": "",
                        })
                now = _utc_now_iso()
                conn.execute(
                    """
                    INSERT OR REPLACE INTO server_info (id, service_name, service_name_en, summary, summary_en, capabilities_json, updated_at)
                    VALUES (1, ?, ?, ?, ?, ?, ?)
                    """,
                    (service_name, service_name_en, summary, summary_en, json.dumps(clean_caps, ensure_ascii=False), now),
                )
                saved = self._read_server_info(conn)
                conn.execute("COMMIT")
                return {
                    "updated": True,
                    "status": "UPDATED",
                    "server_info": saved,
                    "message": tr(language, "اطلاعات کاربردهای سرور ذخیره شد.", "Server service description saved."),
                }
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def list_doctors(self, query: str = "", *, language: Language | None = None) -> list[dict[str, Any]]:
        """List all or matching clinic doctors via Web Service."""
        with self._lock:
            conn = self._connect()
            try:
                rows = self._find_matching_doctors(conn, query)
                return [localized_record(doc, language) if language else doc for doc in rows]
            finally:
                conn.close()

    def get_doctor(self, identifier: str) -> dict[str, Any] | None:
        """Fetch one doctor by doctor_id or unique business_code along with slots."""
        with self._lock:
            conn = self._connect()
            try:
                row = self._resolve_doctor_row(conn, identifier)
                if row is None:
                    return None
                doc = dict(row)
                slots = [
                    self._row_to_slot(s)
                    for s in conn.execute("SELECT * FROM slots WHERE doctor_id = ? ORDER BY slot_id", (doc["doctor_id"],)).fetchall()
                ]
                doc["slots"] = slots
                return doc
            finally:
                conn.close()

    def create_doctor(self, payload: dict[str, Any], *, language: Language = "fa") -> dict[str, Any]:
        """Store a new doctor with a unique business_code and specialty_description."""
        name = " ".join(str(payload.get("name") or "").split())
        specialty = " ".join(str(payload.get("specialty") or "").split())
        specialty_description = " ".join(str(payload.get("specialty_description") or "").split())
        branch = " ".join(str(payload.get("branch") or "").split()) or tr(language, "شعبه مرکزی ونک", "Main Branch")
        address = " ".join(str(payload.get("address") or "").split()) or tr(language, "تهران، کلینیک سلامت", "Tehran, Salamat Clinic")
        bio = " ".join(str(payload.get("bio") or specialty_description or specialty).split())
        if not name or not specialty:
            return {
                "created": False,
                "status": "VALIDATION_ERROR",
                "message": tr(language, "نام و تخصص پزشک الزامی است.", "Doctor name and specialty are required."),
            }
        try:
            fee = int(normalize_digits(payload.get("visit_fee_toman", 400000)))
            if fee < 0:
                raise ValueError
        except (TypeError, ValueError):
            return {
                "created": False,
                "status": "VALIDATION_ERROR",
                "message": tr(language, "مبلغ ویزیت باید عدد صحیح غیرمنفی باشد.", "visit_fee_toman must be a non-negative integer."),
            }

        raw_code = str(payload.get("business_code") or "").strip()
        norm_code = self._normalize_business_code(raw_code)
        if raw_code and not norm_code:
            return {
                "created": False,
                "status": "VALIDATION_ERROR",
                "message": tr(language, "کد کسب‌وکار باید حروف انگلیسی و عدد باشد (مثلاً BIZ-DOC-2001).", "business_code must be alphanumeric/dashes (e.g. BIZ-DOC-2001)."),
            }

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                business_code = norm_code or self._generate_business_code(conn)
                if conn.execute("SELECT 1 FROM doctors WHERE UPPER(business_code) = UPPER(?)", (business_code,)).fetchone():
                    conn.execute("ROLLBACK")
                    return {
                        "created": False,
                        "status": "DUPLICATE_BUSINESS_CODE",
                        "message": tr(language, f"کد کسب‌وکار {business_code} قبلاً برای پزشک دیگری ثبت شده است.", f"Business code {business_code} is already assigned to another doctor."),
                    }

                doctor_id = self._generate_doctor_id(conn, business_code, str(payload.get("doctor_id") or ""))
                if conn.execute("SELECT 1 FROM doctors WHERE LOWER(doctor_id) = LOWER(?)", (doctor_id,)).fetchone():
                    conn.execute("ROLLBACK")
                    return {
                        "created": False,
                        "status": "DUPLICATE_DOCTOR_ID",
                        "message": tr(language, f"شناسه پزشک {doctor_id} تکراری است.", f"Doctor ID {doctor_id} already exists."),
                    }

                name_en = str(payload.get("name_en") or _latin_name(name) or "").strip() or None
                spec_en = str(payload.get("specialty_en") or _latin_name(specialty) or "").strip() or None
                spec_desc_en = str(payload.get("specialty_description_en") or _latin_name(specialty_description) or "").strip() or None
                branch_en = str(payload.get("branch_en") or _latin_name(branch) or "").strip() or None
                addr_en = str(payload.get("address_en") or _latin_name(address) or "").strip() or None
                bio_en = str(payload.get("bio_en") or _latin_name(bio) or "").strip() or None

                conn.execute(
                    """
                    INSERT INTO doctors (
                        doctor_id, business_code, name, specialty, specialty_description,
                        branch, address, visit_fee_toman, bio,
                        name_en, specialty_en, specialty_description_en, branch_en, address_en, bio_en
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        doctor_id, business_code, name, specialty, specialty_description,
                        branch, address, fee, bio,
                        name_en, spec_en, spec_desc_en, branch_en, addr_en, bio_en,
                    ),
                )
                created = dict(conn.execute("SELECT * FROM doctors WHERE doctor_id = ?", (doctor_id,)).fetchone())
                conn.execute("COMMIT")
                return {
                    "created": True,
                    "status": "CREATED",
                    "doctor": created,
                    "message": tr(language, f"پزشک {name} با کد کسب‌وکار {business_code} ذخیره شد.", f"Doctor {name} ({business_code}) saved."),
                }
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def update_doctor(self, identifier: str, payload: dict[str, Any], *, language: Language = "fa") -> dict[str, Any]:
        """Update a stored doctor's business_code, specialty_description, or profile fields."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = self._resolve_doctor_row(conn, identifier)
                if existing is None:
                    conn.execute("ROLLBACK")
                    return {
                        "updated": False,
                        "status": "NOT_FOUND",
                        "message": tr(language, f"پزشک «{identifier}» یافت نشد.", f"Doctor '{identifier}' was not found."),
                    }

                new_code = existing["business_code"]
                if "business_code" in payload and str(payload["business_code"] or "").strip():
                    norm_code = self._normalize_business_code(payload["business_code"])
                    if not norm_code:
                        conn.execute("ROLLBACK")
                        return {
                            "updated": False,
                            "status": "VALIDATION_ERROR",
                            "message": tr(language, "فرمت کد کسب‌وکار نامعتبر است.", "Invalid business_code format."),
                        }
                    conflict = conn.execute(
                        "SELECT 1 FROM doctors WHERE UPPER(business_code) = UPPER(?) AND doctor_id != ?",
                        (norm_code, existing["doctor_id"]),
                    ).fetchone()
                    if conflict:
                        conn.execute("ROLLBACK")
                        return {
                            "updated": False,
                            "status": "DUPLICATE_BUSINESS_CODE",
                            "message": tr(language, f"کد کسب‌وکار {norm_code} تکراری است.", f"Business code {norm_code} is already in use."),
                        }
                    new_code = norm_code

                fee = int(existing["visit_fee_toman"])
                if "visit_fee_toman" in payload and payload["visit_fee_toman"] is not None:
                    try:
                        fee = int(normalize_digits(payload["visit_fee_toman"]))
                        if fee < 0:
                            raise ValueError
                    except (TypeError, ValueError):
                        conn.execute("ROLLBACK")
                        return {
                            "updated": False,
                            "status": "VALIDATION_ERROR",
                            "message": tr(language, "مبلغ ویزیت نامعتبر است.", "Invalid visit_fee_toman."),
                        }

                updates = {
                    "business_code": new_code,
                    "name": " ".join(str(payload.get("name") or existing["name"]).split()),
                    "specialty": " ".join(str(payload.get("specialty") or existing["specialty"]).split()),
                    "specialty_description": " ".join(str(payload.get("specialty_description") if "specialty_description" in payload else existing["specialty_description"]).split()),
                    "branch": " ".join(str(payload.get("branch") or existing["branch"]).split()),
                    "address": " ".join(str(payload.get("address") or existing["address"]).split()),
                    "visit_fee_toman": fee,
                    "bio": " ".join(str(payload.get("bio") if "bio" in payload else existing["bio"]).split()),
                    "name_en": str(payload.get("name_en") if "name_en" in payload else (existing["name_en"] or "")).strip() or None,
                    "specialty_en": str(payload.get("specialty_en") if "specialty_en" in payload else (existing["specialty_en"] or "")).strip() or None,
                    "specialty_description_en": str(payload.get("specialty_description_en") if "specialty_description_en" in payload else (existing["specialty_description_en"] or "")).strip() or None,
                    "branch_en": str(payload.get("branch_en") if "branch_en" in payload else (existing["branch_en"] or "")).strip() or None,
                    "address_en": str(payload.get("address_en") if "address_en" in payload else (existing["address_en"] or "")).strip() or None,
                    "bio_en": str(payload.get("bio_en") if "bio_en" in payload else (existing["bio_en"] or "")).strip() or None,
                }
                conn.execute(
                    """
                    UPDATE doctors
                    SET business_code = ?, name = ?, specialty = ?, specialty_description = ?,
                        branch = ?, address = ?, visit_fee_toman = ?, bio = ?,
                        name_en = ?, specialty_en = ?, specialty_description_en = ?,
                        branch_en = ?, address_en = ?, bio_en = ?
                    WHERE doctor_id = ?
                    """,
                    (*updates.values(), existing["doctor_id"]),
                )
                updated_doc = dict(conn.execute("SELECT * FROM doctors WHERE doctor_id = ?", (existing["doctor_id"],)).fetchone())
                conn.execute("COMMIT")
                return {
                    "updated": True,
                    "status": "UPDATED",
                    "doctor": updated_doc,
                    "message": tr(language, f"اطلاعات {updated_doc['name']} ({updated_doc['business_code']}) به‌روزرسانی شد.", f"Updated {updated_doc['name']} ({updated_doc['business_code']})."),
                }
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def delete_doctor(self, identifier: str, *, language: Language = "fa") -> dict[str, Any]:
        """Delete a doctor when they have no CONFIRMED bookings."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = self._resolve_doctor_row(conn, identifier)
                if existing is None:
                    conn.execute("ROLLBACK")
                    return {
                        "deleted": False,
                        "status": "NOT_FOUND",
                        "message": tr(language, f"پزشک «{identifier}» یافت نشد.", f"Doctor '{identifier}' was not found."),
                    }
                active_count = conn.execute(
                    "SELECT COUNT(*) FROM bookings WHERE doctor_id = ? AND status = 'CONFIRMED'",
                    (existing["doctor_id"],),
                ).fetchone()[0]
                if active_count > 0:
                    conn.execute("ROLLBACK")
                    return {
                        "deleted": False,
                        "status": "HAS_ACTIVE_BOOKINGS",
                        "message": tr(language, "برای این پزشک رزرو قطعی فعال وجود دارد و قابل حذف نیست.", "Cannot delete doctor with active confirmed bookings."),
                    }
                conn.execute("DELETE FROM bookings WHERE doctor_id = ?", (existing["doctor_id"],))
                conn.execute("DELETE FROM slots WHERE doctor_id = ?", (existing["doctor_id"],))
                conn.execute("DELETE FROM doctors WHERE doctor_id = ?", (existing["doctor_id"],))
                conn.execute("COMMIT")
                return {
                    "deleted": True,
                    "status": "DELETED",
                    "doctor_id": existing["doctor_id"],
                    "business_code": existing["business_code"],
                    "message": tr(language, f"پزشک {existing['name']} حذف شد.", f"Deleted doctor {existing['name']}."),
                }
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def list_slots(self, *, doctor_identifier: str = "", status: str = "") -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                clauses = []
                params: list[Any] = []
                if doctor_identifier:
                    doc = self._resolve_doctor_row(conn, doctor_identifier)
                    if doc is None:
                        return []
                    clauses.append("s.doctor_id = ?")
                    params.append(doc["doctor_id"])
                if status and status.upper() in {"OPEN", "FULL"}:
                    clauses.append("s.status = ?")
                    params.append(status.upper())
                where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
                rows = conn.execute(
                    f"""
                    SELECT s.*, d.name AS doctor_name, d.name_en AS doctor_name_en, d.business_code AS doctor_business_code
                    FROM slots s
                    JOIN doctors d ON d.doctor_id = s.doctor_id
                    {where}
                    ORDER BY s.slot_id
                    """,
                    tuple(params),
                ).fetchall()
                return [self._row_to_slot(r) for r in rows]
            finally:
                conn.close()

    def create_slot(self, payload: dict[str, Any], *, language: Language = "fa") -> dict[str, Any]:
        doc_ident = str(payload.get("doctor_id") or payload.get("business_code") or "").strip()
        jalali_date = " ".join(str(payload.get("jalali_date") or "").split())
        day_name = " ".join(str(payload.get("day_name") or "").split())
        time_str = " ".join(str(payload.get("time_str") or "").split())
        if not doc_ident or not jalali_date or not day_name or not time_str:
            return {
                "created": False,
                "status": "VALIDATION_ERROR",
                "message": tr(language, "شناسه/کد پزشک، تاریخ، روز و ساعت الزامی است.", "doctor_id/business_code, jalali_date, day_name, and time_str are required."),
            }
        try:
            capacity = int(normalize_digits(payload.get("capacity", 1)))
            if capacity < 1:
                raise ValueError
        except (TypeError, ValueError):
            return {
                "created": False,
                "status": "VALIDATION_ERROR",
                "message": tr(language, "ظرفیت نوبت باید حداقل ۱ باشد.", "capacity must be >= 1."),
            }

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                doc = self._resolve_doctor_row(conn, doc_ident)
                if doc is None:
                    conn.execute("ROLLBACK")
                    return {
                        "created": False,
                        "status": "DOCTOR_NOT_FOUND",
                        "message": tr(language, f"پزشک «{doc_ident}» یافت نشد.", f"Doctor '{doc_ident}' not found."),
                    }
                slot_id = normalize_digits(payload.get("slot_id") or "").strip().upper()
                if slot_id:
                    if conn.execute("SELECT 1 FROM slots WHERE slot_id = ?", (slot_id,)).fetchone():
                        conn.execute("ROLLBACK")
                        return {
                            "created": False,
                            "status": "DUPLICATE_SLOT_ID",
                            "message": tr(language, f"شناسه نوبت {slot_id} تکراری است.", f"Slot ID {slot_id} already exists."),
                        }
                else:
                    seq = 401
                    while conn.execute("SELECT 1 FROM slots WHERE slot_id = ?", (f"SLOT-{seq}",)).fetchone():
                        seq += 1
                    slot_id = f"SLOT-{seq}"

                day_en = str(payload.get("day_name_en") or english_weekday(day_name) or day_name).strip()
                date_en = str(payload.get("jalali_date_en") or english_jalali_date(jalali_date) or jalali_date).strip()
                time_en = str(payload.get("time_str_en") or normalize_digits(time_str)).strip()
                conn.execute(
                    """
                    INSERT INTO slots (slot_id, doctor_id, jalali_date, day_name, time_str,
                                       capacity, booked_count, status, day_name_en, jalali_date_en, time_str_en)
                    VALUES (?, ?, ?, ?, ?, ?, 0, 'OPEN', ?, ?, ?)
                    """,
                    (slot_id, doc["doctor_id"], jalali_date, day_name, time_str, capacity, day_en, date_en, time_en),
                )
                row = conn.execute(
                    "SELECT s.*, d.name AS doctor_name, d.name_en AS doctor_name_en, d.business_code AS doctor_business_code FROM slots s JOIN doctors d ON d.doctor_id = s.doctor_id WHERE s.slot_id = ?",
                    (slot_id,),
                ).fetchone()
                conn.execute("COMMIT")
                return {
                    "created": True,
                    "status": "CREATED",
                    "slot": self._row_to_slot(row),
                    "message": tr(language, f"نوبت {slot_id} ثبت شد.", f"Slot {slot_id} created."),
                }
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def delete_slot(self, slot_id: str, *, language: Language = "fa") -> dict[str, Any]:
        """Delete an appointment slot if it has no CONFIRMED bookings."""
        clean_id = normalize_digits(slot_id).strip().upper()
        if not clean_id:
            return {"deleted": False, "status": "NOT_FOUND", "message": tr(language, "شناسه نوبت مشخص نیست.")}
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute("SELECT * FROM slots WHERE UPPER(slot_id) = UPPER(?)", (clean_id,)).fetchone()
                if existing is None:
                    conn.execute("ROLLBACK")
                    return {"deleted": False, "status": "NOT_FOUND", "message": tr(language, f"نوبت {clean_id} یافت نشد.")}
                active = conn.execute(
                    "SELECT COUNT(*) FROM bookings WHERE slot_id = ? AND status = 'CONFIRMED'",
                    (existing["slot_id"],),
                ).fetchone()[0]
                if active > 0:
                    conn.execute("ROLLBACK")
                    return {
                        "deleted": False,
                        "status": "HAS_ACTIVE_BOOKINGS",
                        "message": tr(language, f"نوبت {existing['slot_id']} دارای رزرو قطعی است و قابل حذف نیست."),
                    }
                conn.execute("DELETE FROM bookings WHERE slot_id = ?", (existing["slot_id"],))
                conn.execute("DELETE FROM slots WHERE slot_id = ?", (existing["slot_id"],))
                conn.execute("COMMIT")
                return {
                    "deleted": True,
                    "status": "DELETED",
                    "slot_id": existing["slot_id"],
                    "message": tr(language, f"نوبت {existing['slot_id']} حذف شد."),
                }
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def list_patients(self) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                return [dict(r) for r in conn.execute("SELECT * FROM patients ORDER BY patient_id DESC").fetchall()]
            finally:
                conn.close()

    def list_bookings(self, status: str = "") -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                where = ""
                params: tuple[Any, ...] = ()
                if status and status.upper() in {"CONFIRMED", "CANCELLED"}:
                    where = "WHERE b.status = ?"
                    params = (status.upper(),)
                rows = conn.execute(
                    f"""
                    SELECT b.*, p.first_name, p.last_name, p.first_name_en, p.last_name_en,
                           p.national_id, p.phone, d.name AS doctor_name, d.name_en AS doctor_name_en,
                           d.business_code AS doctor_business_code, d.specialty, d.specialty_en, d.branch, d.branch_en,
                           s.day_name, s.jalali_date, s.time_str, s.day_name_en, s.jalali_date_en, s.time_str_en
                    FROM bookings b
                    JOIN patients p ON p.patient_id = b.patient_id
                    JOIN doctors d ON d.doctor_id = b.doctor_id
                    JOIN slots s ON s.slot_id = b.slot_id
                    {where}
                    ORDER BY b.booking_id DESC
                    """,
                    params,
                ).fetchall()
                return [dict(r) for r in rows]
            finally:
                conn.close()


def get_clinic_tools(*, include_language_selection: bool = False) -> list[Any]:
    """Build Gemini Live FunctionDeclarations for the clinic receptionist tools."""
    if types is None:
        return []
    declarations = [
        types.FunctionDeclaration(
            name="search_doctors",
            description="Search clinic doctors by name, specialty or branch in either Persian or English.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "query": {
                        "type": "STRING",
                        "description": "Doctor name, specialty or branch. Leave empty to list all doctors.",
                    }
                },
            },
        ),
        types.FunctionDeclaration(
            name="get_available_slots",
            description="Look up a doctor's open and full appointment slots.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "doctor_query": {
                        "type": "STRING",
                        "description": "Doctor name or ID (such as dr-mohammadi).",
                    },
                    "day_filter": {
                        "type": "STRING",
                        "description": "Optional weekday or Jalali date in Persian or English, such as Saturday or 27 Aban.",
                    },
                },
            },
        ),
        types.FunctionDeclaration(
            name="lookup_patient",
            description="Look up a patient and their bookings by caller phone number or Iranian national ID.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "phone": {
                        "type": "STRING",
                        "description": "Patient phone number. Omit to use the caller's number.",
                    },
                    "national_id": {
                        "type": "STRING",
                        "description": "Optional 10-digit Iranian national ID.",
                    },
                },
            },
        ),
        types.FunctionDeclaration(
            name="validate_booking_info",
            description="Validate patient details and slot capacity before asking for final confirmation.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "slot_id": {
                        "type": "STRING",
                        "description": "Slot ID selected by the patient, for example SLOT-101.",
                    },
                    "first_name": {"type": "STRING", "description": "Patient's first name, using the provided spelling."},
                    "last_name": {"type": "STRING", "description": "Patient's last name, using the provided spelling."},
                    "national_id": {"type": "STRING", "description": "The patient's 10-digit Iranian national ID."},
                    "phone": {
                        "type": "STRING",
                        "description": "Optional phone number. Omit to use the caller's number.",
                    },
                },
                "required": ["slot_id", "first_name", "last_name", "national_id"],
            },
        ),
        types.FunctionDeclaration(
            name="book_appointment",
            description=(
                "Commit an appointment to the database. Set confirmed_by_patient=true only after "
                "reading back the validated summary and obtaining explicit final confirmation."
            ),
            parameters={
                "type": "OBJECT",
                "properties": {
                    "slot_id": {"type": "STRING", "description": "The selected slot ID, for example SLOT-101."},
                    "first_name": {"type": "STRING", "description": "Patient's first name, using the provided spelling."},
                    "last_name": {"type": "STRING", "description": "Patient's last name, using the provided spelling."},
                    "national_id": {"type": "STRING", "description": "The patient's 10-digit Iranian national ID."},
                    "phone": {
                        "type": "STRING",
                        "description": "Optional phone number. Omit to use the caller's number.",
                    },
                    "visit_type": {
                        "type": "STRING",
                        "description": "First visit or Follow-up. Persian values اول and مجدد are also accepted.",
                    },
                    "confirmed_by_patient": {
                        "type": "BOOLEAN",
                        "description": "True only when the patient has explicitly confirmed the booking summary.",
                    },
                },
                "required": [
                    "slot_id",
                    "first_name",
                    "last_name",
                    "national_id",
                    "confirmed_by_patient",
                ],
            },
        ),
        types.FunctionDeclaration(
            name="cancel_booking",
            description="Cancel a confirmed booking by its tracking code and release the slot capacity.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "tracking_code": {
                        "type": "STRING",
                        "description": "Appointment tracking code, for example NOBAT-1001.",
                    }
                },
                "required": ["tracking_code"],
            },
        ),
        types.FunctionDeclaration(
            name="update_patient_info",
            description="Update or correct an existing patient's stored first name and/or last name.",
            parameters={
                "type": "OBJECT",
                "properties": {
                    "first_name": {"type": "STRING", "description": "Corrected patient first name (leave empty to keep current)."},
                    "last_name": {"type": "STRING", "description": "Corrected patient last name (leave empty to keep current)."},
                    "national_id": {"type": "STRING", "description": "Optional 10-digit patient national ID."},
                    "phone": {"type": "STRING", "description": "Optional patient mobile number."},
                },
            },
        ),
    ]
    if include_language_selection:
        declarations.insert(
            0,
            types.FunctionDeclaration(
                name="select_call_language",
                behavior="BLOCKING",
                description=(
                    "Set the language after the caller explicitly chooses. "
                    "Call this before any other tool and wait for its result."
                ),
                parameters={
                    "type": "OBJECT",
                    "properties": {
                        "language": {
                            "type": "STRING",
                            "enum": ["fa", "en"],
                            "description": "fa for Farsi / Persian (one), en for English (two).",
                        },
                    },
                    "required": ["language"],
                },
            ),
        )
    return [types.Tool(function_declarations=declarations)]


_DAY_NAMES = {
    **DAY_NAMES_EN,
    "یک شنبه": "Sunday",
    "دو شنبه": "Monday",
    "چهار شنبه": "Wednesday",
    "پنج شنبه": "Thursday",
}
_DAY_FILTERS = sorted(
    ((normalize_persian_text(fa), en) for fa, en in _DAY_NAMES.items()),
    key=lambda item: len(item[0]),
    reverse=True,
)
_DATE_MONTHS = "|".join((*JALALI_MONTHS_EN, *(month.lower() for month in JALALI_MONTHS_EN.values())))
_DATE_PATTERN = re.compile(rf"\b[0-3]?\d\s+(?:{_DATE_MONTHS})(?:\s+\d{{4}})?\b")
_SLOT_CODE = re.compile(r"\bSLOT-\d+\b", re.IGNORECASE)
_TRACKING_CODE = re.compile(r"\bNOBAT-\d+\b", re.IGNORECASE)
_NATIONAL_ID_LABEL = r"(?:کد\s*ملی|(?:iranian\s+)?national\s+(?:id|identification)|id)"
_ID_WITH_LABEL = re.compile(
    rf"{_NATIONAL_ID_LABEL}(?:\s+(?:number|is))?\s*[:=\-]?\s*([0-9](?:[0-9 \-]*[0-9])?)",
    re.IGNORECASE,
)
_PHONE_NUMBER = re.compile(r"(?<!\d)09\d{9}(?!\d)")
_NAME_INTRO = re.compile(
    r"\b(?:my name is|name\s*:|i am|i['’]m|اسمم|نامم|نام و نام خانوادگی)\s*[:=\-]?\s*",
    re.IGNORECASE,
)
_NAME_WORDS_TO_SKIP = {
    "سلام", "لطفا", "لطفاً", "ممنون", "متشکرم", "مرسی", "من", "اسمم", "نام", "نامم", "هستم",
    "خانوادگی", "فامیلی", "و", "است", "هست", "دارم", "تلفن", "تماس", "شماره", "موبایل", "کد", "ملی", "کدملی",
    "دکتر", "برای", "بله", "خیر", "باشه", "ثبت", "کنید", "نوبت", "وقت", "روز", "ساعت",
    "hello", "hi", "my", "name", "first", "last", "surname", "is", "i", "am", "and", "phone",
    "number", "mobile", "national", "id", "please", "thanks", "thank", "you", "yes", "no", "sorry",
}

_CONFIRM_YES = re.compile(
    r"^(?:yes|ok(?:ay)?|sure|i confirm|confirm|(?:please )?book it|that's correct|correct|"
    r"بله|آره|اره|تأیید|تایید|ثبت کن(?:ید)?|درسته|موافقم|اوکی|باشه)(?:$|[ ,،.!])"
)
_CONFIRM_NO = re.compile(
    r"\b(?:no|nope|not|cancel|change|don['’]t|نه|خیر|نخیر|لغو|عوض|تغییر|اشتباه|نکن|نکنید|نمی ?کنم)\b"
)
_CONFIRM_QUALIFIER = re.compile(r"\b(?:but|later|wait|maybe|اما|ولی|بعداً|صبر)\b")


class ReceptionistCallAgent:
    """Bilingual call simulator backed by the same transactional clinic tools."""

    def __init__(self, db: ClinicDatabase, caller_id: str = "09129998877", ai_engine: Any = None) -> None:
        self.db = db
        self.caller_id = normalize_phone(caller_id) or caller_id
        self.ai_engine = ai_engine
        self.reset_call()

    def reset_call(self, caller_id: str | None = None) -> None:
        """Clear this call's patient details and booking draft and start in Persian."""
        if caller_id:
            self.caller_id = normalize_phone(caller_id) or caller_id
        self.language: Language = "fa"
        self.selected_doctor: dict[str, Any] | None = None
        self.selected_slot: dict[str, Any] | None = None
        self.first_name = ""
        self.last_name = ""
        self.national_id = ""
        self.known_patient = False
        self.awaiting_confirmation = False
        self.pending_booking: dict[str, Any] | None = None
        self.awaiting_cancellation_code = False
        self.awaiting_name_correction = False
        self.exon_session_id: str | None = None
        self.exon_pending_request_id: str | None = None
        self.exon_last_booking_id: str | None = None
        self.exon_patient_id: str | None = None
        self.exon_reschedule_active = False
        self.history: list[dict[str, str]] = []

    def _say(self, fa: str, en: str = "") -> str:
        return tr(self.language, fa, en)

    def _tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        return self.db.execute_tool(name, args, self.caller_id, language="fa")

    def start_call(self) -> str:
        """Greet the caller immediately in Persian and look up caller profile."""
        self.language = "fa"
        if not self.history:
            self.history.append({"role": "receptionist", "text": self._greet_caller()})
        return self.history[0]["text"]

    def _greet_caller(self) -> str:
        if self.db.exon_bridge is not None:
            return "📞 سلام، به سامانهٔ نوبت‌دهی هوشمند خوش آمدید. چطور می‌توانم کمکتان کنم؟"
        lookup = self._tool("lookup_patient", {"phone": self.caller_id})
        patient = lookup.get("patient")
        if not patient:
            return self._say(
                "📞 سلام، به کلینیک سلامت خوش آمدید. برای کدام پزشک وقت می‌خواهید؟",
                "📞 Welcome to Salamat Clinic! Which doctor would you like to book?",
            )

        self.first_name, self.last_name = patient["first_name"], patient["last_name"]
        self.national_id = patient["national_id"]
        self.known_patient = True
        name = f"{self.first_name} {self.last_name}"
        booking = next((b for b in lookup["bookings"] if b["status"] == "CONFIRMED"), None)
        if booking:
            doctor, code = booking["doctor_name"], booking["tracking_code"]
            when = self._when(booking)
            return self._say(
                f"📞 سلام {name} عزیز، خوش آمدید. نوبت فعالتان با {doctor} در {when} ({code}) ثبت است. چطور کمکتان کنم؟",
                f"📞 Hello {name}, welcome back! You have {doctor} on {when} ({code}). How can I help?",
            )
        return self._say(
            f"📞 سلام {name} عزیز، خوش آمدید. برای کدام پزشک وقت می‌خواهید؟",
            f"📞 Hello {name}, welcome back! Which doctor would you like to book?",
        )

    def _detect_doctor_query(self, text: str) -> str:
        for doctor_id, aliases in DOCTOR_ALIASES.items():
            if any(contains_phrase(text, alias) for alias in (doctor_id, *aliases)):
                return doctor_id

        for doctor in self.db.search_doctors()["doctors"]:
            for field in ("name", "name_en", "specialty", "specialty_en"):
                phrase = normalize_persian_text(doctor.get(field))
                if phrase and contains_phrase(text, phrase):
                    return doctor["doctor_id"]
        return ""

    def _detect_day_filter(self, text: str) -> str:
        date = _DATE_PATTERN.search(text)
        if date:
            return date.group(0)
        for fa, en in _DAY_FILTERS:
            if contains_phrase(text, fa) or contains_phrase(text, en.lower()):
                return self._say(fa, en)
        return ""

    def _detect_time_hint(self, text: str) -> str:
        text = _DATE_PATTERN.sub(" ", _SLOT_CODE.sub(" ", text))
        text = re.sub(r"\b\d{5,}\b", " ", text)

        clock = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*([ap])\.?\s*m\b", text)
        if clock:
            hour, minute, period = int(clock[1]), int(clock[2] or 0), clock[3]
            if 1 <= hour <= 12 and minute < 60:
                return f"{hour % 12 + (12 if period == 'p' else 0):02d}:{minute:02d}"
            return ""

        clock = re.search(r"(?<![\d:])(\d{1,2})[:.](\d{2})(?![\d:])", text)
        if clock:
            hour, minute = int(clock[1]), int(clock[2])
            if hour < 24 and minute < 60:
                if self.language == "fa" and 1 <= hour <= 6:
                    hour += 12
                return f"{hour:02d}:{minute:02d}"
            return ""

        if self.language == "en":
            hour_match = re.search(r"\bat\s+(\d{1,2})\b|^\s*(\d{1,2})\s*$", text)
            if hour_match:
                hour = int(hour_match[1] or hour_match[2])
                return f"{hour:02d}:00" if hour < 24 else ""
            return ""

        word_hours = {"نه": 9, "ده": 10, "یازده": 11, "دو": 14, "سه": 15, "چهار": 16, "پنج": 17}
        hour_match = re.search(
            rf"(?:ساعت\s*|^|(?<=\s))(\d{{1,2}}|{'|'.join(word_hours)})(\s+و\s+نیم)?"
            r"(?=\s*(?:$|[،؟?!]|صبح|ظهر|عصر|بعدازظهر|بعد از ظهر|وقت|خوب))",
            text,
        )
        if not hour_match:
            hour_match = re.search(rf"ساعت\s*(\d{{1,2}}|{'|'.join(word_hours)})(\s+و\s+نیم)?\b", text)
        if hour_match:
            value = hour_match[1]
            hour = int(value) if value.isdigit() else word_hours[value]
            if 1 <= hour <= 6:
                hour += 12
            return f"{hour:02d}:{30 if hour_match[2] else 0:02d}" if hour < 24 else ""
        return ""

    def _extract_patient_fields(self, raw: str, collecting: bool) -> str | None:
        """Accept typed names in either script and validate a supplied national ID."""
        text = normalize_digits(raw)
        intro = _NAME_INTRO.search(text)
        labelled_id = _ID_WITH_LABEL.search(text)
        phone = _PHONE_NUMBER.search(text)
        if phone and not (labelled_id and labelled_id[1] == phone[0]):
            self.caller_id = phone[0]

        national_id = labelled_id[1] if labelled_id else ""
        if not national_id and (collecting or intro):
            digits_only = re.fullmatch(r"[0-9 -]+", text)
            if digits_only and not phone:
                national_id = digits_only[0]
            else:
                id_token = re.search(r"(?<!\d)\d{10}(?!\d)", text)
                national_id = id_token[0] if id_token else ""
        if national_id:
            check = validate_iranian_national_id(national_id, language=self.language or "fa")
            if not check["valid"]:
                return f"⚠️ {check['reason']}"
            self.national_id = check["normalized"]

        if intro or (collecting and not (self.first_name and self.last_name)):
            name_text = text[intro.end():] if intro else text
            name_text = re.split(rf"\b{_NATIONAL_ID_LABEL}\b|\b(?:phone|تلفن|موبایل)\b", name_text, maxsplit=1, flags=re.IGNORECASE)[0]
            tokens = [
                token for token in re.findall(r"[^\W\d_]+(?:[-'’‌][^\W\d_]+)*", name_text)
                if token.casefold() not in _NAME_WORDS_TO_SKIP
            ]
            if len(tokens) >= 2:
                self.first_name, self.last_name = tokens[0], " ".join(tokens[1:])
        return None

    def _when(self, slot: dict[str, Any]) -> str:
        at = self._say("ساعت", "at")
        return f"{slot['day_name']} {slot['jalali_date']} {at} {slot['time_str']}"

    def _format_slots(self, slots: list[dict[str, Any]]) -> str:
        return " | ".join(f"{self._when(slot)} ({slot['slot_id']})" for slot in slots)

    def _booking_details(self) -> dict[str, Any]:
        assert self.selected_slot is not None
        return {
            "slot_id": self.selected_slot["slot_id"],
            "first_name": self.first_name,
            "last_name": self.last_name,
            "national_id": self.national_id,
            "phone": self.caller_id,
        }

    def _request_patient_details(self) -> str:
        if self.first_name and self.last_name:
            if self.national_id:
                return self._validate_and_summarize()
            return self._say(
                "عالیه، کد ملی ۱۰ رقمی‌تان را بفرمایید.",
                "Great, what's your 10-digit national ID?",
            )
        if self.national_id:
            return self._say(
                "ممنون، نام و نام خانوادگی‌تان را هم بفرمایید.",
                "Thanks, and your first and last name?",
            )
        return self._say(
            "با کمال میل. لطفاً نام، نام خانوادگی و کد ملی ۱۰ رقمی‌تان را بفرمایید.",
            "Sure! Please share your full name and 10-digit national ID.",
        )

    def _validate_and_summarize(self) -> str:
        result = self._tool("validate_booking_info", self._booking_details())
        if not result.get("valid"):
            message = " ".join(result.get("issues", [])) or result["message"]
            return self._with_alternatives(f"⚠️ {message}", result)
        self.awaiting_confirmation = True
        s = result["summary"]
        return self._say(
            "📋 خلاصه نوبت:\n"
            f"• پزشک: {s['doctor_name']} ({s['specialty']})\n"
            f"• زمان: {s['date']} ساعت {s['time']}\n"
            f"• شعبه: {s['branch']} — {s['address']}\n"
            f"• بیمار: {s['patient_name']} | کد ملی: {s['national_id']} | تلفن: {s['phone']}\n"
            f"• ویزیت: {s['visit_fee_toman']:,} تومان\n"
            "برای ثبت، بفرمایید «بله، تأیید می‌کنم».",
            "📋 Appointment summary:\n"
            f"• Doctor: {s['doctor_name']} ({s['specialty']})\n"
            f"• Time: {s['date']} at {s['time']}\n"
            f"• Branch: {s['branch']} — {s['address']}\n"
            f"• Patient: {s['patient_name']} | National ID: {s['national_id']} | Phone: {s['phone']}\n"
            f"• Fee: {s['visit_fee_toman']:,} toman\n"
            "Say yes, I confirm to book.",
        )

    def _with_alternatives(self, message: str, result: dict[str, Any]) -> str:
        alternatives = result.get("alternative_open_slots")
        if not alternatives:
            return message
        self.selected_slot = None
        options = self._format_slots(alternatives)
        return message + self._say(
            f"\nزمان‌های جایگزین: {options}\nکدام بهتر است؟",
            f"\nOpen alternatives: {options}\nWhich works best?",
        )

    def _confirm_booking(self, text: str) -> str:
        if _CONFIRM_NO.search(text):
            self.awaiting_confirmation = False
            self.selected_slot = None
            return self._say(
                "چشم، ثبت نشد. چه چیزی را تغییر بدهم؟",
                "Okay, not booked. What would you like to change?",
            )
        if not _CONFIRM_YES.search(text) or _CONFIRM_QUALIFIER.search(text):
            return self._say(
                "بفرمایید «بله، تأیید می‌کنم» یا «خیر».",
                "Please say yes, I confirm, or no.",
            )
        result = self._tool(
            "book_appointment",
            {
                **self._booking_details(),
                "visit_type": "مجدد" if self.known_patient else "اول",
                "confirmed_by_patient": True,
            },
        )
        self.awaiting_confirmation = False
        self.selected_slot = None
        if not result.get("booked"):
            return self._with_alternatives(f"❌ {result['message']}", result)
        booking = result["booking"]
        doctor, date, hours = booking["doctor_name"], booking["date"], booking["time"]
        address = booking.get("address", booking.get("branch", ""))
        details = self._say(
            f"\n• پزشک: {doctor} — {date} ساعت {hours}",
            f"\n• Doctor: {doctor} — {date} at {hours}",
        )
        if address:
            details += self._say(f"\n• آدرس: {address}", f"\n• Address: {address}")
        return f"✅ {result['message']}{details}" + self._say(
            "\nلطفاً ۱۵ دقیقه زودتر تشریف بیاورید.",
            "\nPlease arrive 15 minutes early.",
        )

    def _lookup_bookings(self, text: str) -> str:
        match = re.search(r"(?<!\d)\d{10}(?!\d)", text)
        if match:
            lookup = self._tool("lookup_patient", {"national_id": match[0]})
        else:
            lookup = self._tool("lookup_patient", {"phone": self.caller_id})
        active = [booking for booking in lookup.get("bookings", []) if booking["status"] == "CONFIRMED"]
        if not active:
            return self._say(
                "نوبت فعالی پیدا نشد. اگر کد ملی ۱۰ رقمی را بفرمایید می‌توانم دوباره بررسی کنم.",
                "I couldn't find an active appointment. You can give me your 10-digit Iranian national ID to check again.",
            )
        lines = "\n".join(f"• {b['tracking_code']}: {b['doctor_name']} — {self._when(b)}" for b in active)
        return self._say(f"نوبت‌های فعال شما:\n{lines}", f"Your active appointments:\n{lines}")

    def _list_doctors(self, query: str, *, include_addresses: bool) -> str:
        result = self._tool("search_doctors", {"query": query})
        doctors = result.get("doctors") or result.get("available_doctors") or []
        if not doctors:
            return self._say("اطلاعات پزشکان در دسترس نیست.", "The clinic's doctor list is unavailable.")
        lines = []
        for doctor in doctors:
            entry = f"• {doctor['name']} ({doctor['specialty']})"
            if include_addresses:
                fee = f"{doctor['visit_fee_toman']:,}"
                entry += f" — {doctor['branch']} ({doctor['address']}) | " + self._say(
                    f"ویزیت: {fee} تومان", f"Visit fee: {fee} toman"
                )
            lines.append(entry)
        choices = "\n".join(lines)
        return self._say(
            f"پزشکان کلینیک:\n{choices}\nبرای کدام پزشک وقت می‌خواهید؟",
            f"Clinic doctors:\n{choices}\nWhich doctor would you like to book?",
        )

    def _offer_slots(self, doctor_query: str, day_filter: str, slot_id: str, time_hint: str) -> str:
        result = self._tool("get_available_slots", {"doctor_query": doctor_query, "day_filter": day_filter})
        if not result.get("found_doctor"):
            return result["message"]

        self.selected_doctor = result["doctor"]
        self.selected_slot = None
        doctor = self.selected_doctor["name"]
        open_slots = result["open_slots"]
        full_slots = result["full_slots"]
        matched = None
        if slot_id:
            matched = next((slot for slot in open_slots + full_slots if slot["slot_id"] == slot_id), None)
        elif result["day_filter_matched"]:
            if time_hint:
                time_matches = [slot for slot in open_slots + full_slots if normalize_digits(slot["time_str"]) == time_hint]
                if len(time_matches) == 1:
                    matched = time_matches[0]
            elif day_filter and len(open_slots) == 1:
                matched = open_slots[0]

        if matched and matched["status"] == "OPEN" and matched["remaining_capacity"]:
            self.selected_slot = matched
            when = self._when(matched)
            return self._say(
                f"بسیار خب، {when} با {doctor} انتخاب شد.",
                f"Got it, {when} with {doctor}.",
            ) + "\n" + self._request_patient_details()

        if matched:
            when = self._when(matched)
            intro = self._say(
                f"متأسفانه {when} با {doctor} پر شده.",
                f"Sorry, {when} with {doctor} is full.",
            )
            if not open_slots and day_filter:
                open_slots = self._tool("get_available_slots", {"doctor_query": self.selected_doctor["doctor_id"]}).get("open_slots", [])
        elif not result["day_filter_matched"]:
            intro = self._say(
                f"در «{day_filter}» نوبتی باز نیست.",
                f"No openings on “{day_filter}”.",
            )
            open_slots = result["other_open_slots"]
        else:
            intro = ""

        if open_slots:
            options = self._format_slots(open_slots)
            return (intro + "\n" if intro else "") + self._say(
                f"ساعت‌های آزاد {doctor}:\n{options}\nکدام مناسب است؟",
                f"Open times with {doctor}:\n{options}\nWhich works for you?",
            )
        return (intro + "\n" if intro else "") + self._say(
            f"فعلاً نوبت آزادی برای {doctor} نیست. روز یا پزشک دیگری را چک کنم؟",
            f"No open slots with {doctor} right now. Check another day or doctor?",
        )

    def _finalize_exon_booking(self, request_id: str) -> str:
        booked = self._tool("exon_book_appointment", {"request_id": request_id})
        if booked.get("booked"):
            self.awaiting_confirmation = False
            self.exon_pending_request_id = None
            self.exon_reschedule_active = False
            tracking = str(booked.get("booking_id") or booked.get("request_id") or request_id)
            self.exon_last_booking_id = tracking
            self.exon_session_id = None
            msg = str(booked.get("message") or "نوبت شما با موفقیت ثبت شد.")
            return f"✅ {msg}\nکد پیگیری: {tracking}"
        return f"⚠️ {booked.get('message') or 'ثبت نهایی نوبت انجام نشد.'}"

    def _apply_exon_turn_result(self, res: dict[str, Any]) -> str:
        if res.get("session_id"):
            self.exon_session_id = str(res["session_id"])
        self.awaiting_confirmation = bool(res.get("awaiting_confirmation"))
        if res.get("request_id"):
            self.exon_pending_request_id = str(res["request_id"])
        if res.get("action") == "BOOK_APPOINTMENT" and res.get("request_id"):
            return self._finalize_exon_booking(str(res["request_id"]))
        msg = str(res.get("message") or "").strip()
        if not res.get("ok"):
            return f"⚠️ {msg or 'ارتباط با سامانهٔ Exon برقرار نشد.'}"
        return msg or "در خدمتم؛ چطور می‌تونم کمکتون کنم؟"

    def _handle_exon_turn(self, raw: str) -> str:
        text = normalize_persian_text(raw)
        if self.awaiting_confirmation and self.exon_session_id:
            if is_confirmation_text(raw):
                res = self._tool(
                    "exon_reservation_turn",
                    {"session_id": self.exon_session_id, "confirmed": True},
                )
                return self._apply_exon_turn_result(res)
            if is_decline_text(raw):
                res = self._tool(
                    "exon_reservation_turn",
                    {"session_id": self.exon_session_id, "confirmed": False},
                )
                self.awaiting_confirmation = False
                self.exon_pending_request_id = None
                self.exon_reschedule_active = False
                return str(res.get("message") or "باشه، فعلاً نوبتی رزرو نمی‌کنیم.")

        reschedule_hint = bool(re.search(r"اشتباه|عوض|جابه\s*جا|تغییر|اصلاح", text))
        ref_match = re.search(r"\b[a-f0-9]{32}\b", text)
        if reschedule_hint and not self.exon_reschedule_active:
            ref_id = ref_match.group(0) if ref_match else self.exon_last_booking_id
            if ref_id:
                self.exon_reschedule_active = True
                res = self._tool(
                    "exon_reschedule_booking",
                    {"booking_id": ref_id, "message": raw},
                )
                return self._apply_exon_turn_result(res)

        if self.exon_session_id:
            res = self._tool(
                "exon_reservation_turn",
                {"message": raw, "session_id": self.exon_session_id},
            )
            return self._apply_exon_turn_result(res)

        res = self._tool("exon_query_knowledge", {"query": raw})
        return self._apply_exon_turn_result(res)

    def _handle_turn(self, raw: str) -> str:
        if self.db.exon_bridge is not None:
            return self._handle_exon_turn(raw)
        text = normalize_persian_text(raw)
        if self.awaiting_confirmation:
            return self._confirm_booking(text)

        if re.search(r"دارو|قرص|نسخه|مشاوره پزشکی|تفسیر آزمایش|بیمه|شکایت|\b(?:prescription|medication|medical advice|insurance|test results?)\b", text):
            return self._say(
                "برای نوبت‌دهی، اطلاعات پزشکان و لغو نوبت در خدمتم. برای مشاوره پزشکی یا امور بیمه با کلینیک تماس بگیرید.",
                "I can help with scheduling, doctor information and cancellations. Please contact the clinic for medical advice or insurance questions.",
            )

        tracking_match = _TRACKING_CODE.search(text)
        tracking_code_val = tracking_match[0] if tracking_match else ""
        if not tracking_code_val:
            fa_code = re.search(r"(?:نوبت|کد\s*پیگیری)[\s\-]+(\d{4,7})\b", text)
            if fa_code:
                tracking_code_val = f"NOBAT-{fa_code[1]}"
            elif self.awaiting_cancellation_code:
                bare_code = re.search(r"(?<!\d)(\d{4,7})(?!\d)", text)
                if bare_code:
                    tracking_code_val = f"NOBAT-{bare_code[1]}"

        if self.awaiting_cancellation_code and not tracking_code_val:
            if re.search(r"انصراف|بی ?خیال|ولش کن|نه|خیر|نمی ?خوام|\b(?:never ?mind|stop|back|forget it|no)\b", text):
                self.awaiting_cancellation_code = False
                return self._say(
                    "چشم، لغو نوبت متوقف شد. کمکی هست؟",
                    "Okay, cancellation stopped. How else can I help?",
                )
            if (
                self._detect_doctor_query(text)
                or re.search(r"وقت|نوبت آزاد|رزرو|پزشک|دکترها|تخصص|هزینه|ویزیت|آدرس|شعبه|نوبت قبلی|وضعیت نوبت|پرونده|\b(?:book|appointment|slots?|available|doctors?|specialty|address|fees?|my appointments?|check my booking)\b", text)
            ):
                self.awaiting_cancellation_code = False
            else:
                return self._say(
                    "لطفاً کد پیگیری را بفرمایید، مثلاً نوبت ۱۰۰۲؛ یا بگویید «انصراف».",
                    "Please say the tracking code, like Nobat 1002, or say never mind.",
                )

        if self.awaiting_name_correction:
            if re.search(r"انصراف|بی ?خیال|ولش کن|نه|خیر|نمی ?خوام|\b(?:never ?mind|stop|back|forget it|no)\b", text):
                self.awaiting_name_correction = False
                return self._say(
                    "چشم، تغییر نام متوقف شد. چطور کمکتان کنم؟",
                    "Okay, name update cancelled. How else can I help?",
                )
            return self._apply_name_correction(raw)

        if re.search(
            r"(?:اسم|نام|فامیل|نام خانوادگی).*(?:اشتباه|تصحیح|عوض|تغییر|ویرایش|اصلاح)|(?:تصحیح|عوض|تغییر|ویرایش|اصلاح).*(?:اسم|نام|فامیل)|\b(?:change|correct|fix|update|wrong)\b.*\bname\b",
            text,
        ):
            self.awaiting_name_correction = True
            return self._say(
                "حتماً، لطفاً نام و نام خانوادگی صحیح خود را بفرمایید.",
                "Of course—what is your correct first and last name?",
            )

        if tracking_code_val or re.search(r"لغو|کنسل|حذف(?:\s*(?:نوبت|کن|بشه|شود))?|\b(?:cancel|cancellation)\b", text) or (
            "حذف" in text and "نوبت" in text
        ):
            self.awaiting_cancellation_code = not tracking_code_val
            if not tracking_code_val:
                return self._say(
                    "حتماً، کد پیگیری نوبت را بفرمایید، مثلاً نوبت ۱۰۰۲.",
                    "Sure—what's the tracking code, for example Nobat 1002?",
                )
            result = self._tool("cancel_booking", {"tracking_code": tracking_code_val})
            return f"{'✅' if result.get('cancelled') else '⚠️'} {result['message']}"

        if re.search(r"نوبت قبلی|نوبت دارم|نوبتم|وضعیت نوبت|پرونده|\b(?:my appointments?|existing appointment|appointment status|patient record|check my booking)\b", text):
            return self._lookup_bookings(text)

        if self.selected_slot and (_NAME_INTRO.search(raw) or _ID_WITH_LABEL.search(normalize_digits(raw))):
            error = self._extract_patient_fields(raw, collecting=True)
            return error or self._request_patient_details()

        day_filter, time_hint = self._detect_day_filter(text), self._detect_time_hint(text)
        slot_match = _SLOT_CODE.search(text)
        slot_id = slot_match[0].upper() if slot_match else ""
        doctor_query = self._detect_doctor_query(text)
        scheduling = bool(re.search(r"وقت|نوبت|آزاد|خالی|\b(?:book|appointment|availability|slots?|available|opening)\b", text))
        info = bool(re.search(r"پزشک|دکترها|تخصص|هزینه|ویزیت|قیمت|آدرس|شعبه|کجاست|\b(?:doctors|specialties|specialty|address|branch|location|fees?|price|where)\b", text))

        if slot_id:
            doctor_query = self.db.doctor_id_for_slot(slot_id)
            if not doctor_query:
                return self._say(f"نوبت {slot_id} پیدا نشد.", f"Slot {slot_id} was not found.")
        if info and not (day_filter or time_hint or slot_id or scheduling):
            return self._list_doctors(doctor_query, include_addresses=True)

        selecting_slot = bool(doctor_query or slot_id or day_filter or time_hint or scheduling)
        error = self._extract_patient_fields(raw, collecting=self.selected_slot is not None and not selecting_slot)
        if error:
            return error
        if doctor_query:
            return self._offer_slots(doctor_query, day_filter, slot_id, time_hint)
        if self.selected_doctor and selecting_slot:
            return self._offer_slots(self.selected_doctor["doctor_id"], day_filter, slot_id, time_hint)
        if selecting_slot:
            return self._list_doctors("", include_addresses=False)
        if self.selected_slot:
            return self._request_patient_details()
        if re.search(r"سلام|صبح بخیر|عصر بخیر|وقت بخیر|ممنون|مرسی|تشکر|\b(?:hello|hi|good morning|good afternoon|thanks)\b", text):
            return self._say(
                "سلام، در خدمتم! برای کدام پزشک وقت می‌خواهید؟",
                "Hello! Which doctor would you like to book?",
            )
        return self._say(
            "می‌توانم نوبت رزرو یا لغو کنم یا زمان‌های آزاد پزشکان را بگویم. چطور کمکتان کنم؟",
            "I can book, cancel, or check open appointments. How can I help?",
        )

    def _apply_name_correction(self, raw: str) -> str:
        """Offline fallback helper to parse and persist a corrected patient name."""
        cleaned = re.sub(
            r"\b(?:اسمم|نامم|فامیلیم|نام خانوادگیم|نام و نام خانوادگیم|درسته|هست|می‌شه|میشه|است|به|تغییر بده|تصحیح کن|my name is|correct name is|change to|update to)\b",
            " ",
            normalize_persian_text(raw),
            flags=re.IGNORECASE,
        )
        tokens = [
            token for token in re.findall(r"[^\W\d_]+(?:[-'’‌][^\W\d_]+)*", cleaned)
            if token.casefold() not in _NAME_WORDS_TO_SKIP
        ]
        if len(tokens) < 2:
            return self._say(
                "لطفاً نام و نام خانوادگی صحیح را کامل بفرمایید (مثلاً الهام رودکی).",
                "Please provide your full corrected first and last name.",
            )
        new_first, new_last = tokens[0], " ".join(tokens[1:])
        result = self._tool(
            "update_patient_info",
            {"first_name": new_first, "last_name": new_last, "national_id": self.national_id, "phone": self.caller_id},
        )
        self.awaiting_name_correction = False
        if result.get("updated") and result.get("patient"):
            p = result["patient"]
            self.first_name, self.last_name = p["first_name"], p["last_name"]
            self.known_patient = True
            return f"✅ {result['message']}"
        return f"⚠️ {result.get('message', self._say('اصلاح نام انجام نشد.', 'Could not update name.'))}"

    def handle_user_turn(self, user_text: str) -> str:
        """Handle a caller turn directly in Persian."""
        self.start_call()
        raw = (user_text or "").strip()
        if not raw:
            return self._say("لطفاً پیام خود را دوباره بفرمایید.")
        self.history.append({"role": "patient", "text": raw})
        reply = ""
        if self.ai_engine is not None:
            try:
                reply = self.ai_engine.generate_reply(self, raw) or ""
            except Exception:
                reply = ""
        if not reply:
            reply = self._handle_turn(raw)
        self.history.append({"role": "receptionist", "text": reply})
        return reply
