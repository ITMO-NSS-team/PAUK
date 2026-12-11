"""What a job is, in types.

`pauk.models.processing` describes the state of one prepared row; this
describes the state of a whole run.

The payload is a model per kind rather than a free dict, because the panel
builds it from a form.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from pauk.storage.naming import validate_group


class JobKind(StrEnum):
    COLLECT = "collect"
    PUBLISH = "publish"
    DEDUP = "dedup"
    MAP = "map"
    PRUNE = "prune"
    HEALTH = "health"
    #: IS_VERSION edges between publications, `pauk versions link`.
    VERSIONS = "versions"
    #: Collect, publish, rebuild the map: one job, since publishing needs a group.
    PIPELINE = "pipeline"


class JobState(StrEnum):
    """CLAIMED sits between QUEUED and RUNNING because a worker takes the
    document first and the resource second. Without a state of its own the
    gap between them would read as running while nothing runs."""

    QUEUED = "queued"
    CLAIMED = "claimed"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


#: States a job will never leave.
FINAL = frozenset({JobState.DONE, JobState.FAILED, JobState.CANCELLED})

# Serialize graph writes and snapshot generation.
GRAPH = "graph"
# Serialize cross-group GitHub ownership changes with publishing.
GITHUB_MATCH = "github_match"


def now() -> datetime:
    """Current time at the precision BSON keeps.

    Mongo stores milliseconds, so a plain datetime.now() comes back rounded
    and a document read back differs from the one written.
    """
    moment = datetime.now(UTC)
    return moment.replace(microsecond=moment.microsecond // 1000 * 1000)


def aware(moment: datetime) -> datetime:
    """A stored time with a timezone on it. pymongo returns them naive, and
    comparing one against an aware now() raises."""
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


class CollectPayload(BaseModel):
    """`--works-file` is deliberately absent: it names a path on the machine
    running the pipeline, and a path from a browser reads unrelated files."""

    group: str
    source: str = "openalex"
    work_id: str | None = None
    date_from: str | None = None
    date_to: str | None = None

    @field_validator("group")
    @classmethod
    def _known_group(cls, value: str) -> str:
        return validate_group(value)


class PublishPayload(BaseModel):
    group: str

    @field_validator("group")
    @classmethod
    def _known_group(cls, value: str) -> str:
        return validate_group(value)


class DedupPayload(BaseModel):
    """Nothing to choose: dedup runs over every published group."""


class VersionRepairRef(BaseModel):
    """One generation of a durable obligation, not a saved graph decision."""

    collection_name: Literal["graph_overrides", "review_pairs"]
    document_id: str = Field(min_length=1)
    token: str = Field(min_length=1)


class VersionsPayload(BaseModel):
    """A full pass, a legacy pair reopen, or a durable repair reference."""

    llm: bool = False
    members: tuple[str, str] | None = None
    mode: Literal["current", "reopen"] = "reopen"
    repair: VersionRepairRef | None = None

    @field_validator("members")
    @classmethod
    def _pair(cls, value: tuple[str, str] | None) -> tuple[str, str] | None:
        if value is not None and (not all(value) or value[0] == value[1]):
            raise ValueError("a version pair needs two distinct publication IDs")
        return value


class HealthPayload(BaseModel):
    """Nothing to choose: the checks run over the whole graph."""


class PrunePayload(BaseModel):
    """Whether to remove what the comparison finds, or only count it.

    Off by default, and the page asks before turning it on. The first run
    on a graph that has never been compared lists everything a person ever
    added before their additions were written down, and that list is meant
    to be read rather than acted on.
    """

    apply: bool = False


class MapPayload(BaseModel):
    # No public/private switch: every rebuild writes both builds at once.
    seed: int = 42


class PipelinePayload(CollectPayload):
    """The collection run, plus what to do with what it found."""

    seed: int = 42


PAYLOADS: dict[JobKind, type[BaseModel]] = {
    JobKind.COLLECT: CollectPayload,
    JobKind.PUBLISH: PublishPayload,
    JobKind.DEDUP: DedupPayload,
    JobKind.MAP: MapPayload,
    JobKind.PRUNE: PrunePayload,
    JobKind.HEALTH: HealthPayload,
    JobKind.VERSIONS: VersionsPayload,
    JobKind.PIPELINE: PipelinePayload,
}


class Job(BaseModel):
    """One scheduled run, as stored.

    `resource` is derived from the kind and the payload rather than chosen
    by the caller, so two jobs touching the same thing cannot name it
    differently and slip past each other.
    """

    id: str
    kind: JobKind
    payload: dict = Field(default_factory=dict)
    resource: str
    state: JobState = JobState.QUEUED
    actor: str = "unknown"
    worker: str | None = None
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    heartbeat_at: datetime | None = None
    result: dict[str, int] = Field(default_factory=dict)
    error: str | None = None
    cancel_requested: bool = False
    #: Where inside the run it is; absent until something reports.
    progress: dict | None = None

    @property
    def is_final(self) -> bool:
        return self.state in FINAL


def parse_payload(kind: JobKind, payload: dict) -> BaseModel:
    """Check a payload against the model for its kind.

    Raises:
        ValidationError: The payload does not describe this kind of job.
    """
    return PAYLOADS[JobKind(kind)].model_validate(payload or {})


def resource_for(kind: JobKind, payload: BaseModel) -> str:
    """What the job contends for, for the queue to show and the panel to warn about.

    A collection run is scoped to its group and several can go side by side.
    Everything else writes the graph, including the whole pipeline: it
    collects into a group of its own, but it ends by publishing.
    """
    if JobKind(kind) is JobKind.COLLECT:
        return f"group:{payload.group}"
    return GRAPH
