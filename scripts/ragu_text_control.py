"""Text-only control: can full-text search put the gold in front of a reader?

A question is worth asking about a graph only if lexical search cannot answer
it. For `A1` and `P` the gold is a person and no indexed text names the authors
or the repository contributors; for `D` and `H` it is a department, whose name
appears nowhere either. This script measures that claim instead of asserting it:
it queries the publication full-text index with each seed title and counts how
many gold ids come back.

`A1`/`P`/`D`/`H` should all be zero. A non-zero row means the question is
answerable from text alone and does not test the graph.

Usage:
    uv run python scripts/ragu_text_control.py --questions questions_1hop.json
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from neo4j import GraphDatabase

from pauk.settings import settings

INDEX = "rag_text_full_publication"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--questions", type=Path, required=True)
    args = parser.parse_args()
    questions = json.loads(args.questions.read_text(encoding="utf-8"))

    driver = GraphDatabase.driver(
        settings.neo4j_uri, auth=(settings.neo4j_user, settings.neo4j_password)
    )
    total_at_5 = total_at_50 = total_gold = 0
    with driver.session() as session:
        for number, item in enumerate(questions, 1):
            seed = session.run(
                "MATCH (p:Publication {id: $id}) RETURN p.title AS title", id=item["seed_pub"]
            ).single()
            hits = [row["id"] for row in session.run(
                f"CALL db.index.fulltext.queryNodes('{INDEX}', $terms, {{limit: 50}}) "
                "YIELD node RETURN node.id AS id",
                terms=seed["title"],
            )]
            gold = set(item["gold"])
            at_5, at_50 = len(gold & set(hits[:5])), len(gold & set(hits))
            total_at_5 += at_5
            total_at_50 += at_50
            total_gold += len(gold)
            print(f"[{number:2d} {item['family']}] gold={len(gold):2d}  text@5 {at_5}  text@50 {at_50}")
    driver.close()
    print(f"\nзолотых всего: {total_gold} | @5 {total_at_5} | @50 {total_at_50}")


if __name__ == "__main__":
    main()
