import re

# Spaces, dashes, dots, brackets, and the invisible marks phones add when a number is copied from contacts.
_IGNORED = re.compile("[\\s\\-().\u200b-\u200f\u202a-\u202e\u2060-\u2069]")
_KENYAN = re.compile(r"(?:(?:\+|00)?254)?0?([71][0-9]{8})")


def normalize_msisdn(raw: str) -> str | None:
    """Any usual way of writing a Kenyan mobile number -> 254712345678 (Safaricom STK format).

    0712345678, 712345678, 254712345678, +254 712 345 678, 00254712345678, 2540712345678.
    """
    m = _KENYAN.fullmatch(_IGNORED.sub("", raw or ""))
    return f"254{m.group(1)}" if m else None


def local_format(msisdn: str) -> str:
    """254712345678 -> 0712345678, the way customers write it. Anything else is returned as it is."""
    return f"0{msisdn[3:]}" if re.fullmatch(r"254\d{9}", msisdn) else msisdn


def display_format(msisdn: str) -> str:
    """254712345678 -> 0712 345 678, for web pages."""
    local = local_format(msisdn)
    return f"{local[:4]} {local[4:7]} {local[7:]}" if local != msisdn else msisdn
