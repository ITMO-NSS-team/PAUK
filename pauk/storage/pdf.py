from __future__ import annotations

import re
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

from pymongo.database import Database

from .atomic import atomic_write_bytes


class PdfStore:
    """PDF bytes on disk, accepting publication ids and durable source keys.

    Old flat W-id files and source-key hashes/pointers remain readable without
    moving bytes. Arbitrary source keys are hashed rather than used as paths.
    """

    LEGACY_ID = re.compile(r"^[WA][A-Za-z0-9._-]*$")

    def __init__(self, db: Database, pdf_dir: Path) -> None:
        self.pointers = db.pdfs
        self.publications = db.publications
        self.pdf_dir = pdf_dir

    def _filename(self, record_key: str) -> str:
        if self.LEGACY_ID.fullmatch(record_key):
            return f"{record_key}.pdf"
        return f"{sha256(record_key.encode('utf-8')).hexdigest()}.pdf"

    def _path(self, publication_id: str) -> Path:
        keys = [publication_id]
        if self.LEGACY_ID.fullmatch(publication_id):
            keys.append(f"openalex:{publication_id}")
        elif publication_id.startswith("openalex:"):
            legacy = publication_id.split(":", 1)[1]
            if self.LEGACY_ID.fullmatch(legacy):
                keys.append(legacy)
        if publication_id.startswith("pub_"):
            publication = (
                self.publications.find_one(
                    {"id": publication_id},
                    {
                        "openalex_url": 1,
                        "source_keys": 1,
                        "source_records.key": 1,
                    },
                )
                or {}
            )
            if openalex_url := publication.get("openalex_url"):
                keys.append(f"openalex:{openalex_url.rstrip('/').rsplit('/', 1)[-1]}")
            keys.extend(publication.get("source_keys") or [])
            keys.extend(record["key"] for record in publication.get("source_records") or [] if record.get("key"))
        keys.extend(
            key.split(":", 1)[1]
            for key in list(keys)
            if key.startswith("openalex:") and self.LEGACY_ID.fullmatch(key.split(":", 1)[1])
        )
        candidates = []
        for key in dict.fromkeys(keys):
            pointer = self.pointers.find_one({"_id": key}, {"filename": 1})
            filename = (pointer or {}).get("filename")
            if isinstance(filename, str) and Path(filename).name == filename and "\\" not in filename:
                candidates.append(self.pdf_dir / filename)
            candidates.append(self.pdf_dir / self._filename(key))
            if not self.LEGACY_ID.fullmatch(key):
                candidates.append(self.pdf_dir / "sources" / self._filename(key))
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", key):
                candidates.append(self.pdf_dir / f"{key}.pdf")
        safe = [path for path in candidates if path.resolve().is_relative_to(self.pdf_dir.resolve())]
        existing = next((path for path in safe if path.is_file()), None)
        if existing is not None:
            return existing
        fallback = self.pdf_dir / self._filename(publication_id)
        if not fallback.resolve().is_relative_to(self.pdf_dir.resolve()):
            raise ValueError("PDF cache path escapes its directory")
        return fallback

    def cache_identity(self, publication_id: str) -> str:
        """Stable identity of the file currently reached through either key."""
        return str(self._path(publication_id).resolve())

    def exists(self, publication_id: str) -> bool:
        try:
            return self._path(publication_id).is_file()
        except ValueError:
            return False

    def read(self, publication_id: str) -> bytes:
        """Bytes for an id already known to exist (see `exists`)."""
        return self._path(publication_id).read_bytes()

    def save(self, publication_id: str, data: bytes) -> None:
        """Write the PDF atomically, then record the pointer.

        The order matters: if the process dies between the two steps, the next
        run sees a file without a pointer and re-saves it, instead of a pointer
        promising a file that was never written.
        """
        filename = self._filename(publication_id)
        atomic_write_bytes(self.pdf_dir / filename, data)
        self.pointers.update_one(
            {"_id": publication_id},
            {
                "$set": {
                    "record_key": publication_id,
                    "filename": filename,
                    "fetched_at": datetime.now(UTC).isoformat(),
                }
            },
            upsert=True,
        )
