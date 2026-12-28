import json
import unittest
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import numpy as np

from pauk.similarity.index import DIMENSIONS, build_index


class IndexTests(unittest.TestCase):
    def test_invalid_encoding_limits_fail_before_loading_inputs_or_model(self):
        for kwargs in ({"batch_size": True}, {"batch_size": 1.5}, {"batch_size": 0},
                       {"max_tokens": True}, {"max_tokens": 512.5}, {"max_tokens": 8193}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                build_index(Path("nonexistent-corpus"), Path("nonexistent-output"), **kwargs)

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.corpus = self.root / "corpus"
        self.corpus.mkdir()
        self.out = self.root / "index"
        self.model = Mock()
        self.model.encode.side_effect = lambda texts, **kw: np.ones((len(texts), DIMENSIONS), dtype=np.float32)

    def write_corpus(self, texts):
        rows = [{"id": key, "text": text, "text_sha256": sha256(text.encode()).hexdigest() if text else None,
                 "skip_reason": None if text else "no_descriptive_text",
                 "fragments": [{"source": "readme", "text": text}] if text else []} for key, text in texts]
        data = {"schema_version": 1, "snapshot_sha256": "a" * 64, "cleaner_version": 1, "repositories": rows}
        (self.corpus / "manifest.json").write_text(json.dumps(data), encoding="utf8")

    def build(self, **kwargs):
        with patch("pauk.similarity.index._load_encoder", return_value=self.model) as loader:
            result = build_index(self.corpus, self.out, **kwargs)
        return result, loader

    def test_map_encoder_loads_pinned_qwen_in_float32_without_a_query_prompt(self):
        self.write_corpus([("a", "Extract audio features.")])
        torch, transformers = Mock(), Mock()
        transformers.SentenceTransformer.side_effect = [OSError("not cached"), self.model]
        with patch.dict("sys.modules", torch=torch, sentence_transformers=transformers):
            build_index(self.corpus, self.out)
        encoder = json.loads((self.out / "manifest.json").read_bytes())["encoder"]
        self.assertEqual(encoder["model"], "Qwen/Qwen3-Embedding-0.6B")
        self.assertEqual(encoder["revision"], "97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3")
        local, download = transformers.SentenceTransformer.call_args_list
        self.assertEqual(local.kwargs, dict(download.kwargs, local_files_only=True))
        self.assertEqual(download.args, (encoder["model"],))
        self.assertEqual(download.kwargs["revision"], encoder["revision"])
        self.assertEqual(download.kwargs["model_kwargs"]["dtype"], torch.float32)
        self.assertEqual(self.model.max_seq_length, 512)
        self.assertEqual(self.model.encode.call_args.kwargs["prompt"], "")
        self.assertEqual(encoder["document_prefix"], "")

    def test_sorted_rows_empty_and_cache_reuse(self):
        self.write_corpus([("z", "one"), ("a", "two"), ("skip", "")])
        result, _ = self.build(batch_size=1)
        manifest = json.loads((self.out / "manifest.json").read_bytes())
        self.assertEqual([r["id"] for r in manifest["rows"]], ["a", "z"])
        self.assertEqual(result["skipped"], 1)
        matrix = np.load(self.out / manifest["matrix"], allow_pickle=False)
        np.testing.assert_allclose(np.linalg.norm(matrix, axis=1), 1)
        result2, loader = self.build()
        loader.assert_not_called()
        self.assertEqual(result2["version"], result["version"])
        self.assertEqual(result2["cached_texts"], 2)
        self.write_corpus([])
        self.build()
        manifest = json.loads((self.out / "manifest.json").read_bytes())
        self.assertEqual(np.load(self.out / manifest["matrix"]).shape, (0, DIMENSIONS))

    def test_bad_corpus_and_vectors_rejected(self):
        self.write_corpus([("same", "one"), ("same", "two")])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.build()
        self.write_corpus([("one", "one")])
        for bad in [np.zeros((1, DIMENSIONS)), np.full((1, DIMENSIONS), np.nan), np.ones((1, 2))]:
            self.model.encode.return_value = bad
            self.model.encode.side_effect = None
            with self.subTest(shape=bad.shape), self.assertRaises(ValueError):
                self.build()
        self.assertFalse((self.out / "manifest.json").exists())

    def test_interruption_preserves_manifest_and_recovers_batches(self):
        self.write_corpus([("a", "one")])
        self.build(batch_size=1)
        old = (self.out / "manifest.json").read_bytes()
        self.write_corpus([("a", "one"), ("b", "two"), ("c", "three")])
        self.model.encode.side_effect = [np.ones((1, DIMENSIONS)), RuntimeError("interrupted")]
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.build(batch_size=1)
        self.assertEqual((self.out / "manifest.json").read_bytes(), old)
        self.model.encode.side_effect = None
        self.model.encode.return_value = np.ones((1, DIMENSIONS))
        result, _ = self.build(batch_size=1)
        self.assertEqual(result["encoded_texts"], 1)
        self.assertEqual(result["cached_texts"], 2)

    def test_corrupted_cache_recomputed_and_same_output_rejected(self):
        self.write_corpus([("a", "one")])
        self.build()
        cache = next((self.out / "cache").glob("*/*"))
        cache.write_bytes(b"invalid")
        result, _ = self.build()
        self.assertEqual(result["encoded_texts"], 1)
        with self.assertRaises(ValueError):
            build_index(self.corpus, self.corpus)

    def test_cleaner_version_invalidates_cache_and_preserves_old_index_version(self):
        self.write_corpus([("a", "Extracts audio features.")])
        first, _ = self.build()
        old_manifest = (self.out / "manifest.json").read_bytes()
        path = self.corpus / "manifest.json"
        data = json.loads(path.read_bytes())
        data["cleaner_version"] = 2
        path.write_text(json.dumps(data), encoding="utf8")
        second, _ = self.build()
        self.assertEqual(second["encoded_texts"], 1)
        self.assertNotEqual(first["version"], second["version"])
        self.assertEqual(json.loads((self.out / "manifest.json").read_bytes())["cleaner_version"], 2)
        self.assertEqual((self.out / "versions" / f"{first['version']}.json").read_bytes(), old_manifest)

    def test_versioned_corpus_rejects_overlapping_output_before_any_writes(self):
        self.write_corpus([("a", "one")])
        original = (self.corpus / "manifest.json").read_bytes()
        version = self.corpus / "versions" / f"{sha256(original).hexdigest()}.json"
        version.parent.mkdir()
        version.write_bytes(original)
        before = {p.relative_to(self.corpus): p.read_bytes() for p in self.corpus.rglob("*") if p.is_file()}
        outputs = [self.corpus, self.corpus / "versions", self.corpus / "blobs",
                   self.corpus / "nested" / "index", self.corpus / ".." / "corpus", self.root]
        with patch("pauk.similarity.index._load_encoder") as loader:
            for output in outputs:
                with self.subTest(output=output), self.assertRaisesRegex(ValueError, "separate from the corpus"):
                    build_index(version, output)
            loader.assert_not_called()
        self.assertEqual(before, {p.relative_to(self.corpus): p.read_bytes()
                                  for p in self.corpus.rglob("*") if p.is_file()})
        self.assertFalse((self.corpus / "nested").exists())
        self.assertFalse((self.root / "cache").exists())

    def test_versioned_corpus_builds_external_index_without_rewriting_sources(self):
        self.write_corpus([("a", "cleaned")])
        manifest = self.corpus / "manifest.json"
        original = manifest.read_bytes()
        version = self.corpus / "versions" / f"{sha256(original).hexdigest()}.json"
        version.parent.mkdir()
        version.write_bytes(original)
        with patch("pauk.similarity.index._load_encoder", return_value=self.model):
            result = build_index(version, self.out)
        self.assertEqual(result["rows"], 1)
        self.assertEqual(self.model.encode.call_args.args[0], ["cleaned"])
        self.assertEqual(manifest.read_bytes(), original)
        self.assertEqual(version.read_bytes(), original)

    def test_output_alias_cannot_bypass_corpus_protection(self):
        self.write_corpus([("a", "one")])
        alias = self.root / "alias"
        try:
            alias.symlink_to(self.corpus, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"directory symlinks unavailable: {exc}")
        with self.assertRaisesRegex(ValueError, "separate from the corpus"):
            build_index(self.corpus, alias)

    def test_metadata_variant_orders_fields_and_uses_cleaned_readme_once(self):
        self.write_corpus([("a", "Extracts audio features.\nUses neural networks."), ("skip", "")])
        path = self.corpus / "manifest.json"
        data = json.loads(path.read_bytes())
        data["repositories"][0].update({
            "name": " AudioTool ", "description": "Raw description must not be used.",
            "topics": ["audio", "machine-learning", " "],
            "fragments": [{"source": "description", "text": "Extracts audio features."},
                          {"source": "readme", "text": "Uses neural networks."}],
        })
        path.write_text(json.dumps(data), encoding="utf8")
        result, _ = self.build()
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(self.model.encode.call_args.args[0], [
            "AudioTool\nExtracts audio features.\naudio machine-learning\nUses neural networks."])
        manifest = json.loads((self.out / "manifest.json").read_bytes())
        self.assertEqual(manifest["encoder"]["text_variant"], "metadata-cleaned")
        self.assertEqual(manifest["rows"][0]["text_sha256"], sha256(self.model.encode.call_args.args[0][0].encode()).hexdigest())
        result, loader = self.build()
        loader.assert_not_called()
        self.assertEqual(result["cached_texts"], 1)

    def test_concurrent_manifest_replacement_cannot_mix_text_and_provenance(self):
        self.write_corpus([("a", "Extracts audio features.")])
        path = self.corpus / "manifest.json"
        original = path.read_bytes()
        replacement = json.loads(original)
        replacement["repositories"][0]["name"] = "Different snapshot"
        read = Path.read_bytes

        def replace_after_read(source):
            data = read(source)
            if source == path:
                path.write_text(json.dumps(replacement), encoding="utf-8")
            return data

        with patch.object(Path, "read_bytes", replace_after_read):
            self.build()
        manifest = json.loads((self.out / "manifest.json").read_bytes())
        self.assertEqual(manifest["corpus_sha256"], sha256(original).hexdigest())
        self.assertEqual(self.model.encode.call_args.args[0], ["Extracts audio features."])

    def test_metadata_variant_allows_missing_metadata_but_validates_fragments(self):
        self.write_corpus([("a", "Extracts audio features.")])
        path = self.corpus / "manifest.json"
        data = json.loads(path.read_bytes())
        row = data["repositories"][0]
        row["fragments"] = [{"source": "readme", "text": row["text"]}]
        path.write_text(json.dumps(data), encoding="utf8")
        self.build()
        self.assertEqual(self.model.encode.call_args.args[0], [row["text"]])
        for invalid in ({"name": 42}, {"topics": "python"}, {"topics": [None]},
                        {"fragments": []}, {"fragments": [{"source": "readme", "text": "Other text"}]},
                        {"fragments": [{"source": "unknown", "text": row["text"]}]}):
            with self.subTest(invalid=invalid):
                bad = {**row, **invalid}
                path.write_text(json.dumps({**data, "repositories": [bad]}), encoding="utf8")
                with self.assertRaises(ValueError):
                    self.build()

    def test_metadata_variant_rejects_description_after_readme_and_handles_empty_corpus(self):
        text = "Extracts audio features.\nSupports speech analysis."
        self.write_corpus([("a", text)])
        path = self.corpus / "manifest.json"
        data = json.loads(path.read_bytes())
        data["repositories"][0]["fragments"] = [
            {"source": "readme", "text": "Extracts audio features."},
            {"source": "description", "text": "Supports speech analysis."}]
        path.write_text(json.dumps(data), encoding="utf8")
        with self.assertRaisesRegex(ValueError, "description must precede"):
            self.build()
        self.write_corpus([])
        result, loader = self.build()
        loader.assert_not_called()
        self.assertEqual(result["rows"], 0)
