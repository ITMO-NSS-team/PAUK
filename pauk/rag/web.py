"""Web pages for RAG (`pauk rag web`).

The root page is the pool-labeling UI: every pool item in the pool's shuffled
`order`, grades 0/1/2 saved to the run's judgments file (`judgments.json` for
the person reviewing, `judgments_<judge>.json` for anyone else).

The `/ask` page is a small live retrieval demo: it sends a question to
`Rag.ask` and shows the answer, experts and retrieved publications/repos
without requiring the question bank or a pool. Binds localhost by default;
the pages carry the graph's texts, so do not expose them beyond the VPN.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from .evaluation import judgments_path, load_judgments, load_pool, save_judgment

_STATIC = Path(__file__).parent / "web_static"
_RUN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")


class GradeBody(BaseModel):
    """One grade from the page, as the `rag-judge` script sends it."""

    run: str
    question: str
    kind: str
    id: str
    grade: int | None
    judge: str | None = None


class AskBody(BaseModel):
    """One live RAG question from the `/ask` page."""

    question: str = Field(min_length=1, max_length=4000)
    mode: Literal["hybrid", "dense", "bm25"] = "hybrid"
    top_n: int = Field(default=10, ge=1, le=50)
    keywords: bool = True
    abstain: bool = True
    with_answer: bool = True


def make_app(runs_dir: Path, only: str | None = None, *, config: Any = None,
             rag_factory: Callable[[Any], Any] | None = None) -> FastAPI:
    """The app over `runs_dir`; with `only`, that single run is listed and served.

    `config` and `rag_factory` are optional seams for tests; in normal use
    `pauk rag web` passes the configured `Settings` and the first `/api/rag/ask`
    lazily constructs one `Rag` instance shared by the process.
    """
    rag_state: dict[str, Any] = {"rag": None}
    rag_lock = threading.Lock()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        rag = rag_state["rag"]
        if rag is not None:
            rag.close()

    app = FastAPI(title="PAUK RAG", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    def get_rag() -> Any:
        if rag_state["rag"] is None:
            if rag_factory is not None:
                rag_state["rag"] = rag_factory(config)
            else:
                from pauk.settings import Settings

                from .retrieve import Rag

                rag_state["rag"] = Rag(config or Settings())
        return rag_state["rag"]

    def run_dir(run: str) -> Path:
        if not _RUN.fullmatch(run):
            raise HTTPException(400, "bad run name")
        if only is not None and run != only:
            raise HTTPException(404, "this run is not exposed")
        path = runs_dir / run
        if not (path / "pool.json").is_file():
            raise HTTPException(404, f"no pool in run {run!r}")
        return path

    @app.get("/", response_class=FileResponse)
    def page() -> FileResponse:
        return FileResponse(_STATIC / "rag-judge.html", media_type="text/html")

    @app.get("/rag-judge.js")
    def script() -> FileResponse:
        return FileResponse(_STATIC / "rag-judge.js", media_type="text/javascript")

    @app.get("/ask", response_class=FileResponse)
    def ask_page() -> FileResponse:
        return FileResponse(_STATIC / "rag-ask.html", media_type="text/html")

    @app.get("/rag-ask.js")
    def ask_script() -> FileResponse:
        return FileResponse(_STATIC / "rag-ask.js", media_type="text/javascript")

    @app.get("/api/rag/runs")
    def runs() -> dict[str, list[str]]:
        names = sorted(path.name for path in runs_dir.iterdir()
                       if path.is_dir() and (path / "pool.json").is_file()) if runs_dir.is_dir() else []
        if only is not None:
            names = [name for name in names if name == only]
        return {"runs": names}

    @app.get("/api/rag/pool")
    def pool(run: str, judge: str | None = Query(default=None)) -> dict[str, Any]:
        path = run_dir(run)
        raw = load_pool(path)
        safe = {
            **{key: value for key, value in raw.items() if key != "variants"},
            "variants": {},
            "questions": [{key: value for key, value in entry.items()
                           if key not in ("rankings", "keywords")}
                          for entry in raw.get("questions", [])],
        }
        try:
            judgments = load_judgments(path, judge or None)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"pool": safe, "judgments": judgments}

    @app.post("/api/rag/ask")
    def ask(body: AskBody) -> dict[str, Any]:
        question = body.question.strip()
        if not question:
            raise HTTPException(400, "question must not be empty")
        try:
            with rag_lock:
                rag = get_rag()
                return rag.ask(
                    question,
                    profile="full",
                    mode=body.mode,
                    top_n=body.top_n,
                    keywords=body.keywords,
                    dense_keywords=body.keywords,
                    abstain=body.abstain,
                    with_answer=body.with_answer,
                )
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(500, str(exc)) from exc

    @app.post("/api/rag/judge")
    def judge(body: GradeBody) -> dict[str, Any]:
        path = run_dir(body.run)
        name = body.judge or None
        try:
            judgments_path(path, name)  # a bad judge name is refused before a write
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        try:
            save_judgment(path, body.question, body.kind, body.id, body.grade, name)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        judgments = load_judgments(path, name)
        return {"ok": True, "graded": sum(len(grades) for grades in judgments.values())}

    return app
