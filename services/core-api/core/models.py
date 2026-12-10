"""
HakiTrack domain model — SRS v2 Section 9.4 (Table 24).

All timestamps are stored in UTC (USE_TZ=True) and rendered in EAT.
Prototype simplifications versus the SRS:
  * Files go to the MinIO bucket via django-storages (MEDIA_ROOT when STORAGE_BACKEND=filesystem).
  * *_enc columns are stored in plain text for the demo (all data is synthetic).
  * LegalCorpusChunk.embedding is a pgvector vector(1024) column with an HNSW cosine index.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import uuid

from django.conf import settings
from django.db import models, transaction
from pgvector.django import HnswIndex, VectorField
from django.utils import timezone

GENESIS_HASH = "0" * 64


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_of_filefield(field_file) -> str:
    digest = hashlib.sha256()
    field_file.open("rb")
    try:
        for chunk in field_file.chunks():
            digest.update(chunk)
    finally:
        field_file.close()
    return digest.hexdigest()


# Unambiguous alphabet (no 0/O, 1/I/L) for codes people read aloud or type on USSD.
_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


def random_code(length: int) -> str:
    return "".join(secrets.choice(_CODE_ALPHABET) for _ in range(length))


def generate_tracking_code() -> str:
    return f"HKT-{random_code(6)}"


def generate_verify_code() -> str:
    return f"V-{random_code(8)}"


def generate_one_time_token() -> str:
    return secrets.token_urlsafe(32)


# ---------------------------------------------------------------------------
# Parties
# ---------------------------------------------------------------------------
class Language(models.TextChoices):
    ENGLISH = "en", "English"
    SWAHILI = "sw", "Kiswahili"


class Complainant(models.Model):
    full_name = models.CharField(max_length=200)  # full_name_enc in SRS
    phone_e164 = models.CharField(max_length=20, blank=True)
    email = models.EmailField(blank=True)
    national_id_hash = models.CharField(max_length=64, blank=True)
    preferred_lang = models.CharField(max_length=2, choices=Language.choices, default=Language.ENGLISH)
    consent_at_utc = models.DateTimeField(null=True, blank=True, help_text="Data Protection Act consent (FR-INT-06)")
    created_at_utc = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:
        return self.full_name

    @staticmethod
    def hash_national_id(raw_id: str) -> str:
        return sha256_hex(raw_id.strip().encode())


class Advocate(models.Model):
    lsk_adm_no = models.CharField("LSK admission no.", max_length=40, unique=True)
    full_name = models.CharField(max_length=200)
    firm_name = models.CharField(max_length=200, blank=True)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=20, blank=True)
    postal_address = models.CharField(max_length=200, blank=True)
    prior_open_count = models.PositiveIntegerField(default=0)
    prior_findings_count = models.PositiveIntegerField(default=0)

    def __str__(self) -> str:
        return f"{self.full_name} ({self.lsk_adm_no})"


# ---------------------------------------------------------------------------
# Staff (UserAccount = django.contrib.auth User + StaffProfile)
# ---------------------------------------------------------------------------
class StaffRole(models.TextChoices):
    CLERK = "CLERK", "Registry Clerk"
    STATE_COUNSEL = "STATE_COUNSEL", "State Counsel"
    HEAD_OF_SECTION = "HEAD_OF_SECTION", "Head of Section"
    ADMIN = "ADMIN", "Administrator"
    AUDITOR = "AUDITOR", "Auditor"


class StaffProfile(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="staff_profile")
    role = models.CharField(max_length=20, choices=StaffRole.choices)
    totp_secret = models.CharField(max_length=64, help_text="Base32 TOTP secret (FR-ADM-02)")
    phone_e164 = models.CharField(max_length=20, blank=True)

    def __str__(self) -> str:
        return f"{self.user.email} [{self.get_role_display()}]"

    def verify_totp(self, code: str | None) -> bool:
        import pyotp

        if not code or not self.totp_secret:
            return False
        return pyotp.TOTP(self.totp_secret).verify(str(code).strip(), valid_window=1)


# ---------------------------------------------------------------------------
# Case
# ---------------------------------------------------------------------------
class CaseState(models.TextChoices):
    DRAFT = "DRAFT", "Draft"
    SUBMITTED = "SUBMITTED", "Submitted"
    AWAITING_DOCUMENTS = "AWAITING_DOCUMENTS", "Awaiting documents"
    REGISTERED = "REGISTERED", "Registered"
    PENDING_REVIEW = "PENDING_REVIEW", "Pending review"
    NOTICE_ISSUED = "NOTICE_ISSUED", "Notice issued"
    RESPONSE_RECEIVED = "RESPONSE_RECEIVED", "Response received"
    INVESTIGATION = "INVESTIGATION", "Investigation"
    MEDIATION = "MEDIATION", "Mediation"
    DECIDED = "DECIDED", "Decided"
    REFERRED_ADT = "REFERRED_ADT", "Referred to ADT"
    CLOSED = "CLOSED", "Closed"


class CaseCategory(models.TextChoices):
    FAILURE_TO_ACCOUNT = "FAILURE_TO_ACCOUNT", "Failure to account for client funds"
    FAILURE_TO_ACT = "FAILURE_TO_ACT", "Failure to carry out instructions"
    OVERCHARGING = "OVERCHARGING", "Overcharging / fee dispute"
    WITHHOLDING_DOCUMENTS = "WITHHOLDING_DOCUMENTS", "Withholding client documents"
    PROFESSIONAL_MISCONDUCT = "PROFESSIONAL_MISCONDUCT", "Professional misconduct"
    OTHER = "OTHER", "Other"


class Case(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tracking_code = models.CharField(max_length=20, unique=True, default=generate_tracking_code)
    acc_reference = models.CharField(
        max_length=30, unique=True, null=True, blank=True, help_text="Allocated at registration, e.g. ACC/2026/C/00418"
    )
    complainant = models.ForeignKey(Complainant, on_delete=models.PROTECT, related_name="cases")
    advocate = models.ForeignKey(Advocate, on_delete=models.PROTECT, related_name="cases")
    assigned_officer = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="assigned_cases"
    )
    state = models.CharField(max_length=24, choices=CaseState.choices, default=CaseState.DRAFT, db_index=True)
    category = models.CharField(max_length=32, choices=CaseCategory.choices, default=CaseCategory.OTHER)
    narrative = models.TextField(blank=True)
    amount_kes = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    is_synthetic = models.BooleanField(default=True, help_text="Enforced by LLM guard (FR-AI-11)")
    response_due_at_utc = models.DateTimeField(null=True, blank=True)
    # One-time SMS link for the complainant's missing-document upload page (SC-02).
    upload_token = models.CharField(max_length=64, unique=True, null=True, blank=True)
    upload_token_expires_at_utc = models.DateTimeField(null=True, blank=True)
    created_at_utc = models.DateTimeField(default=timezone.now)
    updated_at_utc = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at_utc"]
        indexes = [models.Index(fields=["advocate", "state"])]

    def __str__(self) -> str:
        return self.acc_reference or self.tracking_code

    @staticmethod
    def allocate_acc_reference(year: int | None = None) -> str:
        """Next sequential ACC/<year>/C/<nnnnn> reference. Call inside a transaction."""
        year = year or timezone.now().year
        prefix = f"ACC/{year}/C/"
        last = (
            Case.objects.filter(acc_reference__startswith=prefix)
            .order_by("-acc_reference")
            .values_list("acc_reference", flat=True)
            .first()
        )
        seq = int(last.rsplit("/", 1)[1]) + 1 if last else 1
        return f"{prefix}{seq:05d}"

    @property
    def is_response_overdue(self) -> bool:
        return (
            self.state == CaseState.NOTICE_ISSUED
            and self.response_due_at_utc is not None
            and self.response_due_at_utc < timezone.now()
        )


# ---------------------------------------------------------------------------
# Evidence & AI pipeline
# ---------------------------------------------------------------------------
class PartyTag(models.TextChoices):
    COMPLAINANT = "COMPLAINANT", "Complainant"
    ADVOCATE = "ADVOCATE", "Respondent advocate"
    COMMISSION = "COMMISSION", "Commission"


def evidence_upload_path(instance: "EvidenceArtifact", filename: str) -> str:
    return f"exhibits/{instance.case_id}/{instance.exhibit_no}_{filename}"


class ArtifactType(models.TextChoices):
    MPESA_STATEMENT = "MPESA_STATEMENT", "M-Pesa statement / SMS"
    BANK_STATEMENT = "BANK_STATEMENT", "Bank statement"
    ADVOCATE_FEE_NOTE = "ADVOCATE_FEE_NOTE", "Advocate fee note"
    ENGAGEMENT_LETTER = "ENGAGEMENT_LETTER", "Letter of engagement / instructions"
    DEMAND_LETTER = "DEMAND_LETTER", "Written demand"
    ADVOCATE_RESPONSE = "ADVOCATE_RESPONSE", "Advocate response attachment"
    OTHER = "OTHER", "Other"


class EvidenceArtifact(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    case = models.ForeignKey(Case, on_delete=models.CASCADE, related_name="artifacts")
    exhibit_no = models.CharField(max_length=10, help_text="Stable exhibit number, EV-001... (FR-EVD-03)")
    party_tag = models.CharField(max_length=16, choices=PartyTag.choices, default=PartyTag.COMPLAINANT)
    artifact_type = models.CharField(max_length=24, choices=ArtifactType.choices, default=ArtifactType.OTHER)
    description = models.CharField(max_length=200, blank=True)
    file = models.FileField(upload_to=evidence_upload_path)
    original_filename = models.CharField(max_length=255, blank=True)
    mime_type = models.CharField(max_length=100, blank=True)
    size_bytes = models.PositiveBigIntegerField(default=0)
    sha256_hash = models.CharField(max_length=64, editable=False)
    uploaded_at_utc = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["exhibit_no"]
        constraints = [models.UniqueConstraint(fields=["case", "exhibit_no"], name="uniq_exhibit_per_case")]

    def __str__(self) -> str:
        return f"{self.case} {self.exhibit_no}"

    @staticmethod
    def next_exhibit_no(case: Case) -> str:
        """Sequential EV-001... Callers must hold a lock on the case row (see core.storage)."""
        numbers = [int(n[3:]) for n in case.artifacts.values_list("exhibit_no", flat=True) if n[3:].isdigit()]
        return f"EV-{max(numbers, default=0) + 1:03d}"

    def save(self, *args, **kwargs):
        if self._state.adding:
            if not self.exhibit_no:
                self.exhibit_no = self.next_exhibit_no(self.case)
            if self.file:
                self.size_bytes = self.size_bytes or self.file.size
                # core.storage pre-computes the hash while streaming the upload; compute only if absent.
                self.sha256_hash = self.sha256_hash or sha256_of_filefield(self.file)
                self.original_filename = self.original_filename or self.file.name
        elif EvidenceArtifact.objects.filter(pk=self.pk).exclude(sha256_hash=self.sha256_hash).exists():
            raise ValueError("Evidence artifacts are write-once; the stored hash cannot change.")
        super().save(*args, **kwargs)

    def verify_integrity(self) -> bool:
        return bool(self.file) and sha256_of_filefield(self.file) == self.sha256_hash


class OCRAndExtraction(models.Model):
    artifact = models.OneToOneField(EvidenceArtifact, on_delete=models.CASCADE, related_name="extraction")
    ocr_text = models.TextField(blank=True)
    page_confidence_json = models.JSONField(default=list, blank=True)
    extracted_fields_json = models.JSONField(default=dict, blank=True)
    mismatch_flag = models.BooleanField(default=False, help_text="M-Pesa / fee-note amount mismatch (FR-AI-02)")
    clerk_confirmed = models.BooleanField(default=False)
    confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    confirmed_at_utc = models.DateTimeField(null=True, blank=True)
    created_at_utc = models.DateTimeField(default=timezone.now)

    def __str__(self) -> str:
        return f"OCR {self.artifact}"


class PIITokenVault(models.Model):
    case = models.ForeignKey(Case, on_delete=models.CASCADE, related_name="pii_tokens")
    token_label = models.CharField(max_length=40, help_text="e.g. [COMPLAINANT_1]")
    original_value = models.TextField()  # original_value_enc in SRS; never sent to external LLMs (FR-AI-04)
    entity_type = models.CharField(max_length=40, help_text="PERSON, PHONE_NUMBER, NATIONAL_ID, ...")
    created_at_utc = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["case", "token_label"], name="uniq_token_per_case")]

    def __str__(self) -> str:
        return f"{self.case} {self.token_label}"


class LegalCorpusChunk(models.Model):
    chunk_id = models.CharField(max_length=40, unique=True, help_text="Stable citation key, e.g. CAP-16-S-53-4")
    instrument = models.CharField(max_length=200)
    section_ref = models.CharField(max_length=40)
    title = models.CharField(max_length=200, blank=True)
    page_no = models.PositiveIntegerField(null=True, blank=True)
    effective_date = models.DateField(null=True, blank=True)
    language = models.CharField(max_length=2, choices=Language.choices, default=Language.ENGLISH)
    chunk_text = models.TextField()
    embedding = VectorField(dimensions=1024, null=True, blank=True, help_text="BAAI/bge-m3 dense vector")

    class Meta:
        ordering = ["chunk_id"]
        indexes = [
            HnswIndex(
                name="corpus_embedding_hnsw",
                fields=["embedding"],
                m=16,
                ef_construction=64,
                opclasses=["vector_cosine_ops"],
            )
        ]

    def __str__(self) -> str:
        return self.chunk_id


class Route(models.TextChoices):
    NOTICE_TO_SHOW_CAUSE = "NOTICE_TO_SHOW_CAUSE", "Notice to show cause (s.53(4))"
    SUMMARY_REIMBURSEMENT = "SUMMARY_REIMBURSEMENT", "Summary reimbursement order (s.53(6))"
    MEDIATION = "MEDIATION", "Mediation (s.53(5))"
    REFER_ADT = "REFER_ADT", "Refer to Disciplinary Tribunal"
    REQUEST_DOCUMENTS = "REQUEST_DOCUMENTS", "Request further documents"
    DISMISS = "DISMISS", "Dismiss / no jurisdiction"


class AITriageOutput(models.Model):
    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending officer review"
        ACCEPTED = "ACCEPTED", "Accepted"
        OVERRIDDEN = "OVERRIDDEN", "Overridden"

    case = models.ForeignKey(Case, on_delete=models.CASCADE, related_name="triage_outputs")
    model_name = models.CharField(max_length=80)
    prompt_version = models.CharField(max_length=20, default="v1")
    recommended_route = models.CharField(max_length=32, choices=Route.choices, blank=True)
    harm_score = models.PositiveSmallIntegerField(default=0, help_text="0-100, deterministic weights")
    confidence = models.FloatField(default=0.0)
    brief_json = models.JSONField(default=dict, blank=True)
    cited_chunks = models.ManyToManyField(LegalCorpusChunk, blank=True, related_name="triage_outputs")
    cited_chunk_ids = models.JSONField(default=list, blank=True)
    guard_stripped_count = models.PositiveIntegerField(default=0)
    requires_manual_assessment = models.BooleanField(default=False)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    created_at_utc = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-created_at_utc"]

    def __str__(self) -> str:
        return f"Triage {self.case} ({self.model_name})"


# ---------------------------------------------------------------------------
# Decisions, letters, responses
# ---------------------------------------------------------------------------
class OfficerDecision(models.Model):
    case = models.ForeignKey(Case, on_delete=models.CASCADE, related_name="decisions")
    officer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="decisions")
    triage = models.ForeignKey(AITriageOutput, on_delete=models.SET_NULL, null=True, blank=True, related_name="decisions")
    route_chosen = models.CharField(max_length=32, choices=Route.choices)
    is_override = models.BooleanField(default=False)
    ai_value = models.CharField(max_length=200, blank=True)
    officer_value = models.CharField(max_length=200, blank=True)
    override_reason = models.TextField(blank=True)
    written_reasons = models.TextField(blank=True)
    decided_at_utc = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-decided_at_utc"]

    def __str__(self) -> str:
        return f"{self.case} → {self.route_chosen}"

    def save(self, *args, **kwargs):
        if self.is_override and not self.override_reason.strip():
            raise ValueError("An override requires an override_reason (FR-OFF-03).")
        super().save(*args, **kwargs)


class LetterType(models.TextChoices):
    NOTICE_TO_SHOW_CAUSE = "STATUTORY_NOTICE_TO_SHOW_CAUSE", "Notice to show cause (s.53(4))"
    DOCUMENT_REQUEST = "DOCUMENT_REQUEST", "Request for documents"
    REIMBURSEMENT_ORDER = "REIMBURSEMENT_ORDER", "Summary reimbursement order (s.53(6))"
    DECISION = "DECISION", "Decision letter"
    ADT_REFERRAL = "ADT_REFERRAL", "Referral to Disciplinary Tribunal"
    CLOSURE = "CLOSURE", "Closure letter"
    S106B_CERTIFICATE = "S106B_CERTIFICATE", "Evidence Act s.106B certificate"


def letter_upload_path(instance: "NoticeAndLetter", filename: str) -> str:
    return f"letters/{instance.case_id}/{instance.verify_code}_{filename}"


class NoticeAndLetter(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    case = models.ForeignKey(Case, on_delete=models.CASCADE, related_name="letters")
    decision = models.ForeignKey(OfficerDecision, on_delete=models.SET_NULL, null=True, blank=True, related_name="letters")
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="approved_letters"
    )
    letter_type = models.CharField(max_length=40, choices=LetterType.choices)
    template_version = models.CharField(max_length=20, default="v1")
    verify_code = models.CharField(max_length=20, unique=True, default=generate_verify_code)
    pdf_file = models.FileField(upload_to=letter_upload_path, null=True, blank=True)
    # content_sha256 = hash of the canonical letter payload; it is printed on the PDF and in the QR
    # link (a file cannot contain its own hash). pdf_sha256 = hash of the stored file itself.
    content_sha256 = models.CharField(max_length=64, blank=True)
    pdf_sha256 = models.CharField(max_length=64, blank=True)
    issued_at_utc = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-issued_at_utc"]

    def __str__(self) -> str:
        return f"{self.get_letter_type_display()} {self.verify_code}"

    def save(self, *args, **kwargs):
        if self.pdf_file and not self.pdf_sha256:
            self.pdf_sha256 = sha256_of_filefield(self.pdf_file)
        super().save(*args, **kwargs)

    @property
    def is_signed(self) -> bool:
        """Signed = approved by an officer, issued, and the stored PDF matches its recorded hash."""
        return bool(
            self.approved_by_id
            and self.issued_at_utc
            and self.pdf_file
            and self.pdf_sha256
            and sha256_of_filefield(self.pdf_file) == self.pdf_sha256
        )


class AdvocateResponse(models.Model):
    case = models.ForeignKey(Case, on_delete=models.CASCADE, related_name="advocate_responses")
    one_time_token = models.CharField(max_length=64, unique=True, default=generate_one_time_token)
    token_expires_at_utc = models.DateTimeField(null=True, blank=True)
    token_used_at_utc = models.DateTimeField(null=True, blank=True)
    response_text = models.TextField(blank=True)
    receipt_hash = models.CharField(max_length=64, blank=True)
    submitted_at_utc = models.DateTimeField(null=True, blank=True)
    extension_requested = models.BooleanField(default=False)
    extension_reason = models.TextField(blank=True)
    extension_granted_until = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        return f"Response {self.case}"

    def compute_receipt_hash(self) -> str:
        payload = f"{self.case_id}|{self.response_text}|{self.submitted_at_utc.isoformat() if self.submitted_at_utc else ''}"
        return sha256_hex(payload.encode())


# ---------------------------------------------------------------------------
# Workflow history, notifications, audit ledger
# ---------------------------------------------------------------------------
class CaseTransition(models.Model):
    case = models.ForeignKey(Case, on_delete=models.CASCADE, related_name="transitions")
    from_state = models.CharField(max_length=24, choices=CaseState.choices)
    to_state = models.CharField(max_length=24, choices=CaseState.choices)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    reason = models.TextField(blank=True)
    transitioned_at_utc = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["transitioned_at_utc", "id"]

    def __str__(self) -> str:
        return f"{self.case}: {self.from_state} → {self.to_state}"


class NotificationLog(models.Model):
    class Channel(models.TextChoices):
        SMS = "SMS", "SMS"
        EMAIL = "EMAIL", "Email"
        USSD = "USSD", "USSD"

    class Status(models.TextChoices):
        QUEUED = "QUEUED", "Queued"
        SENT = "SENT", "Sent"
        DELIVERED = "DELIVERED", "Delivered"
        FAILED = "FAILED", "Failed"

    case = models.ForeignKey(Case, on_delete=models.CASCADE, related_name="notifications")
    channel = models.CharField(max_length=8, choices=Channel.choices)
    template_id = models.CharField(max_length=60)
    recipient_role = models.CharField(max_length=20)
    recipient = models.CharField(max_length=200, blank=True)
    language = models.CharField(max_length=2, choices=Language.choices, default=Language.ENGLISH)
    body = models.TextField(blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.QUEUED)
    gateway_msg_id = models.CharField(max_length=100, blank=True)
    retry_count = models.PositiveSmallIntegerField(default=0)
    sent_at_utc = models.DateTimeField(null=True, blank=True)
    created_at_utc = models.DateTimeField(default=timezone.now)

    def __str__(self) -> str:
        return f"{self.channel} {self.template_id} → {self.recipient_role}"


class AppendOnlyQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ValueError("AuditLogEntry is append-only: update() is not permitted.")

    def delete(self):
        raise ValueError("AuditLogEntry is append-only: delete() is not permitted.")

    def bulk_update(self, objs, fields, batch_size=None):
        raise ValueError("AuditLogEntry is append-only: bulk_update() is not permitted.")

    def bulk_create(self, objs, *args, **kwargs):
        raise ValueError("AuditLogEntry entries must be appended one at a time via AuditLogEntry.append().")


class AuditLogEntry(models.Model):
    """Tamper-evident SHA-256 hash-chained ledger (FR-ADM-03).

    Append-only at three layers: the model (save/delete), the queryset
    (update/delete/bulk_*), and database triggers/REVOKEs created in migration 0002.
    """

    seq_id = models.BigAutoField(primary_key=True)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.DO_NOTHING, db_constraint=False, null=True, blank=True, related_name="+"
    )
    action = models.CharField(max_length=60)
    object_type = models.CharField(max_length=60)
    object_id = models.CharField(max_length=64)
    before_hash = models.CharField(max_length=64, blank=True)
    after_hash = models.CharField(max_length=64, blank=True)
    details_json = models.JSONField(default=dict, blank=True)
    prev_hash = models.CharField(max_length=64, editable=False)
    entry_hash = models.CharField(max_length=64, unique=True, editable=False)
    created_at_utc = models.DateTimeField(editable=False)

    objects = AppendOnlyQuerySet.as_manager()

    class Meta:
        ordering = ["seq_id"]
        verbose_name_plural = "audit log entries"

    def __str__(self) -> str:
        return f"#{self.seq_id} {self.action} {self.object_type}:{self.object_id}"

    def canonical_payload(self) -> str:
        return json.dumps(
            {
                "prev_hash": self.prev_hash,
                "actor_id": self.actor_id,
                "action": self.action,
                "object_type": self.object_type,
                "object_id": str(self.object_id),
                "before_hash": self.before_hash,
                "after_hash": self.after_hash,
                "details": self.details_json,
                "created_at_utc": self.created_at_utc.isoformat(),
            },
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )

    def compute_hash(self) -> str:
        return sha256_hex(self.canonical_payload().encode())

    def save(self, *args, **kwargs):
        if not self._state.adding or self.seq_id is not None:
            raise ValueError("AuditLogEntry is append-only: existing entries cannot be modified.")
        with transaction.atomic():
            last = AuditLogEntry.objects.select_for_update().order_by("-seq_id").values_list("entry_hash", flat=True).first()
            self.prev_hash = last or GENESIS_HASH
            self.created_at_utc = timezone.now()
            self.entry_hash = self.compute_hash()
            super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("AuditLogEntry is append-only: delete() is not permitted.")

    @classmethod
    def append(cls, *, action: str, obj=None, object_type: str = "", object_id: str = "", actor=None,
               before_hash: str = "", after_hash: str = "", details: dict | None = None) -> "AuditLogEntry":
        if obj is not None:
            object_type = object_type or obj.__class__.__name__
            object_id = object_id or str(obj.pk)
        entry = cls(
            actor=actor if getattr(actor, "pk", None) else None,
            action=action,
            object_type=object_type,
            object_id=object_id,
            before_hash=before_hash,
            after_hash=after_hash,
            details_json=details or {},
        )
        entry.save()
        return entry

    @classmethod
    def verify_chain(cls) -> tuple[bool, int | None]:
        """Returns (ok, first_bad_seq_id)."""
        prev = GENESIS_HASH
        for entry in cls.objects.order_by("seq_id").iterator():
            if entry.prev_hash != prev or entry.compute_hash() != entry.entry_hash:
                return False, entry.seq_id
            prev = entry.entry_hash
        return True, None
