import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import mongomock

from pauk.settings import Settings
from pauk.storage import PreparedStore, RawStore


class StageStoreTestCase(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        self.prepared = PreparedStore(self.db, "sample")
        self.raw = RawStore(self.db, "sample")


class StageTestCase(unittest.TestCase):
    """Stages using temporary files and isolated PDF and LLM settings."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(
            patch("pauk.pipeline.stages.base.settings", Settings(
                data_dir=self.root / "data", pdf_crawler_url="",
                llm_provider="cloudru", link_relevance_provider="", cloudru_api_key="synthetic-test-key",
            ))
        )
