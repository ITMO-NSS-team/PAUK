import unittest
from unittest.mock import patch

import mongomock

from pauk.models import ClassificationStatus, CodeLink, GitHubProfile, RepoLink, Repository
from pauk.models.processing import ProcessingState, ProcessingStatus
from pauk.pipeline.stages.base import PreparedSelection
from pauk.pipeline.stages.repositories import RepositoriesStage
from pauk.sources.base import HttpRequestError
from pauk.storage import PreparedStore, RawStore
from tests.unit.stage_case import StageTestCase


class RepositoryEnrichmentTest(StageTestCase):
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
    def test_cited_tool_keeps_its_url_without_an_implementation_edge(self, github_client):
        repos = self.run_stage(github_client, [self.link("W1", False)])
        self.assertEqual(repos[self.REPO_ID].publication_ids, [])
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
        github_client.return_value.has_readme.side_effect = RuntimeError("502")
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
        github_client.return_value.get_repository.side_effect = RuntimeError("404")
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
