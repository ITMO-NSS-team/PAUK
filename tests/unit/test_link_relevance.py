import json
import tempfile
import threading
import unittest
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

import mongomock
from pymongo.errors import PyMongoError

from pauk.graph import load, prune
from pauk.graph.dedup import dedup_graph_repositories
from pauk.graph.jsonl_loader import load_prepared_rows
from pauk.graph.load import ENTITY_FILES
from pauk.graph.overrides import LINK, record_relationship_override
from pauk.ingest.aggregate import build_publication
from pauk.jobs.locks import Busy, held
from pauk.models import (
    ClassificationStatus,
    CodeLink,
    LinkOccurrence,
    Publication,
    PublicationSourceRecord,
    RepoLink,
    Repository,
)
from pauk.models.processing import ProcessingState, ProcessingStatus
from pauk.pipeline.stages.base import PreparedSelection
from pauk.pipeline.stages.code_links import CodeLinksStage
from pauk.pipeline.stages.dedup import DedupStage
from pauk.pipeline.stages.link_relevance import LinkRelevanceStage
from pauk.pipeline.stages.repositories import RepositoriesStage
from pauk.settings import Settings
from pauk.sources.base import HttpRequestError
from pauk.sources.llm import OpenRouterClient, SubscriptionLimitError, llm_client
from pauk.storage import PreparedStore, RawStore
from tests.bench.mocks import RecordingNeo4jClient
from tests.unit.test_code_links_pdf import _make_pdf_bytes
from tests.unit.test_pdf_download import _LocalSession

STAGE = "link_relevance"
URL = "https://github.com/org/"
ANSWER = {"is_authors_artifact": True, "confidence": 0.95, "reason": "released by authors"}
TIMEOUT = 3


@contextmanager
def _local_openrouter(respond):
    def session():
        client = _LocalSession()
        client.trust_env = False
        return client

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            with suppress(BrokenPipeError, ConnectionResetError):
                respond(self)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            with (patch("pauk.sources.llm.OPENROUTER_URL", f"http://127.0.0.1:{server.server_port}/"),
                  patch("pauk.sources.base.requests.Session", side_effect=session)):
                yield
        finally:
            server.shutdown()
            thread.join()


class LinkRelevanceParallelTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["pauk"]
        self.prepared = PreparedStore(self.db, "first")
        factory = patch("pauk.pipeline.stages.link_relevance.llm_client")
        self.factory = factory.start()
        self.addCleanup(factory.stop)

    def publication(self, pub_id="W1"):
        return next(self.prepared.get_models("publications", [pub_id], Publication))

    def row(self, pub_id="W1"):
        return next(self.prepared.get_models("repo_links", [pub_id], RepoLink))

    def add(self, pub_id, urls, *, completed=False, prepared=None):
        prepared = prepared or self.prepared
        pub = Publication(id=pub_id, title=pub_id)
        row = RepoLink(publication_id=pub_id, links=[CodeLink(url=URL + url) for url in urls])
        if completed:
            pub.processing[STAGE] = ProcessingState(status=ProcessingStatus.COMPLETED, attempts=1)
            pub.has_code = True
            pub.code_url = json.dumps([link.url for link in row.links])
            for link in row.links:
                link.classification_status = ClassificationStatus.CLASSIFIED
                link.is_relevant = True
                link.llm_confidence = 0.9
        prepared.upsert_models("publications", [pub])
        prepared.upsert_models("repo_links", [row])

    def stage(self, store=None, *, on_progress=None, force=False, provider="openrouter", workers=2):
        store = store or self.prepared
        stage = LinkRelevanceStage(
            store, RawStore(self.db, store.group), Settings(
                link_relevance_concurrency=workers, link_relevance_provider=provider, openrouter_api_key="test",
                openrouter_proxy_url="",
            ), on_progress=on_progress, force=force,
        )
        stage.REPORT_SECONDS = 0.01
        return stage

    def reply(self, reply):
        self.factory.return_value = Mock(model="test-model", last_usage=None, last_response=None, last_error=None)
        self.factory.return_value.chat_json.side_effect = reply
        return self.factory.return_value.chat_json

    def test_window_refills_before_slow_publication_finishes_and_reuses_sessions(self):
        self.add("W1", ["slow", "slow-next"])
        self.add("W2", ["first-finished"])
        self.add("W3", ["refill"])
        finished_slow = threading.Event()
        slow_client = []
        fast_client = []
        clients = []

        def make_client(*args, **kwargs):
            client = OpenRouterClient(timeout=1, api_key="local-test", model="test")
            clients.append(client)

            def call(prompt):
                if f"{URL}slow\n" in prompt:
                    slow_client.append(client)
                    self.assertTrue(finished_slow.wait(TIMEOUT))
                elif f"{URL}slow-next\n" in prompt:
                    slow_client.append(client)
                else:
                    fast_client.append(client)
                    if f"{URL}refill\n" in prompt:
                        try:
                            self.assertEqual(self.publication("W2").processing[STAGE].status, ProcessingStatus.COMPLETED)
                            self.assertEqual(self.row("W2").links[0].classification_status,
                                             ClassificationStatus.CLASSIFIED)
                        finally:
                            finished_slow.set()
                return ANSWER

            client.chat_json = Mock(side_effect=call)
            client.close = Mock(wraps=client.close)
            return client

        self.factory.side_effect = make_client
        self.assertEqual(self.stage().run(), {"publications": 3})
        self.assertEqual(len(clients), 2)
        self.assertEqual(slow_client, [slow_client[0]] * 2)
        self.assertEqual(fast_client, [fast_client[0]] * 2)
        self.assertIsNot(slow_client[0], fast_client[0])
        for client in clients:
            client.close.assert_called_once()
        self.assertEqual(self.db.llm_logs_link_relevance.count_documents({}), 4)

    def test_two_groups_wait_for_one_request_and_keep_both_memberships(self):
        self.add("W1", ["shared"])
        second = PreparedStore(self.db, "second")
        second.upsert_models("publications", [self.publication()])
        second.upsert_models("repo_links", [self.row()])
        started = threading.Event()
        contended = threading.Event()
        release = threading.Event()

        def call(prompt):
            started.set()
            self.assertTrue(release.wait(TIMEOUT))
            return ANSWER

        @contextmanager
        def detect_contention(*args):
            try:
                with held(*args):
                    yield
            except Busy:
                contended.set()
                raise

        reply = self.reply(call)
        with patch("pauk.pipeline.stages.link_relevance.held", detect_contention), ThreadPoolExecutor(2) as pool:
            first_run = pool.submit(self.stage().run)
            try:
                self.assertTrue(started.wait(TIMEOUT))
                second_run = pool.submit(self.stage(second).run)
                self.assertTrue(contended.wait(TIMEOUT))
                self.assertFalse(second_run.done())
            finally:
                release.set()
            self.assertEqual(first_run.result(TIMEOUT), {"publications": 1})
            self.assertEqual(second_run.result(TIMEOUT), {"publications": 0})

        reply.assert_called_once()
        for store in (self.prepared, second):
            [pub] = store.read_models("publications", Publication)
            [row] = store.read_models("repo_links", RepoLink)
            self.assertTrue(pub.has_code)
            self.assertTrue(row.links[0].is_relevant)
        self.assertEqual(self.db.job_locks.count_documents({}), 0)

    def test_force_reassesses_links_after_a_regular_run_wins_the_lease(self):
        self.add("W1", ["previous", "unfinished"], completed=True)
        self.prepared.modify_model("repo_links", "W1", RepoLink,
                                   lambda row: row.links[1].set_verdict(ClassificationStatus.PENDING))
        second = PreparedStore(self.db, "second")
        second.upsert_models("publications", [self.publication()])
        second.upsert_models("repo_links", [self.row()])
        reply = self.reply(lambda prompt: ANSWER)

        @contextmanager
        def run_regular_first(*args):
            with patch("pauk.pipeline.stages.link_relevance.held", held):
                self.assertEqual(self.stage(second).run(), {"publications": 1})
            with held(*args):
                yield

        with patch("pauk.pipeline.stages.link_relevance.held", run_regular_first):
            self.assertEqual(self.stage(force=True).run(), {"publications": 1})

        self.assertEqual(reply.call_count, 3)
        self.assertIn(f"{URL}previous\n", reply.call_args_list[1].args[0])

    def test_stop_during_forced_run_keeps_last_complete_code_and_resumes_only_unfinished_link(self):
        self.add("W1", ["one", "two", "three"], completed=True)
        self.add("W2", ["not-started"], completed=True)
        second_call = threading.Event()
        stopped = threading.Event()
        stop_request = RuntimeError("stop requested")

        def call(prompt):
            if f"{URL}two\n" in prompt:
                second_call.set()
                self.assertTrue(stopped.wait(TIMEOUT))
            return {**ANSWER, "is_authors_artifact": False}

        def progress(*args):
            if second_call.is_set():
                raise stop_request

        def create(*args, cancel, **kwargs):
            nonlocal stopped
            stopped = cancel
            return self.factory.return_value

        reply = self.reply(call)
        self.factory.side_effect = create
        last_code = self.publication().code_url
        with self.assertRaises(RuntimeError) as error:
            self.stage(on_progress=progress, workers=1, force=True).run()
        self.assertIs(error.exception, stop_request)
        self.assertEqual(reply.call_count, 2)
        self.assertEqual([link.classification_status for link in self.row().links], [
            ClassificationStatus.CLASSIFIED, ClassificationStatus.CLASSIFIED, ClassificationStatus.PENDING,
        ])
        self.assertEqual(self.publication().code_url, last_code)
        self.assertEqual(self.publication().processing[STAGE].status, ProcessingStatus.FAILED)
        self.assertEqual(self.publication("W2").processing[STAGE].attempts, 1)

        reply = self.reply(lambda prompt: ANSWER)
        self.assertEqual(self.stage().run(), {"publications": 1})
        reply.assert_called_once()
        self.assertIn(f"{URL}three\n", reply.call_args.args[0])
        self.assertEqual(json.loads(self.publication().code_url), [URL + "three"])

    def test_cli_limit_saves_partial_result_and_prevents_more_calls(self):
        self.add("W1", ["paid", "limit", "another"])
        self.add("W2", ["later"])
        reply = self.reply([ANSWER, SubscriptionLimitError("limit reached")])

        with self.assertRaisesRegex(SubscriptionLimitError, "limit reached"):
            self.stage(provider="claude:haiku", workers=1).run()

        self.assertEqual(reply.call_count, 2)
        self.assertTrue(self.row().links[0].is_relevant)
        self.assertEqual(self.publication().processing[STAGE].status, ProcessingStatus.FAILED)
        self.assertNotIn(STAGE, self.publication("W2").processing)
        self.assertEqual(self.db.job_locks.count_documents({}), 0)

    def test_cli_runs_two_publications_at_once(self):
        self.add("W1", ["first"])
        self.add("W2", ["second"])
        barrier = threading.Barrier(2)

        def run_cli(command, prompt, env, timeout, cwd, *, cancel):
            barrier.wait(TIMEOUT)
            return 0, json.dumps({"type": "result", "result": json.dumps(ANSWER)}), ""

        self.factory.side_effect = llm_client
        with (patch("pauk.sources.llm.shutil.which", return_value="/usr/bin/claude"),
              patch("pauk.sources.llm._run_cli", side_effect=run_cli)):
            self.assertEqual(self.stage(provider="claude:haiku").run(), {"publications": 2})
        self.assertTrue(self.publication("W1").has_code)
        self.assertTrue(self.publication("W2").has_code)
        self.assertEqual(self.factory.call_count, 2)
        self.assertIs(self.factory.call_args_list[0].kwargs["cli_failures"],
                      self.factory.call_args_list[1].kwargs["cli_failures"])

    def test_openrouter_budget_stops_window_and_saves_in_flight_reply(self):
        self.add("W1", ["in-flight", "later"])
        self.add("W2", ["quota"])
        self.add("W3", ["outside-window"])
        first_started = threading.Event()

        def create(*args, cancel, **kwargs):
            client = llm_client(*args, cancel=cancel, **kwargs)
            self.assertIsInstance(client, OpenRouterClient)

            def post(url, **options):
                prompt = options["json"]["messages"][-1]["content"]
                response = Mock(headers={})
                if f"{URL}quota\n" in prompt:
                    self.assertTrue(first_started.wait(TIMEOUT))
                    response.status_code = 402
                    response.json.return_value = {"error": {"metadata": {"limit_source": "openrouter_key_limit"}}}
                else:
                    self.assertIn(f"{URL}in-flight\n", prompt)
                    first_started.set()
                    self.assertTrue(cancel.wait(TIMEOUT))
                    response.status_code = 200
                    response.json.return_value = {"choices": [{"message": {"content": json.dumps(ANSWER)}}]}
                return response

            client.session.post = Mock(side_effect=post)
            return client

        self.factory.side_effect = create
        with self.assertRaisesRegex(SubscriptionLimitError, "spending limit"):
            self.stage().run()
        self.assertTrue(self.row().links[0].is_relevant)
        self.assertEqual(self.row().links[1].classification_status, ClassificationStatus.PENDING)
        self.assertNotIn(STAGE, self.publication("W3").processing)
        self.assertIn("spending limit", self.publication("W2").processing[STAGE].error)
        failure = self.db.llm_logs_link_relevance.find_one({"context.publication_id": "W2"})
        self.assertIn("spending limit", failure["error"])
        self.assertEqual(failure["raw_response"]["error"]["metadata"]["limit_source"], "openrouter_key_limit")

    def test_user_cancellation_releases_a_worker_reading_openrouter_headers_or_body(self):
        for read in ("headers", "body"):
            with self.subTest(read=read):
                pub_id = f"work-{read}"
                self.add(pub_id, [read])
                started = threading.Event()
                release = threading.Event()

                def respond(handler, *, read=read, started=started, release=release):
                    if read == "body":
                        handler.send_response(200)
                        handler.send_header("Content-Length", "100")
                        handler.end_headers()
                        handler.wfile.write(b" ")
                    started.set()
                    release.wait(TIMEOUT * 2)

                def progress(*args, started=started):
                    if started.is_set():
                        raise CancelledError

                self.factory.side_effect = llm_client
                stage = self.stage(on_progress=progress, workers=1)
                with _local_openrouter(respond), ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(stage.run)
                    try:
                        self.assertTrue(started.wait(TIMEOUT))
                        with self.assertRaises(CancelledError):
                            future.result(timeout=TIMEOUT)
                    finally:
                        release.set()
                self.assertEqual(self.row(pub_id).links[0].classification_status, ClassificationStatus.PENDING)
                self.assertEqual(self.db.job_locks.count_documents({}), 0)
                self.prepared.write_rows("publications", [])
                self.prepared.write_rows("repo_links", [])

    def test_openrouter_request_has_a_deadline_even_while_bytes_are_arriving(self):
        release = threading.Event()
        started = threading.Event()

        def respond(handler):
            handler.send_response(200)
            handler.send_header("Content-Length", "10000")
            handler.end_headers()
            handler.wfile.write(b" ")
            started.set()
            while not release.wait(0.02):
                handler.wfile.write(b" ")

        with (_local_openrouter(respond), patch("pauk.sources.llm._TRANSIENT_RETRIES", 0),
              ThreadPoolExecutor(max_workers=1) as pool):
            client = OpenRouterClient(timeout=0.5, api_key="local-test", model="test")
            self.addCleanup(client.close)
            future = pool.submit(client.chat_json, "test")
            try:
                self.assertTrue(started.wait(TIMEOUT))
                self.assertIsNone(future.result(timeout=TIMEOUT))
            finally:
                release.set()

    def test_manual_verdict_survives_title_edit_and_force(self):
        self.add("W1", ["automatic"])
        manual_url = URL + "manual"
        self.prepared.modify_model("repo_links", "W1", RepoLink,
                                   lambda row: row.links.append(CodeLink(url=manual_url, is_relevant=True)))
        reply = self.reply(lambda prompt: {**ANSWER, "is_authors_artifact": False})
        self.stage().run()
        self.prepared.modify_model("publications", "W1", Publication,
                                   lambda pub: setattr(pub, "title", "corrected title"))
        self.stage().run()
        self.stage(force=True).run()
        self.assertEqual(reply.call_count, 3)
        self.assertTrue(all(manual_url not in call.args[0] for call in reply.call_args_list))
        self.assertEqual(json.loads(self.publication().code_url), [manual_url])

    def test_repositories_updates_availability_without_reverting_new_verdicts(self):
        self.add("W1", ["repo"], completed=True)
        second = PreparedStore(self.db, "second")
        second.upsert_models("publications", [self.publication()])
        second.upsert_models("repo_links", [self.row()])
        reply = self.reply(lambda prompt: {**ANSWER, "is_authors_artifact": False})

        def fetch_repository(*args):
            self.stage(force=True).run()
            return {"html_url": URL + "repo", "name": "repo", "id": 1,
                    "owner": {"login": "org", "type": "Organization"}}

        with patch("pauk.pipeline.stages.repositories.GitHubClient") as github:
            github.return_value.get_repository.side_effect = fetch_repository
            github.return_value.has_readme.return_value = True
            RepositoriesStage(second, RawStore(self.db, "second")).run()

        link = self.row().links[0]
        self.assertEqual(link.availability, "available")
        self.assertIs(link.is_relevant, False)
        [repo] = second.read_models("repositories", Repository)
        self.assertEqual(repo.publication_ids, [])
        self.assertEqual(self.stage().run(), {"publications": 0})
        self.assertFalse(self.publication().has_code)
        reply.assert_called_once()

    def test_extraction_skip_does_not_overwrite_another_groups_verdict(self):
        self.add("W1", ["repo"])
        self.prepared.modify_model("publications", "W1", Publication, lambda pub: pub.processing.update({
            "code_links": ProcessingState(status=ProcessingStatus.COMPLETED),
        }))
        second = PreparedStore(self.db, "second")
        second.upsert_models("publications", [self.publication()])
        second.upsert_models("repo_links", [self.row()])
        reply = self.reply(lambda prompt: ANSWER)

        extract = CodeLinksStage(second, RawStore(self.db, second.group))
        fetch_all = extract._fetch_all

        def while_starting_extraction(*args):
            self.stage().run()
            return fetch_all(*args)

        with patch.object(extract, "_fetch_all", side_effect=while_starting_extraction):
            result = extract.run()

        self.assertEqual(result["publications"], 0)
        self.assertEqual(self.publication().processing[STAGE].status, ProcessingStatus.COMPLETED)
        self.assertTrue(self.row().links[0].is_relevant)
        self.assertEqual(self.stage().run(), {"publications": 0})
        reply.assert_called_once()

    def test_extraction_retries_unchanged_evidence_without_reverting_new_verdict(self):
        self.prepared.upsert_models("publications", [
            Publication(id="W1", title="A paper", abstract=f"Our code: {URL}repo."),
        ])
        with tempfile.TemporaryDirectory() as directory:
            config = Settings(data_dir=Path(directory), pdf_crawler_url="")
            CodeLinksStage(self.prepared, RawStore(self.db, self.prepared.group), config).run()
            self.prepared.modify_model("publications", "W1", Publication,
                                       lambda pub: pub.processing.pop("code_links"))
            second = PreparedStore(self.db, "second")
            second.upsert_models("publications", [self.publication()])
            second.upsert_models("repo_links", [self.row()])
            reply = self.reply(lambda prompt: ANSWER)

            stage = CodeLinksStage(second, RawStore(self.db, second.group), config)
            primary_pdf = stage._primary_pdf_workflow

            def during_extraction(*args):
                self.stage().run()
                self.prepared.modify_model("repo_links", "W1", RepoLink,
                                           lambda row: setattr(row.links[0], "availability", "available"))
                return primary_pdf(*args)

            with patch.object(stage, "_primary_pdf_workflow", side_effect=during_extraction):
                self.assertEqual(stage.run()["publications"], 1)

        self.assertTrue(self.row().links[0].is_relevant)
        self.assertEqual(self.row().links[0].availability, "available")
        self.assertEqual(self.publication().processing[STAGE].status, ProcessingStatus.COMPLETED)
        self.assertEqual(self.stage().run(), {"publications": 0})
        reply.assert_called_once()

    def test_new_evidence_during_request_is_used_on_resume(self):
        self.add("W1", ["repo"])

        def call(prompt):
            def replace(row):
                row.links[0].occurrences = [LinkOccurrence(context="new evidence")]

            self.prepared.modify_model("repo_links", "W1", RepoLink, replace)
            return ANSWER

        self.reply(call)
        self.assertEqual(self.stage().run(), {"publications": 0})
        self.assertEqual(self.row().links[0].classification_status, ClassificationStatus.PENDING)
        self.assertEqual(self.publication().processing[STAGE].status, ProcessingStatus.NOT_STARTED)

        reply = self.reply(lambda prompt: ANSWER)
        self.stage().run()
        self.assertIn("new evidence", reply.call_args.args[0])
        self.assertTrue(self.publication().has_code)

    def test_refreshing_one_link_keeps_other_verdicts_and_retries_only_new_evidence(self):
        self.add("W1", ["unchanged", "changed", "removed"])

        def call(prompt):
            if f"{URL}changed\n" in prompt:
                def refresh(row):
                    unchanged, changed, _ = row.links
                    changed.occurrences = [LinkOccurrence(context="updated context")]
                    row.links = [changed, CodeLink(url=URL + "added"), unchanged]

                self.prepared.modify_model("repo_links", "W1", RepoLink, refresh)
                self.prepared.modify_model("publications", "W1", Publication, Publication.invalidate_link_relevance)
            return ANSWER

        self.reply(call)
        self.stage().run()
        self.assertIsNone(self.publication().code_url)
        self.assertEqual(self.publication().processing[STAGE].status, ProcessingStatus.NOT_STARTED)
        self.assertEqual([(link.url, link.classification_status) for link in self.row().links], [
            (URL + "changed", ClassificationStatus.PENDING),
            (URL + "added", ClassificationStatus.PENDING),
            (URL + "unchanged", ClassificationStatus.CLASSIFIED),
        ])

        reply = self.reply(lambda prompt: ANSWER)
        self.stage().run()
        self.assertEqual(reply.call_count, 2)
        self.assertIn("updated context", reply.call_args_list[0].args[0])
        self.assertIn(f"{URL}added\n", reply.call_args_list[1].args[0])
        self.assertEqual(json.loads(self.publication().code_url), [
            URL + "changed", URL + "added", URL + "unchanged",
        ])

    def test_title_change_requires_new_verdicts_for_all_model_links(self):
        self.add("W1", ["first", "second"])

        def call(prompt):
            self.prepared.modify_model("publications", "W1", Publication,
                                       lambda pub: setattr(pub, "title", "corrected title"))
            return ANSWER

        self.reply(call)
        self.stage().run()
        self.assertTrue(all(link.classification_status == ClassificationStatus.PENDING for link in self.row().links))
        self.assertIsNone(self.publication().code_url)

        reply = self.reply(lambda prompt: ANSWER)
        self.stage().run()
        self.assertEqual(reply.call_count, 2)
        self.assertTrue(all("corrected title" in call.args[0] for call in reply.call_args_list))
        self.assertTrue(self.publication().has_code)

    def test_normalization_preserves_verdict_only_for_the_same_title(self):
        record = PublicationSourceRecord(
            source="openalex", source_id="W1", title="Original title",
            abstract=f"Source code: {URL}repo.",
        )
        reply = self.reply(lambda prompt: ANSWER)
        self.prepared.upsert_models("publications", [build_publication("W1", [record])])
        with tempfile.TemporaryDirectory() as temp:
            config = Settings(data_dir=Path(temp), pdf_crawler_url="")
            CodeLinksStage(self.prepared, RawStore(self.db, "first"), config).run()
            self.stage().run()
            reply.assert_called_once()

            for field, value in (("journal", "new journal"), ("title", "corrected title")):
                record = record.model_copy(update={field: value})
                normalized = build_publication("W1", [record], self.publication())
                self.assertEqual(normalized.processing[STAGE].status, ProcessingStatus.NOT_STARTED)
                self.prepared.upsert_models("publications", [normalized])
                CodeLinksStage(self.prepared, RawStore(self.db, "first"), config).run()
                self.stage().run()
                self.assertEqual(reply.call_count, 1 if field == "journal" else 2)
            self.assertIn("corrected title", reply.call_args.args[0])

    def test_relevance_waits_for_extraction_after_a_source_record_changes(self):
        record = PublicationSourceRecord(
            source="openalex", source_id="W1", title="Paper", abstract=f"Source code: {URL}old.",
        )
        self.prepared.upsert_models("publications", [build_publication("W1", [record])])
        with tempfile.TemporaryDirectory() as temp:
            config = Settings(data_dir=Path(temp), pdf_crawler_url="")
            extract = CodeLinksStage(self.prepared, RawStore(self.db, self.prepared.group), config)
            self.reply(lambda _: ANSWER)
            extract.run()
            self.stage().run()
            self.assertEqual(json.loads(self.publication().code_url), [URL + "old"])

            record = record.model_copy(update={"abstract": f"Source code: {URL}new."})
            self.prepared.upsert_models("publications", [build_publication("W1", [record], self.publication())])
            reply = self.reply(lambda _: ANSWER)
            for force in (False, True):
                self.assertEqual(self.stage(force=force).run(), {"publications": 0})
                self.assertIsNone(self.publication().code_url)
            reply.assert_not_called()

            extract.run()
            self.stage().run()
            self.assertEqual(json.loads(self.publication().code_url), [URL + "new"])
            reply.assert_called_once()

    def test_source_record_change_during_a_request_discards_the_old_verdict(self):
        record = PublicationSourceRecord(
            source="openalex", source_id="W1", title="Paper", abstract=f"Source code: {URL}old.",
        )
        self.prepared.upsert_models("publications", [build_publication("W1", [record])])
        with tempfile.TemporaryDirectory() as temp:
            config = Settings(data_dir=Path(temp), pdf_crawler_url="")
            extract = CodeLinksStage(self.prepared, RawStore(self.db, self.prepared.group), config)
            extract.run()

            def normalize_while_waiting(_prompt):
                updated = record.model_copy(update={"abstract": f"Source code: {URL}new."})
                self.prepared.upsert_models("publications", [build_publication("W1", [updated], self.publication())])
                return ANSWER

            self.reply(normalize_while_waiting)
            self.assertEqual(self.stage().run(), {"publications": 0})
            self.assertEqual(self.row().links[0].classification_status, ClassificationStatus.PENDING)
            self.assertIsNone(self.publication().code_url)

    def test_concurrent_changes_to_unrelated_fields_survive(self):
        self.add("W1", ["repo"])

        def call(prompt):
            self.prepared.modify_model("publications", "W1", Publication,
                                       lambda pub: setattr(pub, "journal", "new journal"))
            self.prepared.modify_model("repo_links", "W1", RepoLink,
                                       lambda row: setattr(row.links[0], "availability", "available"))
            return ANSWER

        self.reply(call)
        self.assertEqual(self.stage().run(), {"publications": 1})
        self.assertTrue(self.publication().has_code)
        self.assertEqual(self.publication().journal, "new journal")
        self.assertEqual(self.row().links[0].availability, "available")

    def test_publication_that_left_the_group_is_not_claimed_again(self):
        self.add("W1", ["leaving"])
        self.add("W2", ["remaining"])
        second = PreparedStore(self.db, "second")
        second.upsert_models("publications", [self.publication()])
        second.upsert_models("repo_links", [self.row()])

        def detach(prompt):
            if f"{URL}leaving\n" in prompt:
                self.prepared.write_models("publications", [self.publication("W2")])
                self.prepared.write_models("repo_links", [self.row("W2")])
            return ANSWER

        self.reply(detach)
        self.assertEqual(self.stage(workers=1).run(), {"publications": 1})
        self.assertEqual(self.db.publications.find_one({"_id": "W1"})["groups"], ["second"])
        self.assertEqual(self.db.repo_links.find_one({"_id": "W1"})["groups"], ["second"])
        self.assertTrue(self.publication("W2").has_code)

    def test_disappearing_link_row_does_not_stop_other_publications(self):
        self.add("W1", ["deleted"])
        self.add("W2", ["remaining"])

        def delete(prompt):
            if f"{URL}deleted\n" in prompt:
                self.prepared.write_models("repo_links", [self.row("W2")])
            return ANSWER

        self.reply(delete)
        self.assertEqual(self.stage(workers=1).run(), {"publications": 1})
        self.assertIsNone(self.db.repo_links.find_one({"_id": "W1"}))
        self.assertTrue(self.publication("W2").has_code)

    def test_persisted_verdict_is_reused_if_writing_publication_fails(self):
        self.add("W1", ["repo"])
        modify_model = self.prepared.modify_model

        def fail_second_write(entity, identifier, model, change, **options):
            if entity == "publications" and self.row().links[0].is_relevant is True:
                raise PyMongoError("write failed")
            return modify_model(entity, identifier, model, change, **options)

        reply = self.reply(lambda prompt: ANSWER)
        with (patch.object(self.prepared, "modify_model", fail_second_write),
              self.assertRaisesRegex(PyMongoError, "write failed")):
            self.stage().run()

        self.assertTrue(self.row().links[0].is_relevant)
        self.assertEqual(self.publication().processing[STAGE].status, ProcessingStatus.NOT_STARTED)
        self.assertEqual(self.db.job_locks.count_documents({}), 0)
        self.assertEqual(self.stage().run(), {"publications": 1})
        self.assertEqual(self.stage().run(), {"publications": 0})
        reply.assert_called_once()
        self.assertTrue(self.publication().has_code)

    def test_publish_after_failed_publication_write_preserves_the_last_complete_verdict(self):
        self.add("W1", ["repo"], completed=True)
        self.prepared.upsert_models("repositories", [
            Repository(id="github_org_repo", url=URL + "repo", name="repo", publication_ids=["W1"]),
        ])
        graph = RecordingNeo4jClient()

        def publish():
            load_prepared_rows(graph, {
                filename: list(self.prepared.read_rows(entity))
                for entity, filename in ENTITY_FILES.items()
            })

        publish()
        write = self.prepared.modify_model

        def fail_final_write(entity, identifier, model, change, **options):
            if entity == "publications" and self.row().links[0].is_relevant is False:
                raise PyMongoError("publication write failed")
            return write(entity, identifier, model, change, **options)

        self.reply(lambda prompt: {**ANSWER, "is_authors_artifact": False})
        with (patch.object(self.prepared, "modify_model", fail_final_write),
              self.assertRaisesRegex(PyMongoError, "publication write failed")):
            self.stage(force=True).run()

        self.assertIs(self.row().links[0].is_relevant, False)
        publish()
        self.assertTrue(graph.nodes["Publication"]["W1"]["has_code"])
        edge = graph.edges["Publication", "MENTIONS_LINK", "Repository", "W1", URL + "repo"]
        self.assertIs(edge["is_relevant"], True)
        self.assertIn(("Repository", "IMPLEMENTS", "Publication", "github_org_repo", "W1"), graph.edges)

    def test_publishing_during_evidence_refresh_keeps_the_last_complete_verdict(self):
        def abstract(suffix):
            return f"Our implementation: {URL}repo. " + "context " * 120 + f"Another link: {URL}{suffix}."

        def publish(graph):
            load_prepared_rows(graph, {
                filename: list(self.prepared.read_rows(entity))
                for entity, filename in ENTITY_FILES.items()
            })

        self.prepared.upsert_models("publications", [Publication(id="W1", title="Paper", abstract=abstract("old"))])
        with tempfile.TemporaryDirectory() as directory:
            config = Settings(data_dir=Path(directory), pdf_crawler_url="")
            extract = CodeLinksStage(self.prepared, RawStore(self.db, self.prepared.group), config)
            extract.run()
            self.reply(lambda prompt: {**ANSWER, "is_authors_artifact": f"{URL}repo\n" in prompt})
            self.stage().run()
            self.prepared.upsert_models("repositories", [
                Repository(id="github_org_repo", name="repo", url=URL + "repo", publication_ids=["W1"]),
            ])
            graph = RecordingNeo4jClient()
            publish(graph)

            def update_evidence(prompt):
                if f"{URL}old\n" in prompt:
                    def change(pub):
                        pub.abstract = abstract("new")
                        pub.processing.pop("code_links")

                    self.prepared.modify_model("publications", "W1", Publication, change)
                    extract.run()
                return {**ANSWER, "is_authors_artifact": False}

            self.reply(update_evidence)
            self.stage(force=True).run()

        self.assertIs(self.row().links[0].is_relevant, False)
        publish(graph)
        edge = graph.edges["Publication", "MENTIONS_LINK", "Repository", "W1", URL + "repo"]
        self.assertTrue(graph.nodes["Publication"]["W1"]["has_code"])
        self.assertIs(edge["is_relevant"], True)

    def test_publish_between_extraction_writes_preserves_a_completed_verdict(self):
        atlas = f"Our implementation is documented at {URL}repo."
        self.prepared.upsert_models("publications", [Publication(id="W1", title="Paper", abstract=atlas)])
        self.prepared.upsert_models("repositories", [Repository(
            id="github_org_repo", url=URL + "repo", name="repo", publication_ids=["W1"],
        )])
        graph = RecordingNeo4jClient()
        with tempfile.TemporaryDirectory() as directory:
            config = Settings(data_dir=Path(directory), pdf_crawler_url="")
            extract = CodeLinksStage(self.prepared, RawStore(self.db, self.prepared.group), config)
            extract.run()
            self.reply(lambda prompt: ANSWER)
            self.stage().run()
            edge = "Publication", "MENTIONS_LINK", "Repository", "W1", URL + "repo"
            previous = next(self.prepared.read_rows("publications"))
            write = self.prepared.modify_model
            observed = []

            def publish_after_links(entity, identifier, model, change, **options):
                if entity != "repo_links":
                    return write(entity, identifier, model, change, **options)
                confirm = options["confirm"]

                def publish_before_confirmation(row):
                    load.load_jsonl_group(config, self.db, self.prepared.group)
                    processing = self.publication().processing
                    observed.append((processing["code_links"].status, processing[STAGE].status, graph.edges[edge].get("is_relevant")))
                    # A publisher can hold an earlier publication row while reading fresh links.
                    mixed_rows = {
                        filename: list(self.prepared.read_rows(name)) for name, filename in ENTITY_FILES.items()
                    }
                    mixed_rows["publications.jsonl"] = [previous]
                    load_prepared_rows(graph, mixed_rows)
                    observed.append(graph.edges[edge].get("is_relevant"))
                    return confirm(row)

                return write(entity, identifier, model, change, **(options | {"confirm": publish_before_confirmation}))

            def change(pub):
                pub.abstract = f"We used the dependency {URL}repo."

            with (patch.object(load, "audited_client", return_value=graph), patch.object(load, "create_constraints")):
                load.load_jsonl_group(config, self.db, self.prepared.group)
                write("publications", "W1", Publication, change)
                extract.force = True
                with patch.object(self.prepared, "modify_model", publish_after_links):
                    extract.run()
                self.assertEqual(observed, [(ProcessingStatus.NOT_STARTED, ProcessingStatus.NOT_STARTED, True), True])
                self.reply(lambda prompt: {**ANSWER, "is_authors_artifact": False})
                self.stage().run()
                load.load_jsonl_group(config, self.db, self.prepared.group)
                self.assertIs(graph.edges[edge]["is_relevant"], False)

    def test_evidence_replaced_after_link_write_does_not_publish_old_verdict(self):
        self.add("W1", ["repo"])
        before = self.row()
        modify_model = self.prepared.modify_model

        def replace_before_pub_write(entity, identifier, model, change, **options):
            if entity == "publications" and self.row().links[0].is_relevant is True:
                self.prepared.upsert_models("repo_links", [before])
            return modify_model(entity, identifier, model, change, **options)

        reply = self.reply(lambda prompt: ANSWER)
        with patch.object(self.prepared, "modify_model", replace_before_pub_write):
            self.assertEqual(self.stage().run(), {"publications": 0})
        self.assertFalse(self.publication().has_code)
        self.assertEqual(self.publication().processing[STAGE].status, ProcessingStatus.NOT_STARTED)
        self.assertEqual(self.stage().run(), {"publications": 1})
        self.assertEqual(reply.call_count, 2)

    def test_valid_response_survives_a_failed_audit_insert(self):
        self.add("W1", ["first", "second"])
        reply = self.reply(lambda prompt: ANSWER)

        with (patch("pauk.pipeline.stages.link_relevance.LlmLogStore.record", side_effect=PyMongoError("audit")),
              self.assertRaisesRegex(PyMongoError, "audit")):
            self.stage().run()

        self.assertTrue(self.row().links[0].is_relevant)
        self.assertEqual(self.row().links[1].classification_status, ClassificationStatus.PENDING)
        self.assertEqual(self.stage().run(), {"publications": 1})
        self.assertEqual(reply.call_count, 2)
        self.assertIn(f"{URL}second\n", reply.call_args.args[0])

    def test_changed_link_set_reopens_completed_publication_even_if_status_was_kept(self):
        self.add("W1", ["repo"])

        reply = self.reply(lambda prompt: ANSWER)
        self.stage().run()
        self.prepared.modify_model("repo_links", "W1", RepoLink, lambda row: row.links.clear())
        self.assertEqual(self.stage().run(), {"publications": 1})
        self.assertEqual(self.publication().processing[STAGE].status, ProcessingStatus.COMPLETED_EMPTY)
        self.assertFalse(self.publication().has_code)
        reply.assert_called_once()

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_removing_last_link_retracts_automatic_claim_and_keeps_curated_claim(self, github):
        self.add("W1", ["repo"])
        self.add("W2", ["repo"])
        github.return_value.get_repository.return_value = {
            "html_url": URL + "repo", "name": "repo", "id": 1, "owner": {"login": "org"},
        }
        github.return_value.has_readme.return_value = True
        stage = RepositoriesStage(self.prepared, RawStore(self.db, self.prepared.group))
        self.reply(lambda prompt: ANSWER)
        self.stage().run()
        stage.run()

        self.prepared.modify_model("repositories", "github_org_repo", Repository,
                                   lambda repo: repo.add_curated_publication("W2"))
        for pub_id in ("W1", "W2"):
            self.prepared.modify_model("repo_links", pub_id, RepoLink, lambda row: row.links.clear())
        self.stage().run()
        stage.run()
        [repo] = self.prepared.read_models("repositories", Repository)
        self.assertEqual(repo.publication_ids, ["W2"])
        graph = RecordingNeo4jClient()
        load_prepared_rows(graph, {
            filename: list(self.prepared.read_rows(entity)) for entity, filename in ENTITY_FILES.items()
        })
        self.assertNotIn(("Repository", "IMPLEMENTS", "Publication", repo.id, "W1"), graph.edges)
        self.assertIn(("Repository", "IMPLEMENTS", "Publication", repo.id, "W2"), graph.edges)

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_scoped_run_preserves_a_claim_for_a_renamed_repository(self, github):
        self.add("W1", ["old"])
        github.return_value.get_repository.return_value = {
            "html_url": URL + "new", "name": "new", "id": 1, "owner": {"login": "org"},
        }
        github.return_value.has_readme.return_value = True
        raw = RawStore(self.db, self.prepared.group)
        self.reply(lambda _: ANSWER)
        self.stage().run()
        RepositoriesStage(self.prepared, raw).run()
        [repo] = self.prepared.read_models("repositories", Repository)
        self.assertEqual(repo.id, "github_org_new")
        self.assertEqual(repo.automatic_publication_ids, ["W1"])
        selected = PreparedSelection("repositories", frozenset({repo.id}))
        graph = RecordingNeo4jClient()
        edge = "Repository", "IMPLEMENTS", "Publication", repo.id, "W1"

        for field in ("cited_urls", "merged_ids"):
            with self.subTest(without=field):
                self.prepared.upsert_models("repositories", [repo.model_copy(update={field: []})])
                RepositoriesStage(self.prepared, raw, selection=selected).run()
                [saved] = self.prepared.read_models("repositories", Repository)
                self.assertEqual(saved.automatic_publication_ids, ["W1"])
                load_prepared_rows(graph, {
                    filename: list(self.prepared.read_rows(entity)) for entity, filename in ENTITY_FILES.items()
                })
                self.assertIn(edge, graph.edges)
        github.return_value.get_repository.assert_called_once_with("org", "old")

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_publishing_another_group_preserves_then_withdraws_a_confirmed_claim(self, github):
        self.add("W1", ["old"])
        github.return_value.get_repository.return_value = {
            "html_url": URL + "new", "name": "new", "id": 1, "owner": {"login": "org"},
        }
        github.return_value.has_readme.return_value = True
        self.reply(lambda _: ANSWER)
        self.stage().run()
        self.prepared.modify_model("publications", "W1", Publication, lambda pub: pub.processing.update(
            code_links=ProcessingState(status=ProcessingStatus.COMPLETED),
        ))
        RepositoriesStage(self.prepared, RawStore(self.db, self.prepared.group)).run()
        other = PreparedStore(self.db, "second")
        other.upsert_models("publications", [self.publication()])
        other.upsert_models("repo_links", [self.row()])
        self.assertEqual(list(other.read_models("repositories", Repository)), [])
        graph = RecordingNeo4jClient()
        config = Settings()
        edge = "Repository", "IMPLEMENTS", "Publication", "github_org_new", "W1"
        mention = "Publication", "MENTIONS_LINK", "Repository", "W1", URL + "new"
        candidate = "Publication", "MENTIONS_LINK", "LinkCandidate", "W1", URL + "old"
        with patch.object(load, "audited_client", return_value=graph), patch.object(load, "create_constraints"):
            load.load_jsonl_group(config, self.db, other.group)
            self.assertNotIn(edge, graph.edges)
            load.load_jsonl_group(config, self.db, self.prepared.group)
            self.assertIn(edge, graph.edges)
            load.load_jsonl_group(config, self.db, other.group)
            self.assertIn(edge, graph.edges)
            self.assertIn(mention, graph.edges)
            self.assertNotIn(candidate, graph.edges)

            self.reply(lambda _: {**ANSWER, "is_authors_artifact": False})
            self.stage(other, force=True).run()
            for group in (other.group, self.prepared.group):
                load.load_jsonl_group(config, self.db, group)
                self.assertNotIn(edge, graph.edges)

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_metadata_refresh_preserves_curated_claims_written_during_fetch(self, github):
        self.add("W1", ["repo"], completed=True)
        repo_id = "github_org_repo"
        self.prepared.upsert_models("repositories", [Repository(id=repo_id, name="repo", url=URL + "repo")])
        curated = PreparedStore(self.db, "curated")

        def fetch(*_args):
            curated.modify_model("repositories", repo_id, Repository, lambda repo: repo.add_curated_publication("W2"))
            return {"html_url": URL + "repo", "name": "repo", "id": 1, "owner": {"login": "org"}}

        github.return_value.get_repository.side_effect = fetch
        github.return_value.has_readme.return_value = True
        RepositoriesStage(self.prepared, RawStore(self.db, self.prepared.group)).run()
        [repo] = curated.read_models("repositories", Repository)
        self.assertEqual(repo.curated_publication_ids, ["W2"])
        self.assertEqual(repo.automatic_publication_ids, ["W1"])
        self.assertCountEqual(repo.publication_ids, ["W1", "W2"])

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_rename_keeps_a_source_edited_before_removing_it(self, github):
        old_id = "github_org_old"
        new_id = "github_org_new"
        self.add("W1", ["old"], completed=True)
        self.prepared.upsert_models("repositories", [Repository(id=old_id, name="old", url=URL + "old")])
        def fetch(*_args):
            def save_contributors(repo):
                repo.contributors = ["contributor"]
                repo.processing["repo_people"] = ProcessingState(status=ProcessingStatus.COMPLETED)

            self.prepared.modify_model("repositories", old_id, Repository, save_contributors)
            return {"html_url": URL + "new", "name": "new", "id": 1, "owner": {"login": "org"}}

        github.return_value.get_repository.side_effect = fetch
        github.return_value.has_readme.return_value = True
        detach_row = self.prepared.detach_row

        def claim_then_detach(entity, identifier, version):
            self.prepared.modify_model(entity, identifier, Repository, lambda repo: repo.add_curated_publication("W2"))
            return detach_row(entity, identifier, version)

        stage = RepositoriesStage(self.prepared, RawStore(self.db, self.prepared.group))
        with patch.object(self.prepared, "detach_row", side_effect=claim_then_detach):
            stage.run()
        self.assertEqual({repo.id for repo in self.prepared.read_models("repositories", Repository)}, {old_id, new_id})
        stage.run()
        [repo] = self.prepared.read_models("repositories", Repository)
        self.assertEqual(repo.id, new_id)
        self.assertEqual(repo.curated_publication_ids, ["W2"])
        self.assertEqual(repo.automatic_publication_ids, ["W1"])
        self.assertEqual(repo.contributors, ["contributor"])
        self.assertEqual(repo.processing["repo_people"].status, ProcessingStatus.COMPLETED)

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_current_repository_address_wins_over_a_historical_alias(self, github):
        self.add("W1", ["old"], completed=True)
        self.prepared.modify_model("publications", "W1", Publication, lambda pub: pub.processing.update(
            code_links=ProcessingState(status=ProcessingStatus.COMPLETED),
        ))
        source_id = "github_org_old"
        moved_id = "github_org_new"
        completed = {"repositories": ProcessingState(status=ProcessingStatus.COMPLETED)}
        moved = Repository(id=moved_id, name="new", url=URL + "new", github_id=1,
                           cited_urls=[URL + "old"], merged_ids=[source_id], processing=completed)
        current = Repository(id=source_id, name="old", url=URL + "old", github_id=2, processing=completed)
        self.prepared.upsert_models("repositories", [moved, current])
        github.return_value.get_repository.return_value = {
            "html_url": current.url, "name": current.name, "id": current.github_id, "owner": {"login": "org"},
        }
        RepositoriesStage(self.prepared, RawStore(self.db, self.prepared.group)).run()
        [saved] = self.prepared.get_models("repositories", [source_id], Repository)
        self.assertEqual(saved.automatic_publication_ids, ["W1"])
        github.return_value.get_repository.assert_called_once_with("org", "old")
        graph = RecordingNeo4jClient()
        graph.upsert_nodes_batch("Repository", [(moved_id, moved.model_dump(mode="json"))])
        with patch.object(load, "audited_client", return_value=graph), patch.object(load, "create_constraints"):
            load.load_jsonl_group(Settings(), self.db, self.prepared.group)
        self.assertCountEqual(graph.nodes["Repository"], [source_id, moved_id])
        self.assertIn(("Publication", "MENTIONS_LINK", "Repository", "W1", URL + "old"), graph.edges)
        self.assertNotIn(("Publication", "MENTIONS_LINK", "Repository", "W1", URL + "new"), graph.edges)
        self.assertIn(("Repository", "IMPLEMENTS", "Publication", source_id, "W1"), graph.edges)

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_a_reused_historical_address_is_discovered_before_claims_are_written(self, github):
        self.add("W1", ["old"], completed=True)
        current_id, moved_id = "github_org_old", "github_org_new"
        moved = Repository(id=moved_id, name="new", url=URL + "new", github_id=1,
                           cited_urls=[URL + "old"], merged_ids=[current_id],
                           processing={"repositories": ProcessingState(status=ProcessingStatus.COMPLETED)})
        moved.add_curated_publication("W2")
        self.prepared.upsert_models("repositories", [moved])

        def fetch(owner, name):
            return {"html_url": URL + name, "name": name, "owner": {"login": owner},
                    "id": 2 if name == "old" else 1}

        github.return_value.get_repository.side_effect = fetch
        github.return_value.has_readme.return_value = True
        config = Settings()
        raw = RawStore(self.db, self.prepared.group)
        selection = PreparedSelection("repositories", frozenset({moved_id}))
        RepositoriesStage(self.prepared, raw, config, selection=selection, force=True).run()
        [still_moved] = self.prepared.read_models("repositories", Repository)
        self.assertEqual(still_moved.publication_ids, ["W2"])

        github.return_value.get_repository.reset_mock()
        RepositoriesStage(self.prepared, raw, config, force=True).run()
        self.assertIn(("org", "old"), [call.args for call in github.return_value.get_repository.call_args_list])
        self.assertEqual(DedupStage(self.prepared, raw, config)._dedup_repositories(), {})
        repositories = {repo.id: repo for repo in self.prepared.read_models("repositories", Repository)}
        self.assertEqual(repositories[current_id].github_id, 2)
        self.assertEqual(repositories[current_id].automatic_publication_ids, ["W1"])
        self.assertEqual(repositories[moved_id].github_id, 1)
        self.assertEqual(repositories[moved_id].publication_ids, ["W2"])

        graph = RecordingNeo4jClient()
        with patch.object(load, "audited_client", return_value=graph), patch.object(load, "create_constraints"):
            load.load_jsonl_group(config, self.db, self.prepared.group)
        self.assertIn(("Publication", "MENTIONS_LINK", "Repository", "W1", URL + "old"), graph.edges)
        self.assertIn(("Repository", "IMPLEMENTS", "Publication", current_id, "W1"), graph.edges)
        self.assertNotIn(("Repository", "IMPLEMENTS", "Publication", moved_id, "W1"), graph.edges)
        self.assertEqual(dedup_graph_repositories(graph), (0, []))

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_reused_address_keeps_the_older_publications_repository(self, github):
        self.add("W1", ["old"], completed=True)
        relevance_key = self.row().relevance_key("W1")
        config = Settings()
        raw = RawStore(self.db, self.prepared.group)
        github.return_value.has_readme.return_value = True

        def metadata(name, identity):
            return {"html_url": URL + name, "name": name, "owner": {"login": "org"}, "id": identity}

        github.return_value.get_repository.return_value = metadata("new", 1)
        RepositoriesStage(self.prepared, raw, config).run()
        # Simulate the published association from before citation identities were stored.
        self.db.repo_links.update_one({"_id": "W1"}, {"$unset": {"links.0.repository_github_id": ""}})
        self.prepared.modify_model("publications", "W1", Publication, lambda pub: pub.processing.update(
            code_links=ProcessingState(status=ProcessingStatus.COMPLETED),
        ))
        graph = RecordingNeo4jClient()
        with patch.object(load, "audited_client", return_value=graph), patch.object(load, "create_constraints"):
            load.load_jsonl_group(config, self.db, self.prepared.group)
            self.add("W2", ["old"], completed=True)
            self.prepared.modify_model("publications", "W2", Publication, lambda pub: pub.processing.update(
                code_links=ProcessingState(status=ProcessingStatus.COMPLETED),
            ))
            github.return_value.get_repository.side_effect = lambda _, name: (
                metadata("old", 2) if name == "old" else metadata("new", 1)
            )
            for force in (False, True):
                RepositoriesStage(self.prepared, raw, config, force=force).run()
                load.load_jsonl_group(config, self.db, self.prepared.group)
                self.assertEqual({edge for edge in graph.edges if edge[1] == "IMPLEMENTS"}, {
                    ("Repository", "IMPLEMENTS", "Publication", "github_org_new", "W1"),
                    ("Repository", "IMPLEMENTS", "Publication", "github_org_old", "W2"),
                })
                self.assertEqual({edge for edge in graph.edges if edge[1] == "MENTIONS_LINK"}, {
                    ("Publication", "MENTIONS_LINK", "Repository", "W1", URL + "new"),
                    ("Publication", "MENTIONS_LINK", "Repository", "W2", URL + "old"),
                })
                self.assertEqual(self.row("W1").links[0].repository_github_id, 1)
                self.assertEqual(self.row("W2").links[0].repository_github_id, 2)
                self.assertEqual(self.row().relevance_key("W1"), relevance_key)

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_new_redirect_discovers_that_its_destination_was_reused(self, github):
        old = Repository(id="github_org_old", name="old", url=URL + "old", github_id=1,
                         processing={"repositories": ProcessingState(status=ProcessingStatus.COMPLETED)})
        other = PreparedStore(self.db, "second")
        other.upsert_models("repositories", [old])
        self.add("W1", ["redirect"], completed=True)
        client = github.return_value
        client.get_repository.return_value = {"id": 2, "name": "old", "html_url": URL + "old",
                                              "owner": {"login": "org"}}
        client.get_repository_by_id.return_value = {"id": 1, "name": "new", "html_url": URL + "new",
                                                    "owner": {"login": "org"}}
        client.has_readme.return_value = True

        RepositoriesStage(self.prepared, RawStore(self.db, self.prepared.group)).run()

        self.assertEqual(self.row().links[0].repository_github_id, 2)
        repositories = {repo.github_id: repo for repo in self.prepared.read_models("repositories", Repository)}
        self.assertEqual({key: repo.url for key, repo in repositories.items()}, {1: URL + "new", 2: URL + "old"})
        self.assertEqual(repositories[2].automatic_publication_ids, ["W1"])
        self.assertEqual(repositories[1].automatic_publication_ids, [])
        client.get_repository.assert_called_once_with("org", "redirect")
        client.get_repository_by_id.assert_called_once_with(1)
        graph = RecordingNeo4jClient()
        with patch.object(load, "audited_client", return_value=graph), patch.object(load, "create_constraints"):
            load.load_jsonl_group(Settings(), self.db, self.prepared.group)
        self.assertEqual(graph.edge_pairs("IMPLEMENTS"), {(repositories[2].id, "W1")})
        self.assertEqual(graph.edge_pairs("MENTIONS_LINK"), {("W1", URL + "old")})

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_legacy_mention_recovers_its_identity_before_publishing_a_reused_address(self, github):
        self.assert_legacy_mention_survives_reuse(github)

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_forced_extraction_preserves_a_legacy_mention_before_its_github_id_is_recovered(self, github):
        self.assert_legacy_mention_survives_reuse(github, rewrite="code_links")

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_reassessment_preserves_a_legacy_mention_before_its_github_id_is_recovered(self, github):
        self.assert_legacy_mention_survives_reuse(github, rewrite=STAGE)

    def assert_legacy_mention_survives_reuse(self, github, *, rewrite=None):
        done = ProcessingState(status=ProcessingStatus.COMPLETED)
        old_id = "github_org_old"
        self.prepared.upsert_models("repositories", [Repository(
            id=old_id, name="old", url=URL + "old", github_id=1, processing={"repositories": done},
        )])
        self.prepared.upsert_models("publications", [Publication(
            id="W1", title="W1", processing={"code_links": done, STAGE: done},
        )])
        self.prepared.upsert_models("repo_links", [RepoLink(publication_id="W1", links=[CodeLink(
            url=URL + "old", classification_status=ClassificationStatus.CLASSIFIED, is_relevant=False,
        )])])
        self.db.repo_links.update_one(
            {"_id": "W1"}, {"$unset": {"links.0.repository_github_id": "", "links.0.availability": ""}},
        )
        client = github.return_value
        client.get_repository.return_value = {"id": 2, "name": "old", "html_url": URL + "old",
                                              "owner": {"login": "org"}}
        client.get_repository_by_id.return_value = {"id": 1, "name": "new", "html_url": URL + "new",
                                                    "owner": {"login": "org"}}
        client.has_readme.return_value = True
        graph = RecordingNeo4jClient()
        raw = RawStore(self.db, self.prepared.group)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        config = Settings(data_dir=Path(directory.name), pdf_crawler_url="")
        stage = RepositoriesStage(self.prepared, raw, config)
        with patch.object(load, "audited_client", return_value=graph), patch.object(load, "create_constraints"):
            load.load_jsonl_group(config, self.db, self.prepared.group)
            self.assertEqual(graph.edge_pairs("MENTIONS_LINK"), {("W1", URL + "old")})
            self.assertEqual(graph.edge_pairs("IMPLEMENTS"), set())
            if rewrite == "code_links":
                config.pdf_dir.mkdir()
                (config.pdf_dir / "W1.pdf").write_bytes(_make_pdf_bytes("Code: " + URL + "old"))
                CodeLinksStage(self.prepared, raw, config, force=True).run()
            elif rewrite == STAGE:
                answer = self.reply(lambda _: {**ANSWER, "is_authors_artifact": False})
                self.assertEqual(self.stage(force=True).run(), {"publications": 1})
                answer.assert_called_once()
            self.assertIsNone(self.row().links[0].repository_github_id)
            self.add("W2", ["old"], completed=True)
            stage.run()
            self.assertIsNone(self.row().links[0].repository_github_id)
            self.assertEqual(self.row("W2").links[0].repository_github_id, 2)
            for _ in range(2):
                load.load_jsonl_group(config, self.db, self.prepared.group)
                self.assertEqual(graph.edge_pairs("MENTIONS_LINK"), {("W1", URL + "new"), ("W2", URL + "old")})
                self.assertEqual(graph.edge_pairs("IMPLEMENTS"), {("github-id:2", "W2")})
                [link] = self.row().links
                self.assertEqual(link.repository_github_id, 1)
                self.assertFalse(link.repository_history_pending)
                stage.run()

    def test_manual_mention_cannot_rebind_a_legacy_citation_to_the_new_url_owner(self) -> None:
        done = ProcessingState(status=ProcessingStatus.COMPLETED)
        self.prepared.upsert_models("publications", [Publication(
            id="W1", title="W1", processing={"code_links": done, STAGE: done},
        )])
        self.prepared.upsert_models("repo_links", [RepoLink(publication_id="W1", links=[CodeLink(
            url=URL + "old", repository_history_pending=True, classification_status=ClassificationStatus.CLASSIFIED,
            is_relevant=True,
        )])])
        repositories = [
            Repository(id="github_org_old", name="moved", url=URL + "moved", github_id=1,
                       cited_urls=[URL + "old"], automatic_publication_ids=["W1"], keep_id_on_rename=True),
            Repository(id="github-id:2", name="old", url=URL + "old", github_id=2),
        ]
        self.prepared.upsert_models("repositories", repositories)
        graph = RecordingNeo4jClient()
        graph.upsert_nodes_batch("Publication", [("W1", {})])
        graph.upsert_nodes_batch("Repository", [(repo.id, repo.model_dump(mode="json")) for repo in repositories])
        graph.upsert_nodes_batch("Repository", [("github_org_old", {"merged_ids": ["github-id:2"]})])
        graph.upsert_relationships_batch(
            "Publication", "Repository", "MENTIONS_LINK", [("W1", URL + "old", {"manual_evidence": ["quote"]}), ("W1", URL + "moved", {})], "url",
        )
        record_relationship_override(
            self.db, "Publication", "MENTIONS_LINK", "Repository", "W1", URL + "old",
            op=LINK, mention_repository_id="github-id:2", applied_suggestion_id="manual",
        )
        with patch.object(load, "audited_client", return_value=graph), patch.object(load, "create_constraints"):
            for _ in range(2):
                load.load_jsonl_group(Settings(), self.db, self.prepared.group)
                self.assertEqual(self.row().links[0].repository_github_id, 1)
                self.assertEqual(graph.edge_pairs("IMPLEMENTS"), {("github_org_old", "W1")})
                self.assertEqual(graph.edge_pairs("MENTIONS_LINK"), {("W1", URL + "old"), ("W1", URL + "moved")})

    def test_ambiguous_legacy_mentions_keep_their_edges_without_guessing_an_identity(self):
        done = ProcessingState(status=ProcessingStatus.COMPLETED)
        self.prepared.upsert_models("publications", [Publication(
            id="W1", title="W1", processing={"code_links": done, STAGE: done},
        )])
        self.prepared.upsert_models("repo_links", [RepoLink(publication_id="W1", links=[CodeLink(
            url=URL + "old", availability="available",
            classification_status=ClassificationStatus.CLASSIFIED, is_relevant=False,
        )])])
        repositories = [
            Repository(id="github_org_old", name="new", url=URL + "new", github_id=1,
                       cited_urls=[URL + "old"], keep_id_on_rename=True),
            Repository(id="github-id:2", name="old", url=URL + "old", github_id=2),
        ]
        self.prepared.upsert_models("repositories", repositories)
        graph = RecordingNeo4jClient()
        graph.upsert_nodes_batch("Publication", [("W1", {})])
        graph.upsert_nodes_batch("Repository", [(repo.id, repo.model_dump(mode="json")) for repo in repositories])
        graph.upsert_relationships_batch(
            "Publication", "Repository", "MENTIONS_LINK",
            [("W1", repo.url, {}) for repo in repositories], "url",
        )
        with patch.object(load, "audited_client", return_value=graph), patch.object(load, "create_constraints"):
            load.load_jsonl_group(Settings(), self.db, self.prepared.group)
        self.assertEqual(graph.edge_pairs("MENTIONS_LINK"), {("W1", repo.url) for repo in repositories})
        self.assertIsNone(self.row().links[0].repository_github_id)
        self.assertNotIn(("Publication", "MENTIONS_LINK", "Repository"), prune.plan(graph, self.db).edges)

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_discovers_a_reused_current_address_before_binding_a_new_citation(self, github):
        self.add("W1", ["old"], completed=True)
        other = PreparedStore(self.db, "second")
        config = Settings()
        client = github.return_value
        client.has_readme.return_value = True

        def metadata(name, identity):
            return {"html_url": URL + name, "name": name, "owner": {"login": "org"}, "id": identity}

        client.get_repository.return_value = metadata("old", 1)
        RepositoriesStage(self.prepared, RawStore(self.db, self.prepared.group), config).run()
        self.add("W2", ["old"], completed=True, prepared=other)
        graph = RecordingNeo4jClient()
        with patch.object(load, "audited_client", return_value=graph), patch.object(load, "create_constraints"):
            load.load_jsonl_group(config, self.db, self.prepared.group)
            load.load_jsonl_group(config, self.db, other.group)
        self.assertIn(("Publication", "MENTIONS_LINK", "LinkCandidate", "W2", URL + "old"), graph.edges)
        client.get_repository.reset_mock()
        client.get_repository.return_value = metadata("old", 2)
        client.get_repository_by_id.return_value = metadata("new", 1)
        RepositoriesStage(other, RawStore(self.db, other.group), config).run()

        self.assertEqual(self.row("W1").links[0].repository_github_id, 1)
        self.assertEqual(self.row("W2").links[0].repository_github_id, 2)
        repos = {row.github_id: row for row in other.read_models("repositories", Repository)}
        self.assertEqual({key: (row.url, row.automatic_publication_ids) for key, row in repos.items()}, {
            1: (URL + "new", ["W1"]), 2: (URL + "old", ["W2"]),
        })
        client.get_repository.assert_called_once_with("org", "old")
        client.get_repository_by_id.assert_called_once_with(1)

        later = PreparedStore(self.db, "third")
        for number in (3, 4):
            self.add(f"W{number}", ["old"], completed=True, prepared=later)
        client.get_repository.reset_mock()
        client.get_repository_by_id.reset_mock()
        stage = RepositoriesStage(later, RawStore(self.db, later.group), config)
        stage.run()
        stage.run()
        client.get_repository.assert_called_once_with("org", "old")
        client.get_repository_by_id.assert_not_called()
        self.assertEqual(list(later.read_models("repositories", Repository))[0].id, repos[2].id)

        with patch.object(load, "audited_client", return_value=graph), patch.object(load, "create_constraints"):
            for store in (later, other, self.prepared, later):
                load.load_jsonl_group(config, self.db, store.group)
        self.assertEqual({edge for edge in graph.edges if edge[1] == "IMPLEMENTS"}, {
            ("Repository", "IMPLEMENTS", "Publication", repos[1].id, "W1"),
            *(("Repository", "IMPLEMENTS", "Publication", repos[2].id, key) for key in ("W2", "W3", "W4")),
        })
        self.assertEqual({edge for edge in graph.edges if edge[1] == "MENTIONS_LINK"}, {
            ("Publication", "MENTIONS_LINK", "Repository", "W1", URL + "new"),
            *(("Publication", "MENTIONS_LINK", "Repository", key, URL + "old") for key in ("W2", "W3", "W4")),
        })

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_retries_a_reused_address_after_an_unavailable_move_and_interrupted_save(self, github):
        self.add("W1", ["old"], completed=True)
        client = github.return_value
        client.has_readme.return_value = True

        def metadata(name, identity):
            return {"html_url": URL + name, "name": name, "owner": {"login": "org"}, "id": identity}

        stage = RepositoriesStage(self.prepared, RawStore(self.db, self.prepared.group))
        client.get_repository.return_value = metadata("old", 1)
        stage.run()
        self.add("W2", ["old"], completed=True)
        client.get_repository.return_value = metadata("old", 2)
        client.get_repository_by_id.side_effect = HttpRequestError("GET", "https://api.github.com/repositories/1", status_code=503)
        stage.run()
        self.assertEqual(self.row("W2").links[0].availability, "failed")
        self.assertIsNone(self.row("W2").links[0].repository_github_id)
        [old] = self.prepared.read_models("repositories", Repository)
        self.assertEqual((old.url, old.automatic_publication_ids), (URL + "old", ["W1"]))

        client.get_repository_by_id.side_effect = None
        client.get_repository_by_id.return_value = metadata("new", 1)
        save = self.prepared.modify_model

        def interrupted(entity, key, model, change, **options):
            if entity == "repositories" and key != old.id:
                raise KeyboardInterrupt
            return save(entity, key, model, change, **options)

        with patch.object(self.prepared, "modify_model", side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
            stage.run()
        self.assertIsNone(self.row("W2").links[0].repository_github_id)
        [moved] = self.prepared.read_models("repositories", Repository)
        self.assertEqual((moved.id, moved.url, moved.automatic_publication_ids), (old.id, URL + "new", ["W1"]))

        stage.run()
        self.assertEqual(self.row("W2").links[0].repository_github_id, 2)

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_existing_repository_is_shared_by_groups_even_for_an_ordinary_mention(self, github):
        github.return_value.get_repository.return_value = {
            "html_url": URL + "repo", "name": "repo", "id": 1, "owner": {"login": "org"},
        }
        github.return_value.has_readme.return_value = True
        self.add("W1", ["repo"], completed=True)
        RepositoriesStage(self.prepared, RawStore(self.db, self.prepared.group)).run()
        before = self.db.repositories.find_one({"_id": "github_org_repo"})

        other = PreparedStore(self.db, "second")
        other.upsert_models("publications", [Publication(id="W2", title="W2")])
        other.upsert_models("repo_links", [RepoLink(publication_id="W2", links=[CodeLink(
            url=URL + "repo", classification_status=ClassificationStatus.CLASSIFIED, is_relevant=False,
        )])])
        stage = RepositoriesStage(other, RawStore(self.db, other.group))
        stage.run()
        stage.run()
        repositories = list(other.read_models("repositories", Repository))
        self.assertEqual([repo.id for repo in repositories], ["github_org_repo"])
        [repository] = repositories
        self.assertEqual(repository.automatic_publication_ids, ["W1"])
        self.assertEqual(self.db.repositories.find_one({"_id": repository.id})["_version"], before["_version"])

        graph = RecordingNeo4jClient()
        with patch.object(load, "audited_client", return_value=graph), patch.object(load, "create_constraints"):
            load.load_jsonl_group(Settings(), self.db, other.group)
        self.assertIn(("Publication", "MENTIONS_LINK", "Repository", "W2", URL + "repo"), graph.edges)
        self.assertEqual(graph.edge_pairs("IMPLEMENTS"), set())
        self.assertFalse(graph.nodes.get("LinkCandidate"))

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_unchecked_legacy_citation_can_create_its_first_implementation(self, github):
        self.add("W1", ["repo", "sibling"], completed=True)
        self.db.repo_links.update_one({"_id": "W1"}, {"$unset": {"links.0.repository_github_id": ""}})
        self.assertTrue(self.row().links[0].needs_repository_history)
        github.return_value.get_repository.side_effect = lambda owner, name: {
            "html_url": URL + name, "name": name, "id": {"repo": 1, "sibling": 2}[name], "owner": {"login": owner},
        }
        github.return_value.has_readme.return_value = True

        graph = RecordingNeo4jClient()
        RepositoriesStage(self.prepared, RawStore(self.db, self.prepared.group)).run()
        with patch.object(load, "audited_client", return_value=graph), patch.object(load, "create_constraints"):
            for _ in range(2):
                load.load_jsonl_group(Settings(), self.db, self.prepared.group)

        self.assertEqual(graph.edge_pairs("IMPLEMENTS"), {("github_org_repo", "W1"), ("github_org_sibling", "W1")})
        self.assertIn(("Publication", "MENTIONS_LINK", "Repository", "W1", URL + "repo"), graph.edges)
        link, sibling = self.row().links
        self.assertEqual((link.availability, link.repository_github_id, link.repository_history_pending),
                         ("available", 1, False))
        self.assertEqual(sibling.repository_github_id, 2)

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_graph_only_history_takes_precedence_over_the_current_github_address(self, github):
        self.add("W1", ["old"], completed=True)
        self.db.repo_links.update_one({"_id": "W1"}, {"$unset": {"links.0.repository_github_id": ""}})
        github.return_value.get_repository.return_value = {
            "html_url": URL + "old", "name": "old", "id": 2, "owner": {"login": "org"},
        }
        github.return_value.has_readme.return_value = True
        former_id, former_url = "github_org_original", URL + "moved"
        graph = RecordingNeo4jClient()
        graph.upsert_nodes_batch("Publication", [("W1", {"title": "W1"})])
        graph.upsert_nodes_batch("Repository", [
            (former_id, {"url": former_url, "github_id": 1, "cited_urls": [URL + "old"]}),
        ])
        # Older publications may have only the IMPLEMENTS edge.
        graph.upsert_relationships_batch("Repository", "Publication", "IMPLEMENTS", [(former_id, "W1", {})])

        stage = RepositoriesStage(self.prepared, RawStore(self.db, self.prepared.group))
        stage.run()
        stage.run()
        self.assertIsNone(self.row().links[0].repository_github_id)
        self.assertEqual(self.row().links[0].repository_candidate_github_id, 2)
        self.assertFalse(any(repo.publication_ids for repo in self.prepared.read_models("repositories", Repository)))
        with patch.object(load, "audited_client", return_value=graph), patch.object(load, "create_constraints"):
            for _ in range(2):
                load.load_jsonl_group(Settings(), self.db, self.prepared.group)
                self.assertEqual(graph.edge_pairs("MENTIONS_LINK"), {("W1", former_url)})
                self.assertEqual(graph.edge_pairs("IMPLEMENTS"), {(former_id, "W1")})
                self.assertEqual(self.row().links[0].repository_github_id, 1)
                self.assertIsNone(self.row().links[0].repository_candidate_github_id)
                plan = prune.plan(graph, self.db)
                self.assertEqual((plan.nodes, plan.edges), ({}, {}))

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_graph_only_repository_keeps_its_identity_when_the_new_occupant_reuses_its_key(self, github):
        self.add("W1", ["old"], completed=True)
        self.db.repo_links.update_one({"_id": "W1"}, {"$unset": {"links.0.repository_github_id": ""}})
        url, repo_id = URL + "old", "github_org_old"
        github.return_value.get_repository.return_value = {
            "html_url": url, "name": "old", "id": 2, "owner": {"login": "org"},
        }
        github.return_value.has_readme.return_value = True
        graph = RecordingNeo4jClient()
        graph.upsert_nodes_batch("Publication", [("W1", {"title": "W1"})])
        graph.upsert_nodes_batch("Repository", [(repo_id, {"url": url, "github_id": 1})])
        graph.upsert_relationships_batch("Publication", "Repository", "MENTIONS_LINK", [("W1", url, {})], "url")
        graph.upsert_relationships_batch("Repository", "Publication", "IMPLEMENTS", [(repo_id, "W1", {})])

        RepositoriesStage(self.prepared, RawStore(self.db, self.prepared.group)).run()
        with patch.object(load, "audited_client", return_value=graph), patch.object(load, "create_constraints"):
            load.load_jsonl_group(Settings(), self.db, self.prepared.group)

        self.assertEqual(graph.nodes["Repository"][repo_id]["github_id"], 1)
        self.assertEqual(self.row().links[0].repository_github_id, 1)
        self.assertEqual(graph.edge_pairs("IMPLEMENTS"), {(repo_id, "W1")})

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_unchecked_legacy_citation_keeps_reused_address_history_across_groups(self, github):
        former = Repository(
            id="github_org_original", name="moved", url=URL + "moved", github_id=1,
            cited_urls=["http://www.github.com/ORG/OLD.git/"], keep_id_on_rename=True,
            processing={"repositories": ProcessingState(status=ProcessingStatus.COMPLETED)},
        )
        self.prepared.upsert_models("repositories", [former])
        other = PreparedStore(self.db, "second")
        self.add("W2", ["old"], completed=True, prepared=other)
        self.db.repo_links.update_one({"_id": "W2"}, {"$unset": {"links.0.repository_github_id": ""}})
        github.return_value.get_repository.return_value = {
            "html_url": URL + "old", "name": "old", "id": 2, "owner": {"login": "org"},
        }
        github.return_value.has_readme.return_value = True

        RepositoriesStage(other, RawStore(self.db, other.group)).run()
        self.assertIsNone(self.row("W2").links[0].repository_github_id)
        self.assertEqual([repo.github_id for repo in other.read_models("repositories", Repository)], [2])

        graph = RecordingNeo4jClient()
        config = Settings()
        with patch.object(load, "audited_client", return_value=graph), patch.object(load, "create_constraints"):
            for _ in range(2):
                load.load_jsonl_group(config, self.db, other.group)
                self.assertEqual(graph.edge_pairs("MENTIONS_LINK"), set())
                self.assertEqual(graph.edge_pairs("IMPLEMENTS"), set())
                self.assertIsNone(self.row("W2").links[0].repository_github_id)
            load.load_jsonl_group(config, self.db, self.prepared.group)
            graph.upsert_relationships_batch("Publication", "Repository", "MENTIONS_LINK", [
                ("W2", former.url, {}),
            ], "url")
            load.load_jsonl_group(config, self.db, other.group)
            self.assertEqual(self.row("W2").links[0].repository_github_id, 1)
            self.assertEqual(graph.edge_pairs("IMPLEMENTS"), set())
            RepositoriesStage(other, RawStore(self.db, other.group)).run()
            load.load_jsonl_group(config, self.db, other.group)

        self.assertEqual(graph.edge_pairs("MENTIONS_LINK"), {("W2", former.url)})
        self.assertEqual(graph.edge_pairs("IMPLEMENTS"), {(former.id, "W2")})

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_publishing_in_either_order_keeps_a_legacy_citation_in_its_group(self, github):
        self.add("W1", ["old"], completed=True)
        other = PreparedStore(self.db, "second")
        config = Settings()
        github.return_value.has_readme.return_value = True

        def metadata(name, identity):
            return {"html_url": URL + name, "name": name, "owner": {"login": "org"}, "id": identity}

        self.add("W2", ["old"], completed=True, prepared=other)
        for store, publication_id in ((self.prepared, "W1"), (other, "W2")):
            store.modify_model("publications", publication_id, Publication, lambda pub: pub.processing.update(
                code_links=ProcessingState(status=ProcessingStatus.COMPLETED),
            ))

        graph = RecordingNeo4jClient()
        with patch.object(load, "audited_client", return_value=graph), patch.object(load, "create_constraints"):
            load.load_jsonl_group(config, self.db, self.prepared.group)
            github.return_value.get_repository.return_value = metadata("new", 1)
            RepositoriesStage(self.prepared, RawStore(self.db, self.prepared.group), config).run()
            self.db.repo_links.update_one({"_id": "W1"}, {"$unset": {"links.0.repository_github_id": ""}})
            github.return_value.get_repository.return_value = metadata("old", 2)
            RepositoriesStage(other, RawStore(self.db, other.group), config).run()
            load.load_jsonl_group(config, self.db, other.group)
            self.assertIn(("Publication", "MENTIONS_LINK", "LinkCandidate", "W1", URL + "old"), graph.edges)
            for group in (other.group, self.prepared.group, self.prepared.group, other.group):
                load.load_jsonl_group(config, self.db, group)
            self.assertEqual({edge for edge in graph.edges if edge[1] == "IMPLEMENTS"}, {
                ("Repository", "IMPLEMENTS", "Publication", "github_org_new", "W1"),
                ("Repository", "IMPLEMENTS", "Publication", "github_org_old", "W2"),
            })
            self.assertEqual({edge for edge in graph.edges if edge[1] == "MENTIONS_LINK"}, {
                ("Publication", "MENTIONS_LINK", "Repository", "W1", URL + "new"),
                ("Publication", "MENTIONS_LINK", "Repository", "W2", URL + "old"),
            })

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_unavailable_historical_address_is_retried_without_claiming_the_previous_owner(self, github):
        self.add("W1", ["old"], completed=True)
        moved_id = "github_org_new"
        moved = Repository(id=moved_id, name="new", url=URL + "new", github_id=1,
                           cited_urls=[URL + "old"],
                           processing={"repositories": ProcessingState(status=ProcessingStatus.COMPLETED)})
        self.prepared.upsert_models("repositories", [moved])
        github.return_value.get_repository.side_effect = HttpRequestError("GET", URL + "old", status_code=503)
        github.return_value.has_readme.return_value = True
        raw = RawStore(self.db, self.prepared.group)
        stage = RepositoriesStage(self.prepared, raw)
        stage.run()
        [repo] = self.prepared.read_models("repositories", Repository)
        self.assertEqual(repo.publication_ids, [])
        self.assertEqual(self.row().links[0].availability, "failed")
        graph = RecordingNeo4jClient()
        with patch.object(load, "audited_client", return_value=graph), patch.object(load, "create_constraints"):
            load.load_jsonl_group(Settings(), self.db, self.prepared.group)
        self.assertIn(("Publication", "MENTIONS_LINK", "LinkCandidate", "W1", URL + "old"), graph.edges)
        self.assertNotIn(("Publication", "MENTIONS_LINK", "Repository", "W1", URL + "new"), graph.edges)

        github.return_value.get_repository.side_effect = None
        github.return_value.get_repository.return_value = {
            "html_url": URL + "new", "name": "new", "owner": {"login": "org"}, "id": 1,
        }
        stage.run()
        [repo] = self.prepared.read_models("repositories", Repository)
        self.assertEqual(repo.automatic_publication_ids, ["W1"])
        self.assertEqual(self.row().links[0].availability, "available")
        stage.run()
        self.assertEqual([call.args for call in github.return_value.get_repository.call_args_list],
                         [("org", "old"), ("org", "old")])

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_publish_waits_to_remove_mentions_until_reassessment_finishes(self, github):
        self.prepared.upsert_models("publications", [Publication(id="W1", title="Paper", abstract=URL + "repo")])
        github.return_value.get_repository.return_value = {
            "html_url": URL + "repo", "name": "repo", "id": 1, "owner": {"login": "org"},
        }
        github.return_value.has_readme.return_value = True
        with tempfile.TemporaryDirectory() as directory:
            config = Settings(data_dir=Path(directory), pdf_crawler_url="")
            raw = RawStore(self.db, self.prepared.group)
            extraction = CodeLinksStage(self.prepared, raw, config)
            extraction.run()
            self.reply(lambda _: ANSWER)
            self.stage().run()
            RepositoriesStage(self.prepared, raw, config).run()
            graph = RecordingNeo4jClient()
            mention = "Publication", "MENTIONS_LINK", "Repository", "W1", URL + "repo"
            implementation = "Repository", "IMPLEMENTS", "Publication", "github_org_repo", "W1"
            with patch.object(load, "audited_client", return_value=graph), patch.object(load, "create_constraints"):
                load.load_jsonl_group(config, self.db, self.prepared.group)
                self.assertIn(mention, graph.edges)
                self.prepared.modify_model("publications", "W1", Publication,
                                           lambda pub: setattr(pub, "abstract", "No code mentioned."))
                extraction.force = True
                extraction.run()
                load.load_jsonl_group(config, self.db, self.prepared.group)
                self.assertIs(graph.edges[mention]["is_relevant"], True)
                self.assertIn(implementation, graph.edges)
                self.assertTrue(graph.nodes["Publication"]["W1"]["has_code"])
                self.assertEqual(prune.plan(graph, self.db).edges, {})

                self.stage().run()
                load.load_jsonl_group(config, self.db, self.prepared.group)
                self.assertNotIn(mention, graph.edges)
                self.assertNotIn(implementation, graph.edges)
                self.assertFalse(graph.nodes["Publication"]["W1"]["has_code"])

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_repositories_keeps_legacy_import_even_with_a_previous_model_verdict(self, github):
        self.add("W1", ["repo"])
        self.add("W2", [])
        self.reply(lambda prompt: ANSWER)
        self.stage().run()
        self.prepared.upsert_models("repositories", [
            Repository(id="github_org_repo", url=URL + "repo", name="repo", publication_ids=["W1", "W2"],
                       processing={"repositories": ProcessingState(status=ProcessingStatus.COMPLETED)}),
        ])
        self.prepared.modify_model("repo_links", "W1", RepoLink, lambda row: row.links.clear())
        self.stage().run()
        RepositoriesStage(self.prepared, RawStore(self.db, self.prepared.group)).run()
        [repo] = self.prepared.read_models("repositories", Repository)
        self.assertEqual(repo.publication_ids, ["W1", "W2"])
        github.return_value.get_repository.assert_not_called()

    def test_alias_merges_do_not_reclassify_untracked_legacy_claims_as_automatic(self):
        unknown = Repository(id="old", url=URL + "repo", name="repo", publication_ids=["W1", "W3"])
        automatic = Repository(
            id="new", url=URL + "repo", name="repo",
            publication_ids=["W1", "W2", "W4"], automatic_publication_ids=["W1", "W2", "W4"],
        )
        unknown.merge_publication_claims(automatic)
        self.assertEqual(unknown.automatic_publication_ids, ["W2", "W4"])
        unknown.repoint_publication_claims({"W3": "W2"})
        self.assertEqual(unknown.automatic_publication_ids, ["W4"])
        unknown.drop_automatic_claims({"W1", "W2", "W4"})
        self.assertEqual(unknown.publication_ids, ["W1", "W2"])
