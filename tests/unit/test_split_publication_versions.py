"""Source-based repair of legacy PublicationVersion records with distinct DOIs."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import mongomock
import pymupdf
from mongomock.gridfs import enable_gridfs_integration

from pauk.graph import version_split as split
from pauk.graph.overrides import LINK, record_relationship_override
from pauk.graph.publication_repair import apply_graph_repair
from pauk.models import CodeLink, Person, Publication, RepoLink, Repository
from pauk.models.processing import ProcessingState, ProcessingStatus
from pauk.models.relations import Authorship
from pauk.pipeline.publication_repair import _save_change, _stage_repositories, apply_prepared_changes
from pauk.settings import Settings
from pauk.storage import PreparedStore, RawStore
from pauk.storage.pdf import PdfStore
from pauk.storage.publication_text import TEXT_BUCKET, PublicationTextStore
from tests.support.recording_graph import RecordingNeo4jClient

TITLE = "Deep learning for spider web classification"


def entry(work_id, doi, *authors, journal=None, title=TITLE):
    return {"openalex_id": work_id, "title": title, "doi": doi, "journal": journal,
            "authors": [{"person_id": person} for person in authors]}


class PlanSplitsTest(unittest.TestCase):
    canonical = {"id": "W2", "doi": "10.3390/s1", "type": "article", "title": TITLE}

    def plan(self, *entries, raw=None):
        raw = raw or {}
        return split.plan_splits(self.canonical, [entry("W2", "10.3390/s1", "P1"), *entries],
                                 [e["openalex_id"] for e in entries], lambda work_id: raw.get(work_id))

    def test_a_second_doi_with_a_bucket_is_taken_apart(self):
        (found,) = self.plan(entry("W1", "10.48550/arxiv.1", "P1", "P2"),
                             raw={"W1": ({"type": "preprint"}, "q1"), "W2": ({}, "q2")})
        self.assertEqual((found["id"], found["bucket"]), ("W1", "MISSED_BY_NORM"))
        self.assertEqual(found["lone_authors"], ["P2"])
        self.assertEqual(found["groups"], ["q1", "q2"])

    def test_same_doi_or_no_doi_stays_folded(self):
        self.assertEqual(self.plan(entry("W1", "https://doi.org/10.3390/S1"), entry("W3", None)), [])

    def test_distinct_doi_is_split_even_without_a_version_candidate_bucket(self):
        (found,) = self.plan(entry("W1", "10.1/x", title="Introduction"), raw={"W1": ({}, "q1")})
        self.assertEqual(found["id"], "W1")
        self.assertIsNone(found["bucket"])

    def test_missing_raw_is_reported_for_preflight_instead_of_silently_skipped(self):
        (found,) = self.plan(entry("W1", "10.48550/arxiv.1", "P1", "P2"))
        self.assertEqual(found["id"], "W1")
        self.assertEqual(found["groups"], [])

    def test_serialized_merged_ids_are_rejected_instead_of_iterating_characters(self):
        with self.assertRaisesRegex(split.CannotRebuild, "merged_ids must be an array"):
            split.plan_splits(self.canonical, [entry("W1", "10.1/x")], "['W1']", lambda _: None)

    def test_without_the_survivors_own_entry_no_authorship_is_taken(self):
        (found,) = split.plan_splits(
            {**self.canonical, "authors": [{"person_id": "P1"}, {"person_id": "P2"}]},
            [entry("W1", "10.48550/arxiv.1", "P1", "P2")], ["W1"],
            lambda work_id: ({"type": "preprint"}, "q1"))
        self.assertEqual(found["lone_authors"], [])
        self.assertFalse(found["survivor_authors_known"])


class ApplyTest(unittest.TestCase):
    preprint = "https://github.com/lab/preprint"
    article = "https://github.com/lab/article"
    shared = "https://github.com/lab/shared"
    curated = "https://github.com/lab/curated"

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.report_path = Path(folder.name) / "report.json"
        self.config = Settings(
            data_dir=self.report_path.parent, pdf_crawler_url="",
            llm_provider="cloudru", link_relevance_provider="", cloudru_api_key="synthetic-test-key",
        )
        static = self.report_path.parent / "static"
        static.mkdir()
        (static / "departments.jsonl").write_text("\n".join(json.dumps({
            "id": f"dept-{number}", "name_en": f"Affiliation of A{number}",
        }) for number in (1, 2, 9)))
        self.mongo = mongomock.MongoClient()
        self.db = self.mongo.db
        self.graph = RecordingNeo4jClient()
        self.raw = RawStore(self.db, "old")
        self.prepared = PreparedStore(self.db, "old")
        self.report = {"mongo": [{"survivor": "W2", "id": "W1"}],
                       "graph": [{"survivor": "W2", "id": "W1"}], "source_db": self.db.name}

    def add_work(self, work_id, doi, author, links, *, preprint=False):
        url = f"https://example.org/{work_id}.pdf"
        kind = "preprint" if preprint else "article"
        self.raw.append("openalex_works", {
            "id": f"https://openalex.org/{work_id}", "title": TITLE,
            "doi": doi, "type": kind, "publication_date": "2024-01-01",
            "primary_location": {"pdf_url": url},
            "locations": [{"pdf_url": url}],
            "authorships": [{
                "author": {"id": f"https://openalex.org/{author}", "display_name": f"Author {author}"},
                "raw_affiliation_strings": [f"Affiliation of {author}"],
                "institutions": [{"ror": "https://ror.org/04txgxn49"}],
            }],
        }, {})
        with pymupdf.open() as pdf:
            page = pdf.new_page()
            page.insert_text((60, 60), "\n".join(links) or "No code links here")
            return url, pdf.tobytes()

    def seed(self, already_split):
        pdfs = dict([
            self.add_work("W1", "10.48550/arxiv.1", "A1", [self.preprint, self.shared], preprint=True),
            self.add_work("W2", "10.3390/s1", "A2", [self.article, self.shared]),
            self.add_work("W9", "10.3390/s1", "A9", []),
        ])
        pub = Publication(id="W2", title=TITLE, doi="10.3390/s1", has_code=True, code_url=self.preprint,
                          pdf_urls=["https://example.org/W1.pdf"], merged_ids=["W9"] if already_split else ["W1", "W9"])
        self.prepared.upsert_models("publications", [pub])
        self.prepared.upsert_models("repo_links", [RepoLink(publication_id="W2", links=[
            CodeLink(url=self.preprint, is_relevant=True), CodeLink(url=self.shared, is_relevant=True),
        ])])
        self.prepared.upsert_models("persons", [Person(id="A1", is_itmo=False, authored=[
            Authorship(publication_id="W2", is_corresponding=True), Authorship(publication_id="W7"),
        ])])
        for url in (self.preprint, self.article, self.shared, self.curated):
            name = url.rsplit("/", 1)[-1]
            repo_id = f"github_lab_{name}"
            claims = ["W2", "W7"] if url == self.preprint else ["W2"]
            self.prepared.upsert_models("repositories", [Repository(
                id=repo_id, url=url, name=name, publication_ids=claims,
                automatic_publication_ids=["W2"] if url in {self.preprint, self.shared} else [],
                processing={"repositories": ProcessingState(status=ProcessingStatus.COMPLETED)},
            )])
            self.graph.nodes["Repository"][repo_id] = {"url": url}
        self.graph.nodes["Publication"]["W2"] = {
            "title": TITLE, "doi": "10.3390/s1", "code_url": self.preprint, "merged_ids": pub.merged_ids,
        }
        if already_split:
            self.prepared.upsert_models("repo_links", [RepoLink(publication_id="W2", links=[])])
            self.prepared.upsert_models("publications", [pub.model_copy(update={"code_url": None})])
        self.graph.nodes["Publication"]["W3"] = {"title": "A separate work"}
        self.graph.edges["Publication", "IS_VERSION", "Publication", "W2", "W3"] = {}
        record_relationship_override(self.db, "Publication", "IS_VERSION", "Publication",
                                     "W1", "W3", LINK)
        self.graph.nodes["Person"]["A1"] = {"is_itmo": False}
        self.graph.edges["Person", "AUTHORED", "Publication", "A1", "W2"] = {"is_corresponding": True}
        self.graph.edges["Repository", "IMPLEMENTS", "Publication", "github_lab_preprint", "W2"] = {}
        self.graph.edges["Publication", "MENTIONS_LINK", "Repository", "W2", self.preprint] = {
            "pdf_id": ["W1"],
        }
        self.graph.edges["Publication", "MENTIONS_LINK", "Repository", "W2", self.curated] = {}
        record_relationship_override(self.db, "Publication", "MENTIONS_LINK", "Repository",
                                     "W2", self.curated, LINK)
        return pdfs

    def repair(self, *, already_split, fail_graph=False):
        pdfs = self.seed(already_split)
        config = self.config
        cache = PdfStore(self.db, config.pdf_dir)
        cache.save("W2", pdfs["https://example.org/W1.pdf"])
        with patch(
            "pauk.pipeline.stages.code_links.HttpClient"
        ) as http, patch("pauk.pipeline.stages.link_relevance.llm_client") as llm:
            http.return_value.get_bytes.side_effect = lambda url, **kwargs: pdfs[url]
            llm.return_value.model = config.llm_model
            llm.return_value.chat_json.return_value = {"is_authors_artifact": True, "confidence": 0.99}
            llm.return_value.last_response = None
            llm.return_value.last_usage = None
            if fail_graph:
                with patch.object(split, "apply_graph_repair", side_effect=RuntimeError("Neo4j down")):
                    self.assertEqual(split._repair(self.mongo, self.db, self.graph, self.report, self.report_path, self.config), 1)
                self.assertEqual(self.report["progress"]["W2"]["status"], "prepared")
                self.report = json.loads(self.report_path.read_text())
            source = self.report_path.with_name("plan.json")
            source.write_text(json.dumps(self.report))
            with patch.object(split, "audited_client", return_value=self.graph):
                result = split.run_version_split(
                    config, self.db, apply=True, from_report=source, report_path=self.report_path,
                )
            self.assertEqual((result["split_completed"], result["split_failed"]), (1, 0))
            self.report = json.loads(self.report_path.read_text())
            self.assertEqual(http.return_value.get_bytes.call_count, 2)
        self.assertEqual(self.report["progress"]["W2"]["status"], "done")
        self.assertEqual(cache.read("W2"), pdfs["https://example.org/W2.pdf"])

    def assert_rebuilt(self):
        article = self.db.publications.find_one("W2")
        self.assertEqual(article["merged_ids"], ["W9"])
        self.assertEqual(set(article["department_ids"]), {"dept-2", "dept-9"})
        self.assertIn(("Publication", "PRODUCED_BY", "Department", "W1", "dept-1"), self.graph.edges)
        self.assertEqual(set(json.loads(article["code_url"])), {self.article, self.shared})
        self.assertNotIn(self.preprint, article["full_text"])
        self.assertEqual(set(self.db.repositories.find_one("github_lab_preprint")["publication_ids"]), {"W1", "W7"})
        self.assertEqual(set(self.db.repositories.find_one("github_lab_shared")["publication_ids"]), {"W1", "W2"})
        self.assertEqual(self.db.repositories.find_one("github_lab_curated")["publication_ids"], ["W2"])
        self.assertEqual({a["publication_id"] for a in self.db.persons.find_one("A1")["authored"]}, {"W1", "W7"})
        self.assertEqual(self.db.persons.find_one("A9")["authored"][0]["publication_id"], "W2")
        self.assertNotIn(("Person", "AUTHORED", "Publication", "A1", "W2"), self.graph.edges)
        self.assertNotIn(("Repository", "IMPLEMENTS", "Publication", "github_lab_preprint", "W2"), self.graph.edges)
        self.assertIn(("Publication", "MENTIONS_LINK", "Repository", "W2", self.curated), self.graph.edges)
        self.assertIn(("Publication", "IS_VERSION", "Publication", "W1", "W3"), self.graph.edges)
        self.assertNotIn(("Publication", "IS_VERSION", "Publication", "W2", "W3"), self.graph.edges)
        article_mention = self.graph.edges["Publication", "MENTIONS_LINK", "Repository", "W2", self.article]
        self.assertEqual(article_mention["pdf_id"], ["openalex:W2"])
        self.assertEqual(self.graph.fetch_canonical_id("Publication", "W9"), "W2")
        self.assertIsNone(self.graph.fetch_canonical_id("Publication", "W1"))

    def test_rebuilds_mongo_and_graph_from_version_specific_sources(self):
        self.repair(already_split=False)
        self.assert_rebuilt()

    def test_missing_source_keeps_the_original_fold_and_repository_claim(self):
        self.seed(already_split=False)
        self.db.raw.delete_one({"payload.id": "https://openalex.org/W9"})
        self.assertEqual(split._repair(self.mongo, self.db, self.graph, self.report, self.report_path, self.config), 1)
        self.assertIn("W9", self.report["progress"]["W2"]["error"])
        self.assertEqual(self.db.publications.find_one("W2")["merged_ids"], ["W1", "W9"])
        self.assertEqual(self.db.repositories.find_one("github_lab_preprint")["publication_ids"], ["W2", "W7"])

    def test_resumed_split_keeps_gridfs_text_after_staging_database_is_dropped(self):
        enable_gridfs_integration()
        with (
            patch("pauk.storage.publication_text.INLINE_TEXT_BYTES", 16),
            patch("pauk.storage.publication_text.PREVIEW_TEXT_BYTES", 8),
        ):
            self.repair(already_split=False, fail_graph=True)
        texts = PublicationTextStore(self.db)
        self.assertEqual(self.db[f"{TEXT_BUCKET}.files"].count_documents({}), 2)
        for key, url in (("W1", self.preprint), ("W2", self.article)):
            pub = Publication.model_validate(self.db.publications.find_one(key))
            self.assertIsNotNone(pub.full_text_ref)
            self.assertNotIn(url, pub.full_text)
            self.assertIn(url, texts.read(pub))

    def test_resumes_after_mongo_and_repairs_already_detached_rows(self):
        self.repair(already_split=True, fail_graph=True)
        self.assert_rebuilt()
        before = self.db.publications.find_one("W2")["_version"]
        self.assertEqual(split._repair(self.mongo, self.db, self.graph, self.report, self.report_path, self.config), 0)
        self.assertEqual(self.db.publications.find_one("W2")["_version"], before)

    def test_graph_repair_releases_urls_in_dependency_order_and_can_repeat(self):
        scratch = self.mongo.scratch
        self.graph.upsert_nodes_batch("Repository", [
            ("A", {"url": self.preprint, "github_id": 1}),
            ("B", {"url": self.article, "github_id": 2}),
        ])
        for key, url, identity in (("A", self.article, 1), ("B", self.shared, 2)):
            _save_change(scratch, "repositories", {
                "id": key, "name": key, "url": url, "github_id": identity, "keep_id_on_rename": True,
            }, None, {self.prepared.group})
        write = self.graph.upsert_nodes_batch

        def check_unique(labels, nodes):
            if labels == "Repository":
                for key, props in nodes:
                    self.assertFalse(any(row["url"] == props["url"] for other, row
                                         in self.graph.nodes["Repository"].items() if other != key))
            write(labels, nodes)

        self.graph.upsert_nodes_batch = check_unique
        apply_graph_repair(self.graph, self.db, scratch, set(), {}, (), (), {})
        apply_graph_repair(self.graph, self.db, scratch, set(), {}, (), (), {})
        self.assertEqual(self.graph.nodes["Repository"]["A"]["url"], self.article)
        self.assertEqual(self.graph.nodes["Repository"]["B"]["url"], self.shared)

    def test_blocked_url_move_refuses_to_write_any_graph_nodes(self):
        scratch = self.mongo.scratch
        self.graph.upsert_nodes_batch("Repository", [
            ("A", {"url": self.preprint, "github_id": 1}),
            ("B", {"url": self.article, "github_id": 2}),
        ])
        for key, url, identity in (("A", self.article, 1), ("B", self.preprint, 2)):
            _save_change(scratch, "repositories", {
                "id": key, "name": key, "url": url, "github_id": identity, "keep_id_on_rename": True,
            }, None, {self.prepared.group})
        _save_change(scratch, "publications", {"id": "W1", "title": "Article"}, None, {self.prepared.group})

        with self.assertRaisesRegex(ValueError, "Blocked repository URL moves: A, B"):
            apply_graph_repair(self.graph, self.db, scratch, {"W1"}, {}, (), (), {})

        self.assertEqual(self.graph.nodes["Repository"]["A"]["url"], self.preprint)
        self.assertEqual(self.graph.nodes["Repository"]["B"]["url"], self.article)
        self.assertNotIn("W1", self.graph.nodes["Publication"])

    @patch("pauk.pipeline.stages.repositories.GitHubClient")
    def test_repairs_each_citation_to_the_github_id_recorded_for_its_publication(self, github):
        cited, moved = self.article, self.preprint
        old_id, current_id = "github_lab_article", "github-id:2"
        completed = {"repositories": ProcessingState(status=ProcessingStatus.COMPLETED)}
        former = Repository(id=old_id, url=moved, name="preprint", owner_login="lab", github_id=1,
                            keep_id_on_rename=True, cited_urls=[cited], processing=completed)
        current = Repository(id=current_id, url=cited, name="article", owner_login="lab", github_id=2,
                              processing=completed)
        self.prepared.upsert_models("repositories", [former, current])
        scratch = self.mongo.scratch
        prepared = PreparedStore(scratch, "repair")
        raw = RawStore(scratch, prepared.group)
        self.graph.upsert_nodes_batch("Repository", [
            (old_id, {"url": cited, "github_id": 1}),
        ])
        links = [RepoLink(publication_id=key, links=[CodeLink(
            url=cited, is_relevant=True, repository_github_id=identity,
        )]) for key, identity in (("W1", 1), ("W2", 2))]
        pubs = [Publication(id=link.publication_id, title=link.publication_id) for link in links]
        prepared.upsert_models("publications", pubs)
        prepared.upsert_models("repo_links", [RepoLink(publication_id=row.publication_id, links=[CodeLink(
            url=cited, is_relevant=True,
        )]) for row in links])
        groups = {pub.id: {self.prepared.group} for pub in pubs}
        _stage_repositories(self.db, scratch, prepared, raw, Settings(),
                            {pub.id: {cited} for pub in pubs}, groups, {},
                            old_links={row.publication_id: row.model_dump() for row in links})
        github.return_value.get_repository.assert_not_called()
        rebuilt = list(prepared.read_models("repo_links", RepoLink))
        self.assertEqual({row.publication_id: row.links[0].repository_github_id for row in rebuilt}, {"W1": 1, "W2": 2})
        for entity, rows in (("publications", pubs), ("repo_links", rebuilt)):
            for row in rows:
                _save_change(scratch, entity, row.model_dump(mode="json", by_alias=True), None, {self.prepared.group})

        apply_prepared_changes(self.db, scratch)
        apply_graph_repair(self.graph, self.db, scratch, set(groups), {}, (), (), {})
        apply_graph_repair(self.graph, self.db, scratch, set(groups), {}, (), (), {})
        self.assertEqual(self.db.repositories.find_one(old_id)["automatic_publication_ids"], ["W1"])
        self.assertEqual(self.db.repositories.find_one(current_id)["automatic_publication_ids"], ["W2"])
        self.assertEqual(self.graph.edge_pairs("IMPLEMENTS"), {(old_id, "W1"), (current_id, "W2")})
        self.assertEqual(self.graph.edge_pairs("MENTIONS_LINK"), {("W1", moved), ("W2", cited)})


if __name__ == "__main__":
    unittest.main()
