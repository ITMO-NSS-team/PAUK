from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path

from pymongo.database import Database

from pauk.redaction import redact_url

from .atomic import atomic_write_bytes


class PdfStore:
    """PDF bytes on local disk (`pdf_dir`), keyed by publication id.

    Mongo holds the fetch time and source identity for each file.
    """

    def __init__(self, db: Database, pdf_dir: Path) -> None:
        self.pointers = db.pdfs
        self.pdf_dir = pdf_dir

    def _path(self, publication_id: str) -> Path:
        return self.pdf_dir / f"{publication_id}.pdf"

    def exists(self, publication_id: str) -> bool:
        return self._path(publication_id).exists()

    def read(self, publication_id: str) -> bytes:
        """Bytes for an id already known to exist (see `exists`)."""
        return self._path(publication_id).read_bytes()

    def source_digest(self, publication_id: str) -> str | None:
        """Return the identity of the source URL without exposing signed query values."""
        pointer = self.pointers.find_one({"_id": publication_id}, {"source_digest": 1})
        return pointer.get("source_digest") if pointer else None

    def unattributed_since(self, publication_id: str, decision_at: datetime | None, *, missing_evidence: bool) -> bool:
        """Whether a legacy cache might have been written from a reviewed URL."""
        pointer = self.pointers.find_one({"_id": publication_id}) or {}
        if not pointer and not self.exists(publication_id):
            return missing_evidence
        if pointer.get("source_url"):
            return False
        fetched = pointer.get("fetched_at")
        if not fetched or not decision_at:
            return True
        try:
            fetched_at = fetched if isinstance(fetched, datetime) else datetime.fromisoformat(fetched)
            return fetched_at.replace(tzinfo=UTC) >= decision_at.replace(tzinfo=UTC)
        except (ValueError, TypeError):
            return True

    def save(self, publication_id: str, data: bytes, *, source_url: str | None = None) -> None:
        """Write the PDF atomically, then record the pointer.

        The order matters: if the process dies between the two steps, the next
        run sees a file without a pointer and re-saves it, instead of a pointer
        promising a file that was never written.
        """
        atomic_write_bytes(self._path(publication_id), data)
        self.pointers.update_one(
            {"_id": publication_id},
            {"$set": {"fetched_at": datetime.now(UTC).isoformat(),
                      "source_digest": hashlib.sha256(source_url.encode()).hexdigest() if source_url else None,
                      "source_url": redact_url(source_url) if source_url else None}},
            upsert=True,
        )
