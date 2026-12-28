import unittest

from pauk.models import Person
from pauk.pipeline.normalize import _merge_person
from pauk.pipeline.stages.persons import _OpenAlexProfile

AUTHOR_PAYLOAD = {
    "id": "https://openalex.org/A1",
    "display_name": "Anna Test",
    "works_count": 12,
    "cited_by_count": 345,
    "summary_stats": {"h_index": 7, "i10_index": 5},
    "counts_by_year": [{"year": 2025, "works_count": 2, "cited_by_count": 9}],
    "last_known_institutions": [
        {"display_name": "Some University", "country_code": "RU"},
    ],
}


def person(identifier, **fields):
    return Person(id=identifier, is_itmo=False, **fields)


class OpenAlexProfileMetricsTest(unittest.TestCase):
    def test_parse_reads_metrics_and_country(self):
        profile = _OpenAlexProfile.parse(AUTHOR_PAYLOAD)
        self.assertEqual(profile.country, "RU")
        self.assertEqual(profile.stats["h_index"], 7)
        self.assertEqual(profile.stats["i10_index"], 5)
        self.assertEqual(profile.stats["works_count"], 12)
        self.assertEqual(profile.stats["cited_by_count"], 345)
        self.assertEqual(profile.stats["counts_by_year"], AUTHOR_PAYLOAD["counts_by_year"])

    def test_parse_ignores_missing_or_malformed(self):
        profile = _OpenAlexProfile.parse({"id": "A1", "display_name": "X", "works_count": "many",
                                          "summary_stats": None, "counts_by_year": {}})
        self.assertIsNone(profile.country)
        self.assertEqual(profile.stats, {})

    def test_apply_fills_only_empty_fields(self):
        person = Person(id="A1", openalex_id="A1", is_itmo=False, name_raw="Anna Test", h_index=3)
        _OpenAlexProfile.parse(AUTHOR_PAYLOAD).apply(person)
        self.assertEqual(person.h_index, 3)
        self.assertEqual(person.i10_index, 5)
        self.assertEqual(person.works_count, 12)
        self.assertEqual(person.cited_by_count, 345)
        self.assertEqual(person.counts_by_year, AUTHOR_PAYLOAD["counts_by_year"])
        self.assertEqual(person.country, "RU")

    def test_saved_response_fills_every_empty_metric(self):
        profile = _OpenAlexProfile.parse(AUTHOR_PAYLOAD)
        self.assertEqual(profile.country, "RU")
        self.assertEqual(profile.stats, {
            "works_count": 12,
            "cited_by_count": 345,
            "h_index": 7,
            "i10_index": 5,
            "counts_by_year": AUTHOR_PAYLOAD["counts_by_year"],
        })


class PersonMetricMergeTest(unittest.TestCase):
    def test_merge_takes_the_metric_snapshot_of_one_profile(self):
        snapshot = [{"year": 2025, "works_count": 2, "cited_by_count": 9}]
        self.assertEqual(
            _merge_person(person("A1"), person("A2", counts_by_year=snapshot)).counts_by_year, snapshot)
        self.assertEqual(
            _merge_person(person("A1", counts_by_year=snapshot), person("A2")).counts_by_year, snapshot)
        self.assertEqual(
            _merge_person(person("A1", counts_by_year=snapshot),
                          person("A2", counts_by_year=[{"year": 2024, "cited_by_count": 1}])).counts_by_year,
            snapshot)
        self.assertIsNone(_merge_person(person("A1"), person("A2")).counts_by_year)


if __name__ == "__main__":
    unittest.main()
