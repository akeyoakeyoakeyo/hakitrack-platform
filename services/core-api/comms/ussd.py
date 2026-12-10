"""
USSD session handler for *384*39401# (SC-04). Strictly <= 160 characters per screen.

Africa's Talking sends the whole path in `text` ("1*28491029"), so the handler is a pure function
of (phone, text): it replays the path through a small state machine. National ID attempts are
rate-limited per phone (5 / 15 min). The caller is verified by phone number AND National ID.
"""

from __future__ import annotations

from django.core.cache import cache
from django.utils import timezone

from core.i18n import state_label
from core.models import Case, CaseState, Complainant
from core.services import issue_upload_link
from comms import sms

MAX_LEN = 160
MAX_ID_ATTEMPTS = 5

T = {
    "menu": {
        "sw": "Karibu HakiTrack (Tume ya Malalamiko ya Mawakili)\n1. Hali ya Kesi\n2. Pakia Ushahidi\n3. Lugha",
        "en": "Welcome to HakiTrack (Advocates Complaints Comm.)\n1. Case Status\n2. Upload Docs\n3. Language",
    },
    "ask_id": {"sw": "Weka Nambari ya Kitambulisho (ID) kuthibitisha:", "en": "Enter your National ID number to verify:"},
    "lang": {"sw": "1. Kiswahili\n2. English", "en": "1. Kiswahili\n2. English"},
    "bad": {"sw": "Chaguo si sahihi.", "en": "Invalid choice."},
    "nomatch": {"sw": "Hatukupata kesi kwa simu na kitambulisho hiki.", "en": "No case found for this phone and ID."},
    "locked": {"sw": "Majaribio mengi. Jaribu baadaye.", "en": "Too many attempts. Try later."},
    "status": {"sw": "Kesi: {ref}\nHali: {state}\nTarehe: {date}{due}\n0. Nyuma", "en": "Case: {ref}\nStatus: {state}\nDate: {date}{due}\n0. Back"},
    "due": {"sw": "\nMwisho: {d}", "en": "\nDue: {d}"},
    "upload_sent": {"sw": "Tumekutumia SMS yenye kiungo cha kupakia.", "en": "We sent you an SMS with an upload link."},
    "upload_none": {"sw": "Kesi yako haihitaji nyaraka sasa.", "en": "Your case needs no documents now."},
}


def _fit(text: str) -> str:
    return text if len(text) <= MAX_LEN else text[: MAX_LEN - 1] + "…"


def _case_for(phone: str, national_id: str) -> Case | None:
    comp_ids = Complainant.objects.filter(phone_e164=phone, national_id_hash=Complainant.hash_national_id(national_id)).values_list("pk", flat=True)
    return Case.objects.filter(complainant_id__in=comp_ids).exclude(state=CaseState.DRAFT).order_by("-created_at_utc").first()


def handle(phone: str, text: str) -> str:
    lang = "sw"
    tokens = [t for t in text.split("*")] if text else []
    pending = None  # which action asked for the ID
    screen = lambda key, **kw: T[key][lang].format(**kw) if kw else T[key][lang]
    current = screen("menu")
    state = "MENU"
    for tok in tokens:
        tok = tok.strip()
        if state == "MENU":
            if tok == "1":
                state, pending, current = "ID", "status", screen("ask_id")
            elif tok == "2":
                state, pending, current = "ID", "upload", screen("ask_id")
            elif tok == "3":
                state, current = "LANG", screen("lang")
            else:
                current = screen("bad") + "\n" + screen("menu")
        elif state == "LANG":
            if tok in ("1", "2"):
                lang = "sw" if tok == "1" else "en"
                state, current = "MENU", screen("menu")
            else:
                current = screen("bad") + "\n" + screen("lang")
        elif state == "ID":
            key = f"ussd_id:{phone}"
            if cache.get(key, 0) >= MAX_ID_ATTEMPTS:
                return "END " + _fit(screen("locked"))
            case = _case_for(phone, tok) if tok.isdigit() else None
            if not case:
                cache.set(key, cache.get(key, 0) + 1, 900)
                return "END " + _fit(screen("nomatch"))
            cache.delete(key)
            if pending == "upload":
                if case.state == CaseState.AWAITING_DOCUMENTS:
                    link = issue_upload_link(case)
                    sms.queue_sms(case, "DOCUMENTS_NEEDED", recipient_role="COMPLAINANT", to=phone, lang=lang, code=case.tracking_code, link=link)
                    return "END " + _fit(screen("upload_sent"))
                return "END " + _fit(screen("upload_none"))
            due = case.response_due_at_utc if case.state == CaseState.NOTICE_ISSUED else None
            current = screen(
                "status", ref=case.acc_reference or case.tracking_code, state=state_label(case.state, lang).upper(),
                date=sms.fmt_date(case.updated_at_utc), due=T["due"][lang].format(d=sms.fmt_date(due)) if due else "",
            )
            state = "STATUS"
        elif state == "STATUS":
            if tok == "0":
                state, current = "MENU", screen("menu")
            else:
                current = screen("bad")
    return "CON " + _fit(current)
