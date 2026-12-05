import re

_PATTERNS = [
    (re.compile(r"^(?:\+?254|0)?([71]\d{8})$"), "254{}"),
]


def normalize_msisdn(raw: str) -> str | None:
    """0712345678 / +254712345678 / 712345678 -> 254712345678 (Safaricom STK format)."""
    digits = re.sub(r"[\s\-()]", "", raw or "")
    for pattern, fmt in _PATTERNS:
        m = pattern.match(digits)
        if m:
            return fmt.format(m.group(1))
    return None
