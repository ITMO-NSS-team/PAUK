from __future__ import annotations

import re
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

from pymongo.database import Database

from .atomic import atomic_write_bytes


class PdfStore:
    """PDF bytes keyed by durable source identities, with bounded legacy readers.

    Mongo stores filename pointers and optional digest-bound source provenance.
    Flat work-id files and URL-keyed source caches remain readable in place.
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

    def _keys(self, record_key: str) -> list[str]:
        keys = [record_key]
        if self.LEGACY_ID.fullmatch(record_key):
            keys.append(f"openalex:{record_key}")
        if record_key.startswith("pub_"):
            publication = self.publications.find_one(
                {"id": record_key}, {"openalex_url": 1, "source_keys": 1, "source_records.key": 1},
            ) or {}
            if openalex_url := publication.get("openalex_url"):
                keys.append(f"openalex:{openalex_url.rstrip('/').rsplit('/', 1)[-1]}")
            keys.extend(publication.get("source_keys") or [])
            keys.extend(record["key"] for record in publication.get("source_records") or [] if record.get("key"))
        keys.extend(
            key.split(":", 1)[1] for key in list(keys)
            if key.startswith("openalex:") and self.LEGACY_ID.fullmatch(key.split(":", 1)[1])
        )
        return list(dict.fromkeys(keys))

    def _bounded(self, path: Path) -> Path:
        if not path.resolve().is_relative_to(self.pdf_dir.resolve()):
            raise ValueError("PDF cache path escapes its directory")
        return path

    def _path(self, record_key: str) -> Path:
        candidates = []
        for key in self._keys(record_key):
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
        return existing if existing is not None else self._bounded(self.pdf_dir / self._filename(record_key))

    def _source_path(self, source_url: str) -> Path:
        """Keep URL-keyed PDFs outside the source-record key namespace."""
        return self._bounded(self.pdf_dir / "sources" / f"{sha256(source_url.encode()).hexdigest()}.pdf")

    def read_source(self, source_url: str) -> bytes:
        """Read a source cache, accepting the transition-era root URL hash too."""
        path = self._source_path(source_url)
        return path.read_bytes() if path.is_file() else self.read(source_url)

    def save_source(self, source_url: str, data: bytes) -> None:
        """Cache validated PDF bytes without creating a record pointer."""
        atomic_write_bytes(self._source_path(source_url), data)

    def exists(self, record_key: str) -> bool:
        try:
            return self._path(record_key).is_file()
        except ValueError:
            return False

    def cache_identity(self, record_key: str) -> str:
        """Stable identity of the file currently reached through either key."""
        return str(self._path(record_key).resolve())

    def read(self, record_key: str) -> bytes:
        """Bytes for a key already known to exist (see `exists`)."""
        return self._path(record_key).read_bytes()

    def _pointer(self, record_key: str) -> dict:
        """Find provenance for the actual resolved file, not just an alias's name."""
        actual = self._path(record_key).resolve()
        for key in self._keys(record_key):
            pointer = self.pointers.find_one({"_id": key})
            if pointer is None:
                continue
            filename = pointer.get("filename") or self._filename(key)
            if not isinstance(filename, str) or Path(filename).name != filename or "\\" in filename:
                continue
            path = self.pdf_dir / filename
            if path.resolve() == actual:
                return pointer
        return {}

    def read_with_source(self, record_key: str) -> tuple[bytes, str | None]:
        """Return recorded source provenance only when its byte digest agrees."""
        metadata = self._pointer(record_key)
        data = self.read(record_key)
        source = metadata.get("source_url")
        if isinstance(source, str) and metadata.get("sha256") == sha256(data).hexdigest():
            return data, source
        return data, None

    def save(self, record_key: str, data: bytes, *, source_url: str | None = None) -> None:
        """Write bytes atomically before recording the pointer and provenance digest."""
        filename = self._filename(record_key)
        atomic_write_bytes(self._bounded(self.pdf_dir / filename), data)
        self.pointers.update_one(
            {"_id": record_key},
            {"$set": {
                "record_key": record_key,
                "filename": filename,
                "fetched_at": datetime.now(UTC).isoformat(),
                "source_url": source_url,
                "sha256": sha256(data).hexdigest(),
            }},
            upsert=True,
        )
