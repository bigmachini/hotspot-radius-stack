from django.conf import settings


def support(request):
    """Customer care number for the portal footer and the login page. Empty hides it."""
    phone = settings.SUPPORT_PHONE
    return {"support_phone": phone, "support_tel": "".join(c for c in phone if c.isdigit() or c == "+")}
