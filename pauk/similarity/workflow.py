"""Build static map data from the selected profile, preserving all source artifacts."""

import json
import logging
from hashlib import sha256
from pathlib import Path

from pauk.gui.graph_builder.builder import write_site_data
from pauk.sources.github import GitHubClient
from pauk.storage.atomic import atomic_write_bytes

from .corpus import _repositories, collect
from .index import _corpus_root, _json, build_index
from .neighbors import _load_index, build_neighbors
from .profile import SELECTED_PROFILE
from .review_data import ReviewCorpus

logger = logging.getLogger(__name__)


def _separate_output(out: Path, sources: list[Path]) -> None:
    if any(out.is_relative_to(source) or source.is_relative_to(out) for source in sources):
        raise ValueError("build output must be separate from the snapshot, corpus, index and README cache")
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise ValueError("build output must be new or empty; preserve previous runs")


def _verify_corpus(source: Path, snapshot_digest: str, repository_ids: set[str]) -> ReviewCorpus:
    corpus = ReviewCorpus.load(source)
    if corpus.provenance["snapshot_sha256"] != snapshot_digest:
        raise ValueError("corpus belongs to a different snapshot")
    if set(corpus.rows) != repository_ids:
        raise ValueError("corpus repository IDs differ from the snapshot")
    if corpus.provenance["cleaner_version"] < SELECTED_PROFILE.minimum_cleaner_version:
        raise ValueError("selected profile requires cleaner version 2 or later")
    return corpus


def _verify_index(corpus: ReviewCorpus, source: Path) -> tuple[dict, str]:
    manifest, _, digest, _ = corpus.verified_index(source)
    encoder = manifest["encoder"]
    expected = SELECTED_PROFILE.as_dict()
    for field in ("model", "revision", "dimensions", "max_tokens", "text_variant"):
        if encoder.get(field) != expected[field]:
            raise ValueError(f"index {field} does not match selected profile {SELECTED_PROFILE.name}")
    return manifest, digest


def build_map(snapshot: Path, out: Path, *, corpus: Path | None = None, index: Path | None = None,
              readme_cache: Path | None = None, client: GitHubClient | None = None,
              batch_size: int = 8, seed: int = 42, refresh: bool = False) -> dict:
    """Collect/encode when needed, verify reused inputs, then export neighbors and public/private site data.

    A successful run writes build.json last. Failed runs remain available for inspection;
    they are not silently resumed over partially written site data.
    """
    if type(batch_size) is not int or batch_size < 1 or type(refresh) is not bool:
        raise ValueError("batch-size must be positive and refresh must be a boolean")
    if type(seed) is not int or not 0 <= seed < 2**32:
        raise ValueError("seed must be an integer between 0 and 4294967295")
    if index is not None and corpus is None:
        raise ValueError("--index requires --corpus for text and provenance verification")
    if corpus is not None and refresh:
        raise ValueError("--refresh applies only when collecting a new corpus")
    if corpus is None and (client is None or readme_cache is None):
        raise ValueError("collecting a corpus requires a GitHub client and README cache")
    snapshot, out = snapshot.resolve(), out.resolve()
    sources = [snapshot]
    if corpus is not None:
        sources.append(_corpus_root(corpus / "manifest.json" if corpus.is_dir() else corpus))
    if index is not None:
        sources.append(_load_index(index)[3].resolve())
    if readme_cache is not None:
        sources.append(readme_cache.resolve())
    _separate_output(out, sources)
    payload = snapshot.read_bytes()
    snapshot_digest = sha256(payload).hexdigest()
    repository_ids = {row["id"] for row in _repositories(json.loads(payload))}
    del payload
    display = _verify_corpus(corpus, snapshot_digest, repository_ids) if corpus is not None else None
    verified_index = _verify_index(display, index) if index is not None else None

    out.mkdir(parents=True, exist_ok=True)
    corpus_source = corpus
    if display is None:
        corpus_source = out / "corpus"
        logger.info("similarity build: collecting repository texts")
        collect(snapshot, corpus_source, readme_cache, client, refresh=refresh)
        display = _verify_corpus(corpus_source, snapshot_digest, repository_ids)
    index_source = index
    if index_source is None:
        index_source = out / "index"
        logger.info("similarity build: encoding %s texts", SELECTED_PROFILE.text_variant)
        build_index(corpus_source, index_source, batch_size=batch_size, max_tokens=SELECTED_PROFILE.max_tokens,
                    text_variant=SELECTED_PROFILE.text_variant)
        verified_index = _verify_index(display, index_source)
    index_manifest, index_digest = verified_index
    neighbors_root = out / "neighbors"
    logger.info("similarity build: union top-%d, cosine >= %s", SELECTED_PROFILE.top_k, SELECTED_PROFILE.min_score)
    build_neighbors(index_source, neighbors_root, top_k=SELECTED_PROFILE.top_k,
                    min_score=SELECTED_PROFILE.min_score, mutual=SELECTED_PROFILE.mutual)
    neighbors_file = neighbors_root / "manifest.json"
    neighbors_bytes = neighbors_file.read_bytes()
    neighbors = json.loads(neighbors_bytes)
    if (neighbors["index_sha256"] != index_digest
            or neighbors["corpus_sha256"] != display.provenance["corpus_sha256"]
            or neighbors["snapshot_sha256"] != snapshot_digest):
        raise ValueError("source index or corpus changed during the build")
    site = out / "site"
    logger.info("similarity build: exporting the map with semantic layout enabled")
    counts = write_site_data(snapshot, site, seed, similarity=neighbors_file,
                             similarity_layout=SELECTED_PROFILE.similarity_layout)
    if (sha256(snapshot.read_bytes()).hexdigest() != snapshot_digest
            or sha256(display.source.read_bytes()).hexdigest() != display.provenance["corpus_sha256"]
            or sha256((index_source / "manifest.json" if index_source.is_dir() else index_source).read_bytes()).hexdigest()
            != index_digest):
        raise ValueError("source snapshot, corpus or index changed during the build")
    graph = json.loads((site / "private/graph-data.json").read_bytes())
    new_edges = sum(edge.get("via") == ["semantic"] for edge in graph["repo_edges"])
    artifacts = {path.relative_to(out).as_posix(): sha256(path.read_bytes()).hexdigest()
                 for path in sorted(site.rglob("*.json")) if path.is_file()}
    report = {"schema_version": 1, "profile": SELECTED_PROFILE.as_dict(),
              "status": "experimental_user_selected_profile", "seed": seed,
              "snapshot_sha256": snapshot_digest, "corpus_sha256": display.provenance["corpus_sha256"],
              "cleaner_version": display.provenance["cleaner_version"], "index_sha256": index_digest,
              "encoder": index_manifest["encoder"], "neighbors_sha256": sha256(neighbors_bytes).hexdigest(),
              "sources": {"snapshot": str(snapshot), "corpus": str(display.source.resolve()),
                          "index": str(index_source.resolve())},
              "reused_corpus": corpus is not None, "reused_index": index is not None,
              "semantic_pairs": len(neighbors["pairs"]), "new_semantic_edges": new_edges,
              "site": "site", "counts": counts, "artifacts_sha256": artifacts}
    atomic_write_bytes(out / "build.json", _json(report))
    return {"profile": SELECTED_PROFILE.name, "semantic_pairs": len(neighbors["pairs"]),
            "new_semantic_edges": new_edges, "site": str(site), **counts}
