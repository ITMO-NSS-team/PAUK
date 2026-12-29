import unittest
from unittest import mock

import mongomock

from pauk.models import GitHubMatchResult, Person, Publication
from pauk.models.publication import ArxivSource
from pauk.pipeline.github_matches import apply_matches, withdraw_matches
from pauk.storage import PreparedStore
from pauk.storage.prepared import (
    REVISIONS,
    PreparedRowMissing,
    PreparedWriteConflict,
    PreparedWriteRejected,
    trim_revisions,
)


class PreparedStoreTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]

    def test_write_then_read_round_trip(self):
        store = PreparedStore(self.db, "sample")
        store.write_models("publications", [Publication(id="W1", title="Paper")])
        rows = list(store.read_models("publications", Publication))
        self.assertEqual([r.id for r in rows], ["W1"])
        self.assertEqual(rows[0].title, "Paper")

    def test_read_is_scoped_to_its_own_group(self):
        PreparedStore(self.db, "group-a").write_models("publications", [Publication(id="W1", title="Paper")])
        other = PreparedStore(self.db, "group-b")
        self.assertEqual(list(other.read_models("publications", Publication)), [])

    def test_get_models_finds_a_document_regardless_of_group(self):
        PreparedStore(self.db, "group-a").write_models(
            "publications", [Publication(id="W1", title="Paper", has_code=True)]
        )
        store_b = PreparedStore(self.db, "group-b")
        # group-b never touched W1, so the group-scoped read doesn't see it...
        self.assertEqual(list(store_b.read_models("publications", Publication)), [])
        # ...but a targeted lookup by id crosses the group boundary.
        [found] = list(store_b.get_models("publications", ["W1"], Publication))
        self.assertEqual(found.id, "W1")
        self.assertTrue(found.has_code)

    def test_get_models_skips_unknown_ids_without_erroring(self):
        store = PreparedStore(self.db, "sample")
        self.assertEqual(list(store.get_models("publications", ["ghost"], Publication)), [])

    def test_conditional_edit_retries_without_erasing_a_new_independent_source(self):
        author = Person(id="A1", is_itmo=True)
        apply_matches(author, [GitHubMatchResult(login="coder42", email="account@lab.test")])
        PreparedStore(self.db, "original").write_models("persons", [author])
        collection = self.db.persons
        update = collection.update_one
        collided = False

        def concurrent_source(query, change, **kwargs):
            nonlocal collided
            if "_version" in query and not collided:
                collided = True
                update({"_id": author.id}, {"$set": {"email": "independent@lab.test", "orcid": "ORCID-new"},
                                           "$inc": {"_version": 1}})
            return update(query, change, **kwargs)

        with mock.patch.object(collection, "update_one", side_effect=concurrent_source):
            result = PreparedStore(self.db, "handoff").modify_model(
                "persons", author.id, Person, lambda person: withdraw_matches(person, {"coder42"}))

        self.assertIsNone(result.github)
        self.assertEqual(result.email, "independent@lab.test")
        self.assertEqual(result.orcid, "ORCID-new")
        saved = collection.find_one({"_id": author.id})
        self.assertEqual(set(saved["groups"]), {"original", "handoff"})
        self.assertEqual(saved["_version"], 3)
        (revision,) = self.db[REVISIONS].find({})
        self.assertEqual(revision["snapshot"]["email"], "independent@lab.test")

    def test_conditional_edit_does_not_recreate_a_deleted_person(self):
        store = PreparedStore(self.db, "sample")
        with self.assertRaises(PreparedWriteConflict):
            store.modify_model("persons", "missing", Person, lambda person: None)
        self.assertEqual(self.db.persons.count_documents({}), 0)

    def test_a_noop_conditional_edit_claims_the_group_without_an_extra_revision(self):
        author = Person(id="A1", is_itmo=True)
        PreparedStore(self.db, "original").write_models("persons", [author])

        result = PreparedStore(self.db, "context").modify_model("persons", author.id, Person, lambda person: None)

        self.assertEqual(result, author)
        saved = self.db.persons.find_one({"_id": author.id})
        self.assertEqual(set(saved["groups"]), {"original", "context"})
        self.assertEqual(saved["_version"], 1)
        self.assertEqual(self.db[REVISIONS].count_documents({}), 0)

    def test_a_conditional_edit_cannot_overwrite_another_identity(self):
        store = PreparedStore(self.db, "sample")
        store.write_models("persons", [Person(id=pid, is_itmo=True) for pid in ("A1", "A2")])
        before = list(self.db.persons.find({}).sort("_id"))

        with self.assertRaisesRegex(ValueError, "identity"):
            store.modify_model("persons", "A1", Person, lambda person: setattr(person, "id", "A2"))

        self.assertEqual(list(self.db.persons.find({}).sort("_id")), before)

    def test_merged_id_lookup_returns_the_survivor_without_adding_it_to_the_group(self):
        owner = Person(id="A2", is_itmo=True, merged_ids=["A1"])
        PreparedStore(self.db, "other").write_models("persons", [owner])
        store = PreparedStore(self.db, "sample")
        before = self.db.persons.find_one({"id": "A2"})

        self.assertEqual(list(store.get_models("persons", ["A1"], Person)), [])
        self.assertEqual(list(store.get_models("persons", ["A1", "A2"], Person, include_merged=True)), [owner])
        self.assertEqual(list(store.read_models("persons", Person)), [])
        self.assertEqual(self.db.persons.find_one({"id": "A2"}), before)

    def test_second_group_writing_a_row_adds_provenance_without_hiding_it_from_the_first(self):
        PreparedStore(self.db, "group-a").write_models(
            "publications", [Publication(id="W1", title="Paper", has_code=True)]
        )
        store_b = PreparedStore(self.db, "group-b")
        [existing] = list(store_b.get_models("publications", ["W1"], Publication))
        existing.abstract = "seen by group b too"
        store_b.write_models("publications", [existing])

        [seen_by_a] = list(PreparedStore(self.db, "group-a").read_models("publications", Publication))
        self.assertTrue(seen_by_a.has_code)
        self.assertEqual(seen_by_a.abstract, "seen by group b too")
        [seen_by_b] = list(store_b.read_models("publications", Publication))
        self.assertEqual(seen_by_b.id, "W1")

    def test_write_rows_round_trips_plain_dicts_keyed_by_publication_id(self):
        # RepoLink has no "id" field of its own - it's keyed by publication_id.
        store = PreparedStore(self.db, "sample")
        store.write_rows("repo_links", [{"publication_id": "W1", "links": []}])
        rows = list(store.read_rows("repo_links"))
        self.assertEqual(rows, [{"publication_id": "W1", "links": []}])

    def test_first_write_sets_version_to_one_and_creates_no_revision(self):
        store = PreparedStore(self.db, "sample")
        store.write_models("publications", [Publication(id="W1", title="Paper")])
        self.assertEqual(self.db.publications.find_one({"_id": "W1"})["_version"], 1)
        self.assertEqual(self.db.revisions.count_documents({}), 0)

    def test_rewriting_identical_content_does_not_bump_version_or_create_revision(self):
        store = PreparedStore(self.db, "sample")
        store.write_models("publications", [Publication(id="W1", title="Paper")])
        store.write_models("publications", [Publication(id="W1", title="Paper")])
        self.assertEqual(self.db.publications.find_one({"_id": "W1"})["_version"], 1)
        self.assertEqual(self.db.revisions.count_documents({}), 0)

    def test_clearing_a_field_to_none_actually_removes_it(self):
        store = PreparedStore(self.db, "sample")
        store.write_models("publications", [Publication(id="W1", title="Paper", journal="Old Journal")])
        [row] = list(store.read_models("publications", Publication))
        self.assertEqual(row.journal, "Old Journal")

        row.journal = None
        store.write_models("publications", [row])
        [row] = list(store.read_models("publications", Publication))
        self.assertIsNone(row.journal)

    def test_clearing_supplemental_sources_removes_stale_arxiv_urls(self):
        store = PreparedStore(self.db, "sample")
        pub = Publication(id="W1", title="Paper", arxiv_sources=[ArxivSource(url="https://arxiv.org/pdf/2401.01234")])
        store.write_models("publications", [pub])
        pub.arxiv_sources.clear()
        store.upsert_models("publications", [pub])
        self.assertEqual(next(store.read_models("publications", Publication)).arxiv_sources, [])
        store.write_models("publications", [pub])
        self.assertEqual(self.db.publications.find_one("W1")["_version"], 2)

    def test_writing_changed_content_bumps_version_and_archives_old_snapshot(self):
        store = PreparedStore(self.db, "sample")
        store.write_models("publications", [Publication(id="W1", title="Paper")])
        store.write_models("publications", [Publication(id="W1", title="Paper v2")])

        current = self.db.publications.find_one({"_id": "W1"})
        self.assertEqual(current["_version"], 2)
        self.assertEqual(current["title"], "Paper v2")

        [revision] = list(self.db.revisions.find({}))
        self.assertEqual(revision["entity_type"], "publications")
        self.assertEqual(revision["entity_id"], "W1")
        self.assertEqual(revision["version"], 1)
        self.assertEqual(revision["snapshot"]["title"], "Paper")
        self.assertEqual(revision["replaced_by_group"], "sample")

    def test_legacy_document_without_version_gets_backfilled_with_no_revision(self):
        # Simulates a document written before _version existed: same content
        # a real write_rows call would have produced, but no _version field.
        row = Publication(id="W1", title="Paper").model_dump(mode="json", by_alias=True, exclude_none=True)
        self.db.publications.insert_one({"_id": "W1", **row, "groups": ["sample"]})
        store = PreparedStore(self.db, "sample")
        store.write_models("publications", [Publication(id="W1", title="Paper")])

        self.assertEqual(self.db.publications.find_one({"_id": "W1"})["_version"], 1)
        self.assertEqual(self.db.revisions.count_documents({}), 0)

    def test_legacy_document_without_version_that_also_changed_gets_version_one_and_no_crash(self):
        row = Publication(id="W1", title="Paper").model_dump(mode="json", by_alias=True, exclude_none=True)
        self.db.publications.insert_one({"_id": "W1", **row, "groups": ["sample"]})
        store = PreparedStore(self.db, "sample")
        store.write_models("publications", [Publication(id="W1", title="Paper v2")])

        current = self.db.publications.find_one({"_id": "W1"})
        self.assertEqual(current["_version"], 1)
        self.assertEqual(current["title"], "Paper v2")
        [revision] = list(self.db.revisions.find({}))
        self.assertEqual(revision["snapshot"]["title"], "Paper")

    def test_version_field_is_not_leaked_through_read_rows(self):
        store = PreparedStore(self.db, "sample")
        store.write_models("publications", [Publication(id="W1", title="Paper")])
        [row] = list(store.read_rows("publications"))
        self.assertNotIn("_version", row)

    def test_conditional_insert_merges_with_a_concurrent_insert(self):
        first = PreparedStore(self.db, "first")
        second = PreparedStore(self.db, "second")
        insert = self.db.publications.insert_one

        def insert_second_first(row):
            second.upsert_models("publications", [Publication(id="W1", title="Published")])
            return insert(row)

        with mock.patch.object(self.db.publications, "insert_one", side_effect=insert_second_first):
            pub = first.modify_model("publications", "W1", Publication,
                                     lambda row: setattr(row, "year", 2026), create=Publication(id="W1", title="Seed"))
        self.assertEqual(pub.title, "Published")
        self.assertEqual(pub.year, 2026)
        self.assertCountEqual(self.db.publications.find_one({"_id": "W1"})["groups"], ["first", "second"])

    def test_conditional_group_edit_detects_membership_removed_after_read(self):
        first = PreparedStore(self.db, "first")
        pub = Publication(id="W1", title="Published")
        first.upsert_models("publications", [pub])
        PreparedStore(self.db, "second").upsert_models("publications", [pub])

        def detach_then_edit(row):
            first.write_models("publications", [])
            row.title = "Not in scope"

        with self.assertRaises(PreparedRowMissing):
            first.modify_model("publications", "W1", Publication, detach_then_edit, in_group=True)
        current = self.db.publications.find_one({"_id": "W1"})
        self.assertEqual(current["title"], "Published")
        self.assertEqual(current["groups"], ["second"])

    def test_rejected_edit_restores_existing_values_and_preserves_group_claims(self):
        first = PreparedStore(self.db, "first")
        second = PreparedStore(self.db, "second")
        third = PreparedStore(self.db, "third")
        pub = Publication(id="W1", title="Published")
        second.upsert_models("publications", [pub])

        def verify(written):
            third.upsert_models("publications", [written])
            return False

        with self.assertRaises(PreparedWriteRejected):
            first.modify_model("publications", "W1", Publication, lambda row: setattr(row, "year", 2026), confirm=verify)
        current = self.db.publications.find_one({"_id": "W1"})
        self.assertNotIn("year", current)
        self.assertCountEqual(current["groups"], ["second", "third"])

    def test_rejected_edit_cannot_revert_a_more_recent_edit(self):
        first = PreparedStore(self.db, "first")
        second = PreparedStore(self.db, "second")
        first.upsert_models("publications", [Publication(id="W1", title="Published")])

        def verify(_written):
            second.modify_model("publications", "W1", Publication, lambda row: setattr(row, "title", "New"))
            return False

        with self.assertRaisesRegex(PreparedWriteConflict, "before the edit could be reverted"):
            first.modify_model("publications", "W1", Publication, lambda row: setattr(row, "title", "Old"), confirm=verify)
        [current] = first.read_models("publications", Publication)
        self.assertEqual(current.title, "New")


class TrimRevisionsTest(unittest.TestCase):
    """The archive of replaced rows is the other history that only grows.

    Every real change files the whole previous document, so in a working
    database it can outweigh the rows it is the history of.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        self.db[REVISIONS].insert_many([
            {"entity_type": "persons", "entity_id": "A1", "version": 1,
             "snapshot": {}, "replaced_at": "2024-01-01T10:00:00"},
            {"entity_type": "persons", "entity_id": "A1", "version": 2,
             "snapshot": {}, "replaced_at": "2025-06-01T10:00:00"},
            {"entity_type": "publications", "entity_id": "W1", "version": 1,
             "snapshot": {}, "replaced_at": "2026-09-01T10:00:00"},
        ])

    def left(self):
        return sorted((row["entity_id"], row["version"]) for row in self.db[REVISIONS].find())

    def test_counting_changes_nothing(self):
        self.assertEqual(trim_revisions(self.db, "2026-01-01T00:00:00"),
                         {"revisions_matched": 2, "revisions_removed": 0})
        self.assertEqual(len(self.left()), 3)

    def test_applying_removes_what_it_counted(self):
        self.assertEqual(trim_revisions(self.db, "2026-01-01T00:00:00", apply=True),
                         {"revisions_matched": 2, "revisions_removed": 2})
        self.assertEqual(self.left(), [("W1", 1)])

    def test_the_cutoff_is_compared_as_text_because_the_stamps_are(self):
        trim_revisions(self.db, "2025-01-01T00:00:00", apply=True)
        self.assertEqual(self.left(), [("A1", 2), ("W1", 1)])

    def test_nothing_old_enough_means_nothing_happens(self):
        self.assertEqual(trim_revisions(self.db, "2000-01-01T00:00:00", apply=True),
                         {"revisions_matched": 0, "revisions_removed": 0})
        self.assertEqual(len(self.left()), 3)

    def test_a_row_still_being_versioned_is_not_disturbed(self):
        # What is trimmed is history. The live document and its _version
        # live in the prepared collection and are not touched here.
        store = PreparedStore(self.db, "sample")
        store.write_rows("persons", [{"id": "A1", "name_raw": "Ivan"}])
        trim_revisions(self.db, "2030-01-01T00:00:00", apply=True)
        self.assertEqual(self.db.persons.find_one({"_id": "A1"})["name_raw"], "Ivan")
