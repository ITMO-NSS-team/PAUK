import re
import unittest
from datetime import UTC, datetime
from unittest.mock import Mock, patch

import mongomock

from pauk.jobs.worker import Cancelled
from pauk.models import ClassificationStatus, CodeLink, GitHubProfile, RepoLink, Repository
from pauk.models.processing import ProcessingState, ProcessingStatus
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

        def authors():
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
            (f"{PREFETCH} (0s)", 0, 1), ("graphql", 25), (f"{PREFETCH} (2s)", 0, 1),
            ("graphql", 25), (f"{PREFETCH} (4s)", 0, 1),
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
        return [event for event in self.events if event[1] == event[2]]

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
