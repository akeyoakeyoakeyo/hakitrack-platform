"""
HakiTrack — Kenya Advocates Complaints Commission AI Case Management System.

Hackathon prototype: single-service Django monolith on SQLite, Tailwind + HTMX via CDN.
Configuration is read from `.env` (python-dotenv) at the project root.
"""

import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
# In Docker, compose injects the environment. For bare-metal runs, fall back to the repo-root .env.
load_dotenv(BASE_DIR / ".env")
load_dotenv(BASE_DIR.parent.parent / ".env")


def env_bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


def env_list(name: str, default: str = "") -> list[str]:
    return [item.strip() for item in os.getenv(name, default).split(",") if item.strip()]


# --- Security -------------------------------------------------------------------
SECRET_KEY = os.getenv("SECRET_KEY") or "django-insecure-hakitrack-dev-only-change-me"
DEBUG = env_bool("DEBUG", False)
ALLOWED_HOSTS = env_list("ALLOWED_HOSTS", "localhost,127.0.0.1")
CSRF_TRUSTED_ORIGINS = env_list(
    "CSRF_TRUSTED_ORIGINS",
    "http://localhost:8000,http://127.0.0.1:8000",
)

# --- Applications ---------------------------------------------------------------
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "rest_framework.authtoken",
    # HakiTrack
    "core",
    "ai_engine",
    "comms",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

# --- Database: PostgreSQL 16 + pgvector (psycopg 3) ---------------------------
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.getenv("POSTGRES_DB", "hakitrack"),
        "USER": os.getenv("POSTGRES_USER", "hakitrack"),
        "PASSWORD": os.getenv("POSTGRES_PASSWORD", "hakitrack"),
        "HOST": os.getenv("POSTGRES_HOST", "localhost"),
        "PORT": os.getenv("POSTGRES_PORT", "5432"),
        "CONN_MAX_AGE": 60,
    }
}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# --- I18N: stored in UTC, rendered in EAT (UTC+3) -------------------------------
LANGUAGE_CODE = "en"
LANGUAGES = [("en", "English"), ("sw", "Kiswahili")]
TIME_ZONE = "Africa/Nairobi"
USE_I18N = True
USE_TZ = True

# --- Static & evidence vault ------------------------------------------------------
# Caddy routes /api/* to this service, so everything we serve publicly lives under /api/.
STATIC_URL = "/api/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
MEDIA_URL = "/api/media/"
MEDIA_ROOT = BASE_DIR / "media" / "vault"  # used when STORAGE_BACKEND=filesystem (unit tests)

# MinIO (S3-compatible) write-once object vault. file_overwrite=False means an existing
# key is never replaced: a colliding name gets a new suffix instead.
STORAGE_BACKEND = os.getenv("STORAGE_BACKEND", "s3")  # requested: "s3" | "filesystem"
STORAGE_FALLBACK = env_bool("STORAGE_FALLBACK", True)
MINIO_ENDPOINT_URL = os.getenv("MINIO_ENDPOINT_URL", "http://seaweedfs:9000")
MINIO_BUCKET = os.getenv("MINIO_BUCKET", "hakitrack-vault")


def _s3_reachable(url: str, attempts: int = 2, timeout: float = 1.5) -> bool:
    """Cheap TCP probe at startup (not a credentials check)."""
    import socket
    import time
    from urllib.parse import urlparse

    u = urlparse(url)
    for i in range(attempts):
        try:
            with socket.create_connection((u.hostname, u.port or (443 if u.scheme == "https" else 80)), timeout=timeout):
                return True
        except OSError:
            if i + 1 < attempts:
                time.sleep(0.5)
    return False


# Effective backend. Falling back is loud on purpose: files written to the filesystem are NOT copied to S3
# later, and each process decides at its own startup. /api/health/ reports the active backend.
STORAGE_BACKEND_REQUESTED = STORAGE_BACKEND
if STORAGE_BACKEND == "s3" and STORAGE_FALLBACK and not _s3_reachable(MINIO_ENDPOINT_URL):
    import logging

    logging.getLogger("hakitrack.storage").warning(
        "S3 vault %s unreachable: falling back to filesystem storage at %s", MINIO_ENDPOINT_URL, MEDIA_ROOT
    )
    STORAGE_BACKEND = "filesystem"

if STORAGE_BACKEND == "s3":
    _default_storage = {
        "BACKEND": "storages.backends.s3.S3Storage",
        "OPTIONS": {
            "bucket_name": MINIO_BUCKET,
            "endpoint_url": MINIO_ENDPOINT_URL,
            "access_key": os.getenv("MINIO_ROOT_USER", "hakitrack"),
            "secret_key": os.getenv("MINIO_ROOT_PASSWORD", "hakitrack-minio-secret"),
            "region_name": "us-east-1",
            "addressing_style": "path",
            "signature_version": "s3v4",
            "file_overwrite": False,
            "default_acl": None,
            "querystring_auth": True,
        },
    }
else:
    _default_storage = {"BACKEND": "django.core.files.storage.FileSystemStorage"}

STORAGES = {
    "default": _default_storage,
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}

# --- Email (Mailpit SMTP trap) ----------------------------------------------------------
EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
EMAIL_HOST = os.getenv("EMAIL_HOST", "mailpit")
EMAIL_PORT = int(os.getenv("EMAIL_PORT", "1025"))
EMAIL_USE_TLS = False
EMAIL_USE_SSL = False
DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL", "no-reply@hakitrack.acc.go.ke")

# --- Celery / Redis -------------------------------------------------------------------------
CELERY_BROKER_URL = os.getenv("CELERY_BROKER_URL", "redis://redis:6379/0")
CELERY_RESULT_BACKEND = os.getenv("CELERY_RESULT_BACKEND", CELERY_BROKER_URL)
CELERY_TIMEZONE = "UTC"
CELERY_TASK_ALWAYS_EAGER = env_bool("CELERY_TASK_ALWAYS_EAGER", False)
CELERY_BEAT_SCHEDULE = {
    # Statutory SLA timers (FR-WF-03/04): scan NOTICE_ISSUED cases every 15 minutes.
    "scan-response-deadlines": {"task": "core.scan_response_deadlines", "schedule": 15 * 60},
}

# --- Cache (Redis; OTPs and USSD attempt counters) -------------------------------------------
if os.getenv("CACHE_BACKEND", "redis") == "locmem":
    CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
else:
    CACHES = {"default": {"BACKEND": "django.core.cache.backends.redis.RedisCache", "LOCATION": CELERY_BROKER_URL}}

# --- REST framework ------------------------------------------------------------------------
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": ["rest_framework.authentication.TokenAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_PARSER_CLASSES": [
        "rest_framework.parsers.JSONParser", "rest_framework.parsers.MultiPartParser", "rest_framework.parsers.FormParser",
    ],
    "EXCEPTION_HANDLER": "core.errors.exception_handler",
    "UNAUTHENTICATED_USER": "django.contrib.auth.models.AnonymousUser",
}

# --- HakiTrack domain settings --------------------------------------------------
HAKITRACK = {
    "MOCK_LLM": env_bool("MOCK_LLM", True),
    "ANTHROPIC_API_KEY": os.getenv("ANTHROPIC_API_KEY", ""),
    "AT_USERNAME": os.getenv("AT_USERNAME", "sandbox"),
    "AT_API_KEY": os.getenv("AT_API_KEY", ""),
    "AT_USSD_CODE": os.getenv("AT_USSD_CODE", "*384*39401#"),
    # FR: default advocate response window (administrator-configurable in SRS).
    "AI_WORKER_URL": os.getenv("AI_WORKER_URL", "http://ai-worker:8001"),
    "PUBLIC_BASE_URL": os.getenv("PUBLIC_BASE_URL", "http://localhost"),
    "AT_WEBHOOK_TOKEN": os.getenv("AT_WEBHOOK_TOKEN", ""),
    # FR-WF-03/04 defaults (editable): reminders T-7/T-2, officer escalation T+1, head of section T+7.
    "REMINDER_DAYS": (7, 2),
    "ESCALATE_OFFICER_DAYS": 1,
    "ESCALATE_HOS_DAYS": 7,
    "UPLOAD_LINK_TTL_DAYS": 14,
    "MAX_UPLOAD_BYTES": 10 * 1024 * 1024,
    "RESPONSE_WINDOW_DAYS": int(os.getenv("RESPONSE_WINDOW_DAYS", "14")),
    # Advocates Act Cap 16 s.53(6) summary reimbursement ceiling.
    "S53_6_CEILING_KES": 100_000,
}
