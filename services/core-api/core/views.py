"""DRF JSON/multipart API (Playbook 5.3, Screens SC-01..SC-16). Thin: all rules live in core.services / core.fsm."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import authenticate
from django.core.cache import cache
from django.http import StreamingHttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.authtoken.models import Token
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from . import analytics, fsm, services, storage
from .errors import DomainError
from .models import (
    ArtifactType, AuditLogEntry, Case, CaseCategory, CaseState, EvidenceArtifact, NoticeAndLetter, Route,
)
from .permissions import IsAnalyst, IsClerk, IsCounsel, IsStaffAny, has_role, role_of

S = CaseState


class Public(APIView):
    authentication_classes: list = []
    permission_classes = [AllowAny]


def _files(request) -> list[tuple]:
    uploads = request.FILES.getlist("files")
    types = request.data.getlist("artifact_types") if hasattr(request.data, "getlist") else []
    return [(f, types[i] if i < len(types) else ArtifactType.OTHER) for i, f in enumerate(uploads)]


# --------------------------------------------------------------------------- auth
class LoginView(Public):
    def post(self, request):
        email = str(request.data.get("email", "")).strip().lower()
        key = f"login_fail:{email}"
        if cache.get(key, 0) >= 10:
            raise DomainError("TOO_MANY_ATTEMPTS", "Too many failed logins. Try again in 15 minutes.", "Majaribio mengi. Jaribu tena baada ya dakika 15.", 429)
        user = authenticate(username=email, password=request.data.get("password", ""))
        if not user or not user.is_active:
            cache.set(key, cache.get(key, 0) + 1, 900)
            raise DomainError("AUTHENTICATION_FAILED", "Incorrect email or password.", "Barua pepe au nenosiri si sahihi.", 401)
        cache.delete(key)
        token, _ = Token.objects.get_or_create(user=user)
        AuditLogEntry.append(action="STAFF_LOGIN", obj=user, actor=user)
        return Response({"token": token.key, "email": user.email, "name": user.get_full_name() or user.email,
                         "role": role_of(user), "is_superuser": user.is_superuser})


class MeView(APIView):
    def get(self, request):
        u = request.user
        return Response({"email": u.email, "name": u.get_full_name() or u.email, "role": role_of(u), "is_superuser": u.is_superuser})


# --------------------------------------------------------------------------- SC-01 / SC-02 intake
class IntakeSerializer(serializers.Serializer):
    preferred_lang = serializers.ChoiceField(["en", "sw"], default="en")
    consent = serializers.BooleanField()
    full_name = serializers.CharField(max_length=200)
    phone = serializers.CharField(max_length=20)
    national_id = serializers.CharField(max_length=20)
    email = serializers.EmailField(required=False, allow_blank=True)
    advocate_name = serializers.CharField(max_length=200)
    advocate_lsk_no = serializers.CharField(max_length=40)
    advocate_firm = serializers.CharField(max_length=200, required=False, allow_blank=True)
    category = serializers.ChoiceField(CaseCategory.values)
    amount_kes = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=Decimal("0"), required=False, allow_null=True)
    narrative = serializers.CharField(min_length=20, max_length=5000)


class IntakeSubmitView(Public):
    def post(self, request):
        ser = IntakeSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        case = services.create_submission(ser.validated_data, _files(request))
        return Response({"tracking_code": case.tracking_code, "state": case.state, "case_id": str(case.pk),
                         "exhibits": case.artifacts.count()}, status=201)


class UploadMissingView(Public):
    def get(self, request, token):
        case = services.case_by_upload_token(token)
        return Response({"tracking_code": case.tracking_code, "preferred_lang": case.complainant.preferred_lang,
                         "missing": services.missing_documents(case),
                         "present": [{"exhibit_no": a.exhibit_no, "artifact_type": a.artifact_type} for a in case.artifacts.all()]})

    def post(self, request, token):
        case = services.case_by_upload_token(token)
        files = _files(request)
        if not files:
            raise DomainError("VALIDATION_ERROR", "Choose at least one file.", "Chagua angalau faili moja.")
        added = services.attach_missing_documents(case, files)
        case.refresh_from_db()
        return Response({"added": [a.exhibit_no for a in added], "state": case.state, "complete": case.state != S.AWAITING_DOCUMENTS})


# --------------------------------------------------------------------------- SC-03 tracking
class TrackingOTPView(Public):
    def post(self, request):
        otp = services.request_tracking_otp(str(request.data.get("reference", "")))
        body = {"sent": True, "message_en": "If the reference exists, a code was sent to the registered phone.",
                "message_sw": "Ikiwa nambari ipo, msimbo umetumwa kwa simu iliyosajiliwa."}
        if otp:
            body["debug_otp"] = otp  # only with DEBUG and no SMS credentials
        return Response(body)


class TrackingLookupView(Public):
    def post(self, request):
        return Response(services.tracking_timeline(str(request.data.get("reference", "")), str(request.data.get("otp", "")),
                                                   str(request.data.get("lang", "en"))))


# --------------------------------------------------------------------------- SC-05 verify
class VerifyLetterView(Public):
    def get(self, request, id):
        return Response(services.verify_letter(NoticeAndLetter.objects.filter(pk=id).select_related("case").first(), request.query_params.get("sig", "")))


class VerifyCodeView(Public):
    def get(self, request, code):
        letter = NoticeAndLetter.objects.filter(verify_code__iexact=code.strip()).select_related("case").first()
        body = services.verify_letter(letter, request.query_params.get("sig", ""))
        if letter and not request.query_params.get("sig"):
            body["valid"] = None  # code lookup alone shows details; hash match needs the QR signature
            body["letter_id"] = str(letter.pk)
        return Response(body)


# --------------------------------------------------------------------------- shared case rendering
def _tier(case: Case) -> str | None:
    t = case.triage_outputs.first()
    return (t.brief_json.get("harm_urgency_inputs") or {}).get("urgency_tier") if t else None


def case_summary(c: Case, now=None) -> dict:
    now = now or timezone.now()
    t = c.triage_outputs.first()
    return {
        "id": str(c.pk), "tracking_code": c.tracking_code, "acc_reference": c.acc_reference, "state": c.state,
        "state_label": c.get_state_display(), "category": c.category, "category_label": c.get_category_display(),
        "amount_kes": str(c.amount_kes) if c.amount_kes is not None else None, "advocate": c.advocate.full_name,
        "age_days": (now - c.created_at_utc).days, "overdue": c.is_response_overdue,
        "response_due_at_utc": c.response_due_at_utc.isoformat() if c.response_due_at_utc else None,
        "urgency_tier": _tier(c), "harm_score": t.harm_score if t else None, "ai_route": t.recommended_route if t else None,
        "requires_manual_assessment": t.requires_manual_assessment if t else False,
        "mismatch": any(e.mismatch_flag for a in c.artifacts.all() for e in [getattr(a, "extraction", None)] if e),
        "repeat_respondent": c.advocate.prior_open_count > 0,
    }


def exhibit_dict(a: EvidenceArtifact) -> dict:
    ex = getattr(a, "extraction", None)
    return {"id": str(a.pk), "exhibit_no": a.exhibit_no, "party_tag": a.party_tag, "artifact_type": a.artifact_type, "mime_type": a.mime_type,
            "size_bytes": a.size_bytes, "sha256": a.sha256_hash, "uploaded_at_utc": a.uploaded_at_utc.isoformat(),
            "extraction": None if not ex else {"fields": ex.extracted_fields_json, "mismatch": ex.mismatch_flag, "confirmed": ex.clerk_confirmed,
                                               "confidence": ex.page_confidence_json}}


def case_detail(case: Case, *, raw_pii: bool, viewer) -> dict:
    if raw_pii:
        AuditLogEntry.append(action="PII_VIEWED", obj=case, actor=viewer, details={"mode": "raw"})
    narrative = case.narrative if raw_pii else services.redact_text(case, case.narrative)
    comp, adv = case.complainant, case.advocate
    triage = case.triage_outputs.first()
    brief = None
    if triage:
        ex_ids = {a.exhibit_no: str(a.pk) for a in case.artifacts.all()}
        sentences = []
        for s in triage.brief_json.get("investigator_brief_sentences", []):
            s = dict(s)
            s["exhibit_id"] = ex_ids.get(s.get("exhibit_ref"))
            text = s["text"]
            s["text"] = text if raw_pii else services.redact_text(case, text)
            sentences.append(s)
        brief = {"id": triage.pk, "model_name": triage.model_name, "confidence": triage.confidence, "harm_score": triage.harm_score,
                 "recommended_route": triage.recommended_route, "status": triage.status, "sentences": sentences,
                 "requires_manual_assessment": triage.requires_manual_assessment, "guard_stripped_count": triage.guard_stripped_count,
                 "harm": triage.brief_json.get("harm_urgency_inputs"), "reconciliation": triage.brief_json.get("financial_reconciliation"),
                 "completeness": triage.brief_json.get("completeness_check"), "route_actions": (triage.brief_json.get("route_recommendation") or {}).get("recommended_actions"),
                 "draft_notices": triage.brief_json.get("draft_notices"), "error": triage.brief_json.get("error"),
                 "cited": [{"chunk_id": c.chunk_id, "instrument": c.instrument, "section_ref": c.section_ref, "text": c.chunk_text} for c in triage.cited_chunks.all()]}
    return {
        "case": {**case_summary(case), "narrative": narrative, "pii_mode": "raw" if raw_pii else "redacted"},
        "complainant": {"name": comp.full_name if raw_pii else "[COMPLAINANT_1]", "phone": comp.phone_e164 if raw_pii else "[COMPLAINANT_PHONE_1]",
                        "lang": comp.preferred_lang, "consent_at_utc": comp.consent_at_utc.isoformat() if comp.consent_at_utc else None},
        "advocate": {"name": adv.full_name if raw_pii else "[ADVOCATE_1]", "lsk_no": adv.lsk_adm_no, "firm": adv.firm_name if raw_pii else "[ADVOCATE_FIRM_1]",
                     "prior_open_count": adv.prior_open_count, "prior_findings_count": adv.prior_findings_count},
        "exhibits": [exhibit_dict(a) for a in case.artifacts.all()],
        "triage": brief,
        "decisions": [{"route": d.route_chosen, "is_override": d.is_override, "ai_value": d.ai_value, "officer_value": d.officer_value,
                       "override_reason": d.override_reason, "written_reasons": d.written_reasons, "at_utc": d.decided_at_utc.isoformat()} for d in case.decisions.all()],
        "letters": [{"id": str(l.pk), "type": l.letter_type, "type_label": l.get_letter_type_display(), "verify_code": l.verify_code,
                     "content_sha256": l.content_sha256, "has_pdf": bool(l.pdf_file), "signed": l.is_signed if l.pdf_file else False,
                     "issued_at_utc": l.issued_at_utc.isoformat() if l.issued_at_utc else None} for l in case.letters.all()],
        "transitions": [{"from": t.from_state, "to": t.to_state, "reason": t.reason, "at_utc": t.transitioned_at_utc.isoformat()} for t in case.transitions.all()],
        "notifications": [{"channel": n.channel, "template": n.template_id, "role": n.recipient_role, "status": n.status, "at_utc": n.created_at_utc.isoformat()} for n in case.notifications.all()],
        "available_transitions": fsm.available_transitions(case),
        "extension_request": next(({"reason": r.extension_reason} for r in case.advocate_responses.filter(extension_requested=True)), None),
        "upload_link_pending": bool(case.upload_token),
    }


# --------------------------------------------------------------------------- SC-06/07 clerk
class ClerkQueueView(APIView):
    permission_classes = [IsClerk]

    def get(self, request):
        states = [request.query_params["status"]] if request.query_params.get("status") in (S.SUBMITTED, S.AWAITING_DOCUMENTS) else [S.SUBMITTED, S.AWAITING_DOCUMENTS]
        qs = Case.objects.filter(state__in=states).select_related("advocate", "complainant").prefetch_related("artifacts__extraction", "triage_outputs").order_by("created_at_utc")
        return Response({"results": [{**case_summary(c), "duplicates": len(services.duplicate_warnings(c))} for c in qs]})


class ClerkCaseView(APIView):
    permission_classes = [IsClerk]

    def get(self, request, id):
        case = get_object_or_404(Case, pk=id)
        data = case_detail(case, raw_pii=True, viewer=request.user)  # clerks need real identities to register
        data["duplicates"] = services.duplicate_warnings(case)
        return Response(data)


class ClerkVerifyView(APIView):
    permission_classes = [IsClerk]

    def post(self, request, id):
        case = get_object_or_404(Case, pk=id)
        raw = request.data.get("verified_amount")
        amount = None
        if raw not in (None, ""):
            try:
                amount = Decimal(str(raw))
            except Exception:
                raise DomainError("VALIDATION_ERROR", "verified_amount must be a number.", "Kiasi lazima kiwe nambari.")
        if amount is None and any(e.mismatch_flag for a in case.artifacts.all() for e in [getattr(a, "extraction", None)] if e):
            raise DomainError("MISMATCH_UNRESOLVED", "OCR amount disagrees with the stated amount: enter the verified amount.",
                              "Kiasi cha OCR hakilingani na kilichotajwa: weka kiasi kilichothibitishwa.")
        services.register_case(case, request.user, verified_amount=amount)
        case.refresh_from_db()
        return Response({"id": str(case.pk), "state": case.state, "acc_reference": case.acc_reference})


class ClerkRequestDocsView(APIView):
    permission_classes = [IsClerk | IsCounsel]

    def post(self, request, id):
        return _request_docs(get_object_or_404(Case, pk=id), request)


def _request_docs(case: Case, request):
    from comms import sms

    fsm.transition(case, S.AWAITING_DOCUMENTS, actor=request.user, reason=str(request.data.get("reason", "")))
    link = services.issue_upload_link(case)
    sms.queue_sms(case, "DOCUMENTS_NEEDED", recipient_role="COMPLAINANT", to=case.complainant.phone_e164, lang=case.complainant.preferred_lang,
                  code=case.tracking_code, link=link)
    return Response({"state": case.state})


# --------------------------------------------------------------------------- SC-08..12 counsel
def _owned(request, id) -> Case:
    case = get_object_or_404(Case.objects.select_related("advocate", "complainant"), pk=id)
    if role_of(request.user) == "STATE_COUNSEL" and case.assigned_officer_id != request.user.id and not request.user.is_superuser:
        raise DomainError("NOT_ASSIGNED", "This case is not assigned to you.", "Kesi hii haijakabidhiwa kwako.", 403)
    return case


class CounselQueueView(APIView):
    permission_classes = [IsCounsel]
    TABS = {"new": [S.PENDING_REVIEW], "review": [S.RESPONSE_RECEIVED, S.INVESTIGATION, S.MEDIATION], "awaiting": [S.NOTICE_ISSUED],
            "all": [S.PENDING_REVIEW, S.RESPONSE_RECEIVED, S.INVESTIGATION, S.MEDIATION, S.NOTICE_ISSUED, S.DECIDED]}

    def get(self, request):
        tab = request.query_params.get("tab", "all")
        states = self.TABS.get(tab, self.TABS["all"]) if tab != "overdue" else [S.NOTICE_ISSUED]
        qs = Case.objects.filter(state__in=states).select_related("advocate", "complainant").prefetch_related("artifacts__extraction", "triage_outputs").order_by("created_at_utc")
        if role_of(request.user) == "STATE_COUNSEL":
            qs = qs.filter(assigned_officer=request.user)
        rows = [case_summary(c) for c in qs]
        if tab == "overdue":
            rows = [r for r in rows if r["overdue"]]
        urgency = request.query_params.get("urgency")
        if urgency:
            rows = [r for r in rows if r["urgency_tier"] == urgency.upper()]
        order = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3, None: 4}
        rows.sort(key=lambda r: (order.get(r["urgency_tier"], 4), -r["age_days"]))
        return Response({"tab": tab, "results": rows})


class CounselCaseView(APIView):
    permission_classes = [IsCounsel]

    def get(self, request, id):
        return Response(case_detail(_owned(request, id), raw_pii=request.query_params.get("pii") == "raw", viewer=request.user))


class CounselAcceptView(APIView):
    permission_classes = [IsCounsel]

    def post(self, request, id):
        d = services.record_route(_owned(request, id), request.user, accept=True, written_reasons=str(request.data.get("written_reasons", "")))
        return Response({"route": d.route_chosen, "is_override": False})


class CounselOverrideView(APIView):
    permission_classes = [IsCounsel]

    def post(self, request, id):
        d = services.record_route(_owned(request, id), request.user, accept=False, route=str(request.data.get("route") or request.data.get("officer_value") or ""),
                                  override_reason=str(request.data.get("override_reason", "")), field=str(request.data.get("field", "route")),
                                  written_reasons=str(request.data.get("written_reasons", "")))
        return Response({"route": d.route_chosen, "is_override": d.is_override, "ai_value": d.ai_value})


class CounselApproveNoticeView(APIView):
    permission_classes = [IsCounsel]

    def post(self, request, id):
        letter, payload = services.approve_notice(_owned(request, id), request.user, str(request.data.get("totp_token", "")))
        return Response({"letter": payload, "state": CaseState.NOTICE_ISSUED}, status=201)


class CounselAdvanceView(APIView):
    permission_classes = [IsCounsel]

    def post(self, request, id):
        case, target = _owned(request, id), str(request.data.get("to_state", ""))
        if target == S.AWAITING_DOCUMENTS:
            return _request_docs(case, request)
        if target not in (S.INVESTIGATION, S.MEDIATION):
            raise DomainError("VALIDATION_ERROR", "Use the decision screen for DECIDED, REFERRED_ADT and CLOSED.", "Tumia skrini ya uamuzi kwa DECIDED, REFERRED_ADT na CLOSED.")
        fsm.transition(case, target, actor=request.user, reason=str(request.data.get("reason", "")))
        return Response({"state": case.state})


class CounselDecisionView(APIView):
    permission_classes = [IsCounsel]

    def post(self, request, id):
        case = _owned(request, id)
        letter = services.record_decision(
            case, request.user, target_state=str(request.data.get("target_state", "")), route=str(request.data.get("route", "")),
            written_reasons=str(request.data.get("written_reasons", "")), signed_pdf=request.FILES.get("signed_pdf"),
            withdrawn=str(request.data.get("withdrawn", "")).lower() in ("1", "true", "on", "yes"))
        case.refresh_from_db()
        return Response({"state": case.state, "letter_id": str(letter.pk) if letter else None, "verify_code": letter.verify_code if letter else None,
                         "pdf_sha256": letter.pdf_sha256 if letter else None})


class CounselExtensionView(APIView):
    permission_classes = [IsCounsel]

    def post(self, request, id):
        case = _owned(request, id)
        resp = services.decide_extension(case, request.user, grant=str(request.data.get("grant", "")).lower() in ("1", "true", "on", "yes"),
                                         days=int(request.data.get("days") or 7), reason=str(request.data.get("reason", "")))
        return Response({"granted_until": resp.extension_granted_until.isoformat() if resp.extension_granted_until else None})


class CounselLetterView(APIView):
    """Issue a letter record (e.g. a s.106B certificate). web-portal renders the PDF, then uploads it."""

    permission_classes = [IsCounsel]

    def post(self, request, id):
        case = _owned(request, id)
        letter, payload = services.issue_letter(case, str(request.data.get("letter_type", "S106B_CERTIFICATE")), request.user,
                                                subject=f"SECTION 106B CERTIFICATE - {case.acc_reference}")
        payload["exhibits"] = [{"exhibit_no": a.exhibit_no, "type": a.artifact_type, "mime": a.mime_type, "sha256": a.sha256_hash,
                                "uploaded_at_utc": a.uploaded_at_utc.isoformat()} for a in case.artifacts.all()]
        return Response({"letter": payload}, status=201)


class LetterPDFView(APIView):
    permission_classes = [IsCounsel]

    def post(self, request, id):
        letter = get_object_or_404(NoticeAndLetter, pk=id)
        _owned(request, letter.case_id)
        upload = request.FILES.get("pdf")
        if upload is None:
            raise DomainError("VALIDATION_ERROR", "pdf file is required.", "Faili ya pdf inahitajika.")
        services.attach_letter_pdf(letter, upload, request.user)
        return Response({"letter_id": str(letter.pk), "pdf_sha256": letter.pdf_sha256, "content_sha256": letter.content_sha256}, status=201)

    def get(self, request, id):
        letter = get_object_or_404(NoticeAndLetter, pk=id)
        if not letter.pdf_file:
            raise DomainError("NOT_FOUND", "No PDF attached.", "Hakuna PDF.", 404)
        if storage.sha256_of_filefield(letter.pdf_file) != letter.pdf_sha256:
            raise storage.IntegrityError("Stored letter PDF failed SHA-256 re-verification")
        resp = StreamingHttpResponse(letter.pdf_file.open("rb"), content_type="application/pdf")
        resp["Content-Disposition"] = f'inline; filename="{letter.verify_code}.pdf"'
        return resp


class EvidenceDownloadView(APIView):
    permission_classes = [IsStaffAny]

    def get(self, request, id):
        artifact = get_object_or_404(EvidenceArtifact.objects.select_related("case"), pk=id)
        stream = storage.open_verified(artifact, actor=request.user)  # raises IntegrityError (-> 409) before any byte is sent
        first = next(stream)
        import itertools

        resp = StreamingHttpResponse(itertools.chain([first], stream), content_type=storage.guess_download_type(artifact))
        resp["Content-Disposition"] = f'inline; filename="{artifact.exhibit_no}_{artifact.original_filename}"'
        resp["X-Content-SHA256"] = artifact.sha256_hash
        return resp


# --------------------------------------------------------------------------- SC-13 advocate
class AdvocatePortalView(Public):
    def get(self, request, token):
        resp = services.response_for_token(token)
        case = resp.case
        due = services.effective_due(case)
        notice = case.letters.filter(letter_type="STATUTORY_NOTICE_TO_SHOW_CAUSE").first()
        return Response({
            "acc_reference": case.acc_reference, "advocate_name": case.advocate.full_name, "category": case.get_category_display(),
            "amount_kes": str(case.amount_kes) if case.amount_kes is not None else None, "allegations": case.narrative,
            "due_at_utc": due.isoformat() if due else None, "overdue": bool(due and due < timezone.now()),
            "exhibits": [{"exhibit_no": a.exhibit_no, "artifact_type": a.get_artifact_type_display()} for a in case.artifacts.filter(party_tag="COMPLAINANT")],
            "notice_verify_code": notice.verify_code if notice else None,
            "extension_requested": resp.extension_requested, "extension_granted_until": resp.extension_granted_until.isoformat() if resp.extension_granted_until else None,
        })


class AdvocateRespondView(Public):
    def post(self, request, token):
        resp = services.advocate_submit(token, str(request.data.get("response_text", "")), request.FILES.getlist("files"))
        return Response({"receipt_hash": resp.receipt_hash, "submitted_at_utc": resp.submitted_at_utc.isoformat()}, status=201)


class AdvocateExtendView(Public):
    def post(self, request, token):
        services.advocate_request_extension(token, str(request.data.get("reason", "")))
        return Response({"extension_requested": True}, status=201)


# --------------------------------------------------------------------------- SC-14 / SC-16
class GapMetricsView(APIView):
    permission_classes = [IsAnalyst]

    def get(self, request):
        try:
            return Response(analytics.gap_metrics(request.query_params.get("range", "Q3-2026")))
        except ValueError as exc:
            raise DomainError("VALIDATION_ERROR", str(exc), str(exc))


class VerifyChainView(APIView):
    permission_classes = [has_role()]  # superuser only

    def post(self, request):
        ok, bad = AuditLogEntry.verify_chain()
        n = AuditLogEntry.objects.count()
        AuditLogEntry.append(action="AUDIT_CHAIN_VERIFIED", object_type="AuditLog", object_id="chain", actor=request.user, details={"ok": ok, "entries": n})
        return Response({"ok": ok, "entries": n, "first_bad_seq_id": bad})
