"""Validated OpenAlex author identities shared by enrichment and deduplication."""

import re
from collections.abc import Iterable

from pauk.models import Person

_AUTHOR_ID = re.compile(r"(?:https?://openalex\.org/)?(A\d+)/?", re.IGNORECASE)


def openalex_author_id(value: object) -> str | None:
    """Accept a bare author ID or an OpenAlex URL, never an arbitrary URL suffix."""
    match = _AUTHOR_ID.fullmatch(value.strip()) if isinstance(value, str) else None
    return match.group(1).upper() if match else None


def person_openalex_ids(person: Person) -> set[str]:
    """All explicit source identities, without treating merged internal IDs as sources."""
    values = [person.openalex_id, person.id]
    for identifier in person.identifiers:
        key = identifier.get("normalized_key")
        scheme = identifier.get("scheme")
        if scheme == "openalex":
            values.extend((identifier.get("value"), identifier.get("url")))
        if isinstance(key, str) and key.startswith("openalex:") and scheme in (None, "openalex"):
            values.append(key.removeprefix("openalex:"))
    return {identifier for value in values if (identifier := openalex_author_id(value))}


def person_openalex_id(person: Person) -> str | None:
    """Resolve a request only when the stored source identities agree uniquely."""
    identifiers = person_openalex_ids(person)
    return next(iter(identifiers)) if len(identifiers) == 1 else None


def raw_author_orcids(envelopes: Iterable[dict]) -> dict[str, str | None]:
    """Index time-ordered responses by returned and requested IDs, following redirects."""
    values: dict[str, str | None] = {}
    aliases: dict[str, str] = {}
    for envelope in envelopes:
        payload = envelope.get("payload") or {}
        returned = openalex_author_id(payload.get("id"))
        requested = openalex_author_id((envelope.get("request") or {}).get("author_id"))
        for identifier in (returned, requested):
            if identifier:
                values[identifier] = payload.get("orcid") or None
        if requested:
            if returned and returned != requested:
                aliases[requested] = returned
            else:
                aliases.pop(requested, None)
    resolved: dict[str, str | None] = {}
    for identifier in values:
        target = identifier
        seen: set[str] = set()
        while target in aliases and target not in seen:
            seen.add(target)
            target = aliases[target]
        resolved[identifier] = None if target in seen else values[target]
    return resolved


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
