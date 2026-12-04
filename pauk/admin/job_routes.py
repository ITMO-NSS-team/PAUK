"""Scheduled runs as a page: what is under way, what has been, starting one.

A form only writes a job document; a separate worker performs it. Every form
value is checked against a closed set, and no command line is assembled.
"""

from __future__ import annotations

import logging
from datetime import date
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import ValidationError
from pymongo.errors import ConnectionFailure, ExecutionTimeout

from pauk.admin.deps import Admin, CsrfChecked, CurrentUser, Db, Session, templates
from pauk.jobs import locks, store
from pauk.jobs.models import FINAL, JobKind, JobState
from pauk.jobs.worker import PHASES
from pauk.pipeline.selectors import PeriodSelector
from pauk.pipeline.stages import ALL_STAGES
from pauk.storage import PreparedStore
from pauk.storage.naming import group_name, validate_group

logger = logging.getLogger("pauk.admin")

router = APIRouter()

#: How many numbers of a result are shown open; a full pipeline hands back forty.
RESULT_OPEN_UPTO = 12

# What each kind and state is called on the page.
KINDS = {
    JobKind.PIPELINE: "весь конвейер",
    JobKind.COLLECT: "сбор",
    JobKind.PUBLISH: "публикация",
    JobKind.DEDUP: "дедупликация",
    JobKind.MAP: "пересборка карты",
    JobKind.PRUNE: "сверка с источником",
    JobKind.HEALTH: "проверки по графу",
    JobKind.VERSIONS: "версии публикаций",
}

STATES = {
    JobState.QUEUED: "в очереди",
    JobState.CLAIMED: "взята воркером",
    JobState.RUNNING: "идёт",
    JobState.DONE: "готово",
    JobState.FAILED: "ошибка",
    JobState.CANCELLED: "отменена",
}


def _shown(job) -> dict:
    """One job as the page reads it, without touching the stored document."""
    return {
        "id": job.id,
        "kind": KINDS.get(job.kind, str(job.kind)),
        "state": str(job.state),
        "state_ru": STATES.get(job.state, str(job.state)),
        "actor": job.actor,
        "worker": job.worker,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
        "heartbeat_at": job.heartbeat_at,
        "resource": job.resource,
        "error": job.error,
        "cancel_requested": job.cancel_requested,
        # Shown even with no worker to reap it: it would hang on "under way".
        "stale": store.is_quiet(job),
        "progress": job.progress,
        # One segment per pipeline phase; a single-step job gets none.
        "phases": _phases(job),
        # Sorted so two renders list the counts the same way.
        "result": sorted((job.result or {}).items()),
        "payload": _payload_lines(job.kind, job.payload or {}),
    }


#: Payload fields in the page's words: `public=False` reads as its opposite.
PAYLOAD_WORDS = {
    "group": "группа",
    "date_from": "с",
    "date_to": "по",
    "work_id": "одна работа",
    "seed": "вариант раскладки карты",
}


def _payload_lines(kind, payload: dict) -> list[str]:
    """What a run was started with, one line per setting; empty fields are left out."""
    if JobKind(kind) is JobKind.PRUNE:
        # "apply=False" would read as "found nothing", not "left it alone".
        return ["удалить найденное" if payload.get("apply")
                else "только показать список, ничего не удалять"]
    if JobKind(kind) is JobKind.VERSIONS:
        if members := payload.get("members"):
            return ["сверка пары " + " / ".join(members)]
        return ["со спорными парами к LLM" if payload.get("llm")
                else "без LLM, только известные вердикты"]
    lines = []
    for name, value in sorted(payload.items()):
        if value is None or value == "":
            continue
        if name == "public":
            lines.append("карта без персональных данных" if value
                         else "карта с персональными данными")
            continue
        lines.append(f"{PAYLOAD_WORDS.get(name, name)}: {value}")
    return lines


def _phases(job) -> list[str] | None:
    """State of each pipeline phase: "done", "now" or "" for not yet."""
    at = (job.progress or {}).get("phase")
    if at is None:
        return None
    return ["done" if index < at else "now" if index == at else ""
            for index in range(len(PHASES))]


def _last_done(db) -> dict[str, object]:
    """When each kind of run last finished."""
    found = {}
    for kind in JobKind:
        row = db[store.COLLECTION].find_one(
            {"kind": str(kind), "state": str(JobState.DONE)},
            sort=[("created_at", -1)])
        if row is not None:
            found[str(kind)] = row.get("finished_at")
    return found


def _jobs_context(db, user, session, kind: str, state: str, actor: str, page: int) -> dict:
    """Shared context for the jobs page and its refreshable fragment."""
    page = max(page, 1)
    filters = {"kind": kind, "state": state, "actor": actor}
    total = store.count(db, **filters)
    pages = max((total + store.PAGE - 1) // store.PAGE, 1)
    page = min(page, pages)
    running = store.running(db)
    rows = store.recent(db, **filters, skip=(page - 1) * store.PAGE)
    if not rows and page > 1:
        total = store.count(db, **filters)
        pages = max((total + store.PAGE - 1) // store.PAGE, 1)
        if page > pages:
            page = pages
            rows = store.recent(db, **filters, skip=(page - 1) * store.PAGE)
    try:
        workers = store.workers_present(db)
    except (ConnectionFailure, ExecutionTimeout) as error:
        logger.warning("could not read worker heartbeat: %s", error)
        workers = None
    return {
        "user": user, "csrf": session["csrf"],
        "under_way": [_shown(job) for job in running],
        "workers": workers,
        "has_active_jobs": bool(running) or bool(store.count(db, state=str(JobState.QUEUED))),
        "groups_active": ",".join(job.id for job in running if job.kind in {JobKind.COLLECT, JobKind.PIPELINE}),
        "rows": [_shown(job) for job in rows],
        "total": total, "page": page,
        "pages": pages,
        "filters": filters, "final": {str(name) for name in FINAL},
        "result_open_upto": RESULT_OPEN_UPTO,
    }


@router.get("/jobs", response_class=HTMLResponse)
def jobs(request: Request, user: CurrentUser, session: Session, db: Db,
         kind: str = "", state: str = "", actor: str = "", page: int = 1):
    """The queue and the history of runs, readable by anyone who can sign in."""
    context = _jobs_context(db, user, session, kind, state, actor, page)
    context.update({
        "kinds": KINDS, "states": STATES,
        "actors": sorted(db[store.COLLECTION].distinct("actor")),
        "last_done": _last_done(db),
        "stages": [stage.name for stage in ALL_STAGES],
        "groups": PreparedStore.known_groups(db), "today": date.today().isoformat(),
    })
    return templates.TemplateResponse(request, "jobs.html", context)


@router.get("/jobs/fragment", response_class=HTMLResponse)
def jobs_fragment(request: Request, user: CurrentUser, session: Session, db: Db,
                  kind: str = "", state: str = "", actor: str = "", page: int = 1):
    """Render the same job lists without rebuilding the rest of the page."""
    context = _jobs_context(db, user, session, kind, state, actor, page)
    response = templates.TemplateResponse(request, "jobs_fragment.html", context)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/jobs/groups", response_class=HTMLResponse)
def jobs_groups(request: Request, user: CurrentUser, db: Db):
    """Render the publication group controls without rebuilding the jobs page."""
    response = templates.TemplateResponse(request, "jobs_groups.html", {
        "user": user, "groups": PreparedStore.known_groups(db),
    })
    response.headers["Cache-Control"] = "no-store"
    return response


def _collect_payload(form) -> dict:
    """One collection run, from a work id or a date range.

    The group comes from `group_name`, as in `pauk run`, so there is one naming rule.
    """
    work_id = str(form.get("work_id", "")).strip()
    date_from = str(form.get("date_from", "")).strip()
    date_to = str(form.get("date_to", "")).strip()
    if work_id and (date_from or date_to):
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            "выберите либо одну работу, либо период – не оба сразу")
    if not work_id and not date_from and not date_to:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            "укажите период или одну работу по идентификатору")
    if not work_id and not (date_from and date_to):
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            "период задаётся двумя датами, вторая пустая")
    if date_from:
        # PeriodSelector raises the same error for a bad date and a bad range.
        for what, value in (("начало", date_from), ("конец", date_to)):
            try:
                date.fromisoformat(value)
            except ValueError:
                raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                    f"{what} периода – не дата: {value!r}") from None
        try:
            # The ordering rule stays in the selector; only the wording is here.
            PeriodSelector(date_from, date_to)
        except ValueError:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                "начало периода позже его конца") from None
    try:
        group = validate_group(group_name(work_id=work_id or None,
                                          date_from=date_from or None,
                                          date_to=date_to or None))
    except ValueError as error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error)) from None
    source = str(form.get("source", "openalex")).strip().casefold()
    if source != "openalex":
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            f"сбор из источника {source!r} пока не реализован")
    return {"group": group, "source": source, "work_id": work_id or None,
            "date_from": date_from or None, "date_to": date_to or None}


def _payload_from(kind: JobKind, db, form) -> dict:
    """What the form said, in the shape this kind of job expects."""
    if kind is JobKind.COLLECT:
        return _collect_payload(form)
    if kind is JobKind.PIPELINE:
        # Not checked against existing groups: this run creates one.
        return _collect_payload(form) | _map_options(form)
    if kind is JobKind.PUBLISH:
        group = str(form.get("group", "")).strip()
        # Against the groups that exist: a request without the form meets it too.
        if group not in PreparedStore.known_groups(db):
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                f"нет подготовленных строк для группы {group!r}")
        return {"group": group}
    if kind is JobKind.MAP:
        return _map_options(form)
    if kind is JobKind.PRUNE:
        # An unticked checkbox sends nothing, which is the counting run.
        return {"apply": bool(form.get("apply"))}
    if kind is JobKind.VERSIONS:
        return {"llm": bool(form.get("llm"))}
    return {}


def _map_options(form) -> dict:
    """How to rebuild the map, left for the payload model to check.

    Values are not converted here (`int("null")` would end in a 500), and an
    absent key is left out so the model's default applies.
    """
    options: dict = {}
    seed = str(form.get("seed", "")).strip()
    if seed:
        options["seed"] = seed
    return options


@router.post("/jobs/cancel")
async def cancel(request: Request, user: Admin, db: Db, _: CsrfChecked):
    """Ask a run to stop.

    A queued job is cancelled outright; a running one is only asked, and the
    worker checks at safe points. A handler can finish before another check.
    """
    form = await request.form()
    job_id = str(form.get("job_id", "")).strip()
    if not store.request_cancel(db, job_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND,
                            "задача уже закончилась или её нет")
    logger.info("%s requested cancellation for job %s", user.actor, job_id)
    return RedirectResponse("/jobs", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/jobs/give-up")
async def give_up(request: Request, user: Admin, db: Db, _: CsrfChecked):
    """Close a run nothing is performing any more.

    The worker settles abandoned jobs only while running and after the lock
    lease expires; this closes e.g. a job cancelled before it ever started.
    """
    form = await request.form()
    job_id = str(form.get("job_id", "")).strip()
    if not store.give_up(db, job_id, busy=locks.taken(db)):
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "задача ещё жива или уже закончилась")
    logger.info("%s gave up on job %s", user.actor, job_id)
    return RedirectResponse("/jobs", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/jobs/repeat")
async def repeat(request: Request, user: Admin, db: Db, _: CsrfChecked):
    """Queue the same run again after it failed."""
    form = await request.form()
    job_id = str(form.get("job_id", "")).strip()
    job = store.repeat(db, job_id, actor=user.actor)
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND,
                            "повторить можно только законченную задачу")
    logger.info("%s queued %s again as %s", user.actor, job_id, job.id)
    return RedirectResponse("/jobs", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/jobs")
async def schedule(request: Request, user: Admin, db: Db, _: CsrfChecked):
    """Put a run in the queue."""
    form = await request.form()
    try:
        kind = JobKind(str(form.get("kind", "")))
    except ValueError:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            f"неизвестный вид задачи: {form.get('kind')!r}") from None
    try:
        job = store.enqueue(db, kind, _payload_from(kind, db, form), actor=user.actor)
    except HTTPException as error:
        # Back to the form, not to an error page that loses what was typed.
        if error.status_code != status.HTTP_400_BAD_REQUEST:
            raise
        return RedirectResponse(f"/jobs?problem={quote(str(error.detail))}",
                                status_code=status.HTTP_303_SEE_OTHER)
    except ValidationError as error:
        first = error.errors()[0]
        detail = (f"{'.'.join(str(part) for part in first['loc'])}: {first['msg']}")
        return RedirectResponse(f"/jobs?problem={quote(detail)}",
                                status_code=status.HTTP_303_SEE_OTHER)
    logger.info("%s queued a %s job: %s", user.actor, kind, job.id)
    return RedirectResponse(f"/jobs?queued={job.id}", status_code=status.HTTP_303_SEE_OTHER)
