"""
Africa's Talking SMS sender with FIXED bilingual templates (SRS Table 17).

No generated text ever reaches this module: callers pass a template id and placeholder
values only. The English wording is Table 17 verbatim. The Kiswahili versions were drafted
for this prototype and MUST be reviewed by an ACC Kiswahili speaker before launch (Table 17 note).
Templates marked EXTRA are not in Table 17; they carry the FR-WF-03/04 reminders.
"""

from __future__ import annotations

import logging
import uuid
from datetime import timedelta

import httpx
from django.conf import settings
from django.utils import timezone

from core.models import NotificationLog

log = logging.getLogger("hakitrack.sms")

MAX_SMS_CHARS = 306  # two concatenated GSM-7 segments (153 each)

TEMPLATES: dict[str, dict[str, str]] = {
    "COMPLAINT_RECEIVED": {
        "en": "ACC: We have received your complaint. Tracking code {code}. Check status any time: dial {ussd}.",
        "sw": "ACC: Tumepokea malalamiko yako. Nambari ya ufuatiliaji {code}. Angalia hali wakati wowote: piga {ussd}.",
    },
    "DOCUMENTS_NEEDED": {
        "en": "ACC {code}: Please add your fee agreement or demand letter to help us start. Upload here: {link}",
        "sw": "ACC {code}: Tafadhali ongeza mkataba wa ada au barua ya madai ili tuanze. Pakia hapa: {link}",
    },
    "COMPLAINT_REGISTERED": {
        "en": "ACC: Your complaint is registered as {ref}. A State Counsel will review it next.",
        "sw": "ACC: Malalamiko yako yamesajiliwa kama {ref}. Wakili wa Serikali atayakagua baadaye.",
    },
    "UNDER_REVIEW": {
        "en": "ACC {ref}: A State Counsel is now reviewing your complaint. We will tell you the next step.",
        "sw": "ACC {ref}: Wakili wa Serikali sasa anakagua malalamiko yako. Tutakujulisha hatua inayofuata.",
    },
    "ADVOCATE_NOTIFIED": {
        "en": "ACC {ref}: The advocate has been asked to respond by {date}. We will update you when they do.",
        "sw": "ACC {ref}: Wakili ameombwa kujibu kabla ya {date}. Tutakujulisha atakapojibu.",
    },
    "NOTICE_TO_ADVOCATE": {
        "en": "ACC {ref}: A notice has been issued to you. Respond by {date}: {link}",
        "sw": "ACC {ref}: Umetolewa ilani. Jibu kabla ya {date}: {link}",
    },
    "RESPONSE_RECEIVED": {
        "en": "ACC {ref}: The advocate has responded. Your case is back with the State Counsel.",
        "sw": "ACC {ref}: Wakili amejibu. Kesi yako imerudi kwa Wakili wa Serikali.",
    },
    "RESPONSE_OVERDUE": {
        "en": "ACC {ref}: The advocate has not yet responded. We have sent a reminder and escalated the file.",
        "sw": "ACC {ref}: Wakili bado hajajibu. Tumetuma ukumbusho na kupeleka faili ngazi ya juu.",
    },
    "MEDIATION_SCHEDULED": {
        "en": "ACC {ref}: Mediation is set for {date} at {time}. Reply HELP for details.",
        "sw": "ACC {ref}: Usuluhishi umepangwa {date} saa {time}. Jibu HELP kwa maelezo.",
    },
    "DECISION_ISSUED": {
        "en": "ACC {ref}: A decision letter has been issued. Verify it at {verify} using code {vcode}.",
        "sw": "ACC {ref}: Barua ya uamuzi imetolewa. Ithibitishe kwenye {verify} kwa nambari {vcode}.",
    },
    "CASE_CLOSED": {
        "en": "ACC {ref}: Your case is now {outcome}. Letter details are on {verify}.",
        "sw": "ACC {ref}: Kesi yako sasa {outcome}. Maelezo ya barua yako kwenye {verify}.",
    },
    # EXTRA (FR-WF-03): reminders to the respondent advocate.
    "ADVOCATE_REMINDER": {
        "en": "ACC {ref}: Reminder - your response is due {date}. Respond here: {link}",
        "sw": "ACC {ref}: Ukumbusho - jibu lako linatakiwa {date}. Jibu hapa: {link}",
    },
    "ADVOCATE_OVERDUE": {
        "en": "ACC {ref}: Your response was due {date} and is now overdue. Respond here: {link}",
        "sw": "ACC {ref}: Jibu lako lilitakiwa {date} na sasa limechelewa. Jibu hapa: {link}",
    },
    # EXTRA (FR-NTF-05): one-time code for the web tracker.
    "TRACKING_OTP": {
        "en": "ACC: Your HakiTrack code is {otp}. It expires in 10 minutes. Do not share it.",
        "sw": "ACC: Nambari yako ya HakiTrack ni {otp}. Inaisha baada ya dakika 10. Usimpe mtu.",
    },
}

OUTCOME_WORDS = {"CLOSED": {"en": "closed", "sw": "imefungwa"}, "REFERRED_ADT": {"en": "referred to the Tribunal", "sw": "imepelekwa kwa Baraza"}}


def render(template_id: str, lang: str = "en", **ctx) -> str:
    lang = lang if lang in ("en", "sw") else "en"
    return TEMPLATES[template_id][lang].format(**ctx)


def _gateway_url() -> str:
    host = "api.sandbox.africastalking.com" if settings.HAKITRACK["AT_USERNAME"] == "sandbox" else "api.africastalking.com"
    return f"https://{host}/version1/messaging"


def deliver(log_id: int) -> NotificationLog:
    """POST one queued NotificationLog row to Africa's Talking. Raises httpx.HTTPError on failure (task retries)."""
    entry = NotificationLog.objects.get(pk=log_id)
    cfg = settings.HAKITRACK
    if not cfg["AT_API_KEY"]:
        # No credentials: prototype "dry run" so the full flow works offline. Logged, never silent.
        entry.status, entry.gateway_msg_id, entry.sent_at_utc = NotificationLog.Status.SENT, f"MOCK-{uuid.uuid4().hex[:12]}", timezone.now()
        entry.save()
        log.warning("SMS DRY-RUN to %s: %s", entry.recipient, entry.body)
        return entry
    resp = httpx.post(
        _gateway_url(),
        headers={"ApiKey": cfg["AT_API_KEY"], "Accept": "application/json"},
        data={"username": cfg["AT_USERNAME"], "to": entry.recipient, "message": entry.body},
        timeout=10,
    )
    resp.raise_for_status()
    recipients = resp.json().get("SMSMessageData", {}).get("Recipients", [])
    if not recipients or recipients[0].get("statusCode") not in (100, 101, 102):
        entry.status = NotificationLog.Status.FAILED
        entry.save()
        raise httpx.HTTPError(f"Africa's Talking rejected the message: {recipients}")
    entry.status, entry.gateway_msg_id, entry.sent_at_utc = NotificationLog.Status.SENT, recipients[0].get("messageId", ""), timezone.now()
    entry.save()
    return entry


def queue_sms(case, template_id: str, *, recipient_role: str, to: str, lang: str = "en", **ctx) -> NotificationLog | None:
    """Render a fixed template, record it, and hand delivery to Celery (retry with back-off)."""
    if not to:
        return None
    body = render(template_id, lang, **ctx)
    assert len(body) <= MAX_SMS_CHARS, f"{template_id}/{lang} exceeds two SMS segments"
    entry = NotificationLog.objects.create(
        case=case, channel=NotificationLog.Channel.SMS, template_id=template_id, recipient_role=recipient_role,
        recipient=to, language=lang, body=body,
    )
    from django.db import transaction

    from comms.tasks import send_sms_task

    transaction.on_commit(lambda: send_sms_task.delay(entry.pk))
    return entry


def public_url(path: str) -> str:
    return settings.HAKITRACK["PUBLIC_BASE_URL"].rstrip("/") + path


def fmt_date(dt) -> str:
    """dd/mm/yyyy in EAT."""
    return timezone.localtime(dt).strftime("%d/%m/%Y")
