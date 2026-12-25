import hashlib
import json
import math
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import mongomock

from pauk.graph.person_resolution import (
    Decision,
    PairEvidence,
    ResearcherContext,
    Resolution,
    SecondStageContext,
    feature_vector,
    merge_review_reason,
    resolve_pair,
)
from pauk.graph.person_resolution_single import (
    BATCH_SYSTEM_PROMPT,
    SYSTEM_PROMPT,
    SingleVerdict,
    apply_verdict,
    full_payload,
    parse_response,
    split_batch_response,
)
from pauk.models import Authorship, Person
from pauk.pipeline.person_resolution import LOG_COLLECTION, PersonResolutionLimitExceeded, ResolutionModels, _Request
from pauk.pipeline.person_resolution_planner import plan_person_merges_resolved
from pauk.pipeline.stages.dedup import DedupStage
from pauk.settings import Settings
from pauk.sources.llm import SubscriptionLimitError
from pauk.storage import PreparedStore, RawStore, review


class SingleModels:
    def __init__(self, verdict):
        self.verdict = verdict
        self.calls = []

    def single_many(self, items):
        self.calls.extend(items)
        return {context.pair_id: self.verdict for context, _ in items}

    def first_many(self, items):
        raise AssertionError("single mode must not call the legacy first judge")

    def second_many(self, items):
        raise AssertionError("single mode must not call the legacy second judge")


def evidence(**changes):
    return replace(PairEvidence("A1", "Nikolay O. Nikitin", "A2", "Nikolay Nikitin"), **changes)


class SingleResolutionTest(unittest.TestCase):
    def test_single_positive_verdict_cannot_merge_weak_namesakes_with_disjoint_emails(self):
        people = [
            Person(id="A1", name_raw="Ivan Petrov", is_itmo=True, email="one@itmo.ru", department_ids=["D"]),
            Person(id="A2", name_raw="Ivan Petrov", is_itmo=True, email="two@itmo.ru", department_ids=["D"]),
        ]
        models = SingleModels(SingleVerdict(Decision.MERGE, 0.99, "same name and department"))

        groups, report = plan_person_merges_resolved(people, {}, models=models)

        self.assertEqual(groups, [])
        self.assertEqual(report[0]["status"], "held")
        self.assertEqual(report[0]["route"], "weak_contact_review")

    def test_shared_paper_does_not_rescue_disjoint_email_namesakes(self):
        people = [
            Person(id="A1", name_raw="Ivan Petrov", is_itmo=True, email="one@itmo.ru",
                   authored=[Authorship(publication_id="W1")]),
            Person(id="A2", name_raw="Ivan Petrov", is_itmo=True, email="two@itmo.ru",
                   authored=[Authorship(publication_id="W1")]),
        ]
        models = SingleModels(SingleVerdict(Decision.MERGE, 0.99, "same work"))

        groups, report = plan_person_merges_resolved(people, {}, models=models)

        self.assertEqual(groups, [])
        self.assertEqual(report[0]["status"], "held")
        self.assertEqual(report[0]["route"], "weak_contact_review")

    def test_email_free_bridge_cannot_merge_disjoint_contact_records(self):
        people = [
            Person(id="A1", name_raw="Ivan Petrov", is_itmo=True, email="one@itmo.ru", department_ids=["D"]),
            Person(id="A2", name_raw="Ivan Petrov", is_itmo=True, email="two@itmo.ru", department_ids=["D"]),
            Person(id="A3", name_raw="Ivan Petrov", is_itmo=True, department_ids=["D"]),
        ]
        models = SingleModels(SingleVerdict(Decision.MERGE, 0.99, "same name and department"))

        groups, report = plan_person_merges_resolved(people, {}, models=models)

        self.assertEqual(groups, [])
        self.assertTrue(any("component has disjoint contact emails" in row.get("reason", "")
                            for row in report if row["status"] == "held"))

    def test_all_three_actions_are_explicit(self):
        for action in ("merge", "separate", "review"):
            with self.subTest(action=action):
                answer = parse_response({"id": 7, "decision": action, "confidence": 0.4, "reason": "evidence"}, 7)
                self.assertEqual(answer.decision, action)

    def test_invalid_answers_are_rejected(self):
        valid = {"id": 7, "decision": "review", "confidence": 0.8, "reason": "uncertain"}
        for changes in (
            {"id": True},
            {"id": 7.0},
            {"id": 8},
            {"decision": "yes"},
            {"confidence": True},
            {"confidence": math.nan},
            {"confidence": math.inf},
            {"confidence": -0.1},
            {"confidence": 1.1},
            {"reason": " "},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                parse_response(valid | changes, 7)

    def test_payload_has_no_prior_verdict_or_score(self):
        context = SecondStageContext(
            7, ResearcherContext("A1", "Nikitin"), ResearcherContext("A2", "Nikitin"), "both_missing", "both_missing"
        )
        payload = full_payload(context, evidence())
        self.assertTrue({"first_stage", "logreg_probability", "impact_not_identity_evidence"}.isdisjoint(payload))
        self.assertIn("compact_observations", payload)
        self.assertIn("catalog_status", payload["a"])

    def test_matching_identifier_cannot_override_unrelated_primary_names(self):
        for identity in ({"orcid_a": "0000-0002-1825-0097", "orcid_b": "0000-0002-1825-0097"}, {"staff_id_a": "42", "staff_id_b": "42"}):
            with self.subTest(identity=identity):
                pair = evidence(name_a="Oles Prokhorchuk", name_b="Maria Tanasa", **identity)
                self.assertEqual(resolve_pair(pair).decision, Decision.REVIEW)
                answer = apply_verdict(
                    Resolution(Decision.FIRST_MODEL, "qwen_first", 0.7),
                    pair,
                    SingleVerdict(Decision.MERGE, 1.0, "same identifier"),
                )
                self.assertEqual(answer.decision, Decision.REVIEW)

    def test_compatible_identifier_spelling_is_not_blocked(self):
        pair = evidence(name_a="Yu. V. Generalova", name_b="Yulia Generalova", orcid_a="0000-0002-1825-0097", orcid_b="0000-0002-1825-0097")
        self.assertIsNone(merge_review_reason(pair))
        self.assertEqual(resolve_pair(pair).decision, Decision.MERGE)

    def test_initials_without_independent_support_defer_both_merge_sources(self):
        pair = evidence(name_a="A. V. Ivanov", name_b="A. V. Ivanov", small_team_shared_coauthors=0)
        with patch("pauk.graph.person_resolution.logistic_probability", return_value=0.999):
            self.assertEqual(resolve_pair(pair).decision, Decision.REVIEW)
        answer = apply_verdict(
            Resolution(Decision.FIRST_MODEL, "qwen_first", 0.7),
            pair,
            SingleVerdict(Decision.MERGE, 0.99, "matching initials"),
        )
        self.assertEqual(answer.decision, Decision.REVIEW)

    def test_unknown_support_is_not_zero_support(self):
        pair = evidence(name_a="A. V. Ivanov", name_b="A. V. Ivanov")
        self.assertIsNone(merge_review_reason(pair))

    def test_trusted_id_and_small_team_support_are_independent_exceptions(self):
        pair = evidence(name_a="A. V. Ivanov", name_b="A. V. Ivanov", small_team_shared_coauthors=0)
        self.assertIsNone(merge_review_reason(replace(pair, staff_id_a="42", staff_id_b="42")))
        self.assertIsNone(merge_review_reason(replace(pair, shared_coauthors=1, small_team_shared_coauthors=1)))

    def test_guard_never_changes_separation_into_merge(self):
        pair = evidence(name_a="A. V. Ivanov", name_b="A. V. Ivanov", small_team_shared_coauthors=0)
        answer = apply_verdict(
            Resolution(Decision.FIRST_MODEL, "qwen_first", 0.5),
            pair,
            SingleVerdict(Decision.SEPARATE, 0.9, "explicit conflicting values"),
        )
        self.assertEqual(answer.decision, Decision.SEPARATE)

    def test_roles_use_surname_not_shared_given_name(self):
        values = feature_vector(evidence(name_a="Sergey Ivanov", name_b="Sergey Petrov"))
        self.assertEqual(values["roles_v2__surname_equal"], 0)
        reordered = feature_vector(evidence(name_a="Valentin Malykh", name_b="Malykh, Valentin"))
        self.assertEqual(reordered["roles_v2__surname_equal"], 1)

    def test_planner_uses_one_judge_and_persists_review_verdict(self):
        people = [
            Person(id="A1", name_raw="Nikolay O. Nikitin", is_itmo=True),
            Person(id="A2", name_raw="Nikolay Nikitin", is_itmo=True),
        ]
        for action in (Decision.MERGE, Decision.SEPARATE, Decision.REVIEW):
            with self.subTest(action=action):
                models = SingleModels(SingleVerdict(action, 0.8, "supplied evidence"))
                groups, report = plan_person_merges_resolved(people, {}, models=models)
                self.assertEqual(len(models.calls), 1)
                self.assertIsNone(models.calls[0][0].first_verdict)
                self.assertIsNone(models.calls[0][0].source_context)
                if action is Decision.MERGE:
                    self.assertEqual(len(groups), 1)
                    self.assertEqual(report[-1]["route"], "qwen_single")
                else:
                    self.assertEqual(groups, [])
                    self.assertEqual(set(report[0]["model_verdicts"]), {"single"})
                    self.assertEqual(report[0]["model_verdicts"]["single"]["decision"], action)
                    db = mongomock.MongoClient().db
                    review.record_held(db, report, source=review.STAGE)
                    self.assertEqual(len(review.questions(db)), int(action is Decision.REVIEW))

    def test_publication_details_reach_judge_with_positions_and_independent_paths(self):
        people = [
            Person(id="A1", name_raw="Nikolay O. Nikitin", is_itmo=True, authored=[
                Authorship(publication_id="W1", position=2, affiliation="A" * 300),
                Authorship(publication_id="W2", position=1),
            ]),
            Person(id="A2", name_raw="Nikolay Nikitin", is_itmo=True, authored=[
                Authorship(publication_id="W1", position=2),
                Authorship(publication_id="W3", position=3),
            ]),
            Person(id="C1", name_raw="Jane Smith", is_itmo=True, authored=[
                Authorship(publication_id="W2"), Authorship(publication_id="W3"),
            ]),
        ]
        models = SingleModels(SingleVerdict(Decision.REVIEW, 0.7, "ambiguous"))
        details = {work_id: {"doi": f"10.123/{work_id}", "title": "T" * 400, "year": 2025}
                   for work_id in ("W1", "W2", "W3")}

        with patch("pauk.graph.person_resolution.logistic_probability", return_value=0.5):
            plan_person_merges_resolved(people, {}, models=models, publication_details=details)

        self.assertEqual(len(models.calls), 1)
        context, pair_evidence = models.calls[0]
        source = full_payload(context, pair_evidence)["source_context"]
        self.assertEqual(source["documents_available"], 3)
        self.assertEqual(source["documents_shown"], 3)
        self.assertEqual(source["nonshared_work_collaborator_paths"], [
            {"id": "C1", "name": "Jane Smith", "a_work_ids": ["W2"], "b_work_ids": ["W3"]}
        ])
        shared = next(document for document in source["documents"] if document["id"] == "W1")
        self.assertEqual(shared["a_stored_authorships"][0]["position"], 2)
        self.assertEqual(shared["b_stored_authorships"][0]["position"], 2)
        self.assertEqual(len(shared["title"]), 180)
        self.assertEqual(len(shared["a_stored_authorships"][0]["affiliation"]), 160)
        self.assertFalse(source["publication_version_families_verified"])

        swapped = [
            people[0].model_copy(update={"authored": people[1].authored}),
            people[1].model_copy(update={"authored": people[0].authored}),
            people[2],
        ]
        reversed_models = SingleModels(SingleVerdict(Decision.REVIEW, 0.7, "ambiguous"))
        with patch("pauk.graph.person_resolution.logistic_probability", return_value=0.5):
            plan_person_merges_resolved(swapped, {}, models=reversed_models, publication_details=details)
        reversed_source = reversed_models.calls[0][0].source_context
        self.assertEqual(reversed_source["nonshared_work_collaborator_paths"], [
            {"id": "C1", "name": "Jane Smith", "a_work_ids": ["W3"], "b_work_ids": ["W2"]}
        ])
        self.assertEqual(
            {doc["id"] for doc in source["documents"]},
            {doc["id"] for doc in reversed_source["documents"]},
        )

    def test_source_document_selection_is_bounded(self):
        people = [
            Person(id="A1", name_raw="Nikolay O. Nikitin", is_itmo=True,
                   authored=[Authorship(publication_id=f"W{i}") for i in range(30)]),
            Person(id="A2", name_raw="Nikolay Nikitin", is_itmo=True,
                   authored=[Authorship(publication_id=f"W{i}") for i in range(30, 60)]),
        ]
        details = {f"W{i}": {"title": "T" * 400} for i in range(60)}
        models = SingleModels(SingleVerdict(Decision.REVIEW, 0.7, "ambiguous"))

        with patch("pauk.graph.person_resolution.logistic_probability", return_value=0.5):
            plan_person_merges_resolved(people, {}, models=models, publication_details=details)

        source = models.calls[0][0].source_context
        self.assertEqual(source["documents_available"], 60)
        self.assertEqual(source["documents_shown"], 4)
        self.assertTrue(all(len(document["title"]) <= 180 for document in source["documents"]))

    def test_collaborator_paths_only_reference_shown_documents(self):
        shared = [f"W{i}" for i in range(3)]
        people = [
            Person(id="A1", name_raw="Nikolay O. Nikitin", is_itmo=True,
                   authored=[Authorship(publication_id=work) for work in
                             shared + [f"A{i}" for i in range(6)]]),
            Person(id="A2", name_raw="Nikolay Nikitin", is_itmo=True,
                   authored=[Authorship(publication_id=work) for work in
                             shared + [f"B{i}" for i in range(6)]]),
            *[
                Person(id=f"C{i}", name_raw=f"Coauthor {i}", is_itmo=True,
                       authored=[Authorship(publication_id=f"A{i+2}"),
                                 Authorship(publication_id=f"B{i+2}")])
                for i in range(3)
            ],
        ]
        people[2].authored.append(Authorship(publication_id="A5"))
        details = {work: {"title": "Paper"} for person in people for work in
                   (authorship.publication_id for authorship in person.authored)}
        models = SingleModels(SingleVerdict(Decision.REVIEW, 0.7, "ambiguous"))

        with patch("pauk.graph.person_resolution.logistic_probability", return_value=0.5):
            plan_person_merges_resolved(people, {}, models=models, publication_details=details)

        context = next(context for context, pair in models.calls
                       if {pair.person_a, pair.person_b} == {"A1", "A2"})
        source = context.source_context
        shown = {document["id"] for document in source["documents"]}
        self.assertLessEqual(source["documents_shown"], 10)
        self.assertEqual(source["collaborators_available"], 3)
        self.assertLess(source["collaborators_shown"], 3)
        for collaborator in source["nonshared_work_collaborator_paths"]:
            self.assertTrue(collaborator["a_work_ids"])
            self.assertTrue(collaborator["b_work_ids"])
            self.assertTrue(set(collaborator["a_work_ids"] + collaborator["b_work_ids"]) <= shown)

    def test_the_report_names_the_model_that_decided(self):
        people = [
            Person(id="A1", name_raw="Nikolay O. Nikitin", is_itmo=True),
            Person(id="A2", name_raw="Nikolay Nikitin", is_itmo=True),
        ]
        models = SingleModels(SingleVerdict(Decision.REVIEW, 0.8, "supplied evidence"))
        models.model = "claude-cli/claude-haiku-5-5"

        _, report = plan_person_merges_resolved(people, {}, models=models)

        self.assertEqual(report[0]["model"], "claude-cli/claude-haiku-5-5")

    def test_unavailable_single_model_leaves_review_not_a_fake_vote(self):
        people = [
            Person(id="A1", name_raw="Nikolay O. Nikitin", is_itmo=True),
            Person(id="A2", name_raw="Nikolay Nikitin", is_itmo=True),
        ]
        groups, report = plan_person_merges_resolved(people, {}, models=SingleModels(None))
        self.assertEqual(groups, [])
        self.assertEqual(report[0]["model_verdicts"], {"single": None})
        self.assertEqual(report[0]["status"], "held")

    def test_high_probability_namesake_uses_judge_and_waits_if_unavailable(self):
        people = [
            Person(id="A1", name_raw="Sergey Makarov", is_itmo=True),
            Person(id="A2", name_raw="Sergey Makarov", is_itmo=True),
        ]
        models = SingleModels(None)
        with patch("pauk.graph.person_resolution.logistic_probability", return_value=0.999):
            groups, report = plan_person_merges_resolved(people, {}, models=models)
        self.assertEqual(len(models.calls), 1)
        self.assertEqual(groups, [])
        self.assertEqual(report[0]["status"], "held")
        db = mongomock.MongoClient().db
        review.record_held(db, report, source=review.STAGE)
        self.assertEqual(len(review.questions(db)), 1)

    def test_joint_work_only_reaches_judge_and_waits_if_unavailable(self):
        people = [
            Person(id="A1", name_raw="Huadong Wang", is_itmo=True, authored=[{"publication_id": "W1"}]),
            Person(id="A2", name_raw="Huadong Wang", is_itmo=True, authored=[{"publication_id": "W1"}]),
            Person(id="A3", name_raw="Jane Smith", is_itmo=True, authored=[{"publication_id": "W1"}]),
        ]
        models = SingleModels(None)
        with patch("pauk.graph.person_resolution.logistic_probability", return_value=0.999):
            groups, report = plan_person_merges_resolved(people, {}, models=models)
        self.assertEqual(len(models.calls), 1)
        _, pair = models.calls[0]
        self.assertEqual(pair.shared_publications, 1)
        self.assertEqual(pair.shared_coauthors, 0)
        self.assertEqual(pair.small_team_shared_coauthors, 0)
        self.assertEqual(groups, [])
        self.assertEqual(report[0]["status"], "held")
        db = mongomock.MongoClient().db
        review.record_held(db, report, source=review.STAGE)
        self.assertEqual(len(review.questions(db)), 1)

    def test_single_response_is_cached_across_pair_renumbering(self):
        models = ResolutionModels(
            Settings(
                openrouter_api_key="test-key", person_resolution_provider="openrouter",
                person_resolution_batch_size=1, person_resolution_concurrency=1,
            ),
            mongomock.MongoClient().db,
            "test",
        )
        context = SecondStageContext(
            7, ResearcherContext("A1", "Nikitin"), ResearcherContext("A2", "Nikitin"), "both_missing", "both_missing"
        )
        requests = []

        def respond(client, prompt, **kwargs):
            self.assertEqual(kwargs["max_tokens"], 260)
            requests.append(prompt)
            return {"id": json.loads(prompt)["id"], "decision": "review", "confidence": 0.8, "reason": "namesakes"}

        with patch("pauk.sources.OpenRouterClient.chat_json", respond):
            first = models.single_many([(context, evidence()), (replace(context, pair_id=8), evidence())])
            second = models.single_many([(replace(context, pair_id=99), evidence())])
        self.assertEqual(len(requests), 1)
        self.assertEqual(first[7], first[8])
        self.assertEqual(first[7], second[99])
        self.assertEqual(first[7].decision, Decision.REVIEW)

    def test_source_context_change_invalidates_cached_answer(self):
        models = ResolutionModels(
            Settings(openrouter_api_key="test-key", person_resolution_provider="openrouter"),
            mongomock.MongoClient().db, "test",
        )
        context = SecondStageContext(
            7, ResearcherContext("A1", "Nikitin"), ResearcherContext("A2", "Nikitin"),
            "both_missing", "both_missing",
        )
        requests = []

        def respond(client, prompt, **kwargs):
            requests.append(json.loads(prompt))
            return {"id": 7, "decision": "review", "confidence": 0.8, "reason": "uncertain"}

        with patch("pauk.sources.OpenRouterClient.chat_json", respond):
            models.single_many([(context, evidence())])
            models.single_many([(replace(context, source_context={"documents": [{"id": "W1"}]}), evidence())])

        self.assertEqual(len(requests), 2)
        self.assertNotIn("source_context", requests[0])
        self.assertEqual(requests[1]["source_context"]["documents"], [{"id": "W1"}])

    def test_actual_stage_sends_one_request_and_persists_each_action(self):
        for action in ("merge", "separate", "review"):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as directory:
                db = mongomock.MongoClient().db
                prepared, raw = PreparedStore(db, "sample"), RawStore(db, "sample")
                prepared.write_models(
                    "persons",
                    [
                        Person(id="A1", name_raw="Nikolay O. Nikitin", is_itmo=True),
                        Person(id="A2", name_raw="Nikolay Nikitin", is_itmo=True),
                    ],
                )
                config = Settings(
                    data_dir=Path(directory),
                    openrouter_api_key="test-key",
                    person_resolution_enabled=True,
                    person_resolution_provider="openrouter",
                    person_resolution_batch_size=1,
                )
                requests = []

                def respond(client, prompt, action=action, requests=requests, **kwargs):
                    payload = json.loads(prompt)
                    requests.append(payload)
                    return {"id": payload["id"], "decision": action, "confidence": 0.8, "reason": "supplied evidence"}

                with patch("pauk.sources.OpenRouterClient.chat_json", respond):
                    result = DedupStage(prepared, raw, config).run()
                self.assertEqual(len(requests), 1)
                self.assertEqual(result["dedup_merged"], int(action == "merge"))
                self.assertEqual(result["dedup_candidates"], int(action == "review"))
                questions = review.questions(db)
                self.assertEqual(len(questions), int(action == "review"))
                if questions:
                    self.assertEqual(questions[0]["evidence"]["model_verdicts"]["single"]["decision"], "review")


def answer(pair_id, decision="merge"):
    return {"id": pair_id, "decision": decision, "confidence": 0.9, "reason": "shared coauthors"}


class PairPackingTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().db
        self.calls = []

    def models(self, batch_size, api_key="test-key"):
        config = Settings(
            openrouter_api_key=api_key,
            person_resolution_provider="openrouter",
            person_resolution_model="test-model",
            person_resolution_batch_size=batch_size,
        )
        return ResolutionModels(config, self.db, "test")

    def items(self, numbers):
        return [
            (
                SecondStageContext(
                    number,
                    ResearcherContext(f"A{number}", f"Nikitin{number}"),
                    ResearcherContext(f"B{number}", f"Nikitin{number}"),
                    "both_missing",
                    "both_missing",
                ),
                evidence(person_a=f"A{number}", person_b=f"B{number}"),
            )
            for number in numbers
        ]

    def run_models(self, models, numbers, batch_reply=None):
        def respond(client, prompt, system_prompt=None, **kwargs):
            body = json.loads(prompt)
            self.calls.append((system_prompt, body))
            if system_prompt == SYSTEM_PROMPT:
                return answer(body["id"])
            ids = [pair["id"] for pair in body["pairs"]]
            return batch_reply(ids) if batch_reply else {"results": [answer(pair_id) for pair_id in reversed(ids)]}

        with patch("pauk.sources.OpenRouterClient.chat_json", respond):
            return models.single_many(self.items(numbers))

    def test_batch_size_one_sends_the_request_unchanged(self):
        verdicts = self.run_models(self.models(1), [1, 2])

        context, pair_evidence = self.items([1])[0]
        by_id = {body["id"]: (system, body) for system, body in self.calls}
        self.assertEqual(set(by_id), {1, 2})
        self.assertEqual(by_id[1], (SYSTEM_PROMPT, full_payload(context, pair_evidence)))
        self.assertEqual(len(self.calls), 2)
        self.assertEqual({verdict.decision for verdict in verdicts.values()}, {Decision.MERGE})

    def test_pairs_are_packed_and_matched_back_by_id(self):
        verdicts = self.run_models(self.models(3), [1, 2, 3, 4, 5])

        self.assertCountEqual(
            [tuple(pair["id"] for pair in body["pairs"]) for _, body in self.calls],
            [(1, 2, 3), (4, 5)],
        )
        self.assertEqual({system for system, _ in self.calls}, {BATCH_SYSTEM_PROMPT})
        self.assertEqual(sorted(verdicts), [1, 2, 3, 4, 5])
        self.assertTrue(all(verdict.decision is Decision.MERGE for verdict in verdicts.values()))

    def test_a_pair_left_out_answered_twice_or_invalid_is_asked_alone(self):
        def reply(ids):
            return {"results": [answer(1), answer(1, "separate"), answer(3, "maybe"), answer(4)]}

        verdicts = self.run_models(self.models(4), [1, 2, 3, 4], reply)

        alone = sorted(body["id"] for system, body in self.calls if system == SYSTEM_PROMPT)
        self.assertEqual(alone, [1, 2, 3])
        self.assertEqual(sorted(verdicts), [1, 2, 3, 4])

    def test_pairs_answered_by_a_batch_are_logged_with_its_batch_id(self):
        self.run_models(self.models(3), [1, 2, 3])

        records = list(self.db[LOG_COLLECTION].find())
        batch = [record for record in records if record["context"].get("pair_ids")]
        pairs = [record for record in records if "pair_id" in record["context"]]
        self.assertEqual(len(batch), 1)
        self.assertEqual(sorted(record["context"]["pair_id"] for record in pairs), [1, 2, 3])
        self.assertEqual({record["context"]["batch_id"] for record in pairs}, {batch[0]["context"]["batch_id"]})

    def test_a_batch_gets_as_much_time_as_its_pairs_would_alone(self):
        models = self.models(3)

        self.assertEqual(models._client().timeout, models.config.request_timeout * 3)

    def test_a_subscription_limit_stops_the_run_instead_of_holding_every_pair(self):
        def respond(client, prompt, system_prompt=None, **kwargs):
            raise SubscriptionLimitError("subscription limit reached: out")

        models = self.models(1)
        with patch("pauk.sources.OpenRouterClient.chat_json", respond), self.assertRaises(SubscriptionLimitError):
            models.single_many(self.items([1, 2]))

    def test_a_pair_asked_alone_has_no_batch_id(self):
        self.run_models(self.models(1), [1])

        (record,) = list(self.db[LOG_COLLECTION].find())
        self.assertNotIn("batch_id", record["context"])

    def test_a_failed_batch_is_tried_twice_and_not_asked_pair_by_pair(self):
        verdicts = self.run_models(self.models(2), [1, 2], lambda ids: None)

        self.assertEqual([system for system, _ in self.calls], [BATCH_SYSTEM_PROMPT, BATCH_SYSTEM_PROMPT])
        self.assertEqual(verdicts, {1: None, 2: None})

    def test_without_a_provider_batch_mode_still_reads_cached_batch_answers(self):
        self.run_models(self.models(2), [1, 2])
        self.calls.clear()

        verdicts = self.run_models(self.models(2, api_key=""), [1, 2])

        self.assertEqual(self.calls, [])
        self.assertTrue(all(verdict.decision is Decision.MERGE for verdict in verdicts.values()))

    def test_without_a_provider_cache_misses_do_not_need_individual_reads(self):
        config = replace(self.models(1).config, person_resolution_provider="claude:haiku", person_resolution_max_pairs=1)
        with patch("pauk.sources.llm.shutil.which", return_value=None):
            models = ResolutionModels(config, self.db, "test")
        with patch.object(models._cache, "find_one", wraps=models._cache.find_one) as lookup:
            verdicts = self.run_models(models, [1, 2])
        lookup.assert_not_called()
        self.assertEqual(verdicts, {1: None, 2: None})
        self.assertEqual(self.calls, [])

    def test_invalid_cached_answer_counts_towards_limit(self):
        models = self.models(1)
        self.run_models(models, [1])
        models._cache.update_one({}, {"$set": {"parsed.decision": "invalid"}})
        self.calls.clear()
        limited = ResolutionModels(replace(models.config, person_resolution_max_pairs=1), self.db, "test")
        with self.assertRaises(PersonResolutionLimitExceeded):
            self.run_models(limited, [1, 2])
        self.assertEqual(self.calls, [])

    def test_batch_counts_uncached_pairs_instead_of_requests(self):
        self.run_models(self.models(2), [1, 2])
        self.calls.clear()
        models = ResolutionModels(replace(self.models(2).config, person_resolution_max_pairs=1), self.db, "test")

        with self.assertRaises(PersonResolutionLimitExceeded):
            self.run_models(models, [1, 2, 3, 4])
        self.assertEqual(self.calls, [])

        verdicts = self.run_models(models, [1, 2, 3])
        self.assertEqual([[pair["id"] for pair in body["pairs"]] for _, body in self.calls], [[3]])
        self.assertEqual(set(verdicts), {1, 2, 3})

    def test_batch_size_one_keeps_the_cache_key(self):
        models = self.models(1)
        context, pair_evidence = self.items([7])[0]
        payload = full_payload(context, pair_evidence)
        request = _Request(7, "qwen_single", SYSTEM_PROMPT, payload, 260, parse_response)
        raw = json.dumps(
            {"model": "test-model", "stage": "qwen_single", "system": SYSTEM_PROMPT, "payload": {**payload, "id": 0}},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )

        self.assertEqual(models._fingerprint(request), hashlib.sha256(raw.encode("utf-8")).hexdigest())

    def test_batch_answers_are_reused_in_batch_mode_only(self):
        self.run_models(self.models(2), [1, 2])
        self.calls.clear()
        self.run_models(self.models(2), [1, 2])
        self.assertEqual(self.calls, [])

        self.run_models(self.models(1), [1, 2])
        self.assertEqual(len(self.calls), 2)

    def test_single_answers_are_reused_in_batch_mode(self):
        self.run_models(self.models(1), [1, 2])
        self.calls.clear()

        self.run_models(self.models(2), [1, 2, 3])

        self.assertEqual([[pair["id"] for pair in body["pairs"]] for _, body in self.calls], [[3]])

    def test_split_drops_repeated_and_malformed_results(self):
        reply = {"results": [answer(1), answer(1), answer(2), {"id": "3"}, "x"]}

        self.assertEqual(sorted(split_batch_response(reply)), [2])
        self.assertEqual(split_batch_response({"results": "none"}), {})
