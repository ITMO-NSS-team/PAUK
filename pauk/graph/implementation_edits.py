"""Atomic manual IMPLEMENTS edits and their publication code fields."""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from neo4j import Driver, ManagedTransaction, Transaction
from neo4j.exceptions import DriverError, Neo4jError

from pauk.graph.implementation_code import implementation_code_properties, repository_code_urls
from pauk.graph.mutations import MutationError, NotFound, VersionConflict
from pauk.urls import normalize_repo_url_query


@dataclass(frozen=True)
class ImplementationSnapshot:
    """The publication properties and edge on one side of an edit."""

    publication: dict[str, Any]
    edge: dict[str, Any] | None


@dataclass(frozen=True)
class ImplementationChange:
    """Before/after images of a manual implementation transaction."""

    before: ImplementationSnapshot
    after: ImplementationSnapshot

    @property
    def changed(self) -> bool:
        """Return whether the transaction changed either graph entity."""
        return self.before != self.after


class ImplementationWriteUncertain(MutationError):
    """The implementation edit may have committed despite a lost reply."""


_LOCK_PUBLICATION = """
    MATCH (p:Publication {id: $publication_id})
    SET p.__pauk_edit_lock = true
    REMOVE p.__pauk_edit_lock
"""
_READ_IMPLEMENTATION = """
    MATCH (p:Publication {id: $publication_id}), (r:Repository {id: $repository_id})
    OPTIONAL MATCH (r)-[edge:IMPLEMENTS]->(p)
    OPTIONAL MATCH (other:Repository)-[:IMPLEMENTS]->(p)
    WHERE other <> r
    RETURN properties(p) AS publication, properties(edge) AS edge,
           properties(r) AS repository, collect(DISTINCT properties(other)) AS others
"""
_FIND_ALIAS_OWNERS = """
    MATCH (other:Repository)
    WHERE other.id <> $repository_id AND
          any(url IN [other.url] + coalesce(other.cited_urls, []) WHERE
              any(fragment IN $fragments WHERE toLower(url) CONTAINS fragment))
    RETURN properties(other) AS repository
"""
_CREATE_EDGE = """
    MATCH (r:Repository {id: $repository_id}), (p:Publication {id: $publication_id})
    MERGE (r)-[edge:IMPLEMENTS]->(p)
    ON CREATE SET edge = $properties, edge.created_at = coalesce($properties.created_at, datetime()),
                  edge.updated_at = coalesce($properties.updated_at, datetime())
    RETURN properties(edge) AS edge
"""
_DELETE_EDGE = """
    MATCH (:Repository {id: $repository_id})-[edge:IMPLEMENTS]->(:Publication {id: $publication_id})
    DELETE edge
"""
_REPLACE_EDGE = """
    MATCH (:Repository {id: $repository_id})-[edge:IMPLEMENTS]->(:Publication {id: $publication_id})
    SET edge = $properties, edge.updated_at = coalesce($properties.updated_at, datetime())
    RETURN properties(edge) AS edge
"""
_WRITE_PUBLICATION = """
    MATCH (p:Publication {id: $publication_id})
    WITH p, datetime.realtime() AS stamp
    SET p += $properties,
        p.updated_at = CASE WHEN p.updated_at >= stamp
            THEN p.updated_at + duration({nanoseconds: 1}) ELSE stamp END
    RETURN properties(p) AS publication
"""

_FIELD_NAMES = ("code_url", "has_code")


def _implementation_fields(publication: dict[str, Any]) -> dict[str, Any]:
    return {name: publication.get(name) for name in _FIELD_NAMES}


def _read_pair(
    tx: Transaction | ManagedTransaction, ids: dict[str, str], *, lock: bool = False,
) -> tuple[ImplementationSnapshot, dict[str, Any], list[dict[str, Any]]]:
    if lock:
        tx.run(_LOCK_PUBLICATION, publication_id=ids["publication_id"]).consume()
    row = tx.run(_READ_IMPLEMENTATION, **ids).single()
    if row is None:
        raise NotFound("Publication or Repository no longer exists")
    return ImplementationSnapshot(row["publication"], row["edge"]), row["repository"], row["others"]


def _conflicting_aliases(
    tx: Transaction, repository_id: str, aliases: list[str],
) -> set[str]:
    normalized_aliases = {key for alias in aliases if (key := normalize_repo_url_query(alias))}
    fragments = sorted({urlsplit(key).path for key in normalized_aliases})
    if not fragments:
        return set()
    return {
        url
        for row in tx.run(_FIND_ALIAS_OWNERS, repository_id=repository_id, fragments=fragments)
        for url in repository_code_urls(row["repository"])
        if normalize_repo_url_query(url) in normalized_aliases
    }


def updated_implementation_fields(
    publication: dict[str, Any],
    repository: dict[str, Any],
    others: Iterable[dict[str, Any]],
    *,
    linked: bool,
    ambiguous_urls: Iterable[str] = (),
) -> dict[str, bool | str | None]:
    """Compute code fields for a decision while retaining independent evidence."""
    current = repository.get("url")
    removed = set() if linked else set(repository_code_urls(repository, ambiguous_urls=ambiguous_urls))
    removed_keys = {normalize_repo_url_query(url) for url in removed} - {None}
    remaining = tuple(others)
    supported = [
        url
        for other in remaining
        for index, url in enumerate(repository_code_urls(other))
        if index == 0 or normalize_repo_url_query(url) in removed_keys
    ]
    fields = implementation_code_properties(
        publication.get("code_url"),
        added_urls=(current,) if linked and isinstance(current, str) else (),
        removed_urls=removed,
        supported_urls=supported,
    )
    # A manually linked repository can confirm authorship before its URL is known.
    if linked or remaining:
        fields["has_code"] = True
    return fields


def implementation_edge_properties(
    existing: dict[str, Any] | None, fields: dict[str, Any] | None,
) -> dict[str, Any]:
    """Apply explicit edge edits without letting CLI input override database timestamps."""
    updates = {key: value for key, value in (fields or {}).items() if key not in ("created_at", "updated_at")}
    result = {key: value for key, value in {**(existing or {}), **updates}.items() if value is not None}
    if result != existing:
        result.pop("updated_at", None)
    return result


def _write_pair(
    tx: Transaction,
    ids: dict[str, str],
    before: ImplementationSnapshot,
    edge: dict[str, Any] | None,
    fields: dict[str, Any],
) -> ImplementationSnapshot:
    if before.edge is None and edge is not None:
        record = tx.run(_CREATE_EDGE, **ids, properties=edge).single(strict=True)
        edge = record["edge"]
    elif before.edge is not None and edge is None:
        tx.run(_DELETE_EDGE, **ids).consume()
    elif edge != before.edge:
        record = tx.run(_REPLACE_EDGE, **ids, properties=edge).single(strict=True)
        edge = record["edge"]
    publication = before.publication
    if fields != _implementation_fields(publication):
        record = tx.run(_WRITE_PUBLICATION, publication_id=ids["publication_id"], properties=fields).single(strict=True)
        publication = record["publication"]
    return ImplementationSnapshot(publication, edge)


def _probe_commit(
    driver: Driver, ids: dict[str, str], change: ImplementationChange, error: DriverError,
) -> ImplementationChange:
    try:
        with driver.session() as session:
            current, _, _ = session.execute_read(_read_pair, ids)
    except (DriverError, Neo4jError, MutationError):
        raise ImplementationWriteUncertain("Neo4j could not verify the implementation edit") from error
    if current == change.after:
        return change
    if current == change.before:
        raise error
    raise ImplementationWriteUncertain("The implementation changed before Neo4j could verify the edit") from error


def write_implementation(
    driver: Driver,
    repository_id: str,
    publication_id: str,
    *,
    linked: bool,
    mutate_edge: bool = True,
    edge_props: dict[str, Any] | None = None,
) -> ImplementationChange:
    """Write the edge and its publication fields under one Neo4j write lock."""
    ids = {"repository_id": repository_id, "publication_id": publication_id}
    change = None
    try:
        with driver.session() as session, session.begin_transaction() as tx:
            before, repository, others = _read_pair(tx, ids, lock=True)
            if not mutate_edge and linked != (before.edge is not None):
                return ImplementationChange(before, before)
            aliases = repository_code_urls(repository)[1:]
            blocked = _conflicting_aliases(tx, repository_id, aliases) if not linked else set()
            fields = updated_implementation_fields(
                before.publication, repository, others, linked=linked, ambiguous_urls=blocked,
            )
            edge = implementation_edge_properties(before.edge, edge_props) if linked else None
            after = _write_pair(tx, ids, before, edge, fields)
            change = ImplementationChange(before, after)
            tx.commit()
    except DriverError as error:
        if change is None:
            raise
        return _probe_commit(driver, ids, change, error)
    return change


def restore_implementation(
    driver: Driver, repository_id: str, publication_id: str, change: ImplementationChange,
) -> ImplementationChange:
    """Compensate a failed decision write unless the graph has moved on."""
    if not change.changed:
        return change
    ids = {"repository_id": repository_id, "publication_id": publication_id}
    restored = None
    try:
        with driver.session() as session, session.begin_transaction() as tx:
            before, _, _ = _read_pair(tx, ids, lock=True)
            if before != change.after:
                raise VersionConflict("Publication or implementation changed after the decision")
            fields = _implementation_fields(change.before.publication)
            after = _write_pair(tx, ids, before, change.before.edge, fields)
            restored = ImplementationChange(before, after)
            tx.commit()
    except DriverError as error:
        if restored is None:
            raise
        return _probe_commit(driver, ids, restored, error)
    return restored
