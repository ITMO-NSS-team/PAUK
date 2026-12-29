"""Evidence of institutional affiliation, not a current-employment classifier."""

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from pauk.models.identity import verified_openalex_author_id
from pauk.models.person import (
    Affiliation,
    MembershipEvidence,
    MembershipOrcidSource,
    MembershipOwnerSources,
    MembershipWorkSource,
    Person,
)
from pauk.models.relations import Authorship

ITMO_ROR_ID = "04txgxn49"
POLICY_VERSION = "itmo-membership-v1"
_ROR = re.compile(r"(?:https?://ror\.org/)?(0[a-z0-9]{8})/?", re.IGNORECASE)
logger = logging.getLogger(__name__)


def normalize_ror(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    match = _ROR.fullmatch(value.strip())
    return match.group(1).lower() if match else None


def authorship_institution_rors(authorship: dict) -> list[str] | None:
    institutions = authorship.get("institutions")
    if not isinstance(institutions, list):
        return None
    rors = [normalize_ror(row.get("ror")) if isinstance(row, dict) else None for row in institutions]
    # Partial institution resolution cannot establish a negative result.
    if None in rors and ITMO_ROR_ID not in rors:
        return None
    return sorted({ror for ror in rors if ror is not None})


@dataclass(frozen=True)
class MembershipResult:
    status: Literal["supported", "unsupported", "unknown"]
    is_itmo: bool
    evidence: list[MembershipEvidence]
    policy: str = POLICY_VERSION


def iter_work_membership(person: Person) -> list[MembershipWorkSource | Authorship]:
    represented = {
        (row.institution_source_person_id, row.institution_source_id or row.publication_id)
        for row in person.membership_work_sources
    }
    displays = {(row.publication_id, row.position) for row in person.membership_work_sources}
    return [
        *person.membership_work_sources,
        *[
            row
            for row in person.authored
            if (row.institution_source_person_id, row.institution_source_id or row.publication_id) not in represented
            and not (row.institution_source_id is None and (row.publication_id, row.position) in displays)
        ],
    ]


def merge_owner_sources(
    first: list[MembershipOwnerSources],
    second: list[MembershipOwnerSources],
) -> list[MembershipOwnerSources]:
    """An ordinary merge may extend an inventory but cannot certify missing history."""
    merged: dict[str, MembershipOwnerSources] = {}
    for source in [*first, *second]:
        incoming = source.model_copy(deep=True)
        if incoming.policy != POLICY_VERSION:
            incoming.work_ids = incoming.orcid_ids = None
        current = merged.get(incoming.source_person_id)
        if current is None:
            merged[incoming.source_person_id] = incoming
            continue
        for field in ("work_ids", "orcid_ids"):
            old, new = getattr(current, field), getattr(incoming, field)
            setattr(current, field, None if old is None or new is None else sorted(set(old) | set(new)))
        stamps = [
            stamp
            for value in (current.observed_at, incoming.observed_at)
            if (stamp := source_observed_at(value)) is not None
        ]
        current.observed_at = max(stamps, default=None)
    return [merged[owner] for owner in sorted(merged)]


def extend_owner_sources(
    person: Person,
    owner: str | None,
    *,
    work_id: str | None = None,
    orcid_id: str | None = None,
    observed_at: datetime | None = None,
) -> None:
    """A partial refresh extends an existing inventory without inventing completeness."""
    for source in person.membership_owner_sources:
        if source.source_person_id != owner or source.policy != POLICY_VERSION:
            continue
        for field, value in (("work_ids", work_id), ("orcid_ids", orcid_id)):
            inventory = getattr(source, field)
            if inventory is not None and value and value not in inventory:
                inventory.append(value)
                inventory.sort()
        stamp = source_observed_at(observed_at)
        previous = source_observed_at(source.observed_at)
        if stamp is not None and (previous is None or stamp > previous):
            source.observed_at = stamp


def membership_source_owners(person: Person) -> set[str]:
    """Keep source-owned evidence under its original owner, not an opaque PAUK ID."""
    internal_ids = {person.id, *person.merged_ids}
    if person.schema_version < 2 or not person.id.startswith("per_"):
        return internal_ids
    owners = {row.source_person_id for row in person.membership_owner_sources}
    owners.update(
        row.institution_source_person_id for row in iter_work_membership(person) if row.institution_source_person_id
    )
    owners.update(
        row.source_person_id
        for row in [*person.affiliations, *person.membership_evidence, *person.membership_orcid_sources]
        if row.source_person_id
    )
    owners.update(
        identifier
        for value in [person.openalex_id, *(item.value for item in person.identifiers if item.scheme == "openalex")]
        if (identifier := verified_openalex_author_id(value))
    )
    owners.update(identifier for identifier in person.merged_ids if not identifier.startswith("per_"))
    return owners or internal_ids


def membership_sources_complete(person: Person) -> bool:
    """Prove negative coverage for every original owner, not just visible source rows."""
    owners = membership_source_owners(person)
    manifests = {row.source_person_id: row for row in merge_owner_sources(person.membership_owner_sources, [])}
    if any(owner not in manifests for owner in owners):
        return False
    if any(
        manifests[owner].policy != POLICY_VERSION
        or manifests[owner].work_ids is None
        or manifests[owner].orcid_ids is None
        for owner in owners
    ):
        return False
    expected_works = {(owner, work) for owner in owners for work in manifests[owner].work_ids or []}
    observed_works = set()
    for row in iter_work_membership(person):
        key = (row.institution_source_person_id, row.institution_source_id)
        if key not in expected_works or row.institution_rors is None:
            return False
        observed_works.add(key)
    if expected_works != observed_works:
        return False
    expected_orcids = {(owner, source) for owner in owners for source in manifests[owner].orcid_ids or []}
    observed_orcids = {(row.source_person_id, row.source_id) for row in person.membership_orcid_sources}
    if not expected_orcids <= observed_orcids or not observed_orcids <= expected_orcids:
        return False
    if person.orcid and not any(source == person.orcid for _, source in expected_orcids):
        return False
    return all(
        (row.source_person_id, row.source_id) in expected_orcids
        for row in person.affiliations
        if row.source == "orcid"
    )


def _capture_work_membership(person: Person) -> None:
    for row in iter_work_membership(person):
        if isinstance(row, Authorship):
            person.membership_work_sources.append(MembershipWorkSource.model_validate(row.model_dump()))


def refresh_authorship_summary(person: Person) -> None:
    """Project source facts onto display rows without dropping authorship data."""
    for row in person.authored:
        sources = [
            source
            for source in person.membership_work_sources
            if (source.publication_id, source.position) == (row.publication_id, row.position)
            and (
                row.institution_source_person_id is None
                or source.institution_source_person_id == row.institution_source_person_id
            )
        ]
        if not sources:
            continue
        rors = sorted({ror for source in sources for ror in source.institution_rors or []})
        row.institution_rors = rors if rors or all(source.institution_rors is not None for source in sources) else None
        owners = {source.institution_source_person_id for source in sources}
        works = {source.institution_source_id for source in sources}
        row.institution_source_person_id = next(iter(owners)) if len(owners) == 1 else None
        row.institution_source_id = next(iter(works)) if len(works) == 1 else None
        row.institution_observed_at = sources[0].institution_observed_at if len(sources) == 1 else None


def coalesce_authorships(person: Person) -> None:
    """Keep one display slot while retaining every original work's source state."""
    _capture_work_membership(person)
    versions: dict[tuple[str, str], dict[str, set[int | None]]] = {}
    source_positions: set[tuple[str, str, int | None]] = set()
    for source in person.membership_work_sources:
        owner, work = source.institution_source_person_id, source.institution_source_id
        if owner is None or work is None:
            continue
        versions.setdefault((source.publication_id, owner), {}).setdefault(work, set()).add(source.position)
        source_positions.add((source.publication_id, owner, source.position))
    display_positions = {
        (publication_id, owner, position)
        for (publication_id, owner), works in versions.items()
        for position in works[publication_id if publication_id in works else next(iter(works))]
    }
    authored: list[Authorship] = []
    known_indices: dict[tuple[str, str, int | None], int] = {}
    for row in person.authored:
        owner = row.institution_source_person_id
        key = (row.publication_id, owner, row.position) if owner is not None else None
        if key in source_positions and key not in display_positions:
            continue
        if key is None:
            if row not in authored:
                authored.append(row)
            continue
        index = known_indices.get(key)
        if index is None:
            known_indices[key] = len(authored)
            authored.append(row)
            continue
        current = authored[index]
        current.is_corresponding = current.is_corresponding or row.is_corresponding
        if row.affiliation and (not current.affiliation or current.affiliation_source and not row.affiliation_source):
            current.affiliation = row.affiliation
            current.affiliation_source = row.affiliation_source
    person.authored = authored
    refresh_authorship_summary(person)


def refresh_authorship_membership(
    person: Person,
    row: Authorship | MembershipWorkSource,
    raw_authorship: dict,
    source_person_id: str,
    source_work_id: str,
    observed_at: datetime | None = None,
    *,
    snapshot_accepted: bool = False,
) -> None:
    """Replace only a source slot that actually supplied institution evidence."""
    extend_owner_sources(person, source_person_id, work_id=source_work_id, observed_at=observed_at)
    rors = authorship_institution_rors(raw_authorship)
    if rors is None:
        return
    if not snapshot_accepted and not authorship_snapshot_is_current(
        person, source_person_id, source_work_id, observed_at
    ):
        if (
            source_observed_at(observed_at) == source_observed_at(row.institution_observed_at)
            and rors != row.institution_rors
        ):
            logger.warning("Conflicting equal-time authorship snapshot for %s / %s", source_person_id, source_work_id)
        return
    if (
        isinstance(row, Authorship)
        and row.institution_source_id is None
        and not any(
            (source.publication_id, source.position) == (row.publication_id, row.position)
            for source in person.membership_work_sources
        )
    ):
        row.institution_source_person_id = source_person_id
        row.institution_source_id = source_work_id
    _capture_work_membership(person)
    source_row = next(
        (
            entry
            for entry in person.membership_work_sources
            if (entry.institution_source_person_id, entry.institution_source_id, entry.position)
            == (source_person_id, source_work_id, row.position)
        ),
        None,
    )
    if source_row is None:
        source_row = MembershipWorkSource(publication_id=row.publication_id, position=row.position)
        person.membership_work_sources.append(source_row)
    person.membership_evidence = [
        claim
        for claim in person.membership_evidence
        if not (
            claim.source == "openalex_work"
            and claim.source_person_id == source_person_id
            and claim.source_id == source_work_id
            and claim.position == row.position
        )
    ]
    source_row.publication_id = row.publication_id
    source_row.institution_rors = rors
    source_row.institution_source_person_id = source_person_id
    source_row.institution_source_id = source_work_id
    source_row.institution_observed_at = observed_at
    refresh_authorship_summary(person)


def source_observed_at(value: object) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def authorship_snapshot_is_current(
    person: Person,
    source_person_id: str,
    source_work_id: str,
    observed_at: datetime | None,
) -> bool:
    incoming = source_observed_at(observed_at)
    previous = [
        stamp
        for row in iter_work_membership(person)
        if row.institution_source_person_id == source_person_id
        and row.institution_source_id == source_work_id
        and (stamp := source_observed_at(row.institution_observed_at)) is not None
    ]
    return not previous or incoming is not None and incoming > max(previous)


def reconcile_authorship_snapshot(
    person: Person,
    source_work_id: str,
    slots: dict[tuple[str, int], list[str] | None],
    observed_at: datetime | None,
    *,
    complete: bool,
) -> None:
    """Retire superseded membership claims without deleting authorship history."""
    _capture_work_membership(person)
    owners = {owner for owner, _ in slots}
    current_owners = {
        row.institution_source_person_id
        for row in person.membership_work_sources
        if row.institution_source_id == source_work_id
        and row.institution_source_person_id is not None
        and authorship_snapshot_is_current(person, row.institution_source_person_id, source_work_id, observed_at)
    }
    for row in person.membership_work_sources:
        owner = row.institution_source_person_id
        if row.institution_source_id != source_work_id or owner is None:
            continue
        if owner not in current_owners:
            expected = slots.get((owner, row.position))
            if source_observed_at(observed_at) == source_observed_at(row.institution_observed_at) and (
                expected is not None
                and expected != row.institution_rors
                or complete
                and owner not in owners
                and row.institution_rors
            ):
                logger.warning("Conflicting equal-time authorship snapshot for %s / %s", owner, source_work_id)
            continue
        key = (owner, row.position)
        if key in slots:
            continue
        if not complete:
            continue
        if owner in owners and any(rors is None for (source_owner, _), rors in slots.items() if source_owner == owner):
            continue
        refresh_authorship_membership(
            person,
            row,
            {"institutions": []},
            owner,
            source_work_id,
            observed_at,
            snapshot_accepted=True,
        )


def orcid_source_owner(person: Person, source_id: str) -> str | None:
    """A merged scalar ORCID does not identify which original person supplied it."""
    expected_owners = membership_source_owners(person)
    if not person.merged_ids and len(expected_owners) == 1:
        return next(iter(expected_owners))
    owners = {
        row.source_person_id
        for row in [*person.affiliations, *person.membership_evidence]
        if row.source == "orcid" and row.source_id == source_id and row.source_person_id in expected_owners
    }
    owners.update(
        row.source_person_id
        for row in person.membership_orcid_sources
        if row.source_id == source_id and row.source_person_id in expected_owners
    )
    return next(iter(owners)) if len(owners) == 1 else None


def refresh_orcid_membership(
    person: Person,
    affiliations: list[Affiliation],
    source_person_id: str | None,
    source_id: str,
    *,
    observed_at: datetime | None = None,
) -> None:
    """A successful ORCID response supersedes this owner's earlier response."""
    incoming = source_observed_at(observed_at)
    previous = [
        stamp
        for row in person.membership_orcid_sources
        if (row.source_person_id, row.source_id) == (source_person_id, source_id)
        and (stamp := source_observed_at(row.observed_at)) is not None
    ]
    if previous and (incoming is None or incoming <= max(previous)):
        return
    extend_owner_sources(person, source_person_id, orcid_id=source_id, observed_at=observed_at)

    def belongs_to_source(owner: str | None, record: str | None) -> bool:
        if source_person_id is None:
            return owner is None and record == source_id
        return (
            owner == source_person_id
            and record in {None, source_id}
            or (owner is None and not person.merged_ids and record in {None, source_id})
        )

    person.affiliations = [
        row
        for row in person.affiliations
        if not (row.source == "orcid" and belongs_to_source(row.source_person_id, row.source_id))
    ]
    person.membership_evidence = [
        row
        for row in person.membership_evidence
        if not (row.source == "orcid" and belongs_to_source(row.source_person_id, row.source_id))
    ]
    person.membership_orcid_sources = [
        row
        for row in person.membership_orcid_sources
        if (row.source_person_id, row.source_id) != (source_person_id, source_id)
    ]
    person.membership_orcid_sources.append(
        MembershipOrcidSource(
            source_id=source_id,
            source_person_id=source_person_id,
            observed_at=source_observed_at(observed_at),
        )
    )
    for affiliation in affiliations:
        row = affiliation.model_copy(deep=True)
        row.source_person_id = source_person_id
        row.source_id = source_id
        person.affiliations.append(row)


def evaluate_membership(person: Person) -> MembershipResult:
    """Retain historical evidence when a group contains only a partial view.

    Successful source refreshes retract their own claims before evaluation.
    Legacy booleans and incomplete source coverage never prove a negative.
    """
    work_sources = iter_work_membership(person)
    refreshed_work_keys = {
        (row.institution_source_person_id, row.institution_source_id or row.publication_id, row.position)
        for row in work_sources
        if row.institution_rors is not None
    }
    evidence = [
        row.model_copy(deep=True)
        for row in person.membership_evidence
        if normalize_ror(row.ror) == ITMO_ROR_ID
        and not (
            row.source == "openalex_work"
            and (row.source_person_id, row.source_id, row.position) in refreshed_work_keys
        )
    ]
    for row in work_sources:
        if any(normalize_ror(ror) == ITMO_ROR_ID for ror in row.institution_rors or []):
            claim = MembershipEvidence(
                source="openalex_work",
                source_person_id=row.institution_source_person_id,
                ror=ITMO_ROR_ID,
                publication_id=row.publication_id,
                source_id=row.institution_source_id or row.publication_id,
                position=row.position,
            )
            if claim not in evidence:
                evidence.append(claim)
    for row in person.affiliations:
        if row.source == "orcid" and normalize_ror(row.ror) == ITMO_ROR_ID:
            claim = MembershipEvidence(
                source="orcid",
                source_person_id=row.source_person_id,
                ror=ITMO_ROR_ID,
                source_id=row.source_id,
            )
            if claim not in evidence:
                evidence.append(claim)
    if evidence:
        return MembershipResult("supported", True, evidence)
    if membership_sources_complete(person):
        return MembershipResult("unsupported", False, [])
    return MembershipResult("unknown", person.is_itmo, [])


def has_only_external_works(person: Person) -> bool:
    """Decide whether to skip enrichment without assuming an unchecked ORCID is negative."""
    if person.is_itmo or person.membership_evidence or person.membership_status == "supported":
        return False
    if person.membership_policy != POLICY_VERSION or not person.membership_owner_sources:
        return False
    if any(row.source == "orcid" and normalize_ror(row.ror) == ITMO_ROR_ID for row in person.affiliations):
        return False

    expected = set()
    for source in person.membership_owner_sources:
        if source.policy != POLICY_VERSION or not source.work_ids:
            return False
        expected.update((source.source_person_id, work) for work in source.work_ids)
    # A merged record can have missing history for one of its original authors.
    if not membership_source_owners(person) <= {owner for owner, _ in expected}:
        return False
    observed = set()
    for row in iter_work_membership(person):
        if not row.institution_rors or any(normalize_ror(ror) in (None, ITMO_ROR_ID) for ror in row.institution_rors):
            return False
        observed.add((row.institution_source_person_id, row.institution_source_id))
    return observed == expected


def apply_membership(person: Person) -> None:
    result = evaluate_membership(person)
    person.membership_status = result.status
    person.membership_policy = result.policy
    person.membership_evidence = result.evidence
    person.is_itmo = result.is_itmo
