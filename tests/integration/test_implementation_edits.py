"""Verify that manual implementation fields and the Neo4j edge commit together."""

import json
import unittest
from unittest.mock import patch

from neo4j import Transaction
from neo4j.exceptions import Neo4jError, SessionExpired

from pauk.graph import implementation_edits
from pauk.graph.client import Neo4jClient
from pauk.graph.mutations import (
    NotFound,
    VersionConflict,
    edit_implementation,
    read_relationship,
    rollback_implementation,
)

try:
    from testcontainers.community.neo4j import Neo4jContainer
except ImportError:
    Neo4jContainer = None


class ImplementationEditsIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if Neo4jContainer is None:
            raise unittest.SkipTest("Install testcontainers[neo4j] to run these tests")
        password = "integration-test-password"
        container = Neo4jContainer("neo4j:5-community", password=password)
        try:
            container.start()
        except Exception as error:
            raise unittest.SkipTest(f"Could not start Neo4j: {error}") from error
        cls.addClassCleanup(container.stop)
        cls.graph = Neo4jClient(container.get_connection_url(), container.username, password)
        cls.addClassCleanup(cls.graph.close)

    def setUp(self) -> None:
        with self.graph.driver.session() as session:
            session.run("MATCH (n) DETACH DELETE n").consume()
        self.repo_url = "https://github.com/org/code"
        self.independent = "https://gitlab.com/org/archive"
        self.graph.upsert_nodes_batch("Repository", [("r", {"url": self.repo_url})])
        self.graph.upsert_nodes_batch("Publication", [("p", {"has_code": True, "code_url": self.independent})])

    def test_publication_write_failure_rolls_back_edge(self) -> None:
        with (
            patch.object(implementation_edits, "_WRITE_PUBLICATION", "MATCH"),
            self.assertRaises(Neo4jError),
        ):
            edit_implementation(self.graph, "r", "p", linked=True)
        with self.assertRaises(NotFound):
            read_relationship(self.graph, "Repository", "IMPLEMENTS", "Publication", "r", "p")
        self.assertEqual(self.graph.fetch_node_properties("Publication", "p")["code_url"], self.independent)

    def test_lost_commit_reply_is_verified_and_can_be_compensated(self) -> None:
        commit = Transaction.commit

        def commit_then_drop(tx: Transaction) -> None:
            commit(tx)
            raise SessionExpired("No commit reply")

        with patch.object(Transaction, "commit", commit_then_drop):
            change = edit_implementation(self.graph, "r", "p", linked=True, edge_props={"note": "confirmed"})
        self.assertIsNone(change.before.edge)
        self.assertEqual(change.after.edge["note"], "confirmed")
        self.assertEqual(json.loads(change.after.publication["code_url"]), [self.independent, self.repo_url])
        restored = rollback_implementation(self.graph, "r", "p", change)
        self.assertIsNone(restored.after.edge)
        self.assertEqual(restored.after.publication["code_url"], self.independent)

    def test_compensation_keeps_a_newer_publication_edit(self) -> None:
        change = edit_implementation(self.graph, "r", "p", linked=True, edge_props={"note": "confirmed"})
        self.graph.update_node_properties("Publication", "p", {"title": "New title"})
        with self.assertRaises(VersionConflict):
            rollback_implementation(self.graph, "r", "p", change)
        self.assertEqual(self.graph.fetch_node_properties("Publication", "p")["title"], "New title")
        removed = edit_implementation(self.graph, "r", "p", linked=False)
        self.assertEqual(removed.before.edge["note"], "confirmed")
        self.assertTrue(removed.after.publication["has_code"])
        self.assertEqual(json.loads(removed.after.publication["code_url"]), [self.independent])
