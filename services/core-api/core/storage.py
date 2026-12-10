"""
Evidence vault on MinIO (S3 API via django-storages/boto3).

  * ingest_exhibit(): streams the upload through SHA-256 in 64 KiB chunks (constant memory),
    issues the next EV-nnn number under a row lock, writes once (file_overwrite=False) and
    logs an AuditLogEntry.
  * open_verified(): re-hashes the stored object before serving it (FR-EVD-06). A mismatch is
    audited and raises IntegrityError; the bytes are never served.
"""

from __future__ import annotations

import hashlib
import mimetypes
from typing import Iterator

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.text import get_valid_filename

from .models import ArtifactType, AuditLogEntry, Case, EvidenceArtifact, PartyTag, sha256_of_filefield  # noqa: F401

CHUNK = 64 * 1024
ALLOWED_MIME = {"application/pdf", "image/png", "image/jpeg"}
_MAGIC = ((b"%PDF-", "application/pdf"), (b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"))


class UploadRejected(Exception):
    def __init__(self, message_en: str, message_sw: str):
        super().__init__(message_en)
        self.message_en, self.message_sw = message_en, message_sw


class IntegrityError(Exception):
    """Stored object no longer matches its recorded SHA-256 (FR-EVD-06)."""


def sniff_mime(head: bytes) -> str | None:
    return next((mime for magic, mime in _MAGIC if head.startswith(magic)), None)


def stream_sha256(uploaded) -> tuple[str, int, bytes]:
    """One streaming pass: (hex digest, size, first 16 bytes)."""
    digest, size, head = hashlib.sha256(), 0, b""
    uploaded.seek(0)
    for chunk in uploaded.chunks(CHUNK):
        if not head:
            head = bytes(chunk[:16])
        digest.update(chunk)
        size += len(chunk)
    uploaded.seek(0)
    return digest.hexdigest(), size, head


def ingest_exhibit(case: Case, uploaded, *, party_tag: str = PartyTag.COMPLAINANT,
                   artifact_type: str = ArtifactType.OTHER, actor=None, description: str = "") -> EvidenceArtifact:
    sha, size, head = stream_sha256(uploaded)
    if size == 0:
        raise UploadRejected("The file is empty.", "Faili ni tupu.")
    if size > settings.HAKITRACK["MAX_UPLOAD_BYTES"]:
        raise UploadRejected("The file is larger than 10 MB.", "Faili ni kubwa kuliko MB 10.")
    mime = sniff_mime(head)  # trust the bytes, not the client-supplied Content-Type
    if mime not in ALLOWED_MIME:
        raise UploadRejected("Only PDF, PNG or JPEG files are accepted.", "Faili za PDF, PNG au JPEG pekee ndizo zinazokubaliwa.")
    if artifact_type not in ArtifactType.values:
        artifact_type = ArtifactType.OTHER

    with transaction.atomic():
        Case.objects.select_for_update().get(pk=case.pk)  # serialise exhibit numbering per case
        artifact = EvidenceArtifact(
            case=case, party_tag=party_tag, artifact_type=artifact_type, description=description[:200],
            mime_type=mime, size_bytes=size, sha256_hash=sha, uploaded_at_utc=timezone.now(),
            original_filename=get_valid_filename(uploaded.name or "upload")[:255],
        )
        artifact.exhibit_no = EvidenceArtifact.next_exhibit_no(case)
        artifact.file.save(get_valid_filename(uploaded.name or "upload"), uploaded, save=False)
        artifact.save()
        AuditLogEntry.append(
            action="EVIDENCE_INGESTED", obj=artifact, actor=actor, after_hash=sha,
            details={"case": str(case.pk), "exhibit_no": artifact.exhibit_no, "size": size, "mime": mime,
                     "party": party_tag, "object_key": artifact.file.name},
        )
    return artifact


def open_verified(artifact: EvidenceArtifact, *, actor=None) -> Iterator[bytes]:
    """Verify the stored bytes against the recorded hash, audit the view, then stream."""
    digest = hashlib.sha256()
    artifact.file.open("rb")
    try:
        for chunk in artifact.file.chunks(CHUNK):
            digest.update(chunk)
    finally:
        artifact.file.close()
    if digest.hexdigest() != artifact.sha256_hash:
        AuditLogEntry.append(
            action="EVIDENCE_INTEGRITY_FAILURE", obj=artifact, actor=actor, before_hash=artifact.sha256_hash,
            after_hash=digest.hexdigest(), details={"case": str(artifact.case_id), "exhibit_no": artifact.exhibit_no},
        )
        raise IntegrityError(f"{artifact.exhibit_no} failed SHA-256 re-verification")
    AuditLogEntry.append(
        action="EVIDENCE_VIEWED", obj=artifact, actor=actor, after_hash=artifact.sha256_hash,
        details={"case": str(artifact.case_id), "exhibit_no": artifact.exhibit_no},
    )
    artifact.file.open("rb")
    try:
        yield from artifact.file.chunks(CHUNK)
    finally:
        artifact.file.close()


def guess_download_type(artifact: EvidenceArtifact) -> str:
    return artifact.mime_type or mimetypes.guess_type(artifact.original_filename)[0] or "application/octet-stream"
