import unittest
from importlib.util import find_spec


@unittest.skipUnless(find_spec("sklearn"), "requires scikit-learn")
class SimilaritySweepTests(unittest.TestCase):
    def test_semantic_previews_are_rejected_including_mixed_rounded_weights(self):
        from scripts.repository_similarity_sweep import baseline_weights

        for via in (["semantic"], ["pub", "semantic"], ["owner", "semantic"]):
            graph = {"repos": [{"key": str(i)} for i in range(8)],
                     "repo_edges": [{"s": "0", "t": "1", "w": 1.33, "via": via, "semantic_score": .657}]}
            with self.subTest(via=via), self.assertRaisesRegex(ValueError, "without --similarity-edges"):
                baseline_weights(graph, [str(i) for i in range(8)])

    def test_original_and_legacy_graph_weights_are_preserved(self):
        from scripts.repository_similarity_sweep import baseline_weights, structural_metrics

        graph = {"repos": [{"key": str(i)} for i in range(8)], "repo_edges": []}
        nodes, weights = baseline_weights(graph, [str(i) for i in range(8)])
        self.assertEqual(structural_metrics(nodes, weights)["isolated"], 8)
        for via in (None, ["pub", "owner"]):
            graph["repo_edges"] = [{"s": "1", "t": "0", "w": 1.33, **({"via": via} if via else {})}]
            self.assertEqual(baseline_weights(graph, nodes)[1], {("0", "1"): 1.33})

    def test_baseline_graph_validation_is_not_bypassed(self):
        from scripts.repository_similarity_sweep import baseline_weights

        for edges in ([{"s": "0", "t": "missing", "w": 1, "via": ["semantic"]}],
                      [{"s": "0", "t": "1", "w": float("nan")}],
                      [{"s": "0", "t": "1", "w": 1}, {"s": "1", "t": "0", "w": 2}]):
            with self.subTest(edges=edges), self.assertRaises(ValueError):
                baseline_weights({"repos": [{"key": "0"}, {"key": "1"}], "repo_edges": edges}, ["0", "1"])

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
