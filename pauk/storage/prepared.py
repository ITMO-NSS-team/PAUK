from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, datetime
from typing import TypeVar

from pydantic import BaseModel
from pymongo.database import Database
from pymongo.errors import DuplicateKeyError, PyMongoError

from pauk.models import Person, Publication
from pauk.urls import github_repo_id, normalize_repo_url

logger = logging.getLogger(__name__)

M = TypeVar("M", bound=BaseModel)

#: Where a replaced row's previous version is filed. One collection for
#: every entity, like `raw`.
REVISIONS = "revisions"
MAX_MODEL_UPDATE_ATTEMPTS = 5


class PreparedWriteConflict(PyMongoError):
    """A prepared row disappeared or kept changing during a conditional edit."""


class PreparedRowMissing(PreparedWriteConflict):
    """A row was deleted or left the group before an edit."""


class PreparedWriteRejected(PreparedWriteConflict):
    """A dependent write was rejected and the provisional edit was reverted."""


def trim_revisions(db: Database, before: str, apply: bool = False) -> dict[str, int]:
    """Drop archived versions older than a cutoff.

    Every real change to a prepared row files the whole previous document
    here, and nothing has ever removed one. Two thirds of a working
    database can end up being versions of persons nobody asks about.

    The archive is the only record of what a row said before a run changed
    it, but it is worth keeping only as long as somebody might ask.

    Args:
        before: ISO timestamp. Versions replaced earlier go. Compared as
            text, which is the same as by time for ISO 8601 and is why
            `replaced_at` is written that way.
        apply: False counts what would go and changes nothing.

    Returns:
        How many versions matched and how many were removed.
    """
    query = {"replaced_at": {"$lt": before}}
    matched = db[REVISIONS].count_documents(query)
    if not apply:
        return {"revisions_matched": matched, "revisions_removed": 0}
    removed = db[REVISIONS].delete_many(query).deleted_count
    logger.info("revisions: %d version(s) replaced before %s removed", removed, before)
    return {"revisions_matched": matched, "revisions_removed": removed}


def prepared_row(model: BaseModel) -> dict:
    """Serialize a complete model, including fields that must be unset in MongoDB."""
    row = model.model_dump(mode="json", by_alias=True)
    if isinstance(model, Publication) and not model.arxiv_sources:
        # Empty source lists are omitted from exports. A database update must retire old URLs.
        row["arxiv_sources"] = None
    return row


class PreparedStore:
    # Collection name per prepared entity.
    COLLECTIONS = {
        "publications": "publications",
        "persons": "persons",
        "departments": "departments",
        "organizations": "organizations",
        "repositories": "repositories",
        "github_profiles": "github_profiles",
        "repo_links": "repo_links",
    }

    # Field that identifies a row within its collection and becomes the
    # document's _id. Every entity but repo_links has a real "id" field;
    # RepoLink has none - it's one row per publication, keyed by
    # publication_id.
    KEY_FIELDS = {"repo_links": "publication_id"}

    def __init__(self, db: Database, group: str) -> None:
        self.db = db
        self.group = group

    def _collection(self, entity: str):
        try:
            name = self.COLLECTIONS[entity]
        except KeyError as exc:
            raise ValueError(f"unknown prepared entity: {entity}") from exc
        return self.db[name]

    def _key_field(self, entity: str) -> str:
        return self.KEY_FIELDS.get(entity, "id")

    @classmethod
    def known_groups(cls, db: Database) -> list[str]:
        """Every group that has prepared rows, oldest name first.

        Rows carry the groups that claim them rather than belonging to one,
        so there is no collection of groups to read; the names are gathered
        from the rows themselves. Used by the panel, which must offer a
        group that exists instead of a box to mistype one into.
        """
        found: set[str] = set()
        for name in cls.COLLECTIONS.values():
            found.update(db[name].distinct("groups"))
        return sorted(found)

    def read_rows(self, entity: str) -> Iterator[dict]:
        cursor = self._collection(entity).find(
            {"groups": self.group},
            {"_id": False, "groups": False, "_version": False},
        )
        yield from cursor

    def read_models(self, entity: str, model: type[M]) -> Iterator[M]:
        for row in self.read_rows(entity):
            yield model.model_validate(row)

    def get_rows(self, entity: str, ids: Iterable[str], *, include_merged: bool = False,
                 in_group: bool = False, include_version: bool = False) -> Iterator[dict]:
        """Look up specific rows by their key field, across every group.

        Unlike read_rows, this isn't scoped to self.group - it's for a
        stage that needs the current global state of a row it already
        knows the id of (see OpenAlexNormalizer), not "everything my group
        has touched".
        include_merged also matches ids preserved in merged_ids by dedup.
        in_group restricts the lookup to existing group members.
        include_version returns the version needed for conditional removal.
        """
        ids = [i for i in ids if i]
        if not ids:
            return
        query = {"_id": {"$in": ids}}
        if include_merged:
            query = {"$or": [query, {"merged_ids": {"$in": ids}}]}
        if in_group:
            query["groups"] = self.group
        projection = {"_id": False, "groups": False}
        if not include_version:
            projection["_version"] = False
        cursor = self._collection(entity).find(query, projection)
        yield from cursor

    def get_models(self, entity: str, ids: Iterable[str], model: type[M], *,
                   include_merged: bool = False, in_group: bool = False) -> Iterator[M]:
        for row in self.get_rows(entity, ids, include_merged=include_merged, in_group=in_group):
            yield model.model_validate(row)

    def publication_dois(self) -> Iterator[tuple[str, str]]:
        """Read publication IDs and their stored DOIs across groups."""
        for row in self._collection("publications").find(
            {"doi": {"$type": "string"}}, {"_id": False, "id": True, "doi": True},
        ):
            yield row["id"], row["doi"]

    def authors_outside_group(self, ids: Iterable[str]) -> Iterator[Person]:
        """Read authors of these publications who are absent from this group."""
        ids = list(ids)
        if ids:
            query = {"groups": {"$ne": self.group}, "authored.publication_id": {"$in": ids}}
            for row in self._collection("persons").find(query):
                yield Person.model_validate(row)

    def repository_history(self, urls: set[str]) -> Iterator[dict]:
        """Find current and historical repository addresses across groups by normalized URL."""
        if not urls:
            return
        ids = {key for url in urls if (key := github_repo_id(url))}
        fields = {"_id": False, "id": True, "url": True, "cited_urls": True, "merged_ids": True, "github_id": True}
        for row in self._collection("repositories").find({"url": {"$type": "string"}}, fields):
            if row["id"] in ids or ids.intersection(row.get("merged_ids") or ()):
                yield row
                continue
            addresses = (row["url"], *(row.get("cited_urls") or ()))
            for address in addresses:
                if not isinstance(address, str):
                    continue
                try:
                    key = normalize_repo_url(address)
                except ValueError:
                    continue
                if key in urls:
                    yield row
                    break

    def write_rows(self, entity: str, rows: Iterable[dict]) -> None:
        """Set this group's complete state for `entity` to exactly `rows`.

        Every stage reads its group's full working set for an entity,
        mutates it, and writes the whole thing back. A row this group held before but didn't
        re-include here (folded into another row by dedup, renamed by
        normalize) has this group's claim retracted; a document no group
        claims any more is deleted so it doesn't linger unreachable.
        """
        key_field = self._key_field(entity)
        collection = self._collection(entity)
        revisions = self.db[REVISIONS]
        written_ids = []
        for row in rows:
            row_id = row[key_field]
            written_ids.append(row_id)
            self._upsert_row(entity, row, collection, revisions)
        collection.update_many(
            {"groups": self.group, "_id": {"$nin": written_ids}},
            {"$pull": {"groups": self.group}},
        )
        collection.delete_many({"groups": {"$size": 0}})

    def write_models(self, entity: str, rows: Iterable[BaseModel]) -> None:
        # mode="json" so date/datetime fields serialize to strings - pymongo's
        # BSON encoder rejects a bare datetime.date (only datetime.datetime).
        # exclude_none=False (the default) so a field cleared to None reaches
        # write_rows and is $unset - dropping it here would leave the old
        # value in Mongo forever, since $set only ever touches keys present
        # in its payload.
        self.write_rows(entity, (prepared_row(row) for row in rows))

    def upsert_models(self, entity: str, rows: Iterable[BaseModel]) -> None:
        """Persist changed rows without redefining this group's full membership.

        Enrichment stages use this after an external request completes. Unlike
        write_models(), it never removes the group marker from untouched rows.
        """
        self.upsert_rows(entity, (prepared_row(model) for model in rows))

    def upsert_rows(self, entity: str, rows: Iterable[dict]) -> None:
        """Persist complete changed rows without retracting other group members."""
        collection = self._collection(entity)
        revisions = self.db[REVISIONS]
        for row in rows:
            self._upsert_row(entity, row, collection, revisions)

    def detach_row(self, entity: str, identifier: str, version: int | None) -> None:
        """Release a folded row only if it still has the version carried into its replacement."""
        collection = self._collection(entity)
        query = {"_id": identifier, "_version": version if version is not None else {"$exists": False}}
        if collection.update_one({**query, "groups": self.group}, {"$pull": {"groups": self.group}}).matched_count:
            collection.delete_one({**query, "groups": {"$size": 0}})

    def modify_model(self, entity: str, identifier: str, model: type[M], change: Callable[[M], None],
                     *, create: M | None = None, in_group: bool = False,
                     confirm: Callable[[M], bool] | None = None) -> M:
        """Apply an edit to the latest row and claim it for this group.

        Retry on a concurrent version change so cross-group edits do not
        replace unrelated enrichment with an earlier snapshot. A create seed
        lets the same edit run on a new row or on a concurrently inserted row.
        in_group requires the row to remain a member of this group.
        A false confirmation reverts only the version written by this edit.
        """
        collection = self._collection(entity)
        key_field = self._key_field(entity)
        query = {"_id": identifier}
        if in_group:
            query["groups"] = self.group
        for _ in range(MAX_MODEL_UPDATE_ATTEMPTS):
            before = collection.find_one(query)
            if before is None:
                if in_group or create is None:
                    raise PreparedRowMissing(f"{entity} {identifier} no longer exists in scope")
                current = create.model_copy(deep=True)
            else:
                current = model.model_validate(before)
            change(current)
            row = prepared_row(current)
            if row[key_field] != identifier:
                raise ValueError("a conditional edit cannot change the row's identity")
            if before is None:
                try:
                    collection.insert_one({
                        **{key: value for key, value in row.items() if value is not None},
                        "_id": identifier, "_version": 1, "groups": [self.group],
                    })
                except DuplicateKeyError:
                    continue
                version = 1
            else:
                version = self._upsert_row(entity, row, collection, self.db[REVISIONS],
                                           before=before, check_version=True, in_group=in_group)
                if version is None:
                    continue
            if confirm is None or confirm(current):
                return current
            self._revert_edit(entity, identifier, collection, before, row, version)
            raise PreparedWriteRejected(f"{entity} {identifier} no longer matches its inputs")
        raise PreparedWriteConflict(f"{entity} {identifier} kept changing; retry the stage")

    def _revert_edit(self, entity: str, identifier: str, collection, before: dict | None,
                     row: dict, version: int) -> None:
        query = {
            "_id": identifier,
            "_version": version,
            **{key: {"$exists": False} if value is None else {"$eq": value} for key, value in row.items()},
        }
        if before is None:
            removed = collection.delete_one({**query, "groups": [self.group]})
            if removed.deleted_count:
                return
        else:
            update: dict = {}
            if version != before.get("_version"):
                previous = {key: before[key] for key in row if key in before}
                update["$set"] = {**previous, "_version": version + 1}
                absent = {key for key, value in row.items() if key not in before and value is not None}
                if absent:
                    update["$unset"] = dict.fromkeys(absent, "")
            if self.group not in before.get("groups", []):
                update["$pull"] = {"groups": self.group}
            if not update or collection.update_one(query, update).matched_count:
                return
        raise PreparedWriteConflict(f"{entity} {identifier} changed before the edit could be reverted")

    def _upsert_row(self, entity: str, row: dict, collection, revisions, *,
                    before: dict | None = None, check_version: bool = False, in_group: bool = False) -> int | None:
        key_field = self._key_field(entity)
        row_id = row[key_field]
        if not check_version:
            before = collection.find_one({"_id": row_id})
        query = {"_id": row_id}
        if check_version:
            query["_version"] = before.get("_version", {"$exists": False})
        if in_group:
            query["groups"] = self.group
        before_content = {k: v for k, v in (before or {}).items() if k not in ("_id", "groups", "_version")}
        row_content = {k: v for k, v in row.items() if v is not None}
        content_changed = before is None or before_content != row_content
        if not content_changed and before is not None and "_version" in before:
            matched = collection.update_one(query, {"$addToSet": {"groups": self.group}}).matched_count
            return before["_version"] if matched else None
        new_version = (before or {}).get("_version", 0) + 1
        update: dict = {
            "$set": {**row_content, "_version": new_version},
            "$addToSet": {"groups": self.group},
        }
        unset_fields = {k for k, v in row.items() if v is None}
        if unset_fields:
            update["$unset"] = dict.fromkeys(unset_fields, "")
        result = collection.update_one(query, update, upsert=not check_version)
        if check_version and not result.matched_count:
            return None
        if content_changed and before is not None:
            revisions.insert_one(
                {
                    "entity_type": entity,
                    "entity_id": row_id,
                    "version": before.get("_version", 0),
                    "snapshot": before,
                    "replaced_by_group": self.group,
                    "replaced_at": datetime.now(UTC).isoformat(),
                }
            )
        return new_version
