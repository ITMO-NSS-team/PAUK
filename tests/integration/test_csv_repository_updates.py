"""CSV repository postconditions against an isolated Neo4j container."""

import csv
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pauk.graph.client import Neo4jClient
from pauk.graph.csv_loader import load_csv_dir, load_relationships_from_csv
from pauk.graph.schema import create_constraints

try:
    from testcontainers.community.neo4j import Neo4jContainer
except ImportError:
    Neo4jContainer = None


class CsvRepositoryUpdatesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if Neo4jContainer is None:
            raise unittest.SkipTest("testcontainers is not installed")
        cls.container = Neo4jContainer(image="neo4j:5-community", password="csv-integration-password")
        try:
            cls.container.start()
        except Exception as exc:
            if os.environ.get("CI"):
                raise
            raise unittest.SkipTest(f"could not start an isolated Neo4j container: {exc}") from exc
        cls.addClassCleanup(cls.container.stop)
        cls.client = Neo4jClient(
            cls.container.get_connection_url(), cls.container.username, "csv-integration-password",
        )
        cls.addClassCleanup(cls.client.close)
        create_constraints(cls.client)

    def setUp(self):
        with self.client.driver.session() as session:
            session.run("MATCH (n) DETACH DELETE n").consume()

    def test_publications_without_names_use_one_batch(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "works_nodes.csv"
            with path.open("w", encoding="utf-8", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(["id", "labels", "properties"])
                writer.writerows((f"W{i}", "Publication", '{"title":"Paper"}') for i in range(250))
            with patch.object(self.client, "upsert_nodes_batch", wraps=self.client.upsert_nodes_batch) as batch:
                report = load_csv_dir(self.client, path.parent)
        self.assertEqual((report.nodes_loaded, report.nodes_skipped), (250, 0))
        batch.assert_called_once()
        with self.client.driver.session() as session:
            count = session.run("MATCH (:Publication {title: 'Paper'}) RETURN count(*) AS n").single()["n"]
        self.assertEqual(count, 250)

    def test_invalid_partial_row_cannot_borrow_a_later_name_from_the_same_batch(self):
        self.client.upsert_nodes_batch("Repository:Reviewed", [("old", {
            "description": "Original", "url": "https://example.org/old",
        })])
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "reviewed_nodes.csv"
            with path.open("w", encoding="utf-8", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(["id", "labels", "properties"])
                writer.writerows([
                    ("old", "Reviewed", '{"summary":"Reject before repair"}'),
                    ("old", "Reviewed", '{"name":"Fixed"}'),
                    ("old", "Reviewed", '{"description":"Updated"}'),
                    ("other", "Reviewed", '{"name":false}'),
                    ("old", "Reviewed", '{"name":null,"marker":"Reject explicit clear"}'),
                ])
            report = load_csv_dir(self.client, path.parent)
        self.assertEqual((report.nodes_loaded, report.nodes_skipped), (3, 2))
        self.assertEqual([(issue["line"], issue["id"]) for issue in report.issues], [(2, "old"), (6, "old")])
        stored = self.client.fetch_node_properties("Repository", "old")
        self.assertEqual((stored["name"], stored["description"]), ("Fixed", "Updated"))
        self.assertNotIn("summary", stored)
        self.assertNotIn("marker", stored)
        self.assertIs(self.client.fetch_node_properties("Reviewed", "other")["name"], False)

    def test_partial_update_preserves_name_other_fields_and_relationships(self):
        self.client.upsert_nodes_batch("Repository:Reviewed", [("R1", {
            "name": " Kept ", "url": "https://github.com/org/repo", "description": "Before",
        })])
        self.client.upsert_nodes_batch("Publication", [("W1", {"title": "Paper"})])
        self.client.upsert_relationships_batch("Repository", "Publication", "IMPLEMENTS", [("R1", "W1", {})])
        before = self.client.fetch_node_properties("Repository", "R1")
        self.client.upsert_csv_node("Reviewed:Repository", "R1", {
            "id": "R2", "created_at": "bad", "updated_at": "bad", "description": "After",
        })
        after = self.client.fetch_node_properties("Repository", "R1")
        for field in ("id", "name", "url", "created_at"):
            self.assertEqual(after[field], before[field])
        self.assertEqual(after["description"], "After")
        self.assertNotIn("__pauk_edit_lock", after)
        self.assertIsNone(self.client.fetch_node_properties("Repository", "R2"))
        self.assertEqual(len(self.client.fetch_node_relationships("Repository", "R1")), 1)

    def test_omitted_name_cannot_create_a_node(self):
        with self.assertRaisesRegex(ValueError, "Repository.name"):
            self.client.upsert_csv_node("Repository", "R1", {"description": "After"})
        self.assertIsNone(self.client.fetch_node_properties("Repository", "R1"))

    def test_omitted_name_does_not_borrow_a_name_from_a_different_label_match(self):
        self.client.upsert_nodes_batch("Repository", [("R1", {"name": "Existing"})])
        with self.assertRaisesRegex(ValueError, "Repository.name"):
            self.client.upsert_csv_node("Repository:Reviewed", "R1", {"description": "After"})
        self.assertIsNone(self.client.fetch_node_properties("Repository:Reviewed", "R1"))
        self.assertEqual(self.client.fetch_node_properties("Repository", "R1")["name"], "Existing")

    def test_invalid_explicit_names_preserve_the_entire_existing_node(self):
        self.client.upsert_nodes_batch("Repository", [("R1", {"name": "Existing", "description": "Before"})])
        before = self.client.fetch_node_properties("Repository", "R1")
        for name in (None, "", " \t", 0):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "Repository.name"):
                self.client.upsert_csv_node("Repository", "R1", {"name": name, "description": "After"})
            self.assertEqual(self.client.fetch_node_properties("Repository", "R1"), before)

    def test_legacy_missing_name_rejects_partial_update_then_accepts_repair(self):
        self.client.upsert_nodes_batch("Repository", [("R1", {
            "description": "Before", "url": "https://example.org/repo",
        })])
        before = self.client.fetch_node_properties("Repository", "R1")
        with self.assertRaisesRegex(ValueError, "Repository.name"):
            self.client.upsert_csv_node("Repository", "R1", {"description": "After"})
        self.assertEqual(self.client.fetch_node_properties("Repository", "R1"), before)
        self.client.upsert_csv_node("Repository", "R1", {"name": "Repaired"})
        self.client.upsert_csv_node("Repository", "R1", {"description": "After"})
        after = self.client.fetch_node_properties("Repository", "R1")
        self.assertEqual(after["name"], "Repaired")
        self.assertEqual(after["description"], "After")

    def test_create_then_partial_update_uses_the_created_name(self):
        self.client.upsert_csv_node("Repository", "R1", {"name": "Created", "url": "https://example.org/repo"})
        self.client.upsert_csv_node("Repository", "R1", {"description": "After"})
        after = self.client.fetch_node_properties("Repository", "R1")
        self.assertEqual(after["name"], "Created")
        self.assertEqual(after["description"], "After")

    def test_secondary_label_name_update_obeys_repository_postcondition(self):
        self.client.upsert_nodes_batch("Repository:Reviewed", [("R1", {
            "name": "Keep", "description": "Before", "url": "https://example.org/repo",
        })])
        before = self.client.fetch_node_properties("Repository", "R1")
        for name in (None, "", 42):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "Repository.name"):
                self.client.upsert_csv_node("Reviewed", "R1", {"name": name, "description": "After"})
            self.assertEqual(self.client.fetch_node_properties("Repository", "R1"), before)
        self.client.upsert_csv_node("Reviewed", "R1", {"name": "New"})
        self.assertEqual(self.client.fetch_node_properties("Repository", "R1")["name"], "New")

    def test_ambiguous_secondary_label_match_rolls_back_both_nodes(self):
        self.client.upsert_nodes_batch("Repository:Reviewed", [("same", {"name": "Repository"})])
        self.client.upsert_nodes_batch("Person:Reviewed", [("same", {"name": "Person"})])
        before = [self.client.fetch_node_properties(label, "same") for label in ("Repository", "Person")]
        with self.assertRaisesRegex(ValueError, "more than one node"):
            self.client.upsert_csv_node("Reviewed", "same", {"name": "Wrong"})
        self.assertEqual([self.client.fetch_node_properties(label, "same") for label in ("Repository", "Person")], before)

    def test_mixed_directory_import_continues_and_counts_missing_relationships(self):
        self.client.upsert_nodes_batch("Repository", [("R-existing", {
            "name": "Existing", "description": "Before", "url": "https://github.com/org/existing",
        })])
        before = self.client.fetch_node_properties("Repository", "R-existing")
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            node_fields = ["id", "labels", "properties"]
            edge_fields = ["start_id", "end_id", "src_label", "tgt_label", "type", "properties"]

            def write(filename, fields, rows):
                with (directory / filename).open("w", encoding="utf-8", newline="") as stream:
                    writer = csv.writer(stream)
                    writer.writerow(fields)
                    writer.writerows(rows)

            write("a_nodes.csv", node_fields, [
                ("R-new", "Repository", json.dumps({"name": "New", "url": "https://example.org/new"})),
                ("R-bad-json", "Repository", "{broken"),
                ("R-missing", "Repository", json.dumps({"description": "No name"})),
                ("R-existing", "Repository", json.dumps({"description": "After"})),
                ("R-existing", "Repository", json.dumps({"name": None, "description": "Rejected"})),
            ])
            write("z_nodes.csv", node_fields, [("W1", "Publication", json.dumps({"title": "Paper"}))])
            write("a_rels.csv", edge_fields, [
                ("R-new", "W1", "Repository", "Publication", "IMPLEMENTS", "{}"),
                ("R-missing", "W1", "Repository", "Publication", "IMPLEMENTS", "{}"),
                ("R-new", "W1", "Repository", "Publication", "IMPLEMENTS", "{broken"),
            ])
            write("z_rels.csv", edge_fields, [
                ("R-existing", "W1", "Repository", "Publication", "IMPLEMENTS", "{}"),
            ])
            report = load_csv_dir(self.client, directory)

        self.assertEqual((report.nodes_loaded, report.nodes_skipped), (3, 3))
        self.assertEqual((report.relationships_loaded, report.relationships_skipped), (2, 2))
        self.assertEqual(len(report.issues), 5)
        after = self.client.fetch_node_properties("Repository", "R-existing")
        self.assertEqual(after["description"], "After")
        for name in ("name", "url", "created_at"):
            self.assertEqual(after[name], before[name])
        self.assertIsNone(self.client.fetch_node_properties("Repository", "R-bad-json"))
        self.assertIsNone(self.client.fetch_node_properties("Repository", "R-missing"))
        self.assertEqual(len(self.client.fetch_node_relationships("Publication", "W1")), 2)

    def test_secondary_label_import_checks_existing_repository_name(self):
        self.client.upsert_nodes_batch("Repository:Reviewed", [("R1", {
            "description": "Before", "url": "https://example.org/repo",
        })])
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            with (directory / "a_nodes.csv").open("w", encoding="utf-8", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(["id", "labels", "properties"])
                writer.writerows([
                    ("R1", "Reviewed", json.dumps({"description": "Rejected"})),
                    ("R1", "Reviewed", json.dumps({"name": "Repaired"})),
                    ("R1", "Reviewed", json.dumps({"description": "After"})),
                ])
            report = load_csv_dir(self.client, directory)
        self.assertEqual((report.nodes_loaded, report.nodes_skipped), (2, 1))
        self.assertEqual(report.issues[0]["line"], 2)
        self.assertEqual(report.issues[0]["id"], "R1")
        stored = self.client.fetch_node_properties("Repository", "R1")
        self.assertEqual((stored["name"], stored["description"]), ("Repaired", "After"))

    def test_edge_import_reports_ambiguous_missing_and_valid_rows_separately(self):
        self.client.upsert_nodes_batch("Person:Reviewed", [("shared", {})])
        self.client.upsert_nodes_batch("Organization:Reviewed", [("shared", {})])
        self.client.upsert_nodes_batch("Person", [("P1", {})])
        self.client.upsert_nodes_batch("Publication", [("W1", {})])
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            with (directory / "a_rels.csv").open("w", encoding="utf-8", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(["start_id", "end_id", "src_label", "tgt_label", "type", "properties"])
                writer.writerows([
                    ("shared", "W1", "Reviewed", "Publication", "AUTHORED", "{}"),
                    ("missing", "W1", "Reviewed", "Publication", "AUTHORED", "{}"),
                    ("P1", "W1", "Person", "Publication", "AUTHORED", "{}"),
                ])
            report = load_csv_dir(self.client, directory)
        self.assertEqual((report.relationships_loaded, report.relationships_skipped), (1, 2))
        self.assertEqual([(row["line"], row["id"]) for row in report.issues],
                         [(2, "shared->W1"), (3, "missing->W1")])
        self.assertEqual(len(self.client.fetch_node_relationships("Publication", "W1")), 1)

    def test_constraint_conflict_does_not_block_next_csv_file(self):
        self.client.upsert_nodes_batch("Repository", [("R1", {"name": "Before"})])
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            for filename, rows in (
                ("a_nodes.csv", [("R1", "Repository:Reviewed", json.dumps({"name": "Conflict"}))]),
                ("z_nodes.csv", [("R2", "Repository", json.dumps({"name": "Valid", "url": "https://example.org/R2"}))]),
            ):
                with (directory / filename).open("w", encoding="utf-8", newline="") as stream:
                    writer = csv.writer(stream)
                    writer.writerow(["id", "labels", "properties"])
                    writer.writerows(rows)
            report = load_csv_dir(self.client, directory)
        self.assertEqual((report.nodes_loaded, report.nodes_skipped), (1, 1))
        self.assertEqual((report.issues[0]["line"], report.issues[0]["id"]), (2, "R1"))
        self.assertEqual(self.client.fetch_node_properties("Repository", "R1")["name"], "Before")
        self.assertEqual(self.client.fetch_node_properties("Repository", "R2")["name"], "Valid")

    def test_authorship_aggregation_survives_label_and_batch_boundaries(self):
        self.client.upsert_nodes_batch("Person:Reviewed:Shared", [("P1", {})])
        self.client.upsert_nodes_batch("External:Shared", [("P1", {})])
        self.client.upsert_nodes_batch("Person:External", [("P2", {})])
        self.client.upsert_nodes_batch("Publication:Paper", [("W1", {})])
        fields = ["start_id", "end_id", "src_label", "tgt_label", "type", "properties"]

        def row(source, labels, target_labels, **properties):
            return source, "W1", labels, target_labels, "AUTHORED", json.dumps(properties)

        def read_edges():
            with self.client.driver.session() as session:
                return session.run("""
                    MATCH (p)-[r:AUTHORED]->(:Publication)
                    RETURN p:Reviewed AS reviewed, p.id, r.is_corresponding, r.position,
                           r.institution_rors, r.institution_source_person_id
                    ORDER BY reviewed, p.id
                """).values()

        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "authors.csv"
            for batch_size in (1, 2, 2000):
                with self.subTest(batch_size=batch_size):
                    with path.open("w", encoding="utf-8", newline="") as stream:
                        writer = csv.writer(stream)
                        writer.writerow(fields)
                        writer.writerows([
                            row("P1", "Person:Reviewed", "Publication", is_corresponding=True,
                                position=1, institution_rors=["r1"], institution_source_person_id="one"),
                            row("P2", "Person:External", "Publication", is_corresponding=False),
                            row("P1", "External", "Paper", is_corresponding=False),
                            row("P1", "Shared", "Paper", is_corresponding=True, institution_rors=["untrusted"]),
                            row("P1", "Reviewed", "Paper", is_corresponding=False,
                                position=3, institution_rors=["r2"], institution_source_person_id="two"),
                        ])
                    report = load_relationships_from_csv(self.client, str(path), batch_size)
                    self.assertEqual((report.relationships_loaded, report.relationships_skipped), (4, 1))
                    self.assertEqual(report.issues[0]["reason"], "ambiguous endpoints")
                    self.assertEqual(read_edges(), [
                        [False, "P1", False, None, None, None], [False, "P2", False, None, None, None],
                        [True, "P1", True, 3, ["r1", "r2"], None],
                    ])
                    with path.open("w", encoding="utf-8", newline="") as stream:
                        writer = csv.writer(stream)
                        writer.writerow(fields)
                        writer.writerow(row("P1", "Reviewed", "Paper", is_corresponding=False,
                                            position=4, institution_rors=["corrected"]))
                    load_relationships_from_csv(self.client, str(path), batch_size)
                    self.assertEqual(read_edges()[-1], [True, "P1", False, 4, ["corrected"], None])

    def test_interleaved_authored_rows_combine_and_later_file_can_correct(self):
        self.client.upsert_nodes_batch("Person:Reviewed", [("P1", {})])
        self.client.upsert_nodes_batch("Publication", [("W1", {})])
        self.client.upsert_nodes_batch("Repository", [("R1", {"name": "Repo"})])
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "a_rels.csv"
            fields = ["start_id", "end_id", "src_label", "tgt_label", "type", "properties"]
            authored = ("P1", "W1", "Person", "Publication", "AUTHORED")
            with path.open("w", encoding="utf-8", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(fields)
                writer.writerows([
                    (*authored, '{"is_corresponding":true,"position":1}'),
                    ("R1", "W1", "Repository", "Publication", "IMPLEMENTS", "{}"),
                    (*authored, '{"is_corresponding":false,"position":2}'),
                ])
            for _ in range(2):
                report = load_csv_dir(self.client, path.parent)
                self.assertEqual((report.relationships_loaded, report.relationships_skipped), (3, 0))
                with self.client.driver.session() as session:
                    flags = session.run("MATCH ()-[r:AUTHORED]->() RETURN r.is_corresponding, r.position").values()
                    self.assertEqual(flags, [[True, 2]])

            with path.open("w", encoding="utf-8", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(fields)
                writer.writerow((*authored, '{"is_corresponding":false}'))
            load_csv_dir(self.client, path.parent)
            with self.client.driver.session() as session:
                self.assertEqual(session.run("MATCH ()-[r:AUTHORED]->() RETURN r.is_corresponding").value(), [False])

            with path.open("w", encoding="utf-8", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(fields)
                for src_label, position in (("Person", 1), ("Reviewed", 2), ("Person", 3)):
                    writer.writerow(("P1", "W1", src_label, "Publication", "AUTHORED",
                                     json.dumps({"position": position})))
            load_csv_dir(self.client, path.parent)
            with self.client.driver.session() as session:
                self.assertEqual(session.run("MATCH ()-[r:AUTHORED]->() RETURN r.position").value(), [3])

    def test_parallel_edges_count_input_rows_and_continue_to_next_file(self):
        with self.client.driver.session() as session:
            session.run("CREATE (a:Person:Reviewed {id:'P1'}), (b:Publication {id:'W1'}), "
                        "(:Person:Reviewed {id:'shared'}), (:Organization:Reviewed {id:'shared'}), "
                        "(a)-[:AUTHORED]->(b), (a)-[:AUTHORED]->(b)").consume()
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            fields = ["start_id", "end_id", "src_label", "tgt_label", "type", "properties"]
            for filename, rows in (
                ("a_rels.csv", [
                    ("P1", "W1", "Reviewed", "Publication", "AUTHORED", '{"position":4}'),
                    ("missing", "W1", "Reviewed", "Publication", "AUTHORED", "{}"),
                    ("shared", "W1", "Reviewed", "Publication", "AUTHORED", "{}"),
                    ("P1", "W1", "Reviewed", "Publication", "AUTHORED", '{"position":5}'),
                ]),
                ("b_rels.csv", [("P1", "W1", "Person", "Publication", "IMPLEMENTS", "{}")]),
            ):
                with (directory / filename).open("w", encoding="utf-8", newline="") as stream:
                    writer = csv.writer(stream)
                    writer.writerow(fields)
                    writer.writerows(rows)
            report = load_csv_dir(self.client, directory)
        self.assertEqual((report.relationships_loaded, report.relationships_skipped), (3, 2))
        self.assertEqual([(issue["line"], issue["reason"]) for issue in report.issues],
                         [(3, "missing endpoints"), (4, "ambiguous endpoints")])
        with self.client.driver.session() as session:
            self.assertEqual(session.run("MATCH ()-[r:AUTHORED]->() RETURN r.position").value(), [5, 5])
            self.assertEqual(session.run("MATCH ()-[r:IMPLEMENTS]->() RETURN count(r)").single()[0], 1)


    def test_bad_url_in_batch_skips_one_row_and_replays_its_neighbors_in_order(self):
        self.client.upsert_csv_node("Repository", "owner", {"name": "Owner", "url": "reserved"})
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "repos_nodes.csv"
            with path.open("w", encoding="utf-8", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(["id", "labels", "properties"])
                writer.writerows([
                    ("R1", "Repository", '{"name":"First","description":"Kept","url":"https://example.org/R1"}'),
                    ("R2", "Repository", '{"name":"Bad","url":"reserved"}'),
                    ("R1", "Repository", '{"name":"Last","id":"wrong"}'),
                    ("R3", "Repository", '{"name":"End","url":"https://example.org/R3"}'),
                ])
            report = load_csv_dir(self.client, path.parent)
        self.assertEqual((report.nodes_loaded, report.nodes_skipped), (3, 1))
        self.assertEqual([(i["id"], i["line"]) for i in report.issues], [("R2", 3)])
        node = self.client.fetch_node_properties("Repository", "R1")
        self.assertEqual((node["id"], node["name"], node["description"]), ("R1", "Last", "Kept"))
        self.assertIsNone(self.client.fetch_node_properties("Repository", "R2"))
        self.assertEqual(self.client.fetch_node_properties("Repository", "R3")["name"], "End")

    def test_ambiguous_named_row_rolls_back_without_overwriting_either_node(self):
        for label in ("Person", "Organization"):
            self.client.upsert_nodes_batch(label + ":Reviewed", [("shared", {"name": label})])
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "reviewed_nodes.csv"
            with path.open("w", encoding="utf-8", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(["id", "labels", "properties"])
                writer.writerows([
                    ("unique", "Reviewed", '{"name":"Before"}'),
                    ("shared", "Reviewed", '{"name":"Wrong"}'),
                    ("unique", "Reviewed", '{"name":"After"}'),
                ])
            report = load_csv_dir(self.client, path.parent)
        self.assertEqual((report.nodes_loaded, report.nodes_skipped), (2, 1))
        self.assertEqual([(i["id"], i["line"]) for i in report.issues], [("shared", 3)])
        for label in ("Person", "Organization"):
            self.assertEqual(self.client.fetch_node_properties(label, "shared")["name"], label)
        self.assertEqual(self.client.fetch_node_properties("Reviewed", "unique")["name"], "After")

    def test_bad_authorship_types_do_not_change_evidence_or_block_following_files(self):
        self.client.upsert_nodes_batch("Person:Reviewed", [("P", {}), ("other", {})])
        self.client.upsert_nodes_batch("Publication", [("W", {})])
        self.client.upsert_relationships_batch("Person", "Publication", "AUTHORED", [
            ("P", "W", {"is_corresponding": False, "institution_rors": ["original"]}),
        ])
        invalid = [
            {"institution_rors": 123}, {"institution_rors": "ror"},
            {"institution_rors": [1]}, {"institution_rors": [False]},
            {"is_corresponding": "false"}, {"is_corresponding": 1},
            {"institution_source_id": ["source"]}, {"institution_source_person_id": False},
        ]
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            for name, rows in (
                ("a_rels.csv", [("P", props) for props in invalid]),
                ("z_rels.csv", [("other", {"is_corresponding": True, "institution_rors": ["valid"]})]),
            ):
                with (directory / name).open("w", encoding="utf-8", newline="") as stream:
                    writer = csv.writer(stream)
                    writer.writerow(["start_id", "end_id", "src_label", "tgt_label", "type", "properties"])
                    for person, props in rows:
                        writer.writerow([person, "W", "Person", "Publication", "AUTHORED", json.dumps(props)])
            report = load_csv_dir(self.client, directory)
        self.assertEqual((report.relationships_loaded, report.relationships_skipped), (1, len(invalid)))
        self.assertEqual([issue["line"] for issue in report.issues], list(range(2, len(invalid) + 2)))
        with self.client.driver.session() as session:
            actual = session.run("""
                MATCH (p:Person)-[r:AUTHORED]->(:Publication {id:'W'})
                RETURN p.id, r.is_corresponding, r.institution_rors ORDER BY p.id
            """).values()
        self.assertEqual(actual, [["P", False, ["original"]], ["other", True, ["valid"]]])

    def test_invalid_urls_roll_back_secondary_label_rows_without_borrowing_later_values(self):
        self.client.upsert_nodes_batch("Repository:Reviewed", [("R", {"name": "Kept"})])
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "repositories_nodes.csv"
            with path.open("w", encoding="utf-8", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(["id", "labels", "properties"])
                rows = [
                    ("R", "Reviewed", {"description": "Reject before repair"}),
                    ("R", "Reviewed", {"url": "https://example.org/R"}),
                    ("R", "Reviewed", {"description": "After"}),
                ]
                rows.extend(("R", "Reviewed", {"url": value, "name": "Must not replace"})
                            for value in (None, "", "  ", 123, True))
                rows.append(("new", "Repository", {"name": "New", "url": "https://example.org/new"}))
                writer.writerows((key, labels, json.dumps(props)) for key, labels, props in rows)
            report = load_csv_dir(self.client, path.parent)
        self.assertEqual((report.nodes_loaded, report.nodes_skipped), (3, 6))
        stored = self.client.fetch_node_properties("Repository", "R")
        self.assertEqual((stored["name"], stored["url"], stored["description"]),
                         ("Kept", "https://example.org/R", "After"))
        self.assertIsNotNone(self.client.fetch_node_properties("Repository", "new"))

    def test_repository_url_required_for_new_nodes_but_not_for_unrelated_node_types(self):
        for value in (None, "", "  ", 0, False):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "Repository.url"):
                self.client.upsert_csv_node("Repository", "new", {"name": "Named", "url": value})
            self.assertIsNone(self.client.fetch_node_properties("Repository", "new"))
        with self.assertRaisesRegex(ValueError, "Repository.url"):
            self.client.upsert_csv_node("Repository", "new", {"name": "Named"})
        self.client.upsert_csv_node("Reviewed", "other", {"name": "Named"})
        self.assertIsNotNone(self.client.fetch_node_properties("Reviewed", "other"))


if __name__ == "__main__":
    unittest.main()
