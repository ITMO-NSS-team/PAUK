import tempfile
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pauk.graph.jsonl_loader import load_prepared_rows
from pauk.graph.load import ENTITY_FILES
from pauk.graph.unmerge import SPLIT_CHECKPOINTS, NothingToRebuild, rebuildable, split_person
from pauk.ingest.contracts import IncomingAuthor
from pauk.ingest.identity import IdentityResolver
from pauk.models import Publication
from pauk.pipeline.normalize import OpenAlexNormalizer
from pauk.pipeline.stages.dedup import DedupStage
from pauk.settings import Settings
from pauk.storage import PreparedStore, RawStore
from pauk.storage.person_merge_sources import COLLECTION, preserve, snapshots
from pauk.storage.prepared import trim_revisions
from tests.unit.test_unmerge import UnmergeTest, person


class ArchivedPersonMergeTest(UnmergeTest):
    def setUp(self):
        super().setUp()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.stage = DedupStage(
            self.prepared, RawStore(self.db, self.prepared.group),
            Settings(data_dir=Path(temporary.name), person_resolution_enabled=False),
        )

    def republish(self):
        load_prepared_rows(self.graph, {
            filename: list(self.prepared.read_rows(entity)) for entity, filename in ENTITY_FILES.items()
        })

    def prepared_fold(self):
        self.stage._dedup_persons()
        self.republish()

    def seed_pair(self):
        self.publish(
            person("A1", "Ivan Smirnov", works=["W1"], orcid="0000-0002-1825-0097", other_names=["Original A"]),
            person("A2", "I. Smirnov", works=["W2"], orcid="0000-0002-1825-0097", other_names=["Original B"]),
        )

    def test_deleted_prepared_person_is_rebuilt_and_republish_keeps_the_split(self):
        self.seed_pair()
        self.prepared_fold()
        self.assertIsNone(self.db.persons.find_one({"id": "A2"}))
        self.assertEqual(rebuildable(self.db, ["A1", "A2"]), {"A1", "A2"})
        split_person(self.graph, self.db, ["A1", "A2"])
        self.assertEqual(self.edges("A1"), {("AUTHORED", "W1")})
        self.assertEqual(self.edges("A2"), {("AUTHORED", "W2")})
        rows = {row["id"]: row for row in self.prepared.read_rows("persons")}
        self.assertEqual(rows["A1"]["merged_ids"], [])
        self.assertEqual(rows["A1"]["other_names"], ["Original A"])
        self.assertEqual(rows["A2"]["other_names"], ["Original B"])
        self.republish()
        self.assertEqual(self.edges("A1"), {("AUTHORED", "W1")})
        self.assertEqual(self.edges("A2"), {("AUTHORED", "W2")})

    def test_revision_trimming_does_not_remove_undo_sources(self):
        self.seed_pair()
        self.prepared_fold()
        trim_revisions(self.db, "9999", apply=True)
        self.assertEqual(self.db.revisions.count_documents({}), 0)
        self.assertEqual(self.db[COLLECTION].count_documents({}), 2)
        split_person(self.graph, self.db, ["A1", "A2"])
        self.assertIn(("Person", "A2"), self.graph.nodes)

    def test_repeated_preservation_is_idempotent(self):
        self.seed_pair()
        preserve(self.db, ["A1", "A2"])
        preserve(self.db, ["A2", "A1"])
        self.assertEqual(self.db[COLLECTION].count_documents({}), 2)

    def test_failed_preservation_prevents_prepared_mutations(self):
        self.seed_pair()
        before = list(self.db.persons.find().sort("id"))
        graph_before = deepcopy((self.graph.nodes, self.graph.relationships))
        with (
            patch.object(self.db[COLLECTION], "update_one", side_effect=RuntimeError("archive unavailable")),
            self.assertRaisesRegex(RuntimeError, "archive unavailable"),
        ):
            self.stage._dedup_persons()
        self.assertEqual(list(self.db.persons.find().sort("id")), before)
        self.assertEqual((self.graph.nodes, self.graph.relationships), graph_before)

    def test_missing_participant_prevents_partial_archiving(self):
        self.seed_pair()
        with self.assertRaisesRegex(ValueError, "cannot preserve every person"):
            preserve(self.db, ["A1", "missing"])
        self.assertEqual(self.db[COLLECTION].count_documents({}), 0)

    def test_missing_survivor_source_refuses_before_mutation(self):
        self.seed_pair()
        self.prepared_fold()
        self.db[COLLECTION].delete_many({"person_id": "A1"})
        before = deepcopy((self.graph.nodes, self.graph.relationships))
        prepared_before = list(self.db.persons.find())
        with self.assertRaises(NothingToRebuild):
            split_person(self.graph, self.db, ["A1", "A2"])
        self.assertEqual((self.graph.nodes, self.graph.relationships), before)
        self.assertEqual(list(self.db.persons.find()), prepared_before)

    def test_archived_authorship_flags_and_emails_return_to_their_owners(self):
        first = person("A1", "Ivan Smirnov", works=["W1", "W2"], orcid="0000-0002-1825-0097", emails=["a@example.org"])
        second = person("A2", "I. Smirnov", works=["W1"], orcid="0000-0002-1825-0097", emails=["b@example.org"])
        first.authored[0].is_corresponding = False
        second.authored[0].is_corresponding = True
        self.publish(first, second)
        self.prepared_fold()
        split_person(self.graph, self.db, ["A1", "A2"])
        self.republish()
        for identifier, corresponding, email in (("A1", False, "a@example.org"), ("A2", True, "b@example.org")):
            self.assertEqual(self.graph.nodes[("Person", identifier)]["emails"], [email])
            edge = self.graph.relationships[("Person", "AUTHORED", "Publication", identifier, "W1")]
            self.assertEqual(edge["is_corresponding"], corresponding)

    def test_split_restores_identity_keys_and_source_record_authors(self):
        orcid = "0000-0002-1825-0097"
        first = person("A1", "Ivan Smirnov", works=["W1"], orcid=orcid)
        second = person("A2", "I. Smirnov", works=["W2"], orcid=orcid)
        self.publish(first, second)
        self.prepared.write_models("publications", [
            Publication(
                id=publication_id,
                title=publication_id,
                schema_version=2,
                source_records=[{
                    "key": f"openalex:{publication_id}",
                    "source": "openalex",
                    "source_id": publication_id,
                    "title": publication_id,
                    "authors": [{
                        "person_id": person_id,
                        "name": name,
                        "position": 1,
                        "identifiers": [{"scheme": "openalex", "value": person_id}],
                    }],
                }],
            )
            for publication_id, person_id, name in (
                ("W1", "A1", "Ivan Smirnov"),
                ("W2", "A2", "I. Smirnov"),
            )
        ])
        self.db.identity_keys.insert_many([
            {
                "_id": f"person:openalex:{person_id}",
                "entity": "person",
                "scheme": "openalex",
                "normalized_value": person_id,
                "entity_id": person_id,
            }
            for person_id in ("A1", "A2")
        ])

        self.prepared_fold()
        self.assertEqual(
            self.db.identity_keys.find_one({"_id": "person:openalex:A2"})["entity_id"],
            "A1",
        )
        folded = self.db.publications.find_one({"id": "W2"})
        self.assertEqual(folded["source_records"][0]["authors"][0]["person_id"], "A1")
        self.assertEqual(folded["versions"][0]["authors"][0]["person_id"], "A1")

        split_person(self.graph, self.db, ["A1", "A2"])

        self.assertEqual(
            self.db.identity_keys.find_one({"_id": "person:openalex:A2"})["entity_id"],
            "A2",
        )
        restored = self.db.publications.find_one({"id": "W2"})
        self.assertEqual(restored["source_records"][0]["authors"][0]["person_id"], "A2")
        self.assertEqual(restored["versions"][0]["authors"][0]["person_id"], "A2")
        resolved = IdentityResolver(self.db).person_id(
            IncomingAuthor(
                source_author_id="A2",
                name="I. Smirnov",
                position=1,
                identifiers=[{"scheme": "openalex", "value": "A2"}],
            ),
            "openalex",
            "openalex:W2",
        )
        self.assertEqual(resolved, "A2")

    def test_split_recreates_missing_exclusive_source_identity_with_checkpointed_retry(self):
        self.seed_pair()
        self.prepared_fold()
        self.assertIsNone(self.db.identity_keys.find_one({"_id": "person:openalex:A2"}))
        with (
            patch("pauk.graph.unmerge._give_back", side_effect=RuntimeError("pause after identity restore")),
            self.assertRaisesRegex(RuntimeError, "pause after identity restore"),
        ):
            split_person(self.graph, self.db, ["A1", "A2"])
        identity = self.db.identity_keys.find_one({"_id": "person:openalex:A2"})
        self.assertEqual(identity["entity_id"], "A2")
        self.assertEqual(identity["normalized_value"], "A2")
        split_person(self.graph, self.db, ["A1", "A2"])
        self.assertEqual(self.db.identity_keys.find_one({"_id": identity["_id"]}), identity)
        self.assertEqual(self.graph.nodes[("Person", "A1")]["merged_ids"], [])

    def test_split_restores_exclusive_named_source_without_overriding_identity_evidence(self):
        self.publish(
            person("A1", "Ivan Smirnov", works=["W1"], orcid="0000-0002-1825-0097"),
            person("A2", "I. Smirnov", works=["W1"], orcid="0000-0002-1825-0097"),
        )
        self.prepared_fold()
        self.db.publications.update_one(
            {"id": "W1"},
            {
                "$set": {
                    "source_records": [
                        {
                            "source": "openalex",
                            "source_id": "W1",
                            "key": "openalex:W1",
                            "authors": [{"person_id": "A1", "name": "I. Smirnov", "position": 1}],
                        }
                    ]
                }
            },
        )
        split_person(self.graph, self.db, ["A1", "A2"])
        source = self.db.publications.find_one({"id": "W1"})["source_records"][0]
        self.assertEqual(source["authors"][0]["person_id"], "A2")

    def test_identity_owner_conflict_refuses_before_restoring_prepared_rows(self):
        self.seed_pair()
        self.prepared_fold()
        self.db.identity_keys.insert_one({
            "_id": "person:openalex:A2",
            "entity": "person",
            "scheme": "openalex",
            "normalized_value": "A2",
            "entity_id": "per_third_party",
        })
        graph_before = deepcopy((self.graph.nodes, self.graph.relationships))
        prepared_before = list(self.db.persons.find())

        with self.assertRaisesRegex(NothingToRebuild, "owned by per_third_party"):
            split_person(self.graph, self.db, ["A1", "A2"])

        self.assertEqual((self.graph.nodes, self.graph.relationships), graph_before)
        self.assertEqual(list(self.db.persons.find()), prepared_before)

    def test_interrupted_graph_split_can_resume_while_fold_marker_remains(self):
        self.seed_pair()
        self.prepared_fold()

        with patch(
            "pauk.graph.unmerge._take_off",
            side_effect=RuntimeError("interrupted"),
        ), self.assertRaisesRegex(RuntimeError, "interrupted"):
            split_person(self.graph, self.db, ["A1", "A2"])

        self.assertIn(("Person", "A2"), self.graph.nodes)
        self.assertIn("A2", self.graph.nodes[("Person", "A1")]["merged_ids"])

        split_person(self.graph, self.db, ["A1", "A2"])

        self.assertNotIn("A2", self.graph.nodes[("Person", "A1")]["merged_ids"])
        self.assertEqual(self.edges("A1"), {("AUTHORED", "W1")})
        self.assertEqual(self.edges("A2"), {("AUTHORED", "W2")})

    def test_override_failure_leaves_graph_split_resumable(self):
        self.seed_pair()
        self.prepared_fold()

        with patch(
            "pauk.graph.unmerge.apply_overrides",
            side_effect=RuntimeError("override interrupted"),
        ), self.assertRaisesRegex(RuntimeError, "override interrupted"):
            split_person(self.graph, self.db, ["A1", "A2"])

        self.assertIn(("Person", "A2"), self.graph.nodes)
        self.assertIn("A2", self.graph.nodes[("Person", "A1")]["merged_ids"])

        split_person(self.graph, self.db, ["A1", "A2"])

        self.assertNotIn("A2", self.graph.nodes[("Person", "A1")]["merged_ids"])
        self.assertEqual(self.edges("A1"), {("AUTHORED", "W1")})
        self.assertEqual(self.edges("A2"), {("AUTHORED", "W2")})

    def test_later_enrichment_is_not_silently_replaced_by_an_old_snapshot(self):
        self.seed_pair()
        self.prepared_fold()
        self.db.persons.update_one({"id": "A1"}, {"$addToSet": {"emails": "new@example.org"}})
        before = deepcopy((self.graph.nodes, self.graph.relationships))
        prepared_before = list(self.db.persons.find())
        with self.assertRaisesRegex(NothingToRebuild, "changes in emails"):
            split_person(self.graph, self.db, ["A1", "A2"])
        self.assertEqual((self.graph.nodes, self.graph.relationships), before)
        self.assertEqual(list(self.db.persons.find()), prepared_before)

    def test_group_membership_is_restored_even_if_duplicate_survives_elsewhere(self):
        self.seed_pair()
        other = PreparedStore(self.db, "other")
        other.upsert_rows("persons", list(self.prepared.get_rows("persons", ["A2"])))
        self.prepared_fold()
        self.assertEqual(self.db.persons.find_one({"id": "A2"})["groups"], ["other"])
        split_person(self.graph, self.db, ["A1", "A2"])
        self.assertEqual(set(self.db.persons.find_one({"id": "A2"})["groups"]), {"other", self.prepared.group})
        self.republish()
        self.assertEqual(self.edges("A1"), {("AUTHORED", "W1")})

    def split_chain(self, first_to_restore):
        self.publish(
            person("A2", "Ivan Smirnov", works=["W1"], orcid="0000-0002-1825-0097"),
            person("A3", "I. Smirnov", works=["W2"], orcid="0000-0002-1825-0097"),
            publications=("W1", "W2", "W3", "W4", "W5"),
        )
        self.prepared_fold()
        self.prepared.upsert_models("persons", [
            person("A1", "Ivan Smirnov", works=["W3", "W4", "W5"], orcid="0000-0002-1825-0097"),
        ])
        self.prepared_fold()
        self.assertEqual(set(self.graph.nodes[("Person", "A1")]["merged_ids"]), {"A2", "A3"})
        if first_to_restore == "A2":
            split_person(self.graph, self.db, ["A1", "A2"])
            split_person(self.graph, self.db, ["A2", "A3"])
        else:
            split_person(self.graph, self.db, ["A1", "A3"])
            split_person(self.graph, self.db, ["A1", "A2"])
        self.republish()
        self.assertEqual(self.edges("A1"), {("AUTHORED", "W3"), ("AUTHORED", "W4"), ("AUTHORED", "W5")})
        self.assertEqual(self.edges("A2"), {("AUTHORED", "W1")})
        self.assertEqual(self.edges("A3"), {("AUTHORED", "W2")})
        for identifier in ("A1", "A2", "A3"):
            self.assertEqual(self.graph.nodes[("Person", identifier)]["merged_ids"], [])

    def test_nested_chain_can_be_undone_parent_first(self):
        self.split_chain("A2")

    def test_nested_chain_can_be_undone_child_first(self):
        self.split_chain("A3")

    def test_nested_parent_first_undo_with_equal_archive_timestamps(self):
        with patch("pauk.storage.person_merge_sources.datetime") as clock:
            clock.now.return_value = datetime(2026, 10, 22, tzinfo=UTC)
            self.split_chain("A2")

    def test_nested_child_first_undo_with_equal_archive_timestamps(self):
        with patch("pauk.storage.person_merge_sources.datetime") as clock:
            clock.now.return_value = datetime(2026, 10, 22, tzinfo=UTC)
            self.split_chain("A3")

    def seed_v2_fold(self):
        self.seed_pair()
        for identifier in ("A1", "A2"):
            self.db.persons.update_one({"id": identifier}, {"$set": {
                "schema_version": 2,
                "identifiers": [{"scheme": "openalex", "value": identifier,
                                 "normalized_key": f"openalex:{identifier}"}],
            }})
        self.prepared_fold()
        self.db.identity_keys.insert_many([
            {"_id": f"person:openalex:{identifier}", "entity": "person", "scheme": "openalex",
             "normalized_value": identifier, "entity_id": "A1"}
            for identifier in ("A1", "A2")
        ])
        self.db.publications.update_one({"id": "W2"}, {"$set": {
            "source_records": [{"key": "openalex:W2", "source": "openalex", "source_id": "W2",
                                "authors": [{"person_id": "A1", "source_author_id": "A2", "position": 1}],
                                "metadata": {"observed_at": "2026-01-01T00:00:00+00:00"}}],
            "versions": [{"openalex_id": "W2", "authors": [{"person_id": "A1", "position": 1}]}],
        }})

    def test_split_replays_identity_and_source_authors_before_normalizing_again(self):
        self.seed_v2_fold()
        with (
            patch.object(self.db.publications, "update_one", side_effect=RuntimeError("source refs unavailable")),
            self.assertRaisesRegex(RuntimeError, "source refs unavailable"),
        ):
            split_person(self.graph, self.db, ["A1", "A2"])
        self.assertEqual(self.db.identity_keys.find_one({"_id": "person:openalex:A2"})["entity_id"], "A2")
        self.assertEqual(self.graph.nodes[("Person", "A1")]["merged_ids"], ["A2"])
        split_person(self.graph, self.db, ["A1", "A2"])
        publication = self.db.publications.find_one({"id": "W2"})
        self.assertEqual(publication["source_records"][0]["authors"][0]["person_id"], "A2")
        self.assertEqual(publication["versions"][0]["authors"][0]["person_id"], "A2")
        canonical = self.db.persons.find_one({"id": "A1"})
        self.assertEqual([item["value"] for item in canonical["identifiers"]], ["A1"])
        raw, prepared = RawStore(self.db, "replay"), PreparedStore(self.db, "replay")
        normalizer = OpenAlexNormalizer(raw, prepared)
        raw.append("openalex_works", {
            "id": "https://openalex.org/W2", "title": "W2",
            "authorships": [{"author": {"id": "https://openalex.org/A2", "display_name": "I. Smirnov"}}],
        }, {})
        normalizer.run()
        self.assertEqual({row["id"] for row in self.db.persons.find()}, {"A1", "A2"})
        self.assertEqual(self.db.persons.find_one({"id": "A1"})["merged_ids"], [])

    def test_reference_restore_versions_the_publication_once_across_retry(self):
        self.seed_v2_fold()
        self.db.publications.update_one({"id": "W2"}, {"$set": {
            "opaque_extension": {"keep": ["unknown", "fields"]}, "legacy_null": None,
            "versions.0.opaque_extension": {"keep": True},
        }})
        before = self.db.publications.find_one({"id": "W2"})
        with (
            patch("pauk.graph.unmerge._give_back", side_effect=RuntimeError("pause after references")),
            self.assertRaisesRegex(RuntimeError, "pause after references"),
        ):
            split_person(self.graph, self.db, ["A1", "A2"])
        restored = self.db.publications.find_one({"id": "W2"})
        self.assertEqual(restored["_version"], before["_version"] + 1)
        history = list(self.db.revisions.find({"entity_type": "publications", "entity_id": "W2"}))
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["snapshot"], before)
        self.assertEqual(history[0]["version"], before["_version"])
        split_person(self.graph, self.db, ["A1", "A2"])
        self.assertEqual(self.db.publications.find_one({"id": "W2"})["_version"], restored["_version"])
        self.assertEqual(list(self.db.revisions.find({"entity_type": "publications", "entity_id": "W2"})), history)
        self.assertEqual(set(restored["groups"]), set(before["groups"]))
        self.assertEqual(restored["opaque_extension"], before["opaque_extension"])
        self.assertIn("legacy_null", restored)
        self.assertIsNone(restored["legacy_null"])
        self.assertEqual(restored["versions"][0]["opaque_extension"], {"keep": True})
        stale = Publication.model_validate(before)
        stale.full_text = "Stale writer text"
        self.assertFalse(self.prepared._upsert_row(
            "publications", stale.model_dump(mode="json", by_alias=True), self.db.publications,
            self.db.revisions, before=before, check_version=True,
        ))
        self.assertEqual(self.db.publications.find_one({"id": "W2"}), restored)

    def test_reference_restore_retries_version_conflict_without_losing_other_facts(self):
        self.seed_v2_fold()
        self.prepared.modify_model("publications", "W2", Publication, lambda publication: None)
        update = self.db.publications.update_one
        raced = False

        def concurrent_edit(query, values, **kwargs):
            nonlocal raced
            if not raced and "source_records" in values.get("$set", {}):
                raced = True
                self.prepared.modify_model("publications", "W2", Publication,
                                           lambda publication: setattr(publication, "full_text", "Concurrent text"))
            return update(query, values, **kwargs)

        with patch.object(self.db.publications, "update_one", side_effect=concurrent_edit):
            split_person(self.graph, self.db, ["A1", "A2"])
        publication = self.db.publications.find_one({"id": "W2"})
        self.assertTrue(raced)
        self.assertEqual(publication["full_text"], "Concurrent text")
        self.assertEqual(publication["source_records"][0]["authors"][0]["person_id"], "A2")
        self.assertEqual(publication["versions"][0]["authors"][0]["person_id"], "A2")

    def test_identity_and_source_reference_cas_failures_remain_resumable(self):
        for collection in ("identity_keys", "publications"):
            with self.subTest(collection=collection):
                case = ArchivedPersonMergeTest("runTest")
                case.setUp()
                self.addCleanup(case.doCleanups)
                case.seed_v2_fold()
                with (
                    patch.object(case.db[collection], "update_one", return_value=SimpleNamespace(matched_count=0)),
                    self.assertRaisesRegex(NothingToRebuild, "changed during"),
                ):
                    split_person(case.graph, case.db, ["A1", "A2"])
                self.assertEqual(case.graph.nodes[("Person", "A1")]["merged_ids"], ["A2"])
                split_person(case.graph, case.db, ["A1", "A2"])
                self.assertEqual(case.graph.nodes[("Person", "A1")]["merged_ids"], [])
                self.assertEqual(case.db.identity_keys.find_one({"_id": "person:openalex:A2"})["entity_id"], "A2")

    def test_source_author_identity_is_not_overridden_by_a_positional_fallback(self):
        self.seed_v2_fold()
        self.db.publications.update_one({"id": "W2"}, {"$set": {
            "source_records.0.authors.0.source_author_id": "A1",
        }})
        split_person(self.graph, self.db, ["A1", "A2"])
        publication = self.db.publications.find_one({"id": "W2"})
        self.assertEqual(publication["source_records"][0]["authors"][0]["person_id"], "A1")
        self.assertEqual(publication["versions"][0]["authors"][0]["person_id"], "A2")

    def test_stale_split_checkpoint_rejects_new_prepared_facts_or_aliases(self):
        for phase in ("prepared", "fold", "identity", "source", "graph"):
            with self.subTest(phase=phase):
                case = ArchivedPersonMergeTest("runTest")
                case.setUp()
                self.addCleanup(case.doCleanups)
                case.seed_v2_fold()
                with (
                    patch("pauk.graph.unmerge.apply_overrides", side_effect=RuntimeError("pause")),
                    self.assertRaisesRegex(RuntimeError, "pause"),
                ):
                    split_person(case.graph, case.db, ["A1", "A2"])
                if phase == "prepared":
                    case.db.persons.update_one({"id": "A1"}, {"$addToSet": {"emails": "new@example.org"}})
                elif phase == "fold":
                    case.graph.upsert_nodes_batch("Person", [("A1", {"merged_ids": ["A2", "A3"]})])
                elif phase == "identity":
                    case.db.identity_keys.update_one({"_id": "person:openalex:A2"}, {"$set": {"entity_id": "A3"}})
                elif phase == "source":
                    case.db.publications.update_one({"id": "W2"}, {"$set": {"source_records.0.title": "New correction"}})
                else:
                    case.graph.upsert_nodes_batch("Person", [("A2", {"emails": ["graph-edit@example.org"]})])
                before = deepcopy((case.graph.nodes, case.graph.relationships, list(case.db.persons.find()),
                                   list(case.db.identity_keys.find()), list(case.db.publications.find())))
                with self.assertRaisesRegex(NothingToRebuild, "changed"):
                    split_person(case.graph, case.db, ["A1", "A2"])
                self.assertEqual((case.graph.nodes, case.graph.relationships, list(case.db.persons.find()),
                                  list(case.db.identity_keys.find()), list(case.db.publications.find())), before)

    def test_incomplete_checkpoint_refuses_to_guess_reconstruction(self):
        self.seed_pair()
        self.prepared_fold()
        with (
            patch("pauk.graph.unmerge.apply_overrides", side_effect=RuntimeError("pause")),
            self.assertRaisesRegex(RuntimeError, "pause"),
        ):
            split_person(self.graph, self.db, ["A1", "A2"])
        self.db[SPLIT_CHECKPOINTS].update_one({}, {"$unset": {"folded_ids": ""}})
        before = deepcopy((self.graph.nodes, self.graph.relationships, list(self.db.persons.find())))
        with self.assertRaisesRegex(NothingToRebuild, "incomplete split checkpoint"):
            split_person(self.graph, self.db, ["A1", "A2"])
        self.assertEqual((self.graph.nodes, self.graph.relationships, list(self.db.persons.find())), before)

    def test_conflicting_identity_owner_refuses_before_restoration(self):
        self.seed_v2_fold()
        self.db.identity_keys.update_one({"_id": "person:openalex:A2"}, {"$set": {"entity_id": "A3"}})
        before = deepcopy((self.graph.nodes, self.graph.relationships, list(self.db.persons.find())))
        with self.assertRaisesRegex(NothingToRebuild, "owned by A3"):
            split_person(self.graph, self.db, ["A1", "A2"])
        self.assertEqual((self.graph.nodes, self.graph.relationships, list(self.db.persons.find())), before)
        self.assertEqual(self.db[SPLIT_CHECKPOINTS].count_documents({}), 0)

    def test_split_retries_every_interrupted_restoration_phase(self):
        phases = (
            ("prepared", "pauk.graph.unmerge.PreparedStore.upsert_rows", False),
            ("prepared", "pauk.graph.unmerge.PreparedStore.upsert_rows", True),
            ("node", "pauk.graph.unmerge._give_back", False),
            ("node", "pauk.graph.unmerge._give_back", True),
            ("edges", "pauk.graph.unmerge._take_off", False),
            ("edges", "pauk.graph.unmerge._take_off", True),
            ("corresponding", "pauk.graph.unmerge._restore_corresponding", True),
            ("overrides", "pauk.graph.unmerge.apply_overrides", False),
        )
        from pauk.graph import unmerge

        for phase, target, after in phases:
            with self.subTest(phase=phase, after=after):
                case = ArchivedPersonMergeTest("runTest")
                case.setUp()
                self.addCleanup(case.doCleanups)
                case.seed_pair()
                case.prepared_fold()
                original = (PreparedStore.upsert_rows if phase == "prepared"
                            else getattr(unmerge, target.rsplit(".", 1)[-1]))
                failed = False

                def interrupted(*args, _original=original, _after=after, **kwargs):
                    nonlocal failed
                    if failed:
                        return _original(*args, **kwargs)
                    failed = True
                    if _after:
                        _original(*args, **kwargs)
                    raise RuntimeError("interrupted split")

                with (
                    patch(target, side_effect=interrupted, autospec=True),
                    self.assertRaisesRegex(RuntimeError, "interrupted split"),
                ):
                    split_person(case.graph, case.db, ["A1", "A2"])
                self.assertEqual(case.graph.nodes[("Person", "A1")]["merged_ids"], ["A2"])
                self.assertEqual(case.db[SPLIT_CHECKPOINTS].count_documents({}), 1)
                split_person(case.graph, case.db, ["A2", "A1"])
                self.assertEqual(case.edges("A1"), {("AUTHORED", "W1")})
                self.assertEqual(case.edges("A2"), {("AUTHORED", "W2")})
                self.assertEqual(case.graph.nodes[("Person", "A1")]["merged_ids"], [])
                case.republish()
                self.assertIn(("Person", "A2"), case.graph.nodes)

    def test_split_retries_after_node_creation_but_before_edge_restore(self):
        self.seed_pair()
        self.prepared_fold()
        with (
            patch.object(self.graph, "upsert_relationships_batch", side_effect=RuntimeError("edges unavailable")),
            self.assertRaisesRegex(RuntimeError, "edges unavailable"),
        ):
            split_person(self.graph, self.db, ["A1", "A2"])
        self.assertIn(("Person", "A2"), self.graph.nodes)
        self.assertEqual(self.graph.nodes[("Person", "A1")]["merged_ids"], ["A2"])
        split_person(self.graph, self.db, ["A1", "A2"])
        self.assertEqual(self.edges("A2"), {("AUTHORED", "W2")})

    def test_split_retries_source_patch_and_alias_commit_failures(self):
        for phase in ("source", "alias"):
            with self.subTest(phase=phase):
                case = ArchivedPersonMergeTest("runTest")
                case.setUp()
                self.addCleanup(case.doCleanups)
                case.seed_pair()
                case.prepared_fold()
                upsert = case.graph.upsert_nodes_batch

                def interrupted(label, rows, _phase=phase, _upsert=upsert):
                    if rows[0][0] == "A1" and ((_phase == "alias") == (rows[0][1] == {"merged_ids": []})):
                        raise RuntimeError("survivor update failed")
                    return _upsert(label, rows)

                with (
                    patch.object(case.graph, "upsert_nodes_batch", side_effect=interrupted),
                    self.assertRaisesRegex(RuntimeError, "survivor update failed"),
                ):
                    split_person(case.graph, case.db, ["A1", "A2"])
                self.assertEqual(case.graph.nodes[("Person", "A1")]["merged_ids"], ["A2"])
                split_person(case.graph, case.db, ["A1", "A2"])
                self.assertEqual(case.graph.nodes[("Person", "A1")]["merged_ids"], [])
                self.assertEqual(case.edges("A2"), {("AUTHORED", "W2")})

    def test_failed_checkpoint_write_does_not_start_restoration(self):
        self.seed_pair()
        self.prepared_fold()
        before = deepcopy((self.graph.nodes, self.graph.relationships, list(self.db.persons.find())))
        with (
            patch.object(self.db[SPLIT_CHECKPOINTS], "replace_one", side_effect=RuntimeError("checkpoint unavailable")),
            self.assertRaisesRegex(RuntimeError, "checkpoint unavailable"),
        ):
            split_person(self.graph, self.db, ["A1", "A2"])
        self.assertEqual((self.graph.nodes, self.graph.relationships, list(self.db.persons.find())), before)
        split_person(self.graph, self.db, ["A1", "A2"])
        self.assertEqual(self.graph.nodes[("Person", "A1")]["merged_ids"], [])

    def test_lost_final_alias_write_reply_is_idempotent(self):
        self.seed_pair()
        self.prepared_fold()
        upsert = self.graph.upsert_nodes_batch
        failed = False

        def interrupted(label, rows):
            nonlocal failed
            result = upsert(label, rows)
            if not failed and rows == [("A1", {"merged_ids": []})]:
                failed = True
                raise RuntimeError("lost commit reply")
            return result

        with (
            patch.object(self.graph, "upsert_nodes_batch", side_effect=interrupted),
            self.assertRaisesRegex(RuntimeError, "lost commit reply"),
        ):
            split_person(self.graph, self.db, ["A1", "A2"])
        before = deepcopy((self.graph.nodes, self.graph.relationships))
        result = split_person(self.graph, self.db, ["A2", "A1"])
        self.assertEqual(result["duplicate"], "A2")
        self.assertEqual((self.graph.nodes, self.graph.relationships), before)
        self.assertEqual(self.edges("A2"), {("AUTHORED", "W2")})

    def test_archive_timestamp_ties_use_prepared_revision_not_insertion_order(self):
        for person_id, versions in (("old-first", (1, 2)), ("new-first", (2, 1))):
            for version in versions:
                self.db[COLLECTION].insert_one({
                    "person_id": person_id, "saved_at": "2026-10-22T00:00:00+00:00",
                    "snapshot": {"id": person_id, "_version": version},
                })
        found = snapshots(self.db, ["old-first", "new-first"])
        for person_id in found:
            self.assertEqual([row["_version"] for row in found[person_id]], [2, 1])

    def test_archive_order_keeps_timestamp_precedence_for_legacy_rows(self):
        self.db[COLLECTION].insert_many([
            {"person_id": "a", "saved_at": "2026-10-21T00:00:00+00:00",
             "snapshot": {"id": "a", "_version": 10}},
            {"person_id": "a", "saved_at": "2026-10-22T00:00:00+00:00",
             "snapshot": {"id": "a"}},
        ])
        self.assertNotIn("_version", snapshots(self.db, ["a"])["a"][0])
