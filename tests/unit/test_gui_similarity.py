import json
import unittest
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pauk.gui.graph_builder.builder import GraphDataBuilder, _similar_repositories, write_site_data
from pauk.gui.graph_builder.tests import test_graph_builder


class GuiSimilarityTest(unittest.TestCase):
    def test_semantic_pair_below_ordinary_top_k_does_not_inherit_discarded_reasons(self):
        from pauk.gui.graph_builder.config import REPO_EDGES

        db = test_graph_builder.BuildGraphDataIntegrationTest._sample_db()
        original = db["repositories"][0]
        db["repositories"] = [{**original, "id": rid, "name": rid, "url": f"https://github.com/owner/{rid}"}
                                for rid in ("R1", "R2", "R3", "R4")]
        db["repo_pubs"] = []
        db["repo_persons"] = []
        with patch("pauk.gui.graph_builder.layout.REPO_EDGES", replace(REPO_EDGES, top_k=1)):
            baseline, _ = GraphDataBuilder(db, 42).build()
            semantic, _ = GraphDataBuilder(db, 42, {("R3", "R4"): .8, ("R1", "R3"): .8},
                                            similarity_layout=False).build()
        prior = {(e["s"], e["t"]): e for e in baseline["repo_edges"]}
        edges = {(e["s"], e["t"]): e for e in semantic["repo_edges"]}
        self.assertNotIn(("R3", "R4"), prior)
        self.assertEqual(edges[("R3", "R4")]["via"], ["semantic"])
        self.assertEqual(edges[("R3", "R4")]["w"], .4)
        self.assertEqual(edges[("R1", "R3")]["via"], ["owner", "semantic"])
        self.assertAlmostEqual(edges[("R1", "R3")]["w"], prior[("R1", "R3")]["w"] + .4, places=2)
        self.assertEqual({pair for pair, edge in edges.items() if edge["via"] != ["semantic"]}, set(prior))

    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.snapshot = self.root / "snapshot.json"
        self.db = test_graph_builder.BuildGraphDataIntegrationTest._sample_db()
        repo = self.db["repositories"][0]
        self.db["repositories"] = [{**repo, "id": rid} for rid in ("a", "b")]
        self.snapshot.write_text(json.dumps(self.db), encoding="utf8")
        self.result = self.root / "neighbors.json"
        self.data = {"schema_version": 1, "snapshot_sha256": sha256(self.snapshot.read_bytes()).hexdigest(),
                     "pairs": [{"a": "a", "b": "b", "score": 0.7}]}
        self.save()

    def save(self):
        self.result.write_text(json.dumps(self.data), encoding="utf8")

    def test_validate_before_write_and_publish_safe_fields(self):
        summary = {"authors": [], "repos": [], "pubs": [], "coauth_edges": [], "repo_author_edges": [],
                   "all_edges": [], "departments": []}
        detail = {"authors": [], "repos": [{"key": "a"}, {"key": "b"}], "pubs": []}
        with patch("pauk.gui.graph_builder.builder.GraphDataBuilder") as builder:
            builder.return_value.build.return_value = summary, detail
            write_site_data(self.snapshot, self.root / "output", 42, similarity=self.result)
        for scope in ("private", "public"):
            rows = json.loads((self.root / "output" / scope / "repos-detail.json").read_bytes())
            self.assertEqual(rows[0]["similar_repos"], [{"key": "b", "score": 0.7}])
            self.assertEqual(rows[1]["similar_repos"], [{"key": "a", "score": 0.7}])

    def test_rejects_wrong_snapshot_unknown_endpoints_duplicates_and_bad_scores(self):
        for change in ("snapshot", "missing", "duplicate", "nan", "self"):
            with self.subTest(change=change):
                original = json.loads(json.dumps(self.data))
                if change == "snapshot":
                    self.data["snapshot_sha256"] = "wrong"
                elif change == "missing":
                    self.data["pairs"][0]["b"] = "c"
                elif change == "duplicate":
                    self.data["pairs"].append(self.data["pairs"][0])
                elif change == "nan":
                    self.data["pairs"][0]["score"] = float("nan")
                else:
                    self.data["pairs"][0]["b"] = "a"
                self.save()
                with self.assertRaises(ValueError):
                    write_site_data(self.snapshot, self.root / "bad", 42, similarity=self.result)
                self.assertFalse((self.root / "bad").exists())
                self.data = original

    def test_empty_pairs(self):
        self.data["pairs"] = []
        self.save()
        self.assertEqual(_similar_repositories(sha256(self.snapshot.read_bytes()).hexdigest(), self.db, self.result), {})

    def test_similarity_layout_adds_labeled_edges_without_dropping_existing_signals(self):
        db = test_graph_builder.BuildGraphDataIntegrationTest._sample_db()
        repo = db["repositories"][0]
        db["repositories"].extend([{**repo, "id": "R2", "name": "other"},
                                   {**repo, "id": "R3", "name": "third"}])
        db["repo_pubs"].append({"rid": "R2", "pid": "P1"})
        base, _ = GraphDataBuilder(db, 42).build()
        added, _ = GraphDataBuilder(db, 42, {("R1", "R2"): 0.8, ("R1", "R3"): 0.7}).build()
        prior = {(e["s"], e["t"]): e for e in base["repo_edges"]}
        edges = {(e["s"], e["t"]): e for e in added["repo_edges"]}
        self.assertTrue(prior.keys() <= edges.keys())
        self.assertIn("pub", edges[("R1", "R2")]["via"])
        self.assertIn("semantic", edges[("R1", "R2")]["via"])
        self.assertEqual(edges[("R1", "R2")]["semantic_score"], 0.8)
        self.assertEqual(edges[("R1", "R3")]["via"], ["semantic"])
        self.assertEqual(edges[("R1", "R3")]["w"], 0.35)

    def test_layout_requires_explicit_data_and_positive_scores(self):
        with self.assertRaisesRegex(ValueError, "requires --similarity"):
            write_site_data(self.snapshot, self.root / "out", 42, similarity_layout=True)
        self.data["pairs"][0]["score"] = -0.1
        self.save()
        with self.assertRaisesRegex(ValueError, "positive"):
            write_site_data(self.snapshot, self.root / "out", 42, similarity=self.result, similarity_layout=True)

    def test_overlay_keeps_all_coordinates_and_baseline_edges(self):
        db = test_graph_builder.BuildGraphDataIntegrationTest._sample_db()
        repo = db["repositories"][0]
        db["repositories"].extend([{**repo, "id": "R2", "name": "other"},
                                   {**repo, "id": "R3", "name": "third"}])
        db["repo_pubs"].append({"rid": "R2", "pid": "P1"})
        base, _ = GraphDataBuilder(db, 42).build()
        overlay, _ = GraphDataBuilder(db, 42, {("R1", "R2"): 0.8, ("R1", "R3"): 0.7},
                                      similarity_layout=False).build()
        for kind in ("authors", "pubs", "repos"):
            self.assertEqual(base[kind], overlay[kind])
        edges = {(e["s"], e["t"]): e for e in overlay["repo_edges"]}
        self.assertTrue({(e["s"], e["t"]) for e in base["repo_edges"]} <= edges.keys())
        self.assertEqual(edges[("R1", "R3")]["via"], ["semantic"])
        self.assertIn("pub", edges[("R1", "R2")]["via"])

    def test_overlay_cli_export_and_public_contract(self):
        db = test_graph_builder.BuildGraphDataIntegrationTest._sample_db()
        repo = db["repositories"][0]
        db["repositories"].append({**repo, "id": "R2", "name": "other"})
        self.snapshot.write_text(json.dumps(db), encoding="utf8")
        self.data.update(snapshot_sha256=sha256(self.snapshot.read_bytes()).hexdigest(),
                         pairs=[{"a": "R1", "b": "R2", "score": 0.7}])
        self.save()
        write_site_data(self.snapshot, self.root / "base", 42)
        write_site_data(self.snapshot, self.root / "overlay", 42, similarity=self.result, similarity_edges=True)
        for scope in ("private", "public"):
            base = json.loads((self.root / "base" / scope / "graph-data.json").read_bytes())
            overlay = json.loads((self.root / "overlay" / scope / "graph-data.json").read_bytes())
            self.assertEqual(base["snapshot_sha256"], sha256(self.snapshot.read_bytes()).hexdigest())
            self.assertEqual(overlay["snapshot_sha256"], base["snapshot_sha256"])
            for kind in ("authors", "pubs", "repos"):
                self.assertEqual(base[kind], overlay[kind])
            self.assertEqual(overlay["repo_edges"][0]["semantic_score"], 0.7)
            self.assertIn("semantic", overlay["repo_edges"][0]["via"])

    def test_overlay_requires_data_and_rejects_nonpositive_edges_before_write(self):
        with self.assertRaisesRegex(ValueError, "requires --similarity"):
            write_site_data(self.snapshot, self.root / "out", 42, similarity_edges=True)
        for score in (0, -0.1):
            with self.subTest(score=score):
                self.data["pairs"][0]["score"] = score
                self.save()
                with self.assertRaisesRegex(ValueError, "positive"):
                    write_site_data(self.snapshot, self.root / "out", 42,
                                    similarity=self.result, similarity_edges=True)
                self.assertFalse((self.root / "out").exists())
