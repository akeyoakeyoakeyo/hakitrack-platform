"""
HakiTrack web-portal (Service C) — stub so the stack boots end to end.
Dev 3 replaces this with the HTMX/Tailwind screens (SC-01..SC-16) and WeasyPrint PDF engine.
Talks to core-api only over HTTP (CORE_API_URL).
"""

import os

import httpx
from fastapi import FastAPI
from fastapi.responses import HTMLResponse

CORE_API_URL = os.getenv("CORE_API_URL", "http://core-api:8000")
AI_WORKER_URL = os.getenv("AI_WORKER_URL", "http://ai-worker:8001")

app = FastAPI(title="HakiTrack web-portal")

PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>HakiTrack</title>
<script src="https://cdn.tailwindcss.com"></script>
<script src="https://unpkg.com/htmx.org@2.0.4"></script></head>
<body class="bg-slate-50 text-slate-800 p-6 max-w-xl mx-auto">
<div class="bg-amber-100 text-amber-900 text-sm px-3 py-2 rounded mb-4">SYNTHETIC DATA — prototype, not a live ACC system</div>
<h1 class="text-2xl font-bold mb-4">HakiTrack</h1>
<div hx-get="/status" hx-trigger="load, every 10s" hx-swap="innerHTML">Checking services…</div>
<ul class="mt-6 text-sm list-disc pl-5">
<li><a class="text-blue-700" href="/api/admin/">core-api admin</a></li>
<li><a class="text-blue-700" href="/ai/docs">ai-worker API docs</a></li></ul></body></html>"""


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return PAGE


@app.get("/healthz")
def healthz() -> dict:
    return {"service": "web-portal", "status": "ok"}


@app.get("/status", response_class=HTMLResponse)
def status() -> str:
    rows = []
    for name, url in (("core-api", f"{CORE_API_URL}/api/health/"), ("ai-worker", f"{AI_WORKER_URL}/healthz")):
        try:
            ok = httpx.get(url, timeout=2).status_code == 200
        except httpx.HTTPError:
            ok = False
        rows.append(f'<div class="flex justify-between border-b py-1"><span>{name}</span>'
                    f'<span class="{"text-green-700" if ok else "text-red-700"}">{"up" if ok else "down"}</span></div>')
    return "".join(rows)
