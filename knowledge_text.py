"""Text normalization used by the semantic result ranking."""

import re
from typing import Any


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


def contains_phrase(text: str, phrase: str) -> bool:
    return bool(re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", text))
