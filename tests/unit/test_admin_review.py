import re
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import mongomock
from fastapi.testclient import TestClient
from neo4j.exceptions import ServiceUnavailable

from pauk.abstracts import semantic_abstract_provenance
from pauk.admin import deps
from pauk.admin.app import build
from pauk.admin.auth import create_user
from pauk.admin.review_routes import PAGE, TABS, _reason_words, _shown
from pauk.aliases import MergeAliasConflict, flatten_merges
from pauk.graph.alias_review import record_alias_conflict
from pauk.graph.jsonl_loader import load_prepared_rows
from pauk.graph.load import ENTITY_FILES
from pauk.graph.mutations import merge_nodes
from pauk.graph.overrides import COLLECTION, DELETE, apply_overrides, record_relationship_override
from pauk.graph.version_link import run_version_pair
from pauk.jobs import locks, store
from pauk.jobs.models import GRAPH, JobKind, JobState
from pauk.models import GitHubProfile, Person, Publication
from pauk.pipeline.stages.github_match import GitHubMatchStage, hold_reason
from pauk.settings import Settings
from pauk.storage import PreparedStore, RawStore, review
from tests.unit.admin_forms import RenderedForms
from tests.unit.test_admin_nodes import FakePanelGraph
from tests.unit.test_review_store import held_group, held_pair
from tests.unit.test_version_link import SPIDER_ABSTRACT


class AliasIncidentPageTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().alias_review
        with self.assertRaises(MergeAliasConflict) as caught:
            flatten_merges([("A", "B"), ("A", "C")], label="Person")
        record_alias_conflict(self.db, caught.exception, "publish:example")
        app = build(Settings(), self.db)
        app.dependency_overrides[deps.get_session] = lambda: {
            "login": "audit", "role": "editor", "csrf": "local-test-token"}
        app.dependency_overrides[deps.graph_if_up] = lambda: None
        self.client = TestClient(app, follow_redirects=False)
        self.addCleanup(self.client.close)

    def test_alias_incident_displays_edges_and_no_identity_answer_form(self):
        response = self.client.get("/review")
        self.assertEqual(response.status_code, 200)
        for text in ("конфликт алиасов", "A → B", "A → C", "publish:example",
                     "Требуется исправить историю слияний"):
            self.assertIn(text, response.text)
        self.assertNotIn('action="/review/answer"', response.text)
        self.assertNotIn('action="/review/withdraw"', response.text)

    def test_alias_actions_and_disguised_group_actions_are_rejected(self):
        for kind in (review.ALIAS, review.GROUP, review.PAIR):
            members = "A,B" if kind == review.PAIR else "A,B,C"
            for verdict in ("same", "different", "split", "skip", "choose"):
                with self.subTest(kind=kind, verdict=verdict):
                    response = self.client.post("/review/answer", data={
                        "csrf": "local-test-token", "kind": kind, "members": members,
                        "same": ["A", "B"], "verdict": verdict, "tab": "open"})
                    self.assertEqual(response.status_code, 400)
            response = self.client.post("/review/withdraw", data={
                "csrf": "local-test-token", "kind": kind, "members": members})
            self.assertEqual(response.status_code, 400)
        self.assertEqual(review.decisions(self.db), {})
        self.assertEqual(review.count(self.db, answered=False, skipped=False), 1)

    def test_expanded_group_submission_cannot_leave_partial_identity_answers(self):
        response = self.client.post("/review/answer", data={
            "csrf": "local-test-token", "kind": review.GROUP, "members": "A,B,C,X",
            "same": ["A", "X"], "verdict": "split", "tab": "open"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(review.decisions(self.db), {})
        self.assertEqual(self.db.review_pairs.count_documents({}), 1)


class ReviewPageTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        create_user(self.db, "guest", "hunter2", role="viewer")
        review.record_held(self.db, [
            held_pair("A1", "A2"),
            held_pair("A3", "A4", because="only one person is ITMO-affiliated"),
            held_group(),
        ])
        self.client = TestClient(build(Settings(), self.db), follow_redirects=False)

    def sign_in(self, login="roman"):
        self.client.post("/login", data={"login": login, "password": "hunter2"})

    def test_unrelated_question_does_not_invent_zero_coauthors(self):
        row = {
            "_id": "github_person:A1:ada",
            "kind": review.GITHUB,
            "members": ["A1", "ada"],
            "evidence": {},
        }
        self.assertIsNone(_shown(row)["shared_coauthors"])

    def test_explicit_zero_coauthors_is_preserved(self):
        row = {
            "_id": "person_pair:A1:A2",
            "kind": review.PAIR,
            "members": ["A1", "A2"],
            "evidence": {"shared_coauthors": 0, "shared_authors": ["A3"]},
        }
        self.assertEqual(_shown(row)["shared_coauthors"], 0)

    def csrf(self):
        body = self.client.get("/review").text
        return body.split('name="csrf" value="')[1].split('"')[0]

    def answer(self, members, verdict, kind=review.PAIR, note=""):
        return self.client.post("/review/answer", data={
            "csrf": self.csrf(), "kind": kind, "members": ",".join(members),
            "verdict": verdict, "note": note})

    def test_the_queue_is_closed_without_a_session(self):
        self.assertEqual(self.client.get("/review").status_code, 401)

    def test_the_default_tab_holds_back_the_long_pile(self):
        self.sign_in()
        body = self.client.get("/review").text
        # The pair worth asking about and the refused group, not the
        # "only one is ITMO" pair.
        # Bare IDs can occur by chance inside the random CSRF token.
        self.assertRegex(body, r'href="/nodes/Person/A1(?:\?|")')
        self.assertNotRegex(body, r'href="/nodes/Person/A4(?:\?|")')

    def test_every_question_is_reachable(self):
        # Nothing the page filters is hidden from it.
        self.sign_in()
        self.assertRegex(self.client.get("/review", params={"tab": "open"}).text, r'href="/nodes/Person/A4(?:\?|")')

    def test_a_viewer_sees_the_queue_without_the_buttons(self):
        self.sign_in(login="guest")
        body = self.client.get("/review").text
        self.assertRegex(body, r'href="/nodes/Person/A1(?:\?|")')
        self.assertNotIn("/review/answer", body)

    def test_a_viewer_cannot_answer(self):
        # The token has to be the viewer's own, from the viewer's own
        # session. Borrowing an editor's token proves only that the CSRF
        # check works, which is a different test.
        self.sign_in(login="guest")
        response = self.client.post("/review/answer", data={
            "csrf": self.csrf(), "kind": review.PAIR, "members": "A1,A2",
            "verdict": "different"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(review.count(self.db, answered=True), 0)

    def test_single_model_answer_is_visible_without_a_fake_second_vote(self):
        row = held_pair("A1", "A2")
        row.update(input_route="qwen_first", model_verdicts={
            "single": {"decision": "review", "confidence": 0.8, "reason": "<script>ambiguous</script>"},
        })
        review.record_held(self.db, [row], source=review.STAGE)
        self.sign_in()
        body = self.client.get("/review").text
        self.assertIn("Решение Qwen", body)
        self.assertIn("нужно ревью", body)
        self.assertIn("&lt;script&gt;ambiguous&lt;/script&gt;", body)
        self.assertNotIn("Второй запрос", body)

    def test_both_model_answers_are_visible_and_escaped(self):
        row = held_pair("A1", "A2")
        row.update(input_route="surname_mismatch", model_verdicts={
            "first": {"duplicate": True, "confidence": .91, "reason": "<script>bad()</script>",
                      "support": ["shared_work"], "risk": []},
            "second": {"duplicate": False, "confidence": .83, "reason": "different surnames",
                       "support": [], "risk": ["name_conflict"]},
        })
        review.record_held(self.db, [row])
        self.sign_in()
        response = self.client.get("/review?tab=open")
        self.assertEqual(response.status_code, 200)
        for value in ("Ответы Qwen", "surname_mismatch", "дубль", "разные", "91%", "83%",
                      "shared_work", "name_conflict", "different surnames", "&lt;script&gt;"):
            self.assertIn(value, response.text)
        self.assertNotIn("<script>bad()</script>", response.text)

    def test_missing_second_model_answer_is_not_shown_as_negative(self):
        row = held_pair("A1", "A2")
        row.update(input_route="qwen_first", model_verdicts={
            "first": {"duplicate": True, "confidence": .9, "reason": "same researcher",
                      "support": [], "risk": []},
            "second": None,
        })
        review.record_held(self.db, [row])
        self.sign_in()
        response = self.client.get("/review?tab=open")
        self.assertEqual(response.status_code, 200)
        self.assertIn("same researcher", response.text)
        second = response.text.split("Второй запрос:</b>")[1].split("</div>")[0]
        self.assertIn("ответ отсутствует", second)
        self.assertNotIn("разные", second)

    def test_answering_records_the_verdict_and_who_gave_it(self):
        self.sign_in()
        self.assertEqual(self.answer(["A1", "A2"], "different", note="two physicists").status_code,
                         303)
        (row,) = review.questions(self.db, answered=True)
        self.assertEqual(row["verdict"], review.DIFFERENT)
        self.assertEqual(row["actor"], "user:roman")
        self.assertEqual(row["note"], "two physicists")

    def test_a_form_without_its_token_changes_nothing(self):
        self.sign_in()
        response = self.client.post("/review/answer", data={
            "csrf": "stale", "kind": review.PAIR, "members": "A1,A2", "verdict": "same"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(review.count(self.db, answered=True), 0)

    def test_skipping_is_not_an_answer(self):
        self.sign_in()
        self.answer(["A1", "A2"], "skip")
        self.assertEqual(review.decisions(self.db), {})
        self.assertEqual(review.count(self.db, skipped=True), 1)

    def test_a_group_cannot_be_called_one_person(self):
        self.sign_in()
        response = self.answer(["A1", "A2", "A3"], "same", kind=review.GROUP)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(review.count(self.db, answered=True), 0)

    def test_the_group_row_offers_no_such_button(self):
        # The refusal above is the backstop; the page should not put the
        # button there in the first place.
        self.sign_in()
        body = self.client.get("/review").text
        group_row = body.split("группа из")[1].split("</tr>")[0]
        self.assertNotIn('value="same"', group_row)
        self.assertIn("оставить раздельно", group_row)

    def test_an_unknown_verdict_is_refused(self):
        self.sign_in()
        self.assertEqual(self.answer(["A1", "A2"], "maybe").status_code, 400)

    def test_withdrawing_puts_the_question_back_in_the_queue(self):
        self.sign_in()
        self.answer(["A1", "A2"], "different")
        self.assertEqual(review.count(self.db, answered=False, skipped=False), 2)
        response = self.client.post("/review/withdraw", data={
            "csrf": self.csrf(), "kind": review.PAIR, "members": "A1,A2"})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(review.count(self.db, answered=True), 0)
        self.assertEqual(review.count(self.db, answered=False, skipped=False), 3)

    def test_names_are_shown_against_the_right_people(self):
        row = held_pair()
        row["person_a"], row["name_a"] = "A9", "Zinaida Orlova"
        row["person_b"], row["name_b"] = "A0", "Ivan Smirnov"
        review.record_held(self.db, [row])
        self.sign_in()
        body = self.client.get("/review").text
        first = body.index("Ivan Smirnov")
        self.assertLess(first, body.index("Zinaida Orlova"))
        self.assertLess(body.index("A0", first - 400), body.index("Zinaida Orlova"))

    def test_a_two_word_field_is_named_whole(self):
        # The field is the whole phrase "staff record", not the word before
        # "values" taken alone.
        self.assertEqual(_reason_words("group spans 2 distinct staff record values"),
                         "в группе 2 разных значения поля «запись в каталоге»")

    def test_the_count_agrees_with_its_noun(self):
        self.assertEqual(_reason_words("group spans 5 distinct email values"),
                         "в группе 5 разных значений поля email")

    def test_every_reason_the_account_matcher_gives_is_in_russian(self):
        for reason in (hold_reason(["name_exact"]), hold_reason(["name_fuzzy"]),
                       hold_reason(["name_exact"], ambiguous=True),
                       hold_reason(["name_exact"], contested=True)):
            self.assertNotEqual(_reason_words(reason), reason, reason)

    def test_the_reason_is_shown_in_russian(self):
        self.sign_in()
        body = self.client.get("/review", params={"tab": "open"}).text
        self.assertIn("одинаковое имя, ничем не подтверждено", body)
        self.assertIn("только один из двоих в ИТМО", body)
        self.assertIn("разных значения поля ORCID", body)


if __name__ == "__main__":
    unittest.main()


class AnsweredTabTest(unittest.TestCase):
    """What the page promises about an answer has to be true of it."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        review.record_held(self.db, [held_pair("A1", "A2"), held_pair("A3", "A4")])
        self.client = TestClient(build(Settings(), self.db), follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})

    def body(self):
        return self.client.get("/review", params={"tab": "answered"}).text

    def test_a_merge_says_when_it_will_happen(self):
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.SAME)
        self.assertIn("склеится при следующем прогоне", self.body())

    def test_a_merge_that_happened_says_so_instead(self):
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.SAME)
        review.mark_applied(self.db, review.PAIR, ["A1", "A2"])
        body = self.body()
        self.assertIn("склеено", body)
        self.assertNotIn("склеится при следующем прогоне", body)

    def test_keeping_two_people_apart_promises_no_merge(self):
        # There is nothing to apply: the answer only stops the rules from
        # merging the pair later.
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.DIFFERENT)
        self.assertNotIn("склеится", self.body())


class FoldNowTest(unittest.TestCase):
    """A confirmed pair is folded at once when both people are in the graph.

    The queue is fed by two passes. One runs inside a collection, before
    anything is published, and names people who have no nodes yet; the
    other runs over the graph itself. Only the second can be acted on
    immediately, and the page has to say which happened.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        review.record_held(self.db, [held_pair("A1", "A2")])
        self.graph = FakePanelGraph()
        app = build(Settings(), self.db)
        app.dependency_overrides[deps.graph_if_up] = lambda: self.graph
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})

    def csrf(self):
        return self.client.get("/review").text.split('name="csrf" value="')[1].split('"')[0]

    def answer(self, verdict="same", members=("A1", "A2")):
        return self.client.post("/review/answer", data={
            "csrf": self.csrf(), "kind": review.PAIR,
            "members": ",".join(members), "verdict": verdict})

    def _edit_and_fold(self, *edited):
        self.client.app.dependency_overrides[deps.graph_for] = lambda: self.graph
        for key, accounts in (("A1", ["first", "second"]), ("A2", ["third", "fourth"])):
            self.graph.add("Person", key, name_raw="Ivan Smirnov", github=accounts[0], github_accounts=accounts)
            if key in edited:
                self._edit_accounts(key)
        self.assertIn("done=merged", self.answer().headers["location"])

    def _edit_accounts(self, key: str) -> None:
        form = RenderedForms(self.client.get(f"/nodes/Person/{key}").text).with_button("Сохранить")
        form["fields"]["github_accounts"] = f'["manual{key}"]'
        self.assertEqual(self.client.post(form["action"], data=form["fields"]).status_code, 303)

    def test_edit_after_merge_undo_alias_first(self) -> None:
        self._edit_and_fold("A2")
        self._edit_accounts("A1")
        self.assertEqual(self._undo_accounts("A2"), ["manualA1"])
        self.assertEqual(self._undo_accounts("A1"), ["first", "second", "third", "fourth"])

    def test_edit_after_merge_undo_survivor_first(self) -> None:
        self._edit_and_fold("A2")
        self._edit_accounts("A1")
        self.assertEqual(self._undo_accounts("A1"), ["first", "second", "manualA2"])
        self.assertEqual(self._undo_accounts("A2"), ["first", "second", "third", "fourth"])

    def test_partial_split_preserves_remaining_alias_edit(self) -> None:
        self._edit_and_fold("A2")
        self.graph.add("Person", "A3", name_raw="Ivan Smirnov", github="fifth", github_accounts=["fifth"])
        review.record_held(self.db, [held_pair("A1", "A3")])
        self.assertIn("done=merged", self.answer(members=("A1", "A3")).headers["location"])
        PreparedStore(self.db, "sample").write_models("persons", [
            Person(id="A1", is_itmo=True, github="first", github_accounts=["first", "second"]),
            Person(id="A2", is_itmo=True, github="third", github_accounts=["third", "fourth"]),
            Person(id="A3", is_itmo=True, github="fifth", github_accounts=["fifth"]),
        ])
        result = self.client.post("/review/split-back", data={
            "csrf": self.csrf(), "kind": review.PAIR, "members": "A1,A3",
        })
        self.assertIn("done=apart", result.headers["location"])
        self.assertEqual(self.graph.nodes["Person", "A3"]["github_accounts"], ["fifth"])
        self.assertEqual(self.graph.nodes["Person", "A1"]["github_accounts"], ["first", "second", "manualA2"])
        self.assertEqual(self._undo_accounts("A2"), ["first", "second", "third", "fourth"])

    def _undo_accounts(self, key):
        form = RenderedForms(self.client.get("/overrides").text).with_button("отменить", target_id=key)
        self.assertEqual(self.client.post(form["action"], data=form["fields"]).status_code, 303)
        return self.graph.nodes["Person", "A1"]["github_accounts"]

    def test_immediate_undo_on_survivor_includes_merged_accounts(self):
        self._edit_and_fold("A1")
        self.assertEqual(self._undo_accounts("A1"), ["first", "second", "third", "fourth"])

    def test_immediate_undo_on_folded_person_restores_the_survivor(self):
        self._edit_and_fold("A2")
        self.assertEqual(self._undo_accounts("A2"), ["first", "second", "third", "fourth"])

    def test_undo_on_folded_person_keeps_active_survivor_edit(self):
        self._edit_and_fold("A1", "A2")
        self.assertEqual(self._undo_accounts("A2"), ["manualA1"])
        self.assertEqual(self._undo_accounts("A1"), ["first", "second", "third", "fourth"])

    def test_folded_edit_survives_republication_and_undo_respects_withdrawals(self):
        self._edit_and_fold("A2")
        node = self.graph.nodes["Person", "A1"]
        node["github_accounts"] = ["first", "second", "third", "manualA2"]
        apply_overrides(self.graph, self.db, published_people=[
            {"id": "A2", "github": "third", "github_match": {"withdrawn_logins": ["FOURTH"]}},
        ])
        self.assertEqual(self.graph.nodes["Person", "A1"]["github_accounts"], ["first", "second", "manualA2"])
        self.assertEqual(self._undo_accounts("A2"), ["first", "second", "third"])

    def test_mixed_alias_edit_cannot_be_partially_undone(self):
        self._edit_and_fold("A2")
        key = {"_id": "node:Person:A2"}
        self.db[COLLECTION].update_one(key, {"$set": {"fields.email": "manual@example.org"}})
        form = RenderedForms(self.client.get("/overrides").text).with_button("отменить", target_id="A2")
        response = self.client.post(form["action"], data=form["fields"])
        self.assertEqual(response.status_code, 409)
        self.assertTrue(self.db[COLLECTION].find_one(key)["active"])
        self.assertIn("manualA2", self.graph.nodes["Person", "A1"]["github_accounts"])

    def test_undo_survivor_preserves_folded_edit_immediately(self):
        self._edit_and_fold("A1", "A2")
        self.assertEqual(self._undo_accounts("A1"), ["first", "second", "manualA2"])
        apply_overrides(self.graph, self.db)
        self.assertEqual(self._undo_accounts("A2"), ["first", "second", "third", "fourth"])

    def _split_accounts(self):
        PreparedStore(self.db, "sample").write_models("persons", [
            Person(id="A1", is_itmo=True, github="first", github_accounts=["first", "second"]),
            Person(id="A2", is_itmo=True, github="third", github_accounts=["third", "fourth"]),
        ])
        result = self.client.post("/review/split-back", data={"csrf": self.csrf(), "kind": review.PAIR,
                                                               "members": "A1,A2"})
        self.assertIn("done=apart", result.headers["location"])

    def test_split_returns_manual_account_to_its_own_node(self):
        self._edit_and_fold("A2")
        self._split_accounts()
        self.assertEqual(self.graph.nodes["Person", "A1"]["github_accounts"], ["first", "second"])
        self.assertEqual(self.graph.nodes["Person", "A2"]["github_accounts"], ["manualA2"])

    def test_split_resets_survivor_undo_snapshot(self):
        self._edit_and_fold("A1")
        self._split_accounts()
        self.assertEqual(self._undo_accounts("A1"), ["first", "second"])

    def test_publication_lock_prevents_concurrent_alias_undo(self):
        self._edit_and_fold("A2")
        form = RenderedForms(self.client.get("/overrides").text).with_button("отменить", target_id="A2")
        with locks.held(self.db, GRAPH):
            result = self.client.post(form["action"], data=form["fields"])
        self.assertEqual(result.status_code, 409)
        self.assertTrue(self.db[COLLECTION].find_one({"_id": "node:Person:A2"})["active"])
        self.assertEqual(self._undo_accounts("A2"), ["first", "second", "third", "fourth"])

    def test_merge_is_recorded_before_retrying_failed_projection(self):
        for key in ("A1", "A2"):
            self.graph.add("Person", key, name_raw="Ivan Smirnov")
        with patch("pauk.graph.overrides.apply_overrides", side_effect=[ServiceUnavailable("down"), {}]) as apply:
            self.assertIn("done=merged", self.answer().headers["location"])
            self.assertEqual(apply.call_count, 2)
        self.assertTrue(review.applied(self.db, review.PAIR, ["A1", "A2"]))

    def test_two_nodes_are_folded_at_once(self):
        self.graph.add("Person", "A1", name_raw="Ivan Smirnov")
        self.graph.add("Person", "A2", name_raw="Ivan Smirnov")
        response = self.answer()
        self.assertIn("done=merged", response.headers["location"])
        self.assertEqual(set(self.graph.nodes), {("Person", "A1")})
        self.assertEqual(self.graph.nodes[("Person", "A1")]["merged_ids"], ["A2"])
        (row,) = review.questions(self.db, answered=True)
        self.assertIsNotNone(row["applied_at"])

    def test_the_work_of_the_folded_record_comes_along(self):
        # The real client moves the duplicate's edges onto the survivor.
        # A fold that only deleted the node would leave the publication with
        # no author, and nothing on the page would show it.
        self.graph.add("Person", "A1", name_raw="Ivan Smirnov")
        self.graph.add("Person", "A2", name_raw="Ivan Smirnov")
        self.graph.add("Publication", "W1")
        self.graph.relationships[("Person", "AUTHORED", "Publication", "A1", "W1")] = {}
        self.graph.relationships[("Person", "AUTHORED", "Publication", "A2", "W2")] = {}
        self.answer()
        moved = {key[3] for key in self.graph.relationships if key[1] == "AUTHORED"}
        self.assertEqual(moved, {"A1"})

    def test_the_survivor_is_the_one_with_more_work(self):
        # The same rule the dedup uses. Two rules would fold the same pair
        # the other way round depending on who did it.
        self.graph.add("Person", "A1", name_raw="Ivan Smirnov")
        self.graph.add("Person", "A2", name_raw="Ivan Smirnov")
        self.graph.add("Publication", "W1")
        self.graph.relationships[("Person", "AUTHORED", "Publication", "A2", "W1")] = {}
        self.answer()
        self.assertEqual(set(self.graph.nodes) & {("Person", "A1"), ("Person", "A2")},
                         {("Person", "A2")})

    def test_a_pair_with_no_nodes_only_waits(self):
        response = self.answer()
        self.assertIn("done=waiting", response.headers["location"])
        (row,) = review.questions(self.db, answered=True)
        self.assertNotIn("applied_at", row)

    def test_the_decision_stands_even_with_the_graph_down(self):
        # Recording is the valuable half: the rules apply it themselves.
        app = build(Settings(), self.db)
        app.dependency_overrides[deps.graph_if_up] = lambda: None
        client = TestClient(app, follow_redirects=False)
        client.post("/login", data={"login": "roman", "password": "hunter2"})
        token = client.get("/review").text.split('name="csrf" value="')[1].split('"')[0]
        response = client.post("/review/answer", data={
            "csrf": token, "kind": review.PAIR, "members": "A1,A2", "verdict": "same"})
        self.assertIn("done=waiting", response.headers["location"])
        self.assertEqual(review.decisions(self.db), {frozenset({"A1", "A2"}): review.SAME})

    def test_keeping_two_people_apart_folds_nothing(self):
        self.graph.add("Person", "A1")
        self.graph.add("Person", "A2")
        self.answer(verdict="different")
        self.assertEqual(set(self.graph.nodes), {("Person", "A1"), ("Person", "A2")})

    def test_a_held_graph_is_not_folded_under_a_running_job(self):
        # A dedup that read both nodes before the click would write its own
        # plan for them after it.
        self.graph.add("Person", "A1", name_raw="Ivan Smirnov")
        self.graph.add("Person", "A2", name_raw="Ivan Smirnov")
        locks.acquire(self.db, GRAPH, "dedup-elsewhere")
        response = self.answer()
        self.assertIn("done=waiting", response.headers["location"])
        self.assertEqual(set(self.graph.nodes), {("Person", "A1"), ("Person", "A2")})
        self.assertEqual(review.decisions(self.db), {frozenset({"A1", "A2"}): review.SAME})


class FactsInTheRowTest(unittest.TestCase):
    """What is known about each person, beside their name."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        review.record_held(self.db, [held_pair("A1", "A2")])
        self.graph = FakePanelGraph()
        self.graph.add("Person", "A1", name_raw="Ivan Smirnov",
                       orcid="0000-0002-1825-0097", email="smirnov@itmo.ru")
        self.graph.add("Person", "A2", name_raw="Ivan Smirnov")
        self.graph.add("Department", "D1", name_ru="Физико-технический мегафакультет")
        self.graph.add("Publication", "W1")
        self.graph.relationships[("Person", "BELONGS_TO", "Department", "A1", "D1")] = {}
        self.graph.relationships[("Person", "AUTHORED", "Publication", "A1", "W1")] = {}
        app = build(Settings(), self.db)
        app.dependency_overrides[deps.graph_if_up] = lambda: self.graph
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})

    def body(self):
        return self.client.get("/review").text

    def test_the_row_carries_what_tells_two_records_apart(self):
        body = self.body()
        self.assertIn("0000-0002-1825-0097", body)
        self.assertIn("smirnov@itmo.ru", body)
        self.assertIn("Физико-технический мегафакультет", body)
        self.assertIn("1 работа", body)

    def test_a_record_with_nothing_known_adds_no_empty_lines(self):
        # A2 has only a name: the facts block must not appear for it at all.
        self.assertEqual(self.body().count('class="facts"'), 1)

    def test_with_the_graph_down_the_queue_still_opens(self):
        app = build(Settings(), self.db)
        app.dependency_overrides[deps.graph_if_up] = lambda: None
        client = TestClient(app, follow_redirects=False)
        client.post("/login", data={"login": "roman", "password": "hunter2"})
        page = client.get("/review")
        self.assertEqual(page.status_code, 200)
        self.assertIn("A1", page.text)


class DisputedTabTest(unittest.TestCase):
    """Where the rules have changed their mind about a settled pair."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        review.record_held(self.db, [held_pair("A1", "A2")])
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.DIFFERENT,
                              actor="user:andrey", note="two physicists")
        review.record_disputed(self.db, [{
            "status": "disputed", "person_a": "A1", "name_a": "Ivan Smirnov",
            "person_b": "A2", "name_b": "Ivan Smirnov", "rule": "same_name"}])
        self.client = TestClient(build(Settings(), self.db), follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})

    def body(self, tab="disputed"):
        return self.client.get("/review", params={"tab": tab}).text

    def csrf(self):
        return self.body().split('name="csrf" value="')[1].split('"')[0]

    def test_the_tab_shows_what_the_rules_now_say(self):
        body = self.body()
        self.assertIn("одинаковое имя и есть подтверждение", body)
        self.assertIn("разные люди", body)

    def test_the_answer_is_shown_as_still_in_force(self):
        # Nothing was merged. Saying otherwise would send somebody looking
        # for a merge that never happened.
        self.assertIn("user:andrey", self.body())
        self.assertNotIn("склеится", self.body())

    def test_confirming_it_again_clears_the_disagreement(self):
        response = self.client.post("/review/answer", data={
            "csrf": self.csrf(), "kind": review.PAIR, "members": "A1,A2",
            "verdict": "different", "note": "two physicists", "tab": "disputed"})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(review.count(self.db, disputed=True), 0)
        self.assertEqual(review.decisions(self.db),
                         {frozenset({"A1", "A2"}): review.DIFFERENT})

    def test_changing_your_mind_puts_the_question_back(self):
        response = self.client.post("/review/withdraw", data={
            "csrf": self.csrf(), "kind": review.PAIR, "members": "A1,A2",
            "tab": "disputed"})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(review.count(self.db, disputed=True), 0)
        self.assertEqual(review.count(self.db, answered=False), 1)

    def test_an_empty_tab_holds_nothing(self):
        # Checked by what the page offers, not by its wording: the sentence
        # is somebody's to reword, the absence of a row is not.
        review.withdraw(self.db, review.PAIR, ["A1", "A2"])
        self.assertNotIn("/review/withdraw", self.body())
        self.assertEqual(review.count(self.db, disputed=True), 0)


class SplitFromThePageTest(unittest.TestCase):
    """The buttons a refused group actually offers."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        review.record_held(self.db, [held_group(("A1", "A2", "A3"))])
        self.client = TestClient(build(Settings(), self.db), follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})

    def csrf(self):
        return self.client.get("/review").text.split('name="csrf" value="')[1].split('"')[0]

    def split(self, same):
        # Repeated fields go as a list in the value: httpx encodes a list of
        # pairs as something the form parser does not read back.
        return self.client.post("/review/answer", data={
            "csrf": self.csrf(), "kind": review.GROUP, "members": "A1,A2,A3",
            "verdict": "split", "same": list(same)})

    def test_the_checkboxes_reach_the_form(self):
        # They sit in a different cell, so they are tied to the form by id
        # rather than by nesting. A wrong id submits nothing and the page
        # looks like it silently ignored the choice.
        body = self.client.get("/review").text
        form_id = body.split('id="answer-')[1].split('"')[0]
        self.assertEqual(body.count(f'form="answer-{form_id}"'), 3)

    def test_splitting_records_every_pair(self):
        self.assertEqual(self.split(["A1", "A2"]).status_code, 303)
        found = review.decisions(self.db)
        self.assertEqual(found[frozenset({"A1", "A2"})], review.SAME)
        self.assertEqual(found[frozenset({"A1", "A3"})], review.DIFFERENT)
        self.assertEqual(found[frozenset({"A2", "A3"})], review.DIFFERENT)

    def test_splitting_closes_the_group_question(self):
        self.split(["A1", "A2"])
        self.assertEqual(review.count(self.db, kind=review.GROUP, answered=False), 0)

    def test_the_page_says_what_will_happen(self):
        self.assertIn("done=split", self.split(["A1", "A2"]).headers["location"])

    def test_marking_everybody_comes_back_with_a_word(self):
        # Back to the queue, not to an error page: the checkboxes are three
        # clicks to redo and a status code explains nothing.
        response = self.split(["A1", "A2", "A3"])
        self.assertEqual(response.status_code, 303)
        self.assertIn("problem=", response.headers["location"])
        self.assertEqual(review.decisions(self.db), {})

    def test_marking_one_comes_back_with_a_word(self):
        response = self.split(["A1"])
        self.assertEqual(response.status_code, 303)
        self.assertIn("problem=", response.headers["location"])
        self.assertEqual(review.decisions(self.db), {})

    def test_marking_nobody_comes_back_with_a_word(self):
        response = self.split([])
        self.assertEqual(response.status_code, 303)
        self.assertIn("problem=", response.headers["location"])
        self.assertEqual(review.decisions(self.db), {})

    def test_the_word_is_shown_on_the_page(self):
        location = self.split(["A1"]).headers["location"]
        self.assertIn("Отметьте хотя бы двоих", self.client.get(location).text)

    def test_leaving_the_group_apart_still_works_with_a_box_ticked(self):
        # The checkbox travels with the form whatever button was pressed;
        # "leave them apart" has no business reading it.
        response = self.client.post("/review/answer", data={
            "csrf": self.csrf(), "kind": review.GROUP, "members": "A1,A2,A3",
            "verdict": "different", "same": ["A1"]})
        self.assertEqual(response.status_code, 303)
        self.assertNotIn("problem=", response.headers["location"])
        self.assertEqual(review.count(self.db, answered=True), 1)

    def test_a_group_offers_no_plain_merge(self):
        body = self.client.get("/review").text
        self.assertNotIn('value="same"', body)
        self.assertIn('value="split"', body)


class GitHubQuestionTest(unittest.TestCase):
    """An account against the author it may belong to.

    A pair like the others, only its halves are different things: one is a
    node the panel can open, the other lives on GitHub.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        review.record_held(self.db, [{
            "status": "held", "login": "XieN-N", "person": "A5140754163",
            "name_raw": "Stanislav Shtuka", "url": "https://github.com/XieN-N",
            "profile": {"name": "Stanislav Shtuka", "company": None, "location": "Vladivostok"},
            "score": 0.6, "signals": ["name_exact"],
            "repos": ["https://github.com/screemix/Wikontic"],
            "held_because": ["the name matches exactly and nothing else backs it"],
        }])
        self.client = TestClient(build(Settings(), self.db), follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})

    def body(self):
        return self.client.get("/review").text

    def csrf(self):
        return self.body().split('name="csrf" value="')[1].split('"')[0]

    def test_the_card_carries_the_way_back_to_the_question(self):
        # Without it the only way out of a person's page is the search,
        # which is not where the reader came from.
        body = self.body()
        self.assertIn("/nodes/Person/A5140754163?back=", body)
        self.assertIn("%2Freview%3Ftab%3Dpressing", body)

    def test_and_the_way_back_points_at_the_question_itself(self):
        # The queue is fifty rows long: landing on its top means finding
        # the question again by eye.
        body = self.body()
        self.assertIn("%23q-github_person-A5140754163-XieN-N", body)
        self.assertIn('<tr id="q-github_person-A5140754163-XieN-N">', body)

    def test_the_account_shows_its_profile_and_its_login_once(self):
        body = self.body()
        self.assertIn("Vladivostok", body)
        self.assertNotIn("XieN-N на GitHub", body)

    def test_the_graph_does_not_wipe_the_accounts_profile(self):
        app = build(Settings(), self.db)
        app.dependency_overrides[deps.graph_if_up] = lambda: FakePanelGraph()
        client = TestClient(app, follow_redirects=False)
        client.post("/login", data={"login": "roman", "password": "hunter2"})
        self.assertIn("Vladivostok", client.get("/review").text)

    def test_the_account_points_at_github_and_the_person_at_their_card(self):
        # Sending a login to /nodes/Person would open a card for a node that
        # does not exist, and the reviewer needs to look at the profile.
        body = self.body()
        self.assertIn('href="https://github.com/XieN-N"', body)
        self.assertIn("/nodes/Person/A5140754163", body)
        self.assertNotIn("/nodes/Person/XieN-N", body)

    def test_what_the_match_rests_on_is_spelled_out(self):
        body = self.body()
        self.assertIn("имя совпадает целиком", body)
        self.assertIn("https://github.com/screemix/Wikontic", body)

    def test_the_buttons_ask_about_an_account_not_about_people(self):
        body = self.body()
        self.assertIn("это его аккаунт", body)
        self.assertNotIn("один человек", body)

    def test_answering_records_a_github_verdict(self):
        response = self.client.post("/review/answer", data={
            "csrf": self.csrf(), "kind": review.GITHUB,
            "members": "A5140754163,XieN-N", "verdict": "same"})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(review.github_decisions(self.db),
                         {frozenset({"A5140754163", "XieN-N"}): review.SAME})

    def test_nothing_is_folded_in_the_graph(self):
        # An account is not a node to merge; the collection stage links it
        # on its next run.
        self.client.post("/review/answer", data={
            "csrf": self.csrf(), "kind": review.GITHUB,
            "members": "A5140754163,XieN-N", "verdict": "same"})
        (row,) = review.questions(self.db, answered=True)
        self.assertNotIn("applied_at", row)

    def test_the_page_says_when_it_will_take_effect(self):
        self.client.post("/review/answer", data={
            "csrf": self.csrf(), "kind": review.GITHUB,
            "members": "A5140754163,XieN-N", "verdict": "same"})
        self.assertIn("привяжется на следующем сборе",
                      self.client.get("/review", params={"tab": "answered"}).text)


    def test_a_refusal_after_a_merge_can_be_confirmed_from_the_disputed_tab(self):
        original_id = "A5140754163"
        with tempfile.TemporaryDirectory() as directory:
            prepared = PreparedStore(self.db, "sample")
            prepared.write_models("persons", [Person(id=original_id, is_itmo=True, name_raw="Stanislav Shtuka")])
            account = GitHubProfile(id="github_XieN-N", login="XieN-N", type="user", name="Stanislav Shtuka")
            prepared.write_models("github_profiles", [account])
            stage = GitHubMatchStage(prepared, RawStore(self.db, "sample"), Settings(data_dir=Path(directory)))
            stage.run()
            refusal = RenderedForms(self.body()).with_button("не его")
            self.assertEqual(self.client.post(refusal["action"], data=refusal["fields"]).status_code, 303)

            prepared.write_models("persons", [Person(id="A2", is_itmo=True, name_raw="Stanislav Shtuka",
                                                     merged_ids=[original_id])])
            account.company = "ITMO University"
            prepared.write_models("github_profiles", [account])
            stage.run()

            page = self.client.get("/review", params={"tab": "disputed"})
            confirm = RenderedForms(page.text).with_button("оставить как есть")
            self.assertEqual(set(confirm["fields"]["members"].split(",")), {original_id, "XieN-N"})
            response = self.client.post(confirm["action"], data=confirm["fields"])

            self.assertEqual(response.status_code, 303)
            self.assertEqual(review.count(self.db, disputed=True), 0)
            self.assertEqual(review.github_decisions(self.db, {original_id: "A2"}),
                             {frozenset({"A2", "XieN-N"}): review.DIFFERENT})
            stage.run()
            self.assertEqual(review.count(self.db, disputed=True), 0)
            prepared.write_models("persons", [Person(id="A3", is_itmo=True, name_raw="Stanislav Shtuka",
                                                     merged_ids=[original_id, "A2"])])
            stage.run()
            self.assertEqual(review.count(self.db, disputed=True), 0)

    def test_a_stale_refusal_form_does_not_acknowledge_unseen_evidence(self):
        form = RenderedForms(self.body()).with_button("не его")
        self.assertEqual(self.client.post(form["action"], data=form["fields"]).status_code, 303)
        row = {"status": "disputed", "login": "XieN-N", "person": "A5140754163", "rule": "email_exact",
               "evidence": {"email": ["new@lab.test"]}}
        review.record_disputed(self.db, [row])

        self.assertEqual(self.client.post(form["action"], data=form["fields"]).status_code, 303)
        review.record_disputed(self.db, [row])

        self.assertEqual(review.count(self.db, disputed=True), 1)


class GitHubChoiceTest(unittest.TestCase):
    """An account several authors fit, answered by naming the one it belongs to."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        review.record_held(self.db, [{
            "status": "held", "login": "coder42", "person": "A1", "name_raw": "Ivan Petrov",
            "url": "https://github.com/coder42", "signals": ["name_exact"], "repos": [],
            "candidates": [{"person": "A1", "name_raw": "Ivan Petrov", "signals": ["name_exact"]},
                           {"person": "A2", "name_raw": "Ivan Petrov", "signals": ["name_exact"]}],
            "held_because": ["the name matches exactly and nothing else backs it"],
        }])
        self.client = TestClient(build(Settings(), self.db), follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})

    def csrf(self):
        return self.client.get("/review").text.split('name="csrf" value="')[1].split('"')[0]

    def answer(self, verdict, chosen="", login="coder42"):
        return self.client.post("/review/answer", data={
            "csrf": self.csrf(), "kind": review.GITHUB, "members": "A1,A2,coder42",
            "login": login, "verdict": verdict, "chosen": chosen})

    def test_the_authors_are_offered_and_the_account_is_not(self):
        body = self.client.get("/review").text
        offered = re.findall(r'name="chosen" value="([^"]+)"', body)
        self.assertEqual(offered, ["A1", "A2"])
        self.assertIn('name="login" value="coder42"', body)
        self.assertNotIn('value="same"', body)

    def test_the_account_comes_before_the_people(self):
        body = self.client.get("/review").text
        account = body.index('href="https://github.com/coder42"')
        self.assertLess(account, body.index("/nodes/Person/A1"))
        self.assertLess(account, body.index("/nodes/Person/A2"))

    def test_choosing_records_the_author(self):
        self.assertEqual(self.answer("choose", "A2").status_code, 303)
        self.assertEqual(review.github_decisions(self.db),
                         {frozenset({"coder42", "A2"}): review.SAME,
                          frozenset({"coder42", "A1"}): review.DIFFERENT})

    def test_choosing_nobody_sends_the_form_back(self):
        self.assertIn("problem=", self.answer("choose").headers["location"])
        self.assertEqual(review.count(self.db, answered=True), 0)

    def test_an_author_outside_the_question_is_refused(self):
        self.assertEqual(self.answer("choose", "A9").status_code, 400)
        self.assertEqual(review.github_decisions(self.db), {})

    def test_the_account_has_to_be_one_of_the_members(self):
        self.assertEqual(self.answer("choose", "A2", login="").status_code, 400)
        self.assertEqual(review.github_decisions(self.db), {})

    def test_none_of_them_refuses_every_author(self):
        self.assertEqual(self.answer("different").status_code, 303)
        self.assertEqual(review.github_decisions(self.db),
                         {frozenset({"coder42", "A1", "A2"}): review.DIFFERENT})

    def test_a_yes_naming_nobody_is_refused(self):
        self.assertEqual(self.answer("same").status_code, 400)
        self.assertEqual(review.github_decisions(self.db), {})

    def test_confirming_the_rendered_choice_preserves_it_and_clears_the_disagreement(self):
        note = 'Checked the profile & publications: "same author"'
        self.assertEqual(self.client.post("/review/answer", data={
            "csrf": self.csrf(), "kind": review.GITHUB, "members": "A1,A2,coder42",
            "login": "coder42", "verdict": "choose", "chosen": "A1", "note": note,
        }).status_code, 303)
        review.record_disputed(self.db, [{
            "status": "disputed", "login": "coder42", "person": "A2",
            "rule": "email_exact",
        }])
        self.assertEqual(review.count(self.db, disputed=True), 1)
        page = self.client.get("/review", params={"tab": "disputed"})
        form = RenderedForms(page.text).with_button("оставить как есть")

        response = self.client.post(form["action"], data=form["fields"])

        self.assertEqual(response.status_code, 303, response.text)
        self.assertEqual(review.count(self.db, disputed=True), 0)
        (answer,) = review.questions(self.db, answered=True, kind=review.GITHUB)
        self.assertEqual(answer["chosen"], "A1")
        self.assertEqual(answer["note"], note)
        self.assertEqual(answer["actor"], "user:roman")
        self.assertEqual(review.github_decisions(self.db), {
            frozenset({"coder42", "A1"}): review.SAME,
            frozenset({"coder42", "A2"}): review.DIFFERENT,
        })

    def test_a_choice_recorded_before_its_question_can_be_confirmed_from_the_rendered_form(self):
        self.db[review.COLLECTION].delete_many({})
        review.record_account_choice(self.db, "coder42", ["A1", "A2"], "A1")
        review.record_disputed(self.db, [{
            "status": "disputed", "login": "coder42", "person": "A2", "rule": "email_exact",
        }])

        page = self.client.get("/review", params={"tab": "disputed"})
        form = RenderedForms(page.text).with_button("оставить как есть")
        response = self.client.post(form["action"], data=form["fields"])

        self.assertEqual(response.status_code, 303)
        self.assertEqual(review.count(self.db, disputed=True), 0)
        self.assertEqual(review.questions(self.db, answered=True)[0]["chosen"], "A1")

    def test_a_stale_none_form_replaces_a_choice_saved_from_another_form(self):
        page = self.client.get("/review")
        stale_form = RenderedForms(page.text).with_button("никто из них")
        self.assertEqual(self.answer("choose", "A1").status_code, 303)

        response = self.client.post(stale_form["action"], data=stale_form["fields"])

        self.assertEqual(response.status_code, 303)
        (answer,) = review.questions(self.db, answered=True, kind=review.GITHUB)
        self.assertEqual(answer["verdict"], review.DIFFERENT)
        self.assertNotIn("chosen", answer)
        self.assertEqual(review.github_decisions(self.db), {
            frozenset({"coder42", "A1", "A2"}): review.DIFFERENT,
        })

    def test_an_old_confirmation_cannot_acknowledge_new_evidence(self):
        self.assertEqual(self.answer("choose", "A1").status_code, 303)
        row = {"status": "disputed", "login": "coder42", "person": "A2", "rule": "email_exact",
               "signals": ["email_exact"], "evidence": {"email": ["first@lab.test"]}}
        review.record_disputed(self.db, [row])
        page = self.client.get("/review", params={"tab": "disputed"})
        form = RenderedForms(page.text).with_button("оставить как есть")
        row["evidence"]["email"] = ["new@lab.test"]
        review.record_disputed(self.db, [row])

        response = self.client.post(form["action"], data=form["fields"])

        self.assertEqual(response.status_code, 400)
        self.assertEqual(review.count(self.db, disputed=True), 1)
        self.assertEqual(review.questions(self.db, answered=True)[0]["chosen"], "A1")

    def test_a_confirmed_disagreement_reopens_only_when_its_evidence_changes(self):
        self.assertEqual(self.answer("choose", "A1").status_code, 303)
        row = {"status": "disputed", "login": "coder42", "person": "A2", "rule": "email_exact",
               "signals": ["email_exact"], "evidence": {"email": ["first@lab.test"]}}
        review.record_disputed(self.db, [row])
        form = RenderedForms(self.client.get("/review?tab=disputed").text).with_button("оставить как есть")
        self.assertEqual(self.client.post(form["action"], data=form["fields"]).status_code, 303)

        review.record_disputed(self.db, [row])
        self.assertEqual(review.count(self.db, disputed=True), 0)
        row["evidence"]["email"] = ["new@lab.test"]
        review.record_disputed(self.db, [row])
        self.assertEqual(review.count(self.db, disputed=True), 1)

    def test_repeating_the_same_confirmation_does_not_rewrite_the_answer(self):
        self.assertEqual(self.answer("choose", "A1").status_code, 303)
        review.record_disputed(self.db, [{"status": "disputed", "login": "coder42", "person": "A2",
                                         "rule": "email_exact", "evidence": {"email": ["account@lab.test"]}}])
        page = self.client.get("/review", params={"tab": "disputed"})
        form = RenderedForms(page.text).with_button("оставить как есть")
        self.assertEqual(self.client.post(form["action"], data=form["fields"]).status_code, 303)
        (before,) = review.questions(self.db, answered=True)

        response = self.client.post(form["action"], data=form["fields"])

        self.assertEqual(response.status_code, 303)
        self.assertEqual(review.questions(self.db, answered=True), [before])

    def test_rechoosing_from_rendered_forms_removes_the_old_owners_published_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Settings(data_dir=Path(directory))
            prepared = PreparedStore(self.db, "sample")
            prepared.write_models("persons", [Person(id=pid, is_itmo=True, name_raw="Ivan Petrov")
                                               for pid in ("A1", "A2")])
            prepared.write_models("github_profiles", [GitHubProfile(
                id="github_coder42", login="coder42", name="Ivan Petrov", type="user",
                emails=["account@lab.test"],
            )])
            stage = GitHubMatchStage(prepared, RawStore(self.db, "sample"), config)
            graph = FakePanelGraph()

            for chosen in ("A1", "A2"):
                if chosen == "A2":
                    page = self.client.get("/review", params={"tab": "answered"})
                    withdraw = RenderedForms(page.text).with_button("передумать")
                    self.assertEqual(self.client.post(withdraw["action"], data=withdraw["fields"]).status_code, 303)
                page = self.client.get("/review")
                form = RenderedForms(page.text).with_button("это его аккаунт")
                form["fields"]["chosen"] = chosen
                self.assertEqual(self.client.post(form["action"], data=form["fields"]).status_code, 303)
                stage.run()
                load_prepared_rows(graph, {filename: list(prepared.read_rows(entity))
                                           for entity, filename in ENTITY_FILES.items()})
                self.assertEqual(graph.nodes["Person", chosen]["github"], "coder42")

            self.assertIsNone(graph.nodes["Person", "A1"].get("github"))
            self.assertIsNone(graph.nodes["Person", "A1"].get("email"))
            self.assertEqual(graph.nodes["Person", "A2"]["email"], "account@lab.test")

    def test_a_cross_group_conflict_can_be_resolved_from_the_rendered_choice(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Settings(data_dir=Path(directory))
            owner = Person(id="A1", is_itmo=True, name_raw="Ivan Petrov")
            PreparedStore(self.db, "original").write_models("persons", [owner])
            review.record_verdict(self.db, review.GITHUB, [owner.id, "coder42"], review.SAME)
            prepared = PreparedStore(self.db, "other")
            prepared.write_models("persons", [Person(id="A2", is_itmo=True, name_raw="Ivan Petrov")])
            prepared.write_models("github_profiles", [GitHubProfile(
                id="github_coder42", login="coder42", name="Ivan Petrov", type="user", company="ITMO",
            )])
            stage = GitHubMatchStage(prepared, RawStore(self.db, "other"), config)
            stage.run()
            before = self.db.persons.find_one({"id": owner.id})

            page = self.client.get("/review")
            form = RenderedForms(page.text).with_button("это его аккаунт")
            self.assertEqual(set(form["fields"]["members"].split(",")), {"A1", "A2", "coder42"})
            form["fields"]["chosen"] = "A2"
            self.assertEqual(self.client.post(form["action"], data=form["fields"]).status_code, 303)
            stage.run()

            chosen, = prepared.read_models("persons", Person)
            self.assertEqual(chosen.id, "A2")
            self.assertEqual(chosen.github, "coder42")
            self.assertEqual(self.db.persons.find_one({"id": owner.id}), before)


class StaffChoiceTest(unittest.TestCase):
    """Choosing which catalog record a person is.

    Not a yes or no. Two namesakes are both plausible and exactly one is
    right, so the answer names a record instead of taking a side.
    """

    RECORDS = ["kuznetsov|andrei|gennadevich", "kuznetsov|andrei|dmitrievich"]

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        review.record_held(self.db, [{
            "status": "held", "person": "A1", "name_raw": "Andrei Kuznetsov",
            "records": self.RECORDS,
            "record_names": ["Кузнецов Андрей Геннадьевич", "Кузнецов Андрей Дмитриевич"],
            "held_because": ["the catalog holds several people under this name"],
        }])
        self.client = TestClient(build(Settings(), self.db), follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})

    def body(self, tab="pressing"):
        return self.client.get("/review", params={"tab": tab}).text

    def csrf(self):
        return self.body().split('name="csrf" value="')[1].split('"')[0]

    def choose(self, chosen):
        return self.client.post("/review/answer", data={
            "csrf": self.csrf(), "kind": review.STAFF, "verdict": "choose",
            "members": ",".join(["A1", *self.RECORDS]), "person": "A1",
            "chosen": chosen})

    def test_the_records_are_offered_as_a_choice(self):
        body = self.body()
        self.assertIn("Кузнецов Андрей Геннадьевич", body)
        self.assertIn('type="radio"', body)
        self.assertIn("это выбранная запись", body)
        self.assertIn("никто из них", body)

    def test_only_the_person_has_a_card_to_open(self):
        # A catalog record is a row in a CSV, not a node.
        body = self.body()
        self.assertIn("/nodes/Person/A1", body)
        self.assertNotIn("/nodes/Person/kuznetsov", body)

    def test_choosing_records_the_record(self):
        self.assertEqual(self.choose(self.RECORDS[0]).status_code, 303)
        self.assertEqual(review.staff_choices(self.db), {"A1": self.RECORDS[0]})

    def test_choosing_nobody_settles_the_question_without_a_record(self):
        self.assertEqual(self.choose("").status_code, 303)
        self.assertEqual(review.staff_choices(self.db), {})
        self.assertEqual(review.count(self.db, answered=True), 1)

    def test_a_record_outside_the_question_is_refused(self):
        response = self.client.post("/review/answer", data={
            "csrf": self.csrf(), "kind": review.STAFF, "verdict": "choose",
            "members": ",".join(["A1", *self.RECORDS]), "person": "A1",
            "chosen": "somebody|else|entirely"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(review.staff_choices(self.db), {})

    def test_an_answer_about_a_record_is_not_an_answer_about_people(self):
        self.choose(self.RECORDS[0])
        self.assertEqual(review.decisions(self.db), {})

    def test_the_answered_tab_shows_which_record_won(self):
        self.choose(self.RECORDS[0])
        body = self.body("answered")
        self.assertIn("запись выбрана", body)
        self.assertIn("склеит записи при следующем прогоне", body)


class ChoiceFormGuardTest(unittest.TestCase):
    """The form has to say who the question is about."""

    RECORDS = ["kuznetsov|andrei|gennadevich", "kuznetsov|andrei|dmitrievich"]

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        review.record_held(self.db, [{
            "status": "held", "person": "A1", "name_raw": "Andrei Kuznetsov",
            "records": self.RECORDS,
            "record_names": ["Кузнецов Андрей Геннадьевич", "Кузнецов Андрей Дмитриевич"],
            "record_degrees": ["к.т.н.", None],
            "held_because": ["the catalog holds several people under this name"],
        }])
        self.client = TestClient(build(Settings(), self.db), follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})

    def csrf(self):
        return self.client.get("/review").text.split('name="csrf" value="')[1].split('"')[0]

    def post(self, person):
        return self.client.post("/review/answer", data={
            "csrf": self.csrf(), "kind": review.STAFF, "verdict": "choose",
            "members": ",".join(["A1", *self.RECORDS]), "person": person,
            "chosen": self.RECORDS[0]})

    def test_a_person_outside_the_question_is_refused(self):
        self.assertEqual(self.post("A9").status_code, 400)
        self.assertEqual(review.staff_choices(self.db), {})

    def test_no_person_at_all_is_refused(self):
        # Left through, it builds a key with a blank segment and an answer
        # about nobody.
        self.assertEqual(self.post("").status_code, 400)
        self.assertEqual(review.staff_choices(self.db), {})

    def test_the_degree_is_shown_where_the_catalog_has_one(self):
        # It is often what tells two namesakes apart.
        self.assertIn("к.т.н.", self.client.get("/review").text)


class QuestionKindIsVisibleTest(unittest.TestCase):
    """Four different questions sit in one table, one under another.

    Each row has to say which question it is, instead of leaving that to be read off the buttons beside
    it.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        review.record_held(self.db, [
            held_pair("A1", "A2"),
            held_group(("B1", "B2", "B3")),
            {"status": "held", "login": "XieN-N", "person": "A9",
             "name_raw": "Stanislav Shtuka", "url": "https://github.com/XieN-N",
             "signals": ["name_exact"], "repos": [],
             "held_because": ["the name matches exactly and nothing else backs it"]},
            {"status": "held", "person": "A8", "name_raw": "Andrei Kuznetsov",
             "records": ["a|b|c", "a|b|d"], "record_names": ["Кузнецов А. Б.", "Кузнецов А. Д."],
             "held_because": ["the catalog holds several people under this name"]},
        ])
        self.client = TestClient(build(Settings(), self.db), follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})

    def test_every_row_says_what_it_asks_about(self):
        body = self.client.get("/review", params={"tab": "open"}).text
        for said in ("две записи", "группа из 3", "аккаунт GitHub", "запись каталога"):
            with self.subTest(said=said):
                self.assertIn(said, body)

    def test_the_section_is_not_named_after_duplicates_alone(self):
        # Three of the four questions are not about duplicates at all.
        body = self.client.get("/review").text
        self.assertIn("Спорные случаи", body)
        self.assertNotIn("Разбор дублей", body)


class ColumnsSayWhoSpeaksTest(unittest.TestCase):
    """Three different voices sit in one cell and must be told apart.

    What the rules collected, what a person decided, and what the rules say now must not read as one
    list.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        create_user(self.db, "guest", "hunter2", role="viewer")
        review.record_held(self.db, [held_pair("A1", "A2")])
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.DIFFERENT,
                              actor="user:andrey", note="разные кафедры")
        review.record_disputed(self.db, [{
            "status": "disputed", "person_a": "A1", "name_a": "A", "person_b": "A2",
            "name_b": "B", "rule": "same_name"}])
        self.client = TestClient(build(Settings(), self.db), follow_redirects=False)

    def cells(self, login="roman"):
        self.client.post("/login", data={"login": login, "password": "hunter2"})
        body = self.client.get("/review", params={"tab": "answered"}).text
        # Split on the question rows: the header row has no anchor.
        row = re.split(r'<tr id="q-', body)[1]
        return re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)

    def test_what_the_rules_collected_stands_alone(self):
        known = self.cells()[1]
        self.assertIn("соавторов", known)
        self.assertNotIn("user:andrey", known)
        self.assertNotIn("разные люди", known)

    def test_what_a_person_decided_stands_alone(self):
        decided = self.cells()[3]
        self.assertIn("разные люди", decided)
        self.assertIn("user:andrey", decided)
        self.assertNotIn("соавторов", decided)

    def test_what_the_rules_say_now_sits_by_the_old_reason(self):
        # It is the rules changing their mind, not part of the answer.
        why = self.cells()[2]
        self.assertIn("правила теперь склеивают", why)

    def test_a_viewer_sees_the_answer_without_the_buttons(self):
        # The column is shown to a viewer too, who has to see what had
        # been decided.
        decided = self.cells(login="guest")[3]
        self.assertIn("разные люди", decided)
        self.assertNotIn("/review/withdraw", decided)


class QuestionWithNoEvidenceTest(unittest.TestCase):
    """A question that came into being as an answer.

    `record_split` writes verdicts about pairs the rules never held, so the
    document has members and nothing else. The page has to stay readable.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.DIFFERENT,
                              actor="user:roman")
        self.client = TestClient(build(Settings(), self.db), follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})

    def cells(self):
        body = self.client.get("/review", params={"tab": "answered"}).text
        row = re.split(r'<tr id="q-', body)[1]
        return re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)

    def test_the_row_still_says_who_it_is_about(self):
        # Pairing members with an empty name list must not drop every
        # subject and leave the row about nobody.
        about = self.cells()[0]
        self.assertIn("A1", about)
        self.assertIn("A2", about)

    def test_a_missing_reason_is_a_dash_not_an_empty_cell(self):
        # Otherwise the only thing in the cell is the green "the rules now
        # say" chip, and it reads as the reason.
        review.record_disputed(self.db, [{
            "status": "disputed", "person_a": "A1", "name_a": "A", "person_b": "A2",
            "name_b": "B", "rule": "same_name"}])
        why = self.cells()[2]
        self.assertIn("–", why)
        self.assertIn("правила теперь склеивают", why)


class SkippedTabTest(unittest.TestCase):
    """What is offered on a question somebody already put off."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        review.record_held(self.db, [held_pair("A1", "A2")])
        review.skip(self.db, review.PAIR, ["A1", "A2"], actor="user:roman")
        self.client = TestClient(build(Settings(), self.db), follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})

    def body(self, tab):
        return self.client.get("/review", params={"tab": tab}).text

    def test_putting_it_off_again_is_not_offered(self):
        skipped = self.body("skipped")
        self.assertNotIn('value="skip"', skipped)
        self.assertIn("отложил user:roman", skipped)

    def test_answering_it_still_is(self):
        # The point of the tab is to come back and decide.
        skipped = self.body("skipped")
        self.assertIn('value="same"', skipped)
        self.assertIn('value="different"', skipped)

    def test_an_untouched_question_still_offers_it(self):
        review.record_held(self.db, [held_pair("B1", "B2")])
        self.assertIn('value="skip"', self.body("pressing"))


class SplitBackTest(unittest.TestCase):
    """Undoing a fold from the page it was made on.

    The pair is folded through the panel first, so what the button takes
    apart is a real merge and not a graph arranged to look like one.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        create_user(self.db, "guest", "hunter2", role="viewer")
        review.record_held(self.db, [held_pair("A1", "A2")])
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
        load_prepared_rows(self.graph, {
            filename: list(self.prepared.read_rows(entity))
            for entity, filename in ENTITY_FILES.items()})
        app = build(Settings(), self.db)
        app.dependency_overrides[deps.graph_if_up] = lambda: self.graph
        self.client = TestClient(app, follow_redirects=False)
        self.sign_in()

    def sign_in(self, login="roman"):
        self.client.post("/login", data={"login": login, "password": "hunter2"})

    def body(self):
        return self.client.get("/review", params={"tab": "answered"}).text

    def csrf(self):
        return self.body().split('name="csrf" value="')[1].split('"')[0]

    def fold(self):
        self.client.post("/review/answer", data={
            "csrf": self.csrf(), "kind": review.PAIR, "members": "A1,A2", "verdict": "same"})

    def split_back(self):
        return self.client.post("/review/split-back", data={
            "csrf": self.csrf(), "kind": review.PAIR, "members": "A1,A2", "tab": "answered"})

    def test_an_applied_answer_offers_it(self):
        self.fold()
        self.assertIn("/review/split-back", self.body())

    def test_and_does_not_offer_to_only_take_the_answer_back(self):
        # Withdrawing alone would leave one node where the person expects
        # two, and the button would be a lie about what it does.
        self.fold()
        self.assertNotIn("/review/withdraw", self.body())

    def test_an_answer_still_waiting_offers_the_plain_undo(self):
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.SAME)
        body = self.body()
        self.assertIn("/review/withdraw", body)
        self.assertNotIn("/review/split-back", body)

    def test_the_record_and_its_work_come_back(self):
        self.fold()
        self.assertEqual(self.split_back().status_code, 303)
        self.assertIn(("Person", "A2"), self.graph.nodes)
        authored = {(src_id, tgt_id) for _s, rel, _t, src_id, tgt_id
                    in self.graph.relationships if rel == "AUTHORED"}
        self.assertEqual(authored, {("A1", "W1"), ("A2", "W2")})

    def test_the_answer_flips_so_the_next_run_agrees(self):
        self.fold()
        self.split_back()
        (row,) = review.questions(self.db, answered=True)
        self.assertEqual(row["verdict"], review.DIFFERENT)
        self.assertNotIn("applied_at", row)
        self.assertEqual(review.decisions(self.db), {frozenset({"A1", "A2"}): review.DIFFERENT})

    def test_the_page_says_it_happened(self):
        self.fold()
        location = self.split_back().headers["location"]
        self.assertIn("done=apart", location)
        self.assertIn("Записи разделены", self.client.get(location).text)

    def test_with_no_row_to_rebuild_from_the_fold_stands(self):
        self.fold()
        self.db.persons.delete_one({"id": "A2"})
        location = self.split_back().headers["location"]
        self.assertIn("problem=", location)
        self.assertIn("Вернуть запись нечем", self.client.get(location).text)
        self.assertNotIn(("Person", "A2"), self.graph.nodes)
        (row,) = review.questions(self.db, answered=True)
        self.assertEqual(row["verdict"], review.SAME)
        self.assertIsNotNone(row["applied_at"])

    def test_with_the_graph_down_nothing_is_rewritten(self):
        # The store must not say the pair came apart while the graph still
        # holds one node for it.
        self.fold()
        app = build(Settings(), self.db)
        app.dependency_overrides[deps.graph_if_up] = lambda: None
        client = TestClient(app, follow_redirects=False)
        client.post("/login", data={"login": "roman", "password": "hunter2"})
        token = client.get("/review", params={"tab": "answered"}) \
            .text.split('name="csrf" value="')[1].split('"')[0]
        location = client.post("/review/split-back", data={
            "csrf": token, "kind": review.PAIR, "members": "A1,A2"}).headers["location"]
        self.assertIn("problem=", location)
        (row,) = review.questions(self.db, answered=True)
        self.assertEqual(row["verdict"], review.SAME)

    def test_a_folded_answer_cannot_be_withdrawn_behind_the_pages_back(self):
        # The page offers no withdraw here; a request made without it would
        # leave one node for two people and the question open for ever.
        self.fold()
        response = self.client.post("/review/withdraw", data={
            "csrf": self.csrf(), "kind": review.PAIR, "members": "A1,A2"})
        self.assertEqual(response.status_code, 400)
        (row,) = review.questions(self.db, answered=True)
        self.assertEqual(row["verdict"], review.SAME)

    def test_a_malformed_pair_is_a_bad_request_not_a_crash(self):
        response = self.client.post("/review/split-back", data={
            "csrf": self.csrf(), "kind": review.PAIR, "members": "A1"})
        self.assertEqual(response.status_code, 400)

    def test_the_tab_sent_back_is_only_ever_a_tab(self):
        # It goes straight into the address the form returns to.
        self.fold()
        location = self.client.post("/review/split-back", data={
            "csrf": self.csrf(), "kind": review.PAIR, "members": "A1,A2",
            "tab": "answered&problem=подделка"}).headers["location"]
        self.assertTrue(location.startswith("/review?tab=answered&done="), location)

    def test_a_viewer_cannot_split_anything(self):
        self.fold()
        self.sign_in(login="guest")
        response = self.client.post("/review/split-back", data={
            "csrf": self.csrf(), "kind": review.PAIR, "members": "A1,A2"})
        self.assertEqual(response.status_code, 403)
        self.assertNotIn(("Person", "A2"), self.graph.nodes)

    def test_a_fold_this_answer_did_not_make_is_left_alone(self):
        # Folded by a pipeline run instead of from here, so the answer
        # carries no applied_at. Undoing it would take the graph apart and
        # then fail to rewrite the answer, leaving the two disagreeing.
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.SAME)
        merge_nodes(self.graph, "Person", "A2", "A1")
        response = self.client.post("/review/split-back", data={
            "csrf": self.csrf(), "kind": review.PAIR, "members": "A1,A2"})
        self.assertIn("problem=", response.headers["location"])
        self.assertNotIn(("Person", "A2"), self.graph.nodes)

    def test_without_a_row_to_rebuild_from_there_is_no_button(self):
        # Folded by the collection stage, which deletes the row it folds.
        # A button here could only fail, so the page says why instead.
        self.fold()
        self.db.persons.delete_one({"id": "A2"})
        body = self.body()
        self.assertNotIn("/review/split-back", body)
        self.assertIn("исходных строк не осталось", body)

    def test_nor_is_there_the_plain_undo_in_its_place(self):
        # Taking the answer back would leave the records folded and the
        # question open, which is the state this whole screen exists to
        # avoid.
        self.fold()
        self.db.persons.delete_one({"id": "A2"})
        self.assertNotIn("/review/withdraw", self.body())


class VersionQuestionTest(unittest.TestCase):
    """Two publications the version rules linked: nothing folds, the edge moves."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        review.record_held(self.db, [{
            "status": "held", "entity": "publication", "bucket": "PREPRINT_PUBLISHED",
            "mergeable": True, "record_a": "W1", "title_a": "Spider webs, preprint",
            "record_b": "W2", "title_b": "Spider webs", "venue_a": "arXiv", "venue_b": "Sensors",
            "title_sim": 0.86, "abstract_sim": None,
        }])
        self.graph = FakePanelGraph()
        self.graph.add("Publication", "W1")
        self.graph.add("Publication", "W2")
        self.graph.relationships[("Publication", "IS_VERSION", "Publication", "W1", "W2")] = {
            "bucket": "PREPRINT_PUBLISHED", "status": "held"}
        app = build(Settings(), self.db)
        app.dependency_overrides[deps.graph_if_up] = lambda: self.graph
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})

    def body(self, tab="versions"):
        return self.client.get("/review", params={"tab": tab}).text

    def answer(self, verdict):
        csrf = self.body().split('name="csrf" value="')[1].split('"')[0]
        return self.client.post("/review/answer", data={
            "csrf": csrf, "kind": review.PUB_VERSION, "members": "W1,W2", "verdict": verdict})

    def test_the_tab_shows_both_publications_and_the_bucket(self):
        body = self.body()
        self.assertIn("две публикации", body)
        self.assertIn("/nodes/Publication/W1", body)
        self.assertIn("препринт и публикация", body)
        self.assertIn("arXiv", body)
        self.assertIn("одна работа", body)

    def test_open_queue_preserves_versions_github_choices_and_alias_incidents(self):
        review.record_held(self.db, [{
            "status": "held", "login": "coder42", "person": "A1", "name_raw": "Ivan Petrov",
            "url": "https://github.com/coder42",
            "candidates": [{"person": "A1", "name_raw": "Ivan Petrov", "signals": ["name_exact"]},
                           {"person": "A2", "name_raw": "Ivan Petrov", "signals": ["name_exact"]}],
        }])
        with self.assertRaises(MergeAliasConflict) as caught:
            flatten_merges([("A3", "A4"), ("A3", "A5")], label="Person")
        record_alias_conflict(self.db, caught.exception, "publish:example")

        body = self.body("open")
        for text in ("две публикации", "/nodes/Publication/W1", "arXiv", "Sensors",
                     "аккаунт GitHub", 'name="chosen" value="A1"', 'name="chosen" value="A2"',
                     "имя совпадает целиком", "конфликт алиасов", "A3 → A4", "A3 → A5"):
            with self.subTest(text=text):
                self.assertIn(text, body)
        self.assertEqual(review.count(self.db, answered=False, skipped=False), 3)

    def test_skipped_alias_and_current_duplicate_are_one_effective_question_on_every_tab(self):
        self.graph.nodes["Publication", "W2"]["merged_ids"] = ["W9"]
        review.record_held(self.db, [{
            "status": "held", "entity": "publication", "bucket": "PREPRINT_PUBLISHED",
            "record_a": "W1", "record_b": "W9", "title_a": "Original first", "title_b": "Original second"}])
        review.skip(self.db, review.PUB_VERSION, ["W1", "W9"], actor="user:original")
        source = self.db[review.COLLECTION].find_one({"members": ["W1", "W9"]})
        response = self.client.get("/review", params={"tab": "versions"})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('id="q-publication_version-W1-W2"', response.text)
        self.assertEqual(response.context["counts"]["versions"], 0)
        self.assertEqual(response.context["counts"]["open"], 0)
        self.assertEqual(response.context["counts"]["skipped"], 1)
        skipped = self.body("skipped")
        self.assertIn('id="q-publication_version-W1-W9"', skipped)
        self.assertIn('name="members" value="W1,W9"', skipped)
        self.assertIn("отложил user:original", skipped)
        self.assertEqual(self.db[review.COLLECTION].find_one({"_id": source["_id"]}), source)
        self.assertNotIn("skipped_by", self.db[review.COLLECTION].find_one({"members": ["W1", "W2"]}))

    def test_without_aliases_the_page_reuses_counts_without_loading_versions(self):
        for error in (None, ServiceUnavailable("aliases unavailable")):
            with (
                self.subTest(error=error),
                patch.object(self.graph, "fetch_merged_id_map", return_value={}, side_effect=error),
                patch.object(review, "version_snapshot", wraps=review.version_snapshot) as snapshot,
                patch.object(review, "version_queue_state", wraps=review.version_queue_state) as projection,
                patch.object(review, "count", wraps=review.count) as counts,
            ):
                response = self.client.get("/review", params={"tab": "versions"})
                self.assertEqual(response.status_code, 200)
                snapshot.assert_not_called()
                projection.assert_not_called()
                self.assertEqual(counts.call_count, len(TABS))
                self.assertEqual(response.context["total"], response.context["counts"]["versions"])

    def test_an_empty_version_projection_keeps_other_kinds_in_the_open_queue(self):
        review.record_held(self.db, [held_pair()])
        with (
            patch.object(self.graph, "fetch_merged_id_map", return_value={"W1": "W2"}),
            patch.object(review, "version_snapshot", wraps=review.version_snapshot) as snapshot,
            patch.object(review, "version_queue_state", wraps=review.version_queue_state) as projection,
        ):
            response = self.client.get("/review", params={"tab": "open"})
        self.assertEqual(response.status_code, 200)
        snapshot.assert_called_once_with(self.db)
        self.assertEqual(projection.call_count, 1)
        self.assertEqual(response.context["counts"]["versions"], 0)
        self.assertEqual(response.context["total"], 1)
        self.assertEqual([row["kind"] for row in response.context["rows"]], [review.PAIR])

    def test_version_pagination_counts_the_effective_alias_question_only_once(self):
        self.graph.nodes["Publication", "W2"]["merged_ids"] = ["W9"]
        review.record_held(self.db, [{"status": "held", "entity": "publication",
                                      "record_a": "W1", "record_b": "W9"}])
        review.skip(self.db, review.PUB_VERSION, ["W1", "W9"])
        review.record_held(self.db, [
            {"status": "held", "entity": "publication", "record_a": f"W{index + 100}",
             "record_b": f"W{index + 200}"} for index in range(PAGE + 1)
        ])
        response = self.client.get("/review", params={"tab": "versions", "page": 2})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["counts"]["versions"], PAGE + 1)
        self.assertEqual(response.context["total"], PAGE + 1)
        self.assertEqual(response.context["pages"], 2)
        self.assertEqual(len(response.context["rows"]), 1)
        self.assertEqual(response.context["counts"]["skipped"], 1)

    def test_each_tab_reuses_one_version_projection_and_its_pagination_count(self):
        self.graph.nodes["Publication", "W2"]["merged_ids"] = ["W9"]
        for tab in TABS:
            with (
                self.subTest(tab=tab),
                patch.object(self.graph, "fetch_merged_id_map", wraps=self.graph.fetch_merged_id_map) as aliases,
                patch.object(review, "version_snapshot", wraps=review.version_snapshot) as snapshot,
                patch.object(review, "version_queue_state", wraps=review.version_queue_state) as projection,
                patch.object(review, "count", wraps=review.count) as counts,
            ):
                response = self.client.get("/review", params={"tab": tab})
                self.assertEqual(response.status_code, 200)
                aliases.assert_called_once_with("Publication")
                snapshot.assert_called_once_with(self.db)
                self.assertEqual(projection.call_count, 1)
                self.assertEqual(counts.call_count, len(TABS))
                self.assertEqual(response.context["total"], response.context["counts"][tab])
                self.assertEqual(response.context["pages"], 1)

    def test_newer_answer_and_withdrawal_do_not_resurface_the_old_alias_skip(self):
        self.graph.nodes["Publication", "W2"]["merged_ids"] = ["W9"]
        review.record_held(self.db, [{
            "status": "held", "entity": "publication", "bucket": "PREPRINT_PUBLISHED",
            "record_a": "W1", "record_b": "W9"}])
        with patch.object(review, "_now", return_value=datetime(2026, 1, 1, tzinfo=UTC)):
            review.skip(self.db, review.PUB_VERSION, ["W1", "W9"], actor="user:older")
        source = self.db[review.COLLECTION].find_one({"members": ["W1", "W9"]})
        with patch.object(review, "_now", return_value=datetime(2026, 1, 2, tzinfo=UTC)):
            self.assertEqual(self.answer("same").status_code, 303)
        self.assertNotIn('id="q-publication_version-W1-W9"', self.body("skipped"))
        with patch.object(review, "_now", return_value=datetime(2026, 1, 3, tzinfo=UTC)):
            self.assertEqual(self.withdraw().status_code, 303)
        response = self.client.get("/review", params={"tab": "versions"})
        self.assertIn('id="q-publication_version-W1-W2"', response.text)
        self.assertNotIn('id="q-publication_version-W1-W9"', response.text)
        self.assertEqual(response.context["counts"]["versions"], 1)
        self.assertEqual(response.context["counts"]["skipped"], 0)
        self.assertEqual(self.db[review.COLLECTION].find_one({"_id": source["_id"]}), source)

    def test_same_confirms_the_edge_and_folds_nothing(self):
        response = self.answer("same")
        self.assertIn("done=linked", response.headers["location"])
        edge = self.graph.relationships[("Publication", "IS_VERSION", "Publication", "W1", "W2")]
        self.assertEqual(edge["status"], "same")
        self.assertIn(("Publication", "W1"), self.graph.nodes)

    def test_a_missing_venue_does_not_shift_the_other(self):
        self.db[review.COLLECTION].update_many({}, {"$unset": {"evidence.venue_a": ""}})
        body = self.body()
        self.assertLess(body.index("/nodes/Publication/W2"), body.index("Sensors"))

    def test_same_restores_an_edge_from_the_review_evidence(self):
        del self.graph.relationships[("Publication", "IS_VERSION", "Publication", "W1", "W2")]
        response = self.answer("same")
        self.assertIn("done=linked", response.headers["location"])
        (edge,) = self.graph.relationships.values()
        self.assertEqual((edge["bucket"], edge["status"]), ("PREPRINT_PUBLISHED", "same"))

    def test_different_removes_the_edge(self):
        response = self.answer("different")
        self.assertIn("done=unlinked", response.headers["location"])
        self.assertNotIn(("Publication", "IS_VERSION", "Publication", "W1", "W2"),
                         self.graph.relationships)
        self.assertEqual(review.version_decisions(self.db), {frozenset(("W1", "W2")): "different"})

    def withdraw(self):
        csrf = self.body("answered").split('name="csrf" value="')[1].split('"')[0]
        return self.client.post("/review/withdraw", data={
            "csrf": csrf, "kind": review.PUB_VERSION, "members": "W1,W2"})

    def _make_auto_pair(self):
        for work_id in ("W1", "W2"):
            self.graph.nodes["Publication", work_id].update(
                {
                    "title": "Deep learning methods for spider web classification",
                    "doi": "10.1/" + work_id,
                    "publication_date": "2026-01-01",
                    "type": "article",
                    "authors": [{"person_id": "A1", "name": "Test Author"}],
                    "abstract": SPIDER_ABSTRACT,
                    "abstract_provenance": semantic_abstract_provenance(SPIDER_ABSTRACT),
                }
            )

    def test_withdrawing_same_from_a_confident_pair_restores_automatic_acceptance(self):
        self._make_auto_pair()
        self.answer("same")
        response = self.withdraw()
        self.assertIn("done=auto_linked", response.headers["location"])
        (edge,) = self.graph.relationships.values()
        self.assertEqual((edge["status"], edge["confirmation_source"]), ("same", "auto"))
        self.assertEqual(review.count(self.db, answered=False), 0)
        self.assertEqual(review.version_decisions(self.db), {})
        self.assertIn("принята автоматически", self.client.get(response.headers["location"]).text)
        self.assertIn(("Publication", "W1"), self.graph.nodes)
        self.assertIn(("Publication", "W2"), self.graph.nodes)

    def test_withdrawing_different_from_a_confident_pair_links_it_immediately(self):
        self._make_auto_pair()
        self.answer("different")
        self.assertEqual(self.graph.relationships, {})
        self.assertIn("done=auto_linked", self.withdraw().headers["location"])
        (edge,) = self.graph.relationships.values()
        self.assertEqual((edge["status"], edge["confirmation_source"]), ("same", "auto"))
        self.assertEqual(review.count(self.db, answered=False), 0)

    def test_deferred_withdrawal_uses_the_same_automatic_policy(self):
        self._make_auto_pair()
        self.answer("same")
        with locks.held(self.db, GRAPH):
            self.assertIn("done=version_busy", self.withdraw().headers["location"])
        (job,) = store.recent(self.db, kind=str(JobKind.VERSIONS))
        with patch("pauk.graph.version_link.audited_client", return_value=self.graph):
            run_version_pair(Settings(), self.db, tuple(job.payload["members"]))
        (edge,) = self.graph.relationships.values()
        self.assertEqual((edge["status"], edge["confirmation_source"]), ("same", "auto"))
        self.assertEqual(review.count(self.db, answered=False), 0)

    def test_scoped_policy_downgrade_recreates_a_visible_question(self):
        self._make_auto_pair()
        self.answer("same")
        self.withdraw()
        self.assertEqual(review.count(self.db, answered=False), 0)
        self.graph.nodes["Publication", "W2"]["abstract"] = None
        with patch("pauk.graph.version_link.audited_client", return_value=self.graph):
            run_version_pair(Settings(), self.db, ("W1", "W2"))
        (edge,) = self.graph.relationships.values()
        self.assertEqual(edge["status"], "held")
        self.assertNotIn("confirmation_source", edge)
        self.assertNotIn("confirmation_policy", edge)
        self.assertEqual(review.count(self.db, answered=False), 1)
        self.assertIn("/nodes/Publication/W1", self.body())
        self.assertIn("одна работа", self.body())

    def _withdraw_diagnostic(self, *, deferred):
        self._make_auto_pair()
        self.answer("same")
        self.graph.nodes["Publication", "W2"]["title"] = (
            "Front Cover: " + self.graph.nodes["Publication", "W1"]["title"])
        if deferred:
            with locks.held(self.db, GRAPH):
                self.assertIn("done=version_busy", self.withdraw().headers["location"])
            (job,) = store.recent(self.db, kind=str(JobKind.VERSIONS))
            with patch("pauk.graph.version_link.audited_client", return_value=self.graph):
                run_version_pair(Settings(), self.db, tuple(job.payload["members"]))
        else:
            self.assertEqual(self.withdraw().status_code, 303)
        (edge,) = self.graph.relationships.values()
        self.assertEqual(edge["bucket"], "COVER")
        self.assertFalse({"status", "confirmation_source", "confirmation_policy"} & edge.keys())
        self.assertEqual(review.count(self.db, answered=False), 0)
        self.assertNotIn('action="/review/answer"', self.body())

    def test_withdrawal_to_a_diagnostic_pair_removes_the_question_immediately(self):
        self._withdraw_diagnostic(deferred=False)

    def test_queued_withdrawal_to_a_diagnostic_pair_removes_the_question(self):
        self._withdraw_diagnostic(deferred=True)

    def test_withdrawing_same_puts_the_edge_back_on_hold(self):
        self.answer("same")
        response = self.withdraw()
        self.assertIn("done=reopened", response.headers["location"])
        edge = self.graph.relationships[("Publication", "IS_VERSION", "Publication", "W1", "W2")]
        self.assertEqual(edge["status"], "held")
        self.assertIn("/nodes/Publication/W1", self.body())
        self.assertEqual(review.version_decisions(self.db), {})

    def test_withdrawing_different_waits_for_the_next_link(self):
        self.answer("different")
        response = self.withdraw()
        self.assertIn("done=relink", response.headers["location"])
        self.assertIn("/nodes/Publication/W1", self.body())

    def test_a_graph_that_is_down_does_not_promise_a_merge(self):
        self.client.app.dependency_overrides[deps.graph_if_up] = lambda: None
        response = self.answer("same")
        self.assertIn("done=version_waiting", response.headers["location"])
        (job,) = store.recent(self.db, kind=str(JobKind.VERSIONS))
        self.assertEqual(job.payload["members"], ["W1", "W2"])

    def test_a_held_graph_keeps_the_edge_and_queues_each_decision_generation(self):
        # A `versions link` holding the graph has read the answers already:
        # an edge removed now would be written back by its plan.
        locks.acquire(self.db, GRAPH, "versions-link-elsewhere")
        response = self.answer("different")
        self.assertIn("done=version_busy", response.headers["location"])
        self.assertIn(("Publication", "IS_VERSION", "Publication", "W1", "W2"),
                      self.graph.relationships)
        self.assertEqual(review.version_decisions(self.db), {frozenset(("W1", "W2")): "different"})
        self.answer("same")
        jobs = store.recent(self.db, kind=str(JobKind.VERSIONS))
        self.assertEqual(len(jobs), 2)
        source = self.db[review.COLLECTION].find_one({"members": ["W1", "W2"]})
        tokens = {job.payload["repair"]["token"] for job in jobs}
        self.assertEqual(len(tokens), 2)
        self.assertIn(source["version_repair"]["token"], tokens)
        for job in jobs:
            self.assertEqual(job.state, JobState.QUEUED)
            self.assertFalse(job.payload.get("llm"))
            self.assertEqual(job.payload["members"], ["W1", "W2"])
            self.assertEqual(job.payload["mode"], "current")

    def fold_publication(self):
        old_key = ("Publication", "IS_VERSION", "Publication", "W1", "W2")
        new_key = ("Publication", "IS_VERSION", "Publication", "W3", "W2")
        del self.graph.nodes["Publication", "W1"]
        self.graph.add("Publication", "W3", merged_ids=["W1"])
        self.graph.relationships[new_key] = self.graph.relationships.pop(old_key)
        return new_key

    def test_different_removes_the_edge_on_the_survivor(self):
        new_key = self.fold_publication()
        self.assertIn("done=unlinked", self.answer("different").headers["location"])
        self.assertNotIn(new_key, self.graph.relationships)
        self.assertEqual(review.version_decisions(self.db), {frozenset(("W1", "W2")): "different"})

    def test_same_and_withdraw_update_the_edge_on_the_survivor(self):
        new_key = self.fold_publication()
        self.assertIn("done=linked", self.answer("same").headers["location"])
        self.assertEqual(self.graph.relationships[new_key]["status"], "same")
        self.assertIn("done=reopened", self.withdraw().headers["location"])
        self.assertEqual(self.graph.relationships[new_key]["status"], "held")

    def test_folded_members_do_not_create_a_self_loop(self):
        del self.graph.nodes["Publication", "W1"]
        self.graph.nodes["Publication", "W2"]["merged_ids"] = ["W1"]
        self.graph.relationships.clear()
        self.assertIn("done=version_folded", self.answer("same").headers["location"])
        self.assertEqual(self.graph.relationships, {})

    def test_same_on_an_edge_deleted_by_hand_says_it_stays_deleted(self):
        del self.graph.relationships[("Publication", "IS_VERSION", "Publication", "W1", "W2")]
        record_relationship_override(self.db, "Publication", "IS_VERSION", "Publication",
                                     "W1", "W2", DELETE)
        response = self.answer("same")
        self.assertIn("done=no_edge_deleted", response.headers["location"])
