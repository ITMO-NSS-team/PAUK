"""Progress reporting from the real repository and group-dedup stages."""

import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import mongomock

from pauk.jobs.worker import Cancelled
from pauk.models import CodeLink, GitHubProfile, RepoLink, Repository
from pauk.models.processing import ProcessingState, ProcessingStatus
from pauk.pipeline.stages.dedup import DedupStage
from pauk.pipeline.stages.repositories import RepositoriesStage
from pauk.settings import Settings
from pauk.sources.base import HttpRequestError
from pauk.sources.github import GitHubClient
from pauk.storage import PreparedStore, RawStore


class ActualStagesProgressTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = mongomock.MongoClient()["pauk_test"]
        self.prepared = PreparedStore(self.db, "sample")
        self.raw = RawStore(self.db, "sample")
        self.config = Settings(data_dir=Path(self.tmp.name), person_resolution_enabled=False)
        self.prepared.write_models("repo_links", [RepoLink(publication_id="W1", links=[
            CodeLink(url="https://github.com/org/one"), CodeLink(url="https://github.com/org/two"),
        ])])

    def run_real_stage(self, stage_class, callback):
        stage = stage_class(self.prepared, self.raw, self.config, on_progress=callback)
        stage.REPORT_SECONDS = 0
        with (patch("sys.stderr.isatty", return_value=False),
              patch("pauk.pipeline.stages.repositories.GitHubClient") as client):
            client.return_value.get_repository.side_effect = lambda owner, name: {
                "html_url": f"https://github.com/{owner}/{name}", "name": name,
                "id": {"one": 1, "two": 2}[name],
                "owner": {"login": owner, "type": "User"},
            }
            client.return_value.has_readme.return_value = True
            client.return_value.contributors.return_value = []
            client.return_value.commits.return_value = []
            return stage.run()

    def test_repositories_reports_each_repository(self):
        received = []
        self.run_real_stage(RepositoriesStage, lambda *args: received.append(args))
        label = RepositoriesStage.progress_label
        self.assertEqual(received, [(label, 1, 2), (label, 2, 2), (label, 2, 2)])

    def test_one_plan_drives_graphql_prefetch_progress_and_organization_batch(self):
        self.prepared.upsert_models("repo_links", [
            RepoLink(publication_id="W2", links=[CodeLink(url="https://github.com/org/one")]),
        ])
        config = Settings(data_dir=Path(self.tmp.name), github_token="test-token")
        progress = []
        stage = RepositoriesStage(self.prepared, self.raw, config, on_progress=lambda *args: progress.append(args))
        responses = []

        def repository(name, github_id):
            return {
                "fullDatabaseId": github_id, "url": f"https://github.com/org/{name}", "name": name,
                "stargazerCount": 0, "forkCount": 0, "isArchived": False, "isFork": False,
                "repositoryTopics": {"nodes": []}, "readme0": {"id": "blob"},
                "owner": {"__typename": "Organization", "login": "org", "url": "https://github.com/org"},
            }

        def respond(method, url, *, json, **kwargs):
            self.assertEqual((method, url), ("POST", GitHubClient.GRAPHQL_URL))
            query = json["query"]
            responses.append(query)
            if "repositoryOwner(" in query:
                return {"data": {"item0": {
                    "__typename": "Organization", "login": "org", "url": "https://github.com/org",
                    "name": "Test organization",
                }}}
            return {"data": {"item0": repository("one", 1), "item1": repository("two", 2)}}

        with patch.object(GitHubClient, "request_json", side_effect=respond):
            result = stage.run()

        self.assertEqual(result["repositories"], 2)
        self.assertEqual(progress[-1][1:], (2, 2))
        repo_query, org_query = responses
        self.assertEqual(repo_query.count("repository(owner:"), 2)
        self.assertIn('name: "one"', repo_query)
        self.assertIn('name: "two"', repo_query)
        self.assertEqual(org_query.count("repositoryOwner("), 1)
        profile, = self.prepared.read_models("github_profiles", GitHubProfile)
        self.assertTrue(profile.profile_fetched)
        self.assertEqual(profile.name, "Test organization")

    def test_alias_verification_uses_prefetched_metadata_without_readme_lookup(self):
        current_url = "https://github.com/new/repo"
        state = ProcessingState(status=ProcessingStatus.COMPLETED, attempts=4)
        self.prepared.write_models("repositories", [
            Repository(id="github_new_repo", name="repo", url=current_url, owner_login="new", github_id=7,
                       merged_ids=["github_old_repo"], description="Saved description", has_readme=True,
                       processing={"repositories": state}),
        ])
        self.prepared.write_models("repo_links", [
            RepoLink(publication_id="W1", links=[CodeLink(url="https://github.com/old/repo", is_relevant=True)]),
        ])
        progress = Mock()
        config = Settings(data_dir=Path(self.tmp.name), github_token="test-token")
        payload = {"data": {"item0": {
            "fullDatabaseId": 7, "url": current_url, "name": "repo",
            "stargazerCount": 0, "forkCount": 0, "isArchived": False, "isFork": False,
            "repositoryTopics": {"nodes": []},
            "owner": {"__typename": "User", "login": "new", "url": "https://github.com/new"},
        }}}
        with patch.object(GitHubClient, "request_json", return_value=payload) as request:
            result = RepositoriesStage(self.prepared, self.raw, config, on_progress=progress).run()

        request.assert_called_once()
        self.assertEqual(request.call_args.args, ("POST", GitHubClient.GRAPHQL_URL))
        self.assertIn('repository(owner: "old", name: "repo")', request.call_args.kwargs["json"]["query"])
        self.assertEqual(result["repositories"], 1)
        self.assertEqual(progress.call_args.args[1:], (1, 1))
        saved, = self.prepared.read_models("repositories", Repository)
        self.assertEqual(saved.description, "Saved description")
        self.assertTrue(saved.has_readme)
        self.assertEqual(saved.processing["repositories"], state)
        self.assertEqual(saved.publication_ids, ["W1"])

    def test_force_fallback_is_not_prefetched_or_counted_until_the_alias_fails(self):
        current_url = "https://github.com/new/repo"
        self.prepared.write_models("repositories", [
            Repository(id="github_new_repo", name="repo", url=current_url, owner_login="new", github_id=7,
                       merged_ids=["github_old_repo"], publication_ids=["W0"],
                       processing={"repositories": ProcessingState(status=ProcessingStatus.COMPLETED)}),
        ])
        self.prepared.write_models("repo_links", [
            RepoLink(publication_id="W1", links=[CodeLink(url="https://github.com/old/repo", is_relevant=True)]),
        ])
        old_api = f"{GitHubClient.API_URL}/repos/old/repo"
        current_api = f"{GitHubClient.API_URL}/repos/new/repo"
        progress = Mock()
        config = Settings(data_dir=Path(self.tmp.name), github_token="test-token")
        responses = [
            {"data": {"item0": None}, "errors": [{"type": "NOT_FOUND", "path": ["item0"]}]},
            HttpRequestError("GET", old_api, status_code=404),
            {"id": 7, "name": "repo", "html_url": current_url, "description": "Refreshed",
             "owner": {"login": "new", "type": "User"}},
            {},
        ]
        stage = RepositoriesStage(self.prepared, self.raw, config, force=True, on_progress=progress)
        stage.REPORT_SECONDS = 0
        with patch.object(GitHubClient, "request_json", side_effect=responses) as request:
            result = stage.run()

        self.assertEqual([call.args for call in request.call_args_list], [
            ("POST", GitHubClient.GRAPHQL_URL), ("GET", old_api), ("GET", current_api), ("GET", current_api + "/readme"),
        ])
        query = request.call_args_list[0].kwargs["json"]["query"]
        self.assertEqual(query.count("repository(owner:"), 1)
        self.assertIn('repository(owner: "old", name: "repo")', query)
        label = RepositoriesStage.progress_label
        self.assertEqual([call.args for call in progress.call_args_list], [
            ("Fetching GitHub metadata (batches)", 1, 1),
            (label, 0, 1), (label, 1, 1), (label, 1, 2), (label, 2, 2), (label, 2, 2),
        ])
        self.assertEqual(result["repositories"], 2)
        saved, = self.prepared.read_models("repositories", Repository)
        self.assertEqual((saved.description, saved.publication_ids), ("Refreshed", ["W0"]))

    def _run_prefetch_batches(self, events, on_batch_report=None):
        self.prepared.write_models("repo_links", [
            RepoLink(publication_id="W1", links=[
                CodeLink(url=f"https://github.com/org/repo{i}") for i in range(52)
            ]),
        ])
        config = Settings(data_dir=Path(self.tmp.name), github_token="test-token")

        def respond(method, url, *, json, **kwargs):
            self.assertEqual((method, url), ("POST", GitHubClient.GRAPHQL_URL))
            names = re.findall(r'repository\(owner: "org", name: "(repo\d+)"\)', json["query"])
            events.append(("request", len(names)))
            return {"data": {f"item{i}": {
                "fullDatabaseId": int(name.removeprefix("repo")) + 1,
                "url": f"https://github.com/org/{name}", "name": name,
                "stargazerCount": 0, "forkCount": 0, "isArchived": False, "isFork": False,
                "repositoryTopics": {"nodes": []}, "readme0": {"id": "blob"},
                "owner": {"__typename": "User", "login": "org", "url": "https://github.com/org"},
            } for i, name in enumerate(names)}}

        def report(label, done, total):
            events.append((label, done, total))
            if label == "Fetching GitHub metadata (batches)" and on_batch_report:
                on_batch_report()

        stage = RepositoriesStage(self.prepared, self.raw, config, on_progress=report)
        with patch.object(GitHubClient, "request_json", side_effect=respond):
            return stage.run()

    def test_repositories_reports_each_prefetch_batch_before_starting_the_next(self):
        events = []
        result = self._run_prefetch_batches(events)
        batch, enrichment = "Fetching GitHub metadata (batches)", RepositoriesStage.progress_label
        self.assertEqual(events[:7], [
            ("request", 25), (batch, 1, 3), ("request", 25), (batch, 2, 3), ("request", 2),
            (batch, 3, 3), (enrichment, 0, 52),
        ])
        self.assertEqual(events[-1], (enrichment, 52, 52))
        self.assertEqual([event for event in events if event[0] == "request"],
                         [("request", 25), ("request", 25), ("request", 2)])
        self.assertEqual(result["repositories"], 52)
        self.assertEqual(len(list(self.prepared.read_models("repositories", Repository))), 52)

    def test_prefetch_progress_can_cancel_before_the_next_request(self):
        events = []

        def cancel():
            raise Cancelled("stop between batches")

        with self.assertRaisesRegex(Cancelled, "stop between batches"):
            self._run_prefetch_batches(events, on_batch_report=cancel)

        self.assertEqual(events, [("request", 25), ("Fetching GitHub metadata (batches)", 1, 3)])
        self.assertEqual(list(self.prepared.read_models("repositories", Repository)), [])

    def test_dedup_reports_each_actual_step(self):
        received = []
        self.run_real_stage(DedupStage, lambda *args: received.append(args))
        self.assertEqual(received, [("Deduplication: publications", 0, 3),
                                    ("Deduplication: publications", 1, 3),
                                    ("Deduplication: repositories", 1, 3),
                                    ("Deduplication: repositories", 2, 3),
                                    ("Deduplication: authors", 2, 3),
                                    ("Deduplication: authors", 3, 3),
                                    ("Deduplication: authors", 3, 3)])

    def test_repositories_flushes_last_progress_when_updates_are_fast(self):
        received = []
        with patch("pauk.pipeline.stages.base.monotonic", side_effect=[10.0, 10.5, 10.6]):
            stage = RepositoriesStage(self.prepared, self.raw, self.config,
                                      on_progress=lambda *args: received.append(args))
            with patch("pauk.pipeline.stages.repositories.GitHubClient") as client:
                client.return_value.get_repository.side_effect = lambda owner, name: {
                    "html_url": f"https://github.com/{owner}/{name}", "name": name,
                    "owner": {"login": owner, "type": "User"},
                }
                client.return_value.has_readme.return_value = True
                client.return_value.contributors.return_value = []
                client.return_value.commits.return_value = []
                stage.run()
        self.assertEqual(received, [(stage.progress_label, 1, 2), (stage.progress_label, 2, 2)])

    def test_dedup_reports_substeps_before_they_start(self):
        received = []
        stage = DedupStage(self.prepared, self.raw, self.config,
                           on_progress=lambda *args: received.append(args))
        def persons():
            self.assertEqual(received[-1], ("Deduplication: authors", 2, 3))
            return 0, 0, 0
        with (patch.object(stage, "_dedup_publications", return_value={}),
              patch.object(stage, "_dedup_repositories", return_value={}),
              patch.object(stage, "_dedup_persons", side_effect=persons),
              patch("pauk.pipeline.stages.base.monotonic", side_effect=[10.0, 10.01, 10.05, 10.1, 10.15, 10.2])):
            stage.run()
        self.assertEqual(received, [("Deduplication: publications", 0, 3),
                                    ("Deduplication: repositories", 1, 3),
                                    ("Deduplication: authors", 2, 3),
                                    ("Deduplication: authors", 3, 3)])

    def test_callback_exceptions_are_not_swallowed(self):
        for stage_class in (RepositoriesStage, DedupStage):
            for exception in (RuntimeError, Cancelled):
                with (self.subTest(stage=stage_class.name, exception=exception.__name__),
                      self.assertRaisesRegex(exception, "stop")):
                    self.run_real_stage(stage_class, Mock(side_effect=exception("stop")))


if __name__ == "__main__":
    unittest.main()
