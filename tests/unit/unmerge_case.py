import unittest

import mongomock

from pauk.graph.jsonl_loader import load_prepared_rows
from pauk.graph.load import ENTITY_FILES
from pauk.graph.mutations import merge_nodes
from pauk.models import Person, Publication
from pauk.storage import PreparedStore
from tests.support.graph import FakePanelGraph

GROUP = "sample"


def person(pid, name, works=(), *, is_itmo=False, **fields):
    return Person(id=pid, openalex_id=pid, name_raw=name, is_itmo=is_itmo,
                  authored=[{"publication_id": work, "position": 1} for work in works],
                  **fields)


class UnmergeTestCase(unittest.TestCase):
    """Publish prepared people into a fresh graph for merge and split tests."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        self.prepared = PreparedStore(self.db, GROUP)
        self.graph = FakePanelGraph()

    def publish(self, *people, publications=("W1", "W2")):
        """Write the rows and load them, the way `pauk publish graph` does."""
        self.prepared.write_models("persons", list(people))
        self.prepared.write_models("publications", [
            Publication(id=pid, title=pid) for pid in publications])
        self.republish()

    def republish(self):
        load_prepared_rows(self.graph, {
            filename: list(self.prepared.read_rows(entity))
            for entity, filename in ENTITY_FILES.items()})

    def fold(self, duplicate="A2", canonical="A1"):
        merge_nodes(self.graph, "Person", duplicate, canonical)

    def edges(self, node_id):
        return {(rel_type, tgt_id) for _src_label, rel_type, _tgt_label, src_id, tgt_id
                in self.graph.relationships if src_id == node_id}
