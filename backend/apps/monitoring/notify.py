"""Sending alerts and reports: email to ALERT_EMAILS, SMS to ALERT_PHONES for the severities in
ALERT_SMS_SEVERITIES. An empty list turns that channel off."""
import logging
import smtplib

import requests
from django.conf import settings
from django.core.mail import send_mail

from apps.customers.phone import normalize_msisdn
from apps.payments.sms import send_sms

log = logging.getLogger(__name__)


def send_email(subject: str, body: str) -> bool:
    to = settings.MONITOR["ALERT_EMAILS"]
    if not (to and settings.EMAIL_HOST):
        return False
    try:
        return send_mail(f"Kredoh WiFi: {subject}", body, settings.DEFAULT_FROM_EMAIL, to) > 0
    except (smtplib.SMTPException, OSError) as exc:
        log.error("Monitoring email failed: %s", type(exc).__name__)
        return False


def send_text(text: str) -> bool:
    sent = False
    for phone in settings.MONITOR["ALERT_PHONES"]:
        msisdn = normalize_msisdn(phone)
        if not msisdn:
            continue
        try:
            sent = send_sms(msisdn, text[:160]).ok or sent
        except requests.RequestException as exc:
            log.error("Monitoring SMS failed: %s", type(exc).__name__)
    return sent


def deliver(subject: str, body: str, severity: str) -> bool:
    """True if at least one email or SMS went out."""
    emailed = send_email(subject, body)
    texted = severity in settings.MONITOR["ALERT_SMS_SEVERITIES"] and send_text(f"Kredoh WiFi: {subject}")
    return emailed or texted
