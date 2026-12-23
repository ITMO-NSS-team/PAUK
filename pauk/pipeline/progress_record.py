"""MongoDB progress for the external CLI watcher."""

from __future__ import annotations

import logging
import os
import re
from datetime import UTC, datetime
from threading import Lock
from time import time_ns
from types import TracebackType
from uuid import uuid4

from pymongo.database import Database
from pymongo.errors import AutoReconnect, DuplicateKeyError, PyMongoError

logger = logging.getLogger(__name__)

COLLECTION = "cli_progress"
_COUNTED = re.compile(r"(?P<label>.*) (?P<done>\d+)/(?P<total>\d+)")


class ProgressRecord:
    """Keep a separate progress record for one CLI invocation."""

    def __init__(self, db: Database, command: str, group: str) -> None:
        self.rows = db[COLLECTION]
        self.group = group
        self.command = command
        self.run_id = uuid4().hex
        self.started_ns = 0
        self.started_at: datetime | None = None
        self._lock = Lock()
        self._terminal: dict[str, object] | None = None
        self._latest: dict[str, object] | None = None
        self.stage: str | None = None
        self.stage_started_at: datetime | None = None
        self.stage_position: tuple[int, int] | None = None

    def __enter__(self) -> ProgressRecord:
        self.started_ns = time_ns()
        self.started_at = datetime.fromtimestamp(self.started_ns / 1_000_000_000, UTC)
        self._latest = {"updated_at": self.started_at, "finished_at": None, "outcome": None,
                        "stage": None, "stage_started_at": None, "stage_index": None,
                        "stage_total": None, "label": None, "rows_done": None, "rows_total": None}
        self._set(self._latest)
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 tb: TracebackType | None) -> None:
        with self._lock:
            if self._terminal is None:
                if self._latest is None:
                    return
                now = datetime.now(UTC)
                self._terminal = self._latest | {"finished_at": now, "updated_at": now,
                                                  "outcome": "failed" if exc_type else "done"}
            self._set(self._terminal, retry=True)

    @staticmethod
    def check_cancel() -> None:
        """CLI cancellation is handled by the process signal handlers."""

    def __call__(self, label: str, done: int, total: int) -> None:
        with self._lock:
            if self._terminal is not None:
                return
            now = datetime.now(UTC)
            position = done, total
            fields: dict[str, object] = {"updated_at": now, "stage_index": done, "stage_total": total,
                                         "finished_at": None, "outcome": None}
            if total == 0 or position != self.stage_position:
                self.stage, self.stage_started_at = label, now
                detail, rows_done, rows_total = None, None, None
            elif counted := _COUNTED.fullmatch(label):
                detail, rows_done, rows_total = counted["label"], int(counted["done"]), int(counted["total"])
            else:
                detail, rows_done, rows_total = label, None, None
            self.stage_position = position
            fields.update(stage=self.stage, stage_started_at=self.stage_started_at,
                          label=detail, rows_done=rows_done, rows_total=rows_total)
            self._latest = fields
            self._set(fields)

    def _set(self, fields: dict[str, object], *, retry: bool = False) -> None:
        # Use a separate key space from legacy group-keyed records. Only an
        # unfinished document belonging to this run can be updated.
        key = {"_id": f"run:{self.run_id}", "run_id": self.run_id, "group": self.group, "finished_at": None}
        update = {"$set": fields, "$setOnInsert": {
            "command": self.command, "pid": os.getpid(), "started_at": self.started_at,
            "started_ns": self.started_ns,
        }}
        for attempt in range(2 if retry else 1):
            try:
                try:
                    self.rows.update_one(key, update, upsert=True)
                except DuplicateKeyError:
                    # The conditional upsert can race a delayed initial insert
                    # or a terminal write whose acknowledgement was lost.
                    self.rows.update_one(key, update, upsert=False)
            except AutoReconnect as exc:
                if retry and attempt == 0:
                    continue
                logger.debug("progress record not written: %s", exc)
                return
            except PyMongoError as exc:
                logger.debug("progress record not written: %s", exc)
                return
            return
