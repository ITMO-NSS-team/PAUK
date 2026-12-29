"""Selected-profile reviews and compatibility of persisted judgment files."""

import csv
import io
import json
import unittest
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import numpy as np

from pauk.cli import _build_parser, _dispatch
from pauk.similarity.evaluation import create_pool, score_pool
from pauk.similarity.index import DIMENSIONS, encoder_settings
from pauk.similarity.review_data import MAP_METHOD, map_profile
from tests.unit.similarity_fixtures import write_index


class SelectedReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.corpus, self.index, self.out = (self.root / name for name in ("corpus", "index", "out"))
        self.corpus.mkdir()
        repos = []
        for rid in ("a", "b", "c", "d"):
            body = f"Project {rid} analyzes generated graphs."
            digest = sha256(body.encode()).hexdigest()
            (self.corpus / "blobs").mkdir(exist_ok=True)
            (self.corpus / "blobs" / digest).write_bytes(body.encode())
            repos.append({"id": rid, "name": rid, "topics": ["graphs"], "text": body,
                          "text_sha256": digest, "skip_reason": None,
                          "fragments": [{"source": "readme", "text": body}],
                          "readme": {"path": "README.md", "blob": f"blobs/{digest}"}})
        repos.append({"id": "skipped", "text": "", "text_sha256": None, "skip_reason": "no_descriptive_text"})
        payload = json.dumps({"schema_version": 1, "snapshot_sha256": "b" * 64,
                              "cleaner_version": 4, "repositories": repos}).encode()
        (self.corpus / "manifest.json").write_bytes(payload)
        matrix = np.zeros((4, DIMENSIONS), dtype=np.float32)
        matrix[:, :2] = [[1, 0], [.8, .6], [.9, np.sqrt(.19)], [-1, 0]]
        rows = [{"id": row["id"], "text_sha256": sha256(f"{row['id']}\ngraphs\n{row['text']}".encode()).hexdigest()}
                for row in repos[:4]]
        self.matrix_path, self.manifest = write_index(
            self.index, rows, matrix, corpus_sha256=sha256(payload).hexdigest(), snapshot_sha256="b" * 64,
            cleaner_version=4, encoder=encoder_settings())
        self.graph = self.root / "graph.json"
        self.graph_data = {"snapshot_sha256": self.manifest["snapshot_sha256"],
                           "repos": [{"key": row["id"]} for row in repos],
                           "repo_edges": [{"s": "a", "t": "b", "via": ["pub"]}]}
        self.graph.write_text(json.dumps(self.graph_data), encoding="utf-8")

    def test_complete_new_output_is_blind_deterministic_and_uses_selected_parameters(self):
        result = create_pool(self.corpus, self.index, self.graph, self.out)
        self.assertEqual(result, {"semantic_pairs": 3, "new_pairs": 2})
        meta = json.loads((self.out / "pool.json").read_bytes())
        self.assertEqual({(pair["a"], pair["b"]) for pair in meta["pairs"]}, {("a", "c"), ("b", "c")})
        self.assertEqual(meta["profile"], map_profile())
        self.assertEqual(meta["methods"], [MAP_METHOD])
        review = list(csv.DictReader(io.StringIO((self.out / "review.csv").read_text(encoding="utf-8-sig"))))
        self.assertTrue(all(not row["judgment"] and not row["duplicate_or_fork"] for row in review))
        self.assertFalse({"score", "rank", "method", "already_linked"} & set(review[0]))
        self.assertIn("Project", review[0]["readme_a"])
        self.assertTrue((self.out / "instructions.md").is_file())
        other = self.root / "other"
        create_pool(self.corpus, self.index, self.graph, other)
        self.assertEqual((self.out / "pool.json").read_bytes(), (other / "pool.json").read_bytes())
        with self.assertRaisesRegex(ValueError, "new or empty"):
            create_pool(self.corpus, self.index, self.graph, self.out)
        scores = score_pool(self.out / "pool.json", self.out / "review.csv", self.root / "scores.json")
        self.assertIsNone(scores[MAP_METHOD]["primary_precision"])
        self.assertEqual(scores[MAP_METHOD]["unjudged"], 2)

    def test_same_repository_ids_do_not_allow_a_stale_or_unverifiable_graph(self):
        # The older graph predates the shared publication linking a and b.
        self.graph_data["repo_edges"] = []
        for digest in ("a" * 64, None):
            if digest is None:
                del self.graph_data["snapshot_sha256"]
            else:
                self.graph_data["snapshot_sha256"] = digest
            self.graph.write_text(json.dumps(self.graph_data), encoding="utf-8")
            with self.subTest(digest=digest):
                with self.assertRaisesRegex(ValueError, "snapshot.*gui build"):
                    create_pool(self.corpus, self.index, self.graph, self.out)
                self.assertFalse(self.out.exists())

    def test_semantic_previews_are_new_but_mixed_edges_remain_baseline(self):
        for via, expected in ((["semantic"], 3), (["semantic", "pub"], 2)):
            self.graph_data["repo_edges"][0]["via"] = via
            self.graph.write_text(json.dumps(self.graph_data), encoding="utf-8")
            with self.subTest(via=via):
                result = create_pool(self.corpus, self.index, self.graph, self.root / str(expected))
                self.assertEqual(result["new_pairs"], expected)

    def test_review_includes_a_pair_above_the_qwen_threshold_and_rejects_one_below(self):
        matrix = np.eye(4, DIMENSIONS, dtype=np.float32)
        matrix[2, :3] = [.65, .63, np.sqrt(1 - .65**2 - .63**2)]
        write_index(self.index, self.manifest["rows"], matrix, encoder=encoder_settings(),
                    corpus_sha256=self.manifest["corpus_sha256"], snapshot_sha256=self.manifest["snapshot_sha256"])
        create_pool(self.corpus, self.index, self.graph, self.out)
        meta = json.loads((self.out / "pool.json").read_bytes())
        self.assertEqual([(p["a"], p["b"]) for p in meta["pairs"]], [("a", "c")])

    def test_overlap_corrupt_inputs_and_mismatched_profiles_fail_without_writing(self):
        before = (self.corpus / "manifest.json").read_bytes()
        for out in (self.root, self.corpus / "review", self.index / "review"):
            with self.subTest(out=out), self.assertRaisesRegex(ValueError, "separate"):
                create_pool(self.corpus, self.index, self.graph, out)
        self.assertEqual((self.corpus / "manifest.json").read_bytes(), before)
        self.manifest["encoder"]["text_variant"] = "cleaned"
        (self.index / "manifest.json").write_text(json.dumps(self.manifest), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "text_variant"):
            create_pool(self.corpus, self.index, self.graph, self.out)
        self.assertFalse(self.out.exists())

    def test_corrupt_raw_readme_and_invalid_graph_do_not_create_review(self):
        corpus = json.loads((self.corpus / "manifest.json").read_bytes())
        blob = self.corpus / corpus["repositories"][0]["readme"]["blob"]
        body = blob.read_bytes()
        blob.write_bytes(b"corrupt")
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            create_pool(self.corpus, self.index, self.graph, self.out)
        self.assertFalse(self.out.exists())
        blob.write_bytes(body)
        self.graph_data["repos"].append(self.graph_data["repos"][0])
        self.graph.write_text(json.dumps(self.graph_data), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "IDs differ"):
            create_pool(self.corpus, self.index, self.graph, self.out)
        self.assertFalse(self.out.exists())

    def test_failed_write_has_no_completion_marker_and_keeps_partial_output(self):
        from pauk.storage.atomic import atomic_write_bytes

        def interrupted(path, payload):
            if path.name == "instructions.md":
                raise OSError("disk full")
            atomic_write_bytes(path, payload)

        with patch("pauk.similarity.evaluation.atomic_write_bytes", side_effect=interrupted), self.assertRaises(OSError):
            create_pool(self.corpus, self.index, self.graph, self.out)
        self.assertFalse((self.out / "pool.json").exists())
        original = (self.out / "review.csv").read_bytes()
        with self.assertRaisesRegex(ValueError, "new or empty"):
            create_pool(self.corpus, self.index, self.graph, self.out)
        self.assertEqual((self.out / "review.csv").read_bytes(), original)

    def test_score_rejects_ambiguous_or_truncated_review_rows(self):
        create_pool(self.corpus, self.index, self.graph, self.out)
        pool = self.out / "pool.json"
        ids = [row["pair_id"] for row in json.loads(pool.read_bytes())["pairs"]]
        review = self.root / "edited.csv"
        scores = self.root / "scores.json"
        for header, values, error in (("judgment", "same_function,no,unrelated", "duplicate columns"),
                                      ("comment", "same_function,no", "malformed rows")):
            review.write_text(f"pair_id,judgment,duplicate_or_fork,{header}\n"
                              + "".join(f"{key},{values}\n" for key in ids), encoding="utf-8")
            with self.subTest(header=header), self.assertRaisesRegex(ValueError, error):
                score_pool(pool, review, scores)
            self.assertFalse(scores.exists())

    def test_empty_selected_output_is_a_valid_empty_review(self):
        self.graph_data["repo_edges"] = [{"s": a, "t": b} for a, b in (("a", "b"), ("a", "c"), ("b", "c"))]
        self.graph.write_text(json.dumps(self.graph_data), encoding="utf-8")
        create_pool(self.corpus, self.index, self.graph, self.out)
        scores = score_pool(self.out / "pool.json", self.out / "review.csv", self.root / "scores.json")
        self.assertEqual(scores[MAP_METHOD]["new_retrieved"], 0)
        self.assertIsNone(scores[MAP_METHOD]["primary_precision"])

    def test_cli_exports_selected_review_and_rejects_removed_research_flags(self):
        parser = _build_parser()
        command = ["similarity", "pool", "--corpus", str(self.corpus), "--index", str(self.index),
                   "--graph", str(self.graph), "--out", str(self.out)]
        _dispatch(parser.parse_args(command), parser)
        self.assertTrue((self.out / "pool.json").exists())
        with patch("sys.stderr", new=io.StringIO()), self.assertRaises(SystemExit):
            parser.parse_args([*command, "--comparison-index", "fork", "c", "i"])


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
