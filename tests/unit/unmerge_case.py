import unittest

import mongomock

from pauk.graph.mutations import merge_nodes
from pauk.models import Person, Publication
from pauk.storage import PreparedStore
from tests.support.graph import FakePanelGraph
from tests.support.publish import load_group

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
        self.prepared.write_models("persons", list(people))
        self.prepared.write_models("publications", [
            Publication(id=pid, title=pid) for pid in publications])
        self.republish()

    def republish(self):
        load_group(self.graph, self.prepared)

    def fold(self, duplicate="A2", canonical="A1"):
        merge_nodes(self.graph, "Person", duplicate, canonical)

    def edges(self, node_id):
        return {(rel_type, tgt_id) for _src_label, rel_type, _tgt_label, src_id, tgt_id
                in self.graph.relationships if src_id == node_id}
