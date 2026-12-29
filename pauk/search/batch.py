"""Run a list of questions through the search and lay the results out for review.

Each run gets a directory named for the questions file and the time, with
`results.jsonl` containing every answer in full (plan, entity
candidates, entry points, sections, notes, timings) and
`review.csv` with one row per question - what the system
understood and the top of each section - plus empty columns for a person to
mark whether it was right and, if not, at which step it broke. The CSV opens
in Excel or Google Sheets as is.

Answers in the latest earlier results of the same questions file are reused
unless --force, and the marks of its latest review carry over: re-running
after adding a few questions costs tokens only for the new ones.
"""

from __future__ import annotations

import csv
import json
import logging
import re
from dataclasses import asdict
from datetime import datetime
from itertools import count
from pathlib import Path
from typing import Any

from pauk.settings import Settings

from .pipeline import AskOptions, Engine
from .plan import QueryPlan

logger = logging.getLogger(__name__)

TOP = 3
# Filled in by hand while reviewing; the stage names follow the pipeline so
# the failures can be counted per stage afterwards.
REVIEW_COLUMNS = ("correct", "broken_step", "comment")
BROKEN_STEPS = "parse | entities | retrieval | template | ranking | answer | data | unsupported"


def read_questions(path: Path) -> list[dict[str, str]]:
    """Questions from a .txt (one per line, # for comments) or a .csv with a `question` column.

    A CSV may also carry `type` (the question category, for grouping the
    results) and `expected` (what a right answer contains, for the reviewer).
    """
    if path.suffix.lower() == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as fh:
            rows = [{k: (v or "").strip() for k, v in row.items() if k} for row in csv.DictReader(fh)]
        if rows and "question" not in rows[0]:
            raise ValueError(f"{path} has no 'question' column")
        questions = [row for row in rows if row.get("question")]
    else:
        questions = [
            {"question": line.strip()}
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
    seen: set[str] = set()
    unique = []
    for row in questions:
        if row["question"] not in seen:
            seen.add(row["question"])
            unique.append(row)
    return unique


def _settings_key(options: AskOptions) -> dict[str, Any]:
    keep = ("retrieval_mode", "ranking", "llm_parse", "llm_answer", "top_n")
    return {key: value for key, value in asdict(options).items() if key in keep}


TIMESTAMP = "%Y-%m-%d_%H-%M-%S"
_STAMP = r"\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}"


def latest_output(out_dir: Path, kind: str, stem: str, suffix: str) -> Path | None:
    """Find the newest output for this questions stem in either batch layout.

    Matched exactly, so the runs of `q.txt` never pick up those of `q_extra.txt`;
    the time stamp sorts as text.
    """
    if not out_dir.is_dir():
        return None
    stamp = rf"{re.escape(stem)}_({_STAMP})"
    legacy = re.compile(rf"{re.escape(kind)}_{stamp}{re.escape(suffix)}")
    current = re.compile(rf"{stamp}(?:_(\d+))?")
    found = []
    for path in out_dir.iterdir():
        if match := legacy.fullmatch(path.name):
            if path.is_file():
                found.append((match[1], -1, path))
        elif match := current.fullmatch(path.name):
            output = path / f"{kind}{suffix}"
            if (path / "results.jsonl").is_file() and output.is_file():
                found.append((match[1], int(match[2] or 0), output))
    return max(found)[2] if found else None


def _new_run_dir(out_dir: Path, prefix: str) -> Path:
    for sequence in count():
        path = out_dir / (f"{prefix}_{sequence:04}" if sequence else prefix)
        try:
            path.mkdir()
        except FileExistsError:
            continue
        return path


def _load_cached(path: Path, options: AskOptions) -> dict[str, dict[str, Any]]:
    """Earlier answers to reuse; only those obtained with the same options."""
    if not path.exists():
        return {}
    cached = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        # Older files serialized the plan as a display string, which cannot be reused as a query plan.
        if (isinstance(row.get("plan"), dict) and row.get("batch_options") == _settings_key(options)
                and not _transient_failure(row)):
            cached[row["question"]] = row
    return cached


def _transient_failure(row: dict[str, Any]) -> bool:
    """A crash or an LLM call that never got an answer: worth asking again.

    Kept, such a row would pin a network blip into every later run - the
    question would stay "answered" by the topic-search fallback for good.
    """
    if "error" in row:
        return True
    parse = (row.get("trace") or {}).get("parse") or {}
    if parse.get("fallback"):
        return True
    return any(note.startswith("Текстовый ответ не получен") for note in row.get("notes") or [])


def run(questions_path: Path, out_dir: Path, options: AskOptions, *, force: bool = False,
        engine: Engine | None = None, config: Settings | None = None) -> dict[str, Any]:
    questions = read_questions(questions_path)
    out_dir.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now().strftime(TIMESTAMP)
    earlier_results = latest_output(out_dir, "results", questions_path.stem, ".jsonl")
    earlier_review = latest_output(out_dir, "review", questions_path.stem, ".csv")
    cached = {} if force or earlier_results is None else _load_cached(earlier_results, options)
    run_dir = _new_run_dir(out_dir, f"{questions_path.stem}_{timestamp}")
    results_path = run_dir / "results.jsonl"
    review_path = run_dir / "review.csv"
    log_path = run_dir / "run.log"
    own_engine = engine is None
    results = []
    root_logger = logging.getLogger()
    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s",
                                                datefmt="%Y-%m-%d %H:%M:%S"))
    # Attached only for this run, and always detached: a handler left on the
    # root logger would copy every later run's log into this file too.
    root_logger.addHandler(file_handler)
    try:
        for number, meta in enumerate(questions, 1):
            question = meta["question"]
            expected_template = meta.get("type") or None
            cached_result = cached.get(question)
            if cached_result is not None and (cached_result.get("meta", {}).get("type") or None) == expected_template:
                result = cached_result
            else:
                cached.pop(question, None)
                if engine is None:
                    engine = Engine(config)
                logger.info("[%d/%d] %s", number, len(questions), question)
                try:
                    result = engine.ask(question, options, expected_template=expected_template)
                    if isinstance(result.get("plan"), QueryPlan):
                        result["plan"] = result["plan"].model_dump(mode="json")
                except Exception as exc:  # one broken question must not lose the whole batch
                    logger.exception("question failed: %s", question)
                    result = {"question": question, "error": f"{type(exc).__name__}: {exc}"}
                result["batch_options"] = _settings_key(options)
            result["meta"] = meta
            results.append(result)
    finally:
        if own_engine and engine is not None:
            engine.close()
        root_logger.removeHandler(file_handler)
        file_handler.close()

    write_review(results, review_path, marks_from=earlier_review)
    # Readers use the results file to discover completed runs.
    pending = results_path.with_suffix(".tmp")
    with pending.open("w", encoding="utf-8") as fh:
        for result in results:
            fh.write(json.dumps(result, ensure_ascii=False, default=str) + "\n")
    pending.replace(results_path)
    return {
        "questions": len(results),
        "reused": sum(1 for r in results if r["question"] in cached),
        "errors": sum(1 for r in results if "error" in r),
        "run_dir": str(run_dir.resolve()),
        "results": str(results_path),
        "review": str(review_path),
        "log": str(log_path),
    }


def _labels(items: list[dict[str, Any]] | None) -> str:
    return "\n".join(f"{item.get('label')} ({item['score']:.2f})" if isinstance(item.get("score"), float)
                     else str(item.get("label")) for item in (items or [])[:TOP])


def review_row(number: int, result: dict[str, Any]) -> dict[str, Any]:
    # logger.info("Result.answer: %s", result.get("answer"))
    meta = result.get("meta") or {}
    row: dict[str, Any] = {
        "n": number,
        "type": meta.get("type", ""),
        "question": result["question"],
        "expected": meta.get("type", ""),
    }
    if "error" in result:
        row["notes"] = result["error"]
        return row
    plan = result.get("plan")
    if not isinstance(plan, dict):
        plan = {}
    parse = (result.get("trace") or {}).get("parse") or {}
    # sections = result.get("sections") or {}
    # counts = sections.get("counts") or {}

    row.update({
        "plan_type": plan.get("type", ""),
        "template": plan.get("template", ""),
        "graph_type": plan.get("graph_type", ""),
        "core": " | ".join(plan.get("core") or []),
        "entities": "; ".join(f"{e['kind']}: {e['name']}" for e in plan.get("entities") or []),
        # "filter": json.dumps({k: v for k, v in plan.filter.items() if v not in (None)},
        #                  ensure_ascii=False) if plan.filter else "",
        # "sections": ", ".join(plan.expected_values or []),
        # "resolved": "; ".join(
        #     f"{e['query']} → {e.candidates[0].label if e.candidates else 'не найдено'}"
        #     + (" (неоднозначно)" if e.get("ambiguous") else "")
        #     for e in result.get("entities") or []
        # ),
        "llm_fallback": parse.get("fallback", ""),
        # "top_entry_points": "\n".join(f"{h['title']} ({h['score']:.2f})" for h in (result.get("entry_points") or [])[:TOP]),
        # "persons": _labels(sections.get("persons")),
        # "departments": _labels(sections.get("departments")),
        # "publications": _labels(sections.get("publications")),
        # "repositories": _labels(sections.get("repositories")),
        # "counts": json.dumps({k: v for k, v in counts.items() if k != "by_year"}, ensure_ascii=False)
        # if counts else "",
        "answer": result.get("answer") or "",
        "notes": "\n".join(result.get("notes") or []),
        "seconds": round(sum((result.get("timings") or {}).values()), 2),
    })
    return row


COLUMNS = ("n", "type", "question", "expected", "plan_type", "template", "graph_type", "core", "entities", "filter",
           "sections", "resolved", "llm_fallback", "top_entry_points", "persons", "departments",
           "publications", "repositories", "counts", "answer", "notes", "seconds", *REVIEW_COLUMNS)


def _earlier_marks(path: Path) -> dict[str, dict[str, str]]:
    """Marks already made in an earlier review.csv, so a re-run does not wipe them."""
    if not path.exists():
        return {}
    with path.open(encoding="utf-8-sig", newline="") as fh:
        return {
            row["question"]: {key: row.get(key) or "" for key in REVIEW_COLUMNS}
            for row in csv.DictReader(fh) if row.get("question")
        }


def write_review(results: list[dict[str, Any]], path: Path, marks_from: Path | None = None) -> None:
    """The review CSV at `path`, keeping the marks of `marks_from` (default: `path` itself)."""
    marks = _earlier_marks(marks_from or path)
    # utf-8-sig: without the BOM Excel opens Cyrillic as mojibake.
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for number, result in enumerate(results, 1):
            row = review_row(number, result)
            row.update(marks.get(result["question"], {}))
            writer.writerow(row)


# --- reading runs and preserving review marks -------------------------------

CORRECT_VALUES = ("", "да", "частично", "нет")
MAX_COMMENT = 4000


def list_runs(search_dir: Path) -> list[dict[str, Any]]:
    """Every batch output under the search dir, newest first."""
    runs = []
    for results in search_dir.glob("**/results.jsonl"):
        if not results.resolve().is_relative_to(search_dir.resolve()):
            continue
        run_dir = results.parent
        lines = [line for line in results.read_text(encoding="utf-8").splitlines() if line.strip()]
        runs.append({
            "name": run_dir.relative_to(search_dir).as_posix(),
            "questions": len(lines),
            "modified": results.stat().st_mtime,
        })
    return sorted(runs, key=lambda run: -run["modified"])


def resolve_run(search_dir: Path, name: str, *, latest: bool = False) -> Path:
    """Resolve an exact run or, for a batch directory, its latest completed run."""
    root = search_dir.resolve()
    run_dir = (root / name).resolve()
    if run_dir.is_relative_to(root):
        results = run_dir / "results.jsonl"
        exact = results.is_file() and results.resolve().is_relative_to(root)
        if exact and not latest:
            return run_dir
        candidates = [p for p in run_dir.glob("*/results.jsonl")
                      if p.is_file() and p.resolve().is_relative_to(root) and p.parent.resolve().is_relative_to(root)]
        if exact:
            candidates.append(results)
        if candidates:
            return max(candidates, key=lambda p: (p.stat().st_mtime_ns, p.parent.name)).parent.resolve()
    raise FileNotFoundError(name)


def load_run(run_dir: Path) -> list[dict[str, Any]]:
    marks = _earlier_marks(run_dir / "review.csv")
    results = []
    for line in (run_dir / "results.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            result = json.loads(line)
            result["marks"] = marks.get(result["question"], dict.fromkeys(REVIEW_COLUMNS, ""))
            results.append(result)
    return results


def save_marks(run_dir: Path, question: str, marks: dict[str, str]) -> dict[str, str]:
    """Write one question's marks into review.csv, keeping every other row as it is."""
    clean = {
        "correct": str(marks.get("correct") or ""),
        "broken_step": str(marks.get("broken_step") or ""),
        "comment": str(marks.get("comment") or "")[:MAX_COMMENT],
    }
    if clean["correct"] not in CORRECT_VALUES:
        raise ValueError(f"correct must be one of {CORRECT_VALUES[1:]}")
    if clean["broken_step"] and clean["broken_step"] not in BROKEN_STEPS.split(" | "):
        raise ValueError(f"broken_step must be one of {BROKEN_STEPS}")
    results = load_run(run_dir)
    if not any(result["question"] == question for result in results):
        raise KeyError(question)
    review_path = run_dir / "review.csv"
    write_review(results, review_path)  # make sure every question has a row
    with review_path.open(encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    for row in rows:
        if row["question"] == question:
            row.update(clean)
    with review_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    return clean
