"""Confirmed work identities for person-resolution evidence, without graph writes."""

import json
import logging
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from typing import Any

from pauk.aliases import flatten_merges
from pauk.models import PublicationSourceRecord, PublicationVersion
from pauk.models.identity import normalize_external_value

logger = logging.getLogger(__name__)


def normalize_publication_doi(doi: object) -> str | None:
    """Use the same resolver-prefix and suffix handling in both dedup passes."""
    if not isinstance(doi, str):
        return None
    value = " ".join(doi.split()).casefold()
    for prefix in ("https://doi.org/", "http://doi.org/", "https://dx.doi.org/", "http://dx.doi.org/", "doi:"):
        value = value.removeprefix(prefix).strip()
    return value.rstrip("/") or None


def _ledger(value: Any, work_id: str) -> list:
    """Read either prepared records or Neo4j's JSON property."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            logger.warning("Ignoring invalid publication ledger JSON for %s", work_id)
            return []
    if value is not None and not isinstance(value, list):
        logger.warning("Ignoring invalid publication ledger for %s", work_id)
    return value if isinstance(value, list) else []


def _field(record: Any, key: str) -> Any:
    return record.get(key) if isinstance(record, Mapping) else getattr(record, key, None)


def _source_key(record: Any) -> str | None:
    source, source_id = _field(record, "source"), _field(record, "source_id")
    if not isinstance(source, str) or not isinstance(source_id, str):
        return None
    source = source.strip().casefold()
    source_id = normalize_external_value(source, source_id)
    if not source or not source_id:
        return None
    key = _field(record, "key")
    if key is None or key == "":
        key = f"{source}:{source_id}"
    if not isinstance(key, str):
        return None
    namespace, separator, identifier = key.partition(":")
    if not separator or namespace.strip().casefold() != source or not identifier.strip():
        return None
    if source == "openalex":
        if normalize_external_value(source, identifier) != source_id:
            return None
        return f"{source}:{source_id}"
    return f"{source}:{identifier.strip()}"


def _source_detail(record: Any) -> dict[str, Any]:
    authors = _field(record, "authors")
    person_ids = {
        person_id for author in authors
        if isinstance(person_id := _field(author, "person_id"), str) and person_id.strip()
    } if isinstance(authors, list) else set()
    doi, title, year = (_field(record, field) for field in ("doi", "title", "year"))
    return {
        "doi": doi if isinstance(doi, str) else None,
        "title": title if isinstance(title, str) else None,
        "year": year if type(year) is int and year > 0 else None,
        "merged_ids": [], "source_person_ids": sorted(person_ids),
    }


def publication_details_with_versions(
    details: Mapping[str, Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Project per-author evidence from the authoritative ledger of each schema.

    V2 source keys are provider-scoped and belong to their containing work.
    Legacy version IDs are accepted only inside the confirmed fold scope.
    A live legacy source takes precedence over copies in other ledgers.
    """
    result = {
        work_id: {field: row.get(field) for field in ("doi", "title", "year", "merged_ids")}
        for work_id, row in details.items()
    }
    reserved_ids = set(details)
    for row in details.values():
        aliases = row.get("merged_ids")
        if isinstance(aliases, (list, tuple)):
            reserved_ids.update(alias for alias in aliases if isinstance(alias, str))
    external_ids: dict[str, str] = {}
    candidates_by_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for work_id, row in details.items():
        aliases = row.get("merged_ids")
        scope = {work_id}
        if isinstance(aliases, (list, tuple)):
            scope.update(alias for alias in aliases if isinstance(alias, str) and alias.strip())
        schema = row.get("schema_version")
        source_neutral = type(schema) is int and schema >= 2
        ledger = _ledger(row.get("source_records" if source_neutral else "versions"), work_id)
        if source_neutral or aliases or ledger:
            result[work_id]["source_person_ids"] = []
        record_ids = set()
        for record in ledger:
            if not isinstance(record, (Mapping, PublicationVersion, PublicationSourceRecord)):
                continue
            if source_neutral:
                source_key = _source_key(record)
                if source_key is None:
                    logger.warning("Ignoring invalid source record key for publication %s", work_id)
                    continue
                if source_key not in external_ids:
                    source_id = source_key
                    # A leading colon cannot be the namespace of an external key.
                    while source_id in reserved_ids:
                        source_id = f":{source_id}"
                    external_ids[source_key] = source_id
                    reserved_ids.add(source_id)
                source_id = external_ids[source_key]
                record_ids.add(source_id)
            else:
                source_id = _field(record, "openalex_id")
                if not isinstance(source_id, str) or source_id not in scope:
                    continue
                if source_id in details and source_id != work_id:
                    continue
            candidates_by_id[source_id].append(_source_detail(record))
        if source_neutral:
            result[work_id].update(year=None, source_record_ids=sorted(record_ids), source_record_container=True)
    for source_id, candidates in candidates_by_id.items():
        candidate = candidates[0]
        if len(candidates) > 1:
            identities = {(row["year"], tuple(row["source_person_ids"])) for row in candidates}
            confirmed_dois = {
                doi for row in candidates
                if (doi := normalize_publication_doi(row["doi"])) and re.fullmatch(r"10\.\d{4,9}/\S+", doi)
            }
            if len(identities) > 1 or len(confirmed_dois) > 1:
                source = result.setdefault(source_id, {"doi": None, "title": None, "merged_ids": []})
                source.update(year=None, source_person_ids=[], source_record_conflict=True)
                continue
            candidate = min(candidates, key=lambda row: (
                normalize_publication_doi(row["doi"]) not in confirmed_dois,
                json.dumps(row, sort_keys=True),
            ))
        if source_id in details:
            result[source_id].update(year=candidate["year"], source_person_ids=candidate["source_person_ids"])
        else:
            result[source_id] = candidate
    return result


def publication_identity_map(
    work_ids: Iterable[str], details: Mapping[str, Mapping[str, Any]] | None = None,
    *, confirmed_versions: Iterable[Iterable[str]] = (),
) -> dict[str, str]:
    """Group observed work IDs for evidence, preserving independent publication nodes."""
    details = details or {}
    aliases = [
        (alias, work_id)
        for work_id, row in details.items()
        if isinstance(row.get("merged_ids"), (list, tuple))
        for alias in row["merged_ids"]
        if isinstance(alias, str) and alias.strip()
    ]
    confirmed_aliases = flatten_merges(aliases, label="Publication")
    ids = set(work_ids) | set(details)
    ids.update(alias for alias, _ in confirmed_aliases)
    source_ids = {source_id for row in details.values() for source_id in row.get("source_record_ids", ())}
    parents = {work_id: work_id for work_id in ids}

    def find(work_id: str) -> str:
        while parents[work_id] != work_id:
            parents[work_id] = parents[parents[work_id]]
            work_id = parents[work_id]
        return work_id

    def join(first: str, second: str) -> None:
        roots = find(first), find(second)
        first, second = sorted(roots, key=lambda key: (key not in ids, key in source_ids, key))
        parents[second] = first

    for alias, survivor in confirmed_aliases:
        join(alias, survivor)
    doi_owner: dict[str, str] = {}
    for work_id, row in details.items():
        for source_id in row.get("source_record_ids", ()):
            join(work_id, source_id)
        doi = normalize_publication_doi(row.get("doi"))
        if doi and re.fullmatch(r"10\.\d{4,9}/\S+", doi):
            join(work_id, doi_owner.setdefault(doi, work_id))
    for first, second in confirmed_versions:
        parents.setdefault(first, first)
        parents.setdefault(second, second)
        join(first, second)
    return {work_id: find(work_id) for work_id in ids}
