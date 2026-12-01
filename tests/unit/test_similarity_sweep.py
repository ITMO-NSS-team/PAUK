import unittest
from importlib.util import find_spec


@unittest.skipUnless(find_spec("sklearn"), "requires scikit-learn")
class SimilaritySweepTests(unittest.TestCase):
    def test_selection_matches_expected_union_mutual_and_boundary(self):
        import numpy as np

        from scripts.repository_similarity_sweep import select_pairs

        scores = np.array([[1, .8, .8], [.8, 1, .7], [.8, .7, 1]])
        union = select_pairs(["a", "b", "c"], scores, 1, .8, False)
        mutual = select_pairs(["a", "b", "c"], scores, 1, .8, True)
        self.assertEqual([(p["a"], p["b"]) for p in union], [("a", "b"), ("a", "c")])
        self.assertEqual([(p["a"], p["b"]) for p in mutual], [("a", "b")])
        self.assertEqual(select_pairs(["a", "b", "c"], scores, 1, .81, False), [])

    def test_structural_metrics_count_unconnected_repositories(self):
        from scripts.repository_similarity_sweep import structural_metrics

        metrics = structural_metrics(["a", "b", "c"], [("a", "b")])
        self.assertEqual(metrics, {"edges": 1, "isolated": 1, "largest_component": 2,
                                   "components": 2, "max_degree": 1})
