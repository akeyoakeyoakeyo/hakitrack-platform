"""
Pydantic schemas for the core-api <-> ai-worker contract.

Request  : Playbook Section 5.1 (POST /api/v1/triage)
Response : Playbook Section 5.2 (verified triage response, schema_version 0.2.0)

Deliberate deviation: `acc_reference` is Optional. Triage runs at SUBMITTED, but the ACC
reference is only allocated at REGISTERED (SRS Table 23), so it is legitimately null then.
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field

SCHEMA_VERSION = "0.2.0"


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ------------------------------- 5.1 request -------------------------------
class ComplainantIn(Strict):
    raw_name: str
    raw_phone: Optional[str] = None
    raw_id_number: Optional[str] = None
    postal_address: Optional[str] = None


class AdvocateIn(Strict):
    raw_name: str
    lsk_number: str
    firm_name: Optional[str] = None
    postal_address: Optional[str] = None


class ClaimDetails(Strict):
    allegation_category: str
    claimed_amount_kes: float = Field(ge=0)
    narrative_text: str


class ExhibitIn(Strict):
    exhibit_id: str
    exhibit_number: str
    artifact_type: str
    minio_object_key: str
    sha256_hash: str = Field(min_length=64, max_length=64)
    mime_type: str


class RepeatRespondentStats(Strict):
    prior_active_complaints: int = Field(ge=0)
    prior_disciplinary_findings: int = Field(ge=0)
    matched_advocate_id: Optional[str] = None


class TriageRequest(Strict):
    case_id: str
    acc_reference: Optional[str] = None
    trigger_event: str
    is_synthetic: bool
    preferred_lang: str = Field(pattern="^(en|sw)$")
    complainant: ComplainantIn
    advocate: AdvocateIn
    claim_details: ClaimDetails
    exhibits: list[ExhibitIn] = []
    repeat_respondent_stats: RepeatRespondentStats


# ------------------------------- 5.2 response ------------------------------
class ModelMetadata(Strict):
    provider: str
    model_name: str
    prompt_tokens: int
    completion_tokens: int
    latency_seconds: float
    is_synthetic: bool


class RedactionSummary(Strict):
    tokens_created: int
    vault_reference_id: str
    entities_redacted: list[str]


class OCRExtraction(Strict):
    exhibit_number: str
    pages_processed: int
    mean_confidence: float
    extracted_fields: dict[str, str | float | int | None]


class FinancialReconciliation(Strict):
    claim_matches_ocr: bool
    stated_amount_kes: float
    verified_amount_kes: Optional[float]
    discrepancy_detected: bool
    discrepancy_notes: Optional[str]
    within_s53_6_ceiling: bool


class CompletenessCheck(Strict):
    has_proof_of_payment: bool
    has_instruction_letter: bool
    has_written_demand: bool
    missing_critical_documents: list[str]
    action_required: str


class JurisdictionAssessment(Strict):
    is_within_acc_jurisdiction: bool
    statutory_basis: str
    statute_barred: bool
    transaction_age_days: Optional[int]


class RouteRecommendation(Strict):
    primary_route: str
    confidence_score: float = Field(ge=0, le=1)
    recommended_actions: list[str]


class HarmUrgencyInputs(Strict):
    financial_harm_score: int
    vulnerability_score: int
    repeat_offender_multiplier: float
    composite_urgency_score: float
    urgency_tier: str


class BriefSentence(Strict):
    sentence_number: int
    text: str
    citation_chunk_id: Optional[str] = None
    exhibit_ref: Optional[str] = None
    page_number: Optional[int] = None


class DraftNotice(Strict):
    recipient_role: str
    letter_type: str
    statutory_reference: str
    response_window_days: int
    subject: str
    content_summary: str


class CitationGuardReport(Strict):
    total_citations_proposed: int
    citations_validated_in_corpus: int
    citations_stripped: int
    unverified_citations: list[str]


class TriageResponse(Strict):
    schema_version: str = SCHEMA_VERSION
    case_id: str
    acc_reference: Optional[str]
    inference_timestamp: datetime
    model_metadata: ModelMetadata
    redaction_summary: RedactionSummary
    ocr_extractions: list[OCRExtraction]
    financial_reconciliation: FinancialReconciliation
    completeness_check: CompletenessCheck
    jurisdiction_assessment: JurisdictionAssessment
    route_recommendation: RouteRecommendation
    harm_urgency_inputs: HarmUrgencyInputs
    investigator_brief_sentences: list[BriefSentence]
    draft_notices: list[DraftNotice]
    citation_guard_report: CitationGuardReport
    requires_manual_assessment: bool
