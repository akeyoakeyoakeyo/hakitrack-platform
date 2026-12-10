"""SC-14 Commission dashboard metrics. Pure SQL/ORM aggregation over CaseTransition (FR-WF-05, FR-ANL-*): no LLM."""

from __future__ import annotations

import re
import statistics
from collections import defaultdict
from datetime import datetime, timedelta, timezone as dt_tz

from django.db.models import Count
from django.utils import timezone

from .models import (
    AITriageOutput, Case, CaseState, CaseTransition, EvidenceArtifact, NoticeAndLetter, NotificationLog, OfficerDecision,
)

S = CaseState
EAT_OFFSET = 3
DISPOSED = {S.DECIDED, S.REFERRED_ADT, S.CLOSED}


def parse_range(label: str) -> tuple[datetime, datetime, str]:
    """'Q3-2026' -> [1 Jul 00:00 EAT, 1 Oct 00:00 EAT) in UTC."""
    m = re.fullmatch(r"Q([1-4])-(\d{4})", label or "")
    if not m:
        raise ValueError("range must look like Q3-2026")
    q, year = int(m[1]), int(m[2])
    start_month = 3 * (q - 1) + 1
    end_year, end_month = (year + 1, 1) if q == 4 else (year, start_month + 3)
    start = datetime(year, start_month, 1, tzinfo=dt_tz.utc) - timedelta(hours=EAT_OFFSET)
    end = datetime(end_year, end_month, 1, tzinfo=dt_tz.utc) - timedelta(hours=EAT_OFFSET)
    return start, end, f"Q{q}-{year}"


def _median_days(deltas) -> float | None:
    vals = [d.total_seconds() / 86400 for d in deltas]
    return round(statistics.median(vals), 2) if vals else None


def gap_metrics(label: str, now=None) -> dict:
    now = now or timezone.now()
    start, end, label = parse_range(label)
    in_range = CaseTransition.objects.filter(transitioned_at_utc__gte=start, transitioned_at_utc__lt=end)
    received = in_range.filter(to_state=S.SUBMITTED, from_state=S.DRAFT).values("case").distinct().count()
    disposed = in_range.filter(to_state__in=DISPOSED).values("case").distinct().count()
    pending = Case.objects.exclude(state__in=[S.DRAFT, S.CLOSED]).count()

    # Stage durations: time between consecutive transitions per case, bucketed by the state left.
    stage: dict[str, list] = defaultdict(list)
    first_reg: dict = {}
    for case_id, rows in _group(CaseTransition.objects.order_by("case_id", "transitioned_at_utc", "id")).items():
        for a, b in zip(rows, rows[1:]):
            stage[a.to_state].append(b.transitioned_at_utc - a.transitioned_at_utc)
        times = {r.to_state: r.transitioned_at_utc for r in rows}
        if S.SUBMITTED in times and S.PENDING_REVIEW in times:
            first_reg[case_id] = times[S.PENDING_REVIEW] - times[S.SUBMITTED]

    overdue = [
        {"reference": c.acc_reference or c.tracking_code, "advocate": c.advocate.full_name, "due_at_utc": c.response_due_at_utc.isoformat(),
         "days_overdue": (now - c.response_due_at_utc).days}
        for c in Case.objects.filter(state=S.NOTICE_ISSUED, response_due_at_utc__lt=now).select_related("advocate")
    ]
    decisions = OfficerDecision.objects.filter(decided_at_utc__gte=start, decided_at_utc__lt=end, triage__isnull=False)
    n_dec, n_over = decisions.count(), decisions.filter(is_override=True).count()

    artifacts = EvidenceArtifact.objects.count()
    notices = in_range.filter(to_state=S.NOTICE_ISSUED).values("case").distinct().count()
    responded = in_range.filter(to_state=S.RESPONSE_RECEIVED).values("case").distinct().count()
    notif = NotificationLog.objects.filter(created_at_utc__gte=start, created_at_utc__lt=end)
    letters = NoticeAndLetter.objects.filter(issued_at_utc__gte=start, issued_at_utc__lt=end)
    return {
        "range": label, "from_utc": start.isoformat(), "to_utc": end.isoformat(), "generated_at_utc": now.isoformat(),
        "headline": {"received": received, "disposed": disposed, "pending": pending,
                     "clearance_rate": round(disposed / received, 3) if received else None},
        "stage_median_days": {k: _median_days(v) for k, v in stage.items()},
        "overdue": overdue,
        "ai_override": {"decisions": n_dec, "overrides": n_over, "override_rate": round(n_over / n_dec, 3) if n_dec else None,
                        "manual_assessment_cases": AITriageOutput.objects.filter(requires_manual_assessment=True).count()},
        "gaps": {
            "G1_inaccessible_submission": {"digital_submissions": received, "label": "Complaints submitted through the web/mobile wizard"},
            "G2_disorganised_records": {"exhibits_in_vault": artifacts, "label": "Exhibits held with SHA-256 chain of custody"},
            "G3_slow_assessment": {"median_days_submitted_to_review": _median_days(first_reg.values()), "label": "Median days from submission to counsel review"},
            "G4_response_tracking": {"notices_issued": notices, "responses_received": responded, "overdue_now": len(overdue),
                                     "label": "Statutory responses tracked against the deadline"},
            "G5_opaque_workflow": {"transitions_logged": in_range.count(), "label": "Timestamped state transitions (stage times above)"},
            "G6_complainant_blindness": {"messages": notif.count(),
                                         "delivered_or_sent_rate": round(notif.filter(status__in=["SENT", "DELIVERED"]).count() / notif.count(), 3) if notif.count() else None,
                                         "label": "SMS/e-mail milestone notices sent"},
            "G7_fragmented_communication": {"letters_issued": letters.count(), "letters_with_pdf": letters.exclude(pdf_file="").count(),
                                            "label": "Formal letters issued with QR verification"},
        },
    }


def _group(qs) -> dict:
    out: dict = defaultdict(list)
    for t in qs:
        out[t.case_id].append(t)
    return out
