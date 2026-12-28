"""Undo a Person fold using prepared rows or durable pre-merge snapshots.

The graph loses edge provenance during a fold, so reconstruction uses the
loader's extractors and the source rows. Registry-defined Person edges are
outgoing and can be recovered from those rows. Edges attributable to neither
source stay on the survivor. Manual overrides are reapplied after reconstruction.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from copy import deepcopy

from pymongo.database import Database
from pymongo.errors import DuplicateKeyError

from pauk.aliases import flatten_merges
from pauk.models import ExternalIdentifier, Person
from pauk.pipeline.membership import apply_membership
from pauk.pipeline.normalize import _merge_person
from pauk.storage.person_merge_sources import snapshots
from pauk.storage.prepared import MAX_MODEL_UPDATE_ATTEMPTS, REVISIONS, PreparedStore

from .client import _merge_duplicate_properties, chunked
from .extract import extract_node, extract_relationships, person_spec
from .mutations import RESERVED_FIELDS, MutationError, NotFound, normalize_fields, restore_node, snapshot_fields
from .overrides import (
    apply_overrides,
    claimed_relationships,
    github_with_folded_edits,
    tombstoned_ids,
    tombstoned_relationships,
)

logger = logging.getLogger(__name__)


class NothingToRebuild(MutationError):
    """The folded record cannot be put back: there is no row describing it."""


def _check_archived_aggregate(current: dict | None, sources: list[dict]) -> None:
    """Do not roll later enrichment back to an older source snapshot."""
    if current is None:
        return
    expected = Person.model_validate(sources[0])
    for row in sources[1:]:
        _merge_person(expected, Person.model_validate(row))
        if row.get("name_raw") and row["name_raw"] not in expected.name_variants:
            expected.name_variants.append(row["name_raw"])
    apply_membership(expected)
    actual = Person.model_validate(current)
    apply_membership(actual)
    before = expected.model_dump(mode="json")
    after = actual.model_dump(mode="json")
    for field, value in after.items():
        if field in {"processing", "merged_ids"}:
            continue
        original = before[field]
        equal = (all(item in original for item in value) and all(item in value for item in original)
                 if isinstance(value, list) else value == original)
        if not equal:
            raise NothingToRebuild(
                f"{current['id']} has changes in {field} beyond its pre-merge sources; "
                "reconcile the later changes before undoing this fold")
    known = set(expected.model_dump(by_alias=True)) | {"_id", "_version", "groups"}
    for field, value in current.items():
        if field not in known and value != sources[0].get(field):
            raise NothingToRebuild(f"{current['id']} has later changes in {field}; source reconciliation is required")


def _refresh_membership_row(row: dict) -> dict:
    person = Person.model_validate(row)
    apply_membership(person)
    fields = person.model_dump(mode="json")
    return {**row, **{key: fields[key] for key in (
        "is_itmo", "membership_status", "membership_policy", "membership_evidence"
    )}}


#: Edges of one person, keyed the way `extract_relationships` keys them.
Edges = dict[tuple[str, str, str, str], list[tuple[str, str, dict]]]


def _prepared_persons(db: Database, ids: list[str]) -> dict[str, dict]:
    """Read source rows across groups, falling back to pre-merge snapshots."""
    rows = {row["id"]: row for row in PreparedStore(db, group="").get_rows("persons", ids)}
    for person_id, versions in snapshots(db, set(ids) - rows.keys()).items():
        rows[person_id] = versions[0]
    return rows


def rebuildable(db: Database, ids: Iterable[str]) -> set[str]:
    """Which of these people still have a row to be rebuilt from.

    Live rows and durable pre-merge snapshots both support rebuilding.
    """
    return set(_prepared_persons(db, list(ids)))


def _folded_side(client, members: list[str]) -> tuple[str, str, dict]:
    """Verify the fold against the survivor's merged_ids, ignoring caller order.

    Returns:
        (duplicate_id, canonical_id, survivor properties).
    """
    if len(set(members)) != 2:
        raise MutationError("a fold is taken apart two records at a time")
    live = {node_id: client.fetch_node_properties("Person", node_id) for node_id in set(members)}
    present = sorted(node_id for node_id, props in live.items() if props is not None)
    if len(present) == 2:
        partial = [
            canonical_id
            for canonical_id in present
            if next(node_id for node_id in present if node_id != canonical_id)
            in (live[canonical_id].get("merged_ids") or [])
        ]
        if len(partial) != 1:
            raise MutationError("both records are in the graph; nothing was folded")
        canonical_id = partial[0]
        duplicate_id = next(node_id for node_id in present if node_id != canonical_id)
        return duplicate_id, canonical_id, live[canonical_id]
    if not present:
        raise NotFound(f"neither {' nor '.join(sorted(set(members)))} is a node any more")
    canonical_id = present[0]
    duplicate_id = next(node_id for node_id in live if node_id != canonical_id)
    canonical = live[canonical_id]
    if duplicate_id not in (canonical.get("merged_ids") or []):
        raise NotFound(f"Person {canonical_id} does not hold {duplicate_id}: "
                       "this is not the fold that happened")
    return duplicate_id, canonical_id, canonical


def _survivor_patch(node: dict, canonical_props: dict | None, duplicate_props: dict,
                    duplicate_id: str, swallowed: list[str]) -> dict:
    """Restore survivor fields affected by the duplicate, leaving other fields intact.

    Args:
        canonical_props: Survivor source properties. If absent, preserve field
            values because their origin cannot be established.
        swallowed: Aliases brought in by the duplicate, which leave with it.
    """
    patch = {}
    for name in duplicate_props if canonical_props is not None else ():
        if name in RESERVED_FIELDS or name == "merged_ids":
            continue
        restored = canonical_props.get(name)
        if node.get(name) != restored:
            patch[name] = restored
    returning = {duplicate_id, *swallowed}
    kept = [node_id for node_id in (node.get("merged_ids") or []) if node_id not in returning]
    if kept != (node.get("merged_ids") or []):
        patch["merged_ids"] = kept
    return patch


def _give_back(client, db: Database, node_id: str, props: dict, edges: Edges) -> int:
    """Recreate the person and source-declared edges, excluding manual tombstones.

    Returns the number of edges restored; missing targets are skipped as in publishing.
    """
    restored = snapshot_fields("Person", props)
    if client.fetch_node_properties("Person", node_id) is None:
        restore_node(client, "Person", node_id, restored)
    else:
        # A prior split may have stopped after recreating the node but before
        # removing the survivor's copied edges. Reapplying its source state is
        # safe and lets the same split finish.
        client.upsert_nodes_batch("Person", [(node_id, restored)])
    dropped = tombstoned_relationships(db)
    given_back = 0
    for (src_label, tgt_label, rel_type, match_field), rels in edges.items():
        kept = [rel for rel in rels
                if (src_label, rel_type, tgt_label, rel[0], rel[1]) not in dropped]
        for chunk in chunked(kept):
            given_back += client.upsert_relationships_batch(
                src_label, tgt_label, rel_type, chunk, match_field)
    return given_back


def _take_off(client, canonical_id: str, duplicate_edges: Edges, canonical_edges: Edges,
              protected: set[tuple] | None = None) -> int:
    """Remove edges declared only by the duplicate and return their count.

    Edges declared by both sources or neither source stay on the survivor.
    """
    removed = 0
    for key, rels in duplicate_edges.items():
        src_label, tgt_label, rel_type, match_field = key
        mine = {target for _src, target, _props in canonical_edges.get(key, ())}
        theirs = [target for _src, target, _props in rels if target not in mine]
        pairs = [(canonical_id, target) for target in dict.fromkeys(theirs)
                 if (src_label, rel_type, tgt_label, canonical_id, target) not in (protected or set())]
        for chunk in chunked(pairs):
            removed += client.delete_relationships_batch(
                src_label, tgt_label, rel_type, chunk, match_field)
    return removed


def _restore_corresponding(client, canonical_id: str, duplicate_edges: Edges, remaining_edges: Edges) -> None:
    """Rebuild shared-edge evidence rather than keeping the folded union."""
    key = ("Person", "Publication", "AUTHORED", "id")
    affected = {target for _src, target, _props in duplicate_edges.get(key, ())}
    flags: dict[str, bool | None] = {}
    sources: dict[str, list[dict]] = {}
    for _src, target, props in remaining_edges.get(key, ()):
        if target not in affected:
            continue
        sources.setdefault(target, []).append(props)
        value = props.get("is_corresponding")
        if value is not None:
            flags[target] = bool(flags.get(target) or value)
        else:
            flags.setdefault(target, None)
    rows = []
    for target, value in flags.items():
        evidence = sources[target]
        known = [props["institution_rors"] for props in evidence if props.get("institution_rors") is not None]
        properties = {
            "is_corresponding": value,
            "institution_rors": sorted({ror for rors in known for ror in rors}) if known else None,
        }
        # The first surviving source has the same scalar precedence as a fold.
        for name in ("position", "affiliation", "affiliation_source"):
            properties[name] = evidence[0].get(name)
        for name in ("institution_source_person_id", "institution_source_id"):
            owners = {props.get(name) for props in evidence}
            properties[name] = next(iter(owners)) if len(owners) == 1 else None
        rows.append((canonical_id, target, properties))
    for chunk in chunked(rows):
        client.set_relationship_properties_batch("Person", "Publication", "AUTHORED", chunk)


SPLIT_CHECKPOINTS = "person_split_checkpoints"


def _edge_checkpoint(edges: Edges) -> list[dict]:
    """Encode tuple-keyed extractor output as durable BSON-compatible rows."""
    return [{"key": list(key), "rels": [list(rel) for rel in rels]} for key, rels in edges.items()]


def _identifier_keys(row: dict) -> set[str]:
    keys = set()
    for identifier in row.get("identifiers") or []:
        try:
            keys.add(ExternalIdentifier.model_validate(identifier).normalized_key)
        except (TypeError, ValueError):
            continue
    for scheme, value in (("openalex", row.get("openalex_id")), ("orcid", row.get("orcid"))):
        if value:
            keys.add(f"{scheme}:{str(value).rstrip('/').rsplit('/', 1)[-1]}")
    if str(row.get("id", "")).startswith("A"):
        keys.add(f"openalex:{row['id']}")
    return keys


def _plan_reference_restore(db: Database, duplicate_row: dict, remaining: list[dict], canonical: str) -> dict:
    """Restore only source identities attributable exclusively to the returning row."""
    duplicate = duplicate_row["id"]
    exclusive = _identifier_keys(duplicate_row) - {key for row in remaining for key in _identifier_keys(row)}
    identities = []
    for key in sorted(exclusive):
        before = db.identity_keys.find_one({"_id": f"person:{key}"})
        if before is not None and before.get("entity_id") not in {canonical, duplicate}:
            raise NothingToRebuild(
                f"identity key {key} is now owned by {before.get('entity_id')}; reconciliation is required"
            )
        scheme, value = key.split(":", 1)
        after = {
            **(before or {"_id": f"person:{key}", "entity": "person", "scheme": scheme, "normalized_value": value}),
            "entity_id": duplicate,
        }
        identities.append({"before": before, "after": after})

    publications = list(db.publications.find({}))
    aliases = dict(
        flatten_merges(
            [(alias, row["id"]) for row in publications for alias in row.get("merged_ids") or []], label="Publication"
        )
    )

    def claims(row):
        return {
            (aliases.get(item["publication_id"], item["publication_id"]), item.get("position") or 0)
            for item in row.get("authored") or []
        }

    duplicate_claims = claims(duplicate_row)
    exclusive_claims = duplicate_claims - {claim for row in remaining for claim in claims(row)}

    def names(row):
        return {
            " ".join(str(name).casefold().split())
            for name in [row.get("name_raw"), *(row.get("name_variants") or [])]
            if name
        }

    exclusive_names = names(duplicate_row) - {name for row in remaining for name in names(row)}
    updates = []
    for publication in publications:
        for field in ("source_records", "versions"):
            before = publication.get(field)
            if not isinstance(before, list):
                continue
            after = deepcopy(before)
            for record in after:
                source = record.get("source") or "openalex"
                for author in record.get("authors") or []:
                    if author.get("person_id") != canonical:
                        continue
                    keys = _identifier_keys(author)
                    if source_id := author.get("source_author_id"):
                        keys.add(f"{source}:{str(source_id).rstrip('/').rsplit('/', 1)[-1]}")
                    occurrence = (aliases.get(publication["id"], publication["id"]), author.get("position") or 0)
                    name_match = (
                        occurrence in duplicate_claims
                        and " ".join(str(author.get("name") or "").casefold().split()) in exclusive_names
                    )
                    if keys & exclusive or not keys and (occurrence in exclusive_claims or name_match):
                        author["person_id"] = duplicate
            if after != before:
                updates.append({"id": publication["_id"], "field": field, "before": before, "after": after})
    return {"identities": identities, "publications": updates}


def _check_reference_restore(db: Database, references: dict) -> None:
    for change in references["identities"]:
        current = db.identity_keys.find_one({"_id": change["after"]["_id"]})
        if current != change["before"] and current != change["after"]:
            raise NothingToRebuild("person identity ownership changed since its split checkpoint")
    for change in references["publications"]:
        current = db.publications.find_one({"_id": change["id"]})
        if current is None or (
            current.get(change["field"]) != change["before"] and current.get(change["field"]) != change["after"]
        ):
            raise NothingToRebuild("publication author sources changed since the person split checkpoint")


class _ReferenceFieldCAS:
    """Add source-field predicates while retaining prepared-store versioning."""

    def __init__(self, collection, expected: dict):
        self.collection = collection
        self.expected = expected

    def update_one(self, query: dict, update: dict, **kwargs):
        return self.collection.update_one({**query, **self.expected}, update, **kwargs)


def _restore_publication_references(db: Database, changes: list[dict]) -> None:
    identifier = changes[0]["id"]
    for _attempt in range(MAX_MODEL_UPDATE_ATTEMPTS):
        before = db.publications.find_one({"_id": identifier})
        if before is None or any(before.get(change["field"]) not in (change["before"], change["after"])
                                 for change in changes):
            raise NothingToRebuild("publication author sources changed during the person split")
        updated = {change["field"]: change["after"] for change in changes}
        if all(before.get(field) == value for field, value in updated.items()):
            return
        groups = before.get("groups") or []
        if not groups:
            raise NothingToRebuild("publication has no prepared source group for reference restoration")
        row = {key: value for key, value in before.items()
               if key not in {"_id", "_version", "groups"} and value is not None}
        row.update(updated)
        expected = {change["field"]: before[change["field"]] for change in changes}
        collection = _ReferenceFieldCAS(db.publications, expected)
        if PreparedStore(db, groups[0])._upsert_row(
            "publications", row, collection, db[REVISIONS], before=before, check_version=True,
        ):
            return
    raise NothingToRebuild("publication author sources changed during the person split; retry the checkpoint")


def _apply_reference_restore(db: Database, references: dict) -> None:
    for change in references["identities"]:
        before, after = change["before"], change["after"]
        if before is None:
            try:
                db.identity_keys.insert_one(after)
            except DuplicateKeyError:
                if db.identity_keys.find_one({"_id": after["_id"]}) != after:
                    raise NothingToRebuild("person identity ownership changed during its split") from None
            continue
        result = db.identity_keys.update_one(
            {"_id": before["_id"], "entity_id": {"$in": [before["entity_id"], after["entity_id"]]}},
            {"$set": {"entity_id": after["entity_id"]}},
        )
        if result.matched_count != 1:
            raise NothingToRebuild("person identity ownership changed during its split")
    publications: dict[object, list[dict]] = {}
    for change in references["publications"]:
        publications.setdefault(change["id"], []).append(change)
    for changes in publications.values():
        _restore_publication_references(db, changes)


def _check_split_prepared(db: Database, plan: dict) -> None:
    """A retry may observe our own partial writes, but never replace newer facts."""
    def content(row):
        return None if row is None else {key: value for key, value in row.items()
                                         if key not in {"_id", "_version", "groups"} and value is not None}

    before = {row["id"]: content(row) for row in plan["prepared_before"]}
    restored = {row["id"]: content(row) for _groups, row in plan["prepared_updates"]}
    for identifier in plan["person_ids"]:
        current = content(db.persons.find_one({"id": identifier}))
        if current != before.get(identifier) and current != restored.get(identifier, before.get(identifier)):
            raise NothingToRebuild(
                f"prepared person {identifier} changed since its split checkpoint; reconciliation is required")


def _field_token(value: object) -> str:
    return json.dumps(value, sort_keys=True, default=str)


def _check_split_graph(db: Database, plan: dict, canonical: dict, duplicate: dict | None) -> None:
    """Do not replace newer graph edits, but allow already-reapplied manual values."""
    for identifier, current, desired, before in (
        (plan["canonical"], canonical, plan["patch"], plan["survivor_before"]),
        (plan["duplicate"], duplicate, plan["duplicate_props"], {}),
    ):
        if current is None:
            continue
        override = db.graph_overrides.find_one({"_id": f"node:Person:{identifier}", "active": True}) or {}
        manual = normalize_fields("Person", override.get("fields") or {}, from_snapshot=True)
        for field, value in desired.items():
            if field in RESERVED_FIELDS or field == "merged_ids":
                continue
            allowed = {_field_token(value)}
            if field in before:
                allowed.add(before[field])
            if field in manual:
                allowed.add(_field_token(manual[field]))
            if _field_token(current.get(field)) not in allowed:
                raise NothingToRebuild(f"Person {identifier}.{field} changed since its split checkpoint")


def _resume_split(client, db: Database, plan: dict) -> dict[str, int | str]:
    """Replay the saved reconstruction; dropping the alias is the commit point."""
    required = {"canonical", "duplicate", "patch", "complete", "folded_ids", "prepared_before",
                "person_ids", "prepared_updates", "references", "duplicate_props", "duplicate_edges", "canonical_edges",
                "survivor_before"}
    if not required <= plan.keys():
        raise NothingToRebuild("incomplete split checkpoint; reconcile its saved reconstruction before retrying")
    canonical_id, duplicate_id = plan["canonical"], plan["duplicate"]
    canonical = client.fetch_node_properties("Person", canonical_id)
    duplicate = client.fetch_node_properties("Person", duplicate_id)
    if canonical is None:
        raise NotFound(f"Person {canonical_id} disappeared during its split")
    if duplicate_id not in (canonical.get("merged_ids") or []):
        if duplicate is None or "result" not in plan:
            raise NothingToRebuild("split checkpoint no longer matches the graph; reconciliation is required")
        if not plan.get("completed"):
            db[SPLIT_CHECKPOINTS].update_one({"_id": plan["_id"]}, {"$set": {"completed": True}})
        return plan["result"]
    if set(canonical.get("merged_ids") or []) != set(plan["folded_ids"]):
        raise NothingToRebuild("person fold changed since its split checkpoint; reconciliation is required")
    deleted = tombstoned_ids(db, "Person") & {duplicate_id, canonical_id}
    if deleted:
        raise NothingToRebuild(f"{', '.join(sorted(deleted))} was deleted by hand during its split")

    _check_split_prepared(db, plan)
    _check_reference_restore(db, plan["references"])
    _check_split_graph(db, plan, canonical, duplicate)
    duplicate_edges = {tuple(row["key"]): [tuple(rel) for rel in row["rels"]]
                       for row in plan["duplicate_edges"]}
    canonical_edges = {tuple(row["key"]): [tuple(rel) for rel in row["rels"]]
                       for row in plan["canonical_edges"]}
    for groups, row in plan["prepared_updates"]:
        for group in groups:
            PreparedStore(db, group).upsert_rows("persons", [row])
    _apply_reference_restore(db, plan["references"])
    given_back = _give_back(client, db, duplicate_id, plan["duplicate_props"], duplicate_edges)
    taken_off = (_take_off(client, canonical_id, duplicate_edges, canonical_edges, claimed_relationships(db))
                 if plan["complete"] else 0)
    if plan["complete"]:
        _restore_corresponding(client, canonical_id, duplicate_edges, canonical_edges)
    source_patch = {key: value for key, value in plan["patch"].items() if key != "merged_ids"}
    if source_patch:
        client.upsert_nodes_batch("Person", [(canonical_id, source_patch)])
    document_ids = [f"node:Person:{identifier}" for identifier in (canonical_id, duplicate_id)]
    document_ids.extend(row["_id"] for row in db.graph_overrides.find({
        "active": True, "kind": "rel", "$or": [
            {"src_label": "Person", "src_id": {"$in": [canonical_id, duplicate_id]}},
            {"tgt_label": "Person", "target_id": {"$in": [canonical_id, duplicate_id]}},
        ],
    }))
    for document_id in document_ids:
        restored = None
        if document_id == document_ids[0]:
            restored = plan.get("canonical_props")
        elif document_id == document_ids[1]:
            restored = plan["duplicate_props"]
        summary = apply_overrides(client, db, document_id=document_id, restored_person=restored)
        if summary["overrides_missing"]:
            raise MutationError(f"override {document_id} could not be restored; the split remains pending")
    result = {"duplicate": duplicate_id, "canonical": canonical_id,
              "given_back": given_back, "taken_off": taken_off}
    # Save the result before the commit point, including for a lost graph reply.
    db[SPLIT_CHECKPOINTS].update_one({"_id": plan["_id"]}, {"$set": {"result": result}})
    client.upsert_nodes_batch("Person", [(canonical_id, {"merged_ids": plan["patch"]["merged_ids"]})])
    db[SPLIT_CHECKPOINTS].update_one({"_id": plan["_id"]}, {"$set": {"completed": True}})
    logger.info("split %s back out of %s: %d edge(s) given back, %d taken off",
                duplicate_id, canonical_id, given_back, taken_off)
    return result


def split_person(client, db: Database, members: list[str]) -> dict[str, int | str]:
    """Undo one merge: give the folded person back their node and their work.

    Args:
        client: Graph client; pass the audited one so the rebuild is
            recorded like every other change.
        db: Mongo database, holding the prepared rows this is rebuilt from
            and the manual decisions reapplied at the end.
        members: The two ids the answer was about.

    Returns:
        Which id came back, which one it came out of, and how many edges
        were given back and taken off.

    Raises:
        NotFound: Neither id is a node any more, or the surviving node does
            not name the other among its `merged_ids`.
        NothingToRebuild: No independent source rows or pre-merge snapshots
            remain, or the person was deleted by hand afterwards.
        MutationError: Nothing was folded: both ids are live nodes.
    """
    if len(set(members)) != 2:
        raise MutationError("a fold is taken apart two records at a time")
    checkpoint_id = ":".join(sorted(set(members)))
    checkpoint = db[SPLIT_CHECKPOINTS].find_one({"_id": checkpoint_id})
    if checkpoint is not None:
        if not checkpoint.get("completed"):
            return _resume_split(client, db, checkpoint)
        current = client.fetch_node_properties("Person", checkpoint["canonical"])
        returning = client.fetch_node_properties("Person", checkpoint["duplicate"])
        if (current is not None and returning is not None
                and checkpoint["duplicate"] not in (current.get("merged_ids") or [])
                and checkpoint["canonical"] not in (returning.get("merged_ids") or [])):
            return checkpoint["result"]
    duplicate_id, canonical_id, canonical = _folded_side(client, members)
    ids = [duplicate_id, canonical_id, *(canonical.get("merged_ids") or [])]
    live = {row["id"]: row for row in PreparedStore(db, group="").get_rows("persons", ids)}
    archives = snapshots(db, ids)
    rows = dict(live)
    used_archive = False
    for person_id, versions in archives.items():
        if person_id not in rows:
            allowed = set(canonical.get("merged_ids") or []) - {person_id}
            compatible = next((row for row in versions if set(row.get("merged_ids") or []) <= allowed), None)
            if compatible is not None:
                rows[person_id] = compatible
            used_archive = True
    duplicate_row = rows.get(duplicate_id)
    if duplicate_row is None:
        raise NothingToRebuild(
            f"{duplicate_id} has no prepared row: nothing to rebuild the record from")
    if duplicate_id in tombstoned_ids(db, "Person"):
        raise NothingToRebuild(
            f"{duplicate_id} was deleted by hand; undoing the fold would only "
            "bring back a record the next publish deletes again")

    duplicate_spec = person_spec(duplicate_row)
    _labels, (node_id, duplicate_props) = extract_node(duplicate_row, duplicate_spec)
    duplicate_edges = extract_relationships(duplicate_row, duplicate_spec)

    returning = {duplicate_id, *(duplicate_row.get("merged_ids") or [])}
    remaining = {canonical_id, *(canonical.get("merged_ids") or [])} - returning
    for person_id in remaining:
        row = rows.get(person_id)
        if row is not None and not {person_id, *(row.get("merged_ids") or [])} <= remaining:
            replacement = next(
                (version for version in archives.get(person_id, [])
                 if {person_id, *(version.get("merged_ids") or [])} <= remaining), None,
            )
            if replacement is not None:
                rows[person_id] = replacement
                used_archive = True
    sources = []
    covered: set[str] = set()
    for person_id in [canonical_id, *sorted(remaining - {canonical_id})]:
        row = rows.get(person_id)
        if row is None or person_id in covered:
            continue
        coverage = {person_id, *(row.get("merged_ids") or [])}
        if not coverage <= remaining:
            raise NothingToRebuild(
                f"{person_id} already aggregates the returning record in prepared data; "
                "independent source rows are required before undoing this fold")
        sources.append(row)
        covered.update(coverage)

    complete = remaining <= covered
    if used_archive and not complete:
        raise NothingToRebuild("independent source rows for all remaining people are required to restore prepared data")
    if used_archive:
        _check_archived_aggregate(live.get(canonical_id), [*sources, duplicate_row])
    source_rows = {row["id"]: row for row in [*sources, duplicate_row]}
    sources = [_refresh_membership_row(row) for row in sources]
    duplicate_row = _refresh_membership_row(duplicate_row)
    duplicate_spec = person_spec(duplicate_row)
    _labels, (node_id, duplicate_props) = extract_node(duplicate_row, duplicate_spec)
    duplicate_edges = extract_relationships(duplicate_row, duplicate_spec)
    canonical_row = next((row for row in sources if row["id"] == canonical_id), None)
    canonical_props: dict | None = None
    canonical_edges: Edges = {}
    if canonical_row is not None:
        canonical_spec = person_spec(canonical_row)
        _labels, (_id, canonical_props) = extract_node(canonical_row, canonical_spec)
        canonical_edges = extract_relationships(canonical_row, canonical_spec)
    else:
        # No row to restore the fields from, but `merged_ids` must let go.
        logger.warning("Person %s has no prepared row; only its merged_ids is corrected",
                       canonical_id)

    # Undoing one member must not retract facts supplied by another member
    # which remains folded. Missing source rows are not evidence of false.
    for row in sources:
        if row["id"] == canonical_id:
            continue
        spec = person_spec(row)
        _labels, (_id, props) = extract_node(row, spec)
        if canonical_props is not None:
            canonical_props.update(_merge_duplicate_properties("Person", canonical_props, props))
        for key, rels in extract_relationships(row, spec).items():
            canonical_edges.setdefault(key, []).extend(rels)
    if not complete:
        canonical_props = None
        logger.warning("Person %s has missing source rows; aggregate fields and edges are retained", canonical_id)

    publication_aliases = client.fetch_merged_id_map("Publication")
    authored_key = ("Person", "Publication", "AUTHORED", "id")
    for edges in (duplicate_edges, canonical_edges):
        if authored_key in edges:
            edges[authored_key] = [
                (src, publication_aliases.get(target, target), props)
                for src, target, props in edges[authored_key]
            ]

    patch = _survivor_patch(canonical, canonical_props, duplicate_props,
                            duplicate_id, duplicate_row.get("merged_ids") or [])
    if canonical_props is not None and patch["merged_ids"]:
        patch.update(github_with_folded_edits(db, patch["merged_ids"], canonical_props))
    prepared_updates = []
    if used_archive:
        survivor = Person.model_validate(canonical_row)
        for row in sources:
            if row["id"] != canonical_id:
                _merge_person(survivor, Person.model_validate(row))
                if row.get("name_raw") and row["name_raw"] not in survivor.name_variants:
                    survivor.name_variants.append(row["name_raw"])
        survivor.merged_ids = [identifier for identifier in (canonical.get("merged_ids") or [])
                               if identifier not in returning]
        apply_membership(survivor)
        for row, restored in (
            (canonical_row, survivor.model_dump(mode="json", by_alias=True)),
            (duplicate_row, Person.model_validate(duplicate_row).model_dump(mode="json", by_alias=True)),
        ):
            current = db.persons.find_one({"id": row["id"]}) or {}
            content = {
                key: value for key, value in source_rows[row["id"]].items()
                if key not in {"_id", "_version", "groups"}
            }
            archived_groups = next(
                (version.get("groups") or [] for version in archives.get(row["id"], [])
                 if {key: value for key, value in version.items() if key not in {"_id", "_version", "groups"}} == content),
                [],
            )
            groups = list(dict.fromkeys([
                *(current.get("groups") or []), *(row.get("groups") or []), *archived_groups,
            ]))
            if not groups:
                raise NothingToRebuild(f"{row['id']} has no source group for restoring prepared data")
            prepared_updates.append((groups, content | restored))
    plan = {
        "_id": checkpoint_id, "duplicate": duplicate_id, "canonical": canonical_id,
        "duplicate_props": duplicate_props, "patch": patch, "complete": complete,
        "canonical_props": ({key: canonical_props.get(key) for key in ("github", "github_accounts")}
                            | {"merged_ids": patch["merged_ids"]}) if canonical_props is not None else None,
        "duplicate_edges": _edge_checkpoint(duplicate_edges),
        "canonical_edges": _edge_checkpoint(canonical_edges),
        "prepared_updates": prepared_updates, "prepared_before": list(live.values()),
        "person_ids": ids, "folded_ids": canonical.get("merged_ids") or [], "completed": False,
        "references": _plan_reference_restore(db, duplicate_row, sources, canonical_id),
        "survivor_before": {key: _field_token(canonical.get(key)) for key in patch if key != "merged_ids"},
    }
    # Reconstruction must survive even a partially restored Mongo aggregate.
    # A retry uses this validated plan instead of inferring sources again.
    db[SPLIT_CHECKPOINTS].replace_one({"_id": checkpoint_id}, plan, upsert=True)
    return _resume_split(client, db, plan)
