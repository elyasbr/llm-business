"""Text normalization used by the semantic result ranking."""

import re
from collections.abc import Iterable
from decimal import Decimal, InvalidOperation
from typing import Any, NamedTuple


_DIGIT_TRANSLATION = str.maketrans(
    "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩",
    "01234567890123456789",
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
