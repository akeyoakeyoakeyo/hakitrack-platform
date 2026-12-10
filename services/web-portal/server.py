"""
HakiTrack web-portal (Service C): FastAPI + Jinja2 + HTMX + Tailwind (CDN) + Alpine.js.

Stateless presentation layer. Talks to core-api only over HTTP (core_client). Staff sessions hold the
core-api token in a signed cookie. Role checks here are UX only: core-api enforces every permission.
"""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

import core_client as core
import i18n
import pdf as pdf_engine
from core_client import CoreError

BASE = Path(__file__).parent
CLERK_ROLES = ("CLERK", "ADMIN")
COUNSEL_ROLES = ("STATE_COUNSEL", "HEAD_OF_SECTION")
ANALYST_ROLES = ("ADMIN", "HEAD_OF_SECTION")
USSD_CODE = os.getenv("AT_USSD_CODE", "*384*39401#")

app = FastAPI(title="HakiTrack web-portal")
app.add_middleware(SessionMiddleware, secret_key=os.getenv("SESSION_SECRET", "dev-only-change-me"), same_site="lax",
                   https_only=os.getenv("SESSION_HTTPS_ONLY", "false") == "true", max_age=8 * 3600)
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
templates = Jinja2Templates(directory=BASE / "templates")


# ---------------------------------------------------------------- helpers
def lang_of(request: Request) -> str:
    return "sw" if request.cookies.get("lang") == "sw" else "en"


def is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request") == "true"


def render(request: Request, name: str, status: int = 200, **ctx) -> HTMLResponse:
    lang = lang_of(request)
    base = {"request": request, "lang": lang, "t": i18n.translator(lang), "user": request.session.get("user"), "ussd": USSD_CODE,
            "categories": {k: i18n.pick(i18n.CATEGORIES, k, lang) for k in i18n.CATEGORIES},
            "doc_types": {k: i18n.pick(i18n.DOC_TYPES, k, lang) for k in i18n.DOC_TYPES},
            "missing_label": lambda k: i18n.pick(i18n.MISSING, k, lang)}
    return templates.TemplateResponse(request, name, {**base, **ctx}, status_code=status)


class NeedLogin(Exception):
    pass


def staff(request: Request, *roles: str) -> dict:
    user = request.session.get("user")
    if not user:
        raise NeedLogin()
    if roles and not user.get("is_superuser") and user.get("role") not in roles:
        raise CoreError(403, {"error_code": "FORBIDDEN", "message_en": "Your role cannot open this screen.", "message_sw": "Wadhifa wako hauwezi kufungua skrini hii."})
    return user


@app.exception_handler(NeedLogin)
async def need_login(request: Request, exc: NeedLogin):
    target = "/desk/login/?next=" + quote(request.url.path)
    if is_htmx(request):
        return Response(status_code=200, headers={"HX-Redirect": target})
    return RedirectResponse(target, status_code=303)


@app.exception_handler(CoreError)
async def core_error(request: Request, exc: CoreError):
    if exc.status == 401 and request.session.get("user"):
        request.session.clear()
        return await need_login(request, NeedLogin())
    page = "partials/error.html" if is_htmx(request) else "error.html"
    return render(request, page, status=exc.status if exc.status < 600 else 500, message=exc.message(lang_of(request)), error=exc)


def tok(user: dict) -> str:
    return user["token"]


async def read_files(files: list[UploadFile], types: list[str]) -> list:
    out = []
    for i, f in enumerate(files):
        data = await f.read()
        if data:
            out.append(("files", (f.filename or "upload", data, f.content_type or "application/octet-stream")))
    return out


# ---------------------------------------------------------------- public: home, language, health
@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    return render(request, "index.html")


@app.get("/healthz")
def healthz() -> dict:
    return {"service": "web-portal", "status": "ok"}


@app.get("/lang/{code}/")
def set_lang(code: str, next: str = "/"):
    dest = next if next.startswith("/") and not next.startswith("//") else "/"
    resp = RedirectResponse(dest, status_code=303)
    resp.set_cookie("lang", "sw" if code == "sw" else "en", max_age=365 * 86400, samesite="lax")
    return resp


# ---------------------------------------------------------------- SC-01 wizard
@app.get("/intake/wizard/", response_class=HTMLResponse)
def wizard(request: Request, step: int = 1):
    return render(request, "wizard.html", step=min(max(step, 1), 6))


@app.post("/intake/wizard/step-submit/", response_class=HTMLResponse)
async def wizard_submit(request: Request, files: list[UploadFile] = File(default=[]), preferred_lang: str = Form("en"), consent: str = Form(""),
                        full_name: str = Form(""), phone: str = Form(""), national_id: str = Form(""), email: str = Form(""),
                        advocate_name: str = Form(""), advocate_lsk_no: str = Form(""), advocate_firm: str = Form(""),
                        category: str = Form("OTHER"), amount_kes: str = Form(""), narrative: str = Form(""),
                        artifact_types: list[str] = Form(default=[])):
    data = {"preferred_lang": preferred_lang, "consent": "true" if consent in ("1", "true", "on") else "", "full_name": full_name, "phone": phone,
            "national_id": national_id, "email": email, "advocate_name": advocate_name, "advocate_lsk_no": advocate_lsk_no,
            "advocate_firm": advocate_firm, "category": category, "narrative": narrative}
    if amount_kes.strip():
        data["amount_kes"] = amount_kes.strip()
    uploads = await read_files(files, artifact_types)
    data["artifact_types"] = artifact_types[: len(uploads)]
    res = core.post("/api/intake/submit/", data=data, files=uploads or None)
    return render(request, "partials/wizard_receipt.html", tracking_code=res["tracking_code"], exhibits=res["exhibits"])


# ---------------------------------------------------------------- SC-02 upload missing documents
@app.get("/intake/upload-missing/{token}/", response_class=HTMLResponse)
def upload_missing(request: Request, token: str):
    info = core.get(f"/api/intake/upload-missing/{token}/")
    return render(request, "upload_missing.html", token=token, info=info)


@app.post("/intake/upload-missing/{token}/", response_class=HTMLResponse)
async def upload_missing_post(request: Request, token: str, files: list[UploadFile] = File(default=[]), artifact_types: list[str] = Form(default=[])):
    uploads = await read_files(files, artifact_types)
    res = core.post(f"/api/intake/upload-missing/{token}/", data={"artifact_types": artifact_types[: len(uploads)]}, files=uploads or None)
    return render(request, "partials/upload_result.html", result=res)


# ---------------------------------------------------------------- SC-03 tracker
@app.get("/tracking/lookup/", response_class=HTMLResponse)
def tracking(request: Request):
    return render(request, "tracking.html")


@app.post("/tracking/request-otp/", response_class=HTMLResponse)
def tracking_otp(request: Request, reference: str = Form("")):
    res = core.post("/api/tracking/otp/", json={"reference": reference})
    return render(request, "partials/tracking_otp.html", reference=reference, debug_otp=res.get("debug_otp"))


@app.post("/tracking/lookup/", response_class=HTMLResponse)
def tracking_lookup(request: Request, reference: str = Form(""), otp: str = Form("")):
    res = core.post("/api/tracking/lookup/", json={"reference": reference, "otp": otp, "lang": lang_of(request)})
    return render(request, "partials/tracking_timeline.html", tl=res)


# ---------------------------------------------------------------- SC-05 verify
@app.get("/verify/letter/", response_class=HTMLResponse)
def verify_form(request: Request, code: str = ""):
    if code.strip():
        return RedirectResponse(f"/verify/code/{quote(code.strip())}/", status_code=303)
    return render(request, "verify.html", result=None)


@app.get("/verify/letter/{letter_id}/", response_class=HTMLResponse)
def verify_letter(request: Request, letter_id: str, sig: str = ""):
    res = core.get(f"/api/verify/letter/{letter_id}/", params={"sig": sig})
    return render(request, "verify.html", result=res, status=200)


@app.get("/verify/code/{code}/", response_class=HTMLResponse)
def verify_code(request: Request, code: str, sig: str = ""):
    res = core.get(f"/api/verify/code/{code}/", params={"sig": sig})
    return render(request, "verify.html", result=res)


# ---------------------------------------------------------------- staff auth
@app.get("/desk/login/", response_class=HTMLResponse)
def login_form(request: Request, next: str = ""):
    return render(request, "login.html", next=next, failed=False)


@app.post("/desk/login/")
def login(request: Request, email: str = Form(""), password: str = Form(""), next: str = Form("")):
    try:
        res = core.post("/api/auth/login/", json={"email": email, "password": password})
    except CoreError as exc:
        if exc.status in (401, 429):
            return render(request, "login.html", status=exc.status, next=next, failed=True, message=exc.message(lang_of(request)))
        raise
    request.session["user"] = {"token": res["token"], "email": res["email"], "name": res["name"], "role": res["role"], "is_superuser": res["is_superuser"]}
    home = {"CLERK": "/desk/clerk/queue/", "STATE_COUNSEL": "/desk/counsel/queue/", "HEAD_OF_SECTION": "/analytics/gap-metrics/", "ADMIN": "/analytics/gap-metrics/"}
    dest = next if next.startswith("/desk") or next.startswith("/analytics") or next.startswith("/audit") else home.get(res["role"], "/audit/verify-chain/" if res["is_superuser"] else "/")
    return RedirectResponse(dest, status_code=303)


@app.post("/desk/logout/")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/", status_code=303)


# ---------------------------------------------------------------- SC-06 / SC-07 clerk
@app.get("/desk/clerk/queue/", response_class=HTMLResponse)
def clerk_queue(request: Request, status: str = ""):
    u = staff(request, *CLERK_ROLES)
    res = core.get("/api/desk/clerk/queue/", token=tok(u), params={"status": status} if status else None)
    return render(request, "partials/clerk_table.html" if is_htmx(request) else "clerk_queue.html", rows=res["results"], status_filter=status)


@app.get("/desk/clerk/verify/{case_id}/", response_class=HTMLResponse)
def clerk_verify_page(request: Request, case_id: str):
    u = staff(request, *CLERK_ROLES)
    return render(request, "clerk_verify.html", d=core.get(f"/api/desk/clerk/case/{case_id}/", token=tok(u)))


@app.post("/desk/clerk/verify/{case_id}/", response_class=HTMLResponse)
def clerk_verify(request: Request, case_id: str, verified_amount: str = Form("")):
    u = staff(request, *CLERK_ROLES)
    res = core.post(f"/api/desk/clerk/verify/{case_id}/", token=tok(u), json={"verified_amount": verified_amount or None})
    return render(request, "partials/clerk_registered.html", res=res)


@app.post("/desk/clerk/request-docs/{case_id}/", response_class=HTMLResponse)
def clerk_request_docs(request: Request, case_id: str, reason: str = Form("Further documents needed")):
    u = staff(request, *CLERK_ROLES)
    core.post(f"/api/desk/clerk/request-docs/{case_id}/", token=tok(u), json={"reason": reason})
    return render(request, "partials/notice_box.html", kind="info", text="Documents requested. The complainant was sent an upload link by SMS.")


@app.get("/desk/exhibit/{artifact_id}/")
def exhibit(request: Request, artifact_id: str):
    u = staff(request)
    r = core.get(f"/api/evidence/{artifact_id}/download/", token=tok(u))
    return Response(r.content, media_type=r.headers.get("content-type", "application/octet-stream"), headers={"Content-Disposition": "inline"})


@app.get("/desk/letter/{letter_id}/pdf/")
def letter_pdf(request: Request, letter_id: str):
    u = staff(request)
    r = core.get(f"/api/letters/{letter_id}/pdf/", token=tok(u))
    return Response(r.content, media_type="application/pdf", headers={"Content-Disposition": "inline"})


# ---------------------------------------------------------------- SC-08..SC-12 counsel
@app.get("/desk/counsel/queue/", response_class=HTMLResponse)
def counsel_queue(request: Request, tab: str = "all", urgency: str = ""):
    u = staff(request, *COUNSEL_ROLES)
    params = {"tab": tab, **({"urgency": urgency} if urgency else {})}
    res = core.get("/api/desk/counsel/queue/", token=tok(u), params=params)
    return render(request, "partials/counsel_table.html" if is_htmx(request) else "counsel_queue.html", rows=res["results"], tab=tab, urgency=urgency)


@app.get("/desk/counsel/case/{case_id}/", response_class=HTMLResponse)
def counsel_case(request: Request, case_id: str, pii: str = "redacted"):
    u = staff(request, *COUNSEL_ROLES)
    d = core.get(f"/api/desk/counsel/case/{case_id}/", token=tok(u), params={"pii": "raw" if pii == "raw" else "redacted"})
    return render(request, "counsel_case.html", d=d, routes=ROUTES)


ROUTES = {"NOTICE_TO_SHOW_CAUSE": "Notice to show cause (s.53(4))", "SUMMARY_REIMBURSEMENT": "Summary reimbursement order (s.53(6))",
          "MEDIATION": "Mediation (s.53(5))", "REFER_ADT": "Refer to Disciplinary Tribunal", "REQUEST_DOCUMENTS": "Request further documents", "DISMISS": "Dismiss / no jurisdiction"}


@app.post("/desk/counsel/accept/{case_id}/", response_class=HTMLResponse)
def counsel_accept(request: Request, case_id: str):
    u = staff(request, *COUNSEL_ROLES)
    res = core.post(f"/api/desk/counsel/accept/{case_id}/", token=tok(u), json={})
    return render(request, "partials/notice_box.html", kind="ok", text=f"AI route accepted: {ROUTES.get(res['route'], res['route'])}.")


@app.post("/desk/counsel/override/{case_id}/", response_class=HTMLResponse)
def counsel_override(request: Request, case_id: str, route: str = Form(""), override_reason: str = Form(""), field: str = Form("route")):
    u = staff(request, *COUNSEL_ROLES)
    res = core.post(f"/api/desk/counsel/override/{case_id}/", token=tok(u), json={"route": route, "override_reason": override_reason, "field": field})
    return render(request, "partials/notice_box.html", kind="warn",
                  text=f"Override saved. AI suggested {ROUTES.get(res['ai_value'], res['ai_value'])}; you chose {ROUTES.get(res['route'], res['route'])}." if res["is_override"] else "Route matches the AI suggestion; recorded as accepted.")


@app.post("/desk/counsel/approve-notice/{case_id}/", response_class=HTMLResponse)
def counsel_approve(request: Request, case_id: str, totp_token: str = Form("")):
    u = staff(request, *COUNSEL_ROLES)
    res = core.post(f"/api/desk/counsel/approve-notice/{case_id}/", token=tok(u), json={"totp_token": totp_token})
    letter = res["letter"]
    pdf_ok = True
    try:
        core.post(f"/api/letters/{letter['letter_id']}/pdf/", token=tok(u), files=[("pdf", (f"{letter['verify_code']}.pdf", pdf_engine.render_notice(letter), "application/pdf"))])
    except CoreError:
        pdf_ok = False  # the notice is issued; the PDF can be regenerated, so say so rather than hide it
    return render(request, "partials/notice_issued.html", letter=letter, pdf_ok=pdf_ok, verify_url=pdf_engine.verify_url(letter))


@app.post("/desk/counsel/certificate/{case_id}/", response_class=HTMLResponse)
def counsel_certificate(request: Request, case_id: str):
    u = staff(request, *COUNSEL_ROLES)
    letter = core.post(f"/api/desk/counsel/letters/{case_id}/", token=tok(u), json={"letter_type": "S106B_CERTIFICATE"})["letter"]
    core.post(f"/api/letters/{letter['letter_id']}/pdf/", token=tok(u), files=[("pdf", (f"{letter['verify_code']}.pdf", pdf_engine.render_106b(letter), "application/pdf"))])
    return render(request, "partials/notice_issued.html", letter=letter, pdf_ok=True, verify_url=pdf_engine.verify_url(letter), certificate=True)


@app.post("/desk/counsel/advance/{case_id}/", response_class=HTMLResponse)
def counsel_advance(request: Request, case_id: str, to_state: str = Form(""), reason: str = Form("")):
    u = staff(request, *COUNSEL_ROLES)
    res = core.post(f"/api/desk/counsel/advance/{case_id}/", token=tok(u), json={"to_state": to_state, "reason": reason})
    return render(request, "partials/notice_box.html", kind="ok", text=f"Case moved to {res['state']}.", refresh=True)


@app.post("/desk/counsel/decision/{case_id}/", response_class=HTMLResponse)
async def counsel_decision(request: Request, case_id: str, target_state: str = Form(""), route: str = Form(""), written_reasons: str = Form(""),
                           withdrawn: str = Form(""), signed_pdf: UploadFile | None = File(default=None)):
    u = staff(request, *COUNSEL_ROLES)
    files = None
    if signed_pdf is not None and signed_pdf.filename:
        files = [("signed_pdf", (signed_pdf.filename, await signed_pdf.read(), "application/pdf"))]
    res = core.post(f"/api/desk/counsel/decision/{case_id}/", token=tok(u), data={"target_state": target_state, "route": route, "written_reasons": written_reasons, "withdrawn": withdrawn}, files=files)
    return render(request, "partials/decision_receipt.html", res=res)


@app.post("/desk/counsel/extension/{case_id}/", response_class=HTMLResponse)
def counsel_extension(request: Request, case_id: str, grant: str = Form(""), days: str = Form("7"), reason: str = Form("")):
    u = staff(request, *COUNSEL_ROLES)
    core.post(f"/api/desk/counsel/extension/{case_id}/", token=tok(u), json={"grant": grant, "days": days, "reason": reason})
    return render(request, "partials/notice_box.html", kind="ok", text="Extension decision recorded.", refresh=True)


# ---------------------------------------------------------------- SC-13 advocate portal
@app.get("/advocate/portal/{token}/", response_class=HTMLResponse)
def advocate_portal(request: Request, token: str):
    return render(request, "advocate_portal.html", token=token, d=core.get(f"/api/advocate/portal/{token}/"))


@app.post("/advocate/respond/{token}/", response_class=HTMLResponse)
async def advocate_respond(request: Request, token: str, response_text: str = Form(""), files: list[UploadFile] = File(default=[])):
    uploads = await read_files(files, [])
    res = core.post(f"/api/advocate/respond/{token}/", data={"response_text": response_text}, files=uploads or None)
    return render(request, "partials/advocate_receipt.html", res=res)


@app.post("/advocate/extend/{token}/", response_class=HTMLResponse)
def advocate_extend(request: Request, token: str, reason: str = Form("")):
    core.post(f"/api/advocate/extend/{token}/", json={"reason": reason})
    return render(request, "partials/notice_box.html", kind="ok", text="Extension request sent to the State Counsel.")


# ---------------------------------------------------------------- SC-14 / SC-16
@app.get("/analytics/gap-metrics/", response_class=HTMLResponse)
def gap_metrics(request: Request):
    u = staff(request, *ANALYST_ROLES)
    rng = request.query_params.get("range", "Q3-2026")
    m = core.get("/api/analytics/gap-metrics/", token=tok(u), params={"range": rng})
    max_days = max([v for v in m["stage_median_days"].values() if v] or [1])
    return render(request, "partials/metrics_grid.html" if is_htmx(request) else "analytics.html", m=m, max_days=max_days, ranges=["Q1-2026", "Q2-2026", "Q3-2026", "Q4-2026"])


@app.get("/audit/verify-chain/", response_class=HTMLResponse)
def audit_page(request: Request):
    staff(request, "ADMIN")
    return render(request, "audit.html")


@app.post("/audit/verify-chain/", response_class=HTMLResponse)
def audit_verify(request: Request):
    u = staff(request, "ADMIN")
    return render(request, "partials/audit_badge.html", res=core.post("/api/audit/verify-chain/", token=tok(u)))
