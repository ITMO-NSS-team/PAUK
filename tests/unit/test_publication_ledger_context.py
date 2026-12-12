import copy
import json
import unittest

from pauk.models import PublicationSourceRecord
from pauk.pipeline.publication_identity import publication_details_with_versions, publication_identity_map


class PublicationLedgerContextTest(unittest.TestCase):
    def test_native_records_and_graph_json_recover_same_author_evidence(self):
        records = [
            {"source": "openalex", "source_id": "https://openalex.org/W123", "key": "openalex:W123",
             "year": 2018, "doi": "doi:10.1234/older", "authors": [{"person_id": "per_a"}], "abstract": "private text"},
            {"source": "local", "source_id": "W123", "year": 2021, "authors": [{"person_id": "per_b"}]},
        ]
        for data in ([PublicationSourceRecord.model_validate(record) for record in records], json.dumps(records)):
            with self.subTest(ledger_type=type(data).__name__):
                rows = {
                    "pub_1": {"schema_version": 2, "doi": "10.1234/new", "year": 2024, "source_records": data,
                              "versions": [{"openalex_id": "pub_1", "year": 1991, "authors": [{"person_id": "wrong"}]}]},
                    "pub_2": {"schema_version": 1, "doi": "https://doi.org/10.1234/OLDER"},
                }
                original = copy.deepcopy(rows)
                result = publication_details_with_versions(rows)
                ids = publication_identity_map(rows, result)
                self.assertEqual(ids["pub_1"], ids["pub_2"])
                self.assertEqual(result["pub_1"]["source_record_ids"], ["local:W123", "openalex:W123"])
                self.assertEqual(result["openalex:W123"]["source_person_ids"], ["per_a"])
                self.assertEqual(result["local:W123"]["source_person_ids"], ["per_b"])
                self.assertEqual(result["openalex:W123"]["year"], 2018)
                self.assertEqual(result["local:W123"]["year"], 2021)
                self.assertNotIn("abstract", result["openalex:W123"])
                self.assertNotIn("source_records", result["pub_1"])
                self.assertEqual(rows, original)

    def test_external_keys_do_not_alias_other_sources_or_internal_ids(self):
        rows = {
            "openalex:W7": {},
            "pub_1": {"schema_version": 2, "source_records": [{"source": "openalex", "source_id": "W7"}]},
            "pub_2": {"schema_version": 2, "source_records": [{"source": "local", "source_id": "W7"}]},
        }
        expanded = publication_details_with_versions(rows)
        ids = publication_identity_map(rows, expanded)
        self.assertEqual(len({ids[work_id] for work_id in rows}), 3)
        self.assertEqual(ids[expanded["pub_1"]["source_record_ids"][0]], ids["pub_1"])

    def test_unusable_v2_ledger_never_resurrects_stale_compatibility_copy(self):
        for records in (None, [], "bad json", {}, [None, {"source": "openalex", "source_id": "W2", "key": "x:W2"},
                                                  {"source": "openalex", "source_id": "W2", "key": "openalex:W3"}]):
            with self.subTest(records=records):
                rows = {"W1": {"schema_version": 2, "source_records": records, "year": 1995,
                               "versions": [{"openalex_id": "W1", "year": 2017, "authors": [{"person_id": "wrong"}]}]}}
                expanded = publication_details_with_versions(rows)
                self.assertEqual(set(expanded), {"W1"})
                self.assertEqual(expanded["W1"]["source_person_ids"], [])
                self.assertIsNone(expanded["W1"]["year"])

    def test_partial_authors_and_conflicting_repeated_records(self):
        record = {"source": "openalex", "source_id": "W1", "year": 2018, "doi": "10.1234/x",
                  "authors": [{"person_id": "per_a"}, None, {"source_author_id": "A99"}, {"person_id": 1}]}
        rows = {"pub_1": {"schema_version": 2, "source_records": [record]}}
        self.assertEqual(publication_details_with_versions(rows)["openalex:W1"]["source_person_ids"], ["per_a"])
        rows["pub_1"]["source_records"].append({**record, "doi": "10.1234/y"})
        expanded = publication_details_with_versions(rows)
        self.assertTrue(expanded["openalex:W1"]["source_record_conflict"])
        self.assertIsNone(expanded["openalex:W1"]["doi"])
        self.assertEqual(expanded["openalex:W1"]["source_person_ids"], [])
