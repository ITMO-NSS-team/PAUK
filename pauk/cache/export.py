"""Snapshots the graph from Neo4j into flat structures on disk."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Collection
from functools import partial
from pathlib import Path

from neo4j import GraphDatabase
from neo4j.exceptions import ServiceUnavailable, SessionExpired, TransientError

from pauk.settings import Settings

from .graph_snapshot import dated_snapshot_path, latest_snapshot, read_snapshot, write_snapshot
from .snapshot_schema import SNAPSHOT_COLUMNS, validate_snapshot

logger = logging.getLogger(__name__)

CYPHER_RETRIES = 5

SNAPSHOT_GROUPS: dict[str, tuple[str, ...]] = {
    "persons": ("persons", "authorship", "person_depts", "repo_persons"),
    "publications": (
        "publications",
        "authorship",
        "pub_depts",
        "repo_pubs",
        "mentions_repos",
        "mentions_candidates",
        "pub_versions",
    ),
    "repos": ("repositories", "repo_pubs", "repo_persons", "repo_depts", "mentions_repos"),
    "departments": ("departments", "person_depts", "pub_depts", "repo_depts"),
    "organizations": ("organizations",),
}
"""Tables per `--only` group: an entity plus every table referencing it, so no edge dangles."""

CYPHER_RETRY_BACKOFF_STEP_SECONDS = 5
"""Linear backoff step between retries (5, 10, 15, ... seconds)."""


def _execute_retrying(driver, query, **params):
    """Runs one Cypher query, retrying on transient network failures.

    Args:
        driver: An open Neo4j driver (`neo4j.Driver`).
        query: Cypher query text.
        **params: Named query parameters, passed through to `driver.execute_query`.

    Returns:
        A list of `neo4j.Record` - raw result rows, not yet turned into
        dicts (`cypher_dict()` does that).

    Raises:
        ServiceUnavailable | SessionExpired | TransientError | OSError:
            if the failure repeats `CYPHER_RETRIES` times with no success.
    """
    for attempt in range(1, CYPHER_RETRIES + 1):
        try:
            t0 = time.time()
            records, _, _ = driver.execute_query(query, **params)
            logger.info(
                "  %d   %.1f s: %s…",
                len(records),
                time.time() - t0,
                query.lstrip()[:60],
            )
            return records
        except (ServiceUnavailable, SessionExpired, TransientError, OSError) as exc:
            if attempt == CYPHER_RETRIES:
                raise
            wait = CYPHER_RETRY_BACKOFF_STEP_SECONDS * attempt
            logger.warning(
                "  (%s: %s),  %d/%d,  %d s",
                type(exc).__name__,
                exc,
                attempt,
                CYPHER_RETRIES,
                wait,
            )
            time.sleep(wait)


def cypher_dict(driver, query, **params) -> list[dict]:
    """Runs a query with retries, rows as dicts keyed by Cypher column name.

    Args:
        driver: An open Neo4j driver.
        query: Cypher query text.
        **params: Named query parameters.

    Returns:
        A list of dicts, one per result row, keyed by `RETURN` column alias.

    Example:
        >>> cypher_dict(driver, "MATCH (p:Person {is_itmo: true}) RETURN p.id AS id, p.name_ru AS name_ru")
        [{'id': 'A1', 'name_ru': 'Ivanov'}]
    """
    return [r.data() for r in _execute_retrying(driver, query, **params)]


def load_db(driver, tables: Collection[str] | None = None) -> dict[str, list]:
    """Reads the whole graph into the flat structures `build_graph_data()` expects.

    Args:
        driver: An open Neo4j driver.
        tables: Only these tables (names as in the result); `None` - all of them.

    Returns:
        A flat dict of fourteen tables. GraphDataBuilder consumes the entity
        and relationship tables, including confirmed rows of `pub_versions`
        (also used by the offline project overview). The snapshot retains every
        version status; `organizations`, `mentions_repos` and
        `mentions_candidates` have no consumer yet.
    """
    # Deferred so `tables` can pick a subset without running the rest.
    queries: dict[str, Callable[[], list[dict]]] = {}

    queries["persons"] = partial(
        cypher_dict,
        driver,
        "MATCH (p:Person) "
        "RETURN "
        # required
        "p.id AS id, "
        "coalesce(p.is_itmo, false) AS is_itmo, "
        # public
        "p.openalex_id AS openalex_id, "
        # both (split into public/private)
        "p.surname_ru AS surname_ru, "
        "p.first_name_ru AS first_name_ru, "
        "p.second_name_ru AS second_name_ru, "
        "p.surname_en AS surname_en, "
        "p.first_name_en AS first_name_en, "
        "p.second_name_en AS second_name_en, "
        # private
        "p.name_ru AS name_ru, "
        "p.name_en AS name_en, "
        "p.name_variants AS name_variants, "
        "p.other_names AS other_names, "
        "p.degree AS degree, "
        "p.github AS github, "
        "p.orcid AS orcid, "
        "p.google_scholar AS google_scholar, "
        "p.email AS email, "
        "p.affiliations AS affiliations, "
        # service
        "toString(p.created_at) AS created_at, "
        "toString(p.updated_at) AS updated_at",
    )

    queries["publications"] = partial(
        cypher_dict,
        driver,
        "MATCH (pub:Publication) "
        "RETURN "
        # required
        "pub.id AS id, "
        # public
        "pub.title AS title, "
        "pub.type AS type, "
        "pub.fields AS fields, "
        "pub.journal AS journal, "
        "pub.doi AS doi, "
        "pub.has_code AS has_code, "
        "pub.code_url AS code_url, "
        "pub.funding AS funding, "
        "pub.sources AS sources, "
        "pub.source_keys AS source_keys, "
        "pub.identifiers AS identifiers, "
        "pub.source_records AS source_records, "
        "pub.openalex_url AS openalex_url, "
        "pub.abstract AS abstract, "
        "pub.versions AS versions, "
        "pub.year AS year, "
        "toString(pub.publication_date) AS publication_date, "
        # service
        "toString(pub.created_at) AS created_at, "
        "toString(pub.updated_at) AS updated_at",
    )

    queries["repositories"] = partial(
        cypher_dict,
        driver,
        "MATCH (r:Repository) "
        "OPTIONAL MATCH (r)-[:OWNED_BY]->(gh:GitHubProfile) "
        "RETURN "
        # required
        "r.id AS id, "
        # public
        "r.name AS name, "
        "r.url AS url, "
        "r.description AS description, "
        "r.stars_num AS stars_num, "
        "r.has_readme AS has_readme, "
        "r.license AS license, "
        "r.contributors AS contributors, "
        "r.language AS language, "
        "r.topics AS topics, "
        "r.archived AS archived, "
        "r.forks_num AS forks_num, "
        "r.is_fork AS is_fork, "
        "gh.login AS owner, "
        "gh.type AS owner_type, "
        "gh.name AS owner_name, "
        "gh.description AS owner_description, "
        "gh.company AS owner_company, "
        "r.department_ids AS department_ids, "
        "r.auto_department_ids AS auto_department_ids, "
        # service
        "toString(r.access_date) AS access_date, "
        "toString(r.last_updated) AS last_updated, "
        "toString(r.created_at) AS created_at, "
        "toString(r.updated_at) AS updated_at",
    )

    queries["departments"] = partial(
        cypher_dict,
        driver,
        "MATCH (d:Department) "
        "RETURN "
        # required
        "d.id AS id, "
        # public
        "d.name_ru AS name_ru, "
        "d.name_en AS name_en, "
        "d.name_variants AS name_variants, "
        "d.context_aliases AS context_aliases, "
        "d.kind AS kind",
    )

    queries["organizations"] = partial(
        cypher_dict,
        driver,
        "MATCH (o:Organization) "
        "RETURN "
        # required
        "o.id AS id, "
        # public
        "o.name_ru AS name_ru, "
        "o.name_en AS name_en, "
        "o.ror_id AS ror_id, "
        "o.country AS country, "
        "o.type AS type",
    )

    queries["authorship"] = partial(
        cypher_dict,
        driver,
        "MATCH (p:Person)-[rel:AUTHORED]->(pub:Publication) "
        "RETURN "
        # required
        "pub.id AS pid, "
        "p.id AS per, "
        # public
        "rel.position AS position, "
        "rel.institution_rors AS institution_rors, "
        "rel.is_corresponding AS is_corresponding",
    )

    queries["person_depts"] = partial(
        cypher_dict,
        driver,
        "MATCH (p:Person {is_itmo: true})-[:BELONGS_TO]->(d:Department) "
        "RETURN "
        # required
        "p.id AS per, "
        "d.id AS did",
    )

    queries["pub_depts"] = partial(
        cypher_dict,
        driver,
        "MATCH (pub:Publication)-[:PRODUCED_BY]->(d:Department) "
        "RETURN "
        # required
        "pub.id AS pid, "
        "d.id AS did "
        "ORDER BY d.id",
    )

    queries["repo_pubs"] = partial(
        cypher_dict,
        driver,
        "MATCH (r:Repository)-[:IMPLEMENTS]->(pub:Publication) "
        "RETURN "
        # required
        "r.id AS rid, "
        "pub.id AS pid",
    )

    queries["mentions_repos"] = partial(
        cypher_dict,
        driver,
        "MATCH (pub:Publication)-[rel:MENTIONS_LINK]->(r:Repository) "
        "RETURN "
        # required
        "pub.id AS pid, "
        "r.id AS rid, "
        # public
        "rel.is_relevant AS is_relevant",
    )

    queries["mentions_candidates"] = partial(
        cypher_dict,
        driver,
        "MATCH (pub:Publication)-[rel:MENTIONS_LINK]->(lc:LinkCandidate) "
        "RETURN "
        # required
        "pub.id AS pid, "
        # public
        "lc.url AS url, "
        "lc.host AS host, "
        "rel.is_relevant AS is_relevant",
    )

    queries["repo_persons"] = partial(
        cypher_dict,
        driver,
        "MATCH (p:Person {is_itmo: true})-[rel:CONTRIBUTED_TO]->(r:Repository) "
        "RETURN "
        # required
        "r.id AS rid, "
        "p.id AS per, "
        # public
        "rel.role AS role",
    )

    queries["repo_depts"] = partial(
        cypher_dict,
        driver,
        "MATCH (r:Repository)-[:DEVELOPED_BY]->(d:Department) "
        "RETURN "
        # required
        "r.id AS rid, "
        "d.id AS did "
        "ORDER BY d.id",
    )

    queries["pub_versions"] = partial(
        cypher_dict,
        driver,
        "MATCH (version:Publication)-[rel:IS_VERSION]->(pub:Publication) "
        "RETURN "
        # required
        "version.id AS version_pid, "
        "pub.id AS pid, "
        # public
        "rel.bucket AS bucket, "
        "rel.mergeable AS mergeable, "
        "rel.status AS status",
    )

    unknown = set(tables or ()) - queries.keys()
    if unknown:
        raise ValueError(f"unknown snapshot tables: {sorted(unknown)}")
    graph = {name: query() for name, query in queries.items() if tables is None or name in tables}
    validate_snapshot(graph, tables=graph.keys(), fresh_export=True)
    return graph


class GraphSnapshotExporter:
    """Entry point for `pauk cache export`: Neo4j -> a snapshot file on disk."""

    def __init__(self, config: Settings) -> None:
        """Stores connection config - the driver itself only opens in `export()`.

        Args:
            config: Project settings, in particular `neo4j_uri`/`neo4j_user`/
                `neo4j_password` and `cache_dir` (default snapshot location).
        """
        self.config = config

    def export(self, path: Path | None = None, only: Collection[str] | None = None) -> Path:
        """Snapshots the graph from Neo4j and atomically writes it to disk.

        Args:
            path: Where to write the snapshot. Defaults to a dated file in
                `cache_dir` (see `dated_snapshot_path`).
            only: `SNAPSHOT_GROUPS` keys. Re-reads just their tables and takes
                every other table from the newest snapshot in `cache_dir`,
                which is left untouched; `None` - the whole graph.

        Returns:
            The final path the snapshot was written to.

        Raises:
            ValueError: the Neo4j password is empty (`NEO4J_PASSWORD` unset),
                an unknown group, or the base snapshot lacks a table that
                isn't being re-read.
            FileNotFoundError: `only` is given but there is no snapshot to base it on.
        """
        if not self.config.neo4j_password:
            raise ValueError("Neo4j password is empty - set NEO4J_PASSWORD in .env")
        base: dict[str, list] = {}
        tables: set[str] | None = None
        if only:
            unknown = set(only) - SNAPSHOT_GROUPS.keys()
            if unknown:
                raise ValueError(f"unknown snapshot groups: {sorted(unknown)}, known: {sorted(SNAPSHOT_GROUPS)}")
            tables = {table for group in only for table in SNAPSHOT_GROUPS[group]}
            base_path = latest_snapshot(self.config.cache_dir)
            base = read_snapshot(base_path, tables=SNAPSHOT_COLUMNS.keys() - tables)
            logger.info(
                "cache export --only %s: re-reading %s, the rest from %s", ",".join(only), sorted(tables), base_path
            )

        # Resolved so a relative --output does not depend on the working directory.
        target = (path or dated_snapshot_path(self.config.cache_dir)).resolve()
        driver = GraphDatabase.driver(
            self.config.neo4j_uri,
            auth=(self.config.neo4j_user, self.config.neo4j_password),
        )
        try:
            driver.verify_connectivity()  # fail fast with a clear error, not on the first real query
            fresh = load_db(driver, tables)
            for name, rows in fresh.items():
                old_rows = base.get(name)
                if isinstance(old_rows, list):
                    logger.info("  %s: %d -> %d rows", name, len(old_rows), len(rows))
            write_snapshot(target, {**base, **fresh})
        finally:
            driver.close()
        return target
