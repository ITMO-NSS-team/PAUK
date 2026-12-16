"""Load the exported graph into a RAGU store.

A one-off build: the store is written once and reused by `ragu_ask.py`. Two
details are worth knowing before changing anything here.

  * RAGU's storage backends rewrite their whole file after every batch - a
    growing GML and a vector store of hundreds of megabytes. On the full PAUK
    graph that turns a twenty minute load into more than an hour, so the
    per-batch flush is disabled and the store is written once at the end.
    A crash mid-load therefore leaves nothing behind; `--force` rebuilds.
  * The embedding model's context is capped. At its default length the model
    pads each batch to the longest text, and real abstracts exhaust an 8 GB
    card.

Usage:
    uv run python scripts/ragu_build.py [--source DIR] [--store DIR] [--force]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path

from ragu_common import build_embedder, require_ragu

from pauk.settings import settings

ENTITY_BATCH = 2000
RELATION_BATCH = 20000


def _read_jsonl(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle]


async def _load(source: Path, store: Path, embedding_model: str, max_tokens: int) -> None:
    from ragu import KnowledgeGraph
    from ragu.common.global_parameters import Settings
    from ragu.graph.graph_builder_pipeline import BuilderArguments
    from ragu.graph.types import Entity, Relation
    from ragu.storage.graph_storage_adapters.networkx_adapter import NetworkXStorage
    from ragu.storage.vdb_storage_adapters.nano_vdb import NanoVectorDBStorage

    Settings.storage_folder = str(store)
    Settings.language = "russian"

    original_graph_flush = NetworkXStorage.index_done_callback
    original_vectors_flush = NanoVectorDBStorage.index_done_callback

    async def _skip(_: object) -> None:
        return None

    NetworkXStorage.index_done_callback = _skip
    NanoVectorDBStorage.index_done_callback = _skip

    graph = KnowledgeGraph(
        llm=None,
        embedder=build_embedder(embedding_model, max_tokens),
        # The graph arrives already extracted: summarization would rewrite our
        # descriptions with the model's wording, and without a client it cannot
        # even be constructed.
        builder_settings=BuilderArguments(use_llm_summarization=False, make_community_summary=False),
    )
    started = time.time()

    entities = [Entity(**item) for item in _read_jsonl(source / "entities.jsonl")]
    for start in range(0, len(entities), ENTITY_BATCH):
        await graph.upsert_entities(entities[start:start + ENTITY_BATCH])
        print(f"entities {min(start + ENTITY_BATCH, len(entities))}/{len(entities)} "
              f"({time.time() - started:.0f}s)", flush=True)

    seen: set[tuple[str, str, str]] = set()
    relations = []
    for item in _read_jsonl(source / "relations.jsonl"):
        key = (item["subject_id"], item["object_id"], item["relation_type"])
        if key not in seen:
            seen.add(key)
            relations.append(Relation(**item))
    for start in range(0, len(relations), RELATION_BATCH):
        await graph.upsert_relations(relations[start:start + RELATION_BATCH])
        print(f"relations {min(start + RELATION_BATCH, len(relations))}/{len(relations)} "
              f"({time.time() - started:.0f}s)", flush=True)

    await original_graph_flush(graph.index.graph_backend)
    await original_vectors_flush(graph.index.nodes_vector_db)
    await original_vectors_flush(graph.index.edges_vector_db)
    print(f"store written in {time.time() - started:.0f}s -> {store}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    base = settings.data_dir / "ragu_baseline"
    parser.add_argument("--source", type=Path, default=base / "graph")
    parser.add_argument("--store", type=Path, default=base / "store")
    parser.add_argument("--embedding-model", default="Qwen/Qwen3-Embedding-0.6B")
    parser.add_argument("--max-tokens", type=int, default=512)
    parser.add_argument("--force", action="store_true", help="rebuild an existing store")
    args = parser.parse_args()

    require_ragu()
    if (args.store / "knowledge_graph.gml").exists() and not args.force:
        raise SystemExit(f"{args.store} already holds a store; pass --force to rebuild")
    args.store.mkdir(parents=True, exist_ok=True)
    if args.force:
        for path in args.store.glob("*"):
            path.unlink()

    asyncio.run(_load(args.source, args.store, args.embedding_model, args.max_tokens))


if __name__ == "__main__":
    main()
