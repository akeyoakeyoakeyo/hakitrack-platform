"""WeasyPrint + python-qrcode engine: s.53(4) Notice to Show Cause and Evidence Act s.106B certificate."""

from __future__ import annotations

import base64
import io
import os
from datetime import datetime

import qrcode
from jinja2 import Environment, FileSystemLoader, select_autoescape
from weasyprint import HTML

PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "http://localhost")
_env = Environment(loader=FileSystemLoader(os.path.join(os.path.dirname(__file__), "templates", "pdf")), autoescape=select_autoescape(["html"]))


def verify_url(letter: dict) -> str:
    return f"{PUBLIC_BASE_URL.rstrip('/')}/verify/letter/{letter['letter_id']}/?sig={letter['content_sha256']}"


def qr_data_uri(url: str) -> str:
    img = qrcode.make(url, box_size=6, border=2)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def _eat(iso: str | None) -> str:
    if not iso:
        return ""
    from datetime import timedelta, timezone

    dt = datetime.fromisoformat(iso).astimezone(timezone(timedelta(hours=3)))
    return dt.strftime("%d %B %Y, %H:%M EAT")


def render_pdf(template: str, letter: dict) -> bytes:
    url = verify_url(letter)
    html = _env.get_template(template).render(
        letter=letter, qr=qr_data_uri(url), verify_url=url, issued=_eat(letter["issued_at_utc"]), due=_eat(letter.get("response_due_at_utc")),
        exhibits=[{**e, "uploaded": _eat(e["uploaded_at_utc"])} for e in letter.get("exhibits", [])],
    )
    return HTML(string=html).write_pdf()


def render_notice(letter: dict) -> bytes:
    return render_pdf("notice.html", letter)


def render_106b(letter: dict) -> bytes:
    return render_pdf("certificate_106b.html", letter)
