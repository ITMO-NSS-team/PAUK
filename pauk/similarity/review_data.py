"""Verified corpus inputs and method-blind review records shared by evaluation commands."""

import csv
import io
import json
import re
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

import numpy as np

from .index import _corpus_root, _json, _metadata_texts, _read_corpus
from .neighbors import _load_index
from .profile import SELECTED_PROFILE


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
        return _corpus_root(self.source)

    @classmethod
    def load(cls, path: Path) -> "ReviewCorpus":
        source = path / "manifest.json" if path.is_dir() else path
        provenance, documents, texts, _ = _read_corpus(source)
        rows = {row["id"]: row for row in json.loads(source.read_bytes())["repositories"]}
        for rid, row in rows.items():
            if any(row.get(key) is not None and not isinstance(row[key], str)
                   for key in ("url", "name", "description", "language")):
                raise ValueError(f"invalid review metadata for {rid}")
            readme = row.get("readme")
            if readme is not None and (not isinstance(readme, dict) or any(
                    readme.get(key) is not None and not isinstance(readme[key], str) for key in ("path", "sha", "blob"))):
                raise ValueError(f"invalid review README metadata for {rid}")
        return cls(source, provenance, rows, {doc.id: texts[doc.text_sha256] for doc in documents})

    def verified_index(self, path: Path) -> tuple[dict, np.ndarray, str, Path]:
        """Check every vector row against reconstructed variant text, never just matching IDs."""
        if self.provenance["cleaner_version"] < SELECTED_PROFILE.minimum_cleaner_version:
            raise ValueError("selected profile requires cleaner version 2 or later")
        manifest, matrix, digest, root = _load_index(path)
        expected = SELECTED_PROFILE.as_dict()
        for field in ("model", "revision", "dimensions", "max_tokens", "text_variant"):
            if manifest["encoder"].get(field) != expected[field]:
                raise ValueError(f"index {field} does not match selected profile {SELECTED_PROFILE.name}")
        if any(manifest[key] != self.provenance[key] for key in ("snapshot_sha256", "corpus_sha256")):
            raise ValueError("comparison corpus and index do not match")
        if manifest.get("cleaner_version", self.provenance["cleaner_version"]) != self.provenance["cleaner_version"]:
            raise ValueError("comparison cleaner versions do not match")
        provenance, documents, _, _ = _read_corpus(self.source)
        if provenance != self.provenance:
            raise ValueError("corpus changed while preparing comparison")
        documents, _ = _metadata_texts(self.source, documents)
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


def review_graph(data: object, expected_ids: set[str]) -> set[tuple[str, str]]:
    """Validate repository graph shape before interpreting its baseline reasons."""
    if not isinstance(data, dict) or not isinstance(data.get("repos"), list):
        raise ValueError("invalid review graph")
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
