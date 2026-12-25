"""Version review obligations and human ordering must survive aliases and races."""

import unittest
from datetime import UTC, datetime
from unittest.mock import patch

import mongomock
from fastapi.testclient import TestClient

from pauk.admin import deps, review_routes
from pauk.admin.app import build
from pauk.graph.mutations import NotFound
from pauk.graph.version_repair import apply_pending_version_repair_locked
from pauk.jobs import store
from pauk.settings import Settings
from pauk.storage import review, version_repair
from tests.support.recording_graph import RecordingNeo4jClient


def version_question(second="W2"):
    return {
        "status": "held",
        "entity": "publication",
        "bucket": "MISSED_BY_NORM",
        "record_a": "W1",
        "record_b": second,
        "title_a": "First independent research result",
        "title_b": "Unrelated separate scientific manuscript",
    }


class MissingReviewEndpointTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().test
        self.graph = RecordingNeo4jClient()
        self.graph.nodes["Publication"]["W1"] = {"title": "First independent research result", "doi": "10.1/a"}
        self.graph.nodes["Publication"]["W2"] = {"title": "Unrelated separate scientific manuscript", "doi": "10.1/b"}
        review.record_held(self.db, [version_question()])
        self.answer = review.record_verdict(self.db, review.PUB_VERSION, ["W1", "W2"], review.SAME)
        self.token = self.answer[version_repair.FIELD]["token"]

    def row(self):
        return self.db[review.COLLECTION].find_one(self.answer["_id"])

    def apply(self):
        return apply_pending_version_repair_locked(
            self.graph, self.db, review.COLLECTION, self.answer["_id"], self.token
        )

    def test_an_unpublished_endpoint_keeps_same_pending_until_the_edge_is_restored(self):
        returning = self.graph.nodes["Publication"].pop("W2")
        with self.assertRaisesRegex(NotFound, "endpoint is missing"):
            self.apply()
        pending = self.row()[version_repair.FIELD]
        self.assertEqual(pending["token"], self.token)
        self.assertEqual(pending["failures"], 1)
        self.assertIn("endpoint is missing", pending["last_error"])
        self.assertNotIn("version_repair_completed", self.row())
        self.assertEqual(self.row()["verdict"], review.SAME)
        self.graph.nodes["Publication"]["W2"] = returning
        done, result = self.apply()
        self.assertEqual(done, "linked")
        self.assertEqual(result["version_repairs"], 1)
        self.assertNotIn(version_repair.FIELD, self.row())
        (edge,) = self.graph.edges.values()
        self.assertEqual(edge["status"], review.SAME)
        self.assertEqual(edge["confirmation_source"], "review")

    def test_same_stays_pending_when_neither_endpoint_is_published(self):
        self.graph.nodes["Publication"].clear()
        with self.assertRaises(NotFound):
            self.apply()
        self.assertEqual(self.row()[version_repair.FIELD]["token"], self.token)
        self.assertEqual(self.graph.edges, {})

    def test_an_endpoint_lost_during_a_review_upsert_does_not_acknowledge_the_intent(self):
        def disappear(*args, **kwargs):
            self.graph.nodes["Publication"].pop("W2")
            return 0

        with (
            patch.object(self.graph, "upsert_relationships_batch", side_effect=disappear),
            self.assertRaisesRegex(NotFound, "wrote 0/1"),
        ):
            self.apply()
        self.assertEqual(self.row()[version_repair.FIELD]["token"], self.token)
        self.assertNotIn("version_repair_completed", self.row())

    def test_the_admin_reports_pending_and_queues_the_durable_intent(self):
        self.graph.nodes["Publication"].pop("W2")
        done = review_routes._version_answer_to_graph(self.graph, self.db, ["W1", "W2"], "user:editor")
        self.assertEqual(done, "version_waiting")
        self.assertEqual(self.row()[version_repair.FIELD]["token"], self.token)
        (job,) = store.recent(self.db)
        self.assertEqual(job.payload["repair"]["token"], self.token)

    def test_a_pair_already_folded_together_has_no_remaining_edge_obligation(self):
        self.graph.nodes["Publication"].pop("W2")
        self.graph.nodes["Publication"]["W1"]["merged_ids"] = ["W2"]
        done, result = self.apply()
        self.assertEqual(done, "version_folded")
        self.assertEqual(result["version_repairs"], 1)
        self.assertNotIn(version_repair.FIELD, self.row())


class VersionHumanOrderingTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().test
        self.collection = self.db[review.COLLECTION]
        self.members = ["W1", "W2"]
        self.alias_members = ["W1", "W9"]
        self.aliases = {"W9": "W2"}
        self.pair = frozenset(self.members)
        self.key = review.question_id(review.PUB_VERSION, self.members)
        self.alias_key = review.question_id(review.PUB_VERSION, self.alias_members)
        self.enterContext(patch.object(review, "_now", return_value=datetime(2026, 1, 1, tzinfo=UTC)))
        review.record_held(self.db, [version_question(), version_question("W9")])

    def answer(self, members=None, verdict=review.SAME, actor="user:editor"):
        return review.record_verdict(self.db, review.PUB_VERSION, members or self.members, verdict, actor=actor)

    def withdraw(self):
        return review.withdraw(self.db, review.PUB_VERSION, self.members)

    def assert_withdrawn(self):
        self.assertEqual(review.version_answers(self.db, self.aliases), {})
        state = review.version_queue_state(review.version_snapshot(self.db), self.aliases)
        self.assertEqual(state[self.pair]["_id"], self.key)
        self.assertEqual(review.count(self.db, aliases=self.aliases, answered=False, skipped=False), 1)

    def test_same_millisecond_withdrawal_does_not_resurrect_an_older_alias_answer(self):
        older = self.answer(self.alias_members)
        self.answer(verdict=review.DIFFERENT)
        self.assertTrue(self.withdraw())
        review.record_held(self.db, [version_question("W9")], aliases=self.aliases)
        self.assert_withdrawn()
        unchanged = self.collection.find_one(self.alias_key)
        for field in ("verdict", "actor", "decided_at", "version_decided_order"):
            self.assertEqual(unchanged[field], older[field])

    def test_a_genuine_new_answer_in_the_same_millisecond_supersedes_withdrawal(self):
        self.answer()
        self.withdraw()
        newer = self.answer(self.alias_members, verdict=review.DIFFERENT)
        self.assertEqual(review.version_answers(self.db, self.aliases)[self.pair], newer)
        self.assertEqual(review.count(self.db, aliases=self.aliases, answered=False), 0)

    def test_a_delayed_alias_answer_cannot_outlive_a_later_withdrawal(self):
        self.answer()
        write = review._write_answer

        def withdraw_before_answer_commit(db, key, update, **kwargs):
            self.assertTrue(self.withdraw())
            return write(db, key, update, **kwargs)

        with patch.object(review, "_write_answer", side_effect=withdraw_before_answer_commit):
            self.answer(self.alias_members)
        self.assert_withdrawn()

    def test_a_new_alias_answer_during_withdrawal_survives_its_later_commit(self):
        self.answer()
        update_one = self.collection.update_one
        newer = []

        def answer_before_withdrawal_commit(query, update, **kwargs):
            if "version_withdrawn_order" in update.get("$set", {}):
                newer.append(self.answer(self.alias_members, verdict=review.DIFFERENT))
            return update_one(query, update, **kwargs)

        with patch.object(self.collection, "update_one", side_effect=answer_before_withdrawal_commit):
            self.assertTrue(self.withdraw())
        self.assertEqual(review.version_answers(self.db, self.aliases)[self.pair], newer[0])
        withdrawal = self.collection.find_one(self.key)
        self.assertGreater(newer[0]["version_decided_order"], withdrawal["version_withdrawn_order"])

    def test_a_delayed_answer_cannot_overwrite_a_newer_withdrawal_in_its_own_row(self):
        self.answer()
        write = review._write_answer
        withdrawn = []

        def withdraw_before_answer_commit(db, key, update, **kwargs):
            self.assertTrue(self.withdraw())
            withdrawn.append(self.collection.find_one(self.key))
            return write(db, key, update, **kwargs)

        with (
            patch.object(review, "_write_answer", side_effect=withdraw_before_answer_commit),
            self.assertRaises(review.ReviewError),
        ):
            self.answer()
        self.assertEqual(self.collection.find_one(self.key), withdrawn[0])
        self.assert_withdrawn()

    def test_a_delayed_answer_cannot_overwrite_a_genuinely_newer_same_row_answer(self):
        self.answer()
        write = review._write_answer
        newer = []

        def answer_before_older_commit(db, key, update, **kwargs):
            with patch.object(review, "_write_answer", write):
                newer.append(self.answer(verdict=review.DIFFERENT))
            return write(db, key, update, **kwargs)

        with (
            patch.object(review, "_write_answer", side_effect=answer_before_older_commit),
            self.assertRaises(review.ReviewError),
        ):
            self.answer()
        self.assertEqual(self.collection.find_one(self.key), newer[0])

    def test_withdrawal_cas_preserves_a_same_row_answer_committed_while_it_waited(self):
        self.answer()
        update_one = self.collection.update_one
        newer = []

        def answer_before_withdrawal_commit(query, update, **kwargs):
            if "version_withdrawn_order" in update.get("$set", {}):
                newer.append(self.answer(verdict=review.DIFFERENT))
            return update_one(query, update, **kwargs)

        with patch.object(self.collection, "update_one", side_effect=answer_before_withdrawal_commit):
            self.assertFalse(self.withdraw())
        self.assertEqual(self.collection.find_one(self.key), newer[0])

    def test_skipping_or_refreshing_an_answer_does_not_renew_its_decision_order(self):
        self.answer(self.alias_members)
        self.answer(verdict=review.DIFFERENT)
        self.withdraw()
        review.skip(self.db, review.PUB_VERSION, self.alias_members)
        review.record_held(self.db, [version_question("W9")])
        self.assert_withdrawn()

    def test_a_later_skip_can_postpone_the_reopened_question_but_not_revoke_a_new_answer(self):
        self.answer()
        self.withdraw()
        review.skip(self.db, review.PUB_VERSION, self.alias_members)
        self.assertEqual(review.count(self.db, aliases=self.aliases, answered=False, skipped=True), 1)
        newer = self.answer()
        review.skip(self.db, review.PUB_VERSION, self.alias_members)
        self.assertEqual(review.version_answers(self.db, self.aliases)[self.pair], newer)

    def test_counter_order_survives_clock_rollback_and_a_new_store_reader(self):
        with patch.object(review, "_now", return_value=datetime(2026, 2, 1, tzinfo=UTC)):
            self.answer(self.alias_members)
        self.answer(verdict=review.DIFFERENT)
        self.withdraw()
        reader = self.db.client[self.db.name]
        self.assertEqual(review.version_answers(reader, self.aliases), {})
        self.assert_withdrawn()

    def test_legacy_equal_timestamp_withdrawal_wins_but_a_new_answer_can_replace_it(self):
        older = self.answer(self.alias_members)
        self.answer(verdict=review.DIFFERENT)
        self.withdraw()
        self.collection.update_many({}, {"$unset": {"version_decided_order": "", "version_withdrawn_order": ""}})
        self.assertEqual(self.collection.find_one(self.key)["withdrawn_at"], older["decided_at"])
        self.assert_withdrawn()
        newer = self.answer(self.alias_members)
        self.assertEqual(review.version_answers(self.db, self.aliases)[self.pair], newer)

    def test_new_ordered_events_outrank_historical_aliases_without_copying_their_order(self):
        self.answer(self.alias_members)
        self.collection.update_one(
            {"_id": self.alias_key},
            {
                "$set": {"decided_at": datetime(2099, 1, 1, tzinfo=UTC)},
                "$unset": {"version_decided_order": ""},
            },
        )
        legacy = self.collection.find_one(self.alias_key)
        newer = self.answer(verdict=review.DIFFERENT)
        self.assertEqual(review.version_answers(self.db, self.aliases)[self.pair], newer)
        self.assertTrue(self.withdraw())
        counter = self.db.review_event_counters.find_one(review.PUB_VERSION)
        review.record_held(self.db, [version_question("W9")], aliases=self.aliases)
        self.assertEqual(self.db.review_event_counters.find_one(review.PUB_VERSION), counter)
        self.assertEqual(self.collection.find_one(self.alias_key), legacy)
        self.assert_withdrawn()

    def test_nonversion_answers_do_not_use_the_version_counter(self):
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.SAME)
        self.assertEqual(self.db.review_event_counters.count_documents({}), 0)


class PublicationReviewCardTest(unittest.TestCase):
    def test_historical_and_version_publication_questions_link_publication_cards(self):
        db = mongomock.MongoClient().test
        for kind in (review.PUBLICATION, review.PUB_VERSION):
            review.record_verdict(db, kind, ["W1", "W2"], review.DIFFERENT)
        graph = RecordingNeo4jClient()
        app = build(Settings(), db)
        app.dependency_overrides[deps.get_session] = lambda: {
            "login": "reader",
            "role": "viewer",
            "csrf": "local-test-token",
        }
        app.dependency_overrides[deps.graph_if_up] = lambda: graph
        with (
            TestClient(app) as client,
            patch.object(review_routes, "person_facts", return_value={}) as facts,
        ):
            response = client.get("/review", params={"tab": "answered"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("/nodes/Publication/W1?back=", response.text)
        self.assertNotIn("/nodes/Person/W1", response.text)
        self.assertEqual({row["kind"] for row in response.context["rows"]}, {review.PUBLICATION, review.PUB_VERSION})
        for row in response.context["rows"]:
            for person in row["people"]:
                self.assertTrue(person["publication"])
                self.assertTrue(person["href"].startswith("/nodes/Publication/"))
        facts.assert_called_once_with(graph, [])
