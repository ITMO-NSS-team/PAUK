import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from pauk.cli import main
from pauk.rag.retrieve import Hit
from pauk.search.ask import ask
from pauk.search.llm_baseline import Plan, PlanResult


class TestLiveSearch(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.config = SimpleNamespace(search_dir=Path(temp.name))
        self.enterContext(patch("pauk.search.ask.make_client")).return_value.model = "test"
        self.planner = self.enterContext(patch("pauk.search.ask.plan_question"))
        self.rag = self.enterContext(patch("pauk.rag.retrieve.Rag")).return_value
        self.rag.retrieve.return_value = {"Publication": [Hit("W2", "Publication", 0.9), Hit("W1", "Publication", 0.7)],
                                          "Repository": [Hit("R", "Repository", 0.5, dense=0.4)]}
        self.rag.weak_labels.return_value = {"Repository": 0.4}
        self.cypher = self.enterContext(patch("pauk.search.ask.Cypher")).return_value

    def test_graph(self):
        self.planner.return_value = PlanResult(Plan(type="graph", answer_type="scalar", cypher="RETURN 2 AS n"))
        self.cypher.run.return_value = ([{"n": 2}], None, None)
        result = ask("How many?", self.config)
        self.assertEqual(result["answer"], {"type": "scalar", "value": 2})
        self.rag.retrieve.assert_not_called()
        self.cypher.close.assert_called_once()

    def test_rag(self):
        self.planner.return_value = PlanResult(Plan(type="rag", answer_type="list",
            rag={"targets": ["persons", "repositories"], "keywords": "optics"}))
        self.rag.experts.return_value = [{"id": "A1", "label": "Name", "score": 1.0, "publications": ["W2"]}]
        result = ask("Who?", self.config, 3)
        self.assertEqual(result["answer"], {"persons": ["A1"], "repositories": []})
        self.assertEqual(self.rag.retrieve.call_args.kwargs["k"], 3)
        self.assertEqual(self.rag.retrieve.call_args.kwargs["dense_query"], "optics")
        self.assertEqual(json.loads((Path(result["run"]) / "answer.json").read_text()), result["answer"])
        folder = Path(result["run"])
        hits = json.loads((folder / "hits.json").read_text())
        self.assertEqual(hits["Repository"][0]["dense"], 0.4)
        self.assertEqual(hits["Publication"][0]["score"], 0.9)
        self.assertEqual(json.loads((folder / "experts.json").read_text()), self.rag.experts.return_value)
        summary = json.loads((folder / "run.json").read_text())
        self.assertGreaterEqual(summary["seconds"], 0)
        self.assertEqual(set(summary["timings"]), {"plan", "resolve", "rag_init", "retrieval", "experts"})
        self.cypher.run.assert_not_called()
        self.rag.close.assert_called_once()

    def test_mixed(self):
        query = "MATCH (w:Publication) WHERE w.id IN $publications RETURN w.id"
        self.planner.return_value = PlanResult(Plan(type="mixed", answer_type="list", cypher=query,
            rag_param="publications", rag={"targets": ["publications"], "keywords": "optics"}))
        self.cypher.run.return_value = ([{"id": "W1"}], None, None)
        self.assertEqual(ask("Which?", self.config)["answer"]["value"], ["W1"])
        self.cypher.run.assert_called_once_with(query, {"publications": ["W2", "W1"]})

    def test_invalid_plan(self):
        self.planner.return_value = PlanResult(
            None, error="No plan", raw=[None, {}], attempts=2, seconds=1.5, usage={"total_tokens": 123}
        )
        with self.assertRaisesRegex(RuntimeError, "No plan"):
            ask("Who?", self.config)
        path, = self.config.search_dir.glob("runs/*/run.json")
        summary = json.loads(path.read_text())
        self.assertEqual(summary["planner"]["usage"], {"total_tokens": 123})
        self.assertEqual(summary["planner"]["attempts"], 2)
        self.assertEqual(summary["timings"]["plan"], 1.5)
        self.assertEqual(json.loads(path.with_name("planner_raw.json").read_text()), [None, {}])

    def test_cli(self):
        with patch("pauk.search.ask.ask", return_value={}) as run, patch("builtins.print"):
            main(["search", "Who works here?", "--top-k", "5"])
            self.assertEqual(run.call_args.args[2], 5)
            main(["search", "t2c-ask", "Who?"])
            self.assertEqual(run.call_args.args[2], 50)
