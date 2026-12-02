from __future__ import annotations

from datetime import date
from uuid import uuid4

from pymongo.errors import DuplicateKeyError

from pauk.aliases import flatten_merges
from pauk.models import ExternalIdentifier, Person, Publication
from pauk.models.identity import normalize_external_value
from pauk.storage.person_identity import trusted_openalex_orcids

from .contracts import IncomingAuthor, IncomingPublication


class IdentityConflict(RuntimeError):
    """Two exact identifiers point at different canonical entities."""

    def __init__(
        self, message: str, *, owners: set[str] | None = None, identifiers: list[ExternalIdentifier] | None = None
    ) -> None:
        super().__init__(message)
        self.owners = frozenset(owners or ())
        self.identifiers = tuple(identifiers or ())


class IdentityStore:
    COLLECTION = "identity_keys"

    def __init__(self, db) -> None:
        self.collection = db[self.COLLECTION]

    @staticmethod
    def document_id(entity: str, normalized_key: str) -> str:
        return f"{entity}:{normalized_key}"

    def lookup(self, entity: str, normalized_key: str) -> str | None:
        row = self.collection.find_one({"_id": self.document_id(entity, normalized_key)}, {"entity_id": 1})
        return row.get("entity_id") if row else None

    def claim(self, entity: str, identifier: ExternalIdentifier, entity_id: str) -> str:
        key = self.document_id(entity, identifier.normalized_key)
        try:
            self.collection.insert_one(
                {
                    "_id": key,
                    "entity": entity,
                    "scheme": identifier.scheme,
                    "normalized_value": identifier.value,
                    "entity_id": entity_id,
                }
            )
            return entity_id
        except DuplicateKeyError:
            owner = self.lookup(entity, identifier.normalized_key)
            if owner is None:
                raise
            return owner

    def reassign_if_owner(
        self,
        entity: str,
        identifier: ExternalIdentifier,
        old_owner: str,
        new_owner: str,
    ) -> bool:
        """Repair a provisional claim only while it still has our UUID owner."""
        result = self.collection.update_one(
            {
                "_id": self.document_id(entity, identifier.normalized_key),
                "entity_id": old_owner,
            },
            {"$set": {"entity_id": new_owner}},
        )
        return result.matched_count == 1


class IdentityResolver:
    def __init__(self, db) -> None:
        self.db = db
        self.keys = IdentityStore(db)
        self._legacy_publications_by_doi: dict[str, list[dict]] | None = None
        self._trusted_legacy_orcids: dict[str, str | None] | None = None
        self._aliases: dict[str, dict[str, str]] = {}

    def validate_aliases(self) -> None:
        """Reject cycles and competing survivors before any identity claims."""
        for entity in ("publication", "person"):
            self.canonical_id(entity, None)

    def canonical_id(self, entity: str, entity_id: str | None) -> str | None:
        """Validate durable merge chains before trusting an old exact-key owner."""
        if entity not in self._aliases:
            rows = self.db[f"{entity}s"].find({}, {"id": 1, "merged_ids": 1})
            self._aliases[entity] = dict(
                flatten_merges(
                    [(alias, row["id"]) for row in rows if row.get("id") for alias in row.get("merged_ids") or []],
                    label=entity,
                )
            )
        return self._aliases[entity].get(entity_id, entity_id)

    def _lookup(self, entity: str, normalized_key: str) -> str | None:
        return self.canonical_id(entity, self.keys.lookup(entity, normalized_key))

    def _claim(self, entity: str, identifier: ExternalIdentifier, entity_id: str) -> str:
        return self.canonical_id(entity, self.keys.claim(entity, identifier, entity_id))

    @staticmethod
    def _new_id(prefix: str) -> str:
        return f"{prefix}_{uuid4()}"

    def _publication_by_source(self, incoming: IncomingPublication) -> str | None:
        rows = self.db.publications.find(
            {
                "$or": [
                    {"source_keys": incoming.record_key},
                    {"source_records.key": incoming.record_key},
                    {"identifiers.normalized_key": incoming.record_key},
                    {"openalex_url": incoming.source_url}
                    if incoming.source == "openalex" and incoming.source_url
                    else {"_id": None},
                    {"id": incoming.source_id} if incoming.source == "openalex" else {"_id": None},
                    {"merged_ids": incoming.source_id} if incoming.source == "openalex" else {"_id": None},
                ]
            },
            {"id": 1},
        )
        owners = {self.canonical_id("publication", row["id"]) for row in rows}
        if len(owners) > 1:
            raise IdentityConflict(f"{incoming.record_key} has competing owners: {sorted(owners)}")
        return next(iter(owners), None)

    def _publication_by_doi(self, doi: str | None) -> str | None:
        if not doi:
            return None
        normalized = normalize_external_value("doi", doi)
        # Compatibility rows are indexed once per normalization run. After
        # migration every DOI lookup is served by identity_keys and this map
        # stays empty; a batch of new DOI values no longer scans Mongo once
        # per work.
        if self._legacy_publications_by_doi is None:
            self._legacy_publications_by_doi = {}
            legacy_rows = self.db.publications.find(
                {
                    "doi": {"$ne": None},
                    "$or": [
                        {"schema_version": {"$exists": False}},
                        {"schema_version": {"$lt": 2}},
                    ],
                },
                {
                    "id": 1,
                    "doi": 1,
                    "merged_ids": 1,
                    "type": 1,
                    "publication_date": 1,
                    "year": 1,
                    "title": 1,
                    "journal": 1,
                    "abstract": 1,
                    "pdf_urls": 1,
                },
            )
            for legacy in legacy_rows:
                key = normalize_external_value("doi", legacy.get("doi") or "")
                if key:
                    self._legacy_publications_by_doi.setdefault(key, []).append(legacy)
        rows = self._legacy_publications_by_doi.get(normalized, [])
        if not rows:
            return None
        ids = {row.get("id") for row in rows}

        def rank(row: dict) -> tuple:
            publication_type = str(row.get("type") or "").casefold()
            type_rank = 0 if publication_type == "article" else 2 if publication_type == "preprint" else 1
            try:
                published = date.fromisoformat(str(row.get("publication_date"))).toordinal()
            except ValueError:
                published = 0
            completeness = -sum(
                bool(row.get(field))
                for field in (
                    "title",
                    "journal",
                    "publication_date",
                    "abstract",
                    "pdf_urls",
                )
            )
            return (
                0 if (ids - {row.get("id")}).intersection(row.get("merged_ids") or []) else 1,
                type_rank,
                -published,
                -(row.get("year") or 0),
                completeness,
                str(row.get("id")),
            )

        return self.canonical_id("publication", min(rows, key=rank).get("id"))

    def publication_id(self, incoming: IncomingPublication, *, legacy: bool = False) -> str:
        source_identifier = ExternalIdentifier(
            scheme=incoming.source,
            value=incoming.source_id,
            normalized_key=incoming.record_key,
            url=incoming.source_url,
        )
        source_owner = self._lookup("publication", incoming.record_key)
        source_owner = source_owner or self._publication_by_source(incoming)
        doi_identifier = ExternalIdentifier(scheme="doi", value=incoming.doi) if incoming.doi else None
        doi_owner = self._lookup("publication", doi_identifier.normalized_key) if doi_identifier else None
        doi_owner = doi_owner or self._publication_by_doi(incoming.doi)
        if source_owner and doi_owner and source_owner != doi_owner:
            raise IdentityConflict(f"{incoming.record_key} belongs to {source_owner}, but DOI belongs to {doi_owner}")
        candidate_id = (
            source_owner
            or doi_owner
            or (incoming.source_id if legacy and incoming.source == "openalex" else self._new_id("pub"))
        )

        # When the source key is already known it is authoritative. Otherwise
        # claim the DOI first, so concurrent ingestion of two different source
        # records with the same DOI converges before either source key is
        # attached to a newly generated UUID.
        if source_owner:
            claimed_source = self._claim("publication", source_identifier, source_owner)
            if claimed_source != source_owner:
                raise IdentityConflict(f"{incoming.record_key} is already owned by {claimed_source}")
            entity_id = source_owner
        elif doi_identifier:
            entity_id = self._claim("publication", doi_identifier, candidate_id)
            claimed_source = self._claim("publication", source_identifier, entity_id)
            if claimed_source != entity_id:
                # A concurrent normalization of this exact source record won
                # after our provisional DOI claim. The UUID is not persisted,
                # so conditionally transfer only that provisional claim.
                if (
                    entity_id != candidate_id
                    or doi_owner
                    or not self.keys.reassign_if_owner("publication", doi_identifier, entity_id, claimed_source)
                ):
                    raise IdentityConflict(f"{incoming.record_key} is already owned by {claimed_source}")
                entity_id = claimed_source
        else:
            entity_id = self._claim("publication", source_identifier, candidate_id)

        if doi_identifier:
            claimed_doi = self._claim("publication", doi_identifier, entity_id)
            if claimed_doi != entity_id:
                raise IdentityConflict(f"DOI {doi_identifier.value} is already owned by {claimed_doi}")
        return entity_id

    def _person_by_identifier(self, identifier: ExternalIdentifier) -> str | None:
        row = self.db.persons.find_one(
            {"identifiers.normalized_key": identifier.normalized_key},
            {"id": 1},
        )
        if row:
            return self.canonical_id("person", row.get("id"))
        if identifier.scheme == "openalex":
            row = self.db.persons.find_one(
                {
                    "$or": [
                        {"openalex_id": identifier.value},
                        {"id": identifier.value},
                        {"merged_ids": identifier.value},
                    ]
                },
                {"id": 1},
            )
            return self.canonical_id("person", row.get("id")) if row else None
        if identifier.scheme != "orcid":
            return None
        fallback = self.db.persons.find_one(
            {"id": f"orcid_{identifier.value}"},
            {"id": 1},
        )
        if fallback:
            return self.canonical_id("person", fallback.get("id"))
        if self._trusted_legacy_orcids is None:
            self._trusted_legacy_orcids = trusted_openalex_orcids(self.db)
        author_ids = sorted(
            author_id for author_id, orcid in self._trusted_legacy_orcids.items() if orcid == identifier.value
        )
        if not author_ids:
            return None
        legacy = self.db.persons.find_one(
            {
                "$and": [
                    {
                        "$or": [
                            {"schema_version": {"$exists": False}},
                            {"schema_version": {"$lt": 2}},
                        ]
                    },
                    {
                        "$or": [
                            {"id": {"$in": author_ids}},
                            {"openalex_id": {"$in": author_ids}},
                        ]
                    },
                ]
            },
            {"id": 1},
            sort=[("id", 1)],
        )
        return self.canonical_id("person", legacy.get("id")) if legacy else None

    def person_id(self, incoming: IncomingAuthor, source: str, record_key: str, *, legacy: bool = False) -> str:
        identifiers = [identifier for identifier in incoming.identifiers if identifier.scheme != "occurrence"]
        if incoming.source_author_id and not any(item.scheme == source for item in identifiers):
            identifiers.append(
                ExternalIdentifier(
                    scheme=source,
                    value=incoming.source_author_id,
                )
            )
        if incoming.orcid and not any(item.scheme == "orcid" for item in identifiers):
            identifiers.append(ExternalIdentifier(scheme="orcid", value=incoming.orcid))
        occurrence = ExternalIdentifier(
            scheme="occurrence",
            value=f"{record_key}:{incoming.position}",
        )
        occurrence_owner = self._lookup("person", occurrence.normalized_key) or self._person_by_identifier(occurrence)
        identifiers = sorted(
            {item.normalized_key: item for item in identifiers}.values(),
            key=lambda item: (
                0 if item.scheme == "orcid" else 1 if item.scheme == source else 2,
                item.normalized_key,
            ),
        )
        stable_owners = {
            owner
            for identifier in identifiers
            if (owner := self._lookup("person", identifier.normalized_key) or self._person_by_identifier(identifier))
        }
        if len(stable_owners) > 1:
            incoming.identifiers = identifiers
            raise IdentityConflict(
                f"author identifiers point at different people: {sorted(stable_owners)}",
                owners=stable_owners,
                identifiers=identifiers,
            )
        stable_owner = next(iter(stable_owners), None)
        if stable_owner and occurrence_owner and occurrence_owner != stable_owner:
            if not self.keys.reassign_if_owner("person", occurrence, occurrence_owner, stable_owner):
                occurrence_owner = self._lookup("person", occurrence.normalized_key)
                if occurrence_owner != stable_owner:
                    raise IdentityConflict(
                        f"author occurrence is already owned by {occurrence_owner}",
                        owners={stable_owner, occurrence_owner} - {None},
                        identifiers=[*identifiers, occurrence],
                    )
            else:
                occurrence_owner = stable_owner
        if (not identifiers or occurrence_owner) and not any(
            item.normalized_key == occurrence.normalized_key for item in identifiers
        ):
            identifiers.append(occurrence)
        identifiers = sorted(
            {item.normalized_key: item for item in identifiers}.values(),
            key=lambda item: (
                0 if item.scheme == "orcid" else 1 if item.scheme == source else 2,
                item.normalized_key,
            ),
        )
        owners = stable_owners or ({occurrence_owner} if occurrence_owner else set())
        provisional = not owners and not legacy
        if owners:
            entity_id = next(iter(owners))
        elif legacy:
            if incoming.source_author_id:
                entity_id = incoming.source_author_id
            elif incoming.orcid:
                entity_id = f"orcid_{incoming.orcid}"
            else:
                # Old raw rows preserve their deterministic compatibility id;
                # v2 rows below deliberately never key people by name.
                from hashlib import sha1

                name = " ".join((incoming.name or "").split())
                entity_id = f"name_{sha1(name.casefold().encode()).hexdigest()[:12]}"
        else:
            entity_id = self._new_id("per")
        # The orchestrator stores the exact identifiers used to resolve this
        # occurrence on both Person and PublicationSourceRecord. Keeping the
        # resolver as the single constructor prevents adapters from having
        # subtly different identity behaviour.
        incoming.identifiers = identifiers
        claimed_identifiers: list[ExternalIdentifier] = []
        for identifier in identifiers:
            owner = self._claim("person", identifier, entity_id)
            if owner != entity_id:
                if not provisional or not all(
                    self.keys.reassign_if_owner("person", claimed, entity_id, owner) for claimed in claimed_identifiers
                ):
                    raise IdentityConflict(
                        f"author identifier {identifier.normalized_key} is already owned by {owner}"
                    )
                entity_id = owner
                provisional = False
            claimed_identifiers.append(identifier)
        return entity_id

    def person_occurrence_id(
        self,
        incoming: IncomingAuthor,
        record_key: str,
    ) -> str:
        """Quarantine one conflicted author occurrence without stopping its batch."""
        occurrence = ExternalIdentifier(
            scheme="occurrence",
            value=f"{record_key}:{incoming.position}",
        )
        entity_id = (
            self._lookup("person", occurrence.normalized_key)
            or self._person_by_identifier(occurrence)
            or self._new_id("per")
        )
        owner = self._claim("person", occurrence, entity_id)
        incoming.identifiers = [occurrence]
        return owner

    def publication(self, entity_id: str) -> Publication | None:
        row = self.db.publications.find_one({"id": entity_id}, {"_id": False, "groups": False, "_version": False})
        return Publication.model_validate(row) if row else None

    def person(self, entity_id: str) -> Person | None:
        row = self.db.persons.find_one({"id": entity_id}, {"_id": False, "groups": False, "_version": False})
        return Person.model_validate(row) if row else None
