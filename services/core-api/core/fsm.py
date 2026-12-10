"""
Deterministic 12-state case workflow controller (SRS v2 Table 23, FR-WF-*).

AI proposes, people dispose: no LLM output ever reaches this module. Every transition
is validated against an explicit table, passes through named guards, and — only if it
succeeds — writes a CaseTransition row and a SHA-256 chained AuditLogEntry atomically.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from typing import Callable

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import (
    AuditLogEntry,
    Case,
    CaseState,
    CaseTransition,
    LetterType,
    NoticeAndLetter,
    OCRAndExtraction,
    sha256_hex,
)

S = CaseState

# Explicit transition table. Anything not listed is rejected.
ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    S.DRAFT: {S.SUBMITTED},
    S.SUBMITTED: {S.AWAITING_DOCUMENTS, S.REGISTERED},
    S.AWAITING_DOCUMENTS: {S.SUBMITTED, S.REGISTERED},
    S.REGISTERED: {S.PENDING_REVIEW},
    S.PENDING_REVIEW: {S.AWAITING_DOCUMENTS, S.NOTICE_ISSUED, S.MEDIATION},
    S.NOTICE_ISSUED: {S.RESPONSE_RECEIVED, S.INVESTIGATION},  # INVESTIGATION: no response by deadline
    S.RESPONSE_RECEIVED: {S.INVESTIGATION, S.MEDIATION, S.DECIDED},
    S.INVESTIGATION: {S.MEDIATION, S.DECIDED, S.REFERRED_ADT},
    S.MEDIATION: {S.INVESTIGATION, S.DECIDED},
    S.DECIDED: {S.REFERRED_ADT, S.CLOSED},
    S.REFERRED_ADT: {S.CLOSED},
    S.CLOSED: set(),
}
# A withdrawn complaint may move to CLOSED from any open state, with the reason recorded.
WITHDRAWABLE_FROM = {s for s in S.values if s not in (S.DRAFT, S.CLOSED)}

STATE_ORDER = [s.value for s in S]  # declaration order == pipeline order


# ---------------------------------------------------------------------------
# Errors (mirror the standard 422 error envelope from the API playbook)
# ---------------------------------------------------------------------------
class TransitionError(Exception):
    error_code = "STATE_MACHINE_INVALID_TRANSITION"

    def __init__(self, message_en: str, message_sw: str, *, guard_failed: str = "", current: str = "", attempted: str = ""):
        super().__init__(message_en)
        self.message_en = message_en
        self.message_sw = message_sw
        self.guard_failed = guard_failed
        self.current_state = current
        self.attempted_state = attempted

    def as_envelope(self) -> dict:
        return {
            "error_code": self.error_code,
            "message_en": self.message_en,
            "message_sw": self.message_sw,
            "guard_failed": self.guard_failed,
            "current_state": self.current_state,
            "attempted_state": self.attempted_state,
            "timestamp": timezone.now().strftime("%Y-%m-%dT%H:%M:%SZ"),
        }


class InvalidTransition(TransitionError):
    pass


class GuardViolation(TransitionError):
    error_code = "STATE_MACHINE_GUARD_VIOLATION"


# ---------------------------------------------------------------------------
# Guards
# ---------------------------------------------------------------------------
@dataclass
class TransitionContext:
    case: Case
    from_state: str
    to_state: str
    actor: object | None = None
    reason: str = ""
    totp_code: str | None = None
    withdrawn: bool = False
    extra: dict = field(default_factory=dict)


class Guard:
    name = "Guard"

    def check(self, ctx: TransitionContext) -> None:  # raise GuardViolation on failure
        raise NotImplementedError

    def fail(self, ctx: TransitionContext, en: str, sw: str) -> GuardViolation:
        return GuardViolation(en, sw, guard_failed=self.name, current=ctx.from_state, attempted=ctx.to_state)


class RequireConsentGuard(Guard):
    name = "RequireConsentGuard"

    def check(self, ctx):
        if not ctx.case.complainant.consent_at_utc:
            raise self.fail(
                ctx,
                "Cannot submit a complaint before data-protection consent is recorded.",
                "Huwezi kuwasilisha malalamiko kabla ya idhini ya ulinzi wa data kurekodiwa.",
            )


class RequireReasonGuard(Guard):
    name = "RequireReasonGuard"

    def check(self, ctx):
        if not ctx.reason.strip():
            raise self.fail(ctx, "A reason must be recorded for this transition.", "Sababu lazima irekodiwe kwa hatua hii.")


class RequireClerkConfirmedGuard(Guard):
    """Cannot enter REGISTERED unless the clerk confirmed the extracted fields."""

    name = "RequireClerkConfirmedGuard"

    def check(self, ctx):
        extractions = OCRAndExtraction.objects.filter(artifact__case=ctx.case)
        if not extractions.exists() or extractions.filter(clerk_confirmed=False).exists():
            raise self.fail(
                ctx,
                "Cannot register the case until the clerk has confirmed all extracted fields.",
                "Kesi haiwezi kusajiliwa hadi karani athibitishe taarifa zote zilizotolewa.",
            )


class RequireAssigneeGuard(Guard):
    name = "RequireAssigneeGuard"

    def check(self, ctx):
        if not ctx.case.assigned_officer_id:
            raise self.fail(
                ctx,
                "Cannot move the case on without an assigned officer.",
                "Kesi haiwezi kuendelea bila afisa aliyekabidhiwa.",
            )


class RequireTOTPGuard(Guard):
    """Cannot enter NOTICE_ISSUED unless the approving officer passes TOTP MFA (FR-ADM-02)."""

    name = "RequireTOTPGuard"

    def check(self, ctx):
        profile = getattr(ctx.actor, "staff_profile", None)
        if profile is None or not profile.verify_totp(ctx.totp_code):
            raise self.fail(
                ctx,
                "TOTP multi-factor verification failed; the notice cannot be issued.",
                "Uthibitisho wa TOTP umeshindwa; notisi haiwezi kutolewa.",
            )


class RequireSignedLetterAttachedGuard(Guard):
    """Cannot enter DECIDED / REFERRED_ADT / CLOSED without a signed NoticeAndLetter PDF."""

    name = "RequireSignedLetterAttachedGuard"

    ACCEPTED_TYPES = {
        S.DECIDED: {LetterType.DECISION},
        S.REFERRED_ADT: {LetterType.ADT_REFERRAL},
        S.CLOSED: {LetterType.DECISION, LetterType.CLOSURE, LetterType.ADT_REFERRAL},
    }

    def check(self, ctx):
        if ctx.to_state == S.CLOSED and ctx.withdrawn:
            return  # withdrawal reason (checked by RequireReasonGuard) stands in for the letter
        accepted = self.ACCEPTED_TYPES[ctx.to_state]
        letters = NoticeAndLetter.objects.filter(case=ctx.case, letter_type__in=accepted).exclude(pdf_file="")
        if not any(letter.is_signed for letter in letters):
            raise self.fail(
                ctx,
                f"Cannot transition case to {ctx.to_state} without an attached, signed State Counsel decision letter.",
                f"Hauwezi kuhamisha kesi hadi {ctx.to_state} bila kiambatisho cha barua rasmi ya uamuzi "
                "iliyotiwa saini na Wakili wa Serikali.",
            )


GUARDS: dict[str, list[Guard]] = {
    S.SUBMITTED: [RequireConsentGuard()],
    S.AWAITING_DOCUMENTS: [RequireReasonGuard()],
    S.REGISTERED: [RequireClerkConfirmedGuard()],
    S.PENDING_REVIEW: [RequireAssigneeGuard()],
    S.NOTICE_ISSUED: [RequireTOTPGuard()],
    S.INVESTIGATION: [RequireAssigneeGuard()],
    S.DECIDED: [RequireSignedLetterAttachedGuard()],
    S.REFERRED_ADT: [RequireSignedLetterAttachedGuard()],
    S.CLOSED: [RequireReasonGuard(), RequireSignedLetterAttachedGuard()],
}


# ---------------------------------------------------------------------------
# Entry side-effects (deterministic; never LLM-driven)
# ---------------------------------------------------------------------------
def _on_registered(case: Case, ctx: TransitionContext) -> None:
    if not case.acc_reference:
        case.acc_reference = Case.allocate_acc_reference()


def _on_notice_issued(case: Case, ctx: TransitionContext) -> None:
    days = settings.HAKITRACK["RESPONSE_WINDOW_DAYS"]
    case.response_due_at_utc = timezone.now() + timedelta(days=days)


ENTRY_EFFECTS: dict[str, Callable[[Case, TransitionContext], None]] = {
    S.REGISTERED: _on_registered,
    S.NOTICE_ISSUED: _on_notice_issued,
}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def available_transitions(case: Case) -> list[str]:
    targets = set(ALLOWED_TRANSITIONS[case.state])
    if case.state in WITHDRAWABLE_FROM:
        targets.add(S.CLOSED)
    return sorted(targets, key=STATE_ORDER.index)


def transition(
    case: Case,
    to_state: str,
    *,
    actor=None,
    reason: str = "",
    totp_code: str | None = None,
    withdrawn: bool = False,
    **extra,
) -> CaseTransition:
    """Move `case` to `to_state`, enforcing the table and guards. Raises TransitionError."""
    to_state = CaseState(to_state).value

    with transaction.atomic():
        # Re-read inside the transaction so a stale in-memory instance cannot skip a state.
        fresh_state = Case.objects.select_for_update().values_list("state", flat=True).get(pk=case.pk)
        from_state = fresh_state
        case.state = from_state

        ctx = TransitionContext(
            case=case, from_state=from_state, to_state=to_state, actor=actor,
            reason=reason, totp_code=totp_code, withdrawn=withdrawn, extra=extra,
        )

        legal = to_state in ALLOWED_TRANSITIONS[from_state] or (
            withdrawn and to_state == S.CLOSED and from_state in WITHDRAWABLE_FROM
        )
        if not legal:
            raise InvalidTransition(
                f"Illegal transition {from_state} -> {to_state}.",
                f"Mabadiliko batili ya hali: {from_state} -> {to_state}.",
                guard_failed="TransitionTable", current=from_state, attempted=to_state,
            )

        for guard in GUARDS.get(to_state, []):
            guard.check(ctx)

        entry_effect = ENTRY_EFFECTS.get(to_state)
        if entry_effect:
            entry_effect(case, ctx)

        before_hash = sha256_hex(f"{case.pk}:{from_state}".encode())
        case.state = to_state
        case.save()
        after_hash = sha256_hex(f"{case.pk}:{to_state}".encode())

        record = CaseTransition.objects.create(
            case=case,
            from_state=from_state,
            to_state=to_state,
            actor=actor if getattr(actor, "pk", None) else None,
            reason=reason or ("Withdrawn" if withdrawn else ""),
        )
        AuditLogEntry.append(
            action="CASE_TRANSITION",
            obj=case,
            actor=actor,
            before_hash=before_hash,
            after_hash=after_hash,
            details={
                "from": from_state,
                "to": to_state,
                "reason": record.reason,
                "withdrawn": withdrawn,
                "mfa_verified": to_state == S.NOTICE_ISSUED,
                "transition_id": record.pk,
            },
        )
    return record
