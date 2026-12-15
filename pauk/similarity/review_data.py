"""Shared map settings, verified corpus inputs and blinded review records."""

import csv
import io
import re
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

import numpy as np

from .index import _json, _metadata_texts, _read_corpus, encoder_settings
from .neighbors import _load_index
from .paths import manifest_root

MAP_METHOD = "qwen3-metadata-v2"
MAP_NEIGHBORS = {"top_k": 3, "min_score": 0.639392, "mutual": False}
MIN_CLEANER_VERSION = 2
SIMILARITY_LAYOUT = True


def map_profile() -> dict:
    """Record the same settings in the map and its blinded review."""
    return {"name": MAP_METHOD, **encoder_settings(), **MAP_NEIGHBORS,
            "minimum_cleaner_version": MIN_CLEANER_VERSION, "similarity_layout": SIMILARITY_LAYOUT}


def baseline_pairs(edges: list[dict], graph_ids: set[str]) -> set[tuple[str, str]]:
    """Exclude explicitly semantic-only links, retaining mixed and legacy edges."""
    linked = set()
    if not isinstance(edges, list):
        raise ValueError("graph contains invalid repository edges")
    for edge in edges:
        if not isinstance(edge, dict) or any(not isinstance(edge.get(key), str) for key in ("s", "t")):
            raise ValueError("graph contains invalid repository edges")
        a, b = sorted((edge["s"], edge["t"]))
        if a not in graph_ids or b not in graph_ids or a == b:
            raise ValueError("graph contains invalid repository edges")
        via = edge.get("via")
        if via is not None and (not isinstance(via, list) or not all(isinstance(v, str) and v for v in via)):
            raise ValueError("graph contains invalid repository edge reasons")
        if via and set(via) == {"semantic"}:
            continue
        linked.add((a, b))
    return linked


def csv_text(value: str) -> str:
    """Keep repository-controlled strings from becoming spreadsheet formulas."""
    value = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "\ufffd", value)
    return "'" + value if value.lstrip().startswith(("=", "+", "-", "@", "\t", "\r")) else value


@dataclass
class ReviewCorpus:
    source: Path
    provenance: dict
    rows: dict[str, dict]
    texts: dict[str, str]

    @property
    def root(self) -> Path:
        return manifest_root(self.source)

    @classmethod
    def load(cls, path: Path) -> "ReviewCorpus":
        source = path / "manifest.json" if path.is_dir() else path
        provenance, rows = _read_corpus(source)
        if provenance["cleaner_version"] < MIN_CLEANER_VERSION:
            raise ValueError(f"selected profile requires cleaner version {MIN_CLEANER_VERSION} or later")
        for rid, row in rows.items():
            if any(row.get(key) is not None and not isinstance(row[key], str)
                   for key in ("url", "name", "description", "language")):
                raise ValueError(f"invalid review metadata for {rid}")
            readme = row.get("readme")
            if readme is not None and (not isinstance(readme, dict) or any(
                    readme.get(key) is not None and not isinstance(readme[key], str) for key in ("path", "sha", "blob"))):
                raise ValueError(f"invalid review README metadata for {rid}")
        return cls(source, provenance, rows, {rid: row["text"] for rid, row in rows.items() if row.get("text_sha256")})

    def verified_index(self, path: Path) -> tuple[dict, np.ndarray, str, Path]:
        """Check every vector row against reconstructed variant text, never just matching IDs."""
        manifest, matrix, digest, root = _load_index(path)
        for field, value in encoder_settings().items():
            if manifest["encoder"].get(field) != value:
                raise ValueError(f"index {field} does not match {MAP_METHOD}; rebuild the index from the corpus")
        if any(manifest[key] != self.provenance[key] for key in ("snapshot_sha256", "corpus_sha256")):
            raise ValueError("comparison corpus and index do not match")
        if manifest.get("cleaner_version", self.provenance["cleaner_version"]) != self.provenance["cleaner_version"]:
            raise ValueError("comparison cleaner versions do not match")
        if sha256(self.source.read_bytes()).hexdigest() != self.provenance["corpus_sha256"]:
            raise ValueError("corpus changed while preparing comparison")
        documents, _ = _metadata_texts(self.rows)
        expected = {doc.id: doc.text_sha256 for doc in documents}
        if {row["id"]: row["text_sha256"] for row in manifest["rows"]} != expected:
            raise ValueError("comparison index rows do not match prepared variant texts")
        return manifest, matrix, digest, root

    def raw_readmes(self, ids: list[str]) -> dict[str, str]:
        cache = {}
        result = {}
        for rid in ids:
            blob = (self.rows[rid].get("readme") or {}).get("blob")
            if blob is None or blob == "":
                result[rid] = ""
                continue
            if not isinstance(blob, str) or not re.fullmatch(r"blobs/[0-9a-f]{64}", blob):
                raise ValueError(f"invalid README blob for {rid}")
            if blob not in cache:
                body = (self.root / blob).read_bytes()
                if sha256(body).hexdigest() != blob.removeprefix("blobs/"):
                    raise ValueError(f"README blob digest mismatch for {rid}")
                cache[blob] = body.decode("utf-8", errors="replace")
            result[rid] = cache[blob]
        return result


def review_graph(data: object, expected_ids: set[str], snapshot_sha256: str) -> set[tuple[str, str]]:
    """Validate repository graph shape before interpreting its baseline reasons."""
    if not isinstance(data, dict) or not isinstance(data.get("repos"), list):
        raise ValueError("invalid review graph")
    if data.get("snapshot_sha256") != snapshot_sha256:
        raise ValueError("graph snapshot hash is missing or differs from the corpus; "
                         "run 'pauk gui build' with the same snapshot")
    if any(not isinstance(row, dict) or not isinstance(row.get("key"), str) for row in data["repos"]):
        raise ValueError("invalid review graph repository IDs")
    ids = [row["key"] for row in data["repos"]]
    if len(set(ids)) != len(ids) or set(ids) != expected_ids:
        raise ValueError("graph repository IDs differ from the corpus")
    return baseline_pairs(data.get("repo_edges"), set(ids))


def review_csv(pairs: list[tuple[str, str]], rows: dict[str, dict], texts: dict[str, str],
               raw_readmes: dict[str, str]) -> bytes:
    """Write only human evidence and blank judgments; selection and rankings stay private."""
    stream = io.StringIO(newline="")
    fields = ["pair_id"]
    for side in ("a", "b"):
        fields.extend(f"{key}_{side}" for key in ("repository", "url", "description", "text", "text_truncated",
                                                "readme_path", "readme_sha", "readme", "readme_truncated"))
    fields.extend(("judgment", "shared_function", "duplicate_or_fork", "comment"))
    writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    for a, b in pairs:
        record = {"pair_id": sha256(_json([a, b])).hexdigest()}
        for side, rid in (("a", a), ("b", b)):
            row = rows[rid]
            readme = row.get("readme") or {}
            full, raw = texts[rid], raw_readmes.get(rid, "")
            record.update({f"repository_{side}": csv_text(rid), f"url_{side}": csv_text(row.get("url") or ""),
                           f"description_{side}": csv_text(row.get("description") or ""),
                           f"text_{side}": csv_text(full[:32000]), f"text_truncated_{side}": len(full) > 32000,
                           f"readme_path_{side}": csv_text(readme.get("path") or ""),
                           f"readme_sha_{side}": csv_text(readme.get("sha") or ""),
                           f"readme_{side}": csv_text(raw[:32000]), f"readme_truncated_{side}": len(raw) > 32000})
        writer.writerow(record)
    return ("\ufeff" + stream.getvalue()).encode("utf-8")
