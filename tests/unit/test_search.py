from __future__ import annotations

import base64
import csv
import json
import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

from pauk.search import batch, evaluation, templates
from pauk.search.entities import Candidate, NameIndex, Resolution, initials_compatible, name_key, transliterate
from pauk.search.index import is_searchable
from pauk.search.llm import ANSWER_MAX_TOKENS, allowed_urls, compose_answer, strip_unknown_links
from pauk.search.pipeline import AskOptions, Engine
from pauk.search.plan import QueryPlan
from pauk.search.ranking import RankingConfig, position_weight, preset, rank, recency_weight, trim
from pauk.search.reader import WriteQueryRejected, assert_read_only
from pauk.search.retrieval import Collection, Hit, min_max, pool, tokenize
from pauk.sources.base import HttpRequestError
from pauk.sources.github import GitHubClient


class ReadOnlyGuardTest(unittest.TestCase):
    def test_reads_pass(self):
        for query in (
            "MATCH (p:Person) RETURN p.id",
            "MATCH (p) WHERE p.name = 'SET by hand' RETURN p",  # keyword inside a string literal
            "MATCH (p) RETURN p.offset AS created",  # keyword-like identifiers
            "CALL db.index.vector.queryNodes('x', 5, $v) YIELD node RETURN node",
        ):
            assert_read_only(query)

    def test_writes_rejected(self):
        for query in (
            "MATCH (p:Person) SET p.x = 1",
            "CREATE (n:Test)",
            "MERGE (n:Person {id: 'a'})",
            "MATCH (n) DETACH DELETE n",
            "MATCH (n) REMOVE n.x",
            "DROP INDEX foo",
            "CALL { MATCH (n) RETURN n } IN TRANSACTIONS",
        ):
            with self.assertRaises(WriteQueryRejected, msg=query):
                assert_read_only(query)


class RetrievalTest(unittest.TestCase):
    def setUp(self):
        vectors = np.array([[1, 0], [0.8, 0.6], [0, 1]], dtype=np.float32)
        self.collection = Collection(
            ["a", "b", "c"],
            ["diffusion models for images", "denoising generative models", "ion diffusion in crystals"],
            vectors,
        )
        self.embed = lambda phrases: np.array([[1, 0]], dtype=np.float32)

    def test_min_max_spreads_a_narrow_band(self):
        spread = min_max([("a", 0.64), ("b", 0.60), ("c", 0.52)])
        self.assertEqual((spread["a"], spread["c"]), (1.0, 0.0))
        self.assertAlmostEqual(spread["b"], 2 / 3)
        self.assertEqual(min_max([("a", 0.5)]), {"a": 1.0})

    def test_phrases_are_pooled_into_one_normalised_query(self):
        pooled = pool(np.array([[1, 0], [0, 1]], dtype=np.float32))
        self.assertEqual(pooled.shape, (1, 2))
        self.assertAlmostEqual(float(np.linalg.norm(pooled)), 1.0, places=6)

    def test_dense_orders_by_cosine_and_respects_allowed(self):
        hits = self.collection.search("dense", ["q"], self.embed, k=3)
        self.assertEqual([h.id for h in hits], ["a", "b", "c"])
        hits = self.collection.search("dense", ["q"], self.embed, k=3, allowed={"b", "c"})
        self.assertEqual([h.id for h in hits], ["b", "c"])

    def test_bm25_needs_word_overlap(self):
        hits = self.collection.search("bm25", ["diffusion"], None, k=3)
        self.assertEqual({h.id for h in hits}, {"a", "c"})
        self.assertEqual(max(h.score for h in hits), 1.0)

    def test_hybrid_scores_are_normalised(self):
        hits = self.collection.search("hybrid", ["diffusion"], self.embed, k=3)
        self.assertEqual(hits[0].score, 1.0)
        self.assertTrue(all(0 < h.score <= 1 for h in hits))

    def test_tokenize_folds_case_and_yo(self):
        self.assertEqual(tokenize("Ёлка и Diffusion-Models"), ["елка", "diffusion", "models"])


class EntitiesTest(unittest.TestCase):
    def setUp(self):
        self.index = NameIndex("person", [
            {"id": "A1", "name_en": "Ivan Ivanov", "name_ru": "Иван Иванов", "is_itmo": True, "publications": 12},
            {"id": "A2", "name_en": "Petr Ivanov", "name_ru": None, "is_itmo": True, "publications": 3},
            {"id": "A3", "name_en": "Ivan Ivanov", "name_ru": None, "is_itmo": False, "publications": 1},
            {"id": "A4", "name_en": "Dmitry Gilemkhanov", "name_variants": ["D. Gilemkhanov"], "is_itmo": True},
        ], ("name_en", "name_ru", "name_variants"))

    def test_transliteration_matches_openalex_spelling(self):
        self.assertEqual(name_key("Гилемханов Дмитрий"), name_key("Dmitry Gilemkhanov").split()[1] + " "
                         + name_key("Dmitry Gilemkhanov").split()[0])
        self.assertEqual(transliterate("Щукин"), "shchukin")

    def test_cyrillic_query_finds_latin_name_and_prefers_itmo(self):
        resolution = self.index.resolve("Иванов Иван")
        self.assertEqual(resolution.best.id, "A1")
        self.assertNotIn("A2", [c.id for c in resolution.candidates[:1]])

    def test_initials_filter_out_other_first_names(self):
        self.assertTrue(initials_compatible("ivanov i", "ivan ivanov"))
        self.assertFalse(initials_compatible("ivanov i", "petr ivanov"))
        ids = [c.id for c in self.index.resolve("Иванов И.").candidates]
        self.assertIn("A1", ids)
        self.assertNotIn("A2", ids)

    def test_unknown_name_resolves_to_nothing(self):
        self.assertIsNone(self.index.resolve("Совершенно Неизвестный").best)


class SearchableTest(unittest.TestCase):
    def test_figures_and_front_matter_are_not_searchable(self):
        self.assertFalse(is_searchable({"type": "other", "title": "Graphic Abstract", "abstract": None}))
        self.assertFalse(is_searchable({"type": "dataset", "title": "Сравнительные характеристики алгоритмов"}))
        self.assertFalse(is_searchable({"type": "paratext", "title": "Contributors", "abstract": "x"}))
        self.assertFalse(is_searchable({"type": "peer-review", "title": "Report on 2108.10326v2", "abstract": "x"}))
        self.assertFalse(is_searchable({"type": "article", "title": "Preface", "abstract": ""}))

    def test_research_texts_stay(self):
        self.assertTrue(is_searchable({"type": "article", "title": "Adaptive Regulation", "abstract": None}))
        self.assertTrue(is_searchable({"type": "dataset", "title": "Sea ice data", "abstract": "Daily ice charts"}))
        self.assertTrue(is_searchable({"type": "article", "title": "Untitled", "abstract": "Production networks"}))


class PlanTest(unittest.TestCase):
    def test_type_follows_contents(self):
        self.assertEqual(QueryPlan(core=["x"]).type, "topic")
        graph = QueryPlan(type="topic", entities=[{"kind": "person", "name": "Иванов"}])
        self.assertEqual((graph.type, graph.graph_type), ("graph", "person_profile"))
        mixed = QueryPlan(entities=[{"kind": "department", "name": "лаб"}], core=["x"])
        self.assertEqual((mixed.type, mixed.graph_type), ("mixed", "topic_subgraph"))

    def test_unknown_fields_are_ignored(self):
        plan = QueryPlan(core=["x"], fields=["name", "shoe_size"])
        self.assertEqual(plan.wanted_fields("persons"), {"name"})
        self.assertIsNone(plan.wanted_fields("publications"))

    def test_generic_core_words_are_dropped(self):
        plan = QueryPlan(core=["RT-DETR", "ResNet", "архитектуры", "neural architectures", "Architectures"])
        self.assertEqual(plan.core, ["RT-DETR", "ResNet", "neural architectures"])
        self.assertEqual(QueryPlan(core=["методы", "approaches"]).core, ["методы", "approaches"])


class CoauthorParametersTest(unittest.TestCase):
    def test_graph_queries_receive_resolved_entity_slots(self):
        cases = (
            (templates.T3A, [("person", "p1", None), ("person", "p2", None), ("person", "p3", None)],
             {"person_ids": ["p1", "p2", "p3"]}),
            (templates.T3C, [("department", "d2", "partner"), ("department", "d1", "subject")],
             {"dept_id": "d1", "partner_dept_id": "d2"}),
            (templates.T3D, [("department", "d2", "partner"), ("person", "p1", None)],
             {"person_id": "p1", "partner_dept_id": "d2"}),
        )
        for query, entities, params in cases:
            with self.subTest(params=params):
                plan = QueryPlan(
                    type="graph", template="3", params={"target": "publications", "metric": "list"},
                    entities=[{"kind": kind, "name": name, "role": role} for kind, name, role in entities],
                    filter={"year_from": 2020, "year_to": 2024},
                )
                engine = Engine.__new__(Engine)
                engine.graph = Mock()
                engine.graph.read.return_value = []
                with patch.object(engine, "_resolve", side_effect=[
                    Resolution(name, kind, [Candidate(name, name, 1.0)]) for kind, name, _ in entities
                ]):
                    engine.ask("Coauthorship", AskOptions(plan=plan, llm_answer=False))
                engine.graph.read.assert_called_once_with(query, year_from=2020, year_to=2024, **params)


class RepositoryTemplateTest(unittest.TestCase):
    def test_graph_results_keep_unique_repositories_and_contributions(self):
        rows = [
            {"person_id": "p1", "repo_id": "r1", "repo_name": "First", "role": "author"},
            {"person_id": "p1", "repo_id": "r2", "repo_name": "Second", "role": "maintainer"},
            {"person_id": "p2", "repo_id": "r1", "repo_name": "First", "role": "maintainer"},
        ]
        engine = Engine.__new__(Engine)
        engine.graph = Mock()
        engine.graph.read.return_value = [*rows, rows[0]]
        plan = QueryPlan(template="4", params={"target": "repositories", "metric": "list"})
        result = engine.ask("Repositories", AskOptions(plan=plan))

        answer = result["answer"]
        self.assertEqual(result["sections"], {})
        self.assertEqual(list(answer["repositories"]), ["r1", "r2"])
        self.assertEqual(answer["persons"]["p1"]["repository_ids"], ["r1", "r2"])
        self.assertEqual(answer["repositories"]["r1"]["contributors"], [
            {"person_id": "p1", "role": "author"}, {"person_id": "p2", "role": "maintainer"},
        ])
        engine.graph.read.assert_called_once_with(templates.T4_ITMO, year_from=None, year_to=None, person_id=None)

        count_plan = QueryPlan(template="4", params={"target": "repositories", "metric": "count"})
        self.assertEqual(engine.ask("Count repositories", AskOptions(plan=count_plan))["answer"], 2)
        engine.graph.read.return_value = []
        self.assertEqual(engine.ask("Count empty repositories", AskOptions(plan=count_plan))["answer"], 0)

    def test_selected_person_is_bound_to_both_repository_queries(self):
        person = {"kind": "person", "name": "Author"}
        department = {"kind": "department", "name": "Faculty"}
        for entities, query, extra in (
            ([person], templates.T4_ITMO, {}),
            ([person, department], templates.T4_BY_DEPT, {"dept_id": "Faculty"}),
        ):
            with self.subTest(entities=entities):
                engine = Engine.__new__(Engine)
                engine.graph = Mock()
                engine.graph.read.return_value = []
                plan = QueryPlan(template="4", entities=entities, params={"target": "repositories", "metric": "list"})
                with patch.object(engine, "_resolve", side_effect=[
                    Resolution(e.name, e.kind, [Candidate(e.name, e.name, 1.0)]) for e in plan.entities
                ]):
                    engine.ask("Repositories", AskOptions(plan=plan))
                engine.graph.read.assert_called_once_with(
                    query, year_from=None, year_to=None, person_id="Author", **extra,
                )


class GraphResultTest(unittest.TestCase):
    def setUp(self):
        self.engine = Engine.__new__(Engine)
        self.engine.graph = Mock()

    def answer(self, template, rows, **params):
        self.engine.graph.read.return_value = rows
        plan = QueryPlan(template=template, params=params)
        return self.engine.ask("Graph question", AskOptions(plan=plan))["answer"]

    def test_person_and_repository_filters_select_matching_rows(self):
        people = [{"person_id": "with", "github": "octocat"}, {"person_id": "without", "github": None}]
        answer = self.answer("1", people, target="persons", metric="count",
                             filters=[{"field": "github", "op": "not_null"}])
        self.assertEqual(answer, 1)

        contributions = [
            {"person_id": "first", "repo_id": "jvm", "language": "Java", "stars": 9},
            {"person_id": "first", "repo_id": "py", "language": "Python", "stars": 4},
            {"person_id": "second", "repo_id": "jvm", "language": "Java", "stars": 9},
            {"person_id": "third", "repo_id": "small", "language": "Python", "stars": 1},
        ]
        answer = self.answer("4", contributions, target="persons", metric="list", filters=[
            {"field": "language", "op": "eq", "value": "Python"},
            {"field": "stars_num", "op": "gte", "value": 4},
        ])
        self.assertEqual(list(answer["persons"]), ["first"])
        self.assertEqual(answer["persons"]["first"]["repository_ids"], ["py"])
        self.assertEqual(list(answer["repositories"]), ["py"])

    def test_ratio_uses_filtered_denominator_and_distinguishes_empty_from_zero(self):
        publications = [
            {"publication_id": str(i), "type": "preprint" if i < 2 else "article", "journal": "J"}
            for i in range(10)
        ]
        publications.append({"publication_id": "other", "type": "preprint", "journal": "Other"})
        params = {
            "target": "publications", "metric": "ratio",
            "filters": [{"field": "journal", "op": "eq", "value": "J"}],
            "ratio_filters": [{"field": "type", "op": "eq", "value": "preprint"}],
        }
        self.assertEqual(self.answer("2", publications, **params), 0.2)
        self.assertEqual(self.answer("2", publications[2:], **params), 0.0)
        self.assertIsNone(self.answer("2", publications[-1:], **params))

    def test_sorting_precedes_limit_for_rows_and_grouped_metrics(self):
        publications = [
            {"publication_id": "old", "year": 2020, "type": "article"},
            {"publication_id": "new", "year": 2024, "type": "preprint"},
            {"publication_id": "middle", "year": 2022, "type": "article"},
            {"publication_id": "newer", "year": 2024, "type": "article"},
        ]
        params = {"target": "publications", "order": "desc", "limit": 1}
        answer = self.answer("2", publications, metric="list", **params)
        self.assertEqual(list(answer["publications"]), ["new"])
        self.assertEqual(self.answer("2", publications, metric="count", group_by="year", **params), {2024: 2})
        ratio = [{"field": "type", "op": "eq", "value": "preprint"}]
        self.assertEqual(self.answer(
            "2", publications, metric="ratio", group_by="year", ratio_filters=ratio, **params,
        ), {2024: 0.5})


class MixedTemplateTest(unittest.TestCase):
    def test_mixed_templates_rank_only_qualified_graph_rows(self):
        department = {"kind": "department", "name": "Faculty"}
        repo_filter = {"field": "language", "op": "eq", "value": "Python"}
        cases = (
            ("8", [department], "persons", {}, templates.T8),
            ("9", [], "publications", {"link": "mentions", "repo_filters": [repo_filter]}, templates.T9_MENTIONS),
            ("9", [department], "repositories", {"link": "implements"}, templates.T9_IMPLEMENTS),
            ("10", [], "publications", {}, templates.T10),
            ("10", [], "persons", {}, templates.T10),
        )
        for template, entities, target, params, query in cases:
            with self.subTest(template=template, entities=entities, target=target):
                plan = QueryPlan(
                    template=template, core=["topic"], entities=entities, params={"target": target, **params},
                    filter={"year_from": 2020, "year_to": 2024},
                )
                engine = Engine.__new__(Engine)
                engine.pub_titles = {}
                engine.embedder = Mock()
                engine.publications = Mock()
                engine.repositories = Mock()
                engine.publications.search.return_value = [
                    Hit(id="other", score=1.0, dense=None, bm25=2.0),
                    Hit(id="wanted", score=0.0, dense=None, bm25=1.0),
                ]
                author = {"pub": "wanted", "person": "author", "position": 1, "n_authors": 2}
                responses = {
                    templates.T8: [author],
                    templates.T10: [{"pub": "wanted"}],
                    templates.T9_MENTIONS: [{"repo": "repo", "pub": "wanted"}],
                    templates.T9_IMPLEMENTS: [{"repo": "repo", "pub": "wanted"},
                                              {"repo": "out-of-dept", "pub": "other"}],
                    templates.TOPIC_AUTHORSHIP: [author],
                    templates.TOPIC_PUBLICATIONS: [{"id": "wanted", "year": 2022}],
                    templates.TOPIC_REPOSITORIES: [{"id": "repo", "publications": ["other"], "contributors": []}],
                    templates.PERSONS: [{"id": "author", "is_itmo": True}],
                }
                engine.graph = Mock()
                engine.graph.read.side_effect = lambda cypher, rows=responses, **kwargs: rows[cypher]
                with patch.object(engine, "_resolve", return_value=Resolution(
                    "Faculty", "department", [Candidate("faculty", "Faculty", 1.0)],
                )), patch("pauk.search.pipeline.rank", wraps=rank) as rank_results:
                    engine.ask("Topic", AskOptions(plan=plan, llm_answer=False, retrieval_mode="bm25"))

                bound = {"topic_ids": ["other", "wanted"], "year_from": 2020, "year_to": 2024}
                if template == "8":
                    bound["dept_id"] = "faculty"
                if template == "9":
                    bound["repo_filters"] = params.get("repo_filters", [])
                engine.graph.read.assert_any_call(query, **bound)
                engine.graph.read.assert_any_call(templates.TOPIC_PUBLICATIONS, pub_ids=["wanted"])
                engine.repositories.search.assert_not_called()
                ranked_data = rank_results.call_args.args[0]
                self.assertEqual(ranked_data["authorship"], [author])
                if template == "9":
                    engine.graph.read.assert_any_call(templates.TOPIC_REPOSITORIES, pub_ids=[], repo_ids=["repo"])
                    self.assertEqual(ranked_data["repositories"][0]["publications"], ["wanted"])


class AnswerLinksTest(unittest.TestCase):
    def test_invented_links_are_dropped(self):
        sections = {"persons": [{"label": "Иван", "url": "https://orcid.org/1",
                                 "repositories": ["https://github.com/a/b"]}]}
        allowed = allowed_urls(sections)
        text = "[Иван](https://orcid.org/1), [код](https://github.com/a/b), [фейк](https://evil.example/x)"
        self.assertEqual(strip_unknown_links(text, allowed),
                         "[Иван](https://orcid.org/1), [код](https://github.com/a/b), фейк")

    def test_answer_length_is_capped(self):
        class FakeClient:
            last_error = None

            def chat_json(self, prompt, *, system_prompt=None, max_tokens=None):
                self.max_tokens = max_tokens
                return {"answer": "ok"}

        client = FakeClient()
        self.assertEqual(compose_answer(client, "q", {}, []), "ok")
        self.assertEqual(client.max_tokens, ANSWER_MAX_TOKENS)


class ReadmeTest(unittest.TestCase):
    def setUp(self):
        self.client = GitHubClient(timeout=5)

    def test_readme_text_is_decoded(self):
        body = {"encoding": "base64", "content": base64.b64encode("# Привет\n".encode()).decode()}
        with patch.object(self.client, "get_json", return_value=body):
            self.assertEqual(self.client.get_readme("o", "r"), "# Привет\n")

    def test_no_readme_is_none_and_other_errors_propagate(self):
        with patch.object(self.client, "get_json", side_effect=HttpRequestError("GET", "u", status_code=404)):
            self.assertIsNone(self.client.get_readme("o", "r"))
        with patch.object(self.client, "get_json", side_effect=HttpRequestError("GET", "u", status_code=500)), \
                self.assertRaises(HttpRequestError):
            self.client.get_readme("o", "r")


def _subgraph():
    return {
        "publications": [
            {"id": "P1", "title": "Diffusion", "year": 2026, "departments": ["lab"]},
            {"id": "P2", "title": "Old diffusion", "year": 2014, "departments": ["lab", "inst"]},
            {"id": "P3", "title": "Unrelated", "year": 2025, "departments": []},
        ],
        "authorship": [
            {"pub": "P1", "person": "first", "position": 1, "n_authors": 3},
            {"pub": "P1", "person": "middle", "position": 2, "n_authors": 3},
            {"pub": "P1", "person": "external", "position": 3, "n_authors": 3},
            {"pub": "P2", "person": "middle", "position": 1, "n_authors": 1},
        ],
        "repositories": [
            {"id": "R1", "name": "repo", "url": "https://github.com/x/repo", "publications": ["P1"],
             "contributors": [{"person": "coder", "role": "owner"}]},
        ],
        "persons": {
            "first": {"id": "first", "name_ru": "Первый", "is_itmo": True, "departments": ["lab"]},
            "middle": {"id": "middle", "name_ru": "Средний", "is_itmo": True, "departments": []},
            "external": {"id": "external", "name_en": "External", "is_itmo": False, "departments": []},
            "coder": {"id": "coder", "name_ru": "Кодер", "is_itmo": True, "departments": []},
        },
        "departments": {
            "lab": {"id": "lab", "name_ru": "Лаборатория", "kind": "lab", "ancestors": [{"id": "inst", "depth": 1}]},
            "inst": {"id": "inst", "name_ru": "Институт", "kind": "institute", "ancestors": []},
        },
    }


class RankingTest(unittest.TestCase):
    def test_weights(self):
        config = RankingConfig(current_year=2026)
        self.assertEqual(position_weight(1, 5, config), 1.0)
        self.assertEqual(position_weight(5, 5, config), 1.0)
        self.assertEqual(position_weight(3, 5, config), 0.5)
        self.assertEqual(recency_weight(2026, config), 1.0)
        self.assertAlmostEqual(recency_weight(2022, config), 0.5)
        off = preset("authorship")
        self.assertEqual((position_weight(3, 5, off), recency_weight(2000, off)), (1.0, 1.0))

    def test_graph_ranking_uses_position_recency_code_and_hierarchy(self):
        plan = QueryPlan(core=["diffusion"])
        relevance = {"P1": 1.0, "P2": 1.0}
        sections = rank(_subgraph(), relevance, {}, plan, RankingConfig(current_year=2026))
        persons = [p["id"] for p in sections["persons"]]
        self.assertNotIn("external", persons)  # only_itmo by default
        self.assertEqual(persons[0], "first")
        self.assertIn("coder", persons)  # reached only through the repository
        departments = {d["id"]: d for d in sections["departments"]}
        self.assertEqual(set(departments), {"lab", "inst"})
        self.assertEqual(departments["inst"]["publications"], 2)
        # The lab did the work; its institute gets only the decayed share.
        self.assertGreater(departments["lab"]["score"], departments["inst"]["score"])

    def test_profile_lists_coauthors_by_shared_publications(self):
        # A person profile carries every author of the person's papers, each
        # paper weighing 1.0: co-authors rank by how many papers they share.
        profile = {"P1": 1.0, "P2": 1.0}
        persons = rank(_subgraph(), profile, {}, QueryPlan(entities=[{"kind": "person", "name": "Средний"}]),
                       preset("authorship"))["persons"]
        self.assertEqual([(p["id"], p["publications"]) for p in persons], [("middle", 2), ("first", 1)])
        everyone = QueryPlan(entities=[{"kind": "person", "name": "Средний"}], filter={"only_itmo": False})
        persons = rank(_subgraph(), profile, {}, everyone, preset("authorship"))["persons"]
        self.assertIn(("external", 1), [(p["id"], p["publications"]) for p in persons])

    def test_authorship_ranking_ignores_graph_structure(self):
        plan = QueryPlan(core=["diffusion"])
        sections = rank(_subgraph(), {"P1": 1.0, "P2": 1.0}, {}, plan, preset("authorship"))
        persons = [p["id"] for p in sections["persons"]]
        self.assertEqual(persons[0], "middle")  # two papers, no position or recency discount
        self.assertNotIn("coder", persons)
        self.assertEqual({d["id"] for d in sections["departments"]}, {"lab"})

    def test_year_filter_and_trim(self):
        plan = QueryPlan(core=["x"], filter={"year_from": 2020}, expected_values=["publications"],
                         fields=["title"])
        sections = rank(_subgraph(), {"P1": 1.0, "P2": 0.9}, {}, plan, RankingConfig(current_year=2026))
        self.assertEqual([p["id"] for p in sections["publications"]], ["P1"])
        trimmed = trim(sections, plan, top_n=5)
        self.assertEqual(list(trimmed), ["publications"])
        self.assertEqual(set(trimmed["publications"][0]), {"id", "label", "url", "title"})


class BatchTest(unittest.TestCase):
    class FakeEngine:
        def __init__(self):
            self.asked = []

        def ask(self, question, options, *, expected_template=None):
            self.asked.append(question)
            if question == "сломай":
                raise RuntimeError("boom")
            plan = QueryPlan(type="graph", core=[], template=expected_template or "none")
            return {"question": question, "plan": plan,
                    "sections": {"persons": [{"label": "Иван", "score": 0.5}]}, "entities": [],
                    "entry_points": [], "notes": [], "trace": {}, "timings": {"parse": 0.1}, "answer": None}

    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.out = self.dir / "out"

    def _review(self, summary):
        with Path(summary["review"]).open(encoding="utf-8-sig", newline="") as fh:
            return list(csv.DictReader(fh))

    def test_txt_and_csv_inputs(self):
        txt = self.dir / "q.txt"
        txt.write_text("# комментарий\nпервый\n\nвторой\nпервый\n", encoding="utf-8")
        self.assertEqual([q["question"] for q in batch.read_questions(txt)], ["первый", "второй"])
        table = self.dir / "q.csv"
        table.write_text("question,type\nкто X,topic\n", encoding="utf-8")
        self.assertEqual(batch.read_questions(table), [{"question": "кто X", "type": "topic"}])

    def test_answers_are_reused_and_marks_survive_a_rerun(self):
        questions = self.dir / "q.txt"
        questions.write_text("один\nсломай\n", encoding="utf-8")
        engine = self.FakeEngine()
        options = batch.AskOptions(llm_answer=False)
        summary = batch.run(questions, self.out, options, engine=engine)
        self.assertEqual((summary["questions"], summary["errors"]), (2, 1))
        rows = self._review(summary)
        self.assertIn("boom", rows[1]["notes"])

        rows[0]["correct"] = "да"
        with Path(summary["review"]).open("w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=rows[0].keys())
            writer.writeheader()
            writer.writerows(rows)
        questions.write_text("один\nсломай\nдва\n", encoding="utf-8")
        summary = batch.run(questions, self.out, options, engine=engine)
        # "один" is reused, the failed one is asked again, "два" is new.
        self.assertEqual(engine.asked, ["один", "сломай", "сломай", "два"])
        self.assertEqual(summary["reused"], 1)
        self.assertEqual(self._review(summary)[0]["correct"], "да")

    def test_llm_failures_are_asked_again(self):
        questions = self.dir / "q.txt"
        questions.write_text("один\n", encoding="utf-8")
        engine = self.FakeEngine()
        ask = engine.ask
        def ask_with_fallback(question, options, *, expected_template=None):
            return {**ask(question, options, expected_template=expected_template),
                    "trace": {"parse": {"fallback": "ConnectionError"}}}

        engine.ask = ask_with_fallback
        options = batch.AskOptions()
        batch.run(questions, self.out, options, engine=engine)
        batch.run(questions, self.out, options, engine=engine)
        self.assertEqual(engine.asked, ["один", "один"])

    def _run_at(self, stamp: str, questions: Path, engine, options):
        """A run whose files carry `stamp`, as if started at that second."""
        with patch.object(batch, "datetime") as clock:
            clock.now.return_value.strftime.return_value = stamp
            return batch.run(questions, self.out, options, engine=engine)

    def test_a_rerun_in_another_second_reuses_answers_and_marks(self):
        # The files of each run are time-stamped; reuse must not depend on two
        # runs falling into the same second.
        questions = self.dir / "q.txt"
        questions.write_text("один\n", encoding="utf-8")
        engine = self.FakeEngine()
        options = batch.AskOptions(llm_answer=False)
        first = self._run_at("2026-10-24_10-00-00", questions, engine, options)
        first_review = Path(first["review"])
        with first_review.open(encoding="utf-8-sig", newline="") as fh:
            rows = list(csv.DictReader(fh))
        rows[0]["correct"] = "да"
        with first_review.open("w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=rows[0].keys())
            writer.writeheader()
            writer.writerows(rows)
        questions.write_text("один\nдва\n", encoding="utf-8")
        summary = self._run_at("2026-10-24_10-00-07", questions, engine, options)
        self.assertEqual(engine.asked, ["один", "два"])
        self.assertEqual(summary["reused"], 1)
        self.assertEqual(self._review(summary)[0]["correct"], "да")
        self.assertNotEqual(first["run_dir"], summary["run_dir"])

    def test_latest_output_is_the_newest_of_the_same_questions(self):
        self.out.mkdir(parents=True)
        for name in ("results_q_2026-10-24_09-00-00.jsonl", "results_q_2026-10-24_11-00-00.jsonl",
                     "results_q_extra_2026-10-24_12-00-00.jsonl", "results_q_notes.jsonl"):
            (self.out / name).write_text("", encoding="utf-8")
        self.assertEqual(batch.latest_output(self.out, "results", "q", ".jsonl").name,
                         "results_q_2026-10-24_11-00-00.jsonl")
        self.assertIsNone(batch.latest_output(self.out, "results", "other", ".jsonl"))

    def test_the_run_log_handler_is_detached(self):
        questions = self.dir / "q.txt"
        questions.write_text("один\n", encoding="utf-8")
        before = list(logging.getLogger().handlers)
        batch.run(questions, self.out, batch.AskOptions(), engine=self.FakeEngine())
        self.assertEqual(logging.getLogger().handlers, before)

    def test_string_plans_from_old_cache_are_regenerated_with_marks(self):
        questions = self.dir / "q.txt"
        questions.write_text("один\n", encoding="utf-8")
        self.out.mkdir()
        stamp = "2026-10-24_10-00-00"
        options = batch.AskOptions()
        (self.out / f"results_q_{stamp}.jsonl").write_text(json.dumps({
            "question": "один", "plan": "type='topic'", "batch_options": batch._settings_key(options),
        }) + "\n", encoding="utf-8")
        (self.out / f"review_q_{stamp}.csv").write_text("question,correct\nодин,да\n", encoding="utf-8")
        engine = self.FakeEngine()
        summary = self._run_at("2026-10-24_10-00-07", questions, engine, options)
        self.assertEqual(engine.asked, ["один"])
        self.assertEqual(summary["reused"], 0)
        self.assertIsInstance(json.loads(Path(summary["results"]).read_text(encoding="utf-8"))["plan"], dict)
        self.assertEqual(self._review(summary)[0]["correct"], "да")

    def test_review_page_reads_and_saves_marks(self):
        questions = self.dir / "q.txt"
        questions.write_text("один\nдва\n", encoding="utf-8")
        summary = batch.run(questions, self.out, batch.AskOptions(), engine=self.FakeEngine())
        search_dir = self.dir
        run_dir = Path(summary["run_dir"])
        name = run_dir.relative_to(search_dir).as_posix()
        self.assertEqual([r["name"] for r in batch.list_runs(search_dir)], [name])
        self.assertEqual(batch.resolve_run(search_dir, name), run_dir)
        with self.assertRaises(FileNotFoundError):
            batch.resolve_run(search_dir, "../..")

        batch.save_marks(run_dir, "два", {"correct": "нет", "broken_step": "template", "comment": "x"})
        marks = {r["question"]: r["marks"] for r in batch.load_run(run_dir)}

        self.assertEqual(marks["два"], {"correct": "нет", "broken_step": "template", "comment": "x"})
        self.assertEqual(marks["один"]["correct"], "")

        with self.assertRaises(ValueError):
            batch.save_marks(run_dir, "два", {"correct": "может быть"})
        with self.assertRaises(KeyError):
            batch.save_marks(run_dir, "три", {})


class EvaluationTest(unittest.TestCase):
    def test_topic_sections_reach_result_and_pool_without_llm_answer(self):
        engine = Engine.__new__(Engine)
        engine.embedder = Mock()
        engine.graph = Mock()
        engine.publications = Mock()
        engine.repositories = Mock()
        engine.pub_titles = {"w1": "First", "w2": "Second"}
        engine.publications.search.return_value = [
            Hit(id="w1", score=0.1, dense=None, bm25=1.0),
            Hit(id="w2", score=0.9, dense=None, bm25=2.0),
        ]
        engine.repositories.search.return_value = []
        graph_rows = {
            templates.TOPIC_AUTHORSHIP: [],
            templates.TOPIC_PUBLICATIONS: [{"id": pub_id, "title": title, "year": 2025}
                                           for pub_id, title in engine.pub_titles.items()],
            templates.TOPIC_REPOSITORIES: [],
        }
        engine.graph.read.side_effect = lambda query, **params: graph_rows[query]

        with tempfile.TemporaryDirectory() as tmp, patch("pauk.search.pipeline.compose_answer") as compose:
            search_dir = Path(tmp).resolve()
            engine.config = Mock(search_dir=search_dir)
            questions = search_dir / "q.txt"
            questions.write_text("topic\n", encoding="utf-8")
            (search_dir / "publications.json").write_text("[]", encoding="utf-8")
            options = AskOptions(retrieval_mode="bm25", llm_parse=False, llm_answer=False, top_n=1)
            result = engine.ask("topic", options)
            self.assertIsNone(result["answer"])
            self.assertEqual([row["id"] for row in result["entry_points"]], ["w1", "w2"])
            self.assertEqual([row["id"] for row in result["sections"]["publications"]], ["w2"])
            with patch.object(batch, "datetime") as clock:
                clock.now.return_value.strftime.return_value = "2026-10-24_10-00-00"
                first = batch.run(questions, search_dir / "batch", options, engine=engine)
                second = batch.run(questions, search_dir / "batch", options, engine=engine)
            self.assertEqual((first["reused"], second["reused"], second["errors"]), (0, 1, 0))
            self.assertNotEqual(first["run_dir"], second["run_dir"])
            run_dir = batch.resolve_run(search_dir, "batch", latest=True)
            self.assertEqual(run_dir, Path(second["run_dir"]))
            self.assertEqual(batch.resolve_run(search_dir, Path(first["run_dir"]).relative_to(search_dir).as_posix()),
                             Path(first["run_dir"]))
            pool = evaluation.build_pool(run_dir, engine, k=1)
            for ranking in pool["questions"][0]["rankings"].values():
                self.assertEqual(ranking["publications"], ["w2"])
            compose.assert_not_called()

    def test_metrics_of_one_ranking(self):
        grades = {"a": 2, "b": 0, "c": 1, "d": 2}
        m = evaluation.score_ranking(["b", "a", "x", "c"], grades, k=10)
        self.assertEqual((m["P@5"], m["P@10"]), (0.4, 0.2))
        self.assertEqual(m["MRR"], 0.5)  # first relevant at rank 2
        self.assertEqual(m["judged@10"], 0.3)  # x was never judged and counts as not relevant
        self.assertGreater(evaluation.score_ranking(["a", "d", "c"], grades, 10)["nDCG@10"], m["nDCG@10"])
        self.assertEqual(evaluation.score_ranking(["a", "d", "c"], grades, 10)["nDCG@10"], 1.0)

    def test_pool_judgments_and_metrics(self):
        run_dir = Path(tempfile.mkdtemp())
        result = {"question": "q", "plan": {"core": ["x"]}, "sections": {}}
        (run_dir / "results.jsonl").write_text(
            "\n".join(json.dumps(r) for r in [result, {"question": "profile", "plan": {"core": []}}]),
            encoding="utf-8")

        class Engine:
            config = type("C", (), {"search_dir": run_dir})()

            def ask(self, question, options):
                order = ["p1", "p2"] if options.ranking == "graph" else ["p2", "p1"]
                return {"sections": {
                    "persons": [{"id": i, "label": i, "url": None, "top_publications": ["t"]} for i in order],
                    "publications": [{"id": "w1", "label": "Paper", "title": "Paper", "year": 2025}],
                }}

        (run_dir / "publications.json").write_text(json.dumps([{"id": "w1", "text": "Paper about x"}]),
                                                   encoding="utf-8")
        pool = evaluation.build_pool(run_dir, Engine(), k=2)
        entry, skipped = pool["questions"]
        self.assertTrue(skipped["skipped"])
        self.assertEqual(set(entry["items"]["persons"]), {"p1", "p2"})
        self.assertEqual(entry["items"]["publications"]["w1"]["abstract"], "about x")
        evaluation.save_judgment(run_dir, "q", "persons", "p1", 2)
        evaluation.save_judgment(run_dir, "q", "persons", "p2", 0)
        with self.assertRaises(KeyError):
            evaluation.save_judgment(run_dir, "q", "persons", "nobody", 1)
        with self.assertRaises(ValueError):
            evaluation.save_judgment(run_dir, "q", "persons", "p1", 5)
        rows = {r["variant"]: r for r in evaluation.compute_metrics(run_dir)}
        self.assertEqual(rows["hybrid+graph"]["MRR"], 1.0)
        self.assertEqual(rows["hybrid"]["MRR"], 0.5)
        self.assertEqual(evaluation.progress(pool, evaluation.load_judgments(run_dir))["q"],
                         {"judged": 2, "total": 3})
        evaluation.save_judgment(run_dir, "q", "persons", "p2", None)
        self.assertEqual(evaluation.load_judgments(run_dir)["q"], {"persons:p1": 2})


if __name__ == "__main__":
    unittest.main()
