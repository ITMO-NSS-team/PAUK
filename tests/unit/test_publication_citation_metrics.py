import unittest

from pauk.ingest.aggregate import build_publication
from pauk.ingest.contracts import RawEnvelope
from pauk.ingest.openalex import OpenAlexAdapter
from pauk.models import PublicationSourceRecord
from pauk.models.processing import ProcessingState

WORK = {
    "id": "https://openalex.org/W7",
    "title": "Zero-cited work",
    "type": "article",
    "cited_by_count": 0,
    "counts_by_year": [{"year": 2025, "works_count": 0, "cited_by_count": 3}],
    "authorships": [],
}


class PublicationCitationMetricsTest(unittest.TestCase):
    def test_adapter_reads_citation_metrics(self):
        incoming = OpenAlexAdapter().adapt(
            RawEnvelope(provider="openalex", record_key="openalex:W7", payload=WORK))
        self.assertEqual(incoming.cited_by_count, 0)
        self.assertEqual(incoming.counts_by_year, WORK["counts_by_year"])

    def test_projection_keeps_zero_citation_count(self):
        record = PublicationSourceRecord(key="openalex:W7", source="openalex", source_id="W7",
                                         title="Zero-cited work", cited_by_count=0)
        publication = build_publication("p1", [record])
        self.assertEqual(publication.cited_by_count, 0)
        self.assertIsNone(publication.counts_by_year)

    def test_metric_change_alone_keeps_enrichment(self):
        old = PublicationSourceRecord(key="openalex:W7", source="openalex", source_id="W7",
                                      title="Same work", cited_by_count=1)
        existing = build_publication("p1", [old])
        existing.processing["code_links"] = ProcessingState()
        refreshed = build_publication(
            "p1", [old.model_copy(update={"cited_by_count": 2})], existing=existing)
        self.assertEqual(refreshed.cited_by_count, 2)
        self.assertIn("code_links", refreshed.processing)


if __name__ == "__main__":
    unittest.main()
