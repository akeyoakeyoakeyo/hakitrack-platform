from django.urls import path

from . import views

urlpatterns = [
    path("webhooks/africastalking/dlr/", views.dlr_webhook),
    path("ussd/session/", views.ussd_session),
]
