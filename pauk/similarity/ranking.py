"""Deterministic neighbor ranks and pair selection shared by maps and selected-profile reviews."""

import numpy as np


def neighbor_ranks(ids: list[str], scores: np.ndarray) -> np.ndarray:
    """Rank a validated score matrix by descending score, then ID; zero means excluded."""
    ranks = np.zeros(scores.shape, dtype=np.int32)
    for i in range(len(ids)):
        order = sorted((j for j in range(len(ids)) if j != i), key=lambda j: (-scores[i, j], ids[j]))
        ranks[i, order] = np.arange(1, len(order) + 1)
    return ranks


def select_pairs(ids: list[str], scores: np.ndarray, ranks: np.ndarray, *, top_k: int,
                 min_score: float = -1.0, mutual: bool = False) -> list[dict]:
    """Threshold directed top-K ranks and return canonical undirected pairs, once each."""
    nearest = (ranks > 0) & (ranks <= top_k)
    selected = nearest & nearest.T if mutual else nearest | nearest.T
    pairs = []
    for i, j in zip(*np.where(np.triu(selected & (scores >= min_score), k=1)), strict=True):
        a, b = (i, j) if ids[i] < ids[j] else (j, i)
        pairs.append({"a": ids[a], "b": ids[b], "score": float(scores[i, j]),
                      "rank_a": int(ranks[a, b]) if nearest[a, b] else None,
                      "rank_b": int(ranks[b, a]) if nearest[b, a] else None})
    return sorted(pairs, key=lambda pair: (-pair["score"], pair["a"], pair["b"]))

