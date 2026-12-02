import json
import unittest
from pathlib import Path

import mongomock

from pauk.models import Authorship, CodeLink, Person, Publication, PublicationVersion, RepoLink, Repository
from pauk.pipeline.normalize import OpenAlexNormalizer, _funding
from pauk.pipeline.stages import ALL_STAGES
from pauk.pipeline.stages.dedup import _merge_publication
from pauk.storage import PreparedStore, RawStore


class FundingTest(unittest.TestCase):
    def test_funder_only_entries_do_not_duplicate_numbered_grants(self):
        awards = [
            {"funder_display_name": "Fund One", "funder_award_id": None},
            {"funder_display_name": "Fund One", "funder_award_id": "123"},
            {"funder_display_name": "Fund One", "funder_award_id": "456"},
        ]
        for ordered in (awards, list(reversed(awards))):
            with self.subTest(awards=ordered):
                result = _funding({"awards": ordered, "funders": [{"display_name": "Fund One"}]})
                self.assertEqual(len(result), 2)
                self.assertEqual({(f.funder, f.grant_id) for f in result}, {("Fund One", "123"), ("Fund One", "456")})

    def test_real_openalex_responses(self):
        works = json.loads((Path(__file__).parents[1] / "fixtures/openalex_funding.json").read_text(encoding="utf-8"))
        db = mongomock.MongoClient()["funding_test"]
        raw = RawStore(db, "funding")
        for work in works:
            raw.append("openalex_works", work, {})
        prepared = PreparedStore(db, "funding")
        OpenAlexNormalizer(raw, prepared).run()
        funding = {pub.id: pub.funding for pub in prepared.read_models("publications", Publication)}
        self.assertEqual(
            [f.model_dump() for f in funding["W7172214022"]],
            [
                {"funder": "Qassim University", "grant_id": "QU-  APC-2026"},
                {"funder": "ITMO University", "grant_id": None},
            ],
        )
        self.assertEqual(len(funding["W7172384132"]), 7)
        self.assertEqual(
            {f.grant_id for f in funding["W7172384132"] if f.funder == "National Natural Science Foundation of China"},
            {"52475499", "52222513", "92580114", "525B2076"},
        )
        epsrc = [
            f.grant_id
            for f in funding["W4387377944"]
            if f.funder == "Engineering and Physical Sciences Research Council"
        ]
        self.assertEqual(epsrc, ["EP/V00171X/1", "EP/X017222/1"])

    def test_awards_and_remaining_funders(self):
        work = {
            "funders": [
                {"id": "F1", "display_name": "Fund One"},
                {"id": "F2", "display_name": "Fund Two"},
                {"id": "F2", "display_name": "Fund Two"},
            ],
            "awards": [
                {"funder_id": "F1", "funder_display_name": "Fund One", "funder_award_id": "123"},
                {"funder_id": "F1", "funder_display_name": "Fund One", "funder_award_id": "456"},
                {"funder_id": "F1", "funder_display_name": "Fund One", "funder_award_id": "123"},
            ],
        }
        self.assertEqual(
            [entry.model_dump() for entry in _funding(work)],
            [
                {"funder": "Fund One", "grant_id": "123"},
                {"funder": "Fund One", "grant_id": "456"},
                {"funder": "Fund Two", "grant_id": None},
            ],
        )

    def test_missing_and_empty_fields(self):
        for work in ({}, {"funders": None, "awards": None}, {"funders": [{}], "awards": [{}]}):
            with self.subTest(work=work):
                self.assertEqual(_funding(work), [])

    def test_funders_without_awards(self):
        result = _funding({"funders": [{"id": "F1", "display_name": "Fund One"}]})
        self.assertEqual([entry.model_dump() for entry in result], [{"funder": "Fund One", "grant_id": None}])

    def test_awards_without_funders_keep_partial_information(self):
        result = _funding(
            {
                "awards": [
                    {"id": "G1", "display_name": "Project title", "funder_award_id": "123"},
                    {"funder_display_name": "Fund One", "funder_award_id": None},
                    {"id": "G2", "display_name": "Another project"},
                ]
            }
        )
        self.assertEqual(
            [entry.model_dump() for entry in result],
            [
                {"funder": None, "grant_id": "123"},
                {"funder": "Fund One", "grant_id": None},
            ],
        )


class NormalizeTest(unittest.TestCase):
    def test_pdf_stage_removed_and_candidates_survive_merge(self):
        self.assertNotIn("pdf", [stage.name for stage in ALL_STAGES])
        base = Publication(id="W1", title="t", pdf_urls=["https://example.org/a.pdf"])
        extra = Publication(
            id="W2",
            title="t",
            pdf_urls=["https://example.org/b.pdf", "https://example.org/a.pdf", "https://example.org/c.pdf"],
        )
        merged = _merge_publication(base, extra)
        self.assertEqual(
            merged.pdf_urls,
            [
                "https://example.org/a.pdf",
                "https://example.org/b.pdf",
                "https://example.org/c.pdf",
            ],
        )
        self.assertEqual(merged.versions[0].pdf_urls, extra.pdf_urls)

    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]

    def test_pdf_candidates_preserve_order_and_existing_links(self):
        raw = RawStore(self.db, "sample")
        prepared = PreparedStore(self.db, "sample")
        prepared.write_models(
            "publications", [Publication(id="W1", title="old", pdf_urls=["https://example.org/existing.pdf"])]
        )
        raw.append(
            "openalex_works",
            {
                "id": "https://openalex.org/W1",
                "title": "Paper",
                "best_oa_location": {"pdf_url": "https://example.org/best.pdf"},
                "locations": [
                    None,
                    {},
                    {"pdf_url": ""},
                    {"pdf_url": "https://example.org/other.pdf"},
                    {"pdf_url": "https://example.org/best.pdf"},
                ],
            },
            {},
        )
        OpenAlexNormalizer(raw, prepared).run()
        [pub] = list(prepared.read_models("publications", Publication))
        self.assertEqual(
            pub.pdf_urls,
            [
                "https://example.org/best.pdf",
                "https://example.org/other.pdf",
                "https://example.org/existing.pdf",
            ],
        )
        OpenAlexNormalizer(raw, prepared).run()
        [again] = list(prepared.read_models("publications", Publication))
        self.assertEqual(again.pdf_urls, pub.pdf_urls)

    def test_openalex_work_creates_publication_and_all_authors(self):
        raw = RawStore(self.db, "sample")
        raw.append(
            "openalex_works",
            {
                "id": "https://openalex.org/W1",
                "title": "Paper",
                "publication_date": "2025-01-02",
                "authorships": [
                    {
                        "author": {"id": "https://openalex.org/A1", "display_name": "ITMO Author"},
                        "institutions": [{"ror": "https://ror.org/04txgxn49"}],
                        "raw_affiliation_strings": ["ITMO University"],
                    },
                    {"author": {"id": "https://openalex.org/A2", "display_name": "External Author"}},
                ],
            },
            {"work_id": "W1"},
        )
        prepared = PreparedStore(self.db, "sample")
        result = OpenAlexNormalizer(raw, prepared).run()
        self.assertEqual(result, {"publications": 1, "persons": 2})
        publication = next(prepared.read_models("publications", Publication))
        people = list(prepared.read_models("persons", Person))
        self.assertEqual(publication.id, "W1")
        self.assertEqual({p.id for p in people}, {"A1", "A2"})
        self.assertEqual({p.id: p.is_itmo for p in people}, {"A1": True, "A2": False})
        self.assertEqual(sum(len(p.authored) for p in people), 2)

    def test_author_with_mixed_affiliations_stays_one_person(self):
        raw = RawStore(self.db, "sample")
        raw.append(
            "openalex_works",
            {
                "id": "https://openalex.org/W1",
                "title": "With ITMO affiliation",
                "authorships": [
                    {
                        "author": {"id": "https://openalex.org/A1", "display_name": "Same Person"},
                        "institutions": [{"ror": "https://ror.org/04txgxn49"}],
                    },
                ],
            },
            {"work_id": "W1"},
        )
        raw.append(
            "openalex_works",
            {
                "id": "https://openalex.org/W2",
                "title": "Affiliation missed by OpenAlex",
                "authorships": [
                    {"author": {"id": "https://openalex.org/A1", "display_name": "Same Person"}},
                ],
            },
            {"work_id": "W2"},
        )
        prepared = PreparedStore(self.db, "sample")
        result = OpenAlexNormalizer(raw, prepared).run()
        self.assertEqual(result, {"publications": 2, "persons": 1})
        person = next(prepared.read_models("persons", Person))
        self.assertEqual(person.id, "A1")
        self.assertTrue(person.is_itmo)
        self.assertEqual({a.publication_id for a in person.authored}, {"W1", "W2"})

    def test_legacy_prefixed_person_rows_merge_on_renormalize(self):
        raw = RawStore(self.db, "sample")
        raw.append(
            "openalex_works",
            {
                "id": "https://openalex.org/W3",
                "title": "New work",
                "authorships": [],
            },
            {"work_id": "W3"},
        )
        prepared = PreparedStore(self.db, "sample")
        prepared.write_models(
            "persons",
            [
                Person(
                    id="itmo_A1",
                    openalex_id="A1",
                    is_itmo=True,
                    name_raw="Same Person",
                    orcid="0000-0001",
                    authored=[Authorship(publication_id="W1", position=1)],
                ),
                Person(
                    id="external_A1",
                    openalex_id="A1",
                    is_itmo=False,
                    name_raw="Same Person",
                    email="p@example.org",
                    authored=[Authorship(publication_id="W2", position=2)],
                ),
            ],
        )
        OpenAlexNormalizer(raw, prepared).run()
        people = list(prepared.read_models("persons", Person))
        self.assertEqual(len(people), 1)
        person = people[0]
        self.assertEqual(person.id, "A1")
        self.assertTrue(person.is_itmo)
        self.assertEqual(person.orcid, "0000-0001")
        self.assertEqual(person.email, "p@example.org")
        self.assertEqual({a.publication_id for a in person.authored}, {"W1", "W2"})

    def test_merged_author_id_keeps_routing_to_canonical_person(self):
        raw = RawStore(self.db, "sample")
        raw.append(
            "openalex_works",
            {
                "id": "https://openalex.org/W5",
                "title": "New work by the merged id",
                "authorships": [
                    {"author": {"id": "https://openalex.org/A9", "display_name": "Nikolay Nikitin"}},
                ],
            },
            {"work_id": "W5"},
        )
        prepared = PreparedStore(self.db, "sample")
        prepared.write_models(
            "persons",
            [
                Person(
                    id="A1",
                    openalex_id="A1",
                    is_itmo=True,
                    name_raw="Nikolay O. Nikitin",
                    merged_ids=["A9"],
                    authored=[Authorship(publication_id="W1", position=1)],
                ),
            ],
        )
        result = OpenAlexNormalizer(raw, prepared).run()
        self.assertEqual(result["persons"], 1)
        person = next(prepared.read_models("persons", Person))
        self.assertEqual(person.id, "A1")
        self.assertEqual(person.merged_ids, ["A9"])
        self.assertEqual({a.publication_id for a in person.authored}, {"W1", "W5"})

    def test_re_normalization_routes_a_merged_work_to_its_publication(self):
        # Both records of one work are still in raw; the dedup stage folded
        # them, so re-normalizing must not resurrect the merged-away record.
        raw = RawStore(self.db, "sample")
        for work_id in ("W1", "W2"):
            raw.append(
                "openalex_works",
                {
                    "id": f"https://openalex.org/{work_id}",
                    "title": "One work",
                    "doi": "https://doi.org/10.1/x",
                    "authorships": [{"author": {"id": "https://openalex.org/A1", "display_name": "Author One"}}],
                },
                {"work_id": work_id},
            )
        prepared = PreparedStore(self.db, "sample")
        prepared.write_models(
            "publications",
            [
                Publication(
                    id="W1",
                    title="One work",
                    merged_ids=["W2"],
                    versions=[PublicationVersion(openalex_id="W1"), PublicationVersion(openalex_id="W2")],
                ),
            ],
        )
        result = OpenAlexNormalizer(raw, prepared).run()
        self.assertEqual(result["publications"], 1)
        publication = next(prepared.read_models("publications", Publication))
        self.assertEqual((publication.id, publication.merged_ids), ("W1", ["W2"]))
        self.assertEqual(len(publication.versions), 2)
        person = next(prepared.read_models("persons", Person))
        self.assertEqual([a.publication_id for a in person.authored], ["W1"])

    def test_authors_without_an_openalex_id_are_kept(self):
        # Fresh OpenAlex records carry the authors but no author entity yet;
        # dropping them would leave the publication with no authors at all.
        raw = RawStore(self.db, "sample")
        raw.append(
            "openalex_works",
            {
                "id": "https://openalex.org/W1",
                "title": "Fresh record",
                "authorships": [
                    {
                        "author": {
                            "id": None,
                            "display_name": "Ianina D. Moor",
                            "orcid": "https://orcid.org/0000-0002-1624-2659",
                        },
                        "institutions": [{"ror": "https://ror.org/04txgxn49"}],
                    },
                    {"author": {"id": None, "display_name": "D. V. Karlovets"}},
                    {"author": {"id": None, "display_name": None}},
                ],
            },
            {"work_id": "W1"},
        )
        prepared = PreparedStore(self.db, "sample")
        result = OpenAlexNormalizer(raw, prepared).run()
        # The nameless authorship is the only one that cannot be keyed.
        self.assertEqual(result["persons"], 2)
        people = {p.id: p for p in prepared.read_models("persons", Person)}
        by_orcid = people["orcid_0000-0002-1624-2659"]
        self.assertEqual(by_orcid.name_raw, "Ianina D. Moor")
        self.assertEqual(by_orcid.orcid, "0000-0002-1624-2659")
        self.assertIsNone(by_orcid.openalex_id)
        self.assertTrue(by_orcid.is_itmo)
        by_name = next(p for p in people.values() if p.name_raw == "D. V. Karlovets")
        self.assertTrue(by_name.id.startswith("name_"))
        self.assertIsNone(by_name.openalex_id)

    def test_the_same_unidentified_author_is_one_person_across_works(self):
        raw = RawStore(self.db, "sample")
        for work_id in ("W1", "W2"):
            raw.append(
                "openalex_works",
                {
                    "id": f"https://openalex.org/{work_id}",
                    "title": f"Work {work_id}",
                    "authorships": [{"author": {"id": None, "display_name": "D. V. Karlovets"}}],
                },
                {"work_id": work_id},
            )
        prepared = PreparedStore(self.db, "sample")
        result = OpenAlexNormalizer(raw, prepared).run()
        self.assertEqual(result["persons"], 1)
        person = next(prepared.read_models("persons", Person))
        self.assertEqual({a.publication_id for a in person.authored}, {"W1", "W2"})

    def test_null_or_missing_title_becomes_untitled(self):
        # OpenAlex may serve "title": null, which `.get("title", "No title")`
        # keeps and crashes on later. Falsy titles become "Untitled".
        raw = RawStore(self.db, "sample")
        raw.append(
            "openalex_works", {"id": "https://openalex.org/W1", "title": None, "authorships": []}, {"work_id": "W1"}
        )
        raw.append(
            "openalex_works", {"id": "https://openalex.org/W2", "title": "", "authorships": []}, {"work_id": "W2"}
        )
        raw.append(
            "openalex_works", {"id": "https://openalex.org/W3", "authorships": []}, {"work_id": "W3"}
        )  # title key absent
        prepared = PreparedStore(self.db, "sample")
        OpenAlexNormalizer(raw, prepared).run()
        titles = {p.id: p.title for p in prepared.read_models("publications", Publication)}
        self.assertEqual(titles, {"W1": "Untitled", "W2": "Untitled", "W3": "Untitled"})

    def test_publisher_markup_is_stripped_from_titles_and_abstracts(self):
        raw = RawStore(self.db, "sample")
        raw.append(
            "openalex_works",
            {
                "id": "https://openalex.org/W1",
                "title": (
                    'Optical probing in monolayer <mml:math xmlns:mml="http://www.w3.org/1998/Math/MathML">'
                    " <mml:msub> <mml:mi>WSe</mml:mi> <mml:mn>2</mml:mn> </mml:msub> </mml:math> via"
                    " diffraction"
                ),
                "abstract_inverted_index": {
                    "Grown": [0],
                    "on": [1],
                    "CaF": [2],
                    "<sub>2</sub>": [3],
                    "/Si(111)": [4],
                    "in": [5],
                    "<i>vacuo</i>": [6],
                },
                "authorships": [],
            },
            {"work_id": "W1"},
        )
        prepared = PreparedStore(self.db, "sample")
        OpenAlexNormalizer(raw, prepared).run()
        publication = next(prepared.read_models("publications", Publication))
        self.assertEqual(publication.title, "Optical probing in monolayer WSe2 via diffraction")
        self.assertEqual(publication.abstract, "Grown on CaF_(2) /Si(111) in vacuo")

    def test_elibrary_markup_is_stripped_from_titles(self):
        # Journals deposited through elibrary spell subscripts and
        # superscripts in its own markup instead of HTML.
        raw = RawStore(self.db, "sample")
        raw.append(
            "openalex_works",
            {
                "id": "https://openalex.org/W1",
                "authorships": [],
                "title": (
                    "Luminescence of AgInS-=SUB=-2-=/SUB=-/ZnS in hybrid complex"
                    " CaCO-=SUB=-3-=/SUB=--Fe-=SUB=-3-=/SUB=-O-=SUB=-4-=/SUB=-"
                    "-=SUP=-*-=/SUP=-"
                ),
            },
            {"work_id": "W1"},
        )
        prepared = PreparedStore(self.db, "sample")
        OpenAlexNormalizer(raw, prepared).run()
        publication = next(prepared.read_models("publications", Publication))
        self.assertEqual(publication.title, "Luminescence of AgInS2/ZnS in hybrid complex CaCO3-Fe3O4*")

    def test_a_formula_keeps_a_space_that_is_its_own_element(self):
        # Publishers spell "ab initio" out letter by letter, with the gap
        # carried by <mml:mo> </mml:mo> - that space is content, not layout.
        raw = RawStore(self.db, "sample")
        raw.append(
            "openalex_works",
            {
                "id": "https://openalex.org/W1",
                "authorships": [],
                "title": (
                    'Comparison of the <mml:math xmlns:mml="http://www.w3.org/1998/Math/MathML">'
                    " <mml:mrow> <mml:mi>a</mml:mi> <mml:mi>b</mml:mi> </mml:mrow>"
                    " <mml:mo> </mml:mo> <mml:mrow> <mml:mi>i</mml:mi> <mml:mi>n</mml:mi>"
                    " <mml:mi>i</mml:mi> <mml:mi>t</mml:mi> <mml:mi>i</mml:mi> <mml:mi>o</mml:mi>"
                    " </mml:mrow> </mml:math> QED approaches"
                ),
            },
            {"work_id": "W1"},
        )
        prepared = PreparedStore(self.db, "sample")
        OpenAlexNormalizer(raw, prepared).run()
        publication = next(prepared.read_models("publications", Publication))
        self.assertEqual(publication.title, "Comparison of the ab initio QED approaches")

    def test_an_organization_listed_as_an_author_is_not_a_person(self):
        # ACL Anthology deposits put the venue into an author slot, and
        # OpenAlex mints an author entity for it.
        raw = RawStore(self.db, "sample")
        raw.append(
            "openalex_works",
            {
                "id": "https://openalex.org/W1",
                "title": "Demo paper",
                "authorships": [
                    {
                        "author": {
                            "id": "https://openalex.org/A9",
                            "display_name": "Association for Computational Linguistics 2026",
                        }
                    },
                    {
                        "author": {"id": "https://openalex.org/A1", "display_name": "Real Person"},
                        "institutions": [{"ror": "https://ror.org/04txgxn49"}],
                    },
                ],
            },
            {"work_id": "W1"},
        )
        prepared = PreparedStore(self.db, "sample")
        result = OpenAlexNormalizer(raw, prepared).run()
        self.assertEqual(result["persons"], 1)
        (person,) = prepared.read_models("persons", Person)
        self.assertEqual(person.name_raw, "Real Person")
        # The human keeps the position the work listed them under.
        self.assertEqual(person.authored[0].position, 2)

    def test_a_contact_address_in_an_author_slot_is_not_a_person(self):
        # A submission form's contact field reaching the author's name.
        # Nothing downstream can do anything sane with it - the russian
        # names stage would dutifully render it "василинетк.ира@гмаил.ком".
        raw = RawStore(self.db, "sample")
        raw.append(
            "openalex_works",
            {
                "id": "https://openalex.org/W1",
                "title": "Demo paper",
                "authorships": [
                    {"author": {"id": "https://openalex.org/A9", "display_name": "vasilinetc.ira@gmail.com"}},
                    {"author": {"id": "https://openalex.org/A8", "display_name": "https://github.com/somebody"}},
                    {
                        "author": {"id": "https://openalex.org/A1", "display_name": "Real Person"},
                        "institutions": [{"ror": "https://ror.org/04txgxn49"}],
                    },
                ],
            },
            {"work_id": "W1"},
        )
        prepared = PreparedStore(self.db, "sample")
        result = OpenAlexNormalizer(raw, prepared).run()
        self.assertEqual(result["persons"], 1)
        (person,) = prepared.read_models("persons", Person)
        self.assertEqual(person.name_raw, "Real Person")

    def test_renormalization_drops_a_non_person_row_admitted_earlier(self):
        # A stored row whose author name is a contact address. Its work is still
        # in raw, so nothing but the current rule can retire it.
        raw = RawStore(self.db, "sample")
        raw.append(
            "openalex_works",
            {
                "id": "https://openalex.org/W1",
                "title": "Demo paper",
                "authorships": [
                    {"author": {"id": "https://openalex.org/A9", "display_name": "vasilinetc.ira@gmail.com"}},
                    {"author": {"id": "https://openalex.org/A1", "display_name": "Real Person"}},
                ],
            },
            {"work_id": "W1"},
        )
        prepared = PreparedStore(self.db, "sample")
        prepared.write_models(
            "persons",
            [
                Person(
                    id="A9",
                    openalex_id="A9",
                    is_itmo=False,
                    name_raw="vasilinetc.ira@gmail.com",
                    authored=[{"publication_id": "W1", "position": 1}],
                ),
                Person(
                    id="A1",
                    openalex_id="A1",
                    is_itmo=False,
                    name_raw="Real Person",
                    authored=[{"publication_id": "W1", "position": 2}],
                ),
            ],
        )
        result = OpenAlexNormalizer(raw, prepared).run()
        self.assertEqual(result["persons"], 1)
        self.assertEqual([p.id for p in prepared.read_models("persons", Person)], ["A1"])

    def test_external_authors_are_capped_but_itmo_never_is(self):
        # Consortium papers carry hundreds of authors; the ITMO participant
        # can sit beyond any cap and must survive it.
        raw = RawStore(self.db, "sample")
        authorships: list[dict] = [
            {"author": {"id": f"https://openalex.org/A{i}", "display_name": f"External {i}"}} for i in range(1, 503)
        ]
        authorships.append(
            {
                "author": {"id": "https://openalex.org/A9999", "display_name": "ITMO Person"},
                "institutions": [{"ror": "https://ror.org/04txgxn49"}],
            }
        )
        raw.append(
            "openalex_works",
            {
                "id": "https://openalex.org/W1",
                "title": "Consortium work",
                "authorships": authorships,
            },
            {"work_id": "W1"},
        )
        prepared = PreparedStore(self.db, "sample")
        result = OpenAlexNormalizer(raw, prepared).run()
        people = {p.id: p for p in prepared.read_models("persons", Person)}
        self.assertEqual(result["persons"], 501)  # 500 external + the ITMO author
        self.assertIn("A9999", people)
        self.assertTrue(people["A9999"].is_itmo)
        self.assertEqual(people["A9999"].authored[0].position, 503)
        self.assertNotIn("A501", people)  # external #501 fell over the cap
        self.assertNotIn("A502", people)

    def test_re_normalization_preserves_enrichment_files_and_publication_state(self):
        raw = RawStore(self.db, "sample")
        raw.append(
            "openalex_works",
            {
                "id": "https://openalex.org/W1",
                "title": "Paper",
                "authorships": [],
            },
            {"work_id": "W1"},
        )
        prepared = PreparedStore(self.db, "sample")
        prepared.write_models("publications", [Publication(id="W1", title="old", has_code=True, full_text="page one")])
        prepared.write_models(
            "repositories", [Repository(id="github_org_repo", name="repo", url="https://github.com/org/repo")]
        )
        prepared.write_models(
            "repo_links", [RepoLink(publication_id="W1", links=[CodeLink(url="https://github.com/org/repo")])]
        )
        OpenAlexNormalizer(raw, prepared).run()
        publication = next(prepared.read_models("publications", Publication))
        self.assertEqual((publication.title, publication.has_code), ("Paper", True))
        # The PDF text has no source in the raw work to be rebuilt from.
        self.assertEqual(publication.full_text, "page one")
        self.assertEqual(len(list(prepared.read_models("repositories", Repository))), 1)
        self.assertEqual(len(list(prepared.read_models("repo_links", RepoLink))), 1)

    def test_renormalizing_in_a_different_group_preserves_prior_enrichment(self):
        # The same work resurfaces in an overlapping second run under a
        # different group (e.g. a manual re-run over a period that already
        # covered it). Re-normalizing under the new group must not blank
        # out enrichment another group already recorded on it.
        raw_a = RawStore(self.db, "group-a")
        raw_a.append(
            "openalex_works",
            {
                "id": "https://openalex.org/W1",
                "title": "Paper",
                "authorships": [],
            },
            {"work_id": "W1"},
        )
        prepared_a = PreparedStore(self.db, "group-a")
        OpenAlexNormalizer(raw_a, prepared_a).run()
        enriched = next(prepared_a.read_models("publications", Publication))
        enriched.has_code = True
        enriched.code_url = "https://github.com/org/repo"
        prepared_a.write_models("publications", [enriched])

        raw_b = RawStore(self.db, "group-b")
        raw_b.append(
            "openalex_works",
            {
                "id": "https://openalex.org/W1",
                "title": "Paper",
                "authorships": [],
            },
            {"work_id": "W1"},
        )
        prepared_b = PreparedStore(self.db, "group-b")
        OpenAlexNormalizer(raw_b, prepared_b).run()

        seen_by_b = next(prepared_b.read_models("publications", Publication))
        self.assertTrue(seen_by_b.has_code)
        self.assertEqual(seen_by_b.code_url, "https://github.com/org/repo")
        # group-a's own view of the same document still works too.
        seen_by_a = next(prepared_a.read_models("publications", Publication))
        self.assertEqual(seen_by_a.id, "W1")


if __name__ == "__main__":
    unittest.main()
