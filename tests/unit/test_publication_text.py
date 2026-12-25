import unittest
from unittest.mock import patch

import mongomock
from mongomock.gridfs import enable_gridfs_integration

from pauk.models import Publication
from pauk.storage.publication_text import TEXT_BUCKET, PublicationTextStore


class PublicationTextStoreTest(unittest.TestCase):
    def setUp(self):
        enable_gridfs_integration()
        self.db = mongomock.MongoClient()["pauk_test"]
        self.store = PublicationTextStore(self.db)
        self.publication = Publication(id="W1", title="paper")

    def test_long_text_has_a_valid_preview_and_can_be_read_in_full(self):
        text = "АБВ " * 12 + "https://github.com/lab/tool"
        with (
            patch("pauk.storage.publication_text.INLINE_TEXT_BYTES", 20),
            patch("pauk.storage.publication_text.PREVIEW_TEXT_BYTES", 3),
        ):
            self.store.save(self.publication, text)
            self.assertEqual(self.publication.full_text, "А")
            self.assertEqual(self.store.read(self.publication), text)
            ref = self.publication.full_text_ref
            self.assertIsNotNone(ref)
            self.store.save(self.publication, text)
            self.assertEqual(self.publication.full_text_ref, ref)
        self.assertEqual(self.db[f"{TEXT_BUCKET}.files"].count_documents({}), 1)
        self.store.save(self.publication, "short")
        self.assertIsNone(self.publication.full_text_ref)
        self.assertEqual(self.store.read(self.publication), "short")

    def test_storage_cap_does_not_split_a_utf8_character(self):
        with (
            patch("pauk.storage.publication_text.INLINE_TEXT_BYTES", 2),
            patch("pauk.storage.publication_text.MAX_TEXT_BYTES", 9),
            self.assertLogs("pauk.storage.publication_text", level="WARNING"),
        ):
            self.store.save(self.publication, "ДА" * 10)
        self.assertEqual(self.store.read(self.publication), "ДАДА")
