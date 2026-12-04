"""The queue: putting a job in, taking it out, saying how it ended.

One document per scheduled run. Nothing here performs work or touches
Neo4j, which is what lets the queue be tested without a graph.
"""

from __future__ import annotations

import logging
import secrets
from datetime import timedelta

from pymongo.database import Database

from pauk.jobs.locks import LEASE_MINUTES
from pauk.jobs.models import (
    FINAL,
    Job,
    JobKind,
    JobState,
    aware,
    now,
    parse_payload,
    resource_for,
)

logger = logging.getLogger(__name__)

COLLECTION = "jobs"

#: Where a running worker leaves its mark. Separate from the jobs it takes:
#: an idle worker has no job to attach itself to.
WORKERS = "job_workers"

PAGE = 50

# Silence before the page says so: several missed beats, not a slow step.
QUIET_MINUTES = 5

#: Three turns of the loop: a slow Mongo should not blink the page between
#: "here" and "gone".
PRESENT_SECONDS = 20


def enqueue(db: Database, kind: JobKind, payload: dict | None = None,
            actor: str = "unknown") -> Job:
    """Schedule a run.

    The payload is checked here, not when the worker picks it up, so a bad
    form is refused while somebody is still looking at the page.

    Raises:
        ValidationError: The payload does not describe this kind of job.
    """
    kind = JobKind(kind)
    parsed = parse_payload(kind, payload or {})
    moment = now()
    document = {
        "_id": secrets.token_urlsafe(12),
        "kind": str(kind),
        "payload": parsed.model_dump(mode="json"),
        "resource": resource_for(kind, parsed),
        "state": str(JobState.QUEUED),
        "actor": actor,
        "worker": None,
        "created_at": moment,
        "started_at": None,
        "finished_at": None,
        "heartbeat_at": None,
        "result": {},
        "error": None,
        "cancel_requested": False,
    }
    db[COLLECTION].insert_one(document)
    logger.info("job %s queued: %s by %s", document["_id"], kind, actor)
    return _as_job(document)


def claim(db: Database, worker: str, busy: set[str] | None = None) -> Job | None:
    """Take the oldest queued job, or None when there is nothing to do.

    One operation, so two workers cannot walk away with the same document.
    The resource is taken separately; a job whose resource is busy goes
    back with `requeue`.

    Args:
        busy: Resources somebody already holds. Jobs waiting on those are
            passed over rather than taken and handed straight back. Otherwise
            the oldest job would be claimed every turn, and while it waited
            for the graph it would hold up everything behind it, including
            runs wanting a different resource entirely.
    """
    moment = now()
    query: dict = {"state": str(JobState.QUEUED), "$or": [
        {"available_at": {"$exists": False}}, {"available_at": {"$lte": moment}},
    ]}
    if busy:
        query["resource"] = {"$nin": sorted(busy)}
    document = db[COLLECTION].find_one_and_update(
        query,
        {"$set": {"state": str(JobState.CLAIMED), "worker": worker,
                  "heartbeat_at": moment}},
        # `_id` only breaks a tie: two jobs can share a created_at.
        sort=[("created_at", 1), ("_id", 1)],
        return_document=True)
    if document is None:
        return None
    logger.info("job %s claimed by %s", document["_id"], worker)
    return _as_job(document)


def start(db: Database, job_id: str) -> bool:
    """Mark a claimed job as actually running, now that it holds its resource."""
    moment = now()
    result = db[COLLECTION].update_one(
        {"_id": job_id, "state": str(JobState.CLAIMED)},
        {"$set": {"state": str(JobState.RUNNING), "started_at": moment,
                  "heartbeat_at": moment}})
    return result.matched_count > 0


def requeue(db: Database, job_id: str, *, delay_seconds: int = 0) -> bool:
    """Put a job back because the resource it needs was taken.

    Not a failure: the run is still wanted, just not now. Accepts a running
    job as well as a claimed one, because a resource turns out to be busy
    only after the job has been marked as started.
    """
    result = db[COLLECTION].update_one(
        {"_id": job_id, "state": {"$in": [str(JobState.CLAIMED), str(JobState.RUNNING)]}},
        {"$set": {"state": str(JobState.QUEUED), "worker": None,
                  "started_at": None, "heartbeat_at": None,
                  "available_at": now() + timedelta(seconds=delay_seconds)}})
    return result.matched_count > 0


def heartbeat(db: Database, job_id: str) -> bool:
    """Say the run is still alive. A job that stops saying so is stuck.

    Answered by `matched_count`. Two beats inside one millisecond write the
    same value and Mongo reports nothing modified, but the question is
    whether a running job was found.
    """
    result = db[COLLECTION].update_one(
        {"_id": job_id, "state": str(JobState.RUNNING)},
        {"$set": {"heartbeat_at": now()}})
    return result.matched_count > 0


def finish(db: Database, job_id: str, result: dict[str, int] | None = None) -> bool:
    """Record a run that completed, with whatever counts it produced."""
    return _settle(db, job_id, JobState.DONE, result=dict(result or {}))


def _finish_running(db: Database, job_id: str, result: dict[str, int]) -> JobState | None:
    """Let an accepted cancellation win over successful worker completion.

    Both transitions match the current state and flag on the job document.
    Once set on a running job, the flag cannot be cleared by another writer.
    """
    running = {"state": str(JobState.RUNNING)}
    if _settle(db, job_id, JobState.DONE, when={**running, "cancel_requested": {"$ne": True}},
               result=dict(result)):
        return JobState.DONE
    if _settle(db, job_id, JobState.CANCELLED, when={**running, "cancel_requested": True}):
        return JobState.CANCELLED
    return None


def fail(db: Database, job_id: str, error: str) -> bool:
    """Record a run that raised. The message is kept for the page to show."""
    return _settle(db, job_id, JobState.FAILED, error=error)


def cancelled(db: Database, job_id: str) -> bool:
    """Record a run that stopped because it was asked to."""
    return _settle(db, job_id, JobState.CANCELLED)


def request_cancel(db: Database, job_id: str) -> bool:
    """Ask a job to stop.

    A flag rather than a signal, so a half-written batch is never abandoned
    in the middle. A job that has not started yet is cancelled outright.
    """
    moment = now()
    queued = db[COLLECTION].update_one(
        {"_id": job_id, "state": str(JobState.QUEUED)},
        {"$set": {"state": str(JobState.CANCELLED), "cancel_requested": True,
                  "finished_at": moment}})
    if queued.matched_count:
        return True
    running = db[COLLECTION].update_one(
        {"_id": job_id, "state": {"$in": [str(JobState.CLAIMED), str(JobState.RUNNING)]}},
        {"$set": {"cancel_requested": True}})
    # Asking twice must not answer "no such job" the second time.
    return running.matched_count > 0


def _settle(db: Database, job_id: str, state: JobState, *,
            when: dict | None = None, **fields) -> bool:
    """Move a job to a state it will not leave."""
    if when is None:
        when = {"state": {"$nin": [str(name) for name in FINAL]}}
    update = {"state": str(state), "finished_at": now(), **fields}
    result = db[COLLECTION].update_one({"_id": job_id, **when}, {"$set": update})
    if result.matched_count:
        logger.info("job %s %s", job_id, state)
    return result.matched_count > 0


def is_quiet(job: Job, minutes: int = QUIET_MINUTES) -> bool:
    """Whether the job has stopped saying it is alive.

    Enough to warn about, not enough to act on. The beat comes from a
    thread of its own, so silence usually means the process is gone, but
    it can also mean Mongo was unreachable for a few minutes while the run
    carried on.
    """
    if job.state not in (JobState.CLAIMED, JobState.RUNNING):
        return False
    last = job.heartbeat_at or job.started_at or job.created_at
    return aware(last) < now() - timedelta(minutes=minutes)


def reap_stale(db: Database, minutes: int = LEASE_MINUTES) -> int:
    """Settle jobs whose worker stopped answering.

    Without this they sit in "under way" for ever: the only thing that ever
    moved a job out of that state was the worker that had it, and that
    worker is gone. A run somebody asked to stop is recorded as stopped;
    anything else as failed, because it was.

    Waits out the lock lease rather than the shorter quiet threshold. A job
    that has been silent for five minutes may still hold a live lease and
    still be writing; declaring it dead then would settle a run that is
    going on, and would not free anything either: the lock outlives the
    verdict by another ten minutes. The page warns at five; this acts at
    fifteen, when the lease cannot be alive any more.

    Returns:
        How many were settled.
    """
    settled = 0
    for job in running(db):
        if not is_quiet(job, minutes):
            continue
        if job.cancel_requested:
            settled += cancelled(db, job.id)
        else:
            settled += fail(db, job.id, "воркер перестал отвечать")
    if settled:
        logger.warning("settled %d job(s) nobody was running", settled)
    return settled


def progress(db: Database, job_id: str, step: str, done: int = 0, total: int = 0,
             phase: int | None = None) -> bool:
    """Say which part of a run is under way.

    A run takes hours, and until now the only thing it said about itself was
    that it was alive. Written on the job rather than logged: the page is
    where somebody asks, and the log is on another machine.
    """
    result = db[COLLECTION].update_one(
        {"_id": job_id, "state": {"$nin": [str(name) for name in FINAL]}},
        {"$set": {"progress": {"step": step, "done": done, "total": total,
                               "phase": phase, "at": now()}}})
    return result.matched_count > 0


def give_up(db: Database, job_id: str, busy: set[str] | None = None) -> bool:
    """Settle a job whose worker is gone, without waiting for another one.

    `reap_stale` waits out the whole lock lease because a silent job may
    still hold one and still be writing. That reasoning does not apply when
    the resource is free: a live worker beats every minute and holds what it
    touches, so silence plus an unheld resource means nothing is in flight.

    Args:
        busy: Resources somebody holds, from `locks.taken`. A job waiting on
            one of them is left alone whatever its state.

    Returns:
        Whether the job was settled. False for a job that is running fine,
        has already ended, or whose resource is taken.
    """
    job = read(db, job_id)
    if job is None or job.is_final or job.resource in (busy or set()):
        return False
    if not is_quiet(job):
        return False
    if job.cancel_requested:
        return cancelled(db, job_id)
    return fail(db, job_id, "воркер перестал отвечать")


def repeat(db: Database, job_id: str, actor: str = "unknown") -> Job | None:
    """Queue the same run again, from what the old one recorded.

    The payload is on the job, so a rerun needs nothing typed in twice, which is where a period gets mistyped and the run
    collects the wrong months. A new document rather than a reset: the failure stays in the
    history, and two attempts read as two attempts.
    """
    job = read(db, job_id)
    if job is None or not job.is_final:
        return None
    return enqueue(db, job.kind, dict(job.payload), actor=actor)


def read(db: Database, job_id: str) -> Job | None:
    document = db[COLLECTION].find_one({"_id": job_id})
    return _as_job(document) if document else None


def running(db: Database, resource: str | None = None) -> list[Job]:
    """Jobs under way, for the banner that warns an editor.

    Includes claimed ones. The work has not started yet, but it is about
    to, and somebody deciding whether to save now wants to know.
    """
    query: dict = {"state": {"$in": [str(JobState.CLAIMED), str(JobState.RUNNING)]}}
    if resource is not None:
        query["resource"] = resource
    rows = db[COLLECTION].find(query).sort([("created_at", 1), ("_id", 1)])
    return [_as_job(row) for row in rows]


def recent(db: Database, *, kind: str = "", state: str = "", actor: str = "",
           limit: int = PAGE, skip: int = 0) -> list[Job]:
    """One page of the history, newest first."""
    query = {name: value for name, value
             in (("kind", kind), ("state", state), ("actor", actor)) if value}
    rows = db[COLLECTION].find(query).sort(
        [("created_at", -1), ("_id", -1)]).skip(skip).limit(limit)
    return [_as_job(row) for row in rows]


def count(db: Database, *, kind: str = "", state: str = "", actor: str = "") -> int:
    query = {name: value for name, value
             in (("kind", kind), ("state", state), ("actor", actor)) if value}
    return db[COLLECTION].count_documents(query)


def mark_present(db: Database, name: str) -> None:
    """Say that this worker is here, right now.

    A worker that is idle holds no job and writes nothing else, so without
    this the page cannot tell "nobody started the worker" from "the worker
    is waiting for something to do", and those need different things from
    the person reading it.
    """
    db[WORKERS].update_one({"_id": name}, {"$set": {"seen_at": now()}}, upsert=True)


def mark_gone(db: Database, name: str) -> None:
    """Take the mark back when the worker leaves on its own.

    Without it a stopped worker would go on looking alive until its mark
    goes stale, which is exactly the moment somebody is deciding whether
    to start one.
    """
    db[WORKERS].delete_one({"_id": name})


def workers_present(db: Database, seconds: int = PRESENT_SECONDS) -> list[str]:
    """Names of the workers that have said they are here lately.

    Empty means nobody is taking jobs off the queue: they will pile up
    until somebody runs `pauk admin worker`.
    """
    fresh = now() - timedelta(seconds=seconds)
    return sorted(row["_id"] for row in
                  db[WORKERS].find({"seen_at": {"$gte": fresh}}, {"_id": 1}))


def _as_job(document: dict) -> Job:
    """One stored document as a Job.

    Validated rather than trusted, so a document written by an older
    version fails here instead of halfway through a run.
    """
    return Job.model_validate({**document, "id": document["_id"]})
