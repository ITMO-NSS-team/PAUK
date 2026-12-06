"""Publish prepared MongoDB groups or external CSV files to Neo4j."""

import argparse
import logging
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path

from pymongo.database import Database

from pauk.aliases import MergeAliasConflict
from pauk.jobs.locks import held
from pauk.jobs.models import GITHUB_MATCH, GRAPH
from pauk.models import RepoLink, Repository
from pauk.models.repository import is_legacy_repository_citation
from pauk.settings import Settings, settings
from pauk.storage import PreparedStore
from pauk.storage.prepared import PreparedRowMissing
from pauk.urls import RepositoryLookup, github_repo_id, normalize_repo_url

from .alias_review import record_alias_conflict, retire_alias_conflicts
from .audit import actor_context, audited_client
from .client import Neo4jClient
from .csv_loader import load_csv_dir
from .extract import NODE_REGISTRY
from .jsonl_loader import FILE_SPECS, Progress, load_prepared_rows
from .overrides import apply_overrides, claimed_relationships, tombstoned_ids, tombstoned_relationships
from .schema import create_constraints

logger = logging.getLogger(__name__)

# PreparedStore.COLLECTIONS keys -> the filenames load_prepared_rows expects.
ENTITY_FILES = {
    "organizations": "organizations.jsonl",
    "departments": "departments.jsonl",
    "publications": "publications.jsonl",
    "repositories": "repositories.jsonl",
    "github_profiles": "github_profiles.jsonl",
    "persons": "persons.jsonl",
    "repo_links": "repo_links.jsonl",
}


# Derive tombstone labels from the loader registry to avoid a second mapping.
# Persons use two specs with the same label and are absent from FILE_SPECS.
FILE_LABELS = {
    filename: NODE_REGISTRY[spec_key].labels.split(":")[0]
    for filename, spec_key in FILE_SPECS.items()
} | {"persons.jsonl": "Person"}


def _drop_tombstoned(rows_by_file: dict[str, list[dict]], mongo_db: Database) -> dict[str, list[dict]]:
    """Skip manually deleted nodes before MERGE can recreate them and add audit noise."""
    filtered = {}
    for filename, rows in rows_by_file.items():
        label = FILE_LABELS.get(filename)
        tombstones = tombstoned_ids(mongo_db, label) if label else set()
        if not tombstones:
            filtered[filename] = rows
            continue
        kept = [row for row in rows if row.get("id") not in tombstones]
        logger.info("publish: %d row(s) in %s skipped as deleted by hand",
                    len(rows) - len(kept), filename)
        filtered[filename] = kept
    return filtered


def load_jsonl_group(config: Settings, mongo_db: Database, group: str,
                     report: Progress | None = None) -> dict[str, int]:
    """Publish one MongoDB group with graph writes and GitHub ownership changes locked.

    Returns:
        Prepared row counts per entity and manual override results.

    Raises:
        Busy: Another run holds the graph or GitHub matching lock.
    """
    with held(mongo_db, GRAPH), held(mongo_db, GITHUB_MATCH):
        return _load_locked(config, mongo_db, group, report)


def _load_locked(config: Settings, mongo_db: Database, group: str,
                 report: Progress | None = None) -> dict[str, int]:
    """Keep both locks through loading and reapplying manual overrides."""
    prepared = PreparedStore(mongo_db, group)
    # Legacy completed assessments have no key. Read their status after the links.
    links = list(prepared.read_rows("repo_links"))
    rows_by_file = {
        filename: links if entity == "repo_links" else list(prepared.read_rows(entity))
        for entity, filename in ENTITY_FILES.items()
    }
    client = audited_client(config, mongo_db)
    try:
        create_constraints(client)
        rows_by_file = _github_context(prepared, client, rows_by_file)
        rows_by_file = _drop_tombstoned(rows_by_file, mongo_db)
        references = []
        if links or rows_by_file["repositories.jsonl"]:
            deleted = tombstoned_ids(mongo_db, "Repository")
            references = [row for row in client.fetch_repository_references() if row["id"] not in deleted]
            repositories = rows_by_file["repositories.jsonl"]
            _include_repository_moves(prepared, repositories, references)
        prior_claims = _legacy_citation_claims(mongo_db, links)
        manual_links = claimed_relationships(mongo_db)
        _restore_published_citation_ids(prepared, client, links, references, prior_claims, manual_links)
        with actor_context("etl-pipeline", source=f"publish:{group}"):
            # Generated LinkCandidates have no prepared rows for the tombstone filter.
            load_prepared_rows(client, rows_by_file, tombstoned_relationships(mongo_db),
                               tombstoned_ids(mongo_db, "LinkCandidate"), report=report,
                               claimed_relationships=manual_links,
                               accepted_implements=lambda ids: _prepared_implements_claims(mongo_db, ids),
                               repository_references=references,
                               prior_automatic_claims=prior_claims)
            # Manual decisions take precedence over published source values.
            counts = apply_overrides(client, mongo_db)
        retire_alias_conflicts(mongo_db, f"publish:{group}")
        retire_alias_conflicts(mongo_db, "dedup-graph")
    except MergeAliasConflict as conflict:
        record_alias_conflict(mongo_db, conflict, f"publish:{group}")
        raise
    finally:
        client.close()
    return {f"rows_{filename.removesuffix('.jsonl')}": len(rows)
            for filename, rows in rows_by_file.items()} | counts


def _include_repository_moves(prepared: PreparedStore, repositories: list[dict], references: list[dict]) -> None:
    """Publish the previous occupant's new address even if it is in another group."""
    published_by_url = {normalize_repo_url(row["url"]): row for row in references}
    present = {row["id"] for row in repositories}
    displaced = {}
    for row in repositories:
        previous = published_by_url.get(normalize_repo_url(row["url"]))
        github_id = row.get("github_id")
        if (previous and previous["id"] not in present and github_id is not None
                and previous.get("github_id") not in (None, github_id)):
            displaced[previous["id"]] = previous
    for row in prepared.get_rows("repositories", displaced):
        previous = displaced[row["id"]]
        if row.get("github_id") == previous["github_id"] and row["url"] != previous["url"]:
            repositories.append(row)


def _prepared_implements_claims(db: Database, confirmed: dict[str, set[str] | None]) -> Iterator[tuple[str, str]]:
    """Keep manual imports and confirmed automatic claims across groups."""
    for row in db.repositories.find({"publication_ids": {"$in": sorted(confirmed)}}, {
        "id": 1, "name": 1, "url": 1, "publication_ids": 1,
        "automatic_publication_ids": 1, "curated_publication_ids": 1,
    }):
        repository = Repository.model_validate(row)
        protected = repository.protected_publication_claims()
        for publication_id in set(repository.publication_ids).intersection(confirmed):
            if publication_id in protected or repository.id in (confirmed[publication_id] or ()):
                yield repository.id, publication_id


def _legacy_citation_claims(db: Database, rows: list[dict]) -> dict[str, set[str]]:
    publication_ids = {row["publication_id"] for row in rows if any(
        link.get("repository_github_id") is None for link in row.get("links") or ()
    )}
    claims = defaultdict(set)
    if publication_ids:
        for repo in db.repositories.find({"automatic_publication_ids": {"$in": sorted(publication_ids)}}, {
            "id": 1, "automatic_publication_ids": 1,
        }):
            for publication_id in publication_ids.intersection(repo["automatic_publication_ids"]):
                claims[publication_id].add(repo["id"])
    return claims


def _restore_published_citation_ids(
    prepared: PreparedStore, client, rows: list[dict], references: list[dict],
    claims: dict[str, set[str]], manual_links: set[tuple[str, str, str, str, str]],
) -> None:
    """Recover a legacy citation's GitHub ID from its previous graph edge."""
    pending = {
        row["publication_id"]: [link for link in row.get("links") or ()
                                if link.get("url") and github_repo_id(link["url"])
                                and link.get("repository_github_id") is None
                                and is_legacy_repository_citation(link.get("availability"), link)]
        for row in rows
    }
    source_ids = {key for key, links in pending.items() if links}
    if not source_ids or not references:
        return

    lookup = RepositoryLookup.from_rows(references)
    by_url = {row["url"]: row["id"] for row in references}
    published = defaultdict(set)
    for publication_id, url in client.fetch_relationship_pairs(
        "Publication", "MENTIONS_LINK", "Repository", "url", source_ids=source_ids,
    ):
        if url in by_url and ("Publication", "MENTIONS_LINK", "Repository", publication_id, url) not in manual_links:
            published[publication_id].add(by_url[url])
    for publication_id, repository_ids in published.items():
        pins = {}
        for link in pending[publication_id]:
            url = link["url"]
            github_id = lookup.claimed_github_id(url, claims.get(publication_id, ()))
            if github_id is None:
                github_id = lookup.claimed_github_id(url, repository_ids)
            if github_id is not None:
                pins[normalize_repo_url(url)] = github_id
        if not pins:
            continue

        def restore(row: RepoLink, pins=pins) -> None:
            for link in row.links:
                github_id = pins.get(normalize_repo_url(link.url))
                if (github_id is not None and link.repository_github_id is None
                        and is_legacy_repository_citation(link.availability, link.model_fields_set)):
                    link.repository_github_id = github_id

        try:
            current = prepared.modify_model("repo_links", publication_id, RepoLink, restore, in_group=True)
        except PreparedRowMissing:
            continue
        current_ids = {normalize_repo_url(link.url): link.repository_github_id for link in current.links}
        for link in pending[publication_id]:
            url = normalize_repo_url(link["url"])
            if pins.get(url) is not None and pins[url] == current_ids.get(url):
                link["repository_github_id"] = pins[url]


def _github_context(prepared: PreparedStore, client, rows_by_file: dict[str, list[dict]]) -> dict[str, list[dict]]:
    people = rows_by_file["persons.jsonl"]
    related = {member for row in people if row.get("github_match")
               for member in [row["id"], *(row.get("merged_ids") or [])]}
    if not related:
        return rows_by_file
    aliases = client.fetch_merged_id_map("Person")
    known = {row["id"] for row in people}
    checked = set()
    while related - checked:
        for duplicate, canonical in aliases.items():
            if duplicate in related or canonical in related:
                related.update((duplicate, canonical))
        pending = related - checked
        checked.update(pending)
        # A graph fold may have independent source rows outside this group.
        for row in prepared.get_rows("persons", pending, include_merged=True):
            related.update((row["id"], *(row.get("merged_ids") or [])))
            if row["id"] not in known:
                people.append(row)
                known.add(row["id"])
    repository_ids = {item["repository_id"] for row in people for item in [
        *(row.get("contributed_to") or []),
        *((row.get("github_match") or {}).get("cleared_contributions") or []),
    ]}
    repositories = rows_by_file["repositories.jsonl"]
    known_repositories = {row["id"] for row in repositories}
    for row in prepared.get_rows("repositories", repository_ids, include_merged=True):
        if row["id"] not in known_repositories:
            repositories.append(row)
            known_repositories.add(row["id"])
    return rows_by_file


def main() -> None:
    """CLI entry point: `uv run python -m pauk.graph.load`."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    parser = argparse.ArgumentParser(description="Load a shared CSV export into Neo4j.")
    parser.add_argument("--dir", default=None, help="Input directory (default: data root)")
    parser.add_argument("--uri", default=settings.neo4j_uri)
    parser.add_argument("--user", default=settings.neo4j_user)
    parser.add_argument("--password", default=settings.neo4j_password)
    args = parser.parse_args()

    client = Neo4jClient(args.uri, args.user, args.password)
    try:
        create_constraints(client)
        load_csv_dir(client, Path(args.dir or settings.data_dir))
    finally:
        client.close()


if __name__ == "__main__":
    main()
