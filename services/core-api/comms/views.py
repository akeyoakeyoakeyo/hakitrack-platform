"""Africa's Talking webhooks: delivery receipts and USSD sessions. Form-encoded in, text/plain (USSD) out."""

import hmac

from django.conf import settings
from django.http import HttpResponse, HttpResponseForbidden
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from core.models import AuditLogEntry, NotificationLog

from . import ussd

DELIVERED = {"success", "delivered"}
FAILED = {"failed", "rejected", "undelivered", "absentsubscriber", "userinsufficientcredit"}


def _authorised(request) -> bool:
    expected = settings.HAKITRACK["AT_WEBHOOK_TOKEN"]
    return not expected or hmac.compare_digest(request.GET.get("token", ""), expected)


@csrf_exempt
@require_POST
def dlr_webhook(request):
    if not _authorised(request):
        return HttpResponseForbidden("bad token")
    msg_id, status = request.POST.get("id", ""), request.POST.get("status", "").lower()
    entry = NotificationLog.objects.filter(gateway_msg_id=msg_id).first() if msg_id else None
    if entry is None:
        return HttpResponse("unknown id", status=404)
    if status in DELIVERED:
        entry.status = NotificationLog.Status.DELIVERED
    elif status in FAILED:
        entry.status = NotificationLog.Status.FAILED
    entry.retry_count = max(entry.retry_count, int(request.POST.get("retryCount") or 0))
    entry.save()
    if entry.status == NotificationLog.Status.FAILED:  # persistent failure is flagged to the registry (Table 26)
        AuditLogEntry.append(action="SMS_DELIVERY_FAILED", obj=entry, details={"case": str(entry.case_id), "reason": request.POST.get("failureReason", "")})
    return HttpResponse("OK")


@csrf_exempt
@require_POST
def ussd_session(request):
    body = ussd.handle(request.POST.get("phoneNumber", "").strip(), request.POST.get("text", ""))
    return HttpResponse(body, content_type="text/plain; charset=utf-8")
