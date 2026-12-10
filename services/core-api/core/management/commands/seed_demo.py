"""
Seed the HakiTrack demo: staff login, respondent advocate, legal corpus, and three
historical SYNTHETIC cases (Q3 2026) so the SC-14 analytics dashboard is populated.

Idempotent: safe to run repeatedly.
"""

from __future__ import annotations

import io
from datetime import date, datetime, timedelta, timezone as dt_tz
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand
from django.db import transaction

from core.services import ensure_pii_vault
from core.models import (
    AITriageOutput, Advocate, AuditLogEntry, Case, CaseCategory, CaseState, CaseTransition, Complainant,
    EvidenceArtifact, LegalCorpusChunk, LetterType, NoticeAndLetter, OCRAndExtraction, OfficerDecision,
    ArtifactType, PartyTag, Route, StaffProfile, StaffRole, sha256_hex,
)

DEMO_EMAIL = "counsel@acc.go.ke"
DEMO_PASSWORD = "hakitrack2026"
DEMO_TOTP_SECRET = "JBSWY3DPEHPK3PXP"

# Paraphrased summaries for demo retrieval only — NOT authoritative statutory text.
CORPUS = [
    {
        "chunk_id": "CAP-16-S-53-4",
        "instrument": "Advocates Act, Cap 16",
        "section_ref": "s.53(4)",
        "title": "Investigation of complaints and notice to show cause",
        "effective_date": date(1989, 1, 1),
        "chunk_text": (
            "The Advocates Complaints Commission shall investigate a complaint referred to it and, for that "
            "purpose, may give the advocate complained against written notice requiring the advocate to show "
            "cause, within the period stated in the notice, why disciplinary or other action should not be taken."
        ),
    },
    {
        "chunk_id": "CAP-16-S-53-6",
        "instrument": "Advocates Act, Cap 16",
        "section_ref": "s.53(6)",
        "title": "Summary reimbursement order (ceiling KSh 100,000)",
        "effective_date": date(1989, 1, 1),
        "chunk_text": (
            "Where the Commission finds that an advocate has received money from a complainant and failed to "
            "account for it, the Commission may summarily order reimbursement of the amount to the complainant, "
            "provided the sum does not exceed one hundred thousand shillings (KSh 100,000). Larger sums are "
            "referred to the Advocates Disciplinary Tribunal."
        ),
    },
    {
        "chunk_id": "LSK-SOPPEC-RULE-3",
        "instrument": "LSK Code of Standards of Professional Practice and Ethical Conduct",
        "section_ref": "Rules 3 & 8",
        "title": "Duty to carry out instructions and account for client funds",
        "effective_date": date(2016, 1, 1),
        "chunk_text": (
            "Rule 3: An advocate shall act with diligence and carry out a client's lawful instructions "
            "competently and promptly. Rule 8: An advocate shall hold client money in trust, keep proper "
            "accounts, and account to the client for all funds received on the client's behalf on request "
            "and without delay."
        ),
    },
    {
        "chunk_id": "CAP-80-S-106B",
        "instrument": "Evidence Act, Cap 80",
        "section_ref": "s.106B",
        "title": "Admissibility of electronic records (certificate)",
        "effective_date": date(2009, 1, 1),
        "chunk_text": (
            "Electronic records such as M-Pesa statements, SMS and e-mail are admissible as documentary evidence "
            "where accompanied by a certificate identifying the electronic record, describing how it was "
            "produced, and confirming the computer was operating properly, signed by a responsible person."
        ),
    },
]

EAT = dt_tz(timedelta(hours=3))


def utc(y, m, d, h=9, mi=0) -> datetime:
    return datetime(y, m, d, h, mi, tzinfo=EAT).astimezone(dt_tz.utc)


def tiny_pdf(title: str) -> bytes:
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4, invariant=1)
    c.setFont("Helvetica-Bold", 14)
    c.drawString(72, 780, "ADVOCATES COMPLAINTS COMMISSION (SYNTHETIC DEMO DOCUMENT)")
    c.setFont("Helvetica", 11)
    c.drawString(72, 750, title)
    c.drawString(72, 730, "Signed: State Counsel (demo)")
    c.save()
    return buf.getvalue()


# Historical synthetic cases. `path` = [(to_state, (y, m, d))...] following the real state order.
HISTORY = [
    {
        "tracking": "HKT-DEMO01", "national_id": "10000001", "acc_ref": "ACC/2026/C/00311", "complainant": ("Achieng Rose Atieno", "+254700000101", "sw"),
        "advocate": ("P.105/5530/09", "Otieno Samuel Odhiambo", "Odhiambo & Co. Advocates"),
        "category": CaseCategory.FAILURE_TO_ACT, "amount": Decimal("45000.00"),
        "narrative": "Synthetic: advocate failed to file a succession cause after receiving the filing fees.",
        "path": [("SUBMITTED", (2026, 7, 6)), ("REGISTERED", (2026, 7, 9)), ("PENDING_REVIEW", (2026, 7, 14)),
                 ("NOTICE_ISSUED", (2026, 7, 20)), ("RESPONSE_RECEIVED", (2026, 8, 1)), ("INVESTIGATION", (2026, 8, 8)),
                 ("DECIDED", (2026, 8, 28)), ("CLOSED", (2026, 9, 4))],
        "route": Route.SUMMARY_REIMBURSEMENT, "harm": 52, "override": False, "letter": True,
    },
    {
        "tracking": "HKT-DEMO02", "national_id": "10000002", "acc_ref": "ACC/2026/C/00355", "complainant": ("Mutua Daniel Kioko", "+254700000102", "en"),
        "advocate": ("P.105/8921/14", "Kamau Peter Mwangi", "Mwangi & Associates Advocates"),
        "category": CaseCategory.FAILURE_TO_ACCOUNT, "amount": Decimal("85000.00"),
        "narrative": "Synthetic: sale-agreement deposit held by advocate, never accounted for.",
        "path": [("SUBMITTED", (2026, 7, 22)), ("REGISTERED", (2026, 7, 27)), ("PENDING_REVIEW", (2026, 8, 3)),
                 ("NOTICE_ISSUED", (2026, 8, 12)), ("INVESTIGATION", (2026, 8, 30))],  # no response by deadline
        "route": Route.NOTICE_TO_SHOW_CAUSE, "harm": 68, "override": True, "letter": False,
    },
    {
        "tracking": "HKT-DEMO03", "national_id": "10000003", "acc_ref": "ACC/2026/C/00402", "complainant": ("Wambui Grace Muthoni", "+254700000103", "sw"),
        "advocate": ("P.105/8921/14", "Kamau Peter Mwangi", "Mwangi & Associates Advocates"),
        "category": CaseCategory.WITHHOLDING_DOCUMENTS, "amount": Decimal("30000.00"),
        "narrative": "Synthetic: advocate refuses to release title documents pending a disputed fee.",
        "path": [("SUBMITTED", (2026, 9, 2)), ("AWAITING_DOCUMENTS", (2026, 9, 4)), ("SUBMITTED", (2026, 9, 11)),
                 ("REGISTERED", (2026, 9, 15)), ("PENDING_REVIEW", (2026, 9, 21))],
        "route": Route.NOTICE_TO_SHOW_CAUSE, "harm": 41, "override": False, "letter": False,
    },
]


class Command(BaseCommand):
    help = "Seed demo staff, advocate, legal corpus and 3 historical synthetic cases."

    @transaction.atomic
    def handle(self, *args, **options):
        user = self.seed_staff()
        self.seed_corpus()
        kamau, _ = Advocate.objects.update_or_create(
            lsk_adm_no="P.105/8921/14",
            defaults={
                "full_name": "Kamau Peter Mwangi",
                "firm_name": "Mwangi & Associates Advocates",
                "email": "kamau.mwangi@example.test",
                "phone": "+254700000200",
                "postal_address": "P.O. Box 19283 - 00100, Nairobi",
                "prior_open_count": 2,
                "prior_findings_count": 0,
            },
        )
        self.stdout.write(f"Advocate: {kamau}")
        for spec in HISTORY:
            self.seed_history_case(spec, user)
        ok, bad = AuditLogEntry.verify_chain()
        self.stdout.write(self.style.SUCCESS(
            f"Seed complete. Cases: {Case.objects.count()}, corpus chunks: {LegalCorpusChunk.objects.count()}, "
            f"audit chain {'intact' if ok else f'BROKEN at {bad}'}."
        ))
        self.stdout.write("Demo complainants for USSD/tracker: phone +254700000101..103, national IDs 10000001..10000003")
        self.stdout.write(f"Login: {DEMO_EMAIL} / {DEMO_PASSWORD}  (TOTP secret {DEMO_TOTP_SECRET})")

    # -- staff ----------------------------------------------------------------
    def seed_staff(self):
        User = get_user_model()
        user, _ = User.objects.get_or_create(username=DEMO_EMAIL, defaults={"email": DEMO_EMAIL})
        user.email = DEMO_EMAIL
        user.first_name, user.last_name = "Demo", "State Counsel"
        user.is_staff = True
        user.is_superuser = True  # demo convenience: admin site + SC-16 audit verification
        user.set_password(DEMO_PASSWORD)
        user.save()
        StaffProfile.objects.update_or_create(
            user=user, defaults={"role": StaffRole.STATE_COUNSEL, "totp_secret": DEMO_TOTP_SECRET}
        )
        self.stdout.write(f"Staff: {DEMO_EMAIL} ({StaffRole.STATE_COUNSEL.label})")
        for email, role, first, last in (("clerk@acc.go.ke", StaffRole.CLERK, "Demo", "Registry Clerk"),
                                         ("head@acc.go.ke", StaffRole.HEAD_OF_SECTION, "Demo", "Head of Section")):
            extra, _ = User.objects.get_or_create(username=email, defaults={"email": email})
            extra.email, extra.first_name, extra.last_name, extra.is_staff = email, first, last, True
            extra.set_password(DEMO_PASSWORD)
            extra.save()
            StaffProfile.objects.update_or_create(user=extra, defaults={"role": role, "totp_secret": DEMO_TOTP_SECRET})
            self.stdout.write(f"Staff: {email} ({role.label})")
        return user

    # -- corpus ---------------------------------------------------------------
    def seed_corpus(self):
        for item in CORPUS:
            LegalCorpusChunk.objects.update_or_create(chunk_id=item["chunk_id"], defaults=item)
        self.stdout.write(f"Legal corpus: {', '.join(c['chunk_id'] for c in CORPUS)}")

    # -- historical cases -----------------------------------------------------
    def seed_history_case(self, spec: dict, officer):
        if Case.objects.filter(tracking_code=spec["tracking"]).exists():
            self.stdout.write(f"Case {spec['tracking']} already present, skipping.")
            return

        name, phone, lang = spec["complainant"]
        first_ts = utc(*spec["path"][0][1])
        complainant = Complainant.objects.create(
            full_name=name, phone_e164=phone, preferred_lang=lang, consent_at_utc=first_ts - timedelta(minutes=5),
            national_id_hash=Complainant.hash_national_id(spec["national_id"]),
        )
        lsk, adv_name, firm = spec["advocate"]
        advocate, _ = Advocate.objects.get_or_create(
            lsk_adm_no=lsk, defaults={"full_name": adv_name, "firm_name": firm, "prior_open_count": 0}
        )
        final_state = spec["path"][-1][0]
        reached = {s for s, _ in spec["path"]}
        case = Case.objects.create(
            tracking_code=spec["tracking"],
            acc_reference=spec["acc_ref"] if "REGISTERED" in reached else None,
            complainant=complainant,
            advocate=advocate,
            assigned_officer=officer if "PENDING_REVIEW" in reached else None,
            state=CaseState.DRAFT,
            category=spec["category"],
            narrative=spec["narrative"],
            amount_kes=spec["amount"],
            is_synthetic=True,
            created_at_utc=first_ts - timedelta(hours=1),
        )

        ensure_pii_vault(case, national_id=spec["national_id"])

        # Evidence + extraction (clerk-confirmed) so registration is consistent with the guard.
        artifact = EvidenceArtifact(case=case, party_tag=PartyTag.COMPLAINANT, artifact_type=ArtifactType.MPESA_STATEMENT, description="M-Pesa statement (synthetic)")
        artifact.file.save(f"{case.tracking_code}_mpesa.pdf", ContentFile(tiny_pdf(f"M-Pesa statement {case.tracking_code}")), save=False)
        artifact.mime_type = "application/pdf"
        artifact.uploaded_at_utc = first_ts
        artifact.save()
        OCRAndExtraction.objects.create(
            artifact=artifact,
            ocr_text=f"SYNTHETIC M-PESA STATEMENT KES {spec['amount']}",
            extracted_fields_json={"amount_kes": str(spec["amount"]), "txn_code": f"SYN{case.tracking_code[-2:]}XQ4"},
            mismatch_flag=False,
            clerk_confirmed="REGISTERED" in reached,
        )

        # Triage + decision records feed the AI override-rate metric.
        if "PENDING_REVIEW" in reached:
            triage = AITriageOutput.objects.create(
                case=case, model_name="mock-triage-v1", recommended_route=spec["route"], harm_score=spec["harm"],
                confidence=0.82, brief_json={"summary": spec["narrative"], "synthetic": True},
                cited_chunk_ids=["CAP-16-S-53-4", "LSK-SOPPEC-RULE-3"], guard_stripped_count=0,
                status=AITriageOutput.Status.OVERRIDDEN if spec["override"] else AITriageOutput.Status.ACCEPTED,
                created_at_utc=utc(*spec["path"][min(2, len(spec["path"]) - 1)][1]),
            )
            chosen = Route.REFER_ADT if spec["override"] else spec["route"]
            OfficerDecision.objects.create(
                case=case, officer=officer, triage=triage, route_chosen=chosen, is_override=spec["override"],
                ai_value=spec["route"], officer_value=chosen,
                override_reason="Pattern of non-response by same advocate warrants tribunal referral." if spec["override"] else "",
                written_reasons="Synthetic historical decision.",
                decided_at_utc=utc(*spec["path"][2][1], h=11),
            )

        # Replay the state history with real timestamps (bypasses guards: this is seed data).
        prev = CaseState.DRAFT.value
        for to_state, ymd in spec["path"]:
            ts = utc(*ymd)
            CaseTransition.objects.create(case=case, from_state=prev, to_state=to_state, actor=officer, reason="Synthetic history", transitioned_at_utc=ts)
            AuditLogEntry.append(
                action="CASE_TRANSITION", obj=case, actor=officer,
                before_hash=sha256_hex(f"{case.pk}:{prev}".encode()), after_hash=sha256_hex(f"{case.pk}:{to_state}".encode()),
                details={"from": prev, "to": to_state, "synthetic_seed": True},
            )
            if to_state == "NOTICE_ISSUED":
                case.response_due_at_utc = ts + timedelta(days=14)
            prev = to_state
        case.state = final_state
        case.save()
        Case.objects.filter(pk=case.pk).update(updated_at_utc=utc(*spec["path"][-1][1]))

        # Signed letters for cases that passed the notice / decision gates.
        if "NOTICE_ISSUED" in reached:
            self.attach_letter(case, officer, LetterType.NOTICE_TO_SHOW_CAUSE, utc(*dict(spec["path"])["NOTICE_ISSUED"]))
        if spec["letter"]:
            self.attach_letter(case, officer, LetterType.DECISION, utc(*dict(spec["path"])["DECIDED"]))
        self.stdout.write(f"Case {case.tracking_code} ({case.acc_reference}) -> {case.state}")

    def attach_letter(self, case, officer, letter_type, issued_at):
        letter = NoticeAndLetter(case=case, letter_type=letter_type, approved_by=officer, issued_at_utc=issued_at)
        letter.pdf_file.save(f"{letter_type}.pdf", ContentFile(tiny_pdf(f"{letter_type} {case.acc_reference}")), save=False)
        letter.save()
