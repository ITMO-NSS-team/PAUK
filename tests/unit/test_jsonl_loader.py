import json
import unittest
from concurrent.futures import CancelledError
from unittest import mock

import mongomock

from pauk.graph import load
from pauk.graph.jsonl_loader import extract_repo_links, load_prepared_rows, normalize_repo_url
from pauk.graph.load import ENTITY_FILES
from pauk.graph.mutations import merge_nodes
from pauk.graph.unmerge import split_person
from pauk.models import (
    CodeLink,
    Contribution,
    GitHubMatchResult,
    Person,
    Publication,
    RepoLink,
    Repository,
)
from pauk.models.processing import ProcessingState, ProcessingStatus
from pauk.pipeline.github_matches import apply_matches, retract_matches, withdraw_matches
from pauk.settings import Settings
from pauk.storage import PreparedStore
from pauk.urls import deduplicate_repo_urls, repository_citation
from tests.bench.mocks import RecordingNeo4jClient
from tests.unit.test_admin_nodes import FakePanelGraph


class RepositoryNamePreflightTest(unittest.TestCase):
    def test_publish_entry_point_validates_before_schema_or_entity_writes(self):
        db = mongomock.MongoClient().db
        db.repositories.insert_one({"_id": "R1", "id": "R1", "groups": ["test"],
                                    "url": "https://github.com/org/repo"})
        client = mock.Mock()
        with (mock.patch.object(load, "audited_client", return_value=client),
              mock.patch.object(load, "create_constraints") as constraints,
              self.assertRaisesRegex(ValueError, "R1.*Repository.name")):
            load._load_locked(Settings(), db, "test")
        constraints.assert_not_called()
        self.assertEqual(client.mock_calls, [mock.call.close()])

    def test_invalid_repository_name_fails_before_any_graph_call(self):
        for name_fields in ({}, {"name": None}, {"name": ""}, {"name": " \t\n"}, {"name": 42}):
            with self.subTest(name_fields=name_fields):
                client = mock.Mock(wraps=RecordingNeo4jClient())
                rows = {
                    "organizations.jsonl": [{"id": "O1", "name_en": "University"}],
                    "publications.jsonl": [{"id": "W1", "title": "Paper"}],
                    "repositories.jsonl": [
                        {"id": "R1", "name": "valid", "url": "https://github.com/org/valid"},
                        {"id": "R2", "url": "https://github.com/org/repo", **name_fields},
                    ],
                }
                with self.assertRaisesRegex(ValueError, "R2.*Repository.name"):
                    load_prepared_rows(client, rows)
                self.assertEqual(client.mock_calls, [])

    def test_repository_name_is_published_verbatim_and_optional_values_are_allowed(self):
        client = RecordingNeo4jClient()
        load_prepared_rows(client, {"repositories.jsonl": [{
            "id": "R1", "name": "Mixed_Case.repo", "url": "https://github.com/org/repo",
            "description": None, "stars_num": 0, "has_readme": False,
        }]})
        self.assertEqual(client.nodes["Repository"]["R1"]["name"], "Mixed_Case.repo")
        self.assertEqual(client.nodes["Repository"]["R1"]["stars_num"], 0)
        self.assertIs(client.nodes["Repository"]["R1"]["has_readme"], False)

    def test_invalid_repository_url_fails_before_schema_or_entity_writes(self):
        for value in (None, "", " \t", 42, False):
            with self.subTest(value=value):
                db = mongomock.MongoClient().db
                db.repositories.insert_one({"_id": "R1", "id": "R1", "groups": ["test"],
                                            "name": "Named", "url": value})
                client = mock.Mock()
                with (mock.patch.object(load, "audited_client", return_value=client),
                      mock.patch.object(load, "create_constraints") as constraints,
                      self.assertRaisesRegex(ValueError, "R1.*Repository.url")):
                    load._load_locked(Settings(), db, "test")
                constraints.assert_not_called()
                self.assertEqual(client.mock_calls, [mock.call.close()])

    def test_failed_repository_rows_remain_excluded_without_name_validation(self):
        client = RecordingNeo4jClient()
        load_prepared_rows(client, {"repositories.jsonl": [{
            "id": "R1", "url": "https://github.com/org/repo",
            "_processing": {"repositories": {"status": "failed"}},
        }]})
        self.assertNotIn("R1", client.nodes.get("Repository", {}))


class NormalizeRepoUrlTest(unittest.TestCase):
    def test_case_and_cosmetic_suffixes_are_ignored(self):
        canonical = normalize_repo_url("https://github.com/Org/Repo")
        for variant in (
            "https://github.com/org/repo",
            "https://github.com/Org/Repo/",
            "https://github.com/Org/Repo.git",
            "https://www.github.com/Org/Repo",
            "https://www.github.com/Org/Repo.GIT",
            "http://github.com/Org/Repo",
            "HTTP://WWW.GITHUB.COM/Org/Repo.git/",
        ):
            self.assertEqual(normalize_repo_url(variant), canonical)

    def test_deduplication_preserves_the_first_spelling(self):
        urls = ["http://github.com/Org/Repo", "https://github.com/org/repo.git/"]
        self.assertEqual(deduplicate_repo_urls(urls), urls[:1])

    def test_non_http_schemes_are_not_rewritten(self):
        self.assertEqual(normalize_repo_url("ssh://github.com/org/repo"), "ssh://github.com/org/repo")


class RepositoryMovePublicationTest(unittest.TestCase):
    URL = "https://github.com/org/"

    def setUp(self):
        self.db = mongomock.MongoClient().pauk
        self.prepared = PreparedStore(self.db, "first")
        self.graph = RecordingNeo4jClient()
        self.graph.upsert_nodes_batch("Repository", [
            (key, {"url": self.URL + name, "github_id": github_id})
            for key, name, github_id in (("A", "a", 1), ("B", "b", 2), ("C", "c", 3))
        ])
        self.repository_batches = []
        write = self.graph.upsert_nodes_batch

        def check_destination(labels, nodes):
            if labels == "Repository":
                occupied = {row["url"]: key for key, row in self.graph.nodes["Repository"].items()}
                for key, row in nodes:
                    self.assertIn(occupied.get(row["url"]), (None, key), row["url"])
                self.repository_batches.append([key for key, _ in nodes])
            write(labels, nodes)

        self.graph.upsert_nodes_batch = check_destination

    def repository(self, key, name, github_id):
        return Repository(id=key, name=name, url=self.URL + name, github_id=github_id,
                          processing={"repositories": ProcessingState(status=ProcessingStatus.COMPLETED)})

    def publish(self, report=None):
        with (mock.patch.object(load, "audited_client", return_value=self.graph),
              mock.patch.object(load, "create_constraints")):
            load.load_jsonl_group(Settings(), self.db, self.prepared.group, report=report)

    def test_move_chain_is_loaded_across_groups_before_inserting_its_new_occupant(self):
        self.prepared.upsert_models("repositories", [self.repository("A", "b", 1), self.repository("D", "a", 4)])
        PreparedStore(self.db, "second").upsert_models("repositories", [self.repository("B", "c", 2)])
        PreparedStore(self.db, "third").upsert_models("repositories", [self.repository("C", "d", 3)])

        self.publish()

        self.assertEqual(self.repository_batches, [["C"], ["B"], ["A"], ["D"]])
        self.assertEqual({key: row["url"] for key, row in self.graph.nodes["Repository"].items()}, {
            "A": self.URL + "b", "B": self.URL + "c", "C": self.URL + "d", "D": self.URL + "a",
        })

    def test_a_cycle_leaves_its_addresses_intact_while_unrelated_moves_publish(self):
        self.prepared.upsert_models("repositories", [
            self.repository("A", "b", 1), self.repository("B", "a", 2), self.repository("C", "d", 3),
        ])

        self.publish()

        self.assertEqual(self.repository_batches, [["C"]])
        self.assertEqual({key: row["url"] for key, row in self.graph.nodes["Repository"].items()}, {
            "A": self.URL + "a", "B": self.URL + "b", "C": self.URL + "d",
        })

    def test_move_chain_resumes_after_a_committed_batch(self):
        self.prepared.upsert_models("repositories", [
            self.repository("A", "b", 1), self.repository("B", "c", 2), self.repository("C", "d", 3),
        ])

        def stop_after_first_node(step, done, _total):
            if step == "выкладка узлов" and done == 1:
                raise CancelledError

        with self.assertRaises(CancelledError):
            self.publish(stop_after_first_node)
        self.assertEqual(self.repository_batches, [["C"]])

        self.publish()

        self.assertEqual({key: row["url"] for key, row in self.graph.nodes["Repository"].items()}, {
            "A": self.URL + "b", "B": self.URL + "c", "C": self.URL + "d",
        })


class GitHubWithdrawalPublicationTest(unittest.TestCase):
    def setUp(self):
        self.graph = FakePanelGraph()
        self.graph.add("Person", "A1", github="known-login", email="known@lab.test", homepage="https://lab.test")

    def publish(self, **fields):
        load_prepared_rows(self.graph, {"persons.jsonl": [{"id": "A1", "is_itmo": True, **fields}]})
        return self.graph.nodes["Person", "A1"]

    def test_unknown_values_do_not_erase_graph_data(self):
        for fields in ({}, {"github": None, "email": None}, {"github_match": {"matches": []}}):
            with self.subTest(fields=fields):
                row = self.publish(**fields)
                self.assertEqual(row["github"], "known-login")
                self.assertEqual(row["email"], "known@lab.test")

    def test_only_fields_explicitly_withdrawn_are_cleared(self):
        row = self.publish(github_match={"cleared_fields": ["github"]}, email=None)
        self.assertIsNone(row.get("github"))
        self.assertEqual(row["email"], "known@lab.test")

    def test_a_new_value_takes_precedence_over_an_old_clear_marker(self):
        row = self.publish(github="new-login", github_match={"cleared_fields": ["github"]})
        self.assertEqual(row["github"], "new-login")

    def test_clear_markers_cannot_change_unrelated_fields(self):
        row = self.publish(github_match={"cleared_fields": ["homepage"]})
        self.assertEqual(row["homepage"], "https://lab.test")


class GitHubMatchPublicationTest(unittest.TestCase):
    def setUp(self):
        self.graph = FakePanelGraph()
        self.author = Person(id="A1", is_itmo=True)
        apply_matches(self.author, [GitHubMatchResult(
            login="coder42", email="account@lab.test",
            contributed_to=[Contribution(repository_id="R1", role="contributor")],
        )])
        self.repositories = [{"id": "R1", "name": "tool", "url": "https://github.com/lab/tool"}]

    def rows(self, *extra):
        return {"persons.jsonl": [self.author.model_dump(mode="json", by_alias=True), *extra],
                "repositories.jsonl": self.repositories}

    def withdraw(self):
        retract_matches(self.author)
        apply_matches(self.author, [])

    def test_older_matches_publish_all_logins_before_the_next_match_run(self):
        row = self.author.model_dump(mode="json", by_alias=True)
        row.pop("github_accounts")
        row["github_match"]["matches"].append({"login": "second"})
        load_prepared_rows(self.graph, {"persons.jsonl": [row]})
        self.assertEqual(self.graph.nodes["Person", "A1"]["github_accounts"], ["coder42", "second"])

    def test_withdrawing_one_account_keeps_other_accounts_in_the_graph(self):
        apply_matches(self.author, [*retract_matches(self.author), GitHubMatchResult(login="second")])
        load_prepared_rows(self.graph, self.rows())
        withdraw_matches(self.author, {"coder42"})
        load_prepared_rows(self.graph, self.rows())
        self.assertEqual(self.graph.nodes["Person", "A1"]["github_accounts"], ["second"])
        self.assertEqual(self.graph.nodes["Person", "A1"]["github"], "second")

    def test_withdrawing_a_login_from_a_merged_row_removes_only_that_login(self):
        self.author.merged_ids = ["A2"]
        apply_matches(self.author, [*retract_matches(self.author), GitHubMatchResult(login="second")])
        load_prepared_rows(self.graph, self.rows())
        self.graph.nodes["Person", "A1"]["github_accounts"].append("graph-only")
        withdraw_matches(self.author, {"coder42"})

        for _ in range(2):
            load_prepared_rows(self.graph, self.rows())
            self.assertEqual(self.graph.nodes["Person", "A1"]["github_accounts"], ["second", "graph-only"])

    def test_publishing_a_new_primary_reorders_the_list_on_a_merged_row(self):
        self.author.merged_ids = ["A2"]
        second = GitHubMatchResult(login="second")
        previous = retract_matches(self.author)
        apply_matches(self.author, [*previous, second])
        load_prepared_rows(self.graph, self.rows())
        self.graph.nodes["Person", "A1"]["github_accounts"].append("graph-only")

        apply_matches(self.author, [second.model_copy(update={"profile_name_matches": True}),
                                    *retract_matches(self.author)])
        load_prepared_rows(self.graph, self.rows())
        self.assertEqual(self.graph.nodes["Person", "A1"]["github"], "second")
        self.assertEqual(self.graph.nodes["Person", "A1"]["github_accounts"], ["second", "coder42", "graph-only"])

    def test_withdrawal_reaches_a_person_folded_only_on_the_graph(self):
        load_prepared_rows(self.graph, self.rows({"id": "A3", "is_itmo": True, "homepage": "https://lab.test"}))
        merge_nodes(self.graph, "Person", "A1", "A3")
        self.withdraw()

        for _ in range(2):
            load_prepared_rows(self.graph, self.rows())
            self.assertIsNone(self.graph.nodes["Person", "A3"].get("github"))
            self.assertEqual(self.graph.nodes["Person", "A3"].get("github_accounts"), [])
            self.assertIsNone(self.graph.nodes["Person", "A3"].get("email"))
            self.assertEqual(self.graph.nodes["Person", "A3"]["homepage"], "https://lab.test")
            self.assertNotIn(("Person", "CONTRIBUTED_TO", "Repository", "A3", "R1"), self.graph.relationships)
            self.assertNotIn(("Person", "A1"), self.graph.nodes)

    def test_graph_only_survivor_keeps_its_primary_account_after_alias_withdrawal(self):
        load_prepared_rows(self.graph, self.rows({"id": "A3", "is_itmo": True, "github": "graph-only"}))
        merge_nodes(self.graph, "Person", "A1", "A3")
        self.withdraw()
        load_prepared_rows(self.graph, self.rows())
        survivor = self.graph.nodes["Person", "A3"]
        self.assertEqual(survivor["github"], "graph-only")
        self.assertEqual(survivor["github_accounts"], ["graph-only"])

    def test_publishing_reads_independent_sources_of_the_survivor_without_claiming_their_group(self):
        db = mongomock.MongoClient()["pauk_test"]
        source = PreparedStore(db, "source")
        independent = Person(id="A3", is_itmo=True, github="coder42", email="independent@lab.test",
                             contributed_to=[Contribution(repository_id="R1", role="owner")])
        source.write_models("persons", [independent])
        load_prepared_rows(self.graph, self.rows(independent.model_dump(mode="json", by_alias=True)))
        merge_nodes(self.graph, "Person", "A1", "A3")
        self.withdraw()
        PreparedStore(db, "withdrawal").write_models("persons", [self.author])
        before = db.persons.find_one({"id": independent.id})

        with (mock.patch.object(load, "audited_client", return_value=self.graph),
              mock.patch.object(load, "create_constraints")):
            load.load_jsonl_group(Settings(), db, "withdrawal")

        props = self.graph.nodes["Person", "A3"]
        self.assertEqual(props["github"], "coder42")
        self.assertEqual(props["email"], "independent@lab.test")
        self.assertEqual(self.graph.relationships["Person", "CONTRIBUTED_TO", "Repository", "A3", "R1"]["role"], "owner")
        self.assertEqual(db.persons.find_one({"id": independent.id}), before)

    def test_publishing_a_fold_uses_its_independent_primary_first_in_the_list(self):
        db = mongomock.MongoClient()["pauk_test"]
        source = PreparedStore(db, "independent")
        source.write_models("persons", [Person(id="A2", is_itmo=True, github="independent")])
        matched = PreparedStore(db, "matched")
        matched.write_models("persons", [self.author])
        load_prepared_rows(self.graph, self.rows({"id": "A2", "github": "independent", "is_itmo": True}))
        merge_nodes(self.graph, "Person", "A2", "A1")

        with (mock.patch.object(load, "audited_client", return_value=self.graph),
              mock.patch.object(load, "create_constraints")):
            load.load_jsonl_group(Settings(), db, "matched")
        node = self.graph.nodes["Person", "A1"]
        self.assertEqual(node["github"], "independent")
        self.assertEqual(node["github_accounts"], ["independent", "coder42"])

    def test_repository_folds_and_manual_claims_are_respected(self):
        original = self.author.model_copy(deep=True)
        for claimed in (False, True):
            with self.subTest(claimed=claimed):
                self.author = original.model_copy(deep=True)
                client = RecordingNeo4jClient()
                load_prepared_rows(client, self.rows({"id": "A2", "is_itmo": True,
                                                     "contributed_to": [{"repository_id": "R1", "role": "owner"}]}))
                client.upsert_nodes_batch("Repository", [("R3", {"url": "https://github.com/lab/renamed",
                                                                   "merged_ids": ["R1"]})])
                client.merge_repository_nodes_batch([("R1", "R3")])
                self.withdraw()
                claim = {("Person", "CONTRIBUTED_TO", "Repository", "A1", "R1")} if claimed else set()

                load_prepared_rows(client, self.rows(), claimed_relationships=claim)

                edge = "Person", "CONTRIBUTED_TO", "Repository", "A1", "R3"
                self.assertEqual(edge in client.edges, claimed)
                self.assertIn(("Person", "CONTRIBUTED_TO", "Repository", "A2", "R3"), client.edges)

    def test_an_interrupted_publication_finishes_the_withdrawal_on_retry(self):
        load_prepared_rows(self.graph, self.rows())
        self.withdraw()

        def stop_after_nodes(step, done, total):
            if step == "выкладка узлов" and done == total:
                raise RuntimeError("publish interrupted")

        with self.assertRaisesRegex(RuntimeError, "publish interrupted"):
            load_prepared_rows(self.graph, self.rows(), report=stop_after_nodes)
        load_prepared_rows(self.graph, self.rows())
        self.assertIsNone(self.graph.nodes["Person", "A1"].get("github"))
        self.assertNotIn(("Person", "CONTRIBUTED_TO", "Repository", "A1", "R1"), self.graph.relationships)

    def test_an_unknown_contribution_role_does_not_erase_the_survivors_known_role(self):
        client = RecordingNeo4jClient()
        independent = {"id": "A3", "is_itmo": True,
                       "contributed_to": [{"repository_id": "R1", "role": "owner"}]}
        load_prepared_rows(client, self.rows(independent))
        client.upsert_nodes_batch("Person", [("A3", {"merged_ids": ["A1"]})])
        client.merge_person_nodes_batch([("A1", "A3")])
        self.withdraw()
        independent["contributed_to"] = [{"repository_id": "R1"}]

        load_prepared_rows(client, self.rows(independent))

        edge = "Person", "CONTRIBUTED_TO", "Repository", "A3", "R1"
        self.assertEqual(client.edges[edge]["role"], "owner")


class MentionsSynchronizationTest(unittest.TestCase):
    URL = "https://github.com/org/repo"
    OLD = "https://github.com/org/old"

    def rows(self, links, status="completed"):
        return {
            "publications.jsonl": [{"id": "W1", "_processing": {"code_links": {"status": status}}}],
            "repositories.jsonl": [{"id": "R1", "name": "repo", "url": self.URL}],
            "repo_links.jsonl": [{"publication_id": "W1", "links": [{"url": url} for url in links]}],
        }

    def test_republish_removes_stale_repository_and_candidate_edges_only(self):
        client = RecordingNeo4jClient()
        rows = self.rows([self.URL, self.OLD])
        rows["repositories.jsonl"].append({"id": "R2", "name": "old", "url": self.OLD})
        load_prepared_rows(client, rows)
        load_prepared_rows(client, self.rows([self.URL, "https://github.com/org/candidate"]))
        self.assertNotIn(("Publication", "MENTIONS_LINK", "Repository", "W1", self.OLD), client.edges)
        load_prepared_rows(client, self.rows([self.URL]))
        self.assertEqual(list(client.edges), [("Publication", "MENTIONS_LINK", "Repository", "W1", self.URL)])
        self.assertIn("R2", client.nodes["Repository"])

    def test_completed_empty_clears_links_without_touching_other_publications(self):
        client = RecordingNeo4jClient()
        rows = self.rows([self.URL])
        rows["publications.jsonl"].append({"id": "W2"})
        rows["repo_links.jsonl"].append({"publication_id": "W2", "links": [{"url": self.URL}]})
        load_prepared_rows(client, rows)
        load_prepared_rows(client, self.rows([], "completed_empty"))
        self.assertEqual(list(client.edges), [("Publication", "MENTIONS_LINK", "Repository", "W2", self.URL)])

    def test_incomplete_extraction_does_not_remove_evidence(self):
        for status in ("failed", "pending", "running", None):
            with self.subTest(status=status):
                client = RecordingNeo4jClient()
                load_prepared_rows(client, self.rows([self.URL]))
                load_prepared_rows(client, self.rows([], status))
                self.assertEqual(len(client.edges), 1)

    def test_missing_or_partial_repo_link_is_not_an_empty_result(self):
        for repo_links in ([], [{"publication_id": "W1"}]):
            with self.subTest(repo_links=repo_links):
                client = RecordingNeo4jClient()
                load_prepared_rows(client, self.rows([self.URL]))
                rows = self.rows([])
                rows["repo_links.jsonl"] = repo_links
                load_prepared_rows(client, rows)
                self.assertEqual(len(client.edges), 1)

    def test_manual_claims_survive_cleanup(self):
        client = RecordingNeo4jClient()
        load_prepared_rows(client, self.rows([self.URL, self.OLD]))
        claims = {("Publication", "MENTIONS_LINK", "Repository", "W1", self.URL),
                  ("Publication", "MENTIONS_LINK", "LinkCandidate", "W1", self.OLD)}
        load_prepared_rows(client, self.rows([], "completed_empty"), claimed_relationships=claims)
        self.assertEqual(len(client.edges), 2)

    def test_legacy_publication_links_do_not_resurrect_removed_urls(self):
        client = RecordingNeo4jClient()
        rows = self.rows([])
        rows["publications.jsonl"][0]["mentions_links"] = [
            {"target_kind": "repository", "repository_url": self.URL},
        ]
        load_prepared_rows(client, rows)
        self.assertEqual(client.edges, {})

    def test_http_link_uses_existing_https_repository(self):
        client = RecordingNeo4jClient()
        load_prepared_rows(client, self.rows([self.URL.replace("https:", "http:")]))
        self.assertEqual(list(client.edges), [("Publication", "MENTIONS_LINK", "Repository", "W1", self.URL)])

    def test_folded_repository_is_not_removed_by_cleanup(self):
        client = RecordingNeo4jClient()
        client.upsert_nodes_batch("Repository", [("R0", {"url": self.OLD, "merged_ids": ["R1"]})])
        load_prepared_rows(client, self.rows([self.URL]))
        self.assertEqual(len(client.edges), 1)
        self.assertIn("R0", client.nodes["Repository"])

    def test_promoted_manual_candidate_claim_survives_cleanup(self):
        client = RecordingNeo4jClient()
        rows = self.rows([self.URL])
        rows["repositories.jsonl"] = []
        load_prepared_rows(client, rows)
        claims = {("Publication", "MENTIONS_LINK", "LinkCandidate", "W1", self.URL)}
        load_prepared_rows(client, self.rows([self.URL]), claimed_relationships=claims)
        self.assertEqual(list(client.edges), [("Publication", "MENTIONS_LINK", "Repository", "W1", self.URL)])

    def test_completed_aliases_union_their_results_after_a_fold(self):
        client = RecordingNeo4jClient()
        rows = self.rows([self.URL])
        rows["publications.jsonl"].append({"id": "W2", "merged_ids": ["W1"],
                                           "_processing": {"code_links": {"status": "completed_empty"}}})
        rows["repo_links.jsonl"].append({"publication_id": "W2", "links": []})
        load_prepared_rows(client, rows)
        self.assertEqual(list(client.edges), [("Publication", "MENTIONS_LINK", "Repository", "W2", self.URL)])

    def test_incomplete_alias_blocks_cleanup_of_the_folded_publication(self):
        client = RecordingNeo4jClient()
        load_prepared_rows(client, self.rows([self.URL]))
        rows = self.rows([])
        rows["publications.jsonl"].append({"id": "W2", "merged_ids": ["W1"]})
        load_prepared_rows(client, rows)
        self.assertEqual(len(client.edges), 1)

    def test_withdrawal_resolves_aliases_and_excludes_sources_still_active_on_a_sibling(self):
        client = RecordingNeo4jClient()
        rows = self.rows([], "failed")
        rows["repo_links.jsonl"][0]["revoked_pdf_ids"] = ["approved-active", "cached-active", "withdrawn"]
        rows["publications.jsonl"].append({"id": "W2", "merged_ids": ["W1"],
                                           "_processing": {"code_links": {"request_key": "approved-active"}}})
        rows["repo_links.jsonl"].append({"publication_id": "W2", "links": [
            {"url": self.OLD, "occurrences": [{"pdf_id": "cached-active"}]}
        ]})
        claim = ("Publication", "MENTIONS_LINK", "LinkCandidate", "W1", self.URL)
        with mock.patch.object(client, "revoke_mention_pdfs_batch", create=True) as revoke:
            load_prepared_rows(client, rows, claimed_relationships={claim})
        revoke.assert_called_once_with([{"publication_id": "W2", "pdf_ids": ["withdrawn"],
                                        "candidate_ids": [self.URL], "repository_keys": ["R1"]}])

    def test_cleanup_is_idempotent(self):
        client = RecordingNeo4jClient()
        load_prepared_rows(client, self.rows([self.URL, self.OLD]))
        load_prepared_rows(client, self.rows([self.URL]))
        before = dict(client.edges)
        load_prepared_rows(client, self.rows([self.URL]))
        self.assertEqual(client.edges, before)

    def test_missing_canonical_or_alias_blocks_broad_cleanup_until_all_versions_complete(self):
        for source in ("W1", "W2"):
            with self.subTest(source=source):
                client = RecordingNeo4jClient()
                load_prepared_rows(client, self.rows([self.URL]))
                client.nodes["Publication"]["W1"]["merged_ids"] = ["W2"]
                rows = self.rows([], "completed_empty")
                rows["publications.jsonl"][0]["id"] = source
                rows["repo_links.jsonl"][0]["publication_id"] = source
                load_prepared_rows(client, rows)
                self.assertEqual(len(client.edges), 1)
                sibling = "W2" if source == "W1" else "W1"
                rows["publications.jsonl"].append({"id": sibling, "_processing": {"code_links": {"status": "completed_empty"}}})
                rows["repo_links.jsonl"].append({"publication_id": sibling, "links": []})
                load_prepared_rows(client, rows)
                self.assertEqual(client.edges, {})

    def test_verified_consolidation_allows_cleanup_but_independent_alias_protects_shared_approval(self):
        client = RecordingNeo4jClient()
        load_prepared_rows(client, self.rows([self.URL]))
        rows = self.rows([], "completed_empty")
        rows["publications.jsonl"][0]["merged_ids"] = ["W2"]
        rows["repo_links.jsonl"][0]["revoked_pdf_ids"] = ["shared"]
        db = mongomock.MongoClient().pauk
        current, other = PreparedStore(db, "current"), PreparedStore(db, "other")
        other.write_rows("repo_links", [{"publication_id": "W2", "links": [
            {"url": self.URL, "occurrences": [{"pdf_id": "shared"}]},
        ]}])
        with mock.patch.object(client, "revoke_mention_pdfs_batch", create=True) as revoke:
            load_prepared_rows(client, rows, prepared=current)
            revoke.assert_not_called()
            self.assertEqual(len(client.edges), 1)
            other.write_rows("repo_links", [])
            load_prepared_rows(client, rows, prepared=current)
            revoke.assert_called_once()
            self.assertEqual(client.edges, {})

    def test_stale_sibling_approval_cannot_mask_undo_but_a_renewed_alias_approval_can(self):
        from pauk.graph.overrides import SET, record_override
        from pauk.urls import approved_pdf_id

        client = RecordingNeo4jClient()
        client.upsert_nodes_batch("Publication", [("W1", {"merged_ids": ["W2"]})])
        db = mongomock.MongoClient().pauk
        current, other = PreparedStore(db, "current"), PreparedStore(db, "other")
        url = "https://publisher.org/review.pdf"
        pdf_id = approved_pdf_id(url)
        other.write_rows("publications", [{"id": "W2", "_processing": {"code_links": {"request_key": pdf_id}}}])
        other.write_rows("repo_links", [{"publication_id": "W2", "links": [
            {"url": self.URL, "occurrences": [{"pdf_id": pdf_id}]},
        ]}])
        rows = self.rows([], "completed_empty")
        rows["repo_links.jsonl"][0]["revoked_pdf_ids"] = [pdf_id]
        record_override(db, "Publication", "unrelated", SET, append_fields={"pdf_urls": [url]})
        with mock.patch.object(client, "revoke_mention_pdfs_batch", create=True) as revoke:
            load_prepared_rows(client, rows, prepared=current)
            revoke.assert_called_once_with([{"publication_id": "W1", "pdf_ids": [pdf_id],
                                            "repository_keys": [], "candidate_ids": []}])
            record_override(db, "Publication", "W2", SET, append_fields={"pdf_urls": [url]})
            revoke.reset_mock()
            load_prepared_rows(client, rows, prepared=current)
            revoke.assert_not_called()

    def test_renewal_prevents_complete_empty_snapshot_from_pruning_existing_evidence(self):
        from pauk.graph.overrides import SET, record_override
        from pauk.urls import approved_pdf_id

        client = RecordingNeo4jClient()
        load_prepared_rows(client, self.rows([self.URL]))
        db = mongomock.MongoClient().pauk
        url = "https://publisher.org/review.pdf"
        record_override(db, "Publication", "W1", SET, append_fields={"pdf_urls": [url]})
        stale = self.rows([], "completed_empty")
        stale["repo_links.jsonl"][0]["revoked_pdf_ids"] = [approved_pdf_id(url)]
        load_prepared_rows(client, stale, prepared=PreparedStore(db, "review"))
        self.assertEqual(len(client.edges), 1)


class ExtractRepoLinksTest(unittest.TestCase):
    def test_withdrawn_only_links_are_never_staged_and_native_evidence_stays_aligned(self):
        shared = "https://github.com/org/shared"
        removed = "https://github.com/org/removed"
        withdrawn = {"pdf_id": "approved-old", "context": "stale", "page_number": 3, "reference_label": "12"}
        native = {"pdf_id": "W2", "context": "native", "page_number": 9, "source": "pdf_text"}
        row = {"publication_id": "W2", "links": [
            {"url": removed, "occurrences": [withdrawn]},
            {"url": shared, "occurrences": [withdrawn, native], "is_relevant": True, "llm_reason": "stale verdict"},
        ]}
        candidates, repos, edges, promoted = extract_repo_links(
            row, {repository_citation(shared): shared}, synchronize_relevance=True,
            revoked_pdf_ids={"approved-old"},
        )
        self.assertEqual((candidates, edges, promoted), ([], [], [(shared, shared)]))
        self.assertEqual(repos, [("W2", shared, {
            "pdf_id": ["W2"], "page_number": [9], "context": ["native"],
            "context_source": ["pdf_text"], "reference_label": None, "source_relevance": ["unknown"],
        })])
        self.assertEqual(row["links"][1]["occurrences"], [withdrawn, native])

    def test_pdf_version_ids_are_parallel_arrays_without_nulls(self):
        row = {"publication_id": "W1", "links": [{"url": "https://github.com/org/repo", "occurrences": [
            {"context": "abstract"}, {"context": "version", "page_number": 2, "pdf_id": "W2"},
        ]}]}
        _, _, edges, _ = extract_repo_links(row, {})
        self.assertEqual(edges[0][2]["pdf_id"], ["", "W2"])
        self.assertEqual(edges[0][2]["page_number"], [0, 2])

    def test_known_repository_matched_case_insensitively_by_stored_url(self):
        known = {(normalize_repo_url("https://github.com/Org/Repo"), None): "https://github.com/Org/Repo"}
        row = {"publication_id": "W1", "links": [{
            "url": "https://github.com/org/repo",
            "occurrences": [
                {"context": "code", "page_number": None, "source": "abstract"},
                {
                    "context": "again",
                    "page_number": 3,
                    "source": "citation",
                    "reference_label": "9",
                },
            ],
        }]}
        candidates, repo_edges, candidate_edges, promotions = extract_repo_links(row, known)
        self.assertEqual(candidates, [])
        self.assertEqual(candidate_edges, [])
        # The edge targets the URL as stored on the Repository node. Occurrences
        # flatten to parallel arrays; page_number=None (abstract) becomes 0
        # since Neo4j array properties can't hold null.
        self.assertEqual(repo_edges, [(
            "W1", "https://github.com/Org/Repo",
            {
                "context": ["code", "again"],
                "page_number": [0, 3],
                "pdf_id": ["", ""],
                "context_source": ["abstract", "citation"],
                "reference_label": ["", "9"],
                "source_relevance": ["unknown", "unknown"],
            },
        )])
        self.assertEqual(promotions, [("https://github.com/org/repo", "https://github.com/Org/Repo")])

    def test_unknown_url_becomes_link_candidate(self):
        row = {"publication_id": "W1", "links": [{"url": "https://example.org/data", "host": "example.org"}]}
        candidates, repo_edges, candidate_edges, promotions = extract_repo_links(row, {})
        self.assertEqual(candidates, [("https://example.org/data", {"url": "https://example.org/data", "host": "example.org"})])
        self.assertEqual(repo_edges, [])
        self.assertEqual(candidate_edges, [("W1", "https://example.org/data", {})])
        self.assertEqual(promotions, [])

    def test_link_without_url_is_skipped(self):
        row = {"publication_id": "W1", "links": [{"url": None, "context": "broken"}]}
        self.assertEqual(extract_repo_links(row, {}), ([], [], [], []))

    def test_successful_uncertain_verdict_explicitly_clears_old_boolean(self):
        known = {(normalize_repo_url("https://github.com/org/repo"), None): "https://github.com/org/repo"}
        row = {"publication_id": "W1", "links": [{
            "url": "https://github.com/org/repo",
            "classification_status": "classified",
            "is_relevant": None,
            "llm_confidence": 0.2,
            "llm_reason": "insufficient context",
        }]}

        _, repo_edges, _, _ = extract_repo_links(
            row,
            known,
            synchronize_relevance=True,
        )

        self.assertEqual(repo_edges, [(
            "W1",
            "https://github.com/org/repo",
            {
                "classification_status": "classified",
                "is_relevant": None,
                "llm_confidence": 0.2,
                "llm_reason": "insufficient context",
            },
        )])

    def test_pending_status_is_not_mixed_with_a_previous_graph_verdict(self):
        known = {(normalize_repo_url("https://github.com/org/repo"), None): "https://github.com/org/repo"}
        row = {"publication_id": "W1", "links": [{
            "url": "https://github.com/org/repo",
            "classification_status": "pending",
        }]}

        _, repo_edges, _, _ = extract_repo_links(row, known)

        self.assertEqual(repo_edges, [(
            "W1",
            "https://github.com/org/repo",
            {},
        )])


    def test_ambiguous_evidence_does_not_clear_a_verdict_while_the_assessment_is_pending(self):
        url = "https://github.com/org/repo"
        row = {"publication_id": "W1", "links": [{
            "url": url,
            "occurrences": [{"candidate_urls": [url, url + "-alt"], "raw_url": url}],
        }]}

        _, repo_edges, _, _ = extract_repo_links(
            row, {(normalize_repo_url(url), None): url}, synchronize_relevance=False,
        )

        self.assertTrue(repo_edges[0][2]["url_ambiguous"])
        self.assertNotIn("is_relevant", repo_edges[0][2])


class ImplementsSynchronizationTest(unittest.TestCase):
    @staticmethod
    def _rows(publication_ids: list[str], relevance_status: str = "completed") -> dict[str, list[dict]]:
        return {
            "publications.jsonl": [{
                "id": "W1",
                "title": "paper",
                "_processing": {
                    "link_relevance": {"status": relevance_status},
                },
            }],
            "repositories.jsonl": [{
                "id": "github_org_repo",
                "name": "repo",
                "url": "https://github.com/org/repo",
                "publication_ids": publication_ids,
                "_processing": {
                    "repositories": {"status": "completed"},
                },
            }],
        }

    def test_renewed_approval_protects_the_last_complete_implementation_from_a_stale_withdrawal(self) -> None:
        from pauk.graph.overrides import SET, record_override
        from pauk.urls import approved_pdf_id

        db = mongomock.MongoClient().pauk
        prepared = PreparedStore(db, "current")
        graph = RecordingNeo4jClient()
        pdf_url = "https://publisher.org/review.pdf"
        pdf_id = approved_pdf_id(pdf_url)
        rows = self._rows(["W1"])
        repo = rows["repositories.jsonl"][0]
        repo["automatic_publication_ids"] = ["W1"]
        prepared.write_rows("repositories", [repo])
        paper = rows["publications.jsonl"][0]
        paper.update(has_code=True, code_url=json.dumps([repo["url"]]))
        paper["_processing"]["code_links"] = {"status": "completed"}
        rows["repo_links.jsonl"] = [{"publication_id": "W1", "links": [{
            "url": repo["url"], "is_relevant": True, "classification_status": "classified",
            "occurrences": [{"pdf_id": pdf_id, "context": "code", "page_number": 2}],
        }]}]
        load_prepared_rows(graph, rows, prepared=prepared)
        record_override(db, "Publication", "W1", SET, append_fields={"pdf_urls": [pdf_url]})
        paper.update(has_code=False, code_url=None)
        for state in paper["_processing"].values():
            state["status"] = "completed_empty"
        rows["repo_links.jsonl"] = [{"publication_id": "W1", "links": [], "revoked_pdf_ids": [pdf_id]}]
        load_prepared_rows(graph, rows, prepared=prepared,
                           accepted_implements=lambda ids: load._prepared_implements_claims(db, ids))
        self.assertEqual(graph.edge_pairs("IMPLEMENTS"), {(repo["id"], "W1")})
        self.assertTrue(graph.nodes["Publication"]["W1"]["has_code"])
        self.assertEqual(json.loads(graph.nodes["Publication"]["W1"]["code_url"]), [repo["url"]])

    def test_partial_assessment_can_add_the_first_confirmed_repository_without_a_withdrawal(self) -> None:
        self._publish_first_confirmation(renewed=False)

    def test_renewed_sibling_does_not_block_independent_confirmation(self) -> None:
        self._publish_first_confirmation(renewed=True)

    def _publish_first_confirmation(self, *, renewed: bool) -> None:
        from pauk.graph.overrides import SET, record_override
        from pauk.urls import approved_pdf_id

        db = mongomock.MongoClient().pauk
        sibling = PreparedStore(db, "other")
        sibling.write_rows("publications", [{"id": "W2", "_processing": {
            "code_links": {"status": "completed_empty"}, "link_relevance": {"status": "completed_empty"},
        }}])
        pdf = "https://publisher.org/sibling.pdf"
        if renewed:
            record_override(db, "Publication", "W2", SET, append_fields={"pdf_urls": [pdf]})
        sibling.write_rows("repo_links", [{"publication_id": "W2", "links": [],
                                           "revoked_pdf_ids": [approved_pdf_id(pdf)] if renewed else []}])
        graph = RecordingNeo4jClient()
        graph.upsert_nodes_batch("Publication", [("W1", {"merged_ids": ["W2"], "has_code": False})])
        rows = self._rows(["W1"])
        repo = rows["repositories.jsonl"][0]
        repo["automatic_publication_ids"] = ["W1"]
        paper = rows["publications.jsonl"][0]
        paper.update(has_code=True, code_url=json.dumps([repo["url"]]))
        paper["_processing"]["code_links"] = {"status": "completed"}
        rows["repo_links.jsonl"] = [{"publication_id": "W1", "links": [{
            "url": repo["url"], "is_relevant": True, "classification_status": "classified",
            "occurrences": [{"pdf_id": "W1", "page_number": 1, "context": "code"}],
        }]}]
        current = PreparedStore(db, "current")
        current.write_rows("repositories", [repo])
        load_prepared_rows(graph, rows, prepared=current,
                           accepted_implements=lambda ids: load._prepared_implements_claims(db, ids))
        self.assertEqual(graph.edge_pairs("IMPLEMENTS"), {(repo["id"], "W1")})
        self.assertTrue(graph.nodes["Publication"]["W1"]["has_code"])
        self.assertEqual(json.loads(graph.nodes["Publication"]["W1"]["code_url"]), [repo["url"]])

    def test_republish_removes_an_implements_edge_after_reclassification(self):
        client = RecordingNeo4jClient()
        load_prepared_rows(client, self._rows(["W1"]))
        self.assertIn(
            ("Repository", "IMPLEMENTS", "Publication", "github_org_repo", "W1"),
            client.edges,
        )

        load_prepared_rows(client, self._rows([]))

        self.assertNotIn(
            ("Repository", "IMPLEMENTS", "Publication", "github_org_repo", "W1"),
            client.edges,
        )

    def test_reassessment_with_shared_url_withdraws_only_the_rejected_repository(self):
        db = mongomock.MongoClient().pauk
        prepared = PreparedStore(db, "papers")
        graph = RecordingNeo4jClient()
        cited, moved = "https://github.com/org/repo", "https://github.com/org/moved"
        done = ProcessingState(status=ProcessingStatus.COMPLETED)
        prepared.write_models("repositories", [
            Repository(id=key, name=key, url=url, github_id=identity, cited_urls=[cited],
                       publication_ids=["W1"], automatic_publication_ids=["W1"])
            for key, url, identity in (("former", moved, 1), ("occupant", cited, 2))
        ])
        row = RepoLink(publication_id="W1", links=[
            CodeLink(url=cited, repository_github_id=identity, is_relevant=True, classification_status="classified")
            for identity in (1, 2)
        ])
        pub = Publication(id="W1", title="paper", processing={"code_links": done})
        with mock.patch.object(load, "audited_client", return_value=graph), mock.patch.object(load, "create_constraints"):
            for relevant in (True, False):
                row.links[1].is_relevant = relevant
                pub.processing["link_relevance"] = done.model_copy(update={"request_key": row.relevance_key(pub.title)})
                prepared.upsert_models("repo_links", [row])
                prepared.upsert_models("publications", [pub])
                load.load_jsonl_group(Settings(), db, prepared.group)
                expected = {("former", "W1"), ("occupant", "W1")} if relevant else {("former", "W1")}
                self.assertEqual(graph.edge_pairs("IMPLEMENTS"), expected)
                self.assertEqual(graph.edge_pairs("MENTIONS_LINK"), {("W1", moved), ("W1", cited)})

    def test_failed_reclassification_does_not_delete_the_last_known_edge(self):
        client = RecordingNeo4jClient()
        load_prepared_rows(client, self._rows(["W1"]))

        load_prepared_rows(client, self._rows([], relevance_status="failed"))

        self.assertIn(
            ("Repository", "IMPLEMENTS", "Publication", "github_org_repo", "W1"),
            client.edges,
        )

    def test_mixed_assessment_snapshot_preserves_mentions_without_restoring_automatic_claims(self):
        client = RecordingNeo4jClient()
        assessed = RepoLink(publication_id="W1", links=[CodeLink(
            url="https://github.com/org/repo", is_relevant=True, classification_status="classified",
        )])
        initial = self._rows(["W1"])
        publication = initial["publications.jsonl"][0]
        publication["merged_ids"] = ["W0"]
        publication["_processing"]["code_links"] = {"status": "completed"}
        publication["_processing"]["link_relevance"]["request_key"] = assessed.relevance_key("paper")
        initial["repo_links.jsonl"] = [assessed.model_dump(mode="json")]
        load_prepared_rows(client, initial)

        mixed = {
            **initial,
            "repo_links.jsonl": [{"publication_id": "W1", "links": []}],
            "repositories.jsonl": [
                *initial["repositories.jsonl"],
                {"id": "stale", "name": "stale", "url": "https://github.com/org/stale",
                 "publication_ids": ["W0", "W1"], "automatic_publication_ids": ["W0", "W1"]},
                {"id": "curated", "name": "curated", "url": "https://github.com/org/curated",
                 "publication_ids": ["W1"], "curated_publication_ids": ["W1"]},
            ],
        }
        load_prepared_rows(client, mixed)
        edge = "Publication", "MENTIONS_LINK", "Repository", "W1", "https://github.com/org/repo"
        self.assertIs(client.edges.get(edge, {}).get("is_relevant"), True)
        self.assertNotIn(("Repository", "IMPLEMENTS", "Publication", "stale", "W1"), client.edges)
        self.assertIn(("Repository", "IMPLEMENTS", "Publication", "curated", "W1"), client.edges)

    def test_manual_claim_survives_completed_empty_without_changing_properties(self):
        client = RecordingNeo4jClient()
        load_prepared_rows(client, self._rows(["W1"]))
        edge = ("Repository", "IMPLEMENTS", "Publication", "github_org_repo", "W1")
        client.edges[edge] = {"note": "manually confirmed"}

        for status in ("completed", "completed_empty"):
            with self.subTest(status=status):
                load_prepared_rows(client, self._rows([], status), claimed_relationships={edge})
                self.assertEqual(client.edges[edge], {"note": "manually confirmed"})

    def test_manual_claim_resolves_repository_and_publication_aliases(self):
        client = RecordingNeo4jClient()
        load_prepared_rows(client, self._rows(["W1"]))
        client.nodes["Repository"]["github_org_repo"]["merged_ids"] = ["R0"]
        client.nodes["Publication"]["W1"]["merged_ids"] = ["W0"]
        claim = ("Repository", "IMPLEMENTS", "Publication", "R0", "W0")

        load_prepared_rows(client, self._rows([]), claimed_relationships={claim})

        self.assertIn(("Repository", "IMPLEMENTS", "Publication", "github_org_repo", "W1"), client.edges)

    def test_manual_unlink_skips_upsert_for_both_sides_of_a_fold(self) -> None:
        client = RecordingNeo4jClient()
        rows = self._rows(["W1"])
        rows["repositories.jsonl"][0]["merged_ids"] = ["R0"]
        rows["publications.jsonl"][0]["merged_ids"] = ["W0"]
        old_edge = ("Repository", "IMPLEMENTS", "Publication", "R0", "W0")
        edge = ("Repository", "IMPLEMENTS", "Publication", "github_org_repo", "W1")

        with mock.patch.object(client, "upsert_relationships_batch", wraps=client.upsert_relationships_batch) as upsert:
            load_prepared_rows(client, rows, dropped_relationships={old_edge})
            load_prepared_rows(client, self._rows(["W1"]), dropped_relationships={old_edge})
        upsert.assert_not_called()
        self.assertNotIn(edge, client.edges)
        load_prepared_rows(client, self._rows(["W1"]))
        self.assertIn(edge, client.edges)

    def test_publish_keeps_imported_claims_from_another_group_and_resolves_aliases(self) -> None:
        db = mongomock.MongoClient().pauk
        prepared = PreparedStore(db, "collect")
        row = RepoLink(publication_id="W1")
        state = ProcessingState(status=ProcessingStatus.COMPLETED_EMPTY, request_key=row.relevance_key("paper"))
        prepared.upsert_models("publications", [Publication(
            id="W1", title="paper", processing={"link_relevance": state},
        )])
        prepared.upsert_models("repo_links", [row])
        import_store = PreparedStore(db, "curated-2025")
        repositories = [
            Repository(id="legacy", url="https://github.com/org/legacy", name="legacy", publication_ids=["W0"]),
            Repository(id="curated", url="https://github.com/org/curated", name="curated",
                       publication_ids=["W1"], curated_publication_ids=["W1"]),
            Repository(id="automatic", url="https://github.com/org/automatic", name="automatic",
                       publication_ids=["W1"], automatic_publication_ids=["W1"]),
        ]
        import_store.upsert_models("repositories", repositories)
        graph = RecordingNeo4jClient()
        graph.nodes["Publication"]["W1"] = {"merged_ids": ["W0"]}
        for repo in repositories:
            graph.nodes["Repository"][repo.id] = {"url": repo.url}
            graph.edges["Repository", "IMPLEMENTS", "Publication", repo.id, "W1"] = {}
        with (mock.patch.object(load, "audited_client", return_value=graph), mock.patch.object(load, "create_constraints")):
            load.load_jsonl_group(Settings(), db, prepared.group)
        self.assertIn(("Repository", "IMPLEMENTS", "Publication", "legacy", "W1"), graph.edges)
        self.assertIn(("Repository", "IMPLEMENTS", "Publication", "curated", "W1"), graph.edges)
        self.assertNotIn(("Repository", "IMPLEMENTS", "Publication", "automatic", "W1"), graph.edges)
        self.assertEqual(list(prepared.read_models("repositories", Repository)), [])

    def test_manual_claim_does_not_expand_the_cleanup_scope(self):
        client = RecordingNeo4jClient()
        rows = self._rows(["W1", "W2"])
        rows["publications.jsonl"].append({"id": "W2"})
        load_prepared_rows(client, rows)
        claim = ("Repository", "IMPLEMENTS", "Publication", "github_org_repo", "W2")
        client.upsert_nodes_batch("Repository", [("R2", {"url": "https://github.com/org/other"})])
        client.upsert_relationships_batch("Repository", "Publication", "IMPLEMENTS", [("R2", "W2", {})])

        load_prepared_rows(client, self._rows([]), claimed_relationships={claim})

        self.assertIn(claim, client.edges)
        self.assertIn(("Repository", "IMPLEMENTS", "Publication", "R2", "W2"), client.edges)
        self.assertNotIn(("Repository", "IMPLEMENTS", "Publication", "github_org_repo", "W1"), client.edges)

    def test_a_claim_does_not_recreate_an_absent_relationship(self):
        client = RecordingNeo4jClient()
        claim = ("Repository", "IMPLEMENTS", "Publication", "github_org_repo", "W1")

        load_prepared_rows(client, self._rows([]), claimed_relationships={claim})

        self.assertNotIn(claim, client.edges)

    def test_completed_alias_in_another_group_protects_its_implements_edge(self):
        client = RecordingNeo4jClient()
        edge = ("Repository", "IMPLEMENTS", "Publication", "github_org_repo", "W1")
        client.upsert_nodes_batch("Publication", [("W1", {"merged_ids": ["W2"]})])
        client.upsert_nodes_batch("Repository", [("github_org_repo", {
            "url": "https://github.com/org/repo", "name": "repo",
        })])
        client.upsert_relationships_batch("Repository", "Publication", "IMPLEMENTS", [
            ("github_org_repo", "W1", {}),
        ])
        db = mongomock.MongoClient().pauk
        current, other = PreparedStore(db, "current"), PreparedStore(db, "other")
        other.write_rows("publications", [{
            "id": "W2",
            "_processing": {"link_relevance": {"status": "completed"}},
        }])

        load_prepared_rows(client, self._rows([]), prepared=current)

        self.assertIn(edge, client.edges)

    def test_renewed_approval_on_an_empty_sibling_protects_the_last_complete_result(self) -> None:
        from pauk.graph.overrides import SET, record_override
        from pauk.urls import approved_pdf_id

        db = mongomock.MongoClient().pauk
        graph = RecordingNeo4jClient()
        current, sibling = PreparedStore(db, "first"), PreparedStore(db, "second")
        pdf = "https://publisher.org/sibling.pdf"
        repo = "https://github.com/org/repo"
        stages = {name: {"status": "completed_empty"} for name in ("code_links", "link_relevance")}
        sibling.write_rows("publications", [{"id": "W2", "_processing": stages}])
        sibling.write_rows("repo_links", [{"publication_id": "W2", "links": [], "revoked_pdf_ids": [approved_pdf_id(pdf)]}])
        record_override(db, "Publication", "W2", SET, append_fields={"pdf_urls": [pdf]})
        graph.upsert_nodes_batch("Publication", [("W1", {"merged_ids": ["W2"], "has_code": True,
                                                         "code_url": json.dumps([repo])})])
        graph.upsert_nodes_batch("Repository", [("R1", {"url": repo})])
        graph.upsert_relationships_batch("Repository", "Publication", "IMPLEMENTS", [("R1", "W1", {})])
        graph.upsert_relationships_batch("Publication", "Repository", "MENTIONS_LINK", [("W1", repo, {})], "url")
        pending = load_prepared_rows(graph, {
            "publications.jsonl": [{"id": "W1", "has_code": False, "_processing": stages}],
            "repo_links.jsonl": [{"publication_id": "W1", "links": []}],
        }, prepared=current)
        self.assertIn("W1", pending)
        self.assertEqual(graph.edge_pairs("IMPLEMENTS"), {("R1", "W1")})
        self.assertEqual(graph.edge_pairs("MENTIONS_LINK"), {("W1", repo)})
        self.assertIs(graph.nodes["Publication"]["W1"]["has_code"], True)
        self.assertEqual(json.loads(graph.nodes["Publication"]["W1"]["code_url"]), [repo])

    def test_graph_only_alias_protects_its_implements_edge(self):
        client = RecordingNeo4jClient()
        edge = ("Repository", "IMPLEMENTS", "Publication", "github_org_repo", "W1")
        client.upsert_nodes_batch("Publication", [("W1", {"merged_ids": ["W2"]})])
        client.upsert_nodes_batch("Repository", [("github_org_repo", {
            "url": "https://github.com/org/repo", "name": "repo",
        })])
        client.upsert_relationships_batch("Repository", "Publication", "IMPLEMENTS", [
            ("github_org_repo", "W1", {}),
        ])

        from pauk.graph.mention_assessments import ASSESSMENTS, assessment_for

        assessment = assessment_for("W2", "positive", [("W2", "pdf_text")])
        sources = [{"publication_id": "W1", ASSESSMENTS: [assessment.encode()]}]
        for prepared in (None, PreparedStore(mongomock.MongoClient().pauk, "current")):
            with (self.subTest(lookup=prepared is not None),
                  mock.patch.object(client, "fetch_positive_mention_sources_batch", return_value=sources, create=True)):
                rows = self._rows([])
                rows["publications.jsonl"][0].update(has_code=False, code_url=None)
                client.nodes["Publication"]["W1"].update(has_code=True, code_url='["https://github.com/org/repo"]')
                load_prepared_rows(client, rows, prepared=prepared)
                self.assertIn(edge, client.edges)
                self.assertIs(client.nodes["Publication"]["W1"]["has_code"], True)
                self.assertEqual(client.nodes["Publication"]["W1"]["code_url"], '["https://github.com/org/repo"]')

    def test_explicit_versioned_consolidation_allows_cleanup_without_peer_state(self):
        client = RecordingNeo4jClient()
        edge = ("Repository", "IMPLEMENTS", "Publication", "github_org_repo", "W1")
        client.upsert_nodes_batch("Publication", [("W1", {"merged_ids": ["W2"]})])
        client.upsert_nodes_batch("Repository", [("github_org_repo", {
            "url": "https://github.com/org/repo", "name": "repo",
        })])
        client.upsert_relationships_batch("Repository", "Publication", "IMPLEMENTS", [
            ("github_org_repo", "W1", {}),
        ])
        rows = self._rows([])
        rows["publications.jsonl"][0].update(
            merged_ids=["W2"], versions=[{"openalex_id": "W2"}],
        )

        load_prepared_rows(client, rows)

        self.assertNotIn(edge, client.edges)

    def test_incomplete_version_ledger_does_not_allow_cleanup(self):
        client = RecordingNeo4jClient()
        edge = ("Repository", "IMPLEMENTS", "Publication", "github_org_repo", "W1")
        client.upsert_nodes_batch("Publication", [("W1", {"merged_ids": ["W2"]})])
        client.upsert_nodes_batch("Repository", [("github_org_repo", {
            "url": "https://github.com/org/repo", "name": "repo",
        })])
        client.upsert_relationships_batch("Repository", "Publication", "IMPLEMENTS", [
            ("github_org_repo", "W1", {}),
        ])
        rows = self._rows([])
        rows["publications.jsonl"][0].update(
            merged_ids=["W2"], versions=[{"openalex_id": "W3"}],
        )

        load_prepared_rows(client, rows)

        self.assertIn(edge, client.edges)

    def test_failed_alias_prepared_in_another_group_protects_its_edge(self):
        client = RecordingNeo4jClient()
        edge = ("Repository", "IMPLEMENTS", "Publication", "github_org_repo", "W1")
        client.upsert_nodes_batch("Publication", [("W1", {"merged_ids": ["W2"]})])
        client.upsert_nodes_batch("Repository", [("github_org_repo", {
            "url": "https://github.com/org/repo", "name": "repo",
        })])
        client.upsert_relationships_batch("Repository", "Publication", "IMPLEMENTS", [
            ("github_org_repo", "W1", {}),
        ])
        db = mongomock.MongoClient().pauk
        current, other = PreparedStore(db, "current"), PreparedStore(db, "other")
        other.write_rows("publications", [{
            "id": "W2",
            "_processing": {"link_relevance": {"status": "failed"}},
        }])

        load_prepared_rows(client, self._rows([]), prepared=current)

        self.assertIn(edge, client.edges)

    def test_tombstone_excludes_a_manual_claim_from_the_desired_set(self):
        client = RecordingNeo4jClient()
        load_prepared_rows(client, self._rows(["W1"]))
        edge = ("Repository", "IMPLEMENTS", "Publication", "github_org_repo", "W1")

        load_prepared_rows(client, self._rows([]), claimed_relationships={edge},
                           dropped_relationships={edge})

        self.assertNotIn(edge, client.edges)


class RelevancePropertySynchronizationTest(unittest.TestCase):
    @staticmethod
    def _rows(*, status: str, has_code: bool, code_url, relevance, confidence, reason,
              publication_ids: list[str]) -> dict[str, list[dict]]:
        return {
            "publications.jsonl": [{
                "id": "W1",
                "title": "paper",
                "has_code": has_code,
                "code_url": code_url,
                "_processing": {"link_relevance": {"status": status}},
            }],
            "repositories.jsonl": [{
                "id": "github_org_repo",
                "name": "repo",
                "url": "https://github.com/org/repo",
                "publication_ids": publication_ids,
                "_processing": {"repositories": {"status": "completed"}},
            }],
            "repo_links.jsonl": [{
                "publication_id": "W1",
                "links": [{
                    "url": "https://github.com/org/repo",
                    "classification_status": "classified" if status == "completed" else "failed",
                    "is_relevant": relevance,
                    "llm_confidence": confidence,
                    "llm_reason": reason,
                }],
            }],
        }

    def test_successful_reclassification_clears_code_url_and_true_edge_property(self):
        client = RecordingNeo4jClient()
        old_url = '["https://github.com/org/repo"]'
        load_prepared_rows(client, self._rows(
            status="completed",
            has_code=True,
            code_url=old_url,
            relevance=True,
            confidence=0.9,
            reason="authors' repository",
            publication_ids=["W1"],
        ))

        load_prepared_rows(client, self._rows(
            status="completed",
            has_code=False,
            code_url=None,
            relevance=None,
            confidence=0.2,
            reason="insufficient context",
            publication_ids=[],
        ))

        publication = client.nodes["Publication"]["W1"]
        self.assertFalse(publication["has_code"])
        self.assertNotIn("code_url", publication)
        edge = client.edges[(
            "Publication",
            "MENTIONS_LINK",
            "Repository",
            "W1",
            "https://github.com/org/repo",
        )]
        self.assertNotIn("is_relevant", edge)
        self.assertEqual(edge["classification_status"], "classified")
        self.assertEqual(edge["llm_confidence"], 0.2)
        self.assertNotIn(
            ("Repository", "IMPLEMENTS", "Publication", "github_org_repo", "W1"),
            client.edges,
        )

    def test_failed_reclassification_preserves_last_complete_graph_state(self):
        client = RecordingNeo4jClient()
        old_url = '["https://github.com/org/repo"]'
        load_prepared_rows(client, self._rows(
            status="completed",
            has_code=True,
            code_url=old_url,
            relevance=True,
            confidence=0.9,
            reason="authors' repository",
            publication_ids=["W1"],
        ))

        load_prepared_rows(client, self._rows(
            status="failed",
            has_code=False,
            code_url=None,
            relevance=None,
            confidence=None,
            reason=None,
            publication_ids=[],
        ))

        publication = client.nodes["Publication"]["W1"]
        self.assertTrue(publication["has_code"])
        self.assertEqual(publication["code_url"], old_url)
        edge = client.edges[(
            "Publication",
            "MENTIONS_LINK",
            "Repository",
            "W1",
            "https://github.com/org/repo",
        )]
        self.assertEqual(edge["classification_status"], "classified")
        self.assertTrue(edge["is_relevant"])
        self.assertEqual(edge["llm_confidence"], 0.9)


if __name__ == "__main__":
    unittest.main()


class MergesSurviveAPublishTest(unittest.TestCase):
    """A fold the rows never learned about must outlive a republish.

    Only the collection stage writes a fold into the prepared rows; the
    graph-wide pass and the review queue write it onto the node only.
    Republishing the survivor must not replace its list with the row's empty
    one, or the alias map resolves nothing and the duplicate comes back.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        self.prepared = PreparedStore(self.db, "sample")
        self.prepared.write_models("persons", [
            Person(id="A1", openalex_id="A1", name_raw="Ivan Smirnov", is_itmo=True,
                   authored=[{"publication_id": "W1", "position": 1}]),
            Person(id="A2", openalex_id="A2", name_raw="I. Smirnov", is_itmo=False,
                   authored=[{"publication_id": "W2", "position": 1}]),
        ])
        self.prepared.write_models("publications", [
            Publication(id="W1", title="W1"), Publication(id="W2", title="W2")])
        self.graph = FakePanelGraph()
        self.publish()

    def publish(self):
        load_prepared_rows(self.graph, {
            filename: list(self.prepared.read_rows(entity))
            for entity, filename in ENTITY_FILES.items()})

    def people(self):
        return sorted(node_id for label, node_id in self.graph.nodes if label == "Person")

    def authored(self):
        return sorted((src_id, tgt_id) for _s, rel, _t, src_id, tgt_id
                      in self.graph.relationships if rel == "AUTHORED")

    def test_the_pair_is_two_records_until_something_folds_it(self):
        self.assertEqual(self.people(), ["A1", "A2"])

    def test_a_fold_made_on_the_graph_outlives_a_publish(self):
        merge_nodes(self.graph, "Person", "A2", "A1")
        self.publish()
        self.assertEqual(self.people(), ["A1"])

    def test_and_the_work_stays_where_the_fold_put_it(self):
        merge_nodes(self.graph, "Person", "A2", "A1")
        self.publish()
        self.assertEqual(self.authored(), [("A1", "W1"), ("A1", "W2")])

    def test_the_survivor_still_answers_for_the_folded_id(self):
        merge_nodes(self.graph, "Person", "A2", "A1")
        self.publish()
        self.assertEqual(self.graph.fetch_merged_id_map("Person"), {"A2": "A1"})

    def test_a_fold_taken_apart_is_not_put_back(self):
        # The other direction, and the one a union gets wrong if it only
        # ever adds: the undo removes the id from the node, and the publish
        # must not restore it from a row that never had it either.
        merge_nodes(self.graph, "Person", "A2", "A1")
        split_person(self.graph, self.db, ["A1", "A2"])
        self.publish()
        self.assertEqual(self.people(), ["A1", "A2"])
        self.assertEqual(self.authored(), [("A1", "W1"), ("A2", "W2")])


class StoppedMidPublishError(Exception):
    """Stands in for the worker's Cancelled, which lives a layer away."""


class PublishProgressTest(unittest.TestCase):
    """A publish says how far it has got, and can be given up between chunks.

    A cancel is honoured between chunks, not after the whole load.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        self.prepared = PreparedStore(self.db, "sample")
        self.prepared.write_models("persons", [
            Person(id=f"A{index}", openalex_id=f"A{index}", name_raw=f"Person {index}",
                   is_itmo=True, authored=[{"publication_id": "W1", "position": 1}])
            for index in range(3)])
        self.prepared.write_models("publications", [Publication(id="W1", title="W1")])
        self.graph = FakePanelGraph()

    def publish(self, report=None):
        load_prepared_rows(self.graph, {
            filename: list(self.prepared.read_rows(entity))
            for entity, filename in ENTITY_FILES.items()}, report=report)

    def test_it_says_what_it_is_doing(self):
        told = []
        self.publish(report=lambda *row: told.append(row))
        steps = {step for step, _done, _total in told}
        self.assertEqual(steps, {"выкладка узлов", "выкладка связей"})

    def test_the_counts_add_up_to_everything_there_was(self):
        told = []
        self.publish(report=lambda *row: told.append(row))
        nodes = [row for row in told if row[0] == "выкладка узлов"][-1]
        self.assertEqual(nodes[1], nodes[2])
        links = [row for row in told if row[0] == "выкладка связей"][-1]
        self.assertEqual(links[1], links[2])

    def test_a_publish_can_be_given_up_part_way(self):
        def refuse(step, done, total):
            raise StoppedMidPublishError(step)

        with self.assertRaises(StoppedMidPublishError):
            self.publish(report=refuse)

    def test_and_what_it_wrote_before_that_is_there(self):
        # Nothing is rolled back: the group is loaded in part, and the next
        # publish finishes it because every write is a MERGE.
        def refuse(step, done, total):
            if step == "выкладка связей":
                raise StoppedMidPublishError(step)

        with self.assertRaises(StoppedMidPublishError):
            self.publish(report=refuse)
        self.assertEqual(len([key for key in self.graph.nodes if key[0] == "Person"]), 3)
        self.publish()
        self.assertEqual(len(self.graph.relationships), 3)

    def test_a_publish_nobody_is_watching_still_works(self):
        self.publish()
        self.assertEqual(len([key for key in self.graph.nodes if key[0] == "Person"]), 3)
