import argparse
import json
import unittest
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import mongomock
from pymongo.errors import AutoReconnect

from pauk.admin import cli as admin_cli
from pauk.admin import decisions, feed
from pauk.graph.audit import _actor_var, _source_var
from pauk.graph.mutations import NotFound
from pauk.graph.overrides import (
    COLLECTION,
    active_overrides,
    claimed_relationships,
    record_relationship_override,
    tombstoned_ids,
    tombstoned_relationships,
)
from pauk.jobs import locks
from pauk.jobs.models import GRAPH
from pauk.settings import Settings
from pauk.storage.prepared import REVISIONS
from tests.unit.test_admin_nodes import FakePanelGraph


def parse(*argv):
    parser = argparse.ArgumentParser()
    admin_cli.add_parser(parser.add_subparsers(dest="command", required=True))
    return parser.parse_args(["admin", *argv])


class ParseValueTest(unittest.TestCase):
    """`--set field=value` has to survive the shell without types."""

    def test_a_number_is_stored_as_a_number(self):
        self.assertEqual(admin_cli._parse_value("10"), 10)

    def test_a_name_is_stored_as_text(self):
        self.assertEqual(admin_cli._parse_value("Иванов И. И."), "Иванов И. И.")

    def test_a_list_can_be_given(self):
        self.assertEqual(admin_cli._parse_value('["a", "b"]'), ["a", "b"])

    def test_booleans_and_null(self):
        self.assertIs(admin_cli._parse_value("true"), True)
        self.assertIsNone(admin_cli._parse_value("null"))

    def test_a_url_stays_a_string(self):
        self.assertEqual(admin_cli._parse_value("https://github.com/x/y"),
                         "https://github.com/x/y")

    def test_assignments_without_an_equals_sign_are_refused(self):
        with self.assertRaises(SystemExit):
            admin_cli._parse_assignments(["justafield"])

    def test_a_value_containing_an_equals_sign_survives(self):
        self.assertEqual(
            admin_cli._parse_assignments(["url=https://x.org/?a=1"]),
            {"url": "https://x.org/?a=1"})


class CliCompensationTest(unittest.TestCase):
    def test_failed_existing_link_changes_restore_exact_properties(self):
        for merged in (False, True):
            with self.subTest(merged=merged):
                graph = FakePanelGraph()
                graph.add("Person", "A1", merged_ids=["A0"] if merged else [])
                graph.add("Publication", "W1")
                edge = ("Person", "AUTHORED", "Publication", "A1", "W1")
                graph.relationships[edge] = {"is_corresponding": False}
                args = parse("rel", "add", "Person", "AUTHORED", "Publication", "A1", "W1",
                             "--set", "is_corresponding=true", "--set", "note=temporary")
                db = mongomock.MongoClient()["pauk_test"]
                with (patch.object(admin_cli, "record_relationship_override", side_effect=AutoReconnect("before commit")),
                      self.assertRaises(AutoReconnect)):
                    admin_cli._dispatch(args, graph, db, "editor")
                self.assertEqual(graph.relationships[edge], {"is_corresponding": False})

    def test_failed_decision_writes_restore_every_mutation_kind(self):
        commands = (
            ("node", "create", "Person", "A2", "--set", "name_en=New"),
            ("node", "set", "Publication", "W1", "--set", "code_url=https://github.com/org/repo"),
            ("node", "delete", "Person", "A1", "--cascade"),
            ("rel", "add", "Person", "AUTHORED", "Publication", "A1", "W1", "--set", "is_corresponding=false"),
            ("rel", "delete", "Person", "AUTHORED", "Publication", "A1", "W1"),
        )
        for command in commands:
            with self.subTest(command=command):
                graph = FakePanelGraph()
                graph.add("Person", "A1", name_en="Original")
                graph.add("Publication", "W1", code_url="N/A")
                edge = ("Person", "AUTHORED", "Publication", "A1", "W1")
                graph.relationships[edge] = {"is_corresponding": True}
                before = {key: {name: value for name, value in node.items() if name != "updated_at"}
                          for key, node in graph.nodes.items()}
                db = mongomock.MongoClient()["pauk_test"]
                with (patch.object(admin_cli, "record_override", side_effect=AutoReconnect("before commit")),
                      patch.object(admin_cli, "record_relationship_override", side_effect=AutoReconnect("before commit")),
                      self.assertRaises(AutoReconnect)):
                    admin_cli._dispatch(parse(*command), graph, db, "editor")
                after = {key: {name: value for name, value in node.items() if name != "updated_at"}
                         for key, node in graph.nodes.items()}
                self.assertEqual(after, before)
                self.assertEqual(graph.relationships, {edge: {"is_corresponding": True}})


class RunTest(unittest.TestCase):
    def setUp(self):
        self.graph = FakePanelGraph()
        self.graph.add("Person", "A1", name_en="Ivan Petrov")
        self.config = Settings()
        patcher = patch("pauk.admin.cli.audited_client", return_value=self.graph)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.graph.close = lambda: None

    def test_setting_a_field_reaches_the_graph(self):
        admin_cli.run(parse("node", "set", "Person", "A1", "--set", "name_ru=Иванов"),
                      self.config, None)
        self.assertEqual(self.graph.nodes[("Person", "A1")]["name_ru"], "Иванов")

    def test_failed_account_list_decision_restores_both_person_properties(self):
        db = mongomock.MongoClient()["pauk_test"]
        self.graph.nodes["Person", "A1"].update(github="first", github_accounts=["first", "second"])
        args = parse("node", "set", "Person", "A1", "--set", 'github_accounts=["second"]')
        with (patch.object(admin_cli, "record_override", side_effect=AutoReconnect("before commit")),
              self.assertRaises(AutoReconnect)):
            admin_cli.run(args, self.config, db)
        node = self.graph.nodes["Person", "A1"]
        self.assertEqual(node["github"], "first")
        self.assertEqual(node["github_accounts"], ["first", "second"])

    def test_node_edits_keep_text_and_reject_a_boolean_for_an_integer(self):
        db = mongomock.MongoClient()["pauk_test"]
        self.graph.add("Repository", "R1", name="repo", stars_num=5)
        admin_cli.run(parse("node", "set", "Repository", "R1", "--set", "name=2026"), self.config, db)
        self.assertEqual(self.graph.nodes["Repository", "R1"]["name"], "2026")
        self.assertEqual(db[COLLECTION].find_one()["fields"], {"name": "2026"})

        with self.assertRaisesRegex(SystemExit, "stars_num"):
            admin_cli.run(parse("node", "set", "Repository", "R1", "--set", "stars_num=true"), self.config, db)
        self.assertEqual(self.graph.nodes["Repository", "R1"]["stars_num"], 5)
        self.assertEqual(db[COLLECTION].find_one()["fields"], {"name": "2026"})

    def test_node_edits_validate_dates_and_membership(self):
        db = mongomock.MongoClient()["pauk_test"]
        for name, value in (("membership_status", "true"), ("enriched_at", '"42"')):
            with self.subTest(name=name), self.assertRaisesRegex(SystemExit, name):
                admin_cli.run(parse("node", "set", "Person", "A1", "--set", f"{name}={value}"),
                              self.config, db)
        self.assertEqual(db[COLLECTION].count_documents({}), 0)

        admin_cli.run(parse("node", "set", "Person", "A1",
                            "--set", "membership_status=unknown",
                            "--set", "enriched_at=2026-12-08T10:00:00Z"), self.config, db)
        self.assertEqual(db[COLLECTION].find_one()["fields"],
                         {"membership_status": "unknown", "enriched_at": "2026-12-08T10:00:00Z"})

    def test_node_edits_reject_a_quoted_timestamp_for_a_date(self):
        db = mongomock.MongoClient()["pauk_test"]
        self.graph.add("Repository", "R1", name="repo", last_updated="2026-12-08")
        with self.assertRaisesRegex(SystemExit, "last_updated"):
            admin_cli.run(parse("node", "set", "Repository", "R1", "--set", 'last_updated="0"'),
                          self.config, db)
        self.assertEqual(self.graph.nodes["Repository", "R1"]["last_updated"], "2026-12-08")
        self.assertEqual(db[COLLECTION].count_documents({}), 0)

    def test_code_urls_use_the_same_format_in_the_graph_and_decision(self):
        db = mongomock.MongoClient()["pauk_test"]
        self.graph.add("Publication", "W1", code_url=None)
        for raw in ('https://github.com/a/b', '["https://github.com/a/b"]'):
            with self.subTest(raw=raw):
                admin_cli.run(parse("node", "set", "Publication", "W1", "--set", "code_url=" + raw),
                              self.config, db)
                stored = self.graph.nodes["Publication", "W1"]["code_url"]
                self.assertIsInstance(stored, str)
                self.assertEqual(json.loads(stored), ["https://github.com/a/b"])
                self.assertEqual(db.graph_overrides.find_one()["fields"]["code_url"], stored)

    def test_delayed_cli_recording_preserves_the_newer_edit_and_original_value(self):
        db = mongomock.MongoClient()["pauk_test"]
        original = admin_cli.record_override
        interleaved = False

        def save_second_before_recording_first(*args, **kwargs):
            nonlocal interleaved
            if not interleaved:
                interleaved = True
                admin_cli.run(parse("--actor", "user:second", "node", "set", "Person", "A1",
                                    "--set", "name_ru=Иоанн"), self.config, db)
            return original(*args, **kwargs)

        with patch.object(admin_cli, "record_override", save_second_before_recording_first):
            admin_cli.run(parse("--actor", "user:first", "node", "set", "Person", "A1",
                                "--set", "name_ru=Пётр"), self.config, db)
        admin_cli.run(parse("overrides", "apply"), self.config, db)

        self.assertTrue(interleaved)
        self.assertEqual(self.graph.nodes["Person", "A1"]["name_ru"], "Иоанн")
        (decision,) = active_overrides(db)
        self.assertEqual(decision["fields"]["name_ru"], "Иоанн")
        self.assertIsNone(decision["auto_value"]["name_ru"])
        self.assertEqual(decision["actor"], "user:second")

    def test_an_unknown_field_stops_with_a_message_not_a_traceback(self):
        # The person at the keyboard should read what went wrong.
        with self.assertRaises(SystemExit) as caught:
            admin_cli.run(parse("node", "set", "Person", "A1", "--set", "salary=100"),
                          self.config, None)
        self.assertIn("unknown field", str(caught.exception))

    def test_deleting_a_connected_node_explains_the_refusal(self):
        self.graph.add("Publication", "W1", title="paper")
        admin_cli.run(parse("rel", "add", "Person", "AUTHORED", "Publication", "A1", "W1"),
                      self.config, None)
        with self.assertRaises(SystemExit) as caught:
            admin_cli.run(parse("node", "delete", "Person", "A1"), self.config, None)
        self.assertIn("cascade", str(caught.exception))

    def test_the_actor_defaults_to_the_os_user_and_reaches_the_audit(self):
        # Read inside the write itself: this is exactly what the audit
        # wrapper reads when it stamps an entry.
        seen = {}
        original = self.graph.upsert_nodes_batch

        def spy(labels, nodes):
            seen["actor"] = _actor_var.get()
            seen["source"] = _source_var.get()
            return original(labels, nodes)

        self.graph.upsert_nodes_batch = spy
        with patch("getpass.getuser", return_value="petrov"):
            admin_cli.run(parse("node", "set", "Person", "A1", "--set", "name_ru=Иванов"),
                          self.config, None)
        self.assertEqual((seen["actor"], seen["source"]), ("user:petrov", "admin-cli"))

    def test_an_unavailable_username_falls_back_to_the_uid(self):
        for error in (KeyError, OSError):
            with self.subTest(error=error):
                db = mongomock.MongoClient()["pauk_test"]
                self.graph.add("Person", "A1", name_en="Ivan Petrov")
                with (patch("getpass.getuser", side_effect=error),
                      patch("os.getuid", return_value=1004)):
                    admin_cli.run(parse("node", "set", "Person", "A1", "--set", "name_ru=Иванов"),
                                  self.config, db)
                (decision,) = active_overrides(db)
                self.assertEqual(decision["actor"], "user:uid-1004")

    def test_an_explicit_actor_wins(self):
        db = mongomock.MongoClient()["pauk_test"]
        args = parse("--actor", "user:ivanova", "node", "set", "Person", "A1",
                     "--set", "name_ru=Иванова")
        with patch("getpass.getuser", side_effect=AssertionError("must not look up the user")):
            admin_cli.run(args, self.config, db)
        (decision,) = active_overrides(db)
        self.assertEqual(decision["actor"], "user:ivanova")

    def test_merging_asks_before_doing_something_irreversible(self):
        self.graph.add("Person", "A2", name_en="I. Petrov")
        with patch("builtins.input", return_value="n"), self.assertRaises(SystemExit):
            admin_cli.run(parse("merge", "Person", "A2", "A1"), self.config, None)
        self.assertIn(("Person", "A2"), self.graph.nodes)

    def test_person_merge_updates_undo_source(self):
        db = mongomock.MongoClient()["pauk_test"]
        self.graph.nodes["Person", "A1"].update(github="first", github_accounts=["first"])
        self.graph.add("Person", "A2", github="second", github_accounts=["second"])
        admin_cli.run(parse("node", "set", "Person", "A1", "--set", 'github_accounts=["manual"]'),
                      self.config, db)
        admin_cli.run(parse("merge", "Person", "A2", "A1", "--yes"), self.config, db)
        self.assertEqual(decisions.source_of_truth(db, "Person", "A1")["github_accounts"], ["first", "second"])
        self.assertEqual(self.graph.nodes["Person", "A1"]["github_accounts"], ["manual"])

    def test_merging_proceeds_when_confirmed(self):
        self.graph.add("Person", "A2", name_en="I. Petrov")
        with patch("builtins.input", return_value="y"):
            admin_cli.run(parse("merge", "Person", "A2", "A1"), self.config, None)
        self.assertNotIn(("Person", "A2"), self.graph.nodes)
        self.assertEqual(self.graph.nodes[("Person", "A1")]["merged_ids"], ["A2"])

    def test_yes_skips_the_prompt(self):
        self.graph.add("Person", "A2", name_en="I. Petrov")
        with patch("builtins.input", side_effect=AssertionError("must not ask")):
            admin_cli.run(parse("merge", "Person", "A2", "A1", "--yes"), self.config, None)
        self.assertNotIn(("Person", "A2"), self.graph.nodes)

    def test_an_edit_leaves_an_override_so_a_publish_cannot_undo_it(self):
        db = mongomock.MongoClient()["pauk_test"]
        admin_cli.run(parse("node", "set", "Person", "A1", "--set", "name_ru=Иванов И. И.",
                            "--note", "сверено с приказом"), self.config, db)
        (stored,) = active_overrides(db)
        self.assertEqual(stored["fields"], {"name_ru": "Иванов И. И."})
        self.assertEqual(stored["note"], "сверено с приказом")
        # What the pipeline had, for the conflict screen later.
        self.assertEqual(stored["auto_value"], {"name_ru": None})

    def test_edit_after_merge_captures_independent_accounts(self) -> None:
        db = mongomock.MongoClient()["pauk_test"]
        self.graph.nodes["Person", "A1"].update(github="first", github_accounts=["first"])
        self.graph.add("Person", "A2", github="second", github_accounts=["second"])
        admin_cli.run(parse("node", "set", "Person", "A2", "--set", 'github_accounts=["manual"]'), self.config, db)
        admin_cli.run(parse("merge", "Person", "A2", "A1", "--yes"), self.config, db)
        admin_cli.run(parse("node", "set", "Person", "A1", "--set", 'github_accounts=["new"]'), self.config, db)
        survivor = db.graph_overrides.find_one({"_id": "node:Person:A1"})
        self.assertEqual(survivor["auto_value"]["github_accounts"], ["first", "second"])

    def test_once_edits_the_graph_without_recording_a_decision(self):
        db = mongomock.MongoClient()["pauk_test"]
        admin_cli.run(parse("node", "set", "Person", "A1", "--set", "name_ru=разово", "--once"),
                      self.config, db)
        self.assertEqual(self.graph.nodes[("Person", "A1")]["name_ru"], "разово")
        self.assertEqual(active_overrides(db), [])

    def test_deleting_leaves_a_tombstone(self):
        db = mongomock.MongoClient()["pauk_test"]
        admin_cli.run(parse("node", "delete", "Person", "A1"), self.config, db)
        self.assertEqual(tombstoned_ids(db, "Person"), {"A1"})

    def test_undoing_an_override_reports_when_there_is_none(self):
        db = mongomock.MongoClient()["pauk_test"]
        with self.assertRaises(SystemExit):
            admin_cli.run(parse("overrides", "undo", "Person", "A1"), self.config, db)

    def test_overrides_can_be_reapplied_from_the_shell(self):
        db = mongomock.MongoClient()["pauk_test"]
        admin_cli.run(parse("node", "set", "Person", "A1", "--set", "name_ru=Иванов"),
                      self.config, db)
        self.graph.upsert_nodes_batch("Person", [("A1", {"name_ru": "Ivanov I."})])  # publish
        admin_cli.run(parse("overrides", "apply"), self.config, db)
        self.assertEqual(self.graph.nodes[("Person", "A1")]["name_ru"], "Иванов")

    def test_a_refused_edit_leaves_no_decision_behind(self):
        # Recording the decision before the write would apply it on the next
        # publish - quietly making the change the person was just told was
        # rejected.
        db = mongomock.MongoClient()["pauk_test"]
        stale = self.graph.nodes[("Person", "A1")]["updated_at"]
        self.graph.upsert_nodes_batch("Person", [("A1", {"name_ru": "чужая правка"})])
        with self.assertRaises(SystemExit):
            admin_cli.run(parse("node", "set", "Person", "A1", "--set", "name_ru=моя правка",
                                "--expect-updated-at", stale), self.config, db)
        self.assertEqual(active_overrides(db), [])
        self.assertEqual(self.graph.nodes[("Person", "A1")]["name_ru"], "чужая правка")

    def test_a_refused_deletion_leaves_no_tombstone(self):
        db = mongomock.MongoClient()["pauk_test"]
        self.graph.add("Publication", "W1", title="paper")
        admin_cli.run(parse("rel", "add", "Person", "AUTHORED", "Publication", "A1", "W1"),
                      self.config, db)
        with self.assertRaises(SystemExit):
            admin_cli.run(parse("node", "delete", "Person", "A1"), self.config, db)
        self.assertEqual(tombstoned_ids(db, "Person"), set())
        self.assertIn(("Person", "A1"), self.graph.nodes)

    def test_schema_needs_no_database_at_all(self):
        # It only prints the whitelists; requiring Mongo would make the
        # one command you reach for while setting things up unusable.
        with patch("pauk.admin.cli.audited_client",
                   side_effect=AssertionError("must not connect")):
            admin_cli.run(parse("schema"), self.config, None)


if __name__ == "__main__":
    unittest.main()


class RelationshipOverrideCliTest(unittest.TestCase):
    def setUp(self):
        self.graph = FakePanelGraph()
        self.graph.add("Person", "A1", name_en="Ivan Petrov")
        self.graph.add("Publication", "W1", title="paper")
        self.graph.close = lambda: None
        self.config = Settings()
        patcher = patch("pauk.admin.cli.audited_client", return_value=self.graph)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.db = mongomock.MongoClient()["pauk_test"]
        admin_cli.run(parse("rel", "add", "Person", "AUTHORED", "Publication", "A1", "W1"),
                      self.config, self.db)

    def test_unlinking_is_remembered_so_a_publish_cannot_restore_it(self):
        admin_cli.run(parse("rel", "delete", "Person", "AUTHORED", "Publication", "A1", "W1",
                            "--note", "не его статья"), self.config, self.db)
        self.assertEqual(tombstoned_relationships(self.db),
                         {("Person", "AUTHORED", "Publication", "A1", "W1")})

    def test_implementation_edits_restore_code_and_preserve_explicit_properties(self) -> None:
        url = "https://github.com/lab/tool"
        self.graph.add("Repository", "R1", url=url)
        edge = ("Repository", "IMPLEMENTS", "Publication", "R1", "W1")
        paper = self.graph.nodes["Publication", "W1"]
        admin_cli.run(parse("rel", "add", *edge, "--set", "note=initial", "--set", "flag=true", "--once"),
                      self.config, self.db)
        self.assertTrue(paper["has_code"])
        self.assertEqual(json.loads(paper["code_url"]), [url])
        self.assertIsNone(self.db[COLLECTION].find_one({"rel_type": "IMPLEMENTS"}))
        admin_cli.run(parse("rel", "add", *edge, "--set", "note=updated", "--set", "flag=null"),
                      self.config, self.db)
        self.assertEqual(self.graph.relationships[edge]["note"], "updated")
        self.assertNotIn("flag", self.graph.relationships[edge])
        admin_cli.run(parse("rel", "delete", *edge), self.config, self.db)
        self.assertFalse(paper["has_code"])
        self.assertNotIn("code_url", paper)
        self.assertNotIn(edge, self.graph.relationships)
        admin_cli.run(parse("overrides", "undo-rel", *edge), self.config, self.db)
        self.assertEqual(self.graph.relationships[edge]["note"], "updated")
        self.assertTrue(paper["has_code"])
        self.assertEqual(json.loads(paper["code_url"]), [url])

    def test_implementation_without_a_url_counts_as_code_only_while_linked(self) -> None:
        self.graph.add("Repository", "R1", name="tool")
        self.graph.add("Repository", "R2", url="https://github.com/lab/other")
        edge = ("Repository", "IMPLEMENTS", "Publication", "R1", "W1")
        other = ("Repository", "IMPLEMENTS", "Publication", "R2", "W1")
        paper = self.graph.nodes["Publication", "W1"]

        admin_cli.run(parse("rel", "add", *edge), self.config, self.db)
        self.assertIn(edge, self.graph.relationships)
        self.assertTrue(paper["has_code"])
        self.assertNotIn("code_url", paper)

        admin_cli.run(parse("rel", "add", *other, "--once"), self.config, self.db)
        self.assertEqual(json.loads(paper["code_url"]), ["https://github.com/lab/other"])
        admin_cli.run(parse("rel", "delete", *other, "--once"), self.config, self.db)
        self.assertTrue(paper["has_code"])
        self.assertNotIn("code_url", paper)

        paper["has_code"] = False
        admin_cli.run(parse("overrides", "apply"), self.config, self.db)
        self.assertTrue(paper["has_code"])
        admin_cli.run(parse("rel", "delete", *edge, "--once"), self.config, self.db)
        self.assertFalse(paper["has_code"])
        admin_cli.run(parse("overrides", "apply"), self.config, self.db)
        self.assertNotIn(edge, self.graph.relationships)
        self.assertFalse(paper["has_code"])
        self.assertNotIn("code_url", paper)

    def test_implementation_lock_covers_decision_write_and_once_allows_no_mongo(self) -> None:
        self.graph.add("Repository", "R1", url="https://github.com/lab/tool")
        edge = ("Repository", "IMPLEMENTS", "Publication", "R1", "W1")

        def compete(*args: Any, **kwargs: Any) -> dict:
            with self.assertRaises(locks.Busy):
                admin_cli.run(parse("rel", "delete", *edge), self.config, self.db)
            return record_relationship_override(*args, **kwargs)

        with patch("pauk.graph.overrides.record_relationship_override", side_effect=compete):
            admin_cli.run(parse("rel", "add", *edge), self.config, self.db)
        self.assertIn(edge, self.graph.relationships)
        self.assertTrue(self.graph.nodes["Publication", "W1"]["has_code"])
        self.assertIsNone(locks.holder(self.db, GRAPH))
        with locks.held(self.db, GRAPH):
            for args in (("rel", "delete", *edge, "--once"), ("overrides", "undo-rel", *edge)):
                with self.assertRaises(locks.Busy):
                    admin_cli.run(parse(*args), self.config, self.db)
        admin_cli.run(parse("rel", "delete", *edge, "--once"), self.config, None)
        self.assertNotIn(edge, self.graph.relationships)

    def test_undo_repeated_deletion_restores_only_removed_urls_without_an_edge(self) -> None:
        url = "https://github.com/lab/tool"
        self.graph.add("Repository", "R1", url=url)
        edge = ("Repository", "IMPLEMENTS", "Publication", "R1", "W1")
        paper = self.graph.nodes["Publication", "W1"]
        paper.update(has_code=True, code_url=json.dumps([url, "https://github.com/lab/old"]))
        for _ in range(2):
            admin_cli.run(parse("rel", "delete", *edge), self.config, self.db)
        self.assertEqual(json.loads(paper["code_url"]), ["https://github.com/lab/old"])
        added = "https://github.com/lab/new"
        paper.update(title="Revised", code_url=json.dumps([added]))
        admin_cli.run(parse("overrides", "undo-rel", *edge), self.config, self.db)
        self.assertEqual(json.loads(paper["code_url"]), [added, url])
        self.assertEqual(paper["title"], "Revised")
        self.assertTrue(paper["has_code"])
        self.assertNotIn(edge, self.graph.relationships)

    def test_failed_implementation_update_restores_existing_properties(self) -> None:
        self.graph.add("Repository", "R1", url="https://github.com/lab/tool")
        edge = ("Repository", "IMPLEMENTS", "Publication", "R1", "W1")
        self.graph.relationships[edge] = {"note": "previous"}
        with (patch("pauk.graph.overrides.record_relationship_override", side_effect=AutoReconnect("offline")),
              self.assertRaises(AutoReconnect)):
            admin_cli.run(parse("rel", "add", *edge, "--set", "note=new", "--set", "flag=true"),
                          self.config, self.db)
        self.assertEqual(self.graph.relationships[edge], {"note": "previous"})
        self.assertNotIn("code_url", self.graph.nodes["Publication", "W1"])

    def test_undo_of_cli_tombstone_does_not_create_a_missing_implementation(self) -> None:
        self.graph.add("Repository", "R1", url="https://github.com/lab/tool")
        edge = ("Repository", "IMPLEMENTS", "Publication", "R1", "W1")
        admin_cli.run(parse("rel", "delete", *edge), self.config, self.db)
        admin_cli.run(parse("overrides", "undo-rel", *edge), self.config, self.db)
        self.assertNotIn(edge, self.graph.relationships)
        self.assertFalse(self.graph.nodes["Publication", "W1"]["has_code"])
        self.assertNotIn(edge, tombstoned_relationships(self.db))

    def test_legacy_empty_snapshot_requires_evidence_to_restore_an_implementation(self) -> None:
        for repo, snapshot, suggestion, restore in (
            ("R1", {}, None, False),
            ("R2", {}, "reviewed", True),
            ("R3", {"note": "prior"}, None, True),
        ):
            with self.subTest(repo=repo):
                self.graph.add("Repository", repo, url=f"https://github.com/lab/{repo}")
                edge = ("Repository", "IMPLEMENTS", "Publication", repo, "W1")
                row = record_relationship_override(self.db, *edge, snapshot=snapshot, applied_suggestion_id=suggestion)
                self.db[COLLECTION].update_one({"_id": row["_id"]}, {"$unset": {"edge_was_absent": ""}})
                admin_cli.run(parse("overrides", "undo-rel", *edge), self.config, self.db)
                self.assertNotIn(edge, tombstoned_relationships(self.db))
                if restore:
                    self.assertEqual(self.graph.relationships[edge], snapshot)
                else:
                    self.assertNotIn(edge, self.graph.relationships)
                    paper = self.graph.nodes["Publication", "W1"]
                    self.assertFalse(paper.get("has_code"))
                    self.assertNotIn("code_url", paper)

    def test_undo_repeated_deletion_restores_an_edge_without_user_properties(self) -> None:
        self.graph.add("Repository", "R1", url="https://github.com/lab/tool")
        edge = ("Repository", "IMPLEMENTS", "Publication", "R1", "W1")
        self.graph.relationships[edge] = {}
        for _ in range(2):
            admin_cli.run(parse("rel", "delete", *edge), self.config, self.db)
        admin_cli.run(parse("overrides", "undo-rel", *edge), self.config, self.db)
        self.assertIn(edge, self.graph.relationships)
        self.assertTrue(self.graph.nodes["Publication", "W1"]["has_code"])

    def test_undo_after_endpoint_removal_withdraws_only_the_deletion(self) -> None:
        for label, node_id in (("Repository", "R1"), ("Publication", "W2")):
            with self.subTest(label=label):
                repo, paper = ("R1", "W1") if label == "Repository" else ("R2", "W2")
                self.graph.add("Repository", repo, url=f"https://github.com/lab/{repo}")
                self.graph.add("Publication", paper, title="Paper")
                edge = ("Repository", "IMPLEMENTS", "Publication", repo, paper)
                admin_cli.run(parse("rel", "add", *edge), self.config, self.db)
                admin_cli.run(parse("rel", "delete", *edge), self.config, self.db)
                admin_cli.run(parse("node", "delete", label, node_id), self.config, self.db)
                admin_cli.run(parse("overrides", "undo-rel", *edge), self.config, self.db)
                self.assertNotIn(edge, tombstoned_relationships(self.db))
                self.assertIn(edge, claimed_relationships(self.db))
                self.assertNotIn(edge, self.graph.relationships)
                self.assertNotIn((label, node_id), self.graph.nodes)

    def test_linking_claims_the_link(self):
        # Nothing reapplies it - the loader only creates edges, so the link
        # survives publishing on its own. It is written down because a
        # prune has no other way of telling it from an edge the pipeline
        # has stopped making.
        (claim,) = active_overrides(self.db)
        self.assertEqual((claim["kind"], claim["op"]), ("rel", "link"))

    def test_linking_once_claims_nothing(self):
        self.graph.add("Publication", "W2", title="another")
        admin_cli.run(parse("rel", "add", "Person", "AUTHORED", "Publication",
                            "A1", "W2", "--once"), self.config, self.db)
        self.assertEqual([row["target_id"] for row in active_overrides(self.db)], ["W1"])

    def test_once_unlinks_without_remembering(self):
        admin_cli.run(parse("rel", "delete", "Person", "AUTHORED", "Publication", "A1", "W1",
                            "--once"), self.config, self.db)
        self.assertEqual(tombstoned_relationships(self.db), set())

    def test_restoring_a_link_from_the_shell(self):
        admin_cli.run(parse("rel", "delete", "Person", "AUTHORED", "Publication", "A1", "W1"),
                      self.config, self.db)
        admin_cli.run(parse("overrides", "undo-rel", "Person", "AUTHORED", "Publication",
                            "A1", "W1"), self.config, self.db)
        self.assertEqual(tombstoned_relationships(self.db), set())

    def test_restoring_something_never_unlinked_says_so(self):
        with self.assertRaises(SystemExit):
            admin_cli.run(parse("overrides", "undo-rel", "Person", "AUTHORED", "Publication",
                                "A1", "W1"), self.config, self.db)


class PrintingCommandsTest(unittest.TestCase):
    """Commands that mostly print - still worth a run, they touch the graph."""

    def setUp(self):
        self.graph = FakePanelGraph()
        self.graph.add("Person", "A1", name_en="Ivan Petrov")
        self.graph.close = lambda: None
        self.config = Settings()
        patcher = patch("pauk.admin.cli.audited_client", return_value=self.graph)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.db = mongomock.MongoClient()["pauk_test"]

    def test_show_prints_the_node(self):
        with patch("builtins.print") as printed:
            admin_cli.run(parse("node", "show", "Person", "A1"), self.config, self.db)
        self.assertIn("Ivan Petrov", printed.call_args[0][0])

    def test_show_of_a_missing_node_stops_with_a_message(self):
        with self.assertRaises(SystemExit) as caught:
            admin_cli.run(parse("node", "show", "Person", "nobody"), self.config, self.db)
        self.assertIn("does not exist", str(caught.exception))

    def test_create_adds_a_node_the_pipeline_does_not_know(self):
        admin_cli.run(parse("node", "create", "Department", "D1", "--set", "name_en=New lab"),
                      self.config, self.db)
        self.assertEqual(self.graph.nodes[("Department", "D1")]["name_en"], "New lab")

    def test_creating_over_an_existing_node_is_refused(self):
        with self.assertRaises(SystemExit) as caught:
            admin_cli.run(parse("node", "create", "Person", "A1", "--set", "name_en=Someone"),
                          self.config, self.db)
        self.assertIn("already exists", str(caught.exception))

    def test_listing_shows_both_kinds_of_decision(self):
        self.graph.add("Publication", "W1", title="paper")
        admin_cli.run(parse("node", "set", "Person", "A1", "--set", "name_ru=Иванов"),
                      self.config, self.db)
        admin_cli.run(parse("rel", "add", "Person", "AUTHORED", "Publication", "A1", "W1"),
                      self.config, self.db)
        admin_cli.run(parse("rel", "delete", "Person", "AUTHORED", "Publication", "A1", "W1"),
                      self.config, self.db)
        with patch("builtins.print") as printed:
            admin_cli.run(parse("overrides", "list"), self.config, self.db)
        printed_text = " ".join(str(call[0][0]) for call in printed.call_args_list)
        self.assertIn("node:Person:A1", printed_text)
        self.assertIn("unlink", printed_text)

    def test_listing_says_so_when_there_is_nothing(self):
        with patch("builtins.print") as printed:
            admin_cli.run(parse("overrides", "list"), self.config, self.db)
        self.assertIn("no active overrides", printed.call_args[0][0])

    def test_overrides_without_a_database_stops_clearly(self):
        with self.assertRaises(SystemExit) as caught:
            admin_cli.run(parse("overrides", "list"), self.config, None)
        self.assertIn("MongoDB", str(caught.exception))


class DeleteSnapshotTest(unittest.TestCase):
    """`pauk admin node delete` has to record what it removed.

    The panel takes a snapshot, so the command must too: otherwise a record deleted from the terminal can
    only be restored from the feed, which keeps history rather than state and summarises a bulk
    operation without listing a single field.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        self.graph = FakePanelGraph()
        self.graph.add("Person", "A1", name_ru="Иван Петров", name_en="Ivan Petrov")
        self.args = argparse.Namespace(label="Person", id="A1", cascade=False,
                                       once=False, note="")

    def test_the_decision_carries_the_fields(self):
        admin_cli._delete(self.args, self.graph, self.db, "user:roman")
        row = self.db[COLLECTION].find_one({"op": "delete"})
        self.assertEqual(row["snapshot"], {"name_ru": "Иван Петров", "name_en": "Ivan Petrov"})

    def test_the_record_can_be_restored_from_it(self):
        admin_cli._delete(self.args, self.graph, self.db, "user:roman")
        self.assertEqual(decisions.deleted_fields(self.db, "Person", "A1"),
                         {"name_ru": "Иван Петров", "name_en": "Ivan Petrov"})

    def test_nothing_is_recorded_with_once(self):
        self.args.once = True
        admin_cli._delete(self.args, self.graph, self.db, "user:roman")
        self.assertIsNone(self.db[COLLECTION].find_one({"op": "delete"}))

    def test_deleting_what_is_not_there_is_refused_before_the_decision(self):
        self.args.id = "nobody"
        with self.assertRaises(NotFound):
            admin_cli._delete(self.args, self.graph, self.db, "user:roman")
        self.assertIsNone(self.db[COLLECTION].find_one({"op": "delete"}))


class TrimCommandTest(unittest.TestCase):
    """`pauk admin trim`, the only thing that shortens either history."""

    def setUp(self):
        """Stamps relative to today: a fixed date drifts past the cutoff and
        fails the test on a day nobody changed anything."""
        self.db = mongomock.MongoClient()["pauk_test"]
        old = (datetime.now(UTC) - timedelta(days=400)).isoformat()
        recent = (datetime.now(UTC) - timedelta(days=1)).isoformat()
        self.db[REVISIONS].insert_many([
            {"entity_type": "persons", "entity_id": "OLD", "version": 1,
             "snapshot": {}, "replaced_at": old},
            {"entity_type": "persons", "entity_id": "RECENT", "version": 1,
             "snapshot": {}, "replaced_at": recent},
        ])
        self.db[feed.COLLECTION].insert_many([
            {"timestamp": old, "actor": "pipeline", "source": "publish",
             "operation": "upsert_nodes", "entity_type": "Person", "entity_id": "OLD",
             "change_kind": "updated", "diff": {}},
            {"timestamp": recent, "actor": "user:roman", "source": "admin-ui",
             "operation": "upsert_nodes", "entity_type": "Person", "entity_id": "RECENT",
             "change_kind": "updated", "diff": {}},
        ])

    def run_trim(self, *argv):
        printed = []
        with patch("builtins.print", lambda *words: printed.append(" ".join(map(str, words)))):
            admin_cli.run(parse("trim", *argv), Settings(), self.db)
        return "\n".join(printed)

    def versions(self):
        return sorted(row["entity_id"] for row in self.db[REVISIONS].find())

    def test_it_counts_without_being_asked_to_delete(self):
        said = self.run_trim("--keep-days", "30")
        self.assertIn("--apply", said)
        self.assertEqual(feed.count(self.db), 2)
        self.assertEqual(self.versions(), ["OLD", "RECENT"])

    def test_it_deletes_when_asked(self):
        self.run_trim("--keep-days", "30", "--apply")
        self.assertEqual(feed.count(self.db), 1)
        (left,) = feed.entries(self.db)
        self.assertEqual(left["entity_id"], "RECENT")

    def test_it_shortens_the_archive_of_replaced_rows_too(self):
        # Both histories grow for the same reason and are cut on the same
        # schedule; two commands would mean remembering the second one.
        self.run_trim("--keep-days", "30", "--apply")
        self.assertEqual(self.versions(), ["RECENT"])

    def test_it_never_opens_a_graph_connection(self):
        # The feed is a Mongo collection. Reaching for Neo4j to trim it
        # would make the command fail wherever the graph happens to be down.
        with patch.object(admin_cli, "audited_client",
                          side_effect=AssertionError("the graph was opened")):
            self.run_trim("--keep-days", "30", "--apply")
        self.assertEqual(feed.count(self.db), 1)


class AdditiveOverridesCliTest(unittest.TestCase):
    def test_undo_url_deletion_after_an_approved_repository_moves_to_that_url(self) -> None:
        from tests.unit.test_admin_nodes import FakePanelGraph

        graph = FakePanelGraph()
        db = mongomock.MongoClient()["pauk_cli_mention_move"]
        triple = ("Publication", "MENTIONS_LINK", "Repository")
        url = "https://github.com/org/deleted"
        record_relationship_override(db, *triple, "W1", "https://github.com/org/old", op="link", mention_repository_id="R1")
        record_relationship_override(db, *triple, "W1", url)
        graph.add("Repository", "R1", url=url)
        admin_cli._run_overrides(parse("overrides", "undo-rel", *triple, "W1", url), graph, db)
        self.assertEqual(tombstoned_relationships(db), set())
        self.assertEqual(claimed_relationships(db), {(*triple, "W1", "R1")})

    def test_delete_mention_by_id_cannot_overwrite_a_claim_without_removing_the_edge(self) -> None:
        from tests.unit.test_admin_nodes import FakePanelGraph

        graph = FakePanelGraph()
        graph.add("Publication", "W1")
        url = "https://github.com/org/repo"
        graph.add("Repository", "R1", url=url)
        db = mongomock.MongoClient()["pauk_cli_mention_key"]
        triple = ("Publication", "MENTIONS_LINK", "Repository")
        graph.relationships[*triple, "W1", url] = {"manual_evidence": ["approved"]}
        claim = record_relationship_override(db, *triple, "W1", url, op="link", mention_repository_id="R1")
        with self.assertRaisesRegex(SystemExit, "URL"):
            admin_cli._run_relationship(parse("rel", "delete", *triple, "W1", "R1"), graph, db, "editor")
        self.assertEqual(active_overrides(db), [claim])
        self.assertEqual(graph.relationships[*triple, "W1", url]["manual_evidence"], ["approved"])

    def test_undo_automatic_mention_after_the_repository_disappears(self) -> None:
        from tests.unit.test_admin_nodes import FakePanelGraph

        graph = FakePanelGraph()
        graph.add("Publication", "W1")
        db = mongomock.MongoClient()["pauk_cli_mention_undo"]
        triple = ("Publication", "MENTIONS_LINK", "Repository")
        url = "https://github.com/org/deleted"
        for target in ("R1", url):
            record_relationship_override(db, *triple, "W1", url, mention_repository_id="R1", snapshot={"context": ["auto"]})
            admin_cli._run_overrides(parse("overrides", "undo-rel", *triple, "W1", target), graph, db)
            self.assertEqual(tombstoned_relationships(db), set())
            self.assertEqual(graph.relationships, {})

    def test_pdf_undo_respects_graph_lock_without_blocking_ordinary_decisions(self) -> None:
        from pauk.graph.overrides import SET, record_override

        db = mongomock.MongoClient()["pauk_cli_pdf_undo"]
        record_override(db, "Publication", "W1", SET, append_fields={"pdf_urls": ["https://example.org/p.pdf"]})
        record_override(db, "Publication", "W2", SET, {"title": "Title"})
        undo = parse("overrides", "undo", "Publication", "W1")
        with locks.held(db, GRAPH):
            with self.assertRaises(locks.Busy):
                admin_cli._run_overrides(undo, None, db)
            admin_cli._run_overrides(parse("overrides", "undo", "Publication", "W2"), None, db)
        self.assertEqual([row["target_id"] for row in active_overrides(db)], ["W1"])
        admin_cli._run_overrides(undo, None, db)
        self.assertEqual(active_overrides(db), [])
        with locks.held(db, GRAPH), self.assertRaisesRegex(SystemExit, "no override recorded"):
            admin_cli._run_overrides(undo, None, db)

    def test_undo_cannot_withdraw_a_pdf_added_after_the_lock_check(self) -> None:
        from pauk.graph.overrides import SET, deactivate_override, record_override

        db = mongomock.MongoClient()["pauk_cli_pdf_changed"]
        record_override(db, "Publication", "W1", SET, {"title": "Title"})
        url = "https://example.org/new.pdf"

        def add_pdf(*args: Any, **kwargs: Any) -> bool:
            record_override(db, "Publication", "W1", SET, append_fields={"pdf_urls": [url]})
            return deactivate_override(*args, **kwargs)

        with (
            patch.object(admin_cli, "deactivate_override", side_effect=add_pdf),
            self.assertRaisesRegex(SystemExit, "override changed"),
        ):
            admin_cli._run_overrides(parse("overrides", "undo", "Publication", "W1"), None, db)
        decision, = active_overrides(db)
        self.assertEqual(decision["append_fields"]["pdf_urls"], [url])

    def test_overrides_list_formats_append_fields(self) -> None:
        from pauk.graph.overrides import SET, record_override

        db = mongomock.MongoClient()["pauk_cli_append_test"]
        record_override(
            db,
            "Publication",
            "W1",
            SET,
            actor="user:roman",
            append_fields={"pdf_urls": ["https://arxiv.org/pdf/2501.00001.pdf"]},
        )
        printed = []
        with patch("builtins.print", lambda *words: printed.append(" ".join(map(str, words)))):
            admin_cli._run_overrides(parse("overrides", "list"), None, db)
        output = "\n".join(printed)
        self.assertIn("pdf_urls+=['https://arxiv.org/pdf/2501.00001.pdf']", output)
