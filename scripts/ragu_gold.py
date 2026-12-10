"""Build the graph-only question set, with gold taken from the graph.

The set exists to test the graph layer, so every question must pass three
mechanical checks before it is kept:

  1. the answer is invisible to text search - author and contributor names are
     absent from both the publication and the repository text, department
     names from everywhere (see `ragu_text_control.py`, which re-measures it);
  2. the answer is a list of ids from the graph, never a phrase from the
     question;
  3. the answer is at the intended distance. `A1`, `P` and `D` are one-hop
     controls; `H` is the three-hop case and is explicitly rejected when
     `PRODUCED_BY` would give the same department in one hop.

Families:

  A1  authors of a publication                 1 hop   gold: person ids
  P   who maintains the code for a publication 1 hop   gold: person ids
  D   the departments of its author            1 hop   gold: department ids
  H   the department of the code contributor   2-3 hops gold: department ids

Titles that name two different publications are skipped: "the authors of this
paper" would have two correct answers. Supplementary files and corrections are
skipped as records, not papers.

Usage:
    uv run python scripts/ragu_gold.py [--out DIR] [--per-family N]
"""

from __future__ import annotations

import argparse
import csv
import json
import re
from pathlib import Path

from neo4j import GraphDatabase

from pauk.settings import settings

_WORD = re.compile(r"[A-Za-zА-Яа-яЁё][A-Za-zА-Яа-яЁё\-]{3,}")
_RELEASE = re.compile(r"(Release v|: v\d|v\d+\.\d+\.\d+$)", re.IGNORECASE)
_JUNK_PREFIXES = ("Additional file", "Correction", "Erratum", "Retraction",
                  "Publisher Correction", "Author Correction", "Expression of Concern")


def _words(text: str | None) -> set[str]:
    return {word.lower() for word in _WORD.findall(text or "")}


def _junk(title: str | None) -> bool:
    return not title or title.strip().startswith(_JUNK_PREFIXES)


def _name_shapes(names: list[str]) -> set[frozenset[str]]:
    return {frozenset((name or "").lower().split()) for name in names}


def _a1(session, duplicates: set[str], limit: int) -> list[dict]:
    rows = session.run("""
    MATCH (pub:Publication)<-[:AUTHORED]-(person:Person)
    WHERE pub.title IS NOT NULL AND pub.rag_text_full IS NOT NULL
    WITH pub, collect(DISTINCT {id: person.id, name: coalesce(person.name_en, person.name_ru),
                                itmo: coalesce(person.is_itmo, false)}) AS authors,
         collect(person.name_en) AS names
    WHERE size(authors) >= 2 AND size(authors) <= 5
      AND any(a IN authors WHERE a.itmo)
    RETURN pub.id AS seed_pub, pub.title AS title, pub.year AS year,
           pub.rag_text_full AS text, authors, names
    ORDER BY pub.id
    """).data()
    out = []
    for row in rows:
        if _junk(row["title"]) or row["title"] in duplicates:
            continue
        text = (row["text"] or "").lower()
        if any(word in text for name in row["names"] for word in _words(name)):
            continue
        authors = {author["id"]: author for author in row["authors"] if author["id"]}
        if len(authors) < 2 or len(_name_shapes([a["name"] for a in authors.values()])) < len(authors):
            continue
        out.append({
            "family": "A1", "hops": 1,
            "question": f"Кто авторы работы «{row['title']}» ({row['year']})?",
            "gold": sorted(authors), "gold_names": [a["name"] for a in authors.values()],
            "seed_pub": row["seed_pub"],
        })
        if len(out) == limit:
            break
    return out


def _p(session, duplicates: set[str], limit: int) -> list[dict]:
    rows = session.run("""
    MATCH (repo:Repository)-[:IMPLEMENTS]->(pub:Publication)
    MATCH (person:Person)-[:CONTRIBUTED_TO]->(repo)
    WHERE coalesce(person.is_itmo, false) = true
      AND pub.title IS NOT NULL AND repo.rag_text_full IS NOT NULL
      AND pub.rag_text_full IS NOT NULL
    WITH repo, pub, collect(DISTINCT {id: person.id,
                                      name: coalesce(person.name_en, person.name_ru)}) AS people
    RETURN pub.id AS seed_pub, pub.title AS title, pub.year AS year,
           repo.id AS repo, repo.rag_text_full AS repo_text, pub.rag_text_full AS pub_text, people
    ORDER BY pub.id, repo.id
    """).data()
    out, seen = [], set()
    for row in rows:
        if _junk(row["title"]) or row["title"] in duplicates or row["repo"] in seen:
            continue
        text = ((row["repo_text"] or "") + " " + (row["pub_text"] or "")).lower()
        if any(word in text for person in row["people"] for word in _words(person["name"])):
            continue
        seen.add(row["repo"])
        out.append({
            "family": "P", "hops": 1,
            "question": f"Кто из ИТМО ведёт код к работе «{row['title']}» ({row['year']})?",
            "gold": sorted(person["id"] for person in row["people"]),
            "gold_names": [person["name"] for person in row["people"]],
            "seed_pub": row["seed_pub"], "repo": row["repo"],
        })
        if len(out) == limit:
            break
    return out


def _d(session, duplicates: set[str], limit: int) -> list[dict]:
    rows = session.run("""
    MATCH (seed:Publication)<-[:AUTHORED]-(person:Person)
    WHERE seed.title IS NOT NULL AND seed.rag_text_full IS NOT NULL
    WITH seed, collect(person) AS authors
    WHERE size(authors) = 1
    WITH seed, authors[0] AS person
    WHERE coalesce(person.is_itmo, false) = true
    MATCH (person)-[:BELONGS_TO]->(dept:Department)
    WITH seed, person, collect(DISTINCT dept) AS depts
    WHERE none(d IN depts WHERE (seed)-[:PRODUCED_BY]->(d))
    RETURN seed.id AS seed_pub, seed.title AS title, seed.year AS year,
           person.id AS person, coalesce(person.name_en, person.name_ru) AS name,
           seed.rag_text_full AS text,
           [d IN depts | {id: d.id, name: coalesce(d.name_en, d.name_ru)}] AS depts
    ORDER BY seed.id
    """).data()
    out, seen = [], set()
    for row in rows:
        if _junk(row["title"]) or row["title"] in duplicates or row["person"] in seen:
            continue
        text = (row["text"] or "").lower()
        if any(word in text for word in _words(row["name"])):
            continue
        if any((dept["name"] or "").lower() in text for dept in row["depts"] if dept["name"]):
            continue
        seen.add(row["person"])
        out.append({
            "family": "D", "hops": 1,
            "question": f"В каких подразделениях ИТМО числится автор статьи "
                        f"«{row['title']}» ({row['year']})?",
            "gold": sorted(dept["id"] for dept in row["depts"]),
            "gold_names": [dept["name"] for dept in row["depts"]],
            "seed_pub": row["seed_pub"], "author": row["person"],
        })
        if len(out) == limit:
            break
    return out


def _h(session, duplicates: set[str], limit: int) -> list[dict]:
    rows = session.run("""
    MATCH (pub:Publication)<-[:IMPLEMENTS]-(repo:Repository)
    MATCH (repo)<-[:CONTRIBUTED_TO]-(person:Person)
    WHERE coalesce(person.is_itmo, false) = true
      AND pub.title IS NOT NULL AND pub.rag_text_full IS NOT NULL
    MATCH (person)-[:BELONGS_TO]->(dept:Department)
    WITH pub, collect(DISTINCT person) AS people, collect(DISTINCT dept) AS depts,
         collect(DISTINCT repo) AS repos
    WHERE size(people) = 1
      AND none(d IN depts WHERE (pub)-[:PRODUCED_BY]->(d))
    RETURN pub.id AS seed_pub, pub.title AS title, pub.year AS year,
           pub.rag_text_full AS pub_text, [r IN repos | r.rag_text_full] AS repo_texts,
           people[0].id AS person, coalesce(people[0].name_en, people[0].name_ru) AS name,
           [d IN depts | {id: d.id, name: coalesce(d.name_en, d.name_ru)}] AS depts
    ORDER BY pub.id
    """).data()
    out, seen = [], set()
    for row in rows:
        title = row["title"] or ""
        if _junk(title) or title in duplicates or _RELEASE.search(title) or "Continuous build" in title:
            continue
        if row["person"] in seen:
            continue
        text = " ".join([row["pub_text"] or ""] + [t or "" for t in row["repo_texts"]]).lower()
        if any(word in text for word in _words(row["name"])):
            continue
        if any((dept["name"] or "").lower() in text for dept in row["depts"] if dept["name"]):
            continue
        seen.add(row["person"])
        out.append({
            "family": "H", "hops": 3,
            "question": f"В каком подразделении ИТМО числится контрибьютор кода "
                        f"к работе «{title}» ({row['year']})?",
            "gold": sorted(dept["id"] for dept in row["depts"]),
            "gold_names": [dept["name"] for dept in row["depts"]],
            "seed_pub": row["seed_pub"], "person": row["person"],
        })
        if len(out) == limit:
            break
    return out


def _write(path: Path, questions: list[dict]) -> None:
    path.write_text(json.dumps(questions, ensure_ascii=False, indent=1), encoding="utf-8")
    with path.with_suffix(".csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["family", "hops", "question", "gold"])
        writer.writeheader()
        for item in questions:
            writer.writerow({"family": item["family"], "hops": item["hops"],
                             "question": item["question"], "gold": ";".join(item["gold"])})
    print(f"{path.name}: {len(questions)}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=settings.data_dir / "ragu_baseline" / "questions")
    parser.add_argument("--per-family", type=int, default=4)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    driver = GraphDatabase.driver(
        settings.neo4j_uri, auth=(settings.neo4j_user, settings.neo4j_password)
    )
    with driver.session() as session:
        duplicates = {row["title"] for row in session.run("""
            MATCH (p:Publication) WHERE p.title IS NOT NULL
            WITH p.title AS title, count(*) AS n WHERE n > 1 RETURN title
        """).data()}
        one_hop = _a1(session, duplicates, args.per_family)
        one_hop += _p(session, duplicates, args.per_family)
        one_hop += _d(session, duplicates, args.per_family)
        three_hop = _h(session, duplicates, args.per_family)
    driver.close()

    _write(args.out / "questions_1hop.json", one_hop)
    _write(args.out / "questions_3hop.json", three_hop)


if __name__ == "__main__":
    main()
