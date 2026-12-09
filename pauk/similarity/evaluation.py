"""Create a blinded review pool from dense and TF-IDF repository rankings."""

import csv
import json
import logging
import math
import random
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path

import numpy as np

from pauk.storage.atomic import atomic_write_bytes

from .index import _corpus_root, _fork_texts, _json, _read_corpus, _variant_texts
from .neighbors import _load_index
from .paths import separate_output
from .review_data import ReviewCorpus, review_csv, review_graph

logger = logging.getLogger(__name__)


def create_pool(corpus: Path, index: Path, graph: Path, out: Path, *, sample_size: int = 60,
                top_k: int = 3, seed: int = 42, fork_index: Path | None = None,
                comparisons: tuple[tuple[str, Path, Path], ...] = (), controls_per_stratum: int = 0,
                snapshot: Path | None = None, stratified: bool = False) -> dict:
    """Persist a blinded CSV and its separate ranking metadata for subsequent scoring."""
    if comparisons or controls_per_stratum or snapshot or stratified:
        from .review_pool import create_comparison_pool

        if fork_index:
            raise ValueError("use a named comparison-index instead of fork-index with stratified sampling")
        return create_comparison_pool(corpus, index, graph, out, sample_size=sample_size, top_k=top_k,
                                      seed=seed, comparisons=comparisons, controls_per_stratum=controls_per_stratum,
                                      snapshot=snapshot)
    if any(type(value) is not int or value < 1 for value in (sample_size, top_k)) or type(seed) is not int:
        raise ValueError("sample-size and top-k must be positive")
    if (out / "review.csv").exists():
        raise ValueError("review.csv already exists; choose a new output directory to preserve judgments")
    corpus_file = corpus / "manifest.json" if corpus.is_dir() else corpus
    corpus_root = _corpus_root(corpus_file)
    provenance, documents, texts, _ = _read_corpus(corpus_file)
    idx, vectors, index_digest, index_root = _load_index(index)
    fork_loaded = _load_index(fork_index) if fork_index else None
    input_roots = [index_root.resolve(), corpus_root]
    if fork_loaded is not None:
        input_roots.append(fork_loaded[3].resolve())
    separate_output(out, [*input_roots, graph], label="evaluation", new_or_empty=True)
    output_root = out.resolve()
    if any(output_root.is_relative_to(root) or root.is_relative_to(output_root) for root in input_roots):
        raise ValueError("evaluation output must be separate from corpus and index")
    if idx["corpus_sha256"] != provenance["corpus_sha256"] or idx["snapshot_sha256"] != provenance["snapshot_sha256"]:
        raise ValueError("corpus and index do not match")
    by_id = {doc.id: doc for doc in documents}
    rows = idx["rows"]
    variant_docs, _ = _variant_texts(corpus_file, documents, texts, idx["encoder"].get("text_variant", "cleaned"))
    if {r["id"]: r["text_sha256"] for r in rows} != {d.id: d.text_sha256 for d in variant_docs}:
        raise ValueError("index rows do not match corpus")
    corpus_data = json.loads(corpus_file.read_bytes())
    repo_data = {r["id"]: r for r in corpus_data["repositories"]}
    graph_bytes = graph.read_bytes()
    graph_data = json.loads(graph_bytes)
    linked = review_graph(graph_data, set(repo_data))
    ids = [r["id"] for r in rows]
    if len(ids) < 2:
        raise ValueError("at least two prepared repositories are required")
    connected = {node for edge in linked for node in edge}
    isolated = sorted(set(ids) - connected)
    others = sorted(set(ids) & connected)
    rng = random.Random(seed)
    rng.shuffle(isolated)
    rng.shuffle(others)
    target = min(sample_size, len(ids))
    n_isolated = min(len(isolated), (target + 1) // 2)
    n_other = min(len(others), target - n_isolated)
    n_isolated = min(len(isolated), target - n_other)
    selected = sorted(isolated[:n_isolated] + others[:n_other])
    try:
        from sklearn.feature_extraction.text import TfidfVectorizer
    except ImportError as exc:
        raise RuntimeError("install evaluation dependencies with 'uv sync --extra similarity-eval'") from exc
    corpus_texts = [texts[by_id[rid].text_sha256] for rid in ids]
    tfidf = TfidfVectorizer(sublinear_tf=True, max_df=0.35, ngram_range=(1, 2))
    tfidf_info = {"sublinear_tf": True, "max_df": 0.35, "ngram_range": [1, 2],
                  "scikit_learn_version": version("scikit-learn"), "available": True, "unavailable_reason": None}
    dense_scores = vectors.astype(np.float64) @ vectors.astype(np.float64).T
    methods = [("dense", dense_scores)]
    try:
        lexical = tfidf.fit_transform(corpus_texts)
    except ValueError as exc:
        tfidf_info.update(available=False, unavailable_reason=str(exc))
        logger.warning("TF-IDF is unavailable for this corpus; keeping dense candidates: %s", exc)
    else:
        methods.append(("tfidf", (lexical @ lexical.T).toarray()))
    fork_digest = None
    if fork_loaded is not None:
        fork, fork_vectors, fork_digest, _ = fork_loaded
        if fork["corpus_sha256"] != provenance["corpus_sha256"] or fork["snapshot_sha256"] != provenance["snapshot_sha256"]:
            raise ValueError("fork index and corpus do not match")
        comparable = ("model", "revision", "max_tokens", "dimensions", "dtype", "normalization", "runtime")
        if any(fork["encoder"].get(key) != idx["encoder"].get(key) for key in comparable):
            raise ValueError("fork and cleaned indexes must use the same encoder settings")
        fork_docs, _ = _fork_texts(corpus_file, documents)
        expected = {d.id: d.text_sha256 for d in fork_docs}
        if fork["encoder"].get("text_variant") != "fork" or {r["id"]: r["text_sha256"] for r in fork["rows"]} != expected:
            raise ValueError("fork index rows do not match fork-style corpus texts")
        fork_positions = {row["id"]: i for i, row in enumerate(fork["rows"])}
        ordered_fork = fork_vectors[[fork_positions[rid] for rid in ids]].astype(np.float64)
        methods.append(("fork_dense", ordered_fork @ ordered_fork.T))
    positions = {rid: i for i, rid in enumerate(ids)}
    pooled: dict[tuple[str, str], dict] = {}
    for rid in selected:
        i = positions[rid]
        for method, scores in methods:
            candidates = sorted((j for j in range(len(ids)) if j != i and (method != "tfidf" or scores[i, j] > 0)),
                                key=lambda j: (-scores[i, j], ids[j]))
            for rank, j in enumerate(candidates[:top_k], 1):
                pair = tuple(sorted((rid, ids[j])))
                info = pooled.setdefault(pair, {"sources": []})
                info["sources"].append({"method": method, "query": rid, "rank": rank, "score": float(scores[i, j])})
    pairs = sorted(pooled)
    rng.shuffle(pairs)
    metadata = []
    display = ReviewCorpus.load(corpus_file)
    raw_readmes = display.raw_readmes(sorted({rid for pair in pairs for rid in pair}))
    for a, b in pairs:
        pair_id = sha256(_json([a, b])).hexdigest()
        metadata.append({"pair_id": pair_id, "a": a, "b": b, "already_linked": (a, b) in linked,
                         **pooled[(a, b)]})
    data = {"schema_version": 1, "corpus_sha256": provenance["corpus_sha256"], "index_sha256": index_digest,
            "snapshot_sha256": provenance["snapshot_sha256"], "graph_sha256": sha256(graph_bytes).hexdigest(),
            "seed": seed, "top_k": top_k, "sample": selected, "isolated_sample": n_isolated,
            "fork_index_sha256": fork_digest, "methods": [name for name, _ in methods],
            "tfidf": tfidf_info, "pairs": metadata}
    atomic_write_bytes(out / "review.csv", review_csv(pairs, repo_data, display.texts, raw_readmes))
    atomic_write_bytes(out / "pool.json", _json(data))
    return {"sample": len(selected), "isolated": n_isolated, "pairs": len(pairs),
            "tfidf_available": tfidf_info["available"]}


def score_pool(pool: Path, review: Path, output: Path) -> dict:
    """Summarize judgments only for genuinely retrieved, previously unlinked pairs."""
    if output.exists():
        raise ValueError("output already exists; choose a new path")
    metadata = json.loads(pool.read_bytes())
    if (not isinstance(metadata, dict) or type(metadata.get("schema_version")) is not int
            or metadata["schema_version"] not in (1, 2) or not isinstance(metadata.get("pairs"), list)):
        raise ValueError("invalid pool metadata")
    methods = metadata.get("methods", ["dense", "tfidf"] if metadata["schema_version"] == 1 else None)
    if (not isinstance(methods, list) or not methods or any(not isinstance(method, str) or not method for method in methods)
            or len(set(methods)) != len(methods)):
        raise ValueError("invalid pool methods")
    for pair in metadata["pairs"]:
        if (not isinstance(pair, dict) or not isinstance(pair.get("pair_id"), str) or not pair["pair_id"]
                or type(pair.get("already_linked")) is not bool or not isinstance(pair.get("sources"), list)
                or any(not isinstance(source, dict) or source.get("method") not in methods for source in pair["sources"])):
            raise ValueError("invalid pool pair or retrieval sources")
    if metadata["schema_version"] == 2:
        sampling = metadata.get("sampling")
        controls = sampling.get("control_order") if isinstance(sampling, dict) else None
        if (not isinstance(controls, list) or any(not isinstance(name, str) or not name for name in controls)
                or len(set(controls)) != len(controls)):
            raise ValueError("invalid pool control strata")
        for pair in metadata["pairs"]:
            sources = pair.get("selection_sources")
            if not isinstance(sources, list) or any(
                    not isinstance(source, dict) or not isinstance(source.get("kind"), str)
                    or source["kind"] not in {"retrieval", "control"}
                    or source["kind"] == "control" and source.get("stratum") not in controls for source in sources):
                raise ValueError("invalid pool selection sources")
    with review.open(encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        if not reader.fieldnames or not {"pair_id", "judgment", "duplicate_or_fork"}.issubset(reader.fieldnames):
            raise ValueError("review CSV is missing required columns")
        labels = {}
        allowed = {"same_function", "related", "unrelated", "insufficient"}
        if metadata["schema_version"] == 2:
            from .review_pool import JUDGMENTS

            allowed = JUDGMENTS
        for row in reader:
            if None in row or any(row.get(key) is None for key in ("pair_id", "judgment", "duplicate_or_fork")):
                raise ValueError("review CSV contains malformed rows")
            key = row["pair_id"]
            judgment = row["judgment"].strip().lower()
            duplicate = row["duplicate_or_fork"].strip().lower()
            if key in labels or judgment not in allowed | {""} or duplicate not in {"", "yes", "no"}:
                raise ValueError(f"invalid or duplicate judgment for {key}")
            labels[key] = (judgment, duplicate)
    pairs = metadata["pairs"]
    ids = [pair["pair_id"] for pair in pairs]
    if len(ids) != len(set(ids)) or set(ids) != set(labels):
        raise ValueError("review IDs do not match the pool")
    if metadata["schema_version"] == 2:
        from .review_metrics import comparison_metrics

        metrics, diagnostics = comparison_metrics(metadata, labels)
        report = {"schema_version": 2, "pool_sha256": sha256(pool.read_bytes()).hexdigest(),
                  "review_sha256": sha256(review.read_bytes()).hexdigest(), "metrics": metrics,
                  "diagnostics": diagnostics, "scope": "descriptive_labeled_pool_only",
                  "notes": ["Diagnostic controls are excluded from retrieval precision.",
                            "Insufficient evidence and undecided duplicate status are excluded from precision.",
                            "precision and function_only_precision count only same_function as positive.",
                            "primary_precision counts same_function and complementary as positive.",
                            "extended_precision also counts same_topic as positive.",
                            "Scores describe eligible judgments; inspect unjudged and fully_judged for coverage.",
                            "Wilson intervals assume independent binomial observations; related pairs may violate this assumption.",
                            "This pool does not measure corpus-wide recall or held-out quality.",
                            "No population weighting is applied; anchor strata are deliberately balanced."]}
        atomic_write_bytes(output, _json(report))
        return metrics
    metrics = {}
    for method in methods:
        retrieved = [pair for pair in pairs if not pair["already_linked"]
                     and any(source["method"] == method for source in pair["sources"])]
        judged = [pair for pair in retrieved if labels[pair["pair_id"]][0]]
        unknown_duplicate = sum(labels[p["pair_id"]][1] == "" for p in judged)
        eligible = [pair for pair in judged if labels[pair["pair_id"]][1] == "no"
                    and labels[pair["pair_id"]][0] != "insufficient"]
        positive = sum(labels[pair["pair_id"]][0] == "same_function" for pair in eligible)
        total = len(eligible)
        interval = None
        if total:
            z = 1.959963984540054
            fraction = positive / total
            denominator = 1 + z * z / total
            center = (fraction + z * z / (2 * total)) / denominator
            margin = z * math.sqrt(fraction * (1 - fraction) / total + z * z / (4 * total * total)) / denominator
            interval = [max(0.0, center - margin), min(1.0, center + margin)]
        metrics[method] = {"new_retrieved": len(retrieved), "judged": len(judged),
                           "awaiting_duplicate_decision": unknown_duplicate, "eligible": total,
                           "insufficient": sum(labels[p["pair_id"]][0] == "insufficient" for p in judged),
                           "same_function": positive, "precision": positive / total if total else None,
                           "wilson_95": interval}
    report = {"schema_version": 1, "pool_sha256": sha256(pool.read_bytes()).hexdigest(),
              "review_sha256": sha256(review.read_bytes()).hexdigest(), "metrics": metrics}
    atomic_write_bytes(output, _json(report))
    return metrics
