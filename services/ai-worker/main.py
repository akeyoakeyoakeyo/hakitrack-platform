"""
HakiTrack ai-worker (Service B): FastAPI front for the triage pipeline.

  POST /api/v1/triage   Playbook 5.1 request -> 5.2 response (direct: http://ai-worker:8001)
  GET  /healthz

Behind Caddy the same routes are reachable as /ai/api/v1/triage (the /ai prefix is stripped),
and `POST /ai/triage` is kept as the short alias the playbook's debug runbook uses.

MOCK_LLM=true  -> deterministic offline pipeline (pipeline/mock_triage.py)
MOCK_LLM=false -> real provider adapter, not implemented yet: returns 501 (never silently mocks)
"""

from __future__ import annotations

import os

from fastapi import FastAPI, HTTPException

from pipeline import mock_triage
from schemas import TriageRequest, TriageResponse

app = FastAPI(title="HakiTrack ai-worker", version="0.2.0")


def mock_llm_enabled() -> bool:
    return os.getenv("MOCK_LLM", "true").strip().lower() in {"1", "true", "yes", "on"}


def run_triage(req: TriageRequest) -> TriageResponse:
    if mock_llm_enabled():
        return mock_triage.run(req)
    # Rule 3: external inference is barred unless synthetic mode is verified.
    if not req.is_synthetic:
        raise HTTPException(422, detail={"error_code": "SYNTHETIC_MODE_REQUIRED",
                                         "message_en": "External LLM calls are barred for non-synthetic cases."})
    raise HTTPException(501, detail={"error_code": "LLM_PROVIDER_NOT_IMPLEMENTED",
                                     "message_en": "Real provider adapter not implemented yet; set MOCK_LLM=true."})


@app.get("/healthz")
def healthz() -> dict:
    return {"service": "ai-worker", "status": "ok", "mock_llm": mock_llm_enabled()}


@app.post("/api/v1/triage", response_model=TriageResponse)
@app.post("/ai/triage", response_model=TriageResponse, include_in_schema=False)
def triage(req: TriageRequest) -> TriageResponse:
    return run_triage(req)
