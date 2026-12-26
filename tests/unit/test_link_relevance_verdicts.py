import json
from unittest.mock import patch

from pauk.models import ClassificationStatus, CodeLink, LinkOccurrence, Publication, RepoLink
from pauk.models.processing import ProcessingStatus
from pauk.pipeline.stages.code_links import CodeLinksStage
from pauk.pipeline.stages.link_relevance import (
    AMBIGUOUS_URL_REASON,
    MODEL_CONTEXT_LIMIT,
    LinkRelevanceStage,
    _format_contexts,
)
from pauk.sources.llm import SubscriptionLimitError
from pauk.storage import PreparedStore, RawStore
from tests.unit.stage_case import StageTestCase


class LinkVerdictsTest(StageTestCase):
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
