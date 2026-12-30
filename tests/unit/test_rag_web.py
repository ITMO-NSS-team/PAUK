import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from pauk.rag.web import make_app


def _pool() -> dict:
    """A minimal pool shaped like `pauk rag pool` writes it: rankings, order, items."""
    entry = {
        "question": "q0",
        "meta": {"type": "topic", "expected": "правило", "targets": "persons,publications"},
        "rankings": {"full:hybrid:en+kw": {"publications": ["a", "b"], "repositories": [],
                                           "persons": ["p"], "top_dense": {"Publication": 0.9}}},
        "items": {
            "persons": {"p": {"label": "Иванов", "url": None, "is_itmo": True, "departments": [],
                              "evidence": ["a"], "evidence_ids": ["a"], "code": [],
                              "works": {"publications": ["a"], "repositories": []}}},
            "repositories": {},
            "publications": {"a": {"title": "A", "url": None, "year": 2026, "journal": None,
                                   "authors": [], "abstract": "тема", "full_text": ""},
                             "b": {"title": "B", "url": None, "year": 2026, "journal": None,
                                   "authors": [], "abstract": "", "full_text": ""}},
        },
        "order": {"publications": ["a", "b"], "repositories": [], "persons": ["p"]},
        "extra": {},
        "keywords": {"text": "secret keywords", "llm": "llm", "prompt_id": "x"},
        "context": {},
    }
    return {"k": 3, "variants": {"full:hybrid:en+kw": {}}, "kinds": ["persons", "publications", "repositories"],
            "questions": [entry]}


class _FakeAskRag:
    """Records the first /api/rag/ask call without touching Neo4j or the LLM."""

    def __init__(self, answer=None, error=None):
        self.answer = answer
        self.error = error
        self.calls = []
        self.closed = False

    def ask(self, question, **kwargs):
        self.calls.append((question, kwargs))
        if self.error is not None:
            raise self.error
        return self.answer or {
            "question": question,
            "options": {"profile": "full", "model": "qwen3", "mode": kwargs.get("mode", "hybrid"),
                        "query_keywords": "test keywords"},
            "persons": [], "publications": [], "repositories": [],
            "answer": {"text": "Ответ [1]", "cited": ["p1"], "sources": []},
            "notes": [], "timings": {"retrieve": 0.01},
        }

    def close(self):
        self.closed = True


class WebTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.runs = Path(self.tmp.name) / "runs"
        (self.runs / "val").mkdir(parents=True)
        (self.runs / "val" / "pool.json").write_text(__import__("json").dumps(_pool()), encoding="utf-8")
        (self.runs / "empty").mkdir()
        self.client = TestClient(make_app(self.runs))

    def test_runs_lists_only_pools(self):
        self.assertEqual(self.client.get("/api/rag/runs").json(), {"runs": ["val"]})

    def test_the_page_and_script_are_served(self):
        page = self.client.get("/")
        script = self.client.get("/rag-judge.js")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Разметка пула RAG", page.text)
        self.assertEqual(script.status_code, 200)
        self.assertIn("/api/rag/runs", script.text)

    def test_pool_is_served_blinded(self):
        body = self.client.get("/api/rag/pool", params={"run": "val"}).json()
        entry = body["pool"]["questions"][0]
        self.assertEqual(body["pool"]["variants"], {})
        self.assertNotIn("rankings", entry)  # not a hint of which variant ranked what
        self.assertNotIn("keywords", entry)  # the system's own keywords never reach the judge
        self.assertEqual(entry["order"]["publications"], ["a", "b"])
        self.assertEqual(body["judgments"], {})

    def test_pool_serves_the_judge_file_when_named(self):
        (self.runs / "val" / "judgments_human.json").write_text('{"q0": {"publications:a": 2}}', encoding="utf-8")
        body = self.client.get("/api/rag/pool", params={"run": "val", "judge": "human"}).json()
        self.assertEqual(body["judgments"], {"q0": {"publications:a": 2}})

    def test_pool_refuses_a_bad_judge_name(self):
        response = self.client.get("/api/rag/pool", params={"run": "val", "judge": "Bad Name!"})
        self.assertEqual(response.status_code, 400)

    def test_pool_refuses_an_unknown_run(self):
        self.assertEqual(self.client.get("/api/rag/pool", params={"run": "nope"}).status_code, 404)
        # No path traversal out of the runs directory.
        self.assertEqual(self.client.get("/api/rag/pool", params={"run": "../val"}).status_code, 400)

    def test_a_grade_is_saved_and_a_removal_clears_it(self):
        body = {"run": "val", "question": "q0", "kind": "publications", "id": "a", "grade": 2, "judge": ""}
        self.assertEqual(self.client.post("/api/rag/judge", json=body).json(), {"ok": True, "graded": 1})
        stored = (self.runs / "val" / "judgments.json").read_text(encoding="utf-8")
        self.assertIn('"publications:a": 2', stored)

        body["grade"] = None
        self.client.post("/api/rag/judge", json=body)
        # The question entry stays (empty): keys are stable across pool rebuilds.
        self.assertEqual(self.client.get("/api/rag/pool", params={"run": "val"}).json()["judgments"],
                         {"q0": {}})

    def test_a_named_judge_writes_their_own_file(self):
        body = {"run": "val", "question": "q0", "kind": "publications", "id": "b", "grade": 1, "judge": "human"}
        self.client.post("/api/rag/judge", json=body)
        self.assertTrue((self.runs / "val" / "judgments_human.json").is_file())
        self.assertFalse((self.runs / "val" / "judgments.json").is_file())

    def test_bad_grades_and_items_are_refused(self):
        base = {"run": "val", "question": "q0", "kind": "publications", "id": "a", "judge": None}
        self.assertEqual(self.client.post("/api/rag/judge", json={**base, "grade": 5}).status_code, 400)
        self.assertEqual(self.client.post("/api/rag/judge", json={**base, "kind": "nope", "grade": 1}).status_code, 400)
        missing = {**base, "id": "zzz"}
        self.assertEqual(self.client.post("/api/rag/judge", json={**missing, "grade": 1}).status_code, 404)

    def test_only_mode_exposes_a_single_run(self):
        locked = TestClient(make_app(self.runs, only="val"))
        self.assertEqual(locked.get("/api/rag/runs").json(), {"runs": ["val"]})
        self.assertEqual(locked.get("/api/rag/pool", params={"run": "val"}).status_code, 200)

        single = Path(self.tmp.name) / "single"
        single.mkdir()
        (single / "pool.json").write_text(__import__("json").dumps(_pool()), encoding="utf-8")
        app = TestClient(make_app(single.parent, only=single.name))
        self.assertEqual(app.get("/api/rag/runs").json(), {"runs": [single.name]})
        self.assertEqual(app.get("/api/rag/pool", params={"run": single.name}).status_code, 200)
        self.assertEqual(app.get("/api/rag/pool", params={"run": "val"}).status_code, 404)


    def test_ask_page_and_script_are_served(self):
        page = self.client.get("/ask")
        script = self.client.get("/rag-ask.js")
        self.assertEqual(page.status_code, 200)
        self.assertIn("RAG-поиск по графу PAUK", page.text)
        self.assertIn("/api/rag/ask", script.text)
        self.assertEqual(script.status_code, 200)

    def test_ask_endpoint_forwards_question_and_options(self):
        fake = _FakeAskRag()
        client = TestClient(make_app(self.runs, config="cfg", rag_factory=lambda config: fake))
        response = client.post("/api/rag/ask", json={
            "question": "  Кто занимается federated learning?  ",
            "mode": "dense", "top_n": 5, "keywords": False, "abstain": False, "with_answer": False,
        })
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["answer"]["text"], "Ответ [1]")
        self.assertEqual(fake.calls[0][0], "Кто занимается federated learning?")
        kwargs = fake.calls[0][1]
        self.assertEqual(kwargs, {
            "profile": "full", "mode": "dense", "top_n": 5,
            "keywords": False, "dense_keywords": False, "abstain": False, "with_answer": False,
        })

    def test_ask_endpoint_reuses_one_rag_and_reports_errors(self):
        fake = _FakeAskRag(error=RuntimeError("index missing"))
        client = TestClient(make_app(self.runs, rag_factory=lambda config: fake))
        first = client.post("/api/rag/ask", json={"question": "q"})
        second = client.post("/api/rag/ask", json={"question": "q2"})
        self.assertEqual(first.status_code, 500)
        self.assertIn("index missing", first.json()["detail"])
        self.assertEqual(second.status_code, 500)
        self.assertEqual(len(fake.calls), 2)

    def test_ask_endpoint_validates_input(self):
        client = TestClient(make_app(self.runs, rag_factory=lambda config: _FakeAskRag()))
        self.assertEqual(client.post("/api/rag/ask", json={"question": "   "}).status_code, 400)
        self.assertEqual(client.post("/api/rag/ask", json={"question": ""}).status_code, 422)
        self.assertEqual(client.post("/api/rag/ask", json={"question": "q", "mode": "nope"}).status_code, 422)
        self.assertEqual(client.post("/api/rag/ask", json={"question": "q", "top_n": 0}).status_code, 422)


if __name__ == "__main__":
    unittest.main()
