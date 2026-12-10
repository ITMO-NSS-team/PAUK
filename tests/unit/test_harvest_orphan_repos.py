import unittest

import mongomock

from pauk.models import CodeLink, RepoLink, Repository
from pauk.storage import PreparedStore
from scripts.harvest_orphan_repos import reachable_ids


class ReachableRepositoriesTest(unittest.TestCase):
    def test_uses_the_citations_github_id_across_groups(self):
        db = mongomock.MongoClient().pauk
        cited = "https://github.com/lab/tool"
        PreparedStore(db, "first").write_models("repositories", [
            Repository(id="github_lab_tool", name="moved", url="https://github.com/lab/moved",
                       github_id=1, cited_urls=[cited]),
            Repository(id="github-id:2", name="tool", url=cited, github_id=2),
        ])
        PreparedStore(db, "second").write_models("repo_links", [
            RepoLink(publication_id="W1", links=[CodeLink(url=cited, repository_github_id=2)]),
        ])

        self.assertEqual(reachable_ids(db), {"github-id:2"})
