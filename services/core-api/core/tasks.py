"""Celery tasks: AI triage dispatch (core -> ai-worker) and the statutory SLA scanner (FR-WF-03/04)."""

from __future__ import annotations

import logging
from datetime import timedelta

import httpx
from celery import shared_task
from django.conf import settings
from django.core.mail import send_mail
from django.utils import timezone

from comms import sms

from . import fsm, services
from .models import (
    AITriageOutput, AuditLogEntry, Case, CaseState, LegalCorpusChunk, NotificationLog, OCRAndExtraction, Route,
    StaffProfile, StaffRole,
)

log = logging.getLogger("hakitrack.tasks")
S = CaseState

ROUTE_MAP = {
    "SECTION_53_6_REIMBURSEMENT_AND_NOTICE": Route.SUMMARY_REIMBURSEMENT,
    "SECTION_53_4_NOTICE_TO_SHOW_CAUSE": Route.NOTICE_TO_SHOW_CAUSE,
    "MEDIATION": Route.MEDIATION,
    "REFER_TO_ADT": Route.REFER_ADT,
    "REQUEST_DOCUMENTS": Route.REQUEST_DOCUMENTS,
}
REQUIRED_KEYS = {"schema_version", "case_id", "model_metadata", "ocr_extractions", "financial_reconciliation", "completeness_check",
                 "route_recommendation", "harm_urgency_inputs", "investigator_brief_sentences", "citation_guard_report"}


def build_triage_payload(case: Case) -> dict:
    """Playbook 5.1 request."""
    services.ensure_pii_vault(case)
    adv = case.advocate
    return {
        "case_id": str(case.pk),
        "acc_reference": case.acc_reference,
        "trigger_event": "CITIZEN_SUBMISSION",
        "is_synthetic": case.is_synthetic,
        "preferred_lang": case.complainant.preferred_lang,
        "complainant": {"raw_name": case.complainant.full_name, "raw_phone": case.complainant.phone_e164 or None,
                        "raw_id_number": services.vault_value(case, "[COMPLAINANT_ID_1]") or None, "postal_address": None},
        "advocate": {"raw_name": adv.full_name, "lsk_number": adv.lsk_adm_no, "firm_name": adv.firm_name or None,
                     "postal_address": adv.postal_address or None},
        "claim_details": {"allegation_category": case.category, "claimed_amount_kes": float(case.amount_kes or 0), "narrative_text": case.narrative},
        "exhibits": [
            {"exhibit_id": str(a.pk), "exhibit_number": a.exhibit_no, "artifact_type": a.artifact_type, "minio_object_key": a.file.name,
             "sha256_hash": a.sha256_hash, "mime_type": a.mime_type}
            for a in case.artifacts.filter(party_tag="COMPLAINANT")
        ],
        "repeat_respondent_stats": {"prior_active_complaints": adv.prior_open_count, "prior_disciplinary_findings": adv.prior_findings_count,
                                    "matched_advocate_id": adv.lsk_adm_no},
    }


def call_ai_worker(payload: dict) -> dict:
    resp = httpx.post(f"{settings.HAKITRACK['AI_WORKER_URL']}/api/v1/triage", json=payload, timeout=60)
    resp.raise_for_status()
    data = resp.json()
    missing = REQUIRED_KEYS - data.keys()
    if missing:
        raise ValueError(f"ai-worker response missing keys: {sorted(missing)}")
    return data


def persist_triage(case: Case, data: dict) -> AITriageOutput:
    """Write OCRAndExtraction + AITriageOutput (always PENDING: AI proposes, people dispose)."""
    services.ensure_pii_vault(case)
    claimed = float(case.amount_kes or 0)
    recon = data["financial_reconciliation"]
    by_no = {a.exhibit_no: a for a in case.artifacts.all()}
    for ex in data["ocr_extractions"]:
        artifact = by_no.get(ex["exhibit_number"])
        if not artifact:
            continue
        fields = ex.get("extracted_fields", {})
        amount = fields.get("amount_kes", fields.get("billed_amount_kes"))
        mismatch = amount is not None and abs(float(amount) - claimed) > 0.005
        mismatch = mismatch or (artifact.artifact_type in ("MPESA_STATEMENT", "BANK_STATEMENT") and recon["discrepancy_detected"])
        OCRAndExtraction.objects.update_or_create(
            artifact=artifact,
            defaults={"extracted_fields_json": fields, "page_confidence_json": [ex.get("mean_confidence")] * max(1, ex.get("pages_processed", 1)),
                      "mismatch_flag": bool(mismatch)},
        )
    cited = sorted({s["citation_chunk_id"] for s in data["investigator_brief_sentences"] if s.get("citation_chunk_id")})
    harm = data["harm_urgency_inputs"]
    route = data["route_recommendation"]
    out = AITriageOutput.objects.create(
        case=case, model_name=data["model_metadata"]["model_name"], recommended_route=ROUTE_MAP.get(route["primary_route"], ""),
        harm_score=min(100, round(harm["composite_urgency_score"] * 10)), confidence=route["confidence_score"], brief_json=data,
        cited_chunk_ids=cited, guard_stripped_count=data["citation_guard_report"]["citations_stripped"],
        requires_manual_assessment=bool(data.get("requires_manual_assessment")) or route["primary_route"] not in ROUTE_MAP,
    )
    out.cited_chunks.set(LegalCorpusChunk.objects.filter(chunk_id__in=cited))
    return out


def persist_manual_fallback(case: Case, reason: str) -> AITriageOutput:
    """AI unavailable or invalid twice: route to manual officer assessment (SRS Table 26)."""
    return AITriageOutput.objects.create(case=case, model_name="none", requires_manual_assessment=True, brief_json={"error": reason})


@shared_task(bind=True, name="core.run_triage")
def run_triage(self, case_id: str):
    case = Case.objects.select_related("complainant", "advocate").get(pk=case_id)
    if case.state != S.SUBMITTED:
        return {"skipped": case.state}
    try:
        data = call_ai_worker(build_triage_payload(case))
    except (httpx.HTTPError, ValueError) as exc:  # network error, 5xx, 501 (MOCK_LLM off), invalid JSON
        if self.request.retries < 1:  # "Invalid output is retried once"
            raise self.retry(exc=exc, countdown=10)
        log.error("AI triage failed for %s: %s", case_id, exc)
        persist_manual_fallback(case, str(exc))
        AuditLogEntry.append(action="AI_TRIAGE_FAILED", obj=case, details={"error": str(exc)[:300]})
        return {"manual": True}
    out = persist_triage(case, data)
    AuditLogEntry.append(action="AI_TRIAGE_COMPLETED", obj=out, details={"case": case_id, "model": out.model_name, "route": out.recommended_route})
    missing = [d for d in data["completeness_check"]["missing_critical_documents"] if d in services.CRITICAL_DOCS]
    if missing and not case.transitions.filter(to_state=S.AWAITING_DOCUMENTS).exists():
        fsm.transition(case, S.AWAITING_DOCUMENTS, reason="Missing: " + ", ".join(missing))
        link = services.issue_upload_link(case)
        sms.queue_sms(case, "DOCUMENTS_NEEDED", recipient_role="COMPLAINANT", to=case.complainant.phone_e164,
                      lang=case.complainant.preferred_lang, code=case.tracking_code, link=link)
    return {"triage_id": out.pk, "missing": missing}


# ---------------------------------------------------------------------------
# Statutory SLA scanner (UTC)
# ---------------------------------------------------------------------------
def _already(case: Case, key: str) -> bool:
    """SLA events are idempotent: the audit ledger is the marker (an SMS may legitimately not be sendable)."""
    return AuditLogEntry.objects.filter(action="SLA_EVENT", object_id=str(case.pk), details_json__event=key).exists()


def _staff_email(case: Case, key: str, role: str, recipients: list[str], subject: str, body: str) -> None:
    entry = NotificationLog.objects.create(case=case, channel=NotificationLog.Channel.EMAIL, template_id=key, recipient_role=role,
                                           recipient=", ".join(recipients), body=body)
    if recipients:
        try:
            send_mail(subject, body, None, recipients)
            entry.status, entry.sent_at_utc = NotificationLog.Status.SENT, timezone.now()
        except OSError:
            entry.status = NotificationLog.Status.FAILED
    else:
        entry.status = NotificationLog.Status.FAILED  # nobody to tell: visible to the registry
    entry.save()


def scan_response_deadlines(now=None) -> dict:
    """T-7/T-2 reminders, T+0 overdue, T+1 officer escalation, T+7 head-of-section escalation. Idempotent."""
    cfg = settings.HAKITRACK
    now = now or timezone.now()
    fired: list[str] = []
    for case in Case.objects.filter(state=S.NOTICE_ISSUED, response_due_at_utc__isnull=False).select_related("advocate", "complainant", "assigned_officer"):
        due = services.effective_due(case)
        token = case.advocate_responses.filter(token_used_at_utc=None).order_by("-id").values_list("one_time_token", flat=True).first()
        link = sms.public_url(f"/advocate/portal/{token}/") if token else ""
        due_s, ref = sms.fmt_date(due), case.acc_reference

        def mark(key, body_log):
            AuditLogEntry.append(action="SLA_EVENT", obj=case, details={"event": key, **body_log})
            fired.append(f"{case.acc_reference}:{key}")

        for days in cfg["REMINDER_DAYS"]:
            key = f"SLA_REMINDER_T-{days}"
            if now >= due - timedelta(days=days) and now < due and not _already(case, key):
                sms.queue_sms(case, "ADVOCATE_REMINDER", recipient_role="ADVOCATE", to=case.advocate.phone, lang="en", ref=ref, date=due_s, link=link)
                mark(key, {"due": due.isoformat()})
        if now >= due and not _already(case, "SLA_OVERDUE_T+0"):
            sms.queue_sms(case, "ADVOCATE_OVERDUE", recipient_role="ADVOCATE", to=case.advocate.phone, lang="en", ref=ref, date=due_s, link=link)
            mark("SLA_OVERDUE_T+0", {"due": due.isoformat()})
        if now >= due + timedelta(days=cfg["ESCALATE_OFFICER_DAYS"]) and not _already(case, "SLA_ESCALATE_OFFICER_T+1"):
            officer = [case.assigned_officer.email] if case.assigned_officer and case.assigned_officer.email else []
            _staff_email(case, "SLA_ESCALATE_OFFICER_T+1", "OFFICER", officer, f"[HakiTrack] {ref} advocate response overdue",
                         f"The advocate's response to {ref} was due {due_s} and has not been received.")
            sms.queue_sms(case, "RESPONSE_OVERDUE", recipient_role="COMPLAINANT", to=case.complainant.phone_e164, lang=case.complainant.preferred_lang, ref=ref)
            mark("SLA_ESCALATE_OFFICER_T+1", {})
        if now >= due + timedelta(days=cfg["ESCALATE_HOS_DAYS"]) and not _already(case, "SLA_ESCALATE_HOS_T+7"):
            hos = list(StaffProfile.objects.filter(role=StaffRole.HEAD_OF_SECTION, user__is_active=True).exclude(user__email="").values_list("user__email", flat=True))
            _staff_email(case, "SLA_ESCALATE_HOS_T+7", "HEAD_OF_SECTION", hos, f"[HakiTrack] ESCALATION {ref} overdue 7+ days",
                         f"{ref}: advocate response is more than {cfg['ESCALATE_HOS_DAYS']} days overdue (due {due_s}).")
            mark("SLA_ESCALATE_HOS_T+7", {})
    return {"fired": fired}


@shared_task(name="core.scan_response_deadlines")
def scan_response_deadlines_task():
    return scan_response_deadlines()
