"""HakiTrack core-api URLs. Caddy forwards /api/* (and /notifications/*) here without stripping the prefix."""

from django.contrib import admin
from django.db import connection
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import include, path

from core import views as v


def health(request):
    with connection.cursor() as cur:
        cur.execute("SELECT 1")
    from django.conf import settings

    return JsonResponse({"service": "core-api", "status": "ok", "storage": settings.STORAGE_BACKEND,
                         "storage_degraded": settings.STORAGE_BACKEND != settings.STORAGE_BACKEND_REQUESTED})


api = [
    path("health/", health),
    path("admin/", admin.site.urls),
    path("auth/login/", v.LoginView.as_view()),
    path("auth/me/", v.MeView.as_view()),
    # SC-01 / SC-02 intake
    path("intake/submit/", v.IntakeSubmitView.as_view()),
    path("intake/upload-missing/<str:token>/", v.UploadMissingView.as_view()),
    # SC-03 tracking
    path("tracking/otp/", v.TrackingOTPView.as_view()),
    path("tracking/lookup/", v.TrackingLookupView.as_view()),
    # SC-05 verify
    path("verify/letter/<uuid:id>/", v.VerifyLetterView.as_view()),
    path("verify/code/<str:code>/", v.VerifyCodeView.as_view()),
    # SC-06 / SC-07 clerk
    path("desk/clerk/queue/", v.ClerkQueueView.as_view()),
    path("desk/clerk/case/<uuid:id>/", v.ClerkCaseView.as_view()),
    path("desk/clerk/verify/<uuid:id>/", v.ClerkVerifyView.as_view()),
    path("desk/clerk/request-docs/<uuid:id>/", v.ClerkRequestDocsView.as_view()),
    # SC-08..SC-12 counsel
    path("desk/counsel/queue/", v.CounselQueueView.as_view()),
    path("desk/counsel/case/<uuid:id>/", v.CounselCaseView.as_view()),
    path("desk/counsel/accept/<uuid:id>/", v.CounselAcceptView.as_view()),
    path("desk/counsel/override/<uuid:id>/", v.CounselOverrideView.as_view()),
    path("desk/counsel/approve-notice/<uuid:id>/", v.CounselApproveNoticeView.as_view()),
    path("desk/counsel/advance/<uuid:id>/", v.CounselAdvanceView.as_view()),
    path("desk/counsel/decision/<uuid:id>/", v.CounselDecisionView.as_view()),
    path("desk/counsel/extension/<uuid:id>/", v.CounselExtensionView.as_view()),
    path("desk/counsel/letters/<uuid:id>/", v.CounselLetterView.as_view()),
    path("letters/<uuid:id>/pdf/", v.LetterPDFView.as_view()),
    path("evidence/<uuid:id>/download/", v.EvidenceDownloadView.as_view()),
    # SC-13 advocate
    path("advocate/portal/<str:token>/", v.AdvocatePortalView.as_view()),
    path("advocate/respond/<str:token>/", v.AdvocateRespondView.as_view()),
    path("advocate/extend/<str:token>/", v.AdvocateExtendView.as_view()),
    # SC-14 / SC-16
    path("analytics/gap-metrics/", v.GapMetricsView.as_view()),
    path("audit/verify-chain/", v.VerifyChainView.as_view()),
    path("notifications/", include("comms.urls")),
]

urlpatterns = [
    path("", lambda request: redirect("/api/health/")),  # `/` never 404s when core-api is hit directly
    path("api/", include(api)),
    # Africa's Talking posts to these exact public paths (Caddy routes /notifications/* to core-api).
    path("notifications/", include("comms.urls")),
]
