#!/bin/sh
set -e
python manage.py migrate --noinput
python manage.py collectstatic --noinput >/dev/null
[ "${SEED_DEMO:-false}" = "true" ] && python manage.py seed_demo
# Celery Beat (statutory SLA timers) alongside the web process.
celery -A config beat --loglevel=INFO --schedule=/tmp/celerybeat-schedule &
celery -A config worker --loglevel=INFO --concurrency=2 &
exec gunicorn config.wsgi:application --bind 0.0.0.0:8000 --workers 2 --access-logfile -
