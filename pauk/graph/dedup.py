"""Deduplicate all published groups using the pipeline's merge rules.

Group-scoped dedup cannot compare records collected in separate groups.
Survivors retain merged_ids so later publishing can reapply graph-only folds.
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from datetime import date

from pydantic import ValidationError
from pymongo.database import Database

from pauk.aliases import MergeAliasConflict, flatten_merges
from pauk.graph.person_resolution import DEFAULT_POLICY, MODEL_FEATURES, ResolverPolicy, _normalize_orcid
from pauk.graph.person_resolution_model import LogisticModel, load_logistic_model
from pauk.jobs.locks import held
from pauk.jobs.models import GRAPH
from pauk.models import Authorship, ExternalIdentifier, Person
from pauk.pipeline.membership import POLICY_VERSION
from pauk.pipeline.normalize import _merge_person
from pauk.pipeline.person_identity import (
    missing_external_profile,
    missing_openalex_profile,
    person_openalex_ids,
    trusted_person_orcid,
)
from pauk.pipeline.person_resolution import ResolutionModels
from pauk.pipeline.person_resolution_planner import plan_person_merges_resolved
from pauk.pipeline.publication_identity import publication_details_with_versions
from pauk.pipeline.stages.author_names import RussianNamesCatalog, catalog_path
from pauk.pipeline.stages.dedup import (
    PLACEHOLDER_TITLES,
    _grouped,
    _norm,
    _norm_doi,
    _publication_rank_key,
    _union,
    plan_person_merges,
    publication_buckets,
    publication_merge_plan,
    staff_identities,
)
from pauk.settings import Settings
from pauk.storage import PreparedStore, review
from pauk.storage.atomic import AtomicWriter
from pauk.storage.person_identity import openalex_orcid_references
from pauk.urls import normalize_repo_url, repository_merge_groups

from .alias_review import record_alias_conflict, retire_alias_conflicts
from .audit import actor_context, audited_client
from .client import chunked
from .overrides import apply_overrides

logger = logging.getLogger(__name__)

CANDIDATES_FILENAME = "dedup_candidates_graph.jsonl"


def _ordinal(value) -> int:
    """Comparable day number for a stored date value (string or date)."""
    if isinstance(value, date):
        return value.toordinal()
    try:
        return date.fromisoformat(str(value)).toordinal() if value else date.min.toordinal()
    except ValueError:
        return date.min.toordinal()


def _node_version(row: dict) -> dict:
    """A version-ledger entry for one Publication node as it stands now.

    Captured before a fold moves the node's AUTHORED edges away, so the
    entry records the author list this record itself carried.
    """
    authors = [
        {key: value for key, value in author.items() if value is not None}
        for author in sorted(
            row.get("authors") or [],
            key=lambda a: (a.get("position") is None, a.get("position"), a.get("person_id")),
        )
    ]
    entry = {
        "openalex_id": row["id"],
        "title": row.get("title"),
        "doi": row.get("doi"),
        "journal": row.get("journal"),
        "publication_date": str(row["publication_date"]) if row.get("publication_date") else None,
        "year": row.get("year"),
        "openalex_url": row.get("openalex_url"),
        "pdf_urls": row.get("pdf_urls"),
        "abstract": row.get("abstract"),
        "abstract_provenance": row.get("abstract_provenance"),
        "authors": authors or None,
    }
    return {key: value for key, value in entry.items() if value is not None}


def _merged_versions_json(canonical: dict, duplicates: list[dict]) -> str:
    """The canonical node's version ledger after folding `duplicates` in.

    Entries already in a ledger win (the per-group stage wrote them with the
    author list as of that merge); live node state only fills what is
    missing, and every folded record contributes its own entry.
    """
    by_id: dict[str, dict] = {}

    def absorb(entry: dict) -> None:
        # Always set by _node_version() - every entry, stored or freshly
        # built, carries it.
        existing = by_id.setdefault(entry["openalex_id"], entry)
        if existing is not entry:
            for key, value in entry.items():
                # An empty author list counts as missing: entries written
                # before author lists were versioned carry one.
                if key == "abstract_provenance":
                    continue
                if key == "pdf_urls":
                    existing[key] = _union(existing.get(key) or [], value or [])
                elif existing.get(key) in (None, [], ""):
                    existing[key] = value
                    if key == "abstract":
                        existing["abstract_provenance"] = entry.get("abstract_provenance")

    for row in (canonical, *duplicates):
        try:
            stored = json.loads(row.get("versions") or "[]")
        except json.JSONDecodeError:
            stored = []
        for entry in stored:
            absorb(entry)
        absorb(_node_version(row))
    return json.dumps(list(by_id.values()), ensure_ascii=False)


def _bucket_pairs(buckets, pairs: list[tuple[str, str]] | None = None,
                  pair_rules: dict[frozenset, str] | None = None
                  ) -> tuple[list[tuple[str, str]], dict[frozenset, str]]:
    """Pair the ids of each (rule, ids) bucket; remember which rule paired them.

    Extends `pairs`/`pair_rules` when given, so several kinds of evidence
    land in one union-find input with the first rule that paired them.
    """
    pairs = [] if pairs is None else pairs
    pair_rules = {} if pair_rules is None else pair_rules
    for rule, ids in buckets:
        unique = list(dict.fromkeys(ids))
        for other in unique[1:]:
            pairs.append((unique[0], other))
            pair_rules.setdefault(frozenset((unique[0], other)), rule)
    return pairs, pair_rules


def _keyed_pairs(rows: list[dict], key_functions) -> tuple[list[tuple[str, str]], dict[frozenset, str]]:
    """Pair node rows that share a key; remember which rule paired them."""
    found: list[tuple[str, list[str]]] = []
    for key_of, rule in key_functions:
        buckets: dict[str, list[str]] = defaultdict(list)
        for row in rows:
            key = key_of(row)
            if key:
                buckets[key].append(row["id"])
        found += [(rule, bucket) for bucket in buckets.values()]
    return _bucket_pairs(found)


def collect_raw_orcids(mongo_db: Database) -> dict[str, str | None]:
    """Read trusted ORCIDs from all groups' raw OpenAlex author records.

    The latest record for each author wins. Graph ORCIDs may originate from an
    ambiguous Crossref surname match and are not authoritative here.
    """
    return openalex_orcid_references(mongo_db)


def _person_identifiers(value) -> list[ExternalIdentifier]:
    """Decode the identifier ledger without discarding valid entries in an older node."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return []
    if not isinstance(value, list):
        return []
    identifiers = []
    for item in value:
        try:
            identifiers.append(ExternalIdentifier.model_validate(item))
        except ValidationError:
            continue
    return identifiers


def dedup_graph_persons(
    client,
    raw_orcids: dict[str, str | None],
    catalog: RussianNamesCatalog | None = None,
    decisions: dict[frozenset[str], str] | None = None,
    chosen: dict[str, str] | None = None,
    models=None,
    policy: ResolverPolicy = DEFAULT_POLICY,
    logreg_model: LogisticModel | None = None,
    mongo_db: Database | None = None,
) -> tuple[int, list[dict]]:
    """Fold duplicate Person nodes across all published groups.

    Args:
        client: An open Neo4jClient (or a compatible double).
        raw_orcids: Trusted ORCID per OpenAlex author id, from
            collect_raw_orcids().
        catalog: The official staff catalog, when the deployment carries
            it. This is where it pays off most: person records split across
            groups reach each other here for the first time, and the
            catalog reconciles spellings no shared coauthor corroborates.
        decisions: Answers people gave about pairs the rules held back, read
            by the caller because this function is given a graph client and
            no database.
        chosen: Catalog records people picked for the names the catalog
            cannot tell apart, read by the caller for the same reason.
        mongo_db: Optional source of prepared identity metadata that is not
            published as graph properties; reads are global point lookups.

    Returns:
        (removed, report): the number of folded nodes and the review
        journal rows (applied merges marked "merged", held-back pairs
        marked "held").
    """
    person_rows = client.fetch_persons_for_dedup()
    if not person_rows:
        return 0, []
    context_owner = getattr(client, "_client", client)
    supports_context = callable(getattr(type(context_owner), "fetch_person_authorships_for_dedup", None))
    if models is not None and supports_context:
        fetch_context = client.fetch_person_authorships_for_dedup
        context_by_id = {row["person_id"]: row for row in fetch_context()}
        person_rows = [{**row, **context_by_id.get(row["id"], {})} for row in person_rows]

    def optional_text(value: object, person_id: str, field: str) -> str | None:
        if value is None or isinstance(value, str):
            return value
        logger.warning("graph dedup: ignoring invalid %s for person %s", field, person_id)
        return None

    def optional_position(value: object, person_id: str) -> int | None:
        if value is None:
            return None
        if type(value) is int and value > 0:
            return value
        if isinstance(value, str) and value.isascii() and value.isdecimal():
            try:
                position = int(value)
            except ValueError:
                position = 0
            if position > 0:
                return position
        logger.warning("graph dedup: ignoring invalid authorship position for person %s", person_id)
        return None

    def stored_affiliations(value: object, person_id: str) -> list[dict] | None:
        if value is None:
            return None
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except (TypeError, ValueError):
                logger.warning("graph dedup: ignoring invalid affiliations JSON for person %s", person_id)
                return None
        if not isinstance(value, list):
            logger.warning("graph dedup: ignoring invalid affiliations for person %s", person_id)
            return None
        records = []
        for item in value:
            if not isinstance(item, dict):
                logger.warning("graph dedup: ignoring invalid affiliation entry for person %s", person_id)
                continue
            record = dict(item)
            years = record.get("years")
            if years is not None:
                if not isinstance(years, list):
                    logger.warning("graph dedup: ignoring invalid affiliation years for person %s", person_id)
                    record.pop("years", None)
                else:
                    record["years"] = [year for year in years if type(year) is int]
                    if len(record["years"]) != len(years):
                        logger.warning("graph dedup: ignoring invalid affiliation year for person %s", person_id)
            records.append(record)
        return records

    person_affiliations = {
        row["id"]: stored_affiliations(row.get("affiliations"), row["id"]) for row in person_rows
    }
    stored_publications = {
        detail["id"]: detail
        for detail in client.fetch_person_publications_for_dedup()
        if isinstance(detail, dict) and isinstance(detail.get("id"), str) and detail["id"]
    }
    publication_details = publication_details_with_versions(stored_publications)
    fields_of = {
        work_id: {field for field in detail["fields"] if isinstance(field, str) and field}
        for work_id, detail in stored_publications.items()
        if isinstance(detail.get("fields"), (list, tuple))
    }

    def authored_rows(row: dict) -> list[Authorship]:
        records = []
        authorships = row.get("authorships") or ()
        if not isinstance(authorships, (list, tuple)):
            logger.warning("graph dedup: ignoring invalid authorships for person %s", row["id"])
            authorships = ()
        for authorship in authorships:
            if not isinstance(authorship, dict):
                logger.warning("graph dedup: ignoring invalid authorship for person %s", row["id"])
                continue
            publication_id = authorship.get("publication_id")
            if not isinstance(publication_id, str) or not publication_id:
                logger.warning("graph dedup: ignoring invalid authorship publication id for person %s", row["id"])
                continue
            corresponding = authorship.get("is_corresponding")
            if corresponding is not None and type(corresponding) is not bool:
                logger.warning("graph dedup: ignoring invalid corresponding flag for person %s", row["id"])
            records.append(Authorship(
                publication_id=publication_id,
                position=optional_position(authorship.get("position"), row["id"]),
                affiliation=optional_text(authorship.get("affiliation"), row["id"], "authorship affiliation"),
                affiliation_source=optional_text(
                    authorship.get("affiliation_source"), row["id"], "authorship affiliation source"),
                is_corresponding=corresponding is True,
            ))
        present = {authorship.publication_id for authorship in records}
        records.extend(
            Authorship(publication_id=publication_id)
            for publication_id in row.get("publication_ids") or ()
            if isinstance(publication_id, str) and publication_id and publication_id not in present
        )
        return records

    def stored_emails(row: dict) -> list[str]:
        values = row.get("emails")
        if values is None:
            return []
        if not isinstance(values, list):
            logger.warning("graph dedup: ignoring invalid emails for person %s", row["id"])
            return []
        emails = [value for value in values if isinstance(value, str) and value.strip()]
        if len(emails) != len(values):
            logger.warning("graph dedup: ignoring invalid email entry for person %s", row["id"])
        return emails

    people = [
        Person(
            id=row["id"],
            openalex_id=row.get("openalex_id"),
            identifiers=_person_identifiers(row.get("identifiers")),
            is_itmo=bool(row.get("is_itmo")),
            membership_policy=row.get("membership_policy"),
            name_raw=row.get("name_raw"),
            name_variants=list(row.get("name_variants") or []),
            other_names=list(row.get("other_names") or []),
            surname_ru=row.get("surname_ru"),
            surname_en=row.get("surname_en"),
            first_name_ru=row.get("first_name_ru"),
            first_name_en=row.get("first_name_en"),
            orcid=row.get("orcid"),
            email=optional_text(row.get("email"), row["id"], "email"),
            emails=stored_emails(row),
            github=row.get("github"),
            google_scholar=row.get("google_scholar"),
            merged_ids=list(row.get("merged_ids") or []),
            department_ids=list(row.get("department_ids") or []),
            auto_department_ids=list(row.get("auto_department_ids") or []),
            authored=authored_rows(row),
        )
        for row in person_rows
    ]
    unchecked_ids = set()
    if mongo_db is not None:
        by_reference: dict[str, list[Person]] = defaultdict(list)
        for person in people:
            for reference in (person.id, *person.merged_ids):
                by_reference[reference].append(person)
        prepared = PreparedStore(mongo_db, "__graph__")
        prepared_references = set()
        for source in prepared.get_models("persons", by_reference, Person, include_merged=True):
            unchecked = missing_external_profile(source, raw_orcids)
            for reference in (source.id, *source.merged_ids):
                prepared_references.add(reference)
                for person in by_reference.get(reference, []):
                    if unchecked:
                        unchecked_ids.add(person.id)
                    person.identifiers.extend(
                        ExternalIdentifier(scheme="openalex", value=identifier)
                        for identifier in person_openalex_ids(source)
                    )
        # Published external authors can outlive their prepared rows.
        for person in people:
            if (not person.is_itmo and person.membership_policy == POLICY_VERSION
                    and not {person.id, *person.merged_ids} <= prepared_references
                    and missing_openalex_profile(person, raw_orcids)):
                unchecked_ids.add(person.id)
    raw_orcids = {identifier: _normalize_orcid(orcid) or None for identifier, orcid in raw_orcids.items()}
    trusted_orcid = {
        person.id: _normalize_orcid(trusted_person_orcid(person, raw_orcids)) or None for person in people
    }
    confirmed_versions = (
        client.fetch_confirmed_version_pairs()
        if callable(getattr(type(context_owner), "fetch_confirmed_version_pairs", None))
        else ()
    )
    planner = plan_person_merges_resolved if models is not None else plan_person_merges
    options = (
        {
            "models": models, "policy": policy, "decisions": decisions,
            "logreg_model": logreg_model,
            "publication_details": publication_details or None,
            "publication_context_source": "graph",
            "person_affiliations": person_affiliations,
        }
        if models is not None
        else {"decisions": decisions, "publication_details": publication_details or None}
    )
    groups, report = planner(
        people,
        trusted_orcid,
        fields_of=fields_of,
        unchecked_ids=unchecked_ids,
        staff_ids=staff_identities(catalog, people, chosen),
        confirmed_versions=confirmed_versions,
        **options,
    )

    merges: list[tuple[str, str]] = []
    canonical_nodes: list[tuple[str, dict]] = []
    for canonical, duplicates in groups:
        for duplicate in duplicates:
            logger.debug(
                "graph dedup: merging %s (%s) into %s (%s)",
                duplicate.id,
                duplicate.name_raw,
                canonical.id,
                canonical.name_raw,
            )
            _merge_person(canonical, duplicate)
            if duplicate.name_raw:
                canonical.name_variants = _union(canonical.name_variants, [duplicate.name_raw])
            canonical.merged_ids = _union(canonical.merged_ids, [duplicate.id])
            merges.append((duplicate.id, canonical.id))
        # These Person objects are projections for matching, not full graph
        # records. Serializing their defaults would erase fields never read.
        # The fold below merges the complete stored properties transactionally.
        canonical_nodes.append(
            (
                canonical.id,
                {
                    "name_variants": canonical.name_variants,
                    "merged_ids": canonical.merged_ids,
                },
            )
        )

    for chunk in chunked(canonical_nodes):
        client.upsert_person_nodes_batch(chunk)
    removed = 0
    for chunk in chunked(merges):
        removed += client.merge_person_nodes_batch(chunk)
    return removed, report


def dedup_graph_publications(
    client,
    mongo_db: Database | None = None,
    *,
    decisions: dict[frozenset[str], str] | None = None,
) -> tuple[int, list[dict]]:
    """Fold duplicate Publication nodes across all published groups.

    V2 automatic folds require a shared DOI; legacy title evidence and saved
    confirmations also respect whole-component DOI/refusal guards. Durable
    alias ownership takes precedence over bibliographic ranking.
    """
    rows = client.fetch_publications_for_dedup()
    by_id = {row["id"]: row for row in rows}
    buckets = publication_buckets(
        rows,
        lambda row: _norm_doi(row.get("doi")),
        lambda row: (
            title
            if (row.get("schema_version") or 1) < 2 and (title := _norm(row.get("title"))) not in PLACEHOLDER_TITLES
            else None
        ),
    )
    pairs, pair_rules = _bucket_pairs((rule, [row["id"] for row in bucket]) for rule, bucket in buckets)
    historical = [(alias, row["id"]) for row in rows for alias in row.get("merged_ids") or []]
    aliases = dict(flatten_merges(historical, label="Publication"))
    answers = (
        decisions
        if decisions is not None
        else (review.decisions(mongo_db, aliases, kinds=(review.PUBLICATION,)) if mongo_db is not None else {})
    )
    answers = {
        frozenset(aliases.get(member, member) for member in members): verdict for members, verdict in answers.items()
    }
    pair_rules.update(
        {
            members: "manual"
            for members, verdict in answers.items()
            if verdict == review.SAME and members <= by_id.keys()
        }
    )
    plan = publication_merge_plan(
        by_id,
        pairs,
        historical,
        lambda identifier: _publication_rank_key(
            by_id[identifier].get("type"),
            _ordinal(by_id[identifier].get("publication_date")),
            by_id[identifier].get("author_count") or 0,
            identifier,
        ),
        answers,
        doi_of=lambda identifier: _norm_doi(by_id[identifier].get("doi")),
    )
    planned: dict[str, list[str]] = defaultdict(list)
    for duplicate, canonical in plan:
        planned[canonical].append(duplicate)

    merges: list[tuple[str, str]] = []
    canonical_updates: list[tuple[str, dict]] = []
    report: list[dict] = []
    planned_owner = dict(plan)
    modern_by_title: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        title = _norm(row.get("title"))
        if (row.get("schema_version") or 1) >= 2 and not row.get("doi") and title not in PLACEHOLDER_TITLES:
            modern_by_title[title].append(row)
    for same_title in modern_by_title.values():
        for index, first in enumerate(same_title):
            first_authors = {author.get("person_id") for author in first.get("authors") or []}
            for second in same_title[index + 1 :]:
                if planned_owner.get(first["id"], first["id"]) == planned_owner.get(second["id"], second["id"]):
                    continue
                shared = sorted(
                    first_authors & {author.get("person_id") for author in second.get("authors") or []} - {None}
                )
                if shared:
                    report.append(
                        {
                            "status": "held",
                            "entity": "publication",
                            "record_a": first["id"],
                            "name_a": first.get("title"),
                            "record_b": second["id"],
                            "name_b": second.get("title"),
                            "shared_authors": shared,
                            "held_because": "same title and author without DOI",
                        }
                    )
    for canonical_id, duplicate_ids in planned.items():
        canonical = by_id[canonical_id]
        duplicates = [by_id[identifier] for identifier in duplicate_ids]
        merged_ids = list(canonical.get("merged_ids") or [])
        for duplicate in duplicates:
            logger.debug(
                "graph dedup: merging publication %s (%s) into %s (%s)",
                duplicate["id"],
                duplicate.get("title"),
                canonical["id"],
                canonical.get("title"),
            )
            merged_ids = _union(merged_ids, duplicate.get("merged_ids") or [], [duplicate["id"]])
            merges.append((duplicate["id"], canonical["id"]))
            report.append(
                {
                    "status": "merged",
                    "entity": "publication",
                    "record_a": duplicate["id"],
                    "name_a": duplicate.get("title"),
                    "record_b": canonical["id"],
                    "name_b": canonical.get("title"),
                    "merged_into": canonical["id"],
                    "rules": sorted({rule for pair, rule in pair_rules.items() if duplicate["id"] in pair}),
                }
            )
        canonical_updates.append(
            (
                canonical["id"],
                {
                    "merged_ids": merged_ids,
                    # The folded records' venues, abstracts and author lists survive
                    # on the canonical node; the graph itself is still drawn from the
                    # merged, current state.
                    "versions": _merged_versions_json(canonical, duplicates),
                },
            )
        )

    for chunk in chunked(canonical_updates):
        client.upsert_nodes_batch("Publication", chunk)
    removed = 0
    for chunk in chunked(merges):
        removed += client.merge_publication_nodes_batch(chunk)
    return removed, report


def dedup_graph_repositories(client) -> tuple[int, list[dict]]:
    """Fold duplicate Repository nodes across all published groups.

    Same evidence as the per-group stage: GitHub's numeric id, one stored
    URL, or a URL cited by two rows (a rename between runs). The freshest
    node survives, then the most cited one.
    """
    rows = client.fetch_repositories_for_dedup()
    by_id = {row["id"]: row for row in rows}
    pairs, pair_rules = _keyed_pairs(
        rows,
        (
            (lambda row: str(row["github_id"]) if row.get("github_id") else None, "github_id"),
            (lambda row: normalize_repo_url(row["url"]) if row.get("url") else None, "url"),
        ),
    )
    by_cited: dict[str, list[str]] = defaultdict(list)
    for row in rows:
        for cited in row.get("cited_urls") or []:
            by_cited[normalize_repo_url(cited)].append(row["id"])
    _bucket_pairs((("cited_url", bucket) for bucket in by_cited.values()), pairs, pair_rules)

    merges: list[tuple[str, str]] = []
    canonical_updates: list[tuple[str, dict]] = []
    report: list[dict] = []
    for members in repository_merge_groups(_grouped(pairs), {row["id"]: row.get("github_id") for row in rows}):
        ranked = sorted(
            (by_id[member] for member in members),
            key=lambda row: (
                -_ordinal(row.get("access_date")),
                -(row.get("publication_count") or 0),
                row["id"],
            ),
        )
        canonical, duplicates = ranked[0], ranked[1:]
        merged_ids = list(canonical.get("merged_ids") or [])
        cited_urls = list(canonical.get("cited_urls") or [])
        for duplicate in duplicates:
            logger.debug(
                "graph dedup: merging repository %s (%s) into %s (%s)",
                duplicate["id"],
                duplicate.get("url"),
                canonical["id"],
                canonical.get("url"),
            )
            merged_ids = _union(merged_ids, duplicate.get("merged_ids") or [], [duplicate["id"]])
            cited_urls = _union(
                cited_urls, [duplicate.get("url")] if duplicate.get("url") else [], duplicate.get("cited_urls") or []
            )
            merges.append((duplicate["id"], canonical["id"]))
            report.append(
                {
                    "status": "merged",
                    "entity": "repository",
                    "record_a": duplicate["id"],
                    "name_a": duplicate.get("url"),
                    "record_b": canonical["id"],
                    "name_b": canonical.get("url"),
                    "merged_into": canonical["id"],
                    "rules": sorted({rule for pair, rule in pair_rules.items() if duplicate["id"] in pair}),
                }
            )
        canonical_updates.append((canonical["id"], {"merged_ids": merged_ids, "cited_urls": cited_urls}))

    for chunk in chunked(canonical_updates):
        client.upsert_nodes_batch("Repository", chunk)
    removed = 0
    for chunk in chunked(merges):
        removed += client.merge_repository_nodes_batch(chunk)
    return removed, report


def run_graph_dedup(
    config: Settings,
    mongo_db: Database,
    *,
    resolution_cache_only: bool = False,
) -> dict[str, int]:
    """Deduplicate persons, publications and repositories across every published group.

    Entry point for `pauk dedup graph`. Writes one combined review journal
    to the cache directory.

    Holds the graph for the whole run, like a publish does: folding
    duplicates while another run is writing the same nodes would move
    relationships onto a node that is being rewritten underneath.

    Raises:
        Busy: Something else is already writing the graph.
    """
    with held(mongo_db, GRAPH):
        return _dedup_locked(
            config,
            mongo_db,
            resolution_cache_only=resolution_cache_only,
        )


def _dedup_locked(
    config: Settings,
    mongo_db: Database,
    *,
    resolution_cache_only: bool = False,
) -> dict[str, int]:
    client = audited_client(config, mongo_db)
    try:
        config.cache_dir.mkdir(parents=True, exist_ok=True)
        catalog = RussianNamesCatalog.load_if_present(catalog_path(config))
        if catalog is None:
            logger.info(
                "graph dedup: no staff catalog at %s, merging on names and profiles alone", catalog_path(config)
            )
        folded = client.fetch_merged_id_map("Person")
        answers = review.decisions(mongo_db, folded)
        models = (
            ResolutionModels(
                config,
                mongo_db,
                "__graph__",
                cache_only=resolution_cache_only,
            )
            if config.person_resolution_enabled
            else None
        )
        logreg_model = (
            load_logistic_model(config.person_resolution_logreg_model_path, MODEL_FEATURES)
            if config.person_resolution_enabled
            else None
        )
        # A fold deletes a node, and the review journal records the decision
        # but not what the node held. The audit entry does.
        with actor_context("etl-pipeline", source="dedup-graph"):
            persons_removed, person_report = dedup_graph_persons(
                client,
                collect_raw_orcids(mongo_db),
                catalog,
                decisions=answers,
                chosen=review.staff_choices(mongo_db, folded),
                models=models,
                policy=ResolverPolicy(
                    separate_below=config.person_resolution_separate_below,
                    merge_from=config.person_resolution_merge_from,
                ),
                logreg_model=logreg_model,
                mongo_db=mongo_db,
            )
            publication_aliases = client.fetch_merged_id_map("Publication")
            publication_answers = review.decisions(
                mongo_db,
                publication_aliases,
                kinds=(review.PUBLICATION,),
            )
            publications_removed, publication_report = dedup_graph_publications(
                client,
                decisions=publication_answers,
            )
            repositories_removed, repository_report = dedup_graph_repositories(client)

        report = [
            {"entity": "person", **row} if "entity" not in row else row
            for row in (*person_report, *publication_report, *repository_report)
        ]
        held = sum(1 for row in report if row["status"] == "held")
        component_conflicts = sum(
            row.get("route") == "component_conflict" for row in report
        )
        for row in publication_report:
            if row.get("status") == "held":
                review.record_publication_pair(
                    mongo_db, row["record_a"], row["record_b"],
                    title=row.get("name_a") or row.get("name_b") or "",
                    shared_authors=row.get("shared_authors") or [],
                    source=review.GRAPH,
                )
        publication_aliases = client.fetch_merged_id_map("Publication")
        for members, verdict in publication_answers.items():
            if verdict == review.SAME and len({
                publication_aliases.get(member, member) for member in members
            }) == 1:
                review.mark_applied(mongo_db, review.PUBLICATION, sorted(members))
        current_aliases = client.fetch_merged_id_map("Person")
        review.record_held(mongo_db, person_report, source=review.GRAPH, aliases=current_aliases)
        review.record_disputed(mongo_db, person_report, aliases=current_aliases)
        # Re-read, not the map from before the pass: what this pass folded
        # is exactly the difference between the two.
        review.mark_applied_merges(mongo_db, current_aliases)
        journal_path = config.cache_dir / CANDIDATES_FILENAME
        with AtomicWriter(journal_path) as fh:
            for row in report:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        if report:
            logger.info(
                "graph dedup: review journal in %s: %d merge(s) applied, %d pair(s) held",
                journal_path,
                persons_removed + publications_removed + repositories_removed,
                held,
            )
        # A fold can take a hand-corrected node with it, or leave the
        # survivor carrying the duplicate's automatic values, so manual
        # decisions go back on top here too.
        with actor_context("etl-pipeline", source="dedup-graph"):
            overrides = apply_overrides(client, mongo_db)
        retire_alias_conflicts(mongo_db, "dedup-graph")
        return {
            "graph_persons_merged": persons_removed,
            "graph_publications_merged": publications_removed,
            "graph_repositories_merged": repositories_removed,
            "graph_dedup_candidates": held,
            "graph_dedup_component_conflicts": component_conflicts,
            **overrides,
        }
    except MergeAliasConflict as conflict:
        record_alias_conflict(mongo_db, conflict, "dedup-graph")
        raise
    finally:
        client.close()
