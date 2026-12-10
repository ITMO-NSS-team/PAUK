"""Unit tests for `pauk rag status` and `pauk rag sync`: counts, and no model load."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from pauk.rag import sync
from pauk.rag.index import text_hash
from pauk.rag.models import MODELS
from pauk.rag.profiles import Profile

PUBLICATION = {"id": "W1", "title": "Sea ice", "abstract": "Forecasting of sea ice.",
               "fields": ["Earth Science"], "journal": "J", "full_text": "", "type": "article"}
MODEL_NAME = MODELS["qwen3"].name


class _Config:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.rag_embedding_model = "qwen3"


class _Graph:
    def __init__(self, rows: dict[str, list[dict]]) -> None:
        self.rows = rows
        self.closed = False

    def nodes(self, label: str, profile: Profile, model: str) -> list[dict]:
        return [dict(row) for row in self.rows.get(label, [])]

    def close(self) -> None:
        self.closed = True


def _manifest(config: _Config, profile: Profile, model: str = "qwen3") -> None:
    path = config.data_dir / "rag" / "profiles" / f"{profile.name}@{model}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"profile": profile.to_dict(), "model": model, "built_at": "2026-12-08",
                                "labels": {}}), encoding="utf-8")


class StatusTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = _Config(Path(self.tmp.name))
        self.profile = Profile("p", ("title", "abstract"), ())
        _manifest(self.config, self.profile)

    def status(self, rows):
        return sync.status(self.config, [sync.built(self.config)[0]], graph=_Graph(rows))

    def test_counts_new_changed_fresh_cleared_and_not_research(self):
        fresh = dict(PUBLICATION, id="W1")
        fresh["hash"] = text_hash(MODEL_NAME, self.profile.compose("Publication", fresh))
        new = dict(PUBLICATION, id="W2", hash=None)
        changed = dict(PUBLICATION, id="W3", title="Old title", hash="stale-hash")
        cleared = {"id": "W4", "title": "", "abstract": "", "type": "article", "hash": "old"}
        skipped = {"id": "W5", "title": "", "abstract": "", "type": "paratext", "hash": None}
        report = self.status({"Publication": [fresh, new, changed, cleared, skipped]})
        counts = report["targets"]["p@qwen3"]["labels"]["Publication"]
        self.assertEqual(counts["new"], 1)
        self.assertEqual(counts["changed"], 1)
        self.assertEqual(counts["fresh"], 1)
        self.assertEqual(counts["cleared"], 1)
        self.assertEqual(counts["not_research"], 1)
        self.assertEqual(counts["stale"], 3)
        self.assertEqual(report["stale"], 3)
        self.assertEqual(report["missing_readme"], 0)

    def test_missing_readme_is_not_stale(self):
        self.config.rag_embedding_model = "qwen3"
        profile = Profile("p", (), ("name", "readme"))
        _manifest(self.config, profile)
        repository = {"id": "github_a_b", "name": "tool", "description": "", "has_readme": True, "hash": "old"}
        report = sync.status(self.config, [sync.built(self.config)[0]], graph=_Graph({"Repository": [repository]}))
        counts = report["targets"]["p@qwen3"]["labels"]["Repository"]
        self.assertEqual(counts["readme_missing"], 1)
        self.assertEqual(counts["stale"], 0)
        self.assertEqual(report["missing_readme"], 1)

    def test_no_manifest_means_nothing_built(self):
        empty = _Config(Path(self.tmp.name) / "empty")
        self.assertEqual(sync.built(empty), [])


class SyncTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = _Config(Path(self.tmp.name))
        self.profile = Profile("p", ("title", "abstract"), ())
        _manifest(self.config, self.profile)
        self.calls = []

    def test_fresh_profile_never_builds(self):
        row = dict(PUBLICATION, hash=text_hash(MODEL_NAME, self.profile.compose("Publication", PUBLICATION)))
        graph = _Graph({"Publication": [row]})

        def builder(*args, **kwargs):
            raise AssertionError("the model must not be loaded when nothing changed")

        result = sync.sync(self.config, [sync.built(self.config)[0]], graph=graph, builder=builder)
        self.assertEqual(result["targets"]["p@qwen3"]["status"], "up to date")
        self.assertEqual(result["stale_after"], 0)

    def test_changed_node_is_rebuilt_and_becomes_fresh(self):
        rows = [dict(PUBLICATION, hash="stale-hash")]
        graph = _Graph({"Publication": rows})

        def builder(config, profile, *, model, force=False):
            self.calls.append(model)
            for row in graph.rows["Publication"]:
                row["hash"] = text_hash(MODEL_NAME, profile.compose("Publication", row))
            return {"labels": {"Publication": {"written": 1}}}

        result = sync.sync(self.config, [sync.built(self.config)[0]], graph=graph, builder=builder)
        self.assertEqual(self.calls, ["qwen3"])
        self.assertEqual(result["stale_before"], 1)
        self.assertEqual(result["stale_after"], 0)
        self.assertEqual(result["targets"]["p@qwen3"]["status"], "rebuilt")

    def test_missing_readme_stops_instead_of_degrading_the_text(self):
        profile = Profile("p", ("title", "abstract"), ("name", "readme"))
        _manifest(self.config, profile)
        missing = {"id": "github_a_b", "name": "tool", "description": "", "has_readme": True, "hash": "old"}
        changed = dict(PUBLICATION, hash="stale-hash")
        graph = _Graph({"Repository": [missing], "Publication": [changed]})
        with self.assertRaises(SystemExit):
            sync.sync(self.config, [sync.built(self.config)[0]], graph=graph,
                      builder=lambda *a, **k: self.fail("must not build without the README"))

    def test_missing_readme_alone_only_warns(self):
        profile = Profile("p", (), ("name", "readme"))
        _manifest(self.config, profile)
        repository = {"id": "github_a_b", "name": "tool", "description": "", "has_readme": True, "hash": "old"}
        result = sync.sync(self.config, [sync.built(self.config)[0]], graph=_Graph({"Repository": [repository]}),
                           builder=lambda *a, **k: self.fail("nothing is stale"))
        self.assertEqual(result["targets"]["p@qwen3"]["status"], "up to date")


class ProductionTest(unittest.TestCase):
    def test_unbuilt_production_profile_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = _Config(Path(tmp))
            with self.assertRaises(SystemExit):
                sync.production(config, "full", "qwen3")


if __name__ == "__main__":
    unittest.main()
