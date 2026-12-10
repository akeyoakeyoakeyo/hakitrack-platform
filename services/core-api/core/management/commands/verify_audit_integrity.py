from django.core.management.base import BaseCommand, CommandError

from core.models import AuditLogEntry


class Command(BaseCommand):
    help = "Walk the SHA-256 audit hash chain and report the first broken link, if any."

    def handle(self, *args, **options):
        ok, bad_seq = AuditLogEntry.verify_chain()
        if not ok:
            raise CommandError(f"Audit chain BROKEN at seq_id={bad_seq}")
        self.stdout.write(self.style.SUCCESS(f"Audit chain intact ({AuditLogEntry.objects.count()} entries)."))
