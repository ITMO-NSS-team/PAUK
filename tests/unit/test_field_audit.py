import copy
import unittest

from pauk.graph.field_audit import audit_snapshot


class FieldAuditTest(unittest.TestCase):
    def test_null_blank_and_whitespace_names_are_reported_without_mutation(self):
        snapshot = {"repositories": [
            {"id": f"R{i}", "name": value, "url": "https://github.com/org/repo"}
            for i, value in enumerate((None, "", " \t\n"))
        ]}
        before = copy.deepcopy(snapshot)
        report = audit_snapshot(snapshot)
        self.assertEqual(len(report["findings"]), 3)
        self.assertTrue(all(row["status"] == "empty" for row in report["findings"]))
        self.assertEqual(snapshot, before)
        self.assertEqual(report["writes"], 0)

    def test_unexported_field_is_not_claimed_to_be_empty_in_graph(self):
        report = audit_snapshot({"persons": [{"id": "P1"}]})
        self.assertEqual(report["findings"][0]["status"], "not_exported")
        self.assertEqual(report["coverage"]["repositories"]["status"], "not_exported")

    def test_optional_fields_and_missing_translation_are_not_errors(self):
        report = audit_snapshot({
            "repositories": [{"id": "R1", "name": "repo", "url": "https://github.com/org/repo",
                              "stars_num": 0, "description": None}],
            "persons": [{"id": "P1", "name_raw": "Иван Петров", "name_en": None, "email": None}],
            "departments": [{"id": "D1", "name_en": "Faculty", "name_ru": None}],
            "organizations": [{"id": "O1", "name_en": "University"}],
        })
        self.assertEqual(report["findings"], [])

    def test_required_english_name_is_not_replaced_by_russian_name(self):
        cases = (
            ({}, "missing", "not_exported"),
            ({"name_en": None}, "empty", "empty"),
            ({"name_en": ""}, "empty", "empty"),
            ({"name_en": " \t\n"}, "empty", "empty"),
            ({"name_en": True}, "invalid_type", "invalid_type"),
            ({"name_en": 123}, "invalid_type", "invalid_type"),
            ({"name_en": ["University"]}, "invalid_type", "invalid_type"),
        )
        for table in ("departments", "organizations"):
            for fields, full_status, projected_status in cases:
                for complete in (False, True):
                    with self.subTest(table=table, fields=fields, complete=complete):
                        snapshot = {table: [{"id": "N1", "name_ru": "Название", **fields}]}
                        before = copy.deepcopy(snapshot)
                        report = audit_snapshot(snapshot, complete_properties=complete)
                        self.assertEqual(len(report["findings"]), 1)
                        finding = report["findings"][0]
                        self.assertEqual(finding["fields"], ["name_en"])
                        self.assertEqual(finding["status"], full_status if complete else projected_status)
                        self.assertEqual(finding["observed"], fields)
                        self.assertEqual(snapshot, before)
                        self.assertEqual(report["writes"], 0)

    def test_valid_english_name_needs_no_russian_translation_in_full_dump(self):
        for table in ("departments", "organizations"):
            for fields in ({}, {"name_ru": None}, {"name_ru": ""}):
                with self.subTest(table=table, fields=fields):
                    report = audit_snapshot(
                        {table: [{"id": "N1", "name_en": "University", **fields}]},
                        complete_properties=True,
                    )
                    self.assertEqual(report["findings"], [])

    def test_invalid_types_are_distinct_from_empty_strings(self):
        report = audit_snapshot({"publications": [{"id": "W1", "title": 0}]})
        self.assertEqual(report["findings"][0]["status"], "invalid_type")

    def test_full_property_dump_identifies_absent_fields(self):
        report = audit_snapshot({"repositories": [{"id": "R1", "url": "https://github.com/org/repo"}]},
                                complete_properties=True)
        self.assertEqual(report["findings"][0]["status"], "missing")

    def test_partial_name_projection_does_not_prove_all_names_are_empty(self):
        snapshot = {"persons": [{"id": "P1", "name_ru": None, "name_en": None}]}
        self.assertEqual(audit_snapshot(snapshot)["findings"][0]["status"], "incomplete_projection")
        self.assertEqual(audit_snapshot(snapshot, complete_properties=True)["findings"][0]["status"], "empty")

    def test_malformed_table_is_rejected(self):
        with self.assertRaises(ValueError):
            audit_snapshot({"repositories": {"R1": {}}})

    def test_default_title_is_reported_separately(self):
        report = audit_snapshot({"publications": [{"id": "W1", "title": "Untitled"}]})
        self.assertEqual(report["findings"][0]["status"], "placeholder")

    def test_raw_name_does_not_prove_gui_has_a_label(self):
        row = {"id": "P1", "name_raw": "Sergey Ivanov", "name_ru": None,
               "name_en": "", "surname_ru": None, "surname_en": None}
        report = audit_snapshot({"persons": [row]})
        self.assertEqual(report["findings"], [])
        self.assertEqual(report["display_findings"][0]["status"], "missing_display_name")
        self.assertTrue(report["display_findings"][0]["raw_name_available"])

    def test_unknown_projection_does_not_imply_missing_gui_label(self):
        report = audit_snapshot({"persons": [{"id": "P1", "name_raw": "Sergey Ivanov"}]})
        self.assertEqual(report["display_findings"], [])

    def test_available_translation_is_sufficient_for_gui_fallback(self):
        report = audit_snapshot({"persons": [{"id": "P1", "name_en": "Sergey Ivanov"}]},
                                complete_properties=True)
        self.assertEqual(report["display_findings"], [])


if __name__ == "__main__":
    unittest.main()
