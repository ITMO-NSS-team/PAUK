import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import mongomock
import requests

from pauk.jobs.worker import Cancelled
from pauk.models import Affiliation, Authorship, Person, Publication
from pauk.models.person import MembershipOwnerSources
from pauk.models.processing import ProcessingStatus
from pauk.pipeline.membership import apply_membership, refresh_orcid_membership
from pauk.pipeline.stages.persons import PersonsStage
from pauk.settings import Settings
from pauk.storage import PreparedStore, RawStore


class PersonsResumeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Settings(data_dir=Path(tmp.name))
        db = mongomock.MongoClient()["pauk_test"]
        self.prepared = PreparedStore(db, "sample")
        self.raw = RawStore(db, "sample")

    @patch("pauk.pipeline.stages.persons.OrcidClient")
    @patch("pauk.pipeline.stages.persons.CrossrefClient")
    @patch("pauk.pipeline.stages.persons.OpenAlexClient")
    def test_completed_source_is_saved_before_later_person_interrupts(self, openalex, _crossref, _orcid):
        self.prepared.write_models("persons", [
            Person(id="P1", openalex_id="A1", is_itmo=False),
            Person(id="P2", openalex_id="A2", is_itmo=False),
        ])
        openalex.return_value.get_author.side_effect = [
            {"display_name": "First"}, KeyboardInterrupt(),
        ]
        with self.assertRaises(KeyboardInterrupt):
            PersonsStage(self.prepared, self.raw, self.config).run()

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
        }}, "activities-summary": {"employments": {"affiliation-group": []}}}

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

    def seed_orcid_person(self, *, supported):
        person = Person(id="P1", is_itmo=False, orcid="0000-0001", membership_owner_sources=[
            MembershipOwnerSources(source_person_id="P1", work_ids=[], orcid_ids=["0000-0001"]),
        ])
        if supported:
            refresh_orcid_membership(person, [Affiliation(name="ITMO", ror="04txgxn49", source="orcid")],
                                     "P1", person.orcid)
            apply_membership(person)
        self.prepared.write_models("persons", [person])

    @patch("pauk.pipeline.stages.persons.OrcidClient")
    def test_incomplete_employments_never_revoke_prior_support(self, orcid):
        valid_other = {"employment-summary": {"organization": {
            "name": "Another university", "disambiguated-organization": {
                "disambiguation-source": "ROR", "disambiguated-organization-identifier": "00000000a",
            },
        }}}
        cases = (
            {}, {"activities-summary": None}, {"activities-summary": {}},
            {"activities-summary": {"employments": {}}},
            {"activities-summary": {"employments": {"affiliation-group": None}}},
            {"activities-summary": {"employments": {"affiliation-group": {}}}},
            *({"activities-summary": {"employments": {"affiliation-group": groups}}} for groups in (
                [None], [{}], [{"summaries": []}], [{"summaries": [valid_other, {}]}],
            )),
        )
        for payload in cases:
            with self.subTest(payload=payload):
                self.seed_orcid_person(supported=True)
                orcid.return_value.get_record.return_value = payload
                PersonsStage(self.prepared, self.raw, self.config).run()
                person = next(self.prepared.read_models("persons", Person))
                self.assertTrue(person.is_itmo)
                self.assertEqual(person.membership_status, "supported")
                self.assertEqual(person.processing["orcid"].status, ProcessingStatus.FAILED)
                self.assertTrue(any(row.ror == "04txgxn49" for row in person.affiliations))

    @patch("pauk.pipeline.stages.persons.OrcidClient")
    def test_missing_employments_are_unknown_and_retried_without_force(self, orcid):
        self.seed_orcid_person(supported=False)
        orcid.return_value.get_record.return_value = {"person": {}}
        stage = PersonsStage(self.prepared, self.raw, self.config)
        stage.run()
        person = next(self.prepared.read_models("persons", Person))
        self.assertEqual(person.membership_status, "unknown")
        self.assertEqual(person.membership_orcid_sources, [])
        self.assertEqual(person.processing["orcid"].status, ProcessingStatus.FAILED)
        orcid.return_value.get_record.return_value = {"activities-summary": {"employments": {
            "affiliation-group": [],
        }}}
        stage.run()
        person = next(self.prepared.read_models("persons", Person))
        self.assertEqual(person.membership_status, "unsupported")
        self.assertEqual(person.processing["orcid"].status, ProcessingStatus.COMPLETED)
        self.assertEqual(orcid.return_value.get_record.call_count, 2)

    @patch("pauk.pipeline.stages.persons.OrcidClient")
    def test_name_only_employment_enriches_display_without_proving_negative_membership(self, orcid):
        orcid.return_value.get_record.return_value = {"activities-summary": {"employments": {
            "affiliation-group": [{"summaries": [{"employment-summary": {
                "organization": {"name": "Unresolved university"},
            }}]}],
        }}}
        for supported in (False, True):
            with self.subTest(prior_support=supported):
                self.seed_orcid_person(supported=supported)
                PersonsStage(self.prepared, self.raw, self.config).run()
                person = next(self.prepared.read_models("persons", Person))
                self.assertEqual(person.membership_status, "supported" if supported else "unknown")
                self.assertEqual(person.processing["orcid"].status, ProcessingStatus.COMPLETED)
                self.assertIn("Unresolved university", [row.name for row in person.affiliations])

    @patch("pauk.pipeline.stages.persons.OrcidClient")
    def test_validated_empty_v3_employments_can_retract_old_support(self, orcid):
        self.seed_orcid_person(supported=True)
        orcid.return_value.get_record.return_value = {"activities-summary": {"employments": {
            "last-modified-date": None, "path": "/0000-0001/employments", "affiliation-group": [],
        }}}
        PersonsStage(self.prepared, self.raw, self.config).run()
        person = next(self.prepared.read_models("persons", Person))
        self.assertFalse(person.is_itmo)
        self.assertEqual(person.membership_status, "unsupported")
        self.assertEqual(person.processing["orcid"].status, ProcessingStatus.COMPLETED)

    def test_worker_cancellation_during_source_retry_is_not_a_failed_response(self):
        for source in ("openalex_author", "orcid", "crossref"):
            with self.subTest(source=source):
                person = Person(id="P1", is_itmo=False, openalex_id="A1" if source == "openalex_author" else None,
                                orcid="0000-0001" if source == "orcid" else None,
                                authored=[Authorship(publication_id="W1", position=1)] if source == "crossref" else [])
                self.prepared.write_models("persons", [person])
                self.prepared.write_models("publications", [Publication(id="W1", title="Test paper", doi="10.1234/test")]
                                           if source == "crossref" else [])
                cancelled = [False]
                stopped = Cancelled("stop during HTTP wait")

                def report(*_, cancelled=cancelled, stopped=stopped):
                    if cancelled[0]:
                        raise stopped

                def wait(_seconds, cancelled=cancelled):
                    cancelled[0] = True

                response = requests.Response()
                response.status_code = 503
                response.headers["Retry-After"] = "3600"
                stage = PersonsStage(self.prepared, self.raw, self.config, on_progress=report)
                stage.REPORT_SECONDS = 0
                with (
                    patch("pauk.sources.base.HttpClient._send", return_value=response) as send,
                    patch("pauk.sources.base.time.sleep", side_effect=wait) as sleep,
                    self.assertRaises(Cancelled) as caught,
                ):
                    stage.run()
                self.assertIs(caught.exception, stopped)
                sleep.assert_called_once_with(1.0)
                send.assert_called_once()
                result = next(self.prepared.read_models("persons", Person))
                self.assertNotIn(source, result.processing)
                if source == "crossref":
                    publication = next(self.prepared.read_models("publications", Publication))
                    self.assertNotIn(source, publication.processing)


if __name__ == "__main__":
    unittest.main()
