import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import mongomock

from pauk.ingest.aggregate import build_publication
from pauk.models import CodeLink, LinkOccurrence, Publication, PublicationSourceRecord, RepoLink
from pauk.storage import PdfStore, PreparedStore
from pauk.storage.pdf import pdf_inputs_key
from scripts.export_link_labels import export_links, export_papers


class ExportLinkLabelsTest(unittest.TestCase):
    def setUp(self):
        self.store = PreparedStore(mongomock.MongoClient()["pauk_test"], "sample")

    def test_links_export_contains_every_context_seen_by_the_model(self):
        self.store.write_models("publications", [Publication(id="W1", title="Paper")])
        self.store.write_models("repo_links", [RepoLink(
            publication_id="W1",
            links=[CodeLink(
                url="https://github.com/org/repo",
                availability="failed",
                occurrences=[
                    LinkOccurrence(context="Abstract context", source="abstract"),
                    LinkOccurrence(
                        context="Body citation",
                        page_number=4,
                        source="citation",
                        reference_label="9",
                    ),
                ],
            )],
        )])

        [row] = export_links(self.store, limit=None, seed=42)

        self.assertIn("Abstract context", row["model_context"])
        self.assertIn("Body citation", row["model_context"])
        self.assertEqual(row["model_page"], "abstract, 4")
        self.assertEqual(row["full_context"], row["model_context"])
        self.assertEqual(row["resolved_on_github"], "failed")

    def test_papers_export_tracks_the_legacy_and_current_cache_paths(self):
        url = "https://example.test/paper.pdf"
        self.store.write_models("publications", [Publication(
            id="W1",
            title="Paper",
            full_text="text",
            pdf_urls=[url],
        )])
        with tempfile.TemporaryDirectory() as folder:
            pdf_dir = Path(folder)
            local_pdf = pdf_dir / "W1.pdf"
            local_pdf.write_bytes(b"pdf")
            with patch(
                "scripts.export_link_labels.settings",
                SimpleNamespace(pdf_dir=pdf_dir),
            ):
                [row] = export_papers(self.store, limit=None, seed=42, show_extracted=False)
                self.assertEqual(row["local_pdf"], str(local_pdf))

                cache = PdfStore(self.store.db, pdf_dir)
                cache.save("W1", b"current PDF", inputs_key=pdf_inputs_key([url], None))
                [row] = export_papers(self.store, limit=None, seed=42, show_extracted=False)
                self.assertEqual(row["local_pdf"], str(cache.cache_path("W1")))
                self.assertEqual(Path(row["local_pdf"]).read_bytes(), b"current PDF")

    def test_papers_export_skips_stale_or_corrupt_pdfs(self):
        current = PublicationSourceRecord(source="openalex", source_id="W1", title="Paper",
                                          pdf_urls=["https://example.test/current.pdf"])
        self.store.write_models("publications", [build_publication("W1", [current])])
        with tempfile.TemporaryDirectory() as folder:
            pdf_dir = Path(folder)
            cache = PdfStore(self.store.db, pdf_dir)
            cache.save(current.key, b"old PDF", inputs_key=pdf_inputs_key(["https://example.test/old.pdf"], None))

            with patch("scripts.export_link_labels.settings", SimpleNamespace(pdf_dir=pdf_dir)):
                [row] = export_papers(self.store, limit=None, seed=42, show_extracted=False)
                self.assertEqual(row["local_pdf"], "")

                cache.save(current.key, b"current PDF", inputs_key=pdf_inputs_key(current.pdf_urls, current.doi))
                current_path = cache.cache_path(current.key)
                [row] = export_papers(self.store, limit=None, seed=42, show_extracted=False)
                self.assertEqual(row["local_pdf"], str(current_path))

                current_path.write_bytes(b"corrupt PDF")
                [row] = export_papers(self.store, limit=None, seed=42, show_extracted=False)
                self.assertEqual(row["local_pdf"], "")

    def test_papers_export_uses_revisions_to_skip_an_old_legacy_pdf(self):
        publication = Publication(id="W1", title="Paper", pdf_urls=["https://example.test/old.pdf"])
        self.store.write_models("publications", [publication])
        with tempfile.TemporaryDirectory() as folder:
            pdf_dir = Path(folder)
            cache = PdfStore(self.store.db, pdf_dir)
            cache.save(publication.id, b"legacy PDF")
            publication.pdf_urls = ["https://example.test/current.pdf"]
            self.store.write_models("publications", [publication])

            with patch("scripts.export_link_labels.settings", SimpleNamespace(pdf_dir=pdf_dir)):
                [row] = export_papers(self.store, limit=None, seed=42, show_extracted=False)

        self.assertEqual(row["local_pdf"], "")


if __name__ == "__main__":
    unittest.main()
