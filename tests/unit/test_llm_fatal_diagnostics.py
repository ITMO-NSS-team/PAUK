import json
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

import mongomock
import requests

from pauk.graph.person_resolution import PairEvidence, ResearcherContext, SecondStageContext
from pauk.graph.version_judge import VERDICTS_COLLECTION, VersionJudge
from pauk.models import ClassificationStatus, CodeLink, Person, Publication, RepoLink
from pauk.models.processing import ProcessingState, ProcessingStatus
from pauk.pipeline.person_resolution import CACHE_COLLECTION, ResolutionModels
from pauk.pipeline.stages.author_names import AuthorNamesStage
from pauk.pipeline.stages.link_relevance import LinkRelevanceStage
from pauk.settings import Settings
from pauk.sources.llm import CloudRuClient, LlmConfigurationError
from pauk.storage import LlmLogStore, PreparedStore, RawStore, review

SECRET = "synthetic-cloud-secret"
MODEL = "GigaChat/test"


def response(status, payload=None):
    reply = MagicMock(status_code=status, headers={})
    reply.json.return_value = payload or {"error": {"message": "Unknown model", "code": "model_not_found"}}
    if status >= 400:
        reply.raise_for_status.side_effect = requests.HTTPError(response=reply)
    return reply


def success(payload):
    return response(200, {"choices": [{"message": {"content": json.dumps(payload)}}]})


class FatalDiagnosticsTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = Settings(
            data_dir=Path(directory.name), llm_provider="cloudru", cloudru_api_key=SECRET,
            cloudru_model=MODEL, author_names_provider="", link_relevance_provider="",
            person_resolution_provider="", author_names_concurrency=1, person_resolution_concurrency=1,
            link_relevance_concurrency=1,
        )
        self.config.static_dir.mkdir(parents=True)
        (self.config.static_dir / "russian_names.csv").write_text(
            "name_ru,surname,name,patronymic,degree\n", encoding="utf-8"
        )

    def reset_store(self):
        self.db = mongomock.MongoClient().pauk_test
        self.prepared = PreparedStore(self.db, "sample")
        self.raw = RawStore(self.db, "sample")

    def assert_diagnostic(self, collection, status, expected_context):
        rows = list(self.db[collection].find())
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["model"], MODEL)
        self.assertTrue(row["prompt"])
        self.assertIn(str(status), row["error"])
        self.assertEqual(row["raw_response"]["error"]["code"], "model_not_found")
        self.assertIsNone(row["parsed"])
        for key, value in expected_context.items():
            self.assertEqual(row["context"][key], value)

    def seed_names(self):
        self.prepared.write_models("persons", [
            Person(id="A1", openalex_id="A1", name_raw="Nikolay Nikitin", is_itmo=True),
            Person(id="A2", openalex_id="A2", name_raw="Ivan Petrov", is_itmo=True),
        ])

    def seed_links(self):
        self.prepared.write_models("publications", [Publication(id=f"W{i}", title=f"Work {i}") for i in (1, 2)])
        self.prepared.write_models("repo_links", [
            RepoLink(publication_id=f"W{i}", links=[CodeLink(url=f"https://github.com/lab/repo{i}")])
            for i in (1, 2)
        ])

    def test_names_abort_without_failed_rows_and_log_each_fatal_response_once(self):
        for status in (401, 403, 404):
            with self.subTest(status=status):
                self.reset_store()
                self.seed_names()
                before = list(self.prepared.read_models("persons", Person))
                with (
                    patch("requests.Session.post", return_value=response(status)) as post,
                    self.assertRaises(LlmConfigurationError),
                ):
                    AuthorNamesStage(self.prepared, self.raw, config=self.config).run()
                post.assert_called_once()
                self.assertEqual(list(self.prepared.read_models("persons", Person)), before)
                self.assert_diagnostic("llm_logs_author_names", status, {"person_id": "A1", "response_attempt": 1})

    def test_links_abort_without_failed_rows_and_log_each_fatal_response_once(self):
        for status in (401, 403, 404):
            with self.subTest(status=status):
                self.reset_store()
                self.seed_links()
                before = list(self.prepared.read_models("repo_links", RepoLink))
                publications = list(self.prepared.read_models("publications", Publication))
                with (
                    patch("requests.Session.post", return_value=response(status)) as post,
                    self.assertRaises(LlmConfigurationError),
                ):
                    LinkRelevanceStage(self.prepared, self.raw, config=self.config).run()
                post.assert_called_once()
                self.assertEqual(list(self.prepared.read_models("repo_links", RepoLink)), before)
                saved = list(self.prepared.read_models("publications", Publication))
                self.assertEqual([p.model_dump(exclude={"processing"}) for p in saved],
                                 [p.model_dump(exclude={"processing"}) for p in publications])
                self.assertEqual(saved[0].processing["link_relevance"].status, ProcessingStatus.FAILED)
                self.assertNotIn("link_relevance", saved[1].processing)
                self.assert_diagnostic("llm_logs_link_relevance", status, {"publication_id": "W1"})

    def test_dedup_single_and_batch_fatal_responses_never_become_cached_verdicts(self):
        pair = PairEvidence(person_a="A1", name_a="Ivan Petrov", person_b="A2", name_b="I. Petrov")
        context = SecondStageContext(
            7, ResearcherContext("A1", "Ivan Petrov"), ResearcherContext("A2", "I. Petrov"),
            "both_missing", "both_missing",
        )
        for batch_size in (1, 2):
            for status in (401, 403, 404):
                with self.subTest(batch_size=batch_size, status=status):
                    self.reset_store()
                    models = ResolutionModels(replace(self.config, person_resolution_batch_size=batch_size), self.db, "sample")
                    with (
                        patch("requests.Session.post", return_value=response(status)) as post,
                        self.assertRaises(LlmConfigurationError),
                    ):
                        models.single_many([(context, pair)])
                    post.assert_called_once()
                    self.assertEqual(self.db[CACHE_COLLECTION].count_documents({}), 0)
                    self.assertEqual(self.db[review.COLLECTION].count_documents({}), 0)
                    expected = {"pair_id": 7} if batch_size == 1 else {"pair_ids": [7]}
                    self.assert_diagnostic("llm_logs_person_resolution", status, expected)
                    if batch_size > 1:
                        self.assertTrue(self.db.llm_logs_person_resolution.find_one()["context"]["batch_id"])

    def test_versions_preserve_old_verdict_on_fatal_forced_refresh(self):
        for status in (401, 403, 404):
            with self.subTest(status=status):
                self.reset_store()
                old = {"same_work": False, "reason": "previous evidence"}
                self.db[VERDICTS_COLLECTION].insert_one({"_id": "W1:W2", "members": ["W1", "W2"], **old})
                before = list(self.db[VERDICTS_COLLECTION].find())
                judge = VersionJudge(
                    {frozenset(("W1", "W2")): old}, CloudRuClient(5, SECRET, MODEL),
                    LlmLogStore(self.db, "llm_logs_version_candidates"), force=True, store=self.db,
                )
                with (
                    patch("requests.Session.post", return_value=response(status)) as post,
                    self.assertRaises(LlmConfigurationError),
                ):
                    judge({"id": "W1"}, {"id": "W2"})
                post.assert_called_once()
                self.assertEqual(judge.known[frozenset(("W1", "W2"))], old)
                self.assertEqual(list(self.db[VERDICTS_COLLECTION].find()), before)
                self.assert_diagnostic("llm_logs_version_candidates", status, {"record_a": "W1", "record_b": "W2"})

    def test_completed_dedup_verdict_survives_and_is_reused_after_next_request_fails(self):
        self.reset_store()
        models = ResolutionModels(replace(self.config, person_resolution_batch_size=1), self.db, "sample")
        items = []
        for pair_id, first, second in ((7, "A1", "A2"), (8, "A3", "A4")):
            pair = PairEvidence(first, "Ivan Petrov", second, "I. Petrov")
            context = SecondStageContext(
                pair_id, ResearcherContext(first, pair.name_a), ResearcherContext(second, pair.name_b),
                "both_missing", "both_missing",
            )
            items.append((context, pair))
        answer = success({"id": 7, "decision": "merge", "confidence": 0.9, "reason": "matching evidence"})
        with (
            patch("requests.Session.post", side_effect=[answer, response(404)]) as post,
            self.assertRaises(LlmConfigurationError),
        ):
            models.single_many(items)
        self.assertEqual(post.call_count, 2)
        self.assertEqual(self.db[CACHE_COLLECTION].count_documents({}), 1)
        self.assertEqual(self.db[review.COLLECTION].count_documents({}), 0)
        restarted = ResolutionModels(replace(self.config, person_resolution_batch_size=1), self.db, "sample")
        with patch("requests.Session.post", side_effect=AssertionError("Unexpected repeat request")) as post:
            verdict = restarted.single_many(items[:1])[7]
        post.assert_not_called()
        self.assertEqual(verdict.decision, "merge")

    def test_completed_name_survives_fatal_error_on_next_person(self):
        self.reset_store()
        self.seed_names()
        good = success({"matched_candidate": None, "surname_ru": "Никитин", "first_name_ru": "Николай",
                        "surname_en": "Nikitin", "first_name_en": "Nikolay", "reason": ""})
        with (
            patch("requests.Session.post", side_effect=[good, response(404)]) as post,
            self.assertRaises(LlmConfigurationError),
        ):
            AuthorNamesStage(self.prepared, self.raw, config=self.config).run()
        self.assertEqual(post.call_count, 2)
        people = {person.id: person for person in self.prepared.read_models("persons", Person)}
        self.assertEqual(people["A1"].processing["author_names"].status, "completed")
        self.assertEqual(people["A1"].surname_en, "Nikitin")
        self.assertNotIn("author_names", people["A2"].processing)
        self.assertEqual(self.db.llm_logs_author_names.count_documents({}), 2)

    def test_completed_link_survives_fatal_error_on_next_publication(self):
        self.reset_store()
        self.seed_links()
        good = success({"is_authors_artifact": True, "confidence": 0.9, "reason": "own repository"})
        with (
            patch("requests.Session.post", side_effect=[good, response(404)]) as post,
            self.assertRaises(LlmConfigurationError),
        ):
            LinkRelevanceStage(self.prepared, self.raw, config=self.config).run()
        self.assertEqual(post.call_count, 2)
        links = {row.publication_id: row for row in self.prepared.read_models("repo_links", RepoLink)}
        pubs = {pub.id: pub for pub in self.prepared.read_models("publications", Publication)}
        self.assertTrue(links["W1"].links[0].is_relevant)
        self.assertTrue(pubs["W1"].has_code)
        self.assertEqual(pubs["W1"].processing["link_relevance"].status, "completed")
        self.assertEqual(pubs["W2"].processing["link_relevance"].status, ProcessingStatus.FAILED)
        self.assertEqual(links["W2"].links[0].classification_status, "pending")
        self.assertEqual(self.db.llm_logs_link_relevance.count_documents({}), 2)

    def test_force_interrupted_between_links_can_be_retried_without_force(self):
        self.reset_store()
        publication = Publication(id="W1", title="Work", has_code=True,
                                  code_url='["https://github.com/lab/first"]')
        publication.processing["link_relevance"] = ProcessingState(status=ProcessingStatus.COMPLETED)
        self.prepared.write_models("publications", [publication])
        self.prepared.write_models("repo_links", [RepoLink(publication_id="W1", links=[
            CodeLink(url="https://github.com/lab/first", classification_status=ClassificationStatus.CLASSIFIED,
                     is_relevant=True, llm_reason="old verdict"),
            CodeLink(url="https://github.com/lab/second", classification_status=ClassificationStatus.CLASSIFIED,
                     is_relevant=True, llm_reason="old verdict"),
        ])])
        bad = success({"is_authors_artifact": False, "confidence": 0.9, "reason": "other tool"})
        good = success({"is_authors_artifact": True, "confidence": 0.9, "reason": "own repository"})
        with (
            patch("requests.Session.post", side_effect=[bad, response(401)]),
            self.assertRaises(LlmConfigurationError),
        ):
            LinkRelevanceStage(self.prepared, self.raw, config=self.config, force=True).run()
        [saved] = self.prepared.read_models("publications", Publication)
        self.assertEqual(saved.processing["link_relevance"].status, ProcessingStatus.FAILED)
        self.assertTrue(saved.has_code)
        [links] = self.prepared.read_models("repo_links", RepoLink)
        self.assertEqual(links.links[1].classification_status, ClassificationStatus.PENDING)
        with patch("requests.Session.post", return_value=good) as post:
            LinkRelevanceStage(self.prepared, self.raw, config=self.config).run()
        post.assert_called_once()
        [saved] = self.prepared.read_models("publications", Publication)
        self.assertEqual(saved.processing["link_relevance"].status, ProcessingStatus.COMPLETED)
        self.assertEqual(saved.code_url, '["https://github.com/lab/second"]')

    def test_bad_input_remains_a_row_failure_and_does_not_stop_later_links(self):
        self.reset_store()
        self.seed_links()
        good = success({"is_authors_artifact": False, "confidence": 0.9, "reason": "third-party tool"})
        with patch("requests.Session.post", side_effect=[response(400), good]) as post:
            result = LinkRelevanceStage(self.prepared, self.raw, config=self.config).run()
        self.assertEqual(result, {"publications": 2})
        self.assertEqual(post.call_count, 2)
        pubs = {pub.id: pub for pub in self.prepared.read_models("publications", Publication)}
        self.assertEqual(pubs["W1"].processing["link_relevance"].status, "failed")
        self.assertEqual(pubs["W2"].processing["link_relevance"].status, "completed")

    def test_transient_http_errors_retry_without_a_duplicate_failure_log(self):
        for status in (429, 500):
            with self.subTest(status=status):
                self.reset_store()
                client = CloudRuClient(5, SECRET, MODEL)
                judge = VersionJudge(client=client, log=LlmLogStore(self.db, "logs"), store=self.db)
                with (
                    patch("requests.Session.post", side_effect=[response(status), success({"same_work": True})]) as post,
                    patch.object(client, "_wait"),
                ):
                    self.assertEqual(judge({"id": "W1"}, {"id": "W2"}), {"same_work": True, "reason": None})
                self.assertEqual(post.call_count, 2)
                self.assertEqual(self.db.logs.count_documents({}), 1)
                self.assertIsNone(self.db.logs.find_one()["error"])

    def test_fatal_diagnostics_redact_nested_credentials_but_keep_error_details(self):
        self.reset_store()
        client = CloudRuClient(5, SECRET, MODEL)
        log = LlmLogStore(self.db, "logs")
        judge = VersionJudge(client=client, log=log)
        body = {"error": {"message": f"Rejected {SECRET}", "code": "denied",
                          "details": [{"api_key": SECRET, "authorization": f"Bearer {SECRET}"}]}}
        with (
            patch("requests.Session.post", return_value=response(401, body)),
            self.assertRaises(LlmConfigurationError) as error,
        ):
            judge({"id": "W1"}, {"id": "W2"})
        self.assertNotIn(SECRET, str(error.exception))
        row = self.db.logs.find_one()
        self.assertIsNotNone(row)
        self.assertNotIn(SECRET, json.dumps(row, default=str))
        self.assertEqual(row["raw_response"]["error"]["code"], "denied")

    def test_log_storage_failure_does_not_mask_original_fatal_error(self):
        self.reset_store()
        log = LlmLogStore(self.db, "logs")
        judge = VersionJudge(client=CloudRuClient(5, SECRET, MODEL), log=log)
        with (
            patch("requests.Session.post", return_value=response(403)),
            patch.object(log, "record", side_effect=RuntimeError("Mongo unavailable")),
            self.assertRaisesRegex(LlmConfigurationError, "403"),
        ):
            judge({"id": "W1"}, {"id": "W2"})

    def test_links_keep_original_fatal_error_when_both_diagnostic_and_progress_writes_fail(self):
        self.reset_store()
        self.seed_links()
        with (
            patch("requests.Session.post", return_value=response(403)) as post,
            patch.object(LlmLogStore, "record", side_effect=RuntimeError("Diagnostic Mongo unavailable")) as log,
            patch.object(LinkRelevanceStage, "_save", side_effect=RuntimeError("Progress Mongo unavailable")) as save,
            self.assertRaisesRegex(LlmConfigurationError, "403"),
        ):
            LinkRelevanceStage(self.prepared, self.raw, config=self.config).run()
        post.assert_called_once()
        log.assert_called_once()
        self.assertTrue(save.called)

    def test_links_do_not_hide_progress_write_failure_after_successful_classification(self):
        self.reset_store()
        self.seed_links()
        answer = success({"is_authors_artifact": True, "confidence": 0.9, "reason": "own repository"})
        with (
            patch("requests.Session.post", return_value=answer) as post,
            patch.object(LinkRelevanceStage, "_save", side_effect=RuntimeError("Progress Mongo unavailable")),
            self.assertRaisesRegex(RuntimeError, "Progress Mongo unavailable"),
        ):
            LinkRelevanceStage(self.prepared, self.raw, config=self.config).run()
        post.assert_called_once()
        self.assertEqual(self.db.llm_logs_link_relevance.count_documents({}), 1)

    def test_parallel_links_share_the_http_failure_limit(self):
        self.reset_store()
        self.prepared.write_models("publications", [Publication(id=f"W{i}", title=f"Work {i}") for i in range(128)])
        self.prepared.write_models("repo_links", [
            RepoLink(publication_id=f"W{i}", links=[CodeLink(url=f"https://github.com/lab/repo{i}")])
            for i in range(128)
        ])
        config = replace(self.config, link_relevance_concurrency=8)
        with (
            patch("requests.Session.post", side_effect=lambda *args, **kwargs: response(422)) as post,
            self.assertRaisesRegex(LlmConfigurationError, "20 consecutive"),
        ):
            LinkRelevanceStage(self.prepared, self.raw, config=config).run()
        self.assertGreaterEqual(post.call_count, 20)
        self.assertLessEqual(post.call_count, 27)
        fatal = self.db.llm_logs_link_relevance.find_one({
            "error": {"$regex": "20 consecutive"}, "raw_response": {"$ne": None},
        })
        self.assertIsNotNone(fatal)
        self.assertEqual(fatal["raw_response"]["error"]["code"], "model_not_found")

    def test_links_redact_echoed_key_from_the_fatal_diagnostic(self):
        self.reset_store()
        self.seed_links()
        body = {"error": {"message": f"Denied for {SECRET}", "code": "denied"}}
        with (
            patch("requests.Session.post", return_value=response(401, body)),
            self.assertRaises(LlmConfigurationError),
        ):
            LinkRelevanceStage(self.prepared, self.raw, config=self.config).run()
        rows = list(self.db.llm_logs_link_relevance.find())
        self.assertEqual(len(rows), 1)
        self.assertNotIn(SECRET, json.dumps(rows, default=str))
        self.assertEqual(rows[0]["raw_response"]["error"]["code"], "denied")
