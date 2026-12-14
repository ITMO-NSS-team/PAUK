import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import mongomock

from pauk.models import Person, Publication
from pauk.models.processing import ProcessingState, ProcessingStatus
from pauk.pipeline.membership import ITMO_ROR_ID, POLICY_VERSION
from pauk.pipeline.stages.base import PreparedSelection
from pauk.pipeline.stages.persons import PersonsStage
from pauk.settings import Settings
from pauk.sources.orcid import OrcidAuthenticationError
from pauk.storage import PreparedStore, RawStore


class PersonsResumeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Settings(data_dir=Path(tmp.name))
        db = mongomock.MongoClient()["pauk_test"]
        self.prepared = PreparedStore(db, "sample")
        self.raw = RawStore(db, "sample")

    @staticmethod
    def external_author(person_id, **kwargs):
        return Person(
            id=person_id, is_itmo=False, membership_status="unsupported", membership_policy=POLICY_VERSION,
            membership_owner_sources=[{"source_person_id": person_id, "work_ids": ["W1"]}],
            authored=[{"publication_id": "W1", "institution_source_id": "W1",
                       "institution_source_person_id": person_id, "institution_rors": ["012345678"]}],
            **kwargs,
        )

    @patch("pauk.pipeline.stages.persons.OrcidClient")
    @patch("pauk.pipeline.stages.persons.CrossrefClient")
    @patch("pauk.pipeline.stages.persons.OpenAlexClient")
    def test_completed_source_is_saved_before_later_person_interrupts(self, openalex, _crossref, _orcid):
        self.prepared.write_models("persons", [
            Person(id="P1", openalex_id="A1", is_itmo=False),
            Person(id="P2", openalex_id="A2", is_itmo=False),
        ])
        openalex.return_value.get_author.side_effect = [
            {"id": "A1", "display_name": "First"}, KeyboardInterrupt(),
        ]
        openalex.return_value.get_authors.return_value = {}
        with self.assertRaises(KeyboardInterrupt):
            PersonsStage(self.prepared, self.raw, replace(self.config, persons_concurrency=1)).run()

        rows = {person.id: person for person in self.prepared.read_models("persons", Person)}
        self.assertEqual(rows["P1"].processing["openalex_author"].status, ProcessingStatus.COMPLETED)
        self.assertNotIn("openalex_author", rows["P2"].processing)

    @patch("pauk.pipeline.stages.persons.OrcidClient")
    @patch("pauk.pipeline.stages.persons.CrossrefClient")
    @patch("pauk.pipeline.stages.persons.OpenAlexClient")
    def test_legacy_openreview_state_does_not_block_orcid_or_resume(self, openalex, _crossref, orcid):
        self.prepared.write_rows("persons", [{
            "id": "P1", "is_itmo": True, "orcid": "0000-0001-2345-6789",
            "openreview": "~Ada_Lovelace1",
            "_processing": {"openreview": {"status": "failed", "phase": "email"}},
        }])
        orcid.return_value.get_record.return_value = {"person": {"researcher-urls": {
            "researcher-url": [
                {"url": {"value": "https://github.com/ada"}},
                {"url": {"value": "https://scholar.google.com/citations?user=ada"}},
            ],
        }}}

        stage = PersonsStage(self.prepared, self.raw, self.config)
        result = stage.run()
        person = next(self.prepared.read_models("persons", Person))
        self.assertEqual(person.github, "ada")
        self.assertEqual(person.google_scholar, "https://scholar.google.com/citations?user=ada")
        self.assertEqual(person.processing["orcid"].status, ProcessingStatus.COMPLETED)
        self.assertNotIn("openreview", person.model_dump())
        self.assertEqual(set(result), {"persons", "crossref"})

        self.assertEqual(stage.run(), {"persons": 0, "crossref": 0})
        orcid.return_value.get_record.assert_called_once_with("0000-0001-2345-6789")
        openalex.return_value.get_author.assert_not_called()

    @patch("pauk.pipeline.stages.persons.OrcidClient")
    @patch("pauk.pipeline.stages.persons.CrossrefClient")
    @patch("pauk.pipeline.stages.persons.OpenAlexClient")
    def test_authentication_error_stops_the_stage_without_losing_openalex(self, openalex, _crossref, orcid):
        self.prepared.write_models("persons", [
            Person(id="P1", openalex_id="A1", orcid="0000-0001-2345-6789", is_itmo=False),
            Person(id="P2", openalex_id="A2", orcid="0000-0001-2345-6790", is_itmo=False),
        ])
        openalex.return_value.get_authors.return_value = {
            "A1": {"id": "A1", "display_name": "Author"}, "A2": {"id": "A2", "display_name": "Author"},
        }
        orcid.return_value.authorize.side_effect = OrcidAuthenticationError("ORCID rejected the credentials")
        config = replace(self.config, orcid_client_id="app", orcid_client_secret="secret")
        with self.assertRaises(OrcidAuthenticationError):
            PersonsStage(self.prepared, self.raw, config).run()
        self.assertEqual(orcid.call_count, 1)
        self.assertEqual(orcid.call_args.args, (config.request_timeout, "app", "secret"))
        self.assertEqual(orcid.call_args.kwargs["requests_per_second"], config.orcid_rps)
        orcid.return_value.get_record.assert_not_called()
        rows = {person.id: person for person in self.prepared.read_models("persons", Person)}
        self.assertEqual(rows["P1"].processing["openalex_author"].status, ProcessingStatus.COMPLETED)
        self.assertNotIn("orcid", rows["P1"].processing)
        self.assertNotIn("orcid", rows["P2"].processing)

    @patch("pauk.pipeline.stages.persons.OrcidClient")
    @patch("pauk.pipeline.stages.persons.OpenAlexClient")
    def test_confirmed_external_stays_unprocessed_and_unknown_can_become_itmo(self, openalex, orcid):
        external_orcid, unknown_orcid = "0000-0001-5109-3700", "0000-0002-1825-0097"
        external = self.external_author("P1", openalex_id="A1", orcid=external_orcid)
        unknown = Person(id="P2", openalex_id="A2", is_itmo=False, orcid=unknown_orcid,
                         membership_status="unknown", membership_policy=POLICY_VERSION)
        self.prepared.write_models("persons", [external, unknown])
        openalex.return_value.get_author.return_value = {"id": "A2", "display_name": "A. Kim"}
        orcid.return_value.get_record.return_value = {"activities-summary": {"employments": {
            "affiliation-group": [{"summaries": [{"employment-summary": {"organization": {
                "name": "ITMO", "disambiguated-organization": {
                    "disambiguation-source": "ROR", "disambiguated-organization-identifier": ITMO_ROR_ID,
                },
            }}}]}],
        }}}

        PersonsStage(self.prepared, self.raw, self.config).run()

        openalex.return_value.get_author.assert_called_once_with("A2")
        orcid.return_value.get_record.assert_called_once_with(unknown_orcid)
        result = {person.id: person for person in self.prepared.read_models("persons", Person)}
        self.assertEqual(result["P1"], external)
        self.assertTrue(result["P2"].is_itmo)
        self.assertEqual(result["P2"].membership_status, "supported")

    @patch("pauk.pipeline.stages.persons.OrcidClient")
    def test_changing_an_orcid_reopens_a_confirmed_external_profile(self, orcid):
        old, new = "0000-0001-5109-3700", "0000-0002-1825-0097"
        self.prepared.write_models("persons", [Person(
            id="P1", is_itmo=False, orcid=new, membership_status="unsupported", membership_policy=POLICY_VERSION,
            membership_orcid_sources=[{"source_id": old, "source_person_id": "P1"}],
            processing={"orcid": ProcessingState(status=ProcessingStatus.COMPLETED, request_key=old)},
        )])
        orcid.return_value.get_record.return_value = {"person": {}}

        PersonsStage(self.prepared, self.raw, self.config).run()

        orcid.return_value.get_record.assert_called_once_with(new)

    @patch("pauk.pipeline.stages.persons.CrossrefClient")
    def test_crossref_keeps_external_namesakes_visible_even_with_person_selection(self, crossref):
        self.prepared.write_models("publications", [Publication(id="W1", title="Paper", doi="10.1/test")])
        self.prepared.write_models("persons", [
            Person(id="S", is_itmo=True, name_raw="Alex Kim", authored=[{"publication_id": "W1"}]),
            self.external_author("E", name_raw="Jane Kim"),
        ])
        crossref.return_value.get_work.return_value = {"message": {"author": [
            {"family": "Kim", "given": "Jane", "ORCID": "https://orcid.org/0000-0002-1825-0097"},
        ]}}
        for selected in (PreparedSelection("persons", frozenset({"S"})), None):
            with self.subTest(selected=selected):
                PersonsStage(self.prepared, self.raw, self.config, selection=selected).run()
                rows = {person.id: person for person in self.prepared.read_models("persons", Person)}
                self.assertIsNone(rows["S"].orcid)
                self.assertIsNone(rows["E"].orcid)
        crossref.return_value.get_work.assert_called_once_with("10.1/test")

    @patch("pauk.pipeline.stages.persons.OrcidClient")
    @patch("pauk.pipeline.stages.persons.CrossrefClient")
    def test_person_now_eligible_uses_crossref_cached_for_the_same_publication(self, crossref, orcid):
        expected = "0000-0002-1825-0097"
        self.prepared.write_models("publications", [Publication(id="W1", title="Paper", doi="10.1/test")])
        external = self.external_author("E", name_raw="Jane Lee")
        self.prepared.write_models("persons", [
            external, Person(id="S", is_itmo=True, name_raw="Alex Kim", authored=[{"publication_id": "W1"}]),
        ])
        crossref.return_value.get_work.return_value = {"message": {"author": [{"family": "Lee", "ORCID": expected}]}}
        orcid.return_value.get_record.return_value = {"person": {}}
        stage = PersonsStage(self.prepared, self.raw, self.config)
        stage.run()
        orcid.return_value.get_record.assert_not_called()

        external.is_itmo = True
        external.membership_status = "supported"
        self.prepared.upsert_models("persons", [external])
        stage.run()

        crossref.return_value.get_work.assert_called_once_with("10.1/test")
        orcid.return_value.get_record.assert_called_once_with(expected)
        self.assertEqual(self.prepared.db.persons.find_one("E")["orcid"], expected)
        self.assertEqual(stage.run(), {"persons": 0, "crossref": 0})

    @patch("pauk.pipeline.stages.persons.OrcidClient")
    @patch("pauk.pipeline.stages.persons.CrossrefClient")
    def test_crossref_cannot_assign_skipped_coauthors_orcid_to_another_author(self, crossref, orcid):
        identifier = "0000-0002-1825-0097"
        self.prepared.write_models("publications", [Publication(id="W1", title="Paper", doi="10.1/test")])
        self.prepared.write_models("persons", [
            self.external_author("E", name_raw="Jane Lee", orcid=identifier),
            Person(id="S", is_itmo=True, name_raw="Alex Kim", authored=[{"publication_id": "W1"}]),
        ])
        crossref.return_value.get_work.return_value = {"message": {"author": [
            {"family": "Kim", "ORCID": f"https://orcid.org/{identifier}"},
        ]}}
        PersonsStage(self.prepared, self.raw, self.config).run()
        self.assertIsNone(self.prepared.db.persons.find_one("S").get("orcid"))
        orcid.assert_not_called()

    def test_crossref_rejects_repeated_surnames_and_shared_orcids(self):
        authors = [
            {"family": "Lee", "ORCID": "0000-0001-5109-3700"}, {"family": "LEE"},
            {"family": "Kim", "ORCID": "0000-0002-1825-0097"},
            {"family": "Li", "ORCID": "https://orcid.org/0000-0002-1825-0097"},
        ]
        self.assertEqual(PersonsStage._crossref_orcids({"message": {"author": authors}}), {})

    @patch("pauk.pipeline.stages.persons.CrossrefClient")
    def test_failed_refresh_does_not_replay_stale_response_from_same_doi(self, crossref):
        doi = "10.1/test"
        self.prepared.write_models("publications", [
            Publication(id="W1", title="First", doi=doi),
            Publication(id="W2", title="Second", doi=doi,
                        processing={"crossref": ProcessingState(status=ProcessingStatus.FAILED)}),
        ])
        self.prepared.write_models("persons", [Person(id="P1", is_itmo=True, authored=[
            {"publication_id": "W1"}, {"publication_id": "W2"},
        ])])
        self.raw.append("crossref", {"message": {"author": []}}, {"doi": doi})
        crossref.return_value.get_work.return_value = {"message": {"author": []}}
        PersonsStage(self.prepared, self.raw, self.config).run()
        crossref.return_value.get_work.assert_called_once_with(doi)

    @patch("pauk.pipeline.stages.persons.CrossrefClient")
    def test_invalid_cached_crossref_response_is_fetched_again(self, crossref):
        doi = "10.1/test"
        self.prepared.write_models("publications", [Publication(id="W1", title="Paper", doi=doi)])
        self.prepared.write_models("persons", [Person(id="P1", is_itmo=True, authored=[{"publication_id": "W1"}])])
        self.raw.append("crossref", {"message": {"author": []}}, {"doi": doi})
        self.raw.append("crossref", {"message": {"author": {}}}, {"doi": doi})
        crossref.return_value.get_work.return_value = {"message": {"author": []}}

        PersonsStage(self.prepared, self.raw, self.config).run()

        crossref.return_value.get_work.assert_called_once_with(doi)
        publication = next(self.prepared.read_models("publications", Publication))
        self.assertEqual(publication.processing["crossref"].status, ProcessingStatus.COMPLETED_EMPTY)


if __name__ == "__main__":
    unittest.main()
