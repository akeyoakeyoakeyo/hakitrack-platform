"""HakiTrack core-api URL configuration. Caddy forwards /api/* here without stripping the prefix."""

from django.conf import settings
from django.contrib import admin
from django.http import JsonResponse
from django.urls import path


def health(request):
    from django.db import connection

    with connection.cursor() as cur:
        cur.execute("SELECT 1")
    return JsonResponse({"service": "core-api", "status": "ok"})


urlpatterns = [
    path("api/health/", health),
    path("api/admin/", admin.site.urls),
]
