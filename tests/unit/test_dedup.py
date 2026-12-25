import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import mongomock

from pauk.graph import dedup as graph_dedup
from pauk.graph.dedup import (
    dedup_graph_persons,
    dedup_graph_publications,
    dedup_graph_repositories,
)
from pauk.graph.jsonl_loader import load_prepared_rows
from pauk.graph.load import ENTITY_FILES, load_jsonl_group
from pauk.graph.person_resolution import ModelVerdict
from pauk.models import (
    Affiliation,
    ClassificationStatus,
    CodeLink,
    GitHubMatchResult,
    LinkOccurrence,
    Person,
    Publication,
    PublicationVersion,
    RepoLink,
    Repository,
)
from pauk.models.processing import ProcessingState, ProcessingStatus
from pauk.models.relations import Contribution
from pauk.models.repository import relevance_title_key
from pauk.pipeline.github_matches import apply_matches, retract_matches
from pauk.pipeline.stages.author_names import RussianNamesCatalog
from pauk.pipeline.stages.dedup import CANDIDATES_FILENAME, DedupStage, _paired_persons
from pauk.pipeline.stages.link_relevance import LinkRelevanceStage
from pauk.settings import Settings
from pauk.storage import PreparedStore, RawStore, review
from tests.support.recording_graph import RecordingNeo4jClient

CATALOG_HEADER = "name_ru,surname,name,patronymic,degree\n"


def person(pid, name, works, *, itmo=True, orcid=None, variants=(), merged=(),
           email=None, github=None, departments=()):
    return Person(
        id=pid, openalex_id=pid, is_itmo=itmo, name_raw=name, orcid=orcid,
        name_variants=list(variants), merged_ids=list(merged),
        email=email, github=github, department_ids=list(departments),
        authored=[{"publication_id": w, "position": 1} for w in works],
    )


def publication(pid, title, *, doi=None, journal=None, type=None, day="2026-01-01"):
    return Publication(id=pid, title=title, doi=doi, journal=journal, type=type, publication_date=day)


def repository(rid, name, url, *, github_id=None, cited=(), publications=(), day=None):
    return Repository(
        id=rid, name=name, url=url, github_id=github_id,
        cited_urls=list(cited) or [url], publication_ids=list(publications),
        access_date=day,
        processing={"repositories": {"status": "completed", "attempts": 1}},
    )


def load_group(client: RecordingNeo4jClient, prepared: PreparedStore) -> None:
    """Publish one group's prepared rows into a (fake) Neo4j client, the
    same way `pauk publish graph` does - via Mongo, not a directory."""
    load_prepared_rows(client, {
        filename: list(prepared.read_rows(entity))
        for entity, filename in ENTITY_FILES.items()
    })


class DedupStageTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        # The dedup audit journal is a real file, not Mongo.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Settings(data_dir=Path(tmp.name), person_resolution_enabled=False)

    def run_stage(self, people, publications=(), catalog_rows=None):
        if catalog_rows is not None:
            self.config.static_dir.mkdir(parents=True, exist_ok=True)
            (self.config.static_dir / "russian_names.csv").write_text(
                CATALOG_HEADER + "".join(f"{row}\n" for row in catalog_rows), encoding="utf-8")
        self.prepared = PreparedStore(self.db, "sample")
        self.raw = RawStore(self.db, "sample")
        self.prepared.write_models("persons", people)
        self.prepared.write_models("publications", publications)
        result = DedupStage(self.prepared, self.raw, self.config).run()
        return result, {p.id: p for p in self.prepared.read_models("persons", Person)}

    def journal(self, status=None):
        path = self.config.audit_dir / self.prepared.group / CANDIDATES_FILENAME
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        return [row for row in rows if status is None or row["status"] == status]

    def test_same_orcid_merges_even_without_name_or_itmo_evidence(self):
        result, people = self.run_stage([
            person("A1", "Maria Petrova", ["W1", "W2"], itmo=False, orcid="0000-0002-1825-0097"),
            person("A2", "Maria Sidorova", ["W3"], itmo=False, orcid="0000-0002-1825-0097"),
        ])
        self.assertEqual(result["dedup_merged"], 1)
        self.assertEqual(set(people), {"A1"})
        merged = people["A1"]
        self.assertEqual(merged.merged_ids, ["A2"])
        self.assertEqual({a.publication_id for a in merged.authored}, {"W1", "W2", "W3"})
        self.assertIn("Maria Sidorova", merged.name_variants)
        self.assertEqual(merged.processing["dedup"].result_count, 1)

    def test_name_variant_with_shared_coauthor_merges(self):
        result, people = self.run_stage([
            person("A1", "Nikolay O. Nikitin", ["W1", "W2"],
                   variants=["Nikolay Nikitin", "N.O. Nikitin"], orcid="0000-0001-5109-3700"),
            person("A2", "Nikolay Nikitin", ["W3"]),
            person("A3", "Ilia Revin", ["W1", "W3"]),
        ])
        self.assertEqual(result["dedup_merged"], 1)
        self.assertEqual(set(people), {"A1", "A3"})
        self.assertEqual(people["A1"].merged_ids, ["A2"])
        self.assertEqual(self.journal("held"), [])
        (applied,) = self.journal("merged")
        self.assertEqual((applied["person_a"], applied["merged_into"], applied["rules"]),
                         ("A2", "A1", ["name_variant"]))

    def test_variant_match_without_shared_coauthor_is_only_a_candidate(self):
        result, people = self.run_stage([
            person("A1", "Nikolay O. Nikitin", ["W1"], variants=["Nikolay Nikitin"]),
            person("A2", "Nikolay Nikitin", ["W3"]),
        ])
        self.assertEqual(result["dedup_merged"], 0)
        self.assertEqual(result["dedup_candidates"], 1)
        self.assertEqual(set(people), {"A1", "A2"})
        (candidate,) = self.journal("held")
        self.assertEqual({candidate["person_a"], candidate["person_b"]}, {"A1", "A2"})
        self.assertEqual(candidate["held_because"], ["no shared coauthors"])

    def test_same_display_name_alone_is_not_enough_to_merge(self):
        # Transliteration collapses distinct Russian names onto one Latin
        # string, so an identical name with nothing behind it is held.
        result, people = self.run_stage([
            person("A1", "Ivan Petrov", ["W1", "W2"]),
            person("A2", "Ivan Petrov", ["W3"]),
        ])
        self.assertEqual((result["dedup_merged"], len(people)), (0, 2))
        (held,) = self.journal("held")
        self.assertEqual(held["held_because"], ["identical name with nothing corroborating it"])

    def test_same_display_name_merges_once_a_shared_field_corroborates_it(self):
        publications = [publication("W1", "One"), publication("W3", "Three")]
        publications[0].fields = ["Computer Science"]
        publications[1].fields = ["Computer Science", "Engineering"]
        result, people = self.run_stage(
            [person("A1", "Ivan Petrov", ["W1", "W2"]), person("A2", "Ivan Petrov", ["W3"])],
            publications=publications,
        )
        self.assertEqual(result["dedup_merged"], 1)
        self.assertEqual(people["A1"].merged_ids, ["A2"])
        (applied,) = self.journal("merged")
        self.assertEqual((applied["person_a"], applied["merged_into"], applied["rules"]),
                         ("A2", "A1", ["same_name"]))

    def test_a_contradicting_initial_outweighs_a_name_variant(self):
        # The variant "A. S. Ivanov" pairs the two, but the display names
        # state V against S: the record listing that variant is not one man.
        result, people = self.run_stage([
            person("A1", "A. S. Ivanov", ["W1"]),
            person("A2", "А. В. Иванов", ["W2"], variants=["A. S. Ivanov", "A. V. Ivanov"]),
            person("A3", "Maria Sidorova", ["W1", "W2"]),
        ])
        self.assertEqual((result["dedup_merged"], len(people)), (0, 3))

    def test_an_initial_agrees_with_the_name_it_stands_for(self):
        result, people = self.run_stage([
            person("A1", "Andrei Ivanov", ["W1"]),
            person("A2", "A. Ivanov", ["W2"], variants=["Andrei Ivanov"]),
            person("A3", "Maria Sidorova", ["W1", "W2"]),
        ])
        self.assertEqual(result["dedup_merged"], 1)
        self.assertEqual(people["A1"].merged_ids, ["A2"])

    def test_coauthors_of_one_shared_work_corroborate_nothing(self):
        # Both records sit on W1, so its whole author list is shared by
        # construction and says nothing about the two being one person.
        result, people = self.run_stage([
            person("A1", "Yong Li", ["W1"]),
            person("A2", "Yong Li", ["W1"]),
            person("A3", "Maria Sidorova", ["W1"]),
        ])
        self.assertEqual((result["dedup_merged"], len(people)), (0, 3))

    def test_an_orcid_from_the_backfill_still_keeps_two_people_apart(self):
        result, people = self.run_stage([
            person("A1", "Ivan Petrov", ["W1"], orcid="0000-0002-1111-1111"),
            person("A2", "Ivan Petrov", ["W2"], orcid="0000-0003-2222-2222"),
            person("A3", "Maria Sidorova", ["W1", "W2"]),
        ])
        self.assertEqual((result["dedup_merged"], len(people)), (0, 3))

    def test_a_record_pooling_hundreds_of_institutions_merges_with_nothing(self):
        pooled = person("A2", "Ivan Petrov", ["W2"])
        pooled.affiliations = [
            Affiliation(name=f"Institution {number}", source="openalex")
            for number in range(40)
        ]
        result, people = self.run_stage([
            person("A1", "Ivan Petrov", ["W1"]),
            pooled,
            person("A3", "Maria Sidorova", ["W1", "W2"]),
        ])
        self.assertEqual((result["dedup_merged"], len(people)), (0, 3))

    def test_one_cyrillic_letter_does_not_split_a_name(self):
        # The second name starts with Cyrillic A; both spellings identify one name.
        # to a reader, and casefold() alone keeps them apart.
        result, people = self.run_stage(
            [person("A1", "Alexander Shtil", ["W1"], departments=["d1"]),
             person("A2", "Аlexander Shtil", ["W2"], departments=["d1"])],
        )
        self.assertEqual(result["dedup_merged"], 1)
        self.assertEqual(people["A1"].merged_ids, ["A2"])

    def test_same_display_name_merges_on_a_shared_department(self):
        result, people = self.run_stage([
            person("A1", "Ivan Petrov", ["W1"], departments=["dept_x"]),
            person("A2", "Ivan Petrov", ["W2"], departments=["dept_x"]),
        ])
        self.assertEqual(result["dedup_merged"], 1)

    def test_a_name_given_as_initials_never_merges_on_the_name_alone(self):
        # "I. V. Smirnov" stands for a range of first names; a shared field
        # is not enough to tell one Smirnov from another.
        publications = [publication("W1", "One"), publication("W2", "Two")]
        for row in publications:
            row.fields = ["Chemistry"]
        result, people = self.run_stage(
            [person("A1", "I. V. Smirnov", ["W1"]), person("A2", "I. V. Smirnov", ["W2"])],
            publications=publications,
        )
        self.assertEqual((result["dedup_merged"], len(people)), (0, 2))
        (held,) = self.journal("held")
        self.assertEqual(held["held_because"], ["name is given as initials"])

    def test_one_staff_record_folds_spellings_no_other_rule_can_bridge(self):
        # The four OpenAlex records of one ITMO employee: no two display
        # names are equal, no work and no department is shared, and only one
        # record carries an ORCID. Only the staff catalog can see through it.
        result, people = self.run_stage(
            [person("A1", "Alexey Valentinovich Dukhanov", ["W1"]),
             person("A2", "Aleksei Dukhanov", ["W2"]),
             person("A3", "Alexey Dukhanov", ["W3"]),
             person("A4", "A. V. Dukhanov", ["W4", "W5"], orcid="0000-0002-1011-9932",
                    variants=["A. V. Dukhanov", "Alexey Dukhanov"])],
            catalog_rows=["Духанов Алексей Валентинович,Духанов,Алексей,Валентинович,д.т.н."],
        )
        self.assertEqual((result["dedup_merged"], list(people)), (3, ["A4"]))
        self.assertEqual(sorted(people["A4"].merged_ids), ["A1", "A2", "A3"])
        self.assertEqual({row["rules"][0] for row in self.journal("merged")}, {"staff_catalog"})

    def test_a_staff_record_is_not_claimed_by_initials_alone(self):
        # "A. V. Dukhanov" fits every Dukhanov whose given name starts with
        # an A, including the ones no catalog lists. It still gets named
        # from the record - it just cannot be folded onto it.
        result, people = self.run_stage(
            [person("A1", "Alexey Dukhanov", ["W1"]),
             person("A2", "A. V. Dukhanov", ["W2"])],
            catalog_rows=["Духанов Алексей Валентинович,Духанов,Алексей,Валентинович,д.т.н."],
        )
        self.assertEqual((result["dedup_merged"], len(people)), (0, 2))

    def test_two_staff_records_are_two_people_whatever_the_variants_say(self):
        # OpenAlex lists a namesake's name among this author's variants,
        # and they share a coauthor: without the catalog that merges.
        people_in = [
            person("A1", "Ivan Petrov", ["W1"]),
            person("A2", "Igor Petrov", ["W2"], variants=["Igor Petrov", "Ivan Petrov"]),
            person("A3", "Maria Sidorova", ["W1", "W2"]),
        ]
        result, _people = self.run_stage(people_in)
        self.assertEqual(result["dedup_merged"], 1)

        result, people = self.run_stage(people_in, catalog_rows=[
            "Петров Иван Сергеевич,Петров,Иван,Сергеевич,к.т.н.",
            "Петров Игорь Сергеевич,Петров,Игорь,Сергеевич,",
        ])
        self.assertEqual((result["dedup_merged"], len(people)), (0, 3))

    def test_same_name_with_different_orcids_stays_separate(self):
        result, people = self.run_stage([
            person("A1", "Ivan Petrov", ["W1"], orcid="0000-0002-1825-0097"),
            person("A2", "Ivan Petrov", ["W2"], orcid="0000-0001-5109-3700"),
        ])
        self.assertEqual((result["dedup_merged"], result["dedup_candidates"]), (0, 0))
        self.assertEqual(len(people), 2)

    def test_same_name_with_different_emails_still_needs_corroboration(self):
        result, people = self.run_stage([
            person("A1", "Ivan Petrov", ["W1"], email="one@itmo.ru"),
            person("A2", "Ivan Petrov", ["W2"], email="two@itmo.ru"),
        ])
        self.assertEqual((result["dedup_merged"], result["dedup_candidates"]), (0, 1))
        self.assertEqual(len(people), 2)

    def test_disjoint_emails_and_shared_department_need_review(self):
        result, people = self.run_stage([
            person("A1", "Ivan Petrov", ["W1"], email="one@itmo.ru", departments=("D",)),
            person("A2", "Ivan Petrov", ["W2"], email="two@itmo.ru", departments=("D",)),
        ])
        self.assertEqual((result["dedup_merged"], result["dedup_candidates"]), (0, 1))
        self.assertEqual(len(people), 2)
        (question,) = self.journal("held")
        self.assertIn("distinct contact emails with only department or field corroboration", question["held_because"])

    def test_shared_secondary_email_removes_weak_email_disagreement(self):
        first = person("A1", "Ivan Petrov", ["W1"], email="one@itmo.ru", departments=("D",))
        second = person("A2", "Ivan Petrov", ["W2"], email="two@itmo.ru", departments=("D",))
        first.emails = ["one@itmo.ru", "shared@gmail.com"]
        second.emails = ["two@itmo.ru", "SHARED@gmail.com"]
        result, people = self.run_stage([first, second])
        self.assertEqual(result["dedup_merged"], 1)
        self.assertEqual(len(people), 1)

    def test_email_free_bridge_cannot_merge_disjoint_contact_records(self):
        result, people = self.run_stage([
            person("A1", "Ivan Petrov", ["W1"], email="one@itmo.ru", departments=("D",)),
            person("A2", "Ivan Petrov", ["W2"], email="two@itmo.ru", departments=("D",)),
            person("A3", "Ivan Petrov", ["W3"], departments=("D",)),
        ])

        self.assertEqual(result["dedup_merged"], 0)
        self.assertEqual(len(people), 3)
        self.assertTrue(any("component has disjoint contact emails" in row.get("reason", "")
                            for row in self.journal("held")))

    def test_same_name_with_external_half_is_only_a_candidate(self):
        result, _ = self.run_stage([
            person("A1", "Ivan Petrov", ["W1"]),
            person("A2", "Ivan Petrov", ["W2"], itmo=False),
        ])
        self.assertEqual((result["dedup_merged"], result["dedup_candidates"]), (0, 1))
        (candidate,) = self.journal("held")
        self.assertEqual(candidate["held_because"], ["only one person is ITMO-affiliated"])

    def test_single_token_name_is_only_a_candidate(self):
        result, _ = self.run_stage([
            person("A1", "Ivanov", ["W1"]),
            person("A2", "Ivanov", ["W2"]),
        ])
        self.assertEqual((result["dedup_merged"], result["dedup_candidates"]), (0, 1))
        (candidate,) = self.journal("held")
        self.assertEqual(candidate["held_because"], ["single-token display name"])

    def test_conflicting_orcids_block_merge_and_candidates(self):
        result, people = self.run_stage([
            person("A1", "Nikolay O. Nikitin", ["W1"], variants=["Nikolay Nikitin"], orcid="0000-0001-5109-3700"),
            person("A2", "Nikolay Nikitin", ["W3"], orcid="0000-0002-1694-233X"),
            person("A3", "Ilia Revin", ["W1", "W3"]),
        ])
        self.assertEqual((result["dedup_merged"], result["dedup_candidates"]), (0, 0))
        self.assertEqual(set(people), {"A1", "A2", "A3"})

    def test_external_pair_is_not_merged_and_not_reported(self):
        result, people = self.run_stage([
            person("A1", "Wei Wang", ["W1"], itmo=False, variants=["W. Wang"]),
            person("A2", "W. Wang", ["W2"], itmo=False),
            person("A3", "Shared Coauthor", ["W1", "W2"], itmo=False),
        ])
        self.assertEqual((result["dedup_merged"], result["dedup_candidates"]), (0, 0))
        self.assertEqual(len(people), 3)

    def test_transitive_orcid_group_folds_into_most_published(self):
        result, people = self.run_stage([
            person("A1", "Name One", ["W1"], orcid="0000-0002-9079-593X"),
            person("A2", "Name Two", ["W2", "W3"], orcid="0000-0002-9079-593X"),
            person("A3", "Name Three", ["W4"], orcid="0000-0002-9079-593X"),
        ])
        self.assertEqual(result["dedup_merged"], 2)
        self.assertEqual(set(people), {"A2"})
        self.assertEqual(sorted(people["A2"].merged_ids), ["A1", "A3"])
        self.assertEqual({a.publication_id for a in people["A2"].authored},
                         {"W1", "W2", "W3", "W4"})

    def test_source_owned_orcid_generates_a_candidate_across_different_surnames(self):
        for resolver_enabled in (False, True):
            with self.subTest(resolver_enabled=resolver_enabled):
                db = mongomock.MongoClient().pauk
                store, raw = PreparedStore(db, "sample"), RawStore(db, "sample")
                persons = []
                for identifier, external, name in (("per_1", "A1", "Anna Brown"), ("per_2", "A2", "Anna Miles")):
                    persons.append(Person(id=identifier, name_raw=name, is_itmo=True, email=f"{external}@example.org",
                                          identifiers=[{"scheme": "openalex", "value": external}]))
                    raw.append("openalex_authors", {"id": external, "orcid": "0000-0002-1825-0097"},
                               {"author_id": external})
                store.write_models("persons", persons)
                config = replace(self.config, person_resolution_enabled=resolver_enabled)
                merged, _, _ = DedupStage(store, raw, config)._dedup_persons()
                self.assertEqual(merged, 1)

    def test_raw_openalex_orcid_overrides_poisoned_prepared_orcid(self):
        # The crossref backfill can stamp a namesake's ORCID onto the wrong
        # person; the raw OpenAlex author record is the trusted source.
        result, people = self.run_stage([
            person("A1", "Li Li", ["W1"], itmo=False, orcid="0000-0002-1825-0097"),
            person("A2", "Li Li", ["W2"], itmo=False, orcid="0000-0002-1825-0097"),
        ])
        # Without raw records prepared orcids are trusted - they merge...
        self.assertEqual(result["dedup_merged"], 1)
        # ...but with raw author records showing different ORCIDs they must
        # not. A fresh db: same group name "sample", but isolated from the
        # run above so this scenario starts from a clean slate.
        db2 = mongomock.MongoClient()["pauk_test"]
        prepared = PreparedStore(db2, "sample")
        raw = RawStore(db2, "sample")
        prepared.write_models("persons", [
            person("A1", "Li Li", ["W1"], itmo=False, orcid="0000-0002-1825-0097"),
            person("A2", "Li Li", ["W2"], itmo=False, orcid="0000-0002-1825-0097"),
        ])
        raw.append("openalex_authors",
                   {"id": "https://openalex.org/A1", "orcid": "https://orcid.org/0000-0002-1825-0097"},
                   {"author_id": "A1"})
        raw.append("openalex_authors",
                   {"id": "https://openalex.org/A2", "orcid": "https://orcid.org/0000-0001-5109-3700"},
                   {"author_id": "A2"})
        result = DedupStage(prepared, raw, self.config).run()
        self.assertEqual(result["dedup_merged"], 0)
        self.assertEqual(len(list(prepared.read_models("persons", Person))), 2)

    def test_transitive_bridge_between_different_orcids_blocks_the_group(self):
        # A and B each legitimately pair with the no-ORCID bridge M, but the
        # resulting group would span two distinct ORCIDs - refuse it whole.
        result, people = self.run_stage([
            person("A1", "Anna Ivanova", ["W1", "W2"], orcid="0000-0002-1825-0097",
                   variants=["A. Ivanova"]),
            person("A2", "A. Ivanova", ["W3"], variants=["Anna Ivanova", "Anna B. Ivanova"]),
            person("A3", "Anna B. Ivanova", ["W4"], orcid="0000-0001-5109-3700"),
            person("A4", "Shared Coauthor", ["W1", "W3", "W4"]),
        ])
        self.assertEqual(result["dedup_merged"], 0)
        self.assertEqual(result["dedup_component_conflicts"], 1)
        self.assertEqual(len(people), 4)
        (group_row,) = self.journal("held")
        self.assertEqual(sorted(group_row["persons"]), ["A1", "A2", "A3"])
        self.assertEqual(group_row["held_because"], ["group spans 2 distinct ORCID values"])

    def test_second_run_is_a_no_op(self):
        _, people = self.run_stage([
            person("A1", "Maria Petrova", ["W1", "W2"], orcid="0000-0002-1825-0097"),
            person("A2", "Maria Sidorova", ["W3"], orcid="0000-0002-1825-0097"),
        ])
        again = DedupStage(self.prepared, self.raw, self.config).run()
        self.assertEqual(again["dedup_merged"], 0)
        rows = {p.id: p for p in self.prepared.read_models("persons", Person)}
        self.assertEqual(rows["A1"].merged_ids, ["A2"])


class PublicationDedupTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Settings(data_dir=Path(tmp.name), person_resolution_enabled=False)

    def run_stage(self, publications, people=(), repositories=(), repo_links=()):
        self.prepared = PreparedStore(self.db, "sample")
        self.raw = RawStore(self.db, "sample")
        self.prepared.write_models("publications", publications)
        self.prepared.write_models("persons", people)
        self.prepared.write_models("repositories", repositories)
        self.prepared.write_models("repo_links", repo_links)
        result = DedupStage(self.prepared, self.raw, self.config).run()
        rows = {p.id: p for p in self.prepared.read_models("publications", Publication)}
        return result, rows

    def test_publishing_folded_versions_keeps_both_repositories_at_a_reused_url(self):
        cited, moved = "https://github.com/lab/tool", "https://github.com/lab/moved"
        done = ProcessingState(status=ProcessingStatus.COMPLETED)
        publications = [
            Publication(id=work, title="A study", doi="10.1/x", journal="Journal",
                        processing={"link_relevance": done, "code_links": done})
            for work in ("W1", "W2")
        ]
        repos = [
            Repository(id=key, name=key, url=url, github_id=identity, cited_urls=[cited],
                       publication_ids=[work], automatic_publication_ids=[work],
                       processing={"repositories": done})
            for key, url, identity, work in (("former", moved, 1, "W1"), ("occupant", cited, 2, "W2"))
        ]
        links = [RepoLink(publication_id=work, links=[
            CodeLink(url=cited, repository_github_id=identity, is_relevant=True, classification_status="classified"),
        ]) for work, identity in (("W1", 1), ("W2", 2))]
        self.run_stage(publications, repositories=repos, repo_links=links)
        [row] = self.prepared.read_models("repo_links", RepoLink)
        self.assertCountEqual([link.repository_github_id for link in row.links], [1, 2])

        graph = RecordingNeo4jClient()
        with patch("pauk.graph.load.audited_client", return_value=graph), patch("pauk.graph.load.create_constraints"):
            load_jsonl_group(self.config, self.db, self.prepared.group)
            load_jsonl_group(self.config, self.db, self.prepared.group)
        self.assertEqual(graph.edge_pairs("IMPLEMENTS"), {("former", "W1"), ("occupant", "W1")})
        self.assertEqual(graph.edge_pairs("MENTIONS_LINK"), {("W1", moved), ("W1", cited)})

    def test_same_doi_under_two_work_ids_is_one_publication(self):
        # OpenAlex re-indexing leaves a second record for one DOI, often
        # without any authors at all - the documented one must survive.
        result, publications = self.run_stage(
            [
                publication("W1", "A study", doi="https://doi.org/10.1/x", journal="Journal"),
                publication("W2", "A study", doi="10.1/X", journal="Journal"),
            ],
            people=[person("A1", "Author One", ["W1"])],
        )
        self.assertEqual(result["dedup_publications_merged"], 1)
        self.assertEqual(set(publications), {"W1"})
        self.assertEqual(publications["W1"].merged_ids, ["W2"])
        self.assertEqual({v.openalex_id for v in publications["W1"].versions}, {"W1", "W2"})

    def test_one_title_under_two_dois_stays_two_publications(self):
        # A preprint and its version of record are versions, not duplicates:
        # each keeps its node, and `pauk versions link` relates them.
        result, publications = self.run_stage([
            publication("W1", "Deep nets for spiders", doi="10.2/preprint",
                        journal="SSRN Electronic Journal", day="2025-06-01"),
            publication("W2", "Deep nets for spiders", doi="10.3/vor",
                        journal="Sensors", day="2026-03-13"),
        ])
        self.assertEqual(result["dedup_publications_merged"], 0)
        self.assertEqual(set(publications), {"W1", "W2"})
        self.assertEqual(publications["W2"].versions, [])

    def test_a_record_without_doi_folds_into_the_one_doi_its_title_carries(self):
        result, publications = self.run_stage([
            publication("W1", "Deep nets for spiders", doi="10.3/vor", journal="Sensors"),
            publication("W2", "Deep nets for spiders", journal="Sensors"),
        ])
        self.assertEqual(result["dedup_publications_merged"], 1)
        self.assertEqual(len(publications), 1)

    def test_a_record_without_doi_never_joins_two_dois(self):
        # Union-find through the DOI-less record would otherwise fold the
        # preprint into the article: nothing says which one it belongs to.
        _, publications = self.run_stage([
            publication("W1", "Deep nets for spiders", doi="10.2/preprint"),
            publication("W2", "Deep nets for spiders"),
            publication("W3", "Deep nets for spiders", doi="10.3/vor"),
            publication("W4", "Deep nets for spiders"),
        ])
        self.assertEqual(len(publications), 3)
        self.assertIn("W1", publications)
        self.assertIn("W3", publications)

    def test_versions_keep_each_records_own_authors_and_abstract(self):
        # The ledger must answer "who was on the preprint" even after every
        # authorship is repointed to the surviving record. No DOI on the
        # preprint: with two DOIs the records stay apart (versions link them).
        preprint = publication("W1", "One work", day="2025-06-01")
        preprint.abstract = "Preprint abstract"
        vor = publication("W2", "One work", doi="10.3/vor", day="2026-03-13")
        vor.abstract = "Version-of-record abstract"
        _, publications = self.run_stage(
            [preprint, vor],
            people=[
                person("A1", "Author One", ["W1", "W2"]),
                person("A2", "Author Two", ["W2"]),
            ],
        )
        survivor = publications["W2"]
        by_record = {v.openalex_id: v for v in survivor.versions}
        self.assertEqual([a.person_id for a in by_record["W1"].authors], ["A1"])
        self.assertEqual([(a.person_id, a.name) for a in by_record["W2"].authors],
                         [("A1", "Author One"), ("A2", "Author Two")])
        self.assertEqual(by_record["W1"].abstract, "Preprint abstract")
        self.assertEqual(by_record["W2"].abstract, "Version-of-record abstract")
        # The graph is drawn from the merged state: every author points at
        # the survivor, regardless of which versions they were listed on.
        people = {p.id: p for p in self.prepared.read_models("persons", Person)}
        self.assertEqual([a.publication_id for a in people["A1"].authored], ["W2"])

    def test_identical_titles_differing_only_in_case_and_spacing_merge(self):
        _, publications = self.run_stage([
            publication("W1", "Bandage: continuous build", day="2026-01-12"),
            publication("W2", "  BANDAGE:   Continuous Build ", day="2026-04-10"),
        ])
        self.assertEqual(set(publications), {"W2"})

    def test_untitled_works_are_never_merged(self):
        _, publications = self.run_stage([
            publication("W1", "Untitled"),
            publication("W2", "Untitled"),
        ])
        self.assertEqual(set(publications), {"W1", "W2"})

    def test_a_ledger_entry_without_authors_is_completed_from_raw(self):
        # Records folded before author lists were versioned left entries with
        # the bibliography only, and no later merge revisits them.
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        raw.append("openalex_works", {
            "id": "https://openalex.org/W2", "title": "One work",
            "abstract_inverted_index": {"Older": [0], "abstract": [1]},
            "authorships": [
                {"author": {"id": "https://openalex.org/A1", "display_name": "Author One"}},
                {"author": {"id": "https://openalex.org/A9",
                            "display_name": "Association for Computational Linguistics 2026"}},
            ],
        }, {"work_id": "W2"})
        survivor = publication("W1", "One work", doi="10.1/x")
        survivor.merged_ids = ["W2"]
        survivor.versions = [
            PublicationVersion(openalex_id="W1", doi="10.1/x"),
            PublicationVersion(openalex_id="W2", doi="10.1/y"),
        ]
        prepared.write_models("publications", [survivor])
        prepared.write_models("persons", [person("A1", "Author One", ["W1"])])
        DedupStage(prepared, raw, self.config).run()
        (row,) = prepared.read_models("publications", Publication)
        ledger = {v.openalex_id: v for v in row.versions}
        # Without that record's raw payload, the merged author union cannot
        # establish who appeared on the surviving source record itself.
        self.assertEqual(ledger["W1"].authors, [])
        # The folded record's own author list is rebuilt from its raw payload,
        # without the organization sitting in an author slot.
        self.assertEqual([a.person_id for a in ledger["W2"].authors], ["A1"])
        self.assertEqual(ledger["W2"].abstract, "Older abstract")

    def test_a_fresher_record_becomes_the_face_before_author_count(self):
        _, publications = self.run_stage(
            [
                publication("W1", "One work", day="2026-01-01"),
                publication("W2", "One work", doi="10.1/broken", day="2026-02-01"),
            ],
            people=[
                person("A1", "Author One", ["W1", "W2"]),
                person("A2", "Author Two", ["W1"]),
            ],
        )
        self.assertEqual(set(publications), {"W2"})
        self.assertEqual(publications["W2"].doi, "10.1/broken")
        self.assertEqual({v.doi for v in publications["W2"].versions}, {None, "10.1/broken"})

    def test_article_beats_newer_preprint_before_date_and_author_count(self):
        _, publications = self.run_stage(
            [
                publication("W1", "One work", doi="10.1/x", type="article", day="2026-01-01"),
                publication("W2", "One work", type="preprint", day="2026-12-01"),
            ],
            people=[
                person("A1", "Author One", ["W1", "W2"]),
                person("A2", "Author Two", ["W2"]),
            ],
        )
        self.assertEqual(set(publications), {"W1"})

    def test_references_follow_the_surviving_publication(self):
        _, _ = self.run_stage(
            [
                publication("W1", "One work", doi="10.1/x", day="2026-01-01"),
                publication("W2", "One work", doi="10.1/x", day="2026-02-01"),
            ],
            people=[
                person("A1", "Author One", ["W1", "W2"]),
                person("A2", "Author Two", ["W1"]),
            ],
            repositories=[Repository(id="github_org_repo", name="repo",
                                     url="https://github.com/org/repo",
                                     publication_ids=["W1", "W2"])],
            repo_links=[
                RepoLink(publication_id="W1", links=[{"url": "https://github.com/org/repo"}]),
                RepoLink(publication_id="W2", links=[{"url": "https://github.com/org/other"}]),
            ],
        )
        people = {p.id: p for p in self.prepared.read_models("persons", Person)}
        # W2 is newer, so it survives before the author-count tie-breaker;
        # the same authorship on both records still collapses into one.
        self.assertEqual([a.publication_id for a in people["A1"].authored], ["W2"])
        self.assertEqual([a.publication_id for a in people["A2"].authored], ["W2"])
        (repo_row,) = self.prepared.read_models("repositories", Repository)
        self.assertEqual(repo_row.publication_ids, ["W2"])
        # Both records' link rows fold into one row keyed by the survivor.
        (links,) = self.prepared.read_models("repo_links", RepoLink)
        self.assertEqual(links.publication_id, "W2")
        self.assertEqual({link.url for link in links.links},
                         {"https://github.com/org/repo", "https://github.com/org/other"})

    def test_same_repository_keeps_occurrences_from_every_publication_version(self):
        older = publication("W1", "One work", doi="10.1/x", day="2026-01-01")
        older.has_code = True
        older.code_url = '["https://github.com/Org/Repo/"]'
        newer = publication("W2", "One work", doi="10.1/x", day="2026-02-01")
        newer.has_code = True
        newer.code_url = (
            '["https://github.com/org/repo", "https://github.com/org/other"]'
        )
        for row in (older, newer):
            row.processing["link_relevance"] = ProcessingState(status=ProcessingStatus.COMPLETED)
        title_key = relevance_title_key(older.title)

        _, publications = self.run_stage(
            [older, newer],
            repo_links=[
                RepoLink(publication_id="W1", links=[CodeLink(
                    url="https://github.com/Org/Repo",
                    classification_status=ClassificationStatus.CLASSIFIED,
                    is_relevant=True,
                    occurrences=[LinkOccurrence(context="Preprint context", page_number=2)],
                    llm_confidence=0.7,
                    llm_title_key=title_key,
                )]),
                RepoLink(publication_id="W2", links=[CodeLink(
                    url="https://github.com/org/repo",
                    classification_status=ClassificationStatus.CLASSIFIED,
                    is_relevant=True,
                    occurrences=[LinkOccurrence(context="Journal context", page_number=5)],
                    llm_confidence=0.9,
                    llm_title_key=title_key,
                )]),
            ],
        )

        (links,) = self.prepared.read_models("repo_links", RepoLink)
        self.assertEqual(len(links.links), 1)
        self.assertEqual(links.links[0].classification_status, ClassificationStatus.PENDING)
        self.assertIsNone(links.links[0].llm_title_key)
        self.assertEqual(publications["W2"].processing["link_relevance"].status, ProcessingStatus.NOT_STARTED)
        self.assertEqual(
            [occurrence.context for occurrence in links.links[0].occurrences],
            ["Preprint context", "Journal context"],
        )
        self.assertEqual(json.loads(publications["W2"].code_url), [
            "https://github.com/org/repo",
            "https://github.com/org/other",
        ])
        with patch("pauk.pipeline.stages.link_relevance.llm_client") as llm:
            llm.return_value.model = "test-model"
            llm.return_value.last_usage = llm.return_value.last_response = None
            llm.return_value.chat_json.return_value = {"is_authors_artifact": True, "confidence": 0.9}
            config = Settings(data_dir=self.config.data_dir, openrouter_api_key="test-key",
                              link_relevance_provider="openrouter")
            stage = LinkRelevanceStage(self.prepared, self.raw, config)
            self.assertEqual(stage.run(), {"publications": 1})
            llm.return_value.chat_json.assert_called_once()
            prompt = llm.return_value.chat_json.call_args.args[0]
            self.assertIn("Preprint context", prompt)
            self.assertIn("Journal context", prompt)
            self.assertEqual(stage.run(), {"publications": 0})

    def test_merge_keeps_the_verdict_that_covers_all_occurrences(self):
        context = LinkOccurrence(context="Shared context")
        additional = LinkOccurrence(context="Only in the journal")
        url = "https://github.com/org/repo"
        works = [publication(key, "One work", doi="10.1/x") for key in ("W1", "W2")]
        self.run_stage(works, repo_links=[
            RepoLink(publication_id="W1", links=[CodeLink(
                url=url, is_relevant=True, classification_status=ClassificationStatus.CLASSIFIED,
                occurrences=[context], llm_confidence=0.99,
            )]),
            RepoLink(publication_id="W2", links=[CodeLink(
                url=url, is_relevant=True, classification_status=ClassificationStatus.CLASSIFIED,
                occurrences=[context, additional], llm_confidence=0.8,
            )]),
        ])
        [links] = self.prepared.read_models("repo_links", RepoLink)
        [merged] = links.links
        self.assertEqual(merged.occurrences, [context, additional])
        self.assertEqual(merged.classification_status, ClassificationStatus.CLASSIFIED)
        self.assertEqual(merged.llm_confidence, 0.8)

    def test_conflicting_version_verdicts_are_retried_without_losing_last_claim(self):
        older = publication("W1", "One work", doi="10.1/x", day="2026-01-01")
        older.has_code = True
        older.code_url = '["https://github.com/org/repo"]'
        newer = publication("W2", "One work", doi="10.1/x", day="2026-02-01")
        for row in (older, newer):
            row.processing["link_relevance"] = ProcessingState(
                status=ProcessingStatus.COMPLETED,
            )

        self.run_stage(
            [older, newer],
            repositories=[Repository(
                id="github_org_repo",
                name="repo",
                url="https://github.com/org/repo",
                cited_urls=["https://github.com/org/repo"],
                publication_ids=["W1"],
            )],
            repo_links=[
                RepoLink(publication_id="W1", links=[CodeLink(
                    url="https://github.com/org/repo",
                    classification_status=ClassificationStatus.CLASSIFIED,
                    is_relevant=True,
                    occurrences=[LinkOccurrence(context="Our implementation")],
                    llm_title_key="first-title",
                )]),
                RepoLink(publication_id="W2", links=[CodeLink(
                    url="https://github.com/org/repo",
                    classification_status=ClassificationStatus.CLASSIFIED,
                    is_relevant=False,
                    occurrences=[LinkOccurrence(context="We use this library")],
                    llm_title_key="second-title",
                )]),
            ],
        )

        [publication_row] = self.prepared.read_models("publications", Publication)
        [links] = self.prepared.read_models("repo_links", RepoLink)
        [repository_row] = self.prepared.read_models("repositories", Repository)
        self.assertEqual(publication_row.processing["link_relevance"].status, ProcessingStatus.NOT_STARTED)
        self.assertTrue(publication_row.has_code)
        self.assertEqual(json.loads(publication_row.code_url), ["https://github.com/org/repo"])
        self.assertEqual(links.links[0].classification_status, ClassificationStatus.PENDING)
        self.assertIsNone(links.links[0].llm_title_key)
        self.assertEqual(len(links.links[0].occurrences), 2)
        self.assertEqual(repository_row.publication_ids, ["W2"])

    def test_second_run_is_a_no_op(self):
        self.run_stage([
            publication("W1", "One work", doi="10.1/x", day="2026-01-01"),
            publication("W2", "One work", doi="10.1/x", day="2026-02-01"),
        ])
        again = DedupStage(self.prepared, self.raw, self.config).run()
        self.assertEqual(again["dedup_publications_merged"], 0)
        rows = {p.id: p for p in self.prepared.read_models("publications", Publication)}
        self.assertEqual(rows["W2"].merged_ids, ["W1"])
        self.assertEqual(len(rows["W2"].versions), 2)


class RepositoryDedupTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Settings(data_dir=Path(tmp.name), person_resolution_enabled=False)

    def run_stage(self, repositories):
        self.prepared = PreparedStore(self.db, "sample")
        self.raw = RawStore(self.db, "sample")
        self.prepared.write_models("repositories", repositories)
        result = DedupStage(self.prepared, self.raw, self.config).run()
        return result, {r.id: r for r in self.prepared.read_models("repositories", Repository)}

    def test_renamed_repository_folds_and_keeps_every_url(self):
        # The old row was written before the rename; only GitHub's numeric id
        # ties the two rows together.
        result, repositories = self.run_stage([
            repository("github_org_old-name", "old-name", "https://github.com/org/old-name",
                       github_id=42, publications=["W1"], day="2026-01-01"),
            repository("github_org_new-name", "new-name", "https://github.com/org/new-name",
                       github_id=42, publications=["W2"], day="2026-06-01"),
        ])
        self.assertEqual(result["dedup_repositories_merged"], 1)
        self.assertEqual(set(repositories), {"github_org_new-name"})
        survivor = repositories["github_org_new-name"]
        self.assertEqual(survivor.url, "https://github.com/org/new-name")
        self.assertIn("https://github.com/org/old-name", survivor.cited_urls)
        self.assertEqual(survivor.publication_ids, ["W2", "W1"])
        self.assertEqual(survivor.merged_ids, ["github_org_old-name"])

    def test_shared_citation_url_folds_rows_without_github_id(self):
        result, repositories = self.run_stage([
            repository("github_org_alpha", "alpha", "https://github.com/org/alpha",
                       cited=["https://github.com/org/Alpha"], day="2026-01-01"),
            repository("github_org_alpha-renamed", "alpha-renamed",
                       "https://github.com/org/alpha-renamed",
                       cited=["https://github.com/org/alpha"], day="2026-06-01"),
        ])
        self.assertEqual(result["dedup_repositories_merged"], 1)
        self.assertEqual(set(repositories), {"github_org_alpha-renamed"})

    def test_renamed_repository_republish_resolves_old_citations_and_contributions(self):
        prepared = PreparedStore(self.db, "sample")
        raw = RawStore(self.db, "sample")
        cited_url = "https://github.com/previous-owner/old-name"
        older = repository("github_org_old-name", "old-name", "https://github.com/org/old-name",
                           github_id=42, cited=[cited_url], day="2026-01-01")
        older.merged_ids = ["github_previous-owner_old-name"]
        older.contributors = ["contributor"]
        older.processing["repo_people"] = ProcessingState(
            status=ProcessingStatus.COMPLETED, attempts=1, result_count=1)
        newer = repository("github_org_new-name", "new-name", "https://github.com/org/new-name",
                           github_id=42, cited=[cited_url], publications=["W1"], day="2026-06-01")
        author = person("A1", "Author One", ["W1"])
        apply_matches(author, [GitHubMatchResult(
            login="contributor", contributed_to=[Contribution(repository_id=older.id, role="contributor")],
        )])
        prepared.write_models("persons", [author])
        prepared.write_models("publications", [publication("W1", "One work")])
        prepared.write_models("repositories", [older, newer])
        links = RepoLink(publication_id="W1", links=[CodeLink(
            url=cited_url, is_relevant=True,
            occurrences=[LinkOccurrence(context="Our implementation", source="abstract")],
        )])
        prepared.write_models("repo_links", [links])
        client = RecordingNeo4jClient()
        load_group(client, prepared)
        self.assertEqual(client.edge_pairs("MENTIONS_LINK"), {("W1", older.url)})

        stage = DedupStage(prepared, raw, self.config)
        self.assertEqual(stage._dedup_repositories(), {older.id: newer.id})
        survivor, = prepared.read_models("repositories", Repository)
        self.assertEqual(set(survivor.cited_urls), {cited_url, older.url})
        self.assertEqual(set(survivor.merged_ids), {older.id, *older.merged_ids})
        self.assertEqual(survivor.contributors, older.contributors)
        self.assertEqual(survivor.processing["repo_people"], older.processing["repo_people"])
        saved_author, = prepared.read_models("persons", Person)
        self.assertEqual(saved_author.contributed_to[0].repository_id, newer.id)
        self.assertEqual(saved_author.github_match.contributed_to[0].repository_id, newer.id)
        self.assertEqual(saved_author.github_match.matches[0].contributed_to[0].repository_id, newer.id)
        retract_matches(saved_author)
        self.assertEqual(saved_author.contributed_to, [])
        self.assertEqual(list(prepared.read_models("repo_links", RepoLink)), [links])

        for _ in range(2):
            self.assertEqual(stage._dedup_repositories(), {})
            load_group(client, prepared)
            self.assertEqual(set(client.nodes["Repository"]), {newer.id})
            self.assertEqual(client.edge_pairs("MENTIONS_LINK"), {("W1", newer.url)})
            self.assertEqual(client.edge_pairs("IMPLEMENTS"), {(newer.id, "W1")})
            self.assertEqual(client.edge_pairs("CONTRIBUTED_TO"), {("A1", newer.id)})
            mention = client.edges["Publication", "MENTIONS_LINK", "Repository", "W1", newer.url]
            self.assertEqual(mention["context"], ["Our implementation"])
        self.assertEqual(client.unresolved, [])

    def test_distinct_repositories_are_left_alone(self):
        result, repositories = self.run_stage([
            repository("github_org_alpha", "alpha", "https://github.com/org/alpha", github_id=1),
            repository("github_org_beta", "beta", "https://github.com/org/beta", github_id=2),
        ])
        self.assertEqual(result["dedup_repositories_merged"], 0)
        self.assertEqual(len(repositories), 2)

    def test_withdrawing_a_match_after_repository_dedup_keeps_the_independent_contribution(self):
        for independent_canonical in (False, True):
            for source_role in ("contributor", "owner"):
                with self.subTest(independent_canonical=independent_canonical, source_role=source_role):
                    prepared = PreparedStore(self.db, "sample")
                    canonical = repository("R1", "current", "https://github.com/lab/current",
                                           github_id=42, day="2026-06-01")
                    duplicate = repository("R2", "old", "https://github.com/lab/old",
                                           github_id=42, day="2026-01-01")
                    original_id, added_id = ((canonical.id, duplicate.id) if independent_canonical
                                            else (duplicate.id, canonical.id))
                    author = person("A1", "Ivan Petrov", [])
                    author.contributed_to = [Contribution(repository_id=original_id, role=source_role)]
                    apply_matches(author, [GitHubMatchResult(
                        login="coder42", email="account@lab.test",
                        contributed_to=[Contribution(repository_id=added_id, role="contributor")],
                    )])
                    prepared.write_models("persons", [author])
                    prepared.write_models("repositories", [canonical, duplicate])
                    stage = DedupStage(prepared, RawStore(self.db, "sample"), self.config)

                    self.assertEqual(stage._dedup_repositories(), {duplicate.id: canonical.id})
                    self.assertEqual(stage._dedup_repositories(), {})
                    saved, = prepared.read_models("persons", Person)
                    matches = retract_matches(saved)
                    expected = [Contribution(repository_id=canonical.id, role=source_role)]
                    self.assertEqual(saved.contributed_to, expected)
                    apply_matches(saved, matches)
                    retract_matches(saved)
                    self.assertEqual(saved.contributed_to, expected)


class LoaderPublicationMergeTest(unittest.TestCase):
    def test_previously_published_duplicate_publication_is_folded(self):
        db = mongomock.MongoClient()["pauk_test"]
        prepared = PreparedStore(db, "sample")
        client = RecordingNeo4jClient()
        # First publish: both records of the work are still separate.
        prepared.write_models("publications", [
            publication("W1", "One work", doi="10.1/x"),
            publication("W2", "One work", doi="10.1/x"),
        ])
        prepared.write_models("persons", [person("A1", "Author One", ["W1", "W2"])])
        load_group(client, prepared)
        assert ("A1", "W2") in client.edge_pairs("AUTHORED")
        # Second publish after dedup: W2 folded into W1.
        prepared.write_models("publications", [
            Publication(id="W1", title="One work", doi="10.1/x", merged_ids=["W2"]),
        ])
        prepared.write_models("persons", [person("A1", "Author One", ["W1"])])
        load_group(client, prepared)
        self.assertNotIn("W2", client.nodes["Publication"])
        # The edge that pointed at the duplicate now points at the survivor.
        self.assertEqual(client.edge_pairs("AUTHORED"), {("A1", "W1")})

    def test_previously_published_duplicate_repository_is_folded(self):
        db = mongomock.MongoClient()["pauk_test"]
        prepared = PreparedStore(db, "sample")
        client = RecordingNeo4jClient()
        prepared.write_models("publications", [publication("W1", "One work")])
        prepared.write_models("repositories", [
            repository("github_org_old", "old", "https://github.com/org/old",
                       github_id=7, publications=["W1"]),
        ])
        load_group(client, prepared)
        assert ("github_org_old", "W1") in client.edge_pairs("IMPLEMENTS")
        prepared.write_models("repositories", [
            repository("github_org_new", "new", "https://github.com/org/new",
                       github_id=7, cited=["https://github.com/org/new",
                                           "https://github.com/org/old"],
                       publications=["W1"]),
        ])
        rows = list(prepared.read_models("repositories", Repository))
        rows[0].merged_ids = ["github_org_old"]
        prepared.write_models("repositories", rows)
        load_group(client, prepared)
        self.assertNotIn("github_org_old", client.nodes["Repository"])
        self.assertEqual(client.edge_pairs("IMPLEMENTS"), {("github_org_new", "W1")})


class GraphDedupTest(unittest.TestCase):
    """Cross-group duplicates are invisible to the per-group stage; the
    graph-wide pass compares Person nodes from every published group."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]

    @staticmethod
    def paper(pid, title, field="Computer Science"):
        """A publication carrying a research field, so that two persons of
        the same name have something corroborating the match."""
        row = publication(pid, title)
        row.fields = [field]
        return row

    def load_new_group(self, client, group, publications, people):
        prepared = PreparedStore(self.db, group)
        prepared.write_models("publications", publications)
        prepared.write_models("persons", people)
        load_group(client, prepared)
        return prepared

    def test_cross_group_namesakes_fold_in_graph(self):
        # One researcher collected in two periods: the same full name, and
        # the shared research field corroborates it.
        client = RecordingNeo4jClient()
        self.load_new_group(client, "q1", [self.paper("W1", "Paper one")],
                            [person("X1", "Julia Borisova", ["W1"])])
        self.load_new_group(client, "y2026", [self.paper("W2", "Paper two")],
                            [person("Y1", "Julia Borisova", ["W2"], orcid="0000-0002-1825-0097")])
        removed, report = dedup_graph_persons(client, {})
        self.assertEqual(removed, 1)
        # The record carrying an ORCID wins the canonical spot.
        self.assertNotIn("X1", client.nodes["Person"])
        self.assertEqual(client.nodes["Person"]["Y1"]["merged_ids"], ["X1"])
        self.assertEqual(
            {pair for pair in client.edge_pairs("AUTHORED") if pair[0] in {"X1", "Y1"}},
            {("Y1", "W1"), ("Y1", "W2")})
        (applied,) = [row for row in report if row["status"] == "merged"]
        self.assertEqual((applied["person_a"], applied["merged_into"], applied["rules"]),
                         ("X1", "Y1", ["same_name"]))

    def test_graph_pass_uses_the_confidence_resolver_when_models_are_supplied(self):
        client = RecordingNeo4jClient()
        self.load_new_group(client, "q1", [publication("W1", "Paper one")],
                            [person("X1", "Nikolay O. Nikitin", ["W1"])])
        self.load_new_group(client, "q2", [publication("W2", "Paper two")],
                            [person("Y1", "Nikolay Nikitin", ["W2"])])
        models = SimpleNamespace(
            first_many=lambda items: {
                pair_id: ModelVerdict(True, 0.9) for pair_id, _ in items
            },
            second_many=lambda contexts: {
                context.pair_id: ModelVerdict(True, 0.9) for context in contexts
            },
        )

        removed, report = dedup_graph_persons(client, {}, models=models)

        self.assertEqual(removed, 1)
        (applied,) = [row for row in report if row["status"] == "merged"]
        self.assertEqual(applied["rules"], ["qwen_second_merge"])

    def test_staff_catalog_folds_spellings_across_groups(self):
        # Two periods, two spellings, nothing in common but the employee.
        client = RecordingNeo4jClient()
        self.load_new_group(client, "q1", [publication("W1", "Paper one")],
                            [person("X1", "Aleksei Dukhanov", ["W1"])])
        self.load_new_group(client, "y2026", [publication("W2", "Paper two")],
                            [person("Y1", "Alexey Valentinovich Dukhanov", ["W2"])])
        catalog = RussianNamesCatalog([{
            "name_ru": "Духанов Алексей Валентинович", "surname": "Духанов",
            "name": "Алексей", "patronymic": "Валентинович", "degree": "д.т.н.",
        }])
        removed, report = dedup_graph_persons(client, {}, catalog)
        self.assertEqual(removed, 1)
        self.assertEqual(client.nodes["Person"]["X1"]["merged_ids"], ["Y1"])
        self.assertEqual(
            {pair for pair in client.edge_pairs("AUTHORED") if pair[0] in {"X1", "Y1"}},
            {("X1", "W1"), ("X1", "W2")})
        (applied,) = [row for row in report if row["status"] == "merged"]
        self.assertEqual(applied["rules"], ["staff_catalog"])

    def test_without_a_catalog_the_graph_pass_is_unchanged(self):
        client = RecordingNeo4jClient()
        self.load_new_group(client, "q1", [publication("W1", "Paper one")],
                            [person("X1", "Aleksei Dukhanov", ["W1"])])
        self.load_new_group(client, "y2026", [publication("W2", "Paper two")],
                            [person("Y1", "Alexey Valentinovich Dukhanov", ["W2"])])
        removed, _report = dedup_graph_persons(client, {})
        self.assertEqual(removed, 0)

    def test_raw_orcids_veto_graph_merges_too(self):
        client = RecordingNeo4jClient()
        orcid = "0000-0002-1825-0097"
        self.load_new_group(client, "q1", [publication("W1", "Paper one")],
                            [person("A1", "Julia Borisova", ["W1"], orcid=orcid)])
        self.load_new_group(client, "y2026", [publication("W2", "Paper two")],
                            [person("A2", "Julia Borisova", ["W2"], orcid=orcid)])
        removed, _report = dedup_graph_persons(client, {"A1": orcid, "A2": "0000-0001-5109-3700"})
        self.assertEqual(removed, 0)
        self.assertIn("A1", client.nodes["Person"])
        self.assertIn("A2", client.nodes["Person"])

    def test_graph_dedup_decodes_openalex_identifiers_from_published_people(self):
        client = RecordingNeo4jClient()
        people = [
            Person(id=f"per_{i}", name_raw="Julia Borisova", is_itmo=True, identifiers=[
                {"scheme": "openalex", "value": f"A{i}"},
            ]) for i in (1, 2)
        ]
        self.load_new_group(client, "q1", [], people[:1])
        self.load_new_group(client, "q2", [], people[1:])
        orcid = "0000-0002-1825-0097"
        removed, report = dedup_graph_persons(client, {"A1": orcid, "A2": orcid})
        self.assertEqual(removed, 1)
        self.assertEqual(report[0]["rules"], ["orcid"])

    def test_cross_group_publication_records_fold_in_graph(self):
        client = RecordingNeo4jClient()
        self.load_new_group(client, "q1",
                            [publication("W1", "Same work", doi="10.1/x", day="2026-01-01")],
                            [person("X1", "Author One", ["W1"])])
        self.load_new_group(client, "y2026",
                            [publication("W2", "Same work", doi="10.1/x", day="2026-05-01")],
                            [person("X1", "Author One", ["W2"])])
        removed, report = dedup_graph_publications(client)
        self.assertEqual(removed, 1)
        # The later record survives; edges follow it.
        self.assertNotIn("W1", client.nodes["Publication"])
        self.assertEqual(client.nodes["Publication"]["W2"]["merged_ids"], ["W1"])
        self.assertEqual(
            {pair for pair in client.edge_pairs("AUTHORED") if pair[0] == "X1"},
            {("X1", "W2")})
        (applied,) = report
        self.assertEqual((applied["entity"], applied["record_a"], applied["merged_into"]),
                         ("publication", "W1", "W2"))
        self.assertEqual(applied["rules"], ["doi"])

    def test_graph_keeps_one_title_under_two_dois_apart(self):
        client = RecordingNeo4jClient()
        self.load_new_group(client, "q1", [
            publication("W1", "Same work", doi="10.2/preprint", day="2026-01-01"),
        ], [person("X1", "Author One", ["W1"])])
        self.load_new_group(client, "y2026", [
            publication("W2", "Same work", doi="10.3/vor", day="2026-05-01"),
        ], [person("X1", "Author One", ["W2"])])
        removed, report = dedup_graph_publications(client)
        self.assertEqual(removed, 0)
        self.assertEqual(report, [])
        self.assertIn("W1", client.nodes["Publication"])
        self.assertIn("W2", client.nodes["Publication"])

    def test_graph_article_beats_newer_preprint_before_author_count(self):
        client = RecordingNeo4jClient()
        self.load_new_group(client, "q1", [
            publication("W1", "Same work", doi="10.1/x", type="article", day="2026-01-01"),
        ], [person("X1", "Author One", ["W1"])])
        self.load_new_group(client, "y2026", [
            publication("W2", "Same work", doi="10.1/x", type="preprint", day="2026-12-01"),
        ], [
            person("X1", "Author One", ["W2"]),
            person("X2", "Author Two", ["W2"]),
        ])
        removed, _report = dedup_graph_publications(client)
        self.assertEqual(removed, 1)
        self.assertIn("W1", client.nodes["Publication"])
        self.assertNotIn("W2", client.nodes["Publication"])

    def test_graph_doi_merge_keeps_an_existing_canonical_owner(self):
        client = RecordingNeo4jClient()
        client.upsert_nodes_batch("Publication", [
            ("W1", {
                "title": "Same work", "doi": "10.1/x",
                "publication_date": "2026-01-01", "merged_ids": ["W2"],
            }),
            ("W2", {
                "title": "Same work", "doi": "10.1/x",
                "publication_date": "2026-12-01", "merged_ids": [],
            }),
        ])
        removed, _report = dedup_graph_publications(client)
        self.assertEqual(removed, 1)
        self.assertIn("W1", client.nodes["Publication"])
        self.assertNotIn("W2", client.nodes["Publication"])

    def test_graph_publication_review_answer_is_applied(self):
        client = RecordingNeo4jClient()
        client.upsert_nodes_batch("Publication", [
            ("pub_1", {"title": "Same work", "schema_version": 2}),
            ("pub_2", {"title": "Same work", "schema_version": 2}),
        ])
        removed, report = dedup_graph_publications(
            client,
            decisions={frozenset(("pub_1", "pub_2")): review.SAME},
        )
        self.assertEqual(removed, 1)
        self.assertEqual(report[0]["rules"], ["manual"])

    def test_graph_publication_negative_answer_blocks_a_manual_chain(self):
        client = RecordingNeo4jClient()
        client.upsert_nodes_batch("Publication", [
            ("pub_1", {"title": "First", "schema_version": 2}),
            ("pub_2", {"title": "Second", "schema_version": 2}),
            ("pub_3", {"title": "Third", "schema_version": 2}),
        ])

        removed, _report = dedup_graph_publications(
            client,
            decisions={
                frozenset(("pub_1", "pub_2")): review.SAME,
                frozenset(("pub_2", "pub_3")): review.SAME,
                frozenset(("pub_1", "pub_3")): review.DIFFERENT,
            },
        )

        self.assertEqual(removed, 1)
        self.assertIn("pub_1", client.nodes["Publication"])
        self.assertNotIn("pub_2", client.nodes["Publication"])
        self.assertIn("pub_3", client.nodes["Publication"])
        self.assertEqual(client.nodes["Publication"]["pub_1"]["merged_ids"], ["pub_2"])

    def test_graph_fold_writes_the_folded_records_version_entry(self):
        # A cross-group fold deletes the duplicate node; its venue, abstract
        # and author list must land in the canonical's version ledger first.
        client = RecordingNeo4jClient()
        w1 = publication("W1", "Same work", doi="10.1/x", day="2026-01-01")
        w1.abstract = "First-group abstract"
        w1.pdf_urls = ["https://example.org/w1.pdf"]
        self.load_new_group(client, "q1", [w1], [person("X1", "Author One", ["W1"])])
        self.load_new_group(client, "y2026",
                            [publication("W2", "Same work", doi="10.1/x", day="2026-05-01")],
                            [person("X1", "Author One", ["W2"]),
                             person("X2", "Author Two", ["W2"])])
        dedup_graph_publications(client)
        ledger = {entry["openalex_id"]: entry
                  for entry in json.loads(client.nodes["Publication"]["W2"]["versions"])}
        self.assertEqual(ledger["W1"]["abstract"], "First-group abstract")
        self.assertEqual(ledger["W1"]["pdf_urls"], w1.pdf_urls)
        self.assertEqual(client.nodes["Publication"]["W2"]["pdf_urls"], w1.pdf_urls)
        self.assertEqual([a["person_id"] for a in ledger["W1"]["authors"]], ["X1"])
        self.assertEqual({a["person_id"] for a in ledger["W2"]["authors"]}, {"X1", "X2"})

    def test_graph_version_keeps_stored_and_current_pdf_urls(self):
        row = {
            "id": "W1",
            "pdf_urls": ["https://example.org/a.pdf", "https://example.org/b.pdf"],
            "versions": json.dumps([{
                "openalex_id": "W1", "pdf_urls": ["https://example.org/a.pdf"],
            }]),
        }
        [version] = json.loads(graph_dedup._merged_versions_json(row, []))
        self.assertEqual(version["pdf_urls"], row["pdf_urls"])

    def test_cross_group_renamed_repository_folds_in_graph(self):
        client = RecordingNeo4jClient()
        for group, rid, url, day in (
            ("q1", "github_org_old", "https://github.com/org/old", "2026-01-01"),
            ("y2026", "github_org_new", "https://github.com/org/new", "2026-06-01"),
        ):
            prepared = PreparedStore(self.db, group)
            prepared.write_models("publications", [publication(f"W_{group}", f"Work {group}")])
            prepared.write_models("repositories", [
                repository(rid, rid.split("_")[-1], url, github_id=42,
                           publications=[f"W_{group}"], day=day)])
            load_group(client, prepared)
        removed, report = dedup_graph_repositories(client)
        self.assertEqual(removed, 1)
        self.assertNotIn("github_org_old", client.nodes["Repository"])
        survivor = client.nodes["Repository"]["github_org_new"]
        self.assertEqual(survivor["merged_ids"], ["github_org_old"])
        self.assertIn("https://github.com/org/old", survivor["cited_urls"])
        self.assertEqual(client.edge_pairs("IMPLEMENTS"),
                         {("github_org_new", "W_q1"), ("github_org_new", "W_y2026")})
        (applied,) = report
        self.assertEqual(applied["rules"], ["github_id"])

    def test_republish_of_old_group_does_not_resurrect_folded_person(self):
        client = RecordingNeo4jClient()
        old_group = self.load_new_group(client, "q1", [self.paper("W1", "Paper one")],
                                        [person("X1", "Julia Borisova", ["W1"])])
        self.load_new_group(client, "y2026", [self.paper("W2", "Paper two")],
                            [person("Y1", "Julia Borisova", ["W2"], orcid="0000-0002-1825-0097")])
        dedup_graph_persons(client, {})
        # The old group's prepared rows still carry X1: republishing them
        # must fold it right back instead of splitting the person again.
        load_group(client, old_group)
        self.assertNotIn("X1", client.nodes["Person"])
        self.assertIn(("Y1", "W1"), client.edge_pairs("AUTHORED"))


class FoldPropertyPreservationTest(unittest.TestCase):
    """Folding a duplicate node must not lose what only it knew."""

    def test_edge_attributes_survive_when_the_canonical_edge_already_exists(self):
        # A1 -AUTHORED{affiliation}-> W1 is folded into A2, which already has
        # A2 -AUTHORED{position}-> W1: the surviving edge needs both.
        client = RecordingNeo4jClient()
        client.upsert_nodes_batch("Publication", [("W1", {})])
        client.upsert_person_nodes_batch([("A1", {"is_itmo": True}), ("A2", {"is_itmo": True})])
        client.upsert_relationships_batch("Person", "Publication", "AUTHORED",
                                          [("A1", "W1", {"affiliation": "ITMO"})])
        client.upsert_relationships_batch("Person", "Publication", "AUTHORED",
                                          [("A2", "W1", {"position": 1})])
        client.merge_person_nodes_batch([("A1", "A2")])
        (props,) = [props for key, props in client.edges.items()
                    if key[3] == "A2" and key[4] == "W1"]
        self.assertEqual(props, {"position": 1, "affiliation": "ITMO"})

    def test_canonical_edge_values_win_over_the_duplicates(self):
        client = RecordingNeo4jClient()
        client.upsert_nodes_batch("Publication", [("W1", {})])
        client.upsert_person_nodes_batch([("A1", {"is_itmo": True}), ("A2", {"is_itmo": True})])
        client.upsert_relationships_batch("Person", "Publication", "AUTHORED",
                                          [("A1", "W1", {"position": 5, "affiliation": "Old"})])
        client.upsert_relationships_batch("Person", "Publication", "AUTHORED",
                                          [("A2", "W1", {"position": 1})])
        client.merge_person_nodes_batch([("A1", "A2")])
        (props,) = [props for key, props in client.edges.items()
                    if key[3] == "A2" and key[4] == "W1"]
        self.assertEqual(props["position"], 1)
        self.assertEqual(props["affiliation"], "Old")

    def test_node_properties_only_the_duplicate_knew_move_over(self):
        # Folding in the graph (cross-group dedup) deletes the duplicate
        # node; PDF links only it carried must reach the canonical first.
        client = RecordingNeo4jClient()
        client.upsert_nodes_batch("Publication", [
            ("W1", {"title": "One work", "doi": "10.1/x"}),
            ("W2", {"title": "One work", "doi": "10.1/y",
                    "pdf_urls": ["https://example.org/w2.pdf"]}),
        ])
        client.merge_publication_nodes_batch([("W2", "W1")])
        self.assertNotIn("W2", client.nodes["Publication"])
        survivor = client.nodes["Publication"]["W1"]
        self.assertEqual(survivor["pdf_urls"], ["https://example.org/w2.pdf"])
        self.assertEqual(survivor["doi"], "10.1/x")  # canonical's own value wins

    def test_publication_boolean_and_json_list_properties_are_merged(self):
        client = RecordingNeo4jClient()
        client.upsert_nodes_batch("Publication", [
            ("W1", {"has_code": False, "funding": "[]",
                    "pdf_urls": ["https://example.org/a.pdf"]}),
            ("W2", {"has_code": True,
                    "pdf_urls": ["https://example.org/a.pdf", "https://example.org/b.pdf"],
                    "funding": '[{"funder": "Science Fund", "grant_id": "G-1"}]'}),
        ])
        client.merge_publication_nodes_batch([("W2", "W1")])
        survivor = client.nodes["Publication"]["W1"]
        self.assertTrue(survivor["has_code"])
        self.assertEqual(survivor["pdf_urls"], ["https://example.org/a.pdf", "https://example.org/b.pdf"])
        self.assertEqual(survivor["funding"], '[{"funder": "Science Fund", "grant_id": "G-1"}]')

    def test_repository_boolean_and_list_properties_are_merged(self):
        client = RecordingNeo4jClient()
        client.upsert_nodes_batch("Repository", [
            ("old", {"has_readme": True, "contributors": ["alice", "bob"]}),
            ("new", {"has_readme": False, "contributors": []}),
        ])
        client.merge_repository_nodes_batch([("old", "new")])
        survivor = client.nodes["Repository"]["new"]
        self.assertTrue(survivor["has_readme"])
        self.assertEqual(survivor["contributors"], ["alice", "bob"])


class LoaderPersonMergeTest(unittest.TestCase):
    def test_previously_published_duplicate_node_is_folded(self):
        db = mongomock.MongoClient()["pauk_test"]
        prepared = PreparedStore(db, "sample")
        client = RecordingNeo4jClient()
        # First publish: the split still exists.
        prepared.write_models("publications", [])
        prepared.write_models("persons", [
            person("A1", "Nikolay O. Nikitin", ["W1"]),
            person("A2", "Nikolay Nikitin", ["W2"]),
        ])
        client.upsert_nodes_batch("Publication", [("W1", {}), ("W2", {})])
        load_group(client, prepared)
        self.assertIn("A2", client.nodes["Person"])
        # Second publish after dedup: A2 folded into A1.
        prepared.write_models("persons", [
            person("A1", "Nikolay O. Nikitin", ["W1", "W2"], merged=["A2"]),
        ])
        load_group(client, prepared)
        self.assertNotIn("A2", client.nodes["Person"])
        self.assertEqual(
            {pair for pair in client.edge_pairs("AUTHORED") if pair[0] in {"A1", "A2"}},
            {("A1", "W1"), ("A1", "W2")},
        )


class BlockingTest(unittest.TestCase):
    def pairs(self, people):
        return {frozenset((first.id, second.id)) for first, second in _paired_persons(people, None)}

    def test_shared_initials_do_not_make_a_pair(self):
        people = [
            person("A1", "A.A. Ivanov", ["W1"]),
            person("A2", "A.A. Petrov", ["W2"]),
            person("A3", "K Yu Shugurov", ["W3"]),
            person("A4", "S.Yu. Kopaev", ["W4"]),
        ]
        self.assertEqual(self.pairs(people), set())

    def test_shared_given_name_does_not_make_a_pair(self):
        people = [
            person("A1", "Sergey Borisov", ["W1"]),
            person("A2", "Sergey Petrov", ["W2"]),
            person("A3", "Sergey Ivanov", ["W3"]),
        ]
        self.assertEqual(self.pairs(people), set())

    def test_a_shared_surname_still_makes_a_pair(self):
        people = [
            person("A1", "Ivan Petrov", ["W1"]),
            person("A2", "I. Petrov", ["W2"]),
        ]
        self.assertEqual(self.pairs(people), {frozenset(("A1", "A2"))})

    def test_a_close_surname_spelling_makes_a_pair(self):
        people = [
            person("A1", "Aleksey Grigorev", ["W1"]),
            person("A2", "A. S. Grigoriev", ["W2"]),
            person("A3", "E. A. Zernitskaya", ["W3"]),
            person("A4", "Ekaterina Zernitckaia", ["W4"]),
        ]
        self.assertEqual(
            self.pairs(people),
            {
                frozenset(("A1", "A2")),
                frozenset(("A3", "A4")),
            },
        )

    def test_comma_marks_a_surname_first_variant(self):
        people = [
            person("A1", "Valentin Malykh", ["W1"]),
            person("A2", "Malykh, Valentin", ["W2"]),
        ]
        self.assertEqual(self.pairs(people), {frozenset(("A1", "A2"))})

    def test_parsed_surname_overrides_ambiguous_name_order(self):
        first = person("A1", "Valentin Malykh", ["W1"])
        second = person("A2", "Malykh Valentin", ["W2"])
        second.surname_en = "Malykh"

        self.assertEqual(self.pairs([first, second]), {frozenset(("A1", "A2"))})

    def test_reversed_unparsed_names_keep_the_surname_candidate(self):
        people = [
            person("A1", "Igor Konyakhin", ["W1"]),
            person("A2", "Konyakhin Igor", ["W2"]),
            person("A3", "Dmitry Fedorov", ["W3"]),
            person("A4", "Fedorov Dmitriy Alekseevich", ["W4"]),
        ]
        self.assertEqual(
            self.pairs(people),
            {
                frozenset(("A1", "A2")),
                frozenset(("A3", "A4")),
            },
        )

    def test_identical_unparsed_surname_first_names_remain_candidates(self):
        people = [
            person("A1", "Fadeev Sergey", ["W1"]),
            person("A2", "Fadeev Sergey", ["W2"]),
        ]
        self.assertEqual(self.pairs(people), {frozenset(("A1", "A2"))})

    def test_common_given_name_stays_out_of_reversed_name_buckets(self):
        people = [
            person("A1", "Sergey Borisov", ["W1"]),
            person("A2", "Petrov Sergey", ["W2"]),
            *[
                person(f"B{index}", f"Sergey Surname{index}", [f"X{index}"])
                for index in range(64)
            ],
        ]
        self.assertNotIn(frozenset(("A1", "A2")), self.pairs(people))

    def test_one_contaminated_name_variant_does_not_create_a_surname_pair(self):
        people = [
            person("A1", "Lianshe Fu", ["W1"]),
            person(
                "A2",
                "Leila V. Sharipova",
                ["W2"],
                variants=["Leila V. Sharipova", "Hao-Bin Fu", "Jui-Yin Lin"],
            ),
        ]
        self.assertEqual(self.pairs(people), set())

    def test_a_shared_deletion_key_does_not_bridge_different_surname_initials(self):
        people = [
            person("A1", "Hui Hwang Goh", ["W1"]),
            person("A2", "Jingwei Zhang", ["W2"]),
        ]
        self.assertEqual(self.pairs(people), set())

    def test_extended_transliteration_and_compound_surnames_make_pairs(self):
        people = [
            person("A1", "Ilya Gosudarev", ["W1"]),
            person("A2", "Ilia Gossoudarev", ["W2"]),
            person("A3", "Aleksandra A. Mekhova", ["W3"]),
            person("A4", "Mekhova-Caramalac Aleksandra", ["W4"]),
        ]
        self.assertEqual(
            self.pairs(people),
            {
                frozenset(("A1", "A2")),
                frozenset(("A3", "A4")),
            },
        )

    def test_a_name_variant_still_makes_a_pair(self):
        people = [
            person("A1", "A.A. Ivanov", ["W1"]),
            person("A2", "A.A. Petrov", ["W2"], variants=["Alexey Ivanov"]),
        ]
        self.assertEqual(self.pairs(people), {frozenset(("A1", "A2"))})

    def test_a_shared_orcid_pairs_names_with_nothing_in_common(self):
        people = [
            person("A1", "A.A. Ivanov", ["W1"], orcid="0000-0002-1825-0097"),
            person("A2", "Alexey Smirnov", ["W2"], orcid="0000-0002-1825-0097"),
        ]
        self.assertEqual(self.pairs(people), {frozenset(("A1", "A2"))})


class ReviewDecisionsTest(unittest.TestCase):
    """What a person decided outranks the rules, and outlives the run.

    The rules hold a pair back when the evidence runs out, and without a stored answer every later run
    would hold the same pair back again. An answer has to reach the rules themselves: undoing a merge
    afterwards means rebuilding the record from its prepared row, and this stage deletes that row when it
    folds a pair.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Settings(data_dir=Path(tmp.name), person_resolution_enabled=False)
        self.prepared = PreparedStore(self.db, "sample")
        self.raw = RawStore(self.db, "sample")

    def namesakes(self):
        """Two ITMO people with one name and nothing else in common.

        Exactly the pair the rules refuse: identical name, no shared
        coauthor, no shared department, no shared field.
        """
        return [person("A1", "Ivan Smirnov", ["W1"]),
                person("A2", "Ivan Smirnov", ["W2"])]

    def run_stage(self, people):
        self.prepared.write_models("persons", people)
        result = DedupStage(self.prepared, self.raw, self.config).run()
        return result, {p.id: p for p in self.prepared.read_models("persons", Person)}

    def journal(self, status=None):
        path = self.config.audit_dir / self.prepared.group / CANDIDATES_FILENAME
        rows = [json.loads(line) for line in
                path.read_text(encoding="utf-8").splitlines() if line.strip()]
        return [row for row in rows if status is None or row["status"] == status]

    def test_a_held_pair_becomes_a_question(self):
        self.run_stage(self.namesakes())
        (question,) = review.questions(self.db)
        self.assertEqual(question["members"], ["A1", "A2"])
        self.assertEqual(question["kind"], review.PAIR)
        self.assertIn("identical name with nothing corroborating it",
                      question["evidence"]["held_because"])

    def test_answering_different_stops_the_question_coming_back(self):
        # The point of storing the answer at all. Without it the same pair
        # is held again by every run for ever.
        self.run_stage(self.namesakes())
        self.assertEqual(len(self.journal("held")), 1)
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.DIFFERENT,
                              actor="user:roman")
        result, people = self.run_stage(self.namesakes())
        self.assertEqual(self.journal("held"), [])
        self.assertEqual(result["dedup_merged"], 0)
        self.assertEqual(set(people), {"A1", "A2"})

    def test_answering_same_merges_what_the_rules_refused(self):
        self.run_stage(self.namesakes())
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.SAME,
                              actor="user:roman")
        result, people = self.run_stage(self.namesakes())
        self.assertEqual(result["dedup_merged"], 1)
        self.assertEqual(set(people), {"A1"})
        self.assertEqual(people["A1"].merged_ids, ["A2"])
        (applied,) = self.journal("merged")
        self.assertEqual(applied["rules"], ["manual"])

    def test_an_answered_question_is_never_asked_again(self):
        # Every run re-examines the same pairs and refreshes what it knows
        # about them. It must refresh the evidence and not the answer: a
        # queue that asks again what somebody already decided is a queue
        # nobody works through twice.
        self.run_stage(self.namesakes())
        self.assertEqual(review.count(self.db, answered=False), 1)
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.DIFFERENT,
                              actor="user:roman", note="two physicists")
        self.run_stage(self.namesakes())
        self.assertEqual(review.count(self.db, answered=False), 0)
        (answer,) = review.questions(self.db, answered=True)
        self.assertEqual(answer["verdict"], review.DIFFERENT)
        self.assertEqual(answer["note"], "two physicists")
        self.assertEqual(answer["actor"], "user:roman")

    def test_the_queue_learns_the_merge_has_happened(self):
        # Otherwise the page goes on promising "will merge on the next run"
        # for a pair the last run already merged, and offers to take the
        # answer back - which would leave the records folded and the
        # question open.
        self.run_stage(self.namesakes())
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.SAME)
        (before,) = review.questions(self.db, answered=True)
        self.assertNotIn("applied_at", before)
        self.run_stage(self.namesakes())
        (after,) = review.questions(self.db, answered=True)
        self.assertIsNotNone(after["applied_at"])

    def test_a_refusal_is_never_marked_as_carried_out(self):
        # "Different" changes nothing, so there is nothing to have applied.
        self.run_stage(self.namesakes())
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.DIFFERENT)
        self.run_stage(self.namesakes())
        (answer,) = review.questions(self.db, answered=True)
        self.assertNotIn("applied_at", answer)

    def test_a_merge_nobody_would_have_paired_still_happens(self):
        # _paired_persons only offers people with matching surname blocks,
        # ORCID or a staff record. An answer must not depend on whether a
        # blocking heuristic happened to put the two in one bucket.
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.SAME)
        result, people = self.run_stage([
            person("A1", "Ivan Smirnov", ["W1"]),
            person("A2", "Anna Volkova", ["W2"]),
        ])
        self.assertEqual(result["dedup_merged"], 1)
        self.assertEqual(set(people), {"A1"})

    def test_an_answer_about_somebody_absent_does_nothing(self):
        review.record_verdict(self.db, review.PAIR, ["A1", "A9"], review.SAME)
        result, people = self.run_stage(self.namesakes())
        self.assertEqual(result["dedup_merged"], 0)
        self.assertEqual(set(people), {"A1", "A2"})

    def test_a_contradicting_group_is_still_refused(self):
        # The one thing an answer does not outrank. Two ORCIDs in one group
        # mean the group describes more than one person, and merging it
        # would be a decision to ignore an identity field.
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.SAME)
        review.record_verdict(self.db, review.PAIR, ["A2", "A3"], review.SAME)
        result, people = self.run_stage([
            person("A1", "Ivan Smirnov", ["W1"], orcid="0000-0002-1825-0097"),
            person("A2", "Ivan Smirnov", ["W2"]),
            person("A3", "Ivan Smirnov", ["W3"], orcid="0000-0001-5109-3700"),
        ])
        self.assertEqual(result["dedup_merged"], 0)
        self.assertEqual(set(people), {"A1", "A2", "A3"})
        (refused,) = self.journal("held")
        self.assertEqual(refused["persons"], ["A1", "A2", "A3"])

    def test_an_answer_survives_its_subject_being_folded(self):
        # A2 is answered about, then merged away by an unrelated rule. The
        # answer is stored under an id no row carries any more.
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.DIFFERENT)
        self.run_stage([
            person("A1", "Ivan Smirnov", ["W1"]),
            person("A3", "Ivan Smirnov", ["W2"], merged=["A2"]),
        ])
        found = review.decisions(self.db, {"A2": "A3"})
        self.assertEqual(found, {frozenset({"A1", "A3"}): review.DIFFERENT})


class GraphPassReviewTest(unittest.TestCase):
    """The graph-wide pass asks and answers the same questions."""

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Settings(data_dir=Path(tmp.name), person_resolution_enabled=False)
        self.client = RecordingNeo4jClient()

    def namesakes(self):
        return [person("A1", "Ivan Smirnov", ["W1"]),
                person("A2", "Ivan Smirnov", ["W2"])]

    def publish(self, people):
        prepared = PreparedStore(self.db, "sample")
        prepared.write_models("persons", people)
        prepared.write_models("publications",
                              [publication("W1", "One"), publication("W2", "Two")])
        load_group(self.client, prepared)

    def test_the_graph_pass_holds_the_pair_and_answers_hold_it_back(self):
        self.publish(self.namesakes())
        removed, report = dedup_graph_persons(self.client, {})
        self.assertEqual(removed, 0)
        self.assertEqual(len([row for row in report if row["status"] == "held"]), 1)

        answered = dedup_graph_persons(
            self.client, {}, decisions={frozenset({"A1", "A2"}): review.DIFFERENT})
        self.assertEqual(answered, (0, []))

    def test_the_graph_pass_merges_what_a_person_confirmed(self):
        self.publish(self.namesakes())
        removed, _ = dedup_graph_persons(
            self.client, {}, decisions={frozenset({"A1", "A2"}): review.SAME})
        self.assertEqual(removed, 1)
        self.assertEqual(set(self.client.nodes["Person"]), {"A1"})

    def test_the_whole_pass_files_its_questions(self):
        # Through run_graph_dedup rather than the inner function, because
        # the wiring being checked lives in the caller: it reads the answers
        # and files what was held.
        self.publish(self.namesakes())
        with patch.object(graph_dedup, "audited_client", return_value=self.client):
            result = graph_dedup.run_graph_dedup(self.config, self.db)
        self.assertEqual(result["graph_dedup_candidates"], 1)
        (question,) = review.questions(self.db)
        self.assertEqual(question["members"], ["A1", "A2"])
        self.assertEqual(question["source"], review.GRAPH)

    def test_the_migration_can_limit_resolution_to_cached_model_verdicts(self):
        self.publish(self.namesakes())
        config = Settings(data_dir=self.config.data_dir, person_resolution_enabled=True)
        models = object()
        logistic = object()
        with (
            patch.object(graph_dedup, "audited_client", return_value=self.client),
            patch.object(graph_dedup, "ResolutionModels", return_value=models) as factory,
            patch.object(graph_dedup, "load_logistic_model", return_value=logistic),
            patch.object(graph_dedup, "dedup_graph_persons", return_value=(0, [])) as persons,
            patch.object(graph_dedup, "dedup_graph_publications", return_value=(0, [])),
            patch.object(graph_dedup, "dedup_graph_repositories", return_value=(0, [])),
            patch.object(graph_dedup, "apply_overrides", return_value={}),
        ):
            graph_dedup.run_graph_dedup(
                config,
                self.db,
                resolution_cache_only=True,
            )

        factory.assert_called_once_with(
            config,
            self.db,
            "__graph__",
            cache_only=True,
        )
        self.assertIs(persons.call_args.kwargs["models"], models)
        self.assertIs(persons.call_args.kwargs["logreg_model"], logistic)

    def test_the_whole_pass_reads_the_answers_back(self):
        self.publish(self.namesakes())
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.SAME,
                              actor="user:roman")
        with patch.object(graph_dedup, "audited_client", return_value=self.client):
            result = graph_dedup.run_graph_dedup(self.config, self.db)
        self.assertEqual(result["graph_persons_merged"], 1)
        self.assertEqual(set(self.client.nodes["Person"]), {"A1"})

    def test_the_whole_pass_disputes_the_original_refusal_after_a_merge(self):
        self.publish([person("A2", "Ivan Smirnov", ["W1"], orcid="0000-0002-1825-0097", merged=("A1",)),
                      person("B1", "Ivan Smirnov", ["W2"], orcid="0000-0002-1825-0097")])
        answer = review.record_verdict(self.db, review.PAIR, ["A1", "B1"], review.DIFFERENT)

        with patch.object(graph_dedup, "audited_client", return_value=self.client):
            result = graph_dedup.run_graph_dedup(self.config, self.db)

        self.assertEqual(result["graph_persons_merged"], 0)
        (disputed,) = review.questions(self.db, disputed=True)
        self.assertEqual(disputed["_id"], answer["_id"])

    def test_and_writes_down_that_it_carried_them_out(self):
        # This pass leaves the prepared rows alone, so the pair it folds can
        # still be taken apart - but only if the queue knows it was folded.
        self.publish(self.namesakes())
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.SAME,
                              actor="user:roman")
        with patch.object(graph_dedup, "audited_client", return_value=self.client):
            graph_dedup.run_graph_dedup(self.config, self.db)
        (answer,) = review.questions(self.db, answered=True)
        self.assertIsNotNone(answer["applied_at"])


class DisputedAnswerTest(unittest.TestCase):
    """A refusal is not forever. The evidence can move under it.

    Somebody says two records are two people; a later run finds them a
    shared coauthor, and a rule that had nothing to stand on now fires.
    The answer still wins, but the disagreement has to surface.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Settings(data_dir=Path(tmp.name), person_resolution_enabled=False)
        self.prepared = PreparedStore(self.db, "sample")
        self.raw = RawStore(self.db, "sample")

    def run_stage(self, people):
        self.prepared.write_models("persons", people)
        return DedupStage(self.prepared, self.raw, self.config).run()

    def apart(self):
        """Two namesakes with nothing in common, and a person saying so."""
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.DIFFERENT,
                              actor="user:roman", note="two physicists")
        return [person("A1", "Ivan Smirnov", ["W1"]),
                person("A2", "Ivan Smirnov", ["W2"])]

    def test_evidence_that_has_not_moved_raises_nothing(self):
        self.run_stage(self.apart())
        self.assertEqual(review.count(self.db, disputed=True), 0)

    def test_a_rule_that_now_fires_is_reported(self):
        people = self.apart()
        # A coauthor they now share outside the works they wrote together,
        # which is what rule 3 was missing.
        people.append(person("A3", "Petr Volkov", ["W1", "W2"]))
        self.run_stage(people)
        (row,) = review.questions(self.db, disputed=True)
        self.assertEqual(row["members"], ["A1", "A2"])
        self.assertEqual(row["disputed_rule"], "same_name")
        self.assertEqual(row["verdict"], review.DIFFERENT)

    def test_the_answer_still_wins(self):
        people = self.apart()
        people.append(person("A3", "Petr Volkov", ["W1", "W2"]))
        result = self.run_stage(people)
        self.assertEqual(result["dedup_merged"], 0)
        remaining = {p.id for p in self.prepared.read_models("persons", Person)}
        self.assertEqual(remaining, {"A1", "A2", "A3"})

    def test_a_prepared_pass_disputes_the_original_refusal_after_a_merge(self):
        answer = review.record_verdict(self.db, review.PAIR, ["A1", "B1"], review.DIFFERENT)

        result = self.run_stage([person("A2", "Ivan Smirnov", [], orcid="0000-0002-1825-0097", merged=("A1",)),
                                 person("B1", "Ivan Smirnov", [], orcid="0000-0002-1825-0097")])

        self.assertEqual(result["dedup_merged"], 0)
        (disputed,) = review.questions(self.db, disputed=True)
        self.assertEqual(disputed["_id"], answer["_id"])

    def test_an_answered_pair_is_not_asked_again(self):
        self.run_stage(self.apart())
        self.assertEqual(review.count(self.db, answered=False), 0)

    def test_confirming_the_answer_clears_the_disagreement(self):
        people = self.apart()
        people.append(person("A3", "Petr Volkov", ["W1", "W2"]))
        self.run_stage(people)
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.DIFFERENT,
                              actor="user:roman", note="still two people")
        self.assertEqual(review.count(self.db, disputed=True), 0)

    def test_changing_your_mind_merges_them_next_run(self):
        people = self.apart()
        people.append(person("A3", "Petr Volkov", ["W1", "W2"]))
        self.run_stage(people)
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.SAME,
                              actor="user:roman")
        result = self.run_stage(people)
        self.assertEqual(result["dedup_merged"], 1)


class SplitGroupEndToEndTest(unittest.TestCase):
    """A group refused by the rules, resolved by a person, applied by the rules.

    Three records under one name, two GitHub IDs between them, and a bridge record carrying no ID at
    all, which is how the group forms in the first place.
    """

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Settings(data_dir=Path(tmp.name), person_resolution_enabled=False)
        self.prepared = PreparedStore(self.db, "sample")
        self.raw = RawStore(self.db, "sample")

    def trio(self):
        return [person("A1", "Andrey Bogdanov", ["W1"], github="andrey-one"),
                person("A2", "Andrey Bogdanov", ["W2"]),
                person("A3", "Andrey Bogdanov", ["W3"], github="andrey-other"),
                person("A9", "Petr Volkov", ["W1", "W2", "W3"])]

    def run_stage(self):
        self.prepared.write_models("persons", self.trio())
        result = DedupStage(self.prepared, self.raw, self.config).run()
        return result, {p.id for p in self.prepared.read_models("persons", Person)}

    def test_the_group_is_refused_and_asked_about(self):
        result, people = self.run_stage()
        self.assertEqual(result["dedup_merged"], 0)
        self.assertEqual(people, {"A1", "A2", "A3", "A9"})
        (question,) = review.questions(self.db, kind=review.GROUP)
        self.assertEqual(question["members"], ["A1", "A2", "A3"])

    def test_naming_one_pair_alone_changes_nothing(self):
        # The rules rebuild the same group through A3 and refuse it again.
        # This is why a split has to record the pairs across it as well.
        self.run_stage()
        review.record_verdict(self.db, review.PAIR, ["A1", "A2"], review.SAME)
        result, people = self.run_stage()
        self.assertEqual(result["dedup_merged"], 0)
        self.assertEqual(people, {"A1", "A2", "A3", "A9"})

    def test_a_split_is_carried_out_on_the_next_run(self):
        self.run_stage()
        review.record_split(self.db, ["A1", "A2", "A3"], ["A1", "A2"],
                            actor="user:roman")
        result, people = self.run_stage()
        self.assertEqual(result["dedup_merged"], 1)
        self.assertEqual(people, {"A1", "A3", "A9"})

    def test_the_group_stops_being_asked_about(self):
        self.run_stage()
        review.record_split(self.db, ["A1", "A2", "A3"], ["A1", "A2"])
        self.run_stage()
        self.assertEqual(review.count(self.db, kind=review.GROUP, answered=False), 0)


class StaffCatalogQuestionTest(unittest.TestCase):
    """Names the catalog holds twice, and the person who can tell them apart.

    The catalog refuses to guess between two Andrei Kuznetsovs and is right
    to: handing one of them the other's official record is the namesake bug
    the whole module is built to avoid. Somebody at the university knows,
    and their answer is what rule 4 was missing.
    """

    CATALOG = ["Кузнецов Андрей Геннадьевич,Кузнецов,Андрей,Геннадьевич,",
               "Кузнецов Андрей Дмитриевич,Кузнецов,Андрей,Дмитриевич,"]

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Settings(data_dir=Path(tmp.name), person_resolution_enabled=False)
        self.config.static_dir.mkdir(parents=True, exist_ok=True)
        (self.config.static_dir / "russian_names.csv").write_text(
            CATALOG_HEADER + "".join(f"{row}\n" for row in self.CATALOG), encoding="utf-8")
        self.prepared = PreparedStore(self.db, "sample")
        self.raw = RawStore(self.db, "sample")

    def run_stage(self, people):
        self.prepared.write_models("persons", people)
        result = DedupStage(self.prepared, self.raw, self.config).run()
        return result, {p.id for p in self.prepared.read_models("persons", Person)}

    def split_records(self):
        """One researcher, two OpenAlex records, nothing tying them together."""
        return [person("A1", "Andrei Kuznetsov", ["W1"]),
                person("A2", "Kuznetsov Andrei", ["W2"])]

    def test_a_name_the_catalog_holds_twice_becomes_a_question(self):
        self.run_stage(self.split_records())
        staff = review.questions(self.db, kind=review.STAFF)
        self.assertEqual(len(staff), 2)
        asked = {row["evidence"]["person"] for row in staff}
        self.assertEqual(asked, {"A1", "A2"})
        (one,) = [row for row in staff if row["evidence"]["person"] == "A1"]
        self.assertEqual(sorted(one["evidence"]["records"]),
                         ["kuznetsov|andrei|dmitrievich", "kuznetsov|andrei|gennadevich"])

    def test_a_name_the_catalog_places_is_not_asked_about(self):
        self.run_stage([person("A1", "Nikolay Nikitin", ["W1"])])
        self.assertEqual(review.count(self.db, kind=review.STAFF), 0)

    def test_a_name_given_as_initials_is_not_asked_about(self):
        # "A. Kuznetsov" stands for every Kuznetsov whose given name starts
        # with an A, including ones this catalog does not list. There is no
        # closed set of records to choose between.
        self.run_stage([person("A1", "A. Kuznetsov", ["W1"])])
        self.assertEqual(review.count(self.db, kind=review.STAFF), 0)

    def test_the_records_are_shown_as_a_person_reads_them(self):
        self.run_stage(self.split_records())
        (one,) = [row for row in review.questions(self.db, kind=review.STAFF)
                  if row["evidence"]["person"] == "A1"]
        self.assertEqual(sorted(one["evidence"]["record_names"]),
                         ["Кузнецов Андрей Геннадьевич", "Кузнецов Андрей Дмитриевич"])

    def test_the_records_stay_split_while_nobody_answers(self):
        result, people = self.run_stage(self.split_records())
        self.assertEqual(result["dedup_merged"], 0)
        self.assertEqual(people, {"A1", "A2"})

    def test_choosing_one_record_for_both_folds_them(self):
        # Rule 4: two people resolving to the same staff record are one
        # employee, whatever their spellings look like.
        self.run_stage(self.split_records())
        for person_id in ("A1", "A2"):
            review.record_choice(self.db, person_id,
                                 ["kuznetsov|andrei|gennadevich",
                                  "kuznetsov|andrei|dmitrievich"],
                                 "kuznetsov|andrei|gennadevich", actor="user:roman")
        result, people = self.run_stage(self.split_records())
        self.assertEqual(result["dedup_merged"], 1)
        self.assertEqual(people, {"A1"})

    def test_choosing_different_records_keeps_them_apart(self):
        self.run_stage(self.split_records())
        review.record_choice(self.db, "A1", ["kuznetsov|andrei|gennadevich",
                                             "kuznetsov|andrei|dmitrievich"],
                             "kuznetsov|andrei|gennadevich")
        review.record_choice(self.db, "A2", ["kuznetsov|andrei|gennadevich",
                                             "kuznetsov|andrei|dmitrievich"],
                             "kuznetsov|andrei|dmitrievich")
        result, people = self.run_stage(self.split_records())
        self.assertEqual(result["dedup_merged"], 0)
        self.assertEqual(people, {"A1", "A2"})

    def test_an_answered_person_is_not_asked_again(self):
        self.run_stage(self.split_records())
        review.record_choice(self.db, "A1", ["kuznetsov|andrei|gennadevich",
                                             "kuznetsov|andrei|dmitrievich"], None)
        self.run_stage(self.split_records())
        asked = {row["evidence"].get("person") for row
                 in review.questions(self.db, kind=review.STAFF, answered=False)}
        self.assertEqual(asked, {"A2"})

    def test_a_record_outside_the_question_is_refused(self):
        with self.assertRaises(review.ReviewError):
            review.record_choice(self.db, "A1", ["kuznetsov|andrei|gennadevich"],
                                 "someone|else|entirely")

    def test_a_person_the_catalog_already_places_is_not_asked(self):
        # One spelling names the patronymic and resolves to a single record;
        # another is ambiguous. The catalog knows who this is, so there is
        # nothing to ask - and asking anyway would put a settled person in
        # the queue for somebody to puzzle over.
        self.run_stage([person("A1", "Andrei Gennadevich Kuznetsov", ["W1"],
                               variants=["Andrei Kuznetsov"])])
        self.assertEqual(review.count(self.db, kind=review.STAFF), 0)

    def test_a_choice_survives_its_person_being_folded(self):
        # The choice is about A2; a later run knows A2 only as an id A1
        # swallowed. Read without the alias map, rule 4 loses it and the
        # records this answer was meant to fold stay split.
        gennadevich = "kuznetsov|andrei|gennadevich"
        for person_id in ("A2", "A4"):
            review.record_choice(self.db, person_id,
                                 ["kuznetsov|andrei|gennadevich",
                                  "kuznetsov|andrei|dmitrievich"],
                                 gennadevich, actor="user:katya")
        survivor = person("A1", "Andrei Kuznetsov", ["W1"])
        survivor.merged_ids = ["A2"]
        result, people = self.run_stage([survivor, person("A4", "Kuznetsov Andrei", ["W2"])])
        self.assertEqual(result["dedup_merged"], 1)
        self.assertEqual(people, {"A1"})


if __name__ == "__main__":
    unittest.main()
