"""Celery consumer: core-api enqueues `ai_worker.run_triage` on queue `ai` (playbook 5.1 'queue contract')."""

import os

from celery import Celery

from main import run_triage
from schemas import TriageRequest

BROKER = os.getenv("CELERY_BROKER_URL", "redis://redis:6379/0")
app = Celery("hakitrack_ai", broker=BROKER, backend=os.getenv("CELERY_RESULT_BACKEND", BROKER))
app.conf.task_default_queue = "ai"
app.conf.task_serializer = app.conf.result_serializer = "json"


@app.task(name="ai_worker.run_triage")
def run_triage_task(payload: dict) -> dict:
    return run_triage(TriageRequest.model_validate(payload)).model_dump(mode="json")
