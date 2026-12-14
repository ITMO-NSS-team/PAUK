import unittest

from pauk.graph.client import _merge_mention_occurrences
from pauk.graph.jsonl_loader import (
    _current_mention_assessments,
    _positive_link_state,
    _repository_url_indexes,
    _source_pair_sets,
    extract_repo_links,
)
from pauk.graph.mention_assessments import ASSESSMENTS, positive_source_state, read_assessments, withdraw_assessments
from pauk.urls import repository_citation


class MentionAssessmentTest(unittest.TestCase):
    URL = "https://github.com/org/shared"
    REVIEWED = "approved-withdrawn"
    NATIVE = "native-pdf"

    def test_withdrawal_invalidates_a_joint_assessment_in_prepared_and_graph_data(self) -> None:
        link, props = self._classify("W2", [self.REVIEWED, self.NATIVE])

        self.assertEqual(_positive_link_state(link, {self.REVIEWED}), (True, False))
        self.assertEqual(positive_source_state(read_assessments(props), {self.REVIEWED}), (True, False))
        updates = withdraw_assessments(props, {self.REVIEWED}, False)
        self.assertEqual(updates["source_relevance"], ["unknown", "unknown"])
        self.assertIsNone(updates["is_relevant"])
        self.assertEqual(updates[ASSESSMENTS], [])

    def test_fold_keeps_independent_assessments_of_the_same_occurrence(self) -> None:
        _, joint = self._classify("W2", [self.REVIEWED, self.NATIVE])
        _, independent = self._classify("W1", [self.NATIVE])
        combined = {**joint, **_merge_mention_occurrences([joint, independent])}

        self.assertEqual(combined["pdf_id"], [self.REVIEWED, self.NATIVE])
        self.assertEqual(positive_source_state(read_assessments(combined), {self.REVIEWED}), (True, True))
        updates = withdraw_assessments(combined, {self.REVIEWED}, False)
        self.assertEqual(updates["source_relevance"], ["unknown", "positive"])
        self.assertNotIn("is_relevant", updates)

    def test_new_assessment_replaces_the_prior_assessment_of_the_same_version(self) -> None:
        _, prior = self._classify("W2", [self.REVIEWED, self.NATIVE], finished_at="2026-12-01T10:00:00Z")
        _, latest = self._classify("W2", [self.NATIVE], finished_at="2026-12-02T10:00:00Z", relevant=False)

        combined = {**latest, **_merge_mention_occurrences([latest, prior])}
        assessments = read_assessments(combined)
        self.assertEqual([(item.verdict, item.pdf_ids) for item in assessments], [("rejected", (self.NATIVE,))])
        updates = withdraw_assessments(combined, {self.REVIEWED}, False)
        self.assertEqual(updates["source_relevance"], ["rejected", "unknown"])

    def test_repository_fold_keeps_distinct_citations_from_one_version(self) -> None:
        timestamp = "2026-12-01T10:00:00Z"
        _, revoked = self._classify("W2", [self.REVIEWED], finished_at=timestamp,
                                    url="https://github.com/org/shared-old")
        _, independent = self._classify("W2", [self.NATIVE], finished_at=timestamp,
                                        url="https://github.com/org/shared-new")

        for sources in ([revoked, independent], [independent, revoked]):
            with self.subTest(sources=sources):
                assessments = read_assessments(_merge_mention_occurrences(sources))
                self.assertEqual(len(assessments), 2)
                self.assertEqual(positive_source_state(assessments, {self.REVIEWED}), (True, True))

    def test_newer_prepared_rejection_supersedes_a_folded_positive_before_replay(self) -> None:
        older, newer = "2026-12-01T10:00:00Z", "2026-12-02T10:00:00Z"
        _, prior = self._classify("W1", ["W1"], finished_at=older)
        _, withdrawn = self._classify("W2", [self.REVIEWED, self.NATIVE], finished_at=older)
        rejected, updated = self._classify("W1", ["W1"], finished_at=newer, relevant=False)
        prepared = [{"publication_id": "W1", "links": [rejected]}]
        aliases, revoked, repositories = {"W2": "W1"}, {"W1": {self.REVIEWED}}, {self.URL: {"repo"}}
        current = _current_mention_assessments(prepared, aliases, revoked, {"W1": newer}, repositories)
        for sibling in (prior, updated):
            with self.subTest(sibling=sibling["is_relevant"]):
                folded = _merge_mention_occurrences([sibling, withdrawn])
                graph = {
                    "publication_id": "W1", "repository_id": "repo", "repository_url": self.URL,
                    ASSESSMENTS: folded[ASSESSMENTS],
                }
                candidates, active, *_ = _source_pair_sets(prepared, [graph], aliases, {}, revoked, repositories, current)
                self.assertEqual(candidates - active, {("repo", "W1")})
                changes = withdraw_assessments(
                    {**folded, "is_relevant": True}, revoked["W1"], True,
                    [item.encode() for item in current["W1"]["repo"]],
                )
                self.assertEqual(changes["source_relevance"], ["rejected", "unknown", "unknown"])
                self.assertIsNone(changes["is_relevant"])

    def test_withdrawing_a_renamed_repository_drops_only_unambiguous_aliases(self) -> None:
        _, previous = self._classify("W2", [self.REVIEWED, self.NATIVE])
        current = "https://github.com/org/current"
        reused = "https://github.com/org/reused"
        graph = {"publication_id": "W1", "repository_id": "repo", "repository_url": current,
                 ASSESSMENTS: previous[ASSESSMENTS]}
        owners, _ = _repository_url_indexes([
            {"id": "repo", "url": current, "cited_urls": [reused]}, {"id": "other", "url": reused},
        ], [graph], {})
        *_, revoked, _ = _source_pair_sets([], [graph], {"W2": "W1"}, {}, {"W1": {self.REVIEWED}}, owners, {})
        self.assertEqual(revoked["W1"], {self.URL, current})

    def test_old_graph_tags_do_not_prove_independence_within_one_edge(self) -> None:
        _, props = self._classify("W2", [self.REVIEWED, self.NATIVE])
        del props[ASSESSMENTS]

        self.assertEqual(positive_source_state(read_assessments(props), {self.REVIEWED}), (True, False))
        updates = withdraw_assessments(props, {self.REVIEWED}, False)
        self.assertEqual(updates["source_relevance"], ["unknown", "unknown"])
        self.assertIsNone(updates["is_relevant"])

    def _classify(
        self, publication_id: str, pdf_ids: list[str], *, finished_at: str | None = None, relevant: bool = True,
        url: str = URL,
    ) -> tuple[dict, dict]:
        link = {
            "url": url, "is_relevant": relevant, "classification_status": "classified",
            "occurrences": [{"pdf_id": pdf_id, "context": pdf_id, "page_number": 2, "source": "pdf_text"}
                            for pdf_id in pdf_ids],
        }
        _, edges, _, _ = extract_repo_links(
            {"publication_id": publication_id, "links": [link]}, {repository_citation(url): url},
            synchronize_relevance=True, assessment_finished_at=finished_at,
        )
        return link, edges[0][2]
