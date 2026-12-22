"""Integration tests for manual mutations against a real Neo4j instance.

Deletion is the one part of the manual-edit layer a fake client cannot
vouch for: `delete_nodes_batch` builds a `collect` + `FOREACH` query whose
validity only a real server can confirm, and the "refuse to delete a
connected node" guard is enforced by Neo4j itself, not by our Python.
Version checks also need real concurrent transactions to verify locking.

Skipped unless testcontainers is installed and Docker is reachable:
    uv run --with pytest --with mongomock --with "testcontainers[neo4j]" \
      pytest tests/integration -q
"""

from __future__ import annotations

import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from itertools import permutations, product
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import mongomock
from pymongo import MongoClient

from pauk.admin.cli import _run_overrides, _run_relationship
from pauk.admin.decisions import undo_version_deletion
from pauk.cache.export import GraphSnapshotExporter
from pauk.graph.audit import AuditedNeo4jClient
from pauk.graph.client import Neo4jClient
from pauk.graph.jsonl_loader import load_prepared_rows
from pauk.graph.load import ENTITY_FILES
from pauk.graph.mutations import (
    NotFound,
    VersionConflict,
    delete_node,
    edit_implementation,
    merge_nodes,
    restore_node,
    snapshot_fields,
    update_node,
)
from pauk.graph.overrides import (
    DELETE,
    LINK,
    apply_overrides,
    claimed_relationships,
    deactivate_relationship_override,
    record_relationship_override,
    relationship_override_id,
    tombstoned_relationships,
)
from pauk.graph.publication_repair import apply_graph_repair
from pauk.graph.unmerge import split_person
from pauk.graph.version_link import run_version_link
from pauk.gui.graph_builder.builder import write_site_data
from pauk.jobs.locks import Busy, held
from pauk.jobs.models import GRAPH
from pauk.jobs.worker import Worker
from pauk.models import GitHubProfile, Person
from pauk.pipeline.stages.dedup import DedupStage
from pauk.pipeline.stages.github_match import GitHubMatchStage
from pauk.settings import Settings
from pauk.storage import PreparedStore, RawStore, review, version_repair
from pauk.urls import approved_pdf_id

try:
    from testcontainers.community.mongodb import MongoDbContainer
    from testcontainers.community.neo4j import Neo4jContainer

    _IMPORT_ERROR: Exception | None = None
except ImportError as exc:  # pragma: no cover - only when the extra isn't installed
    Neo4jContainer = None  # type: ignore[assignment,misc]
    _IMPORT_ERROR = exc

_PASSWORD = "integration-test-password"

_container = None
_client: Neo4jClient | None = None


def setUpModule():  # noqa: N802 - unittest's required hook name
    global _container, _client
    if _IMPORT_ERROR is not None:
        raise unittest.SkipTest(
            f"testcontainers not installed ({_IMPORT_ERROR}); "
            "run with --with 'testcontainers[neo4j]' to include these tests"
        )
    try:
        _container = Neo4jContainer(image="neo4j:5-community", password=_PASSWORD)
        _container.start()
    except Exception as exc:  # Docker not running, no permission, pull failure
        raise unittest.SkipTest(f"could not start a Neo4j container: {exc}") from exc
    _client = Neo4jClient(_container.get_connection_url(), _container.username, _PASSWORD)


def tearDownModule():  # noqa: N802
    if _client is not None:
        _client.close()
    if _container is not None:
        _container.stop()


class DeleteAgainstRealGraphTest(unittest.TestCase):
    def setUp(self):
        with _client.driver.session() as session:
            session.run("MATCH (n) DETACH DELETE n")

    def test_nodes_are_deleted_and_counted(self):
        _client.upsert_nodes_batch("Person", [("A1", {"name_en": "Ivan"}), ("A2", {})])
        self.assertEqual(_client.delete_nodes_batch("Person", ["A1", "A2"]), 2)
        self.assertIsNone(_client.fetch_node_properties("Person", "A1"))

    def test_corresponding_corrections_only_preserve_aggregated_edges(self):
        for merged_label in (None, "Person", "Publication"):
            with self.subTest(merged_label=merged_label):
                self.setUp()
                _client.upsert_nodes_batch("Person", [("A1", {"merged_ids": ["A2"] if merged_label == "Person" else []})])
                _client.upsert_nodes_batch("Publication", [("W1", {"merged_ids": ["W2"] if merged_label == "Publication" else []})])
                for flag in (True, False):
                    _client.upsert_relationships_batch(
                        "Person", "Publication", "AUTHORED", [("A1", "W1", {"is_corresponding": flag})]
                    )
                with _client.driver.session() as session:
                    flag = session.run("MATCH ()-[r:AUTHORED]->() RETURN r.is_corresponding AS flag").single()["flag"]
                self.assertEqual(flag, merged_label is not None)

    def test_a_connected_node_survives_without_detach(self):
        # The guard that stops a careless delete from tearing edges out of
        # the graph, enforced by the query and not by Python.
        _client.upsert_nodes_batch("Person", [("A1", {})])
        _client.upsert_nodes_batch("Publication", [("W1", {})])
        _client.upsert_relationships_batch("Person", "Publication", "AUTHORED", [("A1", "W1", {})])
        self.assertEqual(_client.delete_nodes_batch("Person", ["A1"], detach=False), 0)
        self.assertIsNotNone(_client.fetch_node_properties("Person", "A1"))
        self.assertEqual(_client.delete_nodes_batch("Person", ["A1"], detach=True), 1)

    def test_deleting_an_id_that_is_not_there_removes_nothing(self):
        self.assertEqual(_client.delete_nodes_batch("Person", ["nobody"]), 0)

    def test_a_relationship_goes_and_both_nodes_stay(self):
        _client.upsert_nodes_batch("Person", [("A1", {})])
        _client.upsert_nodes_batch("Publication", [("W1", {})])
        _client.upsert_relationships_batch("Person", "Publication", "AUTHORED", [("A1", "W1", {})])
        removed = _client.delete_relationships_batch(
            "Person", "Publication", "AUTHORED", [("A1", "W1")])
        self.assertEqual(removed, 1)
        self.assertIsNotNone(_client.fetch_node_properties("Person", "A1"))
        self.assertIsNotNone(_client.fetch_node_properties("Publication", "W1"))

    def test_reading_a_node_that_is_not_there(self):
        self.assertIsNone(_client.fetch_node_properties("Person", "nobody"))

    def test_publication_restore_preserves_read_only_provenance(self):
        expected = {
            "title": "Workshop paper",
            "schema_version": 2,
            "identifiers": '[{"scheme":"manual","value":"work-1"}]',
            "source_records": '[{"key":"manual:work-1"}]',
            "sources": ["manual"],
            "source_keys": ["manual:work-1"],
            "openalex_url": "",
            "versions": "[]",
        }
        _client.upsert_nodes_batch("Publication", [("pub_1", expected)])
        snapshot = snapshot_fields(
            "Publication",
            _client.fetch_node_properties("Publication", "pub_1"),
        )

        self.assertEqual(delete_node(_client, "Publication", "pub_1"), 1)
        restored = restore_node(_client, "Publication", "pub_1", snapshot)

        self.assertEqual({name: restored[name] for name in expected}, expected)


class MentionEvidenceMutationIntegrationTest(unittest.TestCase):
    SURVIVOR_URL = "https://github.com/example/canonical"
    WITHDRAWN = {"pdf_id": ["withdrawn"], "page_number": [1], "context": ["old context"]}
    FIRST = {
        "pdf_id": ["active-first"], "page_number": [7], "context": ["first context"],
        "reference_label": ["[4]"],
    }
    SECOND = {
        "pdf_id": ["active-first", "active-second"], "page_number": [7, 7],
        "context": ["first context", "second context"],
        "context_source": ["", "bibliography"], "reference_label": ["[4]", ""],
    }

    def setUp(self) -> None:
        with _client.driver.session() as session:
            session.run("MATCH (n) DETACH DELETE n").consume()
        _client.upsert_nodes_batch("Publication", [("W1", {})])
        _client.upsert_nodes_batch("Repository", [("canonical", {"url": self.SURVIVOR_URL})])
        _client.upsert_relationships_batch(
            "Publication", "Repository", "MENTIONS_LINK", [("W1", "canonical", self.WITHDRAWN)],
        )

    def assert_surviving_evidence(self) -> None:
        self.assertEqual(_client.revoke_mention_pdfs_batch([{
            "publication_id": "W1", "pdf_ids": ["withdrawn"], "repository_keys": [], "candidate_ids": [],
        }]), 1)
        with _client.driver.session() as session:
            rows = session.run("""
                MATCH (:Publication {id: 'W1'})-[r:MENTIONS_LINK]->(target)
                RETURN target.id AS target, properties(r) AS evidence
            """).data()
        self.assertEqual([row["target"] for row in rows], ["canonical"])
        props = rows[0]["evidence"]
        self.assertCountEqual(list(zip(
            props["pdf_id"], props["page_number"], props["context"],
            props["context_source"], props["reference_label"], strict=True,
        )), [
            ("active-first", 7, "first context", "", "[4]"),
            ("active-second", 7, "second context", "bibliography", ""),
        ])

    def test_incoming_repository_fold_combines_occurrences_from_multiple_aliases(self) -> None:
        _client.upsert_nodes_batch("Repository", [("first", {}), ("second", {})])
        _client.upsert_relationships_batch("Publication", "Repository", "MENTIONS_LINK", [
            ("W1", "first", self.FIRST), ("W1", "second", self.SECOND),
        ])

        self.assertEqual(_client.merge_repository_nodes_batch([("first", "canonical"), ("second", "canonical")]), 2)

        self.assert_surviving_evidence()

    def test_candidate_promotion_combines_occurrences_from_multiple_targets(self) -> None:
        _client.upsert_nodes_batch("LinkCandidate", [("first", {}), ("second", {})])
        _client.upsert_relationships_batch("Publication", "LinkCandidate", "MENTIONS_LINK", [
            ("W1", "first", self.FIRST), ("W1", "second", self.SECOND),
        ])

        _client.promote_link_candidates_batch([("first", self.SURVIVOR_URL), ("second", self.SURVIVOR_URL)])

        self.assert_surviving_evidence()


class FoldedSourceRelevanceIntegrationTest(unittest.TestCase):
    def setUp(self) -> None:
        with _client.driver.session() as session:
            session.run("MATCH (n) DETACH DELETE n").consume()

    def test_batch_counts_both_citations_and_keeps_a_manual_mention_after_rename(self) -> None:
        old, new = "https://github.com/lab/tool", "https://github.com/lab/moved"
        _client.upsert_nodes_batch("Publication", [("W1", {})])
        _client.upsert_nodes_batch("Repository", [("R1", {"url": new, "cited_urls": [old]})])
        citations = [("W1", new, {"pdf_id": [key], "context": [text], "page_number": [1],
                                    "is_relevant": relevant, "manual_evidence": [text]})
                     for key, text, relevant in (("A", "first", True), ("B", "second", False))]
        matched = _client.upsert_relationships_batch("Publication", "Repository", "MENTIONS_LINK", citations, "url")
        self.assertEqual(matched, 2)
        props = _client.fetch_mention_occurrences_batch("Repository", [("W1", new)])["W1", new]
        self.assertCountEqual(zip(props["pdf_id"], props["source_relevance"], strict=True),
                              [("A", "positive"), ("B", "rejected")])
        rows = {
            "publications.jsonl": [{"id": "W1", "_processing": {
                stage: {"status": "completed_empty"} for stage in ("code_links", "link_relevance")
            }}],
            "repo_links.jsonl": [{"publication_id": "W1", "links": [], "revoked_pdf_ids": ["A", "B"]}],
        }
        load_prepared_rows(_client, rows, repository_references=_client.fetch_repository_references(),
                           claimed_relationships={("Publication", "MENTIONS_LINK", "Repository", "W1", old)})
        with _client.driver.session() as session:
            [record] = session.run(
                "MATCH (:Publication {id: 'W1'})-[r:MENTIONS_LINK]->(:Repository) RETURN properties(r) AS props"
            ).data()
        self.assertCountEqual(record["props"]["manual_evidence"], ["first", "second"])
        self.assertEqual(record["props"]["pdf_id"], [])

    def test_deleting_a_reused_url_preserves_the_original_mention_on_republish(self) -> None:
        db = mongomock.MongoClient()["pauk_test"]
        url, moved = "https://github.com/lab/tool", "https://github.com/lab/moved"
        triple = ("Publication", "MENTIONS_LINK", "Repository")
        _client.upsert_nodes_batch("Publication", [("W1", {})])
        for repo in ("first", "second"):
            _client.upsert_nodes_batch("Repository", [(repo, {"url": url})])
            _client.upsert_relationships_batch(
                "Publication", "Repository", "MENTIONS_LINK", [("W1", repo, {"manual_evidence": [repo]})],
            )
            record_relationship_override(db, *triple, "W1", url, op=LINK, mention_repository_id=repo,
                                         applied_suggestion_id=f"suggestion-{repo}")
            if repo == "first":
                _client.upsert_nodes_batch("Repository", [(repo, {"url": moved})])

        args = SimpleNamespace(src_label="Publication", rel_type="MENTIONS_LINK", tgt_label="Repository",
                               src_id="W1", tgt_id=url, rel_command="delete", once=False, note="")
        _run_relationship(args, _client, db, "editor")
        rows = {
            "publications.jsonl": [{"id": "W1", "_processing": {"code_links": {"status": "completed_empty"}}}],
            "repo_links.jsonl": [{"publication_id": "W1", "links": []}],
        }

        def republish() -> list[dict]:
            load_prepared_rows(_client, rows, tombstoned_relationships(db),
                               repository_references=_client.fetch_repository_references(),
                               claimed_relationships=claimed_relationships(db))
            apply_overrides(_client, db)
            apply_graph_repair(_client, db, SimpleNamespace(changes=db.changes), {"W1"}, {}, [], [], {})
            with _client.driver.session() as session:
                return session.run(
                    "MATCH (:Publication {id:'W1'})-[r:MENTIONS_LINK]->(repo:Repository) "
                    "RETURN repo.id AS id, r.manual_evidence AS quotes"
                ).data()

        for _ in range(2):
            self.assertEqual(republish(), [{"id": "first", "quotes": ["first"]}])
        args.overrides_command = "undo-rel"
        _run_overrides(args, _client, db)
        self.assertCountEqual(republish(), [{"id": key, "quotes": [key]} for key in ("first", "second")])

    def test_undo_mention_deletion_distinguishes_empty_edge_from_absent_edge(self) -> None:
        url = "https://github.com/org/empty"
        _client.upsert_nodes_batch("Publication", [("W1", {}), ("W2", {})])
        _client.upsert_nodes_batch("Repository", [("repo", {"url": url})])
        _client.upsert_relationships_batch("Publication", "Repository", "MENTIONS_LINK", [("W1", "repo", {})])
        db = mongomock.MongoClient()["pauk_test"]
        for paper in ("W1", "W2"):
            args = SimpleNamespace(src_label="Publication", rel_type="MENTIONS_LINK", tgt_label="Repository",
                                   src_id=paper, tgt_id=url, rel_command="delete", once=False, note="",
                                   overrides_command="undo-rel")
            _run_relationship(args, _client, db, "editor")
            _run_overrides(args, _client, db)
        edges = _client.fetch_relationship_pairs("Publication", "MENTIONS_LINK", "Repository", "url")
        self.assertEqual(set(edges), {("W1", url)})

    def test_undo_two_folded_mentions_with_publish_between_withdrawals(self) -> None:
        db = mongomock.MongoClient()["pauk_test"]
        url = "https://github.com/org/survivor"
        _client.upsert_nodes_batch("Publication", [("W1", {})])
        _client.upsert_nodes_batch("Repository", [("S", {"url": url, "merged_ids": ["A", "B"]})])
        triple = ("Publication", "MENTIONS_LINK", "Repository")
        for repo in ("A", "B"):
            original = f"https://github.com/org/{repo}"
            record_relationship_override(db, *triple, "W1", original, op=LINK, mention_repository_id=repo)
            record_relationship_override(db, *triple, "W1", original, op=DELETE, mention_repository_id=repo,
                                         snapshot={"manual_evidence": [repo]})
        for repo, expected in (("A", ["A"]), ("B", ["A", "B"])):
            args = SimpleNamespace(src_label="Publication", rel_type="MENTIONS_LINK", tgt_label="Repository",
                                   src_id="W1", tgt_id=repo, overrides_command="undo-rel")
            _run_overrides(args, _client, db)
            apply_overrides(_client, db)
            apply_graph_repair(_client, db, SimpleNamespace(changes=db.changes), {"W1"}, {}, [], [], {})
            with _client.driver.session() as session:
                edges = session.run(
                    "MATCH (:Publication {id:'W1'})-[r:MENTIONS_LINK]->(:Repository {id:'S'}) "
                    "RETURN r.manual_evidence AS quotes"
                ).data()
            self.assertEqual(edges, [{"quotes": expected}])

    def test_implementation_approval_on_survivor_supersedes_an_older_alias_deletion(self) -> None:
        db = mongomock.MongoClient()["pauk_test"]
        url = "https://github.com/org/shared"
        _client.upsert_nodes_batch("Publication", [("paper", {}), ("old", {})])
        _client.upsert_nodes_batch("Repository", [("repo", {"url": url})])
        record_relationship_override(db, "Repository", "IMPLEMENTS", "Publication", "repo", "old",
                                     op=DELETE, applied_suggestion_id="previous")
        merge_nodes(_client, "Publication", "old", "paper")
        edit_implementation(_client, "repo", "paper", linked=True)
        record_relationship_override(db, "Repository", "IMPLEMENTS", "Publication", "repo", "paper",
                                     op=LINK, applied_suggestion_id="new")
        stale = {
            "publications.jsonl": [{"id": "paper", "merged_ids": ["old"], "has_code": False,
                                    "_processing": {"link_relevance": {"status": "completed_empty"}}}],
            "repositories.jsonl": [{"id": "repo", "name": "shared", "url": url, "publication_ids": ["old"]}],
        }
        load_prepared_rows(_client, stale, tombstoned_relationships(db), prepared=PreparedStore(db, "group"),
                           claimed_relationships=claimed_relationships(db))
        apply_overrides(_client, db)
        paper = _client.fetch_node_properties("Publication", "paper")
        self.assertIs(paper["has_code"], True)
        self.assertEqual(json.loads(paper["code_url"]), [url])
        pairs = _client.fetch_relationship_pairs("Repository", "IMPLEMENTS", "Publication", source_ids={"repo"})
        self.assertEqual(set(pairs), {("repo", "paper")})

    def test_removing_implementation_after_manual_repository_merge_removes_the_old_url(self) -> None:
        before, after = "https://github.com/org/before", "https://github.com/org/after"
        _client.upsert_nodes_batch("Publication", [("paper", {"has_code": True, "code_url": json.dumps([before])})])
        _client.upsert_nodes_batch("Repository", [("old", {"url": before}), ("new", {"url": after})])
        _client.upsert_relationships_batch("Repository", "Publication", "IMPLEMENTS", [("old", "paper", {})])
        merge_nodes(_client, "Repository", "old", "new")
        change = edit_implementation(_client, "new", "paper", linked=False)
        self.assertIsNotNone(change.before.edge)
        self.assertIsNone(change.after.edge)
        self.assertFalse(change.after.publication["has_code"])
        self.assertNotIn("code_url", change.after.publication)

    def test_republish_reconciles_reviewed_implementations_on_the_survivor(self) -> None:
        db = mongomock.MongoClient()["pauk_test"]
        added, removed = "https://github.com/org/added", "https://github.com/org/removed"
        independent = "https://gitlab.com/org/independent"
        _client.upsert_nodes_batch("Publication", [("paper", {"merged_ids": ["old"]})])
        _client.upsert_nodes_batch("Repository", [
            ("added", {"url": added, "merged_ids": ["old-repo"]}), ("removed", {"url": removed}),
        ])
        _client.upsert_relationships_batch("Repository", "Publication", "IMPLEMENTS", [("added", "paper", {})])
        for repository, operation in [("old-repo", LINK), ("removed", DELETE)]:
            record_relationship_override(
                db, "Repository", "IMPLEMENTS", "Publication", repository, "old",
                op=operation, applied_suggestion_id=repository,
            )
        stale = {
            "publications.jsonl": [{"id": "paper", "merged_ids": ["old"], "title": "Paper", "has_code": True,
                                    "code_url": json.dumps([removed, independent]),
                                    "_processing": {"link_relevance": {"status": "completed"},
                                                    "code_links": {"status": "completed"}}}],
            "repositories.jsonl": [{"id": "removed", "name": "removed", "url": removed, "publication_ids": ["paper"]}],
        }
        for _ in range(2):
            load_prepared_rows(_client, stale, tombstoned_relationships(db), prepared=PreparedStore(db, "group"),
                               claimed_relationships=claimed_relationships(db))
            self.assertIn(removed, json.loads(_client.fetch_node_properties("Publication", "paper")["code_url"]))
            apply_overrides(_client, db)
            paper = _client.fetch_node_properties("Publication", "paper")
            self.assertIs(paper["has_code"], True)
            self.assertCountEqual(json.loads(paper["code_url"]), [independent, added])
            pairs = _client.fetch_relationship_pairs("Repository", "IMPLEMENTS", "Publication",
                                                      source_ids={"added", "removed"})
            self.assertEqual(set(pairs), {("added", "paper")})
            self.assertEqual(apply_overrides(_client, db)["overrides_applied"], 0)

    def test_revoked_positive_source_is_not_rescued_by_folded_rejected_source(self):
        database = mongomock.MongoClient()["pauk_test"]
        w1, w2 = PreparedStore(database, "W1"), PreparedStore(database, "W2")
        repo_url = "https://github.com/example/shared"
        withdrawn_pdf = approved_pdf_id("https://example.org/review.pdf")
        _client.upsert_nodes_batch("Publication", [
            ("W1", {"title": "Paper", "has_code": True, "code_url": '[]'}),
            ("W2", {"title": "Paper version", "has_code": True, "code_url": '[]'}),
        ])
        _client.upsert_nodes_batch("Repository", [
            ("shared", {"name": "shared", "url": repo_url}),
        ])
        _client.upsert_relationships_batch("Publication", "Repository", "MENTIONS_LINK", [
            ("W1", "shared", {
                "pdf_id": ["W1"], "context": ["ordinary mention"], "page_number": [1],
                "context_source": ["pdf_text"], "reference_label": [""],
                "classification_status": "classified", "is_relevant": False,
            }),
            ("W2", "shared", {
                "pdf_id": [withdrawn_pdf], "context": ["authors' code"], "page_number": [2],
                "context_source": ["pdf_text"], "reference_label": [""],
                "classification_status": "classified", "is_relevant": True,
            }),
        ])
        _client.upsert_relationships_batch("Repository", "Publication", "IMPLEMENTS", [
            ("shared", "W2", {}),
        ])
        w1.write_rows("publications", [{
            "id": "W1", "title": "Paper", "has_code": False,
            "_processing": {"code_links": {"status": "completed"},
                            "link_relevance": {"status": "completed_empty"}},
        }])
        w1.write_rows("repo_links", [{"publication_id": "W1", "links": [{
            "url": repo_url, "classification_status": "classified", "is_relevant": False,
            "occurrences": [{"pdf_id": "W1", "context": "ordinary mention", "page_number": 1,
                             "source": "pdf_text"}],
        }]}])
        _client.merge_publication_nodes_batch([("W2", "W1")])

        with _client.driver.session() as session:
            [mention] = session.run(
                "MATCH (:Publication {id: 'W1'})-[r:MENTIONS_LINK]->() RETURN properties(r) AS props"
            ).data()
        props = mention["props"]
        self.assertCountEqual(zip(props["pdf_id"], props["source_relevance"], strict=True), [
            ("W1", "rejected"), (withdrawn_pdf, "positive"),
        ])

        current_publication = {
            "id": "W2", "title": "Paper version", "has_code": False,
            "_processing": {"code_links": {"status": "completed_empty"},
                            "link_relevance": {"status": "completed_empty"}},
        }
        current_links = {"publication_id": "W2", "links": [], "revoked_pdf_ids": [withdrawn_pdf]}
        rows = {
            "publications.jsonl": [current_publication],
            "repositories.jsonl": [{"id": "shared", "name": "shared", "url": repo_url,
                                     "publication_ids": ["W2"]}],
            "repo_links.jsonl": [current_links],
        }
        load_prepared_rows(_client, rows, prepared=w2)

        with _client.driver.session() as session:
            self.assertEqual(session.run(
                "MATCH (:Repository {id: 'shared'})-[r:IMPLEMENTS]->(:Publication {id: 'W1'}) "
                "RETURN count(r) AS count"
            ).single()["count"], 0)
            [remaining] = session.run(
                "MATCH (:Publication {id: 'W1'})-[r:MENTIONS_LINK]->() RETURN properties(r) AS props"
            ).data()
        self.assertEqual(remaining["props"]["pdf_id"], ["W1"])
        self.assertEqual(remaining["props"]["source_relevance"], ["rejected"])

class GitHubMatchPublicationIntegrationTest(unittest.TestCase):
    def setUp(self):
        with _client.driver.session() as session:
            session.run("MATCH (n) DETACH DELETE n").consume()

    def test_rechoosing_an_account_removes_properties_from_the_real_graph(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Settings(data_dir=Path(directory))
            db = mongomock.MongoClient()["pauk_test"]
            prepared = PreparedStore(db, "sample")
            prepared.write_models("persons", [Person(id=pid, is_itmo=True, name_raw="Ivan Petrov")
                                               for pid in ("A1", "A2")])
            prepared.write_models("github_profiles", [GitHubProfile(
                id="github_coder42", login="coder42", type="user", name="Ivan Petrov",
                emails=["account@lab.test"],
            )])
            stage = GitHubMatchStage(prepared, RawStore(db, "sample"), config)
            stage.run()
            for chosen in ("A1", "A2"):
                review.record_account_choice(db, "coder42", ["A1", "A2"], chosen)
                stage.run()
                load_prepared_rows(_client, {filename: list(prepared.read_rows(entity))
                                             for entity, filename in ENTITY_FILES.items()})
                self.assertEqual(_client.fetch_node_properties("Person", chosen)["github"], "coder42")

            previous = _client.fetch_node_properties("Person", "A1")
            self.assertNotIn("github", previous)
            self.assertNotIn("email", previous)
            self.assertNotIn("github_match", previous)
            self.assertEqual(_client.fetch_node_properties("Person", "A2")["email"], "account@lab.test")

    def test_a_partial_person_row_keeps_unrelated_graph_properties(self):
        _client.upsert_person_nodes_batch([("A1", {"github": "known-login", "email": "source@lab.test"})])

        load_prepared_rows(_client, {"persons.jsonl": [{"id": "A1", "is_itmo": True,
                                                      "github": None, "email": None}]})

        person = _client.fetch_node_properties("Person", "A1")
        self.assertEqual(person["github"], "known-login")
        self.assertEqual(person["email"], "source@lab.test")


class ConcurrentNodeUpdatesIntegrationTest(unittest.TestCase):
    def setUp(self):
        with _client.driver.session() as session:
            session.run("MATCH (n) DETACH DELETE n").consume()
        _client.upsert_nodes_batch("Person", [("A1", {"name_ru": "Иван"})])

    def test_only_one_save_can_use_the_same_version(self):
        seen = _client.fetch_node_properties("Person", "A1")["updated_at"]
        barrier = Barrier(2, timeout=10)

        class RacingClient:
            def __getattr__(self, name):
                return getattr(_client, name)

            def fetch_node_properties(self, label, node_id):
                before = _client.fetch_node_properties(label, node_id)
                barrier.wait()
                return before

            def update_node_properties(self, *args):
                barrier.wait()
                return _client.update_node_properties(*args)

        def save(value):
            try:
                update_node(RacingClient(), "Person", "A1", {"name_ru": value}, seen)
                return True
            except VersionConflict:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(save, ["Пётр", "Иоанн"]))

        self.assertEqual(sorted(results), [False, True])
        current = _client.fetch_node_properties("Person", "A1")
        self.assertEqual(current["name_ru"], ["Пётр", "Иоанн"][results.index(True)])
        self.assertGreater(current["updated_at"], seen)
        self.assertNotIn("__pauk_edit_lock", current)

    def test_a_deleted_node_is_not_recreated_by_an_update(self):
        seen = _client.fetch_node_properties("Person", "A1")["updated_at"]

        class DeletedClient:
            def __getattr__(self, name):
                return getattr(_client, name)

            def fetch_node_properties(self, label, node_id):
                before = _client.fetch_node_properties(label, node_id)
                _client.delete_nodes_batch(label, [node_id])
                return before

            def update_node_properties(self, label, node_id, *args):
                _client.delete_nodes_batch(label, [node_id])
                return _client.update_node_properties(label, node_id, *args)

        with self.assertRaises(NotFound):
            update_node(DeletedClient(), "Person", "A1", {"name_ru": "Пётр"}, seen)

        self.assertIsNone(_client.fetch_node_properties("Person", "A1"))

    def test_a_version_always_advances_even_when_the_clock_is_behind_it(self):
        with _client.driver.session() as session:
            session.run("MATCH (n:Person {id: 'A1'}) "
                        "SET n.updated_at = datetime('2100-01-01T00:00:00Z')").consume()
        seen = _client.fetch_node_properties("Person", "A1")["updated_at"]

        updated = update_node(_client, "Person", "A1", {"name_ru": "Пётр"}, seen)

        self.assertGreater(updated["updated_at"], seen)
        with self.assertRaises(VersionConflict):
            update_node(_client, "Person", "A1", {"name_ru": "Иоанн"}, seen)


class MergePreservationAgainstRealGraphTest(unittest.TestCase):
    def setUp(self):
        with _client.driver.session() as session:
            session.run("MATCH (n) DETACH DELETE n")

    def test_merge_preserves_the_primary_spelling_of_the_same_account(self):
        _client.upsert_person_nodes_batch([
            ("A1", {"github": "Coder", "github_accounts": ["Coder"]}),
            ("A2", {"github": "coder", "github_accounts": ["coder"]}),
        ])
        self.assertEqual(_client.merge_person_nodes_batch([("A2", "A1")]), 1)
        node = _client.fetch_node_properties("Person", "A1")
        self.assertEqual(node["github_accounts"], ["Coder"])

    def corresponding(self):
        with _client.driver.session() as session:
            record = session.run(
                "MATCH (:Person {id: 'A1'})-[r:AUTHORED]->(:Publication {id: 'W1'}) "
                "RETURN r.is_corresponding AS value"
            ).single()
        return record["value"]

    def test_corresponding_survives_publish_and_both_fold_directions(self):
        for mode, first, second in product(("publish", "person", "publication"), (None, False, True), (None, False, True)):
            with self.subTest(mode=mode, first=first, second=second):
                self.setUp()
                _client.upsert_person_nodes_batch([("A1", {}), ("A2", {})])
                _client.upsert_nodes_batch("Publication", [("W1", {}), ("W2", {})])
                _client.upsert_relationships_batch("Person", "Publication", "AUTHORED", [
                    ("A1", "W1", {} if first is None else {"is_corresponding": first}),
                    ("A2" if mode == "person" else "A1", "W2" if mode == "publication" else "W1",
                     {} if second is None else {"is_corresponding": second}),
                ])
                if mode == "person":
                    self.assertEqual(_client.merge_person_nodes_batch([("A2", "A1")]), 1)
                elif mode == "publication":
                    self.assertEqual(_client.merge_publication_nodes_batch([("W2", "W1")]), 1)
                expected = None if first is None and second is None else bool(first or second)
                self.assertEqual(self.corresponding(), expected)

    def test_multiple_duplicates_and_republish_preserve_positive_evidence(self):
        for label in ("Person", "Publication"):
            for flags in ((True, False), (False, True)):
                with self.subTest(label=label, flags=flags):
                    self.setUp()
                    _client.upsert_person_nodes_batch([(f"A{i}", {}) for i in (1, 2, 3)])
                    _client.upsert_nodes_batch("Publication", [(f"W{i}", {}) for i in (1, 2, 3)])
                    rows = [("A1", "W1", {"is_corresponding": False})]
                    rows += [
                        (f"A{i}" if label == "Person" else "A1", f"W{i}" if label == "Publication" else "W1",
                         {"is_corresponding": flag})
                        for i, flag in zip((2, 3), flags, strict=True)
                    ]
                    _client.upsert_relationships_batch("Person", "Publication", "AUTHORED", rows)
                    if label == "Person":
                        _client.merge_person_nodes_batch([("A2", "A1"), ("A3", "A1")])
                    else:
                        _client.merge_publication_nodes_batch([("W2", "W1"), ("W3", "W1")])
                    self.assertTrue(self.corresponding())
                    self.assertEqual(_client.upsert_relationships_batch(
                        "Person", "Publication", "AUTHORED",
                        [("A1", "W1", {"is_corresponding": False})] * 3,
                    ), 3)
                    self.assertTrue(self.corresponding())

    def test_graph_person_dedup_preserves_full_properties(self):
        from pauk.graph.dedup import dedup_graph_persons

        for index in (1, 2, 3):
            _client.upsert_person_nodes_batch([(f"A{index}", {
                "name_raw": "Ivan Petrov", "is_itmo": True, "orcid": "0000-0002-1825-0097",
                "emails": [f"a{index}@example.org"], "other_names": [f"Alias {index}"],
                "affiliations": json.dumps([{"name": f"Institute {index}", "source": "openalex"}]),
                "biography": f"Profile {index}",
            })])
        self.assertEqual(dedup_graph_persons(_client, {})[0], 2)
        survivor = _client.fetch_node_properties("Person", "A1")
        self.assertEqual(survivor["emails"], ["a1@example.org", "a2@example.org", "a3@example.org"])
        self.assertEqual(survivor["other_names"], ["Alias 1", "Alias 2", "Alias 3"])
        self.assertEqual(len(json.loads(survivor["affiliations"])), 3)
        self.assertEqual(survivor["biography"], "Profile 1")

    def test_graph_person_dedup_reads_openalex_identifier_json(self):
        from pauk.graph.dedup import dedup_graph_persons

        rows = [Person(id=f"per_{i}", is_itmo=True, name_raw="Ivan Petrov", identifiers=[
            {"scheme": "openalex", "value": f"A{i}"},
        ]).model_dump(mode="json") for i in (1, 2)]
        load_prepared_rows(_client, {"persons.jsonl": rows})
        orcid = "0000-0002-1825-0097"
        self.assertEqual(dedup_graph_persons(_client, {"A1": orcid, "A2": orcid})[0], 1)
        self.assertEqual(len(json.loads(_client.fetch_node_properties("Person", "per_1")["identifiers"])), 2)

    def test_publication_fold_preserves_source_identity_and_provenance(self):
        _client.upsert_nodes_batch("Publication", [
            ("pub_1", {
                "sources": ["catalog"],
                "source_keys": ["catalog:P1"],
                "identifiers": json.dumps([
                    {"scheme": "catalog", "value": "P1", "normalized_key": "catalog:P1"},
                ]),
                "source_records": json.dumps([
                    {"source": "catalog", "source_id": "P1", "key": "catalog:P1"},
                ]),
            }),
            ("pub_2", {
                "sources": ["archive"],
                "source_keys": ["archive:A1"],
                "identifiers": json.dumps([
                    {"scheme": "archive", "value": "A1", "normalized_key": "archive:A1"},
                ]),
                "source_records": json.dumps([
                    {"source": "archive", "source_id": "A1", "key": "archive:A1"},
                ]),
            }),
        ])
        self.assertEqual(_client.merge_publication_nodes_batch([("pub_2", "pub_1")]), 1)
        survivor = _client.fetch_node_properties("Publication", "pub_1")
        self.assertEqual(survivor["sources"], ["catalog", "archive"])
        self.assertEqual(survivor["source_keys"], ["catalog:P1", "archive:A1"])
        self.assertEqual(
            {item["key"] for item in json.loads(survivor["source_records"])},
            {"catalog:P1", "archive:A1"},
        )

    def test_source_neutral_publication_loads_without_openalex_fields(self):
        load_prepared_rows(_client, {"publications.jsonl": [{
            "id": "pub_1",
            "title": "Workshop paper",
            "schema_version": 2,
            "sources": ["catalog"],
            "source_keys": ["catalog:P1"],
            "identifiers": [
                {"scheme": "catalog", "value": "P1", "normalized_key": "catalog:P1"},
            ],
            "source_records": [
                {"key": "catalog:P1", "source": "catalog", "source_id": "P1"},
            ],
        }]})
        publication = _client.fetch_node_properties("Publication", "pub_1")
        self.assertNotIn("openalex_url", publication)
        self.assertEqual(publication["source_keys"], ["catalog:P1"])
        self.assertEqual(json.loads(publication["source_records"])[0]["key"], "catalog:P1")

    def test_partial_republish_keeps_graph_merge_evidence(self):
        from pauk.graph.dedup import dedup_graph_persons

        rows = [Person(
            id=f"A{i}", is_itmo=True, name_raw="Ivan Petrov", orcid="0000-0002-1825-0097",
            emails=[f"p{i}@example.org"], other_names=[f"Alias {i}"],
            affiliations=[{"name": f"University {i}", "source": "openalex"}],
        ).model_dump(mode="json") for i in (1, 2)]
        load_prepared_rows(_client, {"persons.jsonl": rows})
        self.assertEqual(dedup_graph_persons(_client, {})[0], 1)
        before = _client.fetch_node_properties("Person", "A1")
        for _ in range(2):
            load_prepared_rows(_client, {"persons.jsonl": [rows[0]]})
            after = _client.fetch_node_properties("Person", "A1")
            for field in ("emails", "other_names", "affiliations", "name_variants", "merged_ids"):
                self.assertEqual(after[field], before[field])

    def test_fold_chains_are_order_independent_for_people_and_publications(self):
        for label, order in product(("Person", "Publication"), permutations([("X1", "X2"), ("X2", "X3")])):
            with self.subTest(label=label, order=order):
                self.setUp()
                _client.upsert_nodes_batch(label, [(f"X{i}", {"merged_ids": [f"old{i}"], "detail": f"value{i}"}) for i in (1, 2)])
                _client.upsert_nodes_batch(label, [("X3", {})])
                _client.upsert_nodes_batch("Person" if label == "Publication" else "Publication", [("other", {})])
                rows = [
                    (f"X{i}" if label == "Person" else "other", "other" if label == "Person" else f"X{i}",
                     {"is_corresponding": i == 1}) for i in (1, 2)
                ]
                _client.upsert_relationships_batch("Person", "Publication", "AUTHORED", rows)
                fold = _client.merge_person_nodes_batch if label == "Person" else _client.merge_publication_nodes_batch
                self.assertEqual(fold(list(order)), 2)
                survivor = _client.fetch_node_properties(label, "X3")
                self.assertEqual(set(survivor["merged_ids"]), {"old1", "old2", "X1", "X2"})
                self.assertEqual(survivor["detail"], "value2")
                with _client.driver.session() as session:
                    flags = session.run("MATCH ()-[r:AUTHORED]->() RETURN r.is_corresponding AS flag").value()
                self.assertEqual(flags, [True])

    def test_loader_chain_preserves_relationships_on_removed_ids(self):
        load_prepared_rows(_client, {
            "publications.jsonl": [{"id": "W1", "title": "Work"}],
            "persons.jsonl": [
                {"id": "A", "other_names": ["A"], "authored": [{"publication_id": "W1", "is_corresponding": True}]},
                {"id": "B", "other_names": ["B"], "merged_ids": ["A"]},
                {"id": "C", "other_names": ["C"], "merged_ids": ["B"]},
            ],
        })
        self.assertEqual(set(_client.fetch_node_properties("Person", "C")["other_names"]), {"A", "B", "C"})
        with _client.driver.session() as session:
            rows = session.run("MATCH (p:Person)-[r:AUTHORED]->() RETURN p.id AS id, r.is_corresponding AS flag").data()
        self.assertEqual(rows, [{"id": "C", "flag": True}])

    def test_authored_scalar_priority_follows_chain_not_input_order(self):
        for label, order, existing in product(
            ("Person", "Publication"), permutations([("A", "B"), ("B", "C")]), (False, True)
        ):
            with self.subTest(label=label, order=order, existing=existing):
                self.setUp()
                _client.upsert_nodes_batch(label, [(identifier, {}) for identifier in ("A", "B", "C")])
                other = "Publication" if label == "Person" else "Person"
                _client.upsert_nodes_batch(other, [("X", {})])
                edges = []
                for identifier, position in [("A", 7), ("B", 3)] + ([("C", 1)] if existing else []):
                    src, tgt = (identifier, "X") if label == "Person" else ("X", identifier)
                    edges.append((src, tgt, {"position": position, "affiliation": identifier,
                                             "is_corresponding": identifier == "A"}))
                _client.upsert_relationships_batch("Person", "Publication", "AUTHORED", edges)
                fold = _client.merge_person_nodes_batch if label == "Person" else _client.merge_publication_nodes_batch
                fold(list(order))
                with _client.driver.session() as session:
                    props = session.run("MATCH ()-[r:AUTHORED]->() RETURN properties(r)").value()
                self.assertEqual(len(props), 1)
                self.assertEqual(props[0]["position"], 1 if existing else 3)
                self.assertEqual(props[0]["affiliation"], "C" if existing else "B")
                self.assertTrue(props[0]["is_corresponding"])

    def test_loader_resolves_a_chain_spanning_multiple_write_chunks(self):
        count = 2002
        rows = [{"id": f"A{i}", "merged_ids": [f"A{i - 1}"] if i else []} for i in range(count + 1)]
        rows[0]["authored"] = [{"publication_id": "W1", "is_corresponding": True}]
        load_prepared_rows(_client, {
            "publications.jsonl": [{"id": "W1", "title": "Work"}], "persons.jsonl": rows,
        })
        self.assertEqual(_client.count_nodes("Person"), 1)
        self.assertEqual(len(_client.fetch_node_properties("Person", f"A{count}")["merged_ids"]), count)
        with _client.driver.session() as session:
            edges = session.run("MATCH (p:Person)-[r:AUTHORED]->() RETURN p.id AS id, r.is_corresponding AS flag").data()
        self.assertEqual(edges, [{"id": f"A{count}", "flag": True}])

    def _undo_fixture(self, flags):
        db = mongomock.MongoClient().dedup_test
        people = [Person(
            id=f"A{i}", is_itmo=True, other_names=[f"alias{i}"],
            authored=[{"publication_id": "W1", "is_corresponding": flag}],
        ) for i, flag in enumerate(flags, 1)]
        PreparedStore(db, "test").write_models("persons", people)
        _client.upsert_nodes_batch("Publication", [("W1", {})])
        load_prepared_rows(_client, {"persons.jsonl": [p.model_dump(mode="json") for p in people]})
        for i in range(2, len(people) + 1):
            merge_nodes(_client, "Person", f"A{i}", "A1")
        return db

    def test_undo_recomputes_corresponding_and_records_the_change(self):
        for first, second in product((False, True), repeat=2):
            with self.subTest(first=first, second=second):
                self.setUp()
                db = self._undo_fixture([first, second])
                entries = []
                audited = AuditedNeo4jClient(_client, SimpleNamespace(write=entries.extend))
                split_person(audited, db, ["A1", "A2"])
                self.assertEqual(self.corresponding(), first)
                with _client.driver.session() as session:
                    flag = session.run("MATCH (:Person {id:'A2'})-[r:AUTHORED]->() RETURN r.is_corresponding").single()[0]
                self.assertEqual(flag, second)
                if not first and second:
                    self.assertTrue(any(entry.operation == "set_relationship_properties" and
                                        entry.diff.get("is_corresponding") == (True, False) for entry in entries))

    def test_undo_keeps_evidence_of_a_third_member_and_handles_missing_source(self):
        for third, missing in product((False, True), (False, True)):
            with self.subTest(third=third, missing=missing):
                self.setUp()
                db = self._undo_fixture([False, True, third])
                if missing:
                    db.persons.delete_one({"id": "A3"})
                split_person(_client, db, ["A1", "A2"])
                self.assertEqual(self.corresponding(), True if missing else third)
                survivor = _client.fetch_node_properties("Person", "A1")
                self.assertIn("alias3", survivor["other_names"])
                self.assertEqual(survivor["merged_ids"], ["A3"])
                if not missing:
                    self.assertNotIn("alias2", survivor["other_names"])

    def test_undo_follows_publication_aliases(self):
        db = self._undo_fixture([False, True])
        _client.upsert_nodes_batch("Publication", [("W2", {})])
        merge_nodes(_client, "Publication", "W1", "W2")
        split_person(_client, db, ["A1", "A2"])
        with _client.driver.session() as session:
            rows = session.run("MATCH (p:Person)-[r:AUTHORED]->(w:Publication) "
                               "RETURN p.id AS id, w.id AS work, r.is_corresponding AS flag ORDER BY id").data()
        self.assertEqual(rows, [{"id": "A1", "work": "W2", "flag": False},
                                {"id": "A2", "work": "W2", "flag": True}])

    def test_prepared_dedup_archive_restores_deleted_person_and_survives_republish(self):
        db = mongomock.MongoClient().dedup_test
        prepared = PreparedStore(db, "test")
        people = [
            Person(id=f"A{i}", name_raw="Ivan Smirnov", is_itmo=True, orcid="0000-0002-1825-0097",
                   emails=[f"person{i}@example.org"],
                   authored=[{"publication_id": "W1", "is_corresponding": i == 2}])
            for i in (1, 2)
        ]
        prepared.write_models("persons", people)
        _client.upsert_nodes_batch("Publication", [("W1", {})])
        with tempfile.TemporaryDirectory() as directory:
            stage = DedupStage(prepared, RawStore(db, "test"), Settings(
                data_dir=Path(directory), person_resolution_enabled=False,
            ))
            stage._dedup_persons()
        load_prepared_rows(_client, {"persons.jsonl": list(prepared.read_rows("persons"))})
        self.assertEqual(_client.count_nodes("Person"), 1)
        self.assertIsNone(db.persons.find_one({"id": "A2"}))
        split_person(_client, db, ["A1", "A2"])
        load_prepared_rows(_client, {"persons.jsonl": list(prepared.read_rows("persons"))})
        self.assertEqual(_client.count_nodes("Person"), 2)
        self.assertFalse(self.corresponding())
        for i in (1, 2):
            node = _client.fetch_node_properties("Person", f"A{i}")
            self.assertEqual(node["emails"], [f"person{i}@example.org"])
            self.assertEqual(node["merged_ids"], [])
        with _client.driver.session() as session:
            self.assertTrue(session.run(
                "MATCH (:Person {id:'A2'})-[r:AUTHORED]->(:Publication {id:'W1'}) RETURN r.is_corresponding"
            ).single()[0])

    def test_cycle_is_rejected_without_deleting_nodes(self):
        _client.upsert_person_nodes_batch([("A1", {}), ("A2", {})])
        with self.assertRaises(ValueError):
            _client.merge_person_nodes_batch([("A1", "A2"), ("A2", "A1")])
        self.assertEqual(_client.count_nodes("Person"), 2)

    def test_explicit_relationship_restore_preserves_other_fields_and_does_not_create_edges(self):
        _client.upsert_person_nodes_batch([("A1", {}), ("A2", {})])
        _client.upsert_nodes_batch("Publication", [("W1", {})])
        _client.upsert_relationships_batch("Person", "Publication", "AUTHORED", [
            ("A1", "W1", {"is_corresponding": True, "affiliation": "Keep this"})])
        self.assertEqual(_client.set_relationship_properties_batch("Person", "Publication", "AUTHORED", [
            ("A1", "W1", {"is_corresponding": None}), ("A2", "W1", {"is_corresponding": False})]), 1)
        with _client.driver.session() as session:
            rows = session.run("MATCH ()-[r:AUTHORED]->() RETURN properties(r) AS props").value()
        self.assertEqual(len(rows), 1)
        self.assertNotIn("is_corresponding", rows[0])
        self.assertEqual(rows[0]["affiliation"], "Keep this")


class VersionPolicyAgainstRealGraphTest(unittest.TestCase):
    """An obsolete auto approval disappears from freshly exported map data."""

    def setUp(self):
        with _client.driver.session() as session:
            session.run("MATCH (n) DETACH DELETE n")
        self.db = mongomock.MongoClient().pauk_versions_test
        _client.upsert_nodes_batch("Person", [("A1", {"is_itmo": True, "name_en": "Test Author"})])
        title = "Machine learning methods for medical image classification"
        _client.upsert_nodes_batch("Publication", [
            ("W1", {
                "title": title, "doi": "10.1/retina", "publication_date": "2024-01-01", "year": 2024,
                "abstract": "We study diabetic retinopathy in retinal photographs. A convolutional network "
                            "learns vascular lesions and microaneurysms from independently annotated screening "
                            "images. Patient level splits prevent leakage between cohorts. External validation "
                            "measures sensitivity and specificity under camera changes, supporting reliable "
                            "triage for ophthalmic screening in community clinics.",
            }),
            ("W2", {
                "title": title, "doi": "10.1/brain", "publication_date": "2024-06-01", "year": 2024,
                "abstract": "We study brain tumours in magnetic resonance volumes. A segmentation network "
                            "estimates glioma boundaries and edema from independently delineated clinical "
                            "scans. Subject level partitions prevent leakage between cohorts. External evaluation "
                            "measures lesion overlap and boundary distance under scanner changes, supporting "
                            "reliable surgical planning for neurooncology patients.",
            }),
        ])
        _client.upsert_relationships_batch("Person", "Publication", "AUTHORED", [
            ("A1", "W1", {"position": 1}), ("A1", "W2", {"position": 1}),
        ])
        _client.upsert_relationships_batch("Publication", "Publication", "IS_VERSION", [
            ("W1", "W2", {"bucket": "MISSED_BY_NORM", "mergeable": True, "status": "same",
                            "confirmation_source": "auto", "confirmation_policy": "rules-v1"}),
        ])

    def test_policy_downgrade_and_human_answers_reach_both_map_variants(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Settings(
                data_dir=Path(directory), neo4j_uri=_container.get_connection_url(),
                neo4j_user=_container.username, neo4j_password=_PASSWORD,
            )

            def map_versions(name):
                snapshot = GraphSnapshotExporter(config).export(Path(directory) / f"{name}.json")
                output = Path(directory) / name
                write_site_data(snapshot, output, seed=42)
                found = []
                for variant in ("private", "public"):
                    summary = json.loads((output / variant / "graph-data.json").read_text())
                    found.append(summary["version_edges"])
                self.assertEqual(found[0], found[1])
                return found[0]

            self.assertEqual(len(map_versions("before")), 1)
            with patch("pauk.graph.version_link.audited_client", return_value=_client), patch.object(_client, "close"):
                result = run_version_link(config, self.db)
                self.assertEqual(result["version_auto_confirmed"], 0)
                self.assertEqual(result["version_manual_pending"], 1)
                props = next(iter(_client.fetch_version_edges().values()))
                self.assertEqual(props["status"], "held")
                self.assertNotIn("confirmation_source", props)
                self.assertNotIn("confirmation_policy", props)
                self.assertIsNotNone(self.db[review.COLLECTION].find_one({"kind": review.PUB_VERSION}))
                self.assertFalse(map_versions("held"))
                repeated = run_version_link(config, self.db)
                self.assertEqual(repeated["version_edges"], 0)
                self.assertEqual(repeated["version_edges_removed"], 0)
                review.record_verdict(self.db, review.PUB_VERSION, ["W1", "W2"], review.SAME)
                self.assertEqual(run_version_link(config, self.db)["version_review_confirmed"], 1)
                self.assertEqual(len(map_versions("human-same")), 1)
                review.record_verdict(self.db, review.PUB_VERSION, ["W1", "W2"], review.DIFFERENT)
                run_version_link(config, self.db)
                self.assertFalse(_client.fetch_version_edges())
                self.assertFalse(map_versions("human-different"))


class DurableVersionsAgainstRealDatabasesTest(unittest.TestCase):
    """Independent clients coordinate through disposable Mongo and Neo4j servers."""

    @classmethod
    def setUpClass(cls):
        cls.mongo = MongoDbContainer(image="mongo:4.4")
        try:
            cls.mongo.start()
        except Exception as error:
            cls.mongo.stop()
            raise unittest.SkipTest(f"could not start isolated Mongo: {error}") from error

    @classmethod
    def tearDownClass(cls):
        cls.mongo.stop()

    def setUp(self):
        self.mongo_client = MongoClient(self.mongo.get_connection_url())
        self.db = self.mongo_client[f"pauk_version_repair_{uuid4().hex}"]
        with _client.driver.session() as session:
            session.run("MATCH (n) DETACH DELETE n")
        _client.upsert_nodes_batch("Publication", [
            ("W1", {"title": "Optical sensor measurements"}),
            ("W2", {"title": "Unrelated chemical synthesis"}),
        ])

    def tearDown(self):
        self.mongo_client.drop_database(self.db.name)
        self.mongo_client.close()

    def relationship_args(self, command, once=False):
        return SimpleNamespace(src_label="Publication", rel_type="IS_VERSION", tgt_label="Publication",
                               src_id="W2", tgt_id="W1", rel_command=command, assignments=[],
                               once=once, note="integration manual link")

    def test_independent_cli_client_cannot_write_while_undo_owns_graph(self):
        def other_writer():
            mongo = MongoClient(self.mongo.get_connection_url())
            graph = Neo4jClient(_container.get_connection_url(), _container.username, _PASSWORD)
            try:
                with self.assertRaises(Busy):
                    _run_relationship(self.relationship_args("add", once=True), graph,
                                      mongo[self.db.name], "user:second-client")
            finally:
                graph.close()
                mongo.close()

        with held(self.db, GRAPH, owner="undo-client"), ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(other_writer).result(timeout=20)
        self.assertFalse(_client.fetch_version_edges())
        self.assertFalse(list(self.db.graph_overrides.find()))

    def test_offline_undo_is_recovered_by_a_new_worker_client(self):
        _run_relationship(self.relationship_args("add"), _client, self.db, "user:creator")
        _run_relationship(self.relationship_args("delete"), _client, self.db, "user:creator")
        document_id = relationship_override_id("Publication", "IS_VERSION", "Publication", "W2", "W1")
        source = self.db.graph_overrides.find_one({"_id": document_id})
        self.assertTrue(source["manual_exists"])
        self.assertEqual(source["snapshot"], {})
        expected = source["write_id"]

        def withdraw():
            return deactivate_relationship_override(
                self.db, "Publication", "IS_VERSION", "Publication", "W2", "W1",
                only_op="delete", expected_write_id=expected,
            )

        self.assertEqual(undo_version_deletion(None, self.db, "W2", "W1", document_id, withdraw,
                                               expected_write_id=expected), "pending")
        self.assertFalse(_client.fetch_version_edges())
        self.assertIn(version_repair.FIELD, self.db.graph_overrides.find_one({"_id": document_id}))
        with tempfile.TemporaryDirectory() as directory, MongoClient(self.mongo.get_connection_url()) as fresh:
            config = Settings(data_dir=Path(directory), mongo_uri=self.mongo.get_connection_url(),
                              mongo_db=self.db.name, neo4j_uri=_container.get_connection_url(),
                              neo4j_user=_container.username, neo4j_password=_PASSWORD)
            self.assertTrue(Worker(config, fresh[self.db.name], name="fresh-worker").run_once())
        source = self.db.graph_overrides.find_one({"_id": document_id})
        self.assertNotIn(version_repair.FIELD, source)
        self.assertEqual((source["op"], source["active"]), ("link", True))
        edges = _client.fetch_version_edges()
        self.assertEqual(set(edges), {("W2", "W1")})
        self.assertNotIn("status", edges["W2", "W1"])
        self.assertNotIn("confirmation_source", edges["W2", "W1"])
        self.assertEqual(undo_version_deletion(None, self.db, "W2", "W1", document_id, withdraw,
                                               expected_write_id=expected), "1")

    def test_same_millisecond_review_aba_cannot_be_retired_from_old_snapshot(self):
        report = [{"status": "held", "entity": "publication", "record_a": "W1", "record_b": "W2",
                   "bucket": "MISSED_BY_NORM", "mergeable": True}]
        review.record_held(self.db, report, source=review.GRAPH)
        snapshot = review.version_snapshot(self.db)
        with patch.object(review, "_now", return_value=datetime(2026, 1, 1, tzinfo=UTC)):
            review.record_verdict(self.db, review.PUB_VERSION, ["W1", "W2"], review.SAME)
            review.withdraw(self.db, review.PUB_VERSION, ["W1", "W2"], actor="user:withdrawer")
        self.assertEqual(review.retire_versions(self.db, [], snapshot=snapshot), 0)
        source = self.db[review.COLLECTION].find_one({"members": ["W1", "W2"]})
        self.assertNotIn("verdict", source)
        self.assertIn(version_repair.FIELD, source)
        self.assertNotIn(review.VERSION_RETIRED, source)


class PersonResolutionContextAgainstRealGraphTest(unittest.TestCase):
    def setUp(self):
        with _client.driver.session() as session:
            session.run("MATCH (node) DETACH DELETE node").consume()

    def test_bulk_authorship_context_preserves_source_properties(self):
        _client.upsert_nodes_batch("Person", [
            ("A1", {"affiliations": '[{"name":"Lab A","source":"openalex"}]'}),
            ("A2", {}),
        ])
        _client.upsert_nodes_batch("Publication", [
            ("W1", {"doi": "10.123/test", "title": "Shared paper", "year": 2025}),
        ])
        _client.upsert_relationships_batch("Person", "Publication", "AUTHORED", [
            ("A1", "W1", {"position": 2, "affiliation": "Lab A", "is_corresponding": True}),
        ])

        rows = {row["person_id"]: row for row in _client.fetch_person_authorships_for_dedup()}
        self.assertEqual(rows["A1"]["authorships"], [{
            "publication_id": "W1", "position": 2, "affiliation": "Lab A",
            "affiliation_source": None, "is_corresponding": True,
        }])
        publications = _client.fetch_person_publications_for_dedup()
        self.assertEqual(len(publications), 1)
        self.assertEqual(
            {key: publications[0][key] for key in ("id", "doi", "title", "year")},
            {"id": "W1", "doi": "10.123/test", "title": "Shared paper", "year": 2025},
        )
        self.assertEqual(rows["A1"]["affiliations"], '[{"name":"Lab A","source":"openalex"}]')
        self.assertEqual(rows["A2"]["authorships"], [])

    def test_publication_versions_are_loaded_once_regardless_of_author_count(self):
        versions = '[{"openalex_id":"W0","doi":"10.1234/old","authors":[{"person_id":"A0"}]}]'
        _client.upsert_nodes_batch("Publication", [("W1", {
            "doi": "10.1234/new", "merged_ids": ["W0"], "versions": versions,
        })])
        for count in (1, 132, 133):
            with self.subTest(authors=count):
                _client.upsert_nodes_batch("Person", [(f"A{i}", {}) for i in range(count)])
                _client.upsert_relationships_batch("Person", "Publication", "AUTHORED", [
                    (f"A{i}", "W1", {}) for i in range(count)
                ])
                people = _client.fetch_persons_for_dedup()
                self.assertEqual(len(people), count)
                self.assertTrue(all(row["publication_ids"] == ["W1"] for row in people))
                self.assertTrue(all("publication_details" not in row for row in people))
                works = _client.fetch_person_publications_for_dedup()
                self.assertEqual(len(works), 1)
                self.assertEqual(works[0]["versions"], versions)

    def test_unrelated_orphan_publication_aliases_do_not_block_person_dedup(self):
        from pauk.graph.dedup import dedup_graph_persons

        _client.upsert_nodes_batch("Person", [("A", {"name_raw": "Solo Person"})])
        _client.upsert_nodes_batch("Publication", [
            ("W1", {}), ("unrelated1", {"merged_ids": ["orphan"]}),
            ("unrelated2", {"merged_ids": ["orphan"]}),
        ])
        _client.upsert_relationships_batch("Person", "Publication", "AUTHORED", [("A", "W1", {})])
        self.assertEqual([row["id"] for row in _client.fetch_person_publications_for_dedup()], ["W1"])
        self.assertEqual(dedup_graph_persons(_client, {}), (0, []))


if __name__ == "__main__":
    unittest.main()
