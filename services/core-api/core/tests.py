import pyotp
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.db import DatabaseError, connection, transaction
from django.test import TestCase
from django.utils import timezone

from core import fsm
from core.models import (
    Advocate, AuditLogEntry, Case, CaseState, CaseTransition, Complainant, EvidenceArtifact, LetterType,
    NoticeAndLetter, OCRAndExtraction, StaffProfile, StaffRole,
)

SECRET = "JBSWY3DPEHPK3PXP"


class FSMTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("c@acc.go.ke", "c@acc.go.ke", "pw")
        StaffProfile.objects.create(user=self.user, role=StaffRole.STATE_COUNSEL, totp_secret=SECRET)
        comp = Complainant.objects.create(full_name="Test", consent_at_utc=timezone.now())
        adv = Advocate.objects.create(lsk_adm_no="X/1", full_name="Adv")
        self.case = Case.objects.create(complainant=comp, advocate=adv, assigned_officer=self.user)
        art = EvidenceArtifact(case=self.case)
        art.file.save("a.pdf", ContentFile(b"%PDF-demo"), save=False)
        art.save()
        self.ocr = OCRAndExtraction.objects.create(artifact=art)

    def go(self, state, **kw):
        return fsm.transition(self.case, state, actor=self.user, **kw)

    def test_illegal_jump_rejected(self):
        with self.assertRaises(fsm.InvalidTransition):
            self.go("DECIDED")

    def test_registered_requires_clerk_confirmation(self):
        self.go("SUBMITTED")
        with self.assertRaises(fsm.GuardViolation) as cm:
            self.go("REGISTERED")
        self.assertEqual(cm.exception.guard_failed, "RequireClerkConfirmedGuard")
        self.ocr.clerk_confirmed = True
        self.ocr.save()
        self.go("REGISTERED")
        self.assertRegex(self.case.acc_reference, r"^ACC/\d{4}/C/00001$")

    def _to_pending(self):
        self.go("SUBMITTED")
        self.ocr.clerk_confirmed = True
        self.ocr.save()
        self.go("REGISTERED")
        self.go("PENDING_REVIEW")

    def test_notice_requires_valid_totp(self):
        self._to_pending()
        for bad in (None, "000000"):
            with self.assertRaises(fsm.GuardViolation):
                self.go("NOTICE_ISSUED", totp_code=bad)
        self.go("NOTICE_ISSUED", totp_code=pyotp.TOTP(SECRET).now())
        self.assertIsNotNone(self.case.response_due_at_utc)

    def test_decided_and_closed_require_signed_letter(self):
        self._to_pending()
        self.go("NOTICE_ISSUED", totp_code=pyotp.TOTP(SECRET).now())
        self.go("RESPONSE_RECEIVED")
        with self.assertRaises(fsm.GuardViolation) as cm:
            self.go("DECIDED")
        self.assertEqual(cm.exception.guard_failed, "RequireSignedLetterAttachedGuard")
        # Unsigned (no approver / not issued) letter still fails.
        letter = NoticeAndLetter(case=self.case, letter_type=LetterType.DECISION)
        letter.pdf_file.save("d.pdf", ContentFile(b"%PDF-x"), save=False)
        letter.save()
        with self.assertRaises(fsm.GuardViolation):
            self.go("DECIDED")
        letter.approved_by, letter.issued_at_utc = self.user, timezone.now()
        letter.save()
        self.go("DECIDED")
        self.go("CLOSED", reason="Concluded")
        # Tampering with the stored PDF invalidates the signature.
        with open(letter.pdf_file.path, "ab") as fh:
            fh.write(b"tamper")
        self.assertFalse(NoticeAndLetter.objects.get(pk=letter.pk).is_signed)

    def test_withdrawal_closes_with_reason_only(self):
        self.go("SUBMITTED")
        with self.assertRaises(fsm.GuardViolation):
            self.go("CLOSED", withdrawn=True)
        self.go("CLOSED", withdrawn=True, reason="Complainant withdrew")
        self.assertEqual(self.case.state, CaseState.CLOSED)

    def test_every_transition_logged_and_chained(self):
        self.go("SUBMITTED")
        self.assertEqual(CaseTransition.objects.filter(case=self.case).count(), 1)
        self.assertEqual(AuditLogEntry.objects.filter(action="CASE_TRANSITION").count(), 1)
        self.assertEqual(AuditLogEntry.verify_chain(), (True, None))

    def test_failed_transition_leaves_no_trace(self):
        with self.assertRaises(fsm.TransitionError):
            self.go("DECIDED")
        self.assertEqual(CaseTransition.objects.count(), 0)
        self.assertEqual(AuditLogEntry.objects.count(), 0)


class AuditLedgerTests(TestCase):
    def test_append_only_everywhere(self):
        e = AuditLogEntry.append(action="A", object_type="T", object_id="1")
        AuditLogEntry.append(action="B", object_type="T", object_id="2")
        with self.assertRaises(ValueError):
            e.save()
        with self.assertRaises(ValueError):
            e.delete()
        with self.assertRaises(ValueError):
            AuditLogEntry.objects.update(action="X")
        with self.assertRaises(ValueError):
            AuditLogEntry.objects.all().delete()
        # PostgreSQL REVOKE + triggers catch raw SQL too.
        for sql in ("UPDATE core_auditlogentry SET action='X'", "DELETE FROM core_auditlogentry",
                    "TRUNCATE core_auditlogentry"):
            with self.assertRaises(DatabaseError), transaction.atomic(), connection.cursor() as cur:
                cur.execute(sql)

    def test_chain_links(self):
        a = AuditLogEntry.append(action="A", object_type="T", object_id="1")
        b = AuditLogEntry.append(action="B", object_type="T", object_id="2")
        self.assertEqual(b.prev_hash, a.entry_hash)
        self.assertEqual(AuditLogEntry.verify_chain(), (True, None))
