import json
import logging
from collections.abc import Iterator
from itertools import zip_longest
from typing import TYPE_CHECKING, LiteralString, cast

from neo4j import GraphDatabase, ManagedTransaction, Result
from neo4j.exceptions import ConstraintError

from pauk.aliases import flatten_merges
from pauk.models.person import distinct_github_logins
from pauk.pipeline.membership import ITMO_ROR_ID, POLICY_VERSION, normalize_ror, source_observed_at

from .implementation_code import implementation_code_properties
from .mention_assessments import ASSESSMENTS, merge_assessments, withdraw_assessments
from .validation import CsvNodeError, usable_repository_name, validate_repository_name, validate_repository_url

if TYPE_CHECKING:
    from .implementation_edits import ImplementationChange

logger = logging.getLogger(__name__)

CHUNK_SIZE = 2000
type CandidatePromotion = tuple[str, str] | tuple[str, str, str]

# false and [] are meaningful values rather than missing data. Keep this
# explicit per graph label so newly added fields do not acquire lossy behaviour.
BOOLEAN_MERGE_FIELDS = {
    "Person": {"is_itmo"},
    "Publication": {"has_code"},
    "Repository": {"has_readme"},
}
LIST_MERGE_FIELDS = {
    "Person": {"name_variants", "other_names", "emails", "merged_ids", "github_accounts"},
    "Publication": {"fields", "merged_ids", "pdf_urls", "sources", "source_keys"},
    "Repository": {"cited_urls", "contributors", "merged_ids"},
}
JSON_LIST_MERGE_FIELDS = {
    "Person": {"affiliations", "identifiers"},
    "Publication": {"funding", "versions", "identifiers", "source_records"},
}

MEMBERSHIP_FIELDS = {
    "membership_status", "membership_policy", "membership_evidence", "membership_source_coverage",
    "membership_owner_sources",
}


def _membership_evidence(properties: dict) -> list[dict] | None:
    value = properties.get("membership_evidence", [])
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return None
    return value if isinstance(value, list) and all(isinstance(item, dict) for item in value) else None


def _owner_sources(properties: dict) -> list[dict]:
    rows = properties.get("membership_owner_sources", [])
    if isinstance(rows, str):
        try:
            rows = json.loads(rows)
        except (ValueError, TypeError):
            return []
    return rows if isinstance(rows, list) and all(isinstance(row, dict) for row in rows) else []


def _negative_sources_complete(properties: dict) -> bool:
    manifests = _owner_sources(properties)
    owners = {row.get("source_person_id") for row in manifests}
    scope = {properties.get("id"), *(properties.get("merged_ids") or [])} - {None}
    if not manifests or not scope <= owners or None in owners or "" in owners:
        return False
    expected = set()
    for row in manifests:
        if row.get("policy") != POLICY_VERSION:
            return False
        for field, source in (("work_ids", "openalex_work"), ("orcid_ids", "orcid")):
            identifiers = row.get(field)
            if not isinstance(identifiers, list) or any(not isinstance(value, str) or not value for value in identifiers):
                return False
            expected.update((source, row["source_person_id"], value) for value in identifiers)
    coverage = _source_coverage(properties)
    # An observation outside the inventory proves that its assessment was partial.
    return set(coverage) == expected and all(row.get("supports_itmo") is False for row in coverage.values())


def _completed_membership(properties: dict) -> bool:
    evidence = _membership_evidence(properties)
    status = properties.get("membership_status")
    return (
        properties.get("membership_policy") == POLICY_VERSION
        and evidence is not None
        and (
            (status == "supported" and bool(evidence) and all(
                item.get("source") in {"openalex_work", "orcid"}
                and normalize_ror(item.get("ror")) == ITMO_ROR_ID for item in evidence
            ))
            or (status == "unsupported" and not evidence and _negative_sources_complete(properties))
        )
    )


def _source_key(row: dict) -> tuple | None:
    key = (row.get("source"), row.get("source_person_id"), row.get("source_id"))
    return key if all(isinstance(value, str) and value for value in key) else None


def _source_coverage(properties: dict) -> dict[tuple, dict]:
    rows = properties.get("membership_source_coverage", [])
    if isinstance(rows, str):
        try:
            rows = json.loads(rows)
        except (ValueError, TypeError):
            return {}
    if not isinstance(rows, list):
        return {}
    return {key: row for row in rows if isinstance(row, dict) and (key := _source_key(row))}


def _covers_source(stored: dict, incoming: dict, key: tuple | None) -> bool:
    if key not in incoming:
        return False
    if key not in stored:
        return True
    previous = source_observed_at(stored.get(key, {}).get("observed_at"))
    observed = source_observed_at(incoming[key].get("observed_at"))
    if previous is None:
        return observed is not None or stored[key] == incoming[key]
    if observed is None:
        return False
    if observed != previous:
        return observed > previous
    return (isinstance(stored[key].get("supports_itmo"), bool)
            and stored[key]["supports_itmo"] == incoming[key].get("supports_itmo"))


def _source_membership_update(first: dict, second: dict) -> tuple[list[dict], list[dict]]:
    """Replace evidence per original source, never per partial person payload."""
    before, after = _source_coverage(first), _source_coverage(second)
    evidence = [row for row in _membership_evidence(first) or []
                if not _covers_source(before, after, _source_key(row))]
    evidence = _union_values(evidence, [row for row in _membership_evidence(second) or []
                                      if _source_key(row) not in before
                                      or _covers_source(before, after, _source_key(row))])
    coverage = dict(before)
    for key, row in after.items():
        if _covers_source(before, after, key):
            coverage[key] = row
    return evidence, list(coverage.values())


def _merge_membership_properties(first: dict, second: dict) -> dict:
    """Fold assessed sources without treating an unknown member as negative."""
    if not (MEMBERSHIP_FIELDS & first.keys() or MEMBERSHIP_FIELDS & second.keys()):
        return {}
    evidence, coverage = _source_membership_update(first, second)
    assessed = [_completed_membership(row) for row in (first, second)]
    manifests = _union_values(_owner_sources(first), _owner_sources(second))
    scope = {first.get("id"), second.get("id"),
             *(first.get("merged_ids") or []), *(second.get("merged_ids") or [])} - {None}
    combined = {"membership_owner_sources": manifests, "membership_source_coverage": coverage,
                "merged_ids": sorted(scope)}
    if evidence and any(done and row.get("membership_status") == "supported"
                       for row, done in zip((first, second), assessed, strict=True)):
        status, is_itmo = "supported", True
    elif all(assessed) and _negative_sources_complete(combined):
        status, is_itmo = "unsupported", False
    else:
        status, is_itmo = "unknown", bool(first.get("is_itmo") or second.get("is_itmo"))
    return {
        "membership_status": status,
        "membership_policy": POLICY_VERSION,
        "membership_evidence": json.dumps(evidence, ensure_ascii=False),
        "membership_source_coverage": json.dumps(coverage, ensure_ascii=False),
        "membership_owner_sources": json.dumps(manifests, ensure_ascii=False),
        "is_itmo": is_itmo,
    }


def _person_membership_update(stored: dict, incoming: dict, node_id: str) -> dict:
    """Only a complete assessment covering the live cluster may retract True."""
    stored, incoming = {**stored, "id": node_id}, {**incoming, "id": node_id}
    stored_scope = {node_id, *(stored.get("merged_ids") or [])}
    incoming_scope = {node_id, *(incoming.get("merged_ids") or [])}
    before, after = _source_coverage(stored), _source_coverage(incoming)
    claims_covered = all(_covers_source(before, after, _source_key(claim))
                         for claim in _membership_evidence(stored) or [])
    stale_source = any(key in before and not _covers_source(before, after, key) for key in after)
    evidence, coverage = _source_membership_update(stored, incoming)
    inventory_covered = all(
        any(new.get("source_person_id") == old.get("source_person_id") and all(
            old.get(field) is None or isinstance(new.get(field), list)
            and set(old[field]) <= set(new[field]) for field in ("work_ids", "orcid_ids")
        ) for new in _owner_sources(incoming)) for old in _owner_sources(stored)
    )
    if (_completed_membership(incoming) and stored_scope <= incoming_scope
            and claims_covered and not stale_source and inventory_covered
            and (incoming["membership_status"] == "supported" or before.keys() <= after.keys())):
        return {
            "membership_status": incoming["membership_status"],
            "membership_policy": POLICY_VERSION,
            "membership_evidence": json.dumps(evidence, ensure_ascii=False),
            "membership_source_coverage": json.dumps(coverage, ensure_ascii=False),
            "membership_owner_sources": json.dumps(_owner_sources(incoming), ensure_ascii=False),
            "is_itmo": incoming["membership_status"] == "supported",
        }
    if (_completed_membership(stored) and incoming_scope <= stored_scope
            and not _completed_membership(incoming) and not after):
        # A legacy import must not resurrect a classification already withdrawn.
        return {key: stored[key] for key in MEMBERSHIP_FIELDS if key in stored} | {
            "is_itmo": stored["membership_status"] == "supported"
        }
    merged = _merge_membership_properties(stored, incoming)
    return merged or {"is_itmo": bool(stored.get("is_itmo") or incoming.get("is_itmo"))}


def _union_values(current: list, extra: list) -> list:
    """Return an order-preserving union that also supports JSON objects."""
    merged = list(current)
    for value in extra:
        if value not in merged:
            merged.append(value)
    return merged


_MENTION_DEFAULTS = {
    "pdf_id": "", "page_number": 0, "context": "", "context_source": "", "reference_label": "",
    "source_relevance": "unknown",
}
_MENTION_PROJECTION = ", ".join("." + key for key in _MENTION_DEFAULTS)
_MENTION_EVIDENCE = f"{_MENTION_PROJECTION}, .{ASSESSMENTS}, .is_relevant, .url_ambiguous"
_MOVE_MENTIONS_END = f"""
    WITH new, old_edges, [old IN old_edges | old{{{_MENTION_EVIDENCE}, .manual_evidence}}] +
         [keep{{{_MENTION_EVIDENCE}, .manual_evidence}}] AS sources
    FOREACH (old IN old_edges | DELETE old)
    WITH new, [s IN sources WHERE any(k IN keys(s) WHERE s[k] IS NOT NULL)] AS sources
    WHERE size(sources) > 1
    RETURN elementId(new) AS edge_id, sources
"""


def _mention_occurrences(source: dict, fields: list[str]) -> Iterator[tuple]:
    """Keep array positions and preserve a scalar legacy quote as unattributed text."""
    columns = [value if isinstance(value := source.get(key), list) else [] for key in fields]
    defaults = [_MENTION_DEFAULTS[key] for key in fields]
    for row in zip_longest(*columns):
        yield tuple(cell if type(cell) is type(default) else default
                    for cell, default in zip(row, defaults, strict=True))
    # A scalar caption or page cannot identify one of several array positions.
    # A scalar quote still supports a mention independently of any known PDF.
    if not any(columns) or isinstance(source.get("context"), str):
        scalars = [source.get(key) for key in fields]
        if any(cell is not None and not isinstance(cell, list) for cell in scalars):
            yield tuple(cell if key != "pdf_id" and type(cell) is type(default) else default
                        for key, cell, default in zip(fields, scalars, defaults, strict=True))


def _merge_mention_occurrences(
    sources: list[dict], *, replace: bool = False, prefer_moved_assessments: bool = False,
) -> dict[str, list]:
    """Merge aligned occurrences, or keep only the latest source's rows with inherited verdicts.

    An unknown value carries no update. A completed uncertain verdict replaces an old verdict.
    """
    sources = [_seed_mention_verdict(source) for source in sources]
    props: dict[str, list] = {}
    if any(isinstance(source.get(ASSESSMENTS), list) for source in sources):
        props[ASSESSMENTS] = merge_assessments(list(reversed(sources)) if prefer_moved_assessments else sources)
    fields = [key for key in _MENTION_DEFAULTS if any(s.get(key) is not None for s in sources)]
    if sum(any(s.get(key) is not None for key in fields) for s in sources) < 2:
        return props
    verdict_index = fields.index("source_relevance") if "source_relevance" in fields else None
    occurrences: dict[tuple, tuple] = {}
    source_keys: dict[tuple, None] = {}
    for source in sources:
        source_keys = {}
        for occurrence in _mention_occurrences(source, fields):
            key = occurrence if verdict_index is None else occurrence[:verdict_index] + occurrence[verdict_index + 1:]
            source_keys[key] = None
            previous = occurrences.get(key)
            if previous is None or verdict_index is None or occurrence[verdict_index] != "unknown":
                occurrences[key] = occurrence
    keys = source_keys if replace else occurrences
    props.update({field: [occurrences[key][i] for key in keys] for i, field in enumerate(fields)})
    return props


def _mention_priority(source: dict) -> tuple:
    """Rank simultaneous assessments of one endpoint, keeping their metadata together."""
    confidence = source.get("llm_confidence")
    return (
        "is_relevant" in source, source.get("is_relevant") is True, source.get("is_relevant") is None,
        confidence if isinstance(confidence, (int, float)) else 0,
        source.get("llm_reason") or "", source.get("classification_status") or "", source.get("availability") or "",
    )


def merge_mention_properties(sources: list[dict]) -> dict:
    """Combine citations for one endpoint without mixing their verdict metadata."""
    if len(sources) == 1:
        return sources[0]
    # The last classified row also supplies the tag for an identical occurrence.
    sources = sorted(sources, key=_mention_priority)
    props = {key: value for source in sources for key, value in source.items()}
    props.update(_merge_mention_occurrences(sources))
    if "manual_evidence" in props:
        props["manual_evidence"] = list(dict.fromkeys(
            quote for source in sources for quote in source.get("manual_evidence") or [] if isinstance(quote, str)
        ))
    if "candidate_urls" in props:
        props["candidate_urls"] = sorted({url for source in sources for url in source.get("candidate_urls") or []})
    if "url_ambiguous" in props:
        props["url_ambiguous"] = all(
            source.get("url_ambiguous") is True for source in sources if "url_ambiguous" in source or "context" in source
        )
    winner = sources[-1]
    if "is_relevant" in winner:
        for field in ("classification_status", "llm_confidence", "llm_reason"):
            if field in props:
                props[field] = winner.get(field)
    return props


def _seed_mention_verdict(source: dict) -> dict:
    """Assign a legacy edge verdict only to a single, fully aligned PDF occurrence."""
    if source.get("source_relevance") is not None or type(source.get("is_relevant")) is not bool:
        return source
    pdf_ids, contexts, pages = (source.get(key) for key in ("pdf_id", "context", "page_number"))
    if (source.get("url_ambiguous") is True
            or not all(isinstance(values, list) for values in (pdf_ids, contexts, pages))
            or len(pdf_ids) != 1 or len(contexts) != 1 or len(pages) != 1):
        return source
    tag = "positive" if source["is_relevant"] else "rejected"
    return {**source, "source_relevance": [tag]}


def _finish_edge_move(tx: ManagedTransaction, result: Result) -> None:
    """Write merged arrays for colliding mentions while the move still holds its write locks."""
    patches = []
    for row in result:
        sources = row["sources"]
        properties = _merge_mention_occurrences(sources, prefer_moved_assessments=True)
        manual_evidence = _union_values(
            [],
            [item for source in sources for item in (source.get("manual_evidence") or [])
             if isinstance(item, str)],
        )
        if manual_evidence:
            properties["manual_evidence"] = manual_evidence
        if properties:
            patches.append({"edge_id": row["edge_id"], "properties": properties})
    if patches:
        tx.run("""
            UNWIND $patches AS patch
            MATCH ()-[r:MENTIONS_LINK]->() WHERE elementId(r) = patch.edge_id
            SET r += patch.properties
        """, patches=patches).consume()


_AUTHORSHIP_EVIDENCE_FIELDS = (
    "is_corresponding", "institution_rors", "institution_source_person_id", "institution_source_id",
)


def _merge_authorship_properties(previous: dict, incoming: dict) -> dict:
    """Combine duplicate observations in row order, including their provenance."""
    merged = {**previous, **incoming}
    for key in ("institution_source_person_id", "institution_source_id"):
        merged[key] = previous.get(key) if previous.get(key) == incoming.get(key) else None
    if previous.get("institution_rors") is not None or incoming.get("institution_rors") is not None:
        merged["institution_rors"] = _union_values(previous.get("institution_rors") or [],
                                                  incoming.get("institution_rors") or [])
    if previous.get("is_corresponding") is not None or incoming.get("is_corresponding") is not None:
        merged["is_corresponding"] = bool(previous.get("is_corresponding") or incoming.get("is_corresponding"))
    return merged


def _union_json_property(field: str, current: list, extra: list) -> list:
    """Merge JSON ledgers, keying identity/provenance entries by identity."""
    key_field = {"identifiers": "normalized_key", "source_records": "key"}.get(field)
    if key_field is None:
        return _union_values(current, extra)
    merged = list(current)
    known = {
        value.get(key_field) for value in current
        if isinstance(value, dict) and value.get(key_field)
    }
    for value in extra:
        key = value.get(key_field) if isinstance(value, dict) else None
        if key and key in known:
            continue
        if value not in merged:
            merged.append(value)
        if key:
            known.add(key)
    return merged


def _merge_duplicate_properties(label: str, canonical: dict, duplicate: dict) -> dict:
    """Build the property updates needed before deleting a duplicate node."""
    updates = {}
    bool_fields = BOOLEAN_MERGE_FIELDS.get(label, set())
    list_fields = LIST_MERGE_FIELDS.get(label, set())
    json_list_fields = JSON_LIST_MERGE_FIELDS.get(label, set())

    for key, duplicate_value in duplicate.items():
        if key in {"id", "created_at", "updated_at"}:
            continue
        if label == "Person" and (key in MEMBERSHIP_FIELDS or key == "github_accounts"):
            continue
        if label == "Publication" and key == "abstract_provenance":
            continue
        canonical_value = canonical.get(key)
        if label == "Repository" and key == "name":
            if not usable_repository_name(canonical_value) and usable_repository_name(duplicate_value):
                updates[key] = duplicate_value
        elif key in bool_fields:
            if canonical_value is not None or duplicate_value is not None:
                merged = bool(canonical_value) or bool(duplicate_value)
                if merged != canonical_value:
                    updates[key] = merged
        elif key in list_fields:
            if isinstance(duplicate_value, list):
                current = canonical_value if isinstance(canonical_value, list) else []
                merged = _union_values(current, duplicate_value)
                if key == "merged_ids":
                    # Historical aliases may include the survivor; never make it its own alias.
                    merged = [value for value in merged if value != canonical.get("id")]
                if merged != canonical_value:
                    updates[key] = merged
        elif key in json_list_fields:
            try:
                current = json.loads(canonical_value) if canonical_value is not None else []
                extra = json.loads(duplicate_value) if duplicate_value is not None else []
            except (TypeError, json.JSONDecodeError):
                # A malformed/non-list JSON value is treated as a scalar: a
                # non-null canonical value still wins rather than being lost.
                current = extra = None
            if isinstance(current, list) and isinstance(extra, list):
                merged = _union_json_property(key, current, extra)
                encoded = json.dumps(merged, ensure_ascii=False)
                if encoded != canonical_value:
                    updates[key] = encoded
        elif canonical_value is None:
            updates[key] = duplicate_value
    if label == "Publication" and "abstract" in updates:
        updates["abstract_provenance"] = duplicate.get("abstract_provenance")
    if label == "Person":
        updates.update(_merge_membership_properties(canonical, duplicate))
        accounts = distinct_github_logins(
            canonical.get("github"), *(canonical.get("github_accounts") or []),
            duplicate.get("github"), *(duplicate.get("github_accounts") or []),
        )
        if accounts and accounts != canonical.get("github_accounts"):
            updates["github_accounts"] = accounts
        addresses = updates.get("emails", canonical.get("emails")) or []
        merged = _union_values(addresses, [
            value for value in (canonical.get("email"), duplicate.get("email")) if value
        ])
        if merged and merged != canonical.get("emails"):
            updates["emails"] = merged
    return updates


def resolve_folded_id(client, label: str, node_id: str) -> str:
    """Resolve an individual ID without loading every fold for its label."""
    seen = {node_id}
    while target := client.fetch_canonical_id(label, node_id):
        if target in seen:
            raise ValueError(f"{label} merge cycle: {target}")
        seen.add(target)
        node_id = target
    return node_id


def _preserve_merged_person_lists(stored: dict, incoming: dict) -> dict:
    """A source row cannot retract list evidence contributed by a graph fold.

    Ordinary, unmerged rows still replace their lists. Explicit edits and
    unmerge use the plain node upsert and can therefore remove stale values.
    """
    props = dict(incoming)
    if not stored.get("merged_ids"):
        return props
    combined = {**stored, **_merge_duplicate_properties("Person", stored, incoming)}
    for field in LIST_MERGE_FIELDS["Person"] | JSON_LIST_MERGE_FIELDS["Person"]:
        if field in combined:
            props[field] = combined[field]
    if "github_accounts" in incoming:
        props["github_accounts"] = distinct_github_logins(
            incoming.get("github", stored.get("github")), *incoming["github_accounts"],
            *(props.get("github_accounts") or []),
        )
    return props


def chunked(seq: list, size: int = CHUNK_SIZE):
    """Yield slices of at most size items."""
    for i in range(0, len(seq), size):
        yield seq[i : i + size]


class Neo4jClient:
    """Thin wrapper around batched node/relationship upserts into Neo4j.

    The constructor only opens a driver connection; it does not create
    constraints. Call schema.create_constraints() explicitly before loading
    any data (see pauk/graph/schema.py).
    """

    def __init__(self, uri: str, user: str, password: str,
                 connection_timeout: float | None = None,
                 retry_time: float | None = None):
        """Open a Neo4j driver connection.

        Args:
            uri: Bolt connection URI, e.g. "bolt://localhost:7687".
            user: Neo4j username.
            password: Neo4j password.
            connection_timeout: Seconds to wait for the connection. The
                driver's own default is generous, and a page rendered for a
                person cannot wait that long.
            retry_time: How long a failed transaction keeps being retried.
                Retries suit a batch job; an unreachable database should be
                reported to a waiting person at once.

        Raises:
            ValueError: If password is empty. Settings.neo4j_password
                defaults to "" when NEO4J_PASSWORD isn't set, which would
                otherwise fail late with an opaque driver auth error
                instead of a clear one here.
        """
        if not password:
            raise ValueError("Neo4j password is empty - set NEO4J_PASSWORD in .env")
        options = {}
        if connection_timeout is not None:
            options["connection_timeout"] = connection_timeout
        if retry_time is not None:
            options["max_transaction_retry_time"] = retry_time
        self.driver = GraphDatabase.driver(uri, auth=(user, password), **options)

    def close(self):
        """Close the underlying driver connection."""
        self.driver.close()

    def upsert_nodes_batch(self, labels: str | list[str], nodes: list[tuple[str, dict]],
                           *, csv_ordered: bool = False):
        """Create or update a batch of nodes in one query.

        Args:
            labels: A single label ("Publication") or a list of labels to
                combine (["Repository", "Deprecated"]).
            nodes: List of (node_id, properties) tuples.
            csv_ordered: Apply CSV rows in order and roll back ambiguous matches.
        """
        if not nodes:
            return

        label_str = ":".join(labels) if isinstance(labels, list) else labels

        batch = []
        for idx, (node_id, properties) in enumerate(nodes):
            props_clean = {k: v for k, v in properties.items() if k not in ("id", "created_at", "updated_at")}
            batch.append({"node_id": node_id, "properties": props_clean})
            if csv_ordered:
                batch[-1].update(idx=idx, check_name=not usable_repository_name(props_clean.get("name")),
                                 check_url=not usable_repository_name(props_clean.get("url")))

        merge = f"""
            MERGE (n:{label_str} {{id: row.node_id}})
            ON CREATE SET n += row.properties, n.created_at = datetime(), n.updated_at = datetime()
            ON MATCH SET  n += row.properties, n.updated_at = datetime()
        """
        if csv_ordered:
            # Capture each row's identity before another row can update the same node.
            query = cast(LiteralString, f"""
                UNWIND $batch AS row
                WITH row ORDER BY row.idx
                CALL {{
                    WITH row
                    {merge}
                    RETURN CASE WHEN (row.check_name OR row.check_url) AND n:Repository
                           THEN {{name: n.name, url: n.url}} END AS repository
                }}
                RETURN count(*) AS matched, collect(DISTINCT repository) AS repositories
            """)
        else:
            query = cast(LiteralString, f"UNWIND $batch AS row {merge}")

        def write(tx):
            result = tx.run(query, batch=batch)
            if csv_ordered:
                outcome = result.single(strict=True)
                if outcome["matched"] != len(batch):
                    raise CsvNodeError("CSV labels and id match more than one node")
                for repository in outcome["repositories"]:
                    validate_repository_name(repository["name"])
                    validate_repository_url(repository["url"])

        with self.driver.session() as session:
            session.execute_write(write)

    def upsert_csv_node(self, labels: str, node_id: str, properties: dict) -> None:
        """Guard repository identity, including matches through secondary labels.

        Omitted identity fields are checked under a write lock on the exact MERGE
        labels, so a concurrent delete cannot turn an update into a creation.
        Explicit invalid identity fields reject the entire row before writing anything.
        """
        repository_requested = "Repository" in labels.split(":")
        if repository_requested and "url" in properties:
            validate_repository_url(properties["url"])
        if repository_requested and "name" in properties:
            validate_repository_name(properties["name"])
            try:
                self.upsert_nodes_batch(labels, [(node_id, properties)], csv_ordered=True)
            except ConstraintError as exc:
                raise CsvNodeError("CSV node violates a uniqueness constraint") from exc
            return

        clean = {key: value for key, value in properties.items()
                 if key not in ("id", "created_at", "updated_at")}
        match = (f"MATCH (n:{labels} {{id: $node_id}})" if repository_requested else
                 f"MERGE (n:{labels} {{id: $node_id}}) ON CREATE SET n.created_at = datetime()")
        lock = cast(LiteralString, f"""
            {match}
            SET n.__pauk_edit_lock = true
            REMOVE n.__pauk_edit_lock
            RETURN n.name AS name, n.url AS url, labels(n) AS labels, elementId(n) AS element_id
        """)
        write = cast(LiteralString, """
            MATCH (n) WHERE elementId(n) = $element_id
            SET n += $properties, n.updated_at = datetime()
        """)

        def update(tx):
            matches = tx.run(lock, node_id=node_id).fetch(2)
            if len(matches) > 1:
                raise CsvNodeError("CSV labels and id match more than one node")
            existing = matches[0] if matches else None
            if repository_requested or (existing is not None and "Repository" in existing.get("labels", [])):
                validate_repository_name(properties.get("name", existing["name"] if existing else None))
                validate_repository_url(properties.get("url", existing["url"] if existing else None))
            tx.run(write, element_id=existing["element_id"], properties=clean).consume()

        try:
            with self.driver.session() as session:
                session.execute_write(update)
        except ConstraintError as exc:
            raise CsvNodeError("CSV node violates a uniqueness constraint") from exc

    def update_node_properties(self, label: str, node_id: str, properties: dict,
                               expected_updated_at: object | None = None) -> tuple[dict | None, dict | None]:
        """Update an existing node under a write lock, returning before/after.

        Missing nodes return `(None, None)`; a stale version returns the
        current properties and no after-image. The temporary property takes
        the lock before reading the version and is removed in the same query.
        """
        clean = {name: value for name, value in properties.items()
                 if name not in ("id", "created_at", "updated_at")}
        lock = cast(LiteralString, f"""
            MATCH (n:{label} {{id: $node_id}})
            SET n.__pauk_edit_lock = true
            REMOVE n.__pauk_edit_lock
            RETURN properties(n) AS props
        """)
        write = cast(LiteralString, f"""
            MATCH (n:{label} {{id: $node_id}})
            WITH n, datetime.realtime() AS stamp
            SET n += $properties,
                n.updated_at = CASE WHEN n.updated_at >= stamp
                    THEN n.updated_at + duration({{nanoseconds: 1}}) ELSE stamp END
            RETURN properties(n) AS props
        """)

        def update(tx):
            row = tx.run(lock, node_id=node_id).single()
            if row is None:
                return None, None
            before = dict(row["props"])
            if (expected_updated_at is not None
                    and str(before.get("updated_at")) != str(expected_updated_at)):
                return before, None
            after = tx.run(write, node_id=node_id, properties=clean).single()
            return before, dict(after["props"])

        with self.driver.session() as session:
            return session.execute_write(update)

    def edit_implementation(
        self, repository_id: str, publication_id: str, *, linked: bool,
        mutate_edge: bool = True, edge_props: dict | None = None,
    ) -> "ImplementationChange":
        """Apply an implementation decision to the publication and its edge."""
        from .implementation_edits import write_implementation

        return write_implementation(
            self.driver, repository_id, publication_id, linked=linked,
            mutate_edge=mutate_edge, edge_props=edge_props,
        )

    def rollback_implementation(
        self, repository_id: str, publication_id: str, change: "ImplementationChange",
    ) -> "ImplementationChange":
        """Restore the properties and edge from before a failed decision."""
        from .implementation_edits import restore_implementation

        return restore_implementation(self.driver, repository_id, publication_id, change)

    def upsert_person_nodes_batch(self, nodes: list[tuple[str, dict]]):
        """Upsert Person nodes, preserving lists contributed by graph folds.

        Legacy rows cannot retract membership. A completed, versioned
        assessment may replace it only when it covers the live cluster.
        """
        if not nodes:
            return

        batch = []
        for node_id, properties in nodes:
            props_clean = {
                k: v for k, v in properties.items()
                if k not in ("id", "created_at", "updated_at", "is_itmo")
            }
            batch.append({
                "node_id": node_id,
                "properties": props_clean,
                "is_itmo": bool(properties.get("is_itmo", False)),
            })

        query = cast(
            LiteralString,
            """
            UNWIND $batch AS row
            MERGE (n:Person {id: row.node_id})
            ON CREATE SET n += row.properties, n.created_at = datetime(), n.updated_at = datetime()
            ON MATCH SET  n += row.properties, n.updated_at = datetime()
            SET n.is_itmo = row.is_itmo
            """,
        )

        def upsert(tx):
            stored = {
                record["id"]: record["props"]
                for record in tx.run(
                    "UNWIND $ids AS id MATCH (n:Person {id: id}) "
                    "RETURN n.id AS id, properties(n) AS props",
                    ids=[row["node_id"] for row in batch],
                )
            }
            prepared = []
            for row in batch:
                previous = stored.get(row["node_id"], {})
                membership = _person_membership_update(
                    previous, {**row["properties"], "is_itmo": row["is_itmo"]}, row["node_id"]
                )
                props = _preserve_merged_person_lists(previous, row["properties"])
                props = {key: value for key, value in props.items() if key not in MEMBERSHIP_FIELDS}
                props.update({key: value for key, value in membership.items() if key != "is_itmo"})
                prepared.append({**row, "properties": props, "is_itmo": membership["is_itmo"]})
                # The same id can occur more than once in an import batch.
                stored[row["node_id"]] = {**previous, **props, "is_itmo": membership["is_itmo"]}
            tx.run(query, batch=prepared).consume()

        with self.driver.session() as session:
            session.execute_write(upsert)

    def promote_link_candidates_batch(self, candidates: list[CandidatePromotion]) -> None:
        """Replace resolved LinkCandidates with their Repository targets.

        A publish performed while GitHub enrichment failed creates a
        LinkCandidate. On a later successful retry, preserve any existing
        MENTIONS_LINK properties while moving those relationships to the
        Repository, then remove the candidate if nothing else references it.

        Args:
            candidates: (candidate_id, repository_url) pairs, optionally scoped by publication ID.
        """
        if not candidates:
            return

        batch = [
            {"candidate_id": candidate_id, "repository_url": repository_url,
             "publication_id": publication[0] if publication else None}
            for candidate_id, repository_url, *publication in candidates
        ]
        move_query = cast(
            LiteralString,
            f"""
            UNWIND $batch AS row
            MATCH (candidate:LinkCandidate {{id: row.candidate_id}})
            MATCH (repository:Repository {{url: row.repository_url}})
            MATCH (publication:Publication)-[old:MENTIONS_LINK]->(candidate)
            WHERE row.publication_id IS NULL OR publication.id = row.publication_id
            WITH publication, repository, old ORDER BY candidate.id, elementId(old)
            WITH publication, repository, collect(old) AS old_edges
            MERGE (publication)-[new:MENTIONS_LINK]->(repository)
            ON CREATE SET new.created_at = coalesce(old_edges[0].created_at, datetime())
            WITH new, old_edges, properties(new) AS keep
            FOREACH (old IN old_edges | SET new += properties(old))
            SET new.updated_at = datetime()
            {_MOVE_MENTIONS_END}
            """,
        )
        cleanup_query = cast(
            LiteralString,
            """
            UNWIND $batch AS row
            MATCH (candidate:LinkCandidate {id: row.candidate_id})
            WHERE NOT (candidate)--()
            DELETE candidate
            """,
        )

        def promote(tx):
            _finish_edge_move(tx, tx.run(move_query, batch=batch))
            tx.run(cleanup_query, batch=batch).consume()

        with self.driver.session() as session:
            session.execute_write(promote)

    def _fold_nodes_batch(self, label: str, merges: list[tuple[str, str]],
                          outgoing: tuple[tuple[str, str], ...],
                          incoming: tuple[tuple[str, str], ...] = ()) -> int:
        """Fold duplicate nodes of one label into their canonical node.

        The dedup enrichment stage records the ids it merged away on the
        surviving row (merged_ids). A publish performed before the merge may
        still hold a node for such an id: move its relationships onto the
        canonical node (existing canonical relationships win, the duplicate's
        properties only fill gaps) and delete the duplicate. Rows whose
        duplicate node does not exist are no-ops.

        Args:
            label: Node label being folded, e.g. "Person".
            merges: (duplicate_id, canonical_id) pairs.
            outgoing: (rel_type, target_label) pairs the node points to.
            incoming: (source_label, rel_type) pairs pointing at the node.

        Returns:
            Number of duplicate nodes that were actually removed.
        """
        batch = [
            {"dup_id": dup_id, "canonical_id": canonical_id, "priority": priority}
            for priority, (dup_id, canonical_id) in enumerate(flatten_merges(merges, label=label))
        ]
        if not batch:
            return 0

        # Copy old edge properties, then restore canonical values so they win.
        # is_corresponding is ORed across sources instead of replacing either value.
        corresponding_merge = (
            "SET new.is_corresponding = CASE "
            "WHEN keep.is_corresponding IS NULL "
            "AND none(edge IN old_edges WHERE edge.is_corresponding IS NOT NULL) THEN null "
            "ELSE coalesce(keep.is_corresponding, false) "
            "OR any(edge IN old_edges WHERE coalesce(edge.is_corresponding, false)) END"
            " SET new.institution_rors = CASE "
            "WHEN keep.institution_rors IS NULL "
            "AND all(edge IN old_edges WHERE edge.institution_rors IS NULL) THEN null "
            "ELSE reduce(rors = coalesce(keep.institution_rors, []), edge IN old_edges | "
            "reduce(result = rors, value IN coalesce(edge.institution_rors, []) | "
            "CASE WHEN value IN result THEN result ELSE result + value END)) END"
            " SET new.institution_source_person_id = CASE "
            "WHEN all(edge IN old_edges WHERE edge.institution_source_person_id = "
            "new.institution_source_person_id) "
            "AND ((keep.institution_source_person_id IS NULL AND keep.institution_rors IS NULL) OR "
            "keep.institution_source_person_id = new.institution_source_person_id) "
            "THEN new.institution_source_person_id ELSE null END"
            " SET new.institution_source_id = CASE "
            "WHEN all(edge IN old_edges WHERE edge.institution_source_id = new.institution_source_id) "
            "AND ((keep.institution_source_id IS NULL AND keep.institution_rors IS NULL) "
            "OR keep.institution_source_id = new.institution_source_id) "
            "THEN new.institution_source_id ELSE null END"
        )
        move_queries = [
            cast(
                LiteralString,
                f"""
                UNWIND $batch AS row
                MATCH (dup:{label} {{id: row.dup_id}})-[old:{rel_type}]->(other:{other_label})
                MATCH (canonical:{label} {{id: row.canonical_id}})
                // An edge between the two halves of a fold would become a
                // loop; it goes with the duplicate instead.
                WHERE other <> canonical
                WITH canonical, other, old, row.priority AS priority
                ORDER BY priority, elementId(old)
                WITH canonical, other, collect(old) AS old_edges
                MERGE (canonical)-[new:{rel_type}]->(other)
                ON CREATE SET new.created_at = coalesce(old_edges[0].created_at, datetime())
                WITH new, old_edges, properties(new) AS keep
                FOREACH (old IN reverse(old_edges) | SET new += properties(old))
                SET new += keep
                {corresponding_merge if rel_type == "AUTHORED" else ""}
                SET new.updated_at = datetime()
                {_MOVE_MENTIONS_END if rel_type == "MENTIONS_LINK" else "FOREACH (old IN old_edges | DELETE old)"}
                """,
            )
            for rel_type, other_label in outgoing
        ] + [
            cast(
                LiteralString,
                f"""
                UNWIND $batch AS row
                MATCH (other:{other_label})-[old:{rel_type}]->(dup:{label} {{id: row.dup_id}})
                MATCH (canonical:{label} {{id: row.canonical_id}})
                WHERE other <> canonical
                WITH canonical, other, old, row.priority AS priority
                ORDER BY priority, elementId(old)
                WITH canonical, other, collect(old) AS old_edges
                MERGE (other)-[new:{rel_type}]->(canonical)
                ON CREATE SET new.created_at = coalesce(old_edges[0].created_at, datetime())
                WITH new, old_edges, properties(new) AS keep
                FOREACH (old IN reverse(old_edges) | SET new += properties(old))
                SET new += keep
                {corresponding_merge if rel_type == "AUTHORED" else ""}
                SET new.updated_at = datetime()
                {_MOVE_MENTIONS_END if rel_type == "MENTIONS_LINK" else "FOREACH (old IN old_edges | DELETE old)"}
                """,
            )
            for other_label, rel_type in incoming
        ]
        # Copy node fields in Python: copying dup.id in Cypher would violate uniqueness.
        props_query = cast(
            LiteralString,
            f"""
            UNWIND $batch AS row
            MATCH (dup:{label} {{id: row.dup_id}})
            MATCH (canonical:{label} {{id: row.canonical_id}})
            RETURN row.dup_id AS dup_id, row.canonical_id AS canonical_id,
                   properties(dup) AS dup_props, properties(canonical) AS canonical_props
            """,
        )
        fill_query = cast(
            LiteralString,
            f"""
            UNWIND $rows AS row
            MATCH (canonical:{label} {{id: row.canonical_id}})
            SET canonical += row.fill
            SET canonical.updated_at = datetime()
            """,
        )
        # The canonical node must exist; otherwise deleting the duplicate
        # would lose the entity entirely.
        delete_query = cast(
            LiteralString,
            f"""
            UNWIND $batch AS row
            MATCH (dup:{label} {{id: row.dup_id}})
            MATCH (:{label} {{id: row.canonical_id}})
            DETACH DELETE dup
            RETURN count(dup) AS removed
            """,
        )

        def merge(tx) -> int:
            records = {(record["dup_id"], record["canonical_id"]): record
                       for record in tx.run(props_query, batch=batch)}
            working_props: dict[str, dict] = {}
            fills: dict[str, dict] = {}
            for row in batch:
                record = records.get((row["dup_id"], row["canonical_id"]))
                if record is None:
                    continue
                canonical_id = record["canonical_id"]
                canonical = working_props.setdefault(canonical_id, dict(record["canonical_props"]))
                fill = _merge_duplicate_properties(label, canonical, record["dup_props"])
                # Direct graph folds also need provenance; not every caller
                # has already published a prepared row with merged_ids.
                aliases = fill.get("merged_ids", canonical.get("merged_ids")) or []
                fill["merged_ids"] = [
                    alias for alias in _union_values(aliases, [row["dup_id"]])
                    if alias != canonical_id
                ]
                if fill:
                    canonical.update(fill)
                    fills.setdefault(canonical_id, {}).update(fill)
            fill_rows = [{"canonical_id": canonical_id, "fill": fill}
                         for canonical_id, fill in fills.items()]
            for query in move_queries:
                _finish_edge_move(tx, tx.run(query, batch=batch))
            if fill_rows:
                tx.run(fill_query, rows=fill_rows).consume()
            return tx.run(delete_query, batch=batch).single()["removed"]

        with self.driver.session() as session:
            removed = session.execute_write(merge)
        if removed:
            logger.info("%s: folded %d duplicate node(s) into their canonical node", label, removed)
        return removed

    def fetch_persons_for_dedup(self) -> list[dict]:
        """Every Person node with the fields the person merge rules consume.

        publication_ids carries the AUTHORED targets so the rules can
        compute shared coauthors without a second round-trip, and
        department_ids the same for a shared department.
        """
        query = """
            MATCH (p:Person)
            OPTIONAL MATCH (p)-[:AUTHORED]->(w:Publication)
            OPTIONAL MATCH (p)-[:BELONGS_TO]->(d:Department)
            RETURN p.id AS id, p.openalex_id AS openalex_id, p.identifiers AS identifiers,
                   p.name_raw AS name_raw,
                   p.name_variants AS name_variants, p.other_names AS other_names,
                   p.surname_ru AS surname_ru, p.surname_en AS surname_en,
                   p.first_name_ru AS first_name_ru, p.first_name_en AS first_name_en,
                   p.orcid AS orcid, p.email AS email, p.emails AS emails,
                   p.github AS github,
                   p.google_scholar AS google_scholar, p.merged_ids AS merged_ids,
                   coalesce(p.is_itmo, false) AS is_itmo,
                   p.membership_policy AS membership_policy,
                   collect(DISTINCT w.id) AS publication_ids,
                   collect(DISTINCT d.id) AS department_ids
        """
        with self.driver.session() as session:
            return session.execute_read(
                lambda tx: [dict(record) for record in tx.run(query)])

    def fetch_person_publications_for_dedup(self) -> list[dict]:
        """Read work identity and context once per publication, not per author."""
        query = """
            MATCH (w:Publication)
            WHERE EXISTS { MATCH (:Person)-[:AUTHORED]->(w) }
            RETURN w.id AS id, w.doi AS doi, w.title AS title, w.year AS year,
                   w.merged_ids AS merged_ids, w.schema_version AS schema_version,
                   CASE WHEN w.schema_version >= 2 THEN w.source_records END AS source_records,
                   CASE WHEN coalesce(w.schema_version, 1) < 2 THEN w.versions END AS versions,
                   w.fields AS fields
        """
        with self.driver.session() as session:
            return session.execute_read(
                lambda tx: [dict(record) for record in tx.run(query)])

    def fetch_confirmed_version_pairs(self) -> list[tuple[str, str]]:
        """Read only confirmed version edges, including intermediate publications."""
        query = """
            MATCH (a:Publication)-[:IS_VERSION {status: 'same'}]->(b:Publication)
            RETURN a.id AS a, b.id AS b
        """
        with self.driver.session() as session:
            return session.execute_read(
                lambda tx: [(row["a"], row["b"]) for row in tx.run(query)])

    def fetch_person_authorships_for_dedup(self) -> list[dict]:
        """Bulk source details for the person judge, without per-pair graph reads."""
        query = """
            MATCH (p:Person)
            OPTIONAL MATCH (p)-[authored:AUTHORED]->(w:Publication)
            RETURN p.id AS person_id, p.affiliations AS affiliations,
                   collect(CASE WHEN w IS NULL THEN NULL ELSE {
                       publication_id: w.id, position: authored.position,
                       affiliation: authored.affiliation,
                       affiliation_source: authored.affiliation_source,
                       is_corresponding: authored.is_corresponding
                   } END) AS authorships
        """
        with self.driver.session() as session:
            return session.execute_read(
                lambda tx: [dict(record) for record in tx.run(query)])

    def fetch_publications_for_dedup(self, ids: list[str] | None = None,
                                     *, folded_only: bool = False) -> list[dict]:
        """Every Publication node with the fields the merge rules consume.

        author_count feeds the ranking (between records of one work the
        best-documented one survives); the bibliographic fields and the
        author list feed the version ledger a fold writes onto the
        canonical node before the duplicate disappears.
        """
        query = cast(LiteralString, """
            MATCH (p:Publication)
            """ + (" WHERE p.id IN $ids " if ids is not None else
                   " WHERE size(p.merged_ids) > 0 " if folded_only else "") + """
            OPTIONAL MATCH (a:Person)-[authored:AUTHORED]->(p)
            RETURN p.id AS id, p.schema_version AS schema_version,
                   p.type AS type, p.doi AS doi, p.title AS title,
                   p.journal AS journal, p.venue_type AS venue_type,
                   p.publication_date AS publication_date,
                   p.year AS year, p.openalex_url AS openalex_url,
                   p.pdf_urls AS pdf_urls, p.abstract AS abstract,
                   p.abstract_provenance AS abstract_provenance,
                   p.versions AS versions,
                   p.merged_ids AS merged_ids, count(a) AS author_count,
                   collect(CASE WHEN a IS NULL THEN NULL ELSE
                       {person_id: a.id, name: a.name_raw, position: authored.position}
                   END) AS authors
        """)
        with self.driver.session() as session:
            return session.execute_read(
                lambda tx: [dict(record) for record in tx.run(query, ids=ids)])

    def fetch_version_edges(self, members: tuple[str, str] | None = None
                            ) -> dict[tuple[str, str], dict]:
        if members is None:
            query = "MATCH (src:Publication)-[r:IS_VERSION]->(tgt:Publication)"
        else:
            query = (
                "UNWIND $members AS id MATCH (src:Publication {id: id})"
                "-[r:IS_VERSION]->(tgt:Publication) WHERE tgt.id IN $members"
            )
        query = cast(LiteralString, query + " RETURN src.id AS src, tgt.id AS tgt, properties(r) AS props")
        with self.driver.session(default_access_mode="READ") as session:
            return session.execute_read(lambda tx: {
                (row["src"], row["tgt"]): dict(row["props"])
                for row in tx.run(query, members=members)
            })

    def fetch_legacy_publications(self, known_ids: list[str]) -> list[dict]:
        """Publication snapshots that exist only in the graph.

        These are one-time migration inputs for legacy manual/admin-created
        nodes. Normal publication creation still goes through raw adapters.
        """
        query = """
            MATCH (p:Publication)
            WHERE NOT p.id IN $known_ids
            OPTIONAL MATCH (a:Person)-[authored:AUTHORED]->(p)
            RETURN properties(p) AS properties,
                   collect(CASE WHEN a IS NULL THEN NULL ELSE {
                       person_id: a.id,
                       name: coalesce(a.name_raw, a.name_en, a.name_ru),
                       position: authored.position,
                       affiliation: authored.affiliation,
                       is_corresponding: coalesce(authored.is_corresponding, false)
                   } END) AS authors
        """
        with self.driver.session(default_access_mode="READ") as session:
            return session.execute_read(lambda tx: [
                {
                    "properties": dict(record["properties"]),
                    "authors": [author for author in record["authors"] if author],
                }
                for record in tx.run(query, known_ids=known_ids)
            ])

    def fetch_legacy_persons(self, known_ids: list[str]) -> list[dict]:
        """Person snapshots that exist only in the graph."""
        query = """
            MATCH (p:Person)
            WHERE NOT p.id IN $known_ids
            OPTIONAL MATCH (p)-[authored:AUTHORED]->(w:Publication)
            RETURN properties(p) AS properties,
                   collect(CASE WHEN w IS NULL THEN NULL ELSE {
                       publication_id: w.id,
                       position: authored.position,
                       affiliation: authored.affiliation,
                       affiliation_source: authored.affiliation_source,
                       is_corresponding: coalesce(authored.is_corresponding, false)
                   } END) AS authored
        """
        with self.driver.session(default_access_mode="READ") as session:
            return session.execute_read(lambda tx: [
                {
                    "properties": dict(record["properties"]),
                    "authored": [authorship for authorship in record["authored"] if authorship],
                }
                for record in tx.run(query, known_ids=known_ids)
            ])

    def fetch_publication_fields(self) -> dict[str, set[str]]:
        """Research fields per publication, for the person merge rules."""
        query = """
            MATCH (p:Publication)
            WHERE size(coalesce(p.fields, [])) > 0
            RETURN p.id AS id, p.fields AS fields
        """
        with self.driver.session() as session:
            return session.execute_read(
                lambda tx: {record["id"]: set(record["fields"]) for record in tx.run(query)})

    def fetch_repositories_for_dedup(self) -> list[dict]:
        """Every Repository node with the fields the merge rules consume."""
        query = """
            MATCH (r:Repository)
            OPTIONAL MATCH (r)-[:IMPLEMENTS]->(w:Publication)
            RETURN r.id AS id, r.url AS url, r.github_id AS github_id,
                   r.cited_urls AS cited_urls, r.access_date AS access_date,
                   r.merged_ids AS merged_ids, count(w) AS publication_count
        """
        with self.driver.session() as session:
            return session.execute_read(
                lambda tx: [dict(record) for record in tx.run(query)])

    def fetch_repositories_by_url_path(self, path_fragment: str) -> list[dict]:
        """Return Repository properties whose URL or cited URLs match a lowercased path fragment."""
        query = """
            MATCH (r:Repository)
            WHERE (r.url IS NOT NULL AND r.url IS :: STRING AND toLower(r.url) CONTAINS $fragment)
               OR ANY(u IN coalesce(r.cited_urls, []) WHERE u IS :: STRING AND toLower(u) CONTAINS $fragment)
            RETURN properties(r) AS props
            ORDER BY r.id ASC
        """
        with self.driver.session(default_access_mode="READ") as session:
            return session.execute_read(
                lambda tx: [dict(record["props"]) for record in tx.run(query, fragment=path_fragment)]
            )

    def fetch_repository_references(self) -> list[dict]:
        """Fetch the identifiers used to resolve citations to published repositories."""
        query = """
            MATCH (r:Repository)
            WHERE r.id IS NOT NULL AND r.url IS NOT NULL
            RETURN r.id AS id, r.url AS url, r.github_id AS github_id,
                   r.cited_urls AS cited_urls, r.merged_ids AS merged_ids
        """
        with self.driver.session(default_access_mode="READ") as session:
            return session.execute_read(lambda tx: [dict(record) for record in tx.run(query)])

    def fetch_node_ids(self, label: str) -> set[str]:
        """Return all ids for a label for set-based graph/source comparisons."""
        query = cast(LiteralString, f"MATCH (n:{label}) RETURN n.id AS id")
        with self.driver.session(default_access_mode="READ") as session:
            return session.execute_read(
                lambda tx: {record["id"] for record in tx.run(query) if record["id"] is not None})

    def fetch_relationship_pairs(self, src_label: str, rel_type: str, tgt_label: str,
                                 tgt_match_prop: str = "id", *,
                                 source_ids: set[str] | None = None) -> set[tuple[str, str]]:
        """Edges of one triple, optionally limited to a set of source IDs.

        The far end is reported by whatever the loader matches it on (a
        url for a Repository, a login for a GitHubProfile), so the answer
        can be compared with what the prepared rows ask for without
        translating either side.
        """
        source_query = "UNWIND $ids AS id" if source_ids is not None else ""
        source_filter = " {id: id}" if source_ids is not None else ""
        query = cast(
            LiteralString,
            f"""
            {source_query}
            MATCH (src:{src_label}{source_filter})-[:{rel_type}]->(tgt:{tgt_label})
            RETURN src.id AS src_id, tgt.{tgt_match_prop} AS tgt_id
            """,
        )
        batches = list(chunked(sorted(source_ids))) if source_ids is not None else ([],)
        with self.driver.session(default_access_mode="READ") as session:
            return session.execute_read(lambda tx: {
                (record["src_id"], record["tgt_id"])
                for ids in batches for record in tx.run(query, ids=ids)
                if record["src_id"] is not None and record["tgt_id"] is not None})

    def fetch_merged_id_map(self, label: str) -> dict[str, str]:
        """Map of merged-away id to canonical id stored on `label` nodes.

        The loader uses this after every publish to re-fold ids that an
        older group's rows just resurrected (the group was published before
        a graph-wide dedup folded those ids elsewhere).
        """
        query = cast(
            LiteralString,
            f"""
            MATCH (n:{label})
            WHERE size(coalesce(n.merged_ids, [])) > 0
            UNWIND n.merged_ids AS merged_id
            RETURN merged_id, n.id AS canonical_id
            """,
        )
        with self.driver.session() as session:
            return session.execute_read(
                lambda tx: dict(flatten_merges([
                    (record["merged_id"], record["canonical_id"]) for record in tx.run(query)
                ], label=label)))

    def fetch_person_facts(self, node_ids: list[str]) -> dict[str, dict]:
        """A few decisive fields for the people on one page.

        Asked in one query because the review queue shows them a page at a
        time: bare ids and names leave the reader opening every card to find
        out whether a record is a real researcher or a stub.

        Returns:
            Person id to orcid, email, department name and how many
            publications it authored. Missing values come back as None.
        """
        if not node_ids:
            return {}
        query = cast(
            LiteralString,
            """
            UNWIND $node_ids AS wanted
            MATCH (p:Person {id: wanted})
            OPTIONAL MATCH (p)-[:BELONGS_TO]->(d:Department)
            OPTIONAL MATCH (p)-[:AUTHORED]->(w:Publication)
            RETURN p.id AS id, p.orcid AS orcid, p.email AS email,
                   head(collect(DISTINCT coalesce(d.name_ru, d.name_en))) AS department,
                   count(DISTINCT w) AS works
            """,
        )
        with self.driver.session(default_access_mode="READ") as session:
            rows = session.execute_read(
                lambda tx: list(tx.run(query, node_ids=list(node_ids))))
        return {row["id"]: {"orcid": row["orcid"], "email": row["email"],
                            "department": row["department"], "works": row["works"]}
                for row in rows}

    def fetch_canonical_id(self, label: str, node_id: str, *, require_unique: bool | None = None) -> str | None:
        """Find the survivor for an id whose node no longer exists.

        Uses a targeted lookup instead of loading the full alias map.
        Repository aliases must be unique by default. Callers checking only
        whether an alias exists can explicitly accept any match.
        """
        if require_unique is None:
            require_unique = label == "Repository"
        query = cast(
            LiteralString,
            f"""
            MATCH (n:{label})
            WHERE $node_id IN coalesce(n.merged_ids, [])
            RETURN n.id AS canonical_id
            LIMIT {2 if require_unique else 1}
            """,
        )
        with self.driver.session(default_access_mode="READ") as session:
            matches = session.execute_read(
                lambda tx: [record["canonical_id"] for record in tx.run(query, node_id=node_id)]
            )
        if require_unique and len(matches) > 1:
            return None
        return next(iter(matches), None)

    def merge_person_nodes_batch(self, merges: list[tuple[str, str]]) -> int:
        """Fold duplicate Person nodes into their canonical person."""
        return self._fold_nodes_batch("Person", merges, outgoing=(
            ("AUTHORED", "Publication"),
            ("BELONGS_TO", "Department"),
            ("CONTRIBUTED_TO", "Repository"),
        ))

    def merge_publication_nodes_batch(self, merges: list[tuple[str, str]]) -> int:
        """Fold duplicate Publication nodes into the surviving publication."""
        return self._fold_nodes_batch("Publication", merges, outgoing=(
            ("PRODUCED_BY", "Department"),
            ("MENTIONS_LINK", "Repository"),
            ("MENTIONS_LINK", "LinkCandidate"),
            ("IS_VERSION", "Publication"),
        ), incoming=(
            ("Person", "AUTHORED"),
            ("Repository", "IMPLEMENTS"),
            ("Publication", "IS_VERSION"),
        ))

    def merge_repository_nodes_batch(self, merges: list[tuple[str, str]]) -> int:
        """Fold duplicate Repository nodes into the surviving repository."""
        return self._fold_nodes_batch("Repository", merges, outgoing=(
            ("IMPLEMENTS", "Publication"),
            ("OWNED_BY", "GitHubProfile"),
            ("DEVELOPED_BY", "Department"),
        ), incoming=(
            ("Publication", "MENTIONS_LINK"),
            ("Person", "CONTRIBUTED_TO"),
        ))

    def upsert_relationships_batch(
        self,
        src_label: str,
        tgt_label: str,
        rel_type: str,
        relationships: list[tuple[str, str, dict]],
        tgt_match_prop: str = "id",
        *,
        _tx=None,
    ) -> int:
        """Create or update a batch of relationships in one query.

        Missing target nodes are not auto-created: if `MATCH` can't find the
        target, that relationship silently doesn't materialize. This method
        makes that observable by counting the batch rows whose source and
        target both matched, including when parallel edges already exist. Neo4j's
        `relationships_created` counter is NOT usable for this: it stays 0
        when MERGE finds an already-existing relationship (re-runs, duplicate
        rows in one batch), which is not an error.

        Args:
            src_label: Label of the source node.
            tgt_label: Label of the target node.
            rel_type: Cypher relationship type to create, e.g. "AUTHORED".
            relationships: List of (src_id, tgt_id, rel_properties) tuples.
            tgt_match_prop: Property used to look up the target node, not
                always "id" (e.g. Repository is matched by "url",
                GitHubProfile by "login").

        Returns:
            Number of batch rows whose relationship was created or updated.
            If lower than len(relationships), some source/target nodes
            weren't found.
        """
        if not relationships:
            return 0

        batch = []
        combined_rows: dict[tuple[str, str], dict] = {}
        for src_id, tgt_id, rel_properties in relationships:
            rel_props_clean = {k: v for k, v in rel_properties.items() if k not in ("created_at", "updated_at")}
            key = (src_id, tgt_id)
            if rel_type == "MENTIONS_LINK" and key in combined_rows:
                row = combined_rows[key]
                row["rel_properties"] = merge_mention_properties([row["rel_properties"], rel_props_clean])
                row["input_count"] += 1
                continue
            if rel_type == "AUTHORED" and key in combined_rows:
                row = combined_rows[key]
                row["rel_properties"] = _merge_authorship_properties(row["rel_properties"], rel_props_clean)
                row["input_count"] += 1
                continue
            row = {"src_id": src_id, "tgt_id": tgt_id, "rel_properties": rel_props_clean, "input_count": 1}
            batch.append(row)
            if rel_type in {"AUTHORED", "MENTIONS_LINK"}:
                combined_rows[key] = row

        corresponding_snapshot = ""
        corresponding_merge = ""
        if rel_type == "AUTHORED":
            corresponding_snapshot = (
                ", r.is_corresponding AS was_corresponding, "
                "r.institution_rors AS was_rors, r.institution_source_person_id AS was_owner, "
                "r.institution_source_id AS was_source, "
                "(size(coalesce(src.merged_ids, [])) > 0 OR size(coalesce(tgt.merged_ids, [])) > 0) "
                "AS preserve_corresponding, "
                "(src.membership_policy = $membership_policy "
                "AND src.membership_status = 'unsupported' AND src.is_itmo = false) AS clear_itmo_ror"
            )
            corresponding_merge = (
                "SET r.is_corresponding = CASE "
                "WHEN NOT preserve_corresponding THEN r.is_corresponding "
                "WHEN was_corresponding IS NULL AND row.rel_properties.is_corresponding IS NULL THEN null "
                "ELSE coalesce(was_corresponding, false) "
                "OR coalesce(row.rel_properties.is_corresponding, false) END"
                " SET r.institution_rors = CASE WHEN NOT preserve_corresponding THEN r.institution_rors "
                "WHEN was_rors IS NULL AND r.institution_rors IS NULL THEN null "
                "ELSE reduce(result = coalesce(was_rors, []), value IN coalesce(r.institution_rors, []) | "
                "CASE WHEN value IN result THEN result ELSE result + value END) END"
                " SET r.institution_source_person_id = CASE "
                "WHEN preserve_corresponding AND (was_rors IS NOT NULL OR was_owner IS NOT NULL) "
                "AND (was_owner IS NULL OR r.institution_source_person_id IS NULL "
                "OR was_owner <> r.institution_source_person_id) "
                "THEN null ELSE r.institution_source_person_id END"
                " SET r.institution_source_id = CASE "
                "WHEN preserve_corresponding AND (was_rors IS NOT NULL OR was_source IS NOT NULL) "
                "AND (was_source IS NULL OR r.institution_source_id IS NULL "
                "OR was_source <> r.institution_source_id) "
                "THEN null ELSE r.institution_source_id END"
                # Person upsert already validated every owner and source. Keep the
                # edge union for partial publishes, but retire this withdrawn ROR.
                " SET r.institution_rors = CASE "
                "WHEN coalesce(clear_itmo_ror, false) AND r.institution_rors IS NOT NULL "
                "THEN [value IN r.institution_rors WHERE NOT (trim(toString(value)) =~ $itmo_ror_pattern)] "
                "ELSE r.institution_rors END"
            )
        query = cast(
            LiteralString,
            f"""
            UNWIND $batch AS row
            MATCH (src:{src_label} {{id: row.src_id}})
            MATCH (tgt:{tgt_label} {{{tgt_match_prop}: row.tgt_id}})
            CALL {{
                WITH src, tgt, row
                MERGE (src)-[r:{rel_type}]->(tgt)
                ON CREATE SET r.created_at = datetime()
                WITH r, row{corresponding_snapshot}
                SET r += row.rel_properties, r.updated_at = datetime()
                {corresponding_merge}
            }}
            RETURN sum(row.input_count) AS matched
            """,
        )

        parameters = {"batch": batch}
        if rel_type == "AUTHORED":
            parameters.update({
                "membership_policy": POLICY_VERSION,
                "itmo_ror_pattern": rf"(?i)(?:https?://ror\.org/)?{ITMO_ROR_ID}/?",
            })
        if _tx is None:
            with self.driver.session() as session:
                matched = session.execute_write(lambda tx: tx.run(query, **parameters).single()["matched"])
        else:
            matched = _tx.run(query, **parameters).single()["matched"]

        if matched < len(relationships):
            logger.warning(
                "(:%s)-[:%s]->(:%s): requested %d, matched %d; %d row(s) whose source/target node was not found",
                src_label,
                rel_type,
                tgt_label,
                len(relationships),
                matched,
                len(relationships) - matched,
            )
        return matched

    def upsert_csv_relationships_batch(
        self, src_label: str, tgt_label: str, rel_type: str,
        relationships: list[tuple[str, str, dict]],
        *, authorship_evidence: dict[tuple[str, str], dict] | None = None,
    ) -> list[str]:
        """Write unambiguous CSV edges and return a status for each input row.

        Endpoint checks and writes share a transaction. The existing edge merge
        logic retains duplicate AUTHORED rows' positive corresponding flag.
        """
        if not relationships:
            return []
        check_query = cast(LiteralString, f"""
            UNWIND range(0, size($batch) - 1) AS idx
            WITH idx, $batch[idx] AS row
            OPTIONAL MATCH (src:{src_label} {{id: row.src_id}})
            WITH idx, row, count(src) AS source_count, min(elementId(src)) AS source_key
            OPTIONAL MATCH (tgt:{tgt_label} {{id: row.tgt_id}})
            RETURN idx, source_count, source_key, count(tgt) AS target_count, min(elementId(tgt)) AS target_key
        """)
        indexed = [{"src_id": src, "tgt_id": tgt} for src, tgt, _ in relationships]

        def apply(tx):
            counts = tx.run(check_query, batch=indexed).data()
            if len(counts) != len(relationships):
                raise RuntimeError("CSV relationship endpoint check returned an incomplete result")
            statuses = ["missing"] * len(relationships)
            endpoints = {}
            for row in counts:
                index = row["idx"]
                source_count, target_count = row["source_count"], row["target_count"]
                if source_count > 1 or target_count > 1:
                    statuses[index] = "ambiguous"
                elif source_count == 1 and target_count == 1:
                    statuses[index] = "loaded"
                    if authorship_evidence is not None:
                        endpoints[index] = row["source_key"], row["target_key"]
            valid = []
            updates = {}
            for index, (source, target, props) in enumerate(relationships):
                if statuses[index] != "loaded":
                    continue
                if authorship_evidence is not None:
                    key = endpoints[index]
                    prior = updates.get(key, authorship_evidence.get(key))
                    if prior is not None:
                        props = _merge_authorship_properties(prior, props)
                    updates[key] = {field: props[field] for field in _AUTHORSHIP_EVIDENCE_FIELDS if field in props}
                valid.append((source, target, props))
            if valid:
                written = self.upsert_relationships_batch(
                    src_label, tgt_label, rel_type, valid, _tx=tx,
                )
                if written != len(valid):
                    raise RuntimeError("CSV relationship endpoints changed during import")
            return statuses, updates

        with self.driver.session() as session:
            statuses, updates = session.execute_write(apply)
        if authorship_evidence is not None:
            authorship_evidence.update(updates)
        return statuses

    def set_relationship_properties_batch(
        self, src_label: str, tgt_label: str, rel_type: str,
        relationships: list[tuple[str, str, dict]], tgt_match_prop: str = "id",
    ) -> int:
        """Restore explicit properties on existing edges, without merge rules.

        Undo must be able to clear an aggregate flag. It must neither create
        a missing edge nor delete unrelated properties on the existing edge.
        """
        if not relationships:
            return 0
        query = cast(LiteralString, f"""
            UNWIND $batch AS row
            MATCH (src:{src_label} {{id: row.src_id}})-[r:{rel_type}]->
                  (tgt:{tgt_label} {{{tgt_match_prop}: row.tgt_id}})
            SET r += row.properties, r.updated_at = datetime()
            RETURN count(r) AS matched
        """)
        batch = [{"src_id": src, "tgt_id": tgt, "properties": props} for src, tgt, props in relationships]
        with self.driver.session() as session:
            return session.execute_write(lambda tx: tx.run(query, batch=batch).single()["matched"])

    def fetch_node_properties(self, label: str, node_id: str) -> dict | None:
        """Every property of one node, or None if there is no such node.

        The dedup fetchers return the few fields they compare on; a manual
        edit needs the whole node, to show it and to read the
        `updated_at` an optimistic check is made against.

        Args:
            label: Node label, interpolated into Cypher; whitelist only.
            node_id: Value of the node's `id` property.
        """
        query = cast(
            LiteralString,
            f"MATCH (n:{label} {{id: $node_id}}) RETURN properties(n) AS props",
        )
        with self.driver.session() as session:
            row = session.execute_read(lambda tx: tx.run(query, node_id=node_id).single())
        return dict(row["props"]) if row else None

    def count_nodes(self, label: str) -> int:
        """How many nodes carry this label.

        Args:
            label: Node label, interpolated into Cypher; whitelist only.
        """
        query = cast(LiteralString, f"MATCH (n:{label}) RETURN count(n) AS total")
        with self.driver.session() as session:
            row = session.execute_read(lambda tx: tx.run(query).single())
        return int(row["total"]) if row else 0

    def list_nodes(self, label: str, fields: list[str], limit: int = 50,
                   skip: int = 0, order: str | None = None) -> list[dict]:
        """The first nodes of a label, in id order unless asked otherwise.

        What the panel shows before anything is typed: on a small graph it
        is the whole list, on a large one the beginning of it.

        Args:
            label: Node label, interpolated into Cypher; whitelist only.
            fields: Property names to return, also interpolated.
            limit: How many rows to bring back.
            skip: How many to pass over first, for paging.
            order: Property to sort by, largest first, also interpolated;
                whitelist only. A node that has no such property sorts
                last: in Cypher null is the largest value, so the ones
                with nothing to show would otherwise open the list. Ties
                keep the id order, without which paging could show one row
                twice and skip another.
        """
        returned = ", ".join(f"n.{name} AS {name}" for name in fields)
        by = f"coalesce(n.{order}, -1) DESC, id" if order else "id"
        text = (f"MATCH (n:{label}) RETURN n.id AS id, {returned} "
                f"ORDER BY {by} SKIP $skip LIMIT $limit")
        with self.driver.session() as session:
            rows = session.execute_read(
                lambda tx: list(tx.run(cast(LiteralString, text), limit=limit, skip=skip)))
        return [dict(row) for row in rows]

    def search_nodes(self, label: str, fields: list[str], searched: list[str], query: str,
                     limit: int = 50, skip: int = 0) -> list[dict]:
        """Nodes of one label whose text matches, for the panel's search box.

        Case-insensitive substring match across the fields the caller
        names. An exact id always wins and comes first: the panel is
        reached by a link carrying an id at least as often as by typing a
        name, and that lookup must not be buried under fuzzy matches.

        Args:
            label: Node label, interpolated into Cypher; whitelist only.
            fields: Property names to return, also interpolated;
                whitelist only.
            searched: Property names the query is matched against, a subset
                of `fields`. Separate because a listing can show a column
                the box has no business matching: a substring of a number
                answers "10" with 10, 100 and 1000.
            query: What the user typed.
            limit: How many rows to bring back.
            skip: How many to pass over first, for paging.

        Returns:
            One dict per node: its `id` plus `fields`.
        """
        conditions = " OR ".join(
            f"toLower(toString(n.{name})) CONTAINS $needle" for name in searched)
        returned = ", ".join(f"n.{name} AS {name}" for name in fields)
        text = (
            f"MATCH (n:{label}) WHERE n.id = $exact OR {conditions} "
            f"RETURN n.id AS id, {returned}, (n.id = $exact) AS exact "
            f"ORDER BY exact DESC, id SKIP $skip LIMIT $limit"
        )
        with self.driver.session() as session:
            rows = session.execute_read(
                lambda tx: list(tx.run(cast(LiteralString, text), needle=query.lower(),
                                       exact=query, limit=limit, skip=skip)))
        return [dict(row) for row in rows]

    def fetch_node_relationships(self, label: str, node_id: str) -> list[dict]:
        """Every edge touching one node, in both directions.

        Direction is reported rather than normalised: the panel has to say
        whether this person authored a publication or a publication was
        produced by this department, and those read differently.

        The other end's properties come along because an id does not always
        address it: two of the eleven relationships are matched by `url` or
        `login`, and removing such an edge needs that value, not the id.
        The edge's properties are returned as both `props` for manual edits
        and `relationship_props` for publication repair.
        """
        text = (
            f"MATCH (n:{label} {{id: $node_id}})-[r]-(other) "
            "RETURN type(r) AS type, labels(other) AS labels, other.id AS other_id, "
            "properties(other) AS other_props, properties(r) AS props, "
            "properties(r) AS relationship_props, "
            "startNode(r).id = n.id AS outgoing "
            "ORDER BY type, other_id"
        )
        with self.driver.session() as session:
            rows = session.execute_read(
                lambda tx: list(tx.run(cast(LiteralString, text), node_id=node_id)))
        return [dict(row) for row in rows]

    def delete_nodes_batch(self, label: str, ids: list[str], detach: bool = True) -> int:
        """Delete nodes by id and return the number removed.

        Args:
            label: A whitelisted label; interpolated into Cypher, never raw user input.
            detach: True also deletes incident edges; False skips connected nodes.
        """
        if not ids:
            return 0
        clause = "DETACH DELETE n" if detach else "DELETE n"
        guard = "" if detach else "AND NOT (n)--() "
        query = cast(
            LiteralString,
            f"""
            MATCH (n:{label}) WHERE n.id IN $ids {guard}
            WITH collect(n) AS doomed
            FOREACH (n IN doomed | {clause})
            RETURN size(doomed) AS removed
            """,
        )
        with self.driver.session() as session:
            return session.execute_write(lambda tx: tx.run(query, ids=ids).single()["removed"])

    def delete_relationships_batch(
        self,
        src_label: str,
        tgt_label: str,
        rel_type: str,
        pairs: list[tuple[str, str]],
        tgt_match_prop: str = "id",
    ) -> int:
        """Delete relationships of one type between the given node pairs.

        Args:
            src_label: Label of the source node.
            tgt_label: Label of the target node.
            rel_type: Relationship type to delete, e.g. "AUTHORED".
            pairs: (src_id, tgt_id) pairs whose relationship goes.
            tgt_match_prop: Property the target is looked up by, not
                always "id" (Repository by "url", GitHubProfile by "login").

        Returns:
            Number of relationships deleted.
        """
        if not pairs:
            return 0
        batch = [{"src_id": src_id, "tgt_id": tgt_id} for src_id, tgt_id in pairs]
        query = cast(
            LiteralString,
            f"""
            UNWIND $batch AS row
            MATCH (src:{src_label} {{id: row.src_id}})-[r:{rel_type}]->(tgt:{tgt_label} {{{tgt_match_prop}: row.tgt_id}})
            WITH collect(r) AS doomed
            FOREACH (r IN doomed | DELETE r)
            RETURN size(doomed) AS removed
            """,
        )
        with self.driver.session() as session:
            return session.execute_write(lambda tx: tx.run(query, batch=batch).single()["removed"])

    def fetch_mention_occurrences_batch(
        self, label: str, pairs: list[tuple[str, str]],
    ) -> dict[tuple[str, str], dict]:
        """Read the aligned occurrence arrays for the same endpoints a mention upsert will match."""
        target_key = {"Repository": "url", "LinkCandidate": "id"}[label]
        query = cast(LiteralString, f"""
            UNWIND $pairs AS pair
            MATCH (:Publication {{id: pair[0]}})-[r:MENTIONS_LINK]->(:{label} {{{target_key}: pair[1]}})
            RETURN pair, r{{{_MENTION_EVIDENCE}}} AS occurrences
        """)
        with self.driver.session() as session:
            return session.execute_read(lambda tx: {
                tuple(row["pair"]): row["occurrences"] for row in tx.run(query, pairs=pairs)
            })

    def fetch_positive_mention_sources_batch(self, publication_ids: list[str]) -> list[dict]:
        """Read both kinds of citation evidence before a withdrawal mutates them."""
        if not publication_ids:
            return []
        query = """
            MATCH (publication:Publication)-[mention:MENTIONS_LINK]->(target)
            WHERE publication.id IN $publication_ids AND (target:Repository OR target:LinkCandidate)
            RETURN publication.id AS publication_id,
                   CASE WHEN target:Repository THEN target.id END AS repository_id,
                   CASE WHEN target:Repository THEN target.url ELSE coalesce(target.url, target.id) END AS repository_url,
                   coalesce(mention.is_relevant, false) AS is_relevant,
                   coalesce(mention.url_ambiguous, false) AS url_ambiguous,
                   CASE WHEN mention.pdf_id IS :: LIST<STRING NOT NULL> THEN mention.pdf_id ELSE [] END AS pdf_ids,
                   CASE WHEN mention.context IS :: LIST<STRING NOT NULL> THEN mention.context ELSE [] END AS contexts,
                   CASE WHEN mention.page_number IS :: LIST<INTEGER NOT NULL> THEN mention.page_number ELSE [] END AS pages,
                   CASE WHEN mention.context_source IS :: LIST<STRING NOT NULL> THEN mention.context_source
                        WHEN mention.context_source IS :: STRING NOT NULL THEN [mention.context_source] ELSE [] END AS sources,
                   CASE WHEN mention.source_relevance IS :: LIST<STRING NOT NULL>
                        THEN mention.source_relevance ELSE [] END AS source_relevance,
                   mention.source_assessments AS source_assessments
        """
        with self.driver.session() as session:
            return session.execute_read(lambda tx: [
                dict(row) for row in tx.run(query, publication_ids=publication_ids)
            ])

    @staticmethod
    def _withdraw_mention_assessments(tx: ManagedTransaction, publications: list[dict]) -> None:
        """Invalidate the judgments for affected mentions inside the withdrawal transaction."""
        selected = cast(LiteralString, f"""
            UNWIND $batch AS row
            MATCH (:Publication {{id: row.publication_id}})-[r:MENTIONS_LINK]->(target)
            WITH r, row, target, (target:Repository AND target.id IN coalesce(row.withdrawn_repository_ids, [])) AS lost,
                 CASE WHEN r.pdf_id IS :: LIST<STRING NOT NULL> THEN coalesce(r.pdf_id, []) ELSE [] END AS pdfs
            WHERE lost OR any(pdf IN pdfs WHERE pdf IN row.pdf_ids)
            RETURN elementId(r) AS edge_id, r{{{_MENTION_EVIDENCE}}} AS properties,
                   row.pdf_ids AS revoked, coalesce(lost, false) AS lost,
                   CASE WHEN target:Repository THEN target.id END AS repository_id,
                   row.prepared_assessments AS current
        """)
        patches = []
        for record in tx.run(selected, batch=publications):
            current = (record["current"] or {}).get(record["repository_id"])
            props = withdraw_assessments(record["properties"], set(record["revoked"]), record["lost"], current)
            if props:
                patches.append({"edge_id": record["edge_id"], "properties": props})
        if patches:
            tx.run("""
                UNWIND $patches AS patch
                MATCH ()-[r:MENTIONS_LINK]->() WHERE elementId(r) = patch.edge_id
                SET r += patch.properties
            """, patches=patches).consume()

    @staticmethod
    def _pdf_withdrawal_code_changes(tx: ManagedTransaction, publications: list[dict]) -> list[dict]:
        """Add confirmed URLs with a surviving implementation or an unresolved candidate mention."""
        changes = {row["publication_id"]: row for row in publications
                   if row.get("publication_props") or row.get("withdrawn_repository_ids")}
        pending = [row for row in publications if row.get("confirmed_code_urls")]
        if not pending:
            return list(changes.values())
        records = tx.run("""
            UNWIND $batch AS row
            MATCH (publication:Publication {id: row.publication_id})
            UNWIND row.confirmed_code_urls AS citation
            WITH publication, citation
            WHERE (citation.repository_id IS NOT NULL AND EXISTS {
                MATCH (:Repository {id: citation.repository_id})-[:IMPLEMENTS]->(publication)
            }) OR (citation.repository_id IS NULL AND EXISTS {
                MATCH (publication)-[:MENTIONS_LINK]->(:LinkCandidate {id: citation.url})
            })
            RETURN publication.id AS id, publication.code_url AS code_url,
                   collect(DISTINCT citation.url) AS urls
        """, batch=pending)
        for record in records:
            publication_id = record["id"]
            row = changes.get(publication_id, {"publication_id": publication_id})
            previous = (row.get("publication_props") or {}).get("code_url", record["code_url"])
            props = implementation_code_properties(previous, added_urls=sorted(record["urls"]))
            changes[publication_id] = {**row, "publication_props": props}
        return list(changes.values())

    def revoke_mention_pdfs_batch(self, publications: list[dict]) -> int:
        """Withdraw PDF occurrences and their automatic code claims in one transaction."""
        if not publications:
            return 0
        query = """
            UNWIND $batch AS row
            MATCH (:Publication {id: row.publication_id})-[r:MENTIONS_LINK]->(target)
            WITH r, target, row, CASE WHEN r.pdf_id IS :: LIST<STRING NOT NULL> THEN r.pdf_id ELSE [] END AS pdfs
            WHERE any(pdf IN pdfs WHERE pdf IN row.pdf_ids)
              AND r.context IS :: LIST<STRING NOT NULL> AND r.page_number IS :: LIST<INTEGER NOT NULL>
              AND r.context_source IS :: LIST<STRING NOT NULL> AND r.reference_label IS :: LIST<STRING NOT NULL>
            WITH r, target, row, pdfs, reduce(n = size(pdfs),
                 width IN [size(r.context), size(r.page_number), size(r.context_source), size(r.reference_label),
                           CASE WHEN r.source_relevance IS :: LIST<STRING NOT NULL> THEN size(r.source_relevance) ELSE 0 END] |
                 CASE WHEN width > n THEN width ELSE n END) AS width
            WITH r, [i IN range(0, width - 1) WHERE NOT coalesce(pdfs[i] IN row.pdf_ids, false)] AS keep,
                 ((target:Repository AND (target.id IN row.repository_keys OR target.url IN row.repository_keys))
                  OR (target:LinkCandidate AND target.id IN row.candidate_ids)) AS claimed,
                 CASE WHEN r.source_relevance IS :: LIST<STRING NOT NULL> THEN r.source_relevance END AS verdicts
            FOREACH (_ IN CASE WHEN size(keep) > 0 OR claimed THEN [1] ELSE [] END |
                SET r.pdf_id = [i IN keep | coalesce(r.pdf_id[i], '')],
                    r.context = CASE WHEN r.context IS NOT NULL THEN [i IN keep | coalesce(r.context[i], '')] END,
                    r.page_number = CASE WHEN r.page_number IS NOT NULL THEN [i IN keep | coalesce(r.page_number[i], 0)] END,
                    r.context_source = CASE WHEN r.context_source IS NOT NULL THEN [i IN keep | coalesce(r.context_source[i], '')] END,
                    r.reference_label = CASE WHEN r.reference_label IS NOT NULL THEN [i IN keep | coalesce(r.reference_label[i], '')] END,
                    r.source_relevance = CASE WHEN verdicts IS NOT NULL
                                               THEN [i IN keep | coalesce(verdicts[i], 'unknown')] END)
            FOREACH (_ IN CASE WHEN size(keep) = 0 AND NOT coalesce(claimed, false) THEN [1] ELSE [] END | DELETE r)
            RETURN count(*) AS changed
        """
        def revoke(tx: ManagedTransaction) -> int:
            withdrawals = [row for row in publications if row["pdf_ids"]]
            if withdrawals:
                self._withdraw_mention_assessments(tx, withdrawals)
            if author_code_changes := self._pdf_withdrawal_code_changes(tx, publications):
                tx.run(
                    """
                    UNWIND $batch AS row
                    MATCH (p:Publication {id: row.publication_id})
                    FOREACH (_ IN CASE WHEN row.publication_props IS NOT NULL THEN [1] ELSE [] END |
                        SET p += row.publication_props, p.updated_at = datetime())
                    WITH p, row
                    MATCH (r:Repository)-[claim:IMPLEMENTS]->(p)
                    WHERE r.id IN coalesce(row.withdrawn_repository_ids, [])
                    DELETE claim
                    """,
                    batch=author_code_changes,
                ).consume()
            return tx.run(query, batch=withdrawals).single()["changed"] if withdrawals else 0

        with self.driver.session() as session:
            return session.execute_write(revoke)

    def sync_mentions_links_batch(
        self, publications: list[tuple[str, list[str], list[str]]]
    ) -> int:
        """Keep only the current Repository keys (id or URL) and candidate ids.

        The caller supplies complete, successfully extracted publications only.
        Keys include manual claims and resolve graph folds before deletion.
        """
        if not publications:
            return 0
        batch = [
            {"publication_id": publication_id, "repository_keys": repositories,
             "candidate_ids": candidates}
            for publication_id, repositories, candidates in publications
        ]
        query = cast(
            LiteralString,
            """
            UNWIND $batch AS row
            MATCH (publication:Publication {id: row.publication_id})
            MATCH (publication)-[relationship:MENTIONS_LINK]->(target)
            WHERE (target:Repository AND NOT coalesce(
                target.id IN row.repository_keys OR target.url IN row.repository_keys, false
            )) OR (target:LinkCandidate AND NOT (target.id IN row.candidate_ids))
            DELETE relationship
            RETURN count(*) AS removed
            """,
        )
        with self.driver.session() as session:
            return session.execute_write(
                lambda tx: tx.run(query, batch=batch).single()["removed"]
            )

    def sync_implements_relationships_batch(
        self, publications: list[tuple[str, list[str]]]
    ) -> int:
        """Remove IMPLEMENTS edges that disagree with classified repository links.

        Each publication carries the complete set of repository ids currently
        confirmed as its authors' artifacts. Only stale edges are deleted here;
        the regular relationship upsert remains responsible for creating the
        desired ones.
        """
        if not publications:
            return 0

        batch = [
            {"publication_id": publication_id, "repository_ids": repository_ids}
            for publication_id, repository_ids in publications
        ]
        query = cast(
            LiteralString,
            """
            UNWIND $batch AS row
            MATCH (publication:Publication {id: row.publication_id})
            OPTIONAL MATCH (repository:Repository)-[relationship:IMPLEMENTS]->(publication)
            WITH row, repository, relationship
            WHERE relationship IS NOT NULL
              AND NOT (repository.id IN row.repository_ids)
            DELETE relationship
            RETURN count(*) AS removed
            """,
        )
        with self.driver.session() as session:
            return session.execute_write(
                lambda tx: tx.run(query, batch=batch).single()["removed"]
            )
