"""Bringing the graph back to what the prepared rows describe.

Every test here publishes for real first, then changes the source the way
a repair or a later run changes it, and asks what the graph is now holding
that nothing asks for. Building the "before" by hand would test the
comparison against itself.
"""

import unittest
from unittest.mock import patch

import mongomock

from pauk.graph import prune
from pauk.graph.jsonl_loader import load_prepared_rows
from pauk.graph.load import ENTITY_FILES
from pauk.graph.mutations import merge_nodes
from pauk.graph.overrides import claimed_relationships, record_override, record_relationship_override
from pauk.graph.unmerge import split_person
from pauk.jobs import locks
from pauk.jobs.models import PrunePayload
from pauk.jobs.worker import _prune
from pauk.models import Contribution, GitHubMatchResult, GitHubProfile, Person, Publication, RepoLink, Repository
from pauk.models.processing import ProcessingState, ProcessingStatus
from pauk.pipeline.github_matches import apply_matches, retract_matches
from pauk.settings import Settings
from pauk.storage import PreparedStore
from tests.unit.test_admin_nodes import FakePanelGraph

GROUP = "sample"


def person(pid, name, works=(), **fields):
    return Person(id=pid, openalex_id=pid, name_raw=name, is_itmo=True,
                  authored=[{"publication_id": work, "position": 1} for work in works],
                  **fields)


def repository(rid, url, publications=()):
    return Repository(id=rid, name=rid, url=url, cited_urls=[url],
                      publication_ids=list(publications),
                      processing={"repositories": {"status": "completed", "attempts": 1}})


class PruneTest(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["pauk_test"]
        self.prepared = PreparedStore(self.db, GROUP)
        self.graph = FakePanelGraph()

    def write(self, **entities):
        for entity, rows in entities.items():
            self.prepared.write_models(entity, rows)

    def publish(self):
        load_prepared_rows(self.graph, {
            filename: list(self.prepared.read_rows(entity))
            for entity, filename in ENTITY_FILES.items()})

    def plan(self):
        return prune.plan(self.graph, self.db)

    def people(self):
        return sorted(node_id for label, node_id in self.graph.nodes if label == "Person")

    def links(self, rel_type):
        return sorted((src, tgt) for _s, rel, _t, src, tgt
                      in self.graph.relationships if rel == rel_type)


class NothingToDoTest(PruneTest):
    def test_manual_mention_survives_a_pending_refold_of_the_same_github_repository(self) -> None:
        original = repository("R1", "https://github.com/org/original")
        moved = repository("R2", "https://github.com/org/moved")
        original.github_id = moved.github_id = 1
        self.write(publications=[Publication(id="W1", title="Work")], repositories=[original, moved])
        self.publish()
        work = Publication(id="W1", title="Work", processing={
            stage: {"status": "completed_empty"} for stage in ("code_links", "link_relevance")
        })
        self.write(publications=[work], repo_links=[RepoLink(publication_id="W1")])
        self.graph.nodes["Repository", "R2"].update(merged_ids=["R1"], cited_urls=[original.url])
        triple = ("Publication", "MENTIONS_LINK", "Repository")
        record_relationship_override(self.db, *triple, "W1", original.url, op="link", mention_repository_id="R1")
        self.graph.relationships[*triple, "W1", moved.url] = {"manual_evidence": ["approved"]}
        self.assertEqual(self.plan().edges, {})

    def test_manual_mention_follows_a_repository_rename_in_sync_and_prune(self) -> None:
        old, new = "https://github.com/lab/tool", "https://github.com/lab/moved"
        moved = repository("R1", new)
        moved.cited_urls.append(old)
        other = repository("R2", "https://github.com/lab/other")
        work = Publication(id="W1", title="Work", processing={
            stage: {"status": "completed_empty"} for stage in ("code_links", "link_relevance")
        })
        self.write(publications=[Publication(id="W1", title="Work")], repositories=[moved, other])
        self.publish()
        self.write(publications=[work], repo_links=[RepoLink(publication_id="W1")])
        triple = ("Publication", "MENTIONS_LINK", "Repository")
        self.graph.relationships[(*triple, "W1", new)] = {"manual_evidence": ["quote"]}
        self.graph.relationships[(*triple, "W1", other.url)] = {}
        for label in ("Repository", "LinkCandidate"):
            with self.subTest(label=label):
                self.db.graph_overrides.delete_many({})
                record_relationship_override(self.db, "Publication", "MENTIONS_LINK", label, "W1", old, op="link")
                with (patch.object(self.graph, "sync_mentions_links_batch", create=True, return_value=0) as sync,
                      patch.object(self.graph, "sync_implements_relationships_batch", create=True, return_value=0)):
                    load_prepared_rows(self.graph, {
                        filename: list(self.prepared.read_rows(entity)) for entity, filename in ENTITY_FILES.items()
                    }, claimed_relationships=claimed_relationships(self.db),
                       repository_references=self.graph.fetch_repository_references())
                self.assertIn("R1", sync.call_args.args[0][0][1])
                self.assertNotIn("R2", sync.call_args.args[0][0][1])
                self.assertEqual(self.plan().edges, {triple: [("W1", other.url)]})

    def test_renewed_pdf_approval_blocks_pruning_of_evidence_awaiting_extraction(self) -> None:
        from pauk.graph.overrides import SET
        from pauk.urls import approved_pdf_id

        url, pdf = "https://github.com/lab/tool", "https://publisher.org/work.pdf"
        work = Publication(id="W1", title="Work", mentions_links=[{"target_kind": "repository", "repository_url": url}])
        self.write(publications=[work], repositories=[repository("R1", url, ["W1"])])
        self.publish()
        work = Publication(id="W1", title="Work", processing={
            stage: {"status": "completed_empty"} for stage in ("code_links", "link_relevance")
        })
        self.write(publications=[work], repositories=[repository("R1", url)],
                   repo_links=[RepoLink(publication_id="W1", revoked_pdf_ids=[approved_pdf_id(pdf)])])
        self.assertEqual(self.plan().edges, {
            ("Publication", "MENTIONS_LINK", "Repository"): [("W1", url)],
            ("Repository", "IMPLEMENTS", "Publication"): [("R1", "W1")],
        })
        record_override(self.db, "Publication", "W1", SET, append_fields={"pdf_urls": [pdf]})
        self.assertEqual(self.plan().edges, {})

    def test_preview_keeps_the_older_citation_to_a_reused_address(self):
        old_url = "https://github.com/lab/old"
        new_url = "https://github.com/lab/new"
        old = repository("github_lab_new", new_url, ["W1"])
        old.github_id = 1
        old.cited_urls.append(old_url)
        old.automatic_publication_ids = ["W1"]
        current = repository("github_lab_old", old_url)
        current.github_id = 2
        work = Publication(id="W1", title="Work")
        link = RepoLink(publication_id="W1", links=[{"url": old_url}])
        self.write(publications=[work], repositories=[old], repo_links=[link])
        self.publish()
        self.write(repositories=[old, current])

        self.assertIn(("Publication", "MENTIONS_LINK", "Repository", "W1", new_url), self.graph.relationships)
        self.assertEqual(self.plan().edges, {})

    def test_a_graph_that_matches_its_rows_is_left_alone(self):
        self.write(persons=[person("A1", "Ivan", ["W1"])],
                   publications=[Publication(id="W1", title="One")])
        self.publish()
        plan = self.plan()
        self.assertEqual((plan.nodes, plan.edges), ({}, {}))
        self.assertEqual(plan.total(), 0)

    def test_preview_does_not_apply_a_pending_github_withdrawal(self):
        author = person("A1", "Ivan")
        apply_matches(author, [GitHubMatchResult(
            login="coder42", contributed_to=[Contribution(repository_id="R1", role="owner")])])
        self.write(persons=[author], repositories=[repository("R1", "https://github.com/lab/tool")])
        self.publish()
        retract_matches(author)
        apply_matches(author, [])
        self.write(persons=[author])
        before = dict(self.graph.relationships)

        planned = self.plan()

        self.assertEqual(self.graph.relationships, before)
        self.assertEqual(planned.edges, {("Person", "CONTRIBUTED_TO", "Repository"): [("A1", "R1")]})

    def test_preview_does_not_call_the_graphs_implements_synchronizer(self):
        self.write(publications=[Publication(id="W1", title="Work")],
                   repositories=[repository("R1", "https://github.com/lab/tool", ["W1"])])
        self.publish()
        work = Publication(id="W1", title="Work", processing={"link_relevance": {"status": "completed_empty"}})
        self.write(publications=[work], repositories=[repository("R1", "https://github.com/lab/tool")])
        with patch.object(self.graph, "sync_implements_relationships_batch", create=True,
                          side_effect=AssertionError("graph write")):
            planned = self.plan()
        self.assertEqual(planned.edges, {("Repository", "IMPLEMENTS", "Publication"): [("R1", "W1")]})

    def test_preview_does_not_call_the_graphs_mentions_synchronizer(self):
        url = "https://github.com/lab/tool"
        self.write(publications=[Publication(id="W1", title="Work", mentions_links=[
            {"target_kind": "repository", "repository_url": url}])], repositories=[repository("R1", url)])
        self.publish()
        self.write(publications=[Publication(id="W1", title="Work", processing={
            "code_links": {"status": "completed_empty"}})])
        self.prepared.write_rows("repo_links", [{"publication_id": "W1", "links": []}])
        with patch.object(self.graph, "sync_mentions_links_batch", create=True,
                          side_effect=AssertionError("graph write")):
            planned = self.plan()
        self.assertEqual(planned.edges, {("Publication", "MENTIONS_LINK", "Repository"): [("W1", url)]})

    def test_pending_reassessment_preserves_a_candidate_and_its_edge(self):
        url = "https://github.com/lab/candidate"
        work = Publication(id="W1", title="Work")
        row = RepoLink(publication_id="W1", links=[{"url": url, "classification_status": "classified"}])
        self.write(publications=[work], repo_links=[row])
        self.publish()
        triple = ("Publication", "MENTIONS_LINK", "LinkCandidate")
        self.assertIn((*triple, "W1", url), self.graph.relationships)

        row.links.clear()
        work.processing["code_links"] = ProcessingState(status=ProcessingStatus.COMPLETED_EMPTY)
        work.processing["link_relevance"] = ProcessingState()
        self.write(publications=[work], repo_links=[row])
        pending = self.plan()
        self.assertEqual((pending.nodes, pending.edges), ({}, {}))

        record_relationship_override(self.db, *triple, "W1", url)
        explicit = self.plan()
        self.assertEqual(explicit.edges, {triple: [("W1", url)]})
        self.assertEqual(explicit.nodes, {"LinkCandidate": [url]})

    def test_pending_reassessment_preserves_a_repository_after_its_prepared_row_is_removed(self):
        url = "https://github.com/lab/tool"
        work = Publication(id="W1", title="Work")
        row = RepoLink(publication_id="W1", links=[{"url": url, "is_relevant": True}])
        repo = repository("R1", url, ["W1"])
        repo.automatic_publication_ids = ["W1"]
        self.write(publications=[work], repositories=[repo], repo_links=[row])
        self.publish()
        mention = ("Publication", "MENTIONS_LINK", "Repository")
        implementation = ("Repository", "IMPLEMENTS", "Publication")
        self.assertIn((*mention, "W1", url), self.graph.relationships)
        self.assertIn((*implementation, "R1", "W1"), self.graph.relationships)

        work.invalidate_link_relevance()
        row.links.clear()
        self.write(publications=[work], repositories=[], repo_links=[row])
        pending = self.plan()
        self.assertEqual((pending.nodes, pending.edges), ({}, {}))
        self.assertEqual(prune.apply(self.graph, pending), {"pruned_relationships": 0, "pruned_nodes": 0})

        survivor = Publication(id="W2", title="Work", merged_ids=["W1"], processing=work.processing)
        self.write(publications=[survivor], repo_links=[RepoLink(publication_id="W2")])
        pending_fold = self.plan()
        self.assertEqual((pending_fold.nodes, pending_fold.edges), ({}, {}))

        record_override(self.db, "Repository", "R1", "delete", {}, actor="user:roman")
        explicit = self.plan()
        self.assertEqual(explicit.edges, {mention: [("W1", url)], implementation: [("R1", "W1")]})
        self.assertEqual(explicit.nodes, {"Repository": ["R1"]})

    def test_preview_keeps_legacy_address_history_that_survives_only_in_the_graph(self):
        cited, moved = "https://github.com/lab/tool", "https://github.com/lab/moved"
        former = repository("R1", moved)
        former.github_id = 1
        former.cited_urls.append(cited)
        self.write(publications=[Publication(id="W1", title="Work")], repositories=[former], repo_links=[
            RepoLink(publication_id="W1", links=[{"url": cited, "availability": "available"}]),
        ])
        self.publish()
        self.assertIn(("Publication", "MENTIONS_LINK", "Repository", "W1", moved), self.graph.relationships)

        occupant = repository("R2", cited)
        occupant.github_id = 2
        self.write(repositories=[occupant])
        pending = self.plan()
        self.assertEqual((pending.nodes, pending.edges), ({}, {}))

    def test_preview_refuses_to_forward_an_unknown_write(self):
        with self.assertRaises(AttributeError):
            prune._WouldWrite(self.graph).delete_nodes_batch("Person", ["A1"])

    def test_a_manual_claim_on_an_alias_is_kept_after_a_withdrawal(self):
        author = person("A1", "Ivan")
        apply_matches(author, [GitHubMatchResult(
            login="coder42", contributed_to=[Contribution(repository_id="R1", role="owner")])])
        survivor = person("A3", "Ivan")
        self.write(persons=[author, survivor], repositories=[repository("R1", "https://github.com/lab/tool")])
        self.publish()
        record_relationship_override(self.db, "Person", "CONTRIBUTED_TO", "Repository", "A1", "R1", op="link")
        merge_nodes(self.graph, "Person", "A1", "A3")
        retract_matches(author)
        apply_matches(author, [])
        self.write(persons=[author, survivor])

        planned = self.plan()

        self.assertEqual(planned.edges, {})
        self.assertEqual(planned.kept_by_hand, 1)
        self.assertEqual(self.links("CONTRIBUTED_TO"), [("A3", "R1")])


class GraphOwnedTest(PruneTest):
    def test_a_version_link_no_row_asks_for_is_kept(self):
        # `pauk versions link` writes IS_VERSION from the graph itself; a
        # publish never would, and that is not staleness.
        self.write(publications=[Publication(id="W1", title="One"), Publication(id="W2", title="Two")])
        self.publish()
        self.graph.upsert_relationships_batch("Publication", "Publication", "IS_VERSION",
                                              [("W1", "W2", {"bucket": "STRONG_FUZZY"})])
        self.assertEqual(self.links("IS_VERSION"), [("W1", "W2")])
        self.assertEqual(self.plan().total(), 0)


class RetractedClaimTest(PruneTest):
    """A claim a repair took away leaves a record to prune."""

    def setUp(self):
        super().setUp()
        self.write(publications=[Publication(id="W1", title="One")],
                   repositories=[repository("R1", "https://github.com/x/r", ["W1"])])
        self.publish()

    def test_the_link_is_there_to_begin_with(self):
        self.assertEqual(self.links("IMPLEMENTS"), [("R1", "W1")])

    def test_dropping_it_from_the_row_makes_it_stale(self):
        self.write(repositories=[repository("R1", "https://github.com/x/r")])
        plan = self.plan()
        self.assertEqual(plan.edges,
                         {("Repository", "IMPLEMENTS", "Publication"): [("R1", "W1")]})
        self.assertEqual(plan.nodes, {})

    def test_and_applying_removes_it(self):
        self.write(repositories=[repository("R1", "https://github.com/x/r")])
        result = prune.apply(self.graph, self.plan())
        self.assertEqual(result["pruned_relationships"], 1)
        self.assertEqual(self.links("IMPLEMENTS"), [])
        # The repository itself stays: its row is still there.
        self.assertIn(("Repository", "R1"), self.graph.nodes)

    def test_a_publish_alone_would_not_have(self):
        # What makes the prune necessary rather than a nicety.
        self.write(repositories=[repository("R1", "https://github.com/x/r")])
        self.publish()
        self.assertEqual(self.links("IMPLEMENTS"), [("R1", "W1")])


class DeletedRowTest(PruneTest):
    """A record no group claims any more is deleted from Mongo, not the graph."""

    def setUp(self):
        super().setUp()
        self.write(github_profiles=[
            GitHubProfile(id="G1", login="one"), GitHubProfile(id="G2", login="two")])
        self.publish()

    def test_the_record_left_behind_is_found(self):
        self.write(github_profiles=[GitHubProfile(id="G1", login="one")])
        self.assertEqual(self.plan().nodes, {"GitHubProfile": ["G2"]})

    def test_and_removed(self):
        self.write(github_profiles=[GitHubProfile(id="G1", login="one")])
        prune.apply(self.graph, self.plan())
        self.assertEqual(sorted(node_id for label, node_id in self.graph.nodes
                                if label == "GitHubProfile"), ["G1"])


class HandMadeTest(PruneTest):
    """What a person added is not a leftover, and the claim is how it says so."""

    def setUp(self):
        super().setUp()
        self.write(persons=[person("A1", "Ivan")],
                   publications=[Publication(id="W1", title="One")])
        self.publish()

    def test_a_record_somebody_claimed_is_kept(self):
        self.graph.add("Person", "A9", name_ru="Заведён вручную")
        record_override(self.db, "Person", "A9", "create", {"name_ru": "Заведён вручную"},
                        actor="user:roman")
        plan = self.plan()
        self.assertEqual(plan.nodes, {})
        self.assertEqual(plan.kept_by_hand, 1)

    def test_the_same_record_unclaimed_is_a_leftover(self):
        # The claim is doing the work, not the shape of the record.
        self.graph.add("Person", "A9", name_ru="Ниоткуда")
        self.assertEqual(self.plan().nodes, {"Person": ["A9"]})

    def test_a_link_somebody_claimed_is_kept(self):
        self.graph.relationships[("Person", "AUTHORED", "Publication", "A1", "W1")] = {}
        record_relationship_override(self.db, "Person", "AUTHORED", "Publication", "A1", "W1",
                                     op="link", actor="user:roman")
        plan = self.plan()
        self.assertEqual(plan.edges, {})
        self.assertEqual(plan.kept_by_hand, 1)

    def test_the_same_link_unclaimed_is_a_leftover(self):
        self.graph.relationships[("Person", "AUTHORED", "Publication", "A1", "W1")] = {}
        self.assertEqual(self.plan().edges,
                         {("Person", "AUTHORED", "Publication"): [("A1", "W1")]})

    def test_an_edited_record_is_kept_too(self):
        # Editing a field of a record no row explains says the same thing
        # about it as creating it did.
        self.graph.add("Person", "A9", name_ru="Правленый")
        record_override(self.db, "Person", "A9", "set", {"name_ru": "Правленый"},
                        actor="user:roman")
        self.assertEqual(self.plan().nodes, {})


class FoldedRecordTest(PruneTest):
    """A record folded into another one is moved, not dropped."""

    def test_a_row_folded_by_the_stage_is_left_to_the_publish(self):
        # The stage deletes the row it folds and writes the id onto the
        # survivor. Until the next publish the node is still there, and
        # deleting it would take its work with it instead of moving it.
        self.write(persons=[person("A1", "Ivan", ["W1"]), person("A2", "I. S.", ["W2"])],
                   publications=[Publication(id="W1", title="One"),
                                 Publication(id="W2", title="Two")])
        self.publish()
        self.write(persons=[person("A1", "Ivan", ["W1"], merged_ids=["A2"])])
        plan = self.plan()
        self.assertEqual(plan.nodes, {})
        self.assertEqual(plan.folding, 1)

    def test_and_the_publish_does_move_it(self):
        self.write(persons=[person("A1", "Ivan", ["W1"]), person("A2", "I. S.", ["W2"])],
                   publications=[Publication(id="W1", title="One"),
                                 Publication(id="W2", title="Two")])
        self.publish()
        self.write(persons=[person("A1", "Ivan", ["W1"], merged_ids=["A2"])])
        self.publish()
        self.assertEqual(self.people(), ["A1"])
        self.assertEqual(self.links("AUTHORED"), [("A1", "W1"), ("A1", "W2")])

    def test_a_pair_folded_in_the_graph_leaves_no_leftover(self):
        # Both rows are still there, one node is gone. Nothing to prune,
        # and in particular the survivor is not called stale.
        self.write(persons=[person("A1", "Ivan", ["W1"]), person("A2", "I. S.", ["W2"])],
                   publications=[Publication(id="W1", title="One"),
                                 Publication(id="W2", title="Two")])
        self.publish()
        merge_nodes(self.graph, "Person", "A2", "A1")
        plan = self.plan()
        self.assertEqual(plan.nodes, {})
        # A1 now owns A2's work, which no row of A1 asks for - but A2's row
        # does, and the loader moves it there on every publish.
        self.assertEqual(plan.edges, {})


class SkippedRowTest(PruneTest):
    """A row the loader passes over is not a row that stopped existing."""

    def test_a_repository_whose_enrichment_failed_is_kept(self):
        self.write(repositories=[repository("R1", "https://github.com/x/r")])
        self.publish()
        failed = Repository(
            id="R1", name="R1", url="https://github.com/x/r",
            cited_urls=["https://github.com/x/r"],
            processing={"repositories": {"status": "failed", "attempts": 3}})
        self.write(repositories=[failed])
        self.assertEqual(self.plan().nodes, {})


class UnlinkedByHandTest(PruneTest):
    """An edge somebody removed is already gone, and stays accounted for."""

    def test_a_tombstoned_edge_is_not_reported_twice(self):
        self.write(persons=[person("A1", "Ivan", ["W1"])],
                   publications=[Publication(id="W1", title="One")])
        self.publish()
        record_relationship_override(self.db, "Person", "AUTHORED", "Publication", "A1", "W1",
                                     actor="user:roman")
        self.graph.relationships.pop(("Person", "AUTHORED", "Publication", "A1", "W1"))
        self.assertEqual(self.plan().edges, {})


class AfterAnUndoneMergeTest(PruneTest):
    """The two graph-wide operations have to agree about the same records.

    Taking a fold apart rebuilds a record from its prepared row, and the
    prune removes records no prepared row explains. If they disagreed, one
    would undo the other every time both ran.
    """

    def setUp(self):
        super().setUp()
        self.write(persons=[person("A1", "Ivan", ["W1"]), person("A2", "I. S.", ["W2"])],
                   publications=[Publication(id="W1", title="One"),
                                 Publication(id="W2", title="Two")])
        self.publish()
        merge_nodes(self.graph, "Person", "A2", "A1")
        split_person(self.graph, self.db, ["A1", "A2"])

    def test_the_record_that_came_back_is_not_a_leftover(self):
        plan = self.plan()
        self.assertEqual(plan.nodes, {})
        self.assertEqual(plan.edges, {})

    def test_and_its_work_came_back_with_it(self):
        self.assertEqual(self.links("AUTHORED"), [("A1", "W1"), ("A2", "W2")])


class PruneAsAJobTest(PruneTest):
    """The step the panel schedules. Counting and removing are one run."""

    def setUp(self):
        super().setUp()
        self.write(github_profiles=[GitHubProfile(id="G1", login="one"),
                                    GitHubProfile(id="G2", login="two")])
        self.publish()
        self.write(github_profiles=[GitHubProfile(id="G1", login="one")])
        self.told = []

    def run_step(self, apply):
        with patch("pauk.graph.audit.audited_client", return_value=self.graph):
            return _prune(Settings(), self.db, PrunePayload(apply=apply),
                          lambda: False, lambda step, *_: self.told.append(step))

    def profiles(self):
        return sorted(node_id for label, node_id in self.graph.nodes
                      if label == "GitHubProfile")

    def test_counting_changes_nothing(self):
        result = self.run_step(apply=False)
        self.assertEqual(result["prune_nodes"], 1)
        self.assertNotIn("pruned_nodes", result)
        self.assertEqual(self.profiles(), ["G1", "G2"])

    def test_applying_removes_what_it_counted(self):
        result = self.run_step(apply=True)
        self.assertEqual((result["prune_nodes"], result["pruned_nodes"]), (1, 1))
        self.assertEqual(self.profiles(), ["G1"])

    def test_it_says_what_it_is_doing(self):
        self.run_step(apply=True)
        self.assertEqual(self.told, ["сверка графа с источником", "чистка графа"])

    def test_a_run_that_only_counts_says_so_by_saying_less(self):
        self.run_step(apply=False)
        self.assertEqual(self.told, ["сверка графа с источником"])

    def test_it_waits_for_whoever_else_is_writing_the_graph(self):
        # It deletes nodes and edges. A publish writing at the same time
        # would be comparing against rows this one is about to act on, so
        # the two take turns rather than overlap.
        with locks.held(self.db, "graph", owner="another-process"), \
                self.assertRaises(locks.Busy):
            self.run_step(apply=False)
        self.assertEqual(self.profiles(), ["G1", "G2"])

    def test_and_gives_it_back_afterwards(self):
        self.run_step(apply=True)
        self.assertEqual(locks.taken(self.db), set())
