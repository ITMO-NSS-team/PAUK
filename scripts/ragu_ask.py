"""Ask a GraphRAG system the graph questions and save its answers.

Two engines are measured, because they are the two ways the system can be used:
`LocalSearch` expands one hop from the entities it retrieved, and
`QueryPlanEngine` decomposes the question into sub-questions first. The answers
are saved as text together with the entities that were put in the prompt;
`ragu_score.py` maps that text back to ids.

Questions are a JSON list of {family, question, gold, seed_pub, ...}. The gold
is never shown to the system.

Usage:
    uv run python scripts/ragu_ask.py --questions questions.json --out answers.json
        --base-url ... --model deepseek-v4.1-flash --api-key ... [--engines local,plan]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path

from ragu_common import build_client, build_embedder, require_ragu

from pauk.settings import settings


async def _ask(questions: list[dict], store: Path, engines: list[str], top_k: int,
               args: argparse.Namespace) -> list[dict]:
    from ragu import KnowledgeGraph
    from ragu.common.global_parameters import Settings
    from ragu.models.llm import LLMOpenAI
    from ragu.search_engine.local_search import LocalParams, LocalSearchEngine
    from ragu.search_engine.query_plan import QueryPlanEngine

    Settings.storage_folder = str(store)
    Settings.language = "russian"
    Settings.cache_path = str(args.cache)

    llm_kwargs = {} if args.temperature is None else {"temperature": args.temperature}
    llm = LLMOpenAI(client=build_client(args.cache, args.base_url, args.api_key, args.session),
                    model_name=args.model, **llm_kwargs)
    embedder = build_embedder(args.embedding_model)
    graph = KnowledgeGraph(llm=llm, embedder=embedder)
    local = LocalSearchEngine(llm=llm, knowledge_graph=graph, embedder=embedder)
    available = {"local": local, "plan": QueryPlanEngine(local)}

    records: list[dict] = []
    for number, item in enumerate(questions, 1):
        for name in engines:
            started = time.time()
            try:
                result = await available[name].query(
                    item["question"], LocalParams(top_k=top_k, use_chunks=False, use_summary=False)
                )
                answer = result.response if isinstance(result.response, str) else str(result.response)
                inner = result.retrieval.result if result.retrieval is not None else None
                entity_ids = [entity.id for entity in getattr(inner, "entities", []) or []]
                documents = list(getattr(inner, "documents_id", []) or [])
            except Exception as exc:  # noqa: BLE001 - a failed run is data too
                answer, entity_ids, documents = f"FAILED: {type(exc).__name__}: {exc}", [], []
            records.append({
                "family": item["family"], "engine": name, "question": item["question"],
                "gold": item["gold"], "gold_names": item.get("gold_names", []),
                "answer": answer, "retrieved_entities": entity_ids[:50],
                "documents": documents[:50], "seconds": round(time.time() - started, 1),
            })
            print(f"[{number:2d} {item['family']} {name:5s}] {answer[:70].replace(chr(10), ' ')}",
                  flush=True)
    return records


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    base = settings.data_dir / "ragu_baseline"
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--store", type=Path, default=base / "store")
    parser.add_argument("--cache", type=Path, default=base / "llm_cache")
    parser.add_argument("--engines", default="local,plan")
    parser.add_argument("--top-k", type=int, default=20)
    parser.add_argument("--base-url", default="https://opencode.ai/inference/go/v1")
    parser.add_argument("--model", default="deepseek-v4.1-flash")
    parser.add_argument("--api-key", default="")
    parser.add_argument("--session", default="")
    parser.add_argument("--embedding-model", default="Qwen/Qwen3-Embedding-0.6B")
    parser.add_argument("--temperature", type=float, default=None,
                        help="sampling temperature; None keeps the model default")
    args = parser.parse_args()

    require_ragu()
    questions = json.loads(args.questions.read_text(encoding="utf-8"))
    engines = [name.strip() for name in args.engines.split(",") if name.strip()]
    started = time.time()
    records = asyncio.run(_ask(questions, args.store, engines, args.top_k, args))
    args.out.write_text(json.dumps(records, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n{len(records)} ответов за {time.time() - started:.0f}s -> {args.out}")


if __name__ == "__main__":
    main()
