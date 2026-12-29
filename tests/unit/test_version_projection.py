"""Durable version decisions must survive endpoint races during projection."""

import unittest
from unittest.mock import patch

import mongomock

from pauk.graph.mutations import NotFound
from pauk.graph.overrides import LINK, relationship_override_id
from pauk.graph.version_link import REL_TYPE, _write_diff
from pauk.graph.version_repair import apply_pending_version_repair_locked
from pauk.storage import version_repair
from tests.support.recording_graph import RecordingNeo4jClient


class VersionProjectionTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().test
        self.graph = RecordingNeo4jClient()
        self.graph.nodes["Publication"]["W1"] = {"title": "First independent research result", "doi": "10.1/a"}
        self.graph.nodes["Publication"]["W2"] = {"title": "Unrelated separate scientific manuscript", "doi": "10.1/b"}
        self.key = relationship_override_id("Publication", REL_TYPE, "Publication", "W1", "W2")
        self.intent = version_repair.make_intent(["W1", "W2"])
        self.db.graph_overrides.insert_one(
            {
                "_id": self.key,
                "kind": "rel",
                "active": True,
                "op": LINK,
                "src_label": "Publication",
                "tgt_label": "Publication",
                "rel_type": REL_TYPE,
                "src_id": "W1",
                "target_id": "W2",
                "fields": {},
                version_repair.FIELD: self.intent,
            }
        )

    def test_endpoint_disappearing_before_upsert_keeps_the_durable_obligation(self):
        returning = self.graph.nodes["Publication"]["W2"].copy()

        def delete_before_write(*args, **kwargs):
            del self.graph.nodes["Publication"]["W2"]
            return 0

        with (
            patch.object(self.graph, "upsert_relationships_batch", side_effect=delete_before_write),
            self.assertRaisesRegex(NotFound, "wrote 0/1"),
        ):
            apply_pending_version_repair_locked(
                self.graph,
                self.db,
                "graph_overrides",
                self.key,
                self.intent["token"],
            )
        pending = self.db.graph_overrides.find_one(self.key)[version_repair.FIELD]
        self.assertEqual(pending["token"], self.intent["token"])
        self.assertIn("0/1", pending["last_error"])
        self.graph.nodes["Publication"]["W2"] = returning
        _, result = apply_pending_version_repair_locked(
            self.graph,
            self.db,
            "graph_overrides",
            self.key,
            self.intent["token"],
        )
        self.assertEqual(result["version_repairs"], 1)
        self.assertNotIn(version_repair.FIELD, self.db.graph_overrides.find_one(self.key))
        self.assertIn(("Publication", REL_TYPE, "Publication", "W1", "W2"), self.graph.edges)

    def test_partial_batch_does_not_delete_stale_edges(self):
        updates = [("W1", "W2", {}), ("W2", "W1", {})]
        with (
            patch.object(self.graph, "upsert_relationships_batch", return_value=1),
            patch.object(self.graph, "delete_relationships_batch") as delete,
            self.assertRaisesRegex(NotFound, "wrote 1/2"),
        ):
            _write_diff(self.graph, [("old", "edge")], updates)
        delete.assert_not_called()

    def test_an_already_absent_stale_edge_is_an_idempotent_success(self):
        self.assertEqual(_write_diff(self.graph, [("W2", "W1")], []), (0, 0))


if __name__ == "__main__":
    unittest.main()
