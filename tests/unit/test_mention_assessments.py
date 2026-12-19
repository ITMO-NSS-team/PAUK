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

    def test_citations_share_one_edge_with_consistent_verdict_and_aligned_contexts(self) -> None:
        old = "https://github.com/org/before"
        positive, _ = self._classify("W2", [self.REVIEWED], url=old)
        negative, _ = self._classify("W2", [self.NATIVE], relevant=False)
        positive.update(llm_confidence=0.6, llm_reason="released")
        negative.update(llm_confidence=0.9, llm_reason="cited")
        negative["occurrences"][0]["reference_label"] = "ref"
        targets = {repository_citation(url): self.URL for url in (old, self.URL)}
        for links in ([positive, negative], [negative, positive]):
            with self.subTest(first=links[0]["url"]):
                _, edges, candidates, promotions = extract_repo_links(
                    {"publication_id": "W2", "links": links}, targets, synchronize_relevance=True,
                )
                [(source, target, props)] = edges
                self.assertEqual((source, target, candidates), ("W2", self.URL, []))
                self.assertCountEqual(promotions, [(old, self.URL), (self.URL, self.URL)])
                self.assertIs(props["is_relevant"], True)
                self.assertEqual((props["llm_confidence"], props["llm_reason"]), (0.6, "released"))
                self.assertCountEqual(zip(props["pdf_id"], props["reference_label"], props["source_relevance"],
                                          strict=True), [(self.REVIEWED, "", "positive"), (self.NATIVE, "ref", "rejected")])
                self.assertCountEqual([(item.citation_url, item.verdict) for item in read_assessments(props)],
                                      [(old, "positive"), (self.URL, "rejected")])

    def test_independent_assessments_survive_cosmetic_url_variants(self) -> None:
        old, _ = self._classify("W2", [self.REVIEWED], url=self.URL + ".git")
        other, _ = self._classify("W2", [self.NATIVE])
        for links in ([old, other], [other, old]):
            with self.subTest(first=links[0]["url"]):
                _, [(_, _, props)], _, _ = extract_repo_links(
                    {"publication_id": "W2", "links": links}, {repository_citation(self.URL): self.URL},
                    synchronize_relevance=True,
                )
                self.assertEqual(positive_source_state(read_assessments(props), {self.REVIEWED}), (True, True))
                kept = withdraw_assessments(props, {self.REVIEWED}, False)
                self.assertEqual([item.pdf_ids for item in read_assessments(kept)], [(self.NATIVE,)])

    def test_shared_context_and_incomplete_verdict_do_not_depend_on_citation_order(self) -> None:
        old = "https://github.com/org/before"
        positive, _ = self._classify("W2", [self.NATIVE], url=old)
        negative, _ = self._classify("W2", [self.NATIVE], relevant=False)
        for link in (positive, negative):
            link["occurrences"][0]["raw_url"] = link["url"]
        targets = {repository_citation(url): self.URL for url in (old, self.URL)}
        for links in ([positive, negative], [negative, positive]):
            row = {"publication_id": "W2", "links": links}
            with self.subTest(first=links[0]["url"]):
                _, [(_, _, props)], _, _ = extract_repo_links(row, targets, synchronize_relevance=True)
                self.assertEqual(props["source_relevance"], ["positive"])
                self.assertEqual(len(read_assessments(props)), 2)
                _, [(_, _, partial)], _, _ = extract_repo_links(row, targets, synchronize_relevance=False)
                self.assertIs(partial["url_ambiguous"], False)
                self.assertNotIn("is_relevant", partial)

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
        self.assertIsNone(updates["llm_confidence"])
        self.assertIsNone(updates["llm_reason"])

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
        rejected, updated = self._classify("W1", ["W1"], finished_at=newer, relevant=False, url=self.URL + ".git")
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

    def test_reused_url_is_removed_only_when_its_explicit_confirmation_is_withdrawn(self) -> None:
        _, previous = self._classify("W2", [self.REVIEWED])
        moved = "https://github.com/org/current"
        graph = {"publication_id": "W1", "repository_id": "former", "repository_url": moved,
                 ASSESSMENTS: previous[ASSESSMENTS]}
        owners = {self.URL: {"former", "occupant"}, moved: {"former"}}
        _, independent = self._classify("W1", [self.NATIVE])
        occupant = {"publication_id": "W1", "repository_id": "occupant", "repository_url": self.URL,
                    ASSESSMENTS: independent[ASSESSMENTS]}
        legacy = {**occupant, ASSESSMENTS: None, "pdf_ids": [self.NATIVE], "contexts": ["independent"],
                  "pages": [2], "source_relevance": ["positive"]}
        for rows, expected in (([graph], {moved, self.URL}), ([graph, occupant], {moved}), ([graph, legacy], {moved})):
            with self.subTest(mentions=len(rows), legacy=rows[-1] is legacy):
                *_, revoked, active = _source_pair_sets([], rows, {}, {}, {"W1": {self.REVIEWED}}, owners, {})
                self.assertEqual(revoked["W1"] - active.get("W1", set()), expected)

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
