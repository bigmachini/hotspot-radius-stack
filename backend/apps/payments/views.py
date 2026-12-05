import json
import logging

from django.conf import settings
from django.http import HttpResponseForbidden, JsonResponse
from django.utils.crypto import constant_time_compare
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .models import MpesaCallback
from .services import handle_callback

log = logging.getLogger(__name__)


@csrf_exempt
@require_POST
def stk_callback(request, token):
    """Daraja posts the STK result here.

    The secret token in the URL stops strangers from posting fake results. As a
    further check you can restrict this path to Safaricom's published IPs in nginx.
    """
    expected = settings.MPESA["CALLBACK_TOKEN"]
    if not expected or not constant_time_compare(token, expected):
        return HttpResponseForbidden()
    try:
        body = json.loads(request.body)
    except ValueError:
        return JsonResponse({"ResultCode": 1, "ResultDesc": "Bad JSON"}, status=400)

    checkout_id = body.get("Body", {}).get("stkCallback", {}).get("CheckoutRequestID", "")
    record = MpesaCallback.objects.create(
        checkout_request_id=checkout_id or "",
        body=body,
        remote_addr=request.META.get("HTTP_X_FORWARDED_FOR", "").split(",")[0].strip() or None,
    )
    try:
        payment = handle_callback(body)
        if payment:
            record.payment = payment
            record.save(update_fields=["payment"])
    except Exception:
        # Still acknowledge, so Safaricom does not retry forever; the reconcile task re-queries.
        log.exception("Failed processing callback %s", checkout_id)
    return JsonResponse({"ResultCode": 0, "ResultDesc": "Accepted"})
