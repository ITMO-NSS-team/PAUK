import copy
import unittest
from unittest.mock import patch

from pauk.graph.dedup import dedup_graph_persons
from pauk.graph.person_resolution import Decision
from pauk.graph.person_resolution_single import SingleVerdict
from pauk.models import Authorship, Person
from pauk.pipeline.person_resolution_planner import plan_person_merges_resolved
from pauk.pipeline.publication_identity import publication_details_with_versions, publication_identity_map
from pauk.pipeline.stages.dedup import plan_person_merges


class RecordingJudge:
    def __init__(self):
        self.items = []

    def single_many(self, items):
        self.items.extend(items)
        return {context.pair_id: SingleVerdict(Decision.MERGE, 0.99, "same")
                for context, _ in items}


class ConfirmedVersionEvidenceTest(unittest.TestCase):
    def people(self, a, b, collaborator):
        return [
            Person(id=identifier, name_raw=name, email=email, is_itmo=True, department_ids=["D"],
                   authored=[Authorship(publication_id=work) for work in works])
            for identifier, name, email, works in (
                ("A", "Ivan Petrov", "first@example.org", a),
                ("B", "Ivan Petrov", "second@example.org", b),
                ("C", "Jane Smith", None, collaborator),
            )
        ]

    def test_graph_uses_confirmed_edges_for_both_planners_without_changing_publications(self):
        class Graph:
            def __init__(self, rows, pairs):
                self.rows = rows
                self.pairs = pairs

            def fetch_persons_for_dedup(self):
                return self.rows

            def fetch_person_publications_for_dedup(self):
                return [{"id": "preprint", "year": 2021, "doi": "10.1234/alpha"},
                        {"id": "journal", "year": 2023, "doi": "10.1234/beta"}]

            def fetch_confirmed_version_pairs(self):
                return self.pairs

        people = self.people(["preprint"], ["journal"], ["preprint", "journal"])
        rows = [{**person.model_dump(), "publication_ids": [a.publication_id for a in person.authored]}
                for person in people]
        saved = copy.deepcopy(rows)
        for pairs in ([("journal", "preprint")], [("bridge", "preprint"), ("journal", "bridge")]):
            for use_model in (False, True):
                with self.subTest(pairs=pairs, model=use_model):
                    judge = RecordingJudge()
                    with patch("pauk.graph.person_resolution.logistic_probability", return_value=0.5):
                        count, report = dedup_graph_persons(Graph(rows, pairs), {}, models=judge if use_model else None)
                    self.assertEqual(count, 0)
                    self.assertTrue(any(row["status"] == "held" for row in report))
                    self.assertEqual(rows, saved)
                    if use_model:
                        context, evidence = judge.items[0]
                        self.assertEqual((evidence.shared_publications, evidence.shared_coauthors), (1, 0))
                        self.assertEqual(context.source_context["nonshared_work_collaborator_paths"], [])
                        for side, person in (("a", evidence.person_a), ("b", evidence.person_b)):
                            year = {"A": 2021, "B": 2023}[person]
                            self.assertEqual(context.source_context["persons"][side]["observed_work_year_range"],
                                             [year, year])

    def test_authors_of_different_versions_do_not_become_collaborators(self):
        people = self.people(["preprint"], ["other"], ["journal", "other"])
        details = {work: {"year": year} for work, year in (("preprint", 2018), ("journal", 2020), ("other", 2019))}
        options = {"publication_details": details, "confirmed_versions": [("preprint", "journal")]}
        judge = RecordingJudge()
        with patch("pauk.graph.person_resolution.logistic_probability", return_value=0.5):
            groups, _ = plan_person_merges_resolved(people, {}, models=judge, **options)
        self.assertEqual(groups, [])
        self.assertEqual(plan_person_merges(people, {}, **options)[0], [])
        context, evidence = judge.items[0]
        self.assertEqual((evidence.shared_publications, evidence.shared_coauthors), (0, 0))
        self.assertEqual(context.source_context["nonshared_work_collaborator_paths"], [])
        researcher = context.researcher_a if context.researcher_a.person_id == "A" else context.researcher_b
        self.assertEqual(researcher.top_coauthors, ())

        # A real authorship on the preprint supplies the missing independent evidence.
        people[2].authored.append(Authorship(publication_id="preprint"))
        judge = RecordingJudge()
        with patch("pauk.graph.person_resolution.logistic_probability", return_value=0.5):
            groups, _ = plan_person_merges_resolved(people, {}, models=judge, **options)
        self.assertEqual(len(groups), 1)
        self.assertEqual(len(plan_person_merges(people, {}, **options)[0]), 1)
        context, evidence = judge.items[0]
        self.assertEqual((evidence.shared_publications, evidence.shared_coauthors), (0, 1))
        self.assertEqual(context.source_context["nonshared_work_collaborator_paths"][0]["id"], "C")

    def test_each_authorship_retains_its_own_ledger_in_a_confirmed_family(self):
        people = self.people(["preview", "final"], ["final"], [])
        details = publication_details_with_versions({
            work: {"schema_version": 2, "source_records": [{
                "source": "local", "source_id": key, "year": year,
                "authors": [{"person_id": identifier} for identifier in authors],
            }]} for work, key, year, authors in (
                ("preview", "early", 2018, ["A"]), ("final", "late", 2025, ["A", "B"]))
        })
        judge = RecordingJudge()
        with patch("pauk.graph.person_resolution.logistic_probability", return_value=0.5):
            plan_person_merges_resolved(people, {}, publication_details=details,
                                        confirmed_versions=[("preview", "final")], models=judge)
        context, evidence = judge.items[0]
        doc = context.source_context["documents"][0]
        self.assertEqual(doc["source_record_ids"], ["local:early", "local:late"])
        side = "a" if evidence.person_a == "A" else "b"
        self.assertEqual({row["publication_id"]: row["publication_year"] for row in doc[f"{side}_stored_authorships"]},
                         {"preview": 2018, "final": 2025})
        self.assertEqual(context.source_context["persons"][side]["observed_work_year_range"], [2018, 2025])

    def test_ledger_requires_both_collaborators_on_the_same_source(self):
        for schema in (1, 2):
            for joint in (False, True):
                with self.subTest(schema=schema, joint=joint):
                    people = self.people(["bundle"], ["other"], ["bundle", "other"])
                    people[0].merged_ids = ["old-A"]
                    source_authors = [["old-A", "C"] if joint else ["old-A"], ["C"]]
                    ledger = []
                    for key, owners in zip(("first", "second"), source_authors, strict=True):
                        ledger.append({"openalex_id": key, "source": "local", "source_id": key,
                                       "authors": [{"person_id": owner} for owner in owners]})
                    row = ({"schema_version": 2, "source_records": ledger} if schema == 2 else
                           {"merged_ids": ["first", "second"], "versions": ledger})
                    details = publication_details_with_versions({"bundle": row, "other": {}})
                    judge = RecordingJudge()
                    with patch("pauk.graph.person_resolution.logistic_probability", return_value=0.5):
                        groups, _ = plan_person_merges_resolved(people, {}, publication_details=details, models=judge)
                    self.assertEqual(len(groups), int(joint))
                    self.assertEqual(len(plan_person_merges(people, {}, publication_details=details)[0]), int(joint))
                    context, ev = judge.items[0]
                    self.assertEqual((ev.shared_publications, ev.shared_coauthors), (0, int(joint)))
                    self.assertEqual(bool(context.source_context["nonshared_work_collaborator_paths"]), joint)

    def test_contradictory_legacy_teams_do_not_fall_back_to_the_union(self):
        people = self.people(["bundle"], ["other"], ["bundle", "other"])
        details = publication_details_with_versions({
            "bundle": {"merged_ids": ["older"], "versions": [
                {"openalex_id": "older", "authors": [{"person_id": identifier}]} for identifier in ("A", "C")
            ]},
            "other": {},
        })
        judge = RecordingJudge()
        with patch("pauk.graph.person_resolution.logistic_probability", return_value=0.5):
            groups, _ = plan_person_merges_resolved(people, {}, publication_details=details, models=judge)
        self.assertEqual(groups, [])
        self.assertEqual(plan_person_merges(people, {}, publication_details=details)[0], [])
        self.assertEqual(judge.items[0][1].shared_coauthors, 0)

    def test_only_confirmed_links_connect_families_even_with_an_unobserved_bridge(self):
        ids = ["preprint", "final", "unrelated"]
        related = publication_identity_map(ids, confirmed_versions=[("bridge", "final"), ("preprint", "bridge")])
        self.assertEqual(set(related), set(ids))
        self.assertEqual(related["preprint"], related["final"])
        self.assertNotEqual(related["final"], related["unrelated"])
        after_reopen = publication_identity_map(ids, confirmed_versions=[("bridge", "final")])
        self.assertNotEqual(after_reopen["preprint"], after_reopen["final"])
