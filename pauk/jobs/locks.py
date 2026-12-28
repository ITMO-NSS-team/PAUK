"""Taking turns over something only one runner may touch at a time.

Two publishes at once leave interleaved batches and an audit feed
describing an order that never happened.

The lock is taken by the pipeline functions, not by the worker: the
likeliest collision is somebody running `pauk publish graph` in a terminal
while the panel schedules the same thing.

Not a unique partial index, because mongomock refuses to create one.
"""

from __future__ import annotations

import logging
import os
import socket
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta

from pymongo.database import Database
from pymongo.errors import DuplicateKeyError, PyMongoError

from pauk.jobs.models import aware, now

logger = logging.getLogger(__name__)

COLLECTION = "job_locks"

# Long enough for a publish to keep its lock, short enough not to wedge the queue.
LEASE_MINUTES = 15
RENEW_SECONDS = 300


class Busy(RuntimeError):
    """Someone else holds the resource. Carries who and since when."""


def this_process() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


def acquire(db: Database, resource: str, owner: str) -> bool:
    """Take the resource, or report that it is taken.

    One update covers all three cases. An expired lock matches the filter
    and is taken over; a free resource matches nothing and the upsert
    inserts; a live lock matches nothing and the upsert collides on `_id`.
    Checking first and inserting second would leave a gap.
    """
    moment = now()
    try:
        db[COLLECTION].update_one(
            {"_id": resource, "expires_at": {"$lt": moment}},
            {"$set": {"owner": owner, "acquired_at": moment,
                      "expires_at": moment + timedelta(minutes=LEASE_MINUTES)}},
            upsert=True)
    except DuplicateKeyError:
        return False
    return True


def renew(db: Database, resource: str, owner: str) -> bool:
    """Push the lease out. Only the holder can, and only while it holds."""
    result = db[COLLECTION].update_one(
        {"_id": resource, "owner": owner},
        {"$set": {"expires_at": now() + timedelta(minutes=LEASE_MINUTES)}})
    return result.matched_count > 0


def release(db: Database, resource: str, owner: str) -> bool:
    """Give the resource back, never a lock somebody else took over."""
    return db[COLLECTION].delete_one({"_id": resource, "owner": owner}).deleted_count > 0


def holder(db: Database, resource: str) -> dict | None:
    """Who holds the resource, or None. An expired lock reads as free."""
    row = db[COLLECTION].find_one({"_id": resource})
    if row is None or aware(row["expires_at"]) < now():
        return None
    return row


def taken(db: Database) -> set[str]:
    """Resources somebody holds right now.

    Read before claiming, so a worker does not take a job it will only have
    to hand back. Expired locks are left out: nobody is holding those.
    """
    moment = now()
    return {row["_id"] for row in db[COLLECTION].find({}, {"expires_at": True})
            if aware(row["expires_at"]) >= moment}


@contextmanager
def held(db: Database, resource: str, owner: str | None = None, *,
         best_effort_release: bool = False) -> Iterator[str]:
    """Hold the resource for the length of a block.

    The lease is renewed in the background: a command run from a terminal has
    no worker beat, and a dedup on a subscription CLI holds the graph for hours.

    With best_effort_release, a Mongo error during release is logged and
    the lease expires normally. The operation keeps its result or exception.

    Raises:
        Busy: Somebody else has it. The caller decides what that means: a
            CLI says so and stops, a worker puts its job back in the queue.
    """
    owner = owner or this_process()
    if not acquire(db, resource, owner):
        current = holder(db, resource) or {}
        raise Busy(
            f"{resource} is busy: held by {current.get('owner', 'someone')} "
            f"since {current.get('acquired_at', 'a moment ago')}")
    logger.info("holding %s as %s", resource, owner)
    released = threading.Event()

    def keep_the_lease() -> None:
        while not released.wait(RENEW_SECONDS):
            try:
                renew(db, resource, owner)
            except PyMongoError as error:
                logger.warning("could not renew %s: %s", resource, error)

    renewal = threading.Thread(target=keep_the_lease, daemon=True, name=f"lease-{resource}")
    renewal.start()
    try:
        yield owner
    finally:
        released.set()
        renewal.join(timeout=5)
        try:
            release(db, resource, owner)
        except PyMongoError as error:
            if not best_effort_release:
                raise
            logger.warning("could not release %s, lease may remain until expiry: %s", resource, error)
        else:
            logger.info("released %s", resource)
