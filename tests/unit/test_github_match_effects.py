import unittest

from pauk.graph.extract import extract_node, person_spec
from pauk.models import Authorship, Contribution, GitHubMatchResult, Person
from pauk.models.person import MembershipOwnerSources
from pauk.pipeline.github_matches import apply_matches, retract_matches, withdraw_matches
from pauk.pipeline.normalize import _merge_person


class GitHubMatchEffectsTest(unittest.TestCase):
    def setUp(self):
        self.person = Person(id="A1", is_itmo=True)
        self.contribution = Contribution(repository_id="R1", role="owner")
        self.match = GitHubMatchResult(login="coder42", email="account@lab.test",
                                       contributed_to=[self.contribution])

    def test_email_follows_primary_account_and_then_ranked_matches(self):
        first = GitHubMatchResult(login="alpha", email="alpha@lab.test")
        second = GitHubMatchResult(login="bravo", email="bravo@lab.test", repository_count=10)
        primary = GitHubMatchResult(login="zulu", email="zulu@lab.test", profile_name_matches=True)
        for existing, primary_email, expected in (
            (None, primary.email, primary.email),
            (None, None, second.email),
            ("BRAVO", primary.email, second.email),
            ("unknown", primary.email, primary.email),
        ):
            with self.subTest(existing=existing, primary_email=primary_email):
                person = Person(id="A1", is_itmo=True, github=existing)
                matches = [first, second, primary.model_copy(update={"email": primary_email})]
                apply_matches(person, matches)

                self.assertEqual(person.github, existing or primary.login)
                self.assertEqual(person.email, expected)
                self.assertEqual(person.github_match.email, expected)
                retract_matches(person)
                self.assertIsNone(person.email)

    def test_matching_preserves_independent_email(self):
        self.person.email = "source@lab.test"
        apply_matches(self.person, [self.match])

        self.assertEqual(self.person.email, "source@lab.test")
        self.assertIsNone(self.person.github_match.email)

    def test_later_independent_changes_survive_retraction(self):
        apply_matches(self.person, [self.match])
        self.person.github = "other-login"
        self.person.email = "new@lab.test"
        independent = Contribution(repository_id="R2", role="contributor")
        self.person.contributed_to.append(independent)

        retract_matches(self.person)

        self.assertEqual(self.person.github, "other-login")
        self.assertEqual(self.person.email, "new@lab.test")
        self.assertEqual(self.person.contributed_to, [independent])

    def test_an_independently_confirmed_address_survives_retraction(self):
        apply_matches(self.person, [self.match])
        self.person.emails = ["ACCOUNT@LAB.TEST"]

        retract_matches(self.person)

        self.assertEqual(self.person.email, "account@lab.test")
        self.assertEqual(self.person.github_match.cleared_fields, ["github"])

    def test_withdrawals_survive_storage_and_repeated_empty_results(self):
        apply_matches(self.person, [self.match])
        retract_matches(self.person)
        apply_matches(self.person, [])
        self.person = Person.model_validate(self.person.model_dump(mode="json"))

        retract_matches(self.person)
        apply_matches(self.person, [])

        self.assertEqual(self.person.github_match.cleared_fields, ["email", "github"])

    def test_reapplying_the_match_cancels_its_pending_withdrawals(self):
        apply_matches(self.person, [self.match])
        retract_matches(self.person)

        apply_matches(self.person, [self.match])

        self.assertEqual(self.person.github_match.cleared_fields, [])
        self.assertEqual(self.person.github, "coder42")
        self.assertEqual(self.person.email, "account@lab.test")

    def test_merging_keeps_withdrawals_from_either_source(self):
        for removed_first in (False, True):
            with self.subTest(removed_first=removed_first):
                removed = Person(id="A1", is_itmo=True)
                apply_matches(removed, [self.match])
                retract_matches(removed)
                independent = Person(id="A2", is_itmo=True, email="source@lab.test")
                base, extra = (removed, independent) if removed_first else (independent, removed)

                _merge_person(base, extra)

                self.assertEqual(base.github_match.cleared_fields, ["github"])
                self.assertEqual(base.email, "source@lab.test")

    def test_owner_wins_for_both_login_orders_and_withdrawal_restores_contributor(self):
        for owner, contributor in (("aaa", "zzz"), ("zzz", "aaa")):
            with self.subTest(owner=owner):
                person = Person(id="A1", is_itmo=True)
                secondary = Contribution(repository_id="R1", role="contributor")
                apply_matches(person, [
                    GitHubMatchResult(login=owner, contributed_to=[self.contribution]),
                    GitHubMatchResult(login=contributor, contributed_to=[secondary]),
                ])
                self.assertEqual(person.contributed_to, [self.contribution])
                withdraw_matches(person, {owner})
                self.assertEqual(person.contributed_to, [secondary])

    def test_a_shared_contribution_stays_while_another_account_supports_it(self):
        second = GitHubMatchResult(login="second", contributed_to=[self.contribution])
        apply_matches(self.person, [self.match, second])
        retract_matches(self.person)

        apply_matches(self.person, [second])

        self.assertEqual(self.person.contributed_to, [self.contribution])
        self.assertEqual(self.person.github, "second")
        self.assertIsNone(self.person.email)

    def test_withdrawing_one_account_keeps_another_accounts_shared_contribution(self):
        second = GitHubMatchResult(login="second", contributed_to=[self.contribution])
        apply_matches(self.person, [self.match, second])

        withdraw_matches(self.person, {"coder42"})

        self.assertEqual(self.person.github, "second")
        self.assertEqual(self.person.contributed_to, [self.contribution])
        self.assertEqual(self.person.github_match.cleared_contributions, [])
        self.assertEqual(self.person.github_match.withdrawn_logins, ["coder42"])

    def test_withdrawn_edges_survive_repeats_and_are_cancelled_by_a_new_source(self):
        apply_matches(self.person, [self.match])
        withdraw_matches(self.person, {"coder42"})
        retract_matches(self.person)
        apply_matches(self.person, [])
        self.assertEqual(self.person.github_match.cleared_contributions, [self.contribution])
        self.person.contributed_to.append(self.contribution.model_copy(deep=True))

        apply_matches(self.person, [])

        self.assertEqual(self.person.github_match.cleared_contributions, [])
        self.assertEqual(self.person.contributed_to, [self.contribution])

    def test_an_independent_source_on_either_merged_row_survives_retraction(self):
        for independent_first in (False, True):
            with self.subTest(independent_first=independent_first):
                derived = Person(id="A1", is_itmo=True)
                apply_matches(derived, [self.match])
                independent = Person(id="A2", is_itmo=True, github="coder42",
                                     email="account@lab.test", contributed_to=[self.contribution])
                base, extra = (independent, derived) if independent_first else (derived, independent)
                before_extra = extra.model_dump()

                _merge_person(base, extra)
                retract_matches(base)

                self.assertEqual(base.github, "coder42")
                self.assertEqual(base.email, "account@lab.test")
                self.assertEqual(base.contributed_to, [self.contribution])
                self.assertEqual(extra.model_dump(), before_extra)

    def test_a_merge_does_not_promote_a_copied_address_into_source_evidence(self):
        apply_matches(self.person, [self.match])

        _merge_person(self.person, Person(id="A2", is_itmo=True))

        self.assertEqual(self.person.emails, [])
        retract_matches(self.person)
        self.assertIsNone(self.person.email)

    def test_merge_reassesses_membership_without_losing_github_source_provenance(self):
        people = [Person(
            id=f"A{i}", is_itmo=True,
            authored=[Authorship(publication_id=f"W{i}", institution_rors=[],
                                 institution_source_person_id=f"A{i}", institution_source_id=f"W{i}")],
            membership_owner_sources=[MembershipOwnerSources(
                source_person_id=f"A{i}", work_ids=[f"W{i}"], orcid_ids=[])],
        ) for i in (1, 2)]
        independent = Contribution(repository_id="R2", role="contributor")
        people[1].email = "source@lab.test"
        people[1].contributed_to = [independent]
        before_extra = people[1].model_dump()
        apply_matches(people[0], [self.match])

        merged = _merge_person(*people)
        retract_matches(merged)

        self.assertEqual(merged.membership_status, "unsupported")
        self.assertFalse(merged.is_itmo)
        self.assertEqual({row.source_person_id for row in merged.membership_owner_sources}, {"A1", "A2"})
        self.assertIsNone(merged.github)
        self.assertEqual(merged.email, "source@lab.test")
        self.assertEqual(merged.contributed_to, [independent])
        self.assertEqual(people[1].model_dump(), before_extra)

    def test_match_provenance_is_not_published_as_graph_properties(self):
        apply_matches(self.person, [self.match])

        row = self.person.model_dump(mode="json", by_alias=True)
        _, (_, properties) = extract_node(row, person_spec(row))

        self.assertNotIn("github_match", properties)
        self.assertEqual(properties["github"], "coder42")
