import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import mongomock
from mongomock.gridfs import enable_gridfs_integration

from pauk.ingest.aggregate import build_publication
from pauk.models import (
    CodeLink,
    LinkOccurrence,
    Publication,
    PublicationSourceRecord,
    RepoLink,
)
from pauk.pipeline.stages.code_links import CodeLinksStage
from pauk.pipeline.stages.dedup import _merge_code_link
from pauk.settings import Settings
from pauk.sources.base import HttpRequestError
from pauk.storage import PdfStore, PreparedStore, RawStore
from pauk.storage.pdf import pdf_inputs_key
from pauk.storage.publication_text import PublicationTextStore
from tests.unit.test_code_links_pdf import _make_pdf_bytes


class CodeLinksVersionsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.config = Settings(data_dir=Path(temporary.name), pdf_crawler_url="")
        self.config.pdf_dir.mkdir()
        self.db = mongomock.MongoClient().pauk_test
        self.prepared = PreparedStore(self.db, "sample")

    def run_stage(self):
        with patch("pauk.pipeline.stages.code_links.HttpClient") as http:
            CodeLinksStage(self.prepared, RawStore(self.db, "sample"), self.config, force=True).run()
            http.return_value.get_bytes.assert_not_called()
        return next(self.prepared.read_models("repo_links", RepoLink))

    def test_forced_extraction_preserves_only_retained_repository_identities(self):
        self.prepared.upsert_models("publications", [Publication(id="W1", title="Paper")])
        pdf = self.config.pdf_dir / "W1.pdf"
        old_url = "https://github.com/org/old"
        retained_url = "https://github.com/org/retained"
        new_url = "https://github.com/org/new"
        legacy_url = "https://github.com/org/legacy"
        pdf.write_bytes(_make_pdf_bytes(f"Code: {old_url}\nCode: {retained_url}\nCode: {legacy_url}"))
        row = self.run_stage()
        for link in row.links:
            if link.url == legacy_url:
                link.availability = "available"
            else:
                link.bind_repository(1 if link.url == retained_url else 2)
        self.prepared.upsert_models("repo_links", [row])

        pdf.write_bytes(_make_pdf_bytes(f"Code: {new_url}\nCode: {retained_url}\nCode: {legacy_url}"))
        for _ in range(2):
            result = self.run_stage()
            self.assertEqual({link.url: link.repository_github_id for link in result.links},
                             {retained_url: 1, new_url: None, legacy_url: None})
            self.assertEqual({link.url for link in result.links if link.needs_repository_history}, {legacy_url})

    def test_cached_merged_version_is_read_without_pdf_urls_and_keeps_its_page_numbers(self):
        self.prepared.write_models("publications", [Publication(
            id="W1", title="paper", merged_ids=["W2"], versions=[{"openalex_id": "W2"}],
        )])
        (self.config.pdf_dir / "W1.pdf").write_bytes(_make_pdf_bytes("Short version without code."))
        (self.config.pdf_dir / "W2.pdf").write_bytes(_make_pdf_bytes("Our code: https://github.com/org/repo"))
        [link] = self.run_stage().links
        self.assertEqual([(o.pdf_id, o.page_number) for o in link.occurrences], [("W2", 1)])
        publication = next(self.prepared.read_models("publications", Publication))
        self.assertIn("Short version", publication.full_text)
        self.assertIn("Our code", publication.full_text)
        self.assertEqual(publication.processing["code_links"].status, "completed")

    def test_only_cached_version_can_supply_the_publication_pdf(self):
        self.prepared.write_models("publications", [Publication(id="W1", title="paper", versions=[{"openalex_id": "W2"}])])
        (self.config.pdf_dir / "W2.pdf").write_bytes(_make_pdf_bytes("https://github.com/org/repo"))
        [link] = self.run_stage().links
        self.assertEqual(link.occurrences[0].pdf_id, "W2")
        self.assertFalse((self.config.pdf_dir / "W1.pdf").exists())

    def test_cached_version_avoids_downloading_a_missing_main_pdf(self):
        self.prepared.write_models("publications", [Publication(
            id="W1", title="paper", pdf_urls=["https://example.org/main.pdf"], merged_ids=["W2"],
        )])
        (self.config.pdf_dir / "W2.pdf").write_bytes(_make_pdf_bytes("https://github.com/org/repo"))
        [link] = self.run_stage().links
        self.assertEqual(link.occurrences[0].pdf_id, "W2")
        publication = next(self.prepared.read_models("publications", Publication))
        self.assertEqual(publication.processing["code_links"].status, "completed")

    def test_broken_version_cache_does_not_block_recovery_from_primary_sources(self):
        self.prepared.write_models("publications", [Publication(
            id="W1", title="paper", pdf_urls=["https://example.org/main.pdf"], merged_ids=["W2"],
        )])
        (self.config.pdf_dir / "W2.pdf").write_bytes(b"broken pdf")
        with patch("pauk.pipeline.stages.code_links.HttpClient") as http:
            http.return_value.get_bytes.return_value = _make_pdf_bytes("https://github.com/org/recovered")
            CodeLinksStage(self.prepared, RawStore(self.db, "sample"), self.config).run()
            http.return_value.get_bytes.assert_called_once()
            self.assertEqual(http.return_value.get_bytes.call_args.args, ("https://example.org/main.pdf",))
        [link] = next(self.prepared.read_models("repo_links", RepoLink)).links
        self.assertEqual(link.url, "https://github.com/org/recovered")
        self.assertEqual(link.occurrences[0].pdf_id, "W1")
        publication = next(self.prepared.read_models("publications", Publication))
        self.assertEqual(publication.processing["code_links"].status, "failed")

    def test_unavailable_article_record_falls_back_to_preprint_record_key(self):
        self.prepared.write_models("publications", [Publication(
            id="pub_1",
            title="paper",
            schema_version=2,
            source_records=[
                PublicationSourceRecord(
                    key="catalog:article",
                    source="catalog",
                    source_id="article",
                    title="paper",
                    type="article",
                    doi="10.1/article",
                ),
                PublicationSourceRecord(
                    key="archive:preprint",
                    source="archive",
                    source_id="preprint",
                    title="paper",
                    type="preprint",
                    pdf_urls=["https://example.org/preprint.pdf"],
                ),
            ],
        )])
        with patch("pauk.pipeline.stages.code_links.HttpClient") as http:
            http.return_value.get_bytes.return_value = _make_pdf_bytes(
                "https://github.com/org/preprint-code"
            )
            CodeLinksStage(
                self.prepared, RawStore(self.db, "sample"), self.config,
            ).run()
            http.return_value.get_bytes.assert_called_once()
            self.assertEqual(http.return_value.get_bytes.call_args.args, ("https://example.org/preprint.pdf",))
        [link] = next(self.prepared.read_models("repo_links", RepoLink)).links
        self.assertEqual(link.occurrences[0].pdf_id, "archive:preprint")
        store = PdfStore(self.db, self.config.pdf_dir)
        self.assertTrue(store.exists("archive:preprint"))
        self.assertFalse(store.exists("pub_1"))

    def test_alternate_pdf_completes_after_corrupt_primary_cache_and_refused_download(self):
        primary = "https://example.org/article.pdf"
        fallback = "https://example.org/preprint.pdf"
        self.prepared.upsert_models("publications", [Publication(
            id="pub_1", title="Paper", schema_version=2, source_records=[
                {"source": "catalog", "source_id": "article", "pdf_urls": [primary]},
                {"source": "archive", "source_id": "preprint", "pdf_urls": [fallback]},
            ],
        )])
        PdfStore(self.db, self.config.pdf_dir).save("catalog:article", b"corrupt")
        with patch("pauk.pipeline.stages.code_links.HttpClient") as http:
            http.return_value.get_bytes.side_effect = [
                HttpRequestError("GET", primary, status_code=403), _make_pdf_bytes("https://github.com/org/repo"),
            ]
            stage = CodeLinksStage(self.prepared, RawStore(self.db, "sample"), self.config)
            self.assertEqual(stage.run()["publications"], 1)
            self.assertEqual(stage.run()["publications"], 0)
            self.assertEqual([call.args for call in http.return_value.get_bytes.call_args_list], [(primary,), (fallback,)])
        [pub] = self.prepared.read_models("publications", Publication)
        self.assertEqual(pub.processing["code_links"].status, "completed")

    def test_secondary_record_doi_remains_a_crawler_candidate_with_its_own_identity(self):
        self.config = Settings(data_dir=self.config.data_dir, pdf_crawler_url="http://crawler/api")
        self.prepared.write_models("publications", [Publication(
            id="pub_1", title="paper", schema_version=2,
            source_records=[
                PublicationSourceRecord(source="catalog", source_id="article", doi="10.1/article"),
                PublicationSourceRecord(source="archive", source_id="preprint", doi="10.1/preprint"),
            ],
        )])

        def download(url, **kwargs):
            if url.endswith("/health"):
                return b"ok"
            doi = parse_qs(urlsplit(url).query)["url"][0]
            if doi == "10.1/article":
                raise RuntimeError("primary PDF unavailable")
            self.assertEqual(doi, "10.1/preprint")
            return _make_pdf_bytes("https://github.com/org/preprint-code")

        with patch("pauk.pipeline.stages.code_links.HttpClient") as http:
            http.return_value.get_bytes.side_effect = download
            CodeLinksStage(self.prepared, RawStore(self.db, "sample"), self.config).run()
        [link] = next(self.prepared.read_models("repo_links", RepoLink)).links
        self.assertEqual(link.occurrences[0].pdf_id, "archive:preprint")
        self.assertIsNone(self.db.pdfs.find_one({"_id": "catalog:article"}))
        self.assertIsNotNone(self.db.pdfs.find_one({"_id": "archive:preprint"}))

    def test_partial_failure_preserves_failed_version_not_replaced_main_evidence(self):
        for missing in (False, True):
            with self.subTest(missing=missing):
                self.prepared.write_models("publications", [Publication(
                    id="W1", title="paper", merged_ids=["W2"], full_text="Previously complete text",
                )])
                self.prepared.write_models("repo_links", [RepoLink(publication_id="W1", links=[
                    CodeLink(url="https://github.com/org/old-main", occurrences=[LinkOccurrence(pdf_id="W1", page_number=1)]),
                    CodeLink(url="https://github.com/org/version", occurrences=[LinkOccurrence(pdf_id="W2", page_number=1)]),
                ])])
                (self.config.pdf_dir / "W1.pdf").write_bytes(_make_pdf_bytes("https://github.com/org/current"))
                alias = self.config.pdf_dir / "W2.pdf"
                if not missing:
                    alias.write_bytes(b"broken pdf")
                elif alias.exists():
                    alias.unlink()
                row = self.run_stage()
                self.assertEqual({link.url for link in row.links}, {"https://github.com/org/current", "https://github.com/org/version"})
                publication = next(self.prepared.read_models("publications", Publication))
                self.assertEqual(publication.processing["code_links"].status, "failed")
                self.assertEqual(publication.full_text, "Previously complete text")

    def test_partial_read_keeps_gridfs_text_even_with_a_blank_preview(self):
        enable_gridfs_integration()
        texts = PublicationTextStore(self.db)
        pub = Publication(id="W1", title="Paper", merged_ids=["W2"])
        original = "    Text from the complete set of PDFs"
        with (
            patch("pauk.storage.publication_text.INLINE_TEXT_BYTES", 16),
            patch("pauk.storage.publication_text.PREVIEW_TEXT_BYTES", 4),
        ):
            texts.save(pub, original)
        self.assertEqual(pub.full_text, "    ")
        self.prepared.write_models("publications", [pub])
        (self.config.pdf_dir / "W1.pdf").write_bytes(_make_pdf_bytes("Partial text"))
        (self.config.pdf_dir / "W2.pdf").write_bytes(b"broken")
        self.run_stage()
        saved = next(self.prepared.read_models("publications", Publication))
        self.assertEqual(saved.processing["code_links"].status, "failed")
        self.assertEqual(saved.full_text_ref, pub.full_text_ref)
        self.assertEqual(texts.read(saved), original)

    def test_corrupt_preprint_is_replaced_even_when_another_version_is_readable(self):
        preprint = "archive:preprint"
        url = "https://example.org/preprint.pdf"
        store = PdfStore(self.db, self.config.pdf_dir)
        recovered = _make_pdf_bytes("https://github.com/org/recovered")
        for cached_article in (False, True):
            with self.subTest(cached_article=cached_article):
                self.prepared.write_models("publications", [Publication(
                    id="pub_1", title="paper", schema_version=2, source_records=[
                        {"source": "catalog", "source_id": "article", "doi": "10.1/article"},
                        {"source": "archive", "source_id": "preprint", "pdf_urls": [url]},
                    ],
                )])
                store.save(preprint, b"broken")
                if cached_article:
                    store.save("catalog:article", _make_pdf_bytes("Article without code"))
                with patch("pauk.pipeline.stages.code_links.HttpClient") as http:
                    http.return_value.get_bytes.return_value = recovered
                    CodeLinksStage(self.prepared, RawStore(self.db, "sample"), self.config).run()
                    self.assertEqual([call.args for call in http.return_value.get_bytes.call_args_list], [(url,)])
                self.assertEqual(store.read(preprint), recovered)
                publication = next(self.prepared.read_models("publications", Publication))
                self.assertEqual(publication.processing["code_links"].status, "completed")
                [link] = self.run_stage().links
                self.assertEqual([occ.pdf_id for occ in link.occurrences], [preprint])

    def test_redownloads_a_missing_version_that_previously_supplied_links(self):
        preprint = "archive:preprint"
        url = "https://example.org/preprint.pdf"
        store = PdfStore(self.db, self.config.pdf_dir)
        pub = Publication(id="pub_1", title="paper", schema_version=2, source_records=[
            {"source": "catalog", "source_id": "article", "doi": "10.1/article"},
            {"source": "archive", "source_id": "preprint", "pdf_urls": [url]},
        ])
        self.prepared.write_models("publications", [pub])
        store.save("catalog:article", _make_pdf_bytes("Article without code"))
        self.prepared.write_models("repo_links", [RepoLink(publication_id=pub.id, links=[
            CodeLink(url="https://github.com/org/stale",
                     occurrences=[LinkOccurrence(page_number=1, pdf_id=preprint)]),
        ])])
        with patch("pauk.pipeline.stages.code_links.HttpClient") as http:
            http.return_value.get_bytes.return_value = _make_pdf_bytes("https://github.com/org/recovered")
            CodeLinksStage(self.prepared, RawStore(self.db, "sample"), self.config).run()
            self.assertEqual([call.args for call in http.return_value.get_bytes.call_args_list], [(url,)])
        [link] = next(self.prepared.read_models("repo_links", RepoLink)).links
        self.assertEqual(link.url, "https://github.com/org/recovered")
        self.assertEqual(link.occurrences[0].pdf_id, preprint)
        publication = next(self.prepared.read_models("publications", Publication))
        self.assertEqual(publication.processing["code_links"].status, "completed")

    def test_missing_pdf_from_another_groups_links_is_recovered_before_completion(self):
        primary = "catalog:article"
        version = "archive:preprint"
        url = "https://example.org/preprint.pdf"
        pub = Publication(id="pub_1", title="paper", schema_version=2, source_records=[
            {"source": "catalog", "source_id": "article", "doi": "10.1/article"},
            {"source": "archive", "source_id": "preprint", "pdf_urls": [url]},
        ])
        self.prepared.upsert_models("publications", [pub])
        PdfStore(self.db, self.config.pdf_dir).save(primary, _make_pdf_bytes("Article without code"))
        other = PreparedStore(self.db, "other")
        other.upsert_models("repo_links", [RepoLink(publication_id=pub.id, links=[
            CodeLink(url="https://github.com/org/stale",
                     occurrences=[LinkOccurrence(page_number=1, pdf_id=version)]),
        ])])
        with patch("pauk.pipeline.stages.code_links.HttpClient") as http:
            http.return_value.get_bytes.return_value = _make_pdf_bytes("https://github.com/org/recovered")
            CodeLinksStage(self.prepared, RawStore(self.db, "sample"), self.config).run()
            self.assertEqual([call.args for call in http.return_value.get_bytes.call_args_list], [(url,)])
        [links] = self.prepared.read_models("repo_links", RepoLink)
        self.assertEqual([link.url for link in links.links], ["https://github.com/org/recovered"])
        self.assertCountEqual(self.db.repo_links.find_one({"_id": pub.id})["groups"], ["other", "sample"])

    def test_removed_source_record_retires_only_its_pdf_evidence(self):
        retained = PublicationSourceRecord(source="catalog", source_id="article",
                                           pdf_urls=["https://example.org/article.pdf"])
        removed = PublicationSourceRecord(source="archive", source_id="preprint",
                                          pdf_urls=["https://example.org/preprint.pdf"])
        pub = build_publication("pub_1", [retained, removed])
        self.prepared.upsert_models("publications", [pub])
        store = PdfStore(self.db, self.config.pdf_dir)
        store.save(retained.key, _make_pdf_bytes("Article https://github.com/org/shared"),
                   inputs_key=pdf_inputs_key(retained.pdf_urls, None))
        store.save(removed.key, _make_pdf_bytes(
            "Preprint https://github.com/org/shared\nhttps://github.com/org/preprint-only",
        ), inputs_key=pdf_inputs_key(removed.pdf_urls, None))
        stage = CodeLinksStage(self.prepared, RawStore(self.db, "sample"), self.config)

        with patch("pauk.pipeline.stages.code_links.HttpClient") as http:
            stage.run()
            row = next(self.prepared.read_models("repo_links", RepoLink))
            self.assertEqual({o.pdf_id for link in row.links for o in link.occurrences}, {retained.key, removed.key})
            self.assertIn("https://github.com/org/preprint-only", [link.url for link in row.links])

            self.prepared.upsert_models("publications", [build_publication(pub.id, [retained], pub)])
            self.assertEqual(stage.run()["publications"], 1)
            row = next(self.prepared.read_models("repo_links", RepoLink))
            self.assertEqual([link.url for link in row.links], ["https://github.com/org/shared"])
            self.assertEqual([o.pdf_id for o in row.links[0].occurrences], [retained.key])
            saved = next(self.prepared.read_models("publications", Publication))
            self.assertEqual(saved.processing["code_links"].status, "completed")
            self.assertIn("Article", saved.full_text)
            self.assertNotIn("Preprint", saved.full_text)
            self.assertEqual(stage.run()["publications"], 0)

            self.prepared.upsert_models("publications", [build_publication(pub.id, [], saved)])
            self.assertEqual(stage.run()["publications"], 1)
            self.assertEqual(next(self.prepared.read_models("repo_links", RepoLink)).links, [])
            saved = next(self.prepared.read_models("publications", Publication))
            self.assertIsNone(saved.full_text)
            self.assertEqual(saved.processing["code_links"].status, "completed_empty")
            http.return_value.get_bytes.assert_not_called()

    def test_removed_source_is_retired_while_current_source_is_retried(self):
        retained = PublicationSourceRecord(source="catalog", source_id="article",
                                           pdf_urls=["https://example.org/article.pdf"])
        removed = PublicationSourceRecord(source="openalex", source_id="W2",
                                          pdf_urls=["https://example.org/preprint.pdf"])
        pub = build_publication("pub_1", [retained], build_publication("pub_1", [retained, removed]))
        self.prepared.upsert_models("publications", [pub])
        self.prepared.upsert_models("repo_links", [RepoLink(publication_id=pub.id, links=[
            CodeLink(url="https://github.com/org/article",
                     occurrences=[LinkOccurrence(pdf_id=retained.key, page_number=1)]),
            CodeLink(url="https://github.com/org/retired",
                     occurrences=[LinkOccurrence(pdf_id="W2", page_number=1)]),
        ])])
        stage = CodeLinksStage(self.prepared, RawStore(self.db, "sample"), self.config, force=True)

        with patch("pauk.pipeline.stages.code_links.HttpClient") as http:
            http.return_value.get_bytes.side_effect = HttpRequestError("GET", retained.pdf_urls[0], status_code=503)
            stage.run()
            row = next(self.prepared.read_models("repo_links", RepoLink))
            self.assertEqual([link.url for link in row.links], ["https://github.com/org/article"])
            saved = next(self.prepared.read_models("publications", Publication))
            self.assertEqual(saved.processing["code_links"].status, "failed")
            self.assertNotIn("W2", saved.processing["code_links"].error)

            stage.force = False
            http.return_value.get_bytes.side_effect = None
            http.return_value.get_bytes.return_value = _make_pdf_bytes("https://github.com/org/recovered")
            self.assertEqual(stage.run()["publications"], 1)
            row = next(self.prepared.read_models("repo_links", RepoLink))
            self.assertEqual([link.url for link in row.links], ["https://github.com/org/recovered"])
            saved = next(self.prepared.read_models("publications", Publication))
            self.assertEqual(saved.processing["code_links"].status, "completed")
            self.assertEqual([call.args for call in http.return_value.get_bytes.call_args_list],
                             [(retained.pdf_urls[0],)] * 2)

    def test_removed_record_stays_live_as_a_legacy_merged_version(self):
        retained = PublicationSourceRecord(source="catalog", source_id="article",
                                           pdf_urls=["https://example.org/article.pdf"])
        legacy = PublicationSourceRecord(source="openalex", source_id="W2")
        pub = build_publication("pub_1", [retained], build_publication("pub_1", [retained, legacy]))
        pub.merged_ids = [legacy.source_id]
        self.prepared.upsert_models("publications", [pub])
        self.prepared.upsert_models("repo_links", [RepoLink(publication_id=pub.id, links=[CodeLink(
            url="https://github.com/org/version", occurrences=[LinkOccurrence(pdf_id=legacy.key, page_number=1)],
        )])])
        store = PdfStore(self.db, self.config.pdf_dir)
        store.save(retained.key, _make_pdf_bytes("Article text"), inputs_key=pdf_inputs_key(retained.pdf_urls, None))
        stage = CodeLinksStage(self.prepared, RawStore(self.db, "sample"), self.config)

        with patch("pauk.pipeline.stages.code_links.HttpClient") as http:
            stage.run()
            row = next(self.prepared.read_models("repo_links", RepoLink))
            self.assertEqual([link.url for link in row.links], ["https://github.com/org/version"])
            saved = next(self.prepared.read_models("publications", Publication))
            self.assertEqual(saved.processing["code_links"].status, "failed")

            store.save(legacy.source_id, _make_pdf_bytes("Preprint https://github.com/org/recovered"))
            self.assertEqual(stage.run()["publications"], 1)
            row = next(self.prepared.read_models("repo_links", RepoLink))
            self.assertEqual([link.url for link in row.links], ["https://github.com/org/recovered"])
            saved = next(self.prepared.read_models("publications", Publication))
            self.assertEqual(saved.processing["code_links"].status, "completed")
            http.return_value.get_bytes.assert_not_called()

    def test_legacy_evidence_is_replaced_only_when_the_same_file_was_read(self):
        store = PdfStore(self.db, self.config.pdf_dir)
        store.save("W1", _make_pdf_bytes("https://github.com/org/current"))
        for separate_files, broken_legacy in ((False, False), (True, False), (True, True)):
            with self.subTest(separate_files=separate_files, broken_legacy=broken_legacy):
                self.prepared.write_models("publications", [Publication(
                    id="pub_1", title="paper", schema_version=2,
                    source_records=[{"source": "openalex", "source_id": "W1", "doi": "10.1/article"}],
                )])
                self.prepared.write_models("repo_links", [RepoLink(publication_id="pub_1", links=[CodeLink(
                    url="https://github.com/org/old", occurrences=[LinkOccurrence(pdf_id="W1", page_number=1)],
                )])])
                if separate_files:
                    store.save("openalex:W1", _make_pdf_bytes("https://github.com/org/current"))
                if broken_legacy:
                    store.save("W1", b"broken")
                links = self.run_stage().links
                evidence = {(link.url, occ.pdf_id) for link in links for occ in link.occurrences}
                expected = {("https://github.com/org/current", "openalex:W1")}
                if separate_files:
                    expected.add(("https://github.com/org/old" if broken_legacy else "https://github.com/org/current", "W1"))
                self.assertEqual(evidence, expected)
                publication = next(self.prepared.read_models("publications", Publication))
                self.assertEqual(publication.processing["code_links"].status, "failed" if broken_legacy else "completed")

    def test_missing_legacy_pdf_is_recovered_via_its_current_source_record(self):
        article = PublicationSourceRecord(source="openalex", source_id="W1", type="article")
        version = PublicationSourceRecord(source="openalex", source_id="W2", type="preprint",
                                          pdf_urls=["https://example.org/preprint.pdf"])
        pub = build_publication("pub_1", [article, version])
        self.prepared.upsert_models("publications", [pub])
        self.prepared.upsert_models("repo_links", [RepoLink(publication_id=pub.id, links=[CodeLink(
            url="https://github.com/org/old-legacy", occurrences=[LinkOccurrence(pdf_id="W2", page_number=1)],
        )])])
        store = PdfStore(self.db, self.config.pdf_dir)
        store.save(article.key, _make_pdf_bytes("Article https://github.com/org/article"))

        with patch("pauk.pipeline.stages.code_links.HttpClient") as http:
            http.return_value.get_bytes.return_value = _make_pdf_bytes("New https://github.com/org/new")
            stage = CodeLinksStage(self.prepared, RawStore(self.db, "sample"), self.config)
            self.assertEqual(stage.run()["publications"], 1)
            http.return_value.get_bytes.assert_called_once()
            self.assertEqual(http.return_value.get_bytes.call_args.args, (version.pdf_urls[0],))
        [saved] = self.prepared.read_models("publications", Publication)
        [row] = self.prepared.read_models("repo_links", RepoLink)
        self.assertEqual(saved.processing["code_links"].status, "completed")
        self.assertEqual({link.url: [occ.pdf_id for occ in link.occurrences] for link in row.links}, {
            "https://github.com/org/article": [article.key],
            "https://github.com/org/new": [version.key],
        })

    def test_identical_context_in_two_versions_keeps_both_provenances(self):
        self.prepared.write_models("publications", [Publication(id="W1", title="paper", merged_ids=["W2"])])
        data = _make_pdf_bytes("https://github.com/org/repo")
        for pdf_id in ("W1", "W2"):
            (self.config.pdf_dir / f"{pdf_id}.pdf").write_bytes(data)
        [link] = self.run_stage().links
        self.assertEqual([o.pdf_id for o in link.occurrences], ["W1", "W2"])
        extra = CodeLink(url=link.url, occurrences=[LinkOccurrence(context="same", page_number=1, pdf_id="W3")])
        _merge_code_link(link, extra)
        self.assertEqual([o.pdf_id for o in link.occurrences], ["W1", "W2", "W3"])

    def test_dedup_does_not_collapse_identical_occurrences_from_different_pdfs(self):
        first = CodeLink(url="https://github.com/org/repo", occurrences=[LinkOccurrence(context="same", page_number=1, pdf_id="W1")])
        second = CodeLink(url=first.url, occurrences=[LinkOccurrence(context="same", page_number=1, pdf_id="W2")])
        _merge_code_link(first, second)
        self.assertEqual([o.pdf_id for o in first.occurrences], ["W1", "W2"])

    def test_forced_extraction_restores_repository_ids_from_each_pdf_version(self):
        url = "https://github.com/org/repo"
        self.prepared.write_models("publications", [Publication(id="W1", title="paper", merged_ids=["W2"])])
        for pdf_id in ("W1", "W2"):
            (self.config.pdf_dir / f"{pdf_id}.pdf").write_bytes(_make_pdf_bytes(url))
        [extracted] = self.run_stage().links
        self.prepared.write_models("repo_links", [RepoLink(publication_id="W1", links=[
            extracted.model_copy(update={"repository_github_id": identity, "occurrences": [occurrence]})
            for identity, occurrence in enumerate(extracted.occurrences, start=1)
        ])])

        saved = self.run_stage()

        self.assertEqual({link.repository_github_id: [occ.pdf_id for occ in link.occurrences] for link in saved.links},
                         {1: ["W1"], 2: ["W2"]})

    def test_merging_occurrences_keeps_a_pending_repository_lookup_until_bound(self):
        url = "https://github.com/org/repo"
        first = CodeLink(url=url, repository_github_id=None)
        legacy = CodeLink(url=url, availability="available")
        _merge_code_link(first, legacy)
        saved = CodeLink.model_validate_json(first.model_dump_json())
        self.assertTrue(saved.needs_repository_history)

        _merge_code_link(saved, CodeLink(url=url, repository_github_id=123))
        self.assertEqual(saved.repository_github_id, 123)
        self.assertFalse(saved.needs_repository_history)
        self.assertNotIn("repository_history_pending", saved.model_dump())

    def test_archived_repository_case_variant_does_not_create_a_duplicate_link(self):
        self.prepared.write_models("publications", [Publication(
            id="W1", title="Org/Repo: Release", type="software", abstract="https://github.com/org/repo",
        )])
        [link] = self.run_stage().links
        self.assertTrue(link.is_relevant)
        self.assertEqual(len(link.occurrences), 2)
