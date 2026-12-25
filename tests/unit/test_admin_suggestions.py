"""Unit tests for agent link suggestion moderation routes (`/suggestions`)."""

import json
import unittest
from typing import Any
from unittest.mock import patch

import mongomock
from fastapi.testclient import TestClient
from neo4j.exceptions import Neo4jError, ServiceUnavailable, SessionExpired
from neo4j.time import DateTime
from pymongo.errors import AutoReconnect, WriteConcernError

from pauk.admin import decision_routes, decisions, deps
from pauk.admin.app import build
from pauk.admin.auth import COOKIE, SESSIONS, create_user, session_key
from pauk.graph.implementation_edits import ImplementationWriteUncertain
from pauk.graph.jsonl_loader import load_prepared_rows
from pauk.graph.overrides import COLLECTION as OVERRIDES
from pauk.graph.overrides import (
    CREATE,
    DELETE,
    LINK,
    SET,
    DecisionWriteUncertain,
    active_overrides,
    apply_overrides,
    claimed_relationships,
    deactivate_override,
    deactivate_relationship_override,
    record_override,
    record_relationship_override,
    tombstoned_relationships,
)
from pauk.jobs.locks import Busy, held
from pauk.jobs.models import GRAPH
from pauk.settings import Settings
from pauk.storage import link_suggestions
from tests.support.graph import FakePanelGraph
from tests.support.recording_graph import RecordingNeo4jClient


class AdminSuggestionsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.db = mongomock.MongoClient()["pauk_admin_suggestions_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        create_user(self.db, "adminuser", "hunter2", role="admin")
        create_user(self.db, "guest", "hunter2", role="viewer")
        self.graph = FakePanelGraph()
        self.graph.add("Publication", "W1", title="Paper One", doi="10.1234/w1", year=2025, pdf_urls=[])
        self.graph.add(
            "Publication",
            "W2",
            title="Paper Two",
            merged_ids=["W2_OLD"],
            pdf_urls=["https://example.org/already.pdf"],
        )
        self.graph.add("Repository", "r-existing", url="https://github.com/org/existing", name="existing")

        app = build(Settings(), self.db)
        app.dependency_overrides[deps.graph_for] = lambda: self.graph
        app.dependency_overrides[deps.graph_if_up] = lambda: self.graph
        self.client = TestClient(app, follow_redirects=False)
        self.addCleanup(self.client.close)

    def sign_in(self, login: str = "roman") -> str:
        self.client.post("/login", data={"login": login, "password": "hunter2"})
        token = self.client.cookies[COOKIE]
        return self.db[SESSIONS].find_one({"_id": session_key(token)})["csrf"]

    def test_auth_viewer_restrictions_csrf_and_dashboard_wiring(self) -> None:
        self.assertEqual(self.client.get("/suggestions").status_code, 401)
        s = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_id="r-existing",
            rationale="Found code reference in paper.",
        )

        guest_csrf = self.sign_in("guest")
        page = self.client.get("/suggestions")
        self.assertEqual(page.status_code, 200)
        self.assertIn("от агента (требует проверки)", page.text)
        self.assertNotIn("·", page.text)
        self.assertNotIn("/approve", page.text)
        self.assertEqual(
            self.client.post(f"/suggestions/{s['suggestion_id']}/approve", data={"csrf": guest_csrf}).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(f"/suggestions/{s['suggestion_id']}/reject", data={"csrf": guest_csrf}).status_code,
            403,
        )

        self.sign_in("roman")
        self.assertEqual(
            self.client.post(f"/suggestions/{s['suggestion_id']}/approve", data={"csrf": "bad"}).status_code,
            403,
        )
        home = self.client.get("/")
        self.assertEqual(home.status_code, 200)
        self.assertIn('href="/suggestions"', home.text)
        self.assertIn("Предложения по связям", home.text)

    def _approve_with_interrupted_status(self, csrf: str, relation: str, **reference: str) -> str:
        sid = link_suggestions.submit(
            self.db, publication_id="W1", proposed_relation=relation, rationale="Check the source.", **reference,
        )["suggestion_id"]
        with patch.object(link_suggestions, "complete_approval", side_effect=AutoReconnect("down")):
            response = self.client.post(f"/suggestions/{sid}/approve", data={"csrf": csrf})
        self.assertEqual(response.status_code, 503)
        self.assertTrue(link_suggestions.get(self.db, sid)["needs_recovery"])
        return sid

    def test_missing_repository_id_never_substitutes_another_owner_of_the_same_url(self) -> None:
        csrf = self.sign_in()
        for relation in (link_suggestions.NOT_IMPLEMENTS, link_suggestions.IMPLEMENTS, link_suggestions.MENTIONS):
            with self.subTest(relation=relation):
                url = f"https://github.com/org/{relation}"
                self.graph.add("Repository", "original", url=url, github_id=1)
                sid = link_suggestions.submit(
                    self.db, publication_id="W1", proposed_relation=relation, repository_id="original",
                    repository_url=url, rationale="Submitted before address reuse.",
                )["suggestion_id"]
                self.graph.nodes.pop(("Repository", "original"))
                other = f"new-{relation}"
                self.graph.add("Repository", other, name=other, url=url, github_id=2)
                edge = ("Repository", "IMPLEMENTS", "Publication", other, "W1")
                linked = relation == link_suggestions.NOT_IMPLEMENTS
                if linked:
                    self.graph.relationships[edge] = {}
                paper = self.graph.nodes["Publication", "W1"]
                paper.update(has_code=linked, code_url=json.dumps([url]) if linked else None)
                before = dict(paper)
                response = self.client.post(f"/suggestions/{sid}/approve", data={"csrf": csrf})
                self.assertEqual(edge in self.graph.relationships, linked)
                self.assertEqual(paper, before)
                self.assertNotIn(("Publication", "MENTIONS_LINK", "Repository", "W1", url), self.graph.relationships)
                self.assertEqual(self.db[OVERRIDES].count_documents({"active": True}), 0)
                self.assertIn("problem=", response.headers["location"])
                self.assertEqual(link_suggestions.get(self.db, sid)["status"], link_suggestions.PENDING)

    def test_recover_candidate_after_a_repository_appears_cannot_allow_rejection(self) -> None:
        csrf = self.sign_in()
        url = "https://github.com/org/appeared"
        sid = self._approve_with_interrupted_status(csrf, link_suggestions.MENTIONS, repository_url=url, quote="cited")
        second = link_suggestions.submit(
            self.db, publication_id="W1", proposed_relation=link_suggestions.IMPLEMENTS,
            repository_url=url, rationale="The paper releases this code.",
        )["suggestion_id"]
        self.assertIn("done=approved", self.client.post(
            f"/suggestions/{second}/approve", data={"csrf": csrf},
        ).headers["location"])
        recovered = self.client.post(f"/suggestions/{sid}/recover", data={"csrf": csrf})
        rejected = self.client.post(f"/suggestions/{sid}/reject", data={"csrf": csrf})
        self.assertIn("done=recovered_approved", recovered.headers["location"])
        self.assertIn("problem=", rejected.headers["location"])
        row = link_suggestions.get(self.db, sid)
        self.assertEqual(row["status"], link_suggestions.APPROVED)
        self.assertEqual(row["applied_effect"]["action"], "mentions_candidate")
        self.assertEqual(row["applied_effect"]["candidate_id"], url)
        self.assertEqual(self.db[OVERRIDES].count_documents({"active": True, "applied_suggestion_ids": sid}), 2)

    def _assert_still_applying(self, sid: str, csrf: str) -> None:
        for action in ("recover", "reject"):
            response = self.client.post(f"/suggestions/{sid}/{action}", data={"csrf": csrf})
            self.assertIn("problem=", response.headers["location"])
        row = link_suggestions.get(self.db, sid)
        self.assertEqual(row["status"], link_suggestions.APPLYING)
        self.assertTrue(row["needs_recovery"])

    def test_ambiguous_publication_or_repository_alias_never_selects_an_arbitrary_node(self) -> None:
        csrf = self.sign_in()
        for key in ("first", "second"):
            self.graph.add("Publication", key, merged_ids=["old-paper"])
            self.graph.add("Repository", key, url=f"https://github.com/org/{key}", merged_ids=["old-repo"])
        for paper, repo in (("old-paper", "r-existing"), ("W1", "old-repo")):
            with self.subTest(paper=paper, repo=repo):
                sid = link_suggestions.submit(
                    self.db, publication_id=paper, proposed_relation=link_suggestions.IMPLEMENTS,
                    repository_id=repo, rationale="Check a merged target.",
                )["suggestion_id"]
                response = self.client.post(f"/suggestions/{sid}/approve", data={"csrf": csrf})
                self.assertIn("problem=", response.headers["location"])
                self.assertEqual(link_suggestions.get(self.db, sid)["status"], link_suggestions.PENDING)
        self.assertFalse(self.graph.relationships)
        self.assertEqual(self.db[OVERRIDES].count_documents({}), 0)

    def test_ambiguous_alias_during_recovery_cannot_prove_absence_of_a_graph_write(self) -> None:
        csrf = self.sign_in()
        url = "https://example.org/article.pdf"
        for relation, reference in (
            (link_suggestions.FULL_TEXT, {"evidence_url": url}),
            (link_suggestions.IMPLEMENTS, {"repository_id": "old-repo"}),
        ):
            with self.subTest(relation=relation):
                paper = "old-paper" if relation == link_suggestions.FULL_TEXT else "W1"
                sid = link_suggestions.submit(
                    self.db, publication_id=paper, proposed_relation=relation, rationale="Interrupted approval.", **reference,
                )["suggestion_id"]
                claimed = link_suggestions.claim_for_apply(self.db, sid, "editor")
                link_suggestions.mark_needs_recovery(self.db, sid, claimed["apply_token"])
                for key in ("first", "second"):
                    self.graph.add("Publication", key, merged_ids=["old-paper"], pdf_urls=[url])
                    self.graph.add("Repository", key, url=f"https://github.com/org/{key}", merged_ids=["old-repo"])
                self.graph.relationships["Repository", "IMPLEMENTS", "Publication", "first", "W1"] = {}
                self._assert_still_applying(sid, csrf)

    def test_missing_pin_is_visible_and_cannot_create_a_new_node(self) -> None:
        csrf = self.sign_in()
        url = "https://github.com/org/deleted"
        for relation in (link_suggestions.IMPLEMENTS, link_suggestions.MENTIONS):
            sid = link_suggestions.submit(
                self.db, publication_id="W1", proposed_relation=relation, repository_id="gone",
                repository_url=url, rationale="Repository used to exist.",
            )["suggestion_id"]
            response = self.client.post(f"/suggestions/{sid}/approve", data={"csrf": csrf})
            self.assertIn("problem=", response.headers["location"])
        page = self.client.get("/suggestions").text
        self.assertIn("репозиторий с указанным ID не найден", page)
        self.assertIn("disabled>Одобрить", page)
        self.assertNotIn(("Repository", "github_org_deleted"), self.graph.nodes)
        self.assertNotIn(("LinkCandidate", url), self.graph.nodes)

    def test_repository_pin_follows_merge_even_when_a_different_node_owns_the_url(self) -> None:
        csrf = self.sign_in()
        url = "https://github.com/org/old"
        self.graph.add("Repository", "other", url=url)
        self.graph.nodes["Repository", "r-existing"]["merged_ids"] = ["old"]
        sid = self._approve_with_interrupted_status(
            csrf, link_suggestions.IMPLEMENTS, repository_id="old", repository_url=url,
        )
        self.assertIn("done=recovered_approved", self.client.post(
            f"/suggestions/{sid}/recover", data={"csrf": csrf},
        ).headers["location"])
        self.assertIn(("Repository", "IMPLEMENTS", "Publication", "r-existing", "W1"), self.graph.relationships)
        self.assertNotIn(("Repository", "IMPLEMENTS", "Publication", "other", "W1"), self.graph.relationships)
        self.assertEqual(link_suggestions.get(self.db, sid)["applied_effect"]["repository_id"], "r-existing")

    def test_candidate_recovery_under_ambiguous_url_after_publication_merge(self) -> None:
        csrf = self.sign_in()
        url = "https://github.com/org/aliased"
        sid = self._approve_with_interrupted_status(csrf, link_suggestions.MENTIONS, repository_url=url, quote="cited")
        self.db[link_suggestions.COLLECTION].update_one({"_id": sid}, {"$unset": {"apply_target": ""}})
        self.graph.nodes.pop(("Publication", "W1"))
        self.graph.nodes["Publication", "W2"]["merged_ids"].append("W1")
        key = ("Publication", "MENTIONS_LINK", "LinkCandidate")
        self.graph.relationships[*key, "W2", url] = self.graph.relationships.pop((*key, "W1", url))
        self.graph.add("Repository", "first", url=url)
        self.graph.add("Repository", "second", url="https://github.com/org/second", cited_urls=[url])
        response = self.client.post(f"/suggestions/{sid}/recover", data={"csrf": csrf})
        self.assertIn("done=recovered_approved", response.headers["location"])
        effect = link_suggestions.get(self.db, sid)["applied_effect"]
        self.assertEqual(effect["publication_id"], "W2")
        self.assertEqual(effect["action"], "mentions_candidate")

    def test_candidate_orphan_and_unreachable_decisions_block_rejection(self) -> None:
        csrf = self.sign_in()
        url = "https://github.com/org/orphan"
        sid = self._approve_with_interrupted_status(csrf, link_suggestions.MENTIONS, repository_url=url)
        self.graph.add("Repository", "other", url=url)
        self.graph.relationships.pop(("Publication", "MENTIONS_LINK", "LinkCandidate", "W1", url))
        self._assert_still_applying(sid, csrf)
        self.graph.nodes.pop(("Publication", "W1"))
        self._assert_still_applying(sid, csrf)

    def test_graph_only_quote_does_not_inherit_the_previous_mention_decision(self) -> None:
        csrf = self.sign_in()
        for label in ("Repository", "LinkCandidate"):
            with self.subTest(label=label):
                url = "https://github.com/org/" + ("existing" if label == "Repository" else "new")
                first = link_suggestions.submit(
                    self.db, publication_id="W1", proposed_relation=link_suggestions.MENTIONS,
                    repository_url=url, rationale="Initial evidence.", quote="first",
                )["suggestion_id"]
                self.assertIn("done=approved", self.client.post(
                    f"/suggestions/{first}/approve", data={"csrf": csrf},
                ).headers["location"])
                second = link_suggestions.submit(
                    self.db, publication_id="W1", proposed_relation=link_suggestions.MENTIONS,
                    repository_url=url, rationale="Additional evidence.", quote="second",
                )["suggestion_id"]
                with patch("pauk.admin.suggestion_routes.record_relationship_override",
                           side_effect=DecisionWriteUncertain("lost acknowledgement")):
                    response = self.client.post(f"/suggestions/{second}/approve", data={"csrf": csrf})
                self.assertEqual(response.status_code, 503)
                edge = self.graph.relationships["Publication", "MENTIONS_LINK", label, "W1", url]
                self.assertEqual(edge["manual_evidence"], ["first", "second"])
                self._assert_still_applying(second, csrf)
                edge["manual_evidence"] = ["first"]
                recovered = self.client.post(f"/suggestions/{second}/recover", data={"csrf": csrf})
                self.assertIn("done=recovered_pending", recovered.headers["location"])

    def test_graph_only_creation_blocks_rejection_until_the_node_is_gone(self) -> None:
        csrf = self.sign_in()
        for relation, label in ((link_suggestions.IMPLEMENTS, "Repository"), (link_suggestions.MENTIONS, "LinkCandidate")):
            with self.subTest(label=label):
                url = f"https://github.com/org/{relation}"
                sid = link_suggestions.submit(
                    self.db, publication_id="W1", proposed_relation=relation, repository_url=url,
                    rationale="A new target.",
                )["suggestion_id"]
                with patch("pauk.admin.suggestion_routes.record_override",
                           side_effect=DecisionWriteUncertain("lost acknowledgement")):
                    response = self.client.post(f"/suggestions/{sid}/approve", data={"csrf": csrf})
                self.assertEqual(response.status_code, 503)
                self.assertEqual(self.db[OVERRIDES].count_documents({}), 0)
                self._assert_still_applying(sid, csrf)
                self.graph.nodes.pop((label, url if label == "LinkCandidate" else "github_org_implements"))
                recovered = self.client.post(f"/suggestions/{sid}/recover", data={"csrf": csrf})
                self.assertIn("done=recovered_pending", recovered.headers["location"])
                self.assertNotIn("apply_target", link_suggestions.get(self.db, sid))

    def test_node_creation_preserves_a_manual_deletion(self) -> None:
        csrf = self.sign_in()
        for relation, label in ((link_suggestions.IMPLEMENTS, "Repository"), (link_suggestions.MENTIONS, "LinkCandidate")):
            with self.subTest(label=label):
                url = f"https://github.com/org/{relation}"
                node_id = url if label == "LinkCandidate" else "github_org_implements"
                record_override(self.db, label, node_id, DELETE, {}, actor="user:roman", snapshot={"url": url})
                before = self.db[OVERRIDES].find_one({"target_id": node_id})
                self.assertIsNotNone(before)
                sid = link_suggestions.submit(
                    self.db, publication_id="W1", proposed_relation=relation, repository_url=url,
                    rationale="A deleted target.",
                )["suggestion_id"]
                response = self.client.post(f"/suggestions/{sid}/approve", data={"csrf": csrf})
                self.assertIn("problem=", response.headers["location"])
                self.assertEqual(self.db[OVERRIDES].find_one({"target_id": node_id}), before)
                self.assertNotIn((label, node_id), self.graph.nodes)

    def test_generated_id_fits_the_mcp_reader_limit(self) -> None:
        csrf = self.sign_in()
        url = "https://github.com/owner/" + "x" * 245
        sid = link_suggestions.submit(
            self.db, publication_id="W1", proposed_relation=link_suggestions.IMPLEMENTS,
            repository_url=url, rationale="Repository with a long name.",
        )["suggestion_id"]
        response = self.client.post(f"/suggestions/{sid}/approve", data={"csrf": csrf})
        self.assertIn("done=approved", response.headers["location"])
        repo_id = link_suggestions.get(self.db, sid)["applied_effect"]["repository_id"]
        self.assertLessEqual(len(repo_id), 256)
        self.assertEqual(self.graph.nodes["Repository", repo_id]["url"], url)

    def test_promotion_transfers_confirmed_quote_but_a_different_quote_cannot_confirm_it(self) -> None:
        csrf = self.sign_in()
        url = "https://github.com/org/promoted"
        sid = self._approve_with_interrupted_status(csrf, link_suggestions.MENTIONS, repository_url=url, quote="cited")
        self.graph.add("Repository", "promoted", url=url)
        self.graph.nodes.pop(("LinkCandidate", url))
        edge = self.graph.relationships.pop(("Publication", "MENTIONS_LINK", "LinkCandidate", "W1", url))
        key = ("Publication", "MENTIONS_LINK", "Repository", "W1", url)
        self.graph.relationships[key] = {"manual_evidence": ["unrelated"]}
        self._assert_still_applying(sid, csrf)
        self.graph.relationships[key] = edge
        response = self.client.post(f"/suggestions/{sid}/recover", data={"csrf": csrf})
        self.assertIn("done=recovered_approved", response.headers["location"])
        self.assertEqual(link_suggestions.get(self.db, sid)["applied_effect"]["candidate_id"], url)

    def test_promoted_quote_without_link_decision_requires_reconciliation(self) -> None:
        csrf = self.sign_in()
        url = "https://github.com/org/shared"
        self.graph.add("LinkCandidate", url, url=url)
        record_override(self.db, "LinkCandidate", url, CREATE, {"url": url}, actor="user:roman")
        sid = link_suggestions.submit(
            self.db, publication_id="W1", proposed_relation=link_suggestions.MENTIONS, repository_url=url,
            rationale="Paper cites the repository.", quote="new quote",
        )["suggestion_id"]
        with patch("pauk.admin.suggestion_routes.record_relationship_override",
                   side_effect=DecisionWriteUncertain("lost acknowledgement")):
            response = self.client.post(f"/suggestions/{sid}/approve", data={"csrf": csrf})
        self.assertEqual(response.status_code, 503)
        self.graph.add("Repository", "promoted", url=url)
        edge = self.graph.relationships.pop(("Publication", "MENTIONS_LINK", "LinkCandidate", "W1", url))
        self.graph.relationships["Publication", "MENTIONS_LINK", "Repository", "W1", url] = edge
        self._assert_still_applying(sid, csrf)

    def test_unrelated_candidate_cannot_block_recovery_of_a_bound_repository(self) -> None:
        csrf = self.sign_in()
        url = "https://github.com/org/existing"
        self.graph.add("LinkCandidate", url, url=url)
        self.graph.relationships["Publication", "MENTIONS_LINK", "LinkCandidate", "W1", url] = {}
        sid = link_suggestions.submit(
            self.db, publication_id="W1", proposed_relation=link_suggestions.MENTIONS,
            repository_id="r-existing", repository_url=url, rationale="No graph writes.",
        )["suggestion_id"]
        claimed = link_suggestions.claim_for_apply(self.db, sid, "editor")
        link_suggestions.record_apply_target(self.db, claimed, "Repository", "r-existing")
        link_suggestions.mark_needs_recovery(self.db, sid, claimed["apply_token"])
        response = self.client.post(f"/suggestions/{sid}/recover", data={"csrf": csrf})
        self.assertIn("done=recovered_pending", response.headers["location"])

    def test_recovery_checks_the_written_target_even_if_its_alias_disappears(self) -> None:
        csrf = self.sign_in()
        repo = self.graph.nodes["Repository", "r-existing"]
        repo["merged_ids"] = ["old"]
        sid = link_suggestions.submit(
            self.db, publication_id="W1", proposed_relation=link_suggestions.IMPLEMENTS,
            repository_id="old", repository_url=repo["url"], rationale="Merged repository.",
        )["suggestion_id"]
        with patch("pauk.admin.suggestion_routes.record_relationship_override",
                   side_effect=DecisionWriteUncertain("lost acknowledgement")):
            response = self.client.post(f"/suggestions/{sid}/approve", data={"csrf": csrf})
        self.assertEqual(response.status_code, 503)
        repo.pop("merged_ids")
        self._assert_still_applying(sid, csrf)

    def test_new_repository_requires_its_create_decision_and_can_move_after_publish(self) -> None:
        csrf = self.sign_in()
        url = "https://github.com/org/fresh"
        repo_id = "github_org_fresh"
        record_override(self.db, "Repository", repo_id, SET, {"url": "https://github.com/org/stale"}, actor="editor")
        deactivate_override(self.db, "Repository", repo_id)
        sid = self._approve_with_interrupted_status(csrf, link_suggestions.IMPLEMENTS, repository_url=url)
        moved = "https://github.com/org/moved"
        repo = self.graph.nodes["Repository", repo_id]
        repo.update(url=moved, name="moved")
        self.graph.add("Repository", "other", url=url)
        apply_overrides(self.graph, self.db)
        self.assertEqual(repo["url"], moved)
        self.assertEqual(repo["name"], "moved")
        deactivate_override(self.db, "Repository", repo_id, only_op=CREATE)
        self._assert_still_applying(sid, csrf)

    def test_republish_keeps_approved_mention_on_the_original_repository_after_a_move(self) -> None:
        csrf = self.sign_in()
        url = "https://github.com/org/existing"
        moved = "https://github.com/org/moved"
        sid = self._approve_with_interrupted_status(
            csrf, link_suggestions.MENTIONS, repository_id="r-existing", repository_url=url, quote="approved",
        )
        self.graph.nodes["Repository", "r-existing"]["url"] = moved
        self.graph.add("Repository", "other", url=url)
        key = ("Publication", "MENTIONS_LINK", "Repository", "W1")
        edge = self.graph.relationships.pop((*key, url))
        self.graph.relationships[*key, moved] = edge
        self.assertIn("done=recovered_approved", self.client.post(
            f"/suggestions/{sid}/recover", data={"csrf": csrf},
        ).headers["location"])
        client = RecordingNeo4jClient()
        rows = {
            "publications.jsonl": [{"id": "W1", "_processing": {"code_links": {"status": "completed_empty"}}}],
            "repositories.jsonl": [
                {"id": "r-existing", "name": "moved", "url": moved},
                {"id": "other", "name": "existing", "url": url},
            ],
            "repo_links.jsonl": [{"publication_id": "W1", "links": []}],
        }
        client.edges[*key, moved] = edge
        client.edges[*key, url] = {}
        load_prepared_rows(client, rows, claimed_relationships=claimed_relationships(self.db))
        self.assertEqual(client.edges, {(*key, moved): edge})
        self.assertEqual(client.edges[*key, moved]["manual_evidence"], ["approved"])
        second = link_suggestions.submit(
            self.db, publication_id="W1", proposed_relation=link_suggestions.MENTIONS,
            repository_id="other", repository_url=url, quote="second", rationale="Another repository.",
        )["suggestion_id"]
        response = self.client.post(f"/suggestions/{second}/approve", data={"csrf": csrf})
        self.assertIn("done=approved", response.headers["location"])
        client.edges[*key, url] = self.graph.relationships[*key, url]
        load_prepared_rows(client, rows, claimed_relationships=claimed_relationships(self.db))
        self.assertEqual(set(client.edges), {(*key, moved), (*key, url)})

        response = self.client.post("/nodes/Publication/rel/delete/W1", data={
            "csrf": csrf, "triple": "Publication|MENTIONS_LINK|Repository", "other_id": url,
        })
        self.assertEqual(response.status_code, 303)
        client.edges.pop((*key, url))
        load_prepared_rows(client, rows, claimed_relationships=claimed_relationships(self.db))
        self.assertEqual(set(client.edges), {(*key, moved)})
        self.assertEqual(client.edges[*key, moved]["manual_evidence"], ["approved"])

    def test_approved_mention_supersedes_a_legacy_deletion_by_url(self) -> None:
        csrf = self.sign_in()
        url = "https://github.com/org/existing"
        key = ("Publication", "MENTIONS_LINK", "Repository", "W1")
        legacy = record_relationship_override(self.db, *key, url, snapshot={"manual_evidence": ["old"]})
        repeated = record_relationship_override(self.db, *key, url, mention_repository_id="r-existing")
        self.assertEqual(repeated["snapshot"], {"manual_evidence": ["old"]})
        self.assertEqual(repeated["_id"], legacy["_id"])
        sid = link_suggestions.submit(
            self.db, publication_id="W1", proposed_relation=link_suggestions.MENTIONS,
            repository_id="r-existing", quote="reviewed", rationale="Confirmed.",
        )["suggestion_id"]
        response = self.client.post(f"/suggestions/{sid}/approve", data={"csrf": csrf})
        self.assertIn("done=approved", response.headers["location"])
        apply_overrides(self.graph, self.db)
        self.assertEqual(tombstoned_relationships(self.db), set())
        self.assertEqual(self.graph.relationships[*key, url]["manual_evidence"], ["reviewed"])
        moved = "https://github.com/org/moved"
        self.graph.nodes["Repository", "r-existing"]["url"] = moved
        self.graph.add("Repository", "new", url=url)
        self.graph.relationships[*key, moved] = self.graph.relationships.pop((*key, url))
        self.graph.relationships[*key, url] = {"context": ["new owner"]}
        record_relationship_override(self.db, *key, moved, op=LINK, mention_repository_id="r-existing")
        apply_overrides(self.graph, self.db)
        self.assertEqual(self.graph.relationships[*key, url]["context"], ["new owner"])
        self.assertNotIn(legacy["write_id"], self.client.get("/overrides").text)
        undo = {"csrf": csrf, "kind": "rel", "src_label": key[0], "rel_type": key[1], "tgt_label": key[2],
                "src_id": key[3], "target_id": url, "seen_write": legacy["write_id"]}
        self.assertEqual(self.client.post("/overrides/undo", data=undo).status_code, 404)
        record_relationship_override(self.db, *key, url)
        self.assertEqual(tombstoned_relationships(self.db), {(*key, url)})

    def test_undo_merged_mention_keeps_both_quotes_and_compensates_a_failed_write(self) -> None:
        csrf = self.sign_in()
        url = "https://github.com/org/existing"
        key = ("Publication", "MENTIONS_LINK", "Repository", "W1")
        record_relationship_override(self.db, *key, url, op=LINK, mention_repository_id="old")
        deleted = record_relationship_override(
            self.db, *key, url, op=DELETE, mention_repository_id="old", snapshot={"manual_evidence": ["old"]},
        )
        self.graph.nodes["Repository", "r-existing"]["merged_ids"] = ["old"]
        self.graph.relationships[*key, url] = {"manual_evidence": ["new"], "context": ["auto"]}
        record_relationship_override(self.db, *key, url, op=LINK, mention_repository_id="r-existing")
        undo = {"csrf": csrf, "kind": "rel", "src_label": key[0], "rel_type": key[1], "tgt_label": key[2],
                "src_id": key[3], "target_id": "old", "seen_write": deleted["write_id"]}
        with patch.object(decision_routes, "deactivate_relationship_override", side_effect=AutoReconnect("down")):
            self.assertEqual(self.client.post("/overrides/undo", data=undo).status_code, 503)
        self.assertEqual(self.graph.relationships[*key, url], {"manual_evidence": ["new"], "context": ["auto"]})
        self.assertEqual(self.client.post("/overrides/undo", data=undo).status_code, 303)
        self.assertEqual(self.graph.relationships[*key, url], {"manual_evidence": ["new", "old"], "context": ["auto"]})

    def test_legacy_url_claim_is_bound_to_the_deleted_repository_before_a_move(self) -> None:
        csrf = self.sign_in()
        url, moved = "https://github.com/org/existing", "https://github.com/org/moved"
        key = ("Publication", "MENTIONS_LINK", "Repository", "W1")
        old = record_relationship_override(self.db, *key, url, op=LINK)
        self.db[OVERRIDES].update_one({"_id": old["_id"]}, {"$set": {"mention_repository_keys": [url, "other"]}})
        self.graph.relationships[*key, url] = {"manual_evidence": ["approved"]}
        response = self.client.post("/nodes/Publication/rel/delete/W1", data={
            "csrf": csrf, "triple": "Publication|MENTIONS_LINK|Repository", "other_id": url,
        })
        self.assertEqual(response.status_code, 303)
        self.graph.nodes["Repository", "r-existing"].update(url=moved, cited_urls=[url])
        self.graph.add("Repository", "replacement", url=url)
        decision = record_relationship_override(self.db, *key, moved, mention_repository_id="r-existing")
        self.assertEqual(claimed_relationships(self.db), {(*key, "other")})
        undo = {"csrf": csrf, "kind": "rel", "src_label": key[0], "rel_type": key[1], "tgt_label": key[2],
                "src_id": key[3], "target_id": "r-existing", "seen_write": decision["write_id"]}
        self.assertEqual(self.client.post("/overrides/undo", data=undo).status_code, 303)
        self.assertEqual(self.graph.relationships[*key, moved]["manual_evidence"], ["approved"])
        self.assertEqual(claimed_relationships(self.db), {(*key, "other"), (*key, "r-existing")})

    def test_live_repository_id_wins_over_a_stale_merge_alias_on_delete_and_undo(self) -> None:
        csrf = self.sign_in()
        url, other = "https://github.com/org/existing", "https://github.com/org/other"
        key = ("Publication", "MENTIONS_LINK", "Repository", "W1")
        self.graph.nodes["Repository", "r-existing"]["github_id"] = 1
        self.graph.add("Repository", "R2", url=other, github_id=2, merged_ids=["r-existing"])
        self.graph.relationships[*key, url] = {"manual_evidence": ["first"]}
        self.graph.relationships[*key, other] = {"manual_evidence": ["second"]}
        response = self.client.post("/nodes/Publication/rel/delete/W1", data={
            "csrf": csrf, "triple": "Publication|MENTIONS_LINK|Repository", "other_id": url,
        })
        self.assertEqual(response.status_code, 303)
        apply_overrides(self.graph, self.db)
        self.assertEqual(self.graph.relationships[*key, other]["manual_evidence"], ["second"])
        deleted, = active_overrides(self.db)
        undo = {"csrf": csrf, "kind": "rel", "src_label": key[0], "rel_type": key[1], "tgt_label": key[2],
                "src_id": key[3], "target_id": "r-existing", "seen_write": deleted["write_id"]}
        self.assertEqual(self.client.post("/overrides/undo", data=undo).status_code, 303)
        self.assertEqual(self.graph.relationships[*key, url]["manual_evidence"], ["first"])
        self.assertEqual(self.graph.relationships[*key, other]["manual_evidence"], ["second"])

    def test_folded_claim_stops_at_the_first_live_repository(self) -> None:
        key = ("Publication", "MENTIONS_LINK", "Repository")
        url = "https://github.com/org/existing"
        self.graph.nodes["Publication", "W1"]["merged_ids"] = ["W0"]
        self.graph.nodes["Repository", "r-existing"].update(github_id=1, merged_ids=["old"])
        self.graph.add("Repository", "R2", url="https://github.com/org/other", github_id=2, merged_ids=["r-existing"])
        record_relationship_override(self.db, *key, "W1", url, op=LINK, mention_repository_id="old")
        record_relationship_override(self.db, *key, "W0", url, mention_repository_id="r-existing")
        self.graph.relationships[*key, "W1", url] = {"manual_evidence": ["approved"]}
        apply_overrides(self.graph, self.db)
        self.assertEqual(self.graph.relationships[*key, "W1", url]["manual_evidence"], ["approved"])

    def test_promoted_candidate_survives_an_inherited_repository_deletion(self) -> None:
        url = "https://github.com/org/existing"
        key = ("Publication", "MENTIONS_LINK", "Repository")
        record_relationship_override(self.db, "Publication", "MENTIONS_LINK", "LinkCandidate", "W1", url, op=LINK)
        record_relationship_override(self.db, *key, "W0", url, mention_repository_id="r-existing")
        self.graph.nodes["Publication", "W1"]["merged_ids"] = ["W0"]
        self.graph.relationships[*key, "W1", url] = {"manual_evidence": ["approved"]}
        apply_overrides(self.graph, self.db)
        self.assertEqual(self.graph.relationships[*key, "W1", url]["manual_evidence"], ["approved"])

    def test_legacy_survivor_claim_takes_precedence_over_a_folded_deletion(self) -> None:
        url = "https://github.com/org/existing"
        key = ("Publication", "MENTIONS_LINK", "Repository", "W1")
        old = record_relationship_override(self.db, *key, url, op=LINK)
        self.db[OVERRIDES].update_one({"_id": old["_id"]}, {"$set": {"mention_repository_keys": ["r-existing"]}})
        record_relationship_override(self.db, *key, "https://github.com/org/old", mention_repository_id="alias")
        self.graph.nodes["Repository", "r-existing"]["merged_ids"] = ["alias"]
        self.graph.relationships[*key, url] = {"manual_evidence": ["approved"]}
        apply_overrides(self.graph, self.db)
        self.assertEqual(self.graph.relationships[*key, url]["manual_evidence"], ["approved"])
        record_relationship_override(self.db, *key, url, mention_repository_id="r-existing")
        self.assertEqual(decisions.count_in_force(self.db), 2)
        self.assertEqual([row["op"] for row in decisions.in_force(self.db)], [DELETE, DELETE])

    def test_legacy_cited_url_keeps_its_claim_after_an_unrelated_deletion_is_folded(self) -> None:
        key = ("Publication", "MENTIONS_LINK", "Repository", "W1")
        old, url = "https://github.com/org/before", "https://github.com/org/existing"
        legacy = record_relationship_override(self.db, *key, old, op=LINK)
        self.db[OVERRIDES].update_one({"_id": legacy["_id"]}, {"$set": {"mention_repository_keys": [old]}})
        record_relationship_override(self.db, *key, "https://github.com/org/other", mention_repository_id="alias")
        self.graph.nodes["Repository", "r-existing"].update(merged_ids=["alias"], cited_urls=[old])
        self.graph.relationships[*key, url] = {"manual_evidence": ["approved"]}
        apply_overrides(self.graph, self.db)
        self.assertEqual(self.graph.relationships[*key, url]["manual_evidence"], ["approved"])

    def test_grouped_legacy_mention_survives_deleting_one_repository_and_undo_after_merge(self) -> None:
        csrf = self.sign_in()
        url, moved = "https://github.com/org/existing", "https://github.com/org/new"
        key = ("Publication", "MENTIONS_LINK", "Repository", "W1")
        legacy = record_relationship_override(self.db, *key, url, op=LINK)
        self.db[OVERRIDES].update_one({"_id": legacy["_id"]}, {"$set": {"mention_repository_keys": ["A", "r-existing"]}})
        self.graph.add("Repository", "A", url=moved, cited_urls=[url])
        self.graph.relationships[*key, moved] = {"manual_evidence": ["quote A"]}
        self.graph.relationships[*key, url] = {"manual_evidence": ["quote B"]}
        form = {"csrf": csrf, "triple": "Publication|MENTIONS_LINK|Repository", "other_id": "W1"}
        self.assertEqual(self.client.post("/nodes/Repository/rel/delete/r-existing", data=form).status_code, 303)
        self.assertEqual(claimed_relationships(self.db), {(*key, "A")})
        self.assertEqual(decisions.count_in_force(self.db), 2)
        self.graph.nodes.pop(("Repository", "r-existing"))
        self.graph.add("Repository", "survivor", url=url, merged_ids=["r-existing"])
        self.graph.relationships[*key, url] = {}
        apply_overrides(self.graph, self.db)
        self.assertNotIn((*key, url), self.graph.relationships)
        decision = self.db[OVERRIDES].find_one({"op": DELETE})
        response = self.client.post("/overrides/undo", data={
            "csrf": csrf, "kind": "rel", "src_label": key[0], "rel_type": key[1], "tgt_label": key[2],
            "src_id": key[3], "target_id": "r-existing", "seen_write": decision["write_id"],
        })
        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.graph.relationships[*key, url]["manual_evidence"], ["quote B"])
        self.assertEqual(self.graph.relationships[*key, moved]["manual_evidence"], ["quote A"])
        self.assertEqual(claimed_relationships(self.db), {(*key, "A"), (*key, "r-existing")})

    def test_approve_existing_and_brand_new_implements_and_double_approve(self) -> None:
        csrf = self.sign_in()
        s_existing = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_id="r-existing",
            rationale="Author link confirmed.",
        )["suggestion_id"]
        r1 = self.client.post(
            f"/suggestions/{s_existing}/approve",
            data={"csrf": csrf, "note": "Looks valid", "tab": "pending"},
        )
        self.assertEqual(r1.status_code, 303)
        self.assertIn("done=approved", r1.headers["location"])
        self.assertIn(("Repository", "IMPLEMENTS", "Publication", "r-existing", "W1"), self.graph.relationships)
        publication = self.graph.nodes["Publication", "W1"]
        self.assertTrue(publication["has_code"])
        self.assertEqual(json.loads(publication["code_url"]), ["https://github.com/org/existing"])
        rel_claims = self.db[OVERRIDES].find_one(
            {"kind": "rel", "op": LINK, "src_id": "r-existing", "target_id": "W1"}
        )
        self.assertIsNotNone(rel_claims)
        self.assertTrue(rel_claims["active"])

        r1_dup = self.client.post(f"/suggestions/{s_existing}/approve", data={"csrf": csrf})
        self.assertEqual(r1_dup.status_code, 303)
        self.assertIn("problem=", r1_dup.headers["location"])

        for i in range(25):
            self.graph.add("Repository", f"r-sub-{i:02d}", url=f"https://github.com/org/target-{i:02d}")
        self.graph.add("Repository", "r-sub-exact", url="https://github.com/org/target")
        admin_csrf = self.sign_in("adminuser")
        s_many = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_url="https://github.com/org/target",
            rationale="Found exact repo beyond 20 prefix matches.",
        )["suggestion_id"]
        r_many = self.client.post(f"/suggestions/{s_many}/approve", data={"csrf": admin_csrf})
        self.assertEqual(r_many.status_code, 303)
        self.assertIn("done=approved", r_many.headers["location"])
        self.assertIn(("Repository", "IMPLEMENTS", "Publication", "r-sub-exact", "W1"), self.graph.relationships)
        csrf = self.sign_in("roman")

        s_new = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_url="https://github.com/NewOrg/CoolTool",
            rationale="GitHub URL found in paper footnotes.",
        )["suggestion_id"]
        r2 = self.client.post(f"/suggestions/{s_new}/approve", data={"csrf": csrf})
        self.assertEqual(r2.status_code, 303)
        self.assertIn("done=approved", r2.headers["location"])
        self.assertIn(("Repository", "github_neworg_cooltool"), self.graph.nodes)
        self.assertIn(
            ("Repository", "IMPLEMENTS", "Publication", "github_neworg_cooltool", "W1"),
            self.graph.relationships,
        )
        self.assertEqual(
            json.loads(publication["code_url"]),
            ["https://github.com/org/existing", "https://github.com/org/target", "https://github.com/neworg/cooltool"],
        )
        self.assertIsNotNone(self.db[OVERRIDES].find_one({"_id": "node:Repository:github_neworg_cooltool", "op": CREATE}))

    def test_approve_not_implements_deletes_and_tombstones(self) -> None:
        csrf = self.sign_in()
        self.graph.relationships[("Repository", "IMPLEMENTS", "Publication", "r-existing", "W1")] = {
            "created_at": DateTime(2026, 8, 14), "manual_prop": "keep-me",
        }
        publication = self.graph.nodes["Publication", "W1"]
        publication.update(has_code=True, code_url="http://www.github.com/Org/Existing.git")
        s_del = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.NOT_IMPLEMENTS,
            repository_id="r-existing",
            rationale="Third-party benchmark, not authors' code.",
        )["suggestion_id"]
        resp = self.client.post(f"/suggestions/{s_del}/approve", data={"csrf": csrf, "note": "Verified"})
        self.assertEqual(resp.status_code, 303)
        self.assertIn("done=approved", resp.headers["location"])
        self.assertNotIn(("Repository", "IMPLEMENTS", "Publication", "r-existing", "W1"), self.graph.relationships)
        tombstone = self.db[OVERRIDES].find_one(
            {"kind": "rel", "op": DELETE, "src_id": "r-existing", "target_id": "W1", "active": True}
        )
        self.assertIsNotNone(tombstone)
        self.assertEqual(tombstone["snapshot"], {"manual_prop": "keep-me"})
        self.assertFalse(publication["has_code"])
        self.assertNotIn("code_url", publication)

        s_noop = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.NOT_IMPLEMENTS,
            repository_url="https://github.com/org/never-in-graph",
            rationale="Explicit negative record for absent repo.",
        )["suggestion_id"]
        resp_noop = self.client.post(f"/suggestions/{s_noop}/approve", data={"csrf": csrf})
        self.assertEqual(resp_noop.status_code, 303)
        self.assertIn("done=approved", resp_noop.headers["location"])

        self.graph.add("Repository", "r-tomb", url="https://github.com/org/tomb")
        record_relationship_override(
            self.db, "Repository", "IMPLEMENTS", "Publication", "r-tomb", "W1",
            op=DELETE, actor="user:roman", snapshot={"manual_prop": "keep-me"},
        )
        s_keep = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.NOT_IMPLEMENTS,
            repository_id="r-tomb",
            rationale="Confirming already unlinked relationship.",
        )["suggestion_id"]
        resp_keep = self.client.post(f"/suggestions/{s_keep}/approve", data={"csrf": csrf})
        self.assertEqual(resp_keep.status_code, 303)
        self.assertIn("done=approved", resp_keep.headers["location"])
        kept_ov = self.db[OVERRIDES].find_one(
            {"kind": "rel", "op": DELETE, "src_id": "r-tomb", "target_id": "W1"}
        )
        self.assertEqual(kept_ov["snapshot"], {"manual_prop": "keep-me"})

    def test_pdf_graph_release_failure_does_not_invalidate_a_committed_approval(self) -> None:
        csrf = self.sign_in()
        url = "https://example.org/review.pdf"
        sid = link_suggestions.submit(
            self.db, publication_id="W1", proposed_relation=link_suggestions.FULL_TEXT,
            evidence_url=url, rationale="Reviewed full text.",
        )["suggestion_id"]
        with patch("pauk.jobs.locks.acquire", side_effect=AutoReconnect("down")):
            self.assertEqual(self.client.post(f"/suggestions/{sid}/approve", data={"csrf": csrf}).status_code, 503)
        self.assertEqual(link_suggestions.get(self.db, sid)["status"], link_suggestions.PENDING)
        self.assertEqual(active_overrides(self.db), [])
        with patch("pauk.jobs.locks.release", side_effect=AutoReconnect("down")):
            response = self.client.post(f"/suggestions/{sid}/approve", data={"csrf": csrf})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(link_suggestions.get(self.db, sid)["status"], link_suggestions.APPROVED)
        self.assertEqual(self.graph.nodes["Publication", "W1"]["pdf_urls"], [url])
        self.assertEqual(len(active_overrides(self.db)), 1)

    def test_pdf_graph_release_failure_preserves_recovery_instructions(self) -> None:
        csrf = self.sign_in()
        sid = link_suggestions.submit(
            self.db, publication_id="W1", proposed_relation=link_suggestions.FULL_TEXT,
            evidence_url="https://example.org/review.pdf", rationale="Reviewed full text.",
        )["suggestion_id"]
        with (
            patch.object(link_suggestions, "complete_approval", side_effect=AutoReconnect("down")),
            patch("pauk.jobs.locks.release", side_effect=AutoReconnect("down")),
        ):
            response = self.client.post(f"/suggestions/{sid}/approve", data={"csrf": csrf})
        self.assertEqual(response.status_code, 503)
        outstanding = link_suggestions.get(self.db, sid)
        self.assertTrue(outstanding["needs_recovery"])
        self.assertEqual(response.json()["detail"], outstanding["recovery_reason"])

    def test_pdf_graph_release_failure_preserves_undo_conflict(self) -> None:
        csrf = self.sign_in()
        decision = record_override(
            self.db, "Publication", "W1", SET, append_fields={"pdf_urls": ["https://example.org/review.pdf"]},
        )
        form = {"csrf": csrf, "label": "Publication", "target_id": "W1", "seen_write": "stale"}
        with patch("pauk.jobs.locks.release", side_effect=AutoReconnect("down")):
            response = self.client.post("/overrides/undo", data=form)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(active_overrides(self.db), [decision])

    def test_graph_busy_leaves_pdf_approval_recovery_and_undo_untouched(self) -> None:
        csrf = self.sign_in()
        url = "https://example.org/review.pdf"
        sid = link_suggestions.submit(
            self.db, publication_id="W1", proposed_relation=link_suggestions.FULL_TEXT,
            evidence_url=url, rationale="Reviewed full text.",
        )["suggestion_id"]
        with held(self.db, GRAPH):
            response = self.client.post(f"/suggestions/{sid}/approve", data={"csrf": csrf})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(link_suggestions.get(self.db, sid)["status"], link_suggestions.PENDING)
        self.assertEqual(self.graph.nodes["Publication", "W1"]["pdf_urls"], [])
        self.assertEqual(active_overrides(self.db), [])

        with patch.object(link_suggestions, "complete_approval", side_effect=AutoReconnect("down")):
            self.assertEqual(self.client.post(f"/suggestions/{sid}/approve", data={"csrf": csrf}).status_code, 503)
        outstanding = link_suggestions.get(self.db, sid)
        decision, = active_overrides(self.db)
        undo = {"csrf": csrf, "label": "Publication", "target_id": "W1", "seen_write": decision["write_id"]}
        with held(self.db, GRAPH):
            self.assertEqual(self.client.post(f"/suggestions/{sid}/recover", data={"csrf": csrf}).status_code, 409)
            self.assertEqual(self.client.post("/overrides/undo", data=undo).status_code, 409)
        self.assertEqual(link_suggestions.get(self.db, sid), outstanding)
        self.assertEqual(self.graph.nodes["Publication", "W1"]["pdf_urls"], [url])
        self.assertEqual(active_overrides(self.db), [decision])

        response = self.client.post(f"/suggestions/{sid}/recover", data={"csrf": csrf})
        self.assertIn("done=recovered_approved", response.headers["location"])
        self.assertEqual(self.client.post("/overrides/undo", data=undo).status_code, 303)
        self.assertEqual(self.graph.nodes["Publication", "W1"]["pdf_urls"], [])

    def test_pdf_undo_holds_graph_during_compensation_and_releases_it_on_failure(self) -> None:
        csrf = self.sign_in()
        url = "https://example.org/review.pdf"
        self.graph.nodes["Publication", "W1"]["pdf_urls"] = [url]
        decision = record_override(
            self.db, "Publication", "W1", SET, append_fields={"pdf_urls": [url]}, auto_value={"pdf_urls": []},
        )
        form = {"csrf": csrf, "kind": "node", "label": "Publication", "target_id": "W1", "seen_write": decision["write_id"]}
        update = self.graph.update_node_properties

        def check_locked(*args: Any, **kwargs: Any) -> Any:
            with self.assertRaises(Busy), held(self.db, GRAPH, owner="publisher"):
                self.fail("Publisher acquired the graph during PDF undo")
            return update(*args, **kwargs)

        with (
            patch.object(self.graph, "update_node_properties", side_effect=check_locked) as write,
            patch("pauk.admin.decision_routes.deactivate_override", side_effect=AutoReconnect("down")),
        ):
            self.assertEqual(self.client.post("/overrides/undo", data=form).status_code, 503)
        self.assertEqual(write.call_count, 2)
        self.assertEqual(self.graph.nodes["Publication", "W1"]["pdf_urls"], [url])
        self.assertEqual(self.client.post("/overrides/undo", data=form).status_code, 303)

    def test_pdf_replacement_undo_uses_the_stored_decision_and_rejects_stale_forms(self) -> None:
        csrf = self.sign_in()
        url = "https://example.org/replacement.pdf"
        self.graph.nodes["Publication", "W1"]["pdf_urls"] = [url]
        decision = record_override(self.db, "Publication", "W1", SET, {"pdf_urls": [url]}, auto_value={"pdf_urls": []})
        form = {"csrf": csrf, "label": "Publication", "target_id": "W1", "seen_write": decision["write_id"]}
        with patch("pauk.jobs.locks.acquire", side_effect=WriteConcernError("not acknowledged", 64)):
            self.assertEqual(self.client.post("/overrides/undo", data=form).status_code, 503)
        self.assertEqual(active_overrides(self.db), [decision])
        self.assertEqual(self.graph.nodes["Publication", "W1"]["pdf_urls"], [url])
        with held(self.db, GRAPH):
            self.assertEqual(self.client.post("/overrides/undo", data=form).status_code, 409)
        updated = record_override(self.db, "Publication", "W1", SET, {"title": "Paper One"})
        self.assertEqual(self.client.post("/overrides/undo", data=form).status_code, 409)
        self.assertEqual(self.graph.nodes["Publication", "W1"]["pdf_urls"], [url])
        form["seen_write"] = updated["write_id"]
        self.assertEqual(self.client.post("/overrides/undo", data=form).status_code, 303)
        self.assertEqual(self.graph.nodes["Publication", "W1"]["pdf_urls"], [])

    def test_title_undo_does_not_remove_a_pdf_approved_after_version_check(self) -> None:
        csrf = self.sign_in()
        decision = record_override(
            self.db, "Publication", "W1", SET, {"title": "Paper One"}, auto_value={"title": "Original"},
        )
        url = "https://example.org/concurrent.pdf"
        sid = link_suggestions.submit(
            self.db, publication_id="W1", proposed_relation=link_suggestions.FULL_TEXT,
            evidence_url=url, rationale="Independent approval.",
        )["suggestion_id"]
        form = {"csrf": csrf, "label": "Publication", "target_id": "W1", "seen_write": decision["write_id"]}
        restore = decision_routes._restore_set_fields

        def approve_first(*args: Any, **kwargs: Any) -> Any:
            response = self.client.post(f"/suggestions/{sid}/approve", data={"csrf": csrf})
            self.assertIn("done=approved", response.headers["location"])
            return restore(*args, **kwargs)

        with (
            patch.object(decision_routes, "_restore_set_fields", side_effect=approve_first),
            patch.object(decision_routes, "deactivate_override") as withdraw,
        ):
            self.assertEqual(self.client.post("/overrides/undo", data=form).status_code, 409)
        withdraw.assert_not_called()
        self.assertEqual(self.graph.nodes["Publication", "W1"]["pdf_urls"], [url])
        self.assertEqual(self.graph.nodes["Publication", "W1"]["title"], "Paper One")

    def test_title_undo_uses_latest_published_value_when_decision_version_is_unchanged(self) -> None:
        csrf = self.sign_in()
        decision = record_override(
            self.db, "Publication", "W1", SET, {"title": "Paper One"}, auto_value={"title": "Original"},
        )
        form = {"csrf": csrf, "label": "Publication", "target_id": "W1", "seen_write": decision["write_id"]}
        restore = decision_routes._restore_set_fields

        def publish_first(*args: Any, **kwargs: Any) -> Any:
            with held(self.db, GRAPH):
                self.graph.nodes["Publication", "W1"]["title"] = "Latest"
                apply_overrides(self.graph, self.db)
            return restore(*args, **kwargs)

        with patch.object(decision_routes, "_restore_set_fields", side_effect=publish_first):
            self.assertEqual(self.client.post("/overrides/undo", data=form).status_code, 303)
        self.assertEqual(self.graph.nodes["Publication", "W1"]["title"], "Latest")

    def test_non_pdf_publication_undo_stays_available_while_graph_is_busy(self) -> None:
        csrf = self.sign_in()
        decision = record_override(
            self.db, "Publication", "W1", SET, {"title": "Paper One"}, auto_value={"title": "Original"},
        )
        form = {"csrf": csrf, "kind": "node", "label": "Publication", "target_id": "W1", "seen_write": decision["write_id"]}
        with held(self.db, GRAPH), patch.object(decision_routes, "apply_overrides") as replay:
            self.assertEqual(self.client.post("/overrides/undo", data=form).status_code, 303)
        replay.assert_not_called()
        self.assertEqual(self.graph.nodes["Publication", "W1"]["title"], "Original")

    def test_busy_implementation_paths_do_not_claim_suggestions_or_change_the_graph(self) -> None:
        csrf = self.sign_in()
        sid = link_suggestions.submit(
            self.db, publication_id="W1", proposed_relation=link_suggestions.IMPLEMENTS,
            repository_id="r-existing", rationale="Confirmed by authors.",
        )["suggestion_id"]
        with held(self.db, GRAPH):
            for method in ("approve", "recover"):
                result = self.client.post(f"/suggestions/{sid}/{method}", data={"csrf": csrf})
                self.assertEqual(result.status_code, 409)
            for action in ("add", "delete"):
                result = self.client.post(f"/nodes/Publication/rel/{action}/W1", data={
                    "csrf": csrf, "triple": "Repository|IMPLEMENTS|Publication", "other_id": "r-existing",
                })
                self.assertEqual(result.status_code, 409)
        self.assertEqual(link_suggestions.get(self.db, sid)["status"], link_suggestions.PENDING)
        self.assertFalse(self.graph.relationships)
        self.assertEqual(active_overrides(self.db), [])

    def test_url_only_rejection_restores_code_without_creating_an_implementation(self) -> None:
        csrf = self.sign_in()
        sid = link_suggestions.submit(
            self.db, publication_id="W1", proposed_relation=link_suggestions.NOT_IMPLEMENTS,
            repository_id="r-existing", rationale="Only cited.",
        )["suggestion_id"]
        publication = self.graph.nodes["Publication", "W1"]
        url = "http://www.github.com/Org/Existing.git"
        publication.update(has_code=True, code_url=url)
        self.assertEqual(self.client.post(f"/suggestions/{sid}/approve", data={"csrf": csrf}).status_code, 303)
        self.assertFalse(publication["has_code"])
        decision, = active_overrides(self.db)
        data = {"csrf": csrf, "seen_write": decision["write_id"], **{
            key: decision[key] for key in ("kind", "src_label", "rel_type", "tgt_label", "src_id", "target_id", "op")
        }}
        with held(self.db, GRAPH):
            self.assertEqual(self.client.post("/overrides/undo", data=data).status_code, 409)
        with patch("pauk.admin.decision_routes.deactivate_relationship_override", side_effect=AutoReconnect()):
            self.assertEqual(self.client.post("/overrides/undo", data=data).status_code, 503)
        self.assertFalse(publication["has_code"])
        self.assertIsNone(publication.get("code_url"))
        self.assertEqual(self.client.post("/overrides/undo", data=data).status_code, 303)
        self.assertEqual(json.loads(publication["code_url"]), [url])
        self.assertTrue(publication["has_code"])
        self.assertFalse(self.graph.relationships)

    def test_implementation_removal_preserves_other_links_on_surviving_nodes(self) -> None:
        csrf = self.sign_in()
        publication = self.graph.nodes["Publication", "W2"]
        repository_url = "https://github.com/org/existing"
        renamed_url = "https://github.com/old-org/existing"
        other_url = "https://github.com/org/other"
        standalone_url = "https://gitlab.com/org/standalone"
        self.graph.nodes["Repository", "r-existing"].update(merged_ids=["r-old"], cited_urls=[renamed_url])
        self.graph.add("Repository", "r-other", url=other_url)
        publication.update(has_code=True, code_url=json.dumps([renamed_url, repository_url, other_url, standalone_url]))
        for repository_id in ("r-existing", "r-other"):
            self.graph.relationships["Repository", "IMPLEMENTS", "Publication", repository_id, "W2"] = {}
        suggestion_id = link_suggestions.submit(
            self.db, publication_id="W2_OLD", proposed_relation=link_suggestions.NOT_IMPLEMENTS,
            repository_id="r-old", rationale="The old citation belongs to a different publication.",
        )["suggestion_id"]
        result = self.client.post(f"/suggestions/{suggestion_id}/approve", data={"csrf": csrf})
        self.assertIn("done=approved", result.headers["location"])
        self.assertNotIn(("Repository", "IMPLEMENTS", "Publication", "r-existing", "W2"), self.graph.relationships)
        self.assertIn(("Repository", "IMPLEMENTS", "Publication", "r-other", "W2"), self.graph.relationships)
        self.assertTrue(publication["has_code"])
        self.assertEqual(json.loads(publication["code_url"]), [other_url, standalone_url])

    def test_not_implements_compensates_code_fields_when_override_fails(self) -> None:
        csrf = self.sign_in()
        edge = ("Repository", "IMPLEMENTS", "Publication", "r-existing", "W1")
        self.graph.relationships[edge] = {"manual_prop": "keep-me"}
        publication = self.graph.nodes["Publication", "W1"]
        url = "https://github.com/org/existing"
        publication.update(has_code=True, code_url=url)
        suggestion_id = link_suggestions.submit(
            self.db, publication_id="W1", proposed_relation=link_suggestions.NOT_IMPLEMENTS,
            repository_id="r-existing", rationale="The publication mentions third-party code.",
        )["suggestion_id"]
        with patch("pauk.admin.suggestion_routes.record_relationship_override", side_effect=AutoReconnect("down")):
            response = self.client.post(f"/suggestions/{suggestion_id}/approve", data={"csrf": csrf})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.graph.relationships[edge], {"manual_prop": "keep-me"})
        self.assertTrue(publication["has_code"])
        self.assertEqual(publication["code_url"], url)
        self.assertEqual(link_suggestions.get(self.db, suggestion_id)["status"], link_suggestions.PENDING)

    def test_approve_mentions_existing_and_link_candidate(self) -> None:
        csrf = self.sign_in()
        s_repo = link_suggestions.submit(
            self.db,
            publication_id="W2_OLD",
            proposed_relation=link_suggestions.MENTIONS,
            repository_url="https://github.com/org/existing",
            rationale="Paper cites baseline repo in section 4.",
            quote="We compare against github.com/org/existing",
        )["suggestion_id"]
        edge_key = ("Publication", "MENTIONS_LINK", "Repository", "W2", "https://github.com/org/existing")
        self.graph.relationships[edge_key] = {
            "context": ["Automatically extracted comparison."],
            "page_number": [4],
            "pdf_id": ["W2.pdf"],
            "context_source": ["pdf_text"],
            "classification_status": "classified",
        }
        r1 = self.client.post(f"/suggestions/{s_repo}/approve", data={"csrf": csrf})
        self.assertEqual(r1.status_code, 303)
        self.assertIn("done=approved", r1.headers["location"])
        self.assertIn(edge_key, self.graph.relationships)
        self.assertEqual(self.graph.relationships[edge_key]["context"], ["Automatically extracted comparison."])
        self.assertEqual(self.graph.relationships[edge_key]["manual_evidence"], ["We compare against github.com/org/existing"])

        s_cand = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.MENTIONS,
            repository_url="https://github.com/other/baseline",
            rationale="Baseline code from related work.",
        )["suggestion_id"]
        r2 = self.client.post(f"/suggestions/{s_cand}/approve", data={"csrf": csrf})
        self.assertEqual(r2.status_code, 303)
        self.assertIn("done=approved", r2.headers["location"])
        self.assertIn(("LinkCandidate", "https://github.com/other/baseline"), self.graph.nodes)
        self.assertIn(
            ("Publication", "MENTIONS_LINK", "LinkCandidate", "W1", "https://github.com/other/baseline"),
            self.graph.relationships,
        )
        self.assertIsNotNone(
            self.db[OVERRIDES].find_one({"_id": "node:LinkCandidate:https://github.com/other/baseline", "op": CREATE})
        )

        self.graph.add(
            "LinkCandidate",
            "https://github.com/other/preexisting",
            url="https://github.com/other/preexisting",
            host="github.com",
        )
        preexisting_candidate_edge = (
            "Publication", "MENTIONS_LINK", "LinkCandidate", "W1", "https://github.com/other/preexisting"
        )
        self.graph.relationships[preexisting_candidate_edge] = {
            "context": ["Existing extraction citation."],
            "page_number": [2],
            "pdf_id": ["W1.pdf"],
            "context_source": ["pdf_text"],
        }
        s_pre = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.MENTIONS,
            repository_url="https://github.com/other/preexisting",
            rationale="Existing LinkCandidate protection test.",
            quote="Manually reviewed candidate evidence.",
        )["suggestion_id"]
        r3 = self.client.post(f"/suggestions/{s_pre}/approve", data={"csrf": csrf})
        self.assertEqual(r3.status_code, 303)
        self.assertIn("done=approved", r3.headers["location"])
        self.assertEqual(self.graph.relationships[preexisting_candidate_edge]["context"], ["Existing extraction citation."])
        self.assertEqual(
            self.graph.relationships[preexisting_candidate_edge]["manual_evidence"],
            ["Manually reviewed candidate evidence."],
        )
        self.assertIsNotNone(
            self.db[OVERRIDES].find_one(
                {"_id": "node:LinkCandidate:https://github.com/other/preexisting", "op": CREATE, "active": True}
            )
        )

    def test_approve_full_text_and_idempotency(self) -> None:
        csrf = self.sign_in()
        s_ft = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.FULL_TEXT,
            evidence_url="https://arxiv.org/pdf/2501.00001.pdf",
            rationale="Found open-access preprint PDF.",
        )["suggestion_id"]
        r1 = self.client.post(f"/suggestions/{s_ft}/approve", data={"csrf": csrf})
        self.assertEqual(r1.status_code, 303)
        self.assertIn("done=approved", r1.headers["location"])
        self.assertEqual(self.graph.nodes[("Publication", "W1")]["pdf_urls"], ["https://arxiv.org/pdf/2501.00001.pdf"])
        ov = self.db[OVERRIDES].find_one({"_id": "node:Publication:W1", "op": SET})
        self.assertIsNone((ov.get("fields") or {}).get("pdf_urls"))
        self.assertEqual(ov["append_fields"]["pdf_urls"], ["https://arxiv.org/pdf/2501.00001.pdf"])

        self.graph.nodes[("Publication", "W1")]["pdf_urls"] = ["https://example.org/pipeline-found.pdf"]
        apply_overrides(self.graph, self.db)
        self.assertEqual(
            self.graph.nodes[("Publication", "W1")]["pdf_urls"],
            ["https://example.org/pipeline-found.pdf", "https://arxiv.org/pdf/2501.00001.pdf"],
        )

        s_dup = link_suggestions.submit(
            self.db,
            publication_id="W2",
            proposed_relation=link_suggestions.FULL_TEXT,
            evidence_url="https://example.org/already.pdf",
            rationale="Duplicate URL check.",
        )["suggestion_id"]
        r2 = self.client.post(f"/suggestions/{s_dup}/approve", data={"csrf": csrf})
        self.assertEqual(r2.status_code, 303)
        self.assertEqual(self.graph.nodes[("Publication", "W2")]["pdf_urls"], ["https://example.org/already.pdf"])

    def test_reject_does_not_touch_graph_or_overrides(self) -> None:
        csrf = self.sign_in()
        nodes_before = dict(self.graph.nodes)
        s = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_url="https://github.com/org/rejected",
            rationale="Hallucinated link.",
        )["suggestion_id"]
        resp = self.client.post(f"/suggestions/{s}/reject", data={"csrf": csrf, "note": "Wrong paper"})
        self.assertEqual(resp.status_code, 303)
        self.assertIn("done=rejected", resp.headers["location"])
        self.assertEqual(link_suggestions.get(self.db, s)["status"], link_suggestions.REJECTED)
        self.assertEqual(self.graph.nodes, nodes_before)
        self.assertEqual(self.graph.relationships, {})
        self.assertEqual(active_overrides(self.db), [])

    def test_error_handling_rollback_xss_and_tampered_url(self) -> None:
        csrf = self.sign_in()
        s_missing_pub = link_suggestions.submit(
            self.db,
            publication_id="W_MISSING",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_id="r-existing",
            rationale="Missing publication test.",
        )["suggestion_id"]
        resp_missing = self.client.post(f"/suggestions/{s_missing_pub}/approve", data={"csrf": csrf})
        self.assertEqual(resp_missing.status_code, 303)
        self.assertIn("problem=", resp_missing.headers["location"])
        self.assertEqual(link_suggestions.get(self.db, s_missing_pub)["status"], link_suggestions.PENDING)

        self.graph.add("Repository", "r-dup1", url="https://github.com/dup/repo")
        self.graph.add("Repository", "r-dup2", cited_urls=["https://github.com/dup/repo/"])
        s_amb = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_url="https://github.com/dup/repo",
            rationale="Ambiguous repo match test.",
        )["suggestion_id"]
        resp_amb = self.client.post(f"/suggestions/{s_amb}/approve", data={"csrf": csrf})
        self.assertEqual(resp_amb.status_code, 303)
        self.assertIn("problem=", resp_amb.headers["location"])
        self.assertEqual(link_suggestions.get(self.db, s_amb)["status"], link_suggestions.PENDING)

        s_rollback = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_id="r-existing",
            rationale="Mongo failure rollback check.",
        )["suggestion_id"]
        with patch("pauk.admin.suggestion_routes.record_relationship_override", side_effect=AutoReconnect("down")):
            resp_fail = self.client.post(f"/suggestions/{s_rollback}/approve", data={"csrf": csrf})
        self.assertEqual(resp_fail.status_code, 503)
        self.assertNotIn(("Repository", "IMPLEMENTS", "Publication", "r-existing", "W1"), self.graph.relationships)
        self.assertEqual(link_suggestions.get(self.db, s_rollback)["status"], link_suggestions.PENDING)

        link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.FULL_TEXT,
            evidence_url="https://example.org/doc.pdf",
            rationale="<script>alert('xss')</script> found in footer.",
            quote="<img src=x onerror=alert(1)>",
        )
        self.db[link_suggestions.COLLECTION].insert_one(
            {
                "_id": "sug_tampered_url",
                "dedup_key": "tampered",
                "content_hash": "tampered",
                "status": link_suggestions.PENDING,
                "publication_id": "W1",
                "proposed_relation": link_suggestions.MENTIONS,
                "repository_url": "javascript:alert(1)",
                "evidence_url": "javascript:alert(2)",
                "rationale": "Tampered DB URL check.",
                "submitted_by": "mcp",
                "submitted_at": link_suggestions._now(),
                "submission_count": 1,
            }
        )
        rendered = self.client.get("/suggestions").text
        self.assertNotIn("<script>alert('xss')</script>", rendered)
        self.assertIn("&lt;script&gt;alert(&#39;xss&#39;)&lt;/script&gt;", rendered)
        self.assertNotIn('href="javascript:', rendered)

    def test_graph_unavailable_renders_pending_page_gracefully(self) -> None:
        self.sign_in()
        link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_id="r-existing",
            rationale="Queue opens when graph is down.",
        )
        with patch.object(self.graph, "fetch_node_properties", side_effect=ServiceUnavailable("down")):
            page = self.client.get("/suggestions")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Граф не отвечает", page.text)

    def test_two_step_compensation_version_conflict_neo4j_error_and_expired_claim(self) -> None:
        csrf = self.sign_in()

        s_step2_impl = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_url="https://github.com/step2/rollback-impl",
            rationale="Two-step rollback for implements.",
        )["suggestion_id"]
        with patch("pauk.admin.suggestion_routes.record_relationship_override", side_effect=AutoReconnect("down")):
            resp_s2 = self.client.post(f"/suggestions/{s_step2_impl}/approve", data={"csrf": csrf})
        self.assertEqual(resp_s2.status_code, 503)
        self.assertNotIn(("Repository", "github_step2_rollback-impl"), self.graph.nodes)
        self.assertIsNone(
            self.db[OVERRIDES].find_one({"_id": "node:Repository:github_step2_rollback-impl", "active": True})
        )
        self.assertNotIn("code_url", self.graph.nodes["Publication", "W1"])
        self.assertNotIn("has_code", self.graph.nodes["Publication", "W1"])
        self.assertEqual(link_suggestions.get(self.db, s_step2_impl)["status"], link_suggestions.PENDING)

        s_step2_ment = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.MENTIONS,
            repository_url="https://github.com/step2/rollback-ment",
            rationale="Two-step rollback for mentions.",
        )["suggestion_id"]
        with patch("pauk.admin.suggestion_routes.record_relationship_override", side_effect=AutoReconnect("down")):
            resp_m2 = self.client.post(f"/suggestions/{s_step2_ment}/approve", data={"csrf": csrf})
        self.assertEqual(resp_m2.status_code, 503)
        self.assertNotIn(("LinkCandidate", "https://github.com/step2/rollback-ment"), self.graph.nodes)
        self.assertIsNone(
            self.db[OVERRIDES].find_one(
                {"_id": "node:LinkCandidate:https://github.com/step2/rollback-ment", "active": True}
            )
        )
        self.assertEqual(link_suggestions.get(self.db, s_step2_ment)["status"], link_suggestions.PENDING)

        s_ft_vc = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.FULL_TEXT,
            evidence_url="https://arxiv.org/pdf/2501.99999.pdf",
            rationale="Concurrent update conflict test.",
        )["suggestion_id"]
        with patch.object(
            self.graph,
            "update_node_properties",
            side_effect=lambda *args, **kwargs: (self.graph.nodes[("Publication", "W1")], None),
        ):
            resp_vc = self.client.post(f"/suggestions/{s_ft_vc}/approve", data={"csrf": csrf})
        self.assertEqual(resp_vc.status_code, 303)
        self.assertIn("problem=", resp_vc.headers["location"])
        self.assertEqual(link_suggestions.get(self.db, s_ft_vc)["status"], link_suggestions.PENDING)

        s_neo_down = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_id="r-existing",
            rationale="Neo4j unavailable during approve.",
        )["suggestion_id"]
        with patch("pauk.admin.suggestion_routes._resolve_publication", side_effect=ServiceUnavailable("down")):
            resp_down = self.client.post(f"/suggestions/{s_neo_down}/approve", data={"csrf": csrf})
        self.assertEqual(resp_down.status_code, 503)
        self.assertEqual(link_suggestions.get(self.db, s_neo_down)["status"], link_suggestions.PENDING)

        s_expired = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_id="r-existing",
            rationale="Lease expiration on complete_approval.",
        )["suggestion_id"]
        with patch("pauk.admin.suggestion_routes.link_suggestions.complete_approval", return_value=None):
            resp_exp = self.client.post(f"/suggestions/{s_expired}/approve", data={"csrf": csrf})
        self.assertEqual(resp_exp.status_code, 303)
        self.assertIn("problem=", resp_exp.headers["location"])
        self.assertNotIn("done=approved", resp_exp.headers["location"])

        self.graph.add(
            "LinkCandidate",
            "https://github.com/step2/preexisting-cand",
            url="https://github.com/step2/preexisting-cand",
            host="github.com",
        )
        s_pre_fail = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.MENTIONS,
            repository_url="https://github.com/step2/preexisting-cand",
            rationale="Pre-existing candidate rollback test.",
        )["suggestion_id"]
        with patch("pauk.admin.suggestion_routes.record_relationship_override", side_effect=AutoReconnect("down")):
            resp_pre_fail = self.client.post(f"/suggestions/{s_pre_fail}/approve", data={"csrf": csrf})
        self.assertEqual(resp_pre_fail.status_code, 503)
        self.assertIsNone(
            self.db[OVERRIDES].find_one(
                {"_id": "node:LinkCandidate:https://github.com/step2/preexisting-cand", "active": True}
            )
        )
        self.assertEqual(link_suggestions.get(self.db, s_pre_fail)["status"], link_suggestions.PENDING)

        self.graph.add("Repository", "r-sess", url="https://github.com/org/session-expired")
        s_sess = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_id="r-sess",
            rationale="SessionExpired handling test.",
        )["suggestion_id"]
        with patch("pauk.admin.suggestion_routes._resolve_publication", side_effect=SessionExpired("expired")):
            resp_sess = self.client.post(f"/suggestions/{s_sess}/approve", data={"csrf": csrf})
        self.assertEqual(resp_sess.status_code, 503)
        self.assertEqual(link_suggestions.get(self.db, s_sess)["status"], link_suggestions.PENDING)

        s_mongo_done = link_suggestions.submit(
            self.db,
            publication_id="W2",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_id="r-sess",
            rationale="Mongo failure on complete_approval.",
        )["suggestion_id"]
        with patch("pauk.admin.suggestion_routes.link_suggestions.complete_approval", side_effect=AutoReconnect("down")):
            resp_mongo_done = self.client.post(f"/suggestions/{s_mongo_done}/approve", data={"csrf": csrf})
        self.assertEqual(resp_mongo_done.status_code, 503)

    def test_malformed_suggestion_documents_render_gracefully(self) -> None:
        self.sign_in()
        self.db[link_suggestions.COLLECTION].insert_one(
            {
                "_id": "sug_malformed_doc",
                "status": link_suggestions.PENDING,
                "submission_count": "not-an-int",
                "submitted_at": "2026-11-25T10:00:00Z",
                "publication_id": 123,
                "proposed_relation": None,
            }
        )
        resp = self.client.get("/suggestions")
        self.assertEqual(resp.status_code, 200)

    def test_suggestions_templates_have_no_interpuncts_and_sanitize_applying_by(self) -> None:
        csrf = self.sign_in()
        s_reopen = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_url="https://github.com/ui/no-dots",
            rationale="First rejection for prior display check.",
        )["suggestion_id"]
        self.client.post(f"/suggestions/{s_reopen}/reject", data={"csrf": csrf, "note": "first"})
        link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_url="https://github.com/ui/no-dots",
            rationale="Reopened with new rationale for prior banner.",
        )
        for tab in ("pending", "rejected"):
            self.assertNotIn("·", self.client.get(f"/suggestions?tab={tab}").text)

        self.db[link_suggestions.COLLECTION].insert_one(
            {
                "_id": "sug_missing_applying_by",
                "dedup_key": "k_missing_applying_by",
                "content_hash": "c_missing_applying_by",
                "status": link_suggestions.APPLYING,
                "active": True,
                "needs_recovery": True,
                "recovery_reason": "Earlier probe warning",
                "publication_id": "W1",
                "proposed_relation": link_suggestions.IMPLEMENTS,
                "repository_id": "r-existing",
                "rationale": "Missing applying_by display check.",
                "submitted_by": "mcp",
                "submitted_at": link_suggestions._now(),
                "submission_count": 1,
            }
        )
        page_html = self.client.get("/suggestions").text
        self.assertIn("обработка зависла (?)", page_html)
        self.assertNotIn("(None)", page_html)
        self.assertNotIn("Вернуть в ожидание", page_html)

    def test_implementation_approval_distinguishes_confirmed_and_uncertain_failure(self) -> None:
        from pauk.admin import suggestion_routes

        csrf = self.sign_in()

        s_create_err = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_url="https://github.com/err/create-edge-down",
            rationale="Confirmed non-write during DriverError.",
        )["suggestion_id"]
        with patch("pauk.admin.suggestion_routes.edit_implementation", side_effect=ServiceUnavailable("timeout")):
            resp = self.client.post(f"/suggestions/{s_create_err}/approve", data={"csrf": csrf})
        self.assertEqual(resp.status_code, 503)
        self.assertNotIn(("Repository", "github_err_create-edge-down"), self.graph.nodes)
        self.assertIsNone(
            self.db[OVERRIDES].find_one({"_id": "node:Repository:github_err_create-edge-down", "active": True})
        )
        self.assertEqual(link_suggestions.get(self.db, s_create_err)["status"], link_suggestions.PENDING)

        s_uncertain = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_url="https://github.com/err/uncertain-outcome",
            rationale="Both write and probe drop connection.",
        )["suggestion_id"]
        orig_edit = suggestion_routes.edit_implementation

        def commit_then_drop(*args, **kwargs):
            orig_edit(*args, **kwargs)
            raise ImplementationWriteUncertain("The result could not be verified")

        with patch("pauk.admin.suggestion_routes.edit_implementation", side_effect=commit_then_drop):
            resp = self.client.post(f"/suggestions/{s_uncertain}/approve", data={"csrf": csrf})
        self.assertEqual(resp.status_code, 503)
        stuck_doc = link_suggestions.get(self.db, s_uncertain)
        self.assertEqual(stuck_doc["status"], link_suggestions.APPLYING)
        self.assertTrue(stuck_doc["needs_recovery"])
        publication = self.graph.nodes["Publication", "W1"]
        self.assertTrue(publication["has_code"])
        self.assertEqual(json.loads(publication["code_url"]), ["https://github.com/err/uncertain-outcome"])
        reject_stuck = self.client.post(f"/suggestions/{s_uncertain}/reject", data={"csrf": csrf})
        self.assertEqual(reject_stuck.status_code, 303)
        self.assertIn("problem=", reject_stuck.headers["location"])
        self.assertEqual(link_suggestions.get(self.db, s_uncertain)["status"], link_suggestions.APPLYING)
        rec_partial = self.client.post(f"/suggestions/{s_uncertain}/recover", data={"csrf": csrf})
        self.assertEqual(rec_partial.status_code, 303)
        self.assertIn("problem=", rec_partial.headers["location"])
        self.assertEqual(link_suggestions.get(self.db, s_uncertain)["status"], link_suggestions.APPLYING)

    def test_create_node_driver_error_probing_and_recovery(self) -> None:
        from pauk.admin import suggestion_routes

        csrf = self.sign_in()

        s_cn_absent = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_url="https://github.com/cn/absent",
            rationale="create_node absent on DriverError.",
        )["suggestion_id"]
        with patch("pauk.admin.suggestion_routes.create_node", side_effect=ServiceUnavailable("down")):
            r_abs = self.client.post(f"/suggestions/{s_cn_absent}/approve", data={"csrf": csrf})
        self.assertEqual(r_abs.status_code, 503)
        self.assertEqual(link_suggestions.get(self.db, s_cn_absent)["status"], link_suggestions.PENDING)

        s_cn_commit = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_url="https://github.com/cn/committed",
            rationale="create_node committed despite DriverError.",
        )["suggestion_id"]
        orig_create_node = suggestion_routes.create_node

        def create_node_then_drop(*args, **kwargs):
            orig_create_node(*args, **kwargs)
            raise SessionExpired("lost reply")

        with patch("pauk.admin.suggestion_routes.create_node", side_effect=create_node_then_drop):
            r_com = self.client.post(f"/suggestions/{s_cn_commit}/approve", data={"csrf": csrf})
        self.assertEqual(r_com.status_code, 303)
        self.assertIn("done=approved", r_com.headers["location"])
        self.assertIsNotNone(self.db[OVERRIDES].find_one({"_id": "node:Repository:github_cn_committed", "op": CREATE}))

        s_cn_uncertain = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_url="https://github.com/cn/uncertain",
            rationale="create_node and probe both fail.",
        )["suggestion_id"]
        orig_fetch = self.graph.fetch_node_properties
        probe_calls = {"n": 0}

        def fail_on_cn_probe(label, node_id):
            if label == "Repository" and node_id == "github_cn_uncertain":
                probe_calls["n"] += 1
                if probe_calls["n"] >= 2:
                    raise ServiceUnavailable("probe down")
            return orig_fetch(label, node_id)

        with (
            patch("pauk.admin.suggestion_routes.create_node", side_effect=ServiceUnavailable("drop")),
            patch.object(self.graph, "fetch_node_properties", side_effect=fail_on_cn_probe),
        ):
            r_unc = self.client.post(f"/suggestions/{s_cn_uncertain}/approve", data={"csrf": csrf})
        self.assertEqual(r_unc.status_code, 503)
        unc_doc = link_suggestions.get(self.db, s_cn_uncertain)
        self.assertEqual(unc_doc["status"], link_suggestions.APPLYING)
        self.assertTrue(unc_doc["needs_recovery"])

    def test_undo_failure_during_record_marks_needs_recovery(self) -> None:
        csrf = self.sign_in()

        s_undo_drv = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_url="https://github.com/undo/driver-err",
            rationale="undo fails with DriverError.",
        )["suggestion_id"]
        with (
            patch("pauk.admin.suggestion_routes.record_relationship_override", side_effect=AutoReconnect("mongo")),
            patch("pauk.admin.suggestion_routes.rollback_implementation", side_effect=ServiceUnavailable("neo4j")),
        ):
            self.assertEqual(self.client.post(f"/suggestions/{s_undo_drv}/approve", data={"csrf": csrf}).status_code, 503)
        self.assertEqual(link_suggestions.get(self.db, s_undo_drv)["status"], link_suggestions.APPLYING)
        self.assertTrue(link_suggestions.get(self.db, s_undo_drv)["needs_recovery"])

        s_undo_false = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_url="https://github.com/undo/comp-false",
            rationale="compensation returns False during _record rollback.",
        )["suggestion_id"]
        with (
            patch("pauk.admin.suggestion_routes.record_relationship_override", side_effect=AutoReconnect("mongo")),
            patch("pauk.admin.suggestion_routes._compensate_created_node", return_value=False),
        ):
            self.assertEqual(
                self.client.post(f"/suggestions/{s_undo_false}/approve", data={"csrf": csrf}).status_code,
                503,
            )
        self.assertEqual(link_suggestions.get(self.db, s_undo_false)["status"], link_suggestions.APPLYING)
        self.assertTrue(link_suggestions.get(self.db, s_undo_false)["needs_recovery"])

    def test_recover_reconciles_applied_unapplied_partial_and_force_reset(self) -> None:
        from datetime import timedelta

        csrf = self.sign_in()

        s_rec_ok = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_url="https://github.com/err/complete-approval-down",
            rationale="Recovery completes committed approval.",
        )["suggestion_id"]
        with patch("pauk.admin.suggestion_routes.link_suggestions.complete_approval", side_effect=AutoReconnect("down")):
            self.assertEqual(
                self.client.post(f"/suggestions/{s_rec_ok}/approve", data={"csrf": csrf}).status_code,
                503,
            )
        rec_page = self.client.get("/suggestions").text
        self.assertIn(f"/suggestions/{s_rec_ok}/recover", rec_page)
        self.assertIn("Проверить и восстановить", rec_page)
        self.assertNotIn("Вернуть в ожидание", rec_page)
        rec_ok_resp = self.client.post(f"/suggestions/{s_rec_ok}/recover", data={"csrf": csrf})
        self.assertEqual(rec_ok_resp.status_code, 303)
        self.assertIn("done=recovered_approved", rec_ok_resp.headers["location"])
        self.assertEqual(link_suggestions.get(self.db, s_rec_ok)["status"], link_suggestions.APPROVED)
        self.assertFalse(link_suggestions.get(self.db, s_rec_ok)["active"])

        s_rec_none = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_url="https://github.com/err/never-wrote",
            rationale="Lease expired before any graph write.",
        )["suggestion_id"]
        claimed_none = link_suggestions.claim_for_apply(self.db, s_rec_none, "user:crashed")
        self.db[link_suggestions.COLLECTION].update_one(
            {"_id": s_rec_none},
            {
                "$set": {
                    "applying_at": claimed_none["applying_at"]
                    - timedelta(seconds=link_suggestions.APPLYING_LEASE_SECONDS + 10)
                }
            },
        )
        self.assertIn("problem=", self.client.post(f"/suggestions/{s_rec_none}/reject", data={"csrf": csrf}).headers["location"])
        self.assertEqual(link_suggestions.get(self.db, s_rec_none)["status"], link_suggestions.APPLYING)
        rec_none_resp = self.client.post(f"/suggestions/{s_rec_none}/recover", data={"csrf": csrf})
        self.assertIn("done=recovered_pending", rec_none_resp.headers["location"])
        self.assertEqual(link_suggestions.get(self.db, s_rec_none)["status"], link_suggestions.PENDING)
        self.assertIn("done=rejected", self.client.post(f"/suggestions/{s_rec_none}/reject", data={"csrf": csrf}).headers["location"])
        self.assertEqual(link_suggestions.get(self.db, s_rec_none)["status"], link_suggestions.REJECTED)

        s_rec_ok_btn2 = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_url="https://github.com/err/complete-approval-force-reset",
            rationale="Secondary reset button must still inspect graph before returning to pending.",
        )["suggestion_id"]
        with patch("pauk.admin.suggestion_routes.link_suggestions.complete_approval", side_effect=AutoReconnect("down")):
            self.assertEqual(
                self.client.post(f"/suggestions/{s_rec_ok_btn2}/approve", data={"csrf": csrf}).status_code,
                503,
            )
        rec_force_resp = self.client.post(
            f"/suggestions/{s_rec_ok_btn2}/recover",
            data={"csrf": csrf, "force_reset": "1"},
        )
        self.assertEqual(rec_force_resp.status_code, 303)
        self.assertIn("done=recovered_approved", rec_force_resp.headers["location"])
        self.assertEqual(link_suggestions.get(self.db, s_rec_ok_btn2)["status"], link_suggestions.APPROVED)
        self.assertFalse(link_suggestions.get(self.db, s_rec_ok_btn2)["active"])
        self.assertIn("problem=", self.client.post(f"/suggestions/{s_rec_ok_btn2}/reject", data={"csrf": csrf}).headers["location"])
        self.assertEqual(link_suggestions.get(self.db, s_rec_ok_btn2)["status"], link_suggestions.APPROVED)

        s_partial = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_url="https://github.com/err/partial-blocks-reset",
            rationale="Partial state stays applying on both recover buttons until reconciled.",
        )["suggestion_id"]
        self.graph.add(
            "Repository",
            "github_err_partial-blocks-reset",
            url="https://github.com/err/partial-blocks-reset",
            name="partial-blocks-reset",
        )
        self.graph.relationships[("Repository", "IMPLEMENTS", "Publication", "github_err_partial-blocks-reset", "W1")] = {}
        partial_claim = link_suggestions.claim_for_apply(self.db, s_partial, "user:roman")
        link_suggestions.mark_needs_recovery(
            self.db, s_partial, partial_claim["apply_token"], reason="Verified partial edge manually"
        )
        for data in ({"csrf": csrf}, {"csrf": csrf, "force_reset": "1"}):
            partial_resp = self.client.post(f"/suggestions/{s_partial}/recover", data=data)
            self.assertEqual(partial_resp.status_code, 303)
            self.assertIn("problem=", partial_resp.headers["location"])
            self.assertEqual(link_suggestions.get(self.db, s_partial)["status"], link_suggestions.APPLYING)
            self.assertTrue(link_suggestions.get(self.db, s_partial)["needs_recovery"])
        self.assertIn("problem=", self.client.post(f"/suggestions/{s_partial}/reject", data={"csrf": csrf}).headers["location"])
        self.assertEqual(link_suggestions.get(self.db, s_partial)["status"], link_suggestions.APPLYING)

        self.graph.relationships.pop(("Repository", "IMPLEMENTS", "Publication", "github_err_partial-blocks-reset", "W1"))
        self.graph.nodes.pop(("Repository", "github_err_partial-blocks-reset"))
        self.assertIn(
            "done=recovered_pending",
            self.client.post(
                f"/suggestions/{s_partial}/recover",
                data={"csrf": csrf, "force_reset": "1"},
            ).headers["location"],
        )
        self.assertEqual(link_suggestions.get(self.db, s_partial)["status"], link_suggestions.PENDING)

    def test_undo_full_text_preserves_preexisting_pdf_urls(self) -> None:
        csrf = self.sign_in()
        s_dup = link_suggestions.submit(
            self.db,
            publication_id="W2",
            proposed_relation=link_suggestions.FULL_TEXT,
            evidence_url="https://example.org/already.pdf",
            rationale="URL was already in Publication.pdf_urls before approval.",
        )["suggestion_id"]
        self.assertIn(
            "done=approved",
            self.client.post(f"/suggestions/{s_dup}/approve", data={"csrf": csrf}).headers["location"],
        )
        decision = self.db[OVERRIDES].find_one({"_id": "node:Publication:W2"})
        undo_resp = self.client.post(
            "/overrides/undo",
            data={
                "csrf": csrf,
                "kind": "node",
                "op": "set",
                "label": "Publication",
                "target_id": "W2",
                "seen_write": decision["write_id"],
            },
        )
        self.assertEqual(undo_resp.status_code, 303)
        self.assertEqual(
            self.graph.nodes[("Publication", "W2")]["pdf_urls"],
            ["https://example.org/already.pdf"],
        )

    def test_recover_auth_csrf_errors_and_relation_types(self) -> None:
        from pauk.graph.overrides import record_override

        csrf = self.sign_in()
        self.assertEqual(self.client.post("/suggestions/sug_missing/recover", data={"csrf": csrf}).status_code, 404)
        self.assertEqual(self.client.post("/suggestions/sug_missing/recover", data={"csrf": "bad"}).status_code, 403)
        guest_csrf = self.sign_in("guest")
        self.assertEqual(self.client.post("/suggestions/sug_missing/recover", data={"csrf": guest_csrf}).status_code, 403)
        csrf = self.sign_in("roman")

        cand_url = "https://github.com/other/set-candidate"
        self.graph.add("LinkCandidate", cand_url, url=cand_url, host="github.com")
        record_override(self.db, "LinkCandidate", cand_url, SET, {"host": "github.com"}, actor="user:roman")
        s_ment_rec = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.MENTIONS,
            repository_url=cand_url,
            rationale="LinkCandidate with SET override recovery.",
        )["suggestion_id"]
        with patch("pauk.admin.suggestion_routes.link_suggestions.complete_approval", side_effect=AutoReconnect("down")):
            self.assertEqual(self.client.post(f"/suggestions/{s_ment_rec}/approve", data={"csrf": csrf}).status_code, 503)
        self.assertIn(
            "done=recovered_approved",
            self.client.post(f"/suggestions/{s_ment_rec}/recover", data={"csrf": csrf}).headers["location"],
        )

        self.graph.relationships[("Repository", "IMPLEMENTS", "Publication", "r-existing", "W1")] = {}
        s_ni_rec = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.NOT_IMPLEMENTS,
            repository_id="r-existing",
            rationale="NOT_IMPLEMENTS recovery.",
        )["suggestion_id"]
        with patch("pauk.admin.suggestion_routes.link_suggestions.complete_approval", side_effect=AutoReconnect("down")):
            self.assertEqual(self.client.post(f"/suggestions/{s_ni_rec}/approve", data={"csrf": csrf}).status_code, 503)
        before_recover = link_suggestions.get(self.db, s_ni_rec)
        with patch(
            "pauk.admin.suggestion_routes.edit_implementation",
            side_effect=ImplementationWriteUncertain("No confirmation from Neo4j"),
        ):
            response = self.client.post(f"/suggestions/{s_ni_rec}/recover", data={"csrf": csrf})
        self.assertEqual(response.status_code, 503)
        after_recover = link_suggestions.get(self.db, s_ni_rec)
        self.assertTrue(after_recover["needs_recovery"])
        self.assertEqual(after_recover["recovery_reason"], before_recover["recovery_reason"])
        self.assertIn(
            "done=recovered_approved",
            self.client.post(f"/suggestions/{s_ni_rec}/recover", data={"csrf": csrf}).headers["location"],
        )

        s_ft_rec = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.FULL_TEXT,
            evidence_url="https://arxiv.org/pdf/2501.55555.pdf",
            rationale="FULL_TEXT recovery and failure reason preservation.",
        )["suggestion_id"]
        ft_claim = link_suggestions.claim_for_apply(self.db, s_ft_rec, "user:roman")
        link_suggestions.mark_needs_recovery(self.db, s_ft_rec, ft_claim["apply_token"], reason="Keep my reason")
        with patch("pauk.admin.suggestion_routes._inspect_applied_state", side_effect=ServiceUnavailable("neo down")):
            self.assertEqual(self.client.post(f"/suggestions/{s_ft_rec}/recover", data={"csrf": csrf}).status_code, 503)
        kept = link_suggestions.get(self.db, s_ft_rec)
        self.assertTrue(kept["needs_recovery"])
        self.assertEqual(kept["recovery_reason"], "Keep my reason")
        self.assertIn(
            "done=recovered_pending",
            self.client.post(f"/suggestions/{s_ft_rec}/recover", data={"csrf": csrf}).headers["location"],
        )
        self.assertEqual(link_suggestions.get(self.db, s_ft_rec)["status"], link_suggestions.PENDING)

    def test_recovery_does_not_claim_shared_effect_from_another_suggestion(self) -> None:
        from datetime import timedelta

        csrf = self.sign_in("roman")
        first = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_id="r-existing",
            rationale="First claim uses the known repository id.",
        )["suggestion_id"]
        self.assertIn(
            "done=approved",
            self.client.post(f"/suggestions/{first}/approve", data={"csrf": csrf}).headers["location"],
        )

        second = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_url="https://github.com/org/existing",
            rationale="Second claim resolves to the same repository by URL.",
        )["suggestion_id"]
        claim = link_suggestions.claim_for_apply(self.db, second, "user:crashed")
        self.db[link_suggestions.COLLECTION].update_one(
            {"_id": second},
            {
                "$set": {
                    "applying_at": claim["applying_at"]
                    - timedelta(seconds=link_suggestions.APPLYING_LEASE_SECONDS + 10)
                }
            },
        )
        recovered = self.client.post(f"/suggestions/{second}/recover", data={"csrf": csrf})
        self.assertIn("done=recovered_pending", recovered.headers["location"])
        self.assertEqual(link_suggestions.get(self.db, second)["status"], link_suggestions.PENDING)

    def test_full_text_recovery_uses_the_original_decision_after_a_fold(self) -> None:
        csrf = self.sign_in("roman")
        url = "https://example.org/review.pdf"
        suggestion_id = link_suggestions.submit(
            self.db, publication_id="W1", proposed_relation=link_suggestions.FULL_TEXT,
            evidence_url=url, rationale="The approval was committed before the publication was folded.",
        )["suggestion_id"]
        with patch("pauk.admin.suggestion_routes.link_suggestions.complete_approval", side_effect=AutoReconnect("down")):
            self.assertEqual(self.client.post(f"/suggestions/{suggestion_id}/approve", data={"csrf": csrf}).status_code, 503)
        old = self.graph.nodes.pop(("Publication", "W1"))
        self.graph.add("Publication", "W3", merged_ids=["W1"], pdf_urls=old["pdf_urls"])

        recovered = self.client.post(f"/suggestions/{suggestion_id}/recover", data={"csrf": csrf})
        self.assertIn("done=recovered_approved", recovered.headers["location"])
        decision = link_suggestions.get(self.db, suggestion_id)
        self.assertEqual(decision["status"], link_suggestions.APPROVED)
        self.assertEqual(decision["applied_effect"]["publication_id"], "W3")
        self.assertEqual(decision["applied_effect"]["evidence_url"], url)

    def test_implementation_recovery_uses_active_decisions_after_both_nodes_fold(self) -> None:
        csrf = self.sign_in()
        for relation in (link_suggestions.IMPLEMENTS, link_suggestions.NOT_IMPLEMENTS):
            with self.subTest(relation=relation):
                old_pub, survivor = f"W-old-{relation}", f"W-{relation}"
                old_repo = f"github_org_{relation}-old"
                repo, url = f"r-{relation}", f"https://github.com/org/{relation}"
                old_url = url + "-old"
                self.graph.add("Publication", old_pub)
                edge_before = ("Repository", "IMPLEMENTS", "Publication", old_repo, old_pub)
                linked = relation == link_suggestions.IMPLEMENTS
                other_alias = f"r-other-{relation}"
                record_relationship_override(
                    self.db, "Repository", "IMPLEMENTS", "Publication", other_alias, old_pub,
                    op=LINK if linked else DELETE, applied_suggestion_id="sug_other",
                )
                if not linked:
                    self.graph.add("Repository", old_repo, url=old_url)
                    self.graph.relationships[edge_before] = {"confirmed": True}
                reference = {"repository_url": old_url} if linked else {"repository_id": old_repo}
                suggestion = link_suggestions.submit(
                    self.db, publication_id=old_pub, proposed_relation=relation,
                    rationale="The decision was written before both endpoints folded.", **reference,
                )["suggestion_id"]
                with patch("pauk.admin.suggestion_routes.link_suggestions.complete_approval", side_effect=AutoReconnect):
                    response = self.client.post(f"/suggestions/{suggestion}/approve", data={"csrf": csrf})
                self.assertEqual(response.status_code, 503)
                self.graph.nodes.pop(("Repository", old_repo))
                self.graph.nodes.pop(("Publication", old_pub))
                self.graph.add("Repository", repo, url=url, cited_urls=[old_url], merged_ids=[other_alias, old_repo])
                self.graph.add("Publication", survivor, merged_ids=[old_pub], has_code=not linked,
                               **({"code_url": old_url} if not linked else {}))
                edge_after = ("Repository", "IMPLEMENTS", "Publication", repo, survivor)
                if linked:
                    self.graph.relationships[edge_after] = self.graph.relationships.pop(edge_before)
                response = self.client.post(f"/suggestions/{suggestion}/recover", data={"csrf": csrf})
                self.assertIn("done=recovered_approved", response.headers["location"])
                effect = link_suggestions.get(self.db, suggestion)["applied_effect"]
                self.assertEqual(effect["publication_id"], survivor)
                self.assertEqual(effect["repository_id"], repo)
                publication = self.graph.nodes["Publication", survivor]
                self.assertEqual(publication["has_code"], linked)
                if linked:
                    self.assertTrue(effect["created_repository"])
                    self.assertEqual(json.loads(publication["code_url"]), [url])
                else:
                    self.assertNotIn("code_url", publication)

    def test_implementation_recovery_cannot_confirm_superseded_or_withdrawn_decisions(self) -> None:
        csrf = self.sign_in()
        relation_type = ("Repository", "IMPLEMENTS", "Publication")
        for active_override in (LINK, DELETE, None):
            with self.subTest(active_override=active_override):
                alias = f"old-{active_override}"
                canonical = f"canonical-{active_override}"
                self.graph.add("Publication", canonical, merged_ids=[alias])
                self.graph.add("Repository", canonical, merged_ids=[alias], url=f"https://github.com/org/{canonical}")
                self.graph.relationships[(*relation_type, canonical, canonical)] = {}
                suggestion = link_suggestions.submit(
                    self.db, publication_id=alias, proposed_relation=link_suggestions.IMPLEMENTS,
                    repository_id=alias, rationale="The earlier approval is no longer authoritative.",
                )["suggestion_id"]
                claim = link_suggestions.claim_for_apply(self.db, suggestion, "user:roman")
                link_suggestions.mark_needs_recovery(self.db, suggestion, claim["apply_token"])
                record_relationship_override(
                    self.db, *relation_type, alias, alias, op=LINK, applied_suggestion_id=suggestion,
                )
                if active_override is not None:
                    record_relationship_override(
                        self.db, *relation_type, canonical, canonical, op=active_override,
                        applied_suggestion_id="sug_other",
                    )
                else:
                    deactivate_relationship_override(self.db, *relation_type, alias, alias)
                response = self.client.post(f"/suggestions/{suggestion}/recover", data={"csrf": csrf})
                self.assertEqual(response.status_code, 303)
                self.assertNotIn("done=recovered_approved", response.headers["location"])
                self.assertNotEqual(link_suggestions.get(self.db, suggestion)["status"], link_suggestions.APPROVED)
                self.assertNotIn("code_url", self.graph.nodes["Publication", canonical])

    def test_full_text_recovery_keeps_graph_only_new_url_ambiguous(self) -> None:
        from datetime import timedelta

        csrf = self.sign_in("roman")
        first_url = "https://example.org/first.pdf"
        second_url = "https://example.org/second.pdf"
        first = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.FULL_TEXT,
            evidence_url=first_url,
            rationale="First PDF creates foreign provenance on the shared override.",
        )["suggestion_id"]
        self.assertIn(
            "done=approved",
            self.client.post(f"/suggestions/{first}/approve", data={"csrf": csrf}).headers["location"],
        )

        second = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.FULL_TEXT,
            evidence_url=second_url,
            rationale="Second PDF was written to Neo4j before the process stopped.",
        )["suggestion_id"]
        claim = link_suggestions.claim_for_apply(self.db, second, "user:crashed")
        self.graph.nodes[("Publication", "W1")]["pdf_urls"].append(second_url)
        self.db[link_suggestions.COLLECTION].update_one(
            {"_id": second},
            {
                "$set": {
                    "applying_at": claim["applying_at"]
                    - timedelta(seconds=link_suggestions.APPLYING_LEASE_SECONDS + 10)
                }
            },
        )
        recovered = self.client.post(f"/suggestions/{second}/recover", data={"csrf": csrf})
        self.assertIn("problem=", recovered.headers["location"])
        self.assertEqual(link_suggestions.get(self.db, second)["status"], link_suggestions.APPLYING)

    def test_suggestions_page_falls_back_on_neo4j_query_error(self) -> None:
        self.sign_in("roman")
        link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_id="r-existing",
            rationale="Neo4j unavailable while rendering card details.",
        )
        with patch("pauk.admin.suggestion_routes._resolve_publication", side_effect=Neo4jError("query failed")):
            response = self.client.get("/suggestions")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Граф не отвечает", response.text)

    def test_full_text_already_present_preserves_graph_version(self) -> None:
        from neo4j.time import DateTime

        from pauk.graph.overrides import override_id, record_override

        csrf = self.sign_in()
        self.graph.nodes[("Publication", "W2")]["updated_at"] = DateTime(2026, 11, 27, 9, 0, 0)
        record_override(
            self.db,
            "Publication",
            "W2",
            SET,
            {"title": "Paper Two"},
            actor="user:roman",
            graph_updated_at=DateTime(2026, 11, 27, 9, 0, 0),
        )
        s_ft_keep = link_suggestions.submit(
            self.db,
            publication_id="W2",
            proposed_relation=link_suggestions.FULL_TEXT,
            evidence_url="https://example.org/already.pdf",
            rationale="Preserve existing graph_version.",
        )["suggestion_id"]
        self.assertIn(
            "done=approved",
            self.client.post(f"/suggestions/{s_ft_keep}/approve", data={"csrf": csrf}).headers["location"],
        )
        w2_ov = self.db[OVERRIDES].find_one({"_id": override_id("Publication", "W2")})
        self.assertIn("graph_version", w2_ov)
