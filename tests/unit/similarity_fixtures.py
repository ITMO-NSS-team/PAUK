"""Build index fixtures independently of production serializers and validators."""

import io
import json
from hashlib import sha256
from pathlib import Path

import numpy as np


def write_index(path: Path, rows: list[dict], matrix: np.ndarray, *, corpus_sha256: str,
                snapshot_sha256: str, encoder: dict | None = None, cleaner_version: int | None = None):
    stream = io.BytesIO()
    np.save(stream, matrix, allow_pickle=False)
    payload = stream.getvalue()
    digest = sha256(payload).hexdigest()
    matrix_path = path / "matrices" / f"{digest}.npy"
    matrix_path.parent.mkdir(parents=True, exist_ok=True)
    matrix_path.write_bytes(payload)
    manifest = {"schema_version": 1, "corpus_sha256": corpus_sha256, "snapshot_sha256": snapshot_sha256,
                "matrix_sha256": digest, "matrix": f"matrices/{digest}.npy", "rows": rows,
                "encoder": {"dimensions": matrix.shape[1], "dtype": "float32", "normalization": "l2", **(encoder or {})}}
    if cleaner_version is not None:
        manifest["cleaner_version"] = cleaner_version
    (path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return matrix_path, manifest
