"""Offline experiment grid. Writes only the chosen output directory, never a database.

Run in the experiment container with PYTHONPATH=/workspace. Input indexes
are reused, so this sweep needs no model download or GPU.
"""

import argparse
import csv
import io
import json
import math
import platform
import shutil
import sys
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path

import networkx as nx
import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer

from pauk.gui.graph_builder.layout import ForceAtlasLayouter
from pauk.similarity.index import _fork_texts, _read_corpus
from pauk.similarity.neighbors import _load_index
from pauk.similarity.review_data import review_graph

DENSE_THRESHOLDS = [.45, .5, .55, .6, .625, .65, .675, .7, .725, .75, .8, .85]
TFIDF_THRESHOLDS = [.05, .1, .14, .16, .18, .2, .22, .26, .3, .35, .4, .5]


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def write_csv(path, rows):
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=list(rows[0]) if rows else ["a", "b", "score"])
    writer.writeheader()
    for row in rows:
        safe = {key: "'" + value if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@"))
                else value for key, value in row.items()}
        writer.writerow(safe)
    path.write_text("\ufeff" + stream.getvalue(), encoding="utf-8")


def select_pairs(ids, scores, k, threshold, mutual):
    nearest = {}
    for i in range(len(ids)):
        order = sorted((j for j in range(len(ids)) if j != i), key=lambda j: (-scores[i, j], ids[j]))
        nearest[i] = {j: rank for rank, j in enumerate(order[:k], 1)}
    pairs = []
    for i, a in enumerate(ids):
        for j in range(i + 1, len(ids)):
            b = ids[j]
            left, right = nearest[i].get(j), nearest[j].get(i)
            selected = (left is not None and right is not None) if mutual else (left is not None or right is not None)
            if selected and scores[i, j] >= threshold:
                pairs.append({"a": a, "b": b, "score": float(scores[i, j]), "rank_a": left, "rank_b": right})
    return sorted(pairs, key=lambda p: (-p["score"], p["a"], p["b"]))


def structural_metrics(nodes, edges):
    graph = nx.Graph()
    graph.add_nodes_from(nodes)
    graph.add_edges_from(edges)
    return {"edges": graph.number_of_edges(), "isolated": nx.number_of_isolates(graph),
            "largest_component": max(map(len, nx.connected_components(graph)), default=0),
            "components": nx.number_connected_components(graph),
            "max_degree": max(dict(graph.degree()).values(), default=0)}


def layout(nodes, edges, seed):
    positions, _ = ForceAtlasLayouter(seed).blended(edges, nodes, 100, 6)
    return positions


def baseline_weights(graph_data, repository_ids):
    """Require original weights: rounded mixed edges cannot be exactly decontaminated."""
    linked = review_graph(graph_data, set(repository_ids))
    if any("semantic" in (edge.get("via") or []) for edge in graph_data["repo_edges"]):
        raise ValueError("sweep requires an original graph; rebuild with pauk gui build without "
                         "--similarity-edges and --similarity-layout")
    weights = {}
    for edge in graph_data["repo_edges"]:
        pair = tuple(sorted((edge["s"], edge["t"])))
        weight = edge.get("w")
        if type(weight) not in (int, float) or not math.isfinite(weight) or weight <= 0 or pair in weights:
            raise ValueError("graph contains invalid or duplicate baseline weights")
        weights[pair] = weight
    if set(weights) != linked:
        raise ValueError("graph baseline weights differ from validated repository pairs")
    return sorted(repository_ids), weights


def run(args):
    out = args.out
    if (out / "manifest.json").exists():
        raise ValueError("output already contains a completed experiment; choose another directory")
    provenance, documents, texts, skipped = _read_corpus(args.corpus / "manifest.json")
    clean, clean_vectors, clean_hash, _ = _load_index(args.index)
    fork, fork_vectors, fork_hash, _ = _load_index(args.fork_index)
    corpus = json.loads((args.corpus / "manifest.json").read_bytes())
    repos = {r["id"]: r for r in corpus["repositories"]}
    ids = sorted(d.id for d in documents)
    expected_clean = {d.id: d.text_sha256 for d in documents}
    expected_fork = {d.id: d.text_sha256 for d in _fork_texts(args.corpus / "manifest.json", documents)[0]}
    for manifest, expected in ((clean, expected_clean), (fork, expected_fork)):
        if manifest["corpus_sha256"] != provenance["corpus_sha256"]:
            raise ValueError("index and corpus fingerprints differ")
        if {r["id"]: r["text_sha256"] for r in manifest["rows"]} != expected:
            raise ValueError("index rows differ from expected texts")
    for key in ("model", "revision", "max_tokens", "runtime", "dimensions"):
        if clean["encoder"].get(key) != fork["encoder"].get(key):
            raise ValueError("dense indexes use different encoder settings")
    if sha256(args.snapshot.read_bytes()).hexdigest() != provenance["snapshot_sha256"]:
        raise ValueError("snapshot and corpus differ")
    graph_data = json.loads(args.graph.read_bytes())
    nodes, base = baseline_weights(graph_data, repos)
    base_iso = set(nodes) - {n for pair in base for n in pair}
    out.mkdir(parents=True, exist_ok=True)
    source = out / "inputs"
    source.mkdir(exist_ok=True)
    code = out / "code"
    code.mkdir(exist_ok=True)
    shutil.copyfile(__file__, code / Path(__file__).name)
    shutil.copyfile(Path(__file__).with_name("repository_similarity_report.html"), code / "repository_similarity_report.html")
    shutil.make_archive(str(code / "pauk"), "zip", root_dir=Path(__file__).resolve().parents[1], base_dir="pauk")
    shutil.copytree(args.corpus, source / "corpus", dirs_exist_ok=True)
    for name, directory, manifest in (("cleaned-index", args.index, clean), ("fork-index", args.fork_index, fork)):
        target = source / name
        (target / "matrices").mkdir(parents=True, exist_ok=True)
        shutil.copyfile(directory / "manifest.json", target / "manifest.json")
        shutil.copyfile(directory / manifest["matrix"], target / manifest["matrix"])
    write_json(source / "repository-graph.json", {"repos": graph_data["repos"], "repo_edges": graph_data["repo_edges"],
                                                "departments": graph_data["departments"], "repo_groups": graph_data.get("repo_groups", [])})
    matrices = {}
    for name, manifest, vectors in (("bge_cleaned", clean, clean_vectors), ("bge_fork", fork, fork_vectors)):
        positions = {r["id"]: i for i, r in enumerate(manifest["rows"])}
        matrix = vectors[[positions[rid] for rid in ids]].astype(np.float64)
        matrices[name] = np.clip(matrix @ matrix.T, -1, 1)
    vectorizer = TfidfVectorizer(sublinear_tf=True, max_df=.35, ngram_range=(1, 2))
    lexical = vectorizer.fit_transform([texts[expected_clean[rid]] for rid in ids])
    matrices["tfidf"] = np.clip((lexical @ lexical.T).toarray(), -1, 1)
    write_json(source / "tfidf-settings.json", {"sublinear_tf": True, "max_df": .35, "ngram_range": [1, 2],
                                             "vocabulary": {k: int(v) for k, v in vectorizer.vocabulary_.items()},
                                             "idf": vectorizer.idf_.tolist()})
    write_json(source / "matrix-row-ids.json", ids)
    for name, scores in matrices.items():
        np.save(source / f"{name}-cosines.npy", scores, allow_pickle=False)
    baseline = structural_metrics(nodes, base)
    baseline_positions = layout(nodes, base, args.seed)
    write_json(out / "baseline.json", {"metrics": baseline, "positions": baseline_positions})
    rows, previews = [], []
    for name, scores in matrices.items():
        thresholds = TFIDF_THRESHOLDS if name == "tfidf" else DENSE_THRESHOLDS
        for k in (1, 3, 5):
            for mutual in (False, True):
                for threshold in thresholds:
                    run_id = f"{name}_k{k}_{'mutual' if mutual else 'union'}_t{threshold:g}"
                    directory = out / "runs" / run_id
                    directory.mkdir(parents=True, exist_ok=True)
                    pairs = select_pairs(ids, scores, k, threshold, mutual)
                    merged = dict(base)
                    for pair in pairs:
                        key = (pair["a"], pair["b"])
                        merged[key] = merged.get(key, 0) + .5 * pair["score"]
                    stats = structural_metrics(nodes, merged)
                    participants = {p[n] for p in pairs for n in ("a", "b")}
                    new_pairs = [p for p in pairs if (p["a"], p["b"]) not in base]
                    semantic_stats = structural_metrics(nodes, [(p["a"], p["b"]) for p in pairs])
                    metric = {"run": run_id, "method": name, "threshold": threshold, "top_k": k,
                              "mode": "mutual" if mutual else "union", "semantic_pairs": len(pairs),
                              "new_pairs": len(new_pairs), "existing_pairs": len(pairs)-len(new_pairs),
                              "participating_repos": len(participants), "rescued_isolates": len(base_iso & participants),
                              "semantic_largest_component": semantic_stats["largest_component"],
                              "semantic_max_degree": semantic_stats["max_degree"],
                              "median_score": float(np.median([p["score"] for p in pairs])) if pairs else None,
                              **stats, "same_owner_pairs": sum(repos[p["a"]]["url"].split("/")[3].lower() == repos[p["b"]]["url"].split("/")[3].lower() for p in pairs),
                              "same_known_language_pairs": sum(bool(repos[p["a"]].get("language")) and repos[p["a"]].get("language") == repos[p["b"]].get("language") for p in pairs),
                              "identical_cleaned_text_pairs": sum(expected_clean[p["a"]] == expected_clean[p["b"]] for p in pairs),
                              "precision": None, "judged_pairs": 0}
                    neighbors = {"schema_version": 1, **provenance, "method": name,
                                 "index_sha256": clean_hash if name == "bge_cleaned" else fork_hash if name == "bge_fork" else None,
                                 "top_k": k, "min_score": threshold, "mutual": mutual,
                                 "pairs": [{**p, "text_sha256_a": (expected_fork if name == "bge_fork" else expected_clean)[p["a"]],
                                            "text_sha256_b": (expected_fork if name == "bge_fork" else expected_clean)[p["b"]]} for p in pairs]}
                    write_json(directory / "neighbors.json", neighbors)
                    write_json(directory / "metrics.json", metric)
                    write_csv(directory / "pairs.csv", [{**p, "new_edge": (p["a"], p["b"]) not in base,
                               "url_a": repos[p["a"]]["url"], "url_b": repos[p["b"]]["url"],
                               "description_a": repos[p["a"]].get("description") or "",
                               "description_b": repos[p["b"]].get("description") or ""} for p in pairs])
                    coordinates = layout(nodes, merged, args.seed)
                    write_json(directory / "layout.json", coordinates)
                    rows.append(metric)
                    previews.append({"id": run_id, "xy": [coordinates[n] for n in nodes],
                                     "semantic": [[nodes.index(p["a"]), nodes.index(p["b"])] for p in pairs]})
                    print(f"{len(rows)}/216 {run_id}: {len(pairs)} pairs", flush=True)
    write_csv(out / "comparison.csv", rows)
    write_json(out / "comparison.json", rows)
    metadata = {"schema_version": 1, "runs": len(rows), "seed": args.seed, "baseline": baseline,
                "eligible_repositories": len(ids), "skipped_repositories": skipped, **provenance,
                "graph_sha256": sha256(args.graph.read_bytes()).hexdigest(),
                "encoder": clean["encoder"], "python": platform.python_version(),
                "command": sys.argv, "script_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
                "packages": {n: version(n) for n in ("numpy", "networkx", "scikit-learn", "scipy", "fa2-modified")},
                "layout": "100 FA2 iterations, minimum distance 6, visible edges only, no synthetic department edges",
                "thresholds": {"dense": DENSE_THRESHOLDS, "tfidf": TFIDF_THRESHOLDS},
                "quality": "No relevance judgments. Structural metrics do not establish functional accuracy."}
    write_json(out / "manifest.json", metadata)
    payload = {"rows": rows, "runs": previews, "baseline": baseline, "nodes": [
        {"id": n, "label": next((r["label"] for r in graph_data["repos"] if r["key"] == n), n) or n}
        for n in nodes], "baseEdges": [[nodes.index(a), nodes.index(b)] for a, b in base],
        "baselineXY": [baseline_positions[n] for n in nodes]}
    template = Path(__file__).with_name("repository_similarity_report.html").read_text(encoding="utf8")
    (out / "index.html").write_text(template.replace("__DATA__", json.dumps(payload, ensure_ascii=True).replace("<", "\\u003c")), encoding="utf8")
    inventory = {str(p.relative_to(out)): sha256(p.read_bytes()).hexdigest() for p in out.rglob("*") if p.is_file()}
    write_json(out / "sha256.json", inventory)
    print("complete", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("corpus", "index", "fork-index", "snapshot", "graph", "out"):
        parser.add_argument("--" + option, type=Path, required=True)
    parser.add_argument("--seed", type=int, default=42)
    run(parser.parse_args())
