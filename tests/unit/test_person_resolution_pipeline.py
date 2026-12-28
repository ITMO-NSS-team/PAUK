import random
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import mongomock

from pauk.graph.person_resolution import (
    Decision,
    ModelVerdict,
    PairEvidence,
    Resolution,
    first_stage_payload,
)
from pauk.models import Person
from pauk.pipeline.person_resolution import (
    PersonResolutionLimitExceeded,
    ResolutionModels,
    _Request,
    _Result,
)
from pauk.pipeline.person_resolution_planner import (
    DIFFERENT,
    SAME,
    plan_person_merges_resolved,
)
from pauk.pipeline.stages.dedup import (
    DedupStage,
    _finalize_person_merge_groups,
    _group_conflict,
    _profiles_conflict,
)
from pauk.settings import Settings
from pauk.sources.llm import LlmConfigurationError
from pauk.storage import PreparedStore, RawStore, review


def person(person_id: str, name: str, *, orcid: str | None = None) -> Person:
    return Person(
        id=person_id,
        openalex_id=person_id,
        is_itmo=True,
        name_raw=name,
        orcid=orcid,
    )


class FakeModels:
    def __init__(self, first=None, second=None):
        self.first = first
        self.second = second
        self.first_calls = []
        self.second_calls = []

    def first_many(self, items):
        self.first_calls.extend(items)
        return {pair_id: self.first for pair_id, _ in items}

    def second_many(self, contexts):
        self.second_calls.extend(contexts)
        return {context.pair_id: self.second for context in contexts}


class PersonResolutionPipelineTest(unittest.TestCase):
    def setUp(self):
        self.people = [
            person("A1", "Nikolay O. Nikitin"),
            person("A2", "Nikolay Nikitin"),
        ]

    def test_unchecked_author_cannot_bridge_two_automatic_merges(self):
        people = {key: person(key, "Ivan Petrov") for key in ("A1", "A2", "A3")}
        pairs = [("A1", "A2"), ("A2", "A3")]
        groups, report = _finalize_person_merge_groups(pairs, {}, people, {}, unchecked_ids={"A2"})
        self.assertEqual(groups, [])
        self.assertEqual([row["status"] for row in report], ["held", "held"])
        groups, _ = _finalize_person_merge_groups(
            pairs, {}, people, {}, decisions={frozenset(pairs[0]): SAME}, unchecked_ids={"A2"},
        )
        self.assertEqual(len(groups), 1)
        self.assertEqual({p.id for p in (groups[0][0], *groups[0][1])}, {"A1", "A2"})

    def test_two_positive_models_merge_the_pair(self):
        models = FakeModels(
            ModelVerdict(True, 0.9, "compatible names"),
            ModelVerdict(True, 0.85, "corroborated identity"),
        )

        groups, report = plan_person_merges_resolved(self.people, {}, models=models)

        self.assertEqual(len(groups), 1)
        self.assertEqual({groups[0][0].id, groups[0][1][0].id}, {"A1", "A2"})
        self.assertEqual(report[-1]["status"], "merged")
        self.assertEqual(report[-1]["route"], "qwen_second_merge")
        self.assertEqual(report[-1]["rules"], ["qwen_second_merge"])
        self.assertEqual(len(models.first_calls), 1)
        self.assertEqual(len(models.second_calls), 1)

    def test_two_positive_models_cannot_merge_weak_namesakes_with_disjoint_emails(self):
        people = [person("A1", "Ivan Petrov"), person("A2", "Ivan Petrov")]
        people[0].email, people[1].email = "one@itmo.ru", "two@itmo.ru"
        people[0].department_ids = ["D"]
        people[1].department_ids = ["D"]
        models = FakeModels(ModelVerdict(True, 0.99, "same name"), ModelVerdict(True, 0.99, "same department"))

        groups, report = plan_person_merges_resolved(people, {}, models=models)

        self.assertEqual(groups, [])
        self.assertEqual(report[0]["status"], "held")
        self.assertEqual(report[0]["route"], "weak_contact_review")

    def test_matching_orcid_can_merge_despite_disjoint_emails(self):
        people = [
            person("A1", "Ivan Petrov", orcid="0000-0002-1825-0097"),
            person("A2", "Ivan Petrov", orcid="0000-0002-1825-0097"),
        ]
        people[0].email, people[1].email = "one@itmo.ru", "two@itmo.ru"

        groups, report = plan_person_merges_resolved(people, {}, models=FakeModels())

        self.assertEqual(len(groups), 1)
        self.assertEqual(report[-1]["status"], "merged")

    def test_two_negative_verdicts_separate_without_review(self):
        models = FakeModels(ModelVerdict(False, 0.8), ModelVerdict(False, 0.8))

        groups, report = plan_person_merges_resolved(self.people, {}, models=models)

        self.assertEqual(groups, [])
        self.assertEqual(len(report), 1)
        self.assertEqual(report[0]["status"], "separate")
        self.assertEqual(report[0]["route"], "qwen_second_separate")
        self.assertFalse(report[0]["model_verdicts"]["first"]["duplicate"])
        self.assertFalse(report[0]["model_verdicts"]["second"]["duplicate"])
        self.assertEqual(len(models.second_calls), 1)
        self.assertFalse(models.second_calls[0].as_payload()["first_stage"]["same_person"])

    def test_second_model_rejection_requires_review_after_positive_first(self):
        models = FakeModels(
            ModelVerdict(True, 0.8, "possible duplicate"),
            ModelVerdict(False, 0.8, "different people"),
        )

        groups, report = plan_person_merges_resolved(self.people, {}, models=models)

        self.assertEqual(groups, [])
        self.assertEqual(report[0]["status"], "held")
        self.assertEqual(report[0]["route"], "qwen_disagreement")
        self.assertEqual(report[0]["input_route"], "qwen_first")
        self.assertEqual(report[0]["model_verdicts"]["first"]["duplicate"], True)
        self.assertEqual(report[0]["model_verdicts"]["first"]["reason"], "possible duplicate")
        self.assertEqual(report[0]["model_verdicts"]["second"]["duplicate"], False)
        self.assertEqual(report[0]["model_verdicts"]["second"]["reason"], "different people")
        self.assertEqual(len(models.second_calls), 1)

    def test_negative_then_positive_requires_review(self):
        models = FakeModels(ModelVerdict(False, 0.9), ModelVerdict(True, 0.9))
        groups, report = plan_person_merges_resolved(self.people, {}, models=models)
        self.assertEqual(groups, [])
        self.assertEqual(report[0]["route"], "qwen_disagreement")

    def test_model_failure_is_safe_and_reviewable(self):
        groups, report = plan_person_merges_resolved(self.people, {}, models=FakeModels())

        self.assertEqual(groups, [])
        self.assertEqual(report[0]["held_because"], ["first model unavailable"])

    def test_second_model_failure_is_safe_and_reviewable(self):
        groups, report = plan_person_merges_resolved(
            self.people,
            {},
            models=FakeModels(ModelVerdict(True, 0.8, "possible duplicate")),
        )

        self.assertEqual(groups, [])
        self.assertEqual(report[0]["held_because"], ["second model unavailable"])
        self.assertEqual(report[0]["model_verdicts"]["first"]["reason"], "possible duplicate")
        self.assertIsNone(report[0]["model_verdicts"]["second"])

    def test_a_human_merge_answer_skips_both_models(self):
        models = FakeModels()

        groups, report = plan_person_merges_resolved(
            self.people,
            {},
            decisions={frozenset(("A1", "A2")): SAME},
            models=models,
        )

        self.assertEqual(len(groups), 1)
        self.assertEqual(report[-1]["rules"], ["manual"])
        self.assertEqual(models.first_calls, [])

    def test_a_human_separate_answer_blocks_and_flags_a_new_merge(self):
        models = FakeModels(
            ModelVerdict(True, 1.0),
            ModelVerdict(True, 1.0),
        )

        groups, report = plan_person_merges_resolved(
            self.people,
            {},
            decisions={frozenset(("A1", "A2")): DIFFERENT},
            models=models,
        )

        self.assertEqual(groups, [])
        self.assertEqual(report[0]["status"], "disputed")
        self.assertEqual(report[0]["rule"], "qwen_second_merge")
        self.assertEqual(len(models.first_calls), 1)
        self.assertEqual(len(models.second_calls), 1)

    def test_a_human_separate_answer_is_not_queued_again_when_models_agree(self):
        models = FakeModels(ModelVerdict(False, 1.0, "different people"))

        groups, report = plan_person_merges_resolved(
            self.people,
            {},
            decisions={frozenset(("A1", "A2")): DIFFERENT},
            models=models,
        )

        self.assertEqual((groups, report), ([], []))

    def test_a_transitive_component_cannot_bypass_a_human_separate_answer(self):
        people = [
            person("A1", "Nikolay Nikitin"),
            person("A2", "Nikolay O. Nikitin"),
            person("A3", "N. O. Nikitin"),
        ]

        groups, report = plan_person_merges_resolved(
            people,
            {},
            decisions={
                frozenset(("A1", "A2")): SAME,
                frozenset(("A2", "A3")): SAME,
                frozenset(("A1", "A3")): DIFFERENT,
            },
            models=FakeModels(),
        )

        self.assertEqual(groups, [])
        conflict = next(row for row in report if row.get("route") == "manual_conflict")
        self.assertEqual(conflict["status"], "held")
        self.assertEqual(conflict["persons"], ["A1", "A2", "A3"])
        self.assertEqual(conflict["manual_conflicts"], [["A1", "A3"]])

    def test_conflicted_component_keeps_exact_orcid_subgroups(self):
        people = [
            person("A1", "Sergey Makarov", orcid="0000-0002-1825-0097"),
            person("A2", "S. Makarov", orcid="0000-0002-1825-0097"),
            person("B", "Sergey Makarov"),
            person("C1", "Sergey Makarov", orcid="0000-0001-5109-3700"),
            person("C2", "S. Makarov", orcid="0000-0001-5109-3700"),
        ]

        groups, report = plan_person_merges_resolved(
            people,
            {
                "A1": "0000-0002-1825-0097",
                "A2": "0000-0002-1825-0097",
                "B": None,
                "C1": "0000-0001-5109-3700",
                "C2": "0000-0001-5109-3700",
            },
            decisions={
                frozenset(("A2", "B")): SAME,
                frozenset(("B", "C1")): SAME,
            },
            models=FakeModels(),
        )

        folded = [{group[0].id, *(duplicate.id for duplicate in group[1])} for group in groups]
        self.assertCountEqual(folded, [{"A1", "A2"}, {"C1", "C2"}])
        self.assertEqual(
            {row["person_a"]: row["route"] for row in report if row["status"] == "merged"},
            {"A2": "same_orcid", "C2": "same_orcid"},
        )
        conflict = next(row for row in report if row.get("route") == "component_conflict")
        self.assertEqual(conflict["persons"], ["A1", "B", "C1"])
        self.assertEqual(conflict["held_because"], ["group spans 2 distinct ORCID values"])


class ConflictedComponentPartitionTest(unittest.TestCase):
    def test_an_empty_identity_is_absent_rather_than_a_second_value(self):
        # An empty string used to count as an identity of its own while the
        # partitioner read the same field as absent. The record kept landing
        # back in the bucket it was supposed to leave, and the stage died of
        # a RecursionError instead of folding two obvious duplicates.
        people = [
            person("A1", "Sergey Makarov", orcid="0000-0002-1825-0097"),
            person("A2", "S. Makarov", orcid=""),
        ]
        people[0].email = "makarov@itmo.ru"
        people[1].email = ""
        pairs = [("A1", "A2")]

        groups, report = _finalize_person_merge_groups(
            pairs,
            {frozenset(pairs[0]): "qwen_second_merge"},
            {value.id: value for value in people},
            {value.id: value.orcid for value in people},
        )

        folded = [{group[0].id, *(duplicate.id for duplicate in group[1])} for group in groups]
        self.assertEqual(folded, [{"A1", "A2"}])
        self.assertFalse([row for row in report if row["status"] == "held"])

    def test_identityless_records_follow_the_unique_nearest_identity(self):
        people = [
            person("A1", "Sergey Makarov", orcid="0000-0002-1825-0097"),
            person("A2", "S. Makarov", orcid="0000-0002-1825-0097"),
            person("X", "Sergey Makarov"),
            person("Y", "Sergey Makarov"),
            person("C1", "Sergey Makarov", orcid="0000-0001-5109-3700"),
            person("C2", "S. Makarov", orcid="0000-0001-5109-3700"),
        ]
        pairs = [
            ("A1", "A2"),
            ("A2", "X"),
            ("X", "Y"),
            ("Y", "C1"),
            ("C1", "C2"),
        ]

        groups, report = _finalize_person_merge_groups(
            pairs,
            {frozenset(pair): "qwen_second_merge" for pair in pairs},
            {value.id: value for value in people},
            {value.id: value.orcid for value in people},
        )

        folded = [{group[0].id, *(duplicate.id for duplicate in group[1])} for group in groups]
        self.assertCountEqual(
            folded,
            [{"A1", "A2", "X"}, {"Y", "C1", "C2"}],
        )
        conflict = next(row for row in report if row.get("route") == "component_conflict")
        self.assertEqual(conflict["persons"], ["A1", "C1"])

    def test_equal_distance_identityless_record_stays_for_review(self):
        people = [
            person("A", "Sergey Makarov", orcid="0000-0002-1825-0097"),
            person("X", "Sergey Makarov"),
            person("C", "Sergey Makarov", orcid="0000-0001-5109-3700"),
        ]
        pairs = [("A", "X"), ("X", "C")]

        groups, report = _finalize_person_merge_groups(
            pairs,
            {frozenset(pair): "qwen_second_merge" for pair in pairs},
            {value.id: value for value in people},
            {value.id: value.orcid for value in people},
        )

        self.assertEqual(groups, [])
        conflict = next(row for row in report if row.get("route") == "component_conflict")
        self.assertEqual(conflict["persons"], ["A", "C", "X"])

    def test_partition_repeats_for_a_second_profile_conflict(self):
        first = person("A1", "Sergey Makarov", orcid="0000-0002-1825-0097")
        second = person("A2", "S. Makarov", orcid="0000-0002-1825-0097")
        other = person("B", "Sergey Makarov", orcid="0000-0002-1825-0097")
        first.github = "one"
        second.github = "one"
        other.github = "two"
        people = [first, second, other]
        pairs = [("A1", "A2"), ("A2", "B")]

        groups, report = _finalize_person_merge_groups(
            pairs,
            {frozenset(pair): "qwen_second_merge" for pair in pairs},
            {value.id: value for value in people},
            {value.id: value.orcid for value in people},
        )

        folded = [{group[0].id, *(duplicate.id for duplicate in group[1])} for group in groups]
        self.assertEqual(folded, [{"A1", "A2"}])
        conflict = next(row for row in report if row.get("route") == "component_conflict")
        self.assertEqual(conflict["persons"], ["A1", "B"])

    def test_staff_subgroups_survive_a_staff_conflict(self):
        people = [
            person("A1", "One"),
            person("A2", "One alt"),
            person("B", "Bridge"),
            person("C1", "Two"),
            person("C2", "Two alt"),
        ]
        pairs = [("A1", "A2"), ("A2", "B"), ("B", "C1"), ("C1", "C2")]

        groups, report = _finalize_person_merge_groups(
            pairs,
            {frozenset(pair): "qwen_second_merge" for pair in pairs},
            {value.id: value for value in people},
            {},
            {"A1": "staff-1", "A2": "staff-1", "C1": "staff-2", "C2": "staff-2"},
        )

        folded = [{group[0].id, *(duplicate.id for duplicate in group[1])} for group in groups]
        self.assertCountEqual(folded, [{"A1", "A2"}, {"C1", "C2"}])
        merged_routes = {row["person_a"]: row["route"] for row in report if row["status"] == "merged"}
        self.assertEqual(merged_routes, {"A2": "same_staff", "C2": "same_staff"})
        self.assertEqual(report[-1]["persons"], ["A1", "B", "C1"])
        self.assertEqual(report[-1]["route"], "component_conflict")

    def test_exact_identifier_does_not_override_another_profile_conflict(self):
        first = person("A1", "Sergey Makarov", orcid="0000-0002-1825-0097")
        second = person("A2", "S. Makarov", orcid="0000-0002-1825-0097")
        other = person("C", "Sergey Makarov", orcid="0000-0001-5109-3700")
        first.github = "first"
        second.github = "second"
        pairs = [("A1", "A2"), ("A2", "C")]

        groups, report = _finalize_person_merge_groups(
            pairs,
            {frozenset(pair): "manual" for pair in pairs},
            {value.id: value for value in (first, second, other)},
            {"A1": "0000-0002-1825-0097", "A2": "0000-0002-1825-0097", "C": "0000-0001-5109-3700"},
        )

        self.assertEqual(groups, [])
        self.assertEqual(report[-1]["persons"], ["A1", "A2", "C"])

    def test_different_primary_emails_are_not_a_pair_or_group_veto(self):
        first = person("A1", "Sergey Makarov")
        second = person("A2", "Sergey Makarov")
        first.email = "old@example.org"
        first.emails = ["old@example.org", "shared@example.org"]
        second.email = "new@example.org"
        second.emails = ["new@example.org", "shared@example.org"]
        by_id = {value.id: value for value in (first, second)}

        self.assertFalse(_profiles_conflict(first, second))
        self.assertIsNone(_group_conflict(["A1", "A2"], by_id, {}))

    def test_disjoint_addresses_are_not_a_hard_veto_but_not_a_merge_reason(self):
        first = person("A1", "Sergey Makarov")
        second = person("A2", "Sergey Makarov")
        first.email, first.emails = "old@example.org", ["old@example.org"]
        second.email, second.emails = "new@example.org", ["new@example.org"]
        by_id = {value.id: value for value in (first, second)}

        self.assertFalse(_profiles_conflict(first, second))
        self.assertIsNone(_group_conflict(["A1", "A2"], by_id, {}))
        groups, _report = _finalize_person_merge_groups(
            [("A1", "A2")], {frozenset(("A1", "A2")): "qwen_merge"}, by_id, {},
        )
        self.assertEqual(len(groups), 1)
        self.assertEqual({groups[0][0].id, *(value.id for value in groups[0][1])}, {"A1", "A2"})

    def test_email_bridge_preserves_a_verified_orcid_subgroup(self):
        first = person("A1", "Ivan Petrov", orcid="0000-0002-1825-0097")
        middle = person("A2", "Ivan Petrov", orcid="0000-0002-1825-0097")
        third = person("A3", "Ivan Petrov")
        first.email, third.email = "one@itmo.ru", "two@itmo.ru"
        groups, report = _finalize_person_merge_groups(
            [("A1", "A2"), ("A2", "A3")],
            {frozenset(("A1", "A2")): "same_orcid", frozenset(("A2", "A3")): "same_name"},
            {value.id: value for value in (first, middle, third)},
            {"A1": first.orcid, "A2": middle.orcid},
        )

        self.assertEqual(len(groups), 1)
        self.assertEqual({groups[0][0].id, groups[0][1][0].id}, {"A1", "A2"})
        self.assertTrue(any(row.get("route") == "component_conflict" for row in report))

    def test_hard_identifier_conflict_precedes_email_ambiguity(self):
        first = person("A1", "Ivan Petrov", orcid="0000-0002-1825-0097")
        middle = person("A2", "Ivan Petrov", orcid="0000-0002-1825-0097")
        third = person("A3", "Ivan Petrov", orcid="0000-0001-5109-3700")
        first.email, third.email = "one@itmo.ru", "two@itmo.ru"
        groups, report = _finalize_person_merge_groups(
            [("A1", "A2"), ("A2", "A3")],
            {frozenset(("A1", "A2")): "same_orcid", frozenset(("A2", "A3")): "manual"},
            {value.id: value for value in (first, middle, third)},
            {"A1": first.orcid, "A2": middle.orcid, "A3": third.orcid},
        )

        self.assertEqual(len(groups), 1)
        self.assertEqual({groups[0][0].id, groups[0][1][0].id}, {"A1", "A2"})
        self.assertTrue(any("ORCID" in row.get("reason", "") for row in report))

    def test_contact_ambiguity_does_not_discard_strong_identifier_fold(self):
        first = person("A1", "Ivan Petrov", orcid="0000-0002-1825-0097")
        middle = person("A2", "Ivan Petrov", orcid="0000-0002-1825-0097")
        third = person("A3", "Ivan Petrov")
        first.email, middle.email, third.email = "one@itmo.ru", "three@itmo.ru", "two@itmo.ru"
        groups, _report = _finalize_person_merge_groups(
            [("A1", "A2"), ("A2", "A3")],
            {frozenset(("A1", "A2")): "same_orcid", frozenset(("A2", "A3")): "name_variant"},
            {value.id: value for value in (first, middle, third)},
            {"A1": first.orcid, "A2": middle.orcid},
        )

        self.assertEqual(len(groups), 1)
        self.assertEqual({groups[0][0].id, groups[0][1][0].id}, {"A1", "A2"})

    def test_transitive_confirmed_identity_overrides_email_ambiguity(self):
        people = [person(f"A{i}", "Ivan Petrov") for i in range(1, 4)]
        for index, value in enumerate(people):
            value.email = f"mail-{index}@itmo.ru"
        by_id = {value.id: value for value in people}
        pairs = [("A1", "A2"), ("A2", "A3")]

        manual_groups, _ = _finalize_person_merge_groups(
            pairs,
            {frozenset(pair): "manual" for pair in pairs},
            by_id,
            {},
            decisions={frozenset(pair): SAME for pair in pairs},
        )
        self.assertEqual(len(manual_groups), 1)
        self.assertEqual({manual_groups[0][0].id, *(value.id for value in manual_groups[0][1])}, set(by_id))

        by_id["A1"].orcid = by_id["A2"].orcid = "0000-0002-1825-0097"
        strong_groups, _ = _finalize_person_merge_groups(
            pairs,
            {frozenset(pairs[0]): "same_orcid", frozenset(pairs[1]): "same_staff"},
            by_id,
            {"A1": by_id["A1"].orcid, "A2": by_id["A2"].orcid},
            {"A2": "staff-1", "A3": "staff-1"},
        )
        self.assertEqual(len(strong_groups), 1)
        self.assertEqual({strong_groups[0][0].id, *(value.id for value in strong_groups[0][1])}, set(by_id))

    def test_other_profile_identifier_conflicts_remain_hard_vetoes(self):
        first = person("A1", "Sergey Makarov")
        second = person("A2", "Sergey Makarov")
        first.email, second.email = "old@example.org", "new@example.org"
        for field in ("github", "google_scholar"):
            with self.subTest(field=field):
                setattr(first, field, "one")
                setattr(second, field, "two")
                self.assertTrue(_profiles_conflict(first, second))
                self.assertEqual(_group_conflict(["A1", "A2"], {"A1": first, "A2": second}, {}),
                                 (field, {"one", "two"}))
                setattr(first, field, None)
                setattr(second, field, None)

    def test_partition_is_independent_of_pair_order(self):
        people = [
            person("A1", "One", orcid="0000-0002-1825-0097"),
            person("A2", "One alt", orcid="0000-0002-1825-0097"),
            person("B", "Bridge"),
            person("C1", "Two", orcid="0000-0001-5109-3700"),
            person("C2", "Two alt", orcid="0000-0001-5109-3700"),
        ]
        pairs = [("A1", "A2"), ("A2", "B"), ("B", "C1"), ("C1", "C2")]
        by_id = {value.id: value for value in people}
        orcids = {value.id: value.orcid for value in people}
        rules = {frozenset(pair): "qwen_second_merge" for pair in pairs}

        forward = _finalize_person_merge_groups(pairs, rules, by_id, orcids)
        reverse = _finalize_person_merge_groups(list(reversed(pairs)), rules, by_id, orcids)

        def normalized(result):
            groups, report = result
            folded = sorted(sorted([group[0].id, *(duplicate.id for duplicate in group[1])]) for group in groups)
            held = sorted(row["persons"] for row in report if row["status"] == "held")
            return folded, held

        self.assertEqual(normalized(forward), normalized(reverse))

    def test_randomized_partitions_never_emit_a_conflicting_group(self):
        randomizer = random.Random(205)
        with self.assertLogs("pauk.pipeline.stages.dedup", level="WARNING"):
            for iteration in range(250):
                people = [
                    person(
                        f"P{index}",
                        f"Person {index}",
                        orcid=(f"orcid-{randomizer.randrange(5)}" if randomizer.random() < 0.65 else None),
                    )
                    for index in range(randomizer.randrange(3, 30))
                ]
                for value in people:
                    if randomizer.random() < 0.35:
                        value.email = f"mail-{randomizer.randrange(4)}@example.org"
                    elif randomizer.random() < 0.15:
                        # An absent identity also arrives as an empty string.
                        value.email = ""
                        value.orcid = "" if randomizer.random() < 0.5 else value.orcid
                ids = [value.id for value in people]
                pairs = list(zip(ids, ids[1:], strict=False))
                pairs.extend(tuple(randomizer.sample(ids, 2)) for _ in range(randomizer.randrange(len(ids))))
                by_id = {value.id: value for value in people}
                orcids = {value.id: value.orcid for value in people}
                staff_ids = {
                    value.id: f"staff-{randomizer.randrange(5)}" for value in people if randomizer.random() < 0.45
                }

                groups, _report = _finalize_person_merge_groups(
                    pairs,
                    {frozenset(pair): "qwen_second_merge" for pair in pairs},
                    by_id,
                    orcids,
                    staff_ids,
                )

                emitted: set[str] = set()
                for canonical, duplicates in groups:
                    members = [
                        canonical.id,
                        *(duplicate.id for duplicate in duplicates),
                    ]
                    with self.subTest(iteration=iteration, members=members):
                        self.assertIsNone(_group_conflict(members, by_id, orcids, staff_ids))
                        self.assertTrue(emitted.isdisjoint(members))
                    emitted.update(members)


class DedupStageWiringTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().db
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.config = Settings(
            data_dir=Path(temporary.name),
            person_resolution_enabled=True,
        )
        self.prepared = PreparedStore(self.db, "sample")
        self.raw = RawStore(self.db, "sample")
        self.prepared.write_models(
            "persons",
            [
                person("A1", "Nikolay O. Nikitin"),
                person("A2", "Nikolay Nikitin"),
            ],
        )

    def test_missing_http_key_stops_before_budget_check_without_creating_review(self):
        self.prepared.write_models("persons", [
            person(key, name) for key, name in (("A1", "Ivan Petrov"), ("A2", "I. Petrov"), ("A3", "Ivan P. Petrov"))
        ])
        config = replace(self.config, openrouter_api_key="", person_resolution_provider="openrouter",
                         person_resolution_max_pairs=1)
        with (
            patch("pauk.graph.person_resolution.logistic_probability", return_value=0.5),
            patch("pauk.sources.OpenRouterClient.chat_json") as chat,
            self.assertRaisesRegex(LlmConfigurationError, "OPENROUTER_API_KEY"),
        ):
            DedupStage(self.prepared, self.raw, config).run()
        chat.assert_not_called()
        self.assertEqual(self.db.persons.count_documents({}), 3)
        self.assertEqual(review.questions(self.db), [])

    @patch("pauk.pipeline.person_resolution.ResolutionModels")
    def test_pipeline_uses_the_resolver_and_merges_two_positive_verdicts(self, model_factory):
        model_factory.return_value = FakeModels(ModelVerdict(True, 0.9), ModelVerdict(True, 0.9))

        result = DedupStage(self.prepared, self.raw, self.config).run()

        self.assertEqual(result["dedup_merged"], 1)
        self.assertEqual(review.questions(self.db), [])

    @patch("pauk.pipeline.person_resolution.ResolutionModels")
    def test_pipeline_accepts_a_rejected_pair_without_review(self, model_factory):
        model_factory.return_value = FakeModels(ModelVerdict(False, 0.9, "different people"), ModelVerdict(False, 0.9))

        result = DedupStage(self.prepared, self.raw, self.config).run()

        self.assertEqual(result["dedup_merged"], 0)
        self.assertEqual(result["dedup_candidates"], 0)
        self.assertEqual(review.questions(self.db), [])

    def _assert_pipeline_persists_disagreement(self, first):
        self.assertEqual(review.questions(self.db), [])
        with patch("pauk.pipeline.person_resolution.ResolutionModels") as model_factory:
            model_factory.return_value = FakeModels(
                ModelVerdict(first, 0.9, "first reason"), ModelVerdict(not first, 0.8, "second reason")
            )
            result = DedupStage(self.prepared, self.raw, self.config).run()
        self.assertEqual(result["dedup_merged"], 0)
        (question,) = review.questions(self.db)
        evidence = question["evidence"]
        self.assertEqual(evidence["input_route"], "qwen_first")
        self.assertEqual(evidence["model_verdicts"]["first"]["duplicate"], first)
        self.assertEqual(evidence["model_verdicts"]["second"]["duplicate"], not first)
        self.assertEqual(evidence["model_verdicts"]["first"]["reason"], "first reason")
        self.assertEqual(evidence["model_verdicts"]["second"]["reason"], "second reason")
        self.assertEqual(evidence["model_verdicts"]["first"]["confidence"], 0.9)
        self.assertEqual(evidence["model_verdicts"]["second"]["confidence"], 0.8)

    def test_pipeline_persists_negative_then_positive_for_review(self):
        self._assert_pipeline_persists_disagreement(False)

    def test_pipeline_persists_positive_then_negative_for_review(self):
        self._assert_pipeline_persists_disagreement(True)

    def test_budget_exception_keeps_people_and_does_not_fill_the_review_queue(self):
        self.prepared.write_models("persons", [
            person("A1", "Ivan Petrov"), person("A2", "I. Petrov"), person("A3", "Ivan P. Petrov"),
        ])
        config = replace(self.config, openrouter_api_key="test-key", person_resolution_provider="openrouter",
                         person_resolution_max_pairs=1)
        route = Resolution(Decision.FIRST_MODEL, "qwen_first", 0.5)
        with (
            patch("pauk.pipeline.person_resolution_planner.resolve_pair", return_value=route),
            patch("pauk.sources.OpenRouterClient.chat_json") as chat,
            self.assertRaises(PersonResolutionLimitExceeded),
        ):
            DedupStage(self.prepared, self.raw, config).run()

        chat.assert_not_called()
        self.assertEqual(self.db.persons.count_documents({}), 3)
        self.assertEqual(review.questions(self.db), [])

    def test_conflicting_orcid_never_reaches_a_model_or_queue(self):
        people = [
            person("A1", "Ivan Petrov", orcid="0000-0002-1825-0097"),
            person("A2", "Ivan Petrov", orcid="0000-0001-5109-3700"),
        ]
        models = FakeModels(
            ModelVerdict(True, 1.0),
            ModelVerdict(True, 1.0),
        )

        groups, report = plan_person_merges_resolved(
            people,
            {"A1": "0000-0002-1825-0097", "A2": "0000-0001-5109-3700"},
            models=models,
        )

        self.assertEqual(groups, [])
        self.assertEqual(len(report), 1)
        self.assertEqual(report[0]["status"], "separate")
        self.assertEqual(report[0]["reason"], "conflicting ORCID")
        self.assertEqual(models.first_calls, [])


class ResolverCacheTest(unittest.TestCase):
    """A stored verdict has to survive renumbering: merges upstream shift
    every pair number, and the verdict is about the two people, not about
    the number they were handed this run."""

    def setUp(self):
        self.config = Settings(
            openrouter_api_key="test-key", person_resolution_provider="openrouter", person_resolution_batch_size=1
        )
        self.db = mongomock.MongoClient()["pauk_test"]
        self.models = ResolutionModels(self.config, self.db, "sample")

    def evidence(self):
        return PairEvidence(
            person_a="A1",
            name_a="Ivan Petrov",
            person_b="A2",
            name_b="I. Petrov",
        )

    def answer(self, pair_id):
        return {"results": [{"id": pair_id, "duplicate": True, "confidence": 0.9, "reason": "same person"}]}

    def test_a_verdict_stored_under_one_number_answers_another(self):
        calls = []

        def chat_json(self_client, prompt, **kwargs):
            calls.append(prompt)
            return {"results": [{"id": 7, "duplicate": True, "confidence": 0.9, "reason": "same"}]}

        with patch("pauk.sources.OpenRouterClient.chat_json", chat_json, create=True):
            first = self.models.first_many([(7, self.evidence())])
            second = self.models.first_many([(4210, self.evidence())])

        self.assertTrue(first[7].duplicate)
        self.assertTrue(second[4210].duplicate)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.db["llm_person_resolution_cache"].count_documents({}), 1)

    def test_at_limit_after_cache_hits_and_above_limit_make_only_allowed_calls(self):
        config = replace(self.config, person_resolution_max_pairs=1)
        models = ResolutionModels(config, self.db, "sample")
        first = self.evidence()
        other = replace(first, person_b="B2", name_b="Aleksandr Petrov")
        third = replace(first, person_b="C2", name_b="Alexey Petrov")
        with patch("pauk.sources.OpenRouterClient.chat_json", return_value=self.answer(1)) as chat:
            self.assertTrue(models.first_many([(1, first)])[1].duplicate)

        with patch("pauk.sources.OpenRouterClient.chat_json") as chat:
            with self.assertRaises(PersonResolutionLimitExceeded) as caught:
                models.first_many([(8, first), (9, other), (10, third)])
            chat.assert_not_called()
        self.assertEqual(caught.exception.pending, 2)
        self.assertEqual(caught.exception.limit, 1)
        self.assertEqual(caught.exception.cached, 1)
        self.assertEqual(self.db.llm_logs_person_resolution.count_documents({}), 1)

        with patch("pauk.sources.OpenRouterClient.chat_json", return_value=self.answer(9)) as chat:
            result = models.first_many([(8, first), (9, other)])
            chat.assert_called_once()
        self.assertTrue(result[8].duplicate)
        self.assertTrue(result[9].duplicate)

        cached = ResolutionModels(config, self.db, "sample", cache_only=True)
        with patch("pauk.sources.OpenRouterClient.chat_json") as chat:
            result = cached.first_many([(21, first), (22, third), (23, replace(third, person_b="D2", name_b="Andrey Petrov"))])
            chat.assert_not_called()
        self.assertTrue(result[21].duplicate)
        self.assertIsNone(result[22])
        self.assertIsNone(result[23])

    def test_the_key_still_separates_different_people(self):
        other = PairEvidence(person_a="B1", name_a="Anna Volkova", person_b="B2", name_b="A. Volkova")
        keys = {
            self.models._fingerprint(request)
            for request in (
                _Request(1, "qwen_first", "sys", first_stage_payload(1, self.evidence()), 160, None),
                _Request(2, "qwen_first", "sys", first_stage_payload(2, other), 160, None),
            )
        }

        self.assertEqual(len(keys), 2)

    def test_cache_only_reuses_hits_without_requesting_or_logging_misses(self):
        calls = []

        def chat_json(self_client, prompt, **kwargs):
            calls.append(prompt)
            return self.answer(7)

        with patch("pauk.sources.OpenRouterClient.chat_json", chat_json, create=True):
            stored = self.models.first_many([(7, self.evidence())])
        logs_before = self.db["llm_logs_person_resolution"].count_documents({})
        cache_only = ResolutionModels(self.config, self.db, "migration", cache_only=True)
        other = PairEvidence(person_a="B1", name_a="Anna Volkova", person_b="B2", name_b="A. Volkova")

        with patch(
            "pauk.sources.OpenRouterClient.chat_json",
            side_effect=AssertionError("cache-only resolution made an external request"),
        ):
            hit = cache_only.first_many([(19, self.evidence())])
            miss = cache_only.first_many([(20, other)])

        self.assertTrue(stored[7].duplicate)
        self.assertTrue(hit[19].duplicate)
        self.assertIsNone(miss[20])
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            self.db["llm_logs_person_resolution"].count_documents({}),
            logs_before,
        )


class ResolverBatchingTest(unittest.TestCase):
    """The pool is fed in blocks, so every request must still be answered
    and counted exactly once across block boundaries."""

    def models(self, workers):
        config = Settings(
            openrouter_api_key="test-key",
            person_resolution_concurrency=workers,
            person_resolution_provider="openrouter",
            person_resolution_batch_size=1,
        )
        db = mongomock.MongoClient()["pauk_test"]
        return ResolutionModels(config, db, "sample")

    def evidence(self, number):
        return PairEvidence(
            person_a=f"A{number}",
            name_a=f"Ivan Petrov{number}",
            person_b=f"B{number}",
            name_b=f"I. Petrov{number}",
        )

    def test_an_interrupt_drops_the_rest_of_the_block(self):
        # The pool waits for everything it has queued, so without cancelling
        # the pending futures Ctrl-C still pays for the whole block.
        models = self.models(workers=1)
        items = [(number, self.evidence(number)) for number in range(8)]
        started = []

        def invoke(request):
            started.append(request.pair_id)
            raise KeyboardInterrupt

        with (
            patch.object(ResolutionModels, "_invoke", side_effect=invoke, autospec=False),
            self.assertRaises(KeyboardInterrupt),
        ):
            models.first_many(items)

        self.assertLess(len(started), len(items))

    def test_every_pair_is_answered_across_several_blocks(self):
        models = self.models(workers=2)
        items = [(number, self.evidence(number)) for number in range(30)]
        seen = []

        def invoke(request):
            seen.append(request.pair_id)
            return _Result(request, ModelVerdict(True, 0.9, "same"), None, None, None, None, False)

        with patch.object(ResolutionModels, "_invoke", side_effect=invoke, autospec=False):
            verdicts = models.first_many(items)

        self.assertEqual(sorted(verdicts), [number for number, _ in items])
        self.assertEqual(sorted(seen), [number for number, _ in items])
        self.assertTrue(all(verdict.duplicate for verdict in verdicts.values()))


if __name__ == "__main__":
    unittest.main()
