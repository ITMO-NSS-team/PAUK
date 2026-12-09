import csv
import io
import json
import unittest
from hashlib import sha256
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import numpy as np

from pauk.similarity.evaluation import create_pool, score_pool
from pauk.similarity.review_data import baseline_pairs as _baseline_pairs
from pauk.similarity.review_data import csv_text as _csv_text


class ScorePoolValidationTests(unittest.TestCase):
    def test_malformed_pool_metadata_fails_without_writing_a_score(self):
        valid = {"schema_version": 2, "methods": ["dense"], "sampling": {"control_order": ["outside_topk"]},
                 "pairs": [{"pair_id": "p", "already_linked": False, "sources": [{"method": "dense"}],
                            "selection_sources": []}]}
        changes = [{"schema_version": True}, {"methods": ["dense", "dense"]}, {"methods": []},
                   {"pairs": ["invalid"]},
                   {"pairs": [{**valid["pairs"][0], "already_linked": "false"}]},
                   {"pairs": [{**valid["pairs"][0], "sources": [{"method": "unknown"}]}]},
                   {"pairs": [{**valid["pairs"][0], "selection_sources": [{"kind": []}]}]},
                   {"pairs": [{**valid["pairs"][0], "selection_sources": [{"kind": "control", "stratum": "unknown"}]}]},
                   {"sampling": {"control_order": ["outside_topk", "outside_topk"]}}]
        with TemporaryDirectory() as folder:
            root = Path(folder)
            pool = root / "pool.json"
            for change in changes:
                pool.write_text(json.dumps({**valid, **change}), encoding="utf-8")
                with self.subTest(change=change), self.assertRaisesRegex(ValueError, "invalid pool"):
                    score_pool(pool, root / "not-read.csv", root / "scores.json")
                self.assertFalse((root / "scores.json").exists())


@unittest.skipUnless(find_spec("sklearn"), "similarity extra not installed")
class EvaluationTests(unittest.TestCase):
    def test_failed_csv_write_has_no_completion_marker_and_partial_output_is_preserved(self):
        from pauk.storage.atomic import atomic_write_bytes

        def fail_csv(path, data):
            if path.name == "review.csv":
                raise OSError("disk full")
            atomic_write_bytes(path, data)

        original = self.out
        with (patch("pauk.similarity.evaluation.atomic_write_bytes", side_effect=fail_csv),
              self.assertRaisesRegex(OSError, "disk full")):
            create_pool(self.corpus, self.index, self.graph, original)
        self.assertFalse((original / "pool.json").exists())
        original.mkdir(exist_ok=True)
        (original / "notes.txt").write_text("preserve my review", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "new or empty"):
            create_pool(self.corpus, self.index, self.graph, original)
        self.assertEqual((original / "notes.txt").read_text(encoding="utf-8"), "preserve my review")

    def test_graph_input_cannot_be_overwritten_by_review_output(self):
        graph_dir = self.root / "graph-input"
        graph_dir.mkdir()
        graph = graph_dir / "pool.json"
        graph.write_bytes(self.graph.read_bytes())
        before = graph.read_bytes()
        with self.assertRaisesRegex(ValueError, "separate"):
            create_pool(self.corpus, self.index, graph, graph_dir)
        self.assertEqual(graph.read_bytes(), before)

    def test_duplicate_graph_repository_ids_are_rejected(self):
        graph = json.loads(self.graph.read_bytes())
        graph["repos"].append(graph["repos"][0])
        self.graph.write_text(json.dumps(graph), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "repository IDs differ"):
            create_pool(self.corpus, self.index, self.graph, self.out)
        self.assertFalse(self.out.exists())

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.corpus = self.root / "corpus"
        self.index = self.root / "index"
        self.corpus.mkdir()
        self.index.mkdir()
        self.out = self.root / "out"
        self.graph = self.root / "graph.json"
        texts = ["apple fruit", "apple orchard", "ocean whales", "ocean fish", "solar photons", "lunar craters"]
        repos = [{"id": str(i), "url": f"https://github.com/a/{i}", "description": text,
                  "text": text, "text_sha256": sha256(text.encode()).hexdigest(), "skip_reason": None}
                 for i, text in enumerate(texts)]
        corpus = {"schema_version": 1, "snapshot_sha256": "b" * 64, "cleaner_version": 1, "repositories": repos}
        payload = json.dumps(corpus).encode()
        (self.corpus / "manifest.json").write_bytes(payload)
        matrix = np.array([[1, 0], [1, 0], [0, 1], [0, 1], [-1, 0], [0, -1]], dtype=np.float32)
        stream = io.BytesIO()
        np.save(stream, matrix)
        data = stream.getvalue()
        digest = sha256(data).hexdigest()
        (self.index / "matrices").mkdir()
        (self.index / "matrices" / f"{digest}.npy").write_bytes(data)
        idx = {"schema_version": 1, "snapshot_sha256": "b" * 64, "corpus_sha256": sha256(payload).hexdigest(),
               "matrix_sha256": digest, "matrix": f"matrices/{digest}.npy",
               "encoder": {"dimensions": 2, "dtype": "float32", "normalization": "l2"},
               "rows": [{"id": r["id"], "text_sha256": r["text_sha256"]} for r in repos]}
        (self.index / "manifest.json").write_text(json.dumps(idx), encoding="utf8")
        graph = {"repos": [{"key": r["id"]} for r in repos], "repo_edges": [{"s": "0", "t": "1"}]}
        self.graph.write_text(json.dumps(graph), encoding="utf8")

    def test_pool_is_blinded_deterministic_and_preserves_review(self):
        first = create_pool(self.corpus, self.index, self.graph, self.out, sample_size=4, top_k=2)
        other = self.root / "other"
        second = create_pool(self.corpus, self.index, self.graph, other, sample_size=4, top_k=2)
        self.assertEqual(first, second)
        self.assertEqual(first["isolated"], 2)
        self.assertEqual((self.out / "review.csv").read_bytes(), (other / "review.csv").read_bytes())
        review = list(csv.DictReader(io.StringIO((self.out / "review.csv").read_text(encoding="utf-8-sig"))))
        pool = json.loads((self.out / "pool.json").read_bytes())
        self.assertEqual(len(review), first["pairs"])
        self.assertEqual({r["pair_id"] for r in review}, {p["pair_id"] for p in pool["pairs"]})
        self.assertNotIn("score", review[0])
        self.assertNotIn("already_linked", review[0])
        self.assertTrue(any(s["method"] == "tfidf" for p in pool["pairs"] for s in p["sources"]))
        with self.assertRaisesRegex(ValueError, "already exists"):
            create_pool(self.corpus, self.index, self.graph, self.out)

    def test_balanced_pool_accepts_verified_metadata_variant(self):
        path = self.corpus / "manifest.json"
        corpus = json.loads(path.read_bytes())
        for row in corpus["repositories"]:
            row.update(name="Example", topics=["science"],
                       fragments=[{"source": "description", "text": row["text"]}])
        payload = json.dumps(corpus).encode()
        path.write_bytes(payload)
        index = json.loads((self.index / "manifest.json").read_bytes())
        index["corpus_sha256"] = sha256(payload).hexdigest()
        index["encoder"]["text_variant"] = "metadata-cleaned"
        for target, row in zip(index["rows"], corpus["repositories"], strict=True):
            target["text_sha256"] = sha256(f"Example\n{row['text']}\nscience".encode()).hexdigest()
        (self.index / "manifest.json").write_text(json.dumps(index), encoding="utf8")
        self.assertGreater(create_pool(self.corpus, self.index, self.graph, self.out)["pairs"], 0)
        index["rows"][0]["text_sha256"] = "0" * 64
        (self.index / "manifest.json").write_text(json.dumps(index), encoding="utf8")
        with self.assertRaisesRegex(ValueError, "index rows do not match corpus"):
            create_pool(self.corpus, self.index, self.graph, self.root / "bad")

    def test_balanced_pool_rejects_output_inside_or_above_inputs(self):
        for out in (self.root, self.corpus / "review", self.index / "review"):
            with self.subTest(out=out), self.assertRaisesRegex(ValueError, "output must be separate"):
                create_pool(self.corpus, self.index, self.graph, out)
        self.assertFalse((self.corpus / "review").exists())
        self.assertFalse((self.index / "review").exists())

    def test_insufficient_evidence_is_excluded_from_legacy_precision(self):
        pool = self.root / "pool.json"
        review = self.root / "review.csv"
        judgments = [("same_function", "no"), ("insufficient", "no"), ("unrelated", "no"),
                     ("same_function", "yes"), ("same_function", ""), ("", "")]
        pairs = [{"pair_id": str(i), "already_linked": False, "sources": [{"method": "dense"}]}
                 for i in range(len(judgments))]
        pairs.append({"pair_id": "linked", "already_linked": True, "sources": [{"method": "dense"}]})
        pool.write_text(json.dumps({"schema_version": 1, "methods": ["dense"], "pairs": pairs}))
        with review.open("w", newline="", encoding="utf8") as fh:
            writer = csv.writer(fh)
            writer.writerow(["pair_id", "judgment", "duplicate_or_fork"])
            writer.writerows((str(i), *judgment) for i, judgment in enumerate(judgments))
            writer.writerow(["linked", "unrelated", "no"])
        result = score_pool(pool, review, self.root / "metrics.json")["dense"]
        self.assertEqual(result["new_retrieved"], 6)
        self.assertEqual(result["judged"], 5)
        self.assertEqual(result["eligible"], 2)
        self.assertEqual(result["insufficient"], 1)
        self.assertEqual(result["awaiting_duplicate_decision"], 1)
        self.assertEqual(result["precision"], .5)


    def test_spreadsheet_formula_prefix_is_escaped(self):
        self.assertEqual(_csv_text("  =HYPERLINK(1)"), "'  =HYPERLINK(1)")
        self.assertEqual(_csv_text("plain text"), "plain text")
        self.assertEqual(_csv_text("a\x00b"), "a\ufffdb")

    def test_semantic_only_edge_remains_a_new_pair_between_isolated_repositories(self):
        graph = json.loads(self.graph.read_bytes())
        graph["repo_edges"] = [{"s": "0", "t": "1", "via": ["semantic"]}]
        self.graph.write_text(json.dumps(graph), encoding="utf8")
        result = create_pool(self.corpus, self.index, self.graph, self.out, sample_size=6, top_k=1)
        pool = json.loads((self.out / "pool.json").read_bytes())
        self.assertEqual(result["isolated"], 6)
        pair = next(p for p in pool["pairs"] if {p["a"], p["b"]} == {"0", "1"})
        self.assertFalse(pair["already_linked"])
        self.assertTrue(any(s["method"] == "dense" for s in pair["sources"]))

    def test_baseline_retains_mixed_and_legacy_edges(self):
        for via in (["pub"], ["semantic", "pub"], ["owner", "semantic"], [], None):
            with self.subTest(via=via):
                edge = {"s": "1", "t": "0", "via": via}
                self.assertEqual(_baseline_pairs([edge], {"0", "1"}), {("0", "1")})
        self.assertEqual(_baseline_pairs([{"s": "0", "t": "1"}], {"0", "1"}), {("0", "1")})
        semantic = {"s": "0", "t": "1", "via": ["semantic", "semantic"]}
        self.assertEqual(_baseline_pairs([semantic], {"0", "1"}), set())
        mixed = {"s": "1", "t": "0", "via": ["pub", "semantic"]}
        self.assertEqual(_baseline_pairs([semantic, mixed], {"0", "1"}), {("0", "1")})

    def test_baseline_validates_edges_before_excluding_semantic_links(self):
        for edge in ({"s": "0", "t": "0", "via": ["semantic"]},
                     {"s": "0", "t": "unknown", "via": ["semantic"]},
                     {"s": "0", "t": "1", "via": "semantic"},
                     {"s": "0", "t": "1", "via": [None]}):
            with self.subTest(edge=edge), self.assertRaisesRegex(ValueError, "invalid repository edge"):
                _baseline_pairs([edge], {"0", "1"})

    def _replace_texts(self, texts):
        """Keep fixture corpus, matrix and graph fingerprints consistent."""
        corpus = json.loads((self.corpus / "manifest.json").read_bytes())
        corpus["repositories"] = corpus["repositories"][:len(texts)]
        for row, text in zip(corpus["repositories"], texts, strict=True):
            row.update(text=text, text_sha256=sha256(text.encode()).hexdigest())
        payload = json.dumps(corpus).encode()
        (self.corpus / "manifest.json").write_bytes(payload)
        index = json.loads((self.index / "manifest.json").read_bytes())
        index["corpus_sha256"] = sha256(payload).hexdigest()
        index["rows"] = [{"id": r["id"], "text_sha256": r["text_sha256"]} for r in corpus["repositories"]]
        matrix = np.load(self.index / index["matrix"], allow_pickle=False)[:len(texts)]
        stream = io.BytesIO()
        np.save(stream, matrix)
        digest = sha256(stream.getvalue()).hexdigest()
        index.update(matrix_sha256=digest, matrix=f"matrices/{digest}.npy")
        (self.index / index["matrix"]).write_bytes(stream.getvalue())
        (self.index / "manifest.json").write_text(json.dumps(index), encoding="utf8")
        self.graph.write_text(json.dumps({"repos": [{"key": r["id"]} for r in corpus["repositories"]],
                                          "repo_edges": []}), encoding="utf8")

    def test_unavailable_tfidf_preserves_dense_candidates_and_scoring(self):
        for name, texts in (("empty-vocabulary", ["x"] * 6),
                            ("pruned-vocabulary", ["same words"] * 6),
                            ("two-documents", ["apple fruit", "ocean whales"])):
            with self.subTest(name=name):
                self._replace_texts(texts)
                out = self.root / name
                with self.assertLogs("pauk.similarity.evaluation", level="WARNING"):
                    result = create_pool(self.corpus, self.index, self.graph, out, sample_size=6, top_k=1)
                pool = json.loads((out / "pool.json").read_bytes())
                self.assertFalse(result["tfidf_available"])
                self.assertFalse(pool["tfidf"]["available"])
                self.assertTrue(pool["tfidf"]["unavailable_reason"])
                self.assertEqual(pool["methods"], ["dense"])
                self.assertGreater(result["pairs"], 0)
                with (out / "review.csv").open(encoding="utf-8-sig", newline="") as fh:
                    reader = csv.DictReader(fh)
                    fields, rows = reader.fieldnames, list(reader)
                for row in rows:
                    row.update(judgment="same_function", duplicate_or_fork="no")
                with (out / "review.csv").open("w", encoding="utf-8-sig", newline="") as fh:
                    writer = csv.DictWriter(fh, fieldnames=fields)
                    writer.writeheader()
                    writer.writerows(rows)
                scores = score_pool(out / "pool.json", out / "review.csv", out / "metrics.json")
                self.assertEqual(set(scores), {"dense"})
                self.assertEqual(scores["dense"]["precision"], 1)

    def test_zero_lexical_overlap_does_not_mean_tfidf_is_unavailable(self):
        self._replace_texts(["apple", "ocean", "solar", "lunar", "fruit", "whales"])
        result = create_pool(self.corpus, self.index, self.graph, self.out, sample_size=6, top_k=1)
        pool = json.loads((self.out / "pool.json").read_bytes())
        self.assertTrue(result["tfidf_available"])
        self.assertIn("tfidf", pool["methods"])
        self.assertIsNone(pool["tfidf"]["unavailable_reason"])
        self.assertFalse(any(s["method"] == "tfidf" for p in pool["pairs"] for s in p["sources"]))

    def test_unavailable_tfidf_keeps_fork_candidates(self):
        self._replace_texts(["apple fruit", "apple orchard"])
        index = json.loads((self.index / "manifest.json").read_bytes())
        fork = self.root / "fork"
        (fork / "matrices").mkdir(parents=True)
        (fork / index["matrix"]).write_bytes((self.index / index["matrix"]).read_bytes())
        index["encoder"]["text_variant"] = "fork"
        (fork / "manifest.json").write_text(json.dumps(index), encoding="utf8")
        with self.assertLogs("pauk.similarity.evaluation", level="WARNING"):
            create_pool(self.corpus, self.index, self.graph, self.out, fork_index=fork, sample_size=2)
        pool = json.loads((self.out / "pool.json").read_bytes())
        self.assertEqual(pool["methods"], ["dense", "fork_dense"])
        self.assertEqual({s["method"] for p in pool["pairs"] for s in p["sources"]}, {"dense", "fork_dense"})

    def test_large_text_is_flagged_and_limited_for_spreadsheets(self):
        payload = json.loads((self.corpus / "manifest.json").read_bytes())
        text = "apple " * 6000
        payload["repositories"][0]["text"] = text
        digest = sha256(text.encode()).hexdigest()
        payload["repositories"][0]["text_sha256"] = digest
        corpus = json.dumps(payload).encode()
        (self.corpus / "manifest.json").write_bytes(corpus)
        index = json.loads((self.index / "manifest.json").read_bytes())
        index["corpus_sha256"] = sha256(corpus).hexdigest()
        index["rows"][0]["text_sha256"] = digest
        (self.index / "manifest.json").write_text(json.dumps(index), encoding="utf8")
        create_pool(self.corpus, self.index, self.graph, self.out, sample_size=6, top_k=5)
        with (self.out / "review.csv").open(encoding="utf-8-sig", newline="") as fh:
            rows = list(csv.DictReader(fh))
        target = next(r for r in rows if r["repository_a"] == "0" or r["repository_b"] == "0")
        side = "a" if target["repository_a"] == "0" else "b"
        self.assertEqual(target[f"text_truncated_{side}"], "True")
        self.assertEqual(len(target[f"text_{side}"]), 32000)

    def test_rejects_mismatched_graph_and_corpus(self):
        self.graph.write_text('{"repos":[],"repo_edges":[]}', encoding="utf8")
        with self.assertRaisesRegex(ValueError, "repository IDs"):
            create_pool(self.corpus, self.index, self.graph, self.out)
        self.assertFalse(self.out.exists())
        (self.corpus / "manifest.json").write_bytes((self.corpus / "manifest.json").read_bytes() + b" ")
        with self.assertRaisesRegex(ValueError, "do not match"):
            create_pool(self.corpus, self.index, self.graph, self.out)

    def test_fork_index_is_included_and_mismatched_rows_rejected(self):
        original = json.loads((self.index / "manifest.json").read_bytes())
        fork_dir = self.root / "fork"
        (fork_dir / "matrices").mkdir(parents=True)
        (fork_dir / original["matrix"]).write_bytes((self.index / original["matrix"]).read_bytes())
        corpus = json.loads((self.corpus / "manifest.json").read_bytes())
        original["encoder"]["text_variant"] = "fork"
        for row, source in zip(original["rows"], corpus["repositories"], strict=True):
            row["text_sha256"] = sha256(source["description"].encode()).hexdigest()
        (fork_dir / "manifest.json").write_text(json.dumps(original), encoding="utf8")
        create_pool(self.corpus, self.index, self.graph, self.out, fork_index=fork_dir)
        pool = json.loads((self.out / "pool.json").read_bytes())
        self.assertIn("fork_dense", pool["methods"])
        self.assertTrue(any(s["method"] == "fork_dense" for p in pool["pairs"] for s in p["sources"]))
        original["rows"][0]["text_sha256"] = "f" * 64
        (fork_dir / "manifest.json").write_text(json.dumps(original), encoding="utf8")
        with self.assertRaisesRegex(ValueError, "fork index rows"):
            create_pool(self.corpus, self.index, self.graph, self.root / "bad", fork_index=fork_dir)
        original["rows"][0]["text_sha256"] = sha256(corpus["repositories"][0]["description"].encode()).hexdigest()
        original["encoder"]["max_tokens"] = 100
        (fork_dir / "manifest.json").write_text(json.dumps(original), encoding="utf8")
        with self.assertRaisesRegex(ValueError, "same encoder settings"):
            create_pool(self.corpus, self.index, self.graph, self.root / "bad", fork_index=fork_dir)

    def test_score_uses_only_new_retrievals_with_judged_duplicate_status(self):
        create_pool(self.corpus, self.index, self.graph, self.out, sample_size=6, top_k=2)
        review = self.out / "review.csv"
        with review.open(encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            fields = reader.fieldnames
            rows = list(reader)
        for row in rows:
            row["judgment"] = "same_function"
            row["duplicate_or_fork"] = "no"
        with review.open("w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)
        report = self.root / "metrics.json"
        results = score_pool(self.out / "pool.json", review, report)
        for value in results.values():
            self.assertGreater(value["eligible"], 0)
            self.assertEqual(value["precision"], 1)
            self.assertLess(value["wilson_95"][0], 1)
        with self.assertRaisesRegex(ValueError, "already exists"):
            score_pool(self.out / "pool.json", review, report)
        rows[0]["judgment"] = "invented"
        with review.open("w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)
        with self.assertRaisesRegex(ValueError, "invalid"):
            score_pool(self.out / "pool.json", review, self.root / "bad.json")
