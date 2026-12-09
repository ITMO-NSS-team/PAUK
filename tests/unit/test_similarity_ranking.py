import unittest

import numpy as np

from pauk.similarity.ranking import neighbor_ranks, select_pairs


class RankingTests(unittest.TestCase):
    def test_cached_ranks_support_multiple_cutoffs_without_changing_rank_orientations(self):
        ids = ["c", "a", "b"]
        scores = np.ones((3, 3))
        ranks = neighbor_ranks(ids, scores)
        before = ranks.copy()
        union = select_pairs(ids, scores, ranks, top_k=1, min_score=1)
        mutual = select_pairs(ids, scores, ranks, top_k=1, min_score=1, mutual=True)
        self.assertEqual(union, [{"a": "a", "b": "b", "score": 1, "rank_a": 1, "rank_b": 1},
                                 {"a": "a", "b": "c", "score": 1, "rank_a": None, "rank_b": 1}])
        self.assertEqual(mutual, union[:1])
        self.assertEqual(len(select_pairs(ids, scores, ranks, top_k=2, mutual=True)), 3)
        self.assertEqual(select_pairs(ids, scores, ranks, top_k=2, min_score=1.01), [])
        np.testing.assert_array_equal(ranks, before)
