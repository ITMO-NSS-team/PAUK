import re
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic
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
from pauk.pipeline.stages.base import _TrailingProgress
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
AUTHOR_PLAN = "Deduplication: authors: planning merges"
AUTHOR_SAVE = "Deduplication: authors: saving merges"


class _ManualTimer:
    def __init__(self, delay, callback, clock):
        self.due = clock.now + delay
        self.callback = callback
        self.cancelled = False
        self.joined = False

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True

    def join(self):
        self.joined = True

    def fire(self):
        # Run even after cancellation to model a callback that has already started.
        self.callback()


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


class TrailingProgressTest(unittest.TestCase):
    def test_latest_state_wins_and_cancelled_timer_cannot_publish(self):
        clock = _ProgressClock()
        events = []
        with (
            patch("pauk.pipeline.stages.base.monotonic", clock.monotonic),
            patch("pauk.pipeline.stages.base.Timer", clock.timer),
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
                    patch("pauk.pipeline.stages.base.Timer", clock.timer),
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
        for error_type in (Cancelled, RuntimeError):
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
                        patch("pauk.pipeline.stages.base.Timer", clock.timer),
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
                        if during_save and error_type is Cancelled:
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
                    patch("pauk.pipeline.stages.base.Timer", clock.timer),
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
            patch("pauk.pipeline.stages.base.Timer") as timer,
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
                    check.assert_called_once()
                    self.assertEqual(list(prepared.read_models("github_profiles", GitHubProfile)), [])
                    continue
                self.assertEqual(events[0], (f"{PREFETCH} (0s)", 0, 0))
                self.assertEqual(events[-1], (CANDIDATES, 2, 2))
                self.assertEqual(len(events), 2 + bool(duration))
                self.assertEqual(check.call_count, 3)

    def test_single_slow_organization_request_reports_before_response_or_stops_before_admission(self):
        for cancel in (None, "before", Cancelled, RuntimeError):
            with self.subTest(cancel=cancel):
                prepared, raw = _stores()
                _add_links(prepared, "W1", "one", "two")
                client = GitHubClient(1, "")
                clock, events, requests = _ProgressClock(), [], []
                entered, release = Event(), Event()

                def check_cancel(*, cancel=cancel):
                    if cancel == "before":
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

                def has_readme(owner, name, clock=clock):
                    clock.now = 1.1
                    return True

                def report(*event, clock=clock, events=events, cancel=cancel):
                    events.append((clock.now, *event))
                    if event[0].startswith("Repositories: loading 1 GitHub organizations") and isinstance(cancel, type):
                        raise cancel("background organization report")

                stage = RepositoriesStage(prepared, raw, check_cancel=check_cancel, on_progress=report)
                with (
                    patch("pauk.pipeline.stages.repositories.GitHubClient", return_value=client),
                    patch("pauk.pipeline.stages.base.monotonic", clock.monotonic),
                    patch("pauk.pipeline.stages.base.Timer", clock.timer),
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
                    patch("pauk.pipeline.stages.base.Timer", clock.timer),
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


class CliProgressTest(unittest.TestCase):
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
                    patch("pauk.pipeline.stages.base.Timer", clock.timer),
                    patch("pauk.pipeline.stages.dedup.plan_person_merges", side_effect=plan) as planner,
                    ThreadPoolExecutor(max_workers=1) as pool,
                ):
                    self.assertFalse(output.isatty())
                    future = pool.submit(cli.main, args)
                    try:
                        self.assertTrue(entered.wait(5))
                        clock.fire_latest()
                        current = db[COLLECTION].find_one({"_id": "sample"}, {
                            "stage": 1, "label": 1, "rows_done": 1, "rows_total": 1,
                            "stage_index": 1, "updated_at": 1, "finished_at": 1, "outcome": 1,
                        })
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
                    owner(f"{AUTHOR_PLAN} 2/3", 0, 1)
                    self.assertEqual(rows.find_one()["label"], AUTHOR_PLAN)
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
