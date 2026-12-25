"""Malformed authored rows must not corrupt evidence or abort a directory import."""

import csv
import json
import tempfile
import unittest
from pathlib import Path

from pauk.graph.csv_loader import load_csv_dir, load_relationships_from_csv
from tests.unit.test_csv_repository_names import MemoryGraph


class CsvAuthorshipValidationTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.graph = MemoryGraph()
        self.graph.upsert_nodes_batch("Person", [("P", {}), ("other", {})])
        self.graph.upsert_nodes_batch("Publication", [("W", {})])
        self.graph.upsert_relationships_batch("Person", "Publication", "AUTHORED", [
            ("P", "W", {"is_corresponding": False, "institution_rors": ["original"]}),
        ])

    def write(self, name, rows):
        path = self.directory / name
        with path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["start_id", "end_id", "src_label", "tgt_label", "type", "properties"])
            for person, properties in rows:
                writer.writerow([person, "W", "Person", "Publication", "AUTHORED", json.dumps(properties)])
        return path

    def test_bad_evidence_is_rejected_before_it_can_contaminate_following_rows(self):
        invalid = [
            {"institution_rors": 123}, {"institution_rors": "ror"},
            {"institution_rors": [1]}, {"institution_rors": [False]},
            {"is_corresponding": "false"}, {"is_corresponding": 0},
            {"is_corresponding": []}, {"is_corresponding": [False]},
            {"institution_source_id": 1}, {"institution_source_person_id": ["P"]},
        ]
        path = self.write("a_rels.csv", [("P", {"note": "Must not save", **props}) for props in invalid])
        self.write("z_rels.csv", [("other", {"is_corresponding": True, "institution_rors": ["later"]})])
        report = load_csv_dir(self.graph, self.directory)
        self.assertEqual((report.relationships_loaded, report.relationships_skipped), (1, len(invalid)))
        self.assertEqual(self.graph.edges["Person", "P", "AUTHORED", "Publication", "W"], {
            "is_corresponding": False, "institution_rors": ["original"],
        })
        self.assertTrue(self.graph.edges["Person", "other", "AUTHORED", "Publication", "W"]["is_corresponding"])
        self.assertEqual([issue["line"] for issue in report.issues], list(range(2, len(invalid) + 2)))
        self.assertTrue(all(issue["file"] == str(path) and issue["id"] == "P->W" for issue in report.issues))

    def test_empty_and_nullable_evidence_remains_valid(self):
        path = self.write("valid_rels.csv", [
            ("P", {"is_corresponding": False, "institution_rors": [], "institution_source_id": None}),
            ("other", {"is_corresponding": None, "institution_rors": None, "institution_source_person_id": "P"}),
        ])
        report = load_relationships_from_csv(self.graph, str(path), batch_size=1)
        self.assertEqual((report.relationships_loaded, report.relationships_skipped), (2, 0))


if __name__ == "__main__":
    unittest.main()
