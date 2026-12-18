"""MongoDB progress for the external CLI watcher."""

from __future__ import annotations

import logging
import os
import re
from datetime import UTC, datetime
from time import time_ns
from types import TracebackType
from uuid import uuid4

from pymongo.database import Database
from pymongo.errors import AutoReconnect, DuplicateKeyError, PyMongoError

logger = logging.getLogger(__name__)

COLLECTION = "cli_progress"
_COUNTED = re.compile(r"(?P<label>.*) (?P<done>\d+)/(?P<total>\d+)")


class ProgressRecord:
    """Keep the latest CLI run for each group in the watcher's existing format."""

    def __init__(self, db: Database, command: str, group: str) -> None:
        self.rows = db[COLLECTION]
        self.group = group
        self.command = command
        self.run_id = uuid4().hex
        self.started_ns = 0
        self.started_at: datetime | None = None
        self._claimed = False
        self._latest: dict[str, object] | None = None
        self.stage: str | None = None
        self.stage_started_at: datetime | None = None
        self.stage_position: tuple[int, int] | None = None

    def __enter__(self) -> ProgressRecord:
        self.started_ns = time_ns()
        self.started_at = datetime.fromtimestamp(self.started_ns / 1_000_000_000, UTC)
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 tb: TracebackType | None) -> None:
        if self._latest is not None:
            now = datetime.now(UTC)
            self._set(self._latest | {"finished_at": now, "updated_at": now,
                                      "outcome": "failed" if exc_type else "done"}, retry=True)

    @staticmethod
    def check_cancel() -> None:
        """CLI cancellation is handled by the process signal handlers."""

    def __call__(self, label: str, done: int, total: int) -> None:
        now = datetime.now(UTC)
        position = done, total
        fields: dict[str, object] = {"updated_at": now, "stage_index": done, "stage_total": total}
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
        claim = not self._claimed
        key: dict[str, object] = {"_id": self.group}
        if claim:
            # For equal start times the first claimant keeps ownership.
            key["$or"] = [
                {"run_id": self.run_id},
                {"started_ns": {"$lt": self.started_ns}},
                {"started_ns": {"$exists": False}},
            ]
            fields = {"command": self.command, "pid": os.getpid(), "started_at": self.started_at,
                      "started_ns": self.started_ns, "run_id": self.run_id, "finished_at": None,
                      "outcome": None} | fields
        else:
            key["run_id"] = self.run_id
        for attempt in range(2 if retry else 1):
            try:
                self.rows.update_one(key, {"$set": fields}, upsert=claim)
            except DuplicateKeyError:
                if claim:
                    # A conditional upsert lost ownership. A later event can retry a race.
                    return
                logger.debug("progress record update hit a duplicate key", exc_info=True)
                return
            except AutoReconnect as exc:
                if retry and attempt == 0:
                    continue
                logger.debug("progress record not written: %s", exc)
                return
            except PyMongoError as exc:
                logger.debug("progress record not written: %s", exc)
                return
            self._claimed = True
            return
