"""Standard JSON error envelope (Playbook 5.3): HTTP 422 for validation/guard failures, 403 for security."""

from __future__ import annotations

from django.utils import timezone
from rest_framework import exceptions
from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_handler

from .fsm import TransitionError
from .storage import IntegrityError, UploadRejected


def envelope(code: str, en: str, sw: str = "", *, status: int, **extra) -> Response:
    body = {
        "error_code": code, "message_en": en, "message_sw": sw or en,
        "timestamp": timezone.now().strftime("%Y-%m-%dT%H:%M:%SZ"), **extra,
    }
    return Response(body, status=status)


class DomainError(Exception):
    """Business-rule failure with a stable code."""

    def __init__(self, code: str, en: str, sw: str = "", status: int = 422):
        super().__init__(en)
        self.code, self.en, self.sw, self.status = code, en, sw, status


def exception_handler(exc, context):
    if isinstance(exc, TransitionError):
        return Response(exc.as_envelope(), status=422)
    if isinstance(exc, DomainError):
        return envelope(exc.code, exc.en, exc.sw, status=exc.status)
    if isinstance(exc, UploadRejected):
        return envelope("UPLOAD_REJECTED", exc.message_en, exc.message_sw, status=422)
    if isinstance(exc, IntegrityError):
        return envelope("EVIDENCE_INTEGRITY_FAILURE", str(exc), "Ushahidi umeshindwa uthibitisho wa uadilifu.", status=409)
    if isinstance(exc, exceptions.ValidationError):
        return envelope("VALIDATION_ERROR", "The request failed validation.", "Ombi halikupitisha uthibitisho.",
                        status=422, errors=exc.detail)
    if isinstance(exc, (exceptions.NotAuthenticated, exceptions.AuthenticationFailed)):
        return envelope("AUTHENTICATION_REQUIRED", "Authentication required.", "Uthibitisho wa utambulisho unahitajika.", status=401)
    if isinstance(exc, exceptions.PermissionDenied):
        return envelope("FORBIDDEN", str(exc.detail), "Huna ruhusa ya kufanya hili.", status=403)
    if isinstance(exc, exceptions.Throttled):
        return envelope("TOO_MANY_ATTEMPTS", "Too many attempts. Try again later.", "Majaribio mengi. Jaribu tena baadaye.", status=429)
    return drf_handler(exc, context)
