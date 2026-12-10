"""Shared pieces of the RAGU baseline: the embedding adapter and the LLM client.

`graph_ragu` is an optional dependency: these scripts fail with a clear message
instead of an ImportError traceback when it is not installed, and the rest of
PAUK never imports it.

The embedder is the model PAUK's own RAG profile uses, so retrieval on both
sides works over the same vectors. The LLM client is any OpenAI-compatible
endpoint; for the local gateway the session header is passed explicitly.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
from pathlib import Path

MISSING_RAGU = (
    "graph_ragu is not installed. Install the optional group:\n"
    "    uv pip install 'graph_ragu==0.1.0' 'sentence-transformers'\n"
    "and run the script from the environment that has it."
)


def require_ragu() -> None:
    """Stop early with an actionable message when the extra is absent."""
    if importlib.util.find_spec("ragu") is None:
        raise SystemExit(MISSING_RAGU)


def build_embedder(model_name: str = "Qwen/Qwen3-Embedding-0.6B", max_tokens: int = 512):
    """A `ragu.models.embedder.Embedder` over a local sentence-transformers model.

    `max_tokens` caps the model context: at its default the model pads every
    batch to the longest text, which exhausts an 8 GB card on real abstracts.
    """
    require_ragu()
    from ragu.models.embedder import Embedder
    from sentence_transformers import SentenceTransformer

    class LocalEmbedder(Embedder):
        def __init__(self) -> None:
            self._model = SentenceTransformer(model_name, local_files_only=True)
            self._model.max_seq_length = max_tokens
            self._dim = self._model.get_sentence_embedding_dimension()

        @property
        def dim(self) -> int:
            return self._dim

        async def embed_text(self, text: str, **kwargs) -> list[float]:
            return await asyncio.to_thread(
                lambda: self._model.encode(text, normalize_embeddings=True).tolist()
            )

        async def batch_embed_text(self, texts: list[str], desc: str | None = None, **kwargs):
            return await asyncio.to_thread(
                lambda: self._model.encode(
                    texts, normalize_embeddings=True, batch_size=8, show_progress_bar=False
                ).tolist()
            )

    return LocalEmbedder()


def build_client(cache_dir: Path, base_url: str, api_key: str, session: str = ""):
    """`CachedAsyncOpenAI` with disk caching, so a re-run costs no tokens."""
    require_ragu()
    from openai import AsyncOpenAI
    from ragu.models.openai import CachedAsyncOpenAI

    headers = {"x-opencode-session": session} if session else {}
    raw = AsyncOpenAI(base_url=base_url, api_key=api_key, default_headers=headers)
    cache_dir.mkdir(parents=True, exist_ok=True)
    return CachedAsyncOpenAI(client=raw, cache=str(cache_dir), rate_max_simultaneous=1,
                             retry_times_sec=(3, 6, 12))


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)
