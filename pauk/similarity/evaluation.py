"""Prepare and score a blinded review of all new pairs from the selected map profile."""

import csv
import io
import json
from hashlib import sha256
from importlib.resources import files
from pathlib import Path

import numpy as np

from pauk.storage.atomic import atomic_write_bytes

from .index import _json
from .paths import separate_output
from .ranking import neighbor_ranks, select_pairs
from .review_data import MAP_METHOD, MAP_NEIGHBORS, ReviewCorpus, map_profile, review_csv, review_graph
from .review_metrics import _summary


def create_pool(corpus: Path, index: Path, graph: Path, out: Path) -> dict:
    """Review the complete selected output, excluding existing baseline links."""
    display = ReviewCorpus.load(corpus)
    manifest, vectors, index_digest, index_root = display.verified_index(index)
    separate_output(out, [display.root, index_root, graph], label="review", new_or_empty=True)
    graph_bytes = graph.read_bytes()
    linked = review_graph(json.loads(graph_bytes), set(display.rows), display.provenance["snapshot_sha256"])
    ids = [row["id"] for row in manifest["rows"]]
    scores = np.clip(vectors.astype(np.float64) @ vectors.astype(np.float64).T, -1.0, 1.0)
    selected = select_pairs(ids, scores, neighbor_ranks(ids, scores), **MAP_NEIGHBORS)
    new = [pair for pair in selected if (pair["a"], pair["b"]) not in linked]
    records = [{**pair, "pair_id": sha256(_json([pair["a"], pair["b"]])).hexdigest(), "already_linked": False,
                "sources": [{"method": MAP_METHOD, "query": pair[side], "rank": pair[f"rank_{side}"],
                             "score": pair["score"]} for side in ("a", "b") if pair[f"rank_{side}"] is not None],
                "selection_sources": [{"kind": "retrieval"}]} for pair in new]
    records.sort(key=lambda record: record["pair_id"])
    pairs = [(pair["a"], pair["b"]) for pair in records]
    raw = display.raw_readmes(sorted({rid for pair in pairs for rid in pair}))
    metadata = {"schema_version": 2, "purpose": "complete_selected_new_edges", **display.provenance,
                "index_sha256": index_digest, "graph_sha256": sha256(graph_bytes).hexdigest(),
                "profile": map_profile(), "methods": [MAP_METHOD], "sampling": {"control_order": []},
                "pairs": records}
    review_bytes = review_csv(pairs, display.rows, display.texts, raw)
    instructions = files("pauk.similarity").joinpath("labeling.md").read_bytes()
    if sha256(display.source.read_bytes()).hexdigest() != display.provenance["corpus_sha256"]:
        raise ValueError("corpus changed while preparing review")
    atomic_write_bytes(out / "review.csv", review_bytes)
    atomic_write_bytes(out / "instructions.md", instructions)
    atomic_write_bytes(out / "pool.json", _json(metadata))
    return {"semantic_pairs": len(selected), "new_pairs": len(pairs)}


def score_pool(pool: Path, review: Path, output: Path) -> dict:
    """Summarize judgments only for genuinely retrieved, previously unlinked pairs."""
    if output.exists():
        raise ValueError("output already exists; choose a new path")
    pool_bytes = pool.read_bytes()
    metadata = json.loads(pool_bytes)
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
    review_bytes = review.read_bytes()
    with io.TextIOWrapper(io.BytesIO(review_bytes), encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        if not reader.fieldnames or not {"pair_id", "judgment", "duplicate_or_fork"}.issubset(reader.fieldnames):
            raise ValueError("review CSV is missing required columns")
        if len(set(reader.fieldnames)) != len(reader.fieldnames):
            raise ValueError("review CSV contains duplicate columns")
        labels = {}
        allowed = {"same_function", "related", "unrelated", "insufficient"}
        if metadata["schema_version"] == 2:
            from .review_metrics import JUDGMENTS

            allowed = JUDGMENTS
        for row in reader:
            if None in row or None in row.values():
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
    provenance = {"schema_version": metadata["schema_version"], "pool_sha256": sha256(pool_bytes).hexdigest(),
                  "review_sha256": sha256(review_bytes).hexdigest()}
    if metadata["schema_version"] == 2:
        from .review_metrics import comparison_metrics

        metrics, diagnostics = comparison_metrics(metadata, labels)
        report = {**provenance, "metrics": metrics,
                  "diagnostics": diagnostics, "scope": "descriptive_labeled_pool_only",
                  "notes": ["Diagnostic controls are excluded from retrieval precision.",
                            "Insufficient evidence and undecided duplicate status are excluded from precision.",
                            "precision and function_only_precision count only same_function as positive.",
                            "primary_precision counts same_function and complementary as positive.",
                            "extended_precision also counts same_topic as positive.",
                            "Scores describe eligible judgments; inspect unjudged and fully_judged for coverage.",
                            "Wilson intervals assume independent binomial observations; related pairs may violate this assumption.",
                            "This pool does not measure corpus-wide recall or held-out quality.",
                            "Scores describe the supplied labeled pool without population weighting."]}
        atomic_write_bytes(output, _json(report))
        return metrics
    metrics = {}
    for method in methods:
        retrieved = [pair for pair in pairs if not pair["already_linked"]
                     and any(source["method"] == method for source in pair["sources"])]
        summary = _summary(retrieved, labels)
        legacy_fields = ("judged", "awaiting_duplicate_decision", "eligible", "insufficient",
                         "same_function", "precision", "wilson_95")
        metrics[method] = {"new_retrieved": len(retrieved), **{key: summary[key] for key in legacy_fields}}
    report = {**provenance, "metrics": metrics}
    atomic_write_bytes(output, _json(report))
    return metrics
