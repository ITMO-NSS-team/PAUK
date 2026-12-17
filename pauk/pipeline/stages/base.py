from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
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

    #: Minimum seconds between hook calls; each call costs two Mongo round trips,
    #: so it is throttled by the clock rather than by row count.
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

    def _report_progress(self, label: str, done: int, total: int, force: bool = False) -> None:
        if self.on_progress is None:
            return
        moment = monotonic()
        state = label, done, total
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
