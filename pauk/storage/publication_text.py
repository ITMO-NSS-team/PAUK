from __future__ import annotations

import logging
from hashlib import sha256
from typing import TYPE_CHECKING
from uuid import uuid4

from gridfs import GridFS, GridOut
from pymongo.database import Database

if TYPE_CHECKING:
    from pauk.models import Publication

logger = logging.getLogger(__name__)

TEXT_BUCKET = "publication_text"
INLINE_TEXT_BYTES = 1024 * 1024
PREVIEW_TEXT_BYTES = 64 * 1024
MAX_TEXT_BYTES = 64 * 1024 * 1024


class PublicationTextStore:
    """Keep long extracted text out of the BSON document and graph payload."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def save(self, publication: Publication, text: str) -> None:
        data = text.encode("utf-8")
        if len(data) <= INLINE_TEXT_BYTES:
            publication.full_text = text
            publication.full_text_ref = None
            return
        if len(data) > MAX_TEXT_BYTES:
            logger.warning("%s: extracted text is %d bytes; storing only the first %d bytes",
                           publication.id, len(data), MAX_TEXT_BYTES)
            data = data[:MAX_TEXT_BYTES].decode("utf-8", "ignore").encode("utf-8")

        publication.full_text_ref = self._store(data, sha256(data).hexdigest())
        publication.full_text = data[:PREVIEW_TEXT_BYTES].decode("utf-8", "ignore")

    def copy_from(self, source: Database, ref: str) -> str:
        """Stream a staged text to this database and return its local reference."""
        with GridFS(source, collection=TEXT_BUCKET).get(ref) as staged:
            return self._store(staged, staged.metadata["sha256"])

    def _store(self, data: bytes | GridOut, digest: str) -> str:
        fs = GridFS(self.db, collection=TEXT_BUCKET)
        current = fs.find_one({"metadata.sha256": digest})
        # A fresh id lets a retry upload even if a previous write left partial chunks.
        return current._id if current is not None else fs.put(
            data, _id=uuid4().hex, metadata={"sha256": digest},
        )

    def read(self, publication: Publication) -> str:
        if publication.full_text_ref is None:
            return publication.full_text or ""
        fs = GridFS(self.db, collection=TEXT_BUCKET)
        return fs.get(publication.full_text_ref).read().decode("utf-8")
