import unittest
from itertools import permutations
from unittest.mock import patch

import mongomock
from pymongo.errors import AutoReconnect

from pauk.graph import overrides
from pauk.graph.jsonl_loader import load_prepared_rows
from pauk.graph.load import _drop_tombstoned
from pauk.graph.mutations import MutationError, UnknownEntity
from pauk.graph.overrides import (
    COLLECTION,
    CREATE,
    DELETE,
    LINK,
    SET,
    DecisionWriteConflict,
    active_overrides,
    apply_overrides,
    claimed_relationships,
    deactivate_override,
    deactivate_relationship_override,
    record_override,
    record_relationship_override,
    tombstoned_ids,
    tombstoned_relationships,
)
from tests.unit.test_mutations import FakeGraph


class RecordTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]

    def test_replacing_a_relationship_claim_retires_its_suggestion_ids(self) -> None:
        key = (self.db, "Repository", "IMPLEMENTS", "Publication", "repo", "paper")
        record_relationship_override(*key, op=LINK, applied_suggestion_id="first")
        repeated = record_relationship_override(*key, op=LINK, applied_suggestion_id="second")
        self.assertEqual(repeated["applied_suggestion_ids"], ["first", "second"])
        deleted = record_relationship_override(*key, op=DELETE)
        self.assertNotIn("applied_suggestion_ids", deleted)
    def test_code_urls_are_normalized_before_recording_a_decision(self):
        record_override(self.db, "Publication", "W1", SET, {"code_url": "https://github.com/a/b"})
        self.assertEqual(self.db[COLLECTION].find_one()["fields"]["code_url"],
                         '["https://github.com/a/b"]')

    def test_reapplying_a_legacy_plain_code_url_is_idempotent(self):
        self.db[COLLECTION].insert_one({
            "_id": "node:Publication:W1", "label": "Publication", "target_id": "W1",
            "op": SET, "active": True, "fields": {"code_url": "https://github.com/a/b"}})
        graph = FakeGraph()
        graph.add("Publication", "W1", code_url=None)
        apply_overrides(graph, self.db)
        self.assertEqual(graph.nodes["Publication", "W1"]["code_url"], '["https://github.com/a/b"]')
        graph.calls.clear()
        result = apply_overrides(graph, self.db)
        self.assertEqual(result["overrides_unchanged"], 1)
        self.assertEqual(graph.calls, [])

    def test_json_formatting_does_not_rewrite_the_graph_or_claim_a_source_change(self):
        funding = '[\n  {"grant_id":"42", "funder":"Фонд"}\n]'
        graph = FakeGraph()
        graph.add("Publication", "W1", funding=funding)
        record_override(self.db, "Publication", "W1", SET,
                        {"funding": [{"funder": "Фонд", "grant_id": "42"}]})
        result = apply_overrides(graph, self.db)
        self.assertEqual(result["overrides_unchanged"], 1)
        self.assertEqual(graph.calls, [])
        self.assertNotIn("funding", self.db[COLLECTION].find_one().get("source_value", {}))

    def test_reapplying_another_field_preserves_equivalent_json_text(self):
        funding = '[\n  {"grant_id":"42", "funder":"Фонд"}\n]'
        graph = FakeGraph()
        graph.add("Publication", "W1", funding=funding, title="Old")
        record_override(self.db, "Publication", "W1", SET, {
            "funding": [{"funder": "Фонд", "grant_id": "42"}], "title": "New"})
        result = apply_overrides(graph, self.db)
        self.assertEqual(result["overrides_applied"], 1)
        self.assertEqual(graph.nodes["Publication", "W1"]["funding"], funding)
        self.assertEqual(graph.nodes["Publication", "W1"]["title"], "New")
        self.assertEqual(self.db[COLLECTION].find_one()["source_value"], {"title": "Old"})

    def test_non_json_object_values_are_rejected_before_recording_a_decision(self):
        with self.assertRaises(MutationError):
            record_override(self.db, "Publication", "W1", SET, {"funding": [{"funder": {1, 2}}]})
        self.assertEqual(self.db[COLLECTION].count_documents({}), 0)

    def test_json_maps_use_the_graph_text_format_in_saved_decisions(self):
        graph = FakeGraph()
        graph.add("Person", "A1", counts_by_year='{\n "2024": 10\n}')
        record_override(self.db, "Person", "A1", SET, {"counts_by_year": {"2024": 10}})
        self.assertEqual(self.db[COLLECTION].find_one()["fields"]["counts_by_year"], '{"2024": 10}')
        self.assertEqual(apply_overrides(graph, self.db)["overrides_unchanged"], 1)
        self.assertEqual(graph.calls, [])

    def test_only_active_manual_links_are_claimed(self):
        record_relationship_override(self.db, "Publication", "MENTIONS_LINK", "Repository",
                                     "W1", "https://github.com/org/repo", op="link")
        record_relationship_override(self.db, "Publication", "MENTIONS_LINK", "LinkCandidate",
                                     "W1", "https://github.com/org/gone", op="delete")
        self.assertEqual(claimed_relationships(self.db), {
            ("Publication", "MENTIONS_LINK", "Repository", "W1", "https://github.com/org/repo"),
        })
        deactivate_relationship_override(self.db, "Publication", "MENTIONS_LINK", "Repository",
                                         "W1", "https://github.com/org/repo")
        self.assertEqual(claimed_relationships(self.db), set())

    def test_an_edit_is_stored_under_a_key_of_its_own(self):
        stored = record_override(self.db, "Person", "A1", "set",
                                 {"name_ru": "Иванов И. И."}, actor="user:petrov")
        self.assertEqual(stored["_id"], "node:Person:A1")
        self.assertEqual(stored["fields"], {"name_ru": "Иванов И. И."})
        self.assertTrue(stored["active"])

    def test_editing_the_same_node_twice_keeps_both_fields(self):
        # Two people, two days, two different fields of one person: a
        # replace would silently drop the earlier edit.
        record_override(self.db, "Person", "A1", "set", {"name_ru": "Иванов И. И."})
        record_override(self.db, "Person", "A1", "set", {"email": "ivanov@itmo.ru"})
        (stored,) = active_overrides(self.db)
        self.assertEqual(stored["fields"],
                         {"name_ru": "Иванов И. И.", "email": "ivanov@itmo.ru"})

    def test_the_same_field_edited_again_takes_the_newer_value(self):
        record_override(self.db, "Person", "A1", "set", {"name_ru": "первый"})
        record_override(self.db, "Person", "A1", "set", {"name_ru": "второй"})
        (stored,) = active_overrides(self.db)
        self.assertEqual(stored["fields"], {"name_ru": "второй"})

    def test_the_automatic_value_recorded_is_the_original_one(self):
        # A second edit must not overwrite what the pipeline had with what
        # the previous manual edit left, or the conflict screen compares
        # an edit against an edit.
        record_override(self.db, "Person", "A1", "set", {"name_ru": "первый"},
                        auto_value={"name_ru": "Ivanov I."})
        record_override(self.db, "Person", "A1", "set", {"name_ru": "второй"},
                        auto_value={"name_ru": "первый"})
        (stored,) = active_overrides(self.db)
        self.assertEqual(stored["auto_value"], {"name_ru": "Ivanov I."})

    def test_the_first_edit_is_when_it_was_created(self):
        first = record_override(self.db, "Person", "A1", "set", {"name_ru": "первый"})
        second = record_override(self.db, "Person", "A1", "set", {"name_ru": "второй"})
        self.assertEqual(first["created_at"], second["created_at"])
        self.assertGreaterEqual(second["updated_at"], first["updated_at"])

    def test_a_field_the_loader_never_publishes_is_refused(self):
        with self.assertRaises(UnknownEntity):
            record_override(self.db, "Person", "A1", "set", {"salary": 100})

    def test_an_unknown_label_is_refused(self):
        with self.assertRaises(UnknownEntity):
            record_override(self.db, "Employee", "A1", "set", {"name_ru": "x"})

    def test_an_unknown_operation_is_refused(self):
        with self.assertRaises(UnknownEntity):
            record_override(self.db, "Person", "A1", "archive", {"name_ru": "x"})

    def test_a_set_that_sets_nothing_is_refused(self):
        with self.assertRaises(MutationError):
            record_override(self.db, "Person", "A1", "set", {})

    def test_a_deletion_needs_no_fields(self):
        stored = record_override(self.db, "Person", "A1", "delete")
        self.assertEqual(stored["op"], "delete")

    def test_undoing_keeps_the_record(self):
        record_override(self.db, "Person", "A1", "set", {"name_ru": "Иванов"})
        self.assertTrue(deactivate_override(self.db, "Person", "A1"))
        self.assertEqual(active_overrides(self.db), [])
        # Still on file: the panel has to show the edit existed.
        self.assertEqual(self.db[COLLECTION].count_documents({}), 1)


class ConcurrentDecisionTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]

    def test_node_withdrawal_rechecks_the_page_version_after_a_write_race(self):
        first = record_override(self.db, "Person", "A1", SET, {"name_ru": "First"})
        collection = self.db[COLLECTION]
        original = collection.find_one_and_update
        raced = False

        def save_another_edit(*args, **kwargs):
            nonlocal raced
            if not raced:
                raced = True
                record_override(self.db, "Person", "A1", SET, {"name_ru": "Later"})
            return original(*args, **kwargs)

        with patch.object(collection, "find_one_and_update", save_another_edit), self.assertRaises(DecisionWriteConflict):
            deactivate_override(self.db, "Person", "A1", only_op=SET, expected_write_id=first["write_id"])
        row = collection.find_one({"target_id": "A1"})
        self.assertTrue(row["active"])
        self.assertEqual(row["fields"]["name_ru"], "Later")

    def test_relationship_withdrawal_requires_the_same_saved_decision(self):
        triple = ("Person", "AUTHORED", "Publication", "A1", "W1")
        first = record_relationship_override(self.db, *triple)
        latest = record_relationship_override(self.db, *triple, snapshot={"is_corresponding": True})
        with self.assertRaises(DecisionWriteConflict):
            deactivate_relationship_override(self.db, *triple, only_op=DELETE, expected_write_id=first["write_id"])
        self.assertEqual(self.db[COLLECTION].find_one()["write_id"], latest["write_id"])


    def test_concurrent_edits_preserve_both_fields_and_the_first_auto_value(self):
        collection = self.db[COLLECTION]
        original = collection.find_one_and_update
        interleaved = False

        def save_other_field(*args, **kwargs):
            nonlocal interleaved
            if not interleaved:
                interleaved = True
                record_override(self.db, "Person", "A1", SET, {"email": "new@example.org"},
                                auto_value={"email": None})
            return original(*args, **kwargs)

        with patch.object(collection, "find_one_and_update", save_other_field):
            record_override(self.db, "Person", "A1", SET, {"name_ru": "Иван"},
                            auto_value={"name_ru": "Ivan"})

        self.assertTrue(interleaved)
        (row,) = active_overrides(self.db)
        self.assertEqual(row["fields"], {"email": "new@example.org", "name_ru": "Иван"})
        self.assertEqual(row["auto_value"], {"email": None, "name_ru": "Ivan"})

    def test_a_stale_undo_cannot_deactivate_a_new_claim(self):
        record_override(self.db, "Person", "A1", DELETE)
        collection = self.db[COLLECTION]
        original = collection.find_one_and_update
        interleaved = False

        def recreate_before_undo(*args, **kwargs):
            nonlocal interleaved
            if not interleaved:
                interleaved = True
                record_override(self.db, "Person", "A1", CREATE, {"name_ru": "Иван"})
            return original(*args, **kwargs)

        with patch.object(collection, "find_one_and_update", recreate_before_undo):
            dropped = deactivate_override(self.db, "Person", "A1", only_op=DELETE)

        self.assertTrue(interleaved)
        self.assertFalse(dropped)
        (row,) = active_overrides(self.db)
        self.assertEqual(row["op"], CREATE)
        self.assertEqual(row["fields"], {"name_ru": "Иван"})

    def test_contention_stops_at_the_budget_and_preserves_competing_edits(self):
        record_override(self.db, "Person", "A1", SET, {"name_ru": "Иван"},
                        auto_value={"name_ru": "Ivan"})
        collection = self.db[COLLECTION]
        original = collection.find_one_and_update
        writes = 0

        def competing_write(*args, **kwargs):
            nonlocal writes
            writes += 1
            collection.update_one({"_id": "node:Person:A1"}, {"$set": {
                "write_id": f"competing-{writes}", "fields.email": f"editor-{writes}@example.org"}})
            return original(*args, **kwargs)

        with patch.object(overrides, "MAX_DECISION_WRITE_ATTEMPTS", 2), \
                patch.object(collection, "find_one_and_update", competing_write), \
                self.assertRaises(DecisionWriteConflict):
            record_override(self.db, "Person", "A1", SET, {"name_ru": "Отклонено"})

        self.assertEqual(writes, 2)
        (row,) = active_overrides(self.db)
        self.assertEqual(row["fields"], {"name_ru": "Иван", "email": "editor-2@example.org"})
        self.assertEqual(row["auto_value"], {"name_ru": "Ivan"})

    def test_a_network_error_is_checked_and_not_retried_as_contention(self):
        collection = self.db[COLLECTION]
        with patch.object(collection, "find_one_and_update",
                          side_effect=AutoReconnect("failed before commit")) as write, \
                self.assertRaises(AutoReconnect):
            record_override(self.db, "Person", "A1", SET, {"name_ru": "Отклонено"})

        self.assertEqual(write.call_count, 1)
        self.assertEqual(active_overrides(self.db), [])


class OrderedFieldDecisionTest(unittest.TestCase):
    EARLIER = "2026-10-30T12:00:00.000000001+00:00"
    LATER = "2026-10-30T12:00:00.000000002+00:00"

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]

    def save(self, value, before, version, **kwargs):
        return record_override(self.db, "Person", "A1", SET, {"name_ru": value},
                               auto_value={"name_ru": before}, graph_updated_at=version, **kwargs)

    def test_nanosecond_order_preserves_the_latest_value_and_earliest_original(self):
        self.save("Иоанн", "Пётр", self.LATER, actor="user:second")

        row = self.save("Пётр", "Иван", self.EARLIER, actor="user:first")

        self.assertEqual(row["fields"]["name_ru"], "Иоанн")
        self.assertEqual(row["auto_value"]["name_ru"], "Иван")
        self.assertEqual(row["actor"], "user:second")
        self.assertEqual(row["field_versions"]["name_ru"], self.LATER)
        self.assertEqual(row["auto_value_versions"]["name_ru"], self.EARLIER)

    def test_timezone_offsets_do_not_change_the_edit_order_and_none_is_preserved(self):
        self.save("Иоанн", "Пётр", self.LATER)

        row = self.save("Пётр", None, "2026-10-30T15:00:00.000000001+03:00")

        self.assertEqual(row["fields"]["name_ru"], "Иоанн")
        self.assertIsNone(row["auto_value"]["name_ru"])
        self.assertEqual(row["auto_value_versions"]["name_ru"], self.EARLIER)

    def test_a_legacy_original_is_preserved_without_inventing_its_version(self):
        record_override(self.db, "Person", "A1", SET, {"name_ru": "Иван"},
                        auto_value={"name_ru": "Ivan"})
        self.save("Иоанн", "Пётр", self.LATER)

        row = self.save("Пётр", "Иван", self.EARLIER)

        self.assertEqual(row["fields"]["name_ru"], "Иоанн")
        self.assertEqual(row["auto_value"]["name_ru"], "Ivan")
        self.assertNotIn("name_ru", row["auto_value_versions"])

    def test_a_concurrent_newer_edit_is_rechecked_after_a_mongo_conflict(self):
        collection = self.db[COLLECTION]
        original = collection.find_one_and_update
        interleaved = False

        def save_newer_first(*args, **kwargs):
            nonlocal interleaved
            if not interleaved:
                interleaved = True
                self.save("Иоанн", "Пётр", self.LATER)
            return original(*args, **kwargs)

        with patch.object(collection, "find_one_and_update", save_newer_first):
            row = self.save("Пётр", "Иван", self.EARLIER)

        self.assertTrue(interleaved)
        self.assertEqual(row["fields"]["name_ru"], "Иоанн")
        self.assertEqual(row["auto_value"]["name_ru"], "Иван")

    def test_undo_invalidates_pending_edits_without_changing_the_cancelled_decision(self):
        self.save("Пётр", "Иван", self.EARLIER, expected_generation=0)
        deactivate_override(self.db, "Person", "A1", only_op=SET)
        before = self.db[COLLECTION].find_one({"_id": "node:Person:A1"})

        with self.assertRaises(DecisionWriteConflict):
            self.save("Иоанн", "Пётр", self.LATER, expected_generation=0)

        self.assertEqual(self.db[COLLECTION].find_one({"_id": "node:Person:A1"}), before)
        self.assertEqual(active_overrides(self.db), [])

    def test_deletion_or_recreation_invalidates_pending_field_edits(self):
        for operation in (DELETE, CREATE):
            with self.subTest(operation=operation):
                self.db[COLLECTION].delete_many({})
                self.save("Пётр", "Иван", self.EARLIER, expected_generation=0)
                record_override(self.db, "Person", "A1", operation,
                                {"name_ru": "Новая запись"} if operation == CREATE else None)
                before = self.db[COLLECTION].find_one({"_id": "node:Person:A1"})

                with self.assertRaises(DecisionWriteConflict):
                    self.save("Иоанн", "Пётр", self.LATER, expected_generation=0)

                self.assertEqual(self.db[COLLECTION].find_one({"_id": "node:Person:A1"}), before)

    def test_three_overlapping_edits_merge_the_same_way_in_every_arrival_order(self):
        edits = (
            ({"name_ru": "Пётр", "email": "first@example.org"},
             {"name_ru": "Иван", "email": None}, self.EARLIER),
            ({"name_ru": "Иоанн"}, {"name_ru": "Пётр"}, self.LATER),
            ({"email": "last@example.org"}, {"email": "first@example.org"},
             "2026-10-30T12:00:00.000000003+00:00"),
        )
        for order in permutations(range(len(edits))):
            with self.subTest(order=order):
                self.db[COLLECTION].delete_many({})
                for index in order:
                    fields, before, version = edits[index]
                    row = record_override(self.db, "Person", "A1", SET, fields, auto_value=before,
                                          graph_updated_at=version, actor=f"user:{index}",
                                          expected_generation=0)

                self.assertEqual(row["fields"], {"name_ru": "Иоанн", "email": "last@example.org"})
                self.assertEqual(row["auto_value"], {"name_ru": "Иван", "email": None})
                self.assertEqual(row["actor"], "user:2")


class TombstoneTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]

    def test_deleted_ids_are_reported_for_the_loader_to_skip(self):
        record_override(self.db, "Person", "A1", "delete")
        record_override(self.db, "Person", "A2", "set", {"name_ru": "Иванов"})
        self.assertEqual(tombstoned_ids(self.db, "Person"), {"A1"})

    def test_a_tombstone_is_scoped_to_its_label(self):
        record_override(self.db, "Person", "A1", "delete")
        self.assertEqual(tombstoned_ids(self.db, "Publication"), set())

    def test_an_undone_deletion_stops_tombstoning(self):
        record_override(self.db, "Person", "A1", "delete")
        deactivate_override(self.db, "Person", "A1")
        self.assertEqual(tombstoned_ids(self.db, "Person"), set())


class ApplyTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        self.graph = FakeGraph()
        self.graph.add("Person", "A1", name_en="Ivan Petrov", name_ru="Ivanov I.")

    def test_one_invalid_legacy_field_does_not_disable_normalization_of_other_fields(self):
        self.graph.add("Publication", "W1")
        record_override(self.db, "Publication", "W1", SET, {"code_url": "https://github.com/org/repo"})
        self.db[COLLECTION].update_one({"target_id": "W1"}, {"$set": {
            "fields": {"code_url": "https://github.com/org/repo", "funding": "unknown"}}})
        apply_overrides(self.graph, self.db)
        self.assertEqual(self.graph.nodes["Publication", "W1"]["code_url"], '["https://github.com/org/repo"]')
        self.assertEqual(self.graph.nodes["Publication", "W1"]["funding"], "unknown")

    def test_reapplying_an_old_override_does_not_convert_scalar_values(self):
        self.graph.add("Publication", "W1", has_code=True, year=2025)
        record_override(self.db, "Publication", "W1", SET,
                        {"has_code": False, "year": 2026, "publication_date": "2026-12-08"})
        self.db[COLLECTION].update_one({"target_id": "W1"},
                                      {"$set": {"fields.has_code": "false", "fields.publication_date": 42}})
        apply_overrides(self.graph, self.db)
        self.assertEqual(self.graph.nodes["Publication", "W1"]["has_code"], "false")
        self.assertEqual(self.graph.nodes["Publication", "W1"]["year"], 2026)
        self.assertEqual(self.graph.nodes["Publication", "W1"]["publication_date"], 42)

    def test_an_override_is_written_to_the_graph(self):
        record_override(self.db, "Person", "A1", "set", {"name_ru": "Иванов И. И."})
        result = apply_overrides(self.graph, self.db)
        self.assertEqual(self.graph.nodes[("Person", "A1")]["name_ru"], "Иванов И. И.")
        self.assertEqual(result["overrides_applied"], 1)

    def test_applying_twice_writes_only_once(self):
        # Reapplying happens after every publish; a second write would
        # stamp an audit entry for a change nobody made.
        record_override(self.db, "Person", "A1", "set", {"name_ru": "Иванов И. И."})
        apply_overrides(self.graph, self.db)
        writes = self.graph.calls.count("upsert_nodes_batch")
        result = apply_overrides(self.graph, self.db)
        self.assertEqual(self.graph.calls.count("upsert_nodes_batch"), writes)
        self.assertEqual((result["overrides_applied"], result["overrides_unchanged"]), (0, 1))

    def test_an_override_wins_back_after_the_pipeline_overwrites_it(self):
        record_override(self.db, "Person", "A1", "set", {"name_ru": "Иванов И. И."})
        apply_overrides(self.graph, self.db)
        # publish runs and puts the automatic value back
        self.graph.upsert_nodes_batch("Person", [("A1", {"name_ru": "Ivanov I."})])
        apply_overrides(self.graph, self.db)
        self.assertEqual(self.graph.nodes[("Person", "A1")]["name_ru"], "Иванов И. И.")

    def test_a_deletion_override_removes_the_node_again(self):
        record_override(self.db, "Person", "A1", "delete")
        apply_overrides(self.graph, self.db)
        self.assertNotIn(("Person", "A1"), self.graph.nodes)

    def test_a_deletion_whose_node_is_already_gone_is_quiet(self):
        record_override(self.db, "Person", "A1", "delete")
        apply_overrides(self.graph, self.db)
        result = apply_overrides(self.graph, self.db)
        self.assertEqual((result["overrides_applied"], result["overrides_missing"]), (0, 0))

    def test_an_edit_whose_node_vanished_is_reported_not_raised(self):
        record_override(self.db, "Person", "gone", "set", {"name_ru": "Иванов"})
        result = apply_overrides(self.graph, self.db)
        self.assertEqual(result["overrides_missing"], 1)

    def test_an_undone_override_is_not_applied(self):
        record_override(self.db, "Person", "A1", "set", {"name_ru": "Иванов И. И."})
        deactivate_override(self.db, "Person", "A1")
        apply_overrides(self.graph, self.db)
        self.assertEqual(self.graph.nodes[("Person", "A1")]["name_ru"], "Ivanov I.")


if __name__ == "__main__":
    unittest.main()


class TombstoneFilterTest(unittest.TestCase):
    """The loader must not even write a row whose node was deleted by hand."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]

    def test_a_deleted_person_is_dropped_before_loading(self):
        record_override(self.db, "Person", "A1", "delete")
        rows = {"persons.jsonl": [{"id": "A1"}, {"id": "A2"}],
                "publications.jsonl": [{"id": "W1"}]}
        kept = _drop_tombstoned(rows, self.db)
        self.assertEqual([row["id"] for row in kept["persons.jsonl"]], ["A2"])
        self.assertEqual(len(kept["publications.jsonl"]), 1)

    def test_rows_pass_through_untouched_without_tombstones(self):
        rows = {"persons.jsonl": [{"id": "A1"}]}
        self.assertEqual(_drop_tombstoned(rows, self.db), rows)

    def test_a_file_with_no_label_of_its_own_is_left_alone(self):
        # repo_links.jsonl carries relationships, not nodes.
        record_override(self.db, "Person", "A1", "delete")
        rows = {"repo_links.jsonl": [{"publication_id": "W1"}]}
        self.assertEqual(_drop_tombstoned(rows, self.db), rows)


class CandidateTombstoneTest(unittest.TestCase):
    """A LinkCandidate is invented by the loader, not read from a file.

    _drop_tombstoned filters prepared rows by id, but repo_links.jsonl rows
    are keyed by publication, so the candidate needs its own check. Without
    it every publish recreates the node and apply_overrides deletes it again.
    """

    URL = "https://github.com/org/repo"

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        self.graph = FakeGraph()
        self.graph.add("Publication", "W1", title="paper")
        self.rows = {"repo_links.jsonl": [{"publication_id": "W1", "links": [
            {"url": self.URL, "host": "github.com"}]}]}

    def publish(self):
        load_prepared_rows(self.graph, self.rows, tombstoned_relationships(self.db),
                           tombstoned_ids(self.db, "LinkCandidate"))

    def test_a_deleted_candidate_is_not_recreated(self):
        record_override(self.db, "LinkCandidate", self.URL, "delete")
        self.publish()
        self.assertNotIn(("LinkCandidate", self.URL), self.graph.nodes)

    def test_its_edge_is_not_rebuilt_either(self):
        record_override(self.db, "LinkCandidate", self.URL, "delete")
        self.publish()
        self.assertNotIn(("Publication", "MENTIONS_LINK", "LinkCandidate", "W1", self.URL),
                         self.graph.relationships)

    def test_without_the_tombstone_the_candidate_is_created(self):
        self.publish()
        self.assertIn(("LinkCandidate", self.URL), self.graph.nodes)

    def test_only_the_deleted_candidate_is_skipped(self):
        record_override(self.db, "LinkCandidate", self.URL, "delete")
        other = "https://gitlab.com/other/x"
        self.rows["repo_links.jsonl"][0]["links"].append({"url": other, "host": "gitlab.com"})
        self.publish()
        self.assertIn(("LinkCandidate", other), self.graph.nodes)

    def test_a_publish_leaves_the_graph_alone(self):
        # Nothing to undo afterwards, so the feed gets no creation and no
        # deletion nobody asked for.
        record_override(self.db, "LinkCandidate", self.URL, "delete")
        self.publish()
        before = dict(self.graph.nodes)
        apply_overrides(self.graph, self.db)
        self.assertEqual(self.graph.nodes, before)

    def test_a_tombstone_on_a_candidate_does_not_block_its_repository(self):
        # The url is a known Repository, so the edge goes there instead. That
        # node has its own id and its own tombstone.
        record_override(self.db, "LinkCandidate", self.URL, "delete")
        self.graph.add("Repository", "R1", url=self.URL, name="repo")
        self.rows["repositories.jsonl"] = [{"id": "R1", "url": self.URL, "name": "repo"}]
        self.publish()
        self.assertIn(("Publication", "MENTIONS_LINK", "Repository", "W1", self.URL),
                      self.graph.relationships)


class RelationshipOverrideTest(unittest.TestCase):
    """An edge removed by hand is rebuilt by MERGE from the same prepared row."""

    TRIPLE = ("Person", "AUTHORED", "Publication", "A1", "W1")

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        self.graph = FakeGraph()
        self.graph.add("Person", "A1", name_en="Ivan Petrov")
        self.graph.add("Publication", "W1", title="paper")

    def test_an_unlinked_edge_is_remembered(self):
        stored = record_relationship_override(self.db, *self.TRIPLE, actor="user:petrov")
        self.assertEqual(stored["_id"], "rel:Person:AUTHORED:Publication:A1:W1")
        self.assertEqual(stored["kind"], "rel")

    def test_the_loader_is_told_which_edges_to_skip(self):
        record_relationship_override(self.db, *self.TRIPLE)
        self.assertEqual(tombstoned_relationships(self.db), {self.TRIPLE})

    def test_a_publish_does_not_rebuild_an_unlinked_edge(self):
        record_relationship_override(self.db, *self.TRIPLE)
        rows = {"persons.jsonl": [
            {"id": "A1", "is_itmo": True, "authored": [{"publication_id": "W1", "position": 1}]}]}
        load_prepared_rows(self.graph, rows, tombstoned_relationships(self.db))
        self.assertNotIn(("Person", "AUTHORED", "Publication", "A1", "W1"),
                         self.graph.relationships)

    def test_without_the_override_the_edge_comes_back(self):
        rows = {"persons.jsonl": [
            {"id": "A1", "is_itmo": True, "authored": [{"publication_id": "W1", "position": 1}]}]}
        load_prepared_rows(self.graph, rows, tombstoned_relationships(self.db))
        self.assertIn(("Person", "AUTHORED", "Publication", "A1", "W1"),
                      self.graph.relationships)

    def test_only_the_named_edge_is_skipped(self):
        record_relationship_override(self.db, *self.TRIPLE)
        self.graph.add("Publication", "W2", title="another")
        rows = {"persons.jsonl": [{"id": "A1", "is_itmo": True, "authored": [
            {"publication_id": "W1", "position": 1}, {"publication_id": "W2", "position": 2}]}]}
        load_prepared_rows(self.graph, rows, tombstoned_relationships(self.db))
        self.assertIn(("Person", "AUTHORED", "Publication", "A1", "W2"),
                      self.graph.relationships)

    def test_restoring_lets_the_next_publish_rebuild_it(self):
        record_relationship_override(self.db, *self.TRIPLE)
        self.assertTrue(deactivate_relationship_override(self.db, *self.TRIPLE))
        self.assertEqual(tombstoned_relationships(self.db), set())

    def test_a_triple_the_graph_does_not_have_is_refused(self):
        with self.assertRaises(UnknownEntity):
            record_relationship_override(self.db, "Person", "AUTHORED", "Department", "A1", "D1")

    def test_only_deletion_is_recorded_for_edges(self):
        # An edge added by hand already survives: the loader never removes
        # edges it does not know about.
        with self.assertRaises(UnknownEntity):
            record_relationship_override(self.db, *self.TRIPLE, op="set")

    def test_applying_removes_an_edge_recreated_behind_our_back(self):
        record_relationship_override(self.db, *self.TRIPLE)
        self.graph.upsert_relationships_batch("Person", "Publication", "AUTHORED",
                                              [("A1", "W1", {})])
        apply_overrides(self.graph, self.db)
        self.assertNotIn(("Person", "AUTHORED", "Publication", "A1", "W1"),
                         self.graph.relationships)

    def test_reapply_removes_existing_implements_between_survivors(self) -> None:
        self.graph.add("Publication", "W2", merged_ids=["W1"])
        self.graph.add("Repository", "R2", merged_ids=["R1"])
        self.graph.upsert_relationships_batch("Repository", "Publication", "IMPLEMENTS", [("R2", "W2", {})])
        record_relationship_override(self.db, "Repository", "IMPLEMENTS", "Publication", "R1", "W1")

        self.assertEqual(apply_overrides(self.graph, self.db)["overrides_applied"], 1)
        self.assertNotIn(("Repository", "IMPLEMENTS", "Publication", "R2", "W2"), self.graph.relationships)

        self.assertEqual(apply_overrides(self.graph, self.db)["overrides_unchanged"], 1)

    def test_manual_claim_reconciles_only_an_existing_implementation_after_folds(self) -> None:
        url = "https://github.com/lab/tool"
        self.graph.add("Publication", "W2", merged_ids=["W1-old"], has_code=False)
        self.graph.add("Repository", "R2", merged_ids=["R1-old"], url=url)
        triple = ("Repository", "IMPLEMENTS", "Publication")
        record_relationship_override(self.db, *triple, "R1-old", "W1-old", op=LINK)
        self.assertEqual(apply_overrides(self.graph, self.db)["overrides_unchanged"], 1)
        self.assertNotIn((*triple, "R2", "W2"), self.graph.relationships)
        paper = self.graph.nodes["Publication", "W2"]
        self.assertFalse(paper["has_code"])
        self.graph.relationships[*triple, "R2", "W2"] = {}
        self.assertEqual(apply_overrides(self.graph, self.db)["overrides_applied"], 1)
        self.assertTrue(paper["has_code"])
        self.assertEqual(paper["code_url"], f'["{url}"]')
        self.assertEqual(apply_overrides(self.graph, self.db)["overrides_unchanged"], 1)

    def test_a_row_the_registry_no_longer_knows_does_not_break_a_publish(self):
        # apply_overrides runs inside publish; a relationship type dropped
        # in a refactor, or a hand-edited document, must not take a whole
        # group's publish down with it.
        self.db[COLLECTION].insert_one({
            "_id": "rel:Person:WAS_ADVISOR:Person:A1:A2", "kind": "rel", "active": True,
            "op": "delete", "src_label": "Person", "rel_type": "WAS_ADVISOR",
            "tgt_label": "Person", "src_id": "A1", "target_id": "A2",
            "actor": "x", "note": "",
        })
        result = apply_overrides(self.graph, self.db)
        self.assertEqual(result["overrides_applied"], 0)
        self.assertEqual(result["overrides_missing"], 1)

    def test_an_edge_whose_target_is_matched_by_url_is_skipped_too(self):
        # MENTIONS_LINK finds its Repository by url, not by id - the
        # tombstone has to be keyed the same way the loader looks it up.
        self.graph.add("Publication", "W2", title="paper with code")
        self.graph.nodes[("Repository", "github_org_repo")] = {
            "id": "github_org_repo", "url": "https://github.com/org/repo"}
        record_relationship_override(self.db, "Publication", "MENTIONS_LINK", "Repository",
                                     "W2", "https://github.com/org/repo")
        rows = {
            "repositories.jsonl": [{"id": "github_org_repo", "name": "repo",
                                    "url": "https://github.com/org/repo"}],
            "repo_links.jsonl": [{"publication_id": "W2", "links": [
                {"url": "https://github.com/org/repo",
                 "occurrences": [{"context": "see code"}]}]}],
        }
        load_prepared_rows(self.graph, rows, tombstoned_relationships(self.db))
        self.assertEqual([k for k in self.graph.relationships if k[1] == "MENTIONS_LINK"], [])

    def test_every_entity_the_publish_loads_can_be_tombstoned(self):
        # A new prepared entity (e.g. organizations) must not lose its tombstones
        # because a second list was never updated: deleting such a node by hand
        # would be undone by the very next publish.
        from pauk.graph.load import ENTITY_FILES, FILE_LABELS
        node_files = {name for name in ENTITY_FILES.values() if name != "repo_links.jsonl"}
        self.assertEqual(node_files - set(FILE_LABELS), set())


class ConcurrentEditTest(unittest.TestCase):
    """Two administrators, one node, different fields - neither edit is lost."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]

    def test_a_second_editor_does_not_overwrite_the_first(self):
        # Both read the document before either writes - the situation a
        # read-then-replace loses.
        record_override(self.db, "Person", "A1", "set", {"name_ru": "Иванов"},
                        actor="user:petrov")
        record_override(self.db, "Person", "A1", "set", {"email": "i@itmo.ru"},
                        actor="user:ivanova")
        (stored,) = active_overrides(self.db)
        self.assertEqual(stored["fields"], {"name_ru": "Иванов", "email": "i@itmo.ru"})

    def test_a_concurrent_first_auto_value_survives_the_retry(self):
        record_override(self.db, "Person", "A1", SET, {"name_ru": "первый"})
        collection = self.db[COLLECTION]
        original = collection.find_one_and_update
        interleaved = False

        def save_first_auto_value(*args, **kwargs):
            nonlocal interleaved
            if not interleaved:
                interleaved = True
                record_override(self.db, "Person", "A1", SET, {"name_ru": "второй"},
                                auto_value={"name_ru": "исходный"})
            return original(*args, **kwargs)

        with patch.object(collection, "find_one_and_update", save_first_auto_value):
            record_override(self.db, "Person", "A1", SET, {"name_ru": "третий"},
                            auto_value={"name_ru": "первый"})

        self.assertTrue(interleaved)
        (row,) = active_overrides(self.db)
        self.assertEqual(row["fields"]["name_ru"], "третий")
        self.assertEqual(row["auto_value"]["name_ru"], "исходный")

    def test_the_first_automatic_value_survives_a_later_edit(self):
        record_override(self.db, "Person", "A1", "set", {"name_ru": "первый"},
                        auto_value={"name_ru": "Ivanov I."})
        record_override(self.db, "Person", "A1", "set", {"name_ru": "второй"},
                        auto_value={"name_ru": "первый"})
        (stored,) = active_overrides(self.db)
        self.assertEqual(stored["auto_value"], {"name_ru": "Ivanov I."})


class VanishingTargetTest(unittest.TestCase):
    """apply_overrides reads a node, then writes it - the gap is real."""

    def test_a_node_removed_between_the_read_and_the_write_is_skipped(self):
        db = mongomock.MongoClient()["pauk_test"]
        graph = FakeGraph()
        graph.add("Person", "A1", name_en="Ivan")
        record_override(db, "Person", "A1", "set", {"name_ru": "Иванов"})
        original = graph.fetch_node_properties

        def read_then_vanish(label, node_id):
            found = original(label, node_id)
            graph.nodes.pop((label, node_id), None)
            return found

        graph.fetch_node_properties = read_then_vanish
        result = apply_overrides(graph, db)     # must not raise
        self.assertEqual(result["overrides_missing"], 1)


class WithdrawingADeletionKeepsTheEditTest(unittest.TestCase):
    """One document holds both decisions about a node.

    Correcting a field and later deleting the record leaves `fields` and a
    `delete` on the same document. Switching the whole thing off to undo the
    deletion must not drop the correction too.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        record_override(self.db, "Person", "A1", "set", {"name_ru": "Иванов Иван Петрович"},
                        actor="user:roman", auto_value={"name_ru": "Иванов И."})
        record_override(self.db, "Person", "A1", "delete", actor="user:roman",
                        snapshot={"name_ru": "Иванов Иван Петрович"})

    def document(self):
        return self.db[COLLECTION].find_one({"_id": "node:Person:A1"})

    def test_the_delete_replaced_the_op_but_kept_the_fields(self):
        row = self.document()
        self.assertEqual(row["op"], "delete")
        self.assertEqual(row["fields"], {"name_ru": "Иванов Иван Петрович"})

    def test_withdrawing_the_deletion_leaves_the_edit_in_force(self):
        self.assertTrue(deactivate_override(self.db, "Person", "A1", only_op="delete"))
        row = self.document()
        self.assertTrue(row["active"], "решение выключено целиком вместе с правкой поля")
        self.assertEqual(row["op"], "set")

    def test_the_edit_survives_the_next_publish(self):
        graph = FakeGraph()
        graph.add("Person", "A1", name_ru="Иванов Иван Петрович")
        deactivate_override(self.db, "Person", "A1", only_op="delete")
        load_prepared_rows(graph, {"persons.jsonl": [
            {"id": "A1", "is_itmo": True, "name_ru": "Иванов И."}]}, set(), set())
        apply_overrides(graph, self.db)
        self.assertEqual(graph.nodes[("Person", "A1")]["name_ru"], "Иванов Иван Петрович")

    def test_the_tombstone_is_gone(self):
        deactivate_override(self.db, "Person", "A1", only_op="delete")
        self.assertEqual(tombstoned_ids(self.db, "Person"), set())

    def test_a_deletion_with_no_edit_behind_it_is_switched_off(self):
        db = mongomock.MongoClient()["pauk_other"]
        record_override(db, "Person", "A2", "delete", actor="user:roman",
                        snapshot={"name_ru": "Петров"})
        self.assertTrue(deactivate_override(db, "Person", "A2", only_op="delete"))
        self.assertFalse(db[COLLECTION].find_one({"_id": "node:Person:A2"})["active"])

    def test_an_edit_after_that_is_an_edit_and_not_the_deletion_again(self):
        # Switched off whole, the document still says "delete". An edit
        # switches it back on, and it must not come back on as a tombstone
        # that removes the record at the next publish.
        db = mongomock.MongoClient()["pauk_other"]
        record_override(db, "Person", "A2", DELETE, actor="user:roman",
                        snapshot={"name_ru": "Петров"})
        deactivate_override(db, "Person", "A2", only_op=DELETE)
        record_override(db, "Person", "A2", SET, {"name_ru": "Петров П."}, actor="user:roman")
        self.assertEqual(tombstoned_ids(db, "Person"), set())
        self.assertEqual(db[COLLECTION].find_one({"_id": "node:Person:A2"})["op"], SET)

    def test_withdrawing_the_edit_itself_switches_it_off(self):
        deactivate_override(self.db, "Person", "A1", only_op="delete")
        self.assertTrue(deactivate_override(self.db, "Person", "A1"))
        self.assertFalse(self.document()["active"])


class HandMadeRecordStaysClaimedTest(unittest.TestCase):
    """A record a person added stays claimed whatever is done to it next.

    The claim keeps a prune from removing a record no prepared row explains.
    An edit, an undo, a delete and a restore must all preserve it.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        record_override(self.db, "Department", "D9", CREATE, {"name_ru": "Новая лаборатория"},
                        actor="user:roman")

    def document(self, node_id="D9"):
        return self.db[COLLECTION].find_one({"_id": f"node:Department:{node_id}"})

    def test_an_edit_keeps_it_a_claim(self):
        record_override(self.db, "Department", "D9", SET, {"name_en": "New lab"},
                        actor="user:roman", auto_value={"name_en": None})
        row = self.document()
        self.assertEqual(row["op"], CREATE)
        self.assertEqual(row["fields"], {"name_ru": "Новая лаборатория", "name_en": "New lab"})

    def test_so_an_undo_aimed_at_the_edit_finds_nothing_to_switch_off(self):
        record_override(self.db, "Department", "D9", SET, {"name_en": "New lab"},
                        actor="user:roman")
        self.assertFalse(deactivate_override(self.db, "Department", "D9", only_op=SET))
        self.assertTrue(self.document()["active"])

    def test_a_restore_after_a_delete_brings_the_claim_back(self):
        record_override(self.db, "Department", "D9", DELETE, actor="user:roman",
                        snapshot={"name_ru": "Новая лаборатория"})
        self.assertTrue(deactivate_override(self.db, "Department", "D9", only_op=DELETE))
        row = self.document()
        self.assertTrue(row["active"])
        self.assertEqual(row["op"], CREATE)

    def test_even_for_a_record_created_with_no_fields(self):
        # Without fields the restore took the other branch and switched the
        # whole decision off.
        record_override(self.db, "Department", "D8", CREATE, {}, actor="user:roman")
        record_override(self.db, "Department", "D8", DELETE, actor="user:roman")
        deactivate_override(self.db, "Department", "D8", only_op=DELETE)
        self.assertTrue(self.document("D8")["active"])

    def test_a_record_the_pipeline_made_is_still_only_edited(self):
        record_override(self.db, "Department", "D1", SET, {"name_ru": "Кафедра"},
                        actor="user:roman")
        self.assertEqual(self.document("D1")["op"], SET)


class AdditiveListOverridesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.db = mongomock.MongoClient()["pauk_append_test"]
        self.graph = FakeGraph()
        self.graph.add("Publication", "W1", title="Original", pdf_urls=["https://example.org/p1.pdf"])

    def test_append_fields_merge_with_pipeline_values_and_stay_idempotent(self) -> None:
        record_override(
            self.db,
            "Publication",
            "W1",
            SET,
            actor="user:roman",
            append_fields={"pdf_urls": ["https://arxiv.org/pdf/2501.00001.pdf"]},
        )
        self.graph.nodes[("Publication", "W1")]["pdf_urls"] = [
            "https://example.org/p1.pdf",
            "https://example.org/p2.pdf",
        ]
        first = apply_overrides(self.graph, self.db)
        self.assertEqual(first["overrides_applied"], 1)
        self.assertEqual(
            self.graph.nodes[("Publication", "W1")]["pdf_urls"],
            [
                "https://example.org/p1.pdf",
                "https://example.org/p2.pdf",
                "https://arxiv.org/pdf/2501.00001.pdf",
            ],
        )
        second = apply_overrides(self.graph, self.db)
        self.assertEqual(second["overrides_applied"], 0)
        self.assertEqual(second["overrides_unchanged"], 1)
        self.assertEqual(
            overrides.appended_field_values(self.db, "Publication", "pdf_urls"),
            {"W1": ["https://arxiv.org/pdf/2501.00001.pdf"]},
        )

        record_override(self.db, "Publication", "W1", SET, {"title": "Edited Title"}, actor="user:roman")
        apply_overrides(self.graph, self.db)
        self.assertEqual(self.graph.nodes[("Publication", "W1")]["title"], "Edited Title")
        self.assertIn(
            "https://arxiv.org/pdf/2501.00001.pdf",
            self.graph.nodes[("Publication", "W1")]["pdf_urls"],
        )

    def test_delete_and_undo_preserves_append_fields(self) -> None:
        record_override(
            self.db,
            "Publication",
            "W1",
            SET,
            actor="user:roman",
            append_fields={"pdf_urls": ["https://arxiv.org/pdf/2501.00001.pdf"]},
        )
        record_override(self.db, "Publication", "W1", DELETE, actor="user:roman")
        self.assertEqual(overrides.appended_field_values(self.db, "Publication", "pdf_urls"), {})
        self.assertTrue(deactivate_override(self.db, "Publication", "W1", only_op=DELETE))
        doc = self.db[COLLECTION].find_one({"_id": "node:Publication:W1"})
        self.assertTrue(doc["active"])
        self.assertEqual(doc["op"], SET)
        self.assertEqual(doc["append_fields"], {"pdf_urls": ["https://arxiv.org/pdf/2501.00001.pdf"]})
        self.assertEqual(
            overrides.appended_field_values(self.db, "Publication", "pdf_urls"),
            {"W1": ["https://arxiv.org/pdf/2501.00001.pdf"]},
        )

    def test_manual_full_field_set_supersedes_earlier_append_fields(self) -> None:
        record_override(
            self.db,
            "Publication",
            "W1",
            SET,
            actor="user:roman",
            append_fields={"pdf_urls": ["https://arxiv.org/pdf/2501.00001.pdf"]},
        )
        self.graph.nodes[("Publication", "W1")]["pdf_urls"] = ["https://example.org/p1.pdf"]
        record_override(
            self.db,
            "Publication",
            "W1",
            SET,
            {"pdf_urls": ["https://example.org/p1.pdf"]},
            actor="user:roman",
            auto_value={"pdf_urls": ["https://example.org/p1.pdf", "https://arxiv.org/pdf/2501.00001.pdf"]},
        )
        doc = self.db[COLLECTION].find_one({"_id": "node:Publication:W1"})
        self.assertNotIn("append_fields", doc)
        apply_overrides(self.graph, self.db)
        self.assertEqual(self.graph.nodes[("Publication", "W1")]["pdf_urls"], ["https://example.org/p1.pdf"])
        self.assertNotIn("source_value", {k: v for k, v in doc.items() if v})

    def test_folded_approval_does_not_make_a_survivor_edit_its_own_source(self) -> None:
        approved = "https://example.org/approved.pdf"
        original = "https://example.org/original.pdf"
        manual = "https://example.org/manual.pdf"
        self.graph.nodes["Publication", "W1"].update(pdf_urls=[manual], merged_ids=["W2"])
        record_override(self.db, "Publication", "W2", SET, append_fields={"pdf_urls": [approved]})
        record_override(self.db, "Publication", "W1", SET, {"pdf_urls": [manual]}, auto_value={"pdf_urls": [original]})
        self.assertEqual(apply_overrides(self.graph, self.db)["overrides_applied"], 1)
        self.assertEqual(apply_overrides(self.graph, self.db)["overrides_applied"], 0)
        self.assertEqual(self.graph.nodes["Publication", "W1"]["pdf_urls"], [manual, approved])
        stored = self.db[COLLECTION].find_one({"_id": "node:Publication:W1"})
        self.assertEqual(overrides.pdf_source_urls(stored), [original])
        self.assertNotIn("append_fields", stored)

    def test_append_fields_apply_overrides_records_source_value_even_when_unchanged(self) -> None:
        already = "https://example.org/p1.pdf"
        discovered = "https://example.org/p3.pdf"
        record_override(
            self.db,
            "Publication",
            "W1",
            SET,
            actor="user:roman",
            auto_value={"pdf_urls": [already]},
            append_fields={"pdf_urls": [already]},
        )
        self.graph.nodes[("Publication", "W1")]["pdf_urls"] = [already, discovered]
        res = apply_overrides(self.graph, self.db, published_pdf_urls={"W1": [already, discovered]})
        self.assertEqual((res["overrides_applied"], res["overrides_unchanged"]), (0, 1))
        self.graph.nodes[("Publication", "W1")]["pdf_urls"] = [already]
        apply_overrides(self.graph, self.db, published_pdf_urls={"W1": [already]})
        self.graph.nodes[("Publication", "W1")]["pdf_urls"] = [already, discovered]
        apply_overrides(self.graph, self.db)
        doc = self.db[COLLECTION].find_one({"_id": "node:Publication:W1"})
        self.assertEqual(doc["source_value"]["pdf_urls"], [already])

    def test_new_generation_clears_suggestion_provenance(self) -> None:
        record_override(
            self.db,
            "Publication",
            "W1",
            SET,
            actor="user:roman",
            append_fields={"pdf_urls": ["https://example.org/manual.pdf"]},
            applied_suggestion_id="sug_old",
        )
        record_override(self.db, "Publication", "W1", DELETE, actor="user:roman")
        doc = self.db[COLLECTION].find_one({"_id": "node:Publication:W1"})
        self.assertNotIn("applied_suggestion_ids", doc)

    def test_later_approval_excludes_older_manual_urls_from_legacy_baseline(self) -> None:
        source = "https://example.org/p1.pdf"
        manual = "https://example.org/p2.pdf"
        later = "https://example.org/p3.pdf"
        record_override(self.db, "Publication", "W1", SET, append_fields={"pdf_urls": [manual]})
        doc = record_override(
            self.db,
            "Publication",
            "W1",
            SET,
            auto_value={"pdf_urls": [source, manual]},
            append_fields={"pdf_urls": [later]},
        )
        self.assertEqual(doc["auto_value"]["pdf_urls"], [source])
        self.assertEqual(doc["append_fields"]["pdf_urls"], [manual, later])
