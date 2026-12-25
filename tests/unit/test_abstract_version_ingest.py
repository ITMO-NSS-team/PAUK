"""Version acceptance must see semantic distinctions from raw OpenAlex markup."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import mongomock

from pauk.graph import version_link
from pauk.graph.jsonl_loader import load_prepared_rows
from pauk.graph.load import ENTITY_FILES
from pauk.pipeline.normalize import OpenAlexNormalizer, _clean_markup
from pauk.settings import Settings
from pauk.storage import PreparedStore, RawStore
from tests.support.recording_graph import RecordingNeo4jClient

ABSTRACT = (
    "We evaluate spider web classification using a neural network trained on 240 annotated images. "
    "Independent validation measures capture structural features, sensitivity, and calibration across "
    "three ecological regions. The proposed method reduces false positives without removing thin "
    "threads and remains stable under changes in illumination. "
)


class AbstractIngestVersionTest(unittest.TestCase):
    def run_pipeline(self, first, second, *, legacy=False, replay=False):
        db = mongomock.MongoClient().db
        raw = RawStore(db, "raw-group")
        prepared = PreparedStore(db, "raw-group")
        for number, abstract in enumerate((first, second), start=1):
            inverted = {}
            for position, word in enumerate(abstract.split()):
                inverted.setdefault(word, []).append(position)
            raw.append(
                "openalex_works",
                {
                    "id": f"https://openalex.org/W{number}",
                    "title": "Deep learning for spider web classification",
                    "type": "article",
                    "doi": f"https://doi.org/10.1/{number}",
                    "publication_date": "2026-01-01",
                    "abstract_inverted_index": inverted,
                    "authorships": [
                        {"author": {"id": f"https://openalex.org/A{author}", "display_name": f"Author {author}"}}
                        for author in (1, 2)
                    ],
                },
                {},
            )
        OpenAlexNormalizer(raw, prepared).run()
        if legacy:
            for number, abstract in enumerate((first, second), start=1):
                row = db.publications.find_one({"id": f"W{number}"})
                for record in row["source_records"]:
                    record["abstract"] = _clean_markup(abstract)
                    record.pop("abstract_provenance", None)
                db.publications.update_one(
                    {"id": row["id"]},
                    {
                        "$set": {"abstract": _clean_markup(abstract), "source_records": row["source_records"]},
                        "$unset": {"abstract_provenance": ""},
                    },
                )
        if replay:
            OpenAlexNormalizer(raw, prepared).run()
        graph = RecordingNeo4jClient()
        load_prepared_rows(
            graph, {filename: list(prepared.read_rows(entity)) for entity, filename in ENTITY_FILES.items()}
        )
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(version_link, "audited_client", return_value=graph),
        ):
            result = version_link.run_version_link(Settings(data_dir=Path(directory)), db)
        return result, graph

    def test_superscript_cannot_collapse_into_an_adjacent_digit(self):
        result, graph = self.run_pipeline(
            ABSTRACT + "Conductivity was measured at 10<sup>3</sup> Hz.",
            ABSTRACT + "Conductivity was measured at 103 Hz.",
        )
        self.assertNotEqual(graph.nodes["Publication"]["W1"]["abstract"], graph.nodes["Publication"]["W2"]["abstract"])
        self.assertEqual(result["version_auto_confirmed"], 0)
        self.assertEqual(result["version_manual_pending"], 1)

    def test_legacy_flattened_abstracts_are_held_without_parser_provenance(self):
        result, graph = self.run_pipeline(
            ABSTRACT + "Conductivity was measured at 10<sup>3</sup> Hz.",
            ABSTRACT + "Conductivity was measured at 103 Hz.",
            legacy=True,
        )
        self.assertEqual(graph.nodes["Publication"]["W1"]["abstract"], graph.nodes["Publication"]["W2"]["abstract"])
        self.assertEqual(result["version_auto_confirmed"], 0)
        self.assertEqual(result["version_manual_pending"], 1)

    def test_same_raw_observation_repairs_legacy_text_despite_watermark(self):
        result, graph = self.run_pipeline(
            ABSTRACT + "Conductivity was measured at 10<sup>3</sup> Hz.",
            ABSTRACT + "Conductivity was measured at 103 Hz.",
            legacy=True,
            replay=True,
        )
        self.assertNotEqual(graph.nodes["Publication"]["W1"]["abstract"], graph.nodes["Publication"]["W2"]["abstract"])
        self.assertIn("10^(3)", graph.nodes["Publication"]["W1"]["abstract"])
        self.assertEqual(result["version_auto_confirmed"], 0)
        self.assertEqual(result["version_manual_pending"], 1)

    def test_replaying_matching_legacy_text_restores_safe_automatic_acceptance(self):
        result, _ = self.run_pipeline(ABSTRACT, ABSTRACT, legacy=True, replay=True)
        self.assertEqual(result["version_auto_confirmed"], 1)

    def test_mathml_fenced_separators_survive_the_full_ingest_path(self):
        for first, second in (("+", ","), ("", ",")):
            with self.subTest(first=first, second=second):
                formula = '<math><mfenced separators="{}"><mi>a</mi><mi>b</mi></mfenced></math>'
                result, graph = self.run_pipeline(ABSTRACT + formula.format(first), ABSTRACT + formula.format(second))
                self.assertNotEqual(
                    graph.nodes["Publication"]["W1"]["abstract"], graph.nodes["Publication"]["W2"]["abstract"]
                )
                self.assertEqual(result["version_auto_confirmed"], 0)
                self.assertEqual(result["version_manual_pending"], 1)

    def test_subscript_cannot_collapse_into_a_plain_symbol(self):
        result, _ = self.run_pipeline(
            ABSTRACT + "The sample contained H<sub>2</sub>O.", ABSTRACT + "The sample contained H2O."
        )
        self.assertEqual(result["version_auto_confirmed"], 0)
        self.assertEqual(result["version_manual_pending"], 1)

    def test_mathml_exponent_survives_the_full_ingest_path(self):
        result, _ = self.run_pipeline(
            ABSTRACT + "The response was measured at <math><msup><mn>10</mn><mn>3</mn></msup></math> Hz.",
            ABSTRACT + "The response was measured at 103 Hz.",
        )
        self.assertEqual(result["version_auto_confirmed"], 0)
        self.assertEqual(result["version_manual_pending"], 1)

    def test_comparisons_are_not_mistaken_for_a_span_of_html_markup(self):
        result, _ = self.run_pipeline(
            ABSTRACT + "We observed p < 0.05 and q > 0.01 for independent comparisons.",
            ABSTRACT + "We observed p < 0.02 and q > 0.01 for independent comparisons.",
        )
        self.assertEqual(result["version_auto_confirmed"], 0)
        self.assertEqual(result["version_manual_pending"], 1)

    def test_presentation_markup_still_allows_automatic_acceptance(self):
        result, _ = self.run_pipeline(ABSTRACT.replace("neural network", "<em>neural network</em>"), ABSTRACT)
        self.assertEqual(result["version_auto_confirmed"], 1)
        self.assertEqual(result["version_manual_pending"], 0)


if __name__ == "__main__":
    unittest.main()
