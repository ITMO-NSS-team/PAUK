"""Integration tests for AuditedNeo4jClient against a real Neo4j instance.

tests/unit/test_audit.py mocks `_fetch_node_props`/`_fetch_rel_props`, which cannot catch bugs in the
Cypher those methods run. These tests exercise the write path end to end against a disposable Neo4j
container.

Neither Docker nor `testcontainers` is a project dependency (see AGENTS.md). Run explicitly, with Docker
running:

    uv run --with pytest --with 'testcontainers[neo4j]' python -m pytest tests/integration -q

If `testcontainers` is missing or Docker is unreachable, the whole module is skipped via `setUpModule`
instead of erroring at collection.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from neo4j.exceptions import ConstraintError
from pymongo.database import Database

from pauk.graph.audit import AuditedNeo4jClient, JSONLAuditSink, actor_context
from pauk.graph.client import Neo4jClient
from pauk.graph.schema import create_constraints
from pauk.settings import Settings
from pauk.storage import PreparedStore

try:
    from testcontainers.community.neo4j import Neo4jContainer

    _IMPORT_ERROR: Exception | None = None
except ImportError as exc:  # pragma: no cover - exercised only when the extra isn't installed
    Neo4jContainer = None  # type: ignore[assignment,misc]
    _IMPORT_ERROR = exc

_PASSWORD = "integration-test-password"

_container = None
_raw_client: Neo4jClient | None = None


def setUpModule():  # noqa: N802 - unittest's required hook name
    global _container, _raw_client
    if _IMPORT_ERROR is not None:
        raise unittest.SkipTest(
            f"testcontainers not installed ({_IMPORT_ERROR}); "
            "run with --with 'testcontainers[neo4j]' to include these tests"
        )
    try:
        _container = Neo4jContainer(image="neo4j:5-community", password=_PASSWORD)
        _container.start()
    except Exception as exc:  # Docker daemon not running, no permission, image pull failure, etc.
        raise unittest.SkipTest(f"could not start a Neo4j container: {exc}") from exc
    _raw_client = Neo4jClient(_container.get_connection_url(), _container.username, _PASSWORD)
    create_constraints(_raw_client)


def tearDownModule():  # noqa: N802 - unittest's required hook name
    if _raw_client is not None:
        _raw_client.close()
    if _container is not None:
        _container.stop()


class InMemorySink:
    def __init__(self):
        self.entries = []

    def write(self, entries):
        self.entries.extend(entries)


class Neo4jIntegrationTestCase(unittest.TestCase):
    """Shared plumbing: one container for the whole module, a clean graph per test."""

    def setUp(self):
        with _raw_client.driver.session() as session:
            session.run("MATCH (n) DETACH DELETE n")

    @staticmethod
    def _audited(diff_threshold: int = 50) -> tuple[AuditedNeo4jClient, InMemorySink]:
        sink = InMemorySink()
        return AuditedNeo4jClient(_raw_client, sink, diff_threshold=diff_threshold), sink

    @staticmethod
    def _node_props(node_id: str) -> dict | None:
        with _raw_client.driver.session() as session:
            record = session.run("MATCH (n {id: $id}) RETURN properties(n) AS props", id=node_id).single()
        return record["props"] if record else None

    @staticmethod
    def _node_labels(node_id: str) -> list[str] | None:
        with _raw_client.driver.session() as session:
            record = session.run("MATCH (n {id: $id}) RETURN labels(n) AS labels", id=node_id).single()
        return record["labels"] if record else None


class UpsertNodesIntegrationTest(Neo4jIntegrationTestCase):
    def test_create_then_update_then_noop_against_real_graph(self):
        audited, sink = self._audited()
        with actor_context("integration-test"):
            audited.upsert_nodes_batch("Department", [("d1", {"name": "CS"})])
            audited.upsert_nodes_batch("Department", [("d1", {"name": "Computer Science"})])
            audited.upsert_nodes_batch("Department", [("d1", {"name": "Computer Science"})])  # no-op

        self.assertEqual(len(sink.entries), 2)
        created, updated = sink.entries
        self.assertEqual(created.change_kind, "created")
        # "id" rides along in the diff too: properties(n) returns it like any other stored property, and
        # TECHNICAL_DIFF_FIELDS only excludes created_at/updated_at. FakeNeo4jClient never puts "id" in
        # its props dict, so only a real database shows it.
        self.assertEqual(created.diff, {"id": (None, "d1"), "name": (None, "CS")})
        self.assertEqual(updated.change_kind, "updated")
        self.assertEqual(updated.diff, {"name": ("CS", "Computer Science")})
        self.assertEqual(self._node_props("d1")["name"], "Computer Science")

    def test_technical_fields_never_leak_into_the_diff(self):
        """created_at/updated_at are real neo4j.time.DateTime values on the node; the exclusion in
        _diff_props is deliberate scoping of what counts as a change, not an accident of unset fields."""
        audited, sink = self._audited()
        with actor_context("integration-test"):
            audited.upsert_nodes_batch("Department", [("d1", {"name": "CS"})])

        entry = sink.entries[0]
        self.assertNotIn("created_at", entry.diff)
        self.assertNotIn("updated_at", entry.diff)
        props = self._node_props("d1")
        self.assertIsNotNone(props["created_at"])
        self.assertIsNotNone(props["updated_at"])

    def test_composite_label_steady_state_diffs_correctly(self):
        """A node created and always addressed with the same label pair: the OR-match in _fetch_node_props
        must still find exactly the right row and not confuse it with an unrelated single-labeled Person."""
        _raw_client.upsert_nodes_batch("Person", [("other", {"email": "other@x.com"})])  # unrelated, no :Itmo

        audited, sink = self._audited()
        with actor_context("integration-test"):
            audited.upsert_nodes_batch(["Person", "Itmo"], [("p1", {"email": "a@x.com"})])
            audited.upsert_nodes_batch(["Person", "Itmo"], [("p1", {"email": "b@x.com"})])

        created, updated = sink.entries
        self.assertEqual(created.diff, {"id": (None, "p1"), "email": (None, "a@x.com")})
        self.assertEqual(updated.diff, {"email": ("a@x.com", "b@x.com")})
        # only p1 shows up in the audit trail, "other" was never touched by these calls
        self.assertEqual({e.entity_id for e in sink.entries}, {"p1"})
        self.assertEqual(self._node_props("other")["email"], "other@x.com")

    def test_label_growth_on_a_constrained_id_fails_atomically_no_audit_entry(self):
        """A failed label-growth write leaves no audit entry.

        Every label carries an `id` uniqueness constraint, so `MERGE (n:Person:Itmo {id: X})` against an id
        that exists as plain `:Person` does not match it (Cypher matches the exact label set) and tries to
        CREATE a second node, which the constraint rejects. That happens inside
        Neo4jClient.upsert_nodes_batch's own MERGE, before the "after" snapshot, so the diffing code is
        never reached. The failure must produce zero audit entries (never a bogus "created" record), here
        against a real driver exception rather than a fake RuntimeError.
        """
        _raw_client.upsert_nodes_batch("Person", [("p1", {"email": "a@x.com"})])
        audited, sink = self._audited()

        with self.assertRaises(ConstraintError), actor_context("integration-test"):
            audited.upsert_nodes_batch(["Person", "Itmo"], [("p1", {"email": "b@x.com"})])

        self.assertEqual(sink.entries, [])
        self.assertEqual(self._node_props("p1")["email"], "a@x.com")
        self.assertEqual(self._node_labels("p1"), ["Person"])

    def test_large_batch_writes_real_data_but_only_emits_bulk_summary(self):
        audited, sink = self._audited(diff_threshold=2)
        nodes = [("d1", {"name": "A"}), ("d2", {"name": "B"}), ("d3", {"name": "C"})]
        with actor_context("integration-test"):
            audited.upsert_nodes_batch("Department", nodes)

        self.assertEqual(len(sink.entries), 1)
        self.assertEqual(sink.entries[0].change_kind, "bulk")
        self.assertIn("3", sink.entries[0].entity_id)
        # the diffing shortcut doesn't skip the actual write
        self.assertEqual(self._node_props("d1")["name"], "A")
        self.assertEqual(self._node_props("d2")["name"], "B")
        self.assertEqual(self._node_props("d3")["name"], "C")


class UpsertRelationshipsIntegrationTest(Neo4jIntegrationTestCase):
    def test_relationship_created_then_updated(self):
        _raw_client.upsert_nodes_batch("Person", [("p1", {})])
        _raw_client.upsert_nodes_batch("Publication", [("pub1", {})])
        audited, sink = self._audited()

        with actor_context("integration-test"):
            matched = audited.upsert_relationships_batch(
                "Person", "Publication", "AUTHORED", [("p1", "pub1", {"position": 1})]
            )
            audited.upsert_relationships_batch("Person", "Publication", "AUTHORED", [("p1", "pub1", {"position": 2})])

        self.assertEqual(matched, 1)
        created, updated = sink.entries
        self.assertEqual(created.entity_type, "(Person)-[:AUTHORED]->(Publication)")
        self.assertEqual(created.entity_id, "p1 -> pub1")
        self.assertEqual(created.diff, {"position": (None, 1)})
        self.assertEqual(updated.diff, {"position": (1, 2)})

    def test_missing_target_matches_nothing_and_audits_nothing(self):
        _raw_client.upsert_nodes_batch("Person", [("p1", {})])
        audited, sink = self._audited()

        with actor_context("integration-test"):
            matched = audited.upsert_relationships_batch(
                "Person", "Publication", "AUTHORED", [("p1", "does-not-exist", {"position": 1})]
            )

        self.assertEqual(matched, 0)
        self.assertEqual(sink.entries, [])


class MergeNodesIntegrationTest(Neo4jIntegrationTestCase):
    def test_merge_person_nodes_batch_against_real_graph(self):
        _raw_client.upsert_nodes_batch("Person", [("dup", {"email": "dup@x.com", "orcid": "0000-1"})])
        _raw_client.upsert_nodes_batch("Person", [("canon", {"email": "canon@x.com"})])
        audited, sink = self._audited()

        with actor_context("integration-test"):
            removed = audited.merge_person_nodes_batch([("dup", "canon")])

        self.assertEqual(removed, 1)
        by_id = {e.entity_id: e for e in sink.entries}
        self.assertEqual(by_id["dup"].change_kind, "deleted")
        self.assertEqual(by_id["canon"].change_kind, "updated")
        self.assertEqual(
            by_id["canon"].diff,
            {
                "orcid": (None, "0000-1"),
                "emails": (None, ["canon@x.com", "dup@x.com"]),
                "merged_ids": (None, ["dup"]),
            },
        )
        self.assertIsNone(self._node_props("dup"))  # duplicate is actually gone from the graph
        self.assertEqual(self._node_props("canon")["orcid"], "0000-1")
        self.assertEqual(self._node_props("canon")["email"], "canon@x.com")  # canonical's own value wins
        self.assertEqual(self._node_props("canon")["emails"], ["canon@x.com", "dup@x.com"])


class PromoteLinkCandidatesIntegrationTest(Neo4jIntegrationTestCase):
    def test_promoted_candidate_moves_the_relationship_and_disappears(self):
        _raw_client.upsert_nodes_batch("Publication", [("pub1", {})])
        _raw_client.upsert_nodes_batch("LinkCandidate", [("https://x.com/repo", {"url": "https://x.com/repo"})])
        _raw_client.upsert_relationships_batch(
            "Publication", "LinkCandidate", "MENTIONS_LINK", [("pub1", "https://x.com/repo", {"context": ["intro"]})]
        )
        _raw_client.upsert_nodes_batch("Repository", [("repo1", {"url": "https://github.com/x/repo"})])
        audited, sink = self._audited()

        with actor_context("integration-test"):
            audited.promote_link_candidates_batch([("https://x.com/repo", "https://github.com/x/repo")])

        entry = sink.entries[0]
        self.assertEqual(entry.entity_type, "LinkCandidate")
        self.assertEqual(entry.change_kind, "deleted")
        self.assertIsNone(self._node_props("https://x.com/repo"))  # candidate removed

        with _raw_client.driver.session() as session:
            record = session.run(
                "MATCH (:Publication {id: 'pub1'})-[r:MENTIONS_LINK]->(:Repository {id: 'repo1'}) "
                "RETURN properties(r) AS props"
            ).single()
        self.assertIsNotNone(record)  # relationship moved onto the real repository
        self.assertEqual(record["props"]["context"], ["intro"])  # properties preserved across the move


class SyncMentionsIntegrationTest(Neo4jIntegrationTestCase):
    REVIEWED_REPOSITORY_ID = "github_org_shared"

    def _publish_groups(self, db, *groups):
        from unittest.mock import patch

        from pauk.graph import load
        from pauk.settings import Settings

        graph, _ = self._audited()
        with patch.object(load, "audited_client", return_value=graph), patch.object(graph, "close"):
            for group in groups:
                load.load_jsonl_group(Settings(), db, group)

    def test_group_withdrawal_preserves_folded_sibling_on_empty_and_partial_republish(self):
        import mongomock

        from pauk.storage import PreparedStore

        db = mongomock.MongoClient().pauk
        shared = "https://github.com/org/shared"
        local_only = "https://github.com/org/withdrawn"
        outside = "https://github.com/org/outside"
        complete = {"code_links": {"status": "completed"}}
        for key, pdf, second in (("W1", "withdrawn", local_only), ("W2", "retained", outside)):
            store = PreparedStore(db, key)
            store.write_rows("publications", [{"id": key, "_processing": complete}])
            store.write_rows("repositories", [{"id": "repo", "name": "shared", "url": shared}])
            occurrence = {"pdf_id": pdf, "context": key, "page_number": 7, "source": "reference", "reference_label": "9"}
            store.write_rows("repo_links", [{"publication_id": key, "links": [
                {"url": url, "occurrences": [occurrence]} for url in (shared, second)
            ]}])
        self._publish_groups(db, "W1", "W2")
        _raw_client.merge_publication_nodes_batch([("W2", "W1")])
        self.assertCountEqual(self._mentions()["W1", "repo"]["pdf_id"], ["withdrawn", "retained"])
        current = PreparedStore(db, "W1")
        local = {"url": shared, "occurrences": [{"pdf_id": "extra", "context": "new", "page_number": 3}]}
        for links in ([], [local]):
            status = "completed" if links else "completed_empty"
            current.write_rows("publications", [{"id": "W1", "_processing": {"code_links": {"status": status}}}])
            current.write_rows("repo_links", [{"publication_id": "W1", "links": links, "revoked_pdf_ids": ["withdrawn"]}])
            self._publish_groups(db, "W1", "W1")
            mentions = self._mentions()
            self.assertEqual(set(mentions), {("W1", "repo"), ("W1", outside)})
            edge = mentions["W1", "repo"]
            fields = ("pdf_id", "context", "page_number", "context_source", "reference_label")
            expected = [("retained", "W2", 7, "reference", "9")]
            if links:
                expected.append(("extra", "new", 3, "", ""))
            self.assertCountEqual(zip(*(edge[key] for key in fields), strict=True), expected)

    def test_replaying_old_group_after_undo_preserves_native_quotes_and_honours_renewal(self):
        import mongomock

        from pauk.graph.overrides import SET, deactivate_override, record_override
        from pauk.storage import PreparedStore
        from pauk.urls import approved_pdf_id

        db = mongomock.MongoClient().pauk
        current, old = PreparedStore(db, "current"), PreparedStore(db, "old")
        url = "https://publisher.org/review.pdf"
        reviewed = {"pdf_id": approved_pdf_id(url), "context": "from review", "page_number": 1}
        native = {"pdf_id": "W2", "context": "native", "page_number": 8}
        shared, extra = "https://github.com/org/shared", "https://github.com/org/extra"
        record_override(db, "Publication", "W1", SET, append_fields={"pdf_urls": [url]})
        for store, key in ((current, "W1"), (old, "W2")):
            store.write_rows("publications", [{"id": key, "_processing": {"code_links": {"status": "completed"}}}])
            store.write_rows("repo_links", [{"publication_id": key, "links": [
                {"url": extra, "occurrences": [reviewed]},
                {"url": shared, "occurrences": [reviewed, native] if key == "W2" else [reviewed]},
            ]}])
        self._publish_groups(db, "current", "old")
        _raw_client.merge_publication_nodes_batch([("W2", "W1")])
        deactivate_override(db, "Publication", "W1")
        current.write_rows("publications", [{"id": "W1", "_processing": {"code_links": {"status": "completed_empty"}}}])
        current.write_rows("repo_links", [{"publication_id": "W1", "links": [], "revoked_pdf_ids": [reviewed["pdf_id"]]}])
        for group in ("current", "old", "old"):
            self._publish_groups(db, group)
            mentions = self._mentions()
            self.assertEqual(set(mentions), {("W1", shared)})
            self.assertEqual(mentions["W1", shared]["pdf_id"], ["W2"])
            self.assertEqual(mentions["W1", shared]["context"], ["native"])
        record_override(db, "Publication", "W1", SET, append_fields={"pdf_urls": [url]})
        self._publish_groups(db, "old", "old")
        self.assertEqual(self._mentions()["W1", extra]["pdf_id"], [reviewed["pdf_id"]])
        self.assertCountEqual(self._mentions()["W1", shared]["pdf_id"], ["W2", reviewed["pdf_id"]])

    def test_folded_pdf_sources_survive_other_group_publish_and_undo(self) -> None:
        import mongomock
        from fastapi.testclient import TestClient

        from pauk.admin import deps
        from pauk.admin.app import build
        from pauk.admin.auth import COOKIE, SESSIONS, create_user, session_key
        from pauk.graph.overrides import SET, record_override
        from pauk.settings import Settings
        from pauk.storage import PreparedStore

        db = mongomock.MongoClient().pauk
        source = "https://example.org/rediscovered.pdf"
        manual = "https://example.org/editor-only.pdf"
        _raw_client.upsert_nodes_batch("Publication", [("W1", {}), ("W2", {"pdf_urls": [source, manual]})])
        decision = record_override(db, "Publication", "W2", SET, auto_value={"pdf_urls": []},
                                   append_fields={"pdf_urls": [source, manual]})
        _raw_client.merge_publication_nodes_batch([("W2", "W1")])
        PreparedStore(db, "first").write_rows("publications", [{"id": "W1", "pdf_urls": []}])
        PreparedStore(db, "second").write_rows("publications", [{"id": "W2", "pdf_urls": [source]}])
        self._publish_groups(db, "second", "first")
        create_user(db, "editor", "test-password", role="admin")
        app = build(Settings(), db)
        app.dependency_overrides[deps.graph_for] = lambda: _raw_client
        with TestClient(app, follow_redirects=False) as client:
            client.post("/login", data={"login": "editor", "password": "test-password"})
            csrf = db[SESSIONS].find_one({"_id": session_key(client.cookies[COOKIE])})["csrf"]
            response = client.post("/overrides/undo", data={
                "csrf": csrf, "kind": "node", "op": "set", "label": "Publication", "target_id": "W2",
                "seen_write": decision["write_id"],
            })
            self.assertEqual(response.status_code, 303)
        self.assertEqual(self._node_props("W1")["pdf_urls"], [source])
        self._publish_groups(db, "first")
        self.assertEqual(self._node_props("W1")["pdf_urls"], [source])

    @staticmethod
    def _mentions():
        with _raw_client.driver.session() as session:
            return {(r["pub"], r["target"]): r["props"] for r in session.run(
                "MATCH (p:Publication)-[r:MENTIONS_LINK]->(t) RETURN p.id AS pub, t.id AS target, properties(r) AS props"
            )}

    def _pdf_pipeline(self, abstract):
        from unittest.mock import patch

        import mongomock

        from pauk.graph.jsonl_loader import load_prepared_rows
        from pauk.models import Publication, RepoLink
        from pauk.pipeline.stages.code_links import CodeLinksStage
        from pauk.settings import Settings
        from pauk.storage import PreparedStore, RawStore

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        db = mongomock.MongoClient().pauk
        store = PreparedStore(db, "test")
        raw = RawStore(db, "test")
        config = Settings(data_dir=Path(temp.name), pdf_crawler_url="")
        store.write_models("publications", [
            Publication(id="W1", title="Paper", abstract=abstract, pdf_urls=["https://example.org/other.pdf"])
        ])
        http = self.enterContext(patch("pauk.pipeline.stages.code_links.HttpClient"))
        http.return_value.get_bytes.side_effect = TimeoutError("other PDF timed out")
        graph, _ = self._audited()

        def extract():
            CodeLinksStage(store, raw, config=config, force=True).run()

        def publish(*, assessment_complete: bool = False) -> None:
            rows = {name + ".jsonl": list(store.read_rows(name)) for name in ("publications", "repo_links")}
            if assessment_complete:
                [publication] = rows["publications.jsonl"]
                [links] = rows["repo_links.jsonl"]
                for link in links["links"]:
                    link.update(classification_status="classified", is_relevant=False)
                publication["_processing"]["link_relevance"] = {
                    "status": "completed",
                    "request_key": RepoLink.model_validate(links).relevance_key(publication["title"]),
                }
            load_prepared_rows(graph, rows)

        return store, extract, publish

    def test_withdrawal_after_publication_fold_preserves_other_versions_occurrences(self):
        from pauk.graph.jsonl_loader import load_prepared_rows

        url = "https://github.com/org/shared"
        graph, _ = self._audited()
        _raw_client.upsert_nodes_batch("Publication", [("W1", {})])
        _raw_client.upsert_nodes_batch("Repository", [("repo", {"url": url})])
        _raw_client.upsert_relationships_batch("Publication", "Repository", "MENTIONS_LINK", [
            ("W1", "repo", {"pdf_id": ["withdrawn"], "page_number": [1], "context": ["old text"],
                            "context_source": ["body"], "reference_label": [""]}),
        ])
        occurrences = [
            {"pdf_id": "W2", "page_number": 2, "context": "method", "source": "body"},
            {"pdf_id": "W2", "page_number": 7, "context": "citation", "source": "reference", "reference_label": "9"},
        ]
        rows = {
            "publications.jsonl": [{"id": "W1", "merged_ids": ["W2"]}, {"id": "W2"}],
            "repositories.jsonl": [{"id": "repo", "name": "shared", "url": url}],
            "repo_links.jsonl": [
                {"publication_id": "W1", "links": [], "revoked_pdf_ids": ["withdrawn"]},
                {"publication_id": "W2", "links": [{"url": url, "occurrences": occurrences}]},
            ],
        }
        fields = ("pdf_id", "page_number", "context", "context_source", "reference_label")
        for _ in range(2):
            load_prepared_rows(graph, rows)
            mentions = self._mentions()
            self.assertEqual(set(mentions), {("W1", "repo")})
            evidence = mentions["W1", "repo"]
            self.assertCountEqual(zip(*(evidence[key] for key in fields), strict=True), [
                ("W2", 2, "method", "body", ""), ("W2", 7, "citation", "reference", "9"),
            ])

    def test_withdrawn_approved_pdf_during_another_pdf_timeout(self):
        from unittest.mock import patch

        from pauk.graph.overrides import SET, deactivate_override, record_override
        from pauk.models import Publication, RepoLink
        from pauk.pipeline.stages.code_links import _approved_pdf_id
        from tests.unit.test_code_links_pdf import _make_pdf_bytes

        approved = "https://example.org/review.pdf"
        removed = "https://github.com/org/removed"
        shared = "https://github.com/org/shared"
        store, extract, publish = self._pdf_pipeline(shared)
        source_id = _approved_pdf_id(approved)
        self.enterContext(patch("pauk.pipeline.stages.code_links.download_public_pdf",
                                return_value=_make_pdf_bytes(f"{removed}\n{shared}")))
        record_override(store.db, "Publication", "W1", SET, append_fields={"pdf_urls": [approved]})
        extract()
        publish(assessment_complete=True)
        self.assertEqual(self._mentions()["W1", removed]["pdf_id"], [source_id])
        self.assertCountEqual(self._mentions()["W1", shared]["pdf_id"], ["", source_id])
        deactivate_override(store.db, "Publication", "W1")
        for _ in range(2):
            extract()
            [prepared] = store.read_models("repo_links", RepoLink)
            self.assertEqual(prepared.revoked_pdf_ids, [source_id])
            [pub] = store.read_models("publications", Publication)
            self.assertEqual(pub.processing["code_links"].status, "failed")
        for _ in range(2):
            publish()
            current = self._mentions()
            self.assertNotIn(("W1", removed), current)
            self.assertEqual(current["W1", shared]["pdf_id"], [""])
        record_override(store.db, "Publication", "W1", SET, append_fields={"pdf_urls": [approved]})
        extract()
        [prepared] = store.read_models("repo_links", RepoLink)
        self.assertEqual(prepared.revoked_pdf_ids, [])
        publish(assessment_complete=True)
        self.assertEqual(self._mentions()["W1", removed]["pdf_id"], [source_id])

    def test_completed_empty_sibling_does_not_prevent_rejecting_the_last_claim(self) -> None:
        import mongomock

        db = mongomock.MongoClient().pauk
        first, second = PreparedStore(db, "first"), PreparedStore(db, "second")
        url = "https://github.com/org/shared"
        second.write_rows("publications", [{"id": "W2", "title": "Sibling", "has_code": False,
                                            "_processing": {s: {"status": "completed_empty"}
                                                            for s in ("code_links", "link_relevance")}}])
        second.write_rows("repo_links", [{"publication_id": "W2", "links": []}])
        for positive in (True, False):
            first.write_rows("publications", [{
                "id": "W1", "title": "Work", "has_code": positive, "code_url": json.dumps([url]) if positive else None,
                "_processing": {s: {"status": "completed"} for s in ("code_links", "link_relevance")},
            }])
            first.write_rows("repo_links", [{"publication_id": "W1", "links": [{
                "url": url, "is_relevant": positive, "classification_status": "classified",
                "occurrences": [{"pdf_id": "W1", "context": "release" if positive else "comparison", "page_number": 2}],
            }]}])
            ids = ["W1"] if positive else []
            first.write_rows("repositories", [{"id": "R1", "name": "shared", "url": url,
                                               "publication_ids": ids, "automatic_publication_ids": ids}])
            self._publish_groups(db, "first", "second")
            if positive:
                _raw_client.merge_publication_nodes_batch([("W2", "W1")])
                self.assertEqual(self._implementing_repositories(), {"R1"})
        self._publish_groups(db, "second", "first")
        self.assertEqual(self._implementing_repositories(), set())
        self.assertIs(self._node_props("W1")["has_code"], False)
        self.assertNotIn("code_url", self._node_props("W1"))
        edge = self._mentions()["W1", "R1"]
        self.assertEqual(edge["source_relevance"], ["rejected"])
        self.assertEqual(edge["context"], ["comparison"])

    def test_reassessment_of_reused_url_follows_the_pinned_github_repository(self) -> None:
        import mongomock

        from pauk.models import CodeLink, Publication, RepoLink, Repository
        from pauk.models.processing import ProcessingState, ProcessingStatus
        from pauk.urls import approved_pdf_id

        db = mongomock.MongoClient().pauk
        store = PreparedStore(db, "papers")
        cited, moved = "https://github.com/org/repo", "https://github.com/org/moved"
        reviewed = approved_pdf_id("https://publisher.org/review.pdf")
        store.write_models("repositories", [
            Repository(id="former", name="former", url=moved, github_id=1, cited_urls=[cited],
                       publication_ids=["W1"], automatic_publication_ids=["W1"]),
            Repository(id="occupant", name="occupant", url=cited, github_id=2, cited_urls=[cited]),
        ])
        done = ProcessingState(status=ProcessingStatus.COMPLETED)
        pub = Publication(id="W1", title="paper", has_code=True, code_url=json.dumps([cited]),
                          processing={"code_links": done})
        for sources in ([reviewed, "W1"], ["W1"]):
            link = CodeLink(url=cited, repository_github_id=1, is_relevant=True, classification_status="classified",
                            occurrences=[{"pdf_id": key, "context": "code", "page_number": 1} for key in sources])
            row = RepoLink(publication_id="W1", links=[link], revoked_pdf_ids=[] if reviewed in sources else [reviewed])
            pub.processing["link_relevance"] = done.model_copy(update={"request_key": row.relevance_key(pub.title)})
            store.upsert_models("repo_links", [row])
            store.upsert_models("publications", [pub])
            self._publish_groups(db, store.group)
            self.assertEqual(self._implementing_repositories(), {"former"})
            edge = self._mentions()["W1", "former"]
            self.assertIs(edge["is_relevant"], True)
            self.assertCountEqual(edge["pdf_id"], sources)
            self.assertEqual(json.loads(self._node_props("W1")["code_url"]), [cited])

    def test_withdrawing_one_of_two_citations_of_a_renamed_repository(self) -> None:
        import mongomock

        from pauk.graph.mention_assessments import read_assessments
        from pauk.graph.overrides import deactivate_override
        from pauk.pipeline.stages.code_links import CodeLinksStage
        from pauk.storage import RawStore

        db = mongomock.MongoClient().pauk
        current, former = "https://github.com/org/shared", "https://github.com/org/before"
        store, config, _, reviewed = self._prepare_two_pdfs(db, current, reviewed_url=former)
        CodeLinksStage(store, RawStore(db, store.group), config).run()
        [row] = store.read_rows("repo_links")
        by_url = {link["url"]: link for link in row["links"]}
        self.assertEqual(set(by_url), {current, former})
        for url, link in by_url.items():
            link.update(repository_github_id=42, classification_status="classified", is_relevant=url == former)
        store.write_rows("repositories", [{
            "id": self.REVIEWED_REPOSITORY_ID, "url": current, "name": "shared", "github_id": 42,
            "cited_urls": [former], "publication_ids": ["W2"], "automatic_publication_ids": ["W2"],
        }])
        self._write_link_assessment(store, former, [by_url[former], by_url[current]])
        self._publish_groups(db, "first", "second")
        edge = self._mentions()["W2", self.REVIEWED_REPOSITORY_ID]
        with self.subTest(stage="initial"):
            self.assertCountEqual(zip(edge["pdf_id"], edge["source_relevance"], strict=True),
                                  [(reviewed, "positive"), ("W2", "rejected")])
            self.assertCountEqual([(item.citation_url, item.verdict) for item in read_assessments(edge)],
                                  [(former, "positive"), (current, "rejected")])
            self.assertIs(edge["is_relevant"], True)
        _raw_client.merge_publication_nodes_batch([("W2", "W1")])
        self.assertEqual(self._implementing_repositories(), {self.REVIEWED_REPOSITORY_ID})
        deactivate_override(db, "Publication", "W2")
        retained = dict(by_url[current], classification_status="failed", is_relevant=None)
        self._write_link_assessment(store, former, [retained], revoked=[reviewed])
        self._assert_reviewer_pdf_withdrawal_replay(db, expected_code_url=None)
        retained_edge = self._mentions()["W1", self.REVIEWED_REPOSITORY_ID]
        self.assertEqual([(item.citation_url, item.verdict) for item in read_assessments(retained_edge)],
                         [(current, "rejected")])

    @staticmethod
    def _write_link_assessment(
        store: PreparedStore, code_url: str, links: list[dict], *, revoked: list[str] | None = None,
    ) -> None:
        store.write_rows("publications", [{
            "id": "W2", "title": "Paper", "has_code": True, "code_url": json.dumps([code_url]),
            "_processing": {"code_links": {"status": "completed"},
                            "link_relevance": {"status": "failed" if revoked else "completed"}},
        }])
        store.write_rows("repo_links", [{"publication_id": "W2", "links": links, "revoked_pdf_ids": revoked or []}])

    def test_withdrawn_code_evidence_during_failed_reassessment_after_fold(self) -> None:
        import mongomock

        db = mongomock.MongoClient().pauk
        repository_url = "https://github.com/org/shared"
        self._reassess_after_reviewer_pdf_withdrawal(db, repository_url)
        self._assert_reviewer_pdf_withdrawal_replay(db, expected_code_url=None)

    def test_manual_implementation_survives_reviewer_pdf_withdrawal_after_fold(self) -> None:
        import mongomock

        from pauk.graph.overrides import LINK, record_relationship_override

        db = mongomock.MongoClient().pauk
        repository_url = "https://github.com/org/shared"
        self._reassess_after_reviewer_pdf_withdrawal(db, repository_url)
        record_relationship_override(db, "Repository", "IMPLEMENTS", "Publication", self.REVIEWED_REPOSITORY_ID, "W1",
                                     op=LINK, actor="user:editor")
        self._assert_reviewer_pdf_withdrawal_replay(db, expected_code_url=repository_url)

    def test_successful_retry_can_confirm_retained_pdf_after_withdrawal(self) -> None:
        self._assert_successful_retry_after_withdrawal(relevant=True)

    def test_successful_retry_can_reject_retained_pdf_after_withdrawal(self) -> None:
        self._assert_successful_retry_after_withdrawal(relevant=False)

    def _assert_successful_retry_after_withdrawal(self, *, relevant: bool) -> None:
        import mongomock

        from pauk.models import Publication, Repository
        from pauk.models.processing import ProcessingStatus
        from pauk.pipeline.stages.link_relevance import LinkRelevanceStage
        from pauk.storage import RawStore

        db = mongomock.MongoClient().pauk
        repository_url = "https://github.com/org/shared"
        second, config, model = self._reassess_after_reviewer_pdf_withdrawal(db, repository_url)
        self._assert_reviewer_pdf_withdrawal_replay(db, expected_code_url=None)
        model.last_error = None
        model.chat_json.reset_mock()
        model.chat_json.return_value = {
            "is_authors_artifact": relevant, "confidence": 0.9, "reason": "Reassessed the retained PDF."
        }
        LinkRelevanceStage(second, RawStore(db, second.group), config).run()
        model.chat_json.assert_called()
        prompt = model.chat_json.call_args.args[0]
        self.assertIn("External baseline", prompt)
        self.assertNotIn("Authors released this code", prompt)
        [publication] = second.read_models("publications", Publication)
        self.assertEqual(publication.processing["link_relevance"].status, ProcessingStatus.COMPLETED)
        self._refresh_automatic_repository_claims(second, config, repository_url)
        [repository] = second.read_models("repositories", Repository)
        self.assertEqual(repository.automatic_publication_ids, ["W2"] if relevant else [])
        self._assert_reviewer_pdf_withdrawal_replay(
            db, expected_code_url=repository_url if relevant else None, assessed_relevance=relevant,
            groups=("second", "first", "second"),
        )

    def _assert_reviewer_pdf_withdrawal_replay(
        self, db: Database, *, expected_code_url: str | None, assessed_relevance: bool | None = None,
        groups: tuple[str, ...] = ("second", "first", "first", "second"),
    ) -> None:
        repo_id = self.REVIEWED_REPOSITORY_ID
        for group in groups:
            with self.subTest(group=group):
                self._publish_groups(db, group)
                self.assertIsNone(self._node_props("W2"))
                props = self._node_props("W1")
                self.assertIs(props["has_code"], expected_code_url is not None)
                if expected_code_url is None:
                    self.assertNotIn("code_url", props)
                    self.assertEqual(self._implementing_repositories(), set())
                else:
                    self.assertEqual(json.loads(props["code_url"]), [expected_code_url])
                    self.assertEqual(self._implementing_repositories(), {repo_id})
                mentions = self._mentions()
                self.assertEqual(set(mentions), {("W1", repo_id)})
                edge = mentions["W1", repo_id]
                self.assertEqual(edge["pdf_id"], ["W2"])
                self.assertIn("External baseline", edge["context"][0])
                if assessed_relevance is None:
                    self.assertIsNot(edge.get("is_relevant"), True)
                    self.assertNotIn("positive", edge.get("source_relevance", []))
                else:
                    self.assertIs(edge.get("is_relevant"), assessed_relevance)
                    self.assertEqual(edge["source_relevance"], ["positive" if assessed_relevance else "rejected"])

    @staticmethod
    def _implementing_repositories() -> set[str]:
        with _raw_client.driver.session() as session:
            return set(session.run(
                "MATCH (r:Repository)-[:IMPLEMENTS]->(:Publication {id: 'W1'}) RETURN r.id AS id"
            ).value("id"))

    def _reassess_after_reviewer_pdf_withdrawal(self, db: Database, repo_url: str) -> tuple[PreparedStore, Settings, Mock]:
        from pauk.graph.overrides import deactivate_override
        from pauk.models import ClassificationStatus, Publication, RepoLink
        from pauk.models.processing import ProcessingStatus
        from pauk.pipeline.stages.code_links import CodeLinksStage
        from pauk.pipeline.stages.link_relevance import LinkRelevanceStage
        from pauk.storage import RawStore

        second, config, model, reviewed_pdf_id = self._prepare_two_pdfs(db, repo_url)
        raw = RawStore(db, second.group)
        CodeLinksStage(second, raw, config).run()
        self._assert_extracted_pdf_ids(second, repo_url, ["W2", reviewed_pdf_id])
        LinkRelevanceStage(second, raw, config).run()
        self._refresh_automatic_repository_claims(second, config, repo_url)
        self._publish_groups(db, "first", "second")
        _raw_client.merge_publication_nodes_batch([("W2", "W1")])
        self.assertEqual(self._implementing_repositories(), {self.REVIEWED_REPOSITORY_ID})
        self.assertIs(self._node_props("W1")["has_code"], True)
        self.assertEqual(json.loads(self._node_props("W1")["code_url"]), [repo_url])
        self.assertIs(self._mentions()["W1", self.REVIEWED_REPOSITORY_ID]["is_relevant"], True)

        deactivate_override(db, "Publication", "W2")
        CodeLinksStage(second, raw, config).run()
        self._assert_extracted_pdf_ids(second, repo_url, ["W2"])
        model.chat_json.reset_mock(side_effect=True)
        model.chat_json.return_value = None
        model.last_error = "provider timed out"
        LinkRelevanceStage(second, raw, config).run()
        model.chat_json.assert_called()
        self.assertNotIn("Authors released this code", model.chat_json.call_args.args[0])
        [publication] = second.read_models("publications", Publication)
        self.assertEqual(publication.processing["link_relevance"].status, ProcessingStatus.FAILED)
        [row] = second.read_models("repo_links", RepoLink)
        self.assertEqual(row.revoked_pdf_ids, [reviewed_pdf_id])
        [link] = row.links
        self.assertEqual(link.classification_status, ClassificationStatus.FAILED)
        return second, config, model

    @staticmethod
    def _refresh_automatic_repository_claims(store: PreparedStore, config: Settings, repo_url: str) -> None:
        from unittest.mock import patch

        from pauk.pipeline.stages.repositories import RepositoriesStage
        from pauk.storage import RawStore

        with patch("pauk.pipeline.stages.repositories.GitHubClient") as factory:
            factory.return_value.get_repository.return_value = {
                "id": 42, "name": "shared", "html_url": repo_url, "owner": {"login": "org"},
            }
            factory.return_value.has_readme.return_value = True
            RepositoriesStage(store, RawStore(store.db, store.group), config).run()

    def _prepare_two_pdfs(
        self, db: Database, repo_url: str, *, reviewed_url: str | None = None,
    ) -> tuple[PreparedStore, Settings, Mock, str]:
        from unittest.mock import patch

        from pauk.graph.overrides import SET, record_override
        from pauk.models import Publication
        from pauk.storage import PdfStore
        from pauk.urls import approved_pdf_id
        from tests.unit.test_code_links_pdf import _make_pdf_bytes

        temp = self.enterContext(tempfile.TemporaryDirectory())
        config = Settings(data_dir=Path(temp), pdf_crawler_url="", link_relevance_provider="openrouter",
                          openrouter_api_key="test", openrouter_proxy_url="")
        first, second = PreparedStore(db, "first"), PreparedStore(db, "second")
        native_pdf = "https://publisher.org/main.pdf"
        reviewed_pdf = "https://publisher.org/reviewer.pdf"
        first.write_models("publications", [Publication(id="W1", title="Paper")])
        second.write_models("publications", [Publication(id="W2", title="Paper", pdf_urls=[native_pdf])])
        PdfStore(db, config.pdf_dir).save("W2", _make_pdf_bytes(f"External baseline: {repo_url}"),
                                         source_url=native_pdf)
        record_override(db, "Publication", "W2", SET, append_fields={"pdf_urls": [reviewed_pdf]})
        self.enterContext(patch("pauk.pipeline.stages.code_links.download_public_pdf",
                                return_value=_make_pdf_bytes(f"Authors released this code: {reviewed_url or repo_url}")))
        model = Mock(model="test-model", last_usage=None, last_response=None, last_error=None)
        model.chat_json.side_effect = lambda prompt: {
            "is_authors_artifact": "Authors released this code" in prompt,
            "confidence": 0.95,
            "reason": "Based on the source text.",
        }
        self.enterContext(patch("pauk.pipeline.stages.link_relevance.llm_client", return_value=model))
        return second, config, model, approved_pdf_id(reviewed_pdf)

    def _assert_extracted_pdf_ids(self, store: PreparedStore, repo_url: str, pdf_ids: list[str]) -> None:
        from pauk.models import RepoLink

        [row] = store.read_models("repo_links", RepoLink)
        [link] = row.links
        self.assertEqual(link.url, repo_url)
        self.assertEqual({occurrence.pdf_id for occurrence in link.occurrences}, set(pdf_ids))

    def test_withdrawal_filters_mixed_evidence_and_respects_claims_and_legacy_properties(self):
        _raw_client.upsert_nodes_batch("Publication", [("W1", {}), ("W2", {})])
        _raw_client.upsert_nodes_batch("Repository", [("claimed", {"url": "https://github.com/org/claimed"})])
        _raw_client.upsert_nodes_batch("LinkCandidate", [
            ("mixed", {}), ("timed-out", {}), ("short-ids", {}), ("legacy-scalar", {}),
        ])
        attrs = {"pdf_id": ["revoked"], "context": ["withdrawn"]}
        _raw_client.upsert_relationships_batch("Publication", "Repository", "MENTIONS_LINK", [
            ("W1", "claimed", {**attrs, "note": "confirmed"}), ("W2", "claimed", attrs)])
        _raw_client.upsert_relationships_batch("Publication", "LinkCandidate", "MENTIONS_LINK", [
            ("W1", "mixed", {"pdf_id": ["revoked", "other"], "page_number": [1, 7],
                             "context": ["old", "keep"], "context_source": ["reference", "citation"],
                             "reference_label": ["12", "9"], "source_relevance": ["positive", "unknown"],
                             "is_relevant": True, "classification_status": "classified", "llm_reason": "old"}),
            ("W1", "timed-out", {"pdf_id": ["other"]}),
            ("W1", "short-ids", {"pdf_id": ["revoked"], "context": ["old", "unattributed"]}),
            ("W1", "legacy-scalar", {"pdf_id": "revoked", "context": "unattributed"}),
        ])
        graph, sink = self._audited()
        batch = [{"publication_id": "W1", "pdf_ids": ["revoked"], "repository_keys": ["https://github.com/org/claimed"],
                  "candidate_ids": []}]
        self.assertEqual(graph.revoke_mention_pdfs_batch(batch), 3)
        self.assertEqual(graph.revoke_mention_pdfs_batch(batch), 0)
        current = self._mentions()
        self.assertEqual(current["W1", "claimed"]["note"], "confirmed")
        self.assertEqual(current["W1", "claimed"]["context"], [])
        self.assertEqual(current["W2", "claimed"]["context"], ["withdrawn"])
        self.assertEqual(current["W1", "timed-out"]["pdf_id"], ["other"])
        self.assertEqual(current["W1", "short-ids"]["context"], ["unattributed"])
        self.assertEqual(current["W1", "legacy-scalar"]["context"], "unattributed")
        mixed = current["W1", "mixed"]
        self.assertEqual([mixed[k] for k in ("pdf_id", "page_number", "context", "context_source", "reference_label")],
                         [["other"], [7], ["keep"], ["citation"], ["9"]])
        self.assertEqual(mixed["source_relevance"], ["unknown"])
        self.assertTrue({"is_relevant", "classification_status", "llm_reason"}.isdisjoint(mixed))
        self.assertEqual([entry.operation for entry in sink.entries], ["revoke_mention_pdfs"])

    def test_cleanup_keeps_current_targets_and_other_publications(self):
        _raw_client.upsert_nodes_batch("Publication", [("pub1", {}), ("pub2", {})])
        _raw_client.upsert_nodes_batch("Repository", [("keep", {"url": "https://github.com/org/keep"}),
                                                       ("old", {})])
        _raw_client.upsert_nodes_batch("LinkCandidate", [("keep-candidate", {}), ("old-candidate", {})])
        for label, targets in (("Repository", ["keep", "old"]),
                               ("LinkCandidate", ["keep-candidate", "old-candidate"])):
            _raw_client.upsert_relationships_batch("Publication", label, "MENTIONS_LINK", [
                (publication, target, {}) for publication in ("pub1", "pub2") for target in targets
            ])
        audited, sink = self._audited()
        self.assertEqual(audited.sync_mentions_links_batch([
            ("pub1", ["https://github.com/org/keep"], ["keep-candidate"]),
        ]), 2)
        self.assertEqual(audited.sync_mentions_links_batch([("pub1", ["keep"], ["keep-candidate"])]), 0)
        self.assertEqual(audited.sync_mentions_links_batch([("pub1", [], [])]), 2)
        with _raw_client.driver.session() as session:
            self.assertEqual(session.run("MATCH (:Publication {id: 'pub2'})-[r:MENTIONS_LINK]->() "
                                         "RETURN count(r) AS count").single()["count"], 4)
        self.assertEqual([entry.operation for entry in sink.entries], ["sync_mentions_links"] * 2)

    def test_partial_publish_adds_only_confirmed_candidates_and_respects_manual_rejection(self) -> None:
        import mongomock

        from pauk.graph.overrides import record_relationship_override

        db = mongomock.MongoClient().pauk
        store = PreparedStore(db, "current")
        sibling = PreparedStore(db, "sibling")
        accepted, rejected, ambiguous, blocked = [
            f"https://github.com/org/{name}" for name in ("accepted", "rejected", "ambiguous", "blocked")
        ]
        _raw_client.upsert_nodes_batch("Publication", [("W1", {"merged_ids": ["W2"], "has_code": False})])
        _raw_client.upsert_nodes_batch("Repository", [("R1", {"url": blocked, "github_id": 1})])
        record_relationship_override(db, "Repository", "IMPLEMENTS", "Publication", "R1", "W1")
        empty = {"status": "completed_empty"}
        sibling.write_rows("publications", [{"id": "W2", "_processing": {"link_relevance": empty, "code_links": empty}}])
        sibling.write_rows("repo_links", [{"publication_id": "W2", "links": []}])
        complete = {"status": "completed"}
        store.write_rows("publications", [{
            "id": "W1", "has_code": True, "code_url": json.dumps([accepted, blocked]),
            "_processing": {"link_relevance": complete, "code_links": complete},
        }])
        store.write_rows("repo_links", [{"publication_id": "W1", "links": [
            {"url": url, "availability": "not_found", "classification_status": "classified",
             "is_relevant": url != rejected, "occurrences": [{
                 "pdf_id": "W1", "page_number": 2, "context": url,
                 "candidate_urls": [url, accepted] if url == ambiguous else [],
             }]}
            for url in (accepted, rejected, ambiguous, blocked)
        ]}])
        for _ in range(2):
            self._publish_groups(db, "current")
            self.assertTrue(self._mentions()["W1", accepted]["is_relevant"])
            self.assertTrue(self._node_props("W1")["has_code"])
            self.assertEqual(json.loads(self._node_props("W1")["code_url"]), [accepted])
            self.assertEqual(_raw_client.fetch_relationship_pairs("Repository", "IMPLEMENTS", "Publication"), set())


class SyncImplementsIntegrationTest(Neo4jIntegrationTestCase):
    def test_withdrawn_last_pdf_source_clears_automatic_claim_across_repeated_group_loads(self):
        import mongomock

        from pauk.graph.jsonl_loader import load_prepared_rows
        from pauk.graph.overrides import SET, deactivate_override, record_override
        from pauk.storage import PreparedStore
        from pauk.urls import approved_pdf_id

        db = mongomock.MongoClient().pauk
        w1, w2 = PreparedStore(db, "W1"), PreparedStore(db, "W2")
        obsolete = "https://github.com/org/obsolete"
        independent = "https://github.com/org/independent"
        manual = "https://github.com/org/manual"
        mentioned = "https://github.com/org/mentioned-only"
        manual_claim = ("Repository", "IMPLEMENTS", "Publication", "manual", "W1")
        pdf_url = "https://publisher.org/approved.pdf"
        pdf_id = approved_pdf_id(pdf_url)
        record_override(db, "Publication", "W2", SET, append_fields={"pdf_urls": [pdf_url]})

        def publication(publication_id: str, urls: list[str], link_status: str = "completed") -> dict:
            return {
                "id": publication_id,
                "title": "Paper",
                "has_code": bool(urls),
                "code_url": json.dumps(urls) if urls else None,
                "_processing": {
                    "code_links": {"status": "completed"},
                    "link_relevance": {"status": link_status},
                },
            }

        def repository(repository_id: str, url: str, publication_ids: list[str]) -> dict:
            return {"id": repository_id, "name": repository_id, "url": url,
                    "publication_ids": publication_ids,
                    "_processing": {"repositories": {"status": "completed"}}}

        def link(url: str, pdf_id: str, relevant: bool = True) -> dict:
            return {"url": url, "classification_status": "classified", "is_relevant": relevant,
                    "occurrences": [{"pdf_id": pdf_id, "context": "source", "page_number": 1,
                                     "source": "pdf_text"}]}

        w1.write_rows("publications", [publication("W1", [obsolete, independent])])
        w1.write_rows("repositories", [
            repository("obsolete", obsolete, ["W1"]),
            repository("independent", independent, ["W1"]),
            repository("manual", manual, []),
            repository("mentioned-only", mentioned, []),
        ])
        w1.write_rows("repo_links", [{"publication_id": "W1", "links": [
            link(obsolete, pdf_id), link(independent, "W1"), link(mentioned, "W1", relevant=False),
        ]}])
        w2.write_rows("publications", [publication("W2", [obsolete])])
        w2.write_rows("repositories", [repository("obsolete", obsolete, ["W2"])])
        w2.write_rows("repo_links", [{"publication_id": "W2", "links": [link(obsolete, pdf_id)]}])

        def publish(store: PreparedStore) -> None:
            rows = {f"{entity}.jsonl": list(store.read_rows(entity))
                    for entity in ("publications", "repositories", "repo_links")}
            load_prepared_rows(_raw_client, rows, claimed_relationships={manual_claim}, prepared=store)

        def implemented_ids() -> set[str]:
            with _raw_client.driver.session() as session:
                return set(session.run(
                    "MATCH (repository:Repository)-[:IMPLEMENTS]->(:Publication {id: 'W1'}) "
                    "RETURN repository.id AS id ORDER BY id"
                ).value("id"))

        publish(w1)
        publish(w2)
        _raw_client.merge_publication_nodes_batch([("W2", "W1")])
        _raw_client.upsert_relationships_batch(
            "Repository", "Publication", "IMPLEMENTS", [("manual", "W1", {})],
        )
        self.assertEqual(implemented_ids(), {"obsolete", "independent", "manual"})
        deactivate_override(db, "Publication", "W2")

        w2.write_rows("publications", [publication("W2", [], "completed_empty")])
        w2.write_rows("repositories", [repository("obsolete", obsolete, ["W2"])])
        w2.write_rows("repo_links", [{"publication_id": "W2", "links": [], "revoked_pdf_ids": [pdf_id]}])
        publish(w2)

        for _ in range(2):
            publish(w1)
            implemented = implemented_ids()
            self.assertEqual(implemented, {"independent", "manual"})
            props = self._node_props("W1")
            self.assertTrue(props["has_code"])
            self.assertCountEqual(json.loads(props["code_url"]), [independent, manual])
            self.assertNotIn("mentioned-only", implemented)

    def _seed_folded_approved_code(self) -> tuple[str, str]:
        from pauk.urls import approved_pdf_id

        url = "https://github.com/org/from-approved-pdf"
        pdf_id = approved_pdf_id("https://publisher.org/approved.pdf")
        _raw_client.upsert_nodes_batch("Publication", [
            ("W1", {"has_code": True, "code_url": json.dumps([url])}), ("W2", {}),
        ])
        _raw_client.upsert_nodes_batch("Repository", [("repo", {"url": url})])
        _raw_client.upsert_relationships_batch("Repository", "Publication", "IMPLEMENTS", [("repo", "W2", {})])
        _raw_client.upsert_relationships_batch("Publication", "Repository", "MENTIONS_LINK", [
            ("W2", "repo", {"pdf_id": [pdf_id], "context": ["evidence"], "page_number": [1],
                            "context_source": ["pdf_text"], "is_relevant": True}),
        ])
        _raw_client.merge_publication_nodes_batch([("W2", "W1")])
        return url, pdf_id

    def _author_code_state(self) -> tuple[bool, str | None, int, int]:
        with _raw_client.driver.session() as session:
            record = session.run("""
                MATCH (p:Publication {id: 'W1'})
                RETURN p.has_code AS has_code, p.code_url AS code_url,
                       COUNT { (:Repository)-[:IMPLEMENTS]->(p) } AS implementations,
                       COUNT { (p)-[:MENTIONS_LINK]->(:Repository) } AS mentions
            """).single()
        return record["has_code"], record["code_url"], record["implementations"], record["mentions"]

    def test_interrupted_alias_pdf_withdrawal_updates_canonical_article_on_retry(self) -> None:
        from unittest.mock import patch

        from neo4j import ManagedTransaction

        from pauk.graph.jsonl_loader import load_prepared_rows

        url, pdf_id = self._seed_folded_approved_code()
        graph, sink = self._audited()
        rows = {
            "publications.jsonl": [{"id": "W2", "_processing": {"code_links": {"status": "completed_empty"}}}],
            "repo_links.jsonl": [{"publication_id": "W2", "links": [], "revoked_pdf_ids": [pdf_id]}],
        }
        original = ManagedTransaction.run

        def fail_after_mention_cleanup(tx, query, *args, **kwargs):
            result = original(tx, query, *args, **kwargs)
            if "any(pdf IN pdfs WHERE pdf IN row.pdf_ids)" in str(query):
                result.consume()
                raise RuntimeError("interrupted inside PDF withdrawal")
            return result

        with (
            patch.object(ManagedTransaction, "run", fail_after_mention_cleanup),
            self.assertRaisesRegex(RuntimeError, "interrupted inside PDF withdrawal"),
        ):
            load_prepared_rows(graph, rows)
        self.assertEqual(self._author_code_state(), (True, json.dumps([url]), 1, 1))
        self.assertFalse(any(entry.operation == "revoke_mention_pdfs" for entry in sink.entries))

        for _ in range(2):
            load_prepared_rows(graph, rows)
            self.assertEqual(self._author_code_state(), (False, None, 0, 0))
        self.assertEqual(sum(entry.operation == "revoke_mention_pdfs" for entry in sink.entries), 1)
        self.assertEqual(sum(entry.entity_id == "repo -> W1" and entry.change_kind == "deleted"
                             for entry in sink.entries), 1)

    def test_only_relationships_outside_the_confirmed_set_are_deleted(self):
        _raw_client.upsert_nodes_batch("Publication", [("pub1", {})])
        _raw_client.upsert_nodes_batch("Repository", [
            ("authors-repo", {"url": "https://github.com/org/authors-repo"}),
            ("dependency", {"url": "https://github.com/org/dependency"}),
        ])
        _raw_client.upsert_relationships_batch(
            "Repository",
            "Publication",
            "IMPLEMENTS",
            [("authors-repo", "pub1", {}), ("dependency", "pub1", {})],
        )
        audited, sink = self._audited()

        removed = audited.sync_implements_relationships_batch([
            ("pub1", ["authors-repo"]),
        ])

        self.assertEqual(removed, 1)
        with _raw_client.driver.session() as session:
            repositories = session.run(
                "MATCH (repository:Repository)-[:IMPLEMENTS]->(:Publication {id: 'pub1'}) "
                "RETURN repository.id AS id ORDER BY id"
            ).value("id")
        self.assertEqual(repositories, ["authors-repo"])
        [entry] = sink.entries
        self.assertEqual(entry.operation, "sync_implements_relationships")


class NullPropertyRemovalIntegrationTest(Neo4jIntegrationTestCase):
    def test_set_map_null_removes_stale_node_and_relationship_properties(self):
        _raw_client.upsert_nodes_batch("Publication", [(
            "pub1",
            {"code_url": '["https://github.com/org/repo"]'},
        )])
        _raw_client.upsert_nodes_batch("Repository", [(
            "repo1",
            {"url": "https://github.com/org/repo"},
        )])
        _raw_client.upsert_relationships_batch(
            "Publication",
            "Repository",
            "MENTIONS_LINK",
            [("pub1", "repo1", {"is_relevant": True})],
        )

        _raw_client.upsert_nodes_batch("Publication", [("pub1", {"code_url": None})])
        _raw_client.upsert_relationships_batch(
            "Publication",
            "Repository",
            "MENTIONS_LINK",
            [("pub1", "repo1", {"is_relevant": None})],
        )

        publication = self._node_props("pub1")
        self.assertNotIn("code_url", publication)
        with _raw_client.driver.session() as session:
            relationship = session.run(
                "MATCH (:Publication {id: 'pub1'})-[r:MENTIONS_LINK]->"
                "(:Repository {id: 'repo1'}) RETURN properties(r) AS props"
            ).single()["props"]
        self.assertNotIn("is_relevant", relationship)


class JSONLAuditSinkIntegrationTest(Neo4jIntegrationTestCase):
    def test_end_to_end_write_produces_valid_jsonl(self):
        with tempfile.TemporaryDirectory() as tmp:
            sink = JSONLAuditSink(Path(tmp) / "audit.jsonl")
            audited = AuditedNeo4jClient(_raw_client, sink)
            with actor_context("user:integration", source="pytest"):
                audited.upsert_nodes_batch("Department", [("d1", {"name": "CS"})])

            lines = (Path(tmp) / "audit.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 1)
            record = json.loads(lines[0])
            self.assertEqual(record["actor"], "user:integration")
            self.assertEqual(record["source"], "pytest")
            self.assertEqual(record["entity_id"], "d1")
            self.assertEqual(record["change_kind"], "created")
            self.assertEqual(record["diff"], {"id": [None, "d1"], "name": [None, "CS"]})


class ActorContextIntegrationTest(Neo4jIntegrationTestCase):
    def test_nested_actor_context_survives_real_driver_calls(self):
        audited, sink = self._audited()
        with actor_context("etl-pipeline", source="jsonl_loader"):
            with actor_context("user:bob", source="admin-ui"):
                audited.upsert_nodes_batch("Department", [("d1", {"name": "CS"})])
            audited.upsert_nodes_batch("Department", [("d2", {"name": "Math"})])

        inner, outer = sink.entries
        self.assertEqual(inner.actor, "user:bob")
        self.assertEqual(inner.source, "admin-ui")
        self.assertEqual(outer.actor, "etl-pipeline")
        self.assertEqual(outer.source, "jsonl_loader")


class PublicationCodeWithdrawalIntegrationTest(Neo4jIntegrationTestCase):
    A = "https://github.com/org/a"
    B = "https://github.com/org/b"

    def test_candidate_withdrawal_clears_its_code_url_during_pending_assessment(self) -> None:
        from pauk.graph.jsonl_loader import load_prepared_rows

        _raw_client.upsert_nodes_batch("Publication", [
            ("W1", {"has_code": True, "code_url": json.dumps([self.A, self.B])}),
        ])
        _raw_client.upsert_nodes_batch("LinkCandidate", [(self.A, {"url": self.A})])
        _raw_client.upsert_nodes_batch("Repository", [(self.A, {"url": self.B})])
        _raw_client.upsert_relationships_batch("Repository", "Publication", "IMPLEMENTS", [(self.A, "W1", {})])
        _raw_client.upsert_relationships_batch("Publication", "LinkCandidate", "MENTIONS_LINK", [
            ("W1", self.A, {"pdf_id": ["approved-X"], "page_number": [1], "context": ["code"], "is_relevant": True}),
        ])
        load_prepared_rows(_raw_client, {
            "publications.jsonl": [{"id": "W1", "has_code": False, "code_url": None,
                                    "_processing": {"link_relevance": {"status": "not_started"}}}],
            "repo_links.jsonl": [{"publication_id": "W1", "links": [], "revoked_pdf_ids": ["approved-X"]}],
        })
        self.assertEqual(_raw_client.fetch_relationship_pairs("Publication", "MENTIONS_LINK", "LinkCandidate"), set())
        self.assertEqual(_raw_client.fetch_relationship_pairs("Repository", "IMPLEMENTS", "Publication"), {(self.A, "W1")})
        props = self._node_props("W1")
        self.assertTrue(props["has_code"])
        self.assertEqual(json.loads(props["code_url"]), [self.B])

    def test_reassessment_and_withdrawal_do_not_restore_a_rejected_code_url(self) -> None:
        from pauk.graph.jsonl_loader import load_prepared_rows

        _raw_client.upsert_nodes_batch("Publication", [
            ("W1", {"has_code": True, "code_url": json.dumps([self.A, self.B])}),
        ])
        repos = [{"id": "R1", "url": self.A}, {"id": "R2", "url": self.B}]
        _raw_client.upsert_nodes_batch("Repository", [(row["id"], {"url": row["url"]}) for row in repos])
        _raw_client.upsert_relationships_batch("Repository", "Publication", "IMPLEMENTS", [
            ("R1", "W1", {}), ("R2", "W1", {}),
        ])
        _raw_client.upsert_relationships_batch("Publication", "Repository", "MENTIONS_LINK", [
            ("W1", "R1", {"pdf_id": ["approved-X"], "page_number": [1], "context": ["code"], "is_relevant": True}),
            ("W1", "R2", {"pdf_id": ["W1"], "page_number": [2], "context": ["other"], "is_relevant": True}),
        ])
        state = {"status": "completed"}
        load_prepared_rows(_raw_client, {
            "publications.jsonl": [{"id": "W1", "has_code": False, "code_url": None,
                                    "_processing": {"link_relevance": state, "code_links": state}}],
            "repo_links.jsonl": [{"publication_id": "W1", "revoked_pdf_ids": ["approved-X"], "links": [{
                "url": self.B, "classification_status": "classified", "is_relevant": False,
                "occurrences": [{"pdf_id": "W1", "context": "other", "page_number": 2}],
            }]}],
        }, repository_references=repos)
        self.assertEqual(_raw_client.fetch_relationship_pairs("Repository", "IMPLEMENTS", "Publication"), set())
        props = self._node_props("W1")
        self.assertFalse(props["has_code"])
        self.assertNotIn("code_url", props)

    def test_withdrawing_one_address_preserves_an_independent_confirmation_of_the_same_repository(self) -> None:
        from pauk.graph.jsonl_loader import load_prepared_rows

        repo = {"id": "R1", "name": "b", "url": self.B, "github_id": 1, "cited_urls": [self.A],
                "publication_ids": ["W1"], "automatic_publication_ids": ["W1"]}
        links = [{"url": url, "repository_github_id": 1, "classification_status": "classified", "is_relevant": True,
                  "occurrences": [{"pdf_id": pdf_id, "context": url, "page_number": 2}]}
                 for url, pdf_id in [(self.A, "approved-X"), (self.B, "W1")]]
        state = {"status": "completed"}
        load_prepared_rows(_raw_client, {
            "publications.jsonl": [{"id": "W1", "has_code": True, "code_url": json.dumps([self.A, self.B]),
                                    "_processing": {"link_relevance": state, "code_links": state}}],
            "repo_links.jsonl": [{"publication_id": "W1", "links": links}],
            "repositories.jsonl": [repo],
        })
        for _ in range(2):
            load_prepared_rows(_raw_client, {
                "publications.jsonl": [{"id": "W1", "has_code": False, "code_url": None,
                                        "_processing": {"link_relevance": {"status": "failed"}}}],
                "repo_links.jsonl": [{"publication_id": "W1", "links": links[1:], "revoked_pdf_ids": ["approved-X"]}],
            }, repository_references=[repo])
            self.assertEqual(_raw_client.fetch_relationship_pairs("Repository", "IMPLEMENTS", "Publication"), {("R1", "W1")})
            self.assertEqual(json.loads(self._node_props("W1")["code_url"]), [self.B])

    def test_partial_publication_adds_both_confirmed_addresses_but_only_for_existing_edges(self) -> None:
        from pauk.graph.jsonl_loader import load_prepared_rows

        other = "https://github.com/org/other"
        absent = "https://github.com/org/absent"
        _raw_client.upsert_nodes_batch("Publication", [
            ("W1", {"merged_ids": ["W2"], "has_code": True, "code_url": json.dumps([other])}),
        ])
        state = {"status": "completed"}
        rows = {
            "publications.jsonl": [{"id": "W1", "has_code": True, "code_url": json.dumps([self.A, self.B, absent]),
                                    "_processing": {"link_relevance": state, "code_links": state}}],
            "repo_links.jsonl": [{"publication_id": "W1", "links": [
                {"url": url, "classification_status": "classified", "is_relevant": True,
                 "repository_github_id": github_id, "occurrences": [{"pdf_id": "W1", "context": url}]}
                for url, github_id in [(self.A, 1), (self.B, 1), (absent, 2)]
            ]}],
            "repositories.jsonl": [
                {"id": "R1", "name": "b", "url": self.B, "github_id": 1, "cited_urls": [self.A],
                 "publication_ids": ["W1"], "automatic_publication_ids": ["W1"]},
                {"id": "R2", "name": "absent", "url": absent, "github_id": 2, "publication_ids": []},
            ],
        }
        for _ in range(2):
            load_prepared_rows(_raw_client, rows)
            self.assertCountEqual(json.loads(self._node_props("W1")["code_url"]), [other, self.A, self.B])


if __name__ == "__main__":
    unittest.main()
