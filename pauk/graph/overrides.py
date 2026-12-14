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
from datetime import UTC, datetime
from typing import Any, cast
from uuid import uuid4

from neo4j.exceptions import DriverError, Neo4jError
from neo4j.time import DateTime
from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError, PyMongoError

from pauk.storage import version_repair

from .mutations import (
    MutationError,
    NotFound,
    UnknownEntity,
    delete_node,
    delete_relationship,
    edit_implementation,
    field_values_equal,
    normalize_fields,
    read_node,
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
        fresh = op == SET and not existing.get("active")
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


def record_relationship_override(db: Database, src_label: str, rel_type: str, tgt_label: str,
                                 src_id: str, tgt_id: str, op: str = DELETE,
                                 actor: str = "unknown", note: str = "",
                                 snapshot: dict | None = None,
                                 applied_suggestion_id: str | None = None) -> dict:
    """Record a manual edge deletion or a claim protecting an added edge from prune.

    Args:
        snapshot: Properties saved before deletion so undo can restore the edge's data.

    Raises:
        UnknownEntity: Unknown relationship triple or operation.
    """
    if op not in (DELETE, LINK):
        raise UnknownEntity(
            f"relationship overrides support {DELETE!r} and {LINK!r}, got {op!r}")
    validate_relationship(src_label, rel_type, tgt_label)
    document_id = relationship_override_id(src_label, rel_type, tgt_label, src_id, tgt_id)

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
        if (src_label, rel_type, tgt_label) == ("Repository", "IMPLEMENTS", "Publication"):
            repeated = existing.get("active") and existing.get("op") == DELETE
            if op == DELETE and applied_suggestion_id and snapshot is None and not repeated:
                fields["edge_was_absent"] = True
            elif op == LINK or snapshot is not None:
                update["$unset"] = {"edge_was_absent": ""}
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
        if version_edge and existing.get("op") == DELETE:
            intent = version_repair.make_intent((src_id, tgt_id))
            fields.update({version_repair.FIELD: intent,
                           "version_undo_from": existing.get("write_id") or "",
                           "version_undo_intent": intent["token"]})
            if existing.get("manual_exists"):
                fields.update(op=LINK, active=True)
        return {"$set": fields}

    return _write_decision(db, document_id, build) is not None


def claimed_relationships(db: Database) -> set[tuple[str, str, str, str, str]]:
    """Relationships added by hand that automatic synchronization must preserve."""
    return {
        (row["src_label"], row["rel_type"], row["tgt_label"], row["src_id"], row["target_id"])
        for row in db[COLLECTION].find({"active": True, "kind": "rel", "op": LINK})
    }


def tombstoned_relationships(db: Database) -> set[tuple[str, str, str, str, str]]:
    """Edges excluded before loading, as (src_label, rel_type, tgt_label, src_id, tgt_id).

    Filtering before upserts avoids repeated creation/deletion audit entries.
    """
    return {
        (row["src_label"], row["rel_type"], row["tgt_label"], row["src_id"], row["target_id"])
        for row in db[COLLECTION].find({"active": True, "kind": "rel", "op": DELETE})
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
    query: dict = {"active": True}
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


def _is_pdf_append(override: dict) -> bool:
    return (override.get("kind") == "node" and override.get("label") == "Publication"
            and override.get("op") in (SET, CREATE)
            and bool((override.get("append_fields") or {}).get("pdf_urls")))


def _is_implementation(override: dict) -> bool:
    return (override.get("kind"), override.get("src_label"), override.get("rel_type"),
            override.get("tgt_label")) == ("rel", "Repository", "IMPLEMENTS", "Publication")


def _reviewed_implementation(override: dict) -> bool:
    return _is_implementation(override) and bool(override.get("applied_suggestion_ids"))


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


def _apply_reviewed_implementation(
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


def apply_overrides(
    client, db: Database, *, published_pdf_urls: dict[str, list[str]] | None = None,
    publications_with_replaced_pdf_urls: set[str] | None = None,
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

    Returns:
        Counts: how many overrides were applied, how many were already in
        place, and how many targets no longer exist.
    """
    applied = unchanged = missing = 0
    overrides = active_overrides(db, document_id=document_id)
    implementations = [item for item in overrides if _is_implementation(item)]
    aliases = client.fetch_merged_id_map("Publication") if implementations or any(map(_is_pdf_append, overrides)) else {}
    repository_aliases = client.fetch_merged_id_map("Repository") if implementations else {}
    if implementations:
        effective = effective_implementation_overrides(implementations, repository_aliases, aliases)
        unchanged += len(implementations) - len(effective)
        overrides = [item for item in overrides if not _is_implementation(item)] + effective
    for override in overrides:
        if _reviewed_implementation(override):
            try:
                changed = _apply_reviewed_implementation(client, override, repository_aliases, aliases)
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
            src_id, tgt_id = override["src_id"], override["target_id"]
            try:
                removed = delete_relationship(
                    client, override["src_label"], override["rel_type"], override["tgt_label"],
                    src_id, tgt_id)
                if _is_implementation(override):
                    survivor = (repository_aliases.get(src_id, src_id), aliases.get(tgt_id, tgt_id))
                    if survivor != (src_id, tgt_id):
                        removed += delete_relationship(client, "Repository", "IMPLEMENTS", "Publication", *survivor)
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
            append_fields = override.get("append_fields") or {}
            if target_id != recorded_id:
                # Only reviewed PDF additions follow a folded publication.
                append_fields = {"pdf_urls": append_fields["pdf_urls"]}
            desired = dict(fields)
            source_updates: dict[str, Any] = {}
            if (label == "Publication" and published_pdf_urls is not None
                    and target_id in published_pdf_urls and append_fields.get("pdf_urls")
                    and "pdf_urls" not in fields):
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
                elif isinstance(current.get(name), list):
                    base_list = list(current[name])
                else:
                    base_list = []
                for item in additions:
                    if item not in base_list:
                        base_list.append(item)
                desired[name] = base_list
            source_updates.update(
                (name, current.get(name)) for name, value in fields.items()
                if not field_values_equal(name, current.get(name), value)
            )
            stated = override.get("source_value") or {}
            changed_sources = {
                f"source_value.{name}": value for name, value in source_updates.items()
                if name not in stated or stated[name] != value
            }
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
