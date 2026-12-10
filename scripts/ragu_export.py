"""Export the PAUK graph as RAGU `Entity`/`Relation` records.

The point of the baseline is to compare query layers on the same knowledge, not
to compare extraction, so nothing is extracted or summarised here: the nodes
and edges are PAUK's own. RAGU reads the JSONL through `ragu_build.py`.

What is exported, and why these fields:

  * `Publication` - title + abstract. The title comes first because retrieval
    queries a publication by its title, and an abstract-only text makes the
    exact title unmatchable;
  * `Repository` - name + `rag_text_full`, the same text the RAG index sees;
  * `Person`/`Department` - the names, including `name_raw`, so an answer in
    any spelling can be mapped back to an id;
  * relations - `AUTHORED`, `CONTRIBUTED_TO`, `IMPLEMENTS`, `BELONGS_TO`,
    `PRODUCED_BY`, `PART_OF` (departments only), `MENTIONS_LINK` (publication ->
    repository only). Relations to labels that are not exported are skipped.

Usage:
    uv run python scripts/ragu_export.py [--out DIR]
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from neo4j import GraphDatabase

from pauk.settings import settings

BATCH = 2000

NODE_QUERIES = {
    "Publication": (
        "MATCH (p:Publication) RETURN p.id AS id, p.title AS t, p.abstract AS a",
        lambda row: " ".join(filter(None, (_clip(row.get("t"), 400), _clip(row.get("a"), 2200)))),
        lambda row: _clip(row.get("t"), 300) or row["id"],
    ),
    "Person": (
        "MATCH (p:Person) RETURN p.id AS id, p.name_en AS en, p.name_ru AS ru",
        lambda row: " ".join(filter(None, (_clip(row.get("en"), 200), _clip(row.get("ru"), 200)))),
        lambda row: _clip(row.get("en"), 200) or _clip(row.get("ru"), 200) or row["id"],
    ),
    "Repository": (
        "MATCH (p:Repository) RETURN p.id AS id, p.name AS n, p.rag_text_full AS full",
        lambda row: " ".join(filter(None, (_clip(row.get("n"), 200), _clip(row.get("full"), 2300)))),
        lambda row: _clip(row.get("n"), 200) or row["id"],
    ),
    "Department": (
        "MATCH (p:Department) RETURN p.id AS id, p.name_en AS en, p.name_ru AS ru",
        lambda row: " ".join(filter(None, (_clip(row.get("en"), 200), _clip(row.get("ru"), 200)))),
        lambda row: _clip(row.get("en"), 200) or _clip(row.get("ru"), 200) or row["id"],
    ),
}

RELATIONS = (
    ("AUTHORED", "", "автор публикации"),
    ("CONTRIBUTED_TO", "", "контрибьютор репозитория"),
    ("IMPLEMENTS", "", "репозиторий реализует статью"),
    ("BELONGS_TO", "", "сотрудник подразделения"),
    ("PRODUCED_BY", "", "работа выполнена в подразделении"),
    ("PART_OF", "WHERE a:Department AND b:Department", "подразделение входит в подразделение"),
    ("MENTIONS_LINK", "WHERE a:Publication AND b:Repository", "публикация упоминает репозиторий"),
)


def _clip(text: str | None, limit: int) -> str:
    return " ".join((text or "").split())[:limit]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=settings.data_dir / "ragu_baseline" / "graph",
                        help="directory for entities.jsonl and relations.jsonl")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    driver = GraphDatabase.driver(
        settings.neo4j_uri, auth=(settings.neo4j_user, settings.neo4j_password)
    )
    nodes: dict[str, dict] = {}
    with driver.session() as session:
        for label, (query, build_text, build_name) in NODE_QUERIES.items():
            skip = 0
            while True:
                rows = session.run(f"{query} SKIP $skip LIMIT $limit", skip=skip, limit=BATCH).data()
                if not rows:
                    break
                for row in rows:
                    nodes[row["id"]] = {
                        "id": row["id"], "entity_type": label,
                        "text": build_text(row), "name": build_name(row),
                    }
                skip += len(rows)
            print(f"{label}: {sum(1 for node in nodes.values() if node['entity_type'] == label)}")

        relations = []
        for rel_type, where, description in RELATIONS:
            rows = session.run(f"MATCH (a)-[r:{rel_type}]->(b) {where} RETURN a.id AS s, b.id AS o").data()
            for row in rows:
                if row["s"] in nodes and row["o"] in nodes:
                    relations.append({
                        "subject_id": row["s"], "object_id": row["o"],
                        "subject_name": _clip(nodes[row["s"]]["name"], 120),
                        "object_name": _clip(nodes[row["o"]]["name"], 120),
                        "relation_type": rel_type, "description": description,
                        "source_chunk_id": [],
                    })
            print(f"{rel_type}: {len(rows)}")
    driver.close()

    entities = [{
        "id": node["id"], "entity_name": _clip(node["name"], 300),
        "entity_type": node["entity_type"], "description": node["text"],
        "source_chunk_id": [],
        "documents_id": [node["id"]] if node["entity_type"] in {"Publication", "Repository"} else [],
    } for node in nodes.values()]

    with (args.out / "entities.jsonl").open("w", encoding="utf-8") as handle:
        for entity in entities:
            handle.write(json.dumps(entity, ensure_ascii=False) + "\n")
    with (args.out / "relations.jsonl").open("w", encoding="utf-8") as handle:
        for relation in relations:
            handle.write(json.dumps(relation, ensure_ascii=False) + "\n")
    print(f"\nentities: {len(entities)}  relations: {len(relations)} -> {args.out}")


if __name__ == "__main__":
    main()
