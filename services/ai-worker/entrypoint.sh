#!/bin/sh
set -e
# Celery worker in the background, uvicorn in the foreground (PID 1 via exec).
celery -A celery_app worker -Q ai --loglevel=INFO --concurrency=2 &
exec uvicorn main:app --host 0.0.0.0 --port 8001
