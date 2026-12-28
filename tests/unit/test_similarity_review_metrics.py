import csv
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from pauk.similarity.evaluation import score_pool
from pauk.similarity.review_metrics import _summary, comparison_metrics


class PrecisionDefinitionsTests(unittest.TestCase):
    def setUp(self):
        self.pairs = [{"pair_id": str(i)} for i in range(8)]
        self.labels = {"0": ("same_function", "no"), "1": ("complementary", "no"),
                       "2": ("same_topic", "no"), "3": ("unrelated", "no"),
                       "4": ("same_function", "yes"), "5": ("complementary", ""),
                       "6": ("insufficient", "no"), "7": ("", "")}

    def test_positive_classes_and_exclusions_share_one_denominator(self):
        result = _summary(self.pairs, self.labels)
        self.assertEqual(result["eligible"], 4)
        self.assertEqual(result["precision"], .25)
        self.assertEqual(result["function_only_precision"], .25)
        self.assertEqual(result["primary_precision"], .5)
        self.assertEqual(result["extended_precision"], .75)
        self.assertEqual(result["primary_positive_pairs"], 2)
        self.assertEqual(result["extended_positive_pairs"], 3)
        self.assertEqual(result["duplicates_or_forks"], 1)
        self.assertEqual(result["awaiting_duplicate_decision"], 1)
        self.assertEqual(result["insufficient"], 1)
        self.assertEqual(result["unjudged"], 1)
        self.assertFalse(result["fully_judged"])
        for metric, interval in (("precision", "wilson_95"), ("primary_precision", "primary_wilson_95"),
                                 ("extended_precision", "extended_wilson_95")):
            self.assertLessEqual(result[interval][0], result[metric])
            self.assertGreaterEqual(result[interval][1], result[metric])

    def test_empty_unjudged_or_excluded_sets_do_not_invent_precision(self):
        for pairs in ([], [self.pairs[4]], [self.pairs[5]], [self.pairs[6]], [self.pairs[7]]):
            result = _summary(pairs, self.labels)
            with self.subTest(pairs=pairs):
                for key in ("precision", "primary_precision", "extended_precision", "wilson_95",
                            "primary_wilson_95", "extended_wilson_95"):
                    self.assertIsNone(result[key])

    def test_zero_and_perfect_precision_are_valid(self):
        unrelated = _summary([self.pairs[3]], self.labels)
        self.assertEqual(unrelated["primary_precision"], 0)
        self.assertEqual(unrelated["extended_precision"], 0)
        topic = _summary([self.pairs[2]], self.labels)
        self.assertEqual(topic["primary_precision"], 0)
        self.assertEqual(topic["extended_precision"], 1)
        complement = _summary([self.pairs[1]], self.labels)
        self.assertEqual(complement["precision"], 0)
        self.assertEqual(complement["primary_precision"], 1)
        self.assertTrue(complement["fully_judged"])

    def test_controls_and_existing_edges_stay_out_of_all_retrieval_scores(self):
        pairs = [dict(pair, already_linked=False, sources=[{"method": "dense"}], selection_sources=[])
                 for pair in self.pairs[:4]]
        pairs[1].update(sources=[], selection_sources=[{"kind": "control", "stratum": "outside_topk"}])
        pairs[2]["already_linked"] = True
        metrics, diagnostics = comparison_metrics({"pairs": pairs, "methods": ["dense"],
                                                   "sampling": {"control_order": ["outside_topk"]}}, self.labels)
        self.assertEqual(metrics["dense"]["eligible"], 2)
        self.assertEqual(metrics["dense"]["primary_precision"], .5)
        self.assertEqual(metrics["dense"]["extended_precision"], .5)
        self.assertEqual(diagnostics["outside_topk"]["primary_precision"], 1)

    def test_score_command_persists_both_definitions_and_preserves_legacy_precision(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool.json"
            pairs = [dict(pair, already_linked=False, sources=[{"method": "dense"}], selection_sources=[])
                     for pair in self.pairs]
            pool.write_text(json.dumps({"schema_version": 2, "pairs": pairs, "methods": ["dense"],
                                        "sampling": {"control_order": []}}), encoding="utf-8")
            review = root / "review.csv"
            with review.open("w", encoding="utf-8", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(["pair_id", "judgment", "duplicate_or_fork"])
                writer.writerows((key, *label) for key, label in self.labels.items())
            result = score_pool(pool, review, root / "scores.json")
            saved = json.loads((root / "scores.json").read_bytes())
            self.assertEqual(saved["metrics"], result)
            self.assertEqual(result["dense"]["precision"], .25)
            self.assertEqual(result["dense"]["primary_precision"], .5)
            self.assertEqual(result["dense"]["extended_precision"], .75)
            self.assertEqual(saved["scope"], "descriptive_labeled_pool_only")


if __name__ == "__main__":
    unittest.main()
