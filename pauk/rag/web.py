"""The labeling web app for a RAG pool (`pauk rag web`).

Serves the `rag-judge` page: every pool item in the pool's shuffled `order`,
grades 0/1/2 saved to the run's judgments file (`judgments.json` for the
person reviewing, `judgments_<judge>.json` for anyone else).

The pool is shown blinded: the response strips the per-variant rankings and
the keywords the variants searched with - a judge grading what the search
found must not see which variant ranked it or how the system rewrote the
question. Binds localhost by default; the pages carry the graph's texts, so
do not expose them beyond the VPN.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel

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


def make_app(runs_dir: Path, only: str | None = None) -> FastAPI:
    """The app over `runs_dir`; with `only`, that single run is listed and served."""
    app = FastAPI(title="PAUK RAG labeling", docs_url=None, redoc_url=None, openapi_url=None)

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
