import json
import tempfile
from pathlib import Path
from unittest.mock import ANY, patch
from urllib.parse import parse_qs, urlparse

import fitz

from pauk.models import ClassificationStatus, CodeLink, Publication, RepoLink
from pauk.models.processing import ProcessingState, ProcessingStatus
from pauk.pipeline.stages.base import PreparedSelection
from pauk.pipeline.stages.code_links import CodeLinksStage
from pauk.pipeline.stages.link_relevance import LinkRelevanceStage
from pauk.settings import Settings
from pauk.storage import PdfStore, PreparedStore, RawStore
from tests.unit.stage_case import StageTestCase


def _make_pdf_bytes(pages_text: list[str]) -> bytes:
    """A tiny real PDF, built in-memory, so tests don't need a network call or a binary fixture file."""
    doc = fitz.open()
    for text in pages_text:
        doc.new_page().insert_text((72, 72), text)
    try:
        return doc.tobytes()
    finally:
        doc.close()


def _make_pdf_with_hyperlink(visible_text: str, uri: str, page_text: str = "") -> bytes:
    """A one-page PDF where `visible_text` also carries a clickable link
    annotation pointing at `uri`; `page_text` (if given) is separate body text."""
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), visible_text)
    page.insert_link({"kind": fitz.LINK_URI, "uri": uri, "from": fitz.Rect(70, 60, 400, 76)})
    if page_text:
        page.insert_text((72, 100), page_text)
    try:
        return doc.tobytes()
    finally:
        doc.close()


class CodeLinksTest(StageTestCase):
    @patch("pauk.pipeline.stages.code_links.HttpClient")
    def test_candidates_without_legacy_url_replace_bad_cache(self, http_client):
        config = Settings(data_dir=self.root / "data", pdf_crawler_url="")
        prepared = PreparedStore(self.db, "sample")
        prepared.write_models("publications", [Publication(
            id="W1", title="t", pdf_urls=["https://example.org/paper.pdf"],
        )])
        config.pdf_dir.mkdir(parents=True, exist_ok=True)
        (config.pdf_dir / "W1.pdf").write_bytes(b"<html>old error</html>")
        valid_pdf = _make_pdf_bytes(["https://github.com/org/repo"])
        http_client.return_value.get_bytes.return_value = valid_pdf
        CodeLinksStage(prepared, RawStore(self.db, "sample"), config=config).run()
        http_client.return_value.get_bytes.assert_called_once_with(
            "https://example.org/paper.pdf", retries=config.pdf_retries,
            timeout=(config.pdf_connect_timeout, config.pdf_read_timeout),
            deadline=config.pdf_download_deadline, max_wait=config.pdf_max_retry_wait, state=ANY)
        self.assertEqual(PdfStore(self.db, config.pdf_dir).read("W1"), valid_pdf)

    def test_source_key_and_legacy_id_do_not_parse_the_same_pdf_twice(self):
        config = Settings(data_dir=self.root / "data", pdf_crawler_url="")
        config.pdf_dir.mkdir(parents=True)
        (config.pdf_dir / "W1.pdf").write_bytes(
            _make_pdf_bytes(["Code: https://github.com/org/repo"]),
        )
        prepared = PreparedStore(self.db, "sample")
        prepared.write_models("publications", [Publication(
            id="W1",
            title="Paper",
            schema_version=2,
            merged_ids=["W1"],
            source_records=[{
                "source": "openalex",
                "source_id": "W1",
                "pdf_urls": ["https://example.org/paper.pdf"],
            }],
        )])
        with patch("pauk.pipeline.stages.code_links.HttpClient") as client:
            CodeLinksStage(prepared, RawStore(self.db, "sample"), config=config).run()
            client.return_value.get_bytes.assert_not_called()

        publication = next(prepared.read_models("publications", Publication))
        [link] = next(prepared.read_models("repo_links", RepoLink)).links
        self.assertEqual(publication.processing["code_links"].status, ProcessingStatus.COMPLETED)
        self.assertEqual(publication.full_text.count("https://github.com/org/repo"), 1)
        self.assertEqual([occurrence.pdf_id for occurrence in link.occurrences], ["openalex:W1"])

    def test_code_links_marks_empty_and_found_results(self):
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        prepared.write_models("publications", [
            Publication(id="W1", title="with code", abstract="https://github.com/org/repo"),
            Publication(id="W2", title="without code"),
        ])
        CodeLinksStage(prepared, raw).run()
        rows = {row.id: row for row in prepared.read_models("publications", Publication)}
        self.assertEqual(rows["W1"].processing["code_links"].status, ProcessingStatus.COMPLETED)
        self.assertEqual(rows["W2"].processing["code_links"].status, ProcessingStatus.COMPLETED_EMPTY)
        self.assertFalse(rows["W1"].has_code)
        self.assertIsNone(rows["W1"].code_url)
        links = {r.publication_id: r for r in prepared.read_models("repo_links", RepoLink)}
        # code_links only records what was found; whether it's the
        # authors' own artifact is link_relevance's call, not this stage's.
        link = links["W1"].links[0]
        self.assertEqual(link.classification_status, ClassificationStatus.PENDING)
        self.assertIsNone(link.is_relevant)

    def test_code_links_keeps_both_positions_in_a_short_abstract(self):
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        config = Settings(data_dir=self.root, pdf_crawler_url="")
        url = "https://github.com/org/repo"
        abstract = f"Implementation: {url}. Dataset: {url}."
        prepared.write_models("publications", [Publication(id="W1", title="Paper", abstract=abstract)])

        for force in (False, True, False):
            CodeLinksStage(prepared, raw, config=config, force=force).run()
            [link] = next(prepared.read_models("repo_links", RepoLink)).links
            self.assertEqual(link.url, url)
            positions = [abstract.index(url), abstract.rindex(url)]
            self.assertEqual(
                [(item.text_start, item.text_end) for item in link.occurrences],
                [(start, start + len(url) + 1) for start in positions],
            )
            self.assertEqual([item.context for item in link.occurrences], [abstract, abstract])

    def test_code_links_retry_replaces_old_abstract_positions_with_the_same_context(self):
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        config = Settings(data_dir=self.root, pdf_crawler_url="")
        url = "https://github.com/org/repo"
        abstract = f"Code: {url}."
        publication = Publication(id="W1", title="Paper", abstract=abstract)
        prepared.write_models("publications", [publication])
        CodeLinksStage(prepared, raw, config=config).run()

        shifted = f"  {abstract}"
        for _ in range(2):
            publication = next(prepared.read_models("publications", Publication))
            publication.abstract = shifted
            publication.processing["code_links"] = ProcessingState(status=ProcessingStatus.FAILED)
            prepared.upsert_models("publications", [publication])
            CodeLinksStage(prepared, raw, config=config).run()

            [link] = next(prepared.read_models("repo_links", RepoLink)).links
            self.assertEqual([item.text_start for item in link.occurrences], [shifted.index(url)])

    def test_code_links_recovers_completed_publication_with_no_saved_links(self):
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        state = ProcessingState(status=ProcessingStatus.COMPLETED, attempts=1, result_count=1)
        prepared.write_models("publications", [
            Publication(id="W1", title="interrupted write", abstract="https://github.com/org/recover",
                        processing={"code_links": state}),
            Publication(id="W2", title="intact", abstract="https://github.com/org/other",
                        processing={"code_links": state}),
        ])
        prepared.write_models("repo_links", [RepoLink(
            publication_id="W2",
            links=[CodeLink(url="https://github.com/org/other", host="github.com", is_relevant=True)],
        )])
        config = Settings(data_dir=self.root, pdf_crawler_url="")
        self.assertEqual(CodeLinksStage(prepared, raw, config).run()["publications"], 1)
        links = {r.publication_id: r for r in prepared.read_models("repo_links", RepoLink)}
        self.assertEqual(links["W1"].links[0].url, "https://github.com/org/recover")
        self.assertTrue(links["W2"].links[0].is_relevant)

    def test_code_links_strips_sentence_ending_period_from_url(self):
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        prepared.write_models("publications", [
            Publication(id="W1", title="t", abstract="Code is available at https://github.com/org/repo."),
        ])
        CodeLinksStage(prepared, raw).run()
        links = [link for row in prepared.read_models("repo_links", RepoLink) for link in row.links]
        self.assertEqual([link.url for link in links], ["https://github.com/org/repo"])

    def test_code_links_canonicalizes_www_github_host(self):
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        prepared.write_models("publications", [
            Publication(id="W1", title="t", abstract="https://www.github.com/org/repo"),
        ])
        CodeLinksStage(prepared, raw).run()
        links = [link for row in prepared.read_models("repo_links", RepoLink) for link in row.links]
        self.assertEqual([link.url for link in links], ["https://github.com/org/repo"])

    def test_force_reprocesses_completed_rows(self):
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        prepared.write_models("publications", [
            Publication(id="W1", title="with code", abstract="https://github.com/org/repo"),
        ])
        CodeLinksStage(prepared, raw).run()
        result = CodeLinksStage(prepared, raw).run()
        self.assertEqual(result["publications"], 0)  # completed rows are skipped
        result = CodeLinksStage(prepared, raw, force=True).run()
        self.assertEqual(result["publications"], 1)
        rows = {row.id: row for row in prepared.read_models("publications", Publication)}
        self.assertEqual(rows["W1"].processing["code_links"].attempts, 2)

    def test_software_deposit_links_to_the_repository_it_archives(self):
        # Zenodo mints a DOI per GitHub release, so the archive shows up as a
        # work of its own; the repository it archives is named in the title.
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        prepared.write_models("publications", [
            Publication(id="W1", title="asl/BandageNG: Continuous build", type="software"),
            Publication(id="W2", title="A/B testing: what we measured", type="dataset"),
            Publication(id="W3", title="ablab/spades: Release v4.3.0", type="article"),
        ])
        CodeLinksStage(prepared, raw).run()
        LinkRelevanceStage(prepared, raw).run()
        rows = {r.id: r for r in prepared.read_models("publications", Publication)}
        self.assertEqual(json.loads(rows["W1"].code_url), ["https://github.com/asl/BandageNG"])
        links = {r.publication_id: r for r in prepared.read_models("repo_links", RepoLink)}
        self.assertEqual(links["W1"].links[0].llm_reason, "repository_archived_by_this_deposit")
        self.assertEqual(
            links["W1"].links[0].classification_status,
            ClassificationStatus.CLASSIFIED,
        )
        # A title with a space before the colon is prose, not owner/name,
        # and a plain article is never read as an archive.
        self.assertIsNone(rows["W2"].code_url)
        self.assertIsNone(rows["W3"].code_url)

    def test_code_links_invalidates_a_verdict_based_on_previous_contexts(self):
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        prepared.write_models("publications", [Publication(
            id="W1",
            title="paper",
            abstract="https://github.com/org/repo",
            processing={
                "link_relevance": ProcessingState(status=ProcessingStatus.COMPLETED),
            },
        )])

        CodeLinksStage(prepared, raw).run()

        publication = next(prepared.read_models("publications", Publication))
        self.assertEqual(publication.processing["link_relevance"].status, ProcessingStatus.NOT_STARTED)

    def test_code_links_respects_publication_input_scope(self):
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        prepared.write_models("publications", [
            Publication(id="W1", title="selected", abstract="https://github.com/org/repo"),
            Publication(id="W2", title="not selected", abstract="https://github.com/org/other"),
        ])
        CodeLinksStage(prepared, raw, selection=PreparedSelection("publications", frozenset({"W1"}))).run()
        rows = {row.id: row for row in prepared.read_models("publications", Publication)}
        self.assertIn("code_links", rows["W1"].processing)
        self.assertNotIn("code_links", rows["W2"].processing)

    @patch("pauk.pipeline.stages.code_links.HttpClient")
    def test_pdf_candidates_and_crawler_fallback(self, http_client):
        valid_pdf = _make_pdf_bytes(["Code: https://github.com/org/repo"])
        for crawler, responses in [
            (False, [RuntimeError("403"), valid_pdf]),
            (False, [b"<html>error</html>", valid_pdf]),
            (True, [RuntimeError("403"), b"<html>error</html>", b"ok", valid_pdf]),
            (True, [RuntimeError("403"), b"<html>error</html>", b"ok", RuntimeError("timeout")]),
        ]:
            with self.subTest(crawler=crawler, failure=isinstance(responses[-1], Exception)):
                self.db.drop_collection("publications")
                self.db.drop_collection("pdfs")
                with tempfile.TemporaryDirectory() as folder:
                    config = Settings(data_dir=Path(folder),
                                      pdf_crawler_url="http://crawler/api" if crawler else "")
                    prepared = PreparedStore(self.db, "sample")
                    prepared.write_models("publications", [Publication(
                        id="W1", title="t", doi="https://doi.org/10.1/test",
                        pdf_urls=["https://example.org/first.pdf", "https://example.org/second.pdf"],
                    )])
                    http_client.return_value.get_bytes.reset_mock()
                    http_client.return_value.get_bytes.side_effect = responses
                    CodeLinksStage(prepared, RawStore(self.db, "sample"), config=config).run()
                    calls = http_client.return_value.get_bytes.call_args_list
                    self.assertEqual(calls[0].args[0], "https://example.org/first.pdf")
                    self.assertEqual(calls[1].args[0], "https://example.org/second.pdf")
                    self.assertEqual(len(calls), len(responses))
                    if crawler:
                        self.assertEqual(calls[2].args[0], "http://crawler/api/health")
                        self.assertTrue(calls[3].args[0].startswith("http://crawler/api/download?"))
                    [pub] = list(prepared.read_models("publications", Publication))
                    if isinstance(responses[-1], Exception):
                        self.assertEqual(pub.processing["code_links"].status, ProcessingStatus.FAILED)
                        self.assertFalse(PdfStore(self.db, config.pdf_dir).exists("W1"))
                        self.assertIsNone(self.db.pdfs.find_one({"_id": "W1"}))
                    else:
                        self.assertEqual(pub.processing["code_links"].status, ProcessingStatus.COMPLETED)
                        self.assertEqual(PdfStore(self.db, config.pdf_dir).read("W1"), valid_pdf)

    @patch("pauk.pipeline.stages.code_links.HttpClient")
    def test_code_links_extracts_from_pdf_and_caches_the_download(self, http_client):
        pdf_bytes = _make_pdf_bytes([
            "Related work, nothing here.",
            "Our implementation: https://github.com/org/repo see the code.",
        ])
        http_client.return_value.get_bytes.return_value = pdf_bytes
        config = Settings(data_dir=self.root / "data", pdf_crawler_url="")
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        prepared.write_models("publications", [
            Publication(id="W1", title="t", pdf_urls=["https://example.org/w1.pdf"]),
        ])
        CodeLinksStage(prepared, raw, config=config).run()

        rows = {row.id: row for row in prepared.read_models("publications", Publication)}
        self.assertEqual(rows["W1"].processing["code_links"].status, ProcessingStatus.COMPLETED)
        [link] = [link for row in prepared.read_models("repo_links", RepoLink) for link in row.links]
        self.assertEqual(link.url, "https://github.com/org/repo")
        self.assertEqual(len(link.occurrences), 1)
        self.assertEqual(link.occurrences[0].page_number, 2)
        assert link.occurrences[0].context is not None
        self.assertIn("github.com/org/repo", link.occurrences[0].context)
        self.assertEqual(PdfStore(self.db, config.pdf_dir).read("W1"), pdf_bytes)
        self.assertIsNotNone(self.db.pdfs.find_one({"_id": "W1"}))

        # Cached on disk: a forced re-run must not download again.
        http_client.return_value.get_bytes.reset_mock()
        CodeLinksStage(prepared, raw, config=config, force=True).run()
        http_client.return_value.get_bytes.assert_not_called()

    @patch("pauk.pipeline.stages.code_links.HttpClient")
    def test_code_links_keeps_same_page_mentions_and_orders_abstract_first(self, http_client):
        http_client.return_value.get_bytes.return_value = _make_pdf_bytes([
            "See https://github.com/org/repo and again https://github.com/org/repo here.",
            "Also https://github.com/org/repo on page two.",
        ])
        config = Settings(data_dir=self.root / "data")
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        prepared.write_models("publications", [
            Publication(id="W1", title="t", abstract="Code at https://github.com/org/repo.",
                        pdf_urls=["https://example.org/w1.pdf"]),
        ])
        CodeLinksStage(prepared, raw, config=config).run()
        [link] = [link for row in prepared.read_models("repo_links", RepoLink) for link in row.links]
        self.assertEqual([o.page_number for o in link.occurrences], [None, 1, 1, 2])

    @patch("pauk.pipeline.stages.code_links.HttpClient")
    def test_code_links_finds_github_url_only_reachable_via_hyperlink(self, http_client):
        pdf_bytes = _make_pdf_with_hyperlink("click here for the code", "https://github.com/org/repo")
        http_client.return_value.get_bytes.return_value = pdf_bytes
        config = Settings(data_dir=self.root / "data")
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        prepared.write_models("publications", [
            Publication(id="W1", title="t", pdf_urls=["https://example.org/w1.pdf"]),
        ])
        CodeLinksStage(prepared, raw, config=config).run()
        [link] = [link for row in prepared.read_models("repo_links", RepoLink) for link in row.links]
        self.assertEqual(link.url, "https://github.com/org/repo")
        self.assertEqual(link.occurrences[0].page_number, 1)
        # The URL itself is never rendered as text - only the annotation's
        # visible label ("click here...") is available as context.
        assert link.occurrences[0].context is not None
        self.assertIn("click here", link.occurrences[0].context)

    @patch("pauk.pipeline.stages.code_links.HttpClient")
    def test_code_links_prefers_visible_text_context_over_annotation(self, http_client):
        pdf_bytes = _make_pdf_with_hyperlink(
            "see also", "https://github.com/org/repo",
            page_text="Full implementation: https://github.com/org/repo is ours.",
        )
        http_client.return_value.get_bytes.return_value = pdf_bytes
        config = Settings(data_dir=self.root / "data")
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        prepared.write_models("publications", [
            Publication(id="W1", title="t", pdf_urls=["https://example.org/w1.pdf"]),
        ])
        CodeLinksStage(prepared, raw, config=config).run()
        [link] = [link for row in prepared.read_models("repo_links", RepoLink) for link in row.links]
        self.assertEqual(len(link.occurrences), 2)
        self.assertEqual(
            {occurrence.source for occurrence in link.occurrences},
            {"pdf_text", "pdf_annotation"},
        )
        self.assertTrue(any(
            "Full implementation" in (occurrence.context or "")
            for occurrence in link.occurrences
        ))

    @patch("pauk.pipeline.stages.code_links.HttpClient")
    def test_code_links_falls_back_to_abstract_when_pdf_download_fails(self, http_client):
        http_client.return_value.get_bytes.side_effect = RuntimeError("403 Client Error: Forbidden")
        config = Settings(data_dir=self.root / "data")
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        prepared.write_models("publications", [
            Publication(id="W1", title="t", abstract="https://github.com/org/repo",
                        pdf_urls=["https://example.org/w1.pdf"]),
        ])
        CodeLinksStage(prepared, raw, config=config).run()

        rows = {row.id: row for row in prepared.read_models("publications", Publication)}
        state = rows["W1"].processing["code_links"]
        self.assertEqual(state.status, ProcessingStatus.FAILED)
        assert state.error is not None
        self.assertIn("403", state.error)
        links = [link for row in prepared.read_models("repo_links", RepoLink) for link in row.links]
        self.assertEqual([link.url for link in links], ["https://github.com/org/repo"])
        self.assertFalse(PdfStore(self.db, config.pdf_dir).exists("W1"))
        self.assertIsNone(self.db.pdfs.find_one({"_id": "W1"}))

        # FAILED is retried on the next run even without --force (base.needs_attempt).
        http_client.return_value.get_bytes.side_effect = None
        http_client.return_value.get_bytes.return_value = _make_pdf_bytes(["ok, nothing here"])
        CodeLinksStage(prepared, raw, config=config).run()
        rows = {row.id: row for row in prepared.read_models("publications", Publication)}
        self.assertEqual(rows["W1"].processing["code_links"].status, ProcessingStatus.COMPLETED)

    @patch("pauk.pipeline.stages.code_links.HttpClient")
    def test_code_links_keeps_previous_pdf_evidence_when_a_retry_fails(self, http_client):
        http_client.return_value.get_bytes.return_value = _make_pdf_bytes([
            "Our code is available at https://github.com/org/repo",
        ])
        config = Settings(data_dir=self.root / "data")
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        prepared.write_models("publications", [
            Publication(id="W1", title="t", pdf_urls=["https://example.org/w1.pdf"]),
        ])
        CodeLinksStage(prepared, raw, config=config).run()

        publications = list(prepared.read_models("publications", Publication))
        publications[0].processing["link_relevance"] = ProcessingState(
            status=ProcessingStatus.COMPLETED,
        )
        prepared.write_models("publications", publications)
        Path(PdfStore(self.db, config.pdf_dir).cache_identity("W1")).unlink()
        self.db.pdfs.delete_one({"_id": "W1"})
        http_client.return_value.get_bytes.side_effect = RuntimeError("temporary PDF failure")

        CodeLinksStage(prepared, raw, config=config, force=True).run()

        publication = next(prepared.read_models("publications", Publication))
        self.assertEqual(
            publication.processing["code_links"].status,
            ProcessingStatus.FAILED,
        )
        self.assertEqual(publication.processing["link_relevance"].status, ProcessingStatus.NOT_STARTED)
        [link] = next(prepared.read_models("repo_links", RepoLink)).links
        self.assertEqual(link.classification_status, ClassificationStatus.PENDING)
        self.assertEqual([occ.page_number for occ in link.occurrences], [1])
        context = link.occurrences[0].context
        self.assertIsNotNone(context)
        self.assertIn("Our code is available", context or "")

    @patch("pauk.pipeline.stages.code_links.HttpClient")
    def test_code_links_falls_back_to_crawler_when_no_pdf_urls(self, http_client):
        pdf_bytes = _make_pdf_bytes(["From the crawler: https://github.com/org/repo"])

        def get_bytes(url, retries=3, timeout=None, deadline=None, max_wait=None, state=None):
            self.assertTrue(url.startswith("http://crawler.local/api/v1/"))
            if url.endswith("/health"):
                return b"ok"
            self.assertEqual(retries, 0)
            self.assertEqual(timeout, (config.pdf_connect_timeout, 180))
            self.assertEqual(deadline, 180)
            query = parse_qs(urlparse(url).query)
            self.assertEqual(query["url"], ["https://doi.org/10.1234/abc"])
            return pdf_bytes

        http_client.return_value.get_bytes.side_effect = get_bytes
        config = Settings(data_dir=self.root / "data", pdf_crawler_url="http://crawler.local/api/v1")
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        prepared.write_models("publications", [
            # pub.doi mirrors OpenAlex's `doi` field: already a full
            # https://doi.org/... URL, not a bare DOI.
            Publication(id="W1", title="t", doi="https://doi.org/10.1234/abc"),
        ])
        CodeLinksStage(prepared, raw, config=config).run()

        rows = {row.id: row for row in prepared.read_models("publications", Publication)}
        self.assertEqual(rows["W1"].processing["code_links"].status, ProcessingStatus.COMPLETED)
        assert rows["W1"].full_text is not None
        self.assertEqual(rows["W1"].full_text.strip(), "From the crawler: https://github.com/org/repo")
        [link] = [link for row in prepared.read_models("repo_links", RepoLink) for link in row.links]
        self.assertEqual(link.url, "https://github.com/org/repo")

    @patch("pauk.pipeline.stages.code_links.HttpClient")
    def test_code_links_skips_crawler_when_unreachable_and_when_unconfigured(self, http_client):
        http_client.return_value.get_bytes.side_effect = RuntimeError("connection refused")
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        prepared.write_models("publications", [
            Publication(id="W1", title="t", doi="10.1234/abc"),
        ])

        # Not configured at all: health is never probed, download never attempted.
        CodeLinksStage(prepared, raw, config=Settings(data_dir=self.root / "data", pdf_crawler_url="")).run()
        http_client.return_value.get_bytes.assert_not_called()
        rows = {row.id: row for row in prepared.read_models("publications", Publication)}
        self.assertEqual(rows["W1"].processing["code_links"].status, ProcessingStatus.COMPLETED_EMPTY)

        # Configured but unreachable: health probe fails closed, no FAILED status.
        config = Settings(data_dir=self.root / "data", pdf_crawler_url="http://crawler.local/api/v1")
        CodeLinksStage(prepared, raw, config=config, force=True).run()
        rows = {row.id: row for row in prepared.read_models("publications", Publication)}
        self.assertEqual(rows["W1"].processing["code_links"].status, ProcessingStatus.COMPLETED_EMPTY)
        self.assertIsNone(rows["W1"].full_text)
