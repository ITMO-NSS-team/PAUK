from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from threading import Lock, Timer
from time import monotonic
from typing import TypeVar

from tqdm import tqdm

from pauk.models.processing import ProcessingState, ProcessingStatus
from pauk.settings import Settings, settings
from pauk.sources.base import HttpClient
from pauk.storage import PreparedStore, RawStore

T = TypeVar("T")

#: Receives (label, done, total). The worker's reporter raises when a stop is
#: requested, so this is also where a stage can be cancelled.
OnProgress = Callable[[str, int, int], None]


@dataclass(frozen=True)
class PreparedSelection:
    entity: str
    ids: frozenset[str]


class _ProgressInterrupted(BaseException):
    """Carry a reporter error past source handlers that catch ordinary failures."""

    def __init__(self, error: Exception) -> None:
        self.error = error


class _TrailingProgress:
    """Serialize progress writes and publish the latest suppressed update once due."""

    def __init__(self, callback: OnProgress, interval: float) -> None:
        self._callback = callback
        self._interval = interval
        self._lock = Lock()
        self._last_at: float | None = None
        self._pending: tuple[str, int, int] | None = None
        self._timer: Timer | None = None
        self._error: BaseException | None = None
        self._closed = False

    def _remaining(self) -> float:
        return 0.0 if self._last_at is None else self._interval - (monotonic() - self._last_at)

    def _publish(self, state: tuple[str, int, int]) -> None:
        self._last_at = monotonic()
        self._callback(*state)

    def _schedule(self, delay: float) -> None:
        timer = Timer(delay, lambda: self._publish_pending(timer))
        timer.daemon = True
        self._timer = timer
        try:
            timer.start()
        except BaseException:
            self._timer = None
            raise

    def _publish_pending(self, timer: Timer) -> None:
        with self._lock:
            if self._closed or self._timer is not timer:
                return
            self._timer = None
            try:
                if (remaining := self._remaining()) > 0:
                    self._schedule(remaining)
                    return
                state, self._pending = self._pending, None
                if state is not None:
                    self._publish(state)
            except BaseException as error:
                self._error = error

    def report(self, state: tuple[str, int, int]) -> None:
        cancelled = None
        try:
            with self._lock:
                if self._error is not None:
                    raise self._error
                if self._closed:
                    return
                if (remaining := self._remaining()) > 0:
                    self._pending = state
                    if self._timer is None:
                        self._schedule(remaining)
                else:
                    cancelled, self._timer = self._timer, None
                    if cancelled is not None:
                        cancelled.cancel()
                    self._pending = None
                    self._publish(state)
        finally:
            if cancelled is not None:
                cancelled.join()

    def check_error(self) -> None:
        with self._lock:
            if self._error is not None:
                raise self._error

    def close(self) -> BaseException | None:
        with self._lock:
            self._closed = True
            timer, self._timer = self._timer, None
            self._pending = None
            if timer is not None:
                timer.cancel()
            error = self._error
        if timer is not None:
            timer.join()
        return error


class _ReportingBar(tqdm):
    """Report intermediate counts on update and completion only on explicit report."""

    def __init__(self, *, total: int | None, label: str, unit: str,
                 callback: Callable[[str, int, int, bool], None] | None) -> None:
        super().__init__(total=total, desc=label, unit=unit, dynamic_ncols=True, disable=None)
        self._label = label
        self._done = 0
        self._callback = callback

    def report(self, *, force: bool = True) -> None:
        if self._callback is not None:
            self._callback(self._label, self._done, self.total or 0, force)

    def set_description_str(self, desc: str | None = None, refresh: bool = True) -> None:
        self._label = desc or ""
        super().set_description_str(desc, refresh)

    def update(self, n: int = 1):
        refreshed = super().update(n)
        self._done += n
        if self.total is None or self._done < self.total:
            self.report(force=False)
        return refreshed

    def track(self, items: Iterable[T]) -> Iterator[T]:
        """Count items after the caller has considered them, including skips."""
        for item in items:
            yield item
            self.update()


class EnrichmentStage(ABC):
    name: str
    progress_label: str | None = None

    #: Ordinary progress reports are throttled by the clock rather than by row count.
    REPORT_SECONDS = 1.0

    def __init__(self, prepared: PreparedStore, raw: RawStore,
                 config: Settings | None = None,
                 selection: PreparedSelection | None = None,
                 force: bool = False,
                 on_progress: OnProgress | None = None, *,
                 check_cancel: Callable[[], None] | None = None) -> None:
        self.prepared = prepared
        self.raw = raw
        self.config = config or settings
        self.selection = selection
        self.force = force
        self.on_progress = on_progress
        self.check_cancel = check_cancel
        self._last_progress: tuple[float, tuple[str, int, int]] | None = None
        self._trailing: _TrailingProgress | None = None

    @contextmanager
    def _progress_scope(self) -> Iterator[None]:
        self._last_progress = None
        if self.on_progress is not None and self.check_cancel is not None:
            self._trailing = _TrailingProgress(self.on_progress, self.REPORT_SECONDS)
        try:
            yield
        except BaseException as error:
            if (background := self._close_progress()) is not None and background is not error:
                error.add_note(f"Background progress callback also failed: {type(background).__name__}")
            raise
        else:
            self._finish_progress()

    def _close_progress(self) -> BaseException | None:
        trailing, self._trailing = self._trailing, None
        return trailing.close() if trailing is not None else None

    def _finish_progress(self) -> None:
        if (error := self._close_progress()) is not None:
            raise error

    def _progress_checkpoint(self) -> None:
        if self._trailing is not None:
            self._trailing.check_error()
        if self.check_cancel is not None:
            self.check_cancel()

    def _report_progress(self, label: str, done: int, total: int, force: bool = False) -> None:
        if self.on_progress is None:
            return
        state = label, done, total
        if self._trailing is not None:
            self._trailing.report(state)
            return
        moment = monotonic()
        if self._last_progress is not None:
            last_at, last_state = self._last_progress
            if (force and state == last_state) or (not force and moment - last_at < self.REPORT_SECONDS):
                return
        self.on_progress(*state)
        self._last_progress = moment, state

    def selected(self, entity: str, identifier: str) -> bool:
        return self.selection is None or (
            self.selection.entity == entity and identifier in self.selection.ids
        )

    def in_scope(self, entity: str, identifier: str) -> bool:
        """False only when the run is scoped to a list of *this* entity's ids
        that does not name this one.

        Unlike `selected`, a selection aimed at another entity does not filter
        here: a stage that reaches its rows through several entities decides
        for itself what a publication-scoped run means for each of them.
        """
        return (self.selection is None
                or self.selection.entity != entity
                or identifier in self.selection.ids)

    def needs_attempt(self, state: ProcessingState | None) -> bool:
        """True if the stage should (re)process a row in this state.

        Normally completed rows are skipped; with force=True every selected
        row is reprocessed (e.g. after a bug fix or to re-judge with a newly
        configured external service).
        """
        if self.force:
            return True
        return state is None or state.status in {ProcessingStatus.NOT_STARTED, ProcessingStatus.FAILED}

    def progress(self, items: Iterable[T], *, total: int,
                 label: str | None = None, unit: str = "item") -> Iterator[T]:
        """Iterate with a throttled progress bar when stderr is interactive.

        Also reports progress to the worker and checks for a stop request,
        which is safe between two items.
        """
        said = 0.0
        described = label or self.progress_label or self.name
        with tqdm(total=total, desc=described, unit=unit,
                  dynamic_ncols=True, disable=None) as bar:
            for done, item in enumerate(items, start=1):
                yield item
                bar.update()
                if self.on_progress is None:
                    continue
                if (moment := monotonic()) - said >= self.REPORT_SECONDS:
                    said = moment
                    self.on_progress(described, done, total)

    @contextmanager
    def request_window(
        self, client: HttpClient, *, label: str, done: int, total: int, show_elapsed: bool = False,
        shared_progress: bool = False,
    ) -> Iterator[None]:
        """Use the existing reporter at HTTP admission and retry-wait seams.

        A reporter exception is not a failed source response. Carry it outside
        broad source-error handlers, then propagate the original exception.
        """
        if self.on_progress is None:
            yield
            return
        started = monotonic()
        last_at: float | None = None

        def report() -> None:
            nonlocal last_at
            moment = monotonic()
            description = f"{label} ({int(moment - started)}s)" if show_elapsed else label
            try:
                if shared_progress:
                    self._report_progress(description, done, total)
                elif last_at is None or moment - last_at >= self.REPORT_SECONDS:
                    last_at = moment
                    self.on_progress(description, done, total)
            except Exception as exc:
                raise _ProgressInterrupted(exc) from exc

        previous = getattr(client, "on_wait", None)
        client.on_wait = report
        try:
            report()
            yield
            if shared_progress and self._trailing is not None:
                self._trailing.check_error()
        except _ProgressInterrupted as exc:
            raise exc.error from None
        finally:
            client.on_wait = previous

    def progress_bar(self, *, total: int | None, label: str | None = None,
                     unit: str = "item", report_progress: bool = False) -> _ReportingBar:
        """Create a manual bar, optionally reporting progress without a terminal."""
        return _ReportingBar(total=total, label=label or self.progress_label or self.name, unit=unit,
                             callback=self._report_progress if report_progress else None)

    @abstractmethod
    def run(self) -> dict[str, int]:
        raise NotImplementedError
