"""Unit tests for Mongo link suggestion queue (`pauk.storage.link_suggestions`)."""

import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier, local
from unittest.mock import patch
from uuid import UUID

import mongomock
from pymongo.errors import DuplicateKeyError, OperationFailure

from pauk.storage import link_suggestions


class LinkSuggestionsStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.db = mongomock.MongoClient()["pauk_suggestions_test"]

    def test_dedup_key_and_content_hash_determinism(self) -> None:
        k1 = link_suggestions.dedup_key(
            "W1", link_suggestions.IMPLEMENTS, repository_url="https://github.com/org/repo"
        )
        k2 = link_suggestions.dedup_key(
            "W1", link_suggestions.IMPLEMENTS, repository_url="https://github.com/org/repo"
        )
        k3 = link_suggestions.dedup_key(
            "W1", link_suggestions.MENTIONS, repository_url="https://github.com/org/repo"
        )
        k_ft = link_suggestions.dedup_key(
            "W1", link_suggestions.FULL_TEXT, evidence_url="https://arxiv.org/pdf/2501.00001.pdf"
        )
        self.assertEqual(k1, k2)
        self.assertNotEqual(k1, k3)
        self.assertNotEqual(k1, k_ft)
        with self.assertRaises(link_suggestions.SuggestionError):
            link_suggestions.dedup_key("W1", "bogus", repository_url="https://github.com/org/repo")
        with self.assertRaises(link_suggestions.SuggestionError):
            link_suggestions.dedup_key("W1", link_suggestions.FULL_TEXT)
        with self.assertRaises(link_suggestions.SuggestionError):
            link_suggestions.dedup_key("W1", link_suggestions.IMPLEMENTS)

        h1 = link_suggestions.content_hash(k1, "Author README cites paper", quote="Our code is at...")
        h2 = link_suggestions.content_hash(k1, "Author README cites paper", quote="Our code is at...")
        h3 = link_suggestions.content_hash(k1, "Different rationale", quote="Our code is at...")
        self.assertEqual(h1, h2)
        self.assertNotEqual(h1, h3)

    def test_repository_identity_survives_url_reassignment_in_active_and_reviewed_rows(self) -> None:
        link_suggestions.ensure_indexes(self.db)
        url = "https://github.com/org/reused"

        def submit(repo_id: str | None, address: str = url) -> dict:
            return link_suggestions.submit(
                self.db, publication_id="W1", proposed_relation=link_suggestions.IMPLEMENTS,
                repository_id=repo_id, repository_url=address, rationale="Official implementation.",
            )

        original = submit("original")
        moved = submit("original", "https://github.com/org/moved")
        self.assertEqual(moved["suggestion_id"], original["suggestion_id"])
        self.assertEqual(moved["status"], "already_queued")
        replacement = submit("replacement")
        self.assertEqual(replacement["status"], "queued")
        self.assertNotEqual(replacement["suggestion_id"], original["suggestion_id"])
        for result in (original, replacement):
            link_suggestions.reject(self.db, result["suggestion_id"], actor="editor")
        self.assertEqual(submit("original")["suggestion_id"], original["suggestion_id"])
        self.assertEqual(submit("replacement")["suggestion_id"], replacement["suggestion_id"])
        self.assertEqual(submit("new-owner")["status"], "queued")
        self.assertEqual(submit(None)["status"], "queued")

    def test_legacy_url_keys_match_only_the_stored_repository(self) -> None:
        link_suggestions.ensure_indexes(self.db)
        fields = {
            "publication_id": "W1", "proposed_relation": link_suggestions.MENTIONS,
            "repository_url": "https://github.com/org/reused", "rationale": "Cited by paper.",
        }
        original = link_suggestions.submit(self.db, repository_id="original", **fields)
        self.db[link_suggestions.COLLECTION].update_one(
            {"_id": original["suggestion_id"]}, {"$set": {"dedup_key": "old-key", "content_hash": "old-hash"}},
        )
        self.assertEqual(link_suggestions.submit(self.db, repository_id="original", **fields)["status"], "already_queued")
        self.assertEqual(link_suggestions.submit(self.db, repository_id="replacement", **fields)["status"], "queued")
        link_suggestions.reject(self.db, original["suggestion_id"], actor="editor")
        replay = link_suggestions.submit(self.db, repository_id="original", **fields)
        self.assertEqual(replay["status"], "already_reviewed")
        self.assertEqual(replay["suggestion_id"], original["suggestion_id"])

    def test_url_only_approval_identifies_the_repository_for_resubmissions(self) -> None:
        fields = {
            "publication_id": "W1", "proposed_relation": link_suggestions.IMPLEMENTS,
            "repository_url": "https://github.com/org/new", "rationale": "Code release.",
        }
        sid = link_suggestions.submit(self.db, **fields)["suggestion_id"]
        claimed = link_suggestions.claim_for_apply(self.db, sid, "editor")
        link_suggestions.complete_approval(
            self.db, sid, claimed["apply_token"], actor="editor", applied_effect={"repository_id": "created"},
        )
        self.assertEqual(link_suggestions.submit(self.db, repository_id="created", **fields)["status"], "already_reviewed")
        self.assertEqual(link_suggestions.submit(self.db, repository_id="another", **fields)["status"], "queued")

    def test_bound_and_merged_targets_match_during_and_after_approval(self) -> None:
        for original in (None, "alias"):
            with self.subTest(original=original):
                fields = {
                    "publication_id": f"W-{original}", "proposed_relation": link_suggestions.IMPLEMENTS,
                    "repository_url": "https://github.com/org/reused", "rationale": "Code release.",
                }
                sid = link_suggestions.submit(self.db, repository_id=original, **fields)["suggestion_id"]
                claimed = link_suggestions.claim_for_apply(self.db, sid, "editor")
                link_suggestions.record_apply_target(self.db, claimed, "Repository", "survivor")
                replay = link_suggestions.submit(self.db, repository_id="survivor", **fields)
                self.assertEqual(replay["status"], "already_queued")
                self.assertEqual(replay["suggestion_id"], sid)
                link_suggestions.complete_approval(
                    self.db, sid, claimed["apply_token"], actor="editor", applied_effect={"repository_id": "survivor"},
                )
                replay = link_suggestions.submit(self.db, repository_id="survivor", **fields)
                self.assertEqual(replay["status"], "already_reviewed")
                self.assertEqual(replay["suggestion_id"], sid)
                self.assertEqual(link_suggestions.submit(self.db, repository_id="other", **fields)["status"], "queued")

    def test_prior_decisions_match_old_keys_without_crossing_repository_identities(self) -> None:
        for original in (None, "original"):
            with self.subTest(original=original):
                fields = {
                    "publication_id": f"W-{original}", "proposed_relation": link_suggestions.MENTIONS,
                    "repository_url": "https://github.com/org/reused",
                }
                first = link_suggestions.submit(self.db, repository_id=original, rationale="First citation.", **fields)
                sid = first["suggestion_id"]
                link_suggestions.reject(self.db, sid, actor="editor")
                self.db[link_suggestions.COLLECTION].update_one({"_id": sid}, {"$set": {"dedup_key": "old-key"}})
                pending = [
                    link_suggestions.submit(self.db, repository_id=repo_id, rationale="Another citation.", **fields)["document"]
                    for repo_id in (original, "replacement")
                ]
                keys = [row["dedup_key"] for row in pending]
                priors = link_suggestions.prior_decisions(self.db, keys, pending=pending)
                self.assertEqual(set(priors), {keys[0]})
                self.assertEqual(priors[keys[0]]["_id"], sid)

    def test_merge_after_submission_preserves_the_queue_and_prior_decisions(self) -> None:
        fields = {
            "publication_id": "W1", "proposed_relation": link_suggestions.IMPLEMENTS,
            "repository_url": "https://github.com/org/moved", "rationale": "Code release.",
        }
        original = link_suggestions.submit(self.db, **fields, repository_id="before")
        sid = original["suggestion_id"]
        current = {**fields, "repository_id": "after", "repository_aliases": ("before",)}
        self.assertEqual(link_suggestions.submit(self.db, **current)["suggestion_id"], sid)
        link_suggestions.reject(self.db, sid, actor="editor")
        self.assertEqual(link_suggestions.submit(self.db, **current)["status"], "already_reviewed")
        current["rationale"] = "New evidence."
        pending = link_suggestions.submit(self.db, **current)["document"]
        key = pending["dedup_key"]
        self.db[link_suggestions.COLLECTION].insert_one({"status": "rejected", "repository_id": "after"})
        priors = link_suggestions.prior_decisions(self.db, [key], pending=[pending, {"repository_id": "missing"}])
        self.assertEqual(priors[key]["_id"], sid)

    def test_old_approval_for_another_repository_cannot_hide_a_new_submission(self) -> None:
        fields = {
            "publication_id": "W1", "proposed_relation": link_suggestions.IMPLEMENTS,
            "repository_id": "original", "rationale": "Code release.",
        }
        sid = link_suggestions.submit(self.db, **fields, repository_url="https://github.com/org/old")["suggestion_id"]
        claimed = link_suggestions.claim_for_apply(self.db, sid, "editor")
        link_suggestions.complete_approval(
            self.db, sid, claimed["apply_token"], actor="editor", applied_effect={"repository_id": "other"},
        )
        current = link_suggestions.submit(self.db, **fields, repository_url="https://github.com/org/new")
        self.assertEqual(current["status"], "queued")
        key = current["document"]["dedup_key"]
        self.assertEqual(link_suggestions.prior_decisions(self.db, [key], pending=[current["document"]]), {})

    def test_submit_dedup_prior_decision_and_queue_caps(self) -> None:
        link_suggestions.ensure_indexes(self.db)
        first = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_url="https://github.com/org/repo",
            rationale="Found official repo mentioned in paper appendix.",
            quote="Code available at github.com/org/repo",
        )
        self.assertEqual(first["status"], "queued")
        self.assertEqual(link_suggestions.count(self.db, status=link_suggestions.PENDING), 1)

        dup = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_url="https://github.com/org/repo",
            rationale="Second agent with slightly different wording",
        )
        self.assertEqual(dup["status"], "already_queued")
        self.assertEqual(dup["suggestion_id"], first["suggestion_id"])
        self.assertEqual(dup["document"]["submission_count"], 2)

        rejected = link_suggestions.reject(self.db, first["suggestion_id"], actor="user:roman", note="Not authored")
        self.assertEqual(rejected["status"], link_suggestions.REJECTED)
        self.assertEqual(link_suggestions.count(self.db, status=link_suggestions.PENDING), 0)
        self.assertEqual(link_suggestions.count(self.db, status=link_suggestions.REJECTED), 1)

        replay = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_url="https://github.com/org/repo",
            rationale="Found official repo mentioned in paper appendix.",
            quote="Code available at github.com/org/repo",
        )
        self.assertEqual(replay["status"], "already_reviewed")
        self.assertEqual(replay["suggestion_id"], first["suggestion_id"])

        reopened = link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_url="https://github.com/org/repo",
            rationale="Found author's confirmation in paper README on GitHub.",
            evidence_url="https://github.com/org/repo/blob/main/README.md",
        )
        self.assertEqual(reopened["status"], "queued")
        self.assertNotEqual(reopened["suggestion_id"], first["suggestion_id"])

        priors = link_suggestions.prior_decisions(self.db, [reopened["document"]["dedup_key"]])
        self.assertEqual(priors[reopened["document"]["dedup_key"]]["_id"], first["suggestion_id"])

        link_suggestions.submit(
            self.db,
            publication_id="W1",
            proposed_relation=link_suggestions.MENTIONS,
            repository_url="https://github.com/org/other",
            rationale="Second distinct pending item for W1.",
            max_per_publication=2,
            max_pending=5,
        )
        with self.assertRaises(link_suggestions.SuggestionQueueFull):
            link_suggestions.submit(
                self.db,
                publication_id="W1",
                proposed_relation=link_suggestions.FULL_TEXT,
                evidence_url="https://arxiv.org/pdf/2501.00001.pdf",
                rationale="Third pending item for W1 exceeds per-publication cap.",
                max_per_publication=2,
                max_pending=5,
            )
        with self.assertRaises(link_suggestions.SuggestionQueueFull):
            link_suggestions.submit(
                self.db,
                publication_id="W2",
                proposed_relation=link_suggestions.FULL_TEXT,
                evidence_url="https://arxiv.org/pdf/2501.00002.pdf",
                rationale="Global cap exceeded.",
                max_per_publication=5,
                max_pending=2,
            )

    def test_claim_lease_release_approval_and_ordering(self) -> None:
        moment = datetime(2026, 1, 1, tzinfo=UTC)
        with patch.object(link_suggestions, "_now", side_effect=[moment, moment + timedelta(seconds=1)]):
            s1 = link_suggestions.submit(
                self.db,
                publication_id="W1",
                proposed_relation=link_suggestions.IMPLEMENTS,
                repository_id="r1",
                rationale="First submission in queue.",
            )
            s2 = link_suggestions.submit(
                self.db,
                publication_id="W2",
                proposed_relation=link_suggestions.IMPLEMENTS,
                repository_id="r2",
                rationale="Second submission in queue.",
            )
        listed = link_suggestions.list_suggestions(self.db, status=link_suggestions.PENDING)
        self.assertEqual([row["_id"] for row in listed], [s1["suggestion_id"], s2["suggestion_id"]])

        claimed = link_suggestions.claim_for_apply(self.db, s1["suggestion_id"], "user:editor")
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["status"], link_suggestions.APPLYING)
        self.assertTrue(claimed["active"])
        self.assertIsNone(link_suggestions.claim_for_apply(self.db, s1["suggestion_id"], "user:other"))
        self.assertIsNone(link_suggestions.reject(self.db, s1["suggestion_id"], actor="user:other"))
        self.assertFalse(link_suggestions.is_recoverable(claimed))
        self.assertIsNone(link_suggestions.claim_for_recovery(self.db, s1["suggestion_id"], "user:other"))

        self.db[link_suggestions.COLLECTION].update_one(
            {"_id": s1["suggestion_id"]},
            {"$set": {"applying_at": claimed["applying_at"] - timedelta(seconds=link_suggestions.APPLYING_LEASE_SECONDS + 10)}},
        )
        self.assertIsNone(link_suggestions.claim_for_apply(self.db, s1["suggestion_id"], "user:editor2"))
        self.assertIsNone(link_suggestions.reject(self.db, s1["suggestion_id"], actor="user:editor2"))
        reclaimed = link_suggestions.claim_for_recovery(self.db, s1["suggestion_id"], "user:editor2")
        self.assertIsNotNone(reclaimed)
        self.assertNotEqual(reclaimed["apply_token"], claimed["apply_token"])

        self.assertTrue(link_suggestions.release_claim(self.db, s1["suggestion_id"], reclaimed["apply_token"]))
        released_doc = link_suggestions.get(self.db, s1["suggestion_id"])
        self.assertEqual(released_doc["status"], link_suggestions.PENDING)
        self.assertTrue(released_doc["active"])

        final_claim = link_suggestions.claim_for_apply(self.db, s1["suggestion_id"], "user:editor")
        approved = link_suggestions.complete_approval(
            self.db,
            s1["suggestion_id"],
            final_claim["apply_token"],
            actor="user:editor",
            note="Verified in README",
            applied_effect={"action": "implements"},
        )
        self.assertEqual(approved["status"], link_suggestions.APPROVED)
        self.assertFalse(approved["active"])
        self.assertEqual(link_suggestions.count(self.db, status=link_suggestions.APPROVED), 1)

        c2 = link_suggestions.claim_for_apply(self.db, s2["suggestion_id"], "user:crashed")
        self.assertIsNotNone(c2)
        self.assertTrue(link_suggestions.mark_needs_recovery(self.db, s2["suggestion_id"], c2["apply_token"], reason="uncertain"))
        self.assertTrue(link_suggestions.is_recoverable(link_suggestions.get(self.db, s2["suggestion_id"])))
        self.assertIsNone(link_suggestions.reject(self.db, s2["suggestion_id"], actor="user:editor"))
        self.db[link_suggestions.COLLECTION].update_one(
            {"_id": s2["suggestion_id"]},
            {"$set": {"applying_at": c2["applying_at"] - timedelta(seconds=link_suggestions.APPLYING_LEASE_SECONDS + 10)}},
        )
        self.assertIsNone(link_suggestions.reject(self.db, s2["suggestion_id"], actor="user:editor"))
        recovered_c2 = link_suggestions.claim_for_recovery(self.db, s2["suggestion_id"], "user:editor")
        self.assertIsNotNone(recovered_c2)
        self.assertTrue(link_suggestions.release_claim(self.db, s2["suggestion_id"], recovered_c2["apply_token"]))
        rejected_after_recover = link_suggestions.reject(
            self.db, s2["suggestion_id"], actor="user:editor", note="Recovered then rejected"
        )
        self.assertIsNotNone(rejected_after_recover)
        self.assertEqual(rejected_after_recover["status"], link_suggestions.REJECTED)
        self.assertFalse(rejected_after_recover["active"])
        self.assertNotIn("apply_token", rejected_after_recover)

    def test_legacy_applying_row_counts_toward_both_limits(self) -> None:
        collection = self.db[link_suggestions.COLLECTION]
        collection.insert_one({"_id": "legacy", "publication_id": "W1", "status": link_suggestions.APPLYING})
        link_suggestions.ensure_indexes(self.db)
        for pub, global_limit, pub_limit in [("W2", 1, 2), ("W1", 2, 1)]:
            with self.subTest(pub=pub), self.assertRaises(link_suggestions.SuggestionQueueFull):
                link_suggestions.submit(
                    self.db, publication_id=pub, proposed_relation=link_suggestions.MENTIONS,
                    repository_id="repo", rationale="Found in paper",
                    max_pending=global_limit, max_per_publication=pub_limit,
                )

    def test_tied_submission_times_order_by_id(self) -> None:
        moment = datetime(2026, 1, 1, tzinfo=UTC)
        ids = [UUID(int=2 << 32), UUID(int=1 << 32)]
        with (
            patch.object(link_suggestions, "_now", return_value=moment),
            patch.object(link_suggestions, "uuid4", side_effect=ids),
        ):
            first, second = [
                link_suggestions.submit(
                    self.db, publication_id=pub, proposed_relation=link_suggestions.MENTIONS,
                    repository_id="repo", rationale="Found in paper",
                )["suggestion_id"]
                for pub in ("W1", "W2")
            ]
        rows = link_suggestions.list_suggestions(self.db)
        self.assertEqual([row["_id"] for row in rows], [second, first])

    def test_concurrent_distinct_claims_cannot_exceed_either_limit(self) -> None:
        for global_limit, pub_limit, pubs in [(1, 10, ("W1", "W2")), (10, 1, ("W1", "W1"))]:
            with self.subTest(global_limit=global_limit, pub_limit=pub_limit):
                self._assert_concurrent_limit(global_limit, pub_limit, pubs)

    def _assert_concurrent_limit(self, global_limit: int, pub_limit: int, pubs: tuple[str, str]) -> None:
        db = self.db.client[f"race_{global_limit}"]
        link_suggestions.ensure_indexes(db)
        first_insert = Barrier(2)
        thread = local()
        collection = db[link_suggestions.COLLECTION]
        insert = collection.insert_one

        def synchronized_insert(doc: dict):
            if pub_limit == 1:
                # Model workers that saw different free global slots. Only the
                # per-publication unique index can reject this collision.
                doc["queue_slot"] = int(doc["repository_id"].removeprefix("repo"))
            if not getattr(thread, "attempted", False):
                thread.attempted = True
                first_insert.wait(timeout=5)
            return insert(doc)

        def submit(index):
            try:
                return link_suggestions.submit(
                    db, publication_id=pubs[index], proposed_relation=link_suggestions.MENTIONS,
                    repository_id=f"repo{index}", rationale="Found in paper",
                    max_pending=global_limit, max_per_publication=pub_limit,
                )["status"]
            except link_suggestions.SuggestionQueueFull:
                return "full"

        with patch.object(collection, "insert_one", side_effect=synchronized_insert), ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(pool.map(submit, (0, 1)), ["queued", "full"])
        self.assertEqual(link_suggestions.count(db), 1)
        winner = collection.find_one()
        link_suggestions.reject(db, winner["_id"], actor="editor")
        loser = 1 if winner["repository_id"] == "repo0" else 0
        self.assertEqual(submit(loser), "queued")

    def test_ensure_indexes_uses_active_boolean_filter_and_fails_loudly(self) -> None:
        link_suggestions.ensure_indexes(self.db)
        indexes = self.db[link_suggestions.COLLECTION].index_information()
        self.assertEqual(indexes["uniq_active_dedup_key"]["partialFilterExpression"], {"active": True})
        self.assertTrue(indexes["uniq_active_dedup_key"]["unique"])

        collection = self.db[link_suggestions.COLLECTION]
        with (
            patch.object(collection, "create_index", side_effect=OperationFailure("index failed")),
            self.assertRaises(OperationFailure),
        ):
            link_suggestions.ensure_indexes(self.db)

    def test_concurrent_winner_reviewed_before_insert_retry(self) -> None:
        collection = self.db[link_suggestions.COLLECTION]
        insert = collection.insert_one

        def reviewed_during_collision(doc: dict) -> None:
            insert({**doc, "_id": "concurrent-winner"})
            link_suggestions.reject(self.db, "concurrent-winner", actor="editor")
            raise DuplicateKeyError("deduplication race")

        with patch.object(collection, "insert_one", side_effect=reviewed_during_collision):
            result = link_suggestions.submit(
                self.db, publication_id="W1", proposed_relation=link_suggestions.MENTIONS,
                repository_id="repo", rationale="Found in paper",
            )
        self.assertEqual(result["status"], "already_reviewed")
        self.assertEqual(result["suggestion_id"], "concurrent-winner")
        self.assertEqual(link_suggestions.count(self.db), 0)

    def test_submit_handles_concurrent_duplicate_key_error(self) -> None:
        s = link_suggestions.submit(
            self.db,
            publication_id="W_RACE",
            proposed_relation=link_suggestions.IMPLEMENTS,
            repository_url="https://github.com/org/race",
            rationale="First winner of race.",
        )
        collection = self.db[link_suggestions.COLLECTION]
        key = s["document"]["dedup_key"]
        original_find_one_and_update = collection.find_one_and_update
        calls = {"count": 0}

        def race_find_one_and_update(*args, **kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                return None  # Pretend concurrent insert happened between first check and insert_one.
            return original_find_one_and_update(*args, **kwargs)

        with (
            patch.object(collection, "find_one_and_update", side_effect=race_find_one_and_update),
            patch.object(collection, "insert_one", side_effect=DuplicateKeyError("dup")),
        ):
            raced = link_suggestions.submit(
                self.db,
                publication_id="W_RACE",
                proposed_relation=link_suggestions.IMPLEMENTS,
                repository_url="https://github.com/org/race",
                rationale="Second concurrent submission.",
            )
        self.assertEqual(raced["status"], "already_queued")
        self.assertEqual(raced["suggestion_id"], s["suggestion_id"])
        self.assertEqual(raced["document"]["dedup_key"], key)
        self.assertEqual(raced["document"]["submission_count"], 2)
