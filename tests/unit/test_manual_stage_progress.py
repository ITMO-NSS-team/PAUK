import inspect
import logging
import re
import shlex
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock, get_ident
from time import monotonic
from unittest.mock import Mock, patch

import mongomock
import requests
from pymongo.errors import AutoReconnect, DuplicateKeyError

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
from pauk.pipeline.stages.base import _ProgressTimer, _TrailingProgress
from pauk.pipeline.stages.dedup import DedupStage
from pauk.pipeline.stages.repositories import RepositoriesStage
from pauk.settings import Settings
from pauk.sources.base import HttpRequestError
from pauk.sources.github import GitHubClient
from pauk.sources.rate_limit import HostRateLimiter
from pauk.storage import PreparedStore, RawStore
from pauk.storage.prepared import PreparedWriteConflict

URL = "https://github.com/org/"
CANDIDATES = "Repositories: processing candidates"
PREFETCH = "Repositories: loading GitHub metadata"
AUTHOR_PLAN = "Deduplication: authors: planning merges"
AUTHOR_SAVE = "Deduplication: authors: saving merges"


class _ManualTimer:
    def __init__(self, delay, callback, clock):
        self.due = clock.now + delay
        self.callback = callback
        self.cancelled = False
        self.joined = False
        self.completed = Event()
        self.running = False
        self.ident = None

    def start(self):
        self.ident = 1

    def cancel(self):
        self.cancelled = True
        if not self.running:
            self.completed.set()

    def join(self):
        self.joined = True

    def fire(self):
        # Run even after cancellation to model a callback that has already started.
        self.running = True
        try:
            self.callback()
        finally:
            self.running = False
            self.completed.set()


class _ProgressClock:
    def __init__(self):
        self.now = 0.0
        self.timers = []

    def monotonic(self):
        return self.now

    def timer(self, delay, callback):
        timer = _ManualTimer(delay, callback, self)
        self.timers.append(timer)
        return timer

    def fire_latest(self):
        timer = self.timers[-1]
        self.now = timer.due + 0.001
        timer.fire()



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
    client.prefetch_repositories.side_effect = lambda pairs, *, on_batch=None: prefetched.append(list(pairs))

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
            (f"{PREFETCH} (0s)", 0, 0), ("graphql", 25), (f"{PREFETCH} (2s)", 25, 52),
            ("graphql", 25), (f"{PREFETCH} (4s)", 50, 52),
        ])
        self.assertIsNone(client.on_wait)
        self.assertEqual(list(prepared.read_models("repositories", Repository)), [])


class RepositoryGraphqlProgressTest(unittest.TestCase):
    def _run_batches(self, durations, *, cancel_between=False):
        prepared, raw = _stores()
        _add_links(prepared, "W1", *(f"repo{i}" for i in range(52)))
        client = GitHubClient(1, "local-test-token")
        clock = _ProgressClock()
        client.rate_limiter = client.default_rate_limiter = HostRateLimiter(clock=clock.monotonic)
        events, states, requests, during, checks = [], [], [], [], []
        cancelled = Event()
        stop = Cancelled("between GraphQL batches")
        original_prefetch = client.prefetch_repositories

        def prefetch(pairs, **kwargs):
            if "on_batch" not in kwargs:
                return original_prefetch(pairs, **kwargs)
            callback = kwargs["on_batch"]

            def batch(done, total):
                states.append((clock.now, done, total))
                callback(done, total)

            return original_prefetch(pairs, on_batch=batch)

        def respond(method, url, *, json, **kwargs):
            self.assertEqual((method, url), ("POST", GitHubClient.GRAPHQL_URL))
            names = re.findall(r'repository\(owner: "org", name: "([^"]+)"\)', json["query"])
            duration = durations[len(requests)]
            requests.append((clock.now, names))
            started = clock.now
            if duration > 10:
                clock.fire_latest()
                during.append(events[-1])
            clock.now = started + duration
            if cancel_between and len(requests) == 1:
                cancelled.set()
            return RepositoryHttpCancellationTest.response(url, {"data": {
                f"item{i}": {"fullDatabaseId": int(name[4:]) + 1, "name": name, "url": URL + name,
                             "owner": {"login": "org", "__typename": "User", "url": URL},
                             "stargazerCount": 0, "forkCount": 0, "isArchived": False, "isFork": False,
                             "repositoryTopics": {"nodes": []}, "readme0": {"id": "file"}}
                for i, name in enumerate(names)
            }})

        def check():
            checks.append(clock.now)
            if cancelled.is_set():
                raise stop

        stage = RepositoriesStage(prepared, raw, on_progress=lambda *event: events.append((clock.now, *event)),
                                  check_cancel=check)
        with (
            patch("pauk.pipeline.stages.repositories.GitHubClient", return_value=client),
            patch("pauk.pipeline.stages.base.monotonic", clock.monotonic),
            patch("pauk.pipeline.stages.base._ProgressTimer", clock.timer),
            patch.object(client, "prefetch_repositories", side_effect=prefetch),
            patch.object(client.session, "request", side_effect=respond),
        ):
            result = caught = None
            try:
                result = stage.run()
            except Cancelled as error:
                caught = error
        self.assertIsNone(client.on_wait)
        if cancel_between:
            self.assertIs(caught, stop)
            self.assertEqual([len(names) for _, names in requests], [25])
            self.assertEqual([(done, total) for _, done, total in states], [(25, 52)])
            self.assertEqual(len(checks), 2)
            self.assertEqual(list(prepared.read_models("repositories", Repository)), [])
        else:
            self.assertIsNone(caught)
            self.assertEqual([len(names) for _, names in requests], [25, 25, 2])
            self.assertEqual([name for _, names in requests for name in names], [f"repo{i}" for i in range(52)])
            self.assertEqual(result["repositories"], 52)
            self.assertEqual(len(list(prepared.read_models("repositories", Repository))), 52)
            self.assertEqual(len(checks), 4)
        return events, states, during

    def test_slow_batches_report_each_numeric_count_before_stage_completion(self):
        events, states, _ = self._run_batches((2.0, 2.0, 2.0))
        self.assertEqual(states, [(2.0, 25, 52), (4.0, 50, 52), (6.0, 52, 52)])
        self.assertEqual([event for event in events if event[1].startswith(PREFETCH)], [
            (0.0, f"{PREFETCH} (0s)", 0, 0),
            (2.0, f"{PREFETCH} (2s)", 25, 52),
            (4.0, f"{PREFETCH} (4s)", 50, 52),
            (6.0, f"{PREFETCH} (6s)", 52, 52),
        ])
        self.assertEqual(events[-1][1:], (CANDIDATES, 52, 52))
        self.assertTrue(all(b[0] - a[0] >= 1.0 for a, b in zip(events[:-1], events[1:-1], strict=False)))

    def test_fast_batches_keep_latest_count_during_long_next_request(self):
        events, states, during = self._run_batches((0.1, 0.1, 60.0))
        self.assertEqual(states, [(0.1, 25, 52), (0.2, 50, 52), (60.2, 52, 52)])
        self.assertEqual(len(during), 1)
        self.assertAlmostEqual(during[0][0], 1.001)
        self.assertEqual(during[0][1:], (f"{PREFETCH} (0s)", 50, 52))
        numerical = [event for event in events if event[1].startswith(PREFETCH) and event[3]]
        self.assertEqual([(event[2], event[3]) for event in numerical], [(50, 52), (52, 52)])
        self.assertTrue(all(b[0] - a[0] >= 1.0 for a, b in zip(events[:-1], events[1:-1], strict=False)))

    def test_all_fast_batches_update_counts_without_breaking_throttle(self):
        events, states, _ = self._run_batches((0.1, 0.1, 0.1))
        self.assertEqual([(done, total) for _, done, total in states], [(25, 52), (50, 52), (52, 52)])
        self.assertEqual([event for event in events if event[1].startswith(PREFETCH)],
                         [(0.0, f"{PREFETCH} (0s)", 0, 0)])
        self.assertEqual(events[-1][1:], (CANDIDATES, 52, 52))

    def test_independent_cancel_between_graphql_batches(self):
        self._run_batches((2.0, 2.0, 2.0), cancel_between=True)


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

    def elapse(self, owner, name, *, on_result=None):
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


    def test_autoreconnect_in_deferred_report_after_saving_keeps_result(self):
        _add_links(self.prepared, "W1", "one", relevant=("one",))
        clock = _ProgressClock()
        self.stage.check_cancel = lambda: None
        save_profiles = self.stage._save_profiles

        def report(*event):
            self.events.append(event)
            if event[0] == "Repositories: saving results":
                raise AutoReconnect("deferred report")

        def save(*args):
            save_profiles(*args)
            clock.fire_latest()

        self.stage.on_progress = report
        with (
            patch("pauk.pipeline.stages.base.monotonic", clock.monotonic),
            patch("pauk.pipeline.stages.base._ProgressTimer", clock.timer),
            patch.object(self.stage, "_save_profiles", side_effect=save),
            patch.object(logging.getLogger("pauk.pipeline.stages.base"), "warning") as warning,
        ):
            result = self.stage.run()
        self.assertEqual(result, {"repositories": 1, "github_profiles": 1})
        self.assertEqual(self.events[-1], (CANDIDATES, 1, 1))
        [repo] = self.prepared.read_models("repositories", Repository)
        [row] = self.prepared.read_models("repo_links", RepoLink)
        self.assertEqual(repo.publication_ids, ["W1"])
        self.assertEqual(row.links[0].repository_github_id, 7)
        warning.assert_called_once()

    def test_final_callback_programming_error_and_interrupt_propagate(self):
        for error in (RuntimeError("broken reporter"), KeyboardInterrupt("interrupted reporter")):
            with self.subTest(error=error):
                prepared, raw = _stores()
                _add_links(prepared, "W1", "one")

                def report(label, done, total, error=error):
                    if (label, done, total) == (CANDIDATES, 1, 1):
                        raise error

                stage = RepositoriesStage(prepared, raw, on_progress=report, check_cancel=lambda: None)
                with self.assertRaises(type(error)) as caught:
                    stage.run()
                self.assertIs(caught.exception, error)
                [repo] = prepared.read_models("repositories", Repository)
                self.assertEqual(repo.github_id, 7)
                self.assertIsNone(stage._trailing)

    def test_autoreconnect_from_business_save_is_not_suppressed(self):
        _add_links(self.prepared, "W1", "one")
        self.stage.check_cancel = lambda: None
        with (
            patch.object(self.stage, "_save_repositories", side_effect=AutoReconnect("business write")),
            self.assertRaisesRegex(AutoReconnect, "business write"),
        ):
            self.stage.run()
        self.assertEqual(self.completed(), [])
        self.assertEqual(list(self.prepared.read_models("repositories", Repository)), [])


class RepositoryHttpCancellationTest(unittest.TestCase):
    @staticmethod
    def response(url, payload=None, *, status=200, headers=None):
        response = Mock(status_code=status, url=url, is_redirect=False, headers=headers or {})
        response.json.return_value = payload
        if status >= 400:
            response.raise_for_status.side_effect = requests.HTTPError(f"HTTP {status}")
        return response

    @staticmethod
    def metadata(name, identity):
        return {"html_url": URL + name, "name": name, "id": identity, "owner": {"login": "org"}}

    def test_retry_wait_cancellation_at_each_network_path(self):
        for resource, unlinked, reporter, after_wait in (
            ("readme", False, "combined", False),
            ("metadata", True, "combined", False),
            ("metadata", False, "pure", False),
            ("readme", False, None, False),
            ("readme", False, "combined", True),
        ):
            with self.subTest(resource=resource, unlinked=unlinked, reporter=reporter, after_wait=after_wait):
                self._assert_retry_wait_cancellation(resource, unlinked, reporter, after_wait)

    def _assert_retry_wait_cancellation(self, resource, unlinked, reporter, after_wait):
        prepared, raw = _stores()
        if unlinked:
            prepared.upsert_models("repositories", [Repository(
                id="github_org_one", url=URL + "one", name="one",
            )])
        else:
            _add_links(prepared, "W1", "one")
        client = GitHubClient(1, "")
        clock = _ProgressClock()
        client.rate_limiter = client.default_rate_limiter = HostRateLimiter(clock=clock.monotonic)
        target = GitHubClient.API_URL + "/repos/org/one" + ("/readme" if resource == "readme" else "")
        calls, checks, sleeps, events = [], [], [], []
        stopped = Cancelled("requested during retry")
        cancelled = Event()
        original_wait = client._wait

        def respond(method, url, **kwargs):
            calls.append((clock.now, url))
            if url == target and sum(item[1] == target for item in calls) == 1:
                return self.response(url, status=429, headers={"Retry-After": "120"})
            return self.response(url, self.metadata("one", 7))

        def sleep(seconds):
            sleeps.append(seconds)
            clock.now += seconds
            if not after_wait:
                cancelled.set()

        def wait(*args, **kwargs):
            original_wait(*args, **kwargs)
            if after_wait:
                cancelled.set()

        def check():
            checks.append(clock.now)
            if cancelled.is_set():
                raise stopped

        def report(*event):
            events.append(event)
            if reporter == "combined" and cancelled.is_set():
                raise stopped

        stage = RepositoriesStage(prepared, raw, on_progress=report if reporter else None, check_cancel=check)
        with (
            patch("pauk.pipeline.stages.repositories.GitHubClient", return_value=client),
            patch("pauk.pipeline.stages.base.monotonic", clock.monotonic),
            patch("pauk.pipeline.stages.base._ProgressTimer", clock.timer),
            patch("pauk.sources.base.time.monotonic", clock.monotonic),
            patch("pauk.sources.base.time.sleep", side_effect=sleep),
            patch.object(client.session, "request", side_effect=respond),
            patch.object(client, "_wait", side_effect=wait),
        ):
            caught = None
            try:
                stage.run()
            except Cancelled as error:
                caught = error
        self.assertIsNone(client.on_wait)
        self.assertEqual(sum(url == target for _, url in calls), 1,
                         f"requests={calls}; checks={checks}; sleeps={sleeps}")
        self.assertIs(caught, stopped)
        self.assertEqual(sum(sleeps), 120.0 if after_wait else 1.0)
        self.assertTrue(all(seconds <= 1.0 for seconds in sleeps))
        self.assertEqual(checks[-1], 120.0 if after_wait else 1.0)
        self.assertNotIn((CANDIDATES, 1, 1), events)
        if not unlinked:
            self.assertEqual(list(prepared.read_models("repositories", Repository)), [])

    def test_fast_requests_check_cancel_once_per_admission(self):
        prepared, raw = _stores()
        names = [f"repo{i}" for i in range(8)]
        _add_links(prepared, "W1", *names)
        clock = _ProgressClock()
        client = GitHubClient(1, "")
        client.rate_limiter = client.default_rate_limiter = HostRateLimiter(clock=clock.monotonic)
        checks, calls, reports = [], [], []

        def respond(method, url, **kwargs):
            calls.append(url)
            name = url.split("/")[5]
            return self.response(url, self.metadata(name, int(name[4:]) + 1))

        stage = RepositoriesStage(prepared, raw, on_progress=lambda *event: reports.append(event),
                                  check_cancel=lambda: checks.append(clock.now))
        with (
            patch("pauk.pipeline.stages.repositories.GitHubClient", return_value=client),
            patch("pauk.pipeline.stages.base.monotonic", clock.monotonic),
            patch("pauk.pipeline.stages.base._ProgressTimer", clock.timer),
            patch.object(client.session, "request", side_effect=respond),
        ):
            result = stage.run()
        self.assertEqual(result["repositories"], 8)
        self.assertEqual(len(calls), 16)
        self.assertEqual(len(checks), len(calls) + 1)  # HTTP admissions and the pre-save boundary
        self.assertEqual(reports, [(f"{PREFETCH} (0s)", 0, 0), (CANDIDATES, 8, 8)])

    def test_terminal_http_errors_keep_original_repository_semantics(self):
        prepared, raw = _stores()
        _add_links(prepared, "W1", "one", "denied")
        client = GitHubClient(1, "")
        clock = _ProgressClock()
        client.rate_limiter = client.default_rate_limiter = HostRateLimiter(clock=clock.monotonic)
        calls, checks = [], []

        def respond(method, url, **kwargs):
            calls.append(url)
            if url.endswith("/denied"):
                return self.response(url, status=403)
            if url.endswith("/readme"):
                return self.response(url, status=404)
            return self.response(url, self.metadata("one", 7))

        stage = RepositoriesStage(prepared, raw, check_cancel=lambda: checks.append(clock.now))
        with (
            patch("pauk.pipeline.stages.repositories.GitHubClient", return_value=client),
            patch("pauk.pipeline.stages.base.monotonic", clock.monotonic),
            patch.object(client.session, "request", side_effect=respond),
        ):
            stage.run()
        rows = {repo.name: repo for repo in prepared.read_models("repositories", Repository)}
        self.assertFalse(rows["one"].has_readme)
        self.assertEqual(rows["one"].processing["repositories"].status, ProcessingStatus.COMPLETED)
        self.assertEqual(rows["denied"].processing["repositories"].status, ProcessingStatus.FAILED)
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(checks), 4)


class TrailingProgressTest(unittest.TestCase):
    def test_interrupt_between_timer_registration_and_start(self):
        interrupt = KeyboardInterrupt("before timer start")
        stage = DedupStage(*_stores(), on_progress=Mock(), check_cancel=lambda: None)
        timers = []
        source, first = inspect.getsourcelines(_TrailingProgress._schedule)
        boundary = first + next(i for i, line in enumerate(source) if "_timers.add(timer)" in line) + 1

        def trace(frame, event, arg):
            if (event == "line" and frame.f_code is _TrailingProgress._schedule.__code__
                    and frame.f_lineno >= boundary and frame.f_locals.get("timer") is not None):
                timer = frame.f_locals["timer"]
                self.assertIn(timer, stage._trailing._timers)
                self.assertIsNone(timer.ident)
                timers.append(timer)
                timer.completed.wait = Mock(side_effect=AssertionError("waiting for an unstarted timer"))
                raise interrupt
            return trace

        with (
            patch("pauk.pipeline.stages.base.monotonic", return_value=0.0),
            patch.object(stage, "_dedup_publications", return_value={}),
        ):
            previous_trace = sys.gettrace()
            try:
                sys.settrace(trace)
                with self.assertRaises(KeyboardInterrupt) as caught:
                    stage.run()
            finally:
                sys.settrace(previous_trace)
        self.assertIs(caught.exception, interrupt)
        self.assertEqual(len(timers), 1)
        self.assertTrue(timers[0].finished.is_set())
        self.assertIsNone(stage._trailing)
        self.assertIsNone(stage._close_progress())
        self.assertEqual(stage.on_progress.call_count, 1)

    def test_failed_timer_start_and_interrupted_cancellation_preserve_primary(self):
        for primary, interrupt_cancel in (
            (KeyboardInterrupt("start interrupted before launch"), False),
            (RuntimeError("thread start failed"), False),
            (RuntimeError("thread start failed"), True),
        ):
            with self.subTest(primary=type(primary).__name__, interrupt_cancel=interrupt_cancel):
                self._assert_failed_start(primary, interrupt_cancel)

    def _assert_failed_start(self, primary, interrupt_cancel):
        stage = DedupStage(*_stores(), on_progress=Mock(), check_cancel=lambda: None)
        timers, handlers, cancellations = [], [], []
        original_cancel = _ProgressTimer.cancel
        interrupted = KeyboardInterrupt("cancelling failed start")

        def fail_start(timer):
            timers.append(timer)
            handlers.append(stage._trailing)
            timer.completed.wait = Mock(side_effect=AssertionError("waiting for an unstarted timer"))
            raise primary

        def cancel(timer):
            cancellations.append(timer)
            if interrupt_cancel and len(cancellations) == 1:
                raise interrupted
            original_cancel(timer)

        with (
            patch("pauk.pipeline.stages.base.monotonic", return_value=0.0),
            patch.object(stage, "_dedup_publications", return_value={}),
            patch.object(_ProgressTimer, "start", fail_start),
            patch.object(_ProgressTimer, "cancel", cancel),
            self.assertRaises(type(primary)) as caught,
        ):
            stage.run()
        self.assertIs(caught.exception, primary)
        self.assertEqual(cancellations, timers * (2 if interrupt_cancel else 1))
        if interrupt_cancel:
            self.assertTrue(any("KeyboardInterrupt" in note for note in primary.__notes__))
        self.assertTrue(timers[0].finished.is_set())
        self.assertIsNone(stage._trailing)
        self.assertIsNone(handlers[0].close())
        self.assertFalse(handlers[0]._timers)
        self.assertEqual(stage.on_progress.call_count, 1)

    def test_interrupted_start_can_launch_after_stage_cleanup_without_callback(self):
        release, launching = Event(), Event()
        interrupt = KeyboardInterrupt("start result unknown")
        stage = DedupStage(*_stores(), on_progress=Mock(), check_cancel=lambda: None)
        original_start = _ProgressTimer.start
        timers, futures = [], []

        def launch_later(timer):
            launching.set()
            if not release.wait(5):
                raise RuntimeError("test launch was not released")
            original_start(timer)

        def interrupt_start(timer):
            timers.append(timer)
            timer.function = Mock(wraps=timer.function)
            futures.append(pool.submit(launch_later, timer))
            self.assertTrue(launching.wait(5))
            # A native launch can return an interrupt before the new thread
            # has acquired its identity. Completion is not yet waitable.
            timer.completed.wait = Mock(side_effect=AssertionError("waiting before thread entry"))
            raise interrupt

        with (
            ThreadPoolExecutor(max_workers=1) as pool,
            patch("pauk.pipeline.stages.base.monotonic", return_value=0.0),
            patch.object(stage, "_dedup_publications", return_value={}),
            patch.object(_ProgressTimer, "start", interrupt_start),
        ):
            try:
                with self.assertRaises(KeyboardInterrupt) as caught:
                    stage.run()
                self.assertIs(caught.exception, interrupt)
                timer = timers[0]
                self.assertIsNone(timer.ident)
                self.assertTrue(timer.finished.is_set())
                self.assertIsNone(stage._trailing)
            finally:
                release.set()
            futures[0].result(timeout=5)
        timer.join(timeout=5)
        self.assertTrue(timer.completed.is_set())
        timer.function.assert_not_called()
        self.assertEqual(stage.on_progress.call_count, 1)
        self.assertIsNone(stage._close_progress())

    def test_interrupted_start_after_callback_entry_waits_outside_progress_lock(self):
        entered, release, waiting = Event(), Event(), Event()
        interrupt = KeyboardInterrupt("start interrupted after launch")
        stage = DedupStage(*_stores(), on_progress=Mock(), check_cancel=lambda: None)
        original_start = _ProgressTimer.start
        timers, handlers = [], []

        def interrupt_start(timer):
            timers.append(timer)
            handlers.append(stage._trailing)
            callback = timer.function
            completion_wait = timer.completed.wait

            def awakened():
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("test callback was not released")
                callback()

            def wait():
                waiting.set()
                if not completion_wait(5):
                    raise AssertionError("progress lock held while waiting for timer")

            timer.function = awakened
            timer.interval = 0
            timer.completed.wait = wait
            original_start(timer)
            self.assertTrue(entered.wait(5))
            raise interrupt

        with (
            patch("pauk.pipeline.stages.base.monotonic", return_value=0.0),
            patch.object(stage, "_dedup_publications", return_value={}),
            patch.object(_ProgressTimer, "start", interrupt_start),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            future = pool.submit(stage.run)
            try:
                self.assertTrue(waiting.wait(5))
                self.assertFalse(future.done())
                self.assertIn(timers[0], handlers[0]._timers)
                self.assertIs(stage._trailing, handlers[0])
            finally:
                release.set()
            with self.assertRaises(KeyboardInterrupt) as caught:
                future.result(timeout=5)
        self.assertIs(caught.exception, interrupt)
        self.assertTrue(timers[0].completed.is_set())
        self.assertIsNone(stage._trailing)
        self.assertIsNone(handlers[0].close())
        self.assertEqual(stage.on_progress.call_count, 1)

    def test_latest_state_wins_and_cancelled_timer_cannot_publish(self):
        clock = _ProgressClock()
        events = []
        with (
            patch("pauk.pipeline.stages.base.monotonic", clock.monotonic),
            patch("pauk.pipeline.stages.base._ProgressTimer", clock.timer),
        ):
            progress = _TrailingProgress(lambda *event: events.append((clock.now, *event)), 1.0)
            progress.report(("initial", 0, 4))
            clock.now = 0.1
            progress.report(("old", 1, 4))
            clock.now = 0.2
            progress.report(("latest", 2, 4))
            self.assertEqual(len(clock.timers), 1)
            clock.fire_latest()
            self.assertEqual(events[-1][1:], ("latest", 2, 4))
            clock.now = 1.2
            progress.report(("obsolete", 3, 4))
            cancelled = clock.timers[-1]
            clock.now = 2.1
            progress.report(("new phase", 0, 0))
            self.assertTrue(cancelled.cancelled and cancelled.joined)
            cancelled.fire()
            self.assertEqual(events[-1][1:], ("new phase", 0, 0))
            progress.report(("pending", 0, 0))
            closing = clock.timers[-1]
            self.assertIsNone(progress.close())
            closing.fire()
            self.assertTrue(closing.cancelled and closing.joined)
            self.assertEqual([event[1] for event in events], ["initial", "latest", "new phase"])
            self.assertTrue(all(b[0] - a[0] >= 1.0 for a, b in zip(events, events[1:], strict=False)))

    def test_close_drains_early_rescheduled_timer_and_its_replacement(self):
        clock = _ProgressClock()
        events = []
        with (
            patch("pauk.pipeline.stages.base.monotonic", clock.monotonic),
            patch("pauk.pipeline.stages.base._ProgressTimer", clock.timer),
        ):
            progress = _TrailingProgress(lambda *event: events.append(event), 1.0)
            progress.report(("initial", 0, 2))
            progress.report(("pending", 1, 2))
            first = clock.timers[-1]
            clock.now = 0.5
            first.fire()
            self.assertEqual(len(clock.timers), 2)
            replacement = clock.timers[-1]
            self.assertIsNone(progress.close())
            self.assertTrue(first.joined and replacement.joined)
            replacement.fire()
            self.assertIsNone(progress.close())
        self.assertEqual(events, [("initial", 0, 2)])

    def test_real_timer_serializes_inflight_callback_and_close(self):
        entered, release, closing, closed = Event(), Event(), Event(), Event()
        events = []

        def report(*event):
            events.append((monotonic(), *event))
            if event[0] == "second":
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("test callback was not released")

        progress = _TrailingProgress(report, 1.0)

        def close():
            closing.set()
            error = progress.close()
            closed.set()
            return error

        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                progress.report(("first", 0, 3))
                progress.report(("second", 1, 3))
                self.assertTrue(entered.wait(5))
                future = pool.submit(close)
                self.assertTrue(closing.wait(5))
                self.assertFalse(closed.wait(0.1))
            finally:
                release.set()
            self.assertIsNone(future.result(timeout=5))
        self.assertGreaterEqual(events[1][0] - events[0][0], 1.0)
        self.assertEqual([event[1] for event in events], ["first", "second"])
        progress.report(("after close", 2, 3))
        self.assertEqual(len(events), 2)


    def test_awakened_timer_cannot_overtake_a_synchronous_report(self):
        clock, entered, release, published = _ProgressClock(), Event(), Event(), Event()
        events = []

        def report(*event):
            events.append(event)
            if event[0] == "newest":
                published.set()

        progress = _TrailingProgress(report, 1.0)
        callback = progress._publish_pending

        def awakened(timer):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("test timer was not released")
            callback(timer)

        with (
            patch("pauk.pipeline.stages.base.monotonic", clock.monotonic),
            patch.object(progress, "_publish_pending", side_effect=awakened),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            progress.report(("initial", 0, 3))
            progress.report(("stale", 1, 3))
            try:
                self.assertTrue(entered.wait(5))
                clock.now = 1.0
                future = pool.submit(progress.report, ("newest", 2, 3))
                self.assertTrue(published.wait(5))
                self.assertFalse(future.done())
            finally:
                release.set()
            future.result(timeout=5)
            self.assertIsNone(progress.close())
        self.assertEqual(events, [("initial", 0, 3), ("newest", 2, 3)])


    def test_interrupted_join_waits_for_independent_completion_and_preserves_interrupt(self):
        clock = _ProgressClock()
        entered, release, boundary, closed = Event(), Event(), Event(), Event()
        events = []
        progress = _TrailingProgress(lambda *event: events.append(event), 1.0)
        callback = progress._publish_pending
        interrupt = KeyboardInterrupt("timer join interrupted")

        def awakened(timer):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("test callback not released")
            callback(timer)

        def close():
            try:
                error = progress.close()
                if error is not None:
                    raise error
            finally:
                closed.set()
                boundary.set()

        with (
            patch("pauk.pipeline.stages.base.monotonic", clock.monotonic),
            patch("pauk.pipeline.stages.base._ProgressTimer", clock.timer),
            patch.object(progress, "_publish_pending", side_effect=awakened),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            progress.report(("start", 0, 2))
            progress.report(("pending", 1, 2))
            timer = clock.timers[-1]
            fire = pool.submit(clock.fire_latest)
            try:
                self.assertTrue(entered.wait(5))
                wait = timer.completed.wait

                def completion_wait():
                    boundary.set()
                    return wait(5)

                # CPython 3.12 can mark a live thread stopped after an interrupted
                # join. A retry then returns even while its callback is blocked.
                with (
                    patch.object(timer.completed, "wait", side_effect=completion_wait),
                    patch.object(timer, "join", side_effect=[interrupt, None]) as join,
                ):
                    future = pool.submit(close)
                    self.assertTrue(boundary.wait(5))
                    exited_before_release = closed.is_set()
                    release.set()
                    fire.result(timeout=5)
                    with self.assertRaises(KeyboardInterrupt) as caught:
                        future.result(timeout=5)
                    self.assertIs(caught.exception, interrupt)
                    self.assertFalse(exited_before_release)
                    self.assertEqual(join.call_count, 2)
                    self.assertIsNone(progress.close())
            finally:
                release.set()
        self.assertEqual(events, [("start", 0, 2)])
        self.assertTrue(timer.completed.is_set())

    def test_real_timer_completion_wait_retries_after_interrupt(self):
        entered, release, retried = Event(), Event(), Event()
        events, timers = [], []
        progress = _TrailingProgress(lambda *event: events.append(event), 0.01)
        callback = progress._publish_pending
        interrupt = KeyboardInterrupt("completion wait interrupted")

        def awakened(timer):
            timers.append(timer)
            entered.set()
            if not release.wait(5):
                raise RuntimeError("test callback not released")
            callback(timer)

        with (
            patch("pauk.pipeline.stages.base.monotonic", return_value=0.0),
            patch.object(progress, "_publish_pending", side_effect=awakened),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            progress.report(("start", 0, 2))
            progress.report(("pending", 1, 2))
            try:
                self.assertTrue(entered.wait(5))
                timer = timers[0]
                wait = timer.completed.wait
                attempts = []

                def completion_wait():
                    attempts.append(True)
                    if len(attempts) == 1:
                        raise interrupt
                    retried.set()
                    return wait()

                with patch.object(timer.completed, "wait", side_effect=completion_wait):
                    future = pool.submit(progress.close)
                    try:
                        self.assertTrue(retried.wait(5))
                        self.assertFalse(future.done())
                    finally:
                        release.set()
                    self.assertIs(future.result(timeout=5), interrupt)
            finally:
                release.set()
        self.assertTrue(timer.completed.is_set())
        self.assertFalse(timer.is_alive())
        self.assertIsNone(progress.close())
        self.assertEqual(events, [("start", 0, 2)])

    def test_superseded_timer_wait_does_not_mask_synchronous_report_error(self):
        clock = _ProgressClock()
        original = RuntimeError("synchronous report failed")
        interruption = KeyboardInterrupt("superseded join interrupted")

        def report(label, done, total):
            if label == "new":
                raise original

        with (
            patch("pauk.pipeline.stages.base.monotonic", clock.monotonic),
            patch("pauk.pipeline.stages.base._ProgressTimer", clock.timer),
        ):
            progress = _TrailingProgress(report, 1.0)
            progress.report(("first", 0, 3))
            progress.report(("old", 1, 3))
            timer = clock.timers[-1]
            timer.join = Mock(side_effect=[interruption, None, None])
            clock.now = 1.1
            with self.assertRaises(RuntimeError) as caught:
                progress.report(("new", 2, 3))
            self.assertIs(caught.exception, original)
            self.assertTrue(caught.exception.__notes__)
            self.assertTrue(timer.completed.is_set())
            self.assertIsNone(progress.close())

    def test_cleanup_interrupt_does_not_replace_original_business_error(self):
        clock = _ProgressClock()
        primary = ValueError("business operation failed")
        interrupted = KeyboardInterrupt("interrupted cleanup")
        events = []
        stage = DedupStage(*_stores(), on_progress=lambda *event: events.append(event),
                           check_cancel=lambda: None)

        def fail():
            timer = clock.timers[-1]
            timer.join = Mock(side_effect=[interrupted, None])
            raise primary

        with (
            patch("pauk.pipeline.stages.base.monotonic", clock.monotonic),
            patch("pauk.pipeline.stages.base._ProgressTimer", clock.timer),
            patch.object(stage, "_dedup_publications", return_value={}),
            patch.object(stage, "_dedup_repositories", side_effect=fail),
        ):
            try:
                stage.run()
            except BaseException as error:
                caught = error
            else:
                self.fail("stage unexpectedly succeeded")
        self.assertIs(caught, primary)
        self.assertTrue(any("KeyboardInterrupt" in note for note in caught.__notes__))
        self.assertIsNone(stage._trailing)
        clock.fire_latest()
        self.assertEqual(events, [("Deduplication: publications", 0, 3)])


class StageCheckpointTest(unittest.TestCase):
    def test_long_author_plan_gets_latest_step_before_it_returns(self):
        for publications, repositories, read_seconds in ((1.1, 0.1, 0), (0.25, 0.25, 0), (0.25, 0.25, 1.1)):
            with self.subTest(times=(publications, repositories, read_seconds)), TemporaryDirectory() as root:
                prepared, raw = _stores()
                prepared.upsert_models("persons", [
                    Person(id="A1", is_itmo=True, authored=[Authorship(publication_id="W1")]),
                ])
                prepared.upsert_models("publications", [Publication(id="W1", title="An article")])
                entered, release = Event(), Event()
                events, clock, check = [], _ProgressClock(), Mock()
                stage = DedupStage(
                    prepared, raw, Settings(data_dir=Path(root), person_resolution_enabled=False),
                    on_progress=lambda *event, events=events, clock=clock: events.append((clock.now, *event)),
                    check_cancel=check,
                )
                original_read = prepared.get_models

                def step(duration, clock=clock):
                    clock.now += duration
                    return {}

                def load(*args, clock=clock, read_seconds=read_seconds, read=original_read, **kwargs):
                    clock.now += read_seconds
                    return read(*args, **kwargs)

                def plan(*args, entered=entered, release=release, clock=clock, **kwargs):
                    started = clock.now
                    entered.set()
                    if not release.wait(5):
                        raise RuntimeError("test planner was not released")
                    clock.now = started + 60.0
                    return [], []

                with (
                    patch("pauk.pipeline.stages.base.monotonic", clock.monotonic),
                    patch("pauk.pipeline.stages.base._ProgressTimer", clock.timer),
                    patch.object(stage, "_dedup_publications", side_effect=lambda publications=publications: step(publications)),
                    patch.object(stage, "_dedup_repositories", side_effect=lambda repositories=repositories: step(repositories)),
                    patch.object(prepared, "get_models", side_effect=load),
                    patch("pauk.pipeline.stages.dedup.plan_person_merges", side_effect=plan) as planner,
                    ThreadPoolExecutor(max_workers=1) as pool,
                ):
                    future = pool.submit(stage.run)
                    try:
                        self.assertTrue(entered.wait(5))
                        self.assertNotIn((AUTHOR_PLAN, 2, 3), [event[1:] for event in events])
                        clock.fire_latest()
                        self.assertFalse(future.done())
                        self.assertEqual(events[-1][1:], (AUTHOR_PLAN, 2, 3))
                        if publications == 1.1:
                            self.assertEqual(events[:2], [
                                (0.0, "Deduplication: publications", 0, 3),
                                (1.1, "Deduplication: repositories", 1, 3),
                            ])
                            self.assertAlmostEqual(events[-1][0], 2.1, places=2)
                    finally:
                        release.set()
                    future.result(timeout=5)
                planner.assert_called_once()
                self.assertEqual(check.call_count, 4)
                self.assertEqual(events[-2][1:], (AUTHOR_SAVE, 2, 3))
                self.assertEqual(events[-1][1:], ("Deduplication: authors", 3, 3))
                self.assertAlmostEqual(events[-1][0], publications + repositories + read_seconds + 60.0)
                ordinary = events[:-1]
                self.assertTrue(all(b[0] - a[0] >= 1.0 for a, b in zip(ordinary, ordinary[1:], strict=False)))

    def test_timer_error_stops_before_save_or_is_handled_after_successful_save(self):
        for error_type in (Cancelled, RuntimeError, AutoReconnect, KeyboardInterrupt):
            for during_save in (False, True):
                with self.subTest(error=error_type, during_save=during_save), TemporaryDirectory() as root:
                    clock = _ProgressClock()
                    entered, release = Event(), Event()
                    events = []
                    config = Settings(data_dir=Path(root), person_resolution_enabled=False)
                    failing_label = AUTHOR_SAVE if during_save else AUTHOR_PLAN

                    def report(*event, events=events, failing_label=failing_label, error_type=error_type):
                        events.append(event)
                        if event[0] == failing_label:
                            raise error_type("background failure")

                    def block(entered=entered, release=release):
                        entered.set()
                        if not release.wait(5):
                            raise RuntimeError("test phase was not released")

                    def plan(*args, during_save=during_save, block=block, **kwargs):
                        if not during_save:
                            block()
                        return [], []

                    def save(*args, during_save=during_save, block=block):
                        if during_save:
                            block()

                    stage = DedupStage(*_stores(), config, on_progress=report, check_cancel=lambda: None)
                    with (
                        patch("pauk.pipeline.stages.base.monotonic", clock.monotonic),
                        patch("pauk.pipeline.stages.base._ProgressTimer", clock.timer),
                        patch.object(stage, "_dedup_publications", return_value={}),
                        patch.object(stage, "_dedup_repositories", return_value={}),
                        patch("pauk.pipeline.stages.dedup.plan_person_merges", side_effect=plan),
                        patch("pauk.pipeline.stages.dedup.preserve_person_sources", side_effect=save) as persistence,
                        ThreadPoolExecutor(max_workers=1) as pool,
                    ):
                        future = pool.submit(stage.run)
                        try:
                            self.assertTrue(entered.wait(5))
                            clock.fire_latest()
                            self.assertEqual(events[-1], (failing_label, 2, 3))
                            self.assertFalse(future.done())
                        finally:
                            release.set()
                        if during_save and error_type in (Cancelled, AutoReconnect):
                            self.assertEqual(future.result(timeout=5)["dedup_merged"], 0)
                            self.assertEqual(events[-1], ("Deduplication: authors", 3, 3))
                        else:
                            with self.assertRaisesRegex(error_type, "background failure"):
                                future.result(timeout=5)
                            self.assertNotIn(("Deduplication: authors", 3, 3), events)
                    self.assertEqual(persistence.call_count, int(during_save))
                    self.assertEqual(bool(list(config.audit_dir.rglob("*.jsonl"))), during_save)

    def test_fast_completion_or_failure_never_publishes_pending_state_after_exit(self):
        for fail in (False, True):
            with self.subTest(fail=fail), TemporaryDirectory() as root:
                clock, events = _ProgressClock(), []
                config = Settings(data_dir=Path(root), person_resolution_enabled=False)
                stage = DedupStage(*_stores(), config, on_progress=lambda *event, events=events: events.append(event),
                                   check_cancel=lambda: None)

                def plan(*args, fail=fail, **kwargs):
                    if fail:
                        raise ValueError("planner failed")
                    return [], []

                with (
                    patch("pauk.pipeline.stages.base.monotonic", clock.monotonic),
                    patch("pauk.pipeline.stages.base._ProgressTimer", clock.timer),
                    patch("pauk.pipeline.stages.dedup.plan_person_merges", side_effect=plan),
                ):
                    if fail:
                        with self.assertRaisesRegex(ValueError, "planner failed"):
                            stage.run()
                    else:
                        stage.run()
                    self.assertTrue(clock.timers[0].cancelled and clock.timers[0].joined)
                    clock.fire_latest()
                expected = [("Deduplication: publications", 0, 3)]
                if not fail:
                    expected.append(("Deduplication: authors", 3, 3))
                self.assertEqual(events, expected)

    def test_legacy_dedup_callback_can_cancel_at_a_throttled_checkpoint(self):
        def progress(label, done, total):
            if label == "Deduplication: repositories":
                raise Cancelled("requested")

        stage = DedupStage(*_stores(), on_progress=progress)
        with (
            patch("pauk.pipeline.stages.base.monotonic", return_value=0.0),
            patch.object(stage, "_dedup_publications", return_value={}),
            patch.object(stage, "_dedup_repositories") as next_step,
            patch("pauk.pipeline.stages.base._ProgressTimer") as timer,
            self.assertRaisesRegex(Cancelled, "requested"),
        ):
            stage.run()
        next_step.assert_not_called()
        timer.assert_not_called()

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
                    # Two metadata and two organization admission checks, plus
                    # the explicit boundary before refreshing organizations.
                    self.assertEqual(check.call_count, 5)
                    self.assertEqual(list(prepared.read_models("github_profiles", GitHubProfile)), [])
                    continue
                self.assertEqual(events[0], (f"{PREFETCH} (0s)", 0, 0))
                self.assertEqual(events[-1], (CANDIDATES, 2, 2))
                self.assertEqual(len(events), 2 + bool(duration))
                # Four HTTP admissions and the three existing safe boundaries.
                self.assertEqual(check.call_count, 7)

    def test_single_slow_organization_request_reports_before_response_or_stops_before_admission(self):
        for cancel in (None, "before", Cancelled, RuntimeError):
            with self.subTest(cancel=cancel):
                prepared, raw = _stores()
                _add_links(prepared, "W1", "one", "two")
                client = GitHubClient(1, "")
                clock, events, requests = _ProgressClock(), [], []
                entered, release, candidates_done = Event(), Event(), Event()

                def check_cancel(*, cancel=cancel, candidates_done=candidates_done):
                    if cancel == "before" and candidates_done.is_set():
                        raise Cancelled("before organization requests")

                def respond(method, url, *, clock=clock, requests=requests, entered=entered, release=release, **kwargs):
                    requests.append(url)
                    name = url.rsplit("/", 1)[-1]
                    if "/users/" in url:
                        started = clock.now
                        entered.set()
                        if not release.wait(5):
                            raise RuntimeError("test HTTP response was not released")
                        clock.now = started + 50.0
                        payload = {"login": "org", "type": "Organization", "name": "An organization"}
                    else:
                        payload = {"html_url": URL + name, "name": name, "id": 7 if name == "one" else 8,
                                   "owner": {"login": "org", "type": "Organization"}}
                    response = Mock(status_code=200, url=url, is_redirect=False, headers={})
                    response.json.return_value = payload
                    return response

                def has_readme(owner, name, *, on_result=None, clock=clock, candidates_done=candidates_done):
                    clock.now = 1.1
                    if name == "two":
                        candidates_done.set()
                    return True

                def report(*event, clock=clock, events=events, cancel=cancel):
                    events.append((clock.now, *event))
                    if event[0].startswith("Repositories: loading 1 GitHub organizations") and isinstance(cancel, type):
                        raise cancel("background organization report")

                stage = RepositoriesStage(prepared, raw, check_cancel=check_cancel, on_progress=report)
                with (
                    patch("pauk.pipeline.stages.repositories.GitHubClient", return_value=client),
                    patch("pauk.pipeline.stages.base.monotonic", clock.monotonic),
                    patch("pauk.pipeline.stages.base._ProgressTimer", clock.timer),
                    patch.object(client.session, "request", side_effect=respond),
                    patch.object(client, "has_readme", side_effect=has_readme),
                    ThreadPoolExecutor(max_workers=1) as pool,
                ):
                    future = pool.submit(stage.run)
                    if cancel == "before":
                        with self.assertRaisesRegex(Cancelled, "before organization requests"):
                            future.result(timeout=5)
                        self.assertFalse(entered.is_set())
                    else:
                        try:
                            self.assertTrue(entered.wait(5))
                            self.assertEqual(events[-1][1:], (CANDIDATES, 1, 2))
                            clock.fire_latest()
                            self.assertEqual(events[-1][1:], ("Repositories: loading 1 GitHub organizations (0s)", 0, 0))
                            self.assertAlmostEqual(events[-1][0], 2.1, places=2)
                            self.assertFalse(future.done())
                        finally:
                            release.set()
                        if isinstance(cancel, type):
                            with self.assertRaisesRegex(cancel, "background organization report"):
                                future.result(timeout=5)
                        else:
                            self.assertEqual(future.result(timeout=5)["github_profiles"], 1)
                self.assertEqual(requests, [
                    f"{GitHubClient.API_URL}/repos/org/one", f"{GitHubClient.API_URL}/repos/org/two",
                    *([] if cancel == "before" else [f"{GitHubClient.API_URL}/users/org"]),
                ])
                if cancel:
                    self.assertEqual(list(prepared.read_models("github_profiles", GitHubProfile)), [])
                    self.assertEqual(list(prepared.read_models("repositories", Repository)), [])
                    self.assertNotIn((CANDIDATES, 2, 2), [event[1:] for event in events])
                else:
                    self.assertEqual(events[-1][1:], (CANDIDATES, 2, 2))
                    self.assertAlmostEqual(events[-1][0], 51.1)
                    ordinary = events[:-1]
                    self.assertTrue(all(b[0] - a[0] >= 1.0 for a, b in zip(ordinary, ordinary[1:], strict=False)))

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
                        self.assertEqual(writes.call_count, 4)
                        self.assertEqual(reads.call_count, 6)
                        self.assertEqual(finished.progress["step"], "Deduplication: publications 0/3")
                        self.assertEqual(finished.state, JobState.CANCELLED)


    def test_worker_timer_cancel_is_delivered_at_next_safe_boundary_in_both_job_kinds(self):
        for kind in (JobKind.COLLECT, JobKind.PIPELINE):
            with self.subTest(kind=kind), TemporaryDirectory() as root:
                db = mongomock.MongoClient()["pauk_test"]
                cfg = Settings(data_dir=Path(root), person_resolution_enabled=False)
                job = store.enqueue(db, kind, {"group": "sample", "work_id": "W1"})
                clock, entered, release = _ProgressClock(), Event(), Event()

                def publications(clock=clock):
                    clock.now = 1.1
                    return {}

                def repositories(clock=clock):
                    clock.now = 1.2
                    return {}

                def plan(*args, entered=entered, release=release, **kwargs):
                    entered.set()
                    if not release.wait(5):
                        raise RuntimeError("test planner was not released")
                    return [], []

                with (
                    patch("pauk.sources.llm.check_providers"),
                    patch("pauk.pipeline.runner.Collector.collect", return_value=0),
                    patch("pauk.ingest.normalizer.PublicationNormalizer.run", return_value={}),
                    patch("pauk.pipeline.enrich.ALL_STAGES", (DedupStage,)),
                    patch("pauk.pipeline.stages.base.monotonic", clock.monotonic),
                    patch("pauk.pipeline.stages.base._ProgressTimer", clock.timer),
                    patch.object(DedupStage, "_dedup_publications", side_effect=publications),
                    patch.object(DedupStage, "_dedup_repositories", side_effect=repositories),
                    patch("pauk.pipeline.stages.dedup.plan_person_merges", side_effect=plan),
                    patch("pauk.pipeline.stages.dedup.preserve_person_sources") as persistence,
                    patch.object(worker, "_publish") as publish,
                    ThreadPoolExecutor(max_workers=1) as pool,
                ):
                    future = pool.submit(worker.Worker(cfg, db, "test").run_once)
                    try:
                        self.assertTrue(entered.wait(5))
                        store.request_cancel(db, job.id)
                        clock.fire_latest()
                        record = store.read(db, job.id)
                        self.assertEqual(record.progress["step"], f"{AUTHOR_PLAN} 2/3")
                        self.assertEqual(record.progress["phase"], 0 if kind == JobKind.PIPELINE else None)
                        self.assertFalse(future.done())
                    finally:
                        release.set()
                    self.assertTrue(future.result(timeout=5))
                publish.assert_not_called()
                persistence.assert_not_called()
                self.assertEqual(store.read(db, job.id).state, JobState.CANCELLED)


    def test_final_mongo_progress_error_preserves_saved_results_and_pipeline(self):
        for stage_class in (RepositoriesStage, DedupStage):
            for kind in (JobKind.COLLECT, JobKind.PIPELINE):
                with self.subTest(stage=stage_class.name, kind=kind), TemporaryDirectory() as root:
                    db = mongomock.MongoClient()["pauk_test"]
                    cfg = Settings(data_dir=Path(root), person_resolution_enabled=False)
                    prepared = PreparedStore(db, "sample")
                    client = Mock(spec=GitHubClient)
                    client.get_repository.return_value = {"html_url": URL + "one", "id": 7, "name": "one",
                                                          "owner": {"login": "org"}}
                    client.has_readme.return_value = True
                    if stage_class is RepositoriesStage:
                        _add_links(prepared, "W1", "one", relevant=("one",))
                        final = f"{CANDIDATES} 1/1"
                    else:
                        prepared.write_models("persons", [
                            Person(id=ident, openalex_id=ident, name_raw=name, is_itmo=False,
                                   orcid="0000-0002-1825-0097",
                                   authored=[{"publication_id": work, "position": 1} for work in works])
                            for ident, name, works in [
                                ("A1", "Maria Petrova", ["W1", "W2"]),
                                ("A2", "Maria Sidorova", ["W3"]),
                            ]
                        ])
                        final = "Deduplication: authors 3/3"
                    job = store.enqueue(db, kind, {"group": "sample", "work_id": "W1"})
                    actual_progress = store.progress
                    failed = []

                    def report(db, job_id, step, done=0, total=0, phase=None,
                               actual_progress=actual_progress, final=final, failed=failed):
                        if step == final:
                            failed.append(step)
                            raise AutoReconnect("final report")
                        return actual_progress(db, job_id, step, done, total, phase)

                    clock = _ProgressClock()
                    with (
                        patch("pauk.sources.llm.check_providers"),
                        patch("pauk.pipeline.runner.Collector.collect", return_value=0),
                        patch("pauk.ingest.normalizer.PublicationNormalizer.run", return_value={}),
                        patch("pauk.pipeline.enrich.ALL_STAGES", (stage_class,)),
                        patch("pauk.pipeline.stages.repositories.GitHubClient", return_value=client),
                        patch("pauk.pipeline.stages.base.monotonic", clock.monotonic),
                        patch("pauk.pipeline.stages.base._ProgressTimer", clock.timer),
                        patch.object(store, "progress", side_effect=report),
                        patch.object(worker, "_publish", return_value={"published": 1}) as publish,
                        patch.object(worker, "_rebuild_map", return_value={"map": 1}),
                        patch.object(logging.getLogger("pauk.pipeline.stages.base"), "warning") as warning,
                    ):
                        self.assertTrue(worker.Worker(cfg, db, "test").run_once())
                    self.assertEqual(failed, [final])
                    if stage_class is RepositoriesStage:
                        [repo] = prepared.read_models("repositories", Repository)
                        [row] = prepared.read_models("repo_links", RepoLink)
                        self.assertEqual(repo.publication_ids, ["W1"])
                        self.assertEqual(row.links[0].repository_github_id, 7)
                        result_key = "repositories"
                    else:
                        [person] = prepared.read_models("persons", Person)
                        self.assertEqual(person.merged_ids, ["A2"])
                        self.assertEqual({a.publication_id for a in person.authored}, {"W1", "W2", "W3"})
                        result_key = "dedup_merged"
                    finished = store.read(db, job.id)
                    self.assertEqual(finished.state, JobState.DONE)
                    self.assertEqual(finished.result[result_key], 1)
                    self.assertEqual(publish.call_count, int(kind == JobKind.PIPELINE))
                    if kind == JobKind.PIPELINE:
                        self.assertEqual(finished.result["published"], 1)
                    warning.assert_called_once()

    def test_dedup_business_mongo_error_is_not_suppressed(self):
        with TemporaryDirectory() as root:
            cfg = Settings(data_dir=Path(root), person_resolution_enabled=False)
            events = []
            stage = DedupStage(*_stores(), cfg, on_progress=lambda *event: events.append(event),
                               check_cancel=lambda: None)
            with (
                patch("pauk.pipeline.stages.dedup.preserve_person_sources", side_effect=AutoReconnect("save")),
                self.assertRaisesRegex(AutoReconnect, "save"),
            ):
                stage.run()
            self.assertNotIn(("Deduplication: authors", 3, 3), events)
            self.assertFalse(list(cfg.audit_dir.rglob("*.jsonl")))


class CliProgressTest(unittest.TestCase):
    def test_cli_interrupt_during_close_waits_for_inflight_database_callback(self):
        with TemporaryDirectory() as root:
            cfg = Settings(data_dir=Path(root), person_resolution_enabled=False)
            mongo = mongomock.MongoClient()
            db = mongo[cfg.mongo_db]
            clock = _ProgressClock()
            entered, release, armed, boundary = Event(), Event(), Event(), Event()
            interrupted, retried, exited, mongo_closed = Event(), Event(), Event(), Event()
            interrupt = KeyboardInterrupt("close lock interrupted")
            cli_thread = []
            writes_after_close = []
            original_report = ProgressRecord.__call__
            original_authors = DedupStage._dedup_persons

            class InterruptOnceLock:
                def __init__(self):
                    self.lock = Lock()

                def __enter__(self):
                    if armed.is_set() and get_ident() == cli_thread[0]:
                        if not interrupted.is_set():
                            interrupted.set()
                            raise interrupt
                        retried.set()
                        boundary.set()
                    self.lock.acquire()
                    return self

                def __exit__(self, *args):
                    self.lock.release()

            def report(progress, label, done, total):
                if AUTHOR_SAVE in label:
                    entered.set()
                    if not release.wait(5):
                        raise RuntimeError("test callback not released")
                    writes_after_close.append(mongo_closed.is_set())
                original_report(progress, label, done, total)

            def run_cli():
                cli_thread.append(get_ident())
                try:
                    cli.main(["enrich", "--group", "sample", "dedup"])
                finally:
                    exited.set()
                    boundary.set()

            with (
                patch("pauk.cli.settings", cfg),
                patch("pauk.cli.get_mongo_client", return_value=mongo),
                patch("pauk.cli.check_providers"),
                patch("pauk.cli._interrupt_on_termination"),
                patch("pauk.cli.configure_logging"),
                patch.object(mongo, "close", side_effect=mongo_closed.set),
                patch("pauk.pipeline.stages.base.monotonic", clock.monotonic),
                patch("pauk.pipeline.stages.base._ProgressTimer", clock.timer),
                patch("pauk.pipeline.stages.base.Lock", InterruptOnceLock),
                patch.object(ProgressRecord, "__call__", report),
                ThreadPoolExecutor(max_workers=2) as pool,
            ):
                callback_future = []

                def authors(stage, **kwargs):
                    result = original_authors(stage, **kwargs)
                    callback_future.append(pool.submit(clock.fire_latest))
                    if not entered.wait(5):
                        raise RuntimeError("callback did not enter")
                    armed.set()
                    return result

                with patch.object(DedupStage, "_dedup_persons", authors):
                    future = pool.submit(run_cli)
                    try:
                        self.assertTrue(boundary.wait(5))
                        self.assertTrue(interrupted.is_set())
                        exited_before_release = exited.is_set()
                        before = db[COLLECTION].find_one()
                    finally:
                        release.set()
                    with self.assertRaises(KeyboardInterrupt) as caught:
                        future.result(timeout=5)
                    callback_future[0].result(timeout=5)
                    self.assertIs(caught.exception, interrupt)
            self.assertFalse(exited_before_release)
            self.assertTrue(retried.is_set())
            self.assertIsNone(before["finished_at"])
            self.assertEqual(writes_after_close, [False])
            self.assertTrue(mongo_closed.is_set())
            row = db[COLLECTION].find_one()
            self.assertEqual(row["label"], AUTHOR_SAVE)
            self.assertEqual(row["outcome"], "failed")

    def test_cli_final_record_mongo_failure_preserves_success_or_original_exception(self):
        for failure in (None, ValueError("business operation failed")):
            with self.subTest(failure=failure), TemporaryDirectory() as root:
                cfg = Settings(data_dir=Path(root), person_resolution_enabled=False)
                mongo = mongomock.MongoClient()
                rows = mongo[cfg.mongo_db][COLLECTION]
                update = rows.update_one
                attempts = []

                def write(*args, update=update, attempts=attempts, **kwargs):
                    if args[1]["$set"].get("finished_at") is not None:
                        attempts.append(True)
                        raise AutoReconnect("terminal record unavailable")
                    return update(*args, **kwargs)

                def enrich(*args, on_stage, failure=failure, **kwargs):
                    on_stage("dedup", 0, 1)
                    on_stage("Deduplication: authors 3/3", 0, 1)
                    if failure is not None:
                        raise failure
                    return {"dedup_merged": 1}

                with (
                    patch("pauk.cli.settings", cfg),
                    patch("pauk.cli.get_mongo_client", return_value=mongo),
                    patch("pauk.cli.check_providers"),
                    patch("pauk.cli._interrupt_on_termination"),
                    patch("pauk.cli.configure_logging"),
                    patch("pauk.pipeline.enrich.Enricher.run", side_effect=enrich),
                    patch.object(rows, "update_one", side_effect=write),
                ):
                    if failure is None:
                        cli.main(["enrich", "--group", "sample", "dedup"])
                    else:
                        with self.assertRaises(ValueError) as caught:
                            cli.main(["enrich", "--group", "sample", "dedup"])
                        self.assertIs(caught.exception, failure)
                self.assertEqual(attempts, [True, True])
                row = rows.find_one()
                self.assertEqual(row["rows_done"], 3)
                self.assertIsNone(row["finished_at"])
                self.assertIsNone(row["outcome"])

    def test_both_headless_cli_commands_publish_to_the_watcher(self):
        for command in ("run", "enrich"):
            with self.subTest(command=command), TemporaryDirectory() as root:
                cfg = Settings(data_dir=Path(root), person_resolution_enabled=False)
                mongo = mongomock.MongoClient()
                db = mongo[cfg.mongo_db]
                clock, entered, release = _ProgressClock(), Event(), Event()

                def plan(*args, entered=entered, release=release, **kwargs):
                    entered.set()
                    if not release.wait(5):
                        raise RuntimeError("test planner was not released")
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
                    patch("pauk.pipeline.stages.base.monotonic", clock.monotonic),
                    patch("pauk.pipeline.stages.base._ProgressTimer", clock.timer),
                    patch("pauk.pipeline.stages.dedup.plan_person_merges", side_effect=plan) as planner,
                    ThreadPoolExecutor(max_workers=1) as pool,
                ):
                    self.assertFalse(output.isatty())
                    future = pool.submit(cli.main, args)
                    try:
                        self.assertTrue(entered.wait(5))
                        clock.fire_latest()
                        current = db[COLLECTION].find_one({"group": "sample", "finished_at": None}, {
                            "run_id": 1, "stage": 1, "label": 1, "rows_done": 1, "rows_total": 1,
                            "stage_index": 1, "updated_at": 1, "finished_at": 1, "outcome": 1,
                        })
                        self.assertEqual(current["_id"], f"run:{current['run_id']}")
                        self.assertEqual(current["stage"], "dedup")
                        self.assertEqual(current["label"], AUTHOR_PLAN)
                        self.assertEqual(current["stage_index"], 0)
                        self.assertEqual((current["rows_done"], current["rows_total"]), (2, 3))
                        self.assertIsNone(current["finished_at"])
                        self.assertIsNone(current["outcome"])
                        self.assertFalse(future.done())
                    finally:
                        release.set()
                    future.result(timeout=5)
                    # Even a timer callback that was already awakened cannot write after CLI closes.
                    for timer in clock.timers:
                        timer.fire()
                planner.assert_called_once()
                row = db[COLLECTION].find_one()
                self.assertEqual(row["outcome"], "done")
                self.assertIsNotNone(row["finished_at"])
                self.assertEqual((row["rows_done"], row["rows_total"]), (3, 3))
                self.assertEqual(row["command"], "run" if command == "run" else "enrich dedup")

    def test_watcher_keeps_stage_and_independent_runs_when_details_change_or_a_write_fails(self):
        db = mongomock.MongoClient()["pauk_test"]
        rows = db[COLLECTION]
        with (
            patch("pauk.pipeline.progress_record.time_ns", side_effect=[100, 110, 120, 130]),
            ProgressRecord(db, "run", "sample") as first,
        ):
            first_key = {"run_id": first.run_id}
            first("выгрузка из OpenAlex", 0, 0)
            first("разбор выгруженного", 0, 0)
            self.assertEqual(rows.find_one(first_key)["stage"], "разбор выгруженного")
            first("repositories", 0, 1)
            with ProgressRecord(db, "run", "sample") as empty:
                self.assertEqual(rows.find_one(first_key)["stage"], "repositories")
                self.assertIsNone(rows.find_one({"run_id": empty.run_id})["stage"])
            self.assertEqual(rows.find_one({"run_id": empty.run_id})["outcome"], "done")
            started = rows.find_one(first_key)["stage_started_at"]
            with patch.object(first.rows, "update_one", side_effect=AutoReconnect):
                first(f"{PREFETCH} (1s)", 0, 1)
            first(f"{PREFETCH} (2s)", 0, 1)
            row = rows.find_one(first_key)
            self.assertEqual((row["stage"], row["stage_started_at"]), ("repositories", started))
            self.assertEqual(row["label"], f"{PREFETCH} (2s)")
            self.assertIsNone(row["rows_total"])
            with ProgressRecord(db, "enrich dedup", "sample") as second:
                second("dedup", 0, 1)
                first("old attempt 1/1", 0, 1)
                self.assertEqual(rows.find_one({"run_id": second.run_id})["stage"], "dedup")
                self.assertEqual(rows.find_one(first_key)["rows_done"], 1)
            with self.assertRaisesRegex(RuntimeError, "failed"), ProgressRecord(db, "run", "other") as other:
                other("repositories", 0, 1)
                raise RuntimeError("failed")
        self.assertEqual(rows.find_one(first_key)["outcome"], "done")
        self.assertEqual(rows.find_one({"run_id": second.run_id})["outcome"], "done")
        self.assertEqual(rows.find_one({"run_id": other.run_id})["outcome"], "failed")
        self.assertEqual(rows.count_documents({}), 4)

    def test_first_write_recovers_if_initial_result_is_unknown(self):
        for written in (False, True):
            with self.subTest(written=written):
                db = mongomock.MongoClient()["pauk_test"]
                rows = db[COLLECTION]
                progress = ProgressRecord(db, "run", "sample")
                update = rows.update_one

                def lost_reply(*args, update=update, written=written, **kwargs):
                    if written:
                        update(*args, **kwargs)
                    raise AutoReconnect("first update result unknown")

                with patch.object(rows, "update_one", side_effect=lost_reply):
                    progress.__enter__()
                self.assertEqual(rows.count_documents({}), int(written))
                # An initial stage update can also fail without losing its
                # stage identity when the next counted update succeeds.
                with patch.object(rows, "update_one", side_effect=lost_reply):
                    progress("repositories", 0, 1)
                progress("Repositories: processing candidates 1/2", 0, 1)
                row = rows.find_one({"run_id": progress.run_id})
                self.assertEqual(row["stage"], "repositories")
                self.assertEqual((row["rows_done"], row["rows_total"]), (1, 2))
                progress.__exit__(None, None, None)
                self.assertEqual(rows.find_one()["outcome"], "done")
                self.assertEqual(rows.count_documents({}), 1)

    def test_delayed_initial_write_cannot_replace_other_run(self):
        for newer_time in (100, 101):
            with self.subTest(newer_time=newer_time):
                db = mongomock.MongoClient()["pauk_test"]
                rows = db[COLLECTION]
                delayed = ProgressRecord(db, "run", "sample")
                with patch("pauk.pipeline.progress_record.time_ns", side_effect=[100, newer_time]):
                    with patch.object(rows, "update_one", side_effect=AutoReconnect("initial write delayed")):
                        delayed.__enter__()
                    with ProgressRecord(db, "enrich dedup", "sample") as other:
                        other("dedup", 0, 1)
                        delayed("repositories", 0, 1)
                        delayed("Repositories: processing candidates 1/2", 0, 1)
                        self.assertEqual(rows.find_one({"run_id": delayed.run_id})["rows_done"], 1)
                        self.assertEqual(rows.find_one({"run_id": other.run_id})["stage"], "dedup")
                        other(f"{AUTHOR_PLAN} 2/3", 0, 1)
                        self.assertEqual(rows.find_one({"run_id": other.run_id})["label"], AUTHOR_PLAN)
                delayed.__exit__(None, None, None)
                self.assertEqual(rows.count_documents({}), 2)
                self.assertTrue(all(row["outcome"] == "done" for row in rows.find()))

    def test_unknown_first_write_does_not_replace_other_run(self):
        db = mongomock.MongoClient()["pauk_test"]
        rows = db[COLLECTION]
        older = ProgressRecord(db, "run", "sample")
        update = rows.update_one

        def lost_reply(*args, **kwargs):
            update(*args, **kwargs)
            raise AutoReconnect("write reached MongoDB")

        with patch("pauk.pipeline.progress_record.time_ns", side_effect=[100, 101]):
            with patch.object(rows, "update_one", side_effect=lost_reply):
                older.__enter__()
            with ProgressRecord(db, "enrich dedup", "sample") as newer:
                newer("dedup", 0, 1)
                older("repositories", 0, 1)
                older("Repositories: processing candidates 1/2", 0, 1)
                self.assertEqual(rows.find_one({"run_id": newer.run_id})["stage"], "dedup")
                self.assertEqual(rows.find_one({"run_id": older.run_id})["rows_done"], 1)
        older.__exit__(None, None, None)
        self.assertEqual(rows.count_documents({}), 2)
        self.assertTrue(all(row["outcome"] == "done" for row in rows.find()))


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


class ProgressRecordOwnershipTest(unittest.TestCase):
    def test_cli_clock_rollback_creates_two_independent_records(self):
        with TemporaryDirectory() as root:
            cfg = Settings(data_dir=Path(root), person_resolution_enabled=False)
            mongo = mongomock.MongoClient()
            rows = mongo[cfg.mongo_db][COLLECTION]
            runs = []

            def enrich(*args, on_stage, **kwargs):
                runs.append(on_stage.run_id)
                on_stage("dedup", 0, 1)
                on_stage("Deduplication: authors 3/3", 0, 1)
                return {"dedup_merged": 1}

            with (
                patch("pauk.cli.settings", cfg),
                patch("pauk.cli.get_mongo_client", return_value=mongo),
                patch("pauk.cli.check_providers"),
                patch("pauk.cli._interrupt_on_termination"),
                patch("pauk.cli.configure_logging"),
                patch("pauk.pipeline.enrich.Enricher.run", side_effect=enrich),
                patch("pauk.pipeline.progress_record.time_ns", side_effect=[2_000_000_000, 1_000_000_000]),
            ):
                cli.main(["enrich", "--group", "sample", "dedup"])
                cli.main(["enrich", "--group", "sample", "dedup"])
            self.assertEqual(len(set(runs)), 2)
            self.assertEqual({row["run_id"] for row in rows.find()}, set(runs))
            first, second = (rows.find_one({"run_id": run_id}) for run_id in runs)
            self.assertGreater(first["started_at"], second["started_at"])
            self.assertEqual({first["outcome"], second["outcome"]}, {"done"})
            self.assertEqual({first["group"], second["group"]}, {"sample"})

    def _assert_parallel_cli_runs(self, start_ns):
        with TemporaryDirectory() as root:
            cfg = Settings(data_dir=Path(root), person_resolution_enabled=False)
            mongo = mongomock.MongoClient()
            rows = mongo[cfg.mongo_db][COLLECTION]
            long_entered, short_entered, finish_short, long_updated, finish_long = (Event() for _ in range(5))
            short_finished = Event()
            runs = {}

            def enrich(*args, on_stage, **kwargs):
                if on_stage.command == "enrich dedup":
                    runs["long"] = on_stage.run_id
                    on_stage("dedup", 0, 1)
                    on_stage("Deduplication: authors 1/3", 0, 1)
                    long_entered.set()
                    if not short_finished.wait(5):
                        raise RuntimeError("test short run did not complete")
                    on_stage("Deduplication: authors 2/3", 0, 1)
                    long_updated.set()
                    if not finish_long.wait(5):
                        raise RuntimeError("test long run was not released")
                    on_stage("Deduplication: authors 3/3", 0, 1)
                else:
                    runs["short"] = on_stage.run_id
                    on_stage("repositories", 0, 1)
                    on_stage(f"{CANDIDATES} 1/1", 0, 1)
                    short_entered.set()
                    if not finish_short.wait(5):
                        raise RuntimeError("test short run was not released")
                return {}

            with (
                patch("pauk.cli.settings", cfg),
                patch("pauk.cli.get_mongo_client", return_value=mongo),
                patch("pauk.cli.check_providers"),
                patch("pauk.cli._interrupt_on_termination"),
                patch("pauk.cli.configure_logging"),
                patch("pauk.pipeline.enrich.Enricher.run", side_effect=enrich),
                patch("pauk.pipeline.progress_record.time_ns", side_effect=start_ns),
                ThreadPoolExecutor(max_workers=2) as pool,
            ):
                long = pool.submit(cli.main, ["enrich", "--group", "sample", "dedup"])
                try:
                    self.assertTrue(long_entered.wait(5))
                    short = pool.submit(cli.main, ["enrich", "--group", "sample", "repositories"])
                    self.assertTrue(short_entered.wait(5))
                    simultaneous = list(rows.find({"finished_at": None}))
                    finish_short.set()
                    short.result(timeout=5)
                    short_finished.set()
                    self.assertTrue(long_updated.wait(5))
                    after_short = list(rows.find())
                finally:
                    finish_short.set()
                    short_finished.set()
                    finish_long.set()
                long.result(timeout=5)

            active = [row for row in after_short if row["finished_at"] is None]
            self.assertEqual([(row["run_id"], row["rows_done"]) for row in active], [(runs["long"], 2)])
            self.assertEqual({row["run_id"] for row in simultaneous}, set(runs.values()))
            by_run = {row["run_id"]: row for row in after_short}
            self.assertEqual(by_run[runs["short"]]["outcome"], "done")
            self.assertIsNotNone(by_run[runs["short"]]["finished_at"])
            self.assertEqual(by_run[runs["long"]]["group"], "sample")
            self.assertIsNone(by_run[runs["long"]]["outcome"])
            finished = list(rows.find())
            self.assertEqual({row["run_id"] for row in finished}, set(runs.values()))
            self.assertTrue(all(row["outcome"] == "done" for row in finished))

    def test_two_cli_runs_of_one_group_finish_in_reverse_order(self):
        self._assert_parallel_cli_runs([1_000_000_000, 2_000_000_000])

    def test_two_cli_runs_with_equal_start_times_remain_independent(self):
        self._assert_parallel_cli_runs([1_000_000_000, 1_000_000_000])

    def test_legacy_document_is_untouched_and_groups_are_independent(self):
        db = mongomock.MongoClient()["pauk_test"]
        rows = db[COLLECTION]
        legacy = {"_id": "sample", "command": "run", "stage": "legacy", "rows_done": 7,
                  "rows_total": 9, "finished_at": None, "outcome": None}
        rows.insert_one(legacy.copy())
        with ProgressRecord(db, "enrich dedup", "sample") as first:
            first("dedup", 0, 1)
            with ProgressRecord(db, "enrich repositories", "other") as other:
                other("repositories", 0, 1)
                first("authors 2/3", 0, 1)
                other(f"{CANDIDATES} 1/1", 0, 1)
        self.assertEqual(rows.find_one({"_id": "sample"}), legacy)
        self.assertEqual(rows.count_documents({}), 3)
        self.assertEqual(rows.find_one({"run_id": first.run_id})["group"], "sample")
        self.assertEqual(rows.find_one({"run_id": other.run_id})["group"], "other")

    def test_entry_and_exit_without_stage_publish_one_document(self):
        rows = mongomock.MongoClient()["pauk_test"][COLLECTION]
        progress = ProgressRecord(rows.database, "run", "sample")
        with progress:
            row = rows.find_one({"run_id": progress.run_id})
            self.assertIsNotNone(row)
            self.assertIsNone(row["stage"])
            self.assertIsNone(row["finished_at"])
        row = rows.find_one({"run_id": progress.run_id})
        self.assertEqual(row["outcome"], "done")
        self.assertIsNotNone(row["finished_at"])
        self.assertEqual(rows.count_documents({}), 1)

    def test_late_callback_and_repeat_finalization_do_not_change_finished_document(self):
        db = mongomock.MongoClient()["pauk_test"]
        rows = db[COLLECTION]
        with ProgressRecord(db, "enrich dedup", "sample") as progress:
            progress("dedup", 0, 1)
            progress("authors 3/3", 0, 1)
        terminal = rows.find_one({"run_id": progress.run_id})
        progress("authors stale 1/3", 0, 1)
        self.assertEqual(rows.find_one({"run_id": progress.run_id}), terminal)
        progress.__exit__(RuntimeError, RuntimeError("late exception"), None)
        self.assertEqual(rows.find_one({"run_id": progress.run_id}), terminal)
        # Even an already captured database update must match only an unfinished run.
        progress._set({"label": "delayed write", "rows_done": 1})
        self.assertEqual(rows.find_one({"run_id": progress.run_id}), terminal)
        self.assertEqual(rows.count_documents({}), 1)

    def test_finalization_serializes_with_inflight_update_of_same_run(self):
        db = mongomock.MongoClient()["pauk_test"]
        rows = db[COLLECTION]
        progress = ProgressRecord(db, "enrich dedup", "sample")
        progress.__enter__()
        progress("dedup", 0, 1)
        entered, release, closing = Event(), Event(), Event()
        actual = rows.update_one

        def write(*args, **kwargs):
            if args[1]["$set"].get("rows_done") == 2 and args[1]["$set"].get("finished_at") is None:
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("test progress write not released")
            return actual(*args, **kwargs)

        def close():
            closing.set()
            progress.__exit__(None, None, None)

        with (
            patch.object(rows, "update_one", side_effect=write),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            updating = pool.submit(progress, "authors 2/3", 0, 1)
            try:
                self.assertTrue(entered.wait(5))
                finishing = pool.submit(close)
                self.assertTrue(closing.wait(5))
                self.assertFalse(finishing.done())
                self.assertIsNone(rows.find_one()["finished_at"])
            finally:
                release.set()
            updating.result(timeout=5)
            finishing.result(timeout=5)
        terminal = rows.find_one({"run_id": progress.run_id})
        self.assertEqual((terminal["rows_done"], terminal["outcome"]), (2, "done"))
        progress("authors stale 1/3", 0, 1)
        self.assertEqual(rows.find_one({"run_id": progress.run_id}), terminal)

    def test_identical_database_update_is_idempotent(self):
        db = mongomock.MongoClient()["pauk_test"]
        rows = db[COLLECTION]
        with ProgressRecord(db, "enrich dedup", "sample") as progress:
            progress("dedup", 0, 1)
            fields = {"label": "authors", "rows_done": 2, "rows_total": 3}
            progress._set(fields)
            snapshot = rows.find_one({"run_id": progress.run_id})
            progress._set(fields)
            self.assertEqual(rows.find_one({"run_id": progress.run_id}), snapshot)
            self.assertEqual(rows.count_documents({}), 1)

    def test_terminal_write_lost_reply_is_idempotent(self):
        db = mongomock.MongoClient()["pauk_test"]
        rows = db[COLLECTION]
        progress = ProgressRecord(db, "run", "sample")
        actual = rows.update_one
        terminal_snapshots = []

        def write(*args, **kwargs):
            if args[1]["$set"].get("finished_at") is not None:
                terminal_snapshots.append((kwargs["upsert"], args[1]["$set"].copy()))
                if len(terminal_snapshots) == 1:
                    actual(*args, **kwargs)
                    raise AutoReconnect("terminal result unknown")
            return actual(*args, **kwargs)

        with patch.object(rows, "update_one", side_effect=write), progress:
            progress("repositories", 0, 1)
            progress(f"{CANDIDATES} 1/1", 0, 1)
        self.assertEqual([upsert for upsert, _ in terminal_snapshots], [True, True, False])
        self.assertTrue(all(fields == terminal_snapshots[0][1] for _, fields in terminal_snapshots))
        terminal = rows.find_one({"run_id": progress.run_id})
        self.assertEqual(terminal["outcome"], "done")
        progress.__exit__(RuntimeError, RuntimeError("wrong later result"), None)
        self.assertEqual(rows.find_one({"run_id": progress.run_id}), terminal)
        self.assertEqual(rows.count_documents({}), 1)

    def test_failed_terminal_writes_remain_unconfirmed_and_retry_original_result(self):
        db = mongomock.MongoClient()["pauk_test"]
        rows = db[COLLECTION]
        progress = ProgressRecord(db, "run", "sample")
        actual = rows.update_one
        terminal = []

        def write(*args, **kwargs):
            if args[1]["$set"].get("finished_at") is not None:
                terminal.append(args[1]["$set"].copy())
                raise AutoReconnect("terminal unavailable")
            return actual(*args, **kwargs)

        with patch.object(rows, "update_one", side_effect=write), progress:
            progress("repositories", 0, 1)
        self.assertEqual(len(terminal), 2)
        self.assertEqual(terminal[0], terminal[1])
        row = rows.find_one({"run_id": progress.run_id})
        self.assertIsNone(row["finished_at"])
        self.assertIsNone(row["outcome"])
        progress("late intermediate 9/9", 0, 1)
        self.assertEqual(rows.find_one({"run_id": progress.run_id}), row)
        progress.__exit__(ValueError, ValueError("late error"), None)
        row = rows.find_one({"run_id": progress.run_id})
        self.assertEqual(row["outcome"], "done")
        self.assertIsNotNone(row["finished_at"])

    def test_conditional_upsert_race_recovers_only_own_unfinished_document(self):
        db = mongomock.MongoClient()["pauk_test"]
        rows = db[COLLECTION]
        progress = ProgressRecord(db, "enrich dedup", "sample")
        actual = rows.update_one
        calls = []

        def insert_race(*args, **kwargs):
            calls.append(kwargs["upsert"])
            if len(calls) == 1:
                actual(*args, **kwargs)
                raise DuplicateKeyError("initial insert raced")
            return actual(*args, **kwargs)

        with patch.object(rows, "update_one", side_effect=insert_race), progress:
            self.assertEqual(calls, [True, False])
            self.assertEqual(rows.find_one()["run_id"], progress.run_id)
            progress("dedup", 0, 1)
        self.assertEqual(rows.count_documents({}), 1)
        self.assertEqual(rows.find_one()["outcome"], "done")

    def test_documented_queries_read_all_active_and_correct_completed_runs(self):
        mongo = mongomock.MongoClient()
        cfg = Settings(mongo_db="local_progress_test")
        db = mongo[cfg.mongo_db]
        rows = db[COLLECTION]
        legacy = {"_id": "sample", "stage": "legacy", "finished_at": None, "outcome": None}
        rows.insert_one(legacy.copy())
        with patch("pauk.pipeline.progress_record.datetime", wraps=datetime) as time:
            time.now.return_value = datetime(2026, 1, 1, tzinfo=UTC)
            with ProgressRecord(db, "run", "sample") as earlier:
                earlier("dedup", 0, 1)
            time.now.return_value = datetime(2026, 1, 2, tzinfo=UTC)
            with ProgressRecord(db, "run", "sample") as latest:
                latest("dedup", 0, 1)
            time.now.return_value = datetime(2026, 1, 3, tzinfo=UTC)
            with ProgressRecord(db, "run", "other") as other_done:
                other_done("dedup", 0, 1)

        documentation = (Path(__file__).resolve().parents[2] / "docs/architecture/cli.md").read_text(encoding="utf-8")
        section = documentation.split("### Observe progress without a terminal", 1)[1].split("## ", 1)[0]
        commands = [shlex.split(line) for line in section.splitlines() if line.startswith("uv run python -c ")]
        self.assertEqual(len(commands), 4)

        def execute(index, arg):
            command = commands[index]
            self.assertEqual(command[:4], ["uv", "run", "python", "-c"])
            self.assertEqual(len(command), 6)
            with (
                patch("pauk.settings.settings", cfg),
                patch("pauk.storage.get_mongo_client", return_value=mongo) as connect,
                patch("sys.argv", ["-c", arg]),
                patch("pprint.pprint") as output,
            ):
                exec(compile(command[4], "docs/architecture/cli.md", "exec"), {})
                connect.assert_called_once_with(cfg)
                output.assert_called_once()
                return output.call_args.args[0]

        with (
            ProgressRecord(db, "enrich dedup", "sample") as active1,
            ProgressRecord(db, "enrich repositories", "sample") as active2,
            ProgressRecord(db, "enrich dedup", "other") as other_active,
        ):
            active1("dedup", 0, 1)
            active1("authors 2/3", 0, 1)
            active2("repositories", 0, 1)
            other_active("dedup", 0, 1)
            active = execute(0, "sample")
            self.assertEqual({row["run_id"] for row in active}, {active1.run_id, active2.run_id})
            self.assertTrue(all(row["finished_at"] is None and row["outcome"] is None for row in active))
            completed = execute(1, "sample")
            self.assertEqual(completed["run_id"], latest.run_id)
            self.assertEqual(completed["outcome"], "done")
            self.assertIsNotNone(completed["finished_at"])
            by_run = execute(2, active1.run_id)
            self.assertEqual(by_run["_id"], f"run:{active1.run_id}")
            self.assertEqual(by_run["rows_done"], 2)
            self.assertIsNone(by_run["outcome"])
            self.assertEqual(execute(3, "sample"), legacy)

    def test_cli_progress_storage_unavailable_does_not_fail_cli(self):
        with TemporaryDirectory() as root:
            cfg = Settings(data_dir=Path(root), person_resolution_enabled=False)
            mongo = mongomock.MongoClient()
            rows = mongo[cfg.mongo_db][COLLECTION]
            calls = []

            def enrich(*args, on_stage, **kwargs):
                calls.append(True)
                on_stage("dedup", 0, 1)
                on_stage("authors 3/3", 0, 1)
                return {"dedup_merged": 1}

            with (
                patch("pauk.cli.settings", cfg),
                patch("pauk.cli.get_mongo_client", return_value=mongo),
                patch("pauk.cli.check_providers"),
                patch("pauk.cli._interrupt_on_termination"),
                patch("pauk.cli.configure_logging"),
                patch("pauk.pipeline.enrich.Enricher.run", side_effect=enrich),
                patch.object(rows, "update_one", side_effect=AutoReconnect("progress unavailable")),
            ):
                cli.main(["enrich", "--group", "sample", "dedup"])
            self.assertEqual(calls, [True])
            self.assertEqual(rows.count_documents({}), 0)
