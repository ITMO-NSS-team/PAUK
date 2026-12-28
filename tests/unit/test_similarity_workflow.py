import contextlib
import io
import json
import shutil
import unittest
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import numpy as np

from pauk.cli import _build_parser, main
from pauk.gui.graph_builder.tests import test_graph_builder
from pauk.similarity.index import DIMENSIONS, build_index
from pauk.similarity.workflow import build_map


class SelectedProfileBuildTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.snapshot = self.root / "snapshot.json"
        self.out = self.root / "output"
        self.corpus = self.root / "corpus"
        self.index = self.root / "index"
        self.cache = self.root / "readmes"
        self.db = test_graph_builder.BuildGraphDataIntegrationTest._sample_db()
        original = self.db["repositories"][0]
        self.db["repositories"] = [{**original, "id": rid, "name": rid, "description": "Analyze acoustic measurements",
                                     "topics": ["audio"], "url": f"https://github.com/owner{i}/audio"}
                                    for i, rid in enumerate(("R1", "R2", "R3"))]
        self.snapshot.write_text(json.dumps(self.db), encoding="utf-8")
        self.corpus.mkdir()
        rows = []
        for repository in self.db["repositories"]:
            body = "Extract acoustic features from recordings."
            text = repository["description"] + "\n" + body
            rows.append({**repository, "readme": None, "text": text, "text_sha256": sha256(text.encode()).hexdigest(),
                         "skip_reason": None, "fragments": [{"source": "description", "text": repository["description"]},
                                                            {"source": "readme", "text": body}]})
        self.corpus_file = self.corpus / "manifest.json"
        self.corpus_file.write_text(json.dumps({"schema_version": 1, "snapshot_sha256": sha256(self.snapshot.read_bytes()).hexdigest(),
                                              "cleaner_version": 4, "repositories": rows}), encoding="utf-8")
        self.encoder = Mock()
        self.encoder.encode.side_effect = lambda texts, **kwargs: np.ones((len(texts), DIMENSIONS), dtype=np.float32)
        with patch("pauk.similarity.index._load_encoder", return_value=self.encoder):
            build_index(self.corpus, self.index)

    def build(self, **kwargs):
        return build_map(self.snapshot, self.out, **{"corpus": self.corpus, "index": self.index, **kwargs})

    def test_real_reused_index_to_both_site_exports_without_network_or_encoder(self):
        before = self.corpus_file.read_bytes(), (self.index / "manifest.json").read_bytes()
        with patch("pauk.similarity.workflow.collect") as collector, patch("pauk.similarity.workflow.build_index") as encoder:
            result = self.build()
        collector.assert_not_called()
        encoder.assert_not_called()
        self.assertEqual(result["profile"], "qwen3-metadata-v2")
        self.assertEqual(result["semantic_pairs"], 3)
        report = json.loads((self.out / "build.json").read_bytes())
        self.assertEqual(report["profile"]["name"], result["profile"])
        self.assertEqual(report["profile"]["model"], "Qwen/Qwen3-Embedding-0.6B")
        neighbors = json.loads((self.out / "neighbors/manifest.json").read_bytes())
        for field, value in (("top_k", 3), ("min_score", 0.639392), ("mutual", False)):
            self.assertEqual(report["profile"][field], value)
            self.assertEqual(neighbors[field], value)
        self.assertTrue(report["reused_index"])
        self.assertTrue(report["reused_corpus"])
        self.assertEqual(len(report["artifacts_sha256"]), 8)
        for scope in ("private", "public"):
            graph = json.loads((self.out / "site" / scope / "graph-data.json").read_bytes())
            semantic = [edge for edge in graph["repo_edges"] if "semantic" in edge.get("via", [])]
            self.assertEqual(len(semantic), 3)
            self.assertTrue(all(edge["semantic_score"] >= 0.639392 for edge in semantic))
            repos = json.loads((self.out / "site" / scope / "repos-detail.json").read_bytes())
            self.assertEqual(sum(len(row.get("similar_repos", [])) for row in repos), 6)
        self.assertEqual(before, (self.corpus_file.read_bytes(), (self.index / "manifest.json").read_bytes()))

    def test_encoder_parameters_cannot_silently_drift_from_profile(self):
        path = self.index / "manifest.json"
        original = path.read_bytes()
        for field, value in (("model", "other"), ("revision", "other"), ("max_tokens", 1024),
                             ("text_variant", "cleaned"), ("document_prefix", "Query: ")):
            data = json.loads(original)
            data["encoder"][field] = value
            path.write_text(json.dumps(data), encoding="utf-8")
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.build()
            self.assertFalse(self.out.exists())
        path.write_bytes(original)

    def test_snapshot_and_repository_coverage_mismatch_fail_before_writes(self):
        original = self.snapshot.read_bytes()
        self.snapshot.write_bytes(original + b" ")
        with self.assertRaisesRegex(ValueError, "different snapshot"):
            self.build()
        self.assertFalse(self.out.exists())
        self.snapshot.write_bytes(original)
        data = json.loads(self.corpus_file.read_bytes())
        data["repositories"].pop()
        self.corpus_file.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "IDs differ"):
            self.build()
        self.assertFalse(self.out.exists())

    def test_incomplete_snapshot_fails_before_github_encoding_or_output(self):
        del self.db["publications"]
        self.snapshot.write_text(json.dumps(self.db), encoding="utf-8")
        client = Mock()
        with self.assertRaisesRegex(ValueError, "missing tables.*publications"):
            build_map(self.snapshot, self.out, client=client, readme_cache=self.cache)
        client.get_readme_result.assert_not_called()
        self.assertFalse(self.cache.exists())
        self.assertFalse(self.out.exists())

    def test_protects_inputs_and_rejects_nonempty_output(self):
        before = {str(p): p.read_bytes() for folder in (self.corpus, self.index) for p in folder.rglob("*") if p.is_file()}
        for out in (self.root, self.corpus, self.corpus / "child", self.index, self.index / "child"):
            with self.subTest(out=out), self.assertRaisesRegex(ValueError, "separate"):
                build_map(self.snapshot, out, corpus=self.corpus, index=self.index)
        self.assertEqual(before, {str(p): p.read_bytes() for folder in (self.corpus, self.index)
                                  for p in folder.rglob("*") if p.is_file()})
        self.out.mkdir()
        (self.out / "keep.txt").write_text("previous result", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "new or empty"):
            self.build()
        self.assertEqual((self.out / "keep.txt").read_text(encoding="utf-8"), "previous result")

    def test_versioned_manifests_preserve_their_actual_source_roots(self):
        corpus_version = self.corpus / "versions" / (sha256(self.corpus_file.read_bytes()).hexdigest() + ".json")
        corpus_version.parent.mkdir()
        corpus_version.write_bytes(self.corpus_file.read_bytes())
        index_version = next((self.index / "versions").glob("*.json"))
        with self.assertRaisesRegex(ValueError, "separate"):
            build_map(self.snapshot, self.corpus / "nested", corpus=corpus_version, index=index_version)
        result = self.build(corpus=corpus_version, index=index_version)
        self.assertEqual(result["semantic_pairs"], 3)

    def test_invalid_flags_do_not_write_or_encode(self):
        cases = ({"corpus": None}, {"refresh": True}, {"batch_size": 0}, {"batch_size": True},
                 {"seed": True}, {"seed": -1}, {"seed": 2**32})
        for kwargs in cases:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.build(**kwargs)
            self.assertFalse(self.out.exists())

    def test_pre_v2_cleaner_is_rejected_before_index_validation_or_writes(self):
        data = json.loads(self.corpus_file.read_bytes())
        data["cleaner_version"] = 1
        self.corpus_file.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "cleaner version 2"):
            self.build()
        self.assertFalse(self.out.exists())

    def test_source_manifest_change_during_export_cannot_complete_the_run(self):
        from pauk.gui.graph_builder.builder import write_site_data

        def export_then_change_index(*args, **kwargs):
            result = write_site_data(*args, **kwargs)
            path = self.index / "manifest.json"
            path.write_bytes(path.read_bytes() + b" ")
            return result

        with patch("pauk.similarity.workflow.write_site_data", side_effect=export_then_change_index), \
                self.assertRaisesRegex(ValueError, "changed during"):
            self.build()
        self.assertFalse((self.out / "build.json").exists())

    def test_readme_cache_is_also_protected(self):
        with self.assertRaisesRegex(ValueError, "separate"):
            build_map(self.snapshot, self.cache / "build", corpus=self.corpus, index=self.index, readme_cache=self.cache)
        self.assertFalse(self.cache.exists())

    def test_collect_encode_path_uses_selected_settings_and_can_refresh(self):
        client = Mock()

        def collect_local(snapshot, out, cache, passed_client, **kwargs):
            self.assertEqual(passed_client, client)
            self.assertTrue(kwargs["refresh"])
            shutil.copytree(self.corpus, out)

        with patch("pauk.similarity.workflow.collect", side_effect=collect_local) as collector, \
                patch("pauk.similarity.index._load_encoder", return_value=self.encoder) as loader:
            result = build_map(self.snapshot, self.out, client=client, readme_cache=self.cache, refresh=True)
        collector.assert_called_once()
        loader.assert_called_once_with(512)
        self.assertEqual(result["semantic_pairs"], 3)
        report = json.loads((self.out / "build.json").read_bytes())
        self.assertFalse(report["reused_corpus"])
        self.assertFalse(report["reused_index"])
        self.assertEqual(report["encoder"]["text_variant"], "metadata-cleaned")

    def test_failed_site_does_not_write_completion_marker_or_overwrite_partial_run(self):
        with patch("pauk.similarity.workflow.write_site_data", side_effect=RuntimeError("layout interrupted")), \
                self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.build()
        self.assertTrue((self.out / "neighbors/manifest.json").exists())
        self.assertFalse((self.out / "build.json").exists())
        with self.assertRaisesRegex(ValueError, "new or empty"):
            self.build()

    def test_cli_parses_selected_build_without_changing_generic_neighbor_defaults(self):
        parser = _build_parser()
        args = parser.parse_args(["similarity", "build", "--snapshot", str(self.snapshot), "--out", str(self.out),
                                  "--corpus", str(self.corpus), "--index", str(self.index)])
        self.assertEqual(args.seed, 42)
        self.assertEqual(args.batch_size, 8)
        neighbors = parser.parse_args(["similarity", "neighbors", "--index", str(self.index),
                                       "--out", str(self.out), "--top-k", "1"])
        self.assertEqual(neighbors.min_score, -1)
        self.assertFalse(neighbors.mutual)

    def test_cli_reuse_does_not_construct_a_github_client(self):
        argv = ["pauk", "similarity", "build", "--snapshot", str(self.snapshot), "--out", str(self.out),
                "--corpus", str(self.corpus), "--index", str(self.index)]
        with patch("sys.argv", argv), patch("pauk.sources.github.GitHubClient") as client, \
                patch("pauk.similarity.workflow.build_map", return_value={"profile": "qwen3-metadata-v2"}) as build, \
                contextlib.redirect_stdout(io.StringIO()):
            main()
        client.assert_not_called()
        self.assertEqual(build.call_args.kwargs["index"], self.index)


if __name__ == "__main__":
    unittest.main()
