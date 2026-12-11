import unittest
from datetime import UTC, datetime
from unittest.mock import patch

import mongomock
from fastapi.testclient import TestClient

from pauk.admin import decisions, deps, feed
from pauk.admin.app import build
from pauk.admin.auth import COOKIE, SESSIONS, create_user, session_key
from pauk.aliases import flatten_merges
from pauk.graph.audit import AuditedNeo4jClient, MongoAuditSink
from pauk.graph.client import _merge_duplicate_properties
from pauk.graph.jsonl_loader import load_prepared_rows
from pauk.graph.load import load_jsonl_group
from pauk.graph.overrides import (
    active_overrides,
    apply_overrides,
    record_override,
    record_relationship_override,
    tombstoned_ids,
    tombstoned_relationships,
)
from pauk.settings import Settings
from pauk.storage import PreparedStore, link_suggestions
from tests.unit.test_admin_nodes import FakePanelGraph


def source_wrote(db, label, node_id, field, before, after, after_hours=1,
                 actor="pipeline", source="publish"):
    """Record a write by the pipeline, placed relative to the decision.

    The time is computed from the decision's own `created_at` rather than
    written as a date: conflicts only count writes that came *after* the
    edit, so a fixed timestamp silently changes meaning as the calendar
    moves - these tests passed on one day and failed on the next.
    """
    from datetime import timedelta
    row = db["graph_overrides"].find_one({"target_id": node_id})
    base = row["created_at"] if row else datetime.now(UTC)
    db[feed.COLLECTION].insert_one({
        "timestamp": (base + timedelta(hours=after_hours)).isoformat(),
        "actor": actor, "source": source, "entity_type": label,
        "entity_id": node_id, "change_kind": "updated", "diff": {field: [before, after]}})


class InForceTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        record_override(self.db, "Person", "A1", "set", {"name_ru": "Пётр"},
                        actor="user:roman", note="по письму", auto_value={"name_ru": "Иван"})
        record_override(self.db, "Publication", "W1", "delete", actor="user:roman", note="дубль")
        record_relationship_override(self.db, "Person", "AUTHORED", "Publication", "A1", "W1",
                                     actor="user:guest", note="матчер ошибся")

    def test_every_kind_of_decision_is_listed(self):
        titles = {row["title"] for row in decisions.in_force(self.db)}
        self.assertIn("Person A1", titles)
        self.assertIn("Publication W1", titles)
        self.assertIn("(Person A1)-[:AUTHORED]->(Publication W1)", titles)

    def test_each_decision_says_what_was_decided(self):
        by_title = {row["title"]: row["what"] for row in decisions.in_force(self.db)}
        self.assertEqual(by_title["Person A1"], "поля изменены")
        self.assertEqual(by_title["Publication W1"], "запись удалена")
        self.assertEqual(by_title["(Person A1)-[:AUTHORED]->(Publication W1)"], "связь удалена")

    def test_an_edited_field_shows_what_it_replaced(self):
        (row,) = [r for r in decisions.in_force(self.db) if r["title"] == "Person A1"]
        self.assertEqual(row["pairs"], [("name_ru", "Иван", "Пётр")])

    def test_a_withdrawn_decision_leaves_the_list(self):
        from pauk.graph.overrides import deactivate_override
        deactivate_override(self.db, "Publication", "W1")
        self.assertNotIn("Publication W1", {r["title"] for r in decisions.in_force(self.db)})


class ConflictTest(unittest.TestCase):
    """A conflict is the source moving, not the graph disagreeing."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        record_override(self.db, "Person", "A1", "set", {"name_ru": "Пётр"},
                        actor="user:roman", auto_value={"name_ru": "Иван"})

    def test_a_source_that_changed_its_mind_is_a_conflict(self):
        source_wrote(self.db, "Person", "A1", "name_ru", "Иван", "И. П. Петров")
        (row,) = decisions.conflicts(self.db)
        self.assertEqual(row["field"], "name_ru")
        self.assertEqual(row["ours"], "Пётр")
        self.assertEqual(row["was"], "Иван")
        self.assertEqual(row["now"], "И. П. Петров")

    def test_a_source_repeating_itself_is_not_a_conflict(self):
        # The pipeline rewriting the same value it had before says nothing
        # new; only a different value means it changed its mind.
        source_wrote(self.db, "Person", "A1", "name_ru", "Иван", "Иван")
        self.assertEqual(decisions.conflicts(self.db), [])

    def test_the_panel_own_writes_are_not_the_source(self):
        # Reapplying the override writes the field on every publish. Taking
        # that as the source would make every decision look disputed.
        source_wrote(self.db, "Person", "A1", "name_ru", "Иван", "Пётр",
                     actor="user:roman", source="admin-ui")
        self.assertEqual(decisions.conflicts(self.db), [])

    def test_writes_from_before_the_decision_are_ignored(self):
        # Deliberately a value that differs from auto_value: otherwise the
        # row would be dropped for repeating itself and the test would pass
        # whether or not the time filter works at all.
        source_wrote(self.db, "Person", "A1", "name_ru", "Ivan", "Ivan Petrov",
                     after_hours=-24)
        self.assertEqual(decisions.conflicts(self.db), [])

    def test_the_latest_word_of_the_source_is_the_one_that_counts(self):
        source_wrote(self.db, "Person", "A1", "name_ru", "Иван", "И. Петров", after_hours=1)
        source_wrote(self.db, "Person", "A1", "name_ru", "И. Петров", "И. П. Петров",
                     after_hours=2)
        (row,) = decisions.conflicts(self.db)
        self.assertEqual(row["now"], "И. П. Петров")

    def test_a_deletion_has_no_fields_to_disagree_about(self):
        record_override(self.db, "Publication", "W1", "delete", actor="user:roman")
        source_wrote(self.db, "Publication", "W1", "title", "A", "B")
        self.assertEqual([row["label"] for row in decisions.conflicts(self.db)], [])

    def test_an_untouched_field_is_not_reported(self):
        source_wrote(self.db, "Person", "A1", "orcid", None, "0000-0002")
        self.assertEqual(decisions.conflicts(self.db), [])


class DecisionsPageTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        create_user(self.db, "guest", "hunter2", role="viewer")
        record_override(self.db, "Person", "A1", "set", {"name_ru": "Пётр"},
                        actor="user:roman", note="по письму", auto_value={"name_ru": "Иван"})
        source_wrote(self.db, "Person", "A1", "name_ru", "Иван", "И. П. Петров")
        self.graph = FakePanelGraph()
        self.graph.nodes[("Person", "A1")] = {"id": "A1", "name_ru": "Пётр"}

        app = build(Settings(), self.db)
        from pauk.admin import deps
        app.dependency_overrides[deps.graph_for] = lambda: self.graph
        self.client = TestClient(app, follow_redirects=False)

    def sign_in(self, login="roman"):
        self.client.post("/login", data={"login": login, "password": "hunter2"})
        return self.db[SESSIONS].find_one({"_id": session_key(self.client.cookies[COOKIE])})["csrf"]

    def test_the_page_is_closed_without_a_session(self):
        self.assertEqual(self.client.get("/overrides").status_code, 401)

    def test_the_list_shows_the_decision_and_who_made_it(self):
        self.sign_in()
        body = self.client.get("/overrides").text
        self.assertIn("Person A1", body)
        self.assertIn("user:roman", body)
        self.assertIn("по письму", body)

    def test_the_conflicts_tab_shows_the_disagreement(self):
        self.sign_in()
        body = self.client.get("/overrides", params={"tab": "conflicts"}).text
        self.assertIn("И. П. Петров", body)
        self.assertIn("name_ru", body)

    def test_the_tab_carries_the_number_of_conflicts(self):
        self.sign_in()
        self.assertIn("Расхождения 1", " ".join(self.client.get("/overrides").text.split()))

    def test_undoing_stops_applying_the_decision(self):
        csrf = self.sign_in()
        response = self.client.post("/overrides/undo", data={
            "csrf": csrf, "kind": "node", "label": "Person", "target_id": "A1"})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(active_overrides(self.db), [])

    def test_undoing_a_link_decision_restores_it_on_the_next_publish(self):
        record_relationship_override(self.db, "Person", "AUTHORED", "Publication", "A1", "W1",
                                     actor="user:roman")
        csrf = self.sign_in()
        self.client.post("/overrides/undo", data={
            "csrf": csrf, "kind": "rel", "src_label": "Person", "rel_type": "AUTHORED",
            "tgt_label": "Publication", "src_id": "A1", "target_id": "W1"})
        self.assertNotIn("rel", {row.get("kind") for row in active_overrides(self.db)})

    def test_a_viewer_sees_the_list_but_no_undo(self):
        self.sign_in(login="guest")
        body = self.client.get("/overrides").text
        self.assertIn("Person A1", body)
        self.assertNotIn("/overrides/undo", body)

    def test_a_viewer_is_refused_at_the_route_too(self):
        csrf = self.sign_in(login="guest")
        response = self.client.post("/overrides/undo", data={
            "csrf": csrf, "kind": "node", "label": "Person", "target_id": "A1"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(len(active_overrides(self.db)), 1)

    def test_undoing_without_the_csrf_token_is_refused(self):
        self.sign_in()
        response = self.client.post("/overrides/undo", data={
            "kind": "node", "label": "Person", "target_id": "A1"})
        self.assertEqual(response.status_code, 403)

    def test_undoing_something_that_is_not_there_is_404(self):
        csrf = self.sign_in()
        response = self.client.post("/overrides/undo", data={
            "csrf": csrf, "kind": "node", "label": "Person", "target_id": "nope"})
        self.assertEqual(response.status_code, 404)

    def test_an_empty_list_says_the_graph_is_all_pipeline(self):
        self.db["graph_overrides"].delete_many({})
        self.sign_in()
        self.assertIn("Ручных правок нет", self.client.get("/overrides").text)

    def test_the_header_carries_the_section(self):
        self.sign_in()
        header = self.client.get("/").text.split("<header>")[1].split("</header>")[0]
        self.assertIn('href="/overrides"', header)


if __name__ == "__main__":
    unittest.main()


class UndoRestoresTest(unittest.TestCase):
    """Undoing a deletion has to put the record back, not only lift the ban."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        self.graph = FakePanelGraph()
        self.graph.nodes[("Person", "A1")] = {"id": "A1"}
        self.graph.nodes[("Publication", "W1")] = {"id": "W1"}

        record_override(self.db, "Department", "D1", "delete", actor="user:roman")
        self.db[feed.COLLECTION].insert_one({
            "timestamp": "2026-08-22T10:00:00", "actor": "user:roman", "source": "admin-ui",
            "entity_type": "Department", "entity_id": "D1", "change_kind": "deleted",
            "diff": {"id": ["D1", None], "name_ru": ["Кафедра", None]}})
        record_relationship_override(self.db, "Person", "AUTHORED", "Publication",
                                     "A1", "W1", actor="user:roman")

        app = build(Settings(), self.db)
        from pauk.admin import deps
        app.dependency_overrides[deps.graph_for] = lambda: self.graph
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})
        self.csrf = self.db[SESSIONS].find_one({"_id": session_key(self.client.cookies[COOKIE])})["csrf"]

    def test_undoing_a_deleted_node_brings_it_back_with_its_fields(self):
        # Lifting the ban alone leaves the graph unchanged: the record would
        # reappear only at the next publish, and the button would look broken.
        response = self.client.post("/overrides/undo", data={
            "csrf": self.csrf, "kind": "node", "op": "delete",
            "label": "Department", "target_id": "D1"})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.graph.nodes[("Department", "D1")]["name_ru"], "Кафедра")

    def test_undoing_an_unlinked_relationship_links_it_again(self):
        response = self.client.post("/overrides/undo", data={
            "csrf": self.csrf, "kind": "rel", "op": "delete", "src_label": "Person",
            "rel_type": "AUTHORED", "tgt_label": "Publication",
            "src_id": "A1", "target_id": "W1"})
        self.assertEqual(response.status_code, 303)
        self.assertIn(("Person", "AUTHORED", "Publication", "A1", "W1"),
                      self.graph.relationships)

    def test_the_page_says_what_came_back(self):
        response = self.client.post("/overrides/undo", data={
            "csrf": self.csrf, "kind": "node", "op": "delete",
            "label": "Department", "target_id": "D1"})
        self.assertIn("undone=node", response.headers["location"])

    def test_undoing_a_field_edit_puts_the_source_value_back(self):
        record_override(self.db, "Person", "A1", "set", {"name_ru": "Пётр"},
                        actor="user:roman", auto_value={"name_ru": "Иван"})
        response = self.client.post("/overrides/undo", data={
            "csrf": self.csrf, "kind": "node", "op": "set",
            "label": "Person", "target_id": "A1"})
        self.assertIn("undone=field", response.headers["location"])
        self.assertEqual(self.graph.nodes[("Person", "A1")]["name_ru"], "Иван")

    def test_a_deletion_the_feed_cannot_describe_says_so_instead(self):
        record_override(self.db, "Person", "A9", "delete", actor="user:roman")
        response = self.client.post("/overrides/undo", data={
            "csrf": self.csrf, "kind": "node", "op": "delete",
            "label": "Person", "target_id": "A9"})
        self.assertIn("undone=1", response.headers["location"])
        self.assertNotIn(("Person", "A9"), self.graph.nodes)


class SnapshotTest(unittest.TestCase):
    """A decision carries what it removed, so restoring needs no feed."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        self.graph = FakePanelGraph()
        self.graph.add("Department", "D1", name_ru="Кафедра", kind="chair")

        app = build(Settings(), self.db)
        from pauk.admin import deps
        app.dependency_overrides[deps.graph_for] = lambda: self.graph
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})
        self.csrf = self.db[SESSIONS].find_one({"_id": session_key(self.client.cookies[COOKIE])})["csrf"]

    def delete_it(self):
        return self.client.post("/nodes/Department/delete/D1", data={"csrf": self.csrf})

    def test_deleting_stores_the_fields_on_the_decision(self):
        self.delete_it()
        (row,) = active_overrides(self.db)
        self.assertEqual(row["snapshot"]["name_ru"], "Кафедра")
        self.assertEqual(row["snapshot"]["kind"], "chair")

    def test_restoring_works_with_an_empty_feed(self):
        # The feed records history, not state, and summarises a bulk
        # operation without listing fields - restoring must not depend on
        # finding a per-field entry there.
        self.delete_it()
        self.db[feed.COLLECTION].delete_many({})
        self.assertEqual(decisions.deleted_fields(self.db, "Department", "D1")["name_ru"],
                         "Кафедра")

    def test_the_feed_still_answers_for_records_deleted_before_snapshots(self):
        source_wrote(self.db, "Person", "A9", "name_ru", "Иван", None)
        self.db[feed.COLLECTION].update_one(
            {"entity_id": "A9"}, {"$set": {"change_kind": "deleted"}})
        self.assertEqual(decisions.deleted_fields(self.db, "Person", "A9"),
                         {"name_ru": "Иван"})

    def test_reserved_fields_are_not_kept_in_the_snapshot(self):
        # updated_at belongs to the graph, not to the record's content.
        self.delete_it()
        (row,) = active_overrides(self.db)
        self.assertNotIn("updated_at", row["snapshot"])


class SourceValueTest(unittest.TestCase):
    """Reapplying records the value it covers up - the source's own word."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        self.graph = FakePanelGraph()
        self.graph.add("Person", "A1", name_ru="Иван")
        record_override(self.db, "Person", "A1", "set", {"name_ru": "Пётр"},
                        actor="user:roman", auto_value={"name_ru": "Иван"})

    def test_applying_stores_what_the_pipeline_had(self):
        from pauk.graph.overrides import apply_overrides
        self.graph.nodes[("Person", "A1")]["name_ru"] = "И. П. Петров"   # the source's word
        apply_overrides(self.graph, self.db)
        (row,) = active_overrides(self.db)
        self.assertEqual(row["source_value"]["name_ru"], "И. П. Петров")

    def test_the_conflict_is_seen_without_reading_the_feed(self):
        from pauk.graph.overrides import apply_overrides
        self.graph.nodes[("Person", "A1")]["name_ru"] = "И. П. Петров"
        apply_overrides(self.graph, self.db)
        self.db[feed.COLLECTION].delete_many({})
        (conflict,) = decisions.conflicts(self.db)
        self.assertEqual(conflict["was"], "Иван")
        self.assertEqual(conflict["now"], "И. П. Петров")

    def test_a_source_that_agrees_is_not_a_conflict(self):
        from pauk.graph.overrides import apply_overrides
        self.graph.nodes[("Person", "A1")]["name_ru"] = "Иван"    # unchanged
        apply_overrides(self.graph, self.db)
        self.assertEqual(decisions.conflicts(self.db), [])


class PagingTest(unittest.TestCase):
    """The list of decisions grows with every edit nobody withdraws."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        for n in range(decisions.PAGE + 20):
            record_override(self.db, "Person", f"A{n:03}", "delete", actor="user:roman")
        self.client = TestClient(build(Settings(neo4j_password=""), self.db),
                                 follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})

    def test_a_page_is_bounded(self):
        self.assertEqual(len(decisions.in_force(self.db)), decisions.PAGE)

    def test_pages_neither_repeat_nor_skip(self):
        first = [row["target_id"] for row in decisions.in_force(self.db)]
        second = [row["target_id"] for row in decisions.in_force(self.db, skip=decisions.PAGE)]
        self.assertEqual(len(first) + len(second), decisions.count_in_force(self.db))
        self.assertFalse(set(first) & set(second))

    def test_the_page_offers_a_way_onward(self):
        body = self.client.get("/overrides").text
        self.assertIn("page=2", body)
        self.assertIn("страница 1 из 2", " ".join(body.split()))

    def test_the_second_page_shows_the_rest(self):
        body = self.client.get("/overrides", params={"page": 2}).text
        self.assertIn("страница 2 из 2", " ".join(body.split()))
        # The link is checked, not the label: button text gets rewritten.
        self.assertIn("/overrides?tab=list&page=1", body)

    def test_a_page_out_of_range_does_not_break(self):
        self.assertEqual(self.client.get("/overrides", params={"page": 99}).status_code, 200)
        self.assertEqual(self.client.get("/overrides", params={"page": 0}).status_code, 200)

    def test_conflicts_are_paged_too(self):
        # They are computed rather than stored, so paging happens after the
        # comparisons - but the page still has to be bounded.
        for n in range(decisions.PAGE + 5):
            record_override(self.db, "Person", f"B{n:03}", "set", {"name_ru": "Пётр"},
                            actor="user:roman", auto_value={"name_ru": "Иван"})
            self.db["graph_overrides"].update_one(
                {"_id": f"node:Person:B{n:03}"},
                {"$set": {"source_value": {"name_ru": "И. П. Петров"}}})
        self.assertEqual(len(decisions.conflicts(self.db)), decisions.PAGE)
        self.assertEqual(decisions.count_conflicts(self.db), decisions.PAGE + 5)


class UndoRestoresFieldTest(unittest.TestCase):
    """Withdrawing an edit has to put the field back, not just stop applying it."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        self.graph = FakePanelGraph()
        self.graph.add("Person", "A1", name_ru="Пётр Иванов")
        record_override(self.db, "Person", "A1", "set", {"name_ru": "Пётр Иванов"},
                        actor="user:roman", auto_value={"name_ru": "Иван Петров"})

        app = build(Settings(), self.db)
        from pauk.admin import deps
        app.dependency_overrides[deps.graph_for] = lambda: self.graph
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})
        self.csrf = self.db[SESSIONS].find_one({"_id": session_key(self.client.cookies[COOKIE])})["csrf"]

    def undo(self):
        return self.client.post("/overrides/undo", data={
            "csrf": self.csrf, "kind": "node", "op": "set",
            "label": "Person", "target_id": "A1"})

    def test_the_field_goes_back_at_once(self):
        # Waiting for a publish is not enough: apply_overrides applies what
        # is in force, and a withdrawn decision instructs nothing. The hand
        # value would sit in the graph until a run happened to touch that
        # field - and for a record the pipeline no longer covers, forever.
        self.undo()
        self.assertEqual(self.graph.nodes[("Person", "A1")]["name_ru"], "Иван Петров")

    def test_the_page_says_the_field_came_back(self):
        self.assertIn("undone=field", self.undo().headers["location"])

    def test_the_latest_word_of_the_source_wins_over_the_first(self):
        # source_value is written when a publish is covered up, so it is
        # fresher than auto_value from the original edit.
        self.db["graph_overrides"].update_one(
            {"_id": "node:Person:A1"}, {"$set": {"source_value": {"name_ru": "И. П. Петров"}}})
        self.undo()
        self.assertEqual(self.graph.nodes[("Person", "A1")]["name_ru"], "И. П. Петров")

    def test_a_decision_without_a_recorded_source_leaves_the_field_alone(self):
        self.db["graph_overrides"].update_one(
            {"_id": "node:Person:A1"}, {"$unset": {"auto_value": "", "source_value": ""}})
        response = self.undo()
        self.assertIn("undone=1", response.headers["location"])
        self.assertEqual(self.graph.nodes[("Person", "A1")]["name_ru"], "Пётр Иванов")


class PartiallyRewrittenTest(unittest.TestCase):
    """One decision, one field the pipeline fills and one it does not.

    E.g. a fixed name plus an ORCID that OpenAlex never had. Publishing rewrites the first field and
    leaves the second alone, so the graph holds the source's value for one and this override's own value
    for the other.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        self.graph = FakePanelGraph()
        self.graph.add("Person", "A1", name_en="SRC-A", name_ru="SRC-B")
        self.graph.nodes[("Person", "A1")].update({"name_en": "MAN-A", "name_ru": "MAN-B"})
        record_override(self.db, "Person", "A1", "set",
                        {"name_en": "MAN-A", "name_ru": "MAN-B"}, actor="user:roman",
                        auto_value={"name_en": "SRC-A", "name_ru": "SRC-B"})
        # the publish rewrote only one field
        self.graph.nodes[("Person", "A1")]["name_en"] = "SRC-A2"
        from pauk.graph.overrides import apply_overrides
        apply_overrides(self.graph, self.db)
        self.row = self.db["graph_overrides"].find_one({"_id": "node:Person:A1"})

    def test_only_what_the_source_rewrote_is_recorded_as_its_word(self):
        # The untouched field still holds this override's own value, and
        # storing that as the source's word would be a lie about who said
        # it.
        self.assertEqual(self.row["source_value"], {"name_en": "SRC-A2"})

    def test_no_phantom_conflict_on_the_untouched_field(self):
        self.assertEqual([row["field"] for row in decisions.conflicts(self.db)], ["name_en"])

    def test_undoing_restores_the_pre_edit_value_of_the_untouched_field(self):
        # The failure this guards against is quiet: source_value wins over
        # auto_value, so a field wrongly recorded there would be "restored"
        # to the very value the undo was meant to remove.
        back = decisions.source_of_truth(self.db, "Person", "A1")
        self.assertEqual(back["name_ru"], "SRC-B")
        self.assertEqual(back["name_en"], "SRC-A2")


class UndoingADeletionKeepsTheEditTest(unittest.TestCase):
    """Correcting a field, deleting the record, then taking the deletion back.

    One document holds both decisions. Switching it off whole would bring the record back with the
    corrected value but drop the correction, so the next publish would overwrite it.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        self.graph = FakePanelGraph()
        self.graph.add("Person", "A1", name_ru="Иванов И.", name_en="I. Ivanov")
        app = build(Settings(), self.db)
        app.dependency_overrides[deps.graph_for] = lambda: self.graph
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})
        self.csrf = self.db[SESSIONS].find_one({"_id": session_key(self.client.cookies[COOKIE])})["csrf"]
        self.client.post("/nodes/Person/A1", data={
            "csrf": self.csrf, "name_ru": "Иванов Иван Петрович", "name_en": "I. Ivanov",
            "seen_at": self.graph.nodes[("Person", "A1")]["updated_at"]})
        self.client.post("/nodes/Person/delete/A1", data={"csrf": self.csrf})

    def take_it_back(self, how):
        if how == "undo":
            return self.client.post("/overrides/undo", data={
                "csrf": self.csrf, "kind": "node", "op": "delete",
                "label": "Person", "target_id": "A1"})
        return self.client.post("/nodes/Person/restore/A1", data={"csrf": self.csrf})

    def publish(self):
        load_prepared_rows(
            self.graph,
            {"persons.jsonl": [{"id": "A1", "is_itmo": True, "name_ru": "Иванов И."}]},
            tombstoned_relationships(self.db), tombstoned_ids(self.db, "LinkCandidate"))
        apply_overrides(self.graph, self.db)

    def test_undo_brings_the_record_back_at_once(self):
        self.take_it_back("undo")
        self.assertIn(("Person", "A1"), self.graph.nodes)

    def test_restore_brings_the_record_back_at_once(self):
        self.take_it_back("restore")
        self.assertIn(("Person", "A1"), self.graph.nodes)

    def test_the_edit_outlives_the_next_publish_after_undo(self):
        self.take_it_back("undo")
        self.publish()
        self.assertEqual(self.graph.nodes[("Person", "A1")]["name_ru"], "Иванов Иван Петрович")

    def test_the_edit_outlives_the_next_publish_after_restore(self):
        self.take_it_back("restore")
        self.publish()
        self.assertEqual(self.graph.nodes[("Person", "A1")]["name_ru"], "Иванов Иван Петрович")

    def test_the_decision_still_reads_as_an_edit(self):
        self.take_it_back("undo")
        (row,) = active_overrides(self.db)
        self.assertEqual(row["op"], "set")

    def test_the_record_is_no_longer_tombstoned(self):
        self.take_it_back("undo")
        self.assertEqual(tombstoned_ids(self.db, "Person"), set())


class PublicationFoldGraph(FakePanelGraph):
    def node_snapshots(self, labels: str | list[str], ids: list[str]) -> dict[str, dict]:
        label_set = {labels} if isinstance(labels, str) else set(labels)
        return {node_id: dict(props) for (label, node_id), props in self.nodes.items()
                if label in label_set and node_id in ids}

    def merge_publication_nodes_batch(self, merges: list[tuple[str, str]]) -> int:
        removed = 0
        for alias, survivor in flatten_merges(merges, label="Publication"):
            key = ("Publication", alias)
            duplicate = self.nodes.get(key)
            canonical = self.nodes.get(("Publication", survivor))
            if duplicate is not None and canonical is not None:
                canonical.update(_merge_duplicate_properties("Publication", canonical, duplicate))
                del self.nodes[key]
                removed += 1
        return removed


class AdditiveDecisionDisplayAndUndoTest(unittest.TestCase):
    def setUp(self) -> None:
        self.db = mongomock.MongoClient()["pauk_additive_ui_test"]
        create_user(self.db, "roman", "hunter2", role="editor")
        self.graph = PublicationFoldGraph()
        self.graph.add(
            "Publication",
            "W1",
            title="Paper One",
            pdf_urls=[
                "https://example.org/pipeline1.pdf",
                "https://arxiv.org/pdf/2501.00001.pdf",
                "https://example.org/pipeline2.pdf",
            ],
        )
        record_override(
            self.db,
            "Publication",
            "W1",
            "set",
            actor="user:roman",
            note="предложение sug_1",
            append_fields={"pdf_urls": ["https://arxiv.org/pdf/2501.00001.pdf"]},
        )
        app = build(Settings(), self.db)
        app.dependency_overrides[deps.graph_for] = lambda: self.graph
        self.client = TestClient(app, follow_redirects=False)
        self.addCleanup(self.client.close)
        self.client.post("/login", data={"login": "roman", "password": "hunter2"})
        self.csrf = self.db[SESSIONS].find_one({"_id": session_key(self.client.cookies[COOKIE])})["csrf"]

    def test_additive_override_renders_and_undo_strips_only_added_url(self) -> None:
        rows = decisions.in_force(self.db)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["pairs"], [("pdf_urls (+)", None, ["https://arxiv.org/pdf/2501.00001.pdf"])])
        self.assertEqual(decisions.conflicts(self.db), [])

        resp = self.client.post(
            "/overrides/undo",
            data={
                "csrf": self.csrf,
                "kind": "node",
                "op": "set",
                "label": "Publication",
                "target_id": "W1",
            },
        )
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(
            self.graph.nodes[("Publication", "W1")]["pdf_urls"],
            ["https://example.org/pipeline1.pdf", "https://example.org/pipeline2.pdf"],
        )
        self.assertEqual(active_overrides(self.db), [])

    def test_undo_when_fields_and_append_fields_coexist_restores_both(self) -> None:
        record_override(
            self.db,
            "Publication",
            "W1",
            "set",
            {"title": "Manual Title"},
            actor="user:roman",
            auto_value={"title": "Original Title"},
        )
        self.graph.nodes[("Publication", "W1")]["title"] = "Manual Title"
        resp = self.client.post(
            "/overrides/undo",
            data={
                "csrf": self.csrf,
                "kind": "node",
                "op": "set",
                "label": "Publication",
                "target_id": "W1",
            },
        )
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(self.graph.nodes[("Publication", "W1")]["title"], "Original Title")
        self.assertEqual(
            self.graph.nodes[("Publication", "W1")]["pdf_urls"],
            ["https://example.org/pipeline1.pdf", "https://example.org/pipeline2.pdf"],
        )

    def test_undo_preserves_approved_url_later_discovered_by_publish(self) -> None:
        self.db["graph_overrides"].delete_many({})
        already = "https://example.org/already.pdf"
        pipeline_new = "https://example.org/found-after-approval.pdf"
        self.graph.nodes[("Publication", "W1")]["pdf_urls"] = [already]

        record_override(
            self.db,
            "Publication",
            "W1",
            "set",
            actor="user:roman",
            note="предложение sug_already",
            auto_value={"pdf_urls": []},
            append_fields={"pdf_urls": [already]},
        )
        self.publish_pdfs([already, pipeline_new])

        resp = self.client.post(
            "/overrides/undo",
            data={
                "csrf": self.csrf,
                "kind": "node",
                "op": "set",
                "label": "Publication",
                "target_id": "W1",
            },
        )
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(self.graph.nodes[("Publication", "W1")]["pdf_urls"], [already, pipeline_new])
        self.assertEqual(active_overrides(self.db), [])

    def test_undo_strips_manual_url_but_preserves_newly_discovered_pipeline_url(self) -> None:
        self.db["graph_overrides"].delete_many({})
        old_url = "https://example.org/old.pdf"
        manual_url = "https://arxiv.org/pdf/2501.99999.pdf"
        discovered_url = "https://example.org/later.pdf"
        self.graph.nodes[("Publication", "W1")]["pdf_urls"] = [old_url, manual_url]

        record_override(
            self.db,
            "Publication",
            "W1",
            "set",
            actor="user:roman",
            note="предложение sug_new",
            auto_value={"pdf_urls": [old_url]},
            append_fields={"pdf_urls": [manual_url]},
        )
        self.publish_pdfs([discovered_url])
        replay = self.db[feed.COLLECTION].find_one({"source": "publish:test", "entity_id": "W1"})
        self.assertEqual(replay["diff"]["pdf_urls"], [[discovered_url], [discovered_url, manual_url]])
        self.assertEqual(
            self.graph.nodes[("Publication", "W1")]["pdf_urls"],
            [discovered_url, manual_url],
        )

        resp = self.client.post(
            "/overrides/undo",
            data={
                "csrf": self.csrf,
                "kind": "node",
                "op": "set",
                "label": "Publication",
                "target_id": "W1",
            },
        )
        self.assertEqual(resp.status_code, 303)
        self.assertEqual(self.graph.nodes[("Publication", "W1")]["pdf_urls"], [discovered_url])

    def publish_pdfs(self, pdf_urls: list[str]) -> None:
        self.publish_rows([{"id": "W1", "pdf_urls": pdf_urls}])

    def publish_rows(self, rows: list[dict], *, group: str = "test") -> None:
        PreparedStore(self.db, group).write_rows("publications", rows)
        audited = AuditedNeo4jClient(self.graph, MongoAuditSink(self.db), diff_threshold=1)
        with (patch("pauk.graph.load.audited_client", return_value=audited),
              patch("pauk.graph.load.create_constraints"),
              patch.object(audited, "_fetch_node_props", self.graph.node_snapshots)):
            load_jsonl_group(Settings(), self.db, group)

    def approve_pdf(self, publication_id: str, url: str) -> dict:
        suggestion_id = link_suggestions.submit(
            self.db, publication_id=publication_id, proposed_relation=link_suggestions.FULL_TEXT,
            evidence_url=url, rationale="The article has another open-access PDF.",
        )["suggestion_id"]
        response = self.client.post(f"/suggestions/{suggestion_id}/approve", data={"csrf": self.csrf})
        self.assertIn("done=approved", response.headers["location"])
        return link_suggestions.get(self.db, suggestion_id)["applied_effect"]

    def test_publishing_survivor_reapplies_reviewed_pdf_and_undo_uses_old_decision_id(self) -> None:
        old_pdf = "https://example.org/reviewed-before-fold.pdf"
        new_pdf = "https://example.org/reviewed-after-fold.pdf"
        native_pdf = "https://example.org/native.pdf"
        self.graph.add("Publication", "W2", title="Old paper")
        self.assertEqual(self.approve_pdf("W2", old_pdf)["publication_id"], "W2")
        self.publish_rows([{"id": "W3", "title": "Survivor", "merged_ids": ["W2"], "pdf_urls": [native_pdf]}])
        self.assertNotIn(("Publication", "W2"), self.graph.nodes)
        self.assertEqual(self.approve_pdf("W2", new_pdf)["publication_id"], "W3")

        self.publish_rows([{"id": "W3", "title": "Survivor", "pdf_urls": [native_pdf]}])
        canonical = self.graph.nodes[("Publication", "W3")]
        self.assertCountEqual(canonical["pdf_urls"], [native_pdf, old_pdf, new_pdf])

        response = self.client.post("/overrides/undo", data={
            "csrf": self.csrf, "kind": "node", "op": "set", "label": "Publication", "target_id": "W2",
        })
        self.assertEqual(response.status_code, 303)
        self.assertEqual(canonical["pdf_urls"], [native_pdf, new_pdf])
        self.publish_rows([{"id": "W3", "title": "Survivor", "pdf_urls": [native_pdf]}])
        self.assertEqual(canonical["pdf_urls"], [native_pdf, new_pdf])

    def test_undo_keeps_pdf_while_alias_and_survivor_have_active_approvals(self) -> None:
        reviewed = "https://example.org/reviewed.pdf"
        native = "https://example.org/native.pdf"
        self.graph.add("Publication", "W2", title="Old paper")
        self.approve_pdf("W2", reviewed)
        self.publish_rows([{"id": "W3", "merged_ids": ["W2"], "pdf_urls": [native]}])
        self.assertEqual(self.approve_pdf("W3", reviewed)["action"], "full_text_already_present")

        form = {"csrf": self.csrf, "kind": "node", "op": "set", "label": "Publication"}
        with patch.object(self.graph, "update_node_properties", wraps=self.graph.update_node_properties) as write:
            self.assertEqual(self.client.post("/overrides/undo", data={**form, "target_id": "W2"}).status_code, 303)
            write.assert_not_called()
        canonical = self.graph.nodes[("Publication", "W3")]
        self.assertEqual(canonical["pdf_urls"], [native, reviewed])

        self.assertEqual(self.client.post("/overrides/undo", data={**form, "target_id": "W3"}).status_code, 303)
        self.assertEqual(canonical["pdf_urls"], [native])

    def test_undo_for_folded_id_keeps_pdf_published_by_survivor(self) -> None:
        reviewed = "https://example.org/reviewed.pdf"
        self.graph.add("Publication", "W2", title="Old paper")
        self.approve_pdf("W2", reviewed)
        self.publish_rows([{"id": "W3", "merged_ids": ["W2"], "pdf_urls": []}])
        self.publish_rows([{"id": "W3", "pdf_urls": [reviewed]}])

        response = self.client.post("/overrides/undo", data={
            "csrf": self.csrf, "kind": "node", "op": "set", "label": "Publication", "target_id": "W2",
        })
        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.graph.nodes[("Publication", "W3")]["pdf_urls"], [reviewed])

    def test_publishing_survivor_and_undo_preserve_independent_prepared_pdf_sources(self) -> None:
        reviewed = "https://example.org/both-reviewed-and-native.pdf"
        manual_only = "https://example.org/manual.pdf"
        other_native = "https://example.org/other-native.pdf"
        self.db["graph_overrides"].delete_many({})
        self.graph.add("Publication", "W2", title="Old paper")
        self.approve_pdf("W2", reviewed)
        self.approve_pdf("W2", manual_only)
        self.graph.merge_publication_nodes_batch([("W2", "W1")])
        canonical = self.graph.nodes[("Publication", "W1")]
        canonical["merged_ids"] = ["W2"]

        self.publish_rows([{"id": "W2", "pdf_urls": [reviewed, other_native]}], group="old")
        self.publish_rows([{"id": "W1", "pdf_urls": []}], group="survivor")
        decision = next(row for row in active_overrides(self.db) if row["target_id"] == "W2")
        self.assertEqual(decision["source_value"]["pdf_urls"], [reviewed, other_native])
        self.assertIn(other_native, canonical["pdf_urls"])

        response = self.client.post("/overrides/undo", data={
            "csrf": self.csrf, "kind": "node", "op": "set", "label": "Publication", "target_id": "W2",
        })
        self.assertEqual(response.status_code, 303)
        self.assertEqual(canonical["pdf_urls"], [reviewed, other_native])

    def test_explicit_empty_version_pdf_list_retires_its_source_provenance(self) -> None:
        reviewed = "https://example.org/review.pdf"
        self.db["graph_overrides"].delete_many({})
        self.graph.add("Publication", "W2", title="Old paper")
        self.approve_pdf("W2", reviewed)
        self.graph.nodes[("Publication", "W1")]["merged_ids"] = ["W2"]
        self.publish_rows([{"id": "W2", "pdf_urls": [reviewed]}], group="old")
        self.publish_rows([{"id": "W2", "pdf_urls": []}], group="old")
        PreparedStore(self.db, "unrelated").write_rows("publications", [{"id": "W9", "pdf_urls": [reviewed]}])
        self.publish_rows([{"id": "W1", "pdf_urls": []}], group="survivor")

        decision, = active_overrides(self.db)
        self.assertEqual(decision["source_value"]["pdf_urls"], [])
        response = self.client.post("/overrides/undo", data={
            "csrf": self.csrf, "kind": "node", "op": "set", "label": "Publication", "target_id": "W2",
        })
        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.graph.nodes[("Publication", "W1")]["pdf_urls"], [])

    def test_undo_preserves_source_discovery_published_under_a_folded_id(self) -> None:
        manual = "https://arxiv.org/pdf/2501.00001.pdf"
        later = "https://example.org/found-on-old-id.pdf"
        unconfirmed = "https://example.org/manual-only.pdf"
        canonical = self.graph.nodes[("Publication", "W1")]
        canonical["merged_ids"] = ["W2", "W3"]
        record_override(self.db, "Publication", "W1", "set", actor="user:roman",
                        append_fields={"pdf_urls": [unconfirmed]})

        self.publish_rows([{"id": "W2", "pdf_urls": [manual, later]}])
        self.assertNotIn(("Publication", "W2"), self.graph.nodes)
        self.publish_rows([{"id": "W3", "pdf_urls": []}])

        self.assertEqual(active_overrides(self.db)[0]["source_value"]["pdf_urls"], [manual, later])
        response = self.client.post("/overrides/undo", data={
            "csrf": self.csrf, "kind": "node", "op": "set", "label": "Publication", "target_id": "W1",
        })
        self.assertEqual(response.status_code, 303)
        self.assertIn(manual, canonical["pdf_urls"])
        self.assertIn(later, canonical["pdf_urls"])
        self.assertNotIn(unconfirmed, canonical["pdf_urls"])
        self.assertEqual(active_overrides(self.db), [])

    def test_explicit_survivor_list_replaces_old_provenance_before_union(self) -> None:
        manual = "https://arxiv.org/pdf/2501.00001.pdf"
        other = "https://example.org/source.pdf"
        canonical = self.graph.nodes[("Publication", "W1")]
        canonical["merged_ids"] = ["W2", "W3"]
        self.publish_pdfs([manual])
        self.publish_rows([
            {"id": "W1", "pdf_urls": []},
            {"id": "W2", "pdf_urls": [other]},
            {"id": "W3", "pdf_urls": [other]},
        ])

        self.assertEqual(active_overrides(self.db)[0]["source_value"]["pdf_urls"], [other])
        response = self.client.post("/overrides/undo", data={
            "csrf": self.csrf, "kind": "node", "op": "set", "label": "Publication", "target_id": "W1",
        })
        self.assertEqual(response.status_code, 303)
        self.assertEqual(canonical["pdf_urls"], [other])
