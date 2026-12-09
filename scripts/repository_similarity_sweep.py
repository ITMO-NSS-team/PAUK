"""Offline experiment grid. Writes only the chosen output directory, never a database.

Run with `uv run --extra similarity-eval python scripts/repository_similarity_sweep.py`.
Input indexes are reused, so this sweep needs no model download or GPU.
"""

import argparse
import csv
import io
import json
import math
import platform
import re
import shutil
import sys
import zipfile
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from urllib.parse import urlsplit

import networkx as nx
import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer

from pauk.gui.graph_builder.layout import ForceAtlasLayouter
from pauk.similarity.index import _fork_texts, _read_corpus
from pauk.similarity.neighbors import _load_index
from pauk.similarity.review_data import ReviewCorpus, review_graph
from pauk.storage.atomic import atomic_write_bytes
from pauk.urls import normalize_repo_url

DENSE_THRESHOLDS = [.45, .5, .55, .6, .625, .65, .675, .7, .725, .75, .8, .85]
TFIDF_THRESHOLDS = [.05, .1, .14, .16, .18, .2, .22, .26, .3, .35, .4, .5]


def project_root():
    """Find sources in either a checkout's scripts/ or an extracted bundle's code/."""
    directory = Path(__file__).resolve().parent
    for candidate in (directory.parent, directory):
        if (candidate / "pyproject.toml").is_file() and (candidate / "pauk").is_dir():
            return candidate
    raise ValueError("sweep source package is missing; extract code/pauk.zip before reproducing the bundle")


def archive_package(package, target):
    """Save portable package sources without environments, build outputs or bytecode."""
    excluded = {"node_modules", "__pycache__", ".git", ".venv", "venv", "dist", "dist-public",
                ".pytest_cache", ".ruff_cache"}
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for directory, directories, filenames in package.walk():
            directories[:] = sorted(name for name in directories if name not in excluded)
            for name in sorted(filenames):
                path = directory / name
                if (path.is_file() and not path.is_symlink() and not name.startswith(".env")
                        and path.suffix not in {".pyc", ".pyo", ".log", ".tmp"}):
                    archive.write(path, path.relative_to(package.parent).as_posix())


def copy_corpus(corpus, target):
    """Freeze the current manifest and verified source blobs, omitting unrelated run leftovers."""
    corpus.raw_readmes(sorted(corpus.rows))
    payload = corpus.source.read_bytes()
    if sha256(payload).hexdigest() != corpus.provenance["corpus_sha256"]:
        raise ValueError("corpus changed while preparing the sweep")
    target.mkdir(parents=True, exist_ok=True)
    (target / "manifest.json").write_bytes(payload)
    (target / "versions").mkdir(exist_ok=True)
    (target / "versions" / f"{sha256(payload).hexdigest()}.json").write_bytes(payload)
    for row in corpus.rows.values():
        blob = (row.get("readme") or {}).get("blob")
        if blob:
            (target / "blobs").mkdir(exist_ok=True)
            shutil.copyfile(corpus.root / blob, target / blob)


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


def repository_owner(url):
    """Return a canonical, host-qualified owner only for a usable repository URL."""
    if not url:
        return None
    try:
        parsed = urlsplit(normalize_repo_url(url))
    except ValueError:
        return None
    if parsed.scheme != "https" or not parsed.netloc or parsed.username is not None:
        return None
    match = re.fullmatch(r"/([\w.-]+)/([\w.-]+)", parsed.path)
    if not match or any(part in {".", ".."} for part in match.groups()):
        return None
    return parsed.netloc, match[1]


def run(args):
    out = args.out
    project = project_root()
    output_root = out.resolve()
    input_roots = [args.corpus.resolve(), args.index.resolve(), args.fork_index.resolve(),
                   args.snapshot.resolve(), args.graph.resolve(),
                   project / "pauk"]
    if any(output_root.is_relative_to(root) or root.is_relative_to(output_root) for root in input_roots):
        raise ValueError("sweep output must be separate from corpus, index, snapshot, graph and package paths")
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise ValueError("sweep output must be new or empty; preserve previous results")
    provenance, documents, texts, skipped = _read_corpus(args.corpus / "manifest.json")
    clean, clean_vectors, clean_hash, _ = _load_index(args.index)
    fork, fork_vectors, fork_hash, _ = _load_index(args.fork_index)
    corpus = json.loads((args.corpus / "manifest.json").read_bytes())
    repos = {r["id"]: r for r in corpus["repositories"]}
    owners = {rid: repository_owner(row.get("url")) for rid, row in repos.items()}
    ids = sorted(d.id for d in documents)
    if len(ids) < 2:
        raise ValueError("at least two prepared repositories are required")
    expected_clean = {d.id: d.text_sha256 for d in documents}
    expected_fork = {d.id: d.text_sha256 for d in _fork_texts(args.corpus / "manifest.json", documents)[0]}
    for manifest, expected, variant in ((clean, expected_clean, "cleaned"), (fork, expected_fork, "fork")):
        if any(manifest.get(key, provenance[key] if key == "cleaner_version" else None) != provenance[key]
               for key in ("corpus_sha256", "snapshot_sha256", "cleaner_version")):
            raise ValueError("index and corpus fingerprints differ")
        if manifest["encoder"].get("text_variant", "cleaned") != variant:
            raise ValueError("index text variant differs from the requested method")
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
    display = ReviewCorpus.load(args.corpus)
    display.raw_readmes(sorted(display.rows))
    vectorizer = TfidfVectorizer(sublinear_tf=True, max_df=.35, ngram_range=(1, 2))
    tfidf_info = {"available": True, "unavailable_reason": None}
    try:
        lexical = vectorizer.fit_transform([texts[expected_clean[rid]] for rid in ids])
    except ValueError as exc:
        lexical = None
        tfidf_info.update(available=False, unavailable_reason=str(exc))
    out.mkdir(parents=True, exist_ok=True)
    source = out / "inputs"
    source.mkdir(exist_ok=True)
    code = out / "code"
    code.mkdir(exist_ok=True)
    shutil.copyfile(__file__, code / Path(__file__).name)
    shutil.copyfile(Path(__file__).with_name("repository_similarity_report.html"), code / "repository_similarity_report.html")
    archive_package(project / "pauk", code / "pauk.zip")
    for filename in ("pyproject.toml", "uv.lock", "README.md"):
        shutil.copyfile(project / filename, code / filename)
    copy_corpus(display, source / "corpus")
    shutil.copyfile(args.snapshot, source / "graph_snapshot.json")
    shutil.copyfile(args.graph, source / "graph-data.json")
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
    if lexical is not None:
        matrices["tfidf"] = np.clip((lexical @ lexical.T).toarray(), -1, 1)
        tfidf_info.update(vocabulary={k: int(v) for k, v in vectorizer.vocabulary_.items()},
                          idf=vectorizer.idf_.tolist())
    write_json(source / "tfidf-settings.json", {"sublinear_tf": True, "max_df": .35, "ngram_range": [1, 2],
                                             **tfidf_info})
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
                              **stats, "same_owner_pairs": sum(bool(owners[p["a"]]) and owners[p["a"]] == owners[p["b"]] for p in pairs),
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
                    print(f"{len(rows)}/{len(matrices) * 72} {run_id}: {len(pairs)} pairs", flush=True)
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
                "tfidf": {key: tfidf_info[key] for key in ("available", "unavailable_reason")},
                "quality": "No relevance judgments. Structural metrics do not establish functional accuracy."}
    payload = {"rows": rows, "runs": previews, "baseline": baseline, "seed": args.seed, "nodes": [
        {"id": n, "label": next((r["label"] for r in graph_data["repos"] if r["key"] == n), n) or n}
        for n in nodes], "baseEdges": [[nodes.index(a), nodes.index(b)] for a, b in base],
        "baselineXY": [baseline_positions[n] for n in nodes]}
    template = Path(__file__).with_name("repository_similarity_report.html").read_text(encoding="utf8")
    (out / "index.html").write_text(template.replace("__DATA__", json.dumps(payload, ensure_ascii=True).replace("<", "\\u003c")), encoding="utf8")
    (out / "REPRODUCE.txt").write_text(
        "Private research bundle: includes the source snapshot and README texts.\n"
        "From this directory, with Python 3.12+ and uv installed:\n\n"
        "python -m zipfile -e code/pauk.zip code\n"
        "uv run --frozen --project code --extra similarity-eval python code/repository_similarity_sweep.py "
        "--corpus inputs/corpus --index inputs/cleaned-index --fork-index inputs/fork-index "
        "--snapshot inputs/graph_snapshot.json --graph inputs/graph-data.json "
        f"--out reproduced --seed {args.seed}\n\n"
        "The first dependency installation needs network access; existing vectors are reused.\n"
        "No machine-specific paths or model download are required. Choose a new output directory for each run.\n",
        encoding="utf-8")
    inventory = {p.relative_to(out).as_posix(): sha256(p.read_bytes()).hexdigest() for p in out.rglob("*") if p.is_file()}
    encoded_manifest = json.dumps(metadata, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    inventory["manifest.json"] = sha256(encoded_manifest).hexdigest()
    write_json(out / "sha256.json", inventory)
    atomic_write_bytes(out / "manifest.json", encoded_manifest)
    print("complete", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("corpus", "index", "fork-index", "snapshot", "graph", "out"):
        parser.add_argument("--" + option, type=Path, required=True,
                            help="directory containing manifest.json" if option in {"corpus", "index", "fork-index"} else None)
    parser.add_argument("--seed", type=int, default=42)
    run(parser.parse_args())
