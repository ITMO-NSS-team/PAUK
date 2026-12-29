import unittest
from unittest.mock import patch

import mongomock

from pauk.models import Publication, RepoLink, Repository
from pauk.models.repository import CodeLink
from pauk.pipeline.stages.repositories import RepositoriesStage
from pauk.storage import PreparedStore, RawStore


class AutoManualDepartmentTest(unittest.TestCase):
    PAYLOAD = {"html_url": "https://github.com/org/repo", "name": "repo", "id": 1,
               "owner": {"login": "org", "type": "Organization"}}
    REPO_ID = "github_org_repo"
    URL = "https://github.com/org/repo"

    def setUp(self):
        db = mongomock.MongoClient()["pauk_test"]
        self.raw = RawStore(db, "sample")
        self.prepared = PreparedStore(db, "sample")

    def _client(self, github_client):
        github_client.return_value.get_repository.return_value = self.PAYLOAD
        github_client.return_value.has_readme.return_value = True
        github_client.return_value.contributors.return_value = []
        github_client.return_value.commits.return_value = []
        github_client.return_value.get_user.return_value = {}

    def _link(self, publication, is_relevant):
        return RepoLink(publication_id=publication,
                        links=[CodeLink(url=self.URL, is_relevant=is_relevant)])

    def _run(self):
        RepositoriesStage(self.prepared, self.raw).run()
        return {repo.id: repo for repo in self.prepared.read_models("repositories", Repository)}

    def _add_manual_repository_department(self):
        self.prepared.modify_model(
            "repositories", self.REPO_ID, Repository,
            lambda repo: repo.department_ids.append("d_manual"),
            in_group=True,
        )

    def _set_relevant(self, publication, is_relevant):
        def change(row: RepoLink) -> None:
            for link in row.links:
                link.is_relevant = is_relevant
        self.prepared.modify_model("repo_links", publication, RepoLink, change, in_group=True)

    def _seed(self, *relevant):
        self.prepared.write_models("publications", [
            Publication(id="W1", title="t1", department_ids=["dA"]),
            Publication(id="W2", title="t2", department_ids=["dB"]),
        ])
        self.prepared.write_models("repo_links", [
            self._link("W1", "W1" in relevant),
            self._link("W2", "W2" in relevant),
        ])

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_first_run_takes_departments_from_linked_publications(self, github_client):
        self._client(github_client)
        self._seed("W1", "W2")
        repo = self._run()[self.REPO_ID]
        self.assertEqual(repo.auto_department_ids, ["dA", "dB"])
        self.assertEqual(repo.department_ids, ["dA", "dB"])

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_removing_a_link_drops_its_department_and_keeps_manual(self, github_client):
        self._client(github_client)
        self._seed("W1", "W2")
        self._run()

        self._add_manual_repository_department()
        self._set_relevant("W2", False)
        repo = self._run()[self.REPO_ID]

        self.assertEqual(repo.auto_department_ids, ["dA"])
        self.assertEqual(repo.department_ids, ["dA", "d_manual"])

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_removing_the_last_link_drops_all_auto_and_keeps_manual(self, github_client):
        self._client(github_client)
        self._seed("W1", "W2")
        self._run()

        self._add_manual_repository_department()
        self._set_relevant("W1", False)
        self._set_relevant("W2", False)
        repo = self._run()[self.REPO_ID]

        self.assertEqual(repo.auto_department_ids, [])
        self.assertEqual(repo.department_ids, ["d_manual"])


if __name__ == "__main__":
    unittest.main()
