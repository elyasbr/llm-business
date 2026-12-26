"""Language selection and display text shared by the clinic entry points."""

from __future__ import annotations

import re
from typing import Any, Literal

Language = Literal["fa", "en"]

LANGUAGE_PROMPT = "سلام، به کلینیک سلامت خوش آمدید. چطور می‌توانم کمکتان کنم؟"

_DIGIT_TRANSLATION = str.maketrans(
    "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩",
    "01234567890123456789",
)

DAY_NAMES_EN = {
    "شنبه": "Saturday",
    "یکشنبه": "Sunday",
    "دوشنبه": "Monday",
    "سه‌شنبه": "Tuesday",
    "چهارشنبه": "Wednesday",
    "پنجشنبه": "Thursday",
    "جمعه": "Friday",
}

JALALI_MONTHS_EN = {
    "فروردین": "Farvardin",
    "اردیبهشت": "Ordibehesht",
    "خرداد": "Khordad",
    "تیر": "Tir",
    "مرداد": "Mordad",
    "شهریور": "Shahrivar",
    "مهر": "Mehr",
    "آبان": "Aban",
    "آذر": "Azar",
    "دی": "Dey",
    "بهمن": "Bahman",
    "اسفند": "Esfand",
}

DOCTOR_ALIASES = {
    "dr-mohammadi": ("محمدی", "قلب", "عروق", "اکو", "mohammadi", "cardiology", "cardiologist", "heart"),
    "dr-rezaei": ("رضایی", "داخلی", "گوارش", "کبد", "rezaei", "rezaee", "internal medicine", "gastroenterology", "gastroenterologist"),
    "dr-karimi": ("کریمی", "پوست", "مو", "لیزر", "karimi", "dermatology", "dermatologist", "skin"),
}


def normalize_digits(text: Any) -> str:
    """Convert Persian and Arabic digits to ASCII."""
    return "" if text is None else str(text).translate(_DIGIT_TRANSLATION)


def normalize_persian_text(text: Any) -> str:
    """Normalize Arabic letter variants, digits, case, and whitespace."""
    cleaned = normalize_digits(text).replace("ي", "ی").replace("ك", "ک").replace("\u200c", " ")
    return " ".join(cleaned.casefold().split())


def tr(language: Language | None, fa: str, en: str = "") -> str:
    return fa


def parse_language(text: str) -> Language | None:
    """Recognize explicit language choices in either script."""
    choice = normalize_persian_text(text)
    choice = re.sub(r"[.,،!?؟؛:]", " ", choice)
    choice = re.sub(r"\b(?:please|i (?:would like|prefer|choose)|option|number)\b|لطفا[ً]?|زبان|گزینه|شماره", " ", choice)
    choice = " ".join(choice.split())
    if choice in {"fa", "farsi", "persian", "فارسی", "1", "one", "یک", "اول"}:
        return "fa"
    if choice in {"en", "english", "انگلیسی", "انگلیش", "2", "two", "دو", "دوم"}:
        return "en"
    return None


def contains_phrase(text: str, phrase: str) -> bool:
    return bool(re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", text))


def localized_record(record: dict[str, Any], language: Language) -> dict[str, Any]:
    """Use populated English fields for display while retaining the stored variants."""
    if language == "fa":
        return record
    return {
        key: record.get(f"{key}_en") or value
        for key, value in record.items()
    }


def english_weekday(day_name: str) -> str | None:
    normalized = normalize_persian_text(day_name).replace(" ", "")
    for fa, en in DAY_NAMES_EN.items():
        if normalized == normalize_persian_text(fa).replace(" ", "") or normalized == en.casefold():
            return en
    return None


def english_jalali_date(date: str) -> str | None:
    """Render the stored Jalali date in English without converting calendars."""
    match = re.fullmatch(r"(\d{1,2})\s+(\S+)\s+(\d{4})", normalize_persian_text(date))
    if match:
        day, month, year = match.groups()
        english_month = JALALI_MONTHS_EN.get(month)
        if english_month:
            return f"{day} {english_month} {year}"
    return normalize_digits(date) if date.isascii() and date.strip() else None
