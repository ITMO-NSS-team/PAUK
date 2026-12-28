"""Persist manual graph decisions and reapply them after publishing or dedup.

Decisions live in graph_overrides because publishing can overwrite graph
properties or recreate deleted entities. auto_value records the original value
for conflict detection. Tombstones are also filtered before loading to avoid
recreating and deleting the same entities on every publish.
Reapplying an unchanged decision must not produce another audit entry.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any, cast
from uuid import uuid4

from neo4j.exceptions import DriverError, Neo4jError
from neo4j.time import DateTime
from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError, PyMongoError

from pauk.jobs.locks import held
from pauk.jobs.models import GRAPH
from pauk.models.person import distinct_github_logins
from pauk.storage import version_repair

from .extract import person_github_accounts
from .implementation_code import implementation_code_properties, removed_code_urls, repository_code_urls
from .implementation_edits import updated_implementation_fields
from .mutations import (
    MutationError,
    NotFound,
    UnknownEntity,
    create_relationship,
    delete_node,
    delete_relationship,
    edit_implementation,
    field_values_equal,
    find_repositories_by_url,
    normalize_fields,
    read_node,
    read_relationship,
    rollback_implementation,
    update_node,
    validate_fields,
    validate_label,
    validate_relationship,
)

logger = logging.getLogger(__name__)

COLLECTION = "graph_overrides"
MAX_DECISION_WRITE_ATTEMPTS = 5

SET = "set"
DELETE = "delete"
# Preserve manually added nodes and relationships during graph pruning.
CREATE = "create"
LINK = "link"
OPERATIONS = (SET, DELETE, CREATE)
VERSION_RELATIONSHIP = ("Publication", "IS_VERSION", "Publication")
IMPLEMENTATION_RELATIONSHIP = ("Repository", "IMPLEMENTS", "Publication")
MENTION_RELATIONSHIP = ("Publication", "MENTIONS_LINK", "Repository")


class DecisionWriteUncertain(PyMongoError):
    """Mongo may have committed a decision but its result cannot be verified."""


class DecisionWriteConflict(PyMongoError):
    """A decision changed state or exhausted its bounded write attempts."""


class DecisionRollbackFailed(MutationError):
    """The graph could not be restored after a confirmed decision-write failure."""


def persist_decision(undo: Callable, write: Callable) -> None:
    """Compensate a graph change only when the decision write definitely failed."""
    try:
        write()
    except DecisionWriteUncertain:
        raise
    except PyMongoError:
        try:
            undo()
        except (MutationError, Neo4jError, DriverError) as error:
            raise DecisionRollbackFailed(f"graph rollback failed: {error}") from error
        raise


def _write_decision(db: Database, document_id: str,
                    build: Callable[[dict], dict | None]) -> dict | None:
    """Apply one complete decision, retrying if another editor changed it.

    A lost reply does not prove the write failed. Its unique token lets us
    confirm a commit before a caller compensates the graph mutation.
    """
    collection = db[COLLECTION]
    for _ in range(MAX_DECISION_WRITE_ATTEMPTS):
        before = collection.find_one({"_id": document_id})
        update = build(before or {})
        if update is None:
            return None
        token = uuid4().hex
        update.setdefault("$set", {}).update(write_id=token, updated_at=_now())
        query = {"_id": document_id, "write_id": (before or {}).get(
            "write_id", {"$exists": False})}
        try:
            saved = collection.find_one_and_update(
                query, update, upsert=before is None, return_document=ReturnDocument.AFTER)
        except DuplicateKeyError:
            if before is None:
                continue
            raise
        except PyMongoError as error:
            try:
                current = collection.find_one({"_id": document_id})
            except PyMongoError:
                raise DecisionWriteUncertain(document_id) from error
            if current and current.get("write_id") == token:
                return current
            if ((current or {}).get("write_id") != (before or {}).get("write_id")
                    or (before is None and current is not None)):
                raise DecisionWriteUncertain(document_id) from error
            raise
        if saved is not None:
            return saved
    raise DecisionWriteConflict(f"decision {document_id} kept changing; retry the edit")


def _now() -> datetime:
    """Match BSON millisecond precision so stored and returned versions compare equal."""
    moment = datetime.now(UTC)
    return moment.replace(microsecond=moment.microsecond // 1000 * 1000)


def _made_by_hand(row: dict | None) -> bool:
    """Whether a node decision is about a record a person added.

    The operation alone does not say: a deletion overwrites it. The `op`
    check covers decisions written before the marker existed.
    """
    return bool(row) and bool(row.get("created") or row.get("op") == CREATE)


def override_id(label: str, target_id: str) -> str:
    """Deterministic key, so editing the same node twice updates one document."""
    return f"node:{label}:{target_id}"


def version_relationship_overrides(db, aliases, scope=None, *, ignore_delete_id: str | None = None):
    """Read active version claims and deletions using canonical publication IDs."""
    query = {"active": True, "kind": "rel", "rel_type": "IS_VERSION",
             "src_label": "Publication", "tgt_label": "Publication"}
    if scope is not None:
        left, right = scope
        query["_id"] = {"$in": [
            relationship_override_id("Publication", "IS_VERSION", "Publication", src, tgt)
            for a in left for b in right for src, tgt in ((a, b), (b, a))
        ]}
    claims = {}
    deleted = set()
    for row in db.graph_overrides.find(query).sort([("updated_at", 1), ("_id", 1)]):
        direction = tuple(aliases.get(row[key], row[key]) for key in ("src_id", "target_id"))
        pair = frozenset(direction)
        if len(pair) == 2:
            if row["op"] == DELETE:
                if row["_id"] != ignore_delete_id:
                    deleted.add(pair)
            elif row["op"] == LINK:
                claims[pair] = direction
    return claims, deleted


def relationship_override_id(src_label: str, rel_type: str, tgt_label: str,
                             src_id: str, tgt_id: str) -> str:
    """Identify an edge by its triple, source id and target match value.

    The target value follows the loader: URL for Repository, login for GitHubProfile.
    """
    return f"rel:{src_label}:{rel_type}:{tgt_label}:{src_id}:{tgt_id}"


def override_generation(db: Database, label: str, target_id: str) -> int:
    """Read before editing the graph to detect a later undo or deletion."""
    row = db[COLLECTION].find_one({"_id": override_id(label, target_id)}, {"generation": True})
    return (row or {}).get("generation", 0)


def _graph_version(value: object) -> str:
    """Keep Neo4j's nanoseconds and normalize offsets for string comparison."""
    if isinstance(value, DateTime):
        version = value
    elif isinstance(value, datetime):
        version = DateTime.from_native(value)
    else:
        version = DateTime.from_iso_format(str(value))
    if version.tzinfo is None:
        version = version.replace(tzinfo=UTC)
    return version.as_timezone(UTC).iso_format()


def _field_updates(existing: dict, fields: dict, auto_value: dict, version: str | None) -> dict:
    """Keep the newest field values and the oldest known original values."""
    values = dict(existing.get("fields") or {})
    originals = dict(existing.get("auto_value") or {})
    versions = dict(existing.get("field_versions") or {})
    first_versions = dict(existing.get("auto_value_versions") or {})
    for name, value in fields.items():
        if version is None or name not in versions or version > versions[name]:
            values[name] = value
            if version is None:
                versions.pop(name, None)
            else:
                versions[name] = version
    for name, value in auto_value.items():
        if (name not in originals or (version is not None and name in first_versions
                                     and version < first_versions[name])):
            originals[name] = value
            if version is None:
                first_versions.pop(name, None)
            else:
                first_versions[name] = version
    return {"fields": values, "auto_value": originals,
            "field_versions": versions, "auto_value_versions": first_versions}


def _merge_append_fields(existing: dict, append_fields: dict[str, list[Any]]) -> dict[str, list[Any]]:
    """Merge additive list items onto existing append_fields, preserving order without duplicates."""
    merged: dict[str, list[Any]] = {
        name: list(items)
        for name, items in (existing.get("append_fields") or {}).items()
        if isinstance(items, list) and items
    }
    for name, additions in append_fields.items():
        if not additions:
            continue
        target = merged.setdefault(name, [])
        for item in additions:
            if item not in target:
                target.append(item)
    return merged


def _set_suggestion_sources(
    update: dict, existing: dict, suggestion_id: str | None, *, same_effect: bool,
) -> None:
    """Keep contributing IDs only while their original graph effect remains active."""
    previous = existing.get("applied_suggestion_ids") or []
    if suggestion_id:
        sources = list(previous) if same_effect else []
        if suggestion_id not in sources:
            sources.append(suggestion_id)
        update["$set"]["applied_suggestion_ids"] = sources
    elif previous and not same_effect:
        update.setdefault("$unset", {})["applied_suggestion_ids"] = ""


def record_override(db: Database, label: str, target_id: str, op: str,
                    fields: dict | None = None, actor: str = "unknown",
                    note: str = "", auto_value: dict | None = None,
                    snapshot: dict | None = None, graph_updated_at: object | None = None,
                    expected_generation: int | None = None,
                    append_fields: dict[str, list[Any]] | None = None,
                    applied_suggestion_id: str | None = None) -> dict:
    """Write down a manual decision about one node.

    Fields are merged into whatever the document already holds rather than
    replacing it: two people editing different fields of the same person
    on different days must both survive, and a replace would silently drop
    the earlier edit.

    Args:
        db: Mongo database.
        label: Node label, checked against the whitelist.
        target_id: Node id the decision is about.
        op: "set", "delete" or "create".
        fields: Field values for "set" and "create"; ignored for "delete".
        actor: Who decided, for the audit trail.
        note: Free-text reason, shown in the panel.
        auto_value: Value before the earliest graph edit. An older delayed
            edit corrects an intermediate value recorded by a newer edit;
            a legacy original without a version is preserved.
        snapshot: For a deletion, every field the node carried. The
            decision then holds what is needed to put the record back, and
            restoring stops depending on the audit feed, which records
            history, not state, and summarises a bulk operation without
            listing fields at all.
        graph_updated_at: Version returned by the graph field update. Each
            field follows this order even if Mongo receives edits out of order.
        expected_generation: State read before editing the graph. Undo,
            deletion or creation changes it and rejects the delayed edit.

    Returns:
        The stored document.
    """
    if op not in OPERATIONS:
        raise UnknownEntity(f"unknown override operation: {op!r} (known: {', '.join(OPERATIONS)})")
    validate_label(label)
    fields = dict(fields or {})
    normalized_append: dict[str, list[Any]] = {}
    for name, value in (append_fields or {}).items():
        if not isinstance(value, list):
            raise MutationError(f"append_fields[{name!r}] must be a list")
        if value:
            normalized_append[name] = list(dict.fromkeys(value)) if all(
                isinstance(item, (str, int, float, bool)) for item in value
            ) else [item for i, item in enumerate(value) if item not in value[:i]]
    if op in (SET, CREATE):
        fields = normalize_fields(label, fields)
        if normalized_append:
            validate_fields(label, normalized_append)
        if op == SET and not fields and not normalized_append:
            raise MutationError("a 'set' override with no fields changes nothing")

    document_id = override_id(label, target_id)
    version = _graph_version(graph_updated_at) if graph_updated_at is not None else None

    def build(existing: dict) -> dict:
        generation = existing.get("generation", 0)
        if expected_generation is not None and generation != expected_generation:
            raise DecisionWriteConflict(f"decision {document_id} was withdrawn or replaced")
        fresh = op in (SET, CREATE) and not existing.get("active")
        base = {} if fresh else existing
        latest = version is None or version >= base.get("graph_version", "")
        merged_append = _merge_append_fields(
            {} if op == CREATE else base,
            {} if op == DELETE else normalized_append,
        )
        if op == SET:
            # Explicit full-field edit on the node card supersedes earlier additive appends.
            for name in fields:
                if name not in normalized_append:
                    merged_append.pop(name, None)
        originals = dict(auto_value or {})
        earlier_appends = base.get("append_fields") or {}
        for name in normalized_append:
            if name in earlier_appends and isinstance(originals.get(name), list):
                originals[name] = [item for item in originals[name] if item not in earlier_appends[name]]
        update: dict = {
            "$set": {
                "kind": "node", "label": label, "target_id": target_id,
                "generation": generation + 1 if op != SET else generation,
                **_field_updates(base, fields, originals, version),
            },
            "$setOnInsert": {"created_at": _now()},
        }
        if merged_append:
            update["$set"]["append_fields"] = merged_append
        elif fresh or op == CREATE or base.get("append_fields"):
            update.setdefault("$unset", {})["append_fields"] = ""
        if fresh:
            update["$set"]["source_value"] = {}
        if latest:
            update["$set"].update(
                actor=actor, active=True,
                op=CREATE if op == SET and existing.get("op") == CREATE else op)
            if version is not None:
                update["$set"]["graph_version"] = version
            else:
                update.setdefault("$unset", {})["graph_version"] = ""
            if note:
                update["$set"]["note"] = note
            else:
                update["$setOnInsert"]["note"] = ""
        if op != SET:
            update["$set"].update(field_versions={}, auto_value_versions={})
        if op == CREATE or _made_by_hand(existing):
            update["$set"]["created"] = True
        if snapshot is not None:
            update["$set"]["snapshot"] = snapshot
        elif op == CREATE:
            update.setdefault("$unset", {})["snapshot"] = ""
        superseded_pdf = "pdf_urls" in earlier_appends and "pdf_urls" not in merged_append
        _set_suggestion_sources(
            update, existing, applied_suggestion_id,
            same_effect=bool(existing.get("active")) and op == SET and not superseded_pdf,
        )
        return update

    stored = _write_decision(db, document_id, build)
    changed_names = sorted({*fields, *(f"{name}+" for name in normalized_append)})
    logger.info("override recorded: %s %s (%s)", op, document_id, ", ".join(changed_names))
    return cast(dict, stored)


def mention_repository_id(client: Any, triple: tuple[str, str, str], url: str) -> str | None:
    """Identify the exact current target of a URL-matched graph edit."""
    if triple != MENTION_RELATIONSHIP or not url:
        return None
    matches = [row for row in client.fetch_repositories_by_url_path(url.lower()) if row.get("url") == url]
    if len(matches) > 1:
        raise MutationError("More than one repository has this URL")
    return matches[0]["id"] if matches else None


def mention_endpoint_id(client: Any, label: str, node_id: str) -> str:
    """Follow a fold unless the old ID is live with a distinct or unverified identity."""
    survivor = client.fetch_canonical_id(label, node_id, require_unique=True)
    if not survivor:
        return node_id
    current = client.fetch_node_properties(label, node_id)
    if current is None:
        return survivor
    if label == "Repository" and current.get("github_id") is not None:
        target = client.fetch_node_properties(label, survivor)
        if target and target.get("github_id") == current["github_id"]:
            return survivor
    return node_id


def _mention_endpoints(client: Any, decision: dict) -> tuple[str, str, str]:
    """Resolve a saved repository ID without following a reused address."""
    paper = mention_endpoint_id(client, "Publication", decision["src_id"])
    repo = mention_endpoint_id(client, "Repository", decision["mention_repository_id"])
    row = read_node(client, "Repository", repo)
    if not row.get("url"):
        raise NotFound(f"Repository {repo} has no URL")
    return paper, repo, row["url"]


def promoted_mention_repository(client: Any, url: str) -> dict | None:
    """Follow a candidate claim only when a single repository owns its citation."""
    matches = find_repositories_by_url(client, url)
    return matches[0] if len(matches) == 1 else None


def inherited_mention_is_claimed(client: Any, db: Database, decision: dict, paper: str, repo: str) -> bool:
    """An inherited deletion cannot remove a separate claim on the surviving pair."""
    if (decision["src_id"], decision["mention_repository_id"]) == (paper, repo):
        return False
    papers = [paper, *(key for key in read_node(client, "Publication", paper).get("merged_ids") or ()
                       if mention_endpoint_id(client, "Publication", key) == paper)]
    survivor = read_node(client, "Repository", repo)
    repos = {repo, survivor.get("url"), *(key for key in survivor.get("merged_ids") or ()
                                        if mention_endpoint_id(client, "Repository", key) == repo)}
    for *_, key in claimed_relationships(db, mention_sources=papers):
        if key in repos or (key in (survivor.get("cited_urls") or ())
                            and (promoted_mention_repository(client, key) or {}).get("id") == repo):
            return True
    candidates = db[COLLECTION].find({
        "src_label": "Publication", "rel_type": "MENTIONS_LINK", "tgt_label": "LinkCandidate",
        "src_id": {"$in": papers}, "active": True, "op": LINK,
    })
    return any((promoted_mention_repository(client, row["target_id"]) or {}).get("id") == repo for row in candidates)


def restore_mention_deletion(client: Any, db: Database, decision: dict) -> Callable[[], None] | None:
    """Restore the saved evidence on the current endpoints before withdrawing the decision."""
    if decision.get("edge_was_absent"):
        return None
    paper, repo, url = _mention_endpoints(client, decision)
    current_id = relationship_override_id(*MENTION_RELATIONSHIP, paper, repo)
    if current_id != decision["_id"] and db[COLLECTION].find_one({"_id": current_id, "active": True, "op": DELETE}):
        raise MutationError("Сначала отмените удаление связи у объединённого репозитория.")
    snapshot = decision.get("snapshot") or {}
    try:
        edge = read_relationship(client, *MENTION_RELATIONSHIP, paper, url)
    except NotFound:
        create_relationship(client, *MENTION_RELATIONSHIP, paper, url, snapshot)
        return lambda: delete_relationship(client, *MENTION_RELATIONSHIP, paper, url)
    previous = edge.get("manual_evidence")
    quotes = list(dict.fromkeys([*(previous or []), *(snapshot.get("manual_evidence") or [])]))
    if not quotes or quotes == previous:
        return None

    def replace_evidence(values: list[str] | None) -> None:
        if not client.set_relationship_properties_batch(
            "Publication", "Repository", "MENTIONS_LINK", [(paper, url, {"manual_evidence": values})], "url",
        ):
            raise NotFound("The repository mention no longer exists")

    replace_evidence(quotes)
    return lambda: replace_evidence(previous)


def record_relationship_override(db: Database, src_label: str, rel_type: str, tgt_label: str,
                                 src_id: str, tgt_id: str, op: str = DELETE,
                                 actor: str = "unknown", note: str = "",
                                 snapshot: dict | None = None,
                                 applied_suggestion_id: str | None = None, *,
                                 removed_urls: list[str] | None = None,
                                 mention_repository_id: str | None = None) -> dict:
    """Record a manual edge deletion or a claim protecting an added edge from prune.

    Args:
        snapshot: Properties saved before deletion so undo can restore the edge's data.
        removed_urls: Code URLs removed from a publication without a pre-existing edge.
        mention_repository_id: Stable identity of an approved repository mention.

    Raises:
        UnknownEntity: Unknown relationship triple or operation.
    """
    if op not in (DELETE, LINK):
        raise UnknownEntity(
            f"relationship overrides support {DELETE!r} and {LINK!r}, got {op!r}")
    triple = (src_label, rel_type, tgt_label)
    validate_relationship(*triple)
    if triple != MENTION_RELATIONSHIP:
        mention_repository_id = None
    document_id = relationship_override_id(*triple, src_id, mention_repository_id or tgt_id)
    legacy = None
    if mention_repository_id:
        legacy = db[COLLECTION].find_one({
            "_id": relationship_override_id(*triple, src_id, tgt_id), "active": True,
            "mention_repository_id": {"$exists": False},
        })
        if legacy and legacy["op"] == LINK:
            keys = legacy.get("mention_repository_keys") or [tgt_id]
            if tgt_id in keys and (op == LINK or snapshot is not None):
                # Bind only the URL key witnessed on a live edge. Other owners keep their claims.
                bound = list(dict.fromkeys(mention_repository_id if key == tgt_id else key for key in keys))
                db[COLLECTION].update_one(
                    {"_id": legacy["_id"], "write_id": legacy.get("write_id"), "active": True, "op": LINK},
                    {"$set": {"mention_repository_keys": bound}},
                )
            legacy = None
        if legacy and op == DELETE and snapshot is None:
            token = legacy.get("write_id") or legacy["_id"]
            if not db[COLLECTION].find_one({"superseded_mention_deletions": token}, {"_id": 1}):
                # No live edge identifies the owner of the previous deletion's snapshot.
                return legacy

    def build(existing: dict) -> dict:
        preserved_snapshot = (
            dict(snapshot)
            if snapshot is not None
            else (
                dict(existing.get("snapshot") or {})
                if op == DELETE and existing.get("active") and existing.get("op") == DELETE
                else {}
            )
        )
        fields = {
            "kind": "rel", "src_label": src_label, "rel_type": rel_type,
            "tgt_label": tgt_label, "src_id": src_id, "target_id": tgt_id,
            "op": op, "snapshot": preserved_snapshot if op == DELETE else {},
            "actor": actor, "note": note or existing.get("note", ""), "active": True,
        }
        update = {"$set": fields, "$setOnInsert": {"created_at": _now()}}
        if mention_repository_id:
            fields["mention_repository_id"] = mention_repository_id
            if legacy:
                # A later edit may change either the repository's URL or the URL-only deletion.
                update["$addToSet"] = {"superseded_mention_deletions": legacy.get("write_id") or legacy["_id"]}
        if triple in (IMPLEMENTATION_RELATIONSHIP, MENTION_RELATIONSHIP):
            repeated = existing.get("active") and existing.get("op") == DELETE
            if op == DELETE and existing.get("active") and existing.get("op") == LINK:
                fields["restore_link"] = {
                    "actor": existing.get("actor", "unknown"), "note": existing.get("note", ""),
                    "applied_suggestion_ids": existing.get("applied_suggestion_ids") or [],
                }
            elif op == LINK or not repeated:
                update.setdefault("$unset", {})["restore_link"] = ""
            if op == DELETE and snapshot is None and (not repeated or existing.get("edge_was_absent")):
                fields["edge_was_absent"] = True
                if triple == IMPLEMENTATION_RELATIONSHIP:
                    previous = existing.get("removed_code_urls", []) if repeated else []
                    fields["removed_code_urls"] = list(dict.fromkeys([*previous, *(removed_urls or [])]))
            elif op == LINK or snapshot is not None:
                update.setdefault("$unset", {})["removed_code_urls"] = ""
                if op == DELETE:
                    # A propertyless edge and a legacy CLI tombstone both have snapshot={}.
                    fields["edge_was_absent"] = False
                else:
                    update["$unset"]["edge_was_absent"] = ""
        if (src_label, rel_type, tgt_label) == VERSION_RELATIONSHIP:
            fields["manual_exists"] = bool(op == LINK or existing.get("manual_exists")
                                           or (existing.get("active") and existing.get("op") == LINK))
            if fields["manual_exists"]:
                fields["manual_direction"] = [src_id, tgt_id]
            fields[version_repair.FIELD] = version_repair.make_intent((src_id, tgt_id))
            update["$unset"] = {"version_undo_from": "", "version_undo_intent": "",
                                "version_repair_completed": ""}
        _set_suggestion_sources(
            update, existing, applied_suggestion_id,
            same_effect=bool(existing.get("active")) and existing.get("op") == op,
        )
        return update

    stored = _write_decision(db, document_id, build)
    logger.info("override recorded: %s (%s %s)-[:%s]->(%s %s)",
                "unlink" if op == DELETE else "link",
                src_label, src_id, rel_type, tgt_label, tgt_id)
    return cast(dict, stored)


def save_implementation_edit(
    client: Any, db: Database | None, repository_id: str, publication_id: str, *, linked: bool,
    actor: str, note: str = "", fields: dict | None = None, persist: Callable = persist_decision,
    once: bool = False, require_existing: bool = False,
) -> None:
    """Keep GRAPH through the graph edit, decision write and any compensation."""
    with held(db, GRAPH) if db is not None else nullcontext():
        if require_existing:
            read_relationship(client, *IMPLEMENTATION_RELATIONSHIP, repository_id, publication_id)
        change = edit_implementation(client, repository_id, publication_id, linked=linked, edge_props=fields)
        if db is None or once:
            return
        snapshot = change.before.edge
        if snapshot is not None:
            snapshot = {name: value for name, value in snapshot.items() if name not in ("created_at", "updated_at")}
        persist(
            undo=lambda: rollback_implementation(client, repository_id, publication_id, change),
            write=lambda: record_relationship_override(
                db, *IMPLEMENTATION_RELATIONSHIP, repository_id, publication_id, op=LINK if linked else DELETE,
                actor=actor, note=note, snapshot=snapshot,
                removed_urls=removed_code_urls(change.before.publication.get("code_url"),
                                               change.after.publication.get("code_url")),
            ),
        )


def _restore_code_urls(client: Any, paper: str, urls: list[str]) -> Callable[[], None] | None:
    """Undo a URL-only deletion without overwriting later edits or creating an edge."""
    if not urls:
        return None
    before = read_node(client, "Publication", paper)
    fields = implementation_code_properties(before.get("code_url"), added_urls=urls)
    if all(field_values_equal(name, before.get(name), value) for name, value in fields.items()):
        return None
    after = update_node(client, "Publication", paper, fields,
                        expected_updated_at=before.get("updated_at"), from_snapshot=True)

    def compensate() -> None:
        update_node(client, "Publication", paper, {name: before.get(name) for name in fields},
                    expected_updated_at=after["updated_at"], from_snapshot=True)

    return compensate


def restore_implementation_deletion(client: Any, db: Database, decision: dict) -> Callable[[], None] | None:
    """Restore a removed implementation on its surviving pair and return its compensation."""
    repositories = client.fetch_merged_id_map("Repository")
    publications = client.fetch_merged_id_map("Publication")
    repo = repositories.get(decision["src_id"], decision["src_id"])
    paper = publications.get(decision["target_id"], decision["target_id"])
    direct_claim = decision.get("restore_link") and (repo, paper) == (decision["src_id"], decision["target_id"])
    if not direct_claim and db[COLLECTION].find_one({
        "_id": {"$ne": decision["_id"]}, "active": True, "kind": "rel", "op": DELETE,
        "src_label": "Repository", "rel_type": "IMPLEMENTS", "tgt_label": "Publication",
        "src_id": {"$in": [repo, *(key for key, value in repositories.items() if value == repo)]},
        "target_id": {"$in": [paper, *(key for key, value in publications.items() if value == paper)]},
    }):
        return None
    if decision.get("edge_was_absent"):
        return _restore_code_urls(client, paper, decision.get("removed_code_urls") or [])
    snapshot = decision.get("snapshot")
    if snapshot:
        try:
            read_relationship(client, *IMPLEMENTATION_RELATIONSHIP, repo, paper)
        except NotFound:
            pass
        else:
            snapshot = None
    change = edit_implementation(client, repo, paper, linked=True, edge_props=snapshot)
    return lambda: rollback_implementation(client, repo, paper, change)


def deactivate_relationship_override(db: Database, src_label: str, rel_type: str, tgt_label: str,
                                     src_id: str, tgt_id: str,
                                     only_op: str | None = None, *, expected_write_id: str | None = None) -> bool:
    """Stop keeping a relationship unlinked; the next publish restores it.

    Args:
        only_op: Act only on a decision of this kind. Both kinds share one
            document id, so "restore the link somebody removed" would
            otherwise withdraw the claim on a link somebody added and
            report that a publish will rebuild it.
        expected_write_id: Refuse if the decision changed after it was read.
    """
    document_id = relationship_override_id(src_label, rel_type, tgt_label, src_id, tgt_id)

    def build(existing: dict) -> dict | None:
        version_edge = (src_label, rel_type, tgt_label) == VERSION_RELATIONSHIP
        if (version_edge and expected_write_id is not None
                and existing.get("version_undo_from") == expected_write_id
                and existing.get("version_undo_intent")):
            return None
        if expected_write_id is not None and (existing.get("write_id") or "") != expected_write_id:
            raise DecisionWriteConflict("the relationship decision changed")
        if not existing.get("active") or (only_op is not None and existing.get("op") != only_op):
            return None
        fields: dict = {"active": False}
        if existing["op"] == DELETE and existing.get("restore_link"):
            prior = existing["restore_link"]
            fields.update(op=LINK, active=True, snapshot={}, actor=prior["actor"], note=prior["note"],
                          applied_suggestion_ids=prior["applied_suggestion_ids"])
            return {"$set": fields, "$unset": {"restore_link": "", "edge_was_absent": "", "removed_code_urls": ""}}
        if version_edge and existing.get("op") == DELETE:
            intent = version_repair.make_intent((src_id, tgt_id))
            fields.update({version_repair.FIELD: intent,
                           "version_undo_from": existing.get("write_id") or "",
                           "version_undo_intent": intent["token"]})
            if existing.get("manual_exists"):
                fields.update(op=LINK, active=True)
        return {"$set": fields}

    return _write_decision(db, document_id, build) is not None


def claimed_relationships(
    db: Database, *, mention_sources: list[str] | None = None,
) -> set[tuple[str, str, str, str, str]]:
    """Relationships to preserve, optionally scoped to repository mentions of one publication family."""
    claims = set()
    deleted = set()
    query: dict = {"active": True, "kind": "rel"}
    if mention_sources is not None:
        query.update(src_label="Publication", rel_type="MENTIONS_LINK", tgt_label="Repository",
                     src_id={"$in": mention_sources})
    for row in db[COLLECTION].find(query):
        source = (row["src_label"], row["rel_type"], row["tgt_label"], row["src_id"])
        repo_id = row.get("mention_repository_id")
        if row["op"] == LINK:
            # Older decisions grouped several repository IDs under one URL.
            for target in row.get("mention_repository_keys") or [repo_id or row["target_id"]]:
                claims.add((*source, target))
        elif repo_id:
            deleted.update({(*source, repo_id), (*source, row["target_id"])})
    return claims - deleted


def active_decision_query(db: Database) -> dict:
    """Exclude superseded URL-only deletions, including legacy records without write IDs."""
    tokens = db[COLLECTION].distinct("superseded_mention_deletions")
    if not tokens:
        return {"active": True}
    return {"active": True, "$nor": [
        {"write_id": {"$in": tokens}},
        {"_id": {"$in": tokens}, "write_id": {"$exists": False}},
    ]}


def tombstoned_relationships(db: Database) -> set[tuple[str, str, str, str, str]]:
    """Edges excluded before loading, as (src_label, rel_type, tgt_label, src_id, tgt_id).

    Filtering before upserts avoids repeated creation/deletion audit entries.
    """
    return {
        (row["src_label"], row["rel_type"], row["tgt_label"], row["src_id"],
         row.get("mention_repository_id") or row["target_id"])
        for row in db[COLLECTION].find({**active_decision_query(db), "kind": "rel", "op": DELETE})
    }


def deactivate_override(db: Database, label: str, target_id: str,
                        only_op: str | None = None, *, expected_write_id: str | None = None) -> bool:
    """Stop applying an override without losing the record of it.

    Undoing an edit is switching this off and reapplying, not deleting the
    document: the panel still has to show that the edit existed and who
    made it.

    Withdrawing a deletion from a node that was also edited leaves the edit
    standing: one document holds both, and switching the whole thing off
    would drop a field correction, and the next publish would overwrite
    the value again.

    Args:
        db: Mongo database.
        label: Node label.
        target_id: Which node.
        only_op: Withdraw only if the decision is this operation. Creating
            a node by hand withdraws the tombstone that would delete it
            again, and nothing else. Left unset, the decision is withdrawn
            whatever it says.
        expected_write_id: Refuse if the decision changed after it was read.

    Returns:
        Whether anything was withdrawn.
    """
    document_id = override_id(label, target_id)

    def build(row: dict) -> dict | None:
        if expected_write_id is not None and (row.get("write_id") or "") != expected_write_id:
            raise DecisionWriteConflict("the node decision changed")
        if not row.get("active") or (only_op is not None and row.get("op") != only_op):
            return None
        update: dict = {"$set": {"generation": row.get("generation", 0) + 1,
                           "field_versions": {}, "auto_value_versions": {}},
                  "$unset": {"graph_version": ""}}
        if row.get("op") == DELETE and (row.get("fields") or row.get("append_fields") or _made_by_hand(row)):
            update["$set"]["op"] = CREATE if _made_by_hand(row) else SET
            update["$unset"]["snapshot"] = ""
        else:
            update["$set"]["active"] = False
        return update

    return _write_decision(db, document_id, build) is not None


def active_overrides(db: Database, *, document_id: str | None = None) -> list[dict]:
    query = active_decision_query(db)
    if document_id is not None:
        query["_id"] = document_id
    return list(db[COLLECTION].find(query))


def appended_field_values(db: Database, label: str, field: str) -> dict[str, list[Any]]:
    """Return active additive list values per target_id for stage input enrichment."""
    validate_label(label)
    validate_fields(label, {field: []})
    result: dict[str, list[Any]] = {}
    cursor = db[COLLECTION].find(
        {
            "active": True,
            "kind": "node",
            "label": label,
            "op": {"$ne": DELETE},
            f"append_fields.{field}": {"$exists": True},
        },
        {"target_id": True, f"append_fields.{field}": True},
    )
    for row in cursor:
        items = (row.get("append_fields") or {}).get(field)
        if isinstance(items, list) and items:
            result[str(row["target_id"])] = list(items)
    return result


def tombstoned_ids(db: Database, label: str) -> set[str]:
    """Manually deleted ids to skip before MERGE can recreate them."""
    return {
        row["target_id"]
        for row in db[COLLECTION].find(
            {"active": True, "kind": "node", "op": DELETE, "label": label},
            {"target_id": True})
    }


def _published_github_accounts(client, people: list[dict]) -> dict[str, tuple[set[str], set[str]]]:
    """Track confirmed and explicitly withdrawn logins for each published survivor."""
    aliases = client.fetch_merged_id_map("Person")
    accounts: dict[str, tuple[set[str], set[str]]] = {}
    for row in people:
        logins = person_github_accounts(row)
        withdrawn = (row.get("github_match") or {}).get("withdrawn_logins") or ()
        if logins or withdrawn:
            confirmed, removed = accounts.setdefault(aliases.get(row["id"], row["id"]), (set(), set()))
            confirmed.update(login.casefold() for login in logins)
            removed.update(login.casefold() for login in withdrawn)
    return accounts


def _github_source(current: dict, override: dict, fields: dict,
                   published: tuple[set[str], set[str]] | None, *, survivor_published: bool,
                   merged_edits: list[dict]) -> dict:
    """Recover a folded node's source snapshot across partial publications."""
    earlier = {**(override.get("auto_value") or {}), **(override.get("source_value") or {})}
    known = distinct_github_logins(earlier.get("github"), *(earlier.get("github_accounts") or []))
    manual = distinct_github_logins(fields.get("github"), *(fields.get("github_accounts") or []))
    for edit in merged_edits:
        before = {**(edit.get("auto_value") or {}), **(edit.get("source_value") or {})}
        changes = edit.get("fields") or {}
        known = distinct_github_logins(*known, before.get("github"), *(before.get("github_accounts") or []))
        manual = distinct_github_logins(*manual, changes.get("github"), *(changes.get("github_accounts") or []))
    confirmed, withdrawn = published if published is not None else (set(), set())
    manual_only = {login.casefold() for login in manual} - {login.casefold() for login in known}
    excluded = (manual_only | withdrawn) - confirmed
    observed = distinct_github_logins(current.get("github"), *(current.get("github_accounts") or []))
    if survivor_published:
        accounts = distinct_github_logins(*observed, *known)
    else:
        accounts = distinct_github_logins(*known, *observed)
    accounts = [login for login in accounts if login.casefold() not in excluded]
    return {**current, "github": accounts[0] if accounts else None, "github_accounts": accounts}


def _apply_folded_accounts(client, db: Database, edit: dict, survivor: str,
                           published: dict[str, dict], removed: set[str], *, source_only: bool) -> bool:
    """Replace only the alias contribution and keep its undo snapshot current."""
    current = read_node(client, "Person", survivor)
    previous = {**(edit.get("auto_value") or {}), **(edit.get("source_value") or {})}
    original = person_github_accounts(previous)
    incoming = person_github_accounts(published.get(edit["target_id"], {}))
    accounts = [login for login in distinct_github_logins(*original, *incoming)
                if login.casefold() not in removed]
    source = {"github": accounts[0] if accounts else None, "github_accounts": accounts}
    if any(previous.get(key) != value for key, value in source.items()):
        db[COLLECTION].update_one(
            {"_id": edit["_id"], "write_id": edit.get("write_id"), "active": True},
            {"$set": {f"source_value.{key}": value for key, value in source.items()}},
        )
    if source_only or not db[COLLECTION].find_one({
        "_id": edit["_id"], "write_id": edit.get("write_id"), "active": True,
    }, {"_id": 1}):
        return False
    desired = _project_alias_accounts(current, edit, source, published.get(survivor, {}), removed)
    if desired == current.get("github_accounts") and current.get("github") == (desired[0] if desired else None):
        return False
    update_node(client, "Person", survivor, {"github": desired[0] if desired else None,
                                            "github_accounts": desired}, from_snapshot=True)
    return True


def _project_alias_accounts(current: dict, edit: dict, source: dict, survivor_source: dict,
                            removed: set[str]) -> list[str]:
    fields = edit["fields"]
    if "github_accounts" not in fields:
        fields = normalize_fields("Person", {"github": fields["github"]}, current=source)
    hidden = {login.casefold() for login in person_github_accounts(source)} | removed
    hidden.difference_update(login.casefold() for login in person_github_accounts(survivor_source))
    retained = [login for login in person_github_accounts(current) if login.casefold() not in hidden]
    return distinct_github_logins(*retained, *person_github_accounts(fields))


def _folded_account_edits(db: Database, aliases: list[str]) -> list[dict]:
    ids = [override_id("Person", alias) for alias in aliases]
    return [edit for edit in db[COLLECTION].find({"_id": {"$in": ids}, "active": True, "op": SET})
            if (edit.get("fields") or {}).keys() & {"github", "github_accounts"}]


def original_node_fields(db: Database, label: str, current: dict, fields: dict) -> dict:
    """Capture undo values without treating folded manual logins as independent sources."""
    if label == "Person" and current.get("merged_ids") and fields.keys() & {"github", "github_accounts"}:
        edits = _folded_account_edits(db, current["merged_ids"])
        if edits:
            current = _github_source(current, {}, {}, None, survivor_published=True, merged_edits=edits)
    return {name: current.get(name) for name in fields}


def github_with_folded_edits(db: Database, aliases: list[str], restored: dict) -> dict:
    """Project remaining account edits onto the survivor's independent source."""
    result = {}
    for edit in _folded_account_edits(db, aliases):
        source = {**(edit.get("auto_value") or {}), **(edit.get("source_value") or {})}
        accounts = _project_alias_accounts(result or restored, edit, source, {}, set())
        result = {"github": accounts[0] if accounts else None, "github_accounts": accounts}
    return result


def refresh_merged_person(client, db: Database, survivor: str) -> None:
    """Retry the idempotent projection, never the committed merge."""
    for attempt in range(2):
        try:
            apply_overrides(client, db, document_id=override_id("Person", survivor))
            return
        except (DriverError, Neo4jError, PyMongoError):
            if attempt:
                raise
            logger.warning("Retrying decision projection for merged person %s", survivor)


def github_after_alias_undo(db: Database, survivor: str, current: dict, edit: dict) -> dict:
    """Remove only the folded account edit, preserving the survivor's active choice."""
    active = db[COLLECTION].find_one({"_id": override_id("Person", survivor), "active": True, "op": SET})
    fields = (active or {}).get("fields") or {}
    source = _github_source(current, edit, edit["fields"], None, survivor_published=True, merged_edits=[])
    if "github_accounts" in fields:
        return {"github": fields.get("github"), "github_accounts": fields["github_accounts"]}
    if "github" in fields:
        return normalize_fields("Person", {"github": fields["github"]}, current=source)
    return {key: source[key] for key in ("github", "github_accounts")}


def _is_pdf_append(override: dict) -> bool:
    return (override.get("kind") == "node" and override.get("label") == "Publication"
            and override.get("op") in (SET, CREATE)
            and bool((override.get("append_fields") or {}).get("pdf_urls")))


def _is_implementation(override: dict) -> bool:
    return override.get("kind") == "rel" and (
        override.get("src_label"), override.get("rel_type"), override.get("tgt_label")
    ) == IMPLEMENTATION_RELATIONSHIP


def effective_implementation_overrides(
    overrides: list[dict], repositories: dict[str, str], publications: dict[str, str],
) -> list[dict]:
    """Prefer a decision on the surviving pair over decisions inherited from aliases.

    Args:
        overrides: Active IMPLEMENTS decisions with their original endpoint IDs.
        repositories: Merged repository IDs mapped to survivors.
        publications: Merged publication IDs mapped to survivors.

    Returns:
        Active decisions that still apply, keeping the original IDs for recovery.
        Where only aliases exist, a deletion takes precedence over a claim.
    """
    def pair(item: dict) -> tuple[str, str]:
        repo, paper = item["src_id"], item["target_id"]
        return repositories.get(repo, repo), publications.get(paper, paper)

    direct = {(item["src_id"], item["target_id"]) for item in overrides}
    deleted = {pair(item) for item in overrides if item["op"] == DELETE}
    effective = []
    for item in overrides:
        target = pair(item)
        if target in direct:
            if target != (item["src_id"], item["target_id"]):
                continue
        elif item["op"] == LINK and target in deleted:
            continue
        effective.append(item)
    return effective


def _apply_implementation(
    client, override: dict, repositories: dict[str, str], publications: dict[str, str],
) -> bool:
    """Reconcile the survivor after all publication and repository fields have settled."""
    src, tgt = override["src_id"], override["target_id"]
    repo, paper = repositories.get(src, src), publications.get(tgt, tgt)
    linked = override["op"] == LINK
    removed = 0
    if not linked and (src, tgt) != (repo, paper):
        removed = delete_relationship(client, "Repository", "IMPLEMENTS", "Publication", src, tgt)
    # LINK protects an existing edge, but cannot recreate one that was independently removed.
    change = edit_implementation(client, repo, paper, linked=linked, mutate_edge=not linked)
    return change.changed or bool(removed)


def _project_code_fields(client: Any, current: dict, fields: dict, decisions: dict[str, str]) -> dict:
    """Reconcile a field edit with the links that will survive the active relationship decisions."""
    linked = {row["other_id"]: row["other_props"]
              for row in client.fetch_node_relationships("Publication", current["id"])
              if row["type"] == "IMPLEMENTS" and not row["outgoing"] and "Repository" in row["labels"]
              and decisions.get(row["other_id"]) != DELETE}
    publication = {**current, **fields}
    for repo_id, op in decisions.items():
        if op != DELETE:
            continue
        repo = client.fetch_node_properties("Repository", repo_id)
        if repo is None:
            continue
        ambiguous = [url for url in repository_code_urls(repo)[1:]
                     if any(other["id"] != repo_id for other in find_repositories_by_url(client, url))]
        publication.update(updated_implementation_fields(
            publication, repo, linked.values(), linked=False, ambiguous_urls=ambiguous,
        ))
    if linked:
        publication.update(updated_implementation_fields(publication, {}, linked.values(), linked=True))
    return {**fields, **{key: publication[key] for key in ("code_url", "has_code") if key in publication}}


def restored_publication_fields(client: Any, db: Database, current: dict, fields: dict) -> dict:
    """Restore a publication's source fields without undoing separate implementation decisions."""
    paper = current["id"]
    aliases = {old: paper for old in current.get("merged_ids") or ()}
    rows = list(db[COLLECTION].find({
        "kind": "rel", "src_label": "Repository", "rel_type": "IMPLEMENTS", "tgt_label": "Publication",
        "active": True, "target_id": {"$in": [paper, *aliases]},
    }))
    if not rows:
        return fields
    repositories = client.fetch_merged_id_map("Repository")
    effective = effective_implementation_overrides(rows, repositories, aliases)
    decisions = {repositories.get(row["src_id"], row["src_id"]): row["op"] for row in effective}
    return _project_code_fields(client, current, fields, decisions)


def active_pdf_decisions(db: Database, publication_ids: set[str]) -> list[dict]:
    """Return active PDF additions for the recorded ids of one publication."""
    return list(db[COLLECTION].find({
        "active": True, "kind": "node", "label": "Publication", "op": {"$in": [SET, CREATE]},
        "target_id": {"$in": sorted(publication_ids)}, "append_fields.pdf_urls.0": {"$exists": True},
    }))


def pdf_source_urls(override: dict) -> list[str]:
    """Return independently recorded source URLs for a PDF decision."""
    urls = (override.get("source_value") or {}).get("pdf_urls", (override.get("auto_value") or {}).get("pdf_urls"))
    return [url for url in urls if isinstance(url, str)] if isinstance(urls, list) else []


def _include_folded_pdfs(overrides: list[dict], aliases: dict[str, str]) -> list[dict]:
    """Apply survivor replacements with all reviewed additions before replaying the folded rows."""
    additions: dict[str, list[str]] = {}
    folded, direct = [], []
    for row in overrides:
        if _is_pdf_append(row) and row["target_id"] in aliases:
            additions.setdefault(aliases[row["target_id"]], []).extend(row["append_fields"]["pdf_urls"])
            folded.append(row)
        else:
            direct.append(row)
    for index, row in enumerate(direct):
        if (row.get("label") == "Publication" and row["op"] in (SET, CREATE)
                and "pdf_urls" in (row.get("fields") or {}) and row["target_id"] in additions):
            appends = _merge_append_fields(row, {"pdf_urls": additions[row["target_id"]]})
            direct[index] = {**row, "append_fields": appends}
    return direct + folded


def apply_overrides(
    client, db: Database, *, published_pdf_urls: dict[str, list[str]] | None = None,
    publications_with_replaced_pdf_urls: set[str] | None = None,
    published_people: list[dict] | None = None,
    restored_person: dict | None = None,
    document_id: str | None = None,
) -> dict[str, int]:
    """Reapply every active manual decision to the graph.

    Called right after an edit is saved (so it takes effect at once), at
    the end of a publish and at the end of a graph-wide dedup (both of
    which can undo manual work) and by `pauk overrides apply`.

    Args:
        client: Graph client; pass the audited one so real changes are
            recorded.
        db: Mongo database holding the overrides.
        published_pdf_urls: Prepared source lists from published publication families, keyed by surviving id.
        publications_with_replaced_pdf_urls: Publications whose lists were overwritten by a prepared row.
            Omit to treat all supplied source lists as replacements.
        document_id: Apply only this decision; omitted for a full publish.
        restored_person: Independent source fields while both split nodes are live under the old alias.
        published_people: Prepared rows used to distinguish fresh logins from manual edits.

    Returns:
        Counts: how many overrides were applied, how many were already in
        place, and how many targets no longer exist.
    """
    applied = unchanged = missing = 0
    published_accounts = None
    people = {row["id"]: row for row in published_people or ()}
    published_ids = people.keys()
    overrides = active_overrides(db, document_id=document_id)
    account_edits = [item for item in overrides if item.get("label") == "Person" and item["op"] == SET
                     and (item.get("fields") or {}).keys() & {"github", "github_accounts"}]
    if account_edits and restored_person is None:
        person_aliases = client.fetch_merged_id_map("Person")
        folded = {item["_id"]: item for item in account_edits if item["target_id"] in person_aliases}
        if folded:
            published_accounts = _published_github_accounts(client, published_people) if published_people else {}
            edited_ids = {item["target_id"] for item in account_edits}
            for edit in folded.values():
                survivor = person_aliases[edit["target_id"]]
                confirmed, withdrawn = published_accounts.get(survivor, (set(), set()))
                try:
                    changed = _apply_folded_accounts(
                        client, db, edit, survivor, people, withdrawn - confirmed, source_only=survivor in edited_ids,
                    )
                except NotFound:
                    missing += 1
                    continue
                applied += changed
                unchanged += not changed
            overrides = [item for item in overrides if item["_id"] not in folded]
    implementations = [item for item in overrides if _is_implementation(item)]
    aliases = client.fetch_merged_id_map("Publication") if implementations or any(map(_is_pdf_append, overrides)) else {}
    repository_aliases = client.fetch_merged_id_map("Repository") if implementations else {}
    if aliases:
        overrides = _include_folded_pdfs(overrides, aliases)
    decisions_by_paper: dict[str, dict[str, str]] = {}
    if implementations:
        effective = effective_implementation_overrides(implementations, repository_aliases, aliases)
        for row in effective:
            paper = aliases.get(row["target_id"], row["target_id"])
            repo = repository_aliases.get(row["src_id"], row["src_id"])
            decisions_by_paper.setdefault(paper, {})[repo] = row["op"]
        unchanged += len(implementations) - len(effective)
        overrides = [item for item in overrides if not _is_implementation(item)] + effective
    for override in overrides:
        if _is_implementation(override):
            try:
                changed = _apply_implementation(client, override, repository_aliases, aliases)
            except NotFound as error:
                logger.warning("override %s skipped: %s", override["_id"], error)
                missing += 1
                continue
            applied += changed
            unchanged += not changed
            continue
        if override.get("op") == LINK:
            # A claim, not an instruction: only a prune reads these.
            unchanged += 1
            continue
        if override.get("kind") == "rel":
            # The loader skips these; an edge made by anything else goes here.
            try:
                src_id, tgt_id = override["src_id"], override["target_id"]
                if override.get("mention_repository_id"):
                    src_id, target, tgt_id = _mention_endpoints(client, override)
                    if inherited_mention_is_claimed(client, db, override, src_id, target):
                        unchanged += 1
                        continue
                removed = delete_relationship(
                    client, override["src_label"], override["rel_type"], override["tgt_label"],
                    src_id, tgt_id)
            except MutationError as error:
                logger.warning("override %s skipped: %s", override["_id"], error)
                missing += 1
                continue
            applied += bool(removed)
            unchanged += not removed
            continue
        label, recorded_id = override["label"], override["target_id"]
        target_id = aliases.get(recorded_id, recorded_id) if _is_pdf_append(override) else recorded_id
        try:
            current = read_node(client, label, target_id)
        except MutationError:
            # A deletion whose node is already gone is the steady state.
            if override["op"] != DELETE:
                logger.warning("override %s: %s %s no longer exists",
                               override["_id"], label, target_id)
                missing += 1
            else:
                unchanged += 1
            continue

        # The node can go between the read above and the write below.
        try:
            if override["op"] == DELETE:
                delete_node(client, label, target_id, cascade=True)
                applied += 1
                continue

            # A hand-made record carries the same kind of row as a hand edit.
            fields = {}
            if target_id == recorded_id:
                for name, value in (override.get("fields") or {}).items():
                    try:
                        fields.update(normalize_fields(label, {name: value}))
                    except MutationError:
                        fields.update(normalize_fields(label, {name: value}, from_snapshot=True))
            source = current
            merged_edits = []
            edits_accounts = label == "Person" and bool(fields.keys() & {"github", "github_accounts"})
            if edits_accounts and restored_person is not None:
                source = restored_person
            elif edits_accounts:
                if published_accounts is None:
                    published_accounts = _published_github_accounts(client, published_people) if published_people else {}
                if current.get("merged_ids"):
                    seen = set(override.get("github_source_ids") or ())
                    ids = [override_id("Person", alias) for alias in current["merged_ids"] if alias not in seen]
                    if ids:
                        merged_edits = list(db[COLLECTION].find({"_id": {"$in": ids}, "active": True, "op": SET}))
                    source = _github_source(current, override, fields, published_accounts.get(target_id),
                                            survivor_published=target_id in published_ids, merged_edits=merged_edits)
            if (label == "Person" and "github" in fields and "github_accounts" not in fields
                    and (fields["github"] is None or isinstance(fields["github"], str))):
                original = (override.get("auto_value") or {}).get("github", source.get("github"))
                fields.update(normalize_fields(label, {"github": fields["github"]},
                                               current={**source, "github": original}))
            append_fields = override.get("append_fields") or {}
            if target_id != recorded_id:
                # Only reviewed PDF additions follow a folded publication.
                append_fields = {"pdf_urls": append_fields["pdf_urls"]}
            desired = dict(fields)
            source_updates: dict[str, Any] = {}
            if (label == "Publication" and published_pdf_urls is not None
                    and target_id in published_pdf_urls and append_fields.get("pdf_urls")):
                urls = published_pdf_urls[target_id]
                if publications_with_replaced_pdf_urls is not None:
                    confirmed = set(urls)
                    if target_id not in publications_with_replaced_pdf_urls:
                        # An alias fold adds to the survivor without replacing its source URLs.
                        confirmed.update(pdf_source_urls(override))
                    current_urls = current.get("pdf_urls")
                    confirmed_in_graph = [url for url in current_urls if url in confirmed] if isinstance(current_urls, list) else []
                    urls = list(dict.fromkeys([*confirmed_in_graph, *urls]))
                source_updates["pdf_urls"] = urls
            for name, additions in append_fields.items():
                if not isinstance(additions, list) or not additions:
                    continue
                if name in desired and isinstance(desired[name], list):
                    base_list = list(desired[name])
                elif name not in desired and isinstance(current.get(name), list):
                    base_list = list(current[name])
                else:
                    base_list = []
                for item in additions:
                    if item not in base_list:
                        base_list.append(item)
                desired[name] = base_list
            if label == "Publication" and target_id in decisions_by_paper and fields.keys() & {"code_url", "has_code"}:
                desired = _project_code_fields(client, current, desired, decisions_by_paper[target_id])
            source_updates.update(
                (name, current.get(name)) for name in fields
                if name not in source_updates
                and not field_values_equal(name, current.get(name), desired[name])
                and not field_values_equal(name, current.get(name), fields[name])
            )
            if edits_accounts and (restored_person is not None or current.get("merged_ids") or target_id in (published_accounts or {})
                                   or source_updates.keys() & {"github", "github_accounts"}):
                for name in ("github", "github_accounts"):
                    source_updates[name] = source.get(name)
            stated = override.get("source_value") or {}
            changed_sources = {
                f"source_value.{name}": value for name, value in source_updates.items()
                if name not in stated or stated[name] != value
            }
            if edits_accounts and restored_person is not None:
                changed_sources["github_source_ids"] = restored_person.get("merged_ids") or []
            elif merged_edits:
                changed_sources["github_source_ids"] = sorted(seen | {edit["target_id"] for edit in merged_edits})
            if changed_sources:
                db[COLLECTION].update_one(
                    {"_id": override["_id"], "write_id": override.get("write_id"), "active": True},
                    {"$set": changed_sources},
                )
            changed = {name: value for name, value in desired.items()
                       if not field_values_equal(name, current.get(name), value)}
            if not changed:
                unchanged += 1
                continue
            update_node(client, label, target_id, changed, from_snapshot=True)
            applied += 1
        except MutationError as error:
            logger.warning("override %s skipped: %s", override["_id"], error)
            missing += 1

    if applied or missing:
        logger.info("overrides: %d applied, %d already in place, %d target(s) gone",
                    applied, unchanged, missing)
    return {"overrides_applied": applied, "overrides_unchanged": unchanged,
            "overrides_missing": missing}
