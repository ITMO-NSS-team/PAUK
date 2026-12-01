import csv
import io
import json
import unittest
from hashlib import sha256
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np

from pauk.cli import _build_parser
from pauk.similarity.evaluation import create_pool, score_pool
from pauk.similarity.review_pool import _control_candidates, _query_probability, _sample_anchors


@unittest.skipUnless(find_spec("sklearn"), "similarity extra not installed")
class ReviewPoolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.snapshot = self.root / "snapshot.json"
        self.snapshot.write_text(json.dumps({"repositories": [{"id": str(i), "is_fork": i == 2}
                                                              for i in range(8)]}), encoding="utf8")
        self.snapshot_sha = sha256(self.snapshot.read_bytes()).hexdigest()
        self.corpus = self.root / "corpus"
        self.index = self.root / "index"
        self.out = self.root / "out"
        self.graph = self.root / "graph.json"
        self.graph.write_text(json.dumps({"repos": [{"key": str(i)} for i in range(8)],
                                          "repo_edges": [{"s": "0", "t": "1", "via": ["pub"]}]}), encoding="utf8")
        self._corpus(self.corpus)
        self._index(self.corpus, self.index)

    def _corpus(self, path, *, cleaner=2):
        path.mkdir()
        (path / "blobs").mkdir()
        rows = []
        for i in range(8):
            name = f"Project{i}"
            description = ["Audio processing", "Ocean modelling", "Solar measurements", "Visual rendering"][i // 2]
            body = f"Process samples in {name}." + (" Additional meaningful descriptive words." * 30 if i in (1, 2, 4) else "")
            if cleaner == 1:
                body += " Legacy boilerplate."
            text = description + "\n" + body
            raw = (f"# {name}\nWelcome to the project. It provides useful tools for scientific data processing "
                   "and analysis of measurements. Install dependencies and run the examples to get started. "
                   "The documentation describes supported formats and explains how to prepare your data.")
            digest = sha256(raw.encode()).hexdigest()
            (path / "blobs" / digest).write_bytes(raw.encode())
            rows.append({"id": str(i), "url": f"https://github.com/user{i}/{name}", "name": name,
                         "description": description, "topics": ["science"], "language": "Python",
                         "readme": {"path": "README.md", "sha": "example", "blob": f"blobs/{digest}"},
                         "text": text, "text_sha256": sha256(text.encode()).hexdigest(), "skip_reason": None,
                         "fragments": [{"source": "description", "text": description}, {"source": "readme", "text": body}]})
        data = {"schema_version": 1, "snapshot_sha256": self.snapshot_sha, "cleaner_version": cleaner,
                "repositories": rows}
        (path / "manifest.json").write_text(json.dumps(data), encoding="utf8")

    def _index(self, corpus, path, *, variant="cleaned", reverse=False):
        data = json.loads((corpus / "manifest.json").read_bytes())
        rows = []
        for row in data["repositories"]:
            text = row["text"]
            if variant == "metadata-cleaned":
                text = "\n".join((row["name"], row["description"], " ".join(row["topics"]), row["fragments"][1]["text"]))
            elif variant == "fork":
                raw = (corpus / row["readme"]["blob"]).read_text(encoding="utf8")
                text = ". ".join((row["name"], row["description"], " ".join(row["topics"]), raw[:4000]))
            rows.append({"id": row["id"], "text_sha256": sha256(text.encode()).hexdigest()})
        matrix = np.eye(4, dtype=np.float32)[np.arange(len(rows)) // 2]
        if reverse:
            rows.reverse()
            matrix = matrix[::-1]
        stream = io.BytesIO()
        np.save(stream, matrix, allow_pickle=False)
        digest = sha256(stream.getvalue()).hexdigest()
        (path / "matrices").mkdir(parents=True, exist_ok=True)
        (path / "matrices" / f"{digest}.npy").write_bytes(stream.getvalue())
        manifest = {"schema_version": 1, "snapshot_sha256": self.snapshot_sha,
                    "corpus_sha256": sha256((corpus / "manifest.json").read_bytes()).hexdigest(),
                    "cleaner_version": data["cleaner_version"], "matrix_sha256": digest, "matrix": f"matrices/{digest}.npy",
                    "encoder": {"dimensions": 4, "dtype": "float32", "normalization": "l2", "text_variant": variant},
                    "rows": rows}
        (path / "manifest.json").write_text(json.dumps(manifest), encoding="utf8")

    def pool(self, out=None, **kwargs):
        return create_pool(self.corpus, self.index, self.graph, out or self.out,
                           **{"sample_size": 4, "top_k": 2, "stratified": True, **kwargs})

    def metadata(self, out=None):
        return json.loads(((out or self.out) / "pool.json").read_bytes())

    def labels(self, callback):
        review = self.out / "review.csv"
        with review.open(encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            fields, rows = reader.fieldnames, list(reader)
        for row in rows:
            row.update(callback(row["pair_id"]))
        with review.open("w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)
        return score_pool(self.out / "pool.json", review, self.root / "metrics.json")

    def test_multi_variant_pool_verifies_hashes_aligns_rows_and_keeps_csv_blind(self):
        metadata_index, fork_index = self.root / "metadata", self.root / "fork"
        self._index(self.corpus, metadata_index, variant="metadata-cleaned", reverse=True)
        self._index(self.corpus, fork_index, variant="fork", reverse=True)
        result = self.pool(comparisons=(("metadata", self.corpus, metadata_index), ("fork", self.corpus, fork_index)))
        self.assertEqual(set(result["methods"]), {"dense", "metadata", "fork", "tfidf"})
        data = self.metadata()
        self.assertEqual(data["schema_version"], 2)
        for pair in data["pairs"]:
            self.assertEqual(pair["method_scores"]["dense"]["score"], pair["method_scores"]["metadata"]["score"])
            self.assertEqual(pair["method_scores"]["dense"]["rank_a"], pair["method_scores"]["fork"]["rank_a"])
        with (self.out / "review.csv").open(encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            self.assertTrue(set(reader.fieldnames).isdisjoint({"score", "method", "sources", "strata", "already_linked"}))
            self.assertTrue(all(row["judgment"] == row["duplicate_or_fork"] == "" for row in reader))
        self.assertIn("complementary", (self.out / "instructions.md").read_text(encoding="utf8"))

    def test_older_cleaner_gets_its_own_lexical_baseline(self):
        old_corpus, old_index = self.root / "old-corpus", self.root / "old-index"
        self._corpus(old_corpus, cleaner=1)
        self._index(old_corpus, old_index)
        result = self.pool(comparisons=(("old", old_corpus, old_index),))
        self.assertIn("tfidf_old", result["methods"])
        details = self.metadata()["method_details"]
        self.assertEqual(details["tfidf_old"]["cleaner_version"], 1)
        self.assertEqual(details["tfidf"]["cleaner_version"], 2)

    def test_sampling_and_review_order_are_reproducible(self):
        first = self.pool(controls_per_stratum=2, snapshot=self.snapshot)
        other = self.root / "other"
        second = self.pool(other, controls_per_stratum=2, snapshot=self.snapshot)
        self.assertEqual(first, second)
        for filename in ("review.csv", "pool.json", "instructions.md"):
            self.assertEqual((self.out / filename).read_bytes(), (other / filename).read_bytes())
        strata = self.metadata()["sampling"]["anchor_strata"]
        self.assertEqual(len(strata), 4)
        self.assertTrue(all(len(group["selected"]) == 1 for group in strata.values()))

    def test_controls_outside_topk_are_outside_all_methods_in_both_directions(self):
        result = self.pool(sample_size=1, top_k=1, controls_per_stratum=3, snapshot=self.snapshot)
        self.assertGreater(result["control_pairs"], 0)
        data = self.metadata()
        ids = [pair["pair_id"] for pair in data["pairs"]]
        self.assertEqual(len(ids), len(set(ids)))
        outside = [p for p in data["pairs"] if any(s.get("stratum") == "outside_topk" for s in p["selection_sources"])]
        self.assertTrue(outside)
        for pair in outside:
            self.assertFalse(pair["sources"])
            for score in pair["method_scores"].values():
                self.assertTrue(score["rank_a"] is None or score["rank_a"] > 1)
                self.assertTrue(score["rank_b"] is None or score["rank_b"] > 1)
        self.assertEqual(sum(info["selected"] for info in data["sampling"]["controls"].values()), result["control_pairs"])

    def test_small_strata_report_shortfalls_without_repetition(self):
        result = self.pool(sample_size=100, top_k=7, controls_per_stratum=100)
        self.assertEqual(result["sample"], 8)
        self.assertTrue(result["control_shortfalls"])
        self.assertLessEqual(result["pairs"], 28)

    def test_semantic_only_preview_does_not_change_anchor_population(self):
        graph = json.loads(self.graph.read_bytes())
        graph["repo_edges"].append({"s": "2", "t": "3", "via": ["semantic"]})
        self.graph.write_text(json.dumps(graph), encoding="utf8")
        self.pool(sample_size=8)
        self.assertEqual(self.metadata()["isolated_sample"], 6)
        pair = next(p for p in self.metadata()["pairs"] if {p["a"], p["b"]} == {"2", "3"})
        self.assertFalse(pair["already_linked"])

    def test_wrong_variant_hash_and_unknown_variant_fail_before_writes(self):
        path = self.index / "manifest.json"
        original = json.loads(path.read_bytes())
        for change in ("hash", "variant"):
            data = json.loads(json.dumps(original))
            if change == "hash":
                data["rows"][0]["text_sha256"] = "f" * 64
            else:
                data["encoder"]["text_variant"] = "unknown"
            path.write_text(json.dumps(data), encoding="utf8")
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.pool()
            self.assertFalse(self.out.exists())

    def test_wrong_snapshot_and_comparison_coverage_are_rejected(self):
        other_corpus, other_index = self.root / "other-corpus", self.root / "other-index"
        self._corpus(other_corpus)
        path = other_corpus / "manifest.json"
        data = json.loads(path.read_bytes())
        data["repositories"].pop()
        path.write_text(json.dumps(data), encoding="utf8")
        self._index(other_corpus, other_index)
        with self.assertRaisesRegex(ValueError, "eligible repository IDs"):
            self.pool(comparisons=(("other", other_corpus, other_index),))
        self.snapshot.write_bytes(self.snapshot.read_bytes() + b" ")
        with self.assertRaisesRegex(ValueError, "snapshot does not match"):
            self.pool(snapshot=self.snapshot)
        self.assertFalse(self.out.exists())

    def test_input_directories_and_existing_review_are_protected(self):
        with self.assertRaises(ValueError):
            self.pool(self.corpus)
        with self.assertRaisesRegex(ValueError, "separate"):
            self.pool(self.corpus / "child")
        self.pool()
        original = (self.out / "review.csv").read_bytes()
        with self.assertRaisesRegex(ValueError, "preserve judgments"):
            self.pool()
        self.assertEqual((self.out / "review.csv").read_bytes(), original)

    def test_invalid_parameters_and_duplicate_method_names(self):
        for kwargs in ({"sample_size": 0}, {"top_k": 0}, {"seed": True}, {"controls_per_stratum": -1},
                       {"comparisons": (("dense", self.corpus, self.index),)},
                       {"comparisons": (("tfidf_bad", self.corpus, self.index),)},
                       {"comparisons": (("../bad", self.corpus, self.index),)},
                       {"comparisons": (("other", self.corpus),)},
                       {"comparisons": (("other", self.corpus, self.index), ("other", self.corpus, self.index))}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.pool(**kwargs)

    def test_two_documents_keep_dense_and_fork_when_tfidf_is_unavailable(self):
        path = self.corpus / "manifest.json"
        corpus = json.loads(path.read_bytes())
        corpus["repositories"] = corpus["repositories"][:2]
        path.write_text(json.dumps(corpus), encoding="utf8")
        self._index(self.corpus, self.index)
        fork = self.root / "fork-index"
        self._index(self.corpus, fork, variant="fork")
        self.graph.write_text(json.dumps({"repos": [{"key": "0"}, {"key": "1"}], "repo_edges": []}), encoding="utf8")
        with self.assertLogs("pauk.similarity.review_pool", level="WARNING"):
            result = self.pool(comparisons=(("fork", self.corpus, fork),))
        self.assertEqual(set(result["methods"]), {"dense", "fork"})
        self.assertEqual(result["pairs"], 1)
        self.assertFalse(self.metadata()["method_details"]["tfidf"]["available"])

    def test_versioned_manifests_resolve_readmes_from_corpus_root(self):
        manifest = self.corpus / "manifest.json"
        saved = self.corpus / "versions" / f"{sha256(manifest.read_bytes()).hexdigest()}.json"
        saved.parent.mkdir()
        saved.write_bytes(manifest.read_bytes())
        result = create_pool(saved, self.index, self.graph, self.out, stratified=True, sample_size=4)
        self.assertGreater(result["pairs"], 0)
        self.assertEqual(self.metadata()["display_corpus"], str(saved))

    def test_bad_raw_blob_or_review_metadata_fails_without_partial_output(self):
        path = self.corpus / "manifest.json"
        data = json.loads(path.read_bytes())
        blob = self.corpus / data["repositories"][0]["readme"]["blob"]
        original = blob.read_bytes()
        blob.write_bytes(b"corrupt")
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            self.pool()
        self.assertFalse(self.out.exists())
        blob.write_bytes(original)
        data["repositories"][0]["description"] = 42
        path.write_text(json.dumps(data), encoding="utf8")
        with self.assertRaisesRegex(ValueError, "invalid review metadata"):
            self.pool()
        self.assertFalse(self.out.exists())

    def test_malformed_graphs_are_validation_errors_without_writes(self):
        valid = json.loads(self.graph.read_bytes())
        for data in ({}, {"repos": [None]}, {**valid, "repo_edges": None},
                     {**valid, "repos": valid["repos"] + [valid["repos"][0]]},
                     {**valid, "repo_edges": [{"s": None, "t": "1"}]},
                     {**valid, "repo_edges": [{"s": "missing", "t": "1", "via": ["semantic"]}]}):
            with self.subTest(data=data):
                self.graph.write_text(json.dumps(data), encoding="utf8")
                with self.assertRaises(ValueError):
                    self.pool()
                self.assertFalse(self.out.exists())

    def test_control_labels_do_not_enter_retrieval_precision(self):
        self.pool(controls_per_stratum=3)
        data = self.metadata()
        controls = {pair["pair_id"] for pair in data["pairs"] if not pair["sources"]}
        self.assertTrue(controls)
        metrics = self.labels(lambda key: {"judgment": "same_function" if key in controls else "unrelated",
                                           "duplicate_or_fork": "no"})
        self.assertGreater(metrics["dense"]["eligible"], 0)
        self.assertEqual(metrics["dense"]["precision"], 0)
        report = json.loads((self.root / "metrics.json").read_bytes())
        self.assertTrue(any(value["same_function"] for value in report["diagnostics"].values()))
        self.assertEqual(report["scope"], "descriptive_labeled_pool_only")

    def test_insufficient_and_unknown_duplicate_status_are_not_negatives(self):
        self.pool()
        metrics = self.labels(lambda key: {"judgment": "insufficient", "duplicate_or_fork": "no"})
        self.assertIsNone(metrics["dense"]["precision"])
        self.assertGreater(metrics["dense"]["insufficient"], 0)
        self.assertEqual(metrics["dense"]["eligible"], 0)
        (self.root / "metrics.json").unlink()
        metrics = self.labels(lambda key: {"judgment": "same_function", "duplicate_or_fork": ""})
        self.assertIsNone(metrics["dense"]["precision"])
        self.assertGreater(metrics["dense"]["awaiting_duplicate_decision"], 0)

    def test_blank_review_does_not_produce_fake_quality(self):
        self.pool(controls_per_stratum=2)
        metrics = self.labels(lambda key: {})
        self.assertTrue(all(value["precision"] is None and value["eligible"] == 0 for value in metrics.values()))

    def test_complementary_and_topic_are_distinct_and_legacy_related_is_rejected(self):
        self.pool()
        metrics = self.labels(lambda key: {"judgment": "complementary", "duplicate_or_fork": "no"})
        self.assertGreater(metrics["dense"]["complementary"], 0)
        self.assertEqual(metrics["dense"]["same_topic"], 0)
        (self.root / "metrics.json").unlink()
        with self.assertRaisesRegex(ValueError, "invalid"):
            self.labels(lambda key: {"judgment": "related", "duplicate_or_fork": "no"})


class SamplingProbabilityTests(unittest.TestCase):
    def test_shared_discarded_boilerplate_is_a_control_not_an_automatic_match(self):
        ids = ["a", "b"]
        common = " ".join(f"licenseword{i}" for i in range(60))
        raw = {"a": "# Audio tool\nDetect speech events.\n## License\n" + common,
               "b": "# Ocean tool\nSimulate ocean currents.\n## License\n" + common}
        rows = {rid: {"name": rid, "readme": {"path": "README.md"}} for rid in ids}
        pools = _control_candidates(ids, rows, {"a": "Detect speech events", "b": "Simulate ocean currents"},
                                    raw, set(), set(), set())
        self.assertIn(("a", "b"), pools["similar_readme"])
        self.assertNotIn(("a", "b"), pools["fork_or_copy_candidate"])

    def test_endpoint_union_probability_accounts_for_sampling_without_replacement(self):
        groups = {"group": {"population": 4, "selected": ["0", "1"]}}
        membership = {str(i): "group" for i in range(4)}
        self.assertEqual(_query_probability([], groups, membership), 0)
        self.assertEqual(_query_probability(["0"], groups, membership), 0.5)
        self.assertAlmostEqual(_query_probability(["0", "1"], groups, membership), 5 / 6)

    def test_tiny_sample_does_not_claim_every_stratum_was_sampled(self):
        ids = [str(i) for i in range(4)]
        texts = {rid: ("long " * 100 if int(rid) % 2 else "short") for rid in ids}
        selected, groups, _ = _sample_anchors(ids, {"0", "1"}, texts, 1, 42)
        self.assertEqual(len(selected), 1)
        self.assertEqual(sum(len(group["selected"]) for group in groups.values()), 1)
        self.assertEqual(sum(group["inclusion_probability"] == 0 for group in groups.values()), 3)

    def test_cli_accepts_named_comparisons_and_control_parameters(self):
        args = _build_parser().parse_args(["similarity", "pool", "--corpus", "corpus", "--index", "index",
            "--graph", "graph.json", "--out", "out", "--sampling", "stratified", "--controls-per-stratum", "8",
            "--comparison-index", "metadata", "corpus", "index-meta", "--snapshot", "snapshot.json"])
        self.assertEqual(args.comparison_index, [["metadata", "corpus", "index-meta"]])
        self.assertEqual(args.controls_per_stratum, 8)
        self.assertEqual(args.sampling, "stratified")
