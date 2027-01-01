import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import mongomock

from pauk.abstracts import semantic_abstract_provenance
from pauk.aliases import MergeAliasConflict
from pauk.graph.dedup import collect_raw_orcids, dedup_graph_persons, dedup_graph_publications
from pauk.models import (
    Authorship,
    ExternalIdentifier,
    Person,
    Publication,
    PublicationSourceRecord,
    PublicationVersion,
    VersionAuthor,
)
from pauk.models.processing import ProcessingState, ProcessingStatus
from pauk.pipeline.person_identity import openalex_author_id, person_openalex_id
from pauk.pipeline.stages.dedup import DedupStage, _merge_publication, publication_merge_plan
from pauk.pipeline.stages.persons import PersonsStage
from pauk.settings import Settings
from pauk.storage import PreparedStore, RawStore, review
from tests.support.recording_graph import RecordingNeo4jClient

ORCID = "0000-0002-1825-0097"
OTHER_ORCID = "0000-0001-5109-3700"


class IdentityRegressionTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db = mongomock.MongoClient().pauk_test
        self.prepared = PreparedStore(self.db, "sample")
        self.raw = RawStore(self.db, "sample")
        self.config = Settings(data_dir=Path(temporary.name), person_resolution_enabled=False)

    def stage(self):
        return DedupStage(self.prepared, self.raw, self.config)


class TrustedAuthorIdentityTest(IdentityRegressionTest):
    def test_prepared_orcid_uses_external_identity_and_authoritative_absence(self):
        for identity in (
            {"openalex_id": "https://openalex.org/A1"},
            {"identifiers": [{"scheme": "openalex", "value": "A1"}]},
            {"identifiers": [{"normalized_key": "openalex:A1"}]},
        ):
            for raw_orcid in (OTHER_ORCID, None):
                with self.subTest(identity=identity, orcid=raw_orcid):
                    self.raw.append(
                        "openalex_authors",
                        {
                            "id": "https://openalex.org/A1",
                            "orcid": raw_orcid,
                        },
                        {"author_id": "A1"},
                    )
                    person = Person(id="per_1", is_itmo=False, orcid=ORCID, **identity)
                    self.assertEqual(self.stage()._trusted_orcids([person]), {"per_1": raw_orcid})

    def test_requested_author_alias_tracks_latest_returned_profile_across_groups(self):
        self.raw.append(
            "openalex_authors",
            {"id": "https://openalex.org/A2", "orcid": ORCID},
            {"author_id": "https://openalex.org/A1"},
        )
        RawStore(self.db, "other-group").append(
            "openalex_authors", {"id": "https://openalex.org/A2"}, {"author_id": "A2"}
        )
        self.assertEqual(collect_raw_orcids(self.db), {"A1": None, "A2": None})
        person = Person(id="per_1", openalex_id="A1", is_itmo=False, orcid=OTHER_ORCID)
        self.assertEqual(self.stage()._trusted_orcids([person]), {"per_1": None})
        self.raw.append("openalex_authors", {"id": "https://openalex.org/A2", "orcid": ORCID}, {"author_id": "A2"})
        self.assertEqual(self.stage()._trusted_orcids([person]), {"per_1": ORCID})

    def test_multi_hop_redirects_use_the_latest_profile_of_the_current_target(self):
        first = RawStore(self.db, "first")
        second = RawStore(self.db, "second")
        first.append("openalex_authors", {"id": "A10"}, {"author_id": "A1"})
        second.append("openalex_authors", {"id": "https://openalex.org/A100"}, {"author_id": "https://openalex.org/A10"})
        self.raw.append("openalex_authors", {"id": "A100", "orcid": ORCID}, {})
        person = Person(id="per_1", openalex_id="A1", is_itmo=False, orcid=OTHER_ORCID)

        self.assertEqual(collect_raw_orcids(self.db), {"A1": ORCID, "A10": ORCID, "A100": ORCID})
        self.assertEqual(self.stage()._trusted_orcids([person]), {"per_1": ORCID})

        second.append("openalex_authors", {"id": "A100"}, {"author_id": "A100"})
        self.assertEqual(self.stage()._trusted_orcids([person]), {"per_1": None})

    def test_a_returned_author_id_can_become_current_again(self):
        self.raw.append("openalex_authors", {"id": "A10"}, {"author_id": "A1"})
        other = RawStore(self.db, "second")
        other.append("openalex_authors", {"id": "A1", "orcid": ORCID}, {"author_id": "A10"})
        person = Person(id="per_1", openalex_id="A1", is_itmo=False)
        self.assertEqual(collect_raw_orcids(self.db), {"A1": ORCID, "A10": ORCID})
        self.assertEqual(self.stage()._trusted_orcids([person]), {"per_1": ORCID})

    def test_graph_uses_external_ids_in_both_planners(self):
        for models, planner_name in ((None, "plan_person_merges"), (Mock(), "plan_person_merges_resolved")):
            with self.subTest(resolved=models is not None):
                client = Mock()
                client.fetch_persons_for_dedup.return_value = [
                    {"id": "per_1", "openalex_id": "A1", "orcid": ORCID},
                    {"id": "per_2", "openalex_id": "A2", "orcid": ORCID},
                ]
                client.fetch_publication_fields.return_value = {}
                client.fetch_person_publications_for_dedup.return_value = []
                with patch(f"pauk.graph.dedup.{planner_name}", return_value=([], [])) as planner:
                    dedup_graph_persons(client, {"A1": None, "A2": OTHER_ORCID}, models=models)
                self.assertEqual(planner.call_args.args[1], {"per_1": None, "per_2": OTHER_ORCID})

    def test_graph_recovers_identifier_only_prepared_identity_globally_and_through_aliases(self):
        PreparedStore(self.db, "older-group").write_models(
            "persons",
            [
                Person(id="per_source", is_itmo=False, identifiers=[{"scheme": "openalex", "value": "A1"}]),
                Person(
                    id="per_owner",
                    merged_ids=["per_old"],
                    is_itmo=False,
                    identifiers=[{"normalized_key": "openalex:A2"}],
                ),
            ],
        )
        client = Mock()
        client.fetch_persons_for_dedup.return_value = [
            {"id": "per_graph", "merged_ids": ["per_source"], "orcid": ORCID},
            {"id": "per_old", "orcid": ORCID},
        ]
        client.fetch_publication_fields.return_value = {}
        client.fetch_person_publications_for_dedup.return_value = []
        with patch("pauk.graph.dedup.plan_person_merges", return_value=([], [])) as planner:
            dedup_graph_persons(client, {"A1": None, "A2": OTHER_ORCID}, mongo_db=self.db)
        self.assertEqual(planner.call_args.args[1], {"per_graph": None, "per_old": OTHER_ORCID})
        self.assertEqual(self.db.persons.count_documents({"groups": "sample"}), 0)

    def test_conflicting_raw_profiles_do_not_fall_back_to_a_prepared_orcid(self):
        self.raw.append("openalex_authors", {"id": "https://openalex.org/A1", "orcid": ORCID}, {})
        self.raw.append("openalex_authors", {"id": "https://openalex.org/A2", "orcid": OTHER_ORCID}, {})
        person = Person(
            id="per_1",
            openalex_id="A1",
            is_itmo=False,
            orcid=ORCID,
            identifiers=[{"scheme": "openalex", "value": "A2"}],
        )
        with self.assertRaisesRegex(ValueError, "Conflicting authoritative OpenAlex author identities"):
            self.stage()._trusted_orcids([person])
        for models, planner_name in ((None, "plan_person_merges"), (Mock(), "plan_person_merges_resolved")):
            with self.subTest(resolved=models is not None):
                client = Mock()
                client.fetch_persons_for_dedup.return_value = [person.model_dump()]
                client.fetch_person_publications_for_dedup.return_value = []
                with patch(f"pauk.graph.dedup.{planner_name}") as planner:
                    with self.assertRaisesRegex(ValueError, "Conflicting authoritative OpenAlex author identities"):
                        dedup_graph_persons(client, collect_raw_orcids(self.db), models=models)
                    planner.assert_not_called()
        self.raw.append("openalex_authors", {"id": "https://openalex.org/A2"}, {})
        self.assertEqual(self.stage()._trusted_orcids([person]), {"per_1": None})

    def test_corrected_raw_identity_prevents_false_prepared_and_graph_merges(self):
        people = [Person(id=f"per_{i}", openalex_id=f"A{i}", is_itmo=False, orcid=ORCID) for i in (1, 2)]
        self.prepared.write_models("persons", people)
        for identifier, orcid in (("A1", ORCID), ("A2", None)):
            self.raw.append("openalex_authors", {"id": f"https://openalex.org/{identifier}", "orcid": orcid}, {})
        self.assertEqual(self.stage().run()["dedup_merged"], 0)
        client = RecordingNeo4jClient()
        client.upsert_person_nodes_batch([(person.id, person.model_dump()) for person in people])
        self.assertEqual(dedup_graph_persons(client, collect_raw_orcids(self.db))[0], 0)


class PersonsAuthorIdentityTest(IdentityRegressionTest):
    def test_recoverable_identity_retries_not_applicable_source_and_is_persisted(self):
        cases = (
            {"id": "per_1", "openalex_id": "https://openalex.org/A1/"},
            {"id": "per_1", "identifiers": [{"scheme": "openalex", "value": "https://openalex.org/A1"}]},
            {"id": "per_1", "identifiers": [{"normalized_key": "openalex:A1"}]},
            {"id": "A1"},
            {"id": "per_1", "openalex_id": "invalid", "identifiers": [{"scheme": "openalex", "value": "A1"}]},
            {"id": "per_1", "openalex_id": "A1", "identifiers": [{"scheme": "openalex", "value": "A2"}]},
            {"id": "A2", "openalex_id": "A1"},
        )
        for identity in cases:
            with self.subTest(identity=identity):
                self.prepared.write_models(
                    "persons",
                    [
                        Person(
                            is_itmo=False,
                            **identity,
                            processing={
                                "openalex_author": ProcessingState(
                                    status=ProcessingStatus.NOT_APPLICABLE, request_key=""
                                ),
                            },
                        )
                    ],
                )
                with (
                    patch("pauk.pipeline.stages.persons.OpenAlexClient") as openalex,
                    patch("pauk.pipeline.stages.persons.OrcidClient"),
                    patch("pauk.pipeline.stages.persons.CrossrefClient"),
                ):
                    openalex.return_value.get_author.return_value = {
                        "id": "https://openalex.org/A1",
                        "display_name": "An Author",
                        "affiliations": [],
                        "last_known_institutions": [],
                    }
                    stage = PersonsStage(self.prepared, self.raw, self.config)
                    stage.run()
                    stage.run()
                    openalex.return_value.get_author.assert_called_once_with("A1")
                person = next(self.prepared.read_models("persons", Person))
                self.assertEqual(person.openalex_id, "A1")
                state = person.processing["openalex_author"]
                self.assertEqual((state.status, state.request_key), (ProcessingStatus.COMPLETED, "A1"))

    def test_non_source_ids_and_ambiguous_identities_do_not_trigger_arbitrary_requests(self):
        cases = (
            {"id": "per_1"},
            {"id": "per_1", "openalex_id": "https://example.org/A1"},
            {
                "id": "per_1",
                "identifiers": [{"scheme": "openalex", "value": identifier} for identifier in ("A1", "A2")],
            },
            {"id": "per_1", "merged_ids": ["A1", "A2"]},
        )
        for identity in cases:
            with self.subTest(identity=identity):
                self.prepared.write_models("persons", [Person(is_itmo=False, **identity)])
                with (
                    patch("pauk.pipeline.stages.persons.OpenAlexClient") as openalex,
                    patch("pauk.pipeline.stages.persons.OrcidClient"),
                    patch("pauk.pipeline.stages.persons.CrossrefClient"),
                ):
                    PersonsStage(self.prepared, self.raw, self.config).run()
                    openalex.return_value.get_author.assert_not_called()

    def test_identity_validation_and_duplicate_representations(self):
        self.assertIsNone(openalex_author_id("https://example.org/A1"))
        self.assertIsNone(openalex_author_id("W1"))
        with self.assertRaises(ValueError):
            Person(
                id="per_1",
                is_itmo=False,
                identifiers=[
                    {
                        "scheme": "orcid",
                        "value": ORCID,
                        "normalized_key": "openalex:A1",
                    }
                ],
            )
        self.assertEqual(openalex_author_id(" https://openalex.org/a1/ "), "A1")
        person = Person(
            id="per_1",
            openalex_id="A1",
            is_itmo=False,
            identifiers=[
                {
                    "scheme": "openalex",
                    "value": "https://openalex.org/A1",
                    "normalized_key": "openalex:A1",
                }
            ],
        )
        self.assertEqual(person_openalex_id(person), "A1")


class VersionLedgerIdentityTest(IdentityRegressionTest):
    def _write_same_name_authors(self, source_author_id: str, schema_version: int = 2) -> None:
        persons = []
        publications = []
        for index in (1, 2):
            person = Person(id=f"per_{index}", name_raw="Alex Example", is_itmo=False)
            work_id = f"W{index}"
            record = PublicationSourceRecord(
                source="openalex",
                source_id=work_id,
                authors=[{
                    "person_id": person.id,
                    "source_author_id": source_author_id,
                    "name": person.name_raw,
                    "position": 1,
                }],
            )
            publication = Publication(
                id=f"pub_{index}",
                title=f"Paper {index}",
                schema_version=schema_version,
                source_records=[record],
                versions=[PublicationVersion(openalex_id=work_id)],
            )
            persons.append(person)
            publications.append(publication)
        self.prepared.write_models("persons", persons)
        self.prepared.write_models("publications", publications)

    def test_shared_name_key_preserves_each_source_record_author(self):
        self._write_same_name_authors("name_a4f0289bfeb8")
        self.stage().run()
        authors = {
            version.openalex_id: [author.person_id for author in version.authors]
            for publication in self.prepared.read_models("publications", Publication)
            for version in publication.versions
        }
        self.assertEqual(authors, {"W1": ["per_1"], "W2": ["per_2"]})

    def test_legacy_name_key_is_local_to_work_and_position_on_resume(self) -> None:
        self._write_same_name_authors("name_a4f0289bfeb8", schema_version=1)
        for work_id in ("W1", "W2"):
            self.raw.append(
                "openalex_works",
                {
                    "id": f"https://openalex.org/{work_id}",
                    "authorships": [{"author": {"display_name": "Alex Example"}} for _ in range(2)],
                },
                {},
            )

        for _ in range(2):
            self.stage().run()
            authors = {
                version.openalex_id: [(author.person_id, author.position) for author in version.authors]
                for publication in self.prepared.read_models("publications", Publication)
                for version in publication.versions
            }
            self.assertEqual(authors, {"W1": [("per_1", 1)], "W2": [("per_2", 1)]})

    def test_shared_openalex_author_id_still_conflicts(self):
        self._write_same_name_authors("A12345")
        with self.assertRaisesRegex(MergeAliasConflict, "openalex:A12345"):
            self.stage().run()

    def test_external_authors_keep_internal_ids_after_ledger_refresh_and_resume(self):
        for identity_source in ("field", "identifiers", "source_record", "identity_key", "orcid_fallback"):
            with self.subTest(identity_source=identity_source):
                person = Person(
                    id="per_1",
                    name_raw="First Author",
                    is_itmo=False,
                    authored=[Authorship(publication_id="pub_1", position=1)],
                )
                publication = Publication(
                    id="pub_1",
                    title="Paper",
                    versions=[
                        PublicationVersion(
                            openalex_id="W1",
                            authors=[VersionAuthor(person_id="per_1", position=1)],
                        )
                    ],
                )
                if identity_source == "field":
                    person.openalex_id = "A1"
                elif identity_source == "identifiers":
                    person.identifiers = [ExternalIdentifier(scheme="openalex", value="A1")]
                elif identity_source in ("source_record", "orcid_fallback"):
                    source_id = "orcid_0000-0002-1825-0097" if identity_source == "orcid_fallback" else "A1"
                    publication.source_records = [
                        PublicationSourceRecord(
                            source="openalex",
                            source_id="W1",
                            authors=[
                                {"person_id": "per_1", "source_author_id": source_id, "position": 1},
                            ],
                        )
                    ]
                else:
                    self.db.identity_keys.insert_one({"_id": "person:openalex:A1", "entity_id": "per_1"})
                self.prepared.write_models(
                    "persons",
                    [
                        person,
                        Person(
                            id="per_2",
                            name_raw="Second Author",
                            merged_ids=["A2"],
                            is_itmo=False,
                        ),
                    ],
                )
                self.prepared.write_models("publications", [publication])
                first_author = {"display_name": "First Author"}
                if identity_source == "orcid_fallback":
                    first_author["orcid"] = "https://orcid.org/0000-0002-1825-0097"
                else:
                    first_author["id"] = "https://openalex.org/A1"
                self.raw.append(
                    "openalex_works",
                    {
                        "id": "https://openalex.org/W1",
                        "authorships": [
                            {"author": first_author},
                            {"author": {"id": "https://openalex.org/A2", "display_name": "Second Author"}},
                            {"author": {"id": "https://openalex.org/A3", "display_name": "Omitted Author"}},
                        ],
                    },
                    {},
                )
                self.stage().run()
                self.stage().run()
                publication = next(self.prepared.read_models("publications", Publication))
                self.assertEqual(
                    [(author.person_id, author.position) for author in publication.versions[0].authors],
                    [("per_1", 1), ("per_2", 2)],
                )
                self.db.identity_keys.delete_many({})

    def test_ambiguous_source_ownership_fails_before_erasing_ledger_authors(self):
        self.prepared.write_models(
            "persons", [Person(id=identifier, openalex_id="A1", is_itmo=False) for identifier in ("per_1", "per_2")]
        )
        self.prepared.write_models(
            "publications",
            [
                Publication(
                    id="pub_1",
                    title="Paper",
                    versions=[
                        PublicationVersion(openalex_id="W1", authors=[VersionAuthor(person_id="per_1", position=1)]),
                    ],
                )
            ],
        )
        with self.assertRaises(MergeAliasConflict):
            self.stage().run()
        publication = next(self.prepared.read_models("publications", Publication))
        self.assertEqual(publication.versions[0].authors[0].person_id, "per_1")

    def test_v2_resolved_source_authors_are_authoritative_over_legacy_raw(self):
        abstract = "Authoritative source abstract"
        marker = semantic_abstract_provenance(abstract)
        publication = Publication(
            id="pub_1",
            title="Paper",
            schema_version=2,
            source_records=[
                {
                    "source": "openalex",
                    "source_id": "W1",
                    "abstract": abstract,
                    "abstract_provenance": marker,
                    "authors": [
                        {"person_id": "per_1", "source_author_id": "A1", "position": 1},
                        {"person_id": "per_source_only", "source_author_id": "A3", "position": 2},
                    ],
                }
            ],
        )
        self.prepared.write_models("publications", [publication])
        self.prepared.write_models(
            "persons",
            [Person(id="per_1", openalex_id="A1", is_itmo=False), Person(id="per_2", openalex_id="A2", is_itmo=False)],
        )
        self.raw.append(
            "openalex_works",
            {
                "id": "https://openalex.org/W1",
                "authorships": [
                    {"author": {"id": "https://openalex.org/A2"}},
                ],
            },
            {},
        )
        self.stage().run()
        restored = next(self.prepared.read_models("publications", Publication))
        self.assertEqual([author.person_id for author in restored.versions[0].authors], ["per_1", "per_source_only"])
        self.assertEqual(restored.versions[0].abstract_provenance, marker)

    def test_v2_merge_dual_writes_source_ids_and_their_own_abstract_provenance(self):
        publications = []
        for index in (1, 2):
            abstract = f"Semantic source abstract {index}"
            publications.append(
                Publication(
                    id=f"pub_{index}",
                    title="Paper",
                    schema_version=2,
                    doi="10.1/shared",
                    source_records=[
                        {
                            "source": "openalex",
                            "source_id": f"W{index}",
                            "doi": "10.1/shared",
                            "abstract": abstract,
                            "abstract_provenance": semantic_abstract_provenance(abstract),
                            "authors": [{"person_id": f"per_{index}", "position": 1}],
                        }
                    ],
                )
            )
        self.prepared.write_models("publications", publications)
        self.stage().run()
        merged = next(self.prepared.read_models("publications", Publication))
        self.assertEqual({version.openalex_id for version in merged.versions}, {"W1", "W2"})
        for version in merged.versions:
            self.assertEqual(version.abstract_provenance, semantic_abstract_provenance(version.abstract))


class PublicationConfirmationTest(IdentityRegressionTest):
    def plan(self, rows, answers, pairs=(), historical=(), in_scope=None):
        return publication_merge_plan(
            rows, pairs, list(historical), lambda identifier: identifier, answers, doi_of=rows.get, in_scope=in_scope
        )

    def test_saved_same_merges_different_titles_in_prepared_and_graph(self):
        for graph in (False, True):
            with self.subTest(graph=graph):
                self.prepared.write_models(
                    "publications",
                    [
                        Publication(id="W1", title="Original title", doi="10.1/paper"),
                        Publication(id="W2", title="A revised and translated title"),
                    ],
                )
                review.record_verdict(self.db, review.PUBLICATION, ["W1", "W2"], review.SAME)
                if graph:
                    client = RecordingNeo4jClient()
                    client.upsert_nodes_batch(
                        "Publication", [(row["id"], row) for row in self.prepared.read_rows("publications")]
                    )
                    removed, report = dedup_graph_publications(client, self.db)
                    self.assertEqual(removed, 1)
                    self.assertEqual(set(client.nodes["Publication"]), {"W1"})
                    self.assertEqual(report[0]["rules"], ["manual"])
                else:
                    self.assertEqual(self.stage().run()["dedup_publications_merged"], 1)
                    self.assertEqual(
                        {row.id for row in self.prepared.read_models("publications", Publication)}, {"W1"}
                    )

    def test_saved_same_does_not_merge_distinct_dois_in_either_layer(self):
        publications = [Publication(id=f"W{i}", title=f"Title {i}", doi=f"10.1/{i}") for i in (1, 2)]
        self.prepared.write_models("publications", publications)
        review.record_verdict(self.db, review.PUBLICATION, ["W1", "W2"], review.SAME)
        self.assertEqual(self.stage().run()["dedup_publications_merged"], 0)
        client = RecordingNeo4jClient()
        client.upsert_nodes_batch(
            "Publication", [(publication.id, publication.model_dump(mode="json")) for publication in publications]
        )
        self.assertEqual(dedup_graph_publications(client, self.db), (0, []))

    def test_same_answers_cannot_transitively_bridge_different_dois(self):
        rows = {"W1": "10.1/first", "W2": None, "W3": "10.1/other"}
        answers = {frozenset(("W1", "W2")): review.SAME, frozenset(("W2", "W3")): review.SAME}
        self.assertEqual(self.plan(rows, answers), [("W2", "W1")])
        self.assertEqual(self.plan(rows, answers, pairs=[("W2", "W3")]), [("W2", "W1")])

    def test_component_refusal_vetoes_a_transitive_confirmation(self):
        answers = {
            frozenset(("W1", "W2")): review.SAME,
            frozenset(("W2", "W3")): review.SAME,
            frozenset(("W1", "W3")): review.DIFFERENT,
        }
        self.assertEqual(self.plan(dict.fromkeys(("W1", "W2", "W3")), answers), [("W2", "W1")])

    def test_confirmation_follows_alias_and_durable_owner_ranking(self):
        self.prepared.write_models(
            "publications",
            [
                Publication(id="W1", title="Survivor", merged_ids=["W0"]),
                Publication(id="W2", title="Unrelated spelling", type="article"),
            ],
        )
        review.record_verdict(self.db, review.PUBLICATION, ["W0", "W2"], review.SAME)
        self.assertEqual(self.stage().run()["dedup_publications_merged"], 1)
        self.assertEqual({row.id for row in self.prepared.read_models("publications", Publication)}, {"W1"})

    def test_confirmation_respects_a_targeted_selection(self):
        rows = dict.fromkeys(("W1", "W2", "W3"))
        answers = {frozenset(("W1", "W2")): review.SAME}
        self.assertEqual(self.plan(rows, answers, in_scope={"W3"}), [])
        self.assertEqual(self.plan(rows, answers, in_scope={"W1"}), [("W2", "W1")])

    def test_abstract_fallback_copies_only_its_own_content_bound_provenance(self):
        donor = Publication(id="W2", title="Paper", abstract="Verified abstract")
        donor.abstract_provenance = semantic_abstract_provenance(donor.abstract)
        recipient = Publication(id="W1", title="Paper")
        _merge_publication(recipient, donor)
        self.assertEqual(recipient.abstract_provenance, donor.abstract_provenance)
        recipient.abstract = "Different abstract"
        recipient.abstract_provenance = None
        _merge_publication(recipient, donor)
        self.assertIsNone(recipient.abstract_provenance)
