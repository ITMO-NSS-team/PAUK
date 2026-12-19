"""Validated OpenAlex author identities shared by enrichment and deduplication."""

import re

from pauk.models import Person
from pauk.models.processing import ProcessingStatus
from pauk.pipeline.membership import has_only_external_works

_AUTHOR_ID = re.compile(r"(?:https?://openalex\.org/)?(A\d+)/?", re.IGNORECASE)


def openalex_author_id(value: object) -> str | None:
    """Accept a bare author ID or an OpenAlex URL, never an arbitrary URL suffix."""
    match = _AUTHOR_ID.fullmatch(value.strip()) if isinstance(value, str) else None
    return match.group(1).upper() if match else None


def person_openalex_ids(person: Person) -> set[str]:
    """All explicit source identities, without treating merged internal IDs as sources."""
    values = [person.openalex_id, person.id]
    for identifier in person.identifiers:
        key = identifier.normalized_key
        scheme = identifier.scheme
        if scheme == "openalex":
            values.extend((identifier.value, identifier.url))
        if isinstance(key, str) and key.startswith("openalex:") and scheme in (None, "openalex"):
            values.append(key.removeprefix("openalex:"))
    ids = {identifier for value in values if (identifier := openalex_author_id(value))}
    if not ids and not person.openalex_id and not any(item.scheme == "openalex" for item in person.identifiers):
        legacy = person_openalex_id(person)
        return {legacy} if legacy else set()
    return ids


def person_openalex_id(person: Person) -> str | None:
    """Use a verified primary or unique ledger ID; ambiguous requests fail closed."""
    return person.openalex_author_id()


def missing_openalex_profile(person: Person, raw_orcids: dict[str, str | None]) -> bool:
    """An explicit empty ORCID is a checked profile. A missing response is not."""
    state = person.processing.get("openalex_author")
    if state and state.status == ProcessingStatus.FAILED:
        return True
    identities = person_openalex_ids(person)
    return not identities or not identities.issubset(raw_orcids)


def missing_external_profile(person: Person, raw_orcids: dict[str, str | None]) -> bool:
    return has_only_external_works(person) and missing_openalex_profile(person, raw_orcids)


def trusted_person_orcid(person: Person, raw_orcids: dict[str, str | None]) -> str | None:
    """Raw observations override backfills; conflicting source identities fail closed."""
    observed = {
        raw_orcids[identifier] for identifier in {person.id, *person_openalex_ids(person)} if identifier in raw_orcids
    }
    if not observed:
        return person.orcid
    if len(observed - {None}) > 1:
        raise ValueError(f"Conflicting authoritative OpenAlex author identities for {person.id}")
    return next(iter(observed)) if len(observed) == 1 else None
