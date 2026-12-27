"""Text normalization used by the semantic result ranking."""

import re
from collections.abc import Iterable
from decimal import Decimal, InvalidOperation
from typing import Any, NamedTuple


_DIGIT_TRANSLATION = str.maketrans(
    "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩",
    "01234567890123456789",
)
_CLINIC_SUBJECT = re.compile(
    r"\b(?:کلینیک|مطب|درمانگاه|بیمارستان|درمان|بیمار\w*|پزشک\w*|دکتر\w*|پرستار\w*|ویزیت\w*|"
    r"نوبت\w*|بیمه\w*|دارو\w*|آزمایش\w*|جراحی|سرطان|قلب|سردرد|تب|درد\w*|علائم|آسیب\w*|تغذیه|سلامت|"
    r"clinic|hospital|doctor|appointment|insurance|medical|symptoms?)\b"
)
_OFF_TOPIC_SUBJECT = re.compile(
    r"\b(?:آب\s*و\s*هوا|هواشناسی|پیش\s*بینی هوا|هوا(?:ی امروز)? (?:چطوره|چگونه است)|"
    r"فوتبال|جام جهانی|لیگ برتر|(?:نتیجه|بازی) (?:پرسپولیس|استقلال|بارسلونا)|"
    r"پایتخت|رئیس\s*جمهور|رییس\s*جمهور|انتخابات|سیاستمدار\w*|"
    r"جک|جوک|دستور پخت|طرز تهیه|لطیفه|آشپزی|"
    r"برنامه\s*نویسی|کد پایتون|کد جاوا\s*اسکریپت|بیت\s*کوین|ارز دیجیتال|بورس|"
    r"فیلم سینمایی|آهنگ|موسیقی|اختراع کرد|"
    r"(?:قیمت|نرخ)\s+(?:روز\s+)?(?:دلار|یورو|طلا|سکه)|"
    r"weather|football|soccer|world cup|election|jokes?|recipe|bitcoin|stock market|python code)\b"
)


def normalize_digits(text: Any) -> str:
    """Convert Persian and Arabic digits to ASCII."""
    return "" if text is None else str(text).translate(_DIGIT_TRANSLATION)


def normalize_persian_text(text: Any) -> str:
    """Normalize Arabic letter variants, digits, case, and whitespace."""
    cleaned = normalize_digits(text).replace("ي", "ی").replace("ك", "ک").replace("\u200c", " ")
    return " ".join(cleaned.casefold().split())


def is_greeting(text: str) -> bool:
    greeting = normalize_persian_text(text).strip(" .!؟?،؛…")
    return greeting in {"سلام", "سلام علیکم", "سلام و عرض ادب", "سلام وقت بخیر", "سلام، وقت بخیر", "درود", "وقت بخیر"}


def is_off_topic_query(text: str) -> bool:
    normalized = normalize_persian_text(text)
    return bool(_OFF_TOPIC_SUBJECT.search(normalized) and not _CLINIC_SUBJECT.search(normalized))


def looks_like_surname(text: str) -> bool:
    word = normalize_persian_text(text).strip(" .!؟?،؛…")
    return bool(re.fullmatch(r"[آابپتثجچحخدذرزژسشصضطظعغفقکگلمنوهی]{3,30}(?:ی|پور|زاده|نژاد)", word))


def contains_phrase(text: str, phrase: str) -> bool:
    return bool(re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", text))


class DoctorProfile(NamedTuple):
    name: str
    specialties: tuple[str, ...]
    visit_fees: str
    appointment_topics: tuple[str, ...] = ()


class KnowledgeTopic(NamedTuple):
    business_id: str
    kind: str
    entity_id: str
    doctor_id: str | None = None


def format_prices(prices: Iterable[tuple[str, str | int | float]]) -> str:
    units = {"IRR": "ریال", "USD": "دلار"}
    digits = str.maketrans("0123456789,.", "۰۱۲۳۴۵۶۷۸۹٬٫")
    labels = []
    for asset, amount in prices:
        if asset not in units:
            continue
        numeric_text = normalize_digits(amount).strip()
        if isinstance(amount, str) and not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", numeric_text):
            continue
        try:
            value = Decimal(numeric_text)
        except InvalidOperation:
            continue
        if value.is_finite() and value >= 0:
            labels.append(f"{value:,f}".translate(digits) + f" {units[asset]}")
    return " - ".join(labels)


def doctor_label(name: str, specialties: tuple[str, ...] = (), visit_fees: str = "") -> str:
    parts = [name]
    if specialties:
        parts.append(f"تخصص {'، '.join(specialties)}")
    if visit_fees:
        parts.append(f"هزینهٔ ویزیت {visit_fees}")
    return "، ".join(parts)
