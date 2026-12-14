import unittest

from pauk.abstracts import has_semantic_abstract, semantic_abstract_provenance
from pauk.graph.client import _merge_duplicate_properties


class AbstractProvenanceTest(unittest.TestCase):
    def test_marker_is_bound_to_both_parser_policy_and_exact_text(self):
        text = "The measured frequency is 10^(3) Hz."
        marker = semantic_abstract_provenance(text)
        self.assertTrue(has_semantic_abstract({"abstract": text, "abstract_provenance": marker}))
        for other in (None, "The measured frequency is 103 Hz.", text.upper()):
            with self.subTest(other=other):
                self.assertFalse(has_semantic_abstract({"abstract": other, "abstract_provenance": marker}))
        self.assertFalse(has_semantic_abstract({"abstract": text}))
        self.assertFalse(has_semantic_abstract({"abstract": text, "abstract_provenance": "legacy"}))

    def test_graph_merge_does_not_certify_an_existing_legacy_abstract(self):
        text = "A legacy expression flattened to 103."
        updates = _merge_duplicate_properties(
            "Publication",
            {"id": "W1", "abstract": text},
            {"id": "W2", "abstract": text, "abstract_provenance": semantic_abstract_provenance(text)},
        )
        self.assertNotIn("abstract", updates)
        self.assertNotIn("abstract_provenance", updates)

    def test_graph_merge_moves_provenance_with_the_donor_text(self):
        text = "A semantic expression preserved as 10^(3)."
        marker = semantic_abstract_provenance(text)
        updates = _merge_duplicate_properties(
            "Publication",
            {"id": "W1", "abstract_provenance": "old"},
            {"id": "W2", "abstract": text, "abstract_provenance": marker},
        )
        self.assertEqual(updates["abstract"], text)
        self.assertEqual(updates["abstract_provenance"], marker)

    def test_graph_merge_of_unverified_text_clears_a_leftover_marker(self):
        updates = _merge_duplicate_properties(
            "Publication",
            {"id": "W1", "abstract_provenance": "old"},
            {"id": "W2", "abstract": "Unverified legacy text"},
        )
        self.assertIn("abstract_provenance", updates)
        self.assertIsNone(updates["abstract_provenance"])
