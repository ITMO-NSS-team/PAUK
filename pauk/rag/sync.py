"""Bring the built RAG indexes up to date after `pauk publish`.

`pauk publish` writes nodes with `SET n += ...` and never touches `rag_*`
properties (`pauk/rag/graph.py`), so a new publication has no text or vector
until the index is rebuilt. `status` reports what is missing without loading
the embedding model; `sync` rebuilds only the profiles that are behind.

The text of a profile is shared by all models (`rag_text_<profile>`), while
vectors and hashes are per model (`rag_vec_<profile>_<model>`), so a build for
one model rewrites the text the others were embedded from. `sync --all-models`
keeps them together; the production graph is expected to hold one model.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pauk.settings import Settings

from .graph import Graph, index_usable
from .index import ANALYZER, README_FIELDS, build, is_research, manifest_path, text_hash
from .models import Model
from .models import get as get_model
from .profiles import Profile
from .readme import load_readme

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Target:
    """One built profile: the unit `status` reports and `sync` rebuilds."""

    profile: Profile
    model: Model
    built_at: str | None = None
    analyzer: str = ANALYZER
    dimensions: int | None = None

    @property
    def key(self) -> str:
        return f"{self.profile.name}@{self.model.alias}"


def built(config: Settings) -> list[Target]:
    """Profiles with a manifest under `data/rag/profiles`; nothing is built without one."""
    found = []
    for path in sorted((config.data_dir / "rag" / "profiles").glob("*@*.json")):
        target = _read_manifest(path)
        if target is not None:
            found.append(target)
    return found


def production(config: Settings, profile: str = "full", model: str | None = None) -> Target:
    """The single profile the deployment keeps up to date; fails when it was never built."""
    spec = get_model(model or config.rag_embedding_model)
    path = manifest_path(config, profile, spec.alias)
    if not path.is_file():
        raise SystemExit(f"profile {profile!r} is not built with {spec.alias}; run `pauk rag index "
                         f"--profile {profile} --model {spec.alias}` first")
    target = _read_manifest(path)
    if target is None:
        raise SystemExit(f"cannot read manifest {path}")
    return target


def _read_manifest(path: Path) -> Target | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        raw = data["profile"]
        profile = Profile(
            raw["name"],
            tuple(raw.get("publication") or ()),
            tuple(raw.get("repository") or ()),
            skip_non_research=bool(raw.get("skip_non_research", True)),
            description=raw.get("description") or "",
        )
        return Target(profile, get_model(data["model"]), data.get("built_at"),
                      data.get("analyzer") or ANALYZER, data.get("dimensions"))
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        logger.warning("manifest %s is unreadable: %s", path, exc)
        return None


def status(config: Settings, targets: list[Target], graph: Graph | None = None) -> dict[str, Any]:
    """Per label: how many nodes are new, changed, cleared, and how many READMEs are missing.

    Also checks that every required index exists, is ONLINE and configured as
    this build expects: a node can keep its text, vector and hash while the
    index built over them is gone, and an ONLINE vector index of another
    dimensionality silently answers nothing.
    No embedding model is touched, so this is cheap enough to run before every
    rebuild and in a deployment check.
    """
    own_graph = graph is None
    graph = graph or Graph(config)
    try:
        indexes = {row["name"]: row for row in graph.rag_indexes()}
        report = {target.key: _target_status(config, graph, target, indexes) for target in targets}
    finally:
        if own_graph:
            graph.close()
    return {
        "targets": report,
        "stale": sum(entry["stale"] for entry in report.values()),
        "missing_readme": sum(entry["missing_readme"] for entry in report.values()),
        "missing_indexes": len({name for entry in report.values() for name in entry["missing_indexes"]}),
    }


def _target_status(config: Settings, graph: Graph, target: Target,
                   indexes: dict[str, dict[str, Any]]) -> dict[str, Any]:
    labels = {}
    for label in target.profile.labels():
        rows = graph.nodes(label, target.profile, target.model.alias)
        labels[label] = _label_status(config, target, label, rows)
    missing_indexes = []
    for label in target.profile.labels():
        dimensions = target.dimensions if target.dimensions is not None \
            else graph.vector_dimensions(label, target.profile, target.model.alias)
        for kind, name in (("vector", target.profile.vector_index(label, target.model.alias)),
                           ("text", target.profile.text_index(label))):
            if not index_usable(indexes.get(name), kind, dimensions, target.analyzer):
                missing_indexes.append(name)
    return {
        "profile": target.profile.name,
        "model": target.model.alias,
        "built_at": target.built_at,
        "labels": labels,
        "stale": sum(counts["stale"] for counts in labels.values()),
        "missing_readme": sum(counts["readme_missing"] for counts in labels.values()),
        "missing_indexes": missing_indexes,
    }


def _label_status(config: Settings, target: Target, label: str, rows: list[dict[str, Any]]) -> dict[str, int]:
    """Mirror `index._build_label` so that its next run agrees with this count."""
    counts = {"nodes": len(rows), "fresh": 0, "new": 0, "changed": 0, "cleared": 0,
              "not_research": 0, "readme_missing": 0, "stale": 0}
    uses_readme = label == "Repository" and README_FIELDS & set(target.profile.repository)
    for row in rows:
        if label == "Repository" and uses_readme:
            if not row.get("has_readme"):
                row["readme"] = ""  # mirror `index._build_label`: the graph's truth wins
                cached = None
            else:
                cached = load_readme(config, row["id"])
            if cached is None and row.get("has_readme"):
                # An already indexed node must not be rebuilt without its README:
                # the cache is behind, not the graph. A node that was never
                # indexed is new regardless — it waits for the README to be
                # fetched, not to disappear from the index.
                counts["readme_missing"] += 1
                if row.get("hash") is None:
                    counts["new"] += 1
                continue
            row["readme"] = cached or ""
        if label == "Publication" and target.profile.skip_non_research and not is_research(row):
            text = ""
        else:
            text = target.profile.compose(label, row)
        if not text:
            if row.get("hash"):
                counts["cleared"] += 1
            else:
                counts["not_research"] += 1
            continue
        stored = row.get("hash")
        if stored is None:
            counts["new"] += 1
        elif stored != text_hash(target.model.name, text):
            counts["changed"] += 1
        else:
            counts["fresh"] += 1
    counts["stale"] = counts["new"] + counts["changed"] + counts["cleared"]
    return counts


def sync(config: Settings, targets: list[Target], *, graph: Graph | None = None,
         builder: Callable[..., dict[str, Any]] = build, fetch_readmes: bool = False,
         force: bool = False) -> dict[str, Any]:
    """Rebuild only what is behind; a fresh profile never loads the model.

    With `fetch_readmes` missing READMEs are downloaded first, even when the
    profile is otherwise fresh: the fetched text can itself make a node stale.
    A profile that still needs a README stops instead of embedding a shortened
    text - with or without the flag: a silent downgrade of the index is worse
    than a failed sync. An explicit `--fetch-readmes` that could not fetch
    stops even a fresh profile: the fetch was asked for, so its failure is a
    failed sync, not a warning.
    """
    own_graph = graph is None
    graph = graph or Graph(config)
    try:
        before = status(config, targets, graph=graph)
        if fetch_readmes:
            for target in targets:
                if before["targets"][target.key]["missing_readme"]:
                    _fetch_readmes(config, target, graph)
            before = status(config, targets, graph=graph)
        results = {}
        for target in targets:
            entry = before["targets"][target.key]
            if entry["missing_readme"] and fetch_readmes:
                # The flag is an explicit request: a failed fetch must not read
                # as success even when the stale count misses the node - with
                # the README gone its hash is not compared at all.
                raise SystemExit(f"{target.key}: {entry['missing_readme']} repositories have has_readme but no cached "
                                 f"README after fetching; run `pauk rag readmes` and retry")
            if entry["stale"] == 0 and not force:
                if entry["missing_indexes"]:
                    logger.info("%s: restoring %d missing indexes: %s",
                                target.key, len(entry["missing_indexes"]), ", ".join(entry["missing_indexes"]))
                    _restore_indexes(graph, target)
                    results[target.key] = {"status": "indexes restored", "stale": 0,
                                           "indexes": entry["missing_indexes"]}
                    continue
                if entry["missing_readme"]:
                    logger.warning("%s: %d repositories have has_readme but no cached README; run `pauk rag readmes`",
                                   target.key, entry["missing_readme"])
                results[target.key] = {"status": "up to date", "stale": 0}
                continue
            if entry["missing_readme"]:
                hint = "run `pauk rag readmes` or pass --fetch-readmes"
                raise SystemExit(f"{target.key}: {entry['missing_readme']} repositories have has_readme but no "
                                 f"cached README, and rebuilding would drop it from their text; {hint}")
            logger.info("%s: rebuilding %d changed, %d new, %d cleared",
                        target.key, _count(before, target.key, "changed"), _count(before, target.key, "new"),
                        _count(before, target.key, "cleared"))
            manifest = builder(config, target.profile, model=target.model.alias, force=force)
            results[target.key] = {"status": "rebuilt", "stale": entry["stale"], "labels": manifest.get("labels")}
        after = status(config, targets, graph=graph)
        return {"targets": results, "stale_before": before["stale"], "stale_after": after["stale"]}
    finally:
        if own_graph:
            graph.close()


def _count(report: dict[str, Any], key: str, field: str) -> int:
    return sum(counts[field] for counts in report["targets"][key]["labels"].values())


def _restore_indexes(graph: Graph, target: Target) -> None:
    """Recreate the target's indexes from stored properties; the vectors are already there.

    `ensure_indexes` drops a present index that cannot serve queries, so a
    FAILED one is rebuilt too. Without a dimensionality to build for the
    vector index cannot be recreated: fail loudly instead of loading the model
    - a full `pauk rag index` is the honest way out.
    """
    dimensions = target.dimensions
    if dimensions is None:
        for label in target.profile.labels():
            dimensions = graph.vector_dimensions(label, target.profile, target.model.alias)
            if dimensions is not None:
                break
    if dimensions is None:
        raise SystemExit(f"{target.key}: the manifest has no dimensions and no stored vector is left "
                         f"to measure them from; rebuild with `pauk rag index --profile "
                         f"{target.profile.name} --model {target.model.alias}`")
    for label in target.profile.labels():
        graph.ensure_indexes(label, target.profile, target.model.alias, dimensions, target.analyzer)
    graph.await_indexes()


def _fetch_readmes(config: Settings, target: Target, graph: Graph) -> None:
    from .readme import fetch

    rows = graph.read("MATCH (r:Repository) WHERE r.has_readme RETURN r.id AS id, r.url AS url")
    result = fetch(config, rows)
    logger.info("READMEs before %s: %s", target.key, result)
