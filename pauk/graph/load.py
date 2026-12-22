"""Publish prepared MongoDB groups or external CSV files to Neo4j."""

import argparse
import logging
from collections import defaultdict
from collections.abc import Iterator
from itertools import chain
from pathlib import Path

from pymongo.database import Database

from pauk.aliases import MergeAliasConflict
from pauk.jobs.locks import held
from pauk.jobs.models import GITHUB_MATCH, GRAPH
from pauk.models import CodeLink, RepoLink, Repository
from pauk.models.repository import citation_needs_repository_history
from pauk.settings import Settings, settings
from pauk.storage import PreparedStore
from pauk.storage.prepared import PreparedRowMissing
from pauk.urls import RepositoryLookup, normalize_repo_url, repository_citation

from .alias_review import record_alias_conflict, retire_alias_conflicts
from .audit import actor_context, audited_client
from .client import Neo4jClient
from .csv_loader import load_csv_dir
from .extract import NODE_REGISTRY
from .jsonl_loader import (
    FILE_SPECS,
    Progress,
    _relevance_scopes,
    _repository_write_levels,
    _stage_failed,
    load_prepared_rows,
    validate_prepared_repository_names,
)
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
        rows_by_file = _github_context(prepared, client, rows_by_file)
        rows_by_file = _drop_tombstoned(rows_by_file, mongo_db)
        validate_prepared_repository_names(rows_by_file)
        repositories = rows_by_file["repositories.jsonl"]
        published = []
        references = []
        if links or repositories:
            deleted = tombstoned_ids(mongo_db, "Repository")
            published = client.fetch_repository_references()
            references = [row for row in published if row["id"] not in deleted]
            _include_repository_moves(prepared, repositories, references)
        validate_prepared_repository_names(rows_by_file)
        write_levels = _repository_write_levels(repositories, published)
        prior_claims = _legacy_citation_claims(mongo_db, links)
        manual_links = claimed_relationships(mongo_db)
        dropped_links = tombstoned_relationships(mongo_db)
        history_urls = {normalize_repo_url(link["url"]) for row in links for link in row.get("links") or ()
                        if citation_needs_repository_history(link)}
        history = list(prepared.repository_history(history_urls))
        _restore_published_citation_ids(prepared, client, rows_by_file, references, history,
                                        prior_claims, manual_links | dropped_links, write_levels)
        create_constraints(client)
        with actor_context("etl-pipeline", source=f"publish:{group}"):
            # Generated LinkCandidates have no prepared rows for the tombstone filter.
            pdf_source_result: dict[str, object] = {}
            load_prepared_rows(
                client, rows_by_file, dropped_links,
                tombstoned_ids(mongo_db, "LinkCandidate"), report=report,
                claimed_relationships=manual_links,
                prepared=prepared,
                accepted_implements=lambda ids: chain(
                    _prepared_implements_claims(mongo_db, ids),
                    _published_implements_claims(mongo_db, client, references, ids),
                ),
                repository_references=references,
                prior_automatic_claims=prior_claims, repository_history=history,
                repository_write_levels=write_levels, pdf_source_result=pdf_source_result,
            )
            published_pdf_urls = pdf_source_result["pdf_urls"]
            publications_with_replaced_pdf_urls = pdf_source_result["replaced_publications"]
            # Manual decisions take precedence over published source values.
            counts = apply_overrides(client, mongo_db, published_pdf_urls=published_pdf_urls,
                                     published_people=rows_by_file["persons.jsonl"],
                                     publications_with_replaced_pdf_urls=publications_with_replaced_pdf_urls)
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
    """Load the moves needed to free requested addresses, including in other groups."""
    if not references:
        return
    published_by_url = defaultdict(list)
    for row in references:
        published_by_url[normalize_repo_url(row["url"])].append(row)
    present = {row["id"] for row in repositories}
    pending = list(repositories)
    while pending:
        displaced = {}
        for row in pending:
            github_id = row.get("github_id")
            if github_id is None or _stage_failed(row, "repositories"):
                continue
            for previous in published_by_url[normalize_repo_url(row["url"])]:
                if previous["id"] not in present and previous.get("github_id") not in (None, github_id):
                    displaced[previous["id"]] = previous
        present.update(displaced)
        pending = []
        for row in prepared.get_rows("repositories", displaced):
            previous = displaced[row["id"]]
            if (row.get("github_id") == previous["github_id"]
                    and normalize_repo_url(row["url"]) != normalize_repo_url(previous["url"])):
                pending.append(row)
        repositories.extend(pending)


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


def _published_implements_claims(db, client, references, confirmed) -> Iterator[tuple[str, str]]:
    """Keep existing implementations whose verified repository survives only in Neo4j."""
    candidates = {repo_id for ids in confirmed.values() if ids for repo_id in ids}
    published = {row["id"]: row.get("github_id") for row in references if row["id"] in candidates}
    if not published:
        return
    prepared = db.repositories.find({"_id": {"$in": sorted(published)}}, {"github_id": True})
    missing = published.keys() - {row["_id"] for row in prepared
                                  if row.get("github_id") in (None, published[row["_id"]])}
    if missing:
        for repository, publication in client.fetch_relationship_pairs(
            "Repository", "IMPLEMENTS", "Publication", source_ids=missing,
        ):
            if repository in (confirmed.get(publication) or ()):
                yield repository, publication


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
    prepared: PreparedStore, client, rows_by_file: dict[str, list[dict]], references: list[dict], history: list[dict],
    claims: dict[str, set[str]], ignored_edges: set[tuple[str, str, str, str, str]], write_levels: dict[str, int],
) -> None:
    """Confirm legacy citations against the graph before accepting a new GitHub lookup."""
    rows = rows_by_file["repo_links.jsonl"]
    pending = {
        row["publication_id"]: [link for link in row.get("links") or ()
                                if citation_needs_repository_history(link)]
        for row in rows
    }
    source_ids = {key for key, links in pending.items() if links}
    if not source_ids:
        return

    graph_lookup = RepositoryLookup.from_rows(references)
    history_lookup = RepositoryLookup.from_rows(chain(references, history))
    by_url = {row["url"]: row["id"] for row in references}
    aliases = client.fetch_merged_id_map("Publication") if references else {}
    published_ids = {aliases.get(key, key) for key in source_ids}
    published = defaultdict(set)
    if references:
        live_ids = set(by_url.values())
        repository_aliases = defaultdict(set)
        for row in references:
            for old in row.get("merged_ids") or ():
                if old not in live_ids:
                    repository_aliases[old].add(row["id"])
        manual_mentions = {
            (aliases.get(paper, paper), key)
            for src, rel, tgt, paper, target in ignored_edges
            if (src, rel, tgt) == ("Publication", "MENTIONS_LINK", "Repository")
            for key in repository_aliases.get(target, (target,))
        }
        for publication_id, url in client.fetch_relationship_pairs(
            "Publication", "MENTIONS_LINK", "Repository", "url", source_ids=published_ids,
        ):
            if (url in by_url and (publication_id, url) not in manual_mentions
                    and (publication_id, by_url[url]) not in manual_mentions):
                published[publication_id].add(by_url[url])
        repo_ids = {repo_id for links in pending.values() for link in links
                    for repo_id in graph_lookup.citation_matches(link["url"])}
        for repo_id, publication_id in client.fetch_relationship_pairs(
            "Repository", "IMPLEMENTS", "Publication", source_ids=repo_ids,
        ):
            if publication_id in published_ids and (
                "Repository", "IMPLEMENTS", "Publication", repo_id, publication_id,
            ) not in ignored_edges:
                published[publication_id].add(repo_id)
    repositories = {row["github_id"]: row for row in rows_by_file["repositories.jsonl"]
                    if row.get("github_id") is not None and row["id"] in write_levels}
    publications = [row for row in rows_by_file["publications.jsonl"] if row["id"] in source_ids]
    _, _, confirmed = _relevance_scopes(publications, rows)
    legacy = {row["id"] for row in publications if not (row.get("_processing") or {}).get("link_relevance")}
    links_by_publication = {row["publication_id"]: row["links"] for row in rows if row["publication_id"] in source_ids}
    for publication_id in source_ids:
        pins = {}
        candidates = {}
        new_bindings = set()
        repository_ids = published.get(aliases.get(publication_id, publication_id), set())
        pinned_urls = {normalize_repo_url(link["url"]) for link in links_by_publication[publication_id]
                       if link.get("url") and link.get("repository_github_id") is not None}
        for link in pending[publication_id]:
            url = link["url"]
            key = normalize_repo_url(url)
            if key in pinned_urls and history_lookup.has_citation_conflict(url):
                continue
            candidate = link.get("repository_candidate_github_id")
            related = graph_lookup.citation_matches(url).intersection(repository_ids)
            github_id = graph_lookup.claimed_github_id(url, related)
            if not related:
                github_id = graph_lookup.claimed_github_id(url, claims.get(publication_id, ()))
            if (github_id is None and not related and candidate in repositories
                    and not history_lookup.has_citation_conflict(url)):
                github_id = candidate
                new_bindings.add(key)
            if github_id is not None:
                pins[key] = github_id
                candidates[key] = candidate
        if not pins:
            continue

        for link in links_by_publication[publication_id]:
            if not (url := link.get("url")):
                continue
            key = normalize_repo_url(url)
            approved = repository_citation(url, link.get("repository_github_id")) in confirmed.get(publication_id, ()) or (
                publication_id in legacy and link.get("is_relevant") is True
                and not CodeLink.model_validate(link).url_ambiguous
            )
            if approved:
                repo = repositories.get(link.get("repository_github_id") or pins.get(key))
                if repo is not None and not _save_restored_claim(prepared, repo, publication_id) and key in new_bindings:
                    pins.pop(key, None)

        def restore(row: RepoLink, pins=pins, candidates=candidates) -> None:
            for link in row.links:
                key = normalize_repo_url(link.url)
                github_id = pins.get(key)
                if (github_id is not None and link.needs_repository_history
                        and link.repository_candidate_github_id == candidates[key]):
                    link.bind_repository(github_id)

        try:
            current = prepared.modify_model("repo_links", publication_id, RepoLink, restore, in_group=True)
        except PreparedRowMissing:
            continue
        current_ids = {link.repository_citation for link in current.links}
        for link in pending[publication_id]:
            url = normalize_repo_url(link["url"])
            if pins.get(url) is not None and (url, pins[url]) in current_ids:
                link["repository_github_id"] = pins[url]
                link.pop("repository_candidate_github_id", None)
                link.pop("repository_history_pending", None)


def _save_restored_claim(prepared: PreparedStore, repo: dict, publication_id: str) -> bool:
    """Persist a confirmed candidate's implementation before clearing its pending status."""
    def claim(current: Repository) -> None:
        if current.github_id != repo["github_id"]:
            raise PreparedRowMissing(repo["id"])
        current.add_automatic_publication(publication_id)

    try:
        current = prepared.modify_model("repositories", repo["id"], Repository, claim, in_group=True)
    except PreparedRowMissing:
        return False
    repo.update(current.model_dump(include={"publication_ids", "automatic_publication_ids", "curated_publication_ids"}))
    return True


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

    data_dir = Path(args.dir or settings.data_dir)
    client = Neo4jClient(args.uri, args.user, args.password)
    try:
        create_constraints(client)
        load_csv_dir(client, data_dir)
    finally:
        client.close()


if __name__ == "__main__":
    main()
