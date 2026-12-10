import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import ANY, Mock, patch
from urllib.parse import parse_qs, urlparse

import fitz
import mongomock

from pauk.models import (
    ClassificationStatus,
    CodeLink,
    GitHubProfile,
    LinkOccurrence,
    Publication,
    RepoLink,
    Repository,
)
from pauk.models.processing import ProcessingState, ProcessingStatus
from pauk.pipeline.enrich import _inside
from pauk.pipeline.stages.base import EnrichmentStage, PreparedSelection
from pauk.pipeline.stages.code_links import (
    CodeLinksStage,
    _collect_occurrences,
    _normalize_ligatures,
    _occurrences_in_text,
)
from pauk.pipeline.stages.link_relevance import (
    AMBIGUOUS_URL_REASON,
    MODEL_CONTEXT_LIMIT,
    LinkRelevanceStage,
    _format_contexts,
)
from pauk.pipeline.stages.repo_people import RepoPeopleStage, _is_person
from pauk.pipeline.stages.repositories import RepositoriesStage, RepositoryIdentityConflict
from pauk.settings import Settings
from pauk.sources.base import HttpRequestError
from pauk.sources.llm import SubscriptionLimitError
from pauk.storage import PdfStore, PreparedStore, RawStore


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


class StagesTest(unittest.TestCase):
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

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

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

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_forced_repository_enrichment_fetches_each_repository_once(self, github_client):
        github_client.return_value.get_repository.return_value = {
            "html_url": "https://github.com/org/repo", "name": "repo", "owner": {"login": "org"},
        }
        # Without this the stage stores the MagicMock itself in Repository.has_readme,
        # which is typed bool - the row still round-trips, but as a mock repr.
        github_client.return_value.has_readme.return_value = True
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        prepared.write_models("repo_links", [
            RepoLink(publication_id="W1", links=[CodeLink(url="https://github.com/org/repo")]),
            RepoLink(publication_id="W2", links=[CodeLink(url="https://www.github.com/org/repo")]),
        ])
        RepositoriesStage(prepared, raw, force=True).run()
        self.assertEqual(github_client.return_value.get_repository.call_count, 1)

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_repositories_enriches_every_mention_but_only_links_authors_artifacts(
        self, github_client,
    ):
        github_client.return_value.get_repository.return_value = {
            "html_url": "https://github.com/org/repo",
            "id": 123,
            "name": "repo",
            "owner": {"login": "org", "type": "Organization"},
        }
        github_client.return_value.has_readme.return_value = True
        github_client.return_value.contributors.return_value = []
        github_client.return_value.commits.return_value = []
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        prepared.write_models("repo_links", [
            RepoLink(publication_id="W1", links=[CodeLink(
                url="https://github.com/org/repo", is_relevant=True,
            )]),
            RepoLink(publication_id="W2", links=[CodeLink(
                url="https://github.com/org/repo", is_relevant=False,
            )]),
        ])

        RepositoriesStage(prepared, raw).run()

        repository = next(prepared.read_models("repositories", Repository))
        self.assertEqual(repository.publication_ids, ["W1"])
        self.assertEqual(repository.cited_urls, ["https://github.com/org/repo"])
        self.assertEqual(github_client.return_value.get_repository.call_count, 1)

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_repositories_removes_a_stale_implementation_but_keeps_other_groups(
        self, github_client,
    ):
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        prepared.write_models("repositories", [Repository(
            id="github_org_repo",
            name="repo",
            url="https://github.com/org/repo",
            publication_ids=["W1", "W-outside-this-group"],
            automatic_publication_ids=["W1", "W-outside-this-group"],
            processing={
                "repositories": ProcessingState(status=ProcessingStatus.COMPLETED),
            },
        )])
        prepared.write_models("repo_links", [
            RepoLink(publication_id="W1", links=[CodeLink(
                url="https://github.com/org/repo", is_relevant=False,
            )]),
        ])

        RepositoriesStage(prepared, raw).run()

        repository = next(prepared.read_models("repositories", Repository))
        self.assertEqual(repository.publication_ids, ["W-outside-this-group"])
        github_client.return_value.get_repository.assert_not_called()

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_repositories_preserves_claim_without_a_matching_discovered_link(
        self, github_client,
    ):
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        completed = ProcessingState(status=ProcessingStatus.COMPLETED)
        prepared.write_models("repositories", [
            Repository(
                id="github_org_curated",
                name="curated",
                url="https://github.com/org/curated",
                publication_ids=["W1"],
                processing={"repositories": completed},
            ),
            Repository(
                id="github_org_mentioned",
                name="mentioned",
                url="https://github.com/org/mentioned",
                processing={"repositories": completed},
            ),
        ])
        prepared.write_models("repo_links", [
            RepoLink(publication_id="W1", links=[CodeLink(
                url="https://github.com/org/mentioned", is_relevant=False,
            )]),
        ])

        RepositoriesStage(prepared, raw).run()

        repositories = {
            repository.id: repository
            for repository in prepared.read_models("repositories", Repository)
        }
        self.assertEqual(repositories["github_org_curated"].publication_ids, ["W1"])
        self.assertEqual(repositories["github_org_mentioned"].publication_ids, [])
        github_client.return_value.get_repository.assert_not_called()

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

    def test_legacy_link_with_an_explicit_uncertain_verdict_is_classified(self):
        classified = CodeLink.model_validate({
            "url": "https://github.com/org/repo",
            "is_relevant": None,
            "llm_confidence": 0.3,
            "llm_reason": "insufficient context",
        })
        pending = CodeLink.model_validate({"url": "https://github.com/org/other"})

        self.assertEqual(classified.classification_status, ClassificationStatus.CLASSIFIED)
        self.assertEqual(pending.classification_status, ClassificationStatus.PENDING)

    @patch("pauk.pipeline.stages.link_relevance.llm_client")
    def test_a_subscription_limit_keeps_the_verdicts_already_paid_for(self, llm_client):
        answer = {"is_authors_artifact": True, "confidence": 0.9, "reason": "own code"}
        llm_client.return_value.chat_json.side_effect = [answer, SubscriptionLimitError("limit reached")]
        llm_client.return_value.last_response = {"choices": []}
        llm_client.return_value.last_usage = None
        llm_client.return_value.last_error = None
        llm_client.return_value.model = "test-model"
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        prepared.write_models("publications", [
            Publication(id="W1", title="first", abstract="https://github.com/org/one"),
            Publication(id="W2", title="second", abstract="https://github.com/org/two"),
        ])
        CodeLinksStage(prepared, raw).run()

        with self.assertRaises(SubscriptionLimitError):
            LinkRelevanceStage(prepared, raw).run()

        rows = {row.publication_id: row for row in prepared.read_models("repo_links", RepoLink)}
        statuses = sorted(row.links[0].classification_status for row in rows.values())
        self.assertIn(ClassificationStatus.CLASSIFIED, statuses)
        finished = [row for row in rows.values() if row.links[0].llm_reason == "own code"]
        self.assertEqual(len(finished), 1)
        publications = {row.id: row for row in prepared.read_models("publications", Publication)}
        self.assertEqual(
            publications[finished[0].publication_id].processing["link_relevance"].status,
            ProcessingStatus.COMPLETED,
        )

    @patch("pauk.pipeline.stages.link_relevance.llm_client")
    def test_link_relevance_classifies_pending_links(self, llm_client):
        llm_client.return_value.chat_json.return_value = {
            "is_authors_artifact": True, "confidence": 0.9, "reason": "authors say so",
        }
        llm_client.return_value.last_response = {"choices": []}
        llm_client.return_value.last_usage = None
        llm_client.return_value.model = "test-model"
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        prepared.write_models("publications", [Publication(id="W1", title="paper")])
        prepared.write_models("repo_links", [
            RepoLink(publication_id="W1", links=[CodeLink(url="https://github.com/org/repo")]),
        ])
        LinkRelevanceStage(prepared, raw).run()
        rows = {r.id: r for r in prepared.read_models("publications", Publication)}
        self.assertEqual(rows["W1"].processing["link_relevance"].status, ProcessingStatus.COMPLETED)
        link = next(prepared.read_models("repo_links", RepoLink)).links[0]
        self.assertEqual(link.classification_status, ClassificationStatus.CLASSIFIED)
        self.assertTrue(link.is_relevant)
        self.assertEqual(link.llm_confidence, 0.9)
        self.assertEqual(link.llm_reason, "authors say so")
        self.assertTrue(rows["W1"].has_code)
        self.assertEqual(json.loads(rows["W1"].code_url), ["https://github.com/org/repo"])

    def test_link_relevance_stores_all_authors_repositories_in_discovery_order(self):
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        prepared.write_models("publications", [Publication(id="W1", title="paper")])
        prepared.write_models("repo_links", [RepoLink(publication_id="W1", links=[
            CodeLink(
                url="https://github.com/org/first",
                is_relevant=True,
                llm_confidence=0.6,
                llm_reason="authors' repository",
            ),
            CodeLink(
                url="https://github.com/org/third-party",
                is_relevant=False,
                llm_confidence=1.0,
                llm_reason="dependency",
            ),
            CodeLink(
                url="https://github.com/org/best",
                is_relevant=True,
                llm_confidence=0.9,
                llm_reason="authors' repository",
            ),
        ])])

        LinkRelevanceStage(prepared, raw).run()

        publication = next(prepared.read_models("publications", Publication))
        self.assertTrue(publication.has_code)
        self.assertEqual(
            json.loads(publication.code_url),
            ["https://github.com/org/first", "https://github.com/org/best"],
        )

    def test_link_relevance_does_not_count_false_or_uncertain_links_as_code(self):
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        prepared.write_models("publications", [Publication(
            id="W1", title="paper", has_code=True, code_url="https://github.com/org/stale",
        )])
        prepared.write_models("repo_links", [RepoLink(publication_id="W1", links=[
            CodeLink(
                url="https://github.com/org/dependency",
                is_relevant=False,
                llm_confidence=0.9,
                llm_reason="dependency",
            ),
            CodeLink(
                url="https://github.com/org/uncertain",
                is_relevant=None,
                llm_confidence=0.2,
                llm_reason="insufficient context",
            ),
        ])])

        LinkRelevanceStage(prepared, raw).run()

        publication = next(prepared.read_models("publications", Publication))
        self.assertFalse(publication.has_code)
        self.assertIsNone(publication.code_url)

    @patch("pauk.pipeline.stages.link_relevance.llm_client")
    def test_link_relevance_sends_every_occurrence_in_one_prompt(self, llm_client):
        llm_client.return_value.chat_json.return_value = {
            "is_authors_artifact": True, "confidence": 0.9, "reason": "later context confirms it",
        }
        llm_client.return_value.last_response = {"choices": []}
        llm_client.return_value.last_usage = None
        llm_client.return_value.model = "test-model"
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        prepared.write_models("publications", [Publication(id="W1", title="paper")])
        prepared.write_models("repo_links", [
            RepoLink(publication_id="W1", links=[CodeLink(
                url="https://github.com/org/repo",
                occurrences=[
                    LinkOccurrence(context="We use this library as a dependency."),
                    LinkOccurrence(
                        context="Our complete implementation is available here.",
                        page_number=7,
                        source="citation",
                        reference_label="9",
                    ),
                ],
            )]),
        ])

        LinkRelevanceStage(prepared, raw).run()

        [call] = llm_client.return_value.chat_json.call_args_list
        prompt = call.args[0]
        self.assertIn("We use this library as a dependency.", prompt)
        self.assertIn("Our complete implementation is available here.", prompt)
        self.assertIn("OpenAlex abstract", prompt)
        self.assertIn("in-text citation [9], page 7", prompt)

    def test_link_relevance_bounds_prompt_without_dropping_stored_contexts(self):
        occurrences = [
            LinkOccurrence(context=f"Body context {index}", page_number=index, source="pdf_text")
            for index in range(1, MODEL_CONTEXT_LIMIT + 3)
        ]
        occurrences.append(LinkOccurrence(
            context="Reference entry",
            page_number=99,
            source="reference",
            reference_label="9",
        ))

        formatted = _format_contexts(occurrences)

        self.assertIn("Body context 1", formatted)
        self.assertNotIn(f"Body context {MODEL_CONTEXT_LIMIT + 2}", formatted)
        self.assertIn("Reference entry", formatted)
        self.assertIn("omitted due to the request size limit", formatted)
        self.assertEqual(len(occurrences), MODEL_CONTEXT_LIMIT + 3)

    def test_link_relevance_keeps_distinct_sources_with_identical_text(self):
        formatted = _format_contexts([
            LinkOccurrence(context="same", page_number=2, source="pdf_text"),
            LinkOccurrence(context="same", page_number=2, source="pdf_annotation"),
        ])

        self.assertEqual(formatted.count("same"), 2)
        self.assertIn("PDF visible text", formatted)
        self.assertIn("PDF clickable region", formatted)

    @patch("pauk.pipeline.stages.link_relevance.llm_client")
    def test_link_relevance_keeps_an_explicit_uncertain_verdict(self, llm_client):
        llm_client.return_value.chat_json.return_value = {
            "is_authors_artifact": None, "confidence": 0.3, "reason": "insufficient context",
        }
        llm_client.return_value.last_response = {"choices": []}
        llm_client.return_value.last_usage = None
        llm_client.return_value.model = "test-model"
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        prepared.write_models("publications", [Publication(id="W1", title="paper")])
        prepared.write_models("repo_links", [
            RepoLink(publication_id="W1", links=[CodeLink(url="https://github.com/org/repo")]),
        ])

        LinkRelevanceStage(prepared, raw).run()

        rows = {r.id: r for r in prepared.read_models("publications", Publication)}
        self.assertEqual(rows["W1"].processing["link_relevance"].status, ProcessingStatus.COMPLETED)
        self.assertEqual(rows["W1"].processing["link_relevance"].result_count, 1)
        link = next(prepared.read_models("repo_links", RepoLink)).links[0]
        self.assertEqual(link.classification_status, ClassificationStatus.CLASSIFIED)
        self.assertIsNone(link.is_relevant)
        self.assertEqual(link.llm_confidence, 0.3)
        self.assertEqual(link.llm_reason, "insufficient context")

    @patch("pauk.pipeline.stages.link_relevance.llm_client")
    def test_link_relevance_rejects_a_non_boolean_verdict(self, llm_client):
        llm_client.return_value.chat_json.return_value = {
            "is_authors_artifact": "false", "confidence": 0.8, "reason": "wrong JSON type",
        }
        llm_client.return_value.last_response = {"choices": []}
        llm_client.return_value.last_usage = None
        llm_client.return_value.model = "test-model"
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        prepared.write_models("publications", [Publication(id="W1", title="paper")])
        prepared.write_models("repo_links", [
            RepoLink(publication_id="W1", links=[CodeLink(url="https://github.com/org/repo")]),
        ])

        LinkRelevanceStage(prepared, raw).run()

        rows = {r.id: r for r in prepared.read_models("publications", Publication)}
        self.assertEqual(rows["W1"].processing["link_relevance"].status, ProcessingStatus.FAILED)
        link = next(prepared.read_models("repo_links", RepoLink)).links[0]
        self.assertEqual(link.classification_status, ClassificationStatus.FAILED)
        self.assertIsNone(link.is_relevant)
        [log] = list(self.db["llm_logs_link_relevance"].find({}))
        self.assertEqual(log["error"], "is_authors_artifact must be true, false, or null")

    @patch("pauk.pipeline.stages.link_relevance.llm_client")
    def test_link_relevance_logs_every_llm_call(self, llm_client):
        llm_client.return_value.chat_json.return_value = {
            "is_authors_artifact": True, "confidence": 0.9, "reason": "authors say so",
        }
        llm_client.return_value.last_response = {"choices": [{"message": {"content": "..."}}]}
        llm_client.return_value.last_usage = {"total_tokens": 42}
        llm_client.return_value.model = "test-model"
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        prepared.write_models("publications", [Publication(id="W1", title="paper")])
        prepared.write_models("repo_links", [
            RepoLink(publication_id="W1", links=[CodeLink(url="https://github.com/org/repo")]),
        ])
        LinkRelevanceStage(prepared, raw).run()

        [log] = list(self.db["llm_logs_link_relevance"].find({}))
        self.assertEqual(log["group"], "sample")
        self.assertIn("https://github.com/org/repo", log["prompt"])
        self.assertEqual(log["raw_response"], {"choices": [{"message": {"content": "..."}}]})
        self.assertEqual(log["parsed"], {"is_authors_artifact": True, "confidence": 0.9, "reason": "authors say so"})
        self.assertEqual(log["usage"], {"total_tokens": 42})
        self.assertIsNone(log["error"])
        self.assertEqual(log["context"], {"publication_id": "W1", "url": "https://github.com/org/repo"})

    @patch("pauk.pipeline.stages.link_relevance.llm_client")
    def test_link_relevance_reuses_already_classified_links_without_an_llm_call(self, llm_client):
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        prepared.write_models("publications", [Publication(id="W1", title="paper")])
        prepared.write_models("repo_links", [
            RepoLink(publication_id="W1", links=[CodeLink(
                url="https://github.com/asl/BandageNG", is_relevant=True,
                llm_confidence=1.0, llm_reason="repository_archived_by_this_deposit")]),
        ])
        result = LinkRelevanceStage(prepared, raw).run()
        self.assertEqual(result["publications"], 1)
        llm_client.return_value.chat_json.assert_not_called()
        publication = next(prepared.read_models("publications", Publication))
        self.assertTrue(publication.has_code)
        self.assertEqual(json.loads(publication.code_url), ["https://github.com/asl/BandageNG"])

    @patch("pauk.pipeline.stages.link_relevance.llm_client")
    def test_link_relevance_force_rejudges_llm_verdicts_but_not_the_archived_deposit(self, llm_client):
        llm_client.return_value.chat_json.return_value = {
            "is_authors_artifact": False, "confidence": 0.5, "reason": "re-judged",
        }
        llm_client.return_value.last_response = {"choices": []}
        llm_client.return_value.last_usage = None
        llm_client.return_value.model = "test-model"
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        prepared.write_models("publications", [Publication(id="W1", title="paper")])
        prepared.write_models("repo_links", [
            RepoLink(publication_id="W1", links=[
                CodeLink(url="https://github.com/asl/BandageNG", is_relevant=True,
                          llm_confidence=1.0, llm_reason="repository_archived_by_this_deposit"),
                CodeLink(url="https://github.com/org/repo", is_relevant=True,
                          llm_confidence=0.9, llm_reason="an earlier model's verdict"),
            ]),
        ])
        LinkRelevanceStage(prepared, raw, force=True).run()
        self.assertEqual(llm_client.return_value.chat_json.call_count, 1)
        links = {link.url: link for link in next(prepared.read_models("repo_links", RepoLink)).links}
        self.assertEqual(links["https://github.com/asl/BandageNG"].llm_reason,
                          "repository_archived_by_this_deposit")
        self.assertEqual(links["https://github.com/org/repo"].llm_reason, "re-judged")

    @patch("pauk.pipeline.stages.link_relevance.llm_client")
    def test_link_relevance_skips_ambiguous_url_and_rejudges_confirmed_url(self, llm_client):
        llm_client.return_value.chat_json.return_value = {
            "is_authors_artifact": True, "confidence": 0.9, "reason": "authors say so",
        }
        llm_client.return_value.last_response = {"choices": []}
        llm_client.return_value.last_usage = None
        llm_client.return_value.model = "test-model"
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        short_url = "https://github.com/KseniiaCheloshkina/cancer_"
        full_url = short_url + "breakpoints_hotspots_prediction_wide"
        prepared.write_models("publications", [Publication(
            id="W1",
            title="paper",
            has_code=True,
            code_url=json.dumps([short_url]),
        )])
        prepared.write_models("repo_links", [RepoLink(publication_id="W1", links=[
            CodeLink(
                url=short_url,
                occurrences=[LinkOccurrence(
                    source="pdf_text",
                    candidate_urls=[short_url, full_url],
                )],
                is_relevant=True,
                llm_confidence=0.85,
                llm_reason="old false positive",
            ),
            CodeLink(
                url=full_url,
                occurrences=[LinkOccurrence(
                    source="pdf_annotation",
                    candidate_urls=[full_url],
                    continuous=True,
                )],
                is_relevant=True,
                llm_confidence=0.95,
                llm_reason="old verdict",
            ),
        ])])

        LinkRelevanceStage(prepared, raw, force=True).run()

        llm_client.return_value.chat_json.assert_called_once()
        prompt = llm_client.return_value.chat_json.call_args.args[0]
        self.assertIn(f"URL: {full_url}", prompt)
        self.assertNotIn(f"URL: {short_url}\n", prompt)
        links = {link.url: link for link in next(
            prepared.read_models("repo_links", RepoLink)
        ).links}
        ambiguous = links[short_url]
        self.assertEqual(ambiguous.classification_status, ClassificationStatus.CLASSIFIED)
        self.assertIsNone(ambiguous.is_relevant)
        self.assertIsNone(ambiguous.llm_confidence)
        self.assertEqual(ambiguous.llm_reason, AMBIGUOUS_URL_REASON)
        self.assertEqual(links[full_url].llm_reason, "authors say so")
        publication = next(prepared.read_models("publications", Publication))
        self.assertEqual(json.loads(publication.code_url), [full_url])
        self.assertEqual(self.db["llm_logs_link_relevance"].count_documents({}), 1)

    @patch("pauk.pipeline.stages.link_relevance.llm_client")
    def test_link_relevance_marks_failed_when_the_llm_call_fails(self, llm_client):
        llm_client.return_value.chat_json.return_value = None
        llm_client.return_value.last_response = None
        llm_client.return_value.last_usage = None
        llm_client.return_value.model = "test-model"
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        prepared.write_models("publications", [Publication(id="W1", title="paper")])
        prepared.write_models("repo_links", [
            RepoLink(publication_id="W1", links=[CodeLink(url="https://github.com/org/repo")]),
        ])
        LinkRelevanceStage(prepared, raw).run()
        rows = {r.id: r for r in prepared.read_models("publications", Publication)}
        self.assertEqual(rows["W1"].processing["link_relevance"].status, ProcessingStatus.FAILED)
        link = next(prepared.read_models("repo_links", RepoLink)).links[0]
        self.assertEqual(link.classification_status, ClassificationStatus.FAILED)
        self.assertIsNone(link.is_relevant)

    @patch("pauk.pipeline.stages.link_relevance.llm_client")
    def test_link_relevance_force_failure_clears_the_stale_verdict_for_retry(self, llm_client):
        llm_client.return_value.chat_json.return_value = None
        llm_client.return_value.last_response = None
        llm_client.return_value.last_usage = None
        llm_client.return_value.model = "test-model"
        llm_client.return_value.last_error = "temporary failure"
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        prepared.write_models("publications", [Publication(
            id="W1",
            title="paper",
            has_code=True,
            code_url='["https://github.com/org/repo"]',
        )])
        prepared.write_models("repo_links", [
            RepoLink(publication_id="W1", links=[CodeLink(
                url="https://github.com/org/repo",
                is_relevant=True,
                llm_confidence=0.9,
                llm_reason="old verdict",
            )]),
        ])

        LinkRelevanceStage(prepared, raw, force=True).run()

        link = next(prepared.read_models("repo_links", RepoLink)).links[0]
        self.assertEqual(link.classification_status, ClassificationStatus.FAILED)
        self.assertIsNone(link.is_relevant)
        self.assertIsNone(link.llm_confidence)
        self.assertIsNone(link.llm_reason)
        publication = next(prepared.read_models("publications", Publication))
        self.assertTrue(publication.has_code)
        self.assertEqual(publication.code_url, '["https://github.com/org/repo"]')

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


class HarvestAccountsTest(unittest.TestCase):
    """The people a repository is collected from, for the matcher to score."""

    OWNER_PAYLOAD = {
        "html_url": "https://github.com/org/repo", "name": "repo", "id": 1,
        "owner": {"login": "alice", "type": "User"},
    }

    def run_stage(self, github_client, *, contributors=(), commits=(), users=None):
        github_client.return_value.get_repository.return_value = self.OWNER_PAYLOAD
        github_client.return_value.has_readme.return_value = True
        github_client.return_value.contributors.return_value = list(contributors)
        github_client.return_value.commits.return_value = list(commits)
        github_client.return_value.get_users.side_effect = lambda logins: {
            login: (users or {}).get(login, {"login": login}) for login in logins
        }
        db = mongomock.MongoClient()["pauk_test"]
        prepared = PreparedStore(db, "sample")
        raw = RawStore(db, "sample")
        prepared.write_models("repo_links", [
            RepoLink(publication_id="W1", links=[CodeLink(url="https://github.com/org/repo")]),
        ])
        RepositoriesStage(prepared, raw).run()
        RepoPeopleStage(prepared, raw).run()
        repos = list(prepared.read_models("repositories", Repository))
        profiles = {p.login: p for p in prepared.read_models("github_profiles", GitHubProfile)}
        return repos[0], profiles

    @staticmethod
    def commit(login, email, name):
        return {"author": {"login": login}, "commit": {"author": {"email": email, "name": name}}}

    def test_owner_and_contributors_become_candidates(self, ):
        repo, profiles = self.run_stage_wrapper(
            contributors=[{"login": "bob", "type": "User"}],
        )
        self.assertEqual(repo.contributors, ["alice", "bob"])
        self.assertEqual(sorted(profiles), ["alice", "bob"])
        self.assertEqual(profiles["bob"].repos, ["https://github.com/org/repo"])

    def test_commit_identities_land_on_the_account(self):
        repo, profiles = self.run_stage_wrapper(
            contributors=[{"login": "bob", "type": "User"}],
            commits=[self.commit("bob", "Bob@Example.com", "Bob Ivanov"),
                     self.commit("bob", "bob@itmo.ru", "Bob Ivanov")],
        )
        self.assertEqual(profiles["bob"].emails, ["bob@example.com", "bob@itmo.ru"])
        self.assertEqual(profiles["bob"].commit_names, ["Bob Ivanov"])

    def test_a_noreply_address_identifies_nobody(self):
        _, profiles = self.run_stage_wrapper(
            contributors=[{"login": "bob", "type": "User"}],
            commits=[self.commit("bob", "1234+bob@users.noreply.github.com", "Bob")],
        )
        self.assertEqual(profiles["bob"].emails, [])

    def test_bots_and_organizations_are_not_people(self):
        repo, profiles = self.run_stage_wrapper(
            contributors=[{"login": "dependabot[bot]", "type": "Bot"},
                          {"login": "some-org", "type": "Organization"},
                          {"login": "bob", "type": "User"}],
        )
        self.assertEqual(repo.contributors, ["alice", "bob"])

    def test_profile_fields_are_kept_for_the_matcher(self):
        _, profiles = self.run_stage_wrapper(
            contributors=[{"login": "bob", "type": "User"}],
            users={"bob": {"name": "Boris Ivanov", "company": "ITMO University",
                           "location": "Saint Petersburg", "bio": "researcher",
                           "email": "boris@itmo.ru"}},
        )
        profile = profiles["bob"]
        self.assertEqual((profile.name, profile.company, profile.location), (
            "Boris Ivanov", "ITMO University", "Saint Petersburg"))
        self.assertEqual(profile.emails, ["boris@itmo.ru"])

    def test_an_owner_of_two_repositories_keeps_what_both_revealed(self):
        # The owner profile is built from the repository payload, whose
        # nested owner carries only a login and a type. Writing it over the
        # profile instead of merging drops the emails, names and repository
        # list the same person left on every repository walked before.
        db = mongomock.MongoClient()["pauk_test"]
        prepared = PreparedStore(db, "sample")
        raw = RawStore(db, "sample")
        prepared.write_models("repo_links", [
            RepoLink(publication_id="W1", links=[
                CodeLink(url="https://github.com/alice/first"),
                CodeLink(url="https://github.com/alice/second"),
            ]),
        ])
        with patch("pauk.pipeline.stages.repositories.GitHubClient") as client, \
                patch("pauk.pipeline.stages.repo_people.GitHubClient", client):
            client.return_value.get_repository.side_effect = lambda owner, name: {
                "html_url": f"https://github.com/{owner}/{name}", "name": name, "id": 1 if name == "first" else 2,
                "owner": {"login": "alice", "type": "User"}}
            client.return_value.has_readme.return_value = True
            client.return_value.contributors.return_value = []
            client.return_value.commits.side_effect = lambda owner, name, pages: [
                self.commit("alice", f"alice@{name}.org", "Alice Ivanova")]
            client.return_value.get_users.return_value = {"alice": {"name": "Alice Ivanova"}}
            RepositoriesStage(prepared, raw).run()
            RepoPeopleStage(prepared, raw).run()
        profile = {p.login: p for p in prepared.read_models("github_profiles", GitHubProfile)}["alice"]
        self.assertEqual(profile.emails, ["alice@first.org", "alice@second.org"])
        self.assertEqual(profile.repos, ["https://github.com/alice/first",
                                         "https://github.com/alice/second"])

    def test_a_failing_contributor_call_keeps_the_repository(self):
        # GitHub answers 403 on repositories it has not analysed. That fails
        # repo_people alone: the metadata the repositories stage already fetched
        # keeps its completed status, and the two halves record their state
        # separately.
        with patch("pauk.pipeline.stages.repositories.GitHubClient") as client, \
                patch("pauk.pipeline.stages.repo_people.GitHubClient", client):
            client.return_value.contributors.side_effect = RuntimeError("403")
            repo, _profiles = self.run_stage(client)
        self.assertEqual(repo.github_id, 1)
        self.assertEqual(repo.contributors, [])
        self.assertEqual(repo.processing["repositories"].status, ProcessingStatus.COMPLETED)
        self.assertEqual(repo.processing["repo_people"].status, ProcessingStatus.FAILED)

    def run_stage_wrapper(self, **kwargs):
        # Both stages build their own client; one mock stands in for both.
        with patch("pauk.pipeline.stages.repositories.GitHubClient") as client, \
                patch("pauk.pipeline.stages.repo_people.GitHubClient", client):
            return self.run_stage(client, **kwargs)


class AccountTypeSpellingTest(unittest.TestCase):
    """The account type reaches _is_person in two spellings.

    The stage passes what GitHub answered ("User", "Organization"); a stored
    GitHubProfile keeps it lowercased. Comparing exactly would make
    scripts/harvest_orphan_repos.py drop every owner whose profile is already
    in the database.
    """

    def test_both_spellings_of_a_user_are_a_person(self):
        self.assertTrue(_is_person("alice", "User"))
        self.assertTrue(_is_person("alice", "user"))

    def test_both_spellings_of_an_organization_are_not(self):
        self.assertFalse(_is_person("some-lab", "Organization"))
        self.assertFalse(_is_person("some-lab", "organization"))

    def test_an_unknown_type_is_still_taken_for_a_person(self):
        self.assertTrue(_is_person("alice", None))

    def test_a_bot_is_never_a_person(self):
        self.assertFalse(_is_person("dependabot[bot]", "user"))

    def test_the_owner_is_kept_when_the_type_came_from_a_stored_profile(self):
        # The call harvest_orphan_repos makes: the profile is already in the
        # database, so the type arrives lowercased.
        db = mongomock.MongoClient()["pauk_test"]
        stage = RepoPeopleStage(PreparedStore(db, "sample"), RawStore(db, "sample"))
        repo = Repository(id="github_alice_tool", name="tool",
                          url="https://github.com/alice/tool", owner_login="alice")
        client = Mock()
        client.contributors.return_value = []
        client.commits.return_value = []
        client.get_users.return_value = {"alice": {"login": "alice", "type": "User"}}
        # The type is read off the stored profile rather than passed in.
        profiles = {"github_alice": GitHubProfile(id="github_alice", login="alice",
                                                  type="user")}
        stage._harvest(client, repo, "alice", "tool", profiles)
        self.assertEqual(repo.contributors, ["alice"])


class OrganizationOwnerProfileTest(unittest.TestCase):
    """An organization owner gets a real profile, not just the owner stub."""

    URL = "https://github.com/some-lab/tool"

    def run_stage(self, github_client, owner_type, *, user_payload=None, repos=1):
        github_client.return_value.get_repository.side_effect = [
            {"html_url": f"https://github.com/some-lab/tool{i or ''}",
             "name": f"tool{i or ''}", "id": i + 1,
             "owner": {"login": "some-lab", "type": owner_type}}
            for i in range(repos)
        ]
        github_client.return_value.has_readme.return_value = True
        github_client.return_value.contributors.return_value = []
        github_client.return_value.commits.return_value = []
        github_client.return_value.get_users.side_effect = lambda logins: {
            login: user_payload or {} for login in logins
        }
        db = mongomock.MongoClient()["pauk_test"]
        prepared = PreparedStore(db, "sample")
        prepared.write_models("repo_links", [
            RepoLink(publication_id=f"W{i}", links=[
                CodeLink(url=f"https://github.com/some-lab/tool{i or ''}")])
            for i in range(repos)
        ])
        RepositoriesStage(prepared, RawStore(db, "sample")).run()
        return github_client.return_value, {
            p.login: p for p in prepared.read_models("github_profiles", GitHubProfile)}

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_an_organization_profile_is_filled_in(self, github_client):
        # The nested owner object carries no name or location, and the people
        # stage skips organizations, so without this the fields social_graph
        # reads would never be populated.
        _, profiles = self.run_stage(github_client, "Organization", user_payload={
            "name": "Some Lab", "description": "a lab at ITMO University",
            "location": "Saint Petersburg", "type": "Organization"})
        self.assertEqual(profiles["some-lab"].name, "Some Lab")
        self.assertEqual(profiles["some-lab"].description, "a lab at ITMO University")
        self.assertEqual(profiles["some-lab"].location, "Saint Petersburg")

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_the_organization_is_fetched_once_however_many_repositories(self, github_client):
        client, _ = self.run_stage(github_client, "Organization", repos=3,
                                   user_payload={"name": "Some Lab"})
        client.get_users.assert_called_once()
        self.assertEqual(list(client.get_users.call_args.args[0]), ["some-lab"])

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_organization_batch_retries_only_the_unfilled_owner(self, github_client):
        db = mongomock.MongoClient()["pauk_test"]
        prepared, raw = PreparedStore(db, "sample"), RawStore(db, "sample")
        owners = ["first-lab", "second-lab", "first-lab"]
        prepared.write_models("repo_links", [
            RepoLink(publication_id=f"W{i}", links=[CodeLink(url=f"https://github.com/{owner}/tool{i}")])
            for i, owner in enumerate(owners)
        ])
        client = github_client.return_value
        client.get_repository.side_effect = [
            {"html_url": f"https://github.com/{owner}/tool{i}", "name": f"tool{i}", "id": i + 1,
             "owner": {"login": owner, "type": "Organization"}}
            for i, owner in enumerate(owners)
        ]
        client.has_readme.return_value = True
        failure = HttpRequestError("POST", "https://api.github.com/graphql", status_code=502)
        requested = []

        def profiles(logins):
            requested.append(list(logins))
            return ({"first-lab": {"name": "First Lab"}, "second-lab": failure}
                    if len(requested) == 1 else {"second-lab": {"name": "Second Lab"}})

        client.get_users.side_effect = profiles
        stage = RepositoriesStage(prepared, raw)
        with self.assertLogs("pauk.pipeline.stages.repositories", level="WARNING"):
            stage.run()
        before = {row.login: row for row in prepared.read_models("github_profiles", GitHubProfile)}
        self.assertTrue(before["first-lab"].profile_fetched)
        self.assertFalse(before["second-lab"].profile_fetched)

        stage.run()

        self.assertEqual(requested, [["first-lab", "second-lab"], ["second-lab"]])
        self.assertEqual(client.get_repository.call_count, 3)
        after = {row.login: row for row in prepared.read_models("github_profiles", GitHubProfile)}
        self.assertTrue(after["second-lab"].profile_fetched)
        self.assertEqual(after["second-lab"].name, "Second Lab")
        self.assertEqual(len(list(raw.read("github_user"))), 2)

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_a_personal_owner_is_left_to_the_harvest(self, github_client):
        # Only organizations are fetched here. A user owning the repository is
        # a contributor candidate, and RepoPeopleStage fetches them with
        # everyone else.
        client, _ = self.run_stage(github_client, "User")
        client.get_users.assert_not_called()


class OwnerProfileIsFetchedTest(unittest.TestCase):
    """The owner stub must not pass for a fetched profile.

    `repositories` writes a GitHubProfile for the owner out of the nested
    owner object, which carries a login, a URL and a type. `repo_people`
    then decides whether GET /users/{login} is still worth a call, and that
    decision must not rest on `html_url`, which the stub also has.
    """

    PAYLOAD = {"html_url": "https://github.com/alice/tool", "name": "tool", "id": 1,
               "owner": {"login": "alice", "type": "User",
                         "html_url": "https://github.com/alice"}}
    USER = {"login": "alice", "type": "User", "name": "Alice Ivanova",
            "email": "alice@itmo.ru", "location": "Saint Petersburg"}

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        self.prepared = PreparedStore(self.db, "sample")
        self.raw = RawStore(self.db, "sample")
        self.prepared.write_models("repo_links", [
            RepoLink(publication_id="W1",
                     links=[CodeLink(url="https://github.com/alice/tool")])])

    def _run_both_stages(self):
        with patch("pauk.pipeline.stages.repositories.GitHubClient") as client:
            client.return_value.get_repository.return_value = self.PAYLOAD
            client.return_value.has_readme.return_value = True
            client.return_value.get_user.return_value = self.USER
            RepositoriesStage(self.prepared, self.raw).run()
        with patch("pauk.pipeline.stages.repo_people.GitHubClient") as client:
            client.return_value.contributors.return_value = [
                {"login": "alice", "type": "User"}]
            client.return_value.commits.return_value = []
            client.return_value.get_users.return_value = {"alice": self.USER}
            RepoPeopleStage(self.prepared, self.raw).run()
            calls = client.return_value.get_users.call_count
        return calls, {p.login: p
                       for p in self.prepared.read_models("github_profiles", GitHubProfile)}

    def test_the_owner_behind_a_stub_is_still_fetched(self):
        calls, profiles = self._run_both_stages()
        self.assertEqual(calls, 1)
        self.assertEqual(profiles["alice"].name, "Alice Ivanova")
        self.assertEqual(profiles["alice"].location, "Saint Petersburg")
        self.assertIn("alice@itmo.ru", profiles["alice"].emails)

    def test_a_fetched_profile_is_not_fetched_again(self):
        self._run_both_stages()
        # The marker is what the second run reads; the point of the gate is
        # that a known account costs no call at all.
        calls, profiles = self._run_both_stages()
        self.assertEqual(calls, 0)
        self.assertTrue(profiles["alice"].profile_fetched)

    def test_a_profile_without_the_marker_is_fetched_despite_its_fields(self):
        self.prepared.write_models("github_profiles", [
            GitHubProfile(id="github_alice", login="alice", name="Alice Ivanova",
                          html_url="https://github.com/alice", type="user",
                          emails=["commit@example.org"], commit_names=["Commit Name"])])
        calls, _ = self._run_both_stages()
        self.assertEqual(calls, 1)

    def test_a_failed_fetch_leaves_the_account_open_for_another_attempt(self):
        # An ordinary rerun must retry even when commit identities are present.
        with patch("pauk.pipeline.stages.repositories.GitHubClient") as client:
            client.return_value.get_repository.return_value = self.PAYLOAD
            client.return_value.has_readme.return_value = True
            client.return_value.get_user.return_value = {}
            RepositoriesStage(self.prepared, self.raw).run()
        with patch("pauk.pipeline.stages.repo_people.GitHubClient") as client:
            client.return_value.contributors.return_value = [
                {"login": "alice", "type": "User"}]
            client.return_value.commits.return_value = [
                {"author": {"login": "alice"},
                 "commit": {"author": {"name": "Alice", "email": "alice@example.org"}}}]
            client.return_value.get_users.return_value = {
                "alice": HttpRequestError("POST", "https://api.github.com/graphql", status_code=502),
            }
            RepoPeopleStage(self.prepared, self.raw).run()
        profiles = {p.login: p
                    for p in self.prepared.read_models("github_profiles", GitHubProfile)}
        self.assertFalse(profiles["alice"].profile_fetched)
        repo = next(self.prepared.read_models("repositories", Repository))
        self.assertEqual(repo.processing["repo_people"].status, ProcessingStatus.FAILED)
        self.assertIn("502", repo.processing["repo_people"].error)

        with patch("pauk.pipeline.stages.repo_people.GitHubClient") as client:
            client.return_value.contributors.return_value = [
                {"login": "alice", "type": "User"}]
            client.return_value.commits.return_value = []
            client.return_value.get_users.return_value = {"alice": self.USER}
            RepoPeopleStage(self.prepared, self.raw).run()
            self.assertEqual(list(client.return_value.get_users.call_args.args[0]), ["alice"])
        profiles = {p.login: p
                    for p in self.prepared.read_models("github_profiles", GitHubProfile)}
        self.assertTrue(profiles["alice"].profile_fetched)
        self.assertEqual(profiles["alice"].name, "Alice Ivanova")


class CanonicalRekeyAliasTest(unittest.TestCase):
    """Re-keying a row to its canonical id must leave the old id behind.

    `merged_ids` is the alias table the graph loader re-folds edges through
    (`graph/jsonl_loader.py`). An id dropped here is an edge that never
    reaches the surviving node.
    """

    CANON = {"html_url": "https://github.com/alice/tool", "name": "tool", "id": 1,
             "owner": {"login": "alice", "type": "User"}}

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        self.prepared = PreparedStore(self.db, "sample")
        self.raw = RawStore(self.db, "sample")

    def _run(self, rows):
        self.prepared.write_models("repositories", rows)
        with patch("pauk.pipeline.stages.repositories.GitHubClient") as client:
            client.return_value.get_repository.return_value = self.CANON
            client.return_value.has_readme.return_value = True
            client.return_value.get_user.return_value = {}
            RepositoriesStage(self.prepared, self.raw).run()
        return list(self.prepared.read_models("repositories", Repository))

    def test_a_renamed_row_keeps_its_old_id(self):
        # No duplicate involved: GitHub redirects the old name, so the single
        # stored row is re-keyed and its id would otherwise be overwritten.
        rows = self._run([Repository(id="github_alice_oldname", name="oldname",
                                     url="https://github.com/alice/oldname")])
        self.assertEqual([row.id for row in rows], ["github_alice_tool"])
        self.assertEqual(rows[0].merged_ids, ["github_alice_oldname"])

    def test_a_row_folded_by_canonical_id_leaves_every_alias_behind(self):
        rows = self._run([
            Repository(id="github_alice_oldname", name="oldname",
                       url="https://github.com/alice/oldname",
                       merged_ids=["github_alice_ancient"], publication_ids=["W1"]),
            Repository(id="github_alice_older", name="older",
                       url="https://github.com/alice/older",
                       merged_ids=["github_alice_prehistoric"], publication_ids=["W2"]),
        ])
        self.assertEqual([row.id for row in rows], ["github_alice_tool"])
        self.assertEqual(sorted(rows[0].merged_ids), [
            "github_alice_ancient", "github_alice_older",
            "github_alice_oldname", "github_alice_prehistoric"])
        self.assertEqual(sorted(rows[0].publication_ids), ["W1", "W2"])

    def test_the_canonical_id_is_never_its_own_alias(self):
        rows = self._run([
            Repository(id="github_alice_tool", name="tool",
                       url="https://github.com/alice/tool"),
            Repository(id="github_alice_oldname", name="oldname",
                       url="https://github.com/alice/oldname",
                       merged_ids=["github_alice_tool"]),
        ])
        self.assertEqual([row.id for row in rows], ["github_alice_tool"])
        self.assertNotIn("github_alice_tool", rows[0].merged_ids)
        self.assertIn("github_alice_oldname", rows[0].merged_ids)


class ImplementsFromRelevanceTest(unittest.TestCase):
    """publication_ids, and so the IMPLEMENTS edge, follows link_relevance."""

    # The owner here must match the URL's: the stage re-keys each row to
    # github_{owner}_{name} taken from the fetched payload.
    PAYLOAD = {"html_url": "https://github.com/org/repo", "name": "repo", "id": 1,
               "owner": {"login": "org", "type": "Organization"}}
    REPO_ID = "github_org_repo"
    URL = "https://github.com/org/repo"

    def run_stage(self, github_client, rows):
        github_client.return_value.get_repository.return_value = self.PAYLOAD
        github_client.return_value.has_readme.return_value = True
        github_client.return_value.contributors.return_value = []
        github_client.return_value.commits.return_value = []
        db = mongomock.MongoClient()["pauk_test"]
        prepared = PreparedStore(db, "sample")
        prepared.write_models("repo_links", rows)
        RepositoriesStage(prepared, RawStore(db, "sample")).run()
        return {repo.id: repo for repo in prepared.read_models("repositories", Repository)}

    def link(self, publication, is_relevant):
        return RepoLink(publication_id=publication,
                        links=[CodeLink(url=self.URL, is_relevant=is_relevant)])

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_a_tool_the_paper_merely_cites_is_not_implemented(self, github_client):
        repos = self.run_stage(github_client, [self.link("W1", False)])
        self.assertEqual(repos[self.REPO_ID].publication_ids, [])

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_the_citation_survives_even_when_the_claim_does_not(self, github_client):
        repos = self.run_stage(github_client, [self.link("W1", False)])
        self.assertEqual(repos[self.REPO_ID].cited_urls, [self.URL])

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_the_authors_own_code_is_implemented(self, github_client):
        repos = self.run_stage(github_client, [self.link("W1", True)])
        self.assertEqual(repos[self.REPO_ID].publication_ids, ["W1"])

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_an_unjudged_link_is_not_implemented(self, github_client):
        repos = self.run_stage(github_client, [self.link("W1", None)])
        self.assertEqual(repos[self.REPO_ID].publication_ids, [])

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_a_classified_uncertain_link_is_only_a_citation(self, github_client):
        row = RepoLink(publication_id="W1", links=[CodeLink(
            url=self.URL,
            classification_status=ClassificationStatus.CLASSIFIED,
            is_relevant=None,
            llm_confidence=0.3,
            llm_reason="insufficient context",
        )])

        repository = self.run_stage(github_client, [row])[self.REPO_ID]

        self.assertEqual(repository.publication_ids, [])
        self.assertEqual(repository.cited_urls, [self.URL])

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_only_the_paper_whose_code_it_is_makes_a_claim(self, github_client):
        repos = self.run_stage(github_client, [self.link("W1", False), self.link("W2", True)])
        self.assertEqual(repos[self.REPO_ID].publication_ids, ["W2"])

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_one_relevant_link_is_enough_within_a_publication(self, github_client):
        rows = [RepoLink(publication_id="W1", links=[
            CodeLink(url=self.URL, is_relevant=False),
            CodeLink(url=self.URL, is_relevant=True),
        ])]
        repos = self.run_stage(github_client, rows)
        self.assertEqual(repos[self.REPO_ID].publication_ids, ["W1"])


class CollectOccurrencesTest(unittest.TestCase):
    def test_keeps_distinct_occurrences_within_one_text(self):
        text = (
            "first https://github.com/org/repo "
            + "x" * 1200
            + " second https://github.com/org/repo again"
        )
        found = _occurrences_in_text(text, page_number=5)
        self.assertEqual(list(found), ["https://github.com/org/repo"])
        occurrences = found["https://github.com/org/repo"]
        self.assertEqual(len(occurrences), 2)
        self.assertEqual([occurrence.page_number for occurrence in occurrences], [5, 5])
        self.assertLess(occurrences[0].text_start, occurrences[1].text_start)

    def test_collect_merges_abstract_and_pages_in_order(self):
        # pdf_page_occurrences is a list of per-page dicts (what _extract_pdf
        # would hand back), not raw page text - build them the same way.
        occurrences = _collect_occurrences(
            "https://github.com/org/repo",
            [
                _occurrences_in_text("nothing here", 1),
                _occurrences_in_text("https://github.com/org/repo again", 2),
                _occurrences_in_text("https://github.com/other/x", 3),
            ],
        )
        self.assertEqual([o.page_number for o in occurrences["https://github.com/org/repo"]], [None, 2])
        self.assertEqual([o.page_number for o in occurrences["https://github.com/other/x"]], [3])


class GithubUrlRegexTest(unittest.TestCase):
    def test_long_owner_without_repo_does_not_backtrack(self):
        script = (
            "from pauk.pipeline.stages.code_links import GITHUB_URL; "
            "assert GITHUB_URL.search('github.com/' + 'a' * 200000 + ' end') is None"
        )
        subprocess.run([sys.executable, "-c", script], check=True, timeout=10, capture_output=True)

    def test_long_owner_only_urls_do_not_block_later_repository_links(self):
        # A subprocess bounds a regex hang without leaving the test runner blocked.
        script = (
            "import json\n"
            "from pauk.pipeline.stages.code_links import _occurrences_in_text\n"
            "owners = ['a' * 4096, 'a' * 4096 + '-\\n' + 'b' * 4096, 'a_' * 2048]\n"
            "print(json.dumps([list(_occurrences_in_text(\n"
            "    'https://github.com/' + owner + '\\nhttps://github.com/org/repo', None\n"
            ")) for owner in owners]))\n"
        )
        try:
            result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True,
                                    check=True, timeout=10, cwd=Path(__file__).resolve().parents[2])
        except subprocess.TimeoutExpired:
            self.fail("GitHub URL matching hung on an owner-only URL")
        self.assertEqual(json.loads(result.stdout), [["https://github.com/org/repo"]] * 3)

    def test_matches_bare_domain_without_scheme(self):
        found = _occurrences_in_text("code at github.com/org/repo, see paper", None)
        self.assertEqual(list(found), ["https://github.com/org/repo"])

    def test_matches_bare_www_without_scheme(self):
        found = _occurrences_in_text("mirror: www.github.com/org/repo", None)
        self.assertEqual(list(found), ["https://github.com/org/repo"])

    def test_does_not_match_inside_a_longer_hostname(self):
        # "github.com" glued onto a preceding word/dot isn't a github.com host.
        found = _occurrences_in_text("see mygithub.com/org/repo and sub.github.com/org/repo", None)
        self.assertEqual(found, {})

    def test_truncates_a_deep_path_to_owner_repo(self):
        found = _occurrences_in_text("full path: https://github.com/org/repo/blob/main/README.md", None)
        self.assertEqual(list(found), ["https://github.com/org/repo"])

    def test_strips_assorted_trailing_punctuation(self):
        found = _occurrences_in_text("(see https://github.com/org/repo), it works!", None)
        self.assertEqual(list(found), ["https://github.com/org/repo"])

    def test_rejoins_a_repo_name_split_by_a_hyphenated_line_wrap(self):
        text = "https://github.com/org/detec-\ntron2 rocks"
        found = _occurrences_in_text(text, None)
        self.assertEqual(list(found), ["https://github.com/org/detectron2", "https://github.com/org/detec-tron2"])

    def test_rejoins_an_owner_name_split_by_a_hyphenated_line_wrap(self):
        text = "https://github.com/facebook-\nresearch/detectron2 is great"
        found = _occurrences_in_text(text, None)
        self.assertEqual(list(found), ["https://github.com/facebookresearch/detectron2",
                                       "https://github.com/facebook-research/detectron2"])

    def test_does_not_glue_the_next_sentence_onto_a_url_at_a_plain_line_break(self):
        # No hyphen at the break: nothing distinguishes a mid-URL wrap from an
        # ordinary sentence boundary, so this must NOT extend into "Not a link".
        text = "our code is at github.com/org/repo.\nNot a link: mygithub.com/should/not/match"
        found = _occurrences_in_text(text, None)
        self.assertEqual(list(found), ["https://github.com/org/repo"])

    def test_strips_a_sentence_glued_with_no_separator_at_all(self):
        # No newline anywhere here - a PDF kerning/footnote artifact renders
        # the next sentence with zero gap after the URL.
        found = _occurrences_in_text("Available at https://github.com/org/repo.We evaluate it next.", None)
        self.assertEqual(list(found), ["https://github.com/org/repo"])

    def test_strips_a_footnote_number_glued_after_a_period(self):
        found = _occurrences_in_text("Code: https://github.com/org/repo.12 citations so far.", None)
        self.assertEqual(list(found), ["https://github.com/org/repo"])

    def test_keeps_a_bare_trailing_digit_with_no_period(self):
        # Unsolvable ambiguity: a GitHub repo name can genuinely end in a digit
        # (detectron2), so this is left alone.
        found = _occurrences_in_text("Our tool https://github.com/org/repo1 does the job.", None)
        self.assertEqual(list(found), ["https://github.com/org/repo1"])

    def test_does_not_catch_a_url_wrapped_with_no_hyphen(self):
        # The accepted trade-off: safer than gluing unrelated text onto a match.
        found = _occurrences_in_text("code at https://github.com/org/\nrepo for details", None)
        self.assertEqual(found, {})


class NormalizeLigaturesTest(unittest.TestCase):
    def test_decomposes_common_ligatures(self):
        self.assertEqual(_normalize_ligatures("caﬀe"), "caffe")
        self.assertEqual(_normalize_ligatures("eﬃcient"), "efficient")

    def test_two_ligature_variants_of_the_same_repo_collapse_to_one_url(self):
        # PDF fonts render "ff" as one glyph (U+FB00), which \w matches as a
        # letter, so "caﬀe" and "caffe" must resolve to one repo (seen in a real
        # paper, arXiv:1512.02325).
        text = "See https://github.com/weiliu89/caﬀe and also https://github.com/weiliu89/caffe."
        found = _occurrences_in_text(_normalize_ligatures(text), None)
        self.assertEqual(list(found), ["https://github.com/weiliu89/caffe"])


class UnlinkedRepositoriesTest(unittest.TestCase):
    """Rows that arrived without a repo_links line behind them.

    A curated import writes the Repository straight into the collection, so a
    work list built only from repo_links can never reach it again.
    """

    PAYLOAD = {
        "html_url": "https://github.com/org/curated", "name": "curated", "id": 7,
        "owner": {"login": "org", "type": "Organization"}, "language": "Python",
        "topics": ["ml"], "stargazers_count": 3,
    }

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        self.prepared = PreparedStore(self.db, "sample")
        self.raw = RawStore(self.db, "sample")

    def _client(self, github_client):
        github_client.return_value.get_repository.return_value = self.PAYLOAD
        github_client.return_value.has_readme.return_value = True
        github_client.return_value.contributors.return_value = []
        github_client.return_value.commits.return_value = []
        # The owner in PAYLOAD is an organization, which the stage fetches.
        github_client.return_value.get_user.return_value = {}
        return github_client

    def _row(self):
        return {row.id: row for row in self.prepared.read_models("repositories", Repository)}

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_row_without_a_link_is_still_enriched(self, github_client):
        self._client(github_client)
        self.prepared.write_models("repositories", [
            Repository(id="github_org_curated", name="curated",
                       url="https://github.com/org/curated"),
        ])
        RepositoriesStage(self.prepared, self.raw).run()
        row = self._row()["github_org_curated"]
        self.assertEqual(row.language, "Python")
        self.assertEqual(row.topics, ["ml"])
        self.assertEqual(row.processing["repositories"].status, ProcessingStatus.COMPLETED)

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_a_completed_row_is_left_alone_until_forced(self, github_client):
        self._client(github_client)
        self.prepared.write_models("repositories", [
            Repository(id="github_org_curated", name="curated",
                       url="https://github.com/org/curated"),
        ])
        RepositoriesStage(self.prepared, self.raw).run()
        self.assertEqual(github_client.return_value.get_repository.call_count, 1)

        RepositoriesStage(self.prepared, self.raw).run()
        self.assertEqual(github_client.return_value.get_repository.call_count, 1)

        RepositoriesStage(self.prepared, self.raw, force=True).run()
        self.assertEqual(github_client.return_value.get_repository.call_count, 2)

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_a_linked_row_is_not_fetched_twice_by_the_second_pass(self, github_client):
        self._client(github_client)
        self.prepared.write_models("repo_links", [
            RepoLink(publication_id="W1",
                     links=[CodeLink(url="https://github.com/org/curated")]),
        ])
        RepositoriesStage(self.prepared, self.raw).run()
        self.assertEqual(github_client.return_value.get_repository.call_count, 1)

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_a_row_whose_url_is_not_a_github_repository_is_skipped(self, github_client):
        self._client(github_client)
        self.prepared.write_models("repositories", [
            Repository(id="gitlab_org_thing", name="thing",
                       url="https://gitlab.com/org/thing"),
        ])
        RepositoriesStage(self.prepared, self.raw).run()
        self.assertEqual(github_client.return_value.get_repository.call_count, 0)

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_a_row_whose_url_was_rewritten_is_not_fetched_twice(self, github_client):
        """A rename redirects the fetch, and the row keeps the canonical URL.

        The failure comes later, so the row still needs an attempt, and the
        second pass, keyed by `repo.url`, must recognise it as one already made.
        """
        self._client(github_client)
        github_client.return_value.get_repository.return_value = {
            **self.PAYLOAD, "html_url": "https://github.com/org/renamed", "name": "renamed",
        }
        github_client.return_value.has_readme.side_effect = HttpRequestError(
            "GET", "https://api.github.com/repos/org/curated/readme", status_code=502,
        )
        self.prepared.write_models("repositories", [
            Repository(id="github_org_curated", name="curated",
                       url="https://github.com/org/curated"),
        ])
        self.prepared.write_models("repo_links", [
            RepoLink(publication_id="W1",
                     links=[CodeLink(url="https://github.com/org/curated")]),
        ])
        RepositoriesStage(self.prepared, self.raw).run()
        self.assertEqual(github_client.return_value.get_repository.call_count, 1)

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_renamed_repository_has_one_attempt_in_progress_total(self, github_client):
        self._client(github_client)
        old_url = "https://github.com/nccr-itmo/FEDOT"
        current_url = "https://github.com/aimclub/FEDOT"
        github_client.return_value.get_repository.return_value = {
            **self.PAYLOAD, "html_url": current_url, "name": "FEDOT",
            "owner": {"login": "aimclub", "type": "User"},
        }
        self.prepared.write_models("repositories", [
            Repository(id="github_nccr-itmo_fedot", name="FEDOT", url=current_url, github_id=7),
        ])
        self.prepared.write_models("repo_links", [
            RepoLink(publication_id=work, links=[CodeLink(
                url=url, repository_github_id=7 if url == current_url else None,
            )])
            for work, url in [("W1", old_url), ("W2", old_url), ("W3", current_url)]
        ])
        reports = []
        result = RepositoriesStage(
            self.prepared, self.raw, force=True, on_progress=lambda *args: reports.append(args),
        ).run()

        github_client.return_value.get_repository.assert_called_once_with("nccr-itmo", "fedot")
        github_client.return_value.prefetch_repositories.assert_called_once_with([("nccr-itmo", "fedot")])
        self.assertEqual(result["repositories"], 1)
        self.assertEqual(reports[-1][1:], (1, 1))

    def _completed_renamed_repository(self, *, rekeyed=False):
        old_url = "https://github.com/old/FEDOT"
        repository = Repository(
            id="github_new_fedot" if rekeyed else "github_old_fedot",
            name="FEDOT", url="https://github.com/new/FEDOT", owner_login="new", github_id=7,
            description="Saved description", language="Python", has_readme=True,
            publication_ids=["W1"], contributors=["P1"], department_ids=["D1"],
            merged_ids=["github_old_fedot"] if rekeyed else [],
            processing={"repositories": ProcessingState(
                status=ProcessingStatus.COMPLETED, attempts=4, result_count=1,
            )},
        )
        link = RepoLink(publication_id="W2", links=[CodeLink(url=old_url, is_relevant=True)])
        self.prepared.write_models("repositories", [repository])
        self.prepared.write_models("repo_links", [link])
        return repository, link

    def _assert_saved_metadata(self, original):
        saved = next(self.prepared.read_models("repositories", Repository))
        self.assertEqual(saved.description, original.description)
        self.assertEqual(saved.language, original.language)
        self.assertTrue(saved.has_readme)
        self.assertEqual(saved.contributors, original.contributors)
        self.assertEqual(saved.department_ids, original.department_ids)
        self.assertEqual(saved.processing, original.processing)
        self.assertEqual(set(saved.publication_ids), {"W1", "W2"})

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_completed_alias_verification_preserves_metadata_despite_readme_outage(self, github_client):
        original, _ = self._completed_renamed_repository()
        api = github_client.return_value
        api.get_repository.return_value = {
            "id": 7, "name": "FEDOT", "html_url": original.url,
            "owner": {"login": "new", "type": "User"},
        }
        api.has_readme.side_effect = HttpRequestError("GET", original.url + "/readme", status_code=503)
        progress = Mock()

        result = RepositoriesStage(self.prepared, self.raw, on_progress=progress).run()

        self._assert_saved_metadata(original)
        api.get_repository.assert_called_once_with("old", "fedot")
        api.has_readme.assert_not_called()
        api.contributors.assert_not_called()
        api.get_users.assert_not_called()
        self.assertEqual(result["repositories"], 1)
        self.assertEqual(progress.call_args.args[1:], (1, 1))
        saved_link, = self.prepared.read_models("repo_links", RepoLink)
        self.assertEqual(saved_link.links[0].availability, "available")

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_completed_alias_is_not_rechecked_once_its_identity_is_pinned(self, github_client):
        original, _ = self._completed_renamed_repository()
        api = github_client.return_value
        api.get_repository.return_value = {
            "id": 7, "name": "FEDOT", "html_url": original.url,
            "owner": {"login": "new", "type": "User"},
        }

        for expected_attempts in (1, 0):
            with self.subTest(attempts=expected_attempts):
                progress = Mock()
                result = RepositoriesStage(self.prepared, self.raw, on_progress=progress).run()
                api.get_repository.assert_called_once_with("old", "fedot")
                api.has_readme.assert_not_called()
                self.assertEqual(api.prefetch_repositories.call_args.args[0],
                                 [("old", "fedot")] if expected_attempts else [])
                self._assert_saved_metadata(original)
                saved, = self.prepared.read_models("repositories", Repository)
                self.assertEqual(saved.id, "github_new_fedot")
                self.assertIn("github_old_fedot", saved.merged_ids)
                saved_link, = self.prepared.read_models("repo_links", RepoLink)
                self.assertEqual(saved_link.links[0].repository_github_id, 7)
                self.assertEqual(result["repositories"], expected_attempts)
                self.assertEqual(progress.call_args.args[1:], (expected_attempts, expected_attempts))

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_missing_alias_does_not_stop_the_next_repository(self, github_client):
        original, link = self._completed_renamed_repository(rekeyed=True)
        next_url = "https://github.com/org/next"
        self.prepared.upsert_models("repo_links", [
            RepoLink(publication_id="W3", links=[CodeLink(url=next_url, is_relevant=True)]),
        ])
        api = github_client.return_value
        api.get_repository.side_effect = [
            HttpRequestError("GET", link.links[0].url, status_code=404),
            {"id": 8, "html_url": next_url, "name": "next", "owner": {"login": "org", "type": "User"}},
        ]
        api.has_readme.return_value = True
        progress = Mock()

        result = RepositoriesStage(self.prepared, self.raw, on_progress=progress).run()

        repositories = {repo.id: repo for repo in self.prepared.read_models("repositories", Repository)}
        self.assertEqual(repositories[original.id], original)
        self.assertEqual(repositories["github_org_next"].publication_ids, ["W3"])
        self.assertEqual(repositories["github_org_next"].processing["repositories"].status,
                         ProcessingStatus.COMPLETED)
        links = {row.publication_id: row.links[0] for row in self.prepared.read_models("repo_links", RepoLink)}
        self.assertEqual(links["W2"].availability, "not_found")
        self.assertEqual(links["W3"].availability, "available")
        self.assertEqual([call.args for call in api.get_repository.call_args_list],
                         [("old", "fedot"), ("org", "next")])
        api.has_readme.assert_called_once_with("org", "next")
        self.assertEqual(result["repositories"], 2)
        self.assertEqual(progress.call_args.args[1:], (2, 2))

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_force_refreshes_current_url_after_alias_404_or_identity_conflict(self, github_client):
        api = github_client.return_value
        api.has_readme.return_value = True
        old_url = "https://github.com/old/FEDOT"
        for reply, status, current_owner in (
            (HttpRequestError("GET", old_url, status_code=404), "not_found", None),
            ({"id": 8, "html_url": old_url, "name": "FEDOT", "owner": {"login": "old"}}, "available", 8),
        ):
            with self.subTest(status=status):
                original, _ = self._completed_renamed_repository(rekeyed=True)
                if current_owner is not None:
                    self.prepared.upsert_models("repo_links", [
                        RepoLink(publication_id="W3", links=[CodeLink(
                            url=original.url, is_relevant=True, repository_github_id=7,
                        )]),
                    ])
                api.reset_mock()
                api.get_repository.side_effect = [
                    reply,
                    {"id": 7, "name": "FEDOT", "html_url": original.url, "description": "Refreshed",
                     "language": "Python", "owner": {"login": "new", "type": "User"}},
                ]
                progress = Mock()
                stage = RepositoriesStage(
                    self.prepared, self.raw, force=True, on_progress=progress,
                )
                stage.REPORT_SECONDS = 0

                result = stage.run()

                repos = {repo.github_id: repo for repo in self._row().values()}
                self.assertEqual(set(repos), {7, current_owner} if current_owner else {7})
                saved = repos[7]
                self.assertEqual((saved.id, saved.github_id, saved.description), (original.id, 7, "Refreshed"))
                self.assertEqual(saved.publication_ids, ["W1", "W3"] if current_owner else ["W1"])
                self.assertEqual(saved.cited_urls, [original.url] if current_owner else [])
                self.assertEqual((saved.contributors, saved.department_ids, saved.merged_ids),
                                 (original.contributors, original.department_ids, original.merged_ids))
                self.assertEqual(saved.processing["repositories"].attempts, 5)
                links = {row.publication_id: row.links[0] for row in self.prepared.read_models("repo_links", RepoLink)}
                self.assertEqual(links["W2"].availability, status)
                self.assertEqual(links["W2"].repository_github_id, current_owner)
                if current_owner:
                    self.assertEqual(repos[current_owner].publication_ids, ["W2"])
                    self.assertEqual(links["W3"].availability, "available")
                self.assertEqual([call.args for call in api.get_repository.call_args_list],
                                 [("old", "fedot"), ("new", "FEDOT")])
                expected_readmes = [("old", "fedot"), ("new", "FEDOT")] if current_owner else [("new", "FEDOT")]
                self.assertEqual([call.args for call in api.has_readme.call_args_list], expected_readmes)
                api.prefetch_repositories.assert_called_once_with([("old", "fedot")])
                self.assertEqual(result["repositories"], 2)
                self.assertEqual([call.args[1:] for call in progress.call_args_list],
                                 [(1, 1), (1, 2), (2, 2), (2, 2)])

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_failed_alias_verification_preserves_old_claims_and_rejects_new_ones(self, github_client):
        original, link = self._completed_renamed_repository(rekeyed=True)
        old_url = link.links[0].url
        original.cited_urls = [original.url]
        self.prepared.write_models("repositories", [original])
        self.prepared.upsert_models("repo_links", [
            RepoLink(publication_id="W1", links=[
                CodeLink(url=original.url, is_relevant=False, repository_github_id=7),
                CodeLink(url=old_url, is_relevant=False),
            ]),
        ])
        api = github_client.return_value
        for error in (HttpRequestError("GET", old_url, status_code=503), TimeoutError("GitHub timed out")):
            with self.subTest(error=type(error)):
                api.get_repository.reset_mock()
                api.get_repository.side_effect = error
                progress = Mock()

                result = RepositoriesStage(self.prepared, self.raw, on_progress=progress).run()

                api.get_repository.assert_called_once_with("old", "fedot")
                api.has_readme.assert_not_called()
                self.assertEqual(list(self.prepared.read_models("repositories", Repository)), [original])
                for row in self.prepared.read_models("repo_links", RepoLink):
                    for saved_link in row.links:
                        if saved_link.url == old_url:
                            self.assertEqual(saved_link.availability, "failed")
                            self.assertTrue(saved_link.availability_error)
                            self.assertIsNone(saved_link.repository_github_id)
                        else:
                            self.assertEqual(saved_link.availability, "available")
                self.assertEqual(result["repositories"], 1)
                self.assertEqual(progress.call_args.args[1:], (1, 1))

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_alias_verification_does_not_hide_unexpected_errors(self, github_client):
        original, link = self._completed_renamed_repository(rekeyed=True)
        github_client.return_value.get_repository.side_effect = RuntimeError("unexpected failure")

        with self.assertRaisesRegex(RuntimeError, "^unexpected failure$"):
            RepositoriesStage(self.prepared, self.raw).run()

        self.assertEqual(list(self.prepared.read_models("repositories", Repository)), [original])
        self.assertEqual(list(self.prepared.read_models("repo_links", RepoLink)), [link])

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_reused_address_keeps_historical_publication_and_continues_the_group(self, github_client):
        original, link = self._completed_renamed_repository()
        current_url = original.url
        old_url = link.links[0].url
        original.url, original.owner_login = old_url, "old"
        self.prepared.upsert_models("repositories", [original])
        next_url = "https://github.com/org/next"
        self.prepared.upsert_models("repo_links", [
            RepoLink(publication_id="W1", links=[CodeLink(
                url=old_url, is_relevant=True, repository_github_id=7,
            )]),
            RepoLink(publication_id="W3", links=[CodeLink(url=next_url, is_relevant=True)]),
        ])
        api = github_client.return_value
        api.get_repository.side_effect = [
            {"id": 8, "name": "FEDOT", "html_url": old_url, "owner": {"login": "old", "type": "User"}},
            {"id": 9, "name": "next", "html_url": next_url, "owner": {"login": "org", "type": "User"}},
        ]
        api.get_repository_by_id.return_value = {
            "id": 7, "name": "FEDOT", "html_url": current_url, "owner": {"login": "new", "type": "User"},
            "description": original.description, "language": original.language,
        }
        api.has_readme.return_value = True
        progress = Mock()

        result = RepositoriesStage(self.prepared, self.raw, on_progress=progress).run()

        repos = self._row()
        self.assertEqual(set(repos), {original.id, "github-id:8", "github_org_next"})
        historical = repos[original.id]
        self.assertEqual((historical.github_id, historical.url, historical.publication_ids), (7, current_url, ["W1"]))
        self.assertTrue(historical.keep_id_on_rename)
        self.assertTrue(historical.has_readme)
        self.assertEqual((historical.description, historical.language), (original.description, original.language))
        self.assertEqual((historical.contributors, historical.department_ids),
                         (original.contributors, original.department_ids))
        self.assertEqual((repos["github-id:8"].github_id, repos["github-id:8"].publication_ids), (8, ["W2"]))
        self.assertEqual(repos["github_org_next"].publication_ids, ["W3"])
        self.assertEqual(repos["github_org_next"].processing["repositories"].status, ProcessingStatus.COMPLETED)
        links = {row.publication_id: row.links[0] for row in self.prepared.read_models("repo_links", RepoLink)}
        self.assertEqual([links[work].repository_github_id for work in ("W1", "W2", "W3")], [7, 8, 9])
        self.assertEqual(links["W2"].availability, "available")
        self.assertEqual(links["W3"].availability, "available")
        self.assertEqual([call.args for call in api.get_repository.call_args_list], [("old", "fedot"), ("org", "next")])
        api.get_repository_by_id.assert_called_once_with(7)
        self.assertEqual([call.args for call in api.has_readme.call_args_list], [("old", "fedot"), ("org", "next")])
        self.assertEqual(result["repositories"], 3)
        self.assertEqual(progress.call_args.args[1:], (3, 3))

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_force_rejects_an_unconfirmed_id_change_for_a_pinned_publication(self, github_client):
        original, _ = self._completed_renamed_repository(rekeyed=True)
        original.cited_urls = [original.url]
        self.prepared.upsert_models("repositories", [original])
        self.prepared.write_models("repo_links", [
            RepoLink(publication_id="W1", links=[CodeLink(
                url=original.url, is_relevant=True, repository_github_id=7,
            )]),
        ])
        api = github_client.return_value
        api.get_repository.return_value = {"id": 8, "html_url": original.url, "description": "Other repository"}
        progress = Mock()

        result = RepositoriesStage(self.prepared, self.raw, force=True, on_progress=progress).run()

        saved, = self.prepared.read_models("repositories", Repository)
        self.assertEqual(saved, original)
        row, = self.prepared.read_models("repo_links", RepoLink)
        self.assertEqual(row.links[0].repository_github_id, 7)
        self.assertEqual(row.links[0].availability, "failed")
        self.assertIn("different GitHub ID", row.links[0].availability_error)
        api.has_readme.assert_not_called()
        self.assertEqual(result["repositories"], 1)
        self.assertEqual(progress.call_args.args[1:], (1, 1))

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_current_url_collisions_do_not_fold_different_github_ids(self, github_client):
        self._client(github_client)
        url = self.PAYLOAD["html_url"]
        rows = [
            Repository(id="import-7", name="curated", url=url, github_id=7, publication_ids=["W1"]),
            Repository(id="import-8", name="curated", url=url, github_id=8, publication_ids=["W2"]),
        ]
        self.prepared.write_models("repositories", rows)

        with self.assertRaises(RepositoryIdentityConflict):
            RepositoriesStage(self.prepared, self.raw).run()

        github_client.return_value.get_repository.assert_not_called()
        self.assertEqual(list(self.prepared.read_models("repositories", Repository)), rows)

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_ambiguous_completed_records_cannot_claim_a_new_link(self, github_client):
        url = "https://github.com/org/curated"
        complete = {"repositories": ProcessingState(status=ProcessingStatus.COMPLETED)}
        rows = [
            Repository(id="github_org_curated", name="curated", url=url, github_id=7, processing=complete),
            Repository(id="import-8", name="curated", url=url, github_id=8, processing=complete),
        ]
        link = RepoLink(publication_id="W2", links=[CodeLink(url=url, is_relevant=True)])
        self.prepared.write_models("repositories", rows)
        self.prepared.write_models("repo_links", [link])

        with self.assertRaisesRegex(RepositoryIdentityConflict, "multiple GitHub IDs"):
            RepositoriesStage(self.prepared, self.raw).run()

        github_client.return_value.get_repository.assert_not_called()
        self.assertEqual(list(self.prepared.read_models("repositories", Repository)), rows)
        self.assertEqual(list(self.prepared.read_models("repo_links", RepoLink)), [link])

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_unknown_redirect_counts_both_actual_requests(self, github_client):
        self._client(github_client)
        old_url = "https://github.com/nccr-itmo/FEDOT"
        current_url = "https://github.com/aimclub/FEDOT"
        github_client.return_value.get_repository.return_value = {
            **self.PAYLOAD, "html_url": current_url, "name": "FEDOT",
            "owner": {"login": "aimclub"},
        }
        self.prepared.write_models("repo_links", [
            RepoLink(publication_id=work, links=[CodeLink(url=url, is_relevant=True)])
            for work, url in (("W1", current_url), ("W2", old_url))
        ])
        reports = []
        result = RepositoriesStage(
            self.prepared, self.raw, on_progress=lambda *args: reports.append(args),
        ).run()

        self.assertEqual(
            [call.args for call in github_client.return_value.get_repository.call_args_list],
            [("aimclub", "fedot"), ("nccr-itmo", "fedot")],
        )
        self.assertEqual(result["repositories"], 2)
        self.assertEqual(reports[-1][1:], (2, 2))
        repo, = self._row().values()
        self.assertEqual(repo.id, "github_aimclub_fedot")
        self.assertEqual(repo.merged_ids, [])
        self.assertEqual(set(repo.cited_urls), {old_url, current_url})
        self.assertEqual(set(repo.publication_ids), {"W1", "W2"})
        self.assertEqual({row.links[0].repository_github_id
                          for row in self.prepared.read_models("repo_links", RepoLink)}, {repo.github_id})

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_two_rows_for_one_url_are_folded_rather_than_dropped(self, github_client):
        """Same repository under two ids: a curated import and a link pass.

        Keying the second pass by URL collapses them onto one key. The loser
        must not vanish from the work list: rows are read in a stable order, so
        it would lose on every run and never be enriched.
        """
        self._client(github_client)
        self.prepared.write_models("repositories", [
            Repository(id="curated_1", name="curated", publication_ids=["W1"],
                       url="https://github.com/org/curated"),
            Repository(id="curated_2", name="curated", publication_ids=["W2"],
                       cited_urls=["https://github.com/org/Curated"],
                       url="https://github.com/org/curated"),
        ])
        RepositoriesStage(self.prepared, self.raw).run()
        self.assertEqual(github_client.return_value.get_repository.call_count, 1)
        rows = self._row()
        self.assertEqual(list(rows), ["github_org_curated"])
        row = rows["github_org_curated"]
        self.assertEqual(row.processing["repositories"].status, ProcessingStatus.COMPLETED)
        self.assertEqual(sorted(row.publication_ids), ["W1", "W2"])
        # Both stored ids survive as aliases: curated_2 lost the fold, and
        # curated_1 won it but was then re-keyed to the canonical id. Either
        # one can still be what a published edge points at.
        self.assertEqual(sorted(row.merged_ids), ["curated_1", "curated_2"])
        self.assertIn("https://github.com/org/Curated", row.cited_urls)

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_confirmed_link_survives_folding_into_an_imported_repository(self, github_client):
        self._client(github_client)
        url = self.PAYLOAD["html_url"]
        self.prepared.write_models("repositories", [
            Repository(id="curated_1", name="curated", url=url, github_id=7, owner_login="org",
                       publication_ids=["imported"], processing={
                           "repositories": ProcessingState(status=ProcessingStatus.COMPLETED),
                       }),
            Repository(id="github_org_curated", name="curated", url=url),
        ])
        self.prepared.write_models("repo_links", [
            RepoLink(publication_id="W1", links=[CodeLink(url=url, is_relevant=True)]),
        ])
        RepositoriesStage(self.prepared, self.raw, force=True).run()

        [repo] = self._row().values()
        self.assertEqual(repo.id, "github_org_curated")
        self.assertCountEqual(repo.publication_ids, ["imported", "W1"])
        self.assertIn("curated_1", repo.merged_ids)
        self.assertEqual(github_client.return_value.get_repository.call_count, 1)

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_a_folded_row_never_lists_the_id_it_ends_up_with(self, github_client):
        """The loser can be keyed by the very id canonicalization then hands
        the winner; a row listing itself as merged away would confuse the
        graph loader's alias table."""
        self._client(github_client)
        self.prepared.write_models("repositories", [
            Repository(id="curated_1", name="curated",
                       url="https://github.com/org/curated"),
            Repository(id="github_org_curated", name="curated",
                       url="https://github.com/org/curated"),
        ])
        RepositoriesStage(self.prepared, self.raw).run()
        row = self._row()["github_org_curated"]
        self.assertNotIn("github_org_curated", row.merged_ids)

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_the_row_that_already_reached_the_api_wins_the_fold(self, github_client):
        """github_id is only ever set from a payload, so the row carrying one
        is the row whose name and URL are canonical."""
        self._client(github_client)
        self.prepared.write_models("repositories", [
            Repository(id="aaa_first_by_id", name="curated",
                       url="https://github.com/org/curated"),
            Repository(id="zzz_last_by_id", name="curated", github_id=7,
                       url="https://github.com/org/curated"),
        ])
        RepositoriesStage(self.prepared, self.raw, force=True).run()
        rows = self._row()
        self.assertEqual(list(rows), ["github_org_curated"])
        self.assertIn("aaa_first_by_id", rows["github_org_curated"].merged_ids)

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_the_attempt_history_survives_the_fold(self, github_client):
        """With no payload on either row, the one that has already been tried
        wins - folding it away would reset the attempt counter."""
        self._client(github_client)
        github_client.return_value.get_repository.side_effect = HttpRequestError(
            "GET", "https://api.github.com/repos/org/curated", status_code=404,
        )
        tried = Repository(id="zzz_last_by_id", name="curated",
                           url="https://github.com/org/curated")
        tried.processing["repositories"] = ProcessingState(
            status=ProcessingStatus.FAILED, attempts=2)
        self.prepared.write_models("repositories", [
            Repository(id="aaa_first_by_id", name="curated",
                       url="https://github.com/org/curated"),
            tried,
        ])
        RepositoriesStage(self.prepared, self.raw).run()
        rows = self._row()
        self.assertEqual(list(rows), ["zzz_last_by_id"])
        self.assertEqual(rows["zzz_last_by_id"].processing["repositories"].attempts, 3)
        self.assertIn("aaa_first_by_id", rows["zzz_last_by_id"].merged_ids)

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_an_id_scoped_run_skips_rows_it_does_not_name(self, github_client):
        self._client(github_client)
        self.prepared.write_models("repositories", [
            Repository(id="github_org_curated", name="curated",
                       url="https://github.com/org/curated"),
            Repository(id="github_org_other", name="other",
                       url="https://github.com/org/other"),
        ])
        selection = PreparedSelection(entity="repositories", ids={"github_org_curated"})
        RepositoriesStage(self.prepared, self.raw, selection=selection).run()
        self.assertEqual(github_client.return_value.get_repository.call_count, 1)
        self.assertEqual(list(github_client.return_value.prefetch_repositories.call_args.args[0]), [("org", "curated")])


class RepoPeopleStageTest(unittest.TestCase):
    """Metadata and people are two stages, so each can go stale on its own."""

    PAYLOAD = {
        "html_url": "https://github.com/org/repo", "name": "repo", "id": 1,
        "owner": {"login": "alice", "type": "User"},
    }

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        self.prepared = PreparedStore(self.db, "sample")
        self.raw = RawStore(self.db, "sample")
        self.prepared.write_models("repo_links", [
            RepoLink(publication_id="W1", links=[CodeLink(url="https://github.com/org/repo")]),
        ])

    def _client(self, client, *, users=None):
        client.return_value.get_repository.return_value = self.PAYLOAD
        client.return_value.has_readme.return_value = True
        client.return_value.contributors.return_value = [{"login": "bob", "type": "User"}]
        client.return_value.commits.return_value = []
        client.return_value.get_user.side_effect = lambda login: (users or {}).get(login, {})
        client.return_value.get_users.side_effect = lambda logins: {
            login: (users or {}).get(login, {"login": login}) for login in logins
        }
        return client

    def _profiles(self):
        return {p.login: p for p in self.prepared.read_models("github_profiles", GitHubProfile)}

    def _repo(self):
        return list(self.prepared.read_models("repositories", Repository))[0]

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_the_metadata_stage_no_longer_touches_people(self, client):
        self._client(client)
        RepositoriesStage(self.prepared, self.raw).run()
        self.assertEqual(client.return_value.get_repository.call_count, 1)
        self.assertEqual(client.return_value.contributors.call_count, 0)
        self.assertEqual(client.return_value.commits.call_count, 0)
        self.assertEqual(client.return_value.get_user.call_count, 0)
        self.assertEqual(self._repo().contributors, [])

    @patch("pauk.pipeline.stages.repo_people.GitHubClient")
    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_each_half_records_its_own_state(self, repos_client, people_client):
        self._client(repos_client)
        self._client(people_client)
        RepositoriesStage(self.prepared, self.raw).run()
        RepoPeopleStage(self.prepared, self.raw).run()
        repo = self._repo()
        self.assertEqual(repo.processing["repositories"].status, ProcessingStatus.COMPLETED)
        self.assertEqual(repo.processing["repo_people"].status, ProcessingStatus.COMPLETED)
        # The owner's type round-tripped through the stored profile, which
        # lowercased it - he still counts as a person.
        self.assertEqual(repo.contributors, ["alice", "bob"])

    @patch("pauk.pipeline.stages.repo_people.GitHubClient")
    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_forcing_the_metadata_stage_does_not_re_harvest_people(self, repos_client, people_client):
        self._client(repos_client)
        self._client(people_client)
        RepositoriesStage(self.prepared, self.raw).run()
        RepoPeopleStage(self.prepared, self.raw).run()
        before = people_client.return_value.contributors.call_count

        RepositoriesStage(self.prepared, self.raw, force=True).run()
        self.assertEqual(repos_client.return_value.get_repository.call_count, 2)
        self.assertEqual(people_client.return_value.contributors.call_count, before)

    @patch("pauk.pipeline.stages.repo_people.GitHubClient")
    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_a_filled_profile_is_not_fetched_again(self, repos_client, people_client):
        users = {"alice": {"html_url": "https://github.com/alice", "name": "Alice"},
                 "bob": {"html_url": "https://github.com/bob", "name": "Bob"}}
        self._client(repos_client, users=users)
        self._client(people_client, users=users)
        RepositoriesStage(self.prepared, self.raw).run()
        RepoPeopleStage(self.prepared, self.raw).run()
        self.assertEqual(people_client.return_value.get_users.call_count, 1)
        self.assertEqual(list(people_client.return_value.get_users.call_args.args[0]), ["alice", "bob"])
        self.assertEqual(self._profiles()["bob"].name, "Bob")

        RepoPeopleStage(self.prepared, self.raw, force=True).run()
        # Forced: the profiles are re-read, but only because they were asked for.
        self.assertEqual(people_client.return_value.get_users.call_count, 2)

    @patch("pauk.pipeline.stages.repo_people.GitHubClient")
    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_a_second_repository_reuses_the_profile_it_already_has(self, repos_client, people_client):
        users = {"bob": {"html_url": "https://github.com/bob", "name": "Bob"}}
        self._client(repos_client, users=users)
        self._client(people_client, users=users)
        repos_client.return_value.get_repository.side_effect = lambda owner, name: {
            "html_url": f"https://github.com/{owner}/{name}", "name": name, "id": 1 if name == "first" else 2,
            "owner": {"login": "org", "type": "Organization"}}
        self.prepared.write_models("repo_links", [
            RepoLink(publication_id="W1", links=[
                CodeLink(url="https://github.com/org/first"),
                CodeLink(url="https://github.com/org/second"),
            ]),
        ])
        RepositoriesStage(self.prepared, self.raw).run()
        RepoPeopleStage(self.prepared, self.raw).run()
        # bob is credited on both repositories; his profile is fetched once.
        self.assertEqual(people_client.return_value.contributors.call_count, 2)
        self.assertEqual(people_client.return_value.get_users.call_count, 1)
        self.assertEqual(sorted(self._profiles()["bob"].repos),
                         ["https://github.com/org/first", "https://github.com/org/second"])
        people_client.return_value.get_users.reset_mock()
        RepoPeopleStage(self.prepared, self.raw, force=True).run()
        self.assertEqual(people_client.return_value.get_users.call_count, 1)
        self.assertEqual(people_client.return_value.contributors.call_count, 4)

    @patch("pauk.pipeline.stages.repo_people.GitHubClient")
    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_a_publication_scoped_run_leaves_other_papers_repositories_alone(
            self, repos_client, people_client):
        """`--input pubs.txt --entity publications` means those publications.

        `in_scope` alone answers True for every repository when the selection
        names publications, so without a scope of its own this stage would walk
        the whole group and spend GitHub quota on repositories nobody asked about.
        """
        users = {"bob": {"html_url": "https://github.com/bob", "name": "Bob"}}
        self._client(repos_client, users=users)
        self._client(people_client, users=users)
        repos_client.return_value.get_repository.side_effect = lambda owner, name: {
            "html_url": f"https://github.com/{owner}/{name}", "name": name, "id": 1 if name == "first" else 2,
            "owner": {"login": "org", "type": "Organization"}}
        self.prepared.write_models("repo_links", [
            RepoLink(publication_id="W1", links=[
                CodeLink(url="https://github.com/org/first", is_relevant=True),
            ]),
            RepoLink(publication_id="W2", links=[
                CodeLink(url="https://github.com/org/second", is_relevant=True),
            ]),
        ])
        RepositoriesStage(self.prepared, self.raw).run()
        selection = PreparedSelection(entity="publications", ids=frozenset({"W1"}))
        RepoPeopleStage(self.prepared, self.raw, selection=selection).run()
        self.assertEqual(people_client.return_value.contributors.call_count, 1)
        people_client.return_value.contributors.assert_called_once_with("org", "first")

    @patch("pauk.pipeline.stages.repo_people.GitHubClient")
    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_an_id_scoped_run_still_filters_by_repository(self, repos_client, people_client):
        """A selection aimed at repositories still selects them."""
        self._client(repos_client, users={})
        self._client(people_client, users={})
        repos_client.return_value.get_repository.side_effect = lambda owner, name: {
            "html_url": f"https://github.com/{owner}/{name}", "name": name, "id": 1 if name == "first" else 2,
            "owner": {"login": "org", "type": "Organization"}}
        self.prepared.write_models("repo_links", [
            RepoLink(publication_id="W1", links=[
                CodeLink(url="https://github.com/org/first"),
                CodeLink(url="https://github.com/org/second"),
            ]),
        ])
        RepositoriesStage(self.prepared, self.raw).run()
        selection = PreparedSelection(entity="repositories",
                                      ids=frozenset({"github_org_second"}))
        RepoPeopleStage(self.prepared, self.raw, selection=selection).run()
        people_client.return_value.contributors.assert_called_once_with("org", "second")


if __name__ == "__main__":
    unittest.main()


class StoppedFromOutsideError(Exception):
    """Stands in for the worker's own Cancelled, which lives a layer away."""


class CountingStage(EnrichmentStage):
    """A stage that does nothing but walk a list through `progress`."""

    name = "counting"

    def run(self) -> dict[str, int]:
        self.seen = []
        for item in self.progress(range(5), total=5, label="считает"):
            self.seen.append(item)
        return {"seen": len(self.seen)}


class StageProgressTest(unittest.TestCase):
    """A run has to say where it is and stop when it is asked to.

    The seam has to exist inside a stage, not only between stages: one stage
    can take an hour.
    """

    def setUp(self):
        db = mongomock.MongoClient()["pauk_test"]
        self.prepared = PreparedStore(db, "sample")
        self.raw = RawStore(db, "sample")
        self.told: list[tuple[str, int, int]] = []

    def stage(self, **kwargs):
        return CountingStage(self.prepared, self.raw, Settings(),
                             on_progress=lambda *row: self.told.append(row), **kwargs)

    def test_it_says_how_far_it_has_got(self):
        stage = self.stage()
        stage.REPORT_SECONDS = 0
        stage.run()
        self.assertEqual(self.told,
                         [("считает", 1, 5), ("считает", 2, 5), ("считает", 3, 5),
                          ("считает", 4, 5), ("считает", 5, 5)])

    def test_a_fast_loop_does_not_say_it_five_thousand_times(self):
        # Every word costs two round trips to Mongo, and a stage can walk
        # thousands of cheap rows a second.
        self.stage().run()
        self.assertEqual(len(self.told), 1)

    def test_a_stage_stops_where_it_was_asked_to(self):
        def refuse(label, done, total):
            raise StoppedFromOutsideError(label)

        stage = CountingStage(self.prepared, self.raw, Settings(), on_progress=refuse)
        with self.assertRaises(StoppedFromOutsideError):
            stage.run()
        # The row it was holding is finished; the next one was never begun.
        self.assertEqual(stage.seen, [0])

    def test_a_stage_nobody_is_watching_runs_as_before(self):
        stage = CountingStage(self.prepared, self.raw, Settings())
        self.assertEqual(stage.run(), {"seen": 5})


    def test_manual_bar_counts_when_tqdm_is_disabled(self):
        stage = self.stage()
        stage.REPORT_SECONDS = 0
        with patch("sys.stderr.isatty", return_value=False), stage.progress_bar(total=5, label="repos") as bar:
            self.assertTrue(bar.disable)
            bar.update(2)
            bar.update(3)
        self.assertEqual(self.told, [("repos", 2, 5), ("repos", 5, 5), ("repos", 5, 5)])

    def test_manual_bar_throttles_callback(self):
        with (patch("pauk.pipeline.stages.base.monotonic", side_effect=[10.0, 10.5, 11.0]),
              self.stage().progress_bar(total=3, label="repos") as bar):
            bar.update()
            bar.update()
            bar.update()
        self.assertEqual(self.told, [("repos", 1, 3), ("repos", 3, 3), ("repos", 3, 3)])

    def test_manual_bar_flushes_throttled_progress_on_success(self):
        with (patch("pauk.pipeline.stages.base.monotonic", side_effect=[10.0, 10.5]),
              self.stage().progress_bar(total=5, label="repos") as bar):
            bar.update()
            bar.update()
        self.assertEqual(self.told, [("repos", 1, 5), ("repos", 2, 5)])

    def test_manual_bar_checks_cancel_at_unchanged_report_boundary(self):
        state = {"cancel": False, "checks": 0}

        def report(label, done, total):
            state["checks"] += 1
            if state["cancel"]:
                raise StoppedFromOutsideError("cancelled")

        stage = CountingStage(self.prepared, self.raw, Settings(), on_progress=report)
        with (patch("pauk.pipeline.stages.base.monotonic", side_effect=[10.0, 10.1]),
              self.assertRaisesRegex(StoppedFromOutsideError, "cancelled")):
            bar = stage.progress_bar(total=1)
            bar.update()
            state["cancel"] = True
            bar.report()
        self.assertEqual(state["checks"], 2)

    def test_empty_manual_bar_reports_zero_on_success(self):
        with self.stage().progress_bar(total=5, label="repos"):
            pass
        self.assertEqual(self.told, [("repos", 0, 5)])

    def test_manual_bar_does_not_flush_on_exception(self):
        with (patch("pauk.pipeline.stages.base.monotonic", side_effect=[10.0, 10.5]),
              self.assertRaisesRegex(RuntimeError, "inside"),
              self.stage().progress_bar(total=2, label="repos") as bar):
            bar.update()
            bar.update()
            raise RuntimeError("inside")
        self.assertEqual(self.told, [("repos", 1, 2)])

    def test_manual_bar_final_callback_exception_propagates(self):
        def report(label, done, total):
            if done == 2:
                raise StoppedFromOutsideError("cancelled")

        stage = CountingStage(self.prepared, self.raw, Settings(), on_progress=report)
        with (patch("pauk.pipeline.stages.base.monotonic", side_effect=[10.0, 10.5]),
              self.assertRaisesRegex(StoppedFromOutsideError, "cancelled"),
              stage.progress_bar(total=2) as bar):
            bar.update()
            bar.update()

    def test_manual_bar_reports_changed_description(self):
        stage = self.stage()
        stage.REPORT_SECONDS = 0
        with stage.progress_bar(total=2, label="repos") as bar:
            bar.update()
            bar.set_description_str("repos: owners")
            bar.update()
        self.assertEqual(self.told, [("repos", 1, 2), ("repos: owners", 2, 2), ("repos: owners", 2, 2)])

    def test_manual_bar_without_callback(self):
        stage = CountingStage(self.prepared, self.raw, Settings())
        with stage.progress_bar(total=1) as bar:
            bar.update()

    def test_manual_bar_propagates_callback_exception(self):
        def refuse(label, done, total):
            raise StoppedFromOutsideError(label)

        stage = CountingStage(self.prepared, self.raw, Settings(), on_progress=refuse)
        stage.REPORT_SECONDS = 0
        with self.assertRaises(StoppedFromOutsideError), stage.progress_bar(total=1) as bar:
            bar.update()


class StageProgressReachesThePageTest(unittest.TestCase):
    """What the page is told while a stage is running."""

    def test_the_counts_still_mean_stages_not_rows(self):
        # The page reads them as "stage 3 of 10". A stage counting its own
        # rows into the same two numbers would have said "stage 501 of
        # 20000", so its progress goes into the label instead.
        told = []
        inside = _inside(lambda *row: told.append(row), 2, 10)
        inside("персоны", 501, 20000)
        self.assertEqual(told, [("персоны 501/20000", 2, 10)])

    def test_a_stage_that_cannot_count_is_named_alone(self):
        told = []
        _inside(lambda *row: told.append(row), 0, 10)("персоны", 0, 0)
        self.assertEqual(told, [("персоны", 0, 10)])

    def test_nobody_watching_means_no_hook_at_all(self):
        self.assertIsNone(_inside(None, 0, 10))
