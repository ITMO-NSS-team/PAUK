import io
import json
import unittest
import zipfile
from argparse import Namespace
from contextlib import redirect_stdout
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch


@unittest.skipUnless(find_spec("sklearn"), "requires scikit-learn")
class SimilaritySweepTests(unittest.TestCase):
    def test_package_archive_excludes_machine_local_files_and_keeps_package_resources(self):
        from scripts.repository_similarity_sweep import archive_package

        with TemporaryDirectory() as folder:
            root = Path(folder)
            package = root / "pauk"
            files = ("__init__.py", "similarity/labeling.md", "gui/web/src/main.ts",
                     "gui/web/node_modules/dependency/index.js", "__pycache__/main.pyc",
                     "gui/web/dist/index.html", ".venv/installed.py", ".env", "debug.log")
            for name in files:
                path = package / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("test", encoding="utf-8")
            archive_package(package, root / "source.zip")
            with zipfile.ZipFile(root / "source.zip") as archive:
                self.assertEqual(set(archive.namelist()),
                                 {"pauk/__init__.py", "pauk/similarity/labeling.md", "pauk/gui/web/src/main.ts"})

    def test_empty_tfidf_vocabulary_keeps_dense_runs_and_completion_marker_is_last(self):
        import numpy as np

        from pauk.similarity.corpus import collect
        from pauk.similarity.index import DIMENSIONS, build_index
        from scripts.repository_similarity_sweep import run, write_json

        with TemporaryDirectory() as folder:
            root = Path(folder)
            args = Namespace(**{name: root / name for name in
                                ("corpus", "index", "fork_index", "snapshot", "graph", "out")}, seed=7)
            rows = [{"id": str(i), "description": "shared graph"} for i in range(2)]
            args.snapshot.write_text(json.dumps({"repositories": rows}), encoding="utf-8")
            collect(args.snapshot, args.corpus, root / "readmes", Mock())
            encoder = Mock(encode=Mock(side_effect=lambda texts, **_: np.ones((len(texts), DIMENSIONS), dtype=np.float32)))
            with patch("pauk.similarity.index._load_encoder", return_value=encoder):
                build_index(args.corpus, args.index)
                build_index(args.corpus, args.fork_index, text_variant="fork")
            args.graph.write_text(json.dumps({"repos": [{"key": r["id"], "label": r["id"]} for r in rows],
                                              "repo_edges": [], "departments": []}), encoding="utf-8")
            stale = args.corpus / "sweep" / "inputs" / "corpus"
            stale.mkdir(parents=True)
            (stale / "unrelated.bin").write_bytes(b"do not copy")
            coordinates = {row["id"]: [0, 0] for row in rows}
            with patch("scripts.repository_similarity_sweep.layout", return_value=coordinates), redirect_stdout(io.StringIO()):
                run(args)
            result = json.loads((args.out / "manifest.json").read_bytes())
            self.assertEqual(result["runs"], 144)
            self.assertFalse(result["tfidf"]["available"])
            self.assertFalse((args.out / "inputs/corpus/sweep").exists())
            self.assertEqual((args.out / "inputs/graph_snapshot.json").read_bytes(), args.snapshot.read_bytes())
            self.assertEqual((args.out / "inputs/graph-data.json").read_bytes(), args.graph.read_bytes())
            self.assertTrue((args.out / "code/pyproject.toml").is_file())
            self.assertTrue((args.out / "code/uv.lock").is_file())
            self.assertTrue((args.out / "code/README.md").is_file())
            instructions = (args.out / "REPRODUCE.txt").read_text(encoding="utf-8")
            self.assertIn("--seed 7", instructions)
            self.assertNotIn(str(root), instructions)

            def fail_inventory(path, data):
                if path.name == "sha256.json":
                    raise OSError("disk full")
                write_json(path, data)

            args.out = root / "interrupted"
            with (patch("scripts.repository_similarity_sweep.layout", return_value=coordinates),
                  patch("scripts.repository_similarity_sweep.write_json", side_effect=fail_inventory),
                  redirect_stdout(io.StringIO()), self.assertRaisesRegex(OSError, "disk full")):
                run(args)
            self.assertFalse((args.out / "manifest.json").exists())
            self.assertTrue((args.out / "index.html").is_file())
            with self.assertRaisesRegex(ValueError, "new or empty"):
                run(args)

    def test_full_grid_preserves_inputs_and_supports_description_only_repositories(self):
        import numpy as np

        from pauk.similarity.corpus import collect
        from pauk.similarity.index import DIMENSIONS, build_index
        from scripts.repository_similarity_sweep import run

        with TemporaryDirectory() as directory:
            root = Path(directory)
            args = Namespace(**{name: root / name for name in
                                ("corpus", "index", "fork_index", "snapshot", "graph", "out")}, seed=42)
            rows = [{"id": str(i), "description": text} for i, text in enumerate(
                ("Processes audio", "Models ocean", "Analyzes solar", "Renders terrain"))]
            args.snapshot.write_text(json.dumps({"repositories": rows}))
            client = Mock()
            collect(args.snapshot, args.corpus, root / "readmes", client)
            client.get_readme.assert_not_called()
            vectors = np.zeros((4, DIMENSIONS), dtype=np.float32)
            vectors[:, 0] = 1
            with patch("pauk.similarity.index._load_encoder", return_value=Mock(encode=Mock(return_value=vectors))):
                build_index(args.corpus, args.index)
                build_index(args.corpus, args.fork_index, text_variant="fork")
            args.graph.write_text(json.dumps({"repos": [{"key": row["id"], "label": row["id"]} for row in rows],
                                              "repo_edges": [], "departments": []}))
            before = {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}
            with (patch("scripts.repository_similarity_sweep.layout", return_value={row["id"]: [0, 0] for row in rows}),
                  redirect_stdout(io.StringIO())):
                run(args)
            comparison = json.loads((args.out / "comparison.json").read_bytes())
            self.assertEqual(len(comparison), 216)
            self.assertEqual({row["method"] for row in comparison}, {"bge_cleaned", "bge_fork", "tfidf"})
            self.assertTrue(all(row["same_owner_pairs"] == 0 for row in comparison))
            self.assertTrue((args.out / "manifest.json").is_file())
            self.assertTrue((args.out / "index.html").is_file())
            for relative, content in before.items():
                self.assertEqual((root / relative).read_bytes(), content)
            source = args.out / "inputs" / "corpus"
            original = {p.relative_to(args.corpus): p.read_bytes() if p.is_file() else None
                        for p in args.corpus.rglob("*")}
            copied = {p.relative_to(source): p.read_bytes() if p.is_file() else None for p in source.rglob("*")}
            self.assertEqual(original, copied)

    def test_owner_metrics_handle_missing_malformed_and_cross_host_urls(self):
        from scripts.repository_similarity_sweep import repository_owner

        for value in (None, "", "bad-url", "https://github.com/owner", "https://[", "file:///owner/repo",
                      "https://github.com/../repo", "https://token@github.com/owner/repo"):
            with self.subTest(value=value):
                self.assertIsNone(repository_owner(value))
        self.assertEqual(repository_owner("http://www.github.com/Owner/Repo.git/"), ("github.com", "owner"))
        self.assertNotEqual(repository_owner("https://github.com/owner/repo"),
                            repository_owner("https://gitlab.com/owner/repo"))

    def test_symlink_alias_into_corpus_is_rejected_before_writes(self):
        from scripts.repository_similarity_sweep import run

        with TemporaryDirectory() as directory:
            root = Path(directory)
            corpus, alias = root / "corpus", root / "alias"
            corpus.mkdir()
            try:
                alias.symlink_to(corpus, target_is_directory=True)
            except OSError as exc:
                self.skipTest(f"directory symlinks unavailable: {exc}")
            args = Namespace(corpus=corpus, index=root / "index", fork_index=root / "fork",
                             snapshot=root / "snapshot.json", graph=root / "graph.json", out=alias / "sweep")
            with self.assertRaisesRegex(ValueError, "output must be separate"):
                run(args)
            self.assertEqual(list(corpus.iterdir()), [])

    def test_overlapping_paths_are_rejected_before_any_writes(self):
        from scripts.repository_similarity_sweep import run

        with TemporaryDirectory() as directory:
            root = Path(directory)
            inputs = {name: root / name for name in ("corpus", "index", "fork_index")}
            for source in inputs.values():
                source.mkdir()
                (source / "source.bin").write_bytes(b"unchanged source")
            inputs.update(snapshot=root / "snapshot.json", graph=root / "graph.json")
            inputs["snapshot"].write_text("{}")
            inputs["graph"].write_text("{}")
            before = {p.relative_to(root): p.read_bytes() if p.is_file() else None for p in root.rglob("*")}
            outputs = [root, root / "corpus", root / "corpus" / "sweep",
                       root / "corpus" / "nested" / ".." / "sweep",
                       root / "index" / "sweep", root / "fork_index" / "sweep",
                       inputs["snapshot"], inputs["graph"],
                       Path(__file__).resolve().parents[2] / "pauk" / "sweep"]
            for out in outputs:
                with self.subTest(out=out), patch("scripts.repository_similarity_sweep._read_corpus") as read:
                    with self.assertRaisesRegex(ValueError, "output must be separate"):
                        run(Namespace(**inputs, out=out))
                    read.assert_not_called()
                    after = {p.relative_to(root): p.read_bytes() if p.is_file() else None for p in root.rglob("*")}
                    self.assertEqual(after, before)

    def test_separate_output_passes_path_validation(self):
        from scripts.repository_similarity_sweep import run

        with TemporaryDirectory() as directory:
            root = Path(directory)
            args = Namespace(**{name: root / name for name in
                                ("corpus", "index", "fork_index", "snapshot", "graph", "out")})
            with (patch("scripts.repository_similarity_sweep._read_corpus", side_effect=RuntimeError("input reached")),
                  self.assertRaisesRegex(RuntimeError, "input reached")):
                run(args)
            self.assertFalse(args.out.exists())

    def test_semantic_previews_are_rejected_including_mixed_rounded_weights(self):
        from scripts.repository_similarity_sweep import baseline_weights

        for via in (["semantic"], ["pub", "semantic"], ["owner", "semantic"]):
            graph = {"repos": [{"key": str(i)} for i in range(8)],
                     "repo_edges": [{"s": "0", "t": "1", "w": 1.33, "via": via, "semantic_score": .657}]}
            with self.subTest(via=via), self.assertRaisesRegex(ValueError, "without --similarity-edges"):
                baseline_weights(graph, [str(i) for i in range(8)])

    def test_original_and_legacy_graph_weights_are_preserved(self):
        from scripts.repository_similarity_sweep import baseline_weights, structural_metrics

        graph = {"repos": [{"key": str(i)} for i in range(8)], "repo_edges": []}
        nodes, weights = baseline_weights(graph, [str(i) for i in range(8)])
        self.assertEqual(structural_metrics(nodes, weights)["isolated"], 8)
        for via in (None, ["pub", "owner"]):
            graph["repo_edges"] = [{"s": "1", "t": "0", "w": 1.33, **({"via": via} if via else {})}]
            self.assertEqual(baseline_weights(graph, nodes)[1], {("0", "1"): 1.33})

    def test_baseline_graph_validation_is_not_bypassed(self):
        from scripts.repository_similarity_sweep import baseline_weights

        for edges in ([{"s": "0", "t": "missing", "w": 1, "via": ["semantic"]}],
                      [{"s": "0", "t": "1", "w": float("nan")}],
                      [{"s": "0", "t": "1", "w": 1}, {"s": "1", "t": "0", "w": 2}]):
            with self.subTest(edges=edges), self.assertRaises(ValueError):
                baseline_weights({"repos": [{"key": "0"}, {"key": "1"}], "repo_edges": edges}, ["0", "1"])

    def test_selection_matches_expected_union_mutual_and_boundary(self):
        import numpy as np

        from scripts.repository_similarity_sweep import select_pairs

        scores = np.array([[1, .8, .8], [.8, 1, .7], [.8, .7, 1]])
        union = select_pairs(["a", "b", "c"], scores, 1, .8, False)
        mutual = select_pairs(["a", "b", "c"], scores, 1, .8, True)
        self.assertEqual([(p["a"], p["b"]) for p in union], [("a", "b"), ("a", "c")])
        self.assertEqual([(p["a"], p["b"]) for p in mutual], [("a", "b")])
        self.assertEqual(select_pairs(["a", "b", "c"], scores, 1, .81, False), [])

    def test_structural_metrics_count_unconnected_repositories(self):
        from scripts.repository_similarity_sweep import structural_metrics

        metrics = structural_metrics(["a", "b", "c"], [("a", "b")])
        self.assertEqual(metrics, {"edges": 1, "isolated": 1, "largest_component": 2,
                                   "components": 2, "max_degree": 1})
