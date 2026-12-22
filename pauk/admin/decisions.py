"""Manual decisions, their writes and disagreements with later pipeline data.

Disagreements compare pipeline values with `auto_value`, the value before
the manual edit. Graph values alone do not establish a source disagreement.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager

from fastapi import HTTPException, status
from neo4j.exceptions import DriverError, Neo4jError
from pymongo.database import Database
from pymongo.errors import PyMongoError

from pauk.admin import feed
from pauk.graph.client import resolve_folded_id
from pauk.graph.mutations import MutationError, field_values_equal, read_node
from pauk.graph.overrides import (
    COLLECTION,
    CREATE,
    DELETE,
    LINK,
    MENTION_RELATIONSHIP,
    SET,
    DecisionRollbackFailed,
    DecisionWriteConflict,
    DecisionWriteUncertain,
    active_decision_query,
    active_overrides,
    claimed_relationships,
    override_id,
    persist_decision,
    relationship_override_id,
)
from pauk.graph.version_repair import apply_pending_version_repair_locked
from pauk.jobs.locks import held
from pauk.jobs.models import GRAPH
from pauk.storage import version_repair

PAGE = 50

MANUAL_SOURCES = ("admin-ui", "admin-cli")
logger = logging.getLogger("pauk.admin")


def record_change(undo, write) -> None:
    """Write the decision that protects a change already made to the graph.

    Neo4j and Mongo share no transaction, so the decision can fail after the
    graph has moved, and the next publish would silently revert the change.
    The graph is put back instead when failure is confirmed. An uncertain
    commit leaves it in place until the outcome can be checked.

    Args:
        undo: Puts the graph back the way it was.
        write: Records the decision.

    Raises:
        HTTPException: 409 for conflicting decisions, 503 for failed or
            uncertain writes. The message reports whether the graph was restored.
    """
    try:
        persist_decision(undo, write)
    except DecisionWriteUncertain:
        logger.exception("decision write outcome could not be verified")
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Mongo не подтвердила результат записи решения. Граф не откатывали: "
            "решение могло сохраниться. Проверьте карточку и ручные решения "
            "после восстановления соединения") from None
    except DecisionRollbackFailed as failure:
        logger.exception("the graph could not be put back")
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "правка записана в граф, но не сохранилась как решение "
            f"и не откатилась ({failure}). Следующая публикация её снимет") from None
    except PyMongoError as error:
        logger.error("could not record the decision: %s", error)
        if isinstance(error, DecisionWriteConflict):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "правка отменена: решение параллельно изменялось. "
                "Обновите карточку и попробуйте снова") from None
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "правка не сохранилась: Mongo не ответила, граф возвращён как был") from None


@contextmanager
def node_undo_lock(db: Database, label: str, node_id: str) -> Iterator[str | None]:
    """Serialize person and PDF withdrawals with publication and pin the decision version."""
    if label == "Person":
        with held(db, GRAPH, best_effort_release=True):
            row = db[COLLECTION].find_one({"_id": override_id(label, node_id)}, {"write_id": 1})
            yield (row or {}).get("write_id") or ""
        return
    if label != "Publication":
        yield None
        return
    with ExitStack() as stack:
        try:
            row = db[COLLECTION].find_one(
                {"_id": override_id(label, node_id)},
                {"active": 1, "write_id": 1, "fields.pdf_urls": 1, "append_fields.pdf_urls": 1},
            ) or {}
            if row.get("active") and any("pdf_urls" in (row.get(key) or {}) for key in ("fields", "append_fields")):
                stack.enter_context(held(db, GRAPH, best_effort_release=True))
        except PyMongoError as error:
            logger.warning("could not prepare publication undo: %s", error)
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, "Не удалось связаться с MongoDB. Отмена не началась.",
            ) from None
        yield row.get("write_id") or ""


def undo_version_deletion(graph, db: Database, src_id: str, tgt_id: str, document_id: str,
                          withdraw, *, expected_write_id: str) -> str:
    """Commit the withdrawal and its repair obligation before changing the graph.

    Retrying the same form resumes its intent; it cannot withdraw a newer
    decision. Version undo never rolls the pair back to an old edge snapshot.
    """
    with held(db, GRAPH):
        source = db[COLLECTION].find_one({"_id": document_id}) or {}
        retry = (source.get("version_undo_from") == expected_write_id
                 and bool(source.get("version_undo_intent")))
        if not retry:
            if (source.get("write_id") or "") != expected_write_id:
                raise HTTPException(status.HTTP_409_CONFLICT, "Решение изменилось. Обновите страницу.")
            if graph is not None:
                try:
                    for member in {src_id, tgt_id}:
                        read_node(graph, "Publication", resolve_folded_id(graph, "Publication", member))
                except (Neo4jError, DriverError):
                    graph = None
            try:
                withdraw()
            except DecisionWriteConflict:
                raise HTTPException(status.HTTP_409_CONFLICT, "Решение изменилось. Обновите страницу.") from None
            except PyMongoError:
                raise HTTPException(
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                    "Mongo не подтвердила отмену решения. Граф не меняли; повторите ту же операцию.",
                ) from None
            source = db[COLLECTION].find_one({"_id": document_id}) or {}
        intent = source.get(version_repair.FIELD)
        if intent is None:
            return "1"
        if graph is None:
            return "pending"
        try:
            done, result = apply_pending_version_repair_locked(
                graph, db, COLLECTION, document_id, intent["token"],
            )
        except (MutationError, Neo4jError, DriverError, PyMongoError):
            logger.warning("version undo %s saved; its repair is still pending", document_id)
            return "pending"
        if result.get("version_repairs_pending") or done == "version_obsolete":
            return "pending"
        return "1" if done in {"relink", "unlinked", "already_unlinked", "no_edge", "no_edge_deleted",
                               "version_missing", "version_folded"} else "link"


def _moment(value) -> str:
    """A time as text in isoformat, the shape the feed uses.

    `str(datetime)` puts a space where isoformat puts "T", and the two would
    sort wrongly together as text.
    """
    if value is None:
        return ""
    return value.isoformat() if hasattr(value, "isoformat") else str(value).replace(" ", "T", 1)


#: What each kind of decision is called on the page, by (is it a link, op).
WORDS = {
    (True, DELETE): "связь удалена",
    (True, LINK): "связь добавлена вручную",
    (False, SET): "поля изменены",
    (False, DELETE): "запись удалена",
    (False, CREATE): "запись заведена вручную",
}


def _title(row: dict) -> str:
    """The decision as one line, for a list."""
    if row.get("kind") == "rel":
        return (f"({row['src_label']} {row['src_id']})"
                f"-[:{row['rel_type']}]->({row['tgt_label']} {row['target_id']})")
    return f"{row['label']} {row['target_id']}"


def _in_force_query(db: Database) -> dict:
    """Hide a grouped legacy link only after its last repository claim is withdrawn."""
    query = active_decision_query(db)
    grouped = list(db[COLLECTION].find(
        {"active": True, "op": LINK, "mention_repository_keys": {"$exists": True}},
        {"src_id": 1, "mention_repository_keys": 1},
    ))
    if grouped:
        claims = claimed_relationships(db, mention_sources=[row["src_id"] for row in grouped])
        query["_id"] = {"$nin": [
            row["_id"] for row in grouped
            if not any((*MENTION_RELATIONSHIP, row["src_id"], target) in claims
                       for target in row["mention_repository_keys"])
        ]}
    return query


def in_force(db: Database, limit: int = PAGE, skip: int = 0) -> list[dict]:
    """Decisions currently applied, newest first.
    Paged in the database so the panel does not load every decision ever kept.

    Returns:
        Rows as stored, with `title` for display and `what` describing the
        operation in the panel's words.
    """
    rows = list(db[COLLECTION].find(_in_force_query(db))
                .sort("updated_at", -1).skip(skip).limit(limit))
    for row in rows:
        row["title"] = _title(row)
        row["what"] = WORDS.get((row.get("kind") == "rel", row.get("op")), "решение")
        # A claim is taken back by removing the thing, not by undoing.
        row["undoable"] = row.get("op") not in (CREATE, LINK)
        pairs = sorted(
            (name, (row.get("auto_value") or {}).get(name), value)
            for name, value in (row.get("fields") or {}).items())
        for name, additions in sorted((row.get("append_fields") or {}).items()):
            if additions:
                pairs.append((f"{name} (+)", None, additions))
        row["pairs"] = pairs
    return rows


def conflicts(db: Database, limit: int | None = PAGE, skip: int = 0) -> list[dict]:
    """Fields where the source now says something other than it used to.

    For every hand-edited field, looks for a later non-manual write in the feed
    whose value differs from `auto_value`.

    Args:
        db: Mongo database.
        limit: Rows to return; None for all, which gives the page its total
            without a second pass.
        skip: Rows to skip, for paging.

    Returns:
        One row per field in disagreement: the decision, what a person set,
        what the source used to say, what it says now, and who wrote that.
    """
    edits = [row for row in active_overrides(db)
             if row.get("kind") != "rel" and row.get("op") == SET]
    writes = _source_writes(db, edits)

    found = []
    for row in edits:
        auto = row.get("auto_value") or {}
        since = row.get("created_at")
        stated = row.get("source_value") or {}
        for name, ours in (row.get("fields") or {}).items():
            if name in stated:
                # Recorded by apply_overrides when it covered the value up.
                value, actor, when = stated[name], "pipeline", _moment(row.get("updated_at"))
            else:
                latest = writes.get((row["label"], row["target_id"], name))
                if latest is None or (since is not None and latest[2] <= _moment(since)):
                    continue
                value, actor, when = latest
            if field_values_equal(name, value, auto.get(name)):
                continue
            found.append({
                "label": row["label"], "target_id": row["target_id"], "title": _title(row),
                "field": name, "ours": ours, "was": auto.get(name), "now": value,
                "actor": actor, "when": when, "note": row.get("note", ""),
            })

    found.sort(key=lambda row: row["when"], reverse=True)
    if limit is None:
        return found[skip:]
    return found[skip:skip + limit]


def _source_writes(db: Database, edits: list[dict]) -> dict[tuple[str, str, str], tuple]:
    """The latest non-manual write to each hand-edited field, in one query.

    Returns:
        (label, node_id, field) -> (value now, who wrote it, when).
    """
    if not edits:
        return {}
    wanted = {(row["label"], row["target_id"]) for row in edits}
    # Only fields somebody edited by hand; the rest move all the time.
    fields = {name for row in edits for name in (row.get("fields") or {})}
    rows = db[feed.COLLECTION].find(
        {"entity_type": {"$in": sorted({label for label, _ in wanted})},
         "entity_id": {"$in": sorted({node_id for _, node_id in wanted})},
         "source": {"$nin": MANUAL_SOURCES}},
        {"entity_type": True, "entity_id": True, "timestamp": True,
         "actor": True, "diff": True})

    # Newest per field kept while walking: such a sort leans on no index.
    latest: dict[tuple[str, str, str], tuple] = {}
    for entry in rows:
        entity = (entry.get("entity_type"), entry.get("entity_id"))
        if entity not in wanted:
            # The two $in lists cross more pairs than exist.
            continue
        when = entry.get("timestamp", "")
        for name, pair in (entry.get("diff") or {}).items():
            if name not in fields or not pair:
                continue
            key = (*entity, name)
            if key not in latest or when > latest[key][2]:
                latest[key] = (pair[1], entry.get("actor", "?"), when)
    return latest


def count_conflicts(db: Database) -> int:
    """How many disagreements there are in total.

    A page that needs both the count and a slice should call
    `conflicts(db, limit=None)` once instead.
    """
    return len(conflicts(db, limit=None))


def count_in_force(db: Database) -> int:
    return db[COLLECTION].count_documents(_in_force_query(db))


def decision_version(db: Database, label: str, node_id: str) -> str:
    """Version used by restore forms; legacy decisions have no write token."""
    row = db[COLLECTION].find_one({"_id": override_id(label, node_id)}, {"write_id": True})
    return (row or {}).get("write_id") or ""


def deleted_fields(db: Database, label: str, node_id: str) -> dict:
    """What a deleted record held, for putting it back.

    Read from the snapshot in the decision, with the feed as a fallback for
    records deleted before snapshots existed. Call it before withdrawing the
    deletion, which drops the snapshot.
    """
    row = db[COLLECTION].find_one({"_id": f"node:{label}:{node_id}", "op": "delete"})
    if row and row.get("snapshot"):
        return dict(row["snapshot"])
    return feed.deleted_state(db, label, node_id)


def deleted_relationship_properties(db: Database, src_label: str, rel_type: str, tgt_label: str,
                                    src_id: str, tgt_id: str) -> dict:
    """Read the unlink snapshot; legacy decisions restore a bare edge."""
    row = db[COLLECTION].find_one({
        "_id": relationship_override_id(src_label, rel_type, tgt_label, src_id, tgt_id),
        "op": DELETE,
    })
    return dict(row.get("snapshot") or {}) if row else {}


def source_of_truth(db: Database, label: str, node_id: str) -> dict:
    """What the pipeline says a hand-edited record's fields should hold.

    Used when an edit is withdrawn, so the field goes back to the source's
    value at once. Prefers `source_value` (written by `apply_overrides`), then
    `auto_value`.
    """
    row = db[COLLECTION].find_one({"_id": f"node:{label}:{node_id}"})
    if row is None:
        return {}
    stated, before = row.get("source_value") or {}, row.get("auto_value") or {}
    fields = list(row.get("fields") or ())
    # Reapplying a scalar-only GitHub edit also adjusts the list on newer nodes.
    if label == "Person" and "github" in fields and "github_accounts" not in fields and "github_accounts" in stated:
        fields.append("github_accounts")
    # Only fields the source has spoken about: None would erase, not restore.
    return {name: stated.get(name, before.get(name))
            for name in fields
            if name in stated or name in before}


def manual_appends(db: Database, label: str, node_id: str) -> dict[str, list]:
    """Return active additive items that lack independent source provenance."""
    row = db[COLLECTION].find_one({"_id": f"node:{label}:{node_id}"})
    if not row or not row.get("active"):
        return {}
    stated, before = row.get("source_value") or {}, row.get("auto_value") or {}
    manual = {}
    for name, items in (row.get("append_fields") or {}).items():
        if not isinstance(items, list) or not items:
            continue
        source = stated.get(name, before.get(name))
        source_items = source if isinstance(source, list) else []
        added = [item for item in items if item not in source_items]
        if added:
            manual[name] = added
    return manual
