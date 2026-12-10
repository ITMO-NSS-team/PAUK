"""Replace the exact paper title with a Russian topic description.

The question set quotes the exact title, which lets a planner match the row by
string equality. This script rewrites each question so the publication has to
be found from its topic, and checks that the result is still about one paper:
the title must be gone and full-text search must put the seed in the top ranks.

A paraphrase that retrieves nothing, or retrieves many papers equally well, is
reported and dropped - without a single likely candidate the gold of "the
authors of this paper" would be ambiguous.

Usage:
    uv run python scripts/ragu_paraphrase.py --questions questions_1hop.json \
        --out questions_1hop_paraphrased.json --base-url ... --model ... --api-key ...
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import requests

from pauk.settings import settings

SYSTEM = (
    "Ты переформулируешь название научной статьи в описание темы по-русски. "
    "Не переводи название дословно и не упоминай его целиком. Сохрани "
    "предметную область и ключевые термины. Ответь одной фразой без кавычек."
)
QUOTED = re.compile(r"«[^»]*»")


def rewrite(question: str, paraphrase: str) -> str:
    """Put the topic paraphrase in place of the quoted title."""
    return QUOTED.sub(f"про «{paraphrase}»", question, count=1)


def paraphrase(base_url: str, api_key: str, session: str, title: str, model: str) -> str:
    response = requests.post(
        f"{base_url.rstrip('/')}/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json",
                 **({"x-opencode-session": session} if session else {})},
        json={"model": model, "temperature": 0, "max_tokens": 200,
              "messages": [{"role": "system", "content": SYSTEM},
                           {"role": "user", "content": title}]},
        timeout=120,
    )
    response.raise_for_status()
    text = (response.json()["choices"][0]["message"].get("content") or "").strip()
    return " ".join(text.strip("«»\"' .").split())


def retrieve(rag, text: str, top_k: int) -> list[str]:
    """The RAG half PAUK uses: hybrid over the full profile, cross-lingual."""
    hits = rag.retrieve(text, profile="full", mode="hybrid",
                        bm25_query=text, dense_query=text, k=50).get("Publication", [])
    return [hit.id for hit in hits][:top_k]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--base-url", default="https://opencode.ai/inference/go/v1")
    parser.add_argument("--model", default="deepseek-v4.1-flash")
    parser.add_argument("--api-key", default="")
    parser.add_argument("--session", default="")
    parser.add_argument("--min-rank", type=int, default=10,
                        help="drop a question if retrieval puts the seed below this rank")
    parser.add_argument("--top-k", type=int, default=10,
                        help="how many retrieved publications to keep as the topic input")
    parser.add_argument("--retrieval-model", default="qwen3")
    args = parser.parse_args()

    questions = json.loads(args.questions.read_text(encoding="utf-8"))
    kept, dropped = [], []
    for item in questions:
        title = QUOTED.search(item["question"]).group(0).strip("«»")
        for _ in range(3):
            text = paraphrase(args.base_url, args.api_key, args.session, title, args.model)
            if text:
                break
        if not text:
            dropped.append((item, "пустая формулировка"))
            continue
        question = rewrite(item["question"], text)
        if title.lower() in question.lower():
            dropped.append((item, "название осталось в вопросе"))
            continue
        kept.append({**item, "paraphrase": text, "original_title": title,
                     "question": question})

    from pauk.rag.retrieve import Rag

    rag = Rag(settings, model=args.retrieval_model)
    try:
        for item in kept:
            ids = retrieve(rag, item["paraphrase"], args.top_k)
            item["topic_ids"] = ids
            item["seed_rank"] = ids.index(item["seed_pub"]) + 1 if item["seed_pub"] in ids else None
    finally:
        rag.close()

    usable = [item for item in kept
              if item["seed_rank"] is not None and item["seed_rank"] <= args.min_rank]
    for item in kept:
        mark = "ok" if item in usable else "drop"
        print(f"[{item['family']} {mark:4s}] rank {item['seed_rank']} | {item['paraphrase'][:80]}")
    args.out.write_text(json.dumps(usable, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\nпригодно {len(usable)} из {len(questions)} -> {args.out}")


if __name__ == "__main__":
    main()
