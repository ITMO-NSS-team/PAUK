import unittest
from unittest.mock import Mock, patch

import mongomock

from pauk.models import CodeLink, GitHubProfile, RepoLink, Repository
from pauk.models.processing import ProcessingStatus
from pauk.pipeline.stages.base import PreparedSelection
from pauk.pipeline.stages.repo_people import RepoPeopleStage, _is_person
from pauk.pipeline.stages.repositories import RepositoriesStage
from pauk.sources.base import HttpRequestError
from pauk.storage import PreparedStore, RawStore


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

    def test_owner_and_contributors_become_candidates(self):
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
    def test_repository_metadata_does_not_trigger_contributor_collection(self, client):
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
