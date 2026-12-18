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
from typing import cast
from uuid import uuid4

from neo4j.exceptions import DriverError, Neo4jError
from neo4j.time import DateTime
from pymongo import ReturnDocument
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError, PyMongoError

from pauk.models.person import distinct_github_logins
from pauk.storage import version_repair

from .extract import person_github_accounts
from .mutations import (
    MutationError,
    UnknownEntity,
    delete_node,
    delete_relationship,
    field_values_equal,
    normalize_fields,
    read_node,
    update_node,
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


def record_override(db: Database, label: str, target_id: str, op: str,
                    fields: dict | None = None, actor: str = "unknown",
                    note: str = "", auto_value: dict | None = None,
                    snapshot: dict | None = None, graph_updated_at: object | None = None,
                    expected_generation: int | None = None) -> dict:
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
    if op in (SET, CREATE):
        fields = normalize_fields(label, fields)
        if op == SET and not fields:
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
        update: dict = {
            "$set": {
                "kind": "node", "label": label, "target_id": target_id,
                "generation": generation + 1 if op != SET else generation,
                **_field_updates(base, fields, auto_value or {}, version),
            },
            "$setOnInsert": {"created_at": _now()},
        }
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
        return update

    stored = _write_decision(db, document_id, build)
    logger.info("override recorded: %s %s (%s)", op, document_id, ", ".join(sorted(fields)))
    return cast(dict, stored)


def record_relationship_override(db: Database, src_label: str, rel_type: str, tgt_label: str,
                                 src_id: str, tgt_id: str, op: str = DELETE,
                                 actor: str = "unknown", note: str = "",
                                 snapshot: dict | None = None) -> dict:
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
        fields = {
            "kind": "rel", "src_label": src_label, "rel_type": rel_type,
            "tgt_label": tgt_label, "src_id": src_id, "target_id": tgt_id,
            "op": op, "snapshot": dict(snapshot or {}) if op == DELETE else {},
            "actor": actor, "note": note or existing.get("note", ""), "active": True,
        }
        update = {"$set": fields, "$setOnInsert": {"created_at": _now()}}
        if (src_label, rel_type, tgt_label) == VERSION_RELATIONSHIP:
            fields["manual_exists"] = bool(op == LINK or existing.get("manual_exists")
                                           or (existing.get("active") and existing.get("op") == LINK))
            if fields["manual_exists"]:
                fields["manual_direction"] = [src_id, tgt_id]
            fields[version_repair.FIELD] = version_repair.make_intent((src_id, tgt_id))
            update["$unset"] = {"version_undo_from": "", "version_undo_intent": "",
                                "version_repair_completed": ""}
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
        if row.get("op") == DELETE and (row.get("fields") or _made_by_hand(row)):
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


def apply_overrides(client, db: Database, *, document_id: str | None = None,
                    published_people: list[dict] | None = None) -> dict[str, int]:
    """Reapply decisions after publishing, dedup or `pauk admin overrides apply`.

    The panel limits reapplication after undo to the selected record.

    Args:
        client: Graph client; pass the audited one so real changes are
            recorded.
        db: Mongo database holding the overrides.
        document_id: Apply only this decision; omitted for a full publish.
        published_people: Prepared rows used to distinguish fresh logins from manual edits.

    Returns:
        Counts: how many overrides were applied, how many were already in
        place, and how many targets no longer exist.
    """
    applied = unchanged = missing = 0
    published_accounts = None
    published_ids = {row["id"] for row in published_people or ()}
    for override in active_overrides(db, document_id=document_id):
        if override.get("op") == LINK:
            # A claim, not an instruction: only a prune reads these.
            unchanged += 1
            continue
        if override.get("kind") == "rel":
            # The loader skips these; an edge made by anything else goes here.
            try:
                removed = delete_relationship(
                    client, override["src_label"], override["rel_type"], override["tgt_label"],
                    override["src_id"], override["target_id"])
            except MutationError as error:
                logger.warning("override %s skipped: %s", override["_id"], error)
                missing += 1
                continue
            applied += bool(removed)
            unchanged += not removed
            continue
        label, target_id = override["label"], override["target_id"]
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
            for name, value in (override.get("fields") or {}).items():
                try:
                    fields.update(normalize_fields(label, {name: value}))
                except MutationError:
                    fields.update(normalize_fields(label, {name: value}, from_snapshot=True))
            source = current
            merged_edits = []
            edits_accounts = label == "Person" and bool(fields.keys() & {"github", "github_accounts"})
            if edits_accounts:
                if published_accounts is None:
                    published_accounts = _published_github_accounts(client, published_people) if published_people else {}
                if current.get("merged_ids"):
                    # Only import each alias snapshot once. Later withdrawals supersede it.
                    seen = set(override.get("github_source_ids") or ())
                    ids = [override_id("Person", alias) for alias in current["merged_ids"] if alias not in seen]
                    if ids:
                        merged_edits = list(db[COLLECTION].find({"_id": {"$in": ids}, "active": True, "op": SET}))
                    source = _github_source(current, override, fields, published_accounts.get(target_id),
                                            survivor_published=target_id in published_ids, merged_edits=merged_edits)
            if (label == "Person" and "github" in fields and "github_accounts" not in fields
                    and (fields["github"] is None or isinstance(fields["github"], str))):
                # Old edits only knew the primary. Keep new secondary accounts live.
                original = (override.get("auto_value") or {}).get("github", source.get("github"))
                fields.update(normalize_fields(label, {"github": fields["github"]},
                                               current={**source, "github": original}))
            covered = {name: source.get(name) for name, value in fields.items()
                       if not field_values_equal(name, current.get(name), value)}
            source_updates = {f"source_value.{name}": value for name, value in covered.items()}
            if merged_edits:
                source_updates["github_source_ids"] = sorted(seen | {edit["target_id"] for edit in merged_edits})
            if edits_accounts and (current.get("merged_ids") or target_id in (published_accounts or {})
                                   or ("github_accounts" in fields and covered.keys() & {"github", "github_accounts"})):
                previous_source = override.get("source_value") or {}
                for name in ("github", "github_accounts"):
                    value = source.get(name)
                    if name not in previous_source or previous_source[name] != value:
                        source_updates[f"source_value.{name}"] = value
            if source_updates:
                version = override.get("write_id", {"$exists": False})
                db[COLLECTION].update_one({"_id": override["_id"], "write_id": version}, {"$set": source_updates})
            if not covered:
                unchanged += 1
                continue
            update_node(client, label, target_id, {name: fields[name] for name in covered}, from_snapshot=True)
            applied += 1
        except MutationError as error:
            logger.warning("override %s skipped: %s", override["_id"], error)
            missing += 1

    if applied or missing:
        logger.info("overrides: %d applied, %d already in place, %d target(s) gone",
                    applied, unchanged, missing)
    return {"overrides_applied": applied, "overrides_unchanged": unchanged,
            "overrides_missing": missing}
