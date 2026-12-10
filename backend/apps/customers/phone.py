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


def local_format(msisdn: str) -> str:
    """254712345678 -> 0712345678, the way customers write it. Anything else is returned as it is."""
    return f"0{msisdn[3:]}" if re.fullmatch(r"254\d{9}", msisdn) else msisdn
