"""Stratified, method-blind review pools over verified text representations."""

import json
import logging
import math
import platform
import random
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from hashlib import sha256
from importlib.metadata import version
from importlib.resources import files
from itertools import combinations
from pathlib import Path

import numpy as np

from pauk.storage.atomic import atomic_write_bytes

from .documents import CLEANER_VERSION, fragments
from .index import _json
from .paths import separate_output
from .review_data import ReviewCorpus, review_csv, review_graph

logger = logging.getLogger(__name__)
SHORT_TEXT_WORDS = 80
CONTROL_ORDER = ("similar_readme", "fork_or_copy_candidate", "short_text", "shared_stack", "outside_topk")
JUDGMENTS = {"same_function", "complementary", "same_topic", "unrelated", "insufficient"}


@dataclass
class Ranking:
    name: str
    scores: np.ndarray
    ranks: np.ndarray
    info: dict

    @classmethod
    def build(cls, name: str, scores: np.ndarray, info: dict, *, positive_only: bool = False) -> "Ranking":
        """Rank all eligible neighbors; canonical ID order breaks ties, zero means ineligible."""
        count = len(scores)
        ranks = np.zeros((count, count), dtype=np.int32)
        for i in range(count):
            order = sorted((j for j in range(count) if j != i and (not positive_only or scores[i, j] > 0)),
                           key=lambda j: (-scores[i, j], j))
            ranks[i, order] = np.arange(1, len(order) + 1)
        return cls(name, scores, ranks, info)

    def top_pairs(self, ids: list[str], top_k: int) -> set[tuple[str, str]]:
        return {tuple(sorted((ids[i], ids[j]))) for i, j in zip(*np.where(
            (self.ranks > 0) & (self.ranks <= top_k)), strict=True)}


def _sample_anchors(ids: list[str], isolated: set[str], texts: dict[str, str], size: int,
                    seed: int) -> tuple[list[str], dict, dict[str, str]]:
    groups = defaultdict(list)
    membership = {}
    for rid in ids:
        length = "short" if len(re.findall(r"\w+", texts[rid])) <= SHORT_TEXT_WORDS else "regular"
        group = f"{'isolated' if rid in isolated else 'connected'}_{length}"
        groups[group].append(rid)
        membership[rid] = group
    counts = {group: 0 for group in sorted(groups)}
    for _ in range(min(size, len(ids))):
        group = min((g for g in counts if counts[g] < len(groups[g])), key=lambda g: (counts[g], g))
        counts[group] += 1
    rng = random.Random(f"{seed}:anchors")
    selected = []
    info = {}
    for group in counts:
        chosen = sorted(rng.sample(groups[group], counts[group]))
        selected.extend(chosen)
        info[group] = {"population": len(groups[group]), "selected": chosen,
                       "inclusion_probability": counts[group] / len(groups[group])}
    return sorted(selected), info, membership


def _query_probability(queries: list[str], groups: dict, membership: dict[str, str]) -> float:
    """Exact probability that at least one eligible endpoint is sampled as an anchor."""
    miss = 1.0
    for group, candidates in Counter(membership[rid] for rid in queries).items():
        population = groups[group]["population"]
        chosen = len(groups[group]["selected"])
        miss *= math.comb(population - candidates, chosen) / math.comb(population, chosen)
    return 1.0 - miss


def _readme_shingles(text: str, name: str) -> frozenset[tuple[str, ...]]:
    text = re.sub(r"https?://\S+", "", text[:20000].casefold())
    if len(name) >= 3:
        text = re.sub(rf"(?<!\w){re.escape(name.casefold())}(?!\w)", "project", text)
    words = re.findall(r"\w+", text)[:2000]
    return frozenset(tuple(words[i:i + 3]) for i in range(len(words) - 2)) if len(words) >= 20 else frozenset()


def _removed_readme_shingles(path: str, text: str, name: str) -> frozenset[tuple[str, ...]]:
    """Reuse the cleaner's line provenance to inspect shared discarded boilerplate."""
    text = text[:20000]
    retained = {part.line for part in fragments(path, text)}
    removed = "\n".join(line for number, line in enumerate(text.splitlines(), 1) if number not in retained)
    return _readme_shingles(removed, name)


def _control_candidates(ids: list[str], rows: dict, texts: dict[str, str], raw: dict[str, str],
                        linked: set, global_top: set, forks: set[str]) -> dict[str, set[tuple[str, str]]]:
    """Heuristics find cases to inspect, not relevance or duplicate labels."""
    short = {rid for rid in ids if len(re.findall(r"\w+", texts[rid])) <= SHORT_TEXT_WORDS}
    names = {rid: (rows[rid].get("name") or "").strip().casefold() for rid in ids}
    shingles = {rid: _readme_shingles(raw[rid], names[rid]) for rid in ids}
    boilerplate = {rid: _removed_readme_shingles((rows[rid].get("readme") or {}).get("path") or "README.md",
                                               raw[rid], names[rid]) for rid in ids}
    pools = {name: set() for name in CONTROL_ORDER}
    for a, b in combinations(ids, 2):
        pair = (a, b)
        if pair in linked:
            continue
        readme_a, readme_b = shingles[a], shingles[b]
        if readme_a and readme_b:
            shared = len(readme_a & readme_b)
            if shared / (len(readme_a) + len(readme_b) - shared) >= 0.4:
                pools["similar_readme"].add(pair)
        removed_a, removed_b = boilerplate[a], boilerplate[b]
        if removed_a and removed_b:
            shared = len(removed_a & removed_b)
            if shared >= 20 and shared / min(len(removed_a), len(removed_b)) >= 0.5:
                pools["similar_readme"].add(pair)
        same_name = bool(names[a] and names[a] == names[b])
        identical_text = texts[a] == texts[b]
        if same_name or identical_text or (pair in global_top and {a, b} & forks):
            pools["fork_or_copy_candidate"].add(pair)
        if pair in global_top and {a, b} & short:
            pools["short_text"].add(pair)
        if pair not in global_top:
            pools["outside_topk"].add(pair)
            language_a, language_b = rows[a].get("language"), rows[b].get("language")
            if language_a and language_a == language_b:
                pools["shared_stack"].add(pair)
    return pools


def _lexical_ranking(name: str, corpus: ReviewCorpus, ids: list[str]) -> tuple[Ranking | None, dict]:
    try:
        from sklearn.feature_extraction.text import TfidfVectorizer
    except ImportError as exc:
        raise RuntimeError("install evaluation dependencies with 'uv sync --extra similarity-eval'") from exc
    info = {"kind": "tfidf", **corpus.provenance, "text_variant": "cleaned", "available": True,
            "unavailable_reason": None, "sublinear_tf": True, "max_df": 0.35, "ngram_range": [1, 2],
            "scikit_learn_version": version("scikit-learn")}
    try:
        matrix = TfidfVectorizer(sublinear_tf=True, max_df=0.35, ngram_range=(1, 2)).fit_transform(
            [corpus.texts[rid] for rid in ids])
    except ValueError as exc:
        info.update(available=False, unavailable_reason=str(exc))
        logger.warning("%s is unavailable; keeping other candidates: %s", name, exc)
        return None, info
    return Ranking.build(name, (matrix @ matrix.T).toarray(), info, positive_only=True), info


def _verify_snapshot(snapshot: Path | None, corpus: ReviewCorpus) -> tuple[set[str], dict | None]:
    if snapshot is None:
        return set(), None
    payload = snapshot.read_bytes()
    digest = sha256(payload).hexdigest()
    if digest != corpus.provenance["snapshot_sha256"]:
        raise ValueError("review snapshot does not match the corpus")
    data = json.loads(payload)
    rows = data.get("repositories") if isinstance(data, dict) else None
    if not isinstance(rows, list) or any(not isinstance(row, dict) or not isinstance(row.get("id"), str)
                                         for row in rows):
        raise ValueError("invalid review snapshot repositories")
    if len({row["id"] for row in rows}) != len(rows) or {row["id"] for row in rows} != set(corpus.rows):
        raise ValueError("review snapshot repository IDs differ from the corpus")
    if any(row.get("is_fork") is not None and type(row["is_fork"]) is not bool for row in rows):
        raise ValueError("invalid review snapshot fork flags")
    return {row["id"] for row in rows if row.get("is_fork") is True}, {"sha256": digest, "path": str(snapshot)}


def create_comparison_pool(corpus_path: Path, index: Path, graph: Path, out: Path, *, sample_size: int = 60,
                           top_k: int = 3, seed: int = 42, comparisons: tuple[tuple[str, Path, Path], ...] = (),
                           controls_per_stratum: int = 0, snapshot: Path | None = None) -> dict:
    """Keep all methods' anchor retrievals and add separately traceable diagnostic controls."""
    if any(type(value) is not int or value < 1 for value in (sample_size, top_k)):
        raise ValueError("sample-size and top-k must be positive integers")
    if type(controls_per_stratum) is not int or controls_per_stratum < 0 or type(seed) is not int:
        raise ValueError("controls-per-stratum must be nonnegative and seed must be an integer")
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise ValueError("review output must be new or empty to preserve judgments")
    if any(not isinstance(entry, (list, tuple)) or len(entry) != 3
           or not all(isinstance(path, Path) for path in entry[1:]) for entry in comparisons):
        raise ValueError("comparison-index requires a name, corpus path and index path")
    names = [entry[0] for entry in comparisons]
    if any(not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", name)
           or name == "dense" or name.startswith("tfidf") for name in names) or len(set(names)) != len(names):
        raise ValueError("comparison names must be unique safe identifiers, excluding dense and tfidf*")
    primary = ReviewCorpus.load(corpus_path)
    ids = sorted(primary.texts)
    if len(ids) < 2:
        raise ValueError("at least two prepared repositories are required")
    positions = {rid: i for i, rid in enumerate(ids)}
    rankings, details, corpus_inputs, input_roots = [], {}, {}, []
    sources = [("dense", corpus_path, index), *sorted(comparisons)]
    for name, source, index_path in sources:
        corpus = ReviewCorpus.load(source)
        if corpus.provenance["snapshot_sha256"] != primary.provenance["snapshot_sha256"]:
            raise ValueError("comparison corpora belong to different snapshots")
        if set(corpus.rows) != set(primary.rows) or set(corpus.texts) != set(ids):
            raise ValueError("comparison eligible repository IDs differ")
        manifest, matrix, digest, index_root = corpus.verified_index(index_path)
        input_roots.extend((corpus.root, index_root.resolve()))
        order = {row["id"]: i for i, row in enumerate(manifest["rows"])}
        aligned = matrix[[order[rid] for rid in ids]].astype(np.float64)
        info = {"kind": "dense", **corpus.provenance, "index_sha256": digest,
                "encoder": manifest["encoder"], "available": True,
                "corpus_path": str(corpus.source), "index_path": str(index_path)}
        rankings.append(Ranking.build(name, np.clip(aligned @ aligned.T, -1.0, 1.0), info))
        details[name] = info
        corpus_inputs.setdefault(corpus.provenance["corpus_sha256"], (name, corpus))
    output_root = out.resolve()
    separate_output(out, [*input_roots, graph, *([snapshot] if snapshot is not None else [])], label="review")
    if any(output_root.is_relative_to(root) or root.is_relative_to(output_root) for root in input_roots):
        raise ValueError("review output must be separate from corpus and index trees")
    for name, corpus in corpus_inputs.values():
        lexical_name = "tfidf" if name == "dense" else f"tfidf_{name}"
        ranking, info = _lexical_ranking(lexical_name, corpus, ids)
        details[lexical_name] = info
        if ranking is not None:
            rankings.append(ranking)
    graph_bytes = graph.read_bytes()
    graph_data = json.loads(graph_bytes)
    linked = review_graph(graph_data, set(primary.rows))
    connected = {rid for pair in linked for rid in pair}
    isolated = set(ids) - connected
    forks, snapshot_info = _verify_snapshot(snapshot, primary)
    selected, groups, membership = _sample_anchors(ids, isolated, primary.texts, sample_size, seed)
    pooled = {}
    global_top = set()
    for ranking in rankings:
        global_top.update(ranking.top_pairs(ids, top_k))
        for rid in selected:
            i = positions[rid]
            for j in np.flatnonzero((ranking.ranks[i] > 0) & (ranking.ranks[i] <= top_k)):
                pair = tuple(sorted((rid, ids[j])))
                pooled.setdefault(pair, {"sources": [], "selection_sources": []})["sources"].append({
                    "method": ranking.name, "query": rid, "rank": int(ranking.ranks[i, j]),
                    "score": float(ranking.scores[i, j])})
    retrieval_count = len(pooled)
    raw = primary.raw_readmes(ids)
    controls = _control_candidates(ids, primary.rows, primary.texts, raw, linked, global_top, forks)
    control_info = {}
    for name in CONTROL_ORDER:
        eligible = sorted(controls[name] - pooled.keys())
        count = min(controls_per_stratum, len(eligible))
        chosen = sorted(random.Random(f"{seed}:control:{name}").sample(eligible, count))
        probability = count / len(eligible) if eligible else 0.0
        control_info[name] = {"candidate_population": len(controls[name]), "remaining_population": len(eligible),
                              "requested": controls_per_stratum, "selected": count,
                              "shortfall": controls_per_stratum - count, "conditional_probability": probability}
        for pair in chosen:
            pooled[pair] = {"sources": [], "selection_sources": [{"kind": "control", "stratum": name,
                                                                  "conditional_probability": probability}]}
    pair_order = sorted(pooled)
    random.Random(f"{seed}:review-order").shuffle(pair_order)
    records = []
    for a, b in pair_order:
        i, j = positions[a], positions[b]
        item = pooled[(a, b)]
        method_scores, union_queries = {}, set()
        for ranking in rankings:
            ab, ba = int(ranking.ranks[i, j]), int(ranking.ranks[j, i])
            queries = ([a] if 0 < ab <= top_k else []) + ([b] if 0 < ba <= top_k else [])
            union_queries.update(queries)
            method_scores[ranking.name] = {"score": float(ranking.scores[i, j]), "rank_a": ab or None,
                                          "rank_b": ba or None, "retrieval_probability":
                                          _query_probability(queries, groups, membership)}
        if item["sources"]:
            item["selection_sources"].append({"kind": "retrieval", "inclusion_probability":
                                              _query_probability(sorted(union_queries), groups, membership)})
        records.append({"pair_id": sha256(_json([a, b])).hexdigest(), "a": a, "b": b,
                        "already_linked": (a, b) in linked, "isolated_a": a in isolated, "isolated_b": b in isolated,
                        "strata": [name for name in CONTROL_ORDER if (a, b) in controls[name]],
                        "method_scores": method_scores, **item})
    metadata = {"schema_version": 2, "purpose": "pilot_calibration_not_held_out", **primary.provenance,
                "graph_sha256": sha256(graph_bytes).hexdigest(),
                "display_corpus": str(primary.source), "snapshot": snapshot_info, "seed": seed, "top_k": top_k,
                "sample": selected, "isolated_sample": len(set(selected) & isolated),
                "methods": [ranking.name for ranking in rankings], "method_details": details,
                "sampling": {"strategy": "stratified_anchors_plus_diagnostic_controls", "anchor_strata": groups,
                             "short_text_words": SHORT_TEXT_WORDS, "controls": control_info,
                             "control_order": list(CONTROL_ORDER), "python_version": platform.python_version(),
                             "similar_readme": {"max_characters": 20000, "max_words": 2000,
                                                "min_words": 20, "shingle_words": 3, "min_jaccard": 0.4},
                             "shared_boilerplate": {"cleaner_version": CLEANER_VERSION,
                                                    "min_shared_trigrams": 20, "min_containment": 0.5},
                             "eligible_repositories": len(ids), "skipped_repositories": len(primary.rows) - len(ids),
                             "fork_flags_available": snapshot is not None},
                "judgments": sorted(JUDGMENTS), "pairs": records}
    csv_bytes = review_csv(pair_order, primary.rows, primary.texts, raw)
    instructions = files("pauk.similarity").joinpath("labeling.md").read_bytes()
    for _, source in corpus_inputs.values():
        if sha256(source.source.read_bytes()).hexdigest() != source.provenance["corpus_sha256"]:
            raise ValueError("corpus changed while preparing comparison")
    atomic_write_bytes(out / "review.csv", csv_bytes)
    atomic_write_bytes(out / "instructions.md", instructions)
    atomic_write_bytes(out / "pool.json", _json(metadata))
    return {"sample": len(selected), "isolated": metadata["isolated_sample"], "pairs": len(records),
            "retrieval_pairs": retrieval_count, "control_pairs": len(records) - retrieval_count,
            "methods": metadata["methods"], "control_shortfalls":
            {name: value["shortfall"] for name, value in control_info.items() if value["shortfall"]}}
