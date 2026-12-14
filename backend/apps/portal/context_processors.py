from django.conf import settings

from apps.customers.phone import display_format, normalize_msisdn


def support(request):
    """Customer care number and email for the portal footer. Empty hides each."""
    phone = settings.SUPPORT_PHONE
    msisdn = normalize_msisdn(phone)
    return {"support_phone": display_format(msisdn) if msisdn else phone,
            "support_tel": f"+{msisdn}" if msisdn else "".join(c for c in phone if c.isdigit() or c == "+"),
            "support_email": settings.SUPPORT_EMAIL}
