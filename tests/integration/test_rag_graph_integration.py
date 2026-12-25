"""Integration tests for RAG index maintenance against a real Neo4j.

`Graph.ensure_indexes` decides from `SHOW INDEXES` metadata whether an
existing index must be dropped and rebuilt. A fake cannot vouch for that
decision: the real server is the only authority on what an index row looks
like, on a vector index staying ONLINE over a wrong dimensionality, and on
the DROP+CREATE pair leaving a usable index behind.

Skipped unless testcontainers is installed and Docker is reachable:
    uv run --with pytest --with mongomock --with "testcontainers[neo4j]" \
      pytest tests/integration -q
"""

from __future__ import annotations

import time
import unittest
from types import SimpleNamespace

from pauk.rag.graph import Graph
from pauk.rag.profiles import Profile

try:
    from testcontainers.community.neo4j import Neo4jContainer

    _IMPORT_ERROR: Exception | None = None
except ImportError as exc:  # pragma: no cover - only when the extra isn't installed
    Neo4jContainer = None  # type: ignore[assignment,misc]
    _IMPORT_ERROR = exc

_PASSWORD = "integration-test-password"
PROFILE = Profile("p", ("title",), ())
VECTOR_INDEX = PROFILE.vector_index("Publication", "qwen3")
TEXT_INDEX = PROFILE.text_index("Publication")

_container = None
_graph: Graph | None = None


def setUpModule():  # noqa: N802 - unittest's required hook name
    global _container, _graph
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
    config = SimpleNamespace(neo4j_uri=_container.get_connection_url(),
                             neo4j_user=_container.username, neo4j_password=_PASSWORD)
    _graph = Graph(config)


def tearDownModule():  # noqa: N802
    if _graph is not None:
        _graph.close()
    if _container is not None:
        _container.stop()


class EnsureIndexesAgainstRealNeo4jTest(unittest.TestCase):
    def setUp(self):
        with _graph._driver.session() as session:
            session.run("MATCH (n) DETACH DELETE n").consume()
        for row in _graph.read("SHOW INDEXES YIELD name WHERE name STARTS WITH 'rag_' RETURN name"):
            _graph.schema(f"DROP INDEX `{row['name']}` IF EXISTS")

    def _state(self, name: str) -> str | None:
        rows = _graph.read("SHOW INDEXES YIELD name, state WHERE name = $name RETURN state", name=name)
        return rows[0]["state"] if rows else None

    def _wait_until_settled(self, name: str, timeout: float = 30.0) -> str | None:
        deadline = time.monotonic() + timeout
        state = self._state(name)
        while state == "POPULATING" and time.monotonic() < deadline:
            time.sleep(0.25)
            state = self._state(name)
        return state

    def _config(self, name: str) -> dict:
        rows = _graph.read("SHOW INDEXES YIELD name, state, options WHERE name = $name "
                           "RETURN name, state, options", name=name)
        self.assertEqual(rows[0]["state"], "ONLINE")
        return rows[0]["options"]["indexConfig"]

    def test_wrong_dimensionality_is_replaced(self):
        # A vector index over another dimensionality stays ONLINE with the
        # mismatched vectors silently left out; ensure_indexes must replace
        # it, not keep it through IF NOT EXISTS.
        _graph.write("CREATE (:Publication {id: 'W1', title: 'Sea ice', rag_vec_p_qwen3: [1.0, 2.0, 3.0, 4.0]})")
        _graph.schema(f"CREATE VECTOR INDEX `{VECTOR_INDEX}` FOR (n:Publication) ON n.`rag_vec_p_qwen3` "
                      "OPTIONS {indexConfig: {`vector.dimensions`: 2, `vector.similarity_function`: 'cosine'}}")
        self.assertIn(self._wait_until_settled(VECTOR_INDEX), ("ONLINE", "FAILED"))
        self.assertEqual(_graph.vector_dimensions("Publication", PROFILE, "qwen3"), 4)

        _graph.ensure_indexes("Publication", PROFILE, "qwen3", 4, "english")
        _graph.await_indexes(60)

        self.assertEqual(self._config(VECTOR_INDEX)["vector.dimensions"], 4)
        with _graph._driver.session() as session:
            hits = session.run("CALL db.index.vector.queryNodes($name, 1, $vector)",
                               name=VECTOR_INDEX, vector=[1.0, 2.0, 3.0, 4.0]).data()
        self.assertEqual(hits[0]["node"]["id"], "W1")

    def test_wrong_analyzer_is_replaced(self):
        _graph.write("CREATE (:Publication {id: 'W1', title: 'Sea ice', rag_text_p: 'Sea ice forecasting'})")
        _graph.schema(f"CREATE FULLTEXT INDEX `{TEXT_INDEX}` FOR (n:Publication) ON EACH [n.`rag_text_p`] "
                      "OPTIONS {indexConfig: {`fulltext.analyzer`: 'whitespace'}}")
        self.assertEqual(self._wait_until_settled(TEXT_INDEX), "ONLINE")

        _graph.ensure_indexes("Publication", PROFILE, "qwen3", 4, "english")
        _graph.await_indexes(60)

        self.assertEqual(self._config(TEXT_INDEX)["fulltext.analyzer"], "english")
        self.assertEqual(_graph.text_search(TEXT_INDEX, "forecast", 1)[0][0], "W1")

    def test_healthy_indexes_are_kept(self):
        _graph.write("CREATE (:Publication {id: 'W1', title: 'Sea ice'})")
        _graph.ensure_indexes("Publication", PROFILE, "qwen3", 4, "english")
        _graph.await_indexes(60)

        # A second run over healthy indexes neither errors nor degrades them.
        _graph.ensure_indexes("Publication", PROFILE, "qwen3", 4, "english")
        _graph.await_indexes(60)
        self.assertEqual(self._wait_until_settled(VECTOR_INDEX), "ONLINE")
        self.assertEqual(self._wait_until_settled(TEXT_INDEX), "ONLINE")
