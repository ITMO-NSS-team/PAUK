import unittest
from copy import deepcopy

import mongomock

from pauk.models import ExternalIdentifier, Person, Publication, PublicationSourceRecord
from pauk.pipeline.normalize import OpenAlexNormalizer, _abstract
from pauk.pipeline.person_identity import person_openalex_id
from pauk.storage import PreparedStore, RawStore


class NormalizationCompatibilityTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["normalization_compatibility"]

    def normalize(self, group, work, stamp):
        self.db.raw.insert_one(
            {
                "source": "openalex_works",
                "group": group,
                "payload": work,
                "request": {},
                "fetched_at": stamp,
            }
        )
        prepared = PreparedStore(self.db, group)
        OpenAlexNormalizer(RawStore(self.db, group), prepared).run()
        return prepared

    @staticmethod
    def work(title="Paper", authors=("A1",)):
        return {
            "id": "https://openalex.org/W1",
            "title": title,
            "publication_date": "2025-01-01",
            "authorships": [
                {
                    "author": {"id": f"https://openalex.org/{author}", "display_name": f"Author {author}"},
                    "institutions": [{"ror": "https://ror.org/04txgxn49"}],
                }
                for author in authors
            ],
        }

    def test_main_uuid_rows_keep_ids_and_source_metadata_across_groups(self):
        identifier = {"scheme": "openalex", "value": "W1", "normalized_key": "openalex:W1"}
        record = {
            "key": "openalex:W1",
            "source": "openalex",
            "source_id": "W1",
            "source_url": "https://openalex.org/W1",
            "title": "Original",
            "authors": [{"person_id": "per_existing", "source_author_id": "A1", "position": 1}],
            "metadata": {"observed_at": "2025-01-01T00:00:00+00:00", "unrelated": {"values": [1, 2]}},
        }
        self.db.publications.insert_one(
            {
                "_id": "pub_existing",
                "id": "pub_existing",
                "title": "Original",
                "schema_version": 2,
                "groups": ["original"],
                "identifiers": [identifier],
                "source_records": [record],
                "source_keys": ["openalex:W1"],
                "sources": ["openalex"],
                "openalex_url": "https://openalex.org/W1",
                "full_text": "Downloaded text",
            }
        )
        author_identifier = {"scheme": "openalex", "value": "A1", "normalized_key": "openalex:A1"}
        self.db.persons.insert_one(
            {
                "_id": "per_existing",
                "id": "per_existing",
                "openalex_id": "A1",
                "schema_version": 2,
                "groups": ["original"],
                "is_itmo": False,
                "identifiers": [author_identifier],
                "name_raw": "Author A1",
                "email": "kept@example.invalid",
            }
        )
        for entity, key, owner in (
            ("publication", "openalex:W1", "pub_existing"),
            ("person", "openalex:A1", "per_existing"),
        ):
            self.db.identity_keys.insert_one({"_id": f"{entity}:{key}", "entity": entity, "entity_id": owner})
        prepared = self.normalize("new", self.work("Updated"), "2025-02-01T00:00:00+00:00")
        self.assertEqual({row["id"] for row in self.db.publications.find()}, {"pub_existing"})
        self.assertEqual({row["id"] for row in self.db.persons.find()}, {"per_existing"})
        [publication] = prepared.read_models("publications", Publication)
        [person] = prepared.read_models("persons", Person)
        self.assertEqual((publication.title, publication.full_text), ("Updated", "Downloaded text"))
        self.assertEqual(person.authored[0].publication_id, publication.id)
        self.assertEqual(person.email, "kept@example.invalid")
        self.assertEqual(
            [(item.scheme, item.value, item.normalized_key) for item in publication.identifiers],
            [("openalex", "W1", "openalex:W1")],
        )
        self.assertEqual(
            [(item.scheme, item.value, item.normalized_key) for item in person.identifiers],
            [("openalex", "A1", "openalex:A1")],
        )
        self.assertEqual(
            self.db.publications.find_one()["source_records"][0]["metadata"]["unrelated"],
            record["metadata"]["unrelated"],
        )
        self.assertEqual(self.db.publications.find_one()["schema_version"], 2)
        self.assertEqual(self.db.persons.find_one()["schema_version"], 2)

    def test_main_identity_keys_without_denormalized_identifier_fields_are_resolved(self):
        self.db.publications.insert_one(
            {
                "_id": "pub_existing",
                "id": "pub_existing",
                "title": "Original",
                "groups": ["old"],
            }
        )
        self.db.persons.insert_one(
            {
                "_id": "per_existing",
                "id": "per_existing",
                "is_itmo": False,
                "groups": ["old"],
            }
        )
        for entity, key, owner in (
            ("publication", "openalex:W1", "pub_existing"),
            ("person", "openalex:A1", "per_existing"),
        ):
            self.db.identity_keys.insert_one({"_id": f"{entity}:{key}", "entity": entity, "entity_id": owner})
        prepared = self.normalize("new", self.work(), "2025-02-01T00:00:00+00:00")
        self.assertEqual([row.id for row in prepared.read_models("publications", Publication)], ["pub_existing"])
        self.assertEqual([row.id for row in prepared.read_models("persons", Person)], ["per_existing"])

    def test_main_doi_identity_routes_a_new_openalex_key_to_its_durable_id(self):
        self.db.publications.insert_one(
            {
                "_id": "pub_existing",
                "id": "pub_existing",
                "title": "Original",
                "groups": ["old"],
                "identifiers": [{"scheme": "doi", "value": "10.1/paper", "normalized_key": "doi:10.1/paper"}],
            }
        )
        self.db.identity_keys.insert_one(
            {
                "_id": "publication:doi:10.1/paper",
                "entity": "publication",
                "entity_id": "pub_existing",
            }
        )
        work = self.work()
        work["doi"] = "https://doi.org/10.1/PAPER"
        prepared = self.normalize("new", work, "2025-02-01T00:00:00+00:00")
        self.assertEqual([row.id for row in prepared.read_models("publications", Publication)], ["pub_existing"])
        work.pop("doi")
        again = self.normalize("another", work, "2025-03-01T00:00:00+00:00")
        self.assertEqual([row.id for row in again.read_models("publications", Publication)], ["pub_existing"])

    def test_attached_source_contributes_pdf_without_replacing_primary_bibliography(self):
        self.db.publications.insert_one(
            {
                "_id": "pub_existing",
                "id": "pub_existing",
                "title": "Primary title",
                "type": "article",
                "openalex_url": "https://openalex.org/W1",
                "doi": "https://doi.org/10.1/paper",
                "groups": ["old"],
                "identifiers": [{"scheme": "doi", "value": "10.1/paper", "normalized_key": "doi:10.1/paper"}],
            }
        )
        work = self.work("Secondary title")
        work.update(
            id="https://openalex.org/W2",
            type="preprint",
            doi="https://doi.org/10.1/paper",
            best_oa_location={"pdf_url": "https://example.invalid/W2.pdf"},
        )
        prepared = self.normalize("new", work, "2025-02-01T00:00:00+00:00")
        [publication] = prepared.read_models("publications", Publication)
        self.assertEqual(publication.title, "Primary title")
        self.assertEqual(publication.openalex_url, "https://openalex.org/W1")
        self.assertEqual(publication.pdf_urls, ["https://example.invalid/W2.pdf"])
        secondary = next(record for record in publication.source_records if record.source_id == "W2")
        self.assertEqual(secondary.pdf_urls, publication.pdf_urls)
        self.assertEqual({record.source_id for record in publication.source_records}, {"W1", "W2"})

    def test_main_occurrence_identity_keeps_unidentified_uuid_author(self):
        key = "occurrence:openalex:W1:1"
        self.db.persons.insert_one(
            {
                "_id": "per_existing",
                "id": "per_existing",
                "is_itmo": False,
                "groups": ["old"],
                "schema_version": 2,
                "identifiers": [{"scheme": "occurrence", "value": "openalex:W1:1", "normalized_key": key}],
            }
        )
        self.db.identity_keys.insert_one({"_id": f"person:{key}", "entity": "person", "entity_id": "per_existing"})
        work = self.work()
        work["authorships"][0]["author"]["id"] = None
        prepared = self.normalize("new", work, "2025-02-01T00:00:00+00:00")
        self.assertEqual([row.id for row in prepared.read_models("persons", Person)], ["per_existing"])

    def test_main_orcid_identity_retains_new_source_alias_for_later_groups(self):
        orcid = "0000-0002-1825-0097"
        key = f"orcid:{orcid}"
        self.db.persons.insert_one(
            {
                "_id": "per_existing",
                "id": "per_existing",
                "is_itmo": False,
                "groups": ["old"],
                "schema_version": 2,
                "identifiers": [{"scheme": "orcid", "value": orcid, "normalized_key": key}],
            }
        )
        work = self.work()
        work["authorships"][0]["author"]["orcid"] = f"https://orcid.org/{orcid}"
        self.normalize("new", work, "2025-02-01T00:00:00+00:00")
        work["id"] = "https://openalex.org/W2"
        work["authorships"][0]["author"].pop("orcid")
        prepared = self.normalize("another", work, "2025-03-01T00:00:00+00:00")
        self.assertEqual([row.id for row in prepared.read_models("persons", Person)], ["per_existing"])
        self.assertEqual(self.db.persons.count_documents({}), 1)

    def test_identity_key_owner_without_live_row_is_not_replaced_by_a_source_id(self):
        for entity, source_id, owner in (("publication", "W1", "pub_existing"), ("person", "A1", "per_existing")):
            self.db.identity_keys.insert_one(
                {
                    "_id": f"{entity}:openalex:{source_id}",
                    "entity": entity,
                    "entity_id": owner,
                }
            )
        prepared = self.normalize("new", self.work(), "2025-02-01T00:00:00+00:00")
        self.assertEqual([row.id for row in prepared.read_models("publications", Publication)], ["pub_existing"])
        self.assertEqual([row.id for row in prepared.read_models("persons", Person)], ["per_existing"])

    def test_model_roundtrip_preserves_main_identity_metadata(self):
        fields = {
            "schema_version": 2,
            "identifiers": [{"scheme": "openalex", "value": "W1", "normalized_key": "openalex:W1"}],
            "source_records": [{"key": "openalex:W1", "metadata": {"custom": [None, {"a": "b"}]}}],
            "source_keys": ["openalex:W1"],
            "sources": ["openalex"],
        }
        row = Publication.model_validate({"id": "pub_existing", "title": "Paper", **fields})
        self.assertIsInstance(row.identifiers[0], ExternalIdentifier)
        self.assertIsInstance(row.source_records[0], PublicationSourceRecord)
        self.assertEqual(row.source_records[0].key, "openalex:W1")
        self.assertEqual(row.source_records[0].metadata, fields["source_records"][0]["metadata"])
        self.assertEqual((row.sources, row.source_keys), (fields["sources"], fields["source_keys"]))
        self.assertEqual(Publication.model_validate(row.model_dump()), row)
        person = Person.model_validate(
            {"id": "per_existing", "is_itmo": False, "schema_version": 2, "identifiers": fields["identifiers"]}
        )
        self.assertEqual(person.identifiers[0].normalized_key, "openalex:W1")
        self.assertEqual(person.model_dump()["schema_version"], 2)

    def test_replaying_older_group_does_not_replace_newer_publication_metadata(self):
        old = self.work("Old title")
        old.update({"doi": "https://doi.org/10.1/old", "abstract_inverted_index": {"Old": [0]}})
        new = self.work("New title")
        new.update(
            {
                "doi": "https://doi.org/10.1/new",
                "publication_date": "2026-01-02",
                "abstract_inverted_index": {"New": [0]},
                "type": "article",
                "primary_location": {"source": {"display_name": "New journal", "type": "journal"}},
            }
        )
        self.normalize("old", old, "2025-01-01T00:00:00+00:00")
        self.normalize("new", new, "2025-02-01T00:00:00+00:00")
        prepared = PreparedStore(self.db, "old")
        before = next(prepared.read_models("publications", Publication)).model_dump(mode="json")
        OpenAlexNormalizer(RawStore(self.db, "old"), prepared).run()
        self.assertEqual(next(prepared.read_models("publications", Publication)).model_dump(mode="json"), before)

    def test_main_source_observation_rejects_older_raw_even_without_new_watermark(self):
        self.db.publications.insert_one(
            {
                "_id": "W1",
                "id": "W1",
                "title": "Newer",
                "groups": ["new"],
                "source_records": [
                    {
                        "key": "openalex:W1",
                        "source": "openalex",
                        "source_id": "W1",
                        "metadata": {"observed_at": "2025-02-01T00:00:00+00:00"},
                    }
                ],
            }
        )
        prepared = self.normalize("old", self.work("Older"), "2025-01-01T00:00:00+00:00")
        self.assertEqual(next(prepared.read_models("publications", Publication)).title, "Newer")

    def test_complete_newer_authors_retire_active_edges_but_keep_membership_sources(self):
        self.normalize("old", self.work(authors=("A1", "A2")), "2025-01-01T00:00:00+00:00")
        self.normalize("new", self.work(authors=("A2",)), "2025-02-01T00:00:00+00:00")
        people = {row.id: row for row in PreparedStore(self.db, "new").read_models("persons", Person)}
        self.assertEqual(people["A1"].authored, [])
        self.assertEqual([(row.publication_id, row.position) for row in people["A2"].authored], [("W1", 1)])
        self.assertTrue(people["A1"].membership_work_sources)
        self.assertEqual(people["A1"].membership_work_sources[0].institution_source_id, "W1")
        self.assertEqual(people["A1"].membership_work_sources[0].institution_rors, [])
        OpenAlexNormalizer(RawStore(self.db, "old"), PreparedStore(self.db, "old")).run()
        self.assertEqual(Person.model_validate(self.db.persons.find_one({"id": "A1"})).authored, [])

    def test_withdrawing_primary_author_keeps_another_retained_sources_authorship(self):
        stamp = "2025-01-01T00:00:00+00:00"
        old = PreparedStore(self.db, "old")
        old.write_rows(
            "publications",
            [
                {
                    "id": "W1",
                    "title": "Paper",
                    "merged_ids": ["W2"],
                    "source_records": [
                        {
                            "key": f"openalex:{work_id}",
                            "source": "openalex",
                            "source_id": work_id,
                            "authors": [
                                {
                                    "person_id": "A1",
                                    "source_author_id": "A1",
                                    "position": position,
                                    "institution_rors": ["04txgxn49"],
                                    "observed_at": stamp,
                                }
                            ],
                            "metadata": {"observed_at": stamp},
                        }
                        for work_id, position in (("W1", 1), ("W2", 3))
                    ],
                }
            ],
        )
        old.write_rows(
            "persons",
            [
                {
                    "id": "A1",
                    "openalex_id": "A1",
                    "is_itmo": True,
                    "authored": [
                        {
                            "publication_id": "W1",
                            "position": 1,
                            "institution_source_id": "W1",
                            "institution_source_person_id": "A1",
                            "institution_rors": ["04txgxn49"],
                            "institution_observed_at": stamp,
                        }
                    ],
                    "membership_work_sources": [
                        {
                            "publication_id": "W1",
                            "position": position,
                            "institution_source_id": work_id,
                            "institution_source_person_id": "A1",
                            "institution_rors": ["04txgxn49"],
                            "institution_observed_at": stamp,
                        }
                        for work_id, position in (("W1", 1), ("W2", 3))
                    ],
                }
            ],
        )
        prepared = self.normalize("new", self.work(authors=()), "2025-02-01T00:00:00+00:00")
        [person] = prepared.read_models("persons", Person)
        self.assertEqual(
            [(row.publication_id, row.position, row.institution_source_id) for row in person.authored],
            [("W1", 3, "W2")],
        )
        self.assertTrue(person.is_itmo)
        before = person.model_dump(mode="json")
        OpenAlexNormalizer(RawStore(self.db, "new"), prepared).run()
        self.assertEqual(next(prepared.read_models("persons", Person)).model_dump(mode="json"), before)

    def test_incomplete_newer_author_snapshot_does_not_retire_existing_authors(self):
        self.normalize("old", self.work(authors=("A1", "A2")), "2025-01-01T00:00:00+00:00")
        new = self.work(authors=("A1",))
        new["is_authors_truncated"] = True
        self.normalize("new", new, "2025-02-01T00:00:00+00:00")
        self.assertTrue(Person.model_validate(self.db.persons.find_one({"id": "A2"})).authored)

    def test_new_group_routes_folded_ids_to_global_survivors(self):
        PreparedStore(self.db, "old").write_rows(
            "publications",
            [
                {
                    "id": "W9",
                    "title": "Survivor",
                    "merged_ids": ["W1"],
                }
            ],
        )
        PreparedStore(self.db, "old").write_rows(
            "persons",
            [
                {
                    "id": "A9",
                    "openalex_id": "A9",
                    "is_itmo": False,
                    "merged_ids": ["A1"],
                }
            ],
        )
        prepared = self.normalize("new", self.work(), "2025-02-01T00:00:00+00:00")
        self.assertEqual([row.id for row in prepared.read_models("publications", Publication)], ["W9"])
        [person] = prepared.read_models("persons", Person)
        self.assertEqual((person.id, person.authored[0].publication_id), ("A9", "W9"))
        self.assertEqual(self.db.publications.count_documents({}), 1)
        self.assertEqual(self.db.persons.count_documents({}), 1)

    def test_new_group_does_not_claim_still_live_merged_alias_rows(self):
        old = PreparedStore(self.db, "old")
        old.write_rows(
            "publications",
            [
                {"id": "W9", "title": "Survivor", "merged_ids": ["W1"]},
                {"id": "W1", "title": "Old alias"},
            ],
        )
        old.write_rows(
            "persons",
            [
                {"id": "A9", "openalex_id": "A9", "is_itmo": False, "merged_ids": ["A1"]},
                {"id": "A1", "openalex_id": "A1", "is_itmo": False},
            ],
        )
        prepared = self.normalize("new", self.work(), "2025-02-01T00:00:00+00:00")
        self.assertEqual([row.id for row in prepared.read_models("publications", Publication)], ["W9"])
        self.assertEqual([row.id for row in prepared.read_models("persons", Person)], ["A9"])
        self.assertNotIn("new", self.db.publications.find_one({"id": "W1"})["groups"])
        self.assertNotIn("new", self.db.persons.find_one({"id": "A1"})["groups"])

    def test_abstract_keeps_semantic_superscripts_and_subscripts_distinct(self):
        for tagged, expected, plain in (("10<sup>3</sup>", "10^(3)", "103"), ("H<sub>2</sub>O", "H_(2)O", "H2O")):
            with self.subTest(tagged=tagged):
                self.assertEqual(_abstract({"abstract_inverted_index": {tagged: [0]}}), expected)
                self.assertNotEqual(
                    _abstract({"abstract_inverted_index": {tagged: [0]}}),
                    _abstract({"abstract_inverted_index": {plain: [0]}}),
                )

    def test_abstract_preserves_comparisons_and_unknown_semantic_markup(self):
        for text in ("p < 0.05 and q > 0.01", "<semantic-op>x</semantic-op>"):
            with self.subTest(text=text):
                self.assertEqual(_abstract({"abstract_inverted_index": {text: [0]}}), text)

    def test_abstract_mathml_keeps_exponents_distinct(self):
        for prefix in ("", "mml:"):
            formula = (
                f"<{prefix}math><{prefix}msup><{prefix}mn>10</{prefix}mn>"
                f"<{prefix}mn>3</{prefix}mn></{prefix}msup></{prefix}math>"
            )
            with self.subTest(prefix=prefix):
                self.assertEqual(_abstract({"abstract_inverted_index": {formula: [0]}}), "10^(3)")

    def test_abstract_mathml_fences_preserve_separators_and_child_boundaries(self):
        formulas = [
            '<math><mfenced separators="+"><mi>a</mi><mi>b</mi></mfenced></math>',
            '<math><mfenced separators=","><mi>a</mi><mi>b</mi></mfenced></math>',
            "<math><mfenced><mi>a</mi><mi>b</mi></mfenced></math>",
            "<math><mfenced><mi>ab</mi></mfenced></math>",
        ]
        rendered = [_abstract({"abstract_inverted_index": {formula: [0]}}) for formula in formulas]
        self.assertEqual(len(set(rendered)), len(formulas))

    def test_abstract_mathml_preserves_unknown_semantic_attributes(self):
        for element, attribute in (("semantic-op", "kind"), ("mi", "mathvariant")):
            first = f'<math><{element} {attribute}="vector">x</{element}></math>'
            second = f'<math><{element} {attribute}="scalar">x</{element}></math>'
            with self.subTest(element=element):
                self.assertNotEqual(
                    _abstract({"abstract_inverted_index": {first: [0]}}),
                    _abstract({"abstract_inverted_index": {second: [0]}}),
                )

    def test_unknown_typed_source_and_identity_metadata_survives_refresh(self):
        self.normalize("old", self.work(), "2025-01-01T00:00:00+00:00")
        self.db.publications.update_one(
            {"id": "W1"},
            {
                "$set": {
                    "identifiers.0.provenance": {"custom": [None, "owned"]},
                    "source_records.0.custom_source": {"token": "kept"},
                    "source_records.0.authors.0.custom_author": "kept",
                }
            },
        )
        self.db.persons.update_one(
            {"id": "A1"},
            {
                "$set": {
                    "identifiers.0.provenance": {"custom": "person"},
                }
            },
        )
        prepared = self.normalize("new", self.work("Corrected"), "2025-02-01T00:00:00+00:00")
        publication = next(prepared.read_models("publications", Publication))
        person = next(prepared.read_models("persons", Person))
        self.assertEqual(publication.identifiers[0].model_extra["provenance"], {"custom": [None, "owned"]})
        self.assertEqual(publication.source_records[0].model_extra["custom_source"], {"token": "kept"})
        self.assertEqual(publication.source_records[0].authors[0].model_extra["custom_author"], "kept")
        self.assertEqual(person.identifiers[0].model_extra["provenance"], {"custom": "person"})

    def test_conflicting_global_merge_aliases_fail_before_new_identity_claims(self):
        PreparedStore(self.db, "old").write_models(
            "persons",
            [
                Person(id="A2", is_itmo=False, merged_ids=["A1"]),
                Person(id="A3", is_itmo=False, merged_ids=["A1"]),
            ],
        )
        with self.assertRaisesRegex(ValueError, "Conflicting merge targets"):
            self.normalize("new", self.work(), "2025-02-01T00:00:00+00:00")
        self.assertEqual(self.db.identity_keys.count_documents({}), 0)
        self.assertEqual(self.db.publications.count_documents({}), 0)

    def test_stale_identity_key_owners_route_through_global_merge_chains(self):
        old = PreparedStore(self.db, "old")
        old.write_models("publications", [Publication(id="pub_final", title="Survivor", merged_ids=["pub_old"])])
        old.write_models("persons", [Person(id="per_final", is_itmo=False, merged_ids=["per_old"])])
        for entity, source, owner in (("publication", "W1", "pub_old"), ("person", "A1", "per_old")):
            self.db.identity_keys.insert_one(
                {"_id": f"{entity}:openalex:{source}", "entity": entity, "entity_id": owner}
            )
        prepared = self.normalize("new", self.work(), "2025-02-01T00:00:00+00:00")
        self.assertEqual([row.id for row in prepared.read_models("publications", Publication)], ["pub_final"])
        self.assertEqual([row.id for row in prepared.read_models("persons", Person)], ["per_final"])

    def test_foreign_author_identifier_cannot_become_a_request_id(self):
        person = Person(
            id="per_1",
            is_itmo=False,
            identifiers=[
                {
                    "scheme": "openalex",
                    "value": "https://example.invalid/A1",
                }
            ],
        )
        with self.assertRaises(ValueError):
            person_openalex_id(person)

    def test_ambiguous_author_identifier_ledger_requires_explicit_primary(self):
        person = Person(
            id="per_1",
            is_itmo=False,
            identifiers=[
                {"scheme": "openalex", "value": "A1"},
                {"scheme": "openalex", "value": "A2"},
            ],
        )
        with self.assertRaises(ValueError):
            person_openalex_id(person)
        person.openalex_id = "https://openalex.org/A2"
        self.assertEqual(person_openalex_id(person), "A2")
        self.assertEqual(person.openalex_author_id(), "A2")

    def test_uuid_person_is_not_renamed_when_its_own_group_is_replayed(self):
        prepared = PreparedStore(self.db, "own")
        prepared.write_rows(
            "persons",
            [
                {
                    "id": "per_existing",
                    "schema_version": 2,
                    "is_itmo": False,
                    "openalex_id": "A1",
                    "identifiers": [{"scheme": "openalex", "value": "A1", "normalized_key": "openalex:A1"}],
                }
            ],
        )
        before = deepcopy(self.db.persons.find_one({"id": "per_existing"}))
        OpenAlexNormalizer(RawStore(self.db, "own"), prepared).run()
        self.assertEqual([row.id for row in prepared.read_models("persons", Person)], ["per_existing"])
        self.assertEqual(
            Person.model_validate(self.db.persons.find_one()).identifiers,
            Person.model_validate(before).identifiers,
        )
