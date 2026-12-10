"""Score free-text answers from a GraphRAG system against graph ids.

The comparison in `ragu_ask.py` produces answers as text, while the gold is a
list of ids. Matching text to ids is the only place where such a comparison can
silently go wrong, so it lives in one small, testable place:

  * candidates are the entities the system put in front of the model (the
    retrieved entities and their one-hop neighbours) - a reader can only name
    what it was shown;
  * nodes that share any name variant are merged into one cluster, because the
    graph holds duplicate person nodes that disagree on which name is `en` and
    which is `ru`;
  * Russian surnames are lemmatised (`Сергушичевым` -> `сергушичев`), otherwise
    a correct answer in an oblique case counts as a miss.

The clustering and mention matching are pure functions; Neo4j is used only to
load names and neighbourhoods.

Usage:
    uv run python scripts/ragu_score.py --results ragu_results.json --out scored.json
        [--uri bolt://localhost:7687] [--user neo4j] [--password ...]
"""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

try:  # pymorphy3 comes with the optional RAGU dependency group
    import pymorphy3
except ImportError:  # pragma: no cover - exercised only without the extra
    pymorphy3 = None

_WORD = re.compile(r"[^0-9a-zа-я]+")
_CYRILLIC = re.compile("[а-я]")
_MORPH = pymorphy3.MorphAnalyzer() if pymorphy3 is not None else None


def normalise(text: str | None) -> str:
    """Lowercase, ё -> е, punctuation -> spaces, collapse whitespace."""
    text = (text or "").lower().replace("ё", "е")
    return " ".join(_WORD.sub(" ", text).split())


def lemma(token: str) -> str:
    """Normal form of a Russian token; Latin tokens are returned as is."""
    if _MORPH is None or not _CYRILLIC.search(token):
        return token
    return _MORPH.parse(token)[0].normal_form


def f1(predicted: set[str], gold: set[str]) -> dict[str, float]:
    hit = len(predicted & gold)
    precision = hit / len(predicted) if predicted else 0.0
    recall = hit / len(gold) if gold else 0.0
    total = precision + recall
    return {
        "p": round(precision, 3),
        "r": round(recall, 3),
        "f1": round(2 * precision * recall / total if total else 0.0, 3),
    }


class Clusters:
    """Union-find over entity ids that share a name variant."""

    def __init__(self) -> None:
        self._parent: dict[str, str] = {}

    def find(self, item: str) -> str:
        self._parent.setdefault(item, item)
        while self._parent[item] != item:
            self._parent[item] = self._parent[self._parent[item]]
            item = self._parent[item]
        return item

    def union(self, left: str, right: str) -> None:
        self._parent[self.find(left)] = self.find(right)

    def add(self, item: str) -> None:
        self.find(item)


def build_candidates(nodes: Iterable[dict[str, Any]]) -> tuple[dict[str, list[str]], Clusters]:
    """Name variants -> ids, with ids that share a variant merged.

    `nodes` items carry `id`, `en`, `ru`, `raw`. A variant shorter than eight
    characters is ignored: it would match inside unrelated words.
    """
    clusters = Clusters()
    variants: dict[str, list[str]] = {}
    for node in nodes:
        clusters.add(node["id"])
        for field in ("en", "ru", "raw"):
            key = normalise(node.get(field))
            if len(key) >= 8:
                variants.setdefault(key, []).append(node["id"])
    for ids in variants.values():
        for other in ids[1:]:
            clusters.union(ids[0], other)
    return variants, clusters


def match_mentions(answer: str, variants: dict[str, list[str]]) -> set[str]:
    """Ids whose full name, or bare surname, appears in the answer."""
    haystack = " " + normalise(answer) + " "
    words = set(haystack.split())
    lemmas = {lemma(word) for word in words}
    found: set[str] = set()
    for key, ids in variants.items():
        tokens = [lemma(token) for token in key.split()]
        # All name tokens present, in any order: handles "I. S. Lobanov" ->
        # "Лобанов Игорь Сергеевич" and a patronymic the model added.
        if key in haystack or all(token in lemmas for token in tokens):
            found.update(ids)
            continue
        # A bare surname still names a person; a bare first name would match
        # every Dmitry in the context, so only the last token may stand alone.
        surname = tokens[-1]
        # Five letters is the shortest common Russian surname ("Сухов"); the
        # candidate set is small, so the false-positive risk is acceptable.
        if len(surname) >= 5 and surname in lemmas:
            found.update(ids)
    return found


def score_answer(answer: str, gold_ids: list[str], nodes: list[dict[str, Any]]) -> dict[str, Any]:
    """F1 of one answer, with candidates clustered and gold merged the same way."""
    variants, clusters = build_candidates(nodes)
    mentioned = match_mentions(answer, variants)
    predicted = {clusters.find(item) for item in mentioned}
    gold = {clusters.find(item) for item in gold_ids}
    return {"score": f1(predicted, gold), "predicted": sorted(predicted), "gold": sorted(gold)}


def _load_context(session, entity_ids: list[str], gold: list[str]) -> list[dict[str, Any]]:
    """Names of the retrieved entities, their neighbours, and the gold."""
    neighbours = session.run(
        "MATCH (a)-[]-(b) WHERE a.id IN $ids RETURN DISTINCT b.id AS id", ids=entity_ids
    ).data()
    context = set(entity_ids) | {row["id"] for row in neighbours} | set(gold)
    return session.run(
        """
        MATCH (n) WHERE n.id IN $ids AND (n:Person OR n:Department)
        RETURN n.id AS id, n.name_en AS en, n.name_ru AS ru, n.name_raw AS raw
        """,
        ids=sorted(context),
    ).data()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", required=True, help="answers written by ragu_ask.py")
    parser.add_argument("--out", required=True, help="scored output")
    parser.add_argument("--uri", default="bolt://localhost:7687")
    parser.add_argument("--user", default="neo4j")
    parser.add_argument("--password", default="")
    args = parser.parse_args()

    from neo4j import GraphDatabase  # imported late so the pure functions stay testable

    records = json.loads(Path(args.results).read_text(encoding="utf-8"))
    driver = GraphDatabase.driver(args.uri, auth=(args.user, args.password))
    scored = []
    with driver.session() as session:
        for record in records:
            nodes = _load_context(session, record["retrieved_entities"], record["gold"])
            result = score_answer(record["answer"], record["gold"], nodes)
            scored.append({**record, **result})
            print(
                f"[{record['family']} {record['engine']:5s}] "
                f"F1 {result['score']['f1']:.2f} {record['question'][:60]}"
            )
    driver.close()

    Path(args.out).write_text(json.dumps(scored, ensure_ascii=False, indent=1), encoding="utf-8")
    for engine in sorted({record["engine"] for record in scored}):
        for family in sorted({record["family"] for record in scored}):
            items = [r for r in scored if r["engine"] == engine and r["family"] == family]
            if items:
                mean = sum(item["score"]["f1"] for item in items) / len(items)
                print(f"{engine:5s} {family}: F1 {mean:.3f} ({len(items)} вопросов)")


if __name__ == "__main__":
    main()
