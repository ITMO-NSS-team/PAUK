import unittest
from datetime import UTC, datetime
from unittest.mock import patch

import mongomock

from pauk.storage import review


def held_pair(a="A1", b="A2", because="identical name with nothing corroborating it"):
    """One held row in the shape plan_person_merges actually produces."""
    return {"status": "held",
            "person_a": a, "name_a": "A. V. Yulin",
            "person_b": b, "name_b": "A. V. Yulin",
            "shared_coauthors": 0, "shared_departments": 0,
            "shared_fields": ["Physics and Astronomy"],
            "held_because": [because]}


def held_group(members=("A1", "A2", "A3"), because="group spans 2 distinct ORCID values"):
    """A group the rules refused whole. A different shape, same report."""
    return {"status": "held", "persons": sorted(members),
            "names": ["Andrey Bogdanov"] * len(members),
            "held_because": [because]}


class QuestionIdTest(unittest.TestCase):
    def test_the_same_pair_either_way_round_is_one_question(self):
        # The queue is fed by a run that has no reason to order a pair the
        # way the last one did; mirrored duplicates would each need
        # answering, and answering one would not settle the other.
        self.assertEqual(review.question_id(review.PAIR, ["A2", "A1"]),
                         review.question_id(review.PAIR, ["A1", "A2"]))

    def test_a_repeated_member_does_not_make_a_question(self):
        with self.assertRaises(review.ReviewError):
            review.question_id(review.PAIR, ["A1", "A1"])

    def test_an_unknown_kind_is_refused(self):
        with self.assertRaises(review.ReviewError):
            review.question_id("person_maybe", ["A1", "A2"])

    def test_a_group_keeps_every_member_in_its_key(self):
        key = review.question_id(review.GROUP, ["A3", "A1", "A2"])
        self.assertEqual(key, "person_group:A1:A2:A3")


class PublicationIdentityDecisionCompatibilityTest(unittest.TestCase):
    def test_historical_duplicate_identity_decision_is_separate_from_versions(self):
        db = mongomock.MongoClient().db
        db.review_pairs.insert_one({
            "_id": "publication_pair:W1:W2", "kind": "publication_pair",
            "members": ["W1", "W2"], "verdict": "different",
            "actor": "reviewer", "decided_at": datetime(2025, 1, 1, tzinfo=UTC),
        })
        aliases = {"W1": "canonical"}
        self.assertEqual(review.question_id(review.PUBLICATION, ["W2", "W1"]), "publication_pair:W1:W2")
        self.assertEqual(review.decisions(db, aliases, kinds=(review.PUBLICATION,)),
                         {frozenset({"canonical", "W2"}): review.DIFFERENT})
        self.assertEqual(review.decisions(db, aliases), {})
        self.assertEqual(review.version_decisions(db, aliases), {})
        row = review.record_verdict(db, review.PUBLICATION, ["W1", "W2"], review.SAME)
        self.assertNotIn("version_repair", row)
        self.assertEqual(review.version_decisions(db, aliases), {})


class RecordHeldTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]

    def test_only_held_rows_become_questions(self):
        review.record_held(self.db, [held_pair(), {"status": "merged", "person_a": "A9",
                                                   "person_b": "A8"}])
        self.assertEqual(review.count(self.db), 1)

    def test_auto_merge_retires_only_unanswered_pairs_that_actually_folded(self):
        review.record_held(self.db, [held_pair(), held_pair("A1", "A3"), held_pair("A1", "A4")])
        review.record_verdict(self.db, review.PAIR, ["A1", "A4"], review.SAME)
        review.record_held(self.db, [{"status": "merged", "merged_into": "A1"}],
                           aliases={"A2": "A1", "A4": "A1"})
        pending = review.questions(self.db, answered=False)
        self.assertEqual([row["members"] for row in pending], [["A1", "A3"]])
        answered = review.questions(self.db, answered=True)
        self.assertEqual(answered[0]["verdict"], review.SAME)
        self.assertNotIn("auto_resolved_at", answered[0])

    def test_a_pair_held_twice_is_one_document(self):
        # The whole reason the key is derived rather than generated: every
        # run re-examines the same pairs and refuses them again.
        review.record_held(self.db, [held_pair()])
        review.record_held(self.db, [held_pair()])
        self.assertEqual(review.count(self.db), 1)

    def test_both_shapes_of_held_row_are_stored(self):
        review.record_held(self.db, [held_pair(), held_group()])
        self.assertEqual(review.count(self.db, kind=review.PAIR), 1)
        self.assertEqual(review.count(self.db, kind=review.GROUP), 1)

    def test_the_evidence_is_kept_for_the_page_to_show(self):
        review.record_held(self.db, [held_pair()])
        (row,) = review.questions(self.db)
        self.assertEqual(row["evidence"]["shared_coauthors"], 0)
        # Names come out in the order of `members`, not of the report.
        self.assertEqual(row["evidence"]["names"], ["A. V. Yulin", "A. V. Yulin"])

    def test_a_later_run_refreshes_the_evidence(self):
        # A pair can gain a shared coauthor between runs. The conflict
        # screen compares what was known then with what is known now, so
        # the newer evidence has to land.
        review.record_held(self.db, [held_pair()])
        newer = held_pair()
        newer["shared_coauthors"] = 3
        review.record_held(self.db, [newer])
        (row,) = review.questions(self.db)
        self.assertEqual(row["evidence"]["shared_coauthors"], 3)

    def test_a_later_run_does_not_wipe_the_answer(self):
        # The run that asks again knows nothing about the person who
        # answered. Overwriting the document wholesale would lose them.
        review.record_held(self.db, [held_pair()])
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.DIFFERENT,
                              actor="user:roman", note="two different physicists")
        review.record_held(self.db, [held_pair()])
        (row,) = review.questions(self.db)
        self.assertEqual(row["verdict"], review.DIFFERENT)
        self.assertEqual(row["note"], "two different physicists")

    def test_nothing_held_writes_nothing(self):
        self.assertEqual(review.record_held(self.db, []), 0)
        self.assertEqual(review.count(self.db), 0)


class VerdictTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        review.record_held(self.db, [held_pair(), held_group()])

    def test_answering_records_who_and_why(self):
        row = review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.SAME,
                                    actor="user:roman", note="same lab")
        self.assertEqual(row["verdict"], review.SAME)
        self.assertEqual(row["actor"], "user:roman")
        self.assertIsNotNone(row["decided_at"])

    def test_an_unknown_verdict_is_refused(self):
        with self.assertRaises(review.ReviewError):
            review.record_verdict(self.db, review.PAIR, ["A1", "A2"], "probably")

    def test_a_refused_group_cannot_be_called_one_person(self):
        # It was refused because its members disagree about an identity
        # field. "All one person" would mean ignoring two ORCIDs, which the
        # merge itself refuses anyway.
        with self.assertRaises(review.ReviewError):
            review.record_verdict(self.db, review.GROUP, ["A1", "A2", "A3"], review.SAME)

    def test_a_group_can_be_left_apart(self):
        row = review.record_verdict(self.db, review.GROUP, ["A1", "A2", "A3"],
                                    review.DIFFERENT, actor="user:roman")
        self.assertEqual(row["verdict"], review.DIFFERENT)

    def test_answering_a_question_nobody_asked_still_holds(self):
        # A person may answer from the CLI about a pair the current data no
        # longer produces. The answer has to hold when it does again.
        review.record_verdict(self.db, review.PAIR, ["B1", "B2"], review.DIFFERENT)
        self.assertEqual(review.decisions(self.db)[frozenset({"B1", "B2"})],
                         review.DIFFERENT)

    def test_withdrawing_leaves_the_question_in_the_queue(self):
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.SAME)
        self.assertTrue(review.withdraw(self.db, review.PAIR, ["A1", "A2"]))
        self.assertEqual(review.count(self.db, answered=True), 0)
        self.assertEqual(review.count(self.db, answered=False), 2)

    def test_withdrawing_a_version_answer_leaves_the_question_too(self):
        # A version question says which bucket linked the pair, not why it
        # was held; that still marks it as asked by a run.
        review.record_held(self.db, [{
            "status": "held", "entity": "publication", "bucket": "PREPRINT_PUBLISHED",
            "mergeable": True, "record_a": "W1", "record_b": "W2"}])
        review.record_verdict(self.db, review.PUB_VERSION, ["W1", "W2"], review.SAME)
        self.assertTrue(review.withdraw(self.db, review.PUB_VERSION, ["W1", "W2"]))
        (row,) = self.db[review.COLLECTION].find({"kind": review.PUB_VERSION})
        self.assertNotIn("verdict", row)
        self.assertEqual(review.version_decisions(self.db), {})

    def test_applying_is_recorded_apart_from_deciding(self):
        # The two happen at different times: a pair answered before its
        # group is published has nothing to merge yet.
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.SAME)
        (row,) = review.questions(self.db, kind=review.PAIR)
        self.assertNotIn("applied_at", row)
        self.assertTrue(review.mark_applied(self.db, review.PAIR, ["A1", "A2"]))
        (row,) = review.questions(self.db, kind=review.PAIR)
        self.assertIsNotNone(row["applied_at"])

    def test_only_a_merge_can_be_marked_applied(self):
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.DIFFERENT)
        self.assertFalse(review.mark_applied(self.db, review.PAIR, ["A1", "A2"]))


class AccountChoiceTransitionsTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        review.record_account_choice(self.db, "coder42", ["A1", "A2"], "A1")

    def test_a_refusal_removes_the_previous_choice(self):
        answer = review.record_verdict(self.db, review.GITHUB, ["A1", "A2", "coder42"],
                                       review.DIFFERENT)

        self.assertNotIn("chosen", answer)
        self.assertEqual(review.github_decisions(self.db), {
            frozenset({"A1", "A2", "coder42"}): review.DIFFERENT,
        })

    def test_a_legacy_refusal_does_not_apply_its_leftover_choice(self):
        self.db[review.COLLECTION].update_one({}, {"$set": {"verdict": review.DIFFERENT}})

        self.assertEqual(review.github_decisions(self.db), {
            frozenset({"A1", "A2", "coder42"}): review.DIFFERENT,
        })


class DecisionsTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        review.record_held(self.db, [held_pair()])

    def test_unanswered_questions_are_not_decisions(self):
        self.assertEqual(review.decisions(self.db), {})

    def test_an_answer_is_keyed_by_the_people_it_is_about(self):
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.DIFFERENT)
        self.assertEqual(review.decisions(self.db),
                         {frozenset({"A1", "A2"}): review.DIFFERENT})

    def test_a_folded_id_still_finds_its_answer(self):
        # A person merged into another keeps the answers made about them
        # under an id that no longer exists. Without the alias map they
        # would quietly stop applying.
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.DIFFERENT)
        found = review.decisions(self.db, aliases={"A2": "A7"})
        self.assertEqual(found, {frozenset({"A1", "A7"}): review.DIFFERENT})

    def test_a_pair_folded_into_one_person_stops_being_a_question(self):
        # Both sides are the same node now. Whatever was decided, there is
        # nothing left to decide.
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.DIFFERENT)
        self.assertEqual(review.decisions(self.db, aliases={"A2": "A1"}), {})


class QueueTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        review.record_held(self.db, [
            held_pair("A1", "A2"),
            held_pair("A3", "A4", because="only one person is ITMO-affiliated"),
            held_group(),
        ])

    def test_the_queue_can_be_narrowed_to_what_is_still_open(self):
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.DIFFERENT)
        self.assertEqual(len(review.questions(self.db, answered=False)), 2)
        self.assertEqual(len(review.questions(self.db, answered=True)), 1)

    def test_the_queue_can_be_narrowed_by_reason(self):
        # 104 of one reason and 18 of another came out of one real run, and
        # the valuable ones are the small pile.
        found = review.questions(
            self.db, reason="identical name with nothing corroborating it")
        self.assertEqual([row["members"] for row in found], [["A1", "A2"]])

    def test_the_reasons_offered_are_the_ones_actually_there(self):
        self.assertEqual(review.reasons(self.db), [
            "group spans 2 distinct ORCID values",
            "identical name with nothing corroborating it",
            "only one person is ITMO-affiliated",
        ])

    def test_paging_neither_repeats_nor_skips(self):
        first = review.questions(self.db, limit=2)
        second = review.questions(self.db, limit=2, skip=2)
        self.assertEqual(len(first) + len(second), 3)
        self.assertFalse({row["_id"] for row in first} & {row["_id"] for row in second})


class PressingTest(unittest.TestCase):
    """The default view hides piles where the refusal is right.

    A real run asks 278 questions, and most of them are piles a reviewer
    would only be reading.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        review.record_held(self.db, [
            held_pair("A1", "A2"),
            held_pair("A3", "A4", because="only one person is ITMO-affiliated"),
            held_pair("A5", "A6", because="name is given as initials"),
            held_group(),
        ])

    def test_the_default_view_is_the_short_pile(self):
        found = review.questions(self.db, pressing=True)
        self.assertEqual(sorted(row["_id"] for row in found),
                         ["person_group:A1:A2:A3", "person_pair:A1:A2"])

    def test_a_refused_group_is_always_pressing(self):
        # Its wording changes with the field that split it, so it cannot be
        # picked out by reason.
        review.record_held(self.db, [held_group(("B1", "B2"),
                                                because="group spans 3 distinct email values")])
        self.assertEqual(review.count(self.db, pressing=True, kind=review.GROUP), 2)

    def test_the_counter_and_the_page_agree(self):
        self.assertEqual(review.count(self.db, pressing=True),
                         len(review.questions(self.db, pressing=True)))

    def test_nothing_is_hidden_from_the_full_queue(self):
        self.assertEqual(review.count(self.db), 4)


class SkipTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        review.record_held(self.db, [held_pair("A1", "A2"), held_pair("A3", "A4")])

    def test_skipping_separates_read_from_unread(self):
        review.skip(self.db, review.PAIR, ["A1", "A2"], actor="user:roman")
        self.assertEqual(review.count(self.db, skipped=True), 1)
        self.assertEqual(review.count(self.db, skipped=False), 1)

    def test_a_skip_is_not_a_decision(self):
        # The rules must never see it: nobody decided anything.
        review.skip(self.db, review.PAIR, ["A1", "A2"])
        self.assertEqual(review.decisions(self.db), {})

    def test_answering_later_clears_the_skip(self):
        review.skip(self.db, review.PAIR, ["A1", "A2"])
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.DIFFERENT)
        self.assertEqual(review.count(self.db, skipped=True), 0)

    def test_skipping_a_question_nobody_asked_does_nothing(self):
        self.assertFalse(review.skip(self.db, review.PAIR, ["Z1", "Z2"]))


class NameAlignmentTest(unittest.TestCase):
    """Names have to follow the ids, not the order the report was written.

    Members are sorted, while a pair is reported in whatever order the
    blocking emitted it. Lining the two up wrongly puts one person's name
    against the other's id.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]

    def test_a_pair_reported_the_other_way_round_keeps_its_names(self):
        row = held_pair()
        row["person_a"], row["name_a"] = "A9", "Zinaida Orlova"
        row["person_b"], row["name_b"] = "A1", "Ivan Smirnov"
        review.record_held(self.db, [row])
        (stored,) = review.questions(self.db)
        self.assertEqual(stored["members"], ["A1", "A9"])
        self.assertEqual(stored["evidence"]["names"], ["Ivan Smirnov", "Zinaida Orlova"])

    def test_a_group_keeps_its_names_against_its_members(self):
        row = held_group(("B2", "B1"))
        row["persons"], row["names"] = ["B2", "B1"], ["Second", "First"]
        review.record_held(self.db, [row])
        (stored,) = review.questions(self.db)
        self.assertEqual(stored["members"], ["B1", "B2"])
        self.assertEqual(stored["evidence"]["names"], ["First", "Second"])


class SplitGroupTest(unittest.TestCase):
    """A refused group is answered by naming who inside it is one person.

    It cannot be answered as a whole: it was refused because its members
    disagree about an identity field. The split is written as ordinary pair
    answers, because that is what the rules read.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        review.record_held(self.db, [held_group(("A1", "A2", "A3"))])

    def test_the_chosen_records_become_one_person(self):
        review.record_split(self.db, ["A1", "A2", "A3"], ["A1", "A2"],
                            actor="user:roman")
        self.assertEqual(review.decisions(self.db)[frozenset({"A1", "A2"})], review.SAME)

    def test_the_rest_are_told_apart_from_them(self):
        # Without this the rules rebuild the same group through the members
        # left over and refuse it again for the same reason.
        review.record_split(self.db, ["A1", "A2", "A3"], ["A1", "A2"])
        found = review.decisions(self.db)
        self.assertEqual(found[frozenset({"A1", "A3"})], review.DIFFERENT)
        self.assertEqual(found[frozenset({"A2", "A3"})], review.DIFFERENT)

    def test_the_group_question_is_closed(self):
        # "Not all of you are one person" is now plainly true of it, and an
        # answered question stops coming back.
        review.record_split(self.db, ["A1", "A2", "A3"], ["A1", "A2"])
        (group,) = review.questions(self.db, kind=review.GROUP)
        self.assertEqual(group["verdict"], review.DIFFERENT)

    def test_who_split_it_is_recorded_on_every_answer(self):
        review.record_split(self.db, ["A1", "A2", "A3"], ["A1", "A2"],
                            actor="user:roman", note="разные кафедры")
        for row in review.questions(self.db, answered=True):
            self.assertEqual(row["actor"], "user:roman")
            self.assertEqual(row["note"], "разные кафедры")

    def test_calling_the_whole_group_one_person_is_refused(self):
        with self.assertRaises(review.ReviewError):
            review.record_split(self.db, ["A1", "A2", "A3"], ["A1", "A2", "A3"])

    def test_one_record_is_not_a_split(self):
        with self.assertRaises(review.ReviewError):
            review.record_split(self.db, ["A1", "A2", "A3"], ["A1"])

    def test_somebody_outside_the_group_is_refused(self):
        with self.assertRaises(review.ReviewError):
            review.record_split(self.db, ["A1", "A2", "A3"], ["A1", "B9"])

    def test_a_bigger_group_splits_the_same_way(self):
        review.record_held(self.db, [held_group(("B1", "B2", "B3", "B4", "B5"))])
        written = review.record_split(self.db, ["B1", "B2", "B3", "B4", "B5"],
                                      ["B1", "B2", "B3"])
        # Three pairs inside the subset, six across the split.
        self.assertEqual(written, 9)


class SeparatorsInIdsTest(unittest.TestCase):
    """An id that carries the characters the key is built from.

    The key joins on ":" and the form that answers it joins on ",". A
    LinkCandidate id can be a URL, and a failure there would be silent.
    """

    def test_a_colon_in_an_id_is_refused(self):
        with self.assertRaises(review.ReviewError):
            review.question_id(review.PAIR, ["A1", "https://x/y"])

    def test_a_comma_in_an_id_is_refused(self):
        with self.assertRaises(review.ReviewError):
            review.question_id(review.PAIR, ["A1", "Smith, John"])

    def test_the_ids_the_pipeline_makes_are_accepted(self):
        # OpenAlex ids, and the two local forms _fallback_person_id builds.
        for member in ("A5012742131", "orcid_0000-0002-1825-0097", "name_9f86d081884c"):
            with self.subTest(member=member):
                review.question_id(review.PAIR, ["A1", member])


class WithdrawingAChoiceTest(unittest.TestCase):
    """Taking back a catalog answer has to take back what it chose.

    The chosen record is what the merge rules read. Left on the document
    after the verdict is withdrawn, it would keep being applied by every
    run while the panel shows the question as open.
    """

    RECORDS = ["kuznetsov|andrei|gennadevich", "kuznetsov|andrei|dmitrievich"]

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        # Asked by a run first, the way it happens: a choice recorded out of
        # nowhere is a question nobody put, and withdrawing one removes it.
        review.record_held(self.db, [{
            "status": "held", "person": "A1", "name_raw": "Andrei Kuznetsov",
            "records": self.RECORDS, "record_names": ["Кузнецов А. Г.", "Кузнецов А. Д."],
            "held_because": ["the catalog holds several people under this name"]}])
        review.record_choice(self.db, "A1", self.RECORDS, self.RECORDS[0],
                             actor="user:roman")

    def test_the_choice_applies_while_the_answer_stands(self):
        self.assertEqual(review.staff_choices(self.db), {"A1": self.RECORDS[0]})

    def test_withdrawing_stops_it_applying(self):
        review.withdraw(self.db, review.STAFF, ["A1", *self.RECORDS])
        self.assertEqual(review.staff_choices(self.db), {})

    def test_the_question_stays_in_the_queue(self):
        review.withdraw(self.db, review.STAFF, ["A1", *self.RECORDS])
        self.assertEqual(review.count(self.db, answered=False), 1)

    def test_the_record_goes_off_the_document_too(self):
        # Checked on the document, not through staff_choices: that reader
        # also refuses a choice without a verdict, so it would keep passing
        # while the stale value sat there for anything else to read.
        review.withdraw(self.db, review.STAFF, ["A1", *self.RECORDS])
        (row,) = review.questions(self.db)
        self.assertNotIn("chosen", row)


class StaffCannotBeAnsweredYesTest(unittest.TestCase):
    """"Yes" to "which of these two is he" names nobody.

    Recorded through the ordinary path it would set a verdict with no record
    behind it: the question leaves the queue looking answered and nothing
    changes.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]

    def test_same_on_a_catalog_question_is_refused(self):
        with self.assertRaises(review.ReviewError):
            review.record_verdict(self.db, review.STAFF, ["A1", "a|b|c", "a|b|d"],
                                  review.SAME)
        self.assertEqual(review.count(self.db), 0)

    def test_none_of_them_is_still_a_fair_answer(self):
        review.record_verdict(self.db, review.STAFF, ["A1", "a|b|c", "a|b|d"],
                              review.DIFFERENT)
        self.assertEqual(review.count(self.db, answered=True), 1)
        self.assertEqual(review.staff_choices(self.db), {})


class WithdrawingWhatNobodyAskedTest(unittest.TestCase):
    """A split writes answers about pairs the rules never held.

    Withdrawing one must not leave a row in the queue with no names, no
    reason and nothing to decide on.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        review.record_held(self.db, [held_group(("A1", "A2", "A3"))])
        review.record_split(self.db, ["A1", "A2", "A3"], ["A1", "A2"], actor="user:roman")

    def test_the_by_products_carry_the_names_the_group_knew(self):
        # Otherwise the answered tab is a list of bare OpenAlex ids.
        (pair,) = [row for row in review.questions(self.db)
                   if row["_id"] == "person_pair:A1:A3"]
        self.assertEqual(pair["evidence"]["names"], ["Andrey Bogdanov", "Andrey Bogdanov"])

    def test_withdrawing_one_removes_it_rather_than_blanking_it(self):
        review.withdraw(self.db, review.PAIR, ["A1", "A3"])
        self.assertEqual(review.count(self.db, answered=False), 0)
        self.assertIsNone(self.db[review.COLLECTION].find_one({"_id": "person_pair:A1:A3"}))

    def test_a_question_a_run_really_asked_is_kept(self):
        review.withdraw(self.db, review.GROUP, ["A1", "A2", "A3"])
        (left,) = review.questions(self.db, answered=False)
        self.assertEqual(left["_id"], "person_group:A1:A2:A3")


class AnswersSurviveAMergeTest(unittest.TestCase):
    """An answer is about a person, and a person can stop existing.

    The dedup folds B into A, so every answer made about B is stored under
    an id nothing carries any more. Read without the alias map, it is not
    found, and the rules go on to do what somebody refused.
    """

    RECORDS = ["kuznetsov|andrei|gennadevich", "kuznetsov|andrei|dmitrievich"]

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]

    def test_an_account_answer_follows_the_person(self):
        review.record_verdict(self.db, review.GITHUB, ["B", "ivanov"], review.DIFFERENT)
        self.assertEqual(review.github_decisions(self.db, {"B": "A"}),
                         {frozenset({"A", "ivanov"}): review.DIFFERENT})

    def test_an_account_choice_follows_the_person(self):
        review.record_account_choice(self.db, "ivanov", ["B", "C"], "B")
        self.assertEqual(review.github_decisions(self.db, {"B": "A"}),
                         {frozenset({"A", "ivanov"}): review.SAME,
                          frozenset({"C", "ivanov"}): review.DIFFERENT})

    def test_a_choice_stays_a_yes_when_the_others_fold_into_the_chosen(self):
        review.record_account_choice(self.db, "ivanov", ["B", "C"], "B")
        self.assertEqual(review.github_decisions(self.db, {"C": "B"}),
                         {frozenset({"B", "ivanov"}): review.SAME})

    def test_the_later_answer_about_an_account_comes_last(self):
        # C was folded into A: both answers are about A now, the later one has to win.
        review.record_verdict(self.db, review.GITHUB, ["A", "ivanov"], review.SAME)
        review.record_verdict(self.db, review.GITHUB, ["A", "D", "ivanov"], review.DIFFERENT)
        review.record_verdict(self.db, review.GITHUB, ["C", "ivanov"], review.DIFFERENT)
        for day, key in enumerate(["github_person:A:ivanov", "github_person:A:D:ivanov",
                                   "github_person:C:ivanov"], start=1):
            self.db[review.COLLECTION].update_one(
                {"_id": key}, {"$set": {"decided_at": datetime(2026, 1, day, tzinfo=UTC)}})
        answers = review.github_decisions(self.db, {"C": "A"})
        self.assertEqual(list(answers.items())[-1], (frozenset({"A", "ivanov"}), review.DIFFERENT))

    def test_a_catalog_choice_follows_the_person(self):
        review.record_choice(self.db, "B", self.RECORDS, self.RECORDS[0])
        self.assertEqual(review.staff_choices(self.db, {"B": "A"}), {"A": self.RECORDS[0]})

    def test_a_pair_answer_follows_both_of_them(self):
        review.record_verdict(self.db, review.PAIR, ["B", "C"], review.DIFFERENT)
        self.assertEqual(review.decisions(self.db, {"B": "A", "C": "D"}),
                         {frozenset({"A", "D"}): review.DIFFERENT})

    def test_a_pair_disagreement_follows_both_people_to_the_original_answer(self):
        answer = review.record_verdict(self.db, review.PAIR, ["B", "C"], review.DIFFERENT)

        noted = review.record_disputed(self.db, [{"status": "disputed", "person_a": "A",
                                                  "person_b": "D", "rule": "orcid"}],
                                        aliases={"B": "A", "C": "D"})

        self.assertEqual(noted, 1)
        (disputed,) = review.questions(self.db, disputed=True)
        self.assertEqual(disputed["_id"], answer["_id"])
        self.assertEqual(disputed["members"], ["B", "C"])

    def test_the_latest_update_wins_when_pair_answers_collapse_after_a_merge(self):
        first = review.record_verdict(self.db, review.PAIR, ["A", "D"], review.DIFFERENT)
        second = review.record_verdict(self.db, review.PAIR, ["B", "C"], review.SAME)
        for answer, day in ((first, 3), (second, 2)):
            self.db[review.COLLECTION].update_one(
                {"_id": answer["_id"]}, {"$set": {"decided_at": datetime(2026, 1, day, tzinfo=UTC)}})

        self.assertEqual(review.decisions(self.db, {"B": "A", "C": "D"}),
                         {frozenset({"A", "D"}): review.DIFFERENT})

    def test_without_a_map_nothing_is_rewritten(self):
        # The map is the caller's knowledge, not the store's: a reader that
        # has none must still see the answers as they were stored.
        review.record_verdict(self.db, review.GITHUB, ["B", "ivanov"], review.SAME)
        self.assertEqual(review.github_decisions(self.db),
                         {frozenset({"B", "ivanov"}): review.SAME})


class GitHubDisputesSurviveAMergeTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        self.aliases = {"A1": "A2"}
        self.report = [{"status": "disputed", "person": "A2", "login": "coder42", "rule": "email_exact"}]

    def test_a_refusal_for_several_authors_marks_the_original_question(self):
        answer = review.record_verdict(self.db, review.GITHUB, ["A1", "B1", "coder42"], review.DIFFERENT)

        self.assertEqual(review.record_disputed(self.db, self.report, aliases=self.aliases), 1)

        (disputed,) = review.questions(self.db, disputed=True)
        self.assertEqual(disputed["_id"], answer["_id"])
        self.assertEqual(disputed["members"], ["A1", "B1", "coder42"])

    def test_choosing_another_author_disputes_the_original_choice(self):
        answer = review.record_account_choice(self.db, "coder42", ["A1", "B1"], "B1")

        self.assertEqual(review.record_disputed(self.db, self.report, aliases=self.aliases), 1)

        (disputed,) = review.questions(self.db, disputed=True)
        self.assertEqual(disputed["_id"], answer["_id"])
        self.assertEqual(disputed["chosen"], "B1")
        self.assertEqual(disputed["verdict"], review.SAME)

    def test_other_candidates_in_the_report_do_not_change_which_answer_is_disputed(self):
        answer = review.record_account_choice(self.db, "coder42", ["A1", "B1"], "B1")
        self.report[0]["candidates"] = [{"person": "A2"}, {"person": "B1"}]

        self.assertEqual(review.record_disputed(self.db, self.report, aliases=self.aliases), 1)

        (disputed,) = review.questions(self.db, disputed=True)
        self.assertEqual(disputed["_id"], answer["_id"])

    def test_authors_folded_into_the_chosen_person_are_not_refused(self):
        review.record_account_choice(self.db, "coder42", ["A1", "A2"], "A2")

        self.assertEqual(review.record_disputed(self.db, self.report, aliases=self.aliases), 0)
        self.assertEqual(review.count(self.db, disputed=True), 0)

    def test_a_later_confirmation_supersedes_an_old_aliased_refusal(self):
        old = review.record_verdict(self.db, review.GITHUB, ["A1", "coder42"], review.DIFFERENT)
        new = review.record_verdict(self.db, review.GITHUB, ["A2", "coder42"], review.SAME)
        self.order_answers(old, new)

        self.assertEqual(review.record_disputed(self.db, self.report, aliases=self.aliases), 0)
        self.assertEqual(review.count(self.db, disputed=True), 0)

    def test_only_the_latest_effective_refusal_is_marked(self):
        old = review.record_verdict(self.db, review.GITHUB, ["A2", "coder42"], review.DIFFERENT)
        new = review.record_verdict(self.db, review.GITHUB, ["A1", "coder42"], review.DIFFERENT)
        self.order_answers(old, new)

        self.assertEqual(review.record_disputed(self.db, self.report, aliases=self.aliases), 1)

        (disputed,) = review.questions(self.db, disputed=True)
        self.assertEqual(disputed["_id"], new["_id"])

    def test_a_refusal_for_another_account_is_not_marked(self):
        review.record_verdict(self.db, review.GITHUB, ["A1", "other-account"], review.DIFFERENT)

        self.assertEqual(review.record_disputed(self.db, self.report, aliases=self.aliases), 0)
        self.assertEqual(review.count(self.db, disputed=True), 0)

    def test_a_new_confirmation_retires_the_old_questions_disagreement(self):
        old = review.record_verdict(self.db, review.GITHUB, ["A1", "coder42"], review.DIFFERENT)
        review.record_disputed(self.db, self.report, aliases=self.aliases)
        new = review.record_verdict(self.db, review.GITHUB, ["A2", "coder42"], review.SAME)
        self.order_answers(old, new)

        review.record_disputed(self.db, [], aliases=self.aliases)

        self.assertEqual(review.count(self.db, disputed=True), 0)
        self.assertEqual(self.db[review.COLLECTION].find_one({"_id": old["_id"]})["verdict"], review.DIFFERENT)

    def test_retiring_one_disagreement_keeps_other_refusals_from_the_same_answer(self):
        old = review.record_verdict(self.db, review.GITHUB, ["A1", "B1", "coder42"], review.DIFFERENT)
        review.record_disputed(self.db, self.report, aliases=self.aliases)
        new = review.record_verdict(self.db, review.GITHUB, ["A2", "coder42"], review.SAME)
        self.order_answers(old, new)

        review.record_disputed(self.db, [], aliases=self.aliases)
        self.assertEqual(review.count(self.db, disputed=True), 0)
        report = [{"status": "disputed", "person": "B1", "login": "coder42", "rule": "email_exact"}]
        review.record_disputed(self.db, report, aliases=self.aliases)

        (disputed,) = review.questions(self.db, disputed=True)
        self.assertEqual(disputed["_id"], old["_id"])
        self.assertEqual(disputed["verdict"], review.DIFFERENT)

    def test_a_legacy_group_disagreement_is_retired_only_when_all_its_refusals_are_superseded(self):
        review.record_held(self.db, [{"status": "held", "login": "coder42", "person": "A1",
                                     "candidates": [{"person": "A1"}, {"person": "B1"}]}])
        old = review.record_verdict(self.db, review.GITHUB, ["A1", "B1", "coder42"], review.DIFFERENT)
        review.record_disputed(self.db, self.report, aliases=self.aliases)
        self.db[review.COLLECTION].update_one({"_id": old["_id"]},
                                             {"$unset": {"disputed_members": "", "disputed_token": ""}})
        first = review.record_verdict(self.db, review.GITHUB, ["A2", "coder42"], review.SAME)
        self.order_answers(old, first)

        review.record_disputed(self.db, [], aliases=self.aliases)
        self.assertEqual(review.count(self.db, disputed=True), 1)
        second = review.record_verdict(self.db, review.GITHUB, ["B1", "coder42"], review.SAME)
        self.order_answers(old, first, second)
        review.record_disputed(self.db, [], aliases=self.aliases)

        self.assertEqual(review.count(self.db, disputed=True), 0)

    def test_confirmation_during_a_repeat_does_not_reopen_the_same_disagreement(self):
        moment = datetime(2026, 1, 1, tzinfo=UTC)
        with patch.object(review, "_now", return_value=moment):
            review.record_verdict(self.db, review.GITHUB, ["A1", "coder42"], review.DIFFERENT)
            review.record_disputed(self.db, self.report, aliases=self.aliases)
            (question,) = review.questions(self.db, disputed=True)
            collection = self.db[review.COLLECTION]
            update = collection.update_many

            def confirm_before_update(query, changes):
                review.record_verdict(self.db, review.GITHUB, ["A1", "coder42"], review.DIFFERENT,
                                      dispute_token=question["disputed_token"])
                return update(query, changes)

            with patch.object(collection, "update_many", side_effect=confirm_before_update):
                self.assertEqual(review.record_disputed(self.db, self.report, aliases=self.aliases), 0)
        self.assertEqual(review.count(self.db, disputed=True), 0)

    def test_a_new_answer_is_not_marked_using_a_previous_answer_snapshot(self):
        review.record_verdict(self.db, review.GITHUB, ["A1", "coder42"], review.DIFFERENT)
        collection = self.db[review.COLLECTION]
        update = collection.update_many

        def confirm_before_update(query, changes):
            review.record_verdict(self.db, review.GITHUB, ["A1", "coder42"], review.SAME)
            return update(query, changes)

        with patch.object(collection, "update_many", side_effect=confirm_before_update):
            self.assertEqual(review.record_disputed(self.db, self.report, aliases=self.aliases), 0)
        self.assertEqual(review.count(self.db, disputed=True), 0)

    def order_answers(self, *answers):
        for day, answer in enumerate(answers, start=1):
            self.db[review.COLLECTION].update_one(
                {"_id": answer["_id"]}, {"$set": {"decided_at": datetime(2026, 1, day, tzinfo=UTC)}})


class UndoingAnAppliedAnswerTest(unittest.TestCase):
    """What the store has to change once a fold has been taken apart.

    Clearing `applied_at` says the graph no longer holds one node where
    there were two; flipping the verdict stops the next run folding them
    straight back.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        review.record_held(self.db, [held_pair("A1", "A2")])
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.SAME,
                              actor="user:roman")
        review.mark_applied(self.db, review.PAIR, ["A1", "A2"])

    def test_the_answer_becomes_the_opposite_one(self):
        review.record_undo(self.db, review.PAIR, ["A1", "A2"], actor="user:katya")
        (row,) = review.questions(self.db, answered=True)
        self.assertEqual(row["verdict"], review.DIFFERENT)
        self.assertEqual(row["actor"], "user:katya")

    def test_the_fold_is_no_longer_claimed(self):
        review.record_undo(self.db, review.PAIR, ["A1", "A2"])
        (row,) = review.questions(self.db, answered=True)
        self.assertNotIn("applied_at", row)

    def test_the_rules_are_told_to_keep_them_apart(self):
        review.record_undo(self.db, review.PAIR, ["A1", "A2"])
        self.assertEqual(review.decisions(self.db), {frozenset({"A1", "A2"}): review.DIFFERENT})

    def test_an_answer_that_never_reached_the_graph_is_refused(self):
        review.record_verdict(self.db, review.PAIR, ["B1", "B2"], review.SAME)
        with self.assertRaises(review.ReviewError):
            review.record_undo(self.db, review.PAIR, ["B1", "B2"])

    def test_and_so_is_a_question_nobody_ever_asked(self):
        with self.assertRaises(review.ReviewError):
            review.record_undo(self.db, review.PAIR, ["C1", "C2"])


class VersionQuestionScopeTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().version_scope
        review.record_held(self.db, [
            {"status": "held", "entity": "publication", "bucket": "MISSED_BY_NORM",
             "record_a": a, "record_b": b}
            for a, b in (("W1", "W2"), ("W1", "W9"), ("W1", "W8"), ("W1", "W3"), ("W2", "W3"))
        ])

    def test_scoped_retirement_removes_alias_pair_but_not_neighbor_questions(self):
        review.record_verdict(self.db, review.PUB_VERSION, ["W1", "W8"], review.SAME)
        self.assertEqual(review.retire_versions(self.db, [], scope=({"W1"}, {"W2", "W8", "W9"})), 2)
        self.assertEqual({tuple(row["members"]) for row in review.questions(self.db)},
                         {("W1", "W8"), ("W1", "W3"), ("W2", "W3")})

    def test_overlapping_folded_scope_does_not_match_a_question_with_an_outside_member(self):
        self.assertEqual(review.retire_versions(
            self.db, [], scope=({"W1", "W2", "W8", "W9"}, {"W1", "W2", "W8", "W9"})), 3)
        self.assertEqual({tuple(row["members"]) for row in review.questions(self.db)},
                         {("W1", "W3"), ("W2", "W3")})

    def test_scoped_retirement_preserves_answered_and_skipped_documents(self):
        review.record_verdict(self.db, review.PUB_VERSION, ["W1", "W2"], review.DIFFERENT)
        review.skip(self.db, review.PUB_VERSION, ["W1", "W9"], actor="user:reader")
        before = review.questions(self.db, answered=True) + review.questions(self.db, skipped=True)
        self.assertEqual(review.retire_versions(self.db, [], scope=({"W1"}, {"W2", "W9"})), 0)
        for question in before:
            self.assertEqual(self.db[review.COLLECTION].find_one({"_id": question["_id"]}), question)


class VersionSnapshotTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().version_snapshot
        self.report = {"status": "held", "entity": "publication", "bucket": "MISSED_BY_NORM",
                       "record_a": "W1", "record_b": "W2", "title_a": "First", "title_b": "Second"}
        review.record_held(self.db, [self.report])
        self.key = review.question_id(review.PUB_VERSION, ["W1", "W2"])
        self.collection = self.db[review.COLLECTION]
        self.aliases = {"W9": "W2"}

    def row(self):
        return self.collection.find_one({"_id": self.key})

    def queue_ids(self):
        return {row["_id"] for row in review.version_queue_state(review.version_snapshot(self.db), self.aliases).values()}

    def test_every_version_mutation_advances_token_even_within_one_millisecond(self):
        moment = datetime(2026, 1, 1, tzinfo=UTC)
        tokens = {self.row()["write_id"]}
        with patch.object(review, "_now", return_value=moment):
            review.record_held(self.db, [self.report])
            tokens.add(self.row()["write_id"])
            answer = review.record_verdict(self.db, review.PUB_VERSION, ["W1", "W2"], review.SAME)
            tokens.add(answer["write_id"])
            intent = answer["version_repair"]
            review.record_held(self.db, [self.report])
            tokens.add(self.row()["write_id"])
            self.assertEqual(self.row()["version_repair"], intent)
            self.assertEqual(self.row()["decided_at"], moment.replace(tzinfo=None))
            review.skip(self.db, review.PUB_VERSION, ["W1", "W2"])
            tokens.add(self.row()["write_id"])
            self.assertEqual(self.row()["version_repair"], intent)
            review.withdraw(self.db, review.PUB_VERSION, ["W1", "W2"])
            tokens.add(self.row()["write_id"])
        self.assertEqual(len(tokens), 6)
        self.assertEqual(self.row()["version_repair"]["mode"], "reopen")
        self.assertNotEqual(self.row()["version_repair"]["token"], intent["token"])
        self.assertEqual(self.row()["withdrawn_answer"]["verdict"], review.SAME)

    def test_snapshot_aba_retirement_preserves_withdrawal_and_repair(self):
        with patch.object(review, "_now", return_value=datetime(2026, 1, 1, tzinfo=UTC)):
            snapshot = review.version_snapshot(self.db)
            review.record_verdict(self.db, review.PUB_VERSION, ["W1", "W2"], review.SAME,
                                  actor="user:reviewer", note="original answer")
            review.withdraw(self.db, review.PUB_VERSION, ["W1", "W2"], actor="user:withdrawer")
            after = self.row()
            self.assertEqual(review.retire_versions(self.db, [], snapshot=snapshot), 0)
        self.assertEqual(self.row(), after)
        self.assertEqual(after["withdrawn_by"], "user:withdrawer")
        self.assertEqual(after["withdrawn_answer"]["actor"], "user:reviewer")
        self.assertEqual(review.count(self.db, answered=False), 1)

    def test_snapshot_never_sweeps_a_newly_created_question(self):
        snapshot = review.version_snapshot(self.db)
        review.record_held(self.db, [{**self.report, "record_b": "W3"}])
        self.assertEqual(review.retire_versions(self.db, [], snapshot=snapshot), 1)
        self.assertEqual([row["members"] for row in review.questions(self.db)], [["W1", "W3"]])

    def test_legacy_absent_token_is_supported_but_does_not_match_a_new_write(self):
        self.collection.update_one({"_id": self.key}, {"$unset": {"write_id": ""}})
        snapshot = review.version_snapshot(self.db)
        review.record_held(self.db, [self.report])
        self.assertEqual(review.retire_versions(self.db, [], snapshot=snapshot), 0)
        self.collection.update_one({"_id": self.key}, {"$unset": {"write_id": ""}})
        self.assertEqual(review.retire_versions(self.db, [], snapshot=review.version_snapshot(self.db)), 1)

    def test_a_cas_miss_is_not_retried_using_the_latest_token(self):
        snapshot = review.version_snapshot(self.db)
        delete = self.collection.delete_one

        def refresh_then_delete(query):
            review.record_held(self.db, [self.report])
            return delete(query)

        with patch.object(self.collection, "delete_one", side_effect=refresh_then_delete) as attempt:
            self.assertEqual(review.retire_versions(self.db, [], snapshot=snapshot), 0)
            attempt.assert_called_once()
        self.assertIsNotNone(self.row())

    def test_soft_retirement_preserves_intent_and_provenance_after_ack(self):
        from pauk.storage import version_repair

        review.record_verdict(self.db, review.PUB_VERSION, ["W1", "W2"], review.SAME)
        review.withdraw(self.db, review.PUB_VERSION, ["W1", "W2"])
        before = self.row()
        self.assertEqual(review.retire_versions(self.db, [], snapshot=review.version_snapshot(self.db)), 1)
        retired = self.row()
        self.assertEqual(retired["version_repair"], before["version_repair"])
        self.assertEqual(retired["withdrawn_at"], before["withdrawn_at"])
        self.assertEqual(review.count(self.db), 0)
        version_repair.ack(self.db, review.COLLECTION, self.key, before["version_repair"]["token"])
        self.assertEqual(review.retire_versions(self.db, []), 0)
        self.assertIsNotNone(self.row())
        review.record_held(self.db, [{**self.report, "status": "separate"}])
        self.assertIn(review.VERSION_RETIRED, self.row())
        review.record_held(self.db, [self.report])
        self.assertNotIn(review.VERSION_RETIRED, self.row())
        self.assertEqual(self.row()["withdrawn_at"], before["withdrawn_at"])
        self.assertEqual(self.row()["withdrawn_answer"], before["withdrawn_answer"])
        self.assertEqual(review.count(self.db, answered=False), 1)

    def test_partial_legacy_withdrawal_provenance_is_never_physically_deleted(self):
        self.collection.update_one({"_id": self.key}, {"$set": {"withdrawn_answer": {"verdict": review.SAME}}})
        self.assertEqual(review.retire_versions(self.db, []), 1)
        self.assertEqual(self.row()["withdrawn_answer"], {"verdict": review.SAME})
        self.assertIn(review.VERSION_RETIRED, self.row())
        self.assertEqual(review.count(self.db), 0)

    def test_withdrawing_an_unasked_version_preserves_durable_reopen_provenance(self):
        review.record_verdict(self.db, review.PUB_VERSION, ["W3", "W4"], review.SAME)
        review.withdraw(self.db, review.PUB_VERSION, ["W3", "W4"])
        row = self.collection.find_one({"members": ["W3", "W4"]})
        self.assertEqual(row["version_repair"]["mode"], "reopen")
        self.assertIn(review.VERSION_RETIRED, row)
        self.assertEqual(row["withdrawn_answer"]["verdict"], review.SAME)
        self.assertEqual(review.count(self.db), 1)

    def test_precomputed_ids_match_alias_queries_without_rebuilding_the_selection(self):
        review.record_held(self.db, [held_pair(), {**self.report, "record_b": "W9"}])
        review.skip(self.db, review.PUB_VERSION, ["W1", "W9"])
        selected = self.queue_ids()
        self.assertEqual(selected, {review.question_id(review.PUB_VERSION, ["W1", "W9"])})
        for filters in (
            {}, {"answered": False, "skipped": False}, {"answered": False, "skipped": True},
            {"pressing": True}, {"disputed": True}, {"kind": review.PUB_VERSION},
            {"kind": review.PAIR}, {"kind": None},
        ):
            expected = review.questions(self.db, aliases=self.aliases, **filters)
            total = review.count(self.db, aliases=self.aliases, **filters)
            for options in ({}, {"aliases": self.aliases}):
                with (
                    self.subTest(filters=filters, options=options),
                    patch.object(review, "version_snapshot", side_effect=AssertionError("unexpected snapshot")),
                    patch.object(review, "version_queue_state", side_effect=AssertionError("unexpected projection")),
                ):
                    self.assertEqual(review.questions(self.db, active_version_ids=selected, **options, **filters), expected)
                    self.assertEqual(review.count(self.db, active_version_ids=selected, **options, **filters), total)

    def test_an_empty_selection_excludes_versions_but_keeps_other_kinds(self):
        review.record_held(self.db, [held_pair()])
        for options in ({}, {"aliases": self.aliases}):
            with (
                self.subTest(options=options),
                patch.object(review, "version_snapshot", side_effect=AssertionError("unexpected snapshot")),
                patch.object(review, "version_queue_state", side_effect=AssertionError("unexpected projection")),
            ):
                rows = review.questions(self.db, active_version_ids=set(), **options)
                self.assertEqual([row["kind"] for row in rows], [review.PAIR])
                self.assertEqual(review.count(self.db, active_version_ids=set(), **options), 1)
                self.assertEqual(review.count(self.db, kind=review.PUB_VERSION, active_version_ids=set(), **options), 0)

    def test_answer_history_ignores_precomputed_ids_and_keeps_retired_answers(self):
        review.record_held(self.db, [{**self.report, "record_b": "W9"}])
        review.record_verdict(self.db, review.PUB_VERSION, ["W1", "W9"], review.SAME)
        review.record_verdict(self.db, review.PUB_VERSION, ["W1", "W2"], review.DIFFERENT)
        self.collection.update_one({"_id": self.key}, {"$set": {review.VERSION_RETIRED: datetime(2026, 1, 1)}})
        with (
            patch.object(review, "version_snapshot", side_effect=AssertionError("unexpected snapshot")),
            patch.object(review, "version_queue_state", side_effect=AssertionError("unexpected projection")),
        ):
            rows = review.questions(self.db, answered=True, aliases=self.aliases, active_version_ids=set())
            self.assertCountEqual([row["members"] for row in rows], [["W1", "W9"], ["W1", "W2"]])
            self.assertEqual(review.count(self.db, answered=True, aliases=self.aliases, active_version_ids=set()), 2)

    def test_a_retired_alias_winner_does_not_reveal_the_open_duplicate(self):
        review.record_held(self.db, [{**self.report, "record_b": "W9"}])
        review.skip(self.db, review.PUB_VERSION, ["W1", "W9"])
        source_id = review.question_id(review.PUB_VERSION, ["W1", "W9"])
        self.collection.update_one({"_id": source_id}, {"$set": {review.VERSION_RETIRED: datetime(2026, 1, 1)}})
        selected = self.queue_ids()
        self.assertEqual(selected, {source_id})
        self.assertEqual(review.questions(self.db, answered=False, active_version_ids=selected), [])
        self.assertEqual(review.count(self.db, answered=False, active_version_ids=selected), 0)
        self.assertIsNotNone(self.row())

    def test_missing_empty_and_none_kind_all_project_the_mixed_queue(self):
        review.record_held(self.db, [{**self.report, "record_b": "W9"}])
        review.skip(self.db, review.PUB_VERSION, ["W1", "W9"])
        for filters in ({}, {"kind": ""}, {"kind": None}):
            with self.subTest(filters=filters):
                self.assertEqual(review.questions(self.db, aliases=self.aliases, answered=False, skipped=False,
                                                  **filters), [])
                self.assertEqual(review.count(self.db, aliases=self.aliases, answered=False, skipped=False, **filters), 0)
                self.assertEqual(review.count(self.db, aliases=self.aliases, answered=False, skipped=True, **filters), 1)

    def test_precomputed_selection_keeps_stable_page_boundaries_at_equal_times(self):
        review.record_held(self.db, [held_pair(), {**self.report, "record_b": "W3"},
                                    {**self.report, "record_b": "W4"}])
        self.collection.update_many({}, {"$set": {"seen_at": datetime(2026, 1, 1)}})
        selected = self.queue_ids()
        expected = sorted(row["_id"] for row in self.collection.find())
        pages = [row["_id"] for offset in range(0, len(expected), 2)
                 for row in review.questions(self.db, limit=2, skip=offset, active_version_ids=selected)]
        self.assertEqual(pages, expected)

    def test_skipped_alias_is_the_source_and_an_open_duplicate_is_retired(self):
        original = {**self.report, "record_b": "W9"}
        review.record_held(self.db, [original])
        review.skip(self.db, review.PUB_VERSION, ["W1", "W9"], actor="user:original")
        source = self.collection.find_one({"members": ["W1", "W9"]})
        self.assertEqual(review.count(self.db, aliases=self.aliases, answered=False, skipped=False), 0)
        self.assertEqual(review.count(self.db, aliases=self.aliases, answered=False, skipped=True), 1)
        snapshot = review.version_snapshot(self.db)
        review.record_held(self.db, [self.report], aliases=self.aliases, snapshot=snapshot)
        self.assertEqual(review.retire_versions(self.db, [self.report], aliases=self.aliases, snapshot=snapshot), 1)
        self.assertIsNone(self.row())
        (effective,) = review.questions(self.db, aliases=self.aliases, skipped=True, answered=False)
        for field in ("_id", "members", "skipped_at", "skipped_by"):
            self.assertEqual(effective[field], source[field])
        self.assertEqual(effective["evidence"]["names"], ["First", "Second"])
        self.assertNotIn("verdict", effective)

    def test_newer_answer_and_withdrawal_beat_older_alias_skip_without_rewriting_it(self):
        review.record_held(self.db, [{**self.report, "record_b": "W9"}])
        with patch.object(review, "_now", return_value=datetime(2026, 1, 1, tzinfo=UTC)):
            review.skip(self.db, review.PUB_VERSION, ["W1", "W9"], actor="user:older")
        older = self.collection.find_one({"members": ["W1", "W9"]})
        with patch.object(review, "_now", return_value=datetime(2026, 1, 2, tzinfo=UTC)):
            review.record_verdict(self.db, review.PUB_VERSION, ["W1", "W2"], review.DIFFERENT)
        self.assertEqual(review.count(self.db, aliases=self.aliases, answered=False), 0)
        with patch.object(review, "_now", return_value=datetime(2026, 1, 3, tzinfo=UTC)):
            review.withdraw(self.db, review.PUB_VERSION, ["W1", "W2"])
        review.record_held(self.db, [{**self.report, "record_b": "W9"}])
        self.assertEqual(review.count(self.db, aliases=self.aliases, answered=False, skipped=False), 1)
        self.assertEqual(review.count(self.db, aliases=self.aliases, answered=False, skipped=True), 0)
        unchanged = self.collection.find_one({"_id": older["_id"]})
        for field in ("skipped_at", "skipped_by", "members"):
            self.assertEqual(unchanged[field], older[field])

    def test_a_later_alias_skip_cannot_revoke_an_existing_answer(self):
        review.record_held(self.db, [{**self.report, "record_b": "W9"}])
        with patch.object(review, "_now", return_value=datetime(2026, 1, 1, tzinfo=UTC)):
            review.record_verdict(self.db, review.PUB_VERSION, ["W1", "W2"], review.SAME)
        with patch.object(review, "_now", return_value=datetime(2026, 1, 2, tzinfo=UTC)):
            review.skip(self.db, review.PUB_VERSION, ["W1", "W9"])
        self.assertEqual(review.version_decisions(self.db, self.aliases), {frozenset(("W1", "W2")): review.SAME})
        self.assertEqual(review.count(self.db, aliases=self.aliases, answered=False), 0)

    def test_legacy_human_state_without_a_timestamp_is_not_copied_to_current_ids(self):
        self.collection.delete_many({})
        key = review.question_id(review.PUB_VERSION, ["W1", "W9"])
        self.collection.insert_one({"_id": key, "kind": review.PUB_VERSION, "members": ["W1", "W9"],
                                    "skipped_at": None, "skipped_by": "user:legacy", "evidence": {}})
        review.record_held(self.db, [self.report], aliases=self.aliases)
        self.assertEqual(self.collection.count_documents({}), 1)
        (row,) = self.collection.find()
        self.assertEqual(row["_id"], key)
        self.assertEqual(row["skipped_by"], "user:legacy")
        self.assertIn("write_id", row)

    def test_newer_withdrawal_suppresses_an_older_answer_despite_evidence_refresh(self):
        with patch.object(review, "_now", return_value=datetime(2026, 1, 1, tzinfo=UTC)):
            review.record_verdict(self.db, review.PUB_VERSION, ["W1", "W9"], review.SAME)
        with patch.object(review, "_now", return_value=datetime(2026, 1, 2, tzinfo=UTC)):
            review.record_verdict(self.db, review.PUB_VERSION, ["W1", "W2"], review.DIFFERENT)
            review.withdraw(self.db, review.PUB_VERSION, ["W1", "W2"])
        review.record_held(self.db, [{**self.report, "record_b": "W9"}])
        self.assertEqual(review.version_answers(self.db, self.aliases), {})
        state = review.version_queue_state(review.version_snapshot(self.db), self.aliases)
        self.assertEqual(state[frozenset(("W1", "W2"))]["_id"], self.key)


class MarkingWhatARunFoldedTest(unittest.TestCase):
    """A run folds hundreds of pairs and knows only what became what."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        review.record_held(self.db, [held_pair("A1", "A2")])
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.SAME)

    def applied_at(self):
        (row,) = review.questions(self.db, answered=True)
        return row.get("applied_at")

    def test_an_answer_whose_pair_became_one_record_is_marked(self):
        self.assertEqual(review.mark_applied_merges(self.db, {"A2": "A1"}), 1)
        self.assertIsNotNone(self.applied_at())

    def test_a_pair_still_two_records_is_not(self):
        self.assertEqual(review.mark_applied_merges(self.db, {"B1": "B2"}), 0)
        self.assertIsNone(self.applied_at())

    def test_it_does_not_matter_which_of_the_two_survived(self):
        review.mark_applied_merges(self.db, {"A1": "A2"})
        self.assertIsNotNone(self.applied_at())

    def test_a_pair_folded_through_a_third_person_counts(self):
        # Both were swallowed by somebody else, so they are one record now
        # and the answer has had its effect.
        review.mark_applied_merges(self.db, {"A1": "A0", "A2": "A0"})
        self.assertIsNotNone(self.applied_at())

    def test_a_refusal_is_never_marked(self):
        review.record_verdict(self.db, review.PAIR, ["B1", "B2"], review.DIFFERENT)
        review.mark_applied_merges(self.db, {"B2": "B1"})
        (row,) = [row for row in review.questions(self.db, answered=True)
                  if row["members"] == ["B1", "B2"]]
        self.assertNotIn("applied_at", row)

    def test_marking_twice_keeps_the_first_time(self):
        review.mark_applied_merges(self.db, {"A2": "A1"})
        first = self.applied_at()
        self.assertEqual(review.mark_applied_merges(self.db, {"A2": "A1"}), 0)
        self.assertEqual(self.applied_at(), first)


if __name__ == "__main__":
    unittest.main()
