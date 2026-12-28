"""Build an immutable dense index over the prepared text of a single corpus."""

import io
import json
import re
from dataclasses import asdict, dataclass
from hashlib import sha256
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version
from pathlib import Path

import numpy as np

from pauk.rag import models
from pauk.storage.atomic import atomic_write_bytes

from .paths import manifest_root

MODEL = models.get("qwen3").name
REVISION = "97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3"
DIMENSIONS = 1024
DEFAULT_MAX_TOKENS = 512


def encoder_settings(max_tokens: int = DEFAULT_MAX_TOKENS) -> dict:
    """Identify the document vectors compatible with the calibrated cosine threshold."""
    return {"model": MODEL, "revision": REVISION, "dimensions": DIMENSIONS, "max_tokens": max_tokens,
            "text_variant": "metadata-cleaned", "document_prefix": ""}


def _json(data: object) -> bytes:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


@dataclass(frozen=True)
class Document:
    id: str
    text_sha256: str


def _read_corpus(path: Path) -> tuple[dict, dict[str, dict]]:
    """Take the digest, prepared texts and metadata from one manifest read."""
    payload = path.read_bytes()
    corpus = json.loads(payload)
    if not isinstance(corpus, dict) or corpus.get("schema_version") != 1:
        raise ValueError("unsupported corpus schema")
    snapshot = corpus.get("snapshot_sha256")
    cleaner = corpus.get("cleaner_version")
    if not isinstance(snapshot, str) or not re.fullmatch("[0-9a-f]{64}", snapshot) or type(cleaner) is not int:
        raise ValueError("invalid corpus provenance")
    rows = corpus.get("repositories")
    if not isinstance(rows, list):
        raise ValueError("corpus requires a repositories array")
    provenance = {"corpus_sha256": sha256(payload).hexdigest(), "snapshot_sha256": snapshot, "cleaner_version": cleaner}
    by_id = {}
    for row in rows:
        rid = row.get("id") if isinstance(row, dict) else None
        if not isinstance(rid, str) or not rid.strip() or rid in by_id:
            raise ValueError(f"invalid or duplicate repository ID: {rid!r}")
        by_id[rid] = row
        text = row.get("text")
        if not isinstance(text, str):
            raise ValueError(f"missing prepared text for {rid}")
        if not text.strip():
            if not row.get("skip_reason") or row.get("text_sha256") is not None:
                raise ValueError(f"inconsistent skipped document: {rid}")
            continue
        digest = sha256(text.encode()).hexdigest()
        if digest != row.get("text_sha256") or row.get("skip_reason") is not None:
            raise ValueError(f"inconsistent text or digest for {rid}")
    return provenance, by_id


def _load_encoder(max_tokens: int):
    try:
        import torch
        from sentence_transformers import SentenceTransformer
    except ImportError as exc:
        raise RuntimeError("install the embedding dependencies with 'uv sync --extra rag'") from exc
    # The map threshold was measured in float32. Qwen defaults to bfloat16.
    kwargs = {"revision": REVISION, "trust_remote_code": False, "model_kwargs": {"dtype": torch.float32}}
    try:
        model = SentenceTransformer(MODEL, local_files_only=True, **kwargs)
    except OSError:
        model = SentenceTransformer(MODEL, **kwargs)
    model.max_seq_length = max_tokens
    return model


def _normalise(batch: np.ndarray, size: int) -> np.ndarray:
    batch = np.asarray(batch)
    if batch.shape != (size, DIMENSIONS) or not np.issubdtype(batch.dtype, np.floating):
        raise ValueError(f"encoder returned {batch.shape} {batch.dtype}, expected {size} x {DIMENSIONS} floats")
    norms = np.linalg.norm(batch.astype(np.float64), axis=1, keepdims=True)
    if not np.isfinite(norms).all() or np.any(norms == 0):
        raise ValueError("encoder returned a zero or non-finite vector")
    return (batch / norms).astype("<f4")


def _cached_vector(path: Path) -> np.ndarray | None:
    """Verify the digest as well as the shape before reusing a batch checkpoint."""
    try:
        entry = path.read_bytes()
    except FileNotFoundError:
        return None
    digest, body = entry[:32], entry[32:]
    if len(body) != 4 * DIMENSIONS or sha256(body).digest() != digest:
        return None
    vector = np.frombuffer(body, dtype="<f4")
    return vector if np.isfinite(vector).all() and np.isclose(np.linalg.norm(vector), 1.0) else None


def _vectors(texts: dict[str, str], directory: Path, batch_size: int, max_tokens: int) -> tuple[dict, int]:
    vectors = {}
    missing = []
    for digest in texts:
        vector = _cached_vector(directory / digest)
        if vector is None:
            missing.append(digest)
        else:
            vectors[digest] = vector
    if missing:
        model = _load_encoder(max_tokens)
        for i in range(0, len(missing), batch_size):
            keys = missing[i:i + batch_size]
            raw = model.encode([texts[k] for k in keys], batch_size=batch_size, prompt="",
                               convert_to_numpy=True, show_progress_bar=False)
            for key, vector in zip(keys, _normalise(raw, len(keys)), strict=True):
                body = vector.tobytes()
                atomic_write_bytes(directory / key, sha256(body).digest() + body)
                vectors[key] = vector
    return vectors, len(missing)


def _metadata_texts(rows: dict[str, dict]) -> tuple[list[Document], dict[str, str]]:
    """Add name and topics to verified cleaned fragments, without duplicating description."""
    transformed, texts = [], {}
    for rid, row in sorted(rows.items()):
        if row.get("text_sha256") is None:
            continue
        name, topics = row.get("name"), row.get("topics")
        if name is not None and not isinstance(name, str):
            raise ValueError(f"invalid repository name for {rid}")
        if topics is not None and (not isinstance(topics, list) or not all(isinstance(t, str) for t in topics)):
            raise ValueError(f"invalid repository topics for {rid}")
        fragments = row.get("fragments")
        if not isinstance(fragments, list) or not fragments or any(
            not isinstance(part, dict) or part.get("source") not in {"description", "readme"}
            or not isinstance(part.get("text"), str) or not part["text"].strip() for part in fragments
        ):
            raise ValueError(f"missing or invalid cleaned fragments for {rid}")
        if "\n".join(part["text"] for part in fragments) != row["text"]:
            raise ValueError(f"cleaned fragments differ from prepared text for {rid}")
        description = [part["text"] for part in fragments if part["source"] == "description"]
        readme = [part["text"] for part in fragments if part["source"] == "readme"]
        if fragments != [part for part in fragments if part["source"] == "description"] + [
            part for part in fragments if part["source"] == "readme"
        ]:
            raise ValueError(f"description must precede README fragments for {rid}")
        parts = [(name or "").strip(), *description,
                 " ".join(topic.strip() for topic in topics or [] if topic.strip()), *readme]
        text = "\n".join(part for part in parts if part)
        digest = sha256(text.encode()).hexdigest()
        transformed.append(Document(rid, digest))
        texts[digest] = text
    return transformed, texts


def build_index(corpus: Path, out: Path, *, batch_size: int = 8, max_tokens: int = DEFAULT_MAX_TOKENS) -> dict:
    """Commit a manifest only after all rows are available, in canonical repository ID order."""
    if type(batch_size) is not int or batch_size < 1 or type(max_tokens) is not int or not 3 <= max_tokens <= 8192:
        raise ValueError("batch-size must be positive and max-tokens must be in [3, 8192]")
    source = corpus / "manifest.json" if corpus.is_dir() else corpus
    corpus_root, output_root = manifest_root(source), out.resolve()
    if output_root.is_relative_to(corpus_root) or corpus_root.is_relative_to(output_root):
        raise ValueError("index output must be separate from the corpus")
    provenance, rows = _read_corpus(source)
    documents, texts = _metadata_texts(rows)
    skipped = len(rows) - len(documents)
    try:
        runtime = {name: package_version(name) for name in ("sentence-transformers", "transformers", "torch")}
    except PackageNotFoundError:
        runtime = {"sentence-transformers": "uninstalled", "transformers": "uninstalled", "torch": "uninstalled"}
    encoder = {**encoder_settings(max_tokens), "runtime": runtime, "dtype": "float32", "normalization": "l2"}
    cache_key = sha256(_json({"encoder": encoder, "cleaner_version": provenance["cleaner_version"]})).hexdigest()
    vectors, encoded = _vectors(texts, out / "cache" / cache_key, batch_size, max_tokens)
    matrix = np.empty((len(documents), DIMENSIONS), dtype="<f4")
    for i, doc in enumerate(documents):
        matrix[i] = vectors[doc.text_sha256]
    stream = io.BytesIO()
    np.save(stream, matrix, allow_pickle=False)
    data = stream.getvalue()
    digest = sha256(data).hexdigest()
    matrix_path = f"matrices/{digest}.npy"
    atomic_write_bytes(out / matrix_path, data)
    manifest = {"schema_version": 1, **provenance, "encoder": encoder, "matrix": matrix_path,
                "matrix_sha256": digest, "rows": [asdict(doc) for doc in documents], "skipped": skipped}
    payload = _json(manifest)
    version = sha256(payload).hexdigest()
    atomic_write_bytes(out / "versions" / f"{version}.json", payload)
    atomic_write_bytes(out / "manifest.json", payload)
    return {"version": version, "rows": len(documents), "skipped": skipped, "encoded_texts": encoded,
            "cached_texts": len(texts) - encoded}
