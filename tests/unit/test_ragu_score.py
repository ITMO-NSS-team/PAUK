"""Tests for the answer scorer of the RAGU baseline.

The scorer is the only place where a comparison on free-text answers can go
wrong silently, so it is tested on constructed names: duplicate person nodes,
Russian oblique cases, and a wrong person the model pulled from the context.
"""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location("ragu_score", ROOT / "scripts" / "ragu_score.py")
ragu_score = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(ragu_score)


def person(node_id: str, en: str | None = None, ru: str | None = None, raw: str | None = None) -> dict:
    return {"id": node_id, "en": en, "ru": ru, "raw": raw}


class NormaliseTest(unittest.TestCase):
    def test_punctuation_case_and_yo(self) -> None:
        self.assertEqual(ragu_score.normalise("  Ёлка, А.Б.  Иванов! "), "елка а б иванов")

    def test_none_is_empty(self) -> None:
        self.assertEqual(ragu_score.normalise(None), "")


class F1Test(unittest.TestCase):
    def test_perfect(self) -> None:
        self.assertEqual(ragu_score.f1({"a", "b"}, {"a", "b"})["f1"], 1.0)

    def test_empty_prediction(self) -> None:
        self.assertEqual(ragu_score.f1(set(), {"a"})["f1"], 0.0)

    def test_half_precision(self) -> None:
        score = ragu_score.f1({"a", "x"}, {"a"})
        self.assertAlmostEqual(score["p"], 0.5)
        self.assertAlmostEqual(score["r"], 1.0)
        self.assertAlmostEqual(score["f1"], 0.667, places=3)


class CandidatesTest(unittest.TestCase):
    def test_duplicate_nodes_are_one_cluster(self) -> None:
        nodes = [
            person("p1", en="I. S. Lobanov", ru="Лобанов Игорь Сергеевич"),
            person("p2", en="Igor Lobanov", ru="Лобанов Игорь Сергеевич"),
            person("p3", en="Dmitry Chirkov", ru="Дмитрий Чирков"),
        ]
        _, clusters = ragu_score.build_candidates(nodes)
        self.assertEqual(clusters.find("p1"), clusters.find("p2"))
        self.assertNotEqual(clusters.find("p1"), clusters.find("p3"))

    def test_short_variant_is_ignored(self) -> None:
        variants, _ = ragu_score.build_candidates([person("p1", en="Li")])
        self.assertEqual(variants, {})


class MentionTest(unittest.TestCase):
    def test_full_name_in_other_word_order(self) -> None:
        nodes = [person("p1", en="I. S. Lobanov", ru="Лобанов Игорь Сергеевич")]
        variants, _ = ragu_score.build_candidates(nodes)
        found = ragu_score.match_mentions("Автор — Лобанов Игорь Сергеевич.", variants)
        self.assertEqual(found, {"p1"})

    @unittest.skipIf(ragu_score.pymorphy3 is None, "pymorphy3 is part of the RAGU extra")
    def test_russian_oblique_case(self) -> None:
        nodes = [person("p1", en="Alexey Sergushichev", ru="Алексей Сергушичев")]
        variants, _ = ragu_score.build_candidates(nodes)
        found = ragu_score.match_mentions("Код ведёт Сергушичевым.", variants)
        self.assertEqual(found, {"p1"})

    def test_first_name_alone_does_not_match(self) -> None:
        nodes = [person("p1", en="Dmitry Chirkov", ru="Дмитрий Чирков")]
        variants, _ = ragu_score.build_candidates(nodes)
        self.assertEqual(ragu_score.match_mentions("Это сделал Дмитрий.", variants), set())


class ScoreAnswerTest(unittest.TestCase):
    def test_duplicate_gold_nodes_do_not_cost_precision(self) -> None:
        nodes = [
            person("p1", en="I. S. Lobanov", ru="Лобанов Игорь Сергеевич"),
            person("p2", en="Igor Lobanov", ru="Лобанов Игорь Сергеевич"),
            person("p3", en="Dmitry Chirkov", ru="Дмитрий Чирков"),
        ]
        result = ragu_score.score_answer(
            "Дмитрий Чирков и Лобанов Игорь Сергеевич", ["p1", "p3"], nodes
        )
        self.assertEqual(result["score"]["f1"], 1.0)

    def test_extra_person_costs_precision(self) -> None:
        nodes = [
            person("p1", en="Alexey Sergushichev", ru="Алексей Сергушичев"),
            person("p2", en="Vladimir Sukhov", ru="Владимир Сухов"),
        ]
        result = ragu_score.score_answer("Сергушичев и Сухов", ["p1"], nodes)
        self.assertAlmostEqual(result["score"]["p"], 0.5)
        self.assertAlmostEqual(result["score"]["r"], 1.0)
        self.assertAlmostEqual(result["score"]["f1"], 0.667, places=3)

    def test_refusal_scores_zero(self) -> None:
        nodes = [person("p1", en="Alexey Sergushichev", ru="Алексей Сергушичев")]
        result = ragu_score.score_answer("В контексте нет такой информации.", ["p1"], nodes)
        self.assertEqual(result["score"]["f1"], 0.0)


if __name__ == "__main__":
    unittest.main()
