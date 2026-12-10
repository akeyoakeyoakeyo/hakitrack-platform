"""
Domain service layer. Views and Celery tasks call these; they never mutate case state directly,
only through core.fsm (inter-app access goes through service interfaces, Playbook Section 6).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from datetime import datetime, timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from comms import sms

from . import fsm, storage
from .errors import DomainError
from .i18n import next_step, state_label
from .models import (
    AdvocateResponse, Advocate, AITriageOutput, ArtifactType, AuditLogEntry, Case, CaseCategory, CaseState,
    Complainant, EvidenceArtifact, LetterType, NoticeAndLetter, OCRAndExtraction, OfficerDecision, PartyTag,
    PIITokenVault, Route, StaffProfile, StaffRole, generate_one_time_token, sha256_hex,
)

S = CaseState
OPEN_STATES = [s for s in S.values if s not in (S.DRAFT, S.DECIDED, S.REFERRED_ADT, S.CLOSED)]
CRITICAL_DOCS = {"PROOF_OF_PAYMENT", "LETTER_OF_ENGAGEMENT_OR_INSTRUCTIONS"}
PHONE_RE = re.compile(r"^\+254\d{9}$")


def normalise_phone(raw: str) -> str:
    digits = re.sub(r"[\s\-()]", "", raw or "")
    if digits.startswith("0") and len(digits) == 10:
        digits = "+254" + digits[1:]
    elif digits.startswith("254"):
        digits = "+" + digits
    if not PHONE_RE.match(digits):
        raise DomainError("VALIDATION_ERROR", "Phone number must be a Kenyan number, e.g. 0712345678.",
                          "Nambari ya simu lazima iwe ya Kenya, mfano 0712345678.")
    return digits


# ---------------------------------------------------------------------------
# PII vault (Rule 3: redact before you reason)
# ---------------------------------------------------------------------------
def ensure_pii_vault(case: Case, *, national_id: str = "") -> None:
    wanted = [
        ("[COMPLAINANT_1]", case.complainant.full_name, "PERSON"),
        ("[COMPLAINANT_PHONE_1]", case.complainant.phone_e164, "PHONE_NUMBER"),
        ("[ADVOCATE_1]", case.advocate.full_name, "PERSON"),
        ("[ADVOCATE_FIRM_1]", case.advocate.firm_name, "ORGANISATION"),
    ]
    if national_id:
        wanted.append(("[COMPLAINANT_ID_1]", national_id, "NATIONAL_ID"))
    for label, value, kind in wanted:
        if value:
            PIITokenVault.objects.get_or_create(case=case, token_label=label, defaults={"original_value": value, "entity_type": kind})


def redact_text(case: Case, text: str) -> str:
    tokens = sorted(case.pii_tokens.all(), key=lambda t: len(t.original_value), reverse=True)
    for t in tokens:
        text = re.sub(re.escape(t.original_value), t.token_label, text, flags=re.IGNORECASE)
    return text


def vault_value(case: Case, label: str) -> str:
    row = case.pii_tokens.filter(token_label=label).first()
    return row.original_value if row else ""


# ---------------------------------------------------------------------------
# Intake (SC-01, SC-02)
# ---------------------------------------------------------------------------
def refresh_advocate_stats(advocate: Advocate, exclude: Case | None = None) -> None:
    qs = advocate.cases.filter(state__in=OPEN_STATES)
    if exclude:
        qs = qs.exclude(pk=exclude.pk)
    advocate.prior_open_count = qs.count()
    advocate.save(update_fields=["prior_open_count"])


@transaction.atomic
def create_submission(data: dict, files: list[tuple]) -> Case:
    """files: [(UploadedFile, artifact_type)]"""
    if not data.get("consent"):
        raise DomainError("CONSENT_REQUIRED", "Data-protection consent is required before submission.",
                          "Idhini ya ulinzi wa data inahitajika kabla ya kuwasilisha.")
    phone = normalise_phone(data["phone"])
    national_id = re.sub(r"\D", "", data.get("national_id", ""))
    if not 6 <= len(national_id) <= 10:
        raise DomainError("VALIDATION_ERROR", "National ID must be 6 to 10 digits.", "Kitambulisho lazima kiwe na tarakimu 6 hadi 10.")
    now = timezone.now()
    complainant = Complainant.objects.create(
        full_name=data["full_name"].strip(), phone_e164=phone, email=data.get("email", ""),
        national_id_hash=Complainant.hash_national_id(national_id), preferred_lang=data.get("preferred_lang", "en"),
        consent_at_utc=now,
    )
    advocate, _ = Advocate.objects.get_or_create(
        lsk_adm_no=data["advocate_lsk_no"].strip(),
        defaults={"full_name": data["advocate_name"].strip(), "firm_name": data.get("advocate_firm", "")},
    )
    case = Case.objects.create(
        complainant=complainant, advocate=advocate, category=data["category"], narrative=data["narrative"].strip(),
        amount_kes=data.get("amount_kes"), is_synthetic=True,
    )
    ensure_pii_vault(case, national_id=national_id)
    for upload, artifact_type in files:
        storage.ingest_exhibit(case, upload, party_tag=PartyTag.COMPLAINANT, artifact_type=artifact_type)
    refresh_advocate_stats(advocate, exclude=case)
    fsm.transition(case, S.SUBMITTED, reason="Complainant submitted via web wizard")
    lang = complainant.preferred_lang
    sms.queue_sms(case, "COMPLAINT_RECEIVED", recipient_role="COMPLAINANT", to=phone, lang=lang,
                  code=case.tracking_code, ussd=settings.HAKITRACK["AT_USSD_CODE"])
    from .tasks import run_triage

    transaction.on_commit(lambda: run_triage.delay(str(case.pk)))
    return case


def issue_upload_link(case: Case) -> str:
    case.upload_token = generate_one_time_token()
    case.upload_token_expires_at_utc = timezone.now() + timedelta(days=settings.HAKITRACK["UPLOAD_LINK_TTL_DAYS"])
    case.save(update_fields=["upload_token", "upload_token_expires_at_utc"])
    return sms.public_url(f"/intake/upload-missing/{case.upload_token}/")


def case_by_upload_token(token: str) -> Case:
    case = Case.objects.filter(upload_token=token).select_related("complainant", "advocate").first()
    if not case or not case.upload_token_expires_at_utc or case.upload_token_expires_at_utc < timezone.now():
        raise DomainError("TOKEN_INVALID", "This upload link is invalid or has expired.", "Kiungo hiki si halali au kimeisha muda.", 403)
    if case.state != S.AWAITING_DOCUMENTS:
        raise DomainError("TOKEN_INVALID", "This case is not waiting for documents.", "Kesi hii haisubiri nyaraka.", 403)
    return case


def missing_documents(case: Case) -> list[str]:
    types = set(case.artifacts.values_list("artifact_type", flat=True))
    missing = []
    if not types & {ArtifactType.MPESA_STATEMENT, ArtifactType.BANK_STATEMENT}:
        missing.append("PROOF_OF_PAYMENT")
    if ArtifactType.ENGAGEMENT_LETTER not in types and ArtifactType.DEMAND_LETTER not in types:
        missing.append("LETTER_OF_ENGAGEMENT_OR_INSTRUCTIONS")
    return missing


@transaction.atomic
def attach_missing_documents(case: Case, files: list[tuple]) -> list[EvidenceArtifact]:
    out = [storage.ingest_exhibit(case, f, party_tag=PartyTag.COMPLAINANT, artifact_type=t) for f, t in files]
    if not missing_documents(case):
        case.upload_token = None  # one-time: burn the link once complete
        case.save(update_fields=["upload_token"])
        fsm.transition(case, S.SUBMITTED, reason="Missing documents supplied")
        from .tasks import run_triage

        transaction.on_commit(lambda: run_triage.delay(str(case.pk)))
    return out


# ---------------------------------------------------------------------------
# Registry clerk (SC-06/07)
# ---------------------------------------------------------------------------
def least_loaded_counsel() -> StaffProfile:
    profile = (
        StaffProfile.objects.filter(role=StaffRole.STATE_COUNSEL, user__is_active=True)
        .annotate(load=Count("user__assigned_cases", filter=Q(user__assigned_cases__state__in=OPEN_STATES)))
        .order_by("load", "user__id").first()
    )
    if not profile:
        raise DomainError("NO_COUNSEL_AVAILABLE", "No active State Counsel account to assign.", "Hakuna Wakili wa Serikali wa kukabidhiwa.", 409)
    return profile


@transaction.atomic
def register_case(case: Case, clerk, *, verified_amount=None) -> Case:
    if not case.artifacts.exists():
        raise DomainError("NO_EXHIBITS", "A case needs at least one exhibit before registration.", "Kesi inahitaji angalau kielelezo kimoja.")
    for artifact in case.artifacts.filter(extraction__isnull=True):  # clerk manually confirms un-OCR'd exhibits
        OCRAndExtraction.objects.create(artifact=artifact)
    now = timezone.now()
    OCRAndExtraction.objects.filter(artifact__case=case).update(clerk_confirmed=True, confirmed_by=clerk, confirmed_at_utc=now)
    if verified_amount is not None:
        case.amount_kes = verified_amount
        case.save(update_fields=["amount_kes"])
        AuditLogEntry.append(action="AMOUNT_VERIFIED", obj=case, actor=clerk, details={"verified_amount_kes": str(verified_amount)})
    fsm.transition(case, S.REGISTERED, actor=clerk, reason="Clerk confirmed extracted fields")
    lang = case.complainant.preferred_lang
    sms.queue_sms(case, "COMPLAINT_REGISTERED", recipient_role="COMPLAINANT", to=case.complainant.phone_e164, lang=lang, ref=case.acc_reference)
    case.assigned_officer = least_loaded_counsel().user
    case.save(update_fields=["assigned_officer"])
    fsm.transition(case, S.PENDING_REVIEW, actor=clerk, reason="Auto-assigned by workload")
    sms.queue_sms(case, "UNDER_REVIEW", recipient_role="COMPLAINANT", to=case.complainant.phone_e164, lang=lang, ref=case.acc_reference)
    return case


def duplicate_warnings(case: Case) -> list[dict]:
    qs = Case.objects.filter(advocate=case.advocate, complainant__phone_e164=case.complainant.phone_e164).exclude(pk=case.pk)
    return [{"case_id": str(c.pk), "reference": c.acc_reference or c.tracking_code, "state": c.state} for c in qs]


# ---------------------------------------------------------------------------
# Counsel decisions & letters (SC-09..SC-11)
# ---------------------------------------------------------------------------
def latest_triage(case: Case) -> AITriageOutput | None:
    return case.triage_outputs.first()


@transaction.atomic
def record_route(case: Case, officer, *, accept: bool, route: str = "", override_reason: str = "", field: str = "route",
                 written_reasons: str = "") -> OfficerDecision:
    triage = latest_triage(case)
    ai_value = triage.recommended_route if triage else ""
    if accept:
        route = ai_value or Route.NOTICE_TO_SHOW_CAUSE
    elif route not in Route.values:
        raise DomainError("VALIDATION_ERROR", "Unknown route.", "Njia haijulikani.")
    is_override = (not accept) and route != ai_value
    if is_override and not override_reason.strip():
        raise DomainError("OVERRIDE_REASON_REQUIRED", "An override cannot be saved without a written reason.",
                          "Huwezi kuhifadhi mabadiliko bila sababu iliyoandikwa.")
    decision = OfficerDecision.objects.create(
        case=case, officer=officer, triage=triage, route_chosen=route, is_override=is_override, ai_value=ai_value,
        officer_value=route, override_reason=override_reason.strip() if is_override else "", written_reasons=written_reasons,
    )
    if triage:
        triage.status = AITriageOutput.Status.OVERRIDDEN if is_override else AITriageOutput.Status.ACCEPTED
        triage.save(update_fields=["status"])
    AuditLogEntry.append(action="OFFICER_OVERRIDE" if is_override else "OFFICER_ACCEPT", obj=decision, actor=officer,
                         details={"case": str(case.pk), "field": field, "ai_value": ai_value, "officer_value": route})
    return decision


def _canonical_letter_payload(letter: NoticeAndLetter, case: Case, subject: str, body: str) -> dict:
    return {
        "letter_id": str(letter.pk), "verify_code": letter.verify_code, "letter_type": letter.letter_type,
        "acc_reference": case.acc_reference, "issued_at_utc": letter.issued_at_utc.isoformat(),
        "recipient_lsk_no": case.advocate.lsk_adm_no, "subject": subject, "body": body,
        "template_version": letter.template_version,
    }


NOTICE_BODY = (
    "Notice is given under Section 53(4) of the Advocates Act, Cap 16, that a complaint has been lodged against you. "
    "You are required to submit an itemised statement of account and a written explanation within {days} days of the date "
    "of this notice, failing which the Commission may proceed to make such order as the Act permits."
)


def issue_letter(case: Case, letter_type: str, officer, *, decision: OfficerDecision | None = None, subject: str = "", body: str = "") -> tuple[NoticeAndLetter, dict]:
    """Create the letter record + content hash. The PDF is rendered by web-portal and attached via attach_letter_pdf()."""
    if letter_type not in LetterType.values:
        raise DomainError("VALIDATION_ERROR", "Unknown letter type.", "Aina ya barua haijulikani.")
    days = settings.HAKITRACK["RESPONSE_WINDOW_DAYS"]
    subject = subject or f"{LetterType(letter_type).label.upper()} - {case.acc_reference} - KSH {case.amount_kes or 0:,.0f}"
    if letter_type == LetterType.NOTICE_TO_SHOW_CAUSE and not body:
        body = NOTICE_BODY.format(days=days)
    letter = NoticeAndLetter(case=case, letter_type=letter_type, decision=decision, approved_by=officer, issued_at_utc=timezone.now())
    letter.content_sha256 = sha256_hex(json.dumps(_canonical_letter_payload(letter, case, subject, body), sort_keys=True).encode())
    letter.save()
    AuditLogEntry.append(action="LETTER_ISSUED", obj=letter, actor=officer, after_hash=letter.content_sha256,
                         details={"case": str(case.pk), "type": letter_type, "verify_code": letter.verify_code})
    return letter, letter_payload(letter, subject, body)


def letter_payload(letter: NoticeAndLetter, subject: str = "", body: str = "") -> dict:
    case = letter.case
    return {
        "letter_id": str(letter.pk), "letter_type": letter.letter_type, "letter_type_label": LetterType(letter.letter_type).label,
        "verify_code": letter.verify_code, "content_sha256": letter.content_sha256,
        "issued_at_utc": letter.issued_at_utc.isoformat(), "acc_reference": case.acc_reference, "tracking_code": case.tracking_code,
        "subject": subject, "body": body,
        "advocate": {"name": case.advocate.full_name, "lsk_no": case.advocate.lsk_adm_no, "firm": case.advocate.firm_name},
        "complainant_name": case.complainant.full_name, "amount_kes": str(case.amount_kes or ""),
        "response_window_days": settings.HAKITRACK["RESPONSE_WINDOW_DAYS"],
        "response_due_at_utc": case.response_due_at_utc.isoformat() if case.response_due_at_utc else None,
        "signed_by": letter.approved_by.get_full_name() or letter.approved_by.email if letter.approved_by else "",
        "template_version": letter.template_version,
    }


@transaction.atomic
def attach_letter_pdf(letter: NoticeAndLetter, upload, officer) -> NoticeAndLetter:
    sha, size, head = storage.stream_sha256(upload)
    if not head.startswith(b"%PDF-"):
        raise storage.UploadRejected("Letter must be a PDF.", "Barua lazima iwe PDF.")
    if letter.pdf_file:
        raise DomainError("LETTER_IMMUTABLE", "A PDF is already attached to this letter.", "PDF tayari imeambatishwa.", 409)
    letter.pdf_file.save(f"{letter.verify_code}.pdf", upload, save=False)
    letter.pdf_sha256 = sha
    letter.save()
    AuditLogEntry.append(action="LETTER_PDF_STORED", obj=letter, actor=officer, after_hash=sha,
                         details={"case": str(letter.case_id), "verify_code": letter.verify_code, "size": size})
    return letter


@transaction.atomic
def approve_notice(case: Case, officer, totp_code: str) -> tuple[NoticeAndLetter, dict]:
    if not case.decisions.exists():
        record_route(case, officer, accept=True)
    fsm.transition(case, S.NOTICE_ISSUED, actor=officer, reason="Notice to show cause approved with TOTP MFA", totp_code=totp_code)
    decision = case.decisions.first()
    letter, payload = issue_letter(case, LetterType.NOTICE_TO_SHOW_CAUSE, officer, decision=decision)
    window_days = settings.HAKITRACK["RESPONSE_WINDOW_DAYS"]
    AdvocateResponse.objects.create(case=case, token_expires_at_utc=case.response_due_at_utc + timedelta(days=30))
    token = case.advocate_responses.latest("id").one_time_token
    link = sms.public_url(f"/advocate/portal/{token}/")
    due = sms.fmt_date(case.response_due_at_utc)
    lang = case.complainant.preferred_lang
    sms.queue_sms(case, "ADVOCATE_NOTIFIED", recipient_role="COMPLAINANT", to=case.complainant.phone_e164, lang=lang, ref=case.acc_reference, date=due)
    sms.queue_sms(case, "NOTICE_TO_ADVOCATE", recipient_role="ADVOCATE", to=case.advocate.phone, lang="en", ref=case.acc_reference, date=due, link=link)
    send_advocate_email(case, f"ACC notice {case.acc_reference}", sms.render("NOTICE_TO_ADVOCATE", "en", ref=case.acc_reference, date=due, link=link))
    payload["advocate_portal_link"] = link
    payload["response_window_days"] = window_days
    return letter, payload


def send_advocate_email(case: Case, subject: str, body: str) -> None:
    from django.core.mail import send_mail

    from .models import NotificationLog

    if not case.advocate.email:
        return
    entry = NotificationLog.objects.create(case=case, channel=NotificationLog.Channel.EMAIL, template_id="EMAIL", recipient_role="ADVOCATE",
                                           recipient=case.advocate.email, body=body)
    try:
        send_mail(subject, body, None, [case.advocate.email])
        entry.status, entry.sent_at_utc = NotificationLog.Status.SENT, timezone.now()
    except OSError:
        entry.status = NotificationLog.Status.FAILED
    entry.save()


DECISION_LETTER = {S.DECIDED: LetterType.DECISION, S.REFERRED_ADT: LetterType.ADT_REFERRAL, S.CLOSED: LetterType.CLOSURE}


@transaction.atomic
def record_decision(case: Case, officer, *, target_state: str, route: str, written_reasons: str, signed_pdf=None, withdrawn: bool = False) -> NoticeAndLetter | None:
    if target_state not in DECISION_LETTER:
        raise DomainError("VALIDATION_ERROR", "Target must be DECIDED, REFERRED_ADT or CLOSED.", "Hali lazima iwe DECIDED, REFERRED_ADT au CLOSED.")
    if not written_reasons.strip():
        raise DomainError("VALIDATION_ERROR", "Written reasons are required.", "Sababu zilizoandikwa zinahitajika.")
    decision = OfficerDecision.objects.create(case=case, officer=officer, triage=latest_triage(case), route_chosen=route or Route.NOTICE_TO_SHOW_CAUSE,
                                              ai_value=(latest_triage(case).recommended_route if latest_triage(case) else ""), officer_value=route,
                                              written_reasons=written_reasons)
    letter = None
    if signed_pdf is not None:
        letter, _ = issue_letter(case, DECISION_LETTER[target_state], officer, decision=decision, subject=f"{DECISION_LETTER[target_state].label} - {case.acc_reference}", body=written_reasons)
        attach_letter_pdf(letter, signed_pdf, officer)
    # With no letter the FSM guard rejects DECIDED/REFERRED_ADT/CLOSED (RequireSignedLetterAttachedGuard) -> 422.
    fsm.transition(case, target_state, actor=officer, reason=written_reasons, withdrawn=withdrawn)
    lang = case.complainant.preferred_lang
    verify = sms.public_url("/verify/letter/")
    if target_state == S.DECIDED and letter:
        sms.queue_sms(case, "DECISION_ISSUED", recipient_role="COMPLAINANT", to=case.complainant.phone_e164, lang=lang, ref=case.acc_reference, verify=verify, vcode=letter.verify_code)
    elif target_state in (S.CLOSED, S.REFERRED_ADT):
        outcome = sms.OUTCOME_WORDS[target_state][lang if lang in ("en", "sw") else "en"]
        sms.queue_sms(case, "CASE_CLOSED", recipient_role="COMPLAINANT", to=case.complainant.phone_e164, lang=lang, ref=case.acc_reference, outcome=outcome, verify=verify)
    return letter


# ---------------------------------------------------------------------------
# Advocate portal (SC-13)
# ---------------------------------------------------------------------------
def response_for_token(token: str) -> AdvocateResponse:
    resp = AdvocateResponse.objects.filter(one_time_token=token).select_related("case", "case__advocate", "case__complainant").first()
    now = timezone.now()
    if not resp or (resp.token_expires_at_utc and resp.token_expires_at_utc < now):
        raise DomainError("TOKEN_INVALID", "This link is invalid or has expired.", "Kiungo hiki si halali au kimeisha muda.", 403)
    if resp.token_used_at_utc:
        raise DomainError("TOKEN_USED", "This link has already been used.", "Kiungo hiki kimeshatumika.", 403)
    if resp.case.state != S.NOTICE_ISSUED:
        raise DomainError("TOKEN_INVALID", "This case is no longer awaiting your response.", "Kesi hii haisubiri jibu lako tena.", 403)
    return resp


def effective_due(case: Case) -> datetime | None:
    due = case.response_due_at_utc
    for r in case.advocate_responses.exclude(extension_granted_until=None):
        if due is None or r.extension_granted_until > due:
            due = r.extension_granted_until
    return due


@transaction.atomic
def advocate_submit(token: str, text: str, files: list) -> AdvocateResponse:
    resp = response_for_token(token)
    if not text.strip():
        raise DomainError("VALIDATION_ERROR", "A written response is required.", "Jibu lililoandikwa linahitajika.")
    case = resp.case
    for f in files:
        storage.ingest_exhibit(case, f, party_tag=PartyTag.ADVOCATE, artifact_type=ArtifactType.ADVOCATE_RESPONSE)
    resp.response_text = text.strip()
    resp.submitted_at_utc = timezone.now()
    resp.token_used_at_utc = resp.submitted_at_utc
    resp.receipt_hash = resp.compute_receipt_hash()
    resp.save()
    fsm.transition(case, S.RESPONSE_RECEIVED, reason="Advocate response submitted via one-time link")
    AuditLogEntry.append(action="ADVOCATE_RESPONSE", obj=resp, after_hash=resp.receipt_hash, details={"case": str(case.pk)})
    sms.queue_sms(case, "RESPONSE_RECEIVED", recipient_role="COMPLAINANT", to=case.complainant.phone_e164,
                  lang=case.complainant.preferred_lang, ref=case.acc_reference)
    return resp


@transaction.atomic
def advocate_request_extension(token: str, reason: str) -> AdvocateResponse:
    resp = response_for_token(token)
    if not reason.strip():
        raise DomainError("VALIDATION_ERROR", "A reason is required.", "Sababu inahitajika.")
    resp.extension_requested, resp.extension_reason = True, reason.strip()
    resp.save(update_fields=["extension_requested", "extension_reason"])
    AuditLogEntry.append(action="EXTENSION_REQUESTED", obj=resp, details={"case": str(resp.case_id), "reason": reason.strip()})
    return resp


@transaction.atomic
def decide_extension(case: Case, officer, *, grant: bool, days: int = 7, reason: str = "") -> AdvocateResponse:
    resp = case.advocate_responses.filter(extension_requested=True, extension_granted_until=None).order_by("-id").first()
    if not resp:
        raise DomainError("NO_EXTENSION_REQUEST", "No pending extension request.", "Hakuna ombi la kuongeza muda.", 409)
    if grant:
        resp.extension_granted_until = (effective_due(case) or timezone.now()) + timedelta(days=days)
    resp.extension_requested = False
    resp.save()
    AuditLogEntry.append(action="EXTENSION_GRANTED" if grant else "EXTENSION_DECLINED", obj=resp, actor=officer,
                         details={"case": str(case.pk), "reason": reason, "until": resp.extension_granted_until.isoformat() if resp.extension_granted_until else None})
    return resp


# ---------------------------------------------------------------------------
# Complainant tracking (SC-03)
# ---------------------------------------------------------------------------
def _find_case(reference: str) -> Case | None:
    ref = (reference or "").strip()
    return Case.objects.filter(Q(tracking_code__iexact=ref) | Q(acc_reference__iexact=ref)).select_related("complainant").first()


def request_tracking_otp(reference: str) -> str | None:
    """Always behaves the same to the caller (no enumeration). Returns the OTP only for dev dry-runs."""
    case = _find_case(reference)
    if not case or case.state == S.DRAFT:
        return None
    if cache.get(f"otp_sent:{case.pk}"):
        return None  # one send per minute
    code = f"{secrets.randbelow(1_000_000):06d}"
    cache.set(f"otp:{case.pk}", hashlib.sha256(code.encode()).hexdigest(), 600)
    cache.set(f"otp_sent:{case.pk}", 1, 60)
    sms.queue_sms(case, "TRACKING_OTP", recipient_role="COMPLAINANT", to=case.complainant.phone_e164, lang=case.complainant.preferred_lang, otp=code)
    return code if (settings.DEBUG and not settings.HAKITRACK["AT_API_KEY"]) else None


MAX_OTP_ATTEMPTS = 5


def tracking_timeline(reference: str, otp: str, lang: str = "en") -> dict:
    case = _find_case(reference)
    generic = DomainError("OTP_INVALID", "The reference or code is not correct.", "Nambari ya kumbukumbu au msimbo si sahihi.", 403)
    if not case:
        raise generic
    attempts_key = f"otp_attempts:{case.pk}"
    attempts = cache.get(attempts_key, 0)
    if attempts >= MAX_OTP_ATTEMPTS:
        raise DomainError("TOO_MANY_ATTEMPTS", "Too many attempts. Request a new code later.", "Majaribio mengi. Omba msimbo mpya baadaye.", 429)
    expected = cache.get(f"otp:{case.pk}")
    given = hashlib.sha256((otp or "").strip().encode()).hexdigest()
    if not expected or not hmac.compare_digest(expected, given):
        cache.set(attempts_key, attempts + 1, 900)
        raise generic
    cache.delete(f"otp:{case.pk}")
    cache.delete(attempts_key)
    AuditLogEntry.append(action="PII_VIEWED", obj=case, details={"channel": "web_tracker"})
    lang = lang if lang in ("en", "sw") else "en"
    return {
        "tracking_code": case.tracking_code, "acc_reference": case.acc_reference, "state": case.state,
        "state_label": state_label(case.state, lang), "next_step": next_step(case.state, lang),
        "response_due_at_utc": case.response_due_at_utc.isoformat() if case.state == S.NOTICE_ISSUED and case.response_due_at_utc else None,
        "timeline": [{"state": t.to_state, "label": state_label(t.to_state, lang), "at_utc": t.transitioned_at_utc.isoformat()} for t in case.transitions.all()],
    }


# ---------------------------------------------------------------------------
# Public letter verification (SC-05)
# ---------------------------------------------------------------------------
def verify_letter(letter: NoticeAndLetter | None, sig: str = "") -> dict:
    """Zero PII: type, reference, issue date and hash match only."""
    if letter is None:
        return {"valid": False, "reason": "NOT_FOUND"}
    sig = (sig or "").strip().lower()
    sig_ok = bool(sig) and hmac.compare_digest(sig, letter.content_sha256)
    stored_ok = None
    if letter.pdf_file:
        stored_ok = storage.sha256_of_filefield(letter.pdf_file) == letter.pdf_sha256
    return {
        "valid": sig_ok and stored_ok is not False,
        "signature_match": sig_ok if sig else None,
        "stored_pdf_intact": stored_ok,
        "letter_type": letter.letter_type, "letter_type_label": LetterType(letter.letter_type).label,
        "acc_reference": letter.case.acc_reference, "issued_at_utc": letter.issued_at_utc.isoformat() if letter.issued_at_utc else None,
        "verify_code": letter.verify_code,
    }
