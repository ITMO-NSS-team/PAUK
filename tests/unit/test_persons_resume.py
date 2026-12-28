import tempfile
import threading
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import mongomock
import requests

from pauk.jobs.worker import Cancelled
from pauk.models import Affiliation, Authorship, Person, Publication
from pauk.models.person import MembershipOwnerSources
from pauk.models.processing import ProcessingState, ProcessingStatus
from pauk.pipeline.membership import ITMO_ROR_ID, POLICY_VERSION, apply_membership, refresh_orcid_membership
from pauk.pipeline.stages.base import PreparedSelection
from pauk.pipeline.stages.persons import PersonsStage
from pauk.settings import Settings
from pauk.sources.orcid import OrcidAuthenticationError
from pauk.storage import PreparedStore, RawStore


class PersonsResumeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Settings(data_dir=Path(tmp.name), orcid_client_id="", orcid_client_secret="")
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

    @patch("pauk.pipeline.stages.persons.OrcidClient")
    def test_only_newer_authoritative_orcid_observations_can_retract_membership(self, orcid):
        observed_at = datetime(2026, 10, 30, tzinfo=UTC)
        self.seed_orcid_person(supported=False)
        person = next(self.prepared.read_models("persons", Person))
        refresh_orcid_membership(person, [Affiliation(name="ITMO", ror="04txgxn49", source="orcid")],
                                 "P1", person.orcid, observed_at=observed_at)
        apply_membership(person)
        self.prepared.upsert_models("persons", [person])
        orcid.return_value.get_record.return_value = {"activities-summary": {"employments": {
            "affiliation-group": [],
        }}}
        for incoming in (observed_at - timedelta(days=1), observed_at, observed_at + timedelta(days=1)):
            with self.subTest(incoming=incoming), patch.object(self.raw, "append", return_value=incoming):
                PersonsStage(self.prepared, self.raw, self.config, force=True).run()
                person = next(self.prepared.read_models("persons", Person))
                self.assertEqual(person.is_itmo, incoming <= observed_at)
                self.assertEqual(person.membership_status, "supported" if incoming <= observed_at else "unsupported")
                self.assertEqual(person.membership_orcid_sources[0].observed_at, max(incoming, observed_at))
                self.assertEqual(person.processing["orcid"].status, ProcessingStatus.COMPLETED)

    @patch("pauk.pipeline.stages.persons.OrcidClient")
    def test_shared_name_only_orcid_profile_preserves_each_original_owner(self, orcid):
        self.prepared.write_models("persons", [
            Person(id=identifier, is_itmo=False, orcid="record") for identifier in ("P1", "P2")
        ])
        orcid.return_value.get_record.return_value = {"activities-summary": {"employments": {
            "affiliation-group": [{"summaries": [{"employment-summary": {
                "organization": {"name": "Unresolved university"},
            }}]}],
        }}}
        PersonsStage(self.prepared, self.raw, self.config).run()
        for person in self.prepared.read_models("persons", Person):
            self.assertEqual(person.affiliations[0].source_person_id, person.id)
            self.assertEqual(person.affiliations[0].source_id, "record")
            self.assertEqual(person.membership_orcid_sources, [])
            self.assertEqual(person.membership_status, "unknown")
        orcid.return_value.get_record.assert_called_once_with("record")

    def test_worker_cancellation_during_source_retry_is_not_a_failed_response(self):
        for source in ("openalex_author", "orcid", "crossref"):
            with self.subTest(source=source):
                person = Person(id="P1", is_itmo=False, openalex_id="A1" if source == "openalex_author" else None,
                                orcid="0000-0001" if source == "orcid" else None,
                                authored=[Authorship(publication_id="W1", position=1)] if source == "crossref" else [])
                self.prepared.write_models("persons", [person])
                self.prepared.write_models("publications", [Publication(id="W1", title="Test paper", doi="10.1234/test")]
                                           if source == "crossref" else [])
                requested = threading.Event()
                stopped = Cancelled("stop during HTTP wait")

                def report(*_, requested=requested, stopped=stopped):
                    if requested.is_set():
                        raise stopped

                response = requests.Response()
                response.status_code = 503
                response.headers["Retry-After"] = "3600"

                def unavailable(*_, requested=requested, response=response):
                    requested.set()
                    return response

                config = replace(self.config, orcid_client_id="", orcid_client_secret="")
                stage = PersonsStage(self.prepared, self.raw, config, on_progress=report)
                stage.REPORT_SECONDS = 0
                with (
                    patch("pauk.sources.base.HttpClient._send", side_effect=unavailable) as send,
                    patch("pauk.sources.base.time.sleep") as sleep,
                    self.assertRaises(Cancelled) as caught,
                ):
                    stage.run()
                self.assertIs(caught.exception, stopped)
                sleep.assert_not_called()
                send.assert_called_once()
                result = next(self.prepared.read_models("persons", Person))
                self.assertNotIn(source, result.processing)
                if source == "crossref":
                    publication = next(self.prepared.read_models("publications", Publication))
                    self.assertNotIn(source, publication.processing)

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
        orcid.return_value.get_record.return_value = {"activities-summary": {"employments": {"affiliation-group": []}}}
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
    def test_cached_crossref_checks_names_and_assigned_ids_across_duplicate_works(self, crossref):
        doi = "10.1/test"
        identifier = "0000-0002-1825-0097"
        self.prepared.write_models("publications", [
            Publication(id="W1", title="First", doi=doi),
            Publication(id="W2", title="Second", doi="https://doi.org/10.1/TEST/"),
        ])
        self.raw.append("crossref", {"message": {"author": [{"family": "Kim", "ORCID": identifier}]}},
                        {"doi": f"https://doi.org/{doi}"})
        stage = PersonsStage(self.prepared, self.raw, self.config, selection=PreparedSelection("persons", frozenset({"P"})))
        other = self.external_author("E", name_raw="John Lee", orcid=identifier)
        other.authored[0].publication_id = "W2"
        self.prepared.write_models("persons", [
            Person(id="P", is_itmo=True, name_raw="Alex Kim", authored=[{"publication_id": "W1"}]), other,
        ])
        stage.run()
        self.assertIsNone(self.prepared.db.persons.find_one("P").get("orcid"))
        other.name_raw, other.orcid = "John Kim", None
        self.prepared.upsert_models("persons", [other])
        self.assertGreater(stage.run()["crossref"], 0)
        self.assertIsNone(self.prepared.db.persons.find_one("P").get("orcid"))
        crossref.assert_not_called()

    @patch("pauk.pipeline.stages.persons.OrcidClient")
    @patch("pauk.pipeline.stages.persons.CrossrefClient")
    def test_crossref_checks_coauthors_from_other_groups_without_updating_them(self, crossref, orcid):
        identifier = "0000-0002-1825-0097"
        doi = "10.1/test"
        db = self.prepared.db
        other = PreparedStore(db, "other")
        self.prepared.write_models("publications", [Publication(
            id="W1", title="First", doi=doi,
            processing={"crossref": ProcessingState(status=ProcessingStatus.COMPLETED_EMPTY, request_key=doi)},
        )])
        self.prepared.write_models("persons", [
            Person(id="P", is_itmo=True, name_raw="Alex Kim", authored=[{"publication_id": "W1"}]),
        ])
        other.write_models("publications", [Publication(id="W2", title="Second", doi=" DOI:10.1/TEST/ ")])
        author = Person(id="E", is_itmo=False, name_raw="John Lee", orcid=identifier, authored=[{"publication_id": "W2"}])
        other.write_models("persons", [author])
        RawStore(db, other.group).append("crossref", {"message": {"author": [
            {"family": "Kim", "ORCID": identifier},
        ]}}, {"doi": doi})
        stage = PersonsStage(self.prepared, self.raw, self.config,
                             selection=PreparedSelection("persons", frozenset({"P"})))
        other_state = db.publications.find_one("W2")

        with self.subTest("ORCID already assigned outside the group"):
            stage.run()
            self.assertIsNone(db.persons.find_one("P").get("orcid"))

        with self.subTest("surname is ambiguous across groups"):
            author.name_raw, author.orcid = "John Kim", None
            other.upsert_models("persons", [author])
            self.assertEqual(stage.run()["crossref"], 1)
            self.assertIsNone(db.persons.find_one("P").get("orcid"))

        self.assertEqual(list(other.read_models("persons", Person)), [author])
        self.assertEqual(db.publications.find_one("W2"), other_state)
        crossref.assert_not_called()
        orcid.assert_not_called()

    @patch("pauk.pipeline.stages.persons.OrcidClient")
    @patch("pauk.pipeline.stages.persons.CrossrefClient")
    def test_crossref_rechecks_saved_response_when_a_coauthors_orcid_is_corrected(self, crossref, orcid):
        identifier = "0000-0002-1825-0097"
        doi = "10.1/test"
        db = self.prepared.db
        other = PreparedStore(db, "other")
        self.prepared.write_models("publications", [Publication(id="W1", title="First", doi=doi)])
        self.prepared.write_models("persons", [
            Person(id="P", is_itmo=True, name_raw="Alex Kim", authored=[{"publication_id": "W1"}]),
        ])
        other.write_models("publications", [Publication(id="W2", title="Second", doi=doi)])
        author = Person(id="E", is_itmo=False, name_raw="John Lee", orcid=identifier,
                        authored=[{"publication_id": "W2"}])
        other.write_models("persons", [author])
        RawStore(db, other.group).append("crossref", {"message": {"author": [
            {"family": "Kim", "ORCID": identifier},
        ]}}, {"doi": doi})
        orcid.return_value.get_record.return_value = {"person": {}}
        stage = PersonsStage(self.prepared, self.raw, self.config)

        stage.run()
        self.assertIsNone(db.persons.find_one("P").get("orcid"))
        self.assertEqual(stage.run(), {"persons": 0, "crossref": 0})

        author.orcid = "0000-0001-5109-3700"
        other.upsert_models("persons", [author])
        stage.run()
        self.assertEqual(db.persons.find_one("P").get("orcid"), identifier)
        self.assertEqual(list(other.read_models("persons", Person)), [author])
        crossref.assert_not_called()
        orcid.return_value.get_record.assert_called_once_with(identifier)

    @patch("pauk.pipeline.stages.persons.OrcidClient")
    @patch("pauk.pipeline.stages.persons.CrossrefClient")
    def test_crossref_rechecks_an_author_added_to_the_current_publication(self, crossref, orcid):
        identifier = "0000-0002-1825-0097"
        doi = "10.1/test"
        db = self.prepared.db
        other = PreparedStore(db, "other")
        self.prepared.write_models("publications", [Publication(id="W1", title="First", doi=doi)])
        other.write_models("publications", [Publication(id="W2", title="Second", doi=doi)])
        author = Person(id="P", is_itmo=True, name_raw="Alex Kim", authored=[{"publication_id": "W2"}])
        self.prepared.write_models("persons", [
            author, Person(id="Q", is_itmo=False, name_raw="Jan Lee", authored=[{"publication_id": "W1"}]),
        ])
        self.raw.append("crossref", {"message": {"author": [
            {"family": "Kim", "ORCID": identifier},
        ]}}, {"doi": doi})
        orcid.return_value.get_record.return_value = {"person": {}}
        stage = PersonsStage(self.prepared, self.raw, self.config)

        stage.run()
        self.assertIsNone(db.persons.find_one("P").get("orcid"))

        author.authored.append(Authorship(publication_id="W1"))
        self.prepared.upsert_models("persons", [author])
        stage.run()
        self.assertEqual(db.persons.find_one("P").get("orcid"), identifier)
        crossref.assert_not_called()
        orcid.return_value.get_record.assert_called_once_with(identifier)

    @patch("pauk.pipeline.stages.persons.OrcidClient")
    @patch("pauk.pipeline.stages.persons.CrossrefClient")
    def test_crossref_reuses_another_groups_response_after_name_change(self, crossref, orcid):
        identifier = "0000-0002-1825-0097"
        work = Publication(id="W1", title="Paper", doi="doi:10.1/TEST/")
        author = Person(id="P", is_itmo=True, name_raw="Alex Smith", authored=[{"publication_id": work.id}])
        self.prepared.write_models("publications", [work])
        self.prepared.write_models("persons", [author])
        crossref.return_value.get_work.return_value = {"message": {"author": [{"family": "Kim", "ORCID": identifier}]}}
        orcid.return_value.get_record.return_value = {"activities-summary": {"employments": {"affiliation-group": []}}}
        PersonsStage(self.prepared, self.raw, self.config).run()

        db = self.prepared.db
        other = PreparedStore(db, "other")
        shared = next(self.prepared.read_models("publications", Publication))
        shared.doi = "10.1/test"
        other.write_models("publications", [shared])
        author.name_raw = "Alex Kim"
        other.write_models("persons", [author])
        PersonsStage(other, RawStore(db, "other"), self.config).run()
        crossref.return_value.get_work.assert_called_once_with("10.1/test")
        self.assertEqual(db.persons.find_one("P").get("orcid"), identifier)
        PersonsStage(other, RawStore(db, "other"), self.config, force=True).run()
        self.assertEqual(crossref.return_value.get_work.call_count, 2)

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
