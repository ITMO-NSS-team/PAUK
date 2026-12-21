from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable
from contextlib import suppress
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from pydantic import ValidationError
from pymongo.database import Database
from pymongo.errors import PyMongoError

from pauk.models import Publication
from pauk.redaction import redact_url

from .atomic import atomic_write_bytes
from .prepared import REVISIONS

LegacyPdfChanged = Callable[[str, str], bool]


def pdf_inputs_key(urls: Iterable[str], doi: str | None) -> str:
    """Fingerprint the source set used to look up a record's PDF."""
    return sha256(json.dumps([sorted(set(urls)), doi]).encode()).hexdigest()


def publication_pdf_inputs(pub: Publication, *, primary_only: bool = False) -> dict[str, str]:
    keys = {version.openalex_id: pdf_inputs_key(version.pdf_urls, version.doi) for version in pub.versions}
    supplemental = {source.url for source in pub.arxiv_sources} if primary_only else set()
    keys[pub.id] = pdf_inputs_key((url for url in pub.pdf_urls if url not in supplemental), pub.doi)
    for record in pub.source_records:
        key = pdf_inputs_key(record.pdf_urls, record.doi)
        keys[record.key] = key
        if record.source == "openalex":
            keys[record.source_id] = key
    return keys


def legacy_pdf_source_check(db: Database, publication_id: str, inputs: dict[str, str]) -> LegacyPdfChanged:
    """Use publication revisions to check PDFs saved before input fingerprints."""
    history: dict[str, dict[str, str]] = {}

    def legacy_changed(key: str, fetched_at: str) -> bool:
        if fetched_at not in history:
            # The first revision after the fetch archives the inputs that preceded it.
            revision = db[REVISIONS].find_one(
                {"entity_type": "publications", "entity_id": publication_id, "replaced_at": {"$gte": fetched_at}},
                {"snapshot.full_text": 0}, sort=[("version", 1)],
            )
            history[fetched_at] = {}
            if revision is not None:
                with suppress(ValidationError):
                    snapshot = Publication.model_validate(revision.get("snapshot"))
                    history[fetched_at] = publication_pdf_inputs(snapshot, primary_only=True)
        before, current = history[fetched_at].get(key), inputs.get(key)
        return before is not None and current is not None and before != current

    return legacy_changed


class PdfCacheMismatch(ValueError):
    """The cached bytes cannot be used with the current source inputs."""


class PdfSourcesChanged(PdfCacheMismatch):
    """The cached PDF belongs to a previous source set."""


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

    @staticmethod
    def _version_prefix(record_key: str) -> str:
        return sha256(record_key.encode()).hexdigest() + "-"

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

    def _location(self, record_key: str) -> tuple[Path, str, dict]:
        pointer = self.pointers.find_one({"_id": record_key}) or {}
        filename = pointer.get("filename") or self._filename(record_key)
        if not isinstance(filename, str) or Path(filename).name != filename or "\\" in filename:
            filename = self._filename(record_key)
        path = self._bounded(self.pdf_dir / filename)
        if pointer.get("inputs_key") is not None:
            return path, record_key, pointer
        if record_key.startswith("openalex:"):
            legacy = record_key.split(":", 1)[1]
            if self.LEGACY_ID.fullmatch(legacy) and (
                filename == self._filename(legacy)
                or filename.startswith(self._version_prefix(legacy))
                or not path.is_file()
            ):
                return self._location(legacy)
        if path.is_file():
            return path, record_key, pointer
        for key in self._keys(record_key):
            key_pointer = pointer if key == record_key else (self.pointers.find_one({"_id": key}) or {})
            key_filename = key_pointer.get("filename")
            candidates: list[Path] = []
            if isinstance(key_filename, str) and Path(key_filename).name == key_filename and "\\" not in key_filename:
                candidates.append(self.pdf_dir / key_filename)
            candidates.append(self.pdf_dir / self._filename(key))
            if not self.LEGACY_ID.fullmatch(key):
                candidates.append(self.pdf_dir / "sources" / self._filename(key))
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", key):
                candidates.append(self.pdf_dir / f"{key}.pdf")
            for candidate in candidates:
                if candidate.resolve().is_relative_to(self.pdf_dir.resolve()) and candidate.is_file():
                    return candidate, key, key_pointer
        return path, record_key, pointer

    def cache_path(self, record_key: str) -> Path:
        """Return the path for the current cache pointer."""
        return self._location(record_key)[0]

    def exists(self, record_key: str) -> bool:
        try:
            return self.cache_path(record_key).is_file()
        except ValueError:
            return False

    def cache_identity(self, record_key: str) -> str:
        """Stable identity of the file a record key currently resolves to."""
        return str(self.cache_path(record_key).resolve())

    def compatible_inputs_key(self, key: str, primary: str, legacy: str) -> str:
        """Older publication caches also fingerprinted supplemental preprint URLs."""
        if primary != legacy and self.sources_changed(key, primary) and not self.sources_changed(key, legacy):
            return legacy
        return primary

    def sources_changed(self, record_key: str, inputs_key: str, *, legacy_changed: LegacyPdfChanged | None = None) -> bool:
        """Check the provenance of previously recorded evidence without rereading the file."""
        _, resolved_key, pointer = self._location(record_key)
        return self._sources_changed(resolved_key, pointer, inputs_key, legacy_changed)

    @staticmethod
    def _sources_changed(record_key: str, pointer: dict, inputs_key: str | None,
                         legacy_changed: LegacyPdfChanged | None) -> bool:
        if inputs_key is None:
            return False
        saved = pointer.get("inputs_key")
        if saved is not None:
            return saved != inputs_key
        fetched_at = pointer.get("fetched_at")
        return legacy_changed is not None and isinstance(fetched_at, str) and legacy_changed(record_key, fetched_at)

    def read(self, record_key: str, *, inputs_key: str | None = None,
             legacy_changed: LegacyPdfChanged | None = None) -> bytes:
        """Return the cached PDF, checking recorded inputs when supplied."""
        return self.read_with_source(record_key, inputs_key=inputs_key, legacy_changed=legacy_changed)[0]

    def read_with_source(self, record_key: str, *, inputs_key: str | None = None,
                         legacy_changed: LegacyPdfChanged | None = None) -> tuple[bytes, str | None]:
        """Return bytes and their recorded source only if the recorded digest agrees."""
        _, data, source = self._read_cache(record_key, inputs_key, legacy_changed)
        return data, source

    def verified_cache_path(self, record_key: str, *, inputs_key: str,
                            legacy_changed: LegacyPdfChanged | None = None) -> Path:
        """Return the path from the same cache entry validated by the reader."""
        path, _, _ = self._read_cache(record_key, inputs_key, legacy_changed)
        return path

    def _read_cache(self, record_key: str, inputs_key: str | None,
                    legacy_changed: LegacyPdfChanged | None) -> tuple[Path, bytes, str | None]:
        path, resolved_key, pointer = self._location(record_key)
        if self._sources_changed(resolved_key, pointer, inputs_key, legacy_changed):
            raise PdfSourcesChanged("PDF source inputs changed")
        versioned = pointer.get("inputs_key") is not None and "_write_id" in pointer
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            if versioned:
                raise PdfCacheMismatch("PDF cache file is missing") from None
            raise
        # A versioned filename and its digest are fixed together.
        metadata = pointer if versioned else (self.pointers.find_one({"_id": resolved_key}) or {})
        saved_inputs = metadata.get("inputs_key")
        source = metadata.get("source_url")
        if self._sources_changed(resolved_key, metadata, inputs_key, legacy_changed):
            raise PdfSourcesChanged("PDF source inputs changed")
        matches_digest = (saved_inputs or isinstance(source, str)) and metadata.get("sha256") == sha256(data).hexdigest()
        if saved_inputs and not matches_digest:
            raise PdfCacheMismatch("PDF bytes differ from the cache pointer")
        if isinstance(source, str) and matches_digest:
            return path, data, source
        return path, data, None

    def source_digest(self, publication_id: str) -> str | None:
        """Return the identity of the source URL without exposing signed query values."""
        _, _, pointer = self._location(publication_id)
        if digest := pointer.get("source_digest"):
            return digest
        source = pointer.get("source_url")
        return sha256(source.encode()).hexdigest() if isinstance(source, str) else None

    def unattributed_since(self, publication_id: str, decision_at: datetime | None, *, missing_evidence: bool) -> bool:
        """Whether a legacy cache might have been written from a reviewed URL."""
        _, _, pointer = self._location(publication_id)
        if not pointer and not self.exists(publication_id):
            return missing_evidence
        if pointer.get("source_url") or pointer.get("inputs_key"):
            return False
        fetched = pointer.get("fetched_at")
        if not fetched or not decision_at:
            return True
        try:
            fetched_at = fetched if isinstance(fetched, datetime) else datetime.fromisoformat(fetched)
            return fetched_at.replace(tzinfo=UTC) >= decision_at.replace(tzinfo=UTC)
        except (ValueError, TypeError):
            return True

    def save(
        self, record_key: str, data: bytes, *, source_url: str | None = None, inputs_key: str | None = None,
        confirm: Callable[[], None] | None = None,
    ) -> None:
        """Bind validated stage downloads to a content-specific path."""
        digest = sha256(data).hexdigest()
        filename = self._filename(record_key)
        if inputs_key is not None:
            filename = f"{self._version_prefix(record_key)}{digest}.pdf"
        path = self._bounded(self.pdf_dir / filename)
        update = {"$set": {
            "record_key": record_key,
            "filename": filename,
            "fetched_at": datetime.now(UTC).isoformat(),
            "inputs_key": inputs_key,
            "source_url": redact_url(source_url) if source_url else None,
            "source_digest": sha256(source_url.encode()).hexdigest() if source_url else None,
            "sha256": digest,
            "_write_id": uuid4().hex,
        }}
        query = {"_id": record_key}
        if inputs_key is None:
            atomic_write_bytes(path, data)
            self.pointers.update_one(query, update, upsert=True)
            return

        before = self.pointers.find_one(query, {"_write_id": True})
        atomic_write_bytes(path, data)
        if confirm is not None:
            confirm()
        query["_write_id"] = (before or {}).get("_write_id", {"$exists": False})
        result = self.pointers.update_one(query, update, upsert=before is None)
        if not (result.matched_count or result.upserted_id is not None):
            raise PyMongoError("PDF cache pointer changed during save")
