import re
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import mongomock
from pymongo.errors import AutoReconnect

from pauk import cli
from pauk.jobs import store, worker
from pauk.jobs.models import JobKind, JobState
from pauk.jobs.worker import Cancelled
from pauk.models import (
    Authorship,
    ClassificationStatus,
    CodeLink,
    GitHubProfile,
    Person,
    Publication,
    RepoLink,
    Repository,
)
from pauk.models.processing import ProcessingState, ProcessingStatus
from pauk.pipeline.progress_record import COLLECTION, ProgressRecord
from pauk.pipeline.stages.dedup import DedupStage
from pauk.pipeline.stages.repositories import RepositoriesStage
from pauk.settings import Settings
from pauk.sources.base import HttpRequestError
from pauk.sources.github import GitHubClient
from pauk.storage import PreparedStore, RawStore
from pauk.storage.prepared import PreparedWriteConflict

URL = "https://github.com/org/"
CANDIDATES = "Repositories: processing candidates"
PREFETCH = "Repositories: loading GitHub metadata"
CANDIDATES_AND_ORGS = f"{CANDIDATES} and loading organization profiles as needed"
PREFETCH_AND_ORGS = f"{PREFETCH} and organization profiles as needed"
AUTHOR_WORK = "Deduplication: authors: preparing and applying merges"


def _stores():
    db = mongomock.MongoClient()["pauk_test"]
    return PreparedStore(db, "sample"), RawStore(db, "sample")


def _add_links(prepared, publication_id, *names, relevant=()):
    prepared.upsert_models("repo_links", [RepoLink(
        publication_id=publication_id, links=[
            CodeLink(url=URL + name, classification_status=ClassificationStatus.CLASSIFIED,
                     is_relevant=name in relevant)
            for name in names
        ],
    )])


def _repository_example(reporter=None):
    """Run the same inputs against a clean checkout and the prototype."""
    prepared, raw = _stores()
    _add_links(prepared, "W1", "old", relevant=("old",))
    client = Mock(spec=GitHubClient)
    client.has_readme.return_value = True
    prefetched = []
    client.prefetch_repositories.side_effect = lambda pairs: prefetched.append(list(pairs))

    def metadata(name, identity):
        return {"html_url": URL + name, "name": name, "id": identity, "owner": {"login": "org"}}

    client.get_repository.return_value = metadata("new", 7)
    with patch("pauk.pipeline.stages.repositories.GitHubClient", return_value=client):
        stage = RepositoriesStage(prepared, raw, Settings(), on_progress=reporter)
        first = stage.run()
        _add_links(prepared, "W2", "old", "missing", "temporary", "another", relevant=("old",))
        _add_links(prepared, "W3", "another", relevant=("another",))
        prepared.upsert_models("repositories", [Repository(
            id="github_org_curated", url=URL + "curated", name="curated",
        )])

        def fetch(owner, name):
            if name in {"missing", "temporary"}:
                status = 404 if name == "missing" else 503
                raise HttpRequestError("GET", URL + name, status_code=status)
            return metadata(name, {"old": 8, "new": 7, "another": 9, "curated": 10}[name])

        client.get_repository.side_effect = fetch
        stage.force = True
        second = stage.run()

    batches = iter(prefetched)
    calls = [(call[0], list(call.args) if call[0] != "prefetch_repositories" else next(batches))
             for call in client.method_calls]
    repositories = sorted(prepared.read_models("repositories", Repository), key=lambda repo: repo.id)
    links = sorted(prepared.read_models("repo_links", RepoLink), key=lambda row: row.publication_id)
    return first, second, calls, [repo.model_dump(mode="json") for repo in repositories], [
        row.model_dump(mode="json") for row in links
    ]


class ManualStageProgressTest(unittest.TestCase):
    def test_headless_counter_throttles_and_reports_actual_final_value(self):
        events = []
        stage = RepositoriesStage(*_stores(), on_progress=lambda *event: events.append(event))
        clock = Mock(return_value=0.0)
        with (
            patch("pauk.pipeline.stages.base.monotonic", clock),
            patch("sys.stderr.isatty", return_value=False),
            stage.progress_bar(total=6, label="example", report_progress=True) as bar,
        ):
            self.assertTrue(bar.disable)
            bar.report()
            bar.update()
            clock.return_value = 0.9
            bar.update()
            clock.return_value = 1.0
            bar.update()
            bar.update(2)
            bar.report()
            bar.report()
        self.assertEqual(events, [("example", 0, 6), ("example", 3, 6), ("example", 5, 6)])

    def test_repository_progress_with_rename_reuse_force_failures_and_duplicates(self):
        events = []
        with patch("pauk.pipeline.stages.base.monotonic", return_value=0.0):
            first, second, calls, repositories, links = _repository_example(lambda *event: events.append(event))
        self.assertEqual([(done, total) for label, done, total in events if label == CANDIDATES],
                         [(0, 1), (1, 1), (0, 8), (8, 8)])
        self.assertEqual(first["repositories"], 1)
        self.assertEqual(second["repositories"], 6)
        self.assertEqual([(row["publication_id"], row["links"][0]["repository_github_id"]) for row in links],
                         [("W1", 7), ("W2", 8), ("W3", 9)])
        self.assertEqual([link["availability"] for link in links[1]["links"]],
                         ["available", "not_found", "failed", "available"])
        self.assertEqual({repo["github_id"]: repo["url"] for repo in repositories if repo["github_id"]},
                         {7: URL + "new", 8: URL + "old", 9: URL + "another", 10: URL + "curated"})
        self.assertEqual({repo["github_id"]: repo["publication_ids"] for repo in repositories if repo["github_id"]},
                         {7: ["W1"], 8: ["W2"], 9: ["W3"], 10: []})
        self.assertEqual(sum(name == "get_repository" and args == ["org", "another"] for name, args in calls), 1)

    def test_reporting_preserves_requests_and_all_saved_repository_and_link_fields(self):
        reporter = Mock()
        moment = datetime(2026, 1, 1, tzinfo=UTC)
        with (
            patch("pauk.pipeline.stages.repositories.datetime", wraps=datetime) as clock,
            patch("pauk.pipeline.stages.repositories.date") as calendar,
        ):
            clock.now.return_value = moment
            calendar.today.return_value = moment.date()
            without_progress = _repository_example()
            with_progress = _repository_example(reporter)

        self.assertGreater(reporter.call_count, 0)
        self.assertEqual(with_progress, without_progress)

    def test_dedup_reports_the_substep_before_calling_it(self):
        events = []
        stage = DedupStage(*_stores(), on_progress=lambda *event: events.append(event))

        def authors(*, report_progress):
            self.assertEqual(events[-1], ("Deduplication: authors", 2, 3))
            return 0, 0, 0

        with (
            patch("pauk.pipeline.stages.base.monotonic", return_value=0.0),
            patch.object(stage, "_dedup_persons", side_effect=authors),
        ):
            stage.run()
        self.assertEqual(events, [
            ("Deduplication: publications", 0, 3), ("Deduplication: repositories", 1, 3),
            ("Deduplication: authors", 2, 3), ("Deduplication: authors", 3, 3),
        ])

    def test_failed_substep_does_not_report_completion(self):
        events = []
        stage = DedupStage(*_stores(), on_progress=lambda *event: events.append(event))
        with (
            patch.object(stage, "_dedup_persons", side_effect=RuntimeError("stop")),
            self.assertRaisesRegex(RuntimeError, "stop"),
        ):
            stage.run()
        self.assertEqual(events[-1], ("Deduplication: authors", 2, 3))

    def test_graphql_admission_reports_progress_between_batches_and_can_cancel(self):
        prepared, raw = _stores()
        _add_links(prepared, "W1", *(f"repo{i}" for i in range(52)))
        client = GitHubClient(1, "local-test-token")
        now = Mock(return_value=0.0)
        events = []

        def respond(method, url, *, json, **kwargs):
            self.assertEqual((method, url), ("POST", GitHubClient.GRAPHQL_URL))
            names = re.findall(r'repository\(owner: "org", name: "([^"]+)"\)', json["query"])
            events.append(("graphql", len(names)))
            now.return_value += 2
            response = Mock(status_code=200, url=url, is_redirect=False, headers={})
            response.json.return_value = {"data": {
                f"item{index}": {"fullDatabaseId": int(name[4:]) + 1, "name": name, "url": URL + name,
                                 "owner": {"login": "org", "__typename": "User", "url": URL},
                                 "stargazerCount": 0, "forkCount": 0, "isArchived": False, "isFork": False,
                                 "repositoryTopics": {"nodes": []}, "readme0": {"id": "test"}}
                for index, name in enumerate(names)
            }}
            return response

        def report(label, done, total):
            events.append((label, done, total))
            if label == f"{PREFETCH} (4s)":
                raise Cancelled("requested")

        stage = RepositoriesStage(prepared, raw, Settings(), on_progress=report)
        with (
            patch("pauk.pipeline.stages.repositories.GitHubClient", return_value=client),
            patch("pauk.pipeline.stages.base.monotonic", now),
            patch.object(client.session, "request", side_effect=respond),
            self.assertRaisesRegex(Cancelled, "requested"),
        ):
            stage.run()
        self.assertEqual(events, [
            (f"{PREFETCH} (0s)", 0, 0), ("graphql", 25), (f"{PREFETCH} (2s)", 0, 0),
            ("graphql", 25), (f"{PREFETCH} (4s)", 0, 0),
        ])
        self.assertIsNone(client.on_wait)
        self.assertEqual(list(prepared.read_models("repositories", Repository)), [])


class RepositoryCompletionTest(unittest.TestCase):
    def setUp(self):
        self.prepared, raw = _stores()
        self.events = []
        self.clock = Mock(return_value=0.0)
        self.client = Mock(spec=GitHubClient)
        self.client.get_repository.side_effect = lambda owner, name: {
            "html_url": URL + name, "name": name, "id": 7 if name == "one" else 8, "owner": {"login": owner},
        }
        self.client.has_readme.return_value = True
        self.stage = RepositoriesStage(self.prepared, raw, on_progress=self.report)
        self.cancel_requested = False
        self.enterContext(patch("pauk.pipeline.stages.repositories.GitHubClient", return_value=self.client))
        self.enterContext(patch("pauk.pipeline.stages.base.monotonic", self.clock))

    def report(self, label, done, total):
        self.events.append((label, done, total))
        if self.cancel_requested:
            raise Cancelled("requested")

    def completed(self):
        return [event for event in self.events
                if (event[1] == event[2] > 0) or event == (CANDIDATES, 0, 0)]

    def test_save_conflict_has_no_completion_even_when_the_last_update_is_due(self):
        _add_links(self.prepared, "W1", "one")
        self.client.has_readme.side_effect = self.elapse
        with (
            patch.object(self.stage, "_save_repositories", side_effect=PreparedWriteConflict("concurrent write")),
            self.assertRaisesRegex(PreparedWriteConflict, "concurrent write"),
        ):
            self.stage.run()
        self.assertEqual(self.completed(), [])

    def test_different_ids_for_one_address_have_no_completion(self):
        for identity in (7, 8):
            self.prepared.upsert_models("repositories", [Repository(
                id=f"github_org_{identity}", url=URL + "one", name="one", github_id=identity,
                keep_id_on_rename=True,
                processing={"repositories": ProcessingState(status=ProcessingStatus.COMPLETED)},
            )])
            self.prepared.upsert_models("repo_links", [RepoLink(
                publication_id=f"W{identity}", links=[CodeLink(url=URL + "one", repository_github_id=identity)],
            )])
        with self.assertRaisesRegex(PreparedWriteConflict, "Different GitHub repositories still use"):
            self.stage.run()
        self.assertEqual(self.completed(), [])

    def test_completion_follows_repository_link_and_profile_saves(self):
        _add_links(self.prepared, "W1", "one", relevant=("one",))

        def report(label, done, total):
            self.report(label, done, total)
            if (label, done, total) == (CANDIDATES, 1, 1):
                [repository] = self.prepared.read_models("repositories", Repository)
                [row] = self.prepared.read_models("repo_links", RepoLink)
                [profile] = self.prepared.read_models("github_profiles", GitHubProfile)
                self.assertEqual(repository.publication_ids, ["W1"])
                self.assertEqual(row.links[0].repository_github_id, 7)
                self.assertEqual(profile.login, "org")

        self.stage.on_progress = report
        self.assertEqual(self.stage.run(), {"repositories": 1, "github_profiles": 1})
        self.assertEqual(self.completed(), [(CANDIDATES, 1, 1)])

    def test_empty_group_reports_zero_only_after_saving(self):
        save_profiles = self.stage._save_profiles

        def check_no_completion(*args):
            self.assertEqual(self.completed(), [])
            save_profiles(*args)

        with patch.object(self.stage, "_save_profiles", side_effect=check_no_completion):
            self.assertEqual(self.stage.run(), {"repositories": 0, "github_profiles": 0})
        self.assertEqual(self.completed(), [(CANDIDATES, 0, 0)])

    def elapse(self, *_):
        self.clock.return_value += 2
        return True

    def test_cancel_before_saving_with_or_without_a_recent_intermediate_report(self):
        refresh_claims = self.stage._refresh_publication_claims

        def request_cancel(*args):
            refresh_claims(*args)
            self.cancel_requested = True

        for elapsed in (False, True):
            with self.subTest(elapsed=elapsed):
                self.clock.return_value = 0.0
                self.cancel_requested = False
                self.events.clear()
                _add_links(self.prepared, "W1", "one", "two")
                self.client.has_readme.side_effect = self.elapse if elapsed else None
                with (
                    patch.object(self.stage, "_refresh_publication_claims", side_effect=request_cancel),
                    patch.object(self.stage, "_save_repositories", wraps=self.stage._save_repositories) as save,
                    self.assertRaisesRegex(Cancelled, "requested"),
                ):
                    self.stage.run()
                save.assert_not_called()
                self.assertEqual((CANDIDATES, 1, 2) in self.events, elapsed)
                self.assertEqual(self.completed(), [])
                self.assertEqual(list(self.prepared.read_models("repositories", Repository)), [])
                [row] = self.prepared.read_models("repo_links", RepoLink)
                self.assertTrue(all(link.availability == "unchecked" for link in row.links))
                self.assertEqual(list(self.prepared.read_models("github_profiles", GitHubProfile)), [])

    def test_cancel_after_saving_keeps_the_completed_stage_and_its_result(self):
        _add_links(self.prepared, "W1", "one")
        save_profiles = self.stage._save_profiles
        after_cancel = []

        def report(*event):
            if self.cancel_requested:
                after_cancel.append(event)
            self.report(*event)

        def request_cancel(*args):
            save_profiles(*args)
            self.cancel_requested = True

        self.stage.on_progress = report
        with patch.object(self.stage, "_save_profiles", side_effect=request_cancel):
            self.assertEqual(self.stage.run(), {"repositories": 1, "github_profiles": 1})
        self.assertTrue(self.cancel_requested)
        self.assertEqual(self.completed(), [(CANDIDATES, 1, 1)])
        self.assertEqual(after_cancel, self.completed())


class StageCheckpointTest(unittest.TestCase):
    def test_quick_substeps_report_completed_count_through_the_long_author_plan(self):
        for read_seconds in (0.0, 1.1):
            with self.subTest(read_seconds=read_seconds), TemporaryDirectory() as root:
                prepared, raw = _stores()
                prepared.upsert_models("persons", [
                    Person(id="A1", is_itmo=True, authored=[Authorship(publication_id="W1")]),
                ])
                prepared.upsert_models("publications", [Publication(id="W1", title="An article")])
                events, clock, check = [], Mock(return_value=0.0), Mock()
                stage = DedupStage(
                    prepared, raw, Settings(data_dir=Path(root), person_resolution_enabled=False),
                    on_progress=lambda *event, events=events: events.append(event), check_cancel=check,
                )
                original_read = prepared.get_models

                def fast_step(clock=clock):
                    clock.return_value += 0.25
                    return {}

                def load(*args, clock=clock, read_seconds=read_seconds, read=original_read, **kwargs):
                    clock.return_value += read_seconds
                    return read(*args, **kwargs)

                expected = [(AUTHOR_WORK, 2, 3)] * (1 + bool(read_seconds))

                def plan(*args, clock=clock, events=events, expected=expected, **kwargs):
                    self.assertEqual(events, expected)
                    clock.return_value = 50.0
                    self.assertEqual(events[-1], (AUTHOR_WORK, 2, 3))
                    return [], []

                with (
                    patch("pauk.pipeline.stages.base.monotonic", clock),
                    patch("pauk.pipeline.stages.dedup.monotonic", clock),
                    patch.object(stage, "_dedup_publications", side_effect=fast_step),
                    patch.object(stage, "_dedup_repositories", side_effect=fast_step),
                    patch.object(prepared, "get_models", side_effect=load),
                    patch("pauk.pipeline.stages.dedup.plan_person_merges", side_effect=plan) as planner,
                ):
                    stage.run()
                planner.assert_called_once()
                self.assertEqual(check.call_count, 4)
                self.assertEqual(events, [
                    *expected,
                    ("Deduplication: authors: saving merges", 2, 3),
                    ("Deduplication: authors", 3, 3),
                ])

    def test_legacy_dedup_callback_can_cancel_at_a_throttled_checkpoint(self):
        def progress(label, done, total):
            if label == "Deduplication: repositories":
                raise Cancelled("requested")

        stage = DedupStage(*_stores(), on_progress=progress)
        with (
            patch("pauk.pipeline.stages.base.monotonic", return_value=0.0),
            patch.object(stage, "_dedup_publications", return_value={}),
            patch.object(stage, "_dedup_repositories") as next_step,
            self.assertRaisesRegex(Cancelled, "requested"),
        ):
            stage.run()
        next_step.assert_not_called()

    def test_only_final_dedup_report_can_ignore_cancel_after_saving(self):
        with TemporaryDirectory() as root:
            config = Settings(data_dir=Path(root), person_resolution_enabled=False)
            events = []

            def report(*event):
                events.append(event)
                if event[1:] == (3, 3):
                    self.assertTrue(any(config.audit_dir.rglob("*.jsonl")))
                    raise Cancelled("late")

            stage = DedupStage(*_stores(), config, on_progress=report, check_cancel=lambda: None)
            self.assertEqual(stage.run()["dedup_merged"], 0)
            self.assertEqual(events[-1], ("Deduplication: authors", 3, 3))
            events.clear()
            with (
                patch("pauk.pipeline.stages.dedup.preserve_person_sources", side_effect=Cancelled("before save")),
                self.assertRaisesRegex(Cancelled, "before save"),
            ):
                stage.run()
            self.assertNotIn(("Deduplication: authors", 3, 3), events)

    def test_organization_window_and_shared_throttle(self):
        for duration, cancel in ((0, False), (2, False), (2, True)):
            with self.subTest(duration=duration, cancel=cancel):
                prepared, raw = _stores()
                events, clock, check = [], Mock(return_value=0.0), Mock()
                client = GitHubClient(1, "")
                _add_links(prepared, "W1", "one", "two")

                def respond(method, url, *, clock=clock, duration=duration, events=events, **kwargs):
                    name = url.rsplit("/", 1)[1]
                    if "/users/" in url:
                        if name == "one":
                            clock.return_value = duration
                        elif duration:
                            self.assertEqual(events[-1][0], "Repositories: loading 2 GitHub organizations (2s)")
                        payload = {"login": name, "type": "Organization", "name": f"Organization {name}"}
                    else:
                        payload = {"html_url": url.replace("api.github.com/repos", "github.com"),
                                   "name": name, "id": 7 if name == "one" else 8,
                                   "owner": {"login": name, "type": "Organization"}}
                    response = Mock(status_code=200, url=url, is_redirect=False, headers={})
                    response.json.return_value = payload
                    return response

                def report(*event, events=events, cancel=cancel):
                    events.append(event)
                    if cancel and "organizations (2s)" in event[0]:
                        raise Cancelled("requested during organization refresh")

                stage = RepositoriesStage(prepared, raw, on_progress=report, check_cancel=check)
                with (
                    patch("pauk.pipeline.stages.repositories.GitHubClient", return_value=client),
                    patch("pauk.pipeline.stages.base.monotonic", clock),
                    patch.object(client.session, "request", side_effect=respond),
                    patch.object(client, "has_readme", return_value=True),
                ):
                    if cancel:
                        with self.assertRaisesRegex(Cancelled, "requested during organization refresh"):
                            stage.run()
                    else:
                        self.assertEqual(stage.run()["github_profiles"], 2)
                self.assertIsNone(client.on_wait)
                if cancel:
                    self.assertEqual(len(events), 2)
                    check.assert_called_once()
                    self.assertEqual(list(prepared.read_models("github_profiles", GitHubProfile)), [])
                    continue
                self.assertEqual(events[0], (f"{PREFETCH_AND_ORGS} (0s)", 0, 0))
                self.assertEqual(events[-1], (CANDIDATES_AND_ORGS, 2, 2))
                self.assertEqual(len(events), 2 + bool(duration))
                self.assertEqual(check.call_count, 3)

    def test_single_slow_organization_request_keeps_context_and_checks_cancel_before_admission(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                prepared, raw = _stores()
                _add_links(prepared, "W1", "one", "two")
                client = GitHubClient(1, "")
                clock, events, requests = Mock(return_value=0.0), [], []

                def check_cancel(*, cancel=cancel):
                    if cancel:
                        raise Cancelled("before organization requests")

                def respond(method, url, *, clock=clock, events=events, requests=requests, cancel=cancel, **kwargs):
                    requests.append(url)
                    name = url.rsplit("/", 1)[-1]
                    if "/users/" in url:
                        self.assertFalse(cancel)
                        self.assertEqual(events[-1], (CANDIDATES_AND_ORGS, 1, 2))
                        clock.return_value = 50.0
                        self.assertEqual(events[-1], (CANDIDATES_AND_ORGS, 1, 2))
                        payload = {"login": "org", "type": "Organization", "name": "An organization"}
                    else:
                        payload = {"html_url": URL + name, "name": name, "id": 7 if name == "one" else 8,
                                   "owner": {"login": "org", "type": "Organization"}}
                    response = Mock(status_code=200, url=url, is_redirect=False, headers={})
                    response.json.return_value = payload
                    return response

                def has_readme(owner, name, clock=clock):
                    clock.return_value = 1.1
                    return True

                stage = RepositoriesStage(prepared, raw, check_cancel=check_cancel,
                                          on_progress=lambda *event, events=events: events.append(event))
                with (
                    patch("pauk.pipeline.stages.repositories.GitHubClient", return_value=client),
                    patch("pauk.pipeline.stages.base.monotonic", clock),
                    patch.object(client.session, "request", side_effect=respond),
                    patch.object(client, "has_readme", side_effect=has_readme),
                ):
                    if cancel:
                        with self.assertRaisesRegex(Cancelled, "before organization requests"):
                            stage.run()
                    else:
                        self.assertEqual(stage.run()["github_profiles"], 1)
                self.assertEqual(requests, [
                    f"{GitHubClient.API_URL}/repos/org/one", f"{GitHubClient.API_URL}/repos/org/two",
                    *([] if cancel else [f"{GitHubClient.API_URL}/users/org"]),
                ])
                if cancel:
                    self.assertEqual(list(prepared.read_models("github_profiles", GitHubProfile)), [])
                else:
                    self.assertEqual(events[-1], (CANDIDATES_AND_ORGS, 2, 2))

    def test_check_cancel_reaches_stage_through_collect_and_pipeline_jobs(self):
        for kind in (JobKind.COLLECT, JobKind.PIPELINE):
            for late in (False, True):
                with self.subTest(kind=kind, late=late), TemporaryDirectory() as root:
                    db = mongomock.MongoClient()["pauk_test"]
                    config = Settings(data_dir=Path(root), person_resolution_enabled=False)
                    job = store.enqueue(db, kind, {"group": "sample", "work_id": "W1"})
                    dedup_persons = DedupStage._dedup_persons

                    def publications(db=db, job=job, late=late):
                        if not late:
                            store.request_cancel(db, job.id)
                        return {}

                    def authors(stage, *, report_progress, db=db, job=job, dedup_persons=dedup_persons):
                        result = dedup_persons(stage, report_progress=report_progress)
                        store.request_cancel(db, job.id)
                        return result

                    with (
                        patch("pauk.sources.llm.check_providers"),
                        patch("pauk.pipeline.runner.Collector.collect", return_value=0),
                        patch("pauk.ingest.normalizer.PublicationNormalizer.run", return_value={}),
                        patch("pauk.pipeline.enrich.ALL_STAGES", (DedupStage,)),
                        patch("pauk.pipeline.stages.base.monotonic", return_value=0.0),
                        patch("pauk.pipeline.stages.dedup.monotonic", return_value=0.0),
                        patch.object(DedupStage, "_dedup_publications", side_effect=publications),
                        patch.object(DedupStage, "_dedup_repositories", return_value={}) as next_step,
                        patch.object(DedupStage, "_dedup_persons", autospec=True, side_effect=authors),
                        patch.object(worker, "_publish") as publish,
                        patch.object(store, "read", wraps=store.read) as reads,
                        patch.object(store, "progress", wraps=store.progress) as writes,
                    ):
                        self.assertTrue(worker.Worker(config, db, "test").run_once())
                    publish.assert_not_called()
                    finished = store.read(db, job.id)
                    self.assertEqual(finished.progress["phase"], 0 if kind == JobKind.PIPELINE else None)
                    if late:
                        next_step.assert_called_once()
                        self.assertEqual(writes.call_count, 5)
                        self.assertEqual(reads.call_count, 9 + (kind == JobKind.PIPELINE))
                        self.assertEqual(finished.progress["step"], "Deduplication: authors 3/3")
                        if kind == JobKind.COLLECT:
                            self.assertEqual(finished.state, JobState.DONE)
                            self.assertEqual(finished.result["dedup_merged"], 0)
                        else:
                            self.assertEqual(finished.state, JobState.CANCELLED)
                    else:
                        next_step.assert_not_called()
                        self.assertEqual(writes.call_count, 3)
                        self.assertEqual(reads.call_count, 5)
                        self.assertEqual(finished.progress["step"], "dedup")
                        self.assertEqual(finished.state, JobState.CANCELLED)


class CliProgressTest(unittest.TestCase):
    def test_both_headless_cli_commands_publish_to_the_watcher(self):
        for command in ("run", "enrich"):
            with self.subTest(command=command), TemporaryDirectory() as root:
                cfg = Settings(data_dir=Path(root), person_resolution_enabled=False)
                mongo = mongomock.MongoClient()
                db = mongo[cfg.mongo_db]

                def plan(*args, db=db, **kwargs):
                    current = db[COLLECTION].find_one({"finished_at": None})
                    self.assertEqual(current["stage"], "dedup")
                    self.assertEqual(current["label"], AUTHOR_WORK)
                    self.assertEqual(current["stage_index"], 0)
                    self.assertEqual((current["rows_done"], current["rows_total"]), (2, 3))
                    return [], []

                args = (["run", "--id", "W1", "--name", "sample"] if command == "run"
                        else ["enrich", "--group", "sample", "dedup"])
                with (
                    (Path(root) / "redirected.log").open("w", encoding="utf-8") as output,
                    redirect_stdout(output), redirect_stderr(output),
                    patch("pauk.cli.settings", cfg), patch("pauk.cli.get_mongo_client", return_value=mongo),
                    patch("pauk.cli.check_providers"), patch("pauk.cli._interrupt_on_termination"),
                    patch("pauk.cli.configure_logging"),
                    patch("pauk.pipeline.runner.Collector.collect", return_value=0),
                    patch("pauk.ingest.normalizer.PublicationNormalizer.run", return_value={}),
                    patch("pauk.pipeline.enrich.ALL_STAGES", (DedupStage,)),
                    patch("pauk.pipeline.stages.dedup.plan_person_merges", side_effect=plan) as planner,
                ):
                    self.assertFalse(output.isatty())
                    cli.main(args)
                planner.assert_called_once()
                row = db[COLLECTION].find_one()
                self.assertEqual(row["outcome"], "done")
                self.assertIsNotNone(row["finished_at"])
                self.assertEqual((row["rows_done"], row["rows_total"]), (3, 3))
                self.assertEqual(row["command"], "run" if command == "run" else "enrich dedup")

    def test_watcher_keeps_stage_and_owner_when_details_change_or_a_write_fails(self):
        db = mongomock.MongoClient()["pauk_test"]
        rows = db[COLLECTION]
        with (
            patch("pauk.pipeline.progress_record.time_ns", side_effect=[100, 110, 120, 130]),
            ProgressRecord(db, "run", "sample") as first,
        ):
            first("выгрузка из OpenAlex", 0, 0)
            first("разбор выгруженного", 0, 0)
            self.assertEqual(rows.find_one()["stage"], "разбор выгруженного")
            first("repositories", 0, 1)
            with ProgressRecord(db, "run", "sample"):
                self.assertEqual(rows.find_one()["run_id"], first.run_id)
            started = rows.find_one()["stage_started_at"]
            with patch.object(first.rows, "update_one", side_effect=AutoReconnect):
                first(f"{PREFETCH} (1s)", 0, 1)
            first(f"{PREFETCH} (2s)", 0, 1)
            row = rows.find_one()
            self.assertEqual((row["stage"], row["stage_started_at"]), ("repositories", started))
            self.assertEqual(row["label"], f"{PREFETCH} (2s)")
            self.assertIsNone(row["rows_total"])
            with ProgressRecord(db, "enrich dedup", "sample") as second:
                second("dedup", 0, 1)
                first("old attempt 1/1", 0, 1)
                self.assertEqual(rows.find_one()["run_id"], second.run_id)
            with self.assertRaisesRegex(RuntimeError, "failed"), ProgressRecord(db, "run", "other") as other:
                other("repositories", 0, 1)
                raise RuntimeError("failed")
        self.assertEqual(rows.find_one({"_id": "sample"})["run_id"], second.run_id)
        self.assertEqual(rows.find_one({"_id": "sample"})["outcome"], "done")
        self.assertEqual(rows.find_one({"_id": "other"})["outcome"], "failed")


    def test_first_write_recovers_if_initial_result_is_unknown(self):
        for written in (False, True):
            with self.subTest(written=written):
                db = mongomock.MongoClient()["pauk_test"]
                rows = db[COLLECTION]
                with ProgressRecord(db, "run", "sample") as progress:
                    update = progress.rows.update_one

                    def lost_reply(*args, update=update, written=written, **kwargs):
                        if written:
                            update(*args, **kwargs)
                        raise AutoReconnect("first update result unknown")

                    with patch.object(progress.rows, "update_one", side_effect=lost_reply):
                        progress("repositories", 0, 1)
                    progress("Repositories: processing candidates 1/2", 0, 1)
                    row = rows.find_one()
                    self.assertEqual(row["run_id"], progress.run_id)
                    self.assertEqual(row["stage"], "repositories")
                    self.assertEqual((row["rows_done"], row["rows_total"]), (1, 2))
                self.assertEqual(rows.find_one()["outcome"], "done")

    def test_delayed_first_claim_cannot_replace_newer_run_or_equal_time_owner(self):
        for newer_time in (100, 101):
            with self.subTest(newer_time=newer_time):
                db = mongomock.MongoClient()["pauk_test"]
                rows = db[COLLECTION]
                with (
                    patch("pauk.pipeline.progress_record.time_ns", side_effect=[100, newer_time]),
                    ProgressRecord(db, "run", "sample") as delayed,
                    ProgressRecord(db, "enrich dedup", "sample") as owner,
                ):
                    owner("dedup", 0, 1)
                    delayed("repositories", 0, 1)
                    delayed("Repositories: processing candidates 1/2", 0, 1)
                    self.assertEqual(rows.find_one()["run_id"], owner.run_id)
                    owner(f"{AUTHOR_WORK} 2/3", 0, 1)
                    self.assertEqual(rows.find_one()["label"], AUTHOR_WORK)
                self.assertEqual(rows.find_one()["run_id"], owner.run_id)
                self.assertEqual(rows.find_one()["outcome"], "done")

    def test_unknown_first_write_does_not_reclaim_from_newer_run(self):
        db = mongomock.MongoClient()["pauk_test"]
        rows = db[COLLECTION]
        with (
            patch("pauk.pipeline.progress_record.time_ns", side_effect=[100, 101]),
            ProgressRecord(db, "run", "sample") as older,
        ):
            update = older.rows.update_one

            def lost_reply(*args, **kwargs):
                update(*args, **kwargs)
                raise AutoReconnect("write reached MongoDB")

            with patch.object(older.rows, "update_one", side_effect=lost_reply):
                older("repositories", 0, 1)
            with ProgressRecord(db, "enrich dedup", "sample") as newer:
                newer("dedup", 0, 1)
                older("Repositories: processing candidates 1/2", 0, 1)
                self.assertEqual(rows.find_one()["run_id"], newer.run_id)
        self.assertEqual(rows.find_one()["run_id"], newer.run_id)
        self.assertEqual(rows.find_one()["outcome"], "done")

    def test_final_write_retries_a_transient_error(self):
        db = mongomock.MongoClient()["pauk_test"]
        progress = ProgressRecord(db, "run", "sample")
        update = progress.rows.update_one
        result = Mock(side_effect=[AutoReconnect("first final attempt"), None])

        def write(*args, **kwargs):
            if args[1]["$set"].get("finished_at") is not None:
                result()
            return update(*args, **kwargs)

        with patch.object(progress.rows, "update_one", side_effect=write), progress:
            progress("repositories", 0, 1)
        self.assertEqual(result.call_count, 2)
        row = db[COLLECTION].find_one()
        self.assertEqual(row["outcome"], "done")
        self.assertIsNotNone(row["finished_at"])
