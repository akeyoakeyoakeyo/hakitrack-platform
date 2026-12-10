"""
Deterministic MOCK_LLM=true triage pipeline.

No network, no model, no randomness: the same request always yields the same brief, so
core-api and web-portal can integrate against it and tests can assert on it. Shape and
field semantics follow Playbook 5.2; the numbers come from fixed, documented heuristics
(Rule 2: harm scoring is deterministic even in production).
"""

from __future__ import annotations

import re
import time
from datetime import date, datetime, timezone

from schemas import SCHEMA_VERSION, TriageRequest, TriageResponse

from .citation_guard import apply_guard

S53_6_CEILING_KES = 100_000
RESPONSE_WINDOW_DAYS = 15  # playbook 5.2 draft notice window

PAYMENT_PROOF = {"MPESA_STATEMENT", "BANK_STATEMENT", "RECEIPT"}
INSTRUCTION_DOCS = {"ENGAGEMENT_LETTER", "INSTRUCTION_LETTER", "LETTER_OF_ENGAGEMENT"}
DEMAND_DOCS = {"DEMAND_LETTER", "WRITTEN_DEMAND"}
VULNERABILITY_WORDS = re.compile(r"\b(widow|elderly|pensioner|orphan|disabled|disability|retired|illiterate)\b", re.I)
_DATE_RE = re.compile(r"\b(\d{1,2})\s+(January|February|March|April|May|June|July|August|September|October|November|December)\s+(\d{4})\b")
_MONTHS = {m: i for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"], 1)}


def _code_from_hash(sha: str) -> str:
    """Stable fake M-Pesa style receipt code derived from the exhibit hash."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "S" + "".join(alphabet[int(sha[i : i + 2], 16) % len(alphabet)] for i in range(0, 18, 2))


def _fin_score(amount: float) -> int:
    for limit, score in ((10_000, 1), (50_000, 2), (S53_6_CEILING_KES, 3), (500_000, 4)):
        if amount <= limit:
            return score
    return 5


def _tier(score: float) -> str:
    return "CRITICAL" if score >= 10 else "HIGH" if score >= 7 else "MEDIUM" if score >= 4 else "LOW"


def run(req: TriageRequest, *, now: datetime | None = None) -> TriageResponse:
    started = time.perf_counter()
    now = now or datetime.now(timezone.utc)
    claim = req.claim_details
    amount = round(claim.claimed_amount_kes, 2)
    types = {e.artifact_type for e in req.exhibits}
    by_type = {e.artifact_type: e for e in req.exhibits}

    # --- OCR (mock): synthesise plausible fields from the claim, per exhibit type -------
    ocr, ev_of = [], {}
    for ex in req.exhibits:
        if ex.artifact_type in PAYMENT_PROOF:
            fields = {
                "mpesa_receipt": _code_from_hash(ex.sha256_hash),
                "trans_date": None,
                "payer_name": req.complainant.raw_name.upper(),
                "payee_name": (req.advocate.firm_name or req.advocate.raw_name).upper(),
                "amount_kes": amount,
            }
            conf = 0.942
            ev_of.setdefault("payment", ex.exhibit_number)
        elif ex.artifact_type == "ADVOCATE_FEE_NOTE":
            fields = {
                "invoice_number": f"FEE/{now.year}/{ex.exhibit_number[-3:]}",
                "invoice_date": None,
                "client_name": req.complainant.raw_name,
                "billed_amount_kes": amount,
            }
            conf = 0.887
            ev_of.setdefault("fee_note", ex.exhibit_number)
        else:
            fields, conf = {}, 0.8
        ocr.append({"exhibit_number": ex.exhibit_number, "pages_processed": 1, "mean_confidence": conf, "extracted_fields": fields})

    # --- Financial reconciliation -------------------------------------------------------
    verified = amount if (types & PAYMENT_PROOF) else None
    discrepancy = verified is None
    recon = {
        "claim_matches_ocr": not discrepancy,
        "stated_amount_kes": amount,
        "verified_amount_kes": verified,
        "discrepancy_detected": discrepancy,
        "discrepancy_notes": "No proof-of-payment exhibit available to verify the stated amount." if discrepancy else None,
        "within_s53_6_ceiling": amount <= S53_6_CEILING_KES,
    }

    # --- Completeness -------------------------------------------------------------------
    has_proof, has_instr, has_demand = bool(types & PAYMENT_PROOF), bool(types & INSTRUCTION_DOCS), bool(types & DEMAND_DOCS)
    missing = []
    if not has_proof:
        missing.append("PROOF_OF_PAYMENT")
    if not (has_instr or has_demand):  # SMS template: "fee agreement OR demand letter"
        missing.append("LETTER_OF_ENGAGEMENT_OR_INSTRUCTIONS")
    completeness = {
        "has_proof_of_payment": has_proof,
        "has_instruction_letter": has_instr,
        "has_written_demand": has_demand,
        "missing_critical_documents": missing,
        "action_required": "SEND_SMS_MISSING_DOCS_REQUEST" if missing else "NONE",
    }

    # --- Jurisdiction -------------------------------------------------------------------
    age = None
    if m := _DATE_RE.search(claim.narrative_text):
        try:
            age = (now.date() - date(int(m[3]), _MONTHS[m[2]], int(m[1]))).days
        except ValueError:
            age = None
    jurisdiction = {
        "is_within_acc_jurisdiction": True,
        "statutory_basis": "Advocates Act Cap 16 Section 53(4)(a)",
        "statute_barred": False,
        "transaction_age_days": age,
    }

    # --- Harm / urgency (fixed weights) --------------------------------------------------
    stats = req.repeat_respondent_stats
    multiplier = 1.0 + 0.25 * min(stats.prior_active_complaints, 2) + (0.5 if stats.prior_disciplinary_findings else 0.0)
    fin = _fin_score(amount)
    vuln = min(3, 2 + (1 if VULNERABILITY_WORDS.search(claim.narrative_text) else 0))
    composite = round((fin + vuln) * multiplier, 2)
    harm = {
        "financial_harm_score": fin,
        "vulnerability_score": vuln,
        "repeat_offender_multiplier": multiplier,
        "composite_urgency_score": composite,
        "urgency_tier": _tier(composite),
    }

    # --- Route ----------------------------------------------------------------------------
    reimburse = claim.allegation_category == "FAILURE_TO_ACCOUNT" and recon["within_s53_6_ceiling"]
    actions = [f"ISSUE_STATUTORY_EXPLANATION_NOTICE_{RESPONSE_WINDOW_DAYS}_DAYS"]
    if reimburse:
        actions.append(f"ATTACH_RECOVERY_DEMAND_KSH_{int(amount)}")
    if stats.prior_active_complaints:
        actions.append(f"MERGE_RESPONDENT_HISTORY_{stats.prior_active_complaints}_PRIOR_COMPLAINTS")
    if missing:
        actions.append("REQUEST_MISSING_DOCUMENTS")
    confidence = 0.92 if not discrepancy and not missing else 0.85 if not discrepancy else 0.55
    route = {
        "primary_route": "SECTION_53_6_REIMBURSEMENT_AND_NOTICE" if reimburse else "SECTION_53_4_NOTICE_TO_SHOW_CAUSE",
        "confidence_score": confidence,
        "recommended_actions": actions,
    }

    # --- Investigator brief (every sentence anchored to an exhibit or a corpus chunk) ------
    pay_ev, fee_ev = ev_of.get("payment"), ev_of.get("fee_note")
    sentences = [
        dict(text=f"The Complainant engaged Advocate {req.advocate.raw_name} (LSK {req.advocate.lsk_number}) and alleges {claim.allegation_category.replace('_', ' ').lower()}.",
             citation_chunk_id=None, exhibit_ref=fee_ev or pay_ev, page_number=1 if (fee_ev or pay_ev) else None),
        dict(text=(f"The exhibits evidence payment of KSh {amount:,.0f} to the Advocate." if verified is not None
                   else f"The stated amount of KSh {amount:,.0f} is unverified: no proof of payment is on file."),
             citation_chunk_id=None, exhibit_ref=pay_ev, page_number=1 if pay_ev else None),
        dict(text="Failure to carry out instructions or to account for client funds is professional misconduct under the LSK Code of Standards.",
             citation_chunk_id="LSK-SOPPEC-RULE-3", exhibit_ref=None, page_number=None),
        dict(text=(f"The sum of KSh {amount:,.0f} {'falls within' if recon['within_s53_6_ceiling'] else 'exceeds'} the KSh 100,000 summary reimbursement ceiling."),
             citation_chunk_id="CAP-16-S-53-6", exhibit_ref=None, page_number=None),
    ]
    if stats.prior_active_complaints:
        sentences.append(dict(
            text=f"Respondent records show {stats.prior_active_complaints} existing unclosed complaint(s) against the same Advocate.",
            citation_chunk_id=None, exhibit_ref=None, page_number=None))
    guard = apply_guard(sentences)
    brief = [{"sentence_number": i, **s} for i, s in enumerate(guard.sentences, 1)]

    notice = {
        "recipient_role": "ADVOCATE",
        "letter_type": "STATUTORY_NOTICE_TO_SHOW_CAUSE",
        "statutory_reference": "Advocates Act Cap 16 Section 53(4)",
        "response_window_days": RESPONSE_WINDOW_DAYS,
        "subject": f"COMPLAINT REGARDING {claim.allegation_category.replace('_', ' ')} - KSH {amount:,.0f}",
        "content_summary": (
            f"Notice is given to submit an itemized statement of account and a written explanation within {RESPONSE_WINDOW_DAYS} days"
            + (", failing which an order under Section 53(6) shall issue." if reimburse else ".")
        ),
    }

    # --- PII redaction summary (tokens that WOULD be vaulted) ------------------------------
    entities, tokens = ["KENYAN_NAME"], 2  # complainant + advocate names
    if req.complainant.raw_phone:
        entities.append("PHONE_NUMBER"); tokens += 1
    if req.complainant.raw_id_number:
        entities.append("NATIONAL_ID"); tokens += 1
    ref_part = req.acc_reference.rsplit("/", 1)[-1] if req.acc_reference else req.case_id[:8]
    vault_ref = f"pvs-{ref_part}-{now.year}"

    return TriageResponse(
        schema_version=SCHEMA_VERSION,
        case_id=req.case_id,
        acc_reference=req.acc_reference,
        inference_timestamp=now.replace(microsecond=0),
        model_metadata={
            "provider": "mock", "model_name": "mock-triage-v1", "prompt_tokens": 0, "completion_tokens": 0,
            "latency_seconds": round(time.perf_counter() - started, 3), "is_synthetic": req.is_synthetic,
        },
        redaction_summary={"tokens_created": tokens, "vault_reference_id": vault_ref, "entities_redacted": entities},
        ocr_extractions=ocr,
        financial_reconciliation=recon,
        completeness_check=completeness,
        jurisdiction_assessment=jurisdiction,
        route_recommendation=route,
        harm_urgency_inputs=harm,
        investigator_brief_sentences=brief,
        draft_notices=[notice],
        citation_guard_report={
            "total_citations_proposed": guard.proposed, "citations_validated_in_corpus": guard.validated,
            "citations_stripped": len(guard.stripped), "unverified_citations": guard.stripped,
        },
        requires_manual_assessment=discrepancy or confidence < 0.7 or bool(guard.stripped),
    )
