import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import mongomock

from pauk.models import Authorship, GitHubMatchResult, Person, Publication
from pauk.pipeline.github_matches import apply_matches, retract_matches
from pauk.pipeline.stages.persons import PersonsStage
from pauk.settings import Settings
from pauk.storage import PreparedStore, RawStore, review

ITMO_INSTITUTION = {"display_name": "ITMO University", "ror": "https://ror.org/04txgxn49"}


def openalex_author(affiliations=(), last_known=(), orcid=None):
    payload = {
        "id": "https://openalex.org/A1", "display_name": "Anonymous Depositor",
        "affiliations": [{"institution": institution, "years": years}
                         for institution, years in affiliations],
        "last_known_institutions": list(last_known),
    }
    if orcid:
        payload["orcid"] = f"https://orcid.org/{orcid}"
    return payload


def orcid_record(name, start=None, end=None, ror=None):
    organization = {"name": name}
    if ror:
        organization["disambiguated-organization"] = {
            "disambiguated-organization-identifier": ror,
            "disambiguation-source": "ROR",
        }
    summary = {"organization": organization}
    if start:
        summary["start-date"] = {"year": {"value": str(start)}}
    if end:
        summary["end-date"] = {"year": {"value": str(end)}}
    return {"activities-summary": {"employments": {"affiliation-group": [
        {"summaries": [{"employment-summary": summary}]},
    ]}}}


class AffiliationBackfillTest(unittest.TestCase):
    def run_stage(self, person, publications, author_payload, orcid_payload=None, *, github_answers=()):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        db = mongomock.MongoClient()["pauk_test"]
        prepared = PreparedStore(db, "sample")
        raw = RawStore(db, "sample")
        prepared.write_models("persons", [person])
        prepared.write_models("publications", publications)
        for members, verdict in github_answers:
            review.record_verdict(db, review.GITHUB, members, verdict)
        with patch("pauk.pipeline.stages.persons.OpenAlexClient") as openalex, \
             patch("pauk.pipeline.stages.persons.OrcidClient") as orcid, \
             patch("pauk.pipeline.stages.persons.CrossrefClient"):
            openalex.return_value.get_author.return_value = author_payload
            orcid.return_value.get_record.return_value = orcid_payload or {}
            PersonsStage(prepared, raw, Settings(data_dir=root)).run()
        return next(prepared.read_models("persons", Person))

    def test_affiliation_of_the_works_own_year_fills_the_gap(self):
        person = Person(id="A1", openalex_id="A1", is_itmo=False, name_raw="Anonymous Depositor",
                        authored=[Authorship(publication_id="W1", position=1),
                                  Authorship(publication_id="W2", position=1)])
        result = self.run_stage(
            person,
            [Publication(id="W1", title="Old work", year=2019),
             Publication(id="W2", title="Recent deposit", year=2026)],
            openalex_author(affiliations=[
                ({"display_name": "Former University", "ror": "https://ror.org/00000000a"}, [2019]),
                (ITMO_INSTITUTION, [2026]),
            ]),
        )
        by_publication = {a.publication_id: a for a in result.authored}
        self.assertEqual(by_publication["W1"].affiliation, "Former University")
        self.assertEqual(by_publication["W2"].affiliation, "ITMO University")
        # The value did not come from the work, and that stays visible.
        self.assertEqual(by_publication["W2"].affiliation_source, "openalex")

    def test_an_affiliation_the_work_states_is_left_alone(self):
        person = Person(id="A1", openalex_id="A1", is_itmo=False,
                        authored=[Authorship(publication_id="W1", position=1,
                                             affiliation="As printed on the paper")])
        result = self.run_stage(
            person, [Publication(id="W1", title="Work", year=2026)],
            openalex_author(affiliations=[(ITMO_INSTITUTION, [2026])]),
        )
        (authorship,) = result.authored
        self.assertEqual(authorship.affiliation, "As printed on the paper")
        self.assertIsNone(authorship.affiliation_source)

    def test_profile_only_itmo_affiliation_backfills_without_confirming_membership(self):
        person = Person(id="A1", openalex_id="A1", is_itmo=False,
                        authored=[Authorship(publication_id="W1", position=1)])
        result = self.run_stage(
            person, [Publication(id="W1", title="Deposit without affiliations", year=2026)],
            openalex_author(affiliations=[(ITMO_INSTITUTION, [2026])]),
        )
        self.assertFalse(result.is_itmo)
        self.assertEqual(result.membership_status, "unknown")
        self.assertEqual(result.authored[0].affiliation, "ITMO University")
        self.assertEqual(result.authored[0].affiliation_source, "openalex")

    def test_orcid_employment_fills_what_openalex_does_not_know(self):
        person = Person(id="A1", openalex_id="A1", is_itmo=False, orcid="0000-0001",
                        authored=[Authorship(publication_id="W1", position=1)])
        result = self.run_stage(
            person, [Publication(id="W1", title="Work", year=2024)],
            openalex_author(),  # OpenAlex knows no affiliation at all
            orcid_record("University of Nigeria", start=2020),
        )
        (authorship,) = result.authored
        self.assertEqual(authorship.affiliation, "University of Nigeria")
        self.assertEqual(authorship.affiliation_source, "orcid")
        self.assertEqual([a.source for a in result.affiliations], ["orcid"])

    def test_last_known_institution_is_the_fallback_for_an_uncovered_year(self):
        person = Person(id="A1", openalex_id="A1", is_itmo=False,
                        authored=[Authorship(publication_id="W1", position=1)])
        result = self.run_stage(
            person, [Publication(id="W1", title="Work of an unknown year")],
            openalex_author(last_known=[ITMO_INSTITUTION]),
        )
        (authorship,) = result.authored
        self.assertEqual(authorship.affiliation, "ITMO University")

    def test_nothing_to_fill_from_leaves_the_authorship_empty(self):
        person = Person(id="A1", openalex_id="A1", is_itmo=False,
                        authored=[Authorship(publication_id="W1", position=1)])
        result = self.run_stage(
            person, [Publication(id="W1", title="Work", year=2026)], openalex_author())
        (authorship,) = result.authored
        self.assertIsNone(authorship.affiliation)
        self.assertIsNone(authorship.affiliation_source)


class OrcidIdentityTest(AffiliationBackfillTest):
    """What ORCID states about who the author is, beyond where they worked."""

    @staticmethod
    def orcid_person(*, credit=None, others=(), emails=()):
        name = {"given-names": {"value": "Reuben"}, "family-name": {"value": "Dangana"}}
        if credit:
            name["credit-name"] = {"value": credit}
        return {
            "person": {
                "name": name,
                "other-names": {"other-name": [{"content": value} for value in others]},
                "emails": {"email": [{"email": value} for value in emails]},
            },
            "activities-summary": {"employments": {"affiliation-group": []}},
        }

    def run_orcid(self, payload, person=None):
        person = person or Person(id="A1", openalex_id="A1", is_itmo=True, orcid="0000-1")
        return self.run_stage(person, [], openalex_author(orcid="0000-1"), payload)

    def test_every_spelling_the_author_registered_is_kept(self):
        result = self.run_orcid(self.orcid_person(
            credit="R. S. Dangana", others=["Dangana, RS", "Dangana R."]))
        self.assertEqual(result.other_names, ["Dangana R.", "Dangana, RS", "R. S. Dangana"])

    def test_an_author_who_registered_none_gets_none(self):
        self.assertEqual(self.run_orcid(self.orcid_person()).other_names, [])

    def test_every_address_is_kept_not_only_the_first(self):
        # A third of the people who list any address list several, and the
        # matcher recognises an account by whichever one it committed with.
        result = self.run_orcid(self.orcid_person(emails=["Work@itmo.ru", "old@gmail.com"]))
        self.assertEqual(result.emails, ["old@gmail.com", "work@itmo.ru"])
        self.assertEqual(result.email, "work@itmo.ru")

    def test_an_address_the_person_already_had_is_not_replaced(self):
        person = Person(id="A1", openalex_id="A1", is_itmo=True, orcid="0000-1",
                        email="known@itmo.ru")
        result = self.run_orcid(self.orcid_person(emails=["other@gmail.com"]), person)
        self.assertEqual(result.email, "known@itmo.ru")
        self.assertIn("other@gmail.com", result.emails)

    @staticmethod
    def orcid_urls(*urls):
        return {
            "person": {"researcher-urls": {"researcher-url": [
                {"url": {"value": url}} for url in urls]}},
            "activities-summary": {"employments": {"affiliation-group": []}},
        }

    def test_a_github_link_the_author_stated_needs_no_matching(self):
        result = self.run_orcid(self.orcid_urls("https://github.com/adeptvin1/"))
        # The login, not the URL: that is what the matcher and the graph
        # compare accounts on.
        self.assertEqual(result.github, "adeptvin1")

    def test_orcid_keeps_all_valid_accounts_without_case_duplicates(self):
        result = self.run_orcid(self.orcid_urls(
            "https://github.com/org/project",
            "https://github.com/Main",
            "https://github.com/main",
            "https://github.com/secondary?tab=repositories",
        ))
        self.assertEqual(result.github, "Main")
        self.assertEqual(result.github_accounts, ["Main", "secondary"])

    def test_legacy_match_only_survives_if_confirmed_by_orcid(self):
        for login, expected in (("other", ["other"]), ("Coder42", ["coder42"])):
            with self.subTest(login=login):
                person = Person.model_validate({
                    "id": "A1", "openalex_id": "A1", "is_itmo": True, "orcid": "0000-1",
                    "github": "coder42",
                    "github_match": {"github": "coder42", "matches": [{"login": "coder42"}]},
                })
                result = self.run_orcid(self.orcid_urls(f"https://github.com/{login}"), person)
                retract_matches(result)
                self.assertEqual(result.github_accounts, expected)

                apply_matches(result, [])
                retract_matches(result)
                self.assertEqual(result.github_accounts, expected)
                self.assertEqual(result.github, expected[0])

    def test_orcid_can_confirm_a_legacy_match_after_the_primary_login_changes(self):
        person = Person.model_validate({
            "id": "A1", "openalex_id": "A1", "is_itmo": True, "orcid": "0000-1",
            "github": "primary",
            "github_match": {"github": "coder42", "matches": [{"login": "coder42"}]},
        })
        result = self.run_orcid(self.orcid_urls("https://github.com/Coder42"), person)
        retract_matches(result)

        self.assertEqual(result.github, "primary")
        self.assertEqual(result.github_accounts, ["primary", "Coder42"])

    def test_later_orcid_confirmation_survives_removing_the_match(self):
        person = Person(id="A1", openalex_id="A1", is_itmo=True, orcid="0000-1")
        apply_matches(person, [GitHubMatchResult(login="coder42", email="account@lab.test")])
        payload = self.orcid_urls("https://github.com/Coder42")
        payload["person"]["emails"] = {"email": [{"email": "account@lab.test"}]}

        result = self.run_orcid(payload, person)
        retract_matches(result)

        self.assertEqual(result.github, "coder42")
        self.assertEqual(result.github_accounts, ["coder42"])
        self.assertEqual(result.email, "account@lab.test")

    def test_orcid_refresh_does_not_restore_an_explicitly_refused_account(self):
        person = Person(id="A1", openalex_id="A1", is_itmo=True, orcid="0000-1", merged_ids=["A2"],
                        github="main", github_accounts=["main"])
        payload = self.orcid_urls("https://github.com/main", "https://github.com/secondary")
        result = self.run_stage(person, [], openalex_author(orcid="0000-1"), payload,
                                github_answers=[(["A2", "Secondary"], review.DIFFERENT)])
        self.assertEqual(result.github_accounts, ["main"])

    def test_a_link_pasted_from_the_address_bar_still_names_the_account(self):
        # Authors paste what the browser showed them, tab and all.
        result = self.run_orcid(self.orcid_urls("https://github.com/coralr-1?tab=repositories"))
        self.assertEqual(result.github, "coralr-1")

    def test_a_link_to_a_repository_names_no_account(self):
        result = self.run_orcid(self.orcid_urls("https://github.com/some-org/some-repo"))
        self.assertIsNone(result.github)

    def test_scholar_and_linkedin_are_taken_from_the_same_list(self):
        result = self.run_orcid(self.orcid_urls(
            "https://scholar.google.com/citations?user=X",
            "https://www.linkedin.com/in/someone"))
        self.assertEqual(result.google_scholar, "https://scholar.google.com/citations?user=X")
        self.assertEqual(result.linkedin, "https://www.linkedin.com/in/someone")

    def test_a_personal_page_becomes_the_homepage(self):
        result = self.run_orcid(self.orcid_urls("https://physics.itmo.ru/ru/staff/123"))
        self.assertEqual(result.homepage, "https://physics.itmo.ru/ru/staff/123")

    def test_a_directory_is_not_a_homepage(self):
        # ResearchGate and Scopus are indexes of everyone, not this person's
        # page, and carry no address worth collecting.
        result = self.run_orcid(self.orcid_urls(
            "https://www.researchgate.net/profile/Someone",
            "https://www.scopus.com/authid/detail.uri?authorId=7"))
        self.assertIsNone(result.homepage)

    def test_an_account_found_earlier_is_not_overwritten(self):
        person = Person(id="A1", openalex_id="A1", is_itmo=True, orcid="0000-1",
                        github="matched-by-hand")
        result = self.run_orcid(self.orcid_urls("https://github.com/other"), person)
        self.assertEqual(result.github, "matched-by-hand")


if __name__ == "__main__":
    unittest.main()
