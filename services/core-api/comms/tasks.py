import httpx
from celery import shared_task

from . import sms


@shared_task(bind=True, autoretry_for=(httpx.HTTPError,), retry_backoff=30, retry_backoff_max=600, max_retries=3)
def send_sms_task(self, log_id: int):
    """Exponential back-off, 3 retries (SRS Table 26). Persistent failure leaves status FAILED for the registry."""
    from core.models import NotificationLog

    NotificationLog.objects.filter(pk=log_id).update(retry_count=self.request.retries)
    try:
        sms.deliver(log_id)
    except httpx.HTTPError:
        if self.request.retries >= self.max_retries:
            NotificationLog.objects.filter(pk=log_id).update(status=NotificationLog.Status.FAILED)
        raise
