"""Load prepared entity rows into Neo4j.

Nodes must be loaded before relationships: Cypher MATCH skips missing endpoints.
"""

from __future__ import annotations

import json
import logging
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping
from itertools import chain

from pydantic import ValidationError

from pauk.aliases import flatten_merges
from pauk.models import RepoLink
from pauk.models.person import distinct_github_logins
from pauk.models.repository import citation_needs_repository_history
from pauk.storage import PreparedStore
from pauk.urls import RepositoryCitation, RepositoryLookup, approved_pdf_id, normalize_repo_url, repository_citation

from .audit import AuditedNeo4jClient
from .client import Neo4jClient, _merge_mention_occurrences, _seed_mention_verdict, chunked, merge_mention_properties
from .extract import NODE_REGISTRY, extract_node, extract_relationships, person_github_accounts, person_spec
from .mention_assessments import (
    ASSESSMENTS,
    MentionAssessment,
    assessment_for,
    positive_source_state,
    read_assessments,
    replace_assessments,
)
from .overrides import MENTION_RELATIONSHIP, appended_field_values, tombstoned_ids
from .validation import validate_repository_name, validate_repository_url

__all__ = ["extract_repo_links", "load_prepared_rows", "normalize_repo_url"]

logger = logging.getLogger(__name__)

# The worker's callback also checks for cancellation between batches.
Progress = Callable[[str, int, int], None]


def _tick(report: Progress | None, step: str, done: int, total: int) -> None:
    """Report progress and check cancellation; committed batches remain for a retry."""
    if report is not None:
        report(step, done, total)


FILE_SPECS: dict[str, str] = {
    "departments.jsonl": "department",
    "organizations.jsonl": "organization",
    "publications.jsonl": "publication",
    "repositories.jsonl": "repository",
    "github_profiles.jsonl": "github_profile",
}


def _stage_failed(row: dict, stage: str) -> bool:
    """True if the given enrichment stage is recorded as failed on this row."""
    state = (row.get("_processing") or {}).get(stage) or {}
    return state.get("status") == "failed"


def _stage_succeeded(row: dict, stage: str) -> bool:
    state = (row.get("_processing") or {}).get(stage) or {}
    return state.get("status") in {"completed", "completed_empty"}


def validate_prepared_repository_names(rows_by_file: dict[str, list[dict]]) -> None:
    """Reject publishable repositories without identity before graph writes."""
    for row in rows_by_file.get("repositories.jsonl") or []:
        if _stage_failed(row, "repositories"):
            continue
        try:
            validate_repository_name(row.get("name"))
            validate_repository_url(row.get("url"))
        except ValueError as exc:
            raise ValueError(f"Repository {row.get('id')!r}: {exc}") from None


def _relevance_scopes(
    publications: list[dict], repo_links: list[dict],
) -> tuple[set[str], set[str], dict[str, set[RepositoryCitation]]]:
    """Choose publications whose assessed links match the rows being published."""
    links_by_publication = {row["publication_id"]: row for row in repo_links}
    complete, incomplete = set(), set()
    confirmed: dict[str, set[RepositoryCitation]] = {}
    for pub in publications:
        state = (pub.get("_processing") or {}).get("link_relevance") or {}
        status = state.get("status")
        if status in {"not_started", "failed"}:
            incomplete.add(pub["id"])
        elif status in {"completed", "completed_empty"}:
            row = links_by_publication.get(pub["id"]) or {}
            key = state.get("request_key")
            try:
                assessment = RepoLink.model_validate(row) if isinstance(row.get("links"), list) else None
            except ValidationError:
                assessment = None
            if key is not None:
                matches = assessment is not None and assessment.relevance_key(pub.get("title")) == key
            else:
                matches = not any(link.get("classification_status") in {"pending", "failed"}
                                  for link in row.get("links") or [])
            (complete if matches else incomplete).add(pub["id"])
            if matches and assessment is not None:
                confirmed[pub["id"]] = {link.repository_citation for link in assessment.links
                                        if link.is_relevant is True and not link.url_ambiguous}
    return complete, incomplete, confirmed


def _sync_github_withdrawals(client, rows, person_aliases, repository_aliases,
                             dropped_relationships, claimed_relationships) -> None:
    grouped: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        grouped[person_aliases.get(row["id"], row["id"])].append(row)

    def contribution_pair(person_id, repository_id):
        return person_aliases.get(person_id, person_id), repository_aliases.get(repository_id, repository_id)

    def edge_pairs(edges):
        return {contribution_pair(src_id, tgt_id) for src_label, rel_type, tgt_label, src_id, tgt_id in edges or ()
                if (src_label, rel_type, tgt_label) == ("Person", "CONTRIBUTED_TO", "Repository")}

    protected = edge_pairs(claimed_relationships)
    dropped = edge_pairs(dropped_relationships)
    patches = []
    removed_pairs = set()
    desired = {}
    for canonical, sources in grouped.items():
        if not any(row.get("github_match") for row in sources):
            continue
        sources.sort(key=lambda row: (row["id"] != canonical, row["id"]))
        folded = any(row["id"] != canonical for row in sources)
        cleared = {contribution_pair(row["id"], item["repository_id"])
                   for row in sources for item in (row.get("github_match") or {}).get("cleared_contributions") or []}
        props = {}
        if folded:
            # A null on a resurrected alias does not erase the survivor during the fold.
            for field in ("github", "email"):
                values = [(row.get(field) == (row.get("github_match") or {}).get(field), row[field])
                          for row in sources if row.get(field) is not None]
                if values:
                    props[field] = min(values, key=lambda value: value[0])[1]
                elif any(field in (row.get("github_match") or {}).get("cleared_fields", ()) for row in sources):
                    props[field] = None
        withdrawn = {login.casefold() for row in sources
                     for login in ((row.get("github_match") or {}).get("withdrawn_logins") or ())}
        if withdrawn or "github" in props:
            stored = client.fetch_node_properties("Person", canonical) or {}
            accounts = distinct_github_logins(
                props.get("github", stored.get("github")),
                *(login for row in sources for login in person_github_accounts(row)),
                *(login for login in (stored.get("github_accounts") or ()) if login.casefold() not in withdrawn),
            )
            if accounts != stored.get("github_accounts"):
                props["github_accounts"] = accounts
            if props.get("github", stored.get("github")) != (accounts[0] if accounts else None):
                props["github"] = accounts[0] if accounts else None
        if props:
            patches.append((canonical, props))
        current = {}
        for row in sources:
            generated = (row.get("github_match") or {}).get("contributed_to") or []
            for item in row.get("contributed_to") or []:
                pair = contribution_pair(row["id"], item["repository_id"])
                rank = item in generated, item.get("role") != "owner", item.get("role") is None
                if pair not in current or rank < current[pair][0]:
                    current[pair] = rank, {"role": item["role"]} if item.get("role") is not None else {}
        removed_pairs.update(cleared - current.keys() - protected)
        if cleared or folded:
            desired.update({pair: props for pair, (_rank, props) in current.items() if pair not in dropped})
    for chunk in chunked(patches):
        client.upsert_nodes_batch("Person", chunk)
    for chunk in chunked([(source, target, props) for (source, target), props in desired.items()]):
        client.upsert_relationships_batch("Person", "Repository", "CONTRIBUTED_TO", chunk)
    for chunk in chunked(sorted(removed_pairs)):
        client.delete_relationships_batch("Person", "Repository", "CONTRIBUTED_TO", chunk)


def resolve_repo_link_targets(
    row: dict, lookup: RepositoryLookup, references: Mapping[str, dict], prior_claims: Iterable[str] = (),
    *, history_lookup: RepositoryLookup | None = None,
) -> tuple[dict[RepositoryCitation, str], set[str]]:
    """Resolve one publication's citations to repository IDs."""
    resolved = {}
    ambiguous = set()
    links = row.get("links") or ()
    pinned_urls = {normalize_repo_url(link["url"]) for link in links
                   if link.get("url") and link.get("repository_github_id") is not None}
    for link in links:
        if not (url := link.get("url")):
            continue
        key = repository_citation(url, link.get("repository_github_id"))
        url_key, github_id = key
        if github_id is None:
            if (link.get("repository_candidate_github_id") is not None
                    or (url_key in pinned_urls and (history_lookup or lookup).has_citation_conflict(url))):
                ambiguous.add(url)
                continue
            github_id = lookup.claimed_github_id(url, prior_claims)
        availability = link.get("availability")
        needs_history = github_id is None and citation_needs_repository_history(link)
        if needs_history and (history_lookup or lookup).has_citation_conflict(url):
            ambiguous.add(url)
            continue
        if github_id is None and availability in {"not_found", "failed"} and not needs_history:
            continue
        matches = lookup.matches(url, github_id)
        unchecked = github_id is None and availability == "unchecked" and not needs_history
        if unchecked and any(references[key].get("github_id") is not None
                             and normalize_repo_url(references[key]["url"]) == url_key for key in matches):
            continue
        if len(matches) == 1:
            resolved[key] = next(iter(matches))
        elif len(matches) > 1:
            ambiguous.add(url)
    return resolved, ambiguous


def extract_repo_links(
    pub_links_row: dict,
    known_repository_urls: Mapping[RepositoryCitation, str],
    *,
    dropped_candidates: frozenset[str] | set[str] = frozenset(),
    synchronize_relevance: bool | None = None,
    revoked_pdf_ids: frozenset[str] | set[str] = frozenset(),
    assessment_finished_at: object = None,
) -> tuple[
    list[tuple[str, dict]],
    list[tuple[str, str, dict]],
    list[tuple[str, str, dict]],
    list[tuple[str, str]],
]:
    """Extract MENTIONS_LINK edges from one repo_links.jsonl row.

    Known repository URLs resolve to Repository nodes; other URLs become
    LinkCandidate ids. Candidate promotions redirect edges from earlier loads.

    Args:
        known_repository_urls: Citation keys to the URLs stored on the nodes.
        dropped_candidates: Manually deleted candidates, which have no prepared
            rows for the loader's tombstone filter to exclude.
        revoked_pdf_ids: Withdrawn sources that may still appear in an older group's snapshot.
        synchronize_relevance: True replaces verdicts, including nulls;
            False preserves them during an incomplete classification; None applies
            the legacy non-null-only update.
        assessment_finished_at: Time of the source version's completed assessment.

    Returns:
        Candidate nodes, repository edges matched by URL, candidate edges
        matched by id, and (candidate_id, repository_url) promotions.
    """
    publication_id = pub_links_row["publication_id"]
    candidate_nodes: list[tuple[str, dict]] = []
    repository_mentions: dict[str, list[dict]] = defaultdict(list)
    candidate_mentions: dict[str, list[dict]] = defaultdict(list)
    promotion_targets: dict[str, set[str]] = defaultdict(set)
    promotable_urls = {}
    unresolved_candidates = set()

    for link in pub_links_row.get("links") or []:
        url = link.get("url")
        if not url:
            continue
        original = link.get("occurrences") or []
        occurrences = [occ for occ in original if occ.get("pdf_id") not in revoked_pdf_ids] if revoked_pdf_ids else original
        if original and not occurrences:
            continue
        relevance_fields = (
            "classification_status",
            "is_relevant",
            "llm_confidence",
            "llm_reason",
        )
        if len(occurrences) != len(original):
            # The snapshot's verdict was computed with the withdrawn evidence.
            props = {}
        elif synchronize_relevance is True:
            # Nulls clear the old verdict when reclassification becomes uncertain.
            props = {key: link.get(key) for key in relevance_fields}
        elif synchronize_relevance is False:
            props = {}
        else:
            props = {key: link[key] for key in relevance_fields if link.get(key) is not None}
            if props.get("classification_status") == "pending":
                props.pop("classification_status")
        ambiguous = bool(occurrences) and all(
            len(occurrence.get("candidate_urls") or []) > 1 for occurrence in occurrences
        )
        if any(occurrence.get("raw_url") for occurrence in occurrences):
            props["url_ambiguous"] = ambiguous
            props["candidate_urls"] = sorted({
                candidate for occurrence in occurrences
                for candidate in occurrence.get("candidate_urls") or []
            })
            props["availability"] = link.get("availability", "unchecked")
        if ambiguous and synchronize_relevance is not False:
            props["is_relevant"] = None
        if occurrences and synchronize_relevance is not False:
            props["context"] = [o.get("context") or "" for o in occurrences]
            props["page_number"] = [o.get("page_number") or 0 for o in occurrences]
            props["pdf_id"] = [o.get("pdf_id") or "" for o in occurrences]
            source_tag = _occurrence_relevance_tag(
                link,
                filtered=len(occurrences) != len(original),
                synchronize=synchronize_relevance,
                ambiguous=ambiguous,
            )
            props["source_relevance"] = [source_tag] * len(occurrences)
            if source_tag != "unknown":
                assessment = assessment_for(
                    publication_id, source_tag,
                    ((item.get("pdf_id") or "", item.get("source") or "") for item in occurrences),
                    assessment_finished_at,
                    citation_url=url,
                )
                props[ASSESSMENTS] = [assessment.encode()]
            if any(o.get("source") for o in occurrences):
                props["context_source"] = [o.get("source") or "" for o in occurrences]
            elif revoked_pdf_ids or pub_links_row.get("revoked_pdf_ids"):
                props["context_source"] = None
            if any(o.get("reference_label") for o in occurrences):
                props["reference_label"] = [o.get("reference_label") or "" for o in occurrences]
            elif revoked_pdf_ids or pub_links_row.get("revoked_pdf_ids"):
                props["reference_label"] = None
        key = repository_citation(url, link.get("repository_github_id"))
        stored_url = known_repository_urls.get(key)
        if stored_url is not None:
            repository_mentions[stored_url].append(props)
            promotion_targets[key[0]].add(stored_url)
            if url not in dropped_candidates:
                promotable_urls[url] = key[0]
        else:
            unresolved_candidates.add(key[0])
            if url not in dropped_candidates:
                if url not in candidate_mentions:
                    candidate_nodes.append((url, {"url": url, "host": link.get("host")}))
                candidate_mentions[url].append(props)

    candidate_promotions = [
        (url, next(iter(promotion_targets[key]))) for url, key in promotable_urls.items()
        if key not in unresolved_candidates and len(promotion_targets[key]) == 1
    ]
    # Resolve aliases before batching so one logical edge cannot straddle two writes.
    repo_edges = [(publication_id, url, merge_mention_properties(props)) for url, props in repository_mentions.items()]
    candidate_edges = [(publication_id, url, merge_mention_properties(props)) for url, props in candidate_mentions.items()]
    return candidate_nodes, repo_edges, candidate_edges, candidate_promotions


def _mention_coverage(
    publications: list[dict], links: list[dict], aliases: dict[str, str], complete: set[str],
    prepared: PreparedStore | None,
) -> tuple[set[str], list[dict], list[dict]]:
    """Find folded publications whose independent sources are missing from this publish."""
    present = {row["id"] for row in publications} | {row["publication_id"] for row in links}
    touched = {aliases.get(key, key) for key in present}
    missing = {key for alias, canonical in aliases.items() if canonical in touched
               for key in (alias, canonical) if key not in complete}
    if not missing:
        return set(), [], []
    other_publications, other_links = [], []
    if prepared is not None:
        other_publications = list(prepared.get_rows("publications", missing))
        other_links = list(prepared.get_rows("repo_links", missing))
        independent = {row["id"] for row in other_publications} | {row["publication_id"] for row in other_links}
        # Prepared dedup can consolidate both rows under the survivor. A graph-only
        # alias, or an alias with its own prepared state, still needs a separate result.
        consolidated = {alias for row in publications if row["id"] in complete for alias in row.get("merged_ids") or ()}
        missing.difference_update(consolidated - independent - present)
    partial = {aliases.get(key, key) for key in missing}
    return partial, other_publications, other_links


def _withdrawal_occurrences(properties: dict, withdrawn: set[str]) -> dict:
    """Keep prior evidence needed to retry an interrupted withdrawal."""
    pdf_ids = properties.get("pdf_id")
    if not isinstance(pdf_ids, list):
        return {}
    indices = [index for index, value in enumerate(pdf_ids) if value in withdrawn]
    if not indices:
        return {}
    preserved = {
        name: [values[index] for index in indices]
        for name, values in _seed_mention_verdict(properties).items()
        if isinstance(values, list) and len(values) == len(pdf_ids)
        and name != ASSESSMENTS
    }
    if ASSESSMENTS in properties:
        preserved[ASSESSMENTS] = properties[ASSESSMENTS]
    return preserved


def _preserve_partial_mentions(
    client: Neo4jClient | AuditedNeo4jClient, label: str, chunk: list[tuple[str, str, dict]],
    partial: set[str], withdrawn_by_source: dict[str, set[str]], failed_relevance: set[str],
) -> None:
    """Preserve sibling evidence, prior verdicts on failure, and proof pending withdrawal."""
    pairs = [(source, target) for source, target, props in chunk
             if "context" in props and (source in partial or source in withdrawn_by_source or source in failed_relevance)]
    if not pairs:
        return
    existing = client.fetch_mention_occurrences_batch(label, pairs)
    for source, target, props in chunk:
        key = source, target
        if key not in existing or "context" not in props:
            continue
        previous = existing[key]
        if source not in partial:
            if source in failed_relevance:
                props.update(_merge_mention_occurrences([previous, props], replace=True))
            previous = _withdrawal_occurrences(previous, withdrawn_by_source.get(source, set()))
        props.update(_merge_mention_occurrences([previous, props]))
        existing[key] = props


def _withdrawn_approvals(revoked: dict[str, set[str]], publications: list[dict],
                         aliases: dict[str, str], prepared: PreparedStore | None) -> dict[str, set[str]]:
    """Check explicit approval withdrawals against live decisions, since a sibling row may predate undo."""
    if prepared is None:
        return {}
    pending = {key: {pdf for pdf in ids if pdf.startswith("approved-")} for key, ids in revoked.items()}
    if not any(pending.values()):
        return {}
    active = appended_field_values(prepared.db, "Publication", "pdf_urls")
    for key, urls in active.items():
        survivor = aliases.get(key, key)
        if survivor in pending:
            pending[survivor].difference_update(approved_pdf_id(url) for url in urls if isinstance(url, str))
    for row in publications:
        survivor = aliases.get(row["id"], row["id"])
        if survivor not in pending:
            continue
        keys = set(row.get("source_keys") or ())
        keys.update(item.get("source_id") for item in row.get("source_records") or ()
                    if isinstance(item, dict) and item.get("source") == "openalex")
        keys.update(item.get("openalex_id") for item in row.get("versions") or () if isinstance(item, dict))
        for key in keys:
            urls = active.get(key, ())
            pending[survivor].difference_update(approved_pdf_id(url) for url in urls if isinstance(url, str))
    return pending


def _replayed_approvals(rows: list[dict], other_links: list[dict], aliases: dict[str, str]) -> dict[str, set[str]]:
    """Limit sibling withdrawals to reviewed PDFs that this snapshot would restore on the same survivor."""
    withdrawn: dict[str, set[str]] = defaultdict(set)
    for row in other_links:
        key = row["publication_id"]
        for pdf in row.get("revoked_pdf_ids") or ():
            if pdf.startswith("approved-"):
                withdrawn[aliases.get(key, key)].add(pdf)
    if not withdrawn:
        return {}
    replayed: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        key = aliases.get(row["publication_id"], row["publication_id"])
        if key in withdrawn:
            supplied = {occ.get("pdf_id") for link in row.get("links") or () for occ in link.get("occurrences") or ()}
            replayed[key].update(withdrawn[key] & supplied)
    return {key: ids for key, ids in replayed.items() if ids}


def _revoked_mention_pdfs(rows: list[dict], publications: list[dict], aliases: dict[str, str],
                          other_links: list[dict], prepared: PreparedStore | None) -> tuple[dict[str, set[str]], set[str]]:
    """Resolve revocations and detect snapshots that predate a renewed approval."""
    revoked = _replayed_approvals(rows, other_links, aliases)
    for row in rows:
        if row.get("revoked_pdf_ids"):
            key = row["publication_id"]
            revoked.setdefault(aliases.get(key, key), set()).update(row["revoked_pdf_ids"])
    if not revoked:
        return {}, set()
    withdrawals = _withdrawn_approvals(revoked, publications, aliases, prepared)
    renewed = set()
    for key, withdrawn in withdrawals.items():
        approvals = {pdf for pdf in revoked[key] if pdf.startswith("approved-")}
        if approvals - withdrawn:
            renewed.add(key)
        revoked[key].difference_update(approvals)
    for row in [*rows, *other_links]:
        key = aliases.get(row["publication_id"], row["publication_id"])
        if key in revoked:
            revoked[key].difference_update(occ.get("pdf_id") for link in row.get("links") or ()
                                          for occ in link.get("occurrences") or ())
    for publication in publications:
        key = aliases.get(publication["id"], publication["id"])
        if key in revoked:
            state = (publication.get("_processing") or {}).get("code_links") or {}
            revoked[key].difference_update((state.get("request_key") or "").split(","))
    for key, ids in withdrawals.items():
        revoked[key].update(ids)
    return {key: ids for key, ids in revoked.items() if ids}, renewed


def _positive_link_state(link: dict, revoked: set[str]) -> tuple[bool, bool]:
    """Treat the prepared link's positive decision as one joint assessment."""
    status = link.get("classification_status")
    occurrences = link.get("occurrences") or []
    ambiguous = link.get("url_ambiguous") is True or bool(occurrences) and all(
        len(item.get("candidate_urls") or []) > 1 for item in occurrences
    )
    if link.get("is_relevant") is not True or status not in (None, "classified") or ambiguous:
        return False, False
    assessment = assessment_for(
        None, "positive", ((item.get("pdf_id") or "", item.get("source") or "") for item in occurrences),
    )
    return positive_source_state([assessment], revoked)


def _graph_positive_source_urls(
    row: dict, revoked: set[str], current: Iterable[MentionAssessment], fallback_url: str,
) -> tuple[set[str], set[str]]:
    """Track withdrawals and independent confirmations by cited URL, even on a shared edge."""
    props = {**row, "pdf_id": row.get("pdf_ids"), "context": row.get("contexts"),
             "page_number": row.get("pages"), "context_source": row.get("sources")}
    previous = read_assessments(props)
    lost = {item.repository_url or fallback_url for item in previous
            if positive_source_state([item], revoked)[0]}
    active = {item.repository_url or fallback_url for item in replace_assessments(previous, current)
              if positive_source_state([item], revoked)[1]}
    return lost, active


def _code_urls(value: object) -> list[str] | None:
    """Decode the legacy JSON-text code URL field without trusting malformed input."""
    if not isinstance(value, str):
        return None
    if value.startswith(("http://", "https://")):
        return [value]
    try:
        urls = json.loads(value)
    except (TypeError, ValueError):
        return None
    return [url for url in urls if isinstance(url, str)] if isinstance(urls, list) else None


def _positive_source_urls(
    rows: list[dict], aliases: dict[str, str], revoked: dict[str, set[str]],
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Collect positively classified URLs with revoked and surviving source evidence."""
    withdrawn: dict[str, set[str]] = defaultdict(set)
    surviving: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        publication_id = aliases.get(row.get("publication_id", ""), row.get("publication_id", ""))
        if not revoked.get(publication_id):
            continue
        for link in row.get("links") or ():
            url = link.get("url")
            if not isinstance(url, str):
                continue
            has_revoked, has_surviving = _positive_link_state(link, revoked.get(publication_id, set()))
            if has_revoked:
                withdrawn[publication_id].add(normalize_repo_url(url))
            if has_surviving:
                surviving[publication_id].add(normalize_repo_url(url))
    return withdrawn, surviving


def _repository_url_indexes(
    repositories: list[dict], graph_rows: list[dict], aliases: dict[str, str],
) -> tuple[dict[str, set[str]], dict[str, str]]:
    """Map cited repository URL spellings and canonical ids to current graph nodes."""
    url_to_repository: dict[str, set[str]] = defaultdict(set)
    repository_urls: dict[str, str] = {}
    for row in repositories:
        repository_id = aliases.get(row["id"], row["id"])
        for url in [row.get("url"), *(row.get("cited_urls") or ())]:
            if isinstance(url, str):
                url_to_repository[normalize_repo_url(url)].add(repository_id)
                repository_urls.setdefault(repository_id, url)
    for row in graph_rows:
        repository_id = aliases.get(row.get("repository_id", ""), row.get("repository_id", ""))
        url = row.get("repository_url")
        if repository_id and isinstance(url, str):
            url_to_repository[normalize_repo_url(url)].add(repository_id)
            repository_urls.setdefault(repository_id, url)
            for assessment in read_assessments(row):
                if assessment.citation_url:
                    url_to_repository[assessment.repository_url].add(repository_id)
    return url_to_repository, repository_urls


def _current_mention_assessments(
    rows: list[dict], aliases: dict[str, str], revoked: dict[str, set[str]],
    publication_times: dict[str, object], url_to_repository: dict[str, set[str]],
    github_ids: Mapping[int, set[str]] | None = None,
) -> dict[str, dict[str, list[MentionAssessment]]]:
    """Index prepared decisions by the published pair without conflating cited links."""
    current: dict[str, dict[str, list[MentionAssessment]]] = defaultdict(lambda: defaultdict(list))
    for row in rows:
        source_id = row["publication_id"]
        publication_id = aliases.get(source_id, source_id)
        if publication_id not in revoked:
            continue
        for link in row.get("links") or ():
            assessment = _prepared_assessment(link, source_id, publication_times.get(source_id))
            if assessment is None:
                continue
            identity = link.get("repository_github_id")
            repositories = (github_ids.get(identity, set()) if identity is not None and github_ids is not None
                            else url_to_repository.get(assessment.repository_url, set()))
            if len(repositories) == 1:
                current[publication_id][next(iter(repositories))].append(assessment)
    return current


def _prepared_assessment(link: dict, source_id: str, finished_at: object) -> MentionAssessment | None:
    """Read an assessed citation, including negative and undetermined decisions."""
    url = link.get("url")
    occurrences = link.get("occurrences") or []
    ambiguous = link.get("url_ambiguous") is True or bool(occurrences) and all(
        len(item.get("candidate_urls") or []) > 1 for item in occurrences
    )
    if not isinstance(url, str) or ambiguous or link.get("classification_status") in {"failed", "pending"}:
        return None
    verdict = _occurrence_relevance_tag(link, filtered=False, synchronize=True, ambiguous=False)
    if verdict == "unclassified" and link.get("classification_status") != "classified":
        return None
    return assessment_for(
        source_id, verdict, ((item.get("pdf_id") or "", item.get("source") or "") for item in occurrences),
        finished_at, citation_url=url,
    )


def _source_pair_sets(
    links: list[dict], graph_rows: list[dict], publication_aliases: dict[str, str],
    repository_aliases: dict[str, str], revoked: dict[str, set[str]], url_to_repository: dict[str, set[str]],
    current: dict[str, dict[str, list[MentionAssessment]]],
) -> tuple[set[tuple[str, str]], set[tuple[str, str]], dict[str, set[str]], dict[str, set[str]],
           dict[str, set[str]], dict[str, set[str]]]:
    """Build automatic edge candidates and survivors from aligned, positive sources."""
    link_revoked, link_active = _positive_source_urls(links, publication_aliases, revoked)
    ambiguous_urls = {url for url, repository_ids in url_to_repository.items() if len(repository_ids) > 1}
    link_revoked = {publication_id: urls - ambiguous_urls for publication_id, urls in link_revoked.items()}
    graph_revoked: dict[str, set[str]] = defaultdict(set)
    graph_active: dict[str, set[str]] = defaultdict(set)
    candidates, active = set(), set()
    for publication_id, assessments in current.items():
        for repository_id, decisions in assessments.items():
            lost, retained = positive_source_state(decisions, revoked[publication_id])
            if lost:
                candidates.add((repository_id, publication_id))
            if retained:
                active.add((repository_id, publication_id))
    for row in graph_rows:
        publication_id = publication_aliases.get(row.get("publication_id", ""), row.get("publication_id", ""))
        url = row.get("repository_url")
        if not isinstance(url, str):
            continue
        normalized = normalize_repo_url(url)
        repository_id = repository_aliases.get(row.get("repository_id", ""), row.get("repository_id", ""))
        lost_urls, active_urls = _graph_positive_source_urls(
            row, revoked.get(publication_id, set()), current.get(publication_id, {}).get(repository_id, ()),
            "" if normalized in ambiguous_urls else normalized,
        )
        if lost_urls:
            graph_revoked[publication_id].update(lost_urls - {""})
            if repository_id:
                candidates.add((repository_id, publication_id))
        if active_urls:
            graph_active[publication_id].update(confirmed or normalized for confirmed in active_urls)
            if repository_id:
                active.add((repository_id, publication_id))
    _include_withdrawn_aliases(candidates - active, url_to_repository, graph_revoked)
    return candidates, active, link_revoked, link_active, graph_revoked, graph_active


def _include_withdrawn_aliases(
    withdrawn: set[tuple[str, str]], url_to_repository: dict[str, set[str]], revoked: dict[str, set[str]],
) -> None:
    """Remove earlier spellings of a withdrawn repository unless a URL was reused."""
    if not withdrawn:
        return
    by_repository: dict[str, set[str]] = defaultdict(set)
    for url, owners in url_to_repository.items():
        if len(owners) == 1:
            by_repository[next(iter(owners))].add(url)
    for repo, paper in withdrawn:
        revoked[paper].update(by_repository[repo])


def _collect_existing_code_urls(
    client: Neo4jClient | AuditedNeo4jClient, family_ids: set[str], aliases: dict[str, str],
    publications: list[dict], other_publications: list[dict],
    node_batches: dict[str, list[tuple[str, dict]]], reassessed: set[str],
) -> tuple[dict[str, list[str]], set[str]]:
    """Keep earlier URLs only for families without a complete replacement assessment."""
    existing: dict[str, list[str]] = defaultdict(list)
    unknown: set[str] = set()
    rows = [row for row in [*publications, *other_publications]
            if aliases.get(row["id"], row["id"]) not in reassessed
            and ((row.get("_processing") or {}).get("link_relevance") or {}).get("status")
            not in {"not_started", "failed"}]
    rows.extend({"id": node_id, **props} for node_id, props in node_batches.get("Publication", []))
    fetch_props = getattr(client, "fetch_node_properties", None)
    for publication_id in sorted(family_ids):
        if aliases.get(publication_id, publication_id) in reassessed:
            continue
        props = fetch_props("Publication", publication_id) if callable(fetch_props) else None
        if props:
            rows.append({"id": publication_id, **props})
    for row in rows:
        canonical_id = aliases.get(row["id"], row["id"])
        value = row.get("code_url")
        decoded = _code_urls(value)
        if decoded is None and isinstance(value, str):
            unknown.add(canonical_id)
        elif decoded:
            existing[canonical_id].extend(decoded)
    return existing, unknown


def _withdrawn_code_properties(
    revoked_urls: dict[str, set[str]], active_urls: dict[str, set[str]],
    existing: dict[str, list[str]], unknown: set[str], manual_urls: dict[str, set[str]],
) -> dict[str, dict]:
    """Build changes for surviving publication IDs, including those absent from the current group."""
    changes = {}
    for publication_id, urls in revoked_urls.items():
        if publication_id in unknown:
            continue
        manual = sorted(manual_urls.get(publication_id, ()))
        active = active_urls.get(publication_id, set()) | {normalize_repo_url(url) for url in manual}
        removed = urls - active
        retained = [
            url for url in [*existing[publication_id], *manual] if normalize_repo_url(url) not in removed
        ]
        changes[publication_id] = {
            "has_code": bool(retained),
            "code_url": json.dumps(list(dict.fromkeys(retained)), ensure_ascii=False) if retained else None,
        }
    return changes


def _reconcile_revoked_implements(
    client: Neo4jClient | AuditedNeo4jClient,
    publication_aliases: dict[str, str],
    repository_aliases: dict[str, str],
    revoked_sources: dict[str, set[str]],
    publications: list[dict],
    other_publications: list[dict],
    links: list[dict],
    repositories: list[dict],
    claimed_relationships: set[tuple[str, str, str, str, str]] | None,
    dropped_implements: set[tuple[str, str]],
    node_batches: dict[str, list[tuple[str, dict]]],
    desired_implements: dict[str, set[str]],
    reassessed: set[str],
    accepted_implements: Callable[[dict[str, set[str] | None]], Iterable[tuple[str, str]]] | None = None,
) -> tuple[set[tuple[str, str]], dict[str, dict], dict[str, dict[str, list[MentionAssessment]]]]:
    """Remove automatic implementation claims whose only positive source was withdrawn."""
    if not revoked_sources:
        return set(), {}, {}
    family_ids = set(revoked_sources)
    family_ids.update(alias for alias, canonical in publication_aliases.items() if canonical in family_ids)
    fetch_sources = getattr(client, "fetch_positive_mention_sources_batch", None)
    graph_rows = fetch_sources(sorted(family_ids)) if callable(fetch_sources) else []
    url_to_repository, repository_urls = _repository_url_indexes(repositories, graph_rows, repository_aliases)
    publication_times = {
        row["id"]: ((row.get("_processing") or {}).get("link_relevance") or {}).get("finished_at")
        for row in [*other_publications, *publications]
    }
    github_ids: dict[int, set[str]] = defaultdict(set)
    for row in repositories:
        if row.get("github_id") is not None:
            github_ids[row["github_id"]].add(repository_aliases.get(row["id"], row["id"]))
    current = _current_mention_assessments(links, publication_aliases, revoked_sources,
                                           publication_times, url_to_repository, github_ids)
    candidates, active, link_revoked, link_active, graph_revoked, graph_active = _source_pair_sets(
        links, graph_rows, publication_aliases, repository_aliases, revoked_sources, url_to_repository, current,
    )
    withdrawn = candidates - active
    protected_claims = set(claimed_relationships or ())
    if accepted_implements is not None:
        protected_claims.update(
            ("Repository", "IMPLEMENTS", "Publication", repository_id, publication_id)
            for repository_id, publication_id in accepted_implements({
                publication_id: None for publication_id in family_ids
            })
        )
    manual_pairs, manual_urls = _manual_implementation_sources(
        protected_claims, dropped_implements, publication_aliases, repository_aliases, repository_urls,
    )
    withdrawn.difference_update(manual_pairs)
    _filter_desired_implements(desired_implements, publication_aliases, repository_aliases, withdrawn)
    existing, unknown = _collect_existing_code_urls(
        client, family_ids, publication_aliases, publications, other_publications, node_batches, reassessed,
    )
    revoked_urls, active_urls = _combine_source_urls(link_revoked, graph_revoked, link_active, graph_active)
    props = _withdrawn_code_properties(revoked_urls, active_urls, existing, unknown, manual_urls)
    return withdrawn, props, current


def _manual_implementation_sources(
    claims: set[tuple[str, str, str, str, str]] | None, dropped: set[tuple[str, str]],
    publication_aliases: dict[str, str], repository_aliases: dict[str, str], repository_urls: dict[str, str],
) -> tuple[set[tuple[str, str]], dict[str, set[str]]]:
    """Return manual positive pairs and their URLs, excluding explicit unlink tombstones."""
    pairs: set[tuple[str, str]] = set()
    urls: dict[str, set[str]] = defaultdict(set)
    for src_label, rel_type, tgt_label, src_id, tgt_id in claims or ():
        if (src_label, rel_type, tgt_label) != ("Repository", "IMPLEMENTS", "Publication"):
            continue
        repository_id = repository_aliases.get(src_id, src_id)
        publication_id = publication_aliases.get(tgt_id, tgt_id)
        if (repository_id, publication_id) not in dropped:
            pairs.add((repository_id, publication_id))
            if url := repository_urls.get(repository_id):
                urls[publication_id].add(url)
    return pairs, urls


def _partial_code_urls(
    rows: list[dict], confirmed: dict[str, set[RepositoryCitation]],
    repositories: dict[str, dict[RepositoryCitation, str]],
    publication_aliases: dict[str, str], repository_aliases: dict[str, str],
    partial: set[str], revoked: dict[str, set[str]], excluded: set[tuple[str, str]],
    candidates: set[tuple[str, str]],
) -> dict[str, list[dict[str, str | None]]]:
    """Collect independently confirmed citations to add without replacing other versions' URLs."""
    additions: dict[str, list[dict[str, str | None]]] = defaultdict(list)
    for row in rows:
        source_id = row["publication_id"]
        publication_id = publication_aliases.get(source_id, source_id)
        if publication_id not in partial or source_id not in confirmed:
            continue
        withdrawn = revoked.get(publication_id, set())
        for link in row.get("links") or ():
            citation = repository_citation(link["url"], link.get("repository_github_id"))
            if citation not in confirmed[source_id] or link.get("is_relevant") is not True:
                continue
            if any(item.get("pdf_id") in withdrawn for item in link.get("occurrences") or ()):
                continue
            repo = repositories[source_id].get(citation)
            if repo is not None:
                repo = repository_aliases.get(repo, repo)
                if (repo, publication_id) in excluded:
                    continue
            elif (source_id, link["url"]) not in candidates:
                continue
            additions[publication_id].append({"repository_id": repo, "url": link["url"]})
    return additions


def _filter_desired_implements(
    desired: dict[str, set[str]], publications: dict[str, str], repositories: dict[str, str],
    withdrawn: set[tuple[str, str]],
) -> None:
    """Remove source-withdrawn pairs before batch synchronization."""
    for publication_id, repository_ids in desired.items():
        survivor = publications.get(publication_id, publication_id)
        stale = [repository_id for repository_id in repository_ids
                 if (repositories.get(repository_id, repository_id), survivor) in withdrawn]
        repository_ids.difference_update(stale)


def _combine_source_urls(
    link_revoked: dict[str, set[str]], graph_revoked: dict[str, set[str]],
    link_active: dict[str, set[str]], graph_active: dict[str, set[str]],
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Combine prepared and pre-write graph source URLs by canonical publication."""
    revoked: dict[str, set[str]] = defaultdict(set)
    active: dict[str, set[str]] = defaultdict(set)
    for source_map, target in ((link_revoked, revoked), (graph_revoked, revoked),
                               (link_active, active), (graph_active, active)):
        for publication_id, urls in source_map.items():
            target[publication_id].update(urls)
    return revoked, active



def _keep_graph_merges(client, label: str, nodes: list[tuple[str, dict]],
                       aliases: dict[str, str] | None = None) -> int:
    """Preserve graph-only merged_ids so republishing cannot undo a graph fold.

    Returns:
        How many nodes kept an id their row does not carry.
    """
    if not nodes:
        return 0
    held: dict[str, list[str]] = defaultdict(list)
    if aliases is None:
        aliases = client.fetch_merged_id_map(label)
    for alias, canonical in aliases.items():
        if alias != canonical:
            held[canonical].append(alias)
    kept = 0
    for node_id, props in nodes:
        known = props.get("merged_ids") or []
        extra = [alias for alias in held.get(node_id, ()) if alias not in known]
        if extra:
            props["merged_ids"] = [*known, *extra]
            kept += 1
    if kept:
        logger.info("nodes (:%s): %d node(s) kept a fold their row does not carry", label, kept)
    return kept


def _published_pdf_sources(
    publication_nodes: list[tuple[str, dict]], aliases: dict[str, str], other_publications: list[dict],
) -> tuple[dict[str, list[str]], set[str]]:
    """Write explicit survivor lists with native URLs from their independent versions."""
    direct = {node_id: props["pdf_urls"] for node_id, props in publication_nodes
              if isinstance(props.get("pdf_urls"), list)}
    sources = {node_id: urls for node_id, urls in direct.items() if node_id not in aliases}
    replaced = set(sources)
    for alias, survivor in aliases.items():
        if alias in direct:
            sources[survivor] = list(dict.fromkeys([*sources.get(survivor, []), *direct[alias]]))
    published_ids = {node_id for node_id, _ in publication_nodes}
    touched = {aliases.get(node_id, node_id) for node_id in published_ids}
    for row in sorted(other_publications, key=lambda row: row["id"]):
        node_id = row["id"]
        survivor = aliases.get(node_id, node_id)
        urls = row.get("pdf_urls")
        if node_id not in published_ids and survivor in touched and isinstance(urls, list):
            sources[survivor] = list(dict.fromkeys([*sources.get(survivor, []), *urls]))
    for node_id, props in publication_nodes:
        if node_id in replaced:
            props["pdf_urls"] = sources[node_id]
    return sources, replaced


def _occurrence_relevance_tag(link: dict, *, filtered: bool, synchronize: bool | None,
                             ambiguous: bool) -> str:
    """Store the classified verdict beside each source occurrence that received it."""
    if filtered or synchronize is False:
        return "unknown"
    if not ambiguous and link.get("classification_status") in (None, "classified"):
        if link.get("is_relevant") is True:
            return "positive"
        if link.get("is_relevant") is False:
            return "rejected"
    return "unclassified" if synchronize is True else "unknown"


def _repository_write_levels(repositories: Iterable[dict], published: Iterable[dict]) -> dict[str, int]:
    """Schedule releases before reusing a URL. Conflicts and cycles stay unpublished."""
    rows = {row["id"]: row for row in repositories if not _stage_failed(row, "repositories")}
    targets = {key: normalize_repo_url(row["url"]) for key, row in rows.items()}
    requested = Counter(targets.values())
    already_published = {row["id"]: row for row in published}
    occupants: dict[str, set[str]] = defaultdict(set)
    for key, row in already_published.items():
        occupants[normalize_repo_url(row["url"])].add(key)

    waiting: dict[str, set[str]] = {}
    dependents: dict[str, list[str]] = defaultdict(list)
    for key, row in rows.items():
        target = targets[key]
        identity = row.get("github_id")
        previous = already_published.get(key, {}).get("github_id")
        if identity is not None and previous not in (None, identity):
            continue
        if requested[target] > 1 and key not in occupants[target]:
            continue
        dependencies = occupants[target] - {key}
        if any(targets.get(owner, target) == target for owner in dependencies):
            continue
        waiting[key] = dependencies
        for owner in dependencies:
            dependents[owner].append(key)

    levels: dict[str, int] = {}
    ready = [key for key, dependencies in waiting.items() if not dependencies]
    level = 0
    while ready:
        next_ready = []
        for key in ready:
            levels[key] = level
            for dependent in dependents[key]:
                waiting[dependent].remove(key)
                if not waiting[dependent]:
                    next_ready.append(dependent)
        ready = next_ready
        level += 1
    return levels


def _unpublished_positive_sources(
    client: Neo4jClient | AuditedNeo4jClient, missing: dict[str, set[str]], aliases: dict[str, str],
) -> set[str]:
    """Protect graph-only versions whose positive evidence is absent from the prepared store."""
    fetch = getattr(client, "fetch_positive_mention_sources_batch", None)
    if not missing or not callable(fetch):
        return set()
    protected = set()
    members = sorted(set(missing).union(*missing.values()))
    for batch in chunked(members):
        for row in fetch(batch):
            source = row["publication_id"]
            survivor = aliases.get(source, source)
            absent = missing.get(survivor, set())
            judgments = read_assessments(row)
            legacy = not judgments and (row.get("is_relevant") or "positive" in (row.get("source_relevance") or ()))
            if legacy or any(item.publication_id in absent and item.verdict == "positive" for item in judgments):
                protected.add(survivor)
    return protected


def _resolved_mention_claims(
    claims: Iterable[tuple[str, str, str, str, str]], lookup: RepositoryLookup, references: dict[str, dict],
) -> set[tuple[str, str, str, str, str]]:
    """Follow manual mentions through a candidate promotion or a repository rename."""
    resolved = set()
    for src, rel, tgt, publication, url in claims:
        if (src, rel) != ("Publication", "MENTIONS_LINK") or tgt not in {"LinkCandidate", "Repository"}:
            continue
        matches = lookup.matches(url)
        if len(matches) == 1 and not lookup.has_citation_conflict(url):
            current = references[next(iter(matches))]["url"]
            resolved.add((src, rel, "Repository", publication, current))
    return resolved


def load_prepared_rows(
    client: Neo4jClient | AuditedNeo4jClient,
    rows_by_file: dict[str, list[dict]],
    dropped_relationships: set[tuple[str, str, str, str, str]] | None = None,
    dropped_candidates: set[str] | None = None,
    report: Progress | None = None,
    claimed_relationships: set[tuple[str, str, str, str, str]] | None = None,
    prepared: PreparedStore | None = None,
    accepted_implements: Callable[[dict[str, set[str] | None]], Iterable[tuple[str, str]]] | None = None,
    repository_references: Iterable[dict] = (),
    prior_automatic_claims: Mapping[str, set[str]] | None = None,
    repository_history: Iterable[dict] = (),
    repository_write_levels: Mapping[str, int] | None = None,
    pdf_source_result: dict[str, object] | None = None,
) -> set[str]:
    """Load nodes, relationships, then folds and explicit withdrawals in batches.

    Args:
        rows_by_file: Prepared rows keyed by entity filename; missing files are empty.
        dropped_relationships: Manually unlinked edges, as
            (src_label, rel_type, tgt_label, src_id, tgt_id), skipped before upserts.
        dropped_candidates: Manually deleted LinkCandidate ids.
        report: Progress callback; may raise to cancel between batches.
        claimed_relationships: Edges added by hand, protected from automatic cleanup.
        prepared: Cross-group point lookups for missing publication versions, used only to protect evidence.
        accepted_implements: Look up cross-group claims given each assessed publication's repository IDs.
        repository_references: Already published repositories available for resolving citations.
        prior_automatic_claims: Prepared repository IDs for legacy citations without a GitHub ID.
        repository_history: Identity references from other groups, used to detect reused addresses.
        repository_write_levels: Repository IDs ordered by the address releases they depend on.
        pdf_source_result: Optional output holder for PDF URLs and replacement IDs used by overrides.

    Returns:
        Publication IDs whose citation edges are awaiting assessment or disambiguation.

    Raises:
        ValueError: A repository to be published lacks a nonblank string name or URL.
            Both fields are checked before any graph calls.
    """
    validate_prepared_repository_names(rows_by_file)
    node_batches: dict[str, list[tuple[str, dict]]] = defaultdict(list)
    person_nodes: list[tuple[str, dict]] = []
    rel_batches: dict[tuple[str, str, str, str], list[tuple[str, str, dict]]] = defaultdict(list)
    references = {row["id"]: row for row in repository_references}
    repositories = rows_by_file.get("repositories.jsonl") or []
    if repository_write_levels is None:
        repository_write_levels = _repository_write_levels(repositories, references.values())
    repository_rows = [row for row in repositories
                       if row["id"] in repository_write_levels or _stage_failed(row, "repositories")]
    deferred = len(repositories) - len(repository_rows)
    if deferred:
        logger.warning("repositories: deferred %d update(s) until their GitHub addresses or identities can be reconciled",
                       deferred)
    for row in repository_rows:
        if _stage_failed(row, "repositories"):
            continue
        previous = references.get(row["id"], {})
        references[row["id"]] = {
            **row,
            "cited_urls": [*(previous.get("cited_urls") or ()), *(row.get("cited_urls") or ())],
            "merged_ids": [*(previous.get("merged_ids") or ()), *(row.get("merged_ids") or ())],
        }
    lookup = RepositoryLookup.from_rows(references.values())
    history_lookup = (RepositoryLookup.from_rows(chain(references.values(), repository_history))
                      if repository_history else lookup)
    repo_links_rows = rows_by_file.get("repo_links.jsonl") or []
    legacy_claims = defaultdict(set)
    for publication_id, repository_ids in (prior_automatic_claims or {}).items():
        legacy_claims[publication_id].update(repository_ids)
    for repository in repository_rows:
        for publication_id in repository.get("automatic_publication_ids") or ():
            legacy_claims[publication_id].add(repository["id"])
    repositories_by_citation: dict[str, dict[RepositoryCitation, str]] = defaultdict(dict)
    ambiguous_urls: dict[str, set[str]] = defaultdict(set)
    for row in repo_links_rows:
        publication_id = row["publication_id"]
        resolved, ambiguous = resolve_repo_link_targets(
            row, lookup, references, legacy_claims.get(publication_id, ()), history_lookup=history_lookup,
        )
        repositories_by_citation[publication_id] = resolved
        if ambiguous:
            ambiguous_urls[publication_id] = ambiguous
    candidate_promotions: dict[tuple[str, str], str] = {}
    repository_ids_by_url = {row["url"]: row["id"] for row in references.values()}
    mentions_scope = {
        row["id"] for row in rows_by_file.get("publications.jsonl") or []
        if _stage_succeeded(row, "code_links")
    } & {
        row["publication_id"] for row in rows_by_file.get("repo_links.jsonl") or []
        if isinstance(row.get("links"), list)
    }
    node_merges: dict[str, list[tuple[str, str]]] = defaultdict(list)
    implements_scope, incomplete_relevance_scope, confirmed_links = _relevance_scopes(
        rows_by_file.get("publications.jsonl") or [], repo_links_rows,
    )
    incomplete_relevance_scope.update(ambiguous_urls)
    implements_scope.difference_update(incomplete_relevance_scope)
    mentions_scope.difference_update(incomplete_relevance_scope)
    desired_implements: dict[str, set[str]] = {
        publication_id: set() for publication_id in implements_scope
    }
    automatic_claims: dict[str, set[str]] = {}

    def same_repository(alias: str, canonical: str) -> bool:
        left = references.get(alias, {}).get("github_id")
        right = references.get(canonical, {}).get("github_id")
        return left is None or right is None or left == right

    for filename, spec_key in FILE_SPECS.items():
        rows = repository_rows if spec_key == "repository" else rows_by_file.get(filename)
        if not rows:
            logger.info("%s: no rows, skipping", filename)
            continue
        spec = NODE_REGISTRY[spec_key]
        skipped_failed = 0
        for row in rows:
            if spec_key == "repository":
                automatic = set(row.get("automatic_publication_ids") or []).difference(
                    row.get("curated_publication_ids") or (),
                )
                if automatic:
                    automatic_claims[row["id"]] = automatic
                for publication_id in row.get("publication_ids") or []:
                    if publication_id in implements_scope:
                        desired_implements[publication_id].add(row["id"])
            if spec_key == "repository" and _stage_failed(row, "repositories"):
                # Never enriched successfully: a name/url stub would pollute
                # the graph; it gets loaded once a retry succeeds.
                skipped_failed += 1
                continue
            labels, node = extract_node(row, spec)
            merged_ids = row.get("merged_ids") or []
            if spec_key == "repository":
                merged_ids = [alias for alias in merged_ids if same_repository(alias, row["id"])]
                if "merged_ids" in node[1]:
                    node[1]["merged_ids"] = merged_ids
            if spec_key == "publication":
                if row["id"] in implements_scope:
                    # Successful reclassification must clear an obsolete code_url.
                    node[1]["code_url"] = row.get("code_url")
                elif row["id"] in incomplete_relevance_scope:
                    # Keep the graph's last complete publication-level verdict.
                    node[1].pop("has_code", None)
                    node[1].pop("code_url", None)
            node_batches[labels].append(node)
            for merged_id in merged_ids:
                node_merges[spec_key].append((merged_id, row["id"]))
            for key, rels in extract_relationships(row, spec).items():
                if key[2] == "MENTIONS_LINK" and row["id"] in mentions_scope:
                    # A completed extraction supersedes the legacy publication field.
                    continue
                rel_batches[key].extend(rels)
        if skipped_failed:
            logger.info("%s: skipped %d failed (never enriched) row(s)", filename, skipped_failed)

    # Both person specs share one file and label but allow different relationships.
    person_merges: list[tuple[str, str]] = []
    for row in rows_by_file.get("persons.jsonl") or ():
        spec = person_spec(row)
        _labels, node = extract_node(row, spec)
        # Explicit withdrawals must reach SET += as nulls; an unknown source value must not erase the graph.
        for field in (row.get("github_match") or {}).get("cleared_fields") or ():
            if field in ("github", "email") and row.get(field) is None:
                node[1][field] = None
        person_nodes.append(node)
        for merged_id in row.get("merged_ids") or []:
            person_merges.append((merged_id, row["id"]))
        for key, rels in extract_relationships(row, spec).items():
            rel_batches[key].extend(rels)

    repo_links_rows = rows_by_file.get("repo_links.jsonl")
    known_merges = {
        label: client.fetch_merged_id_map(label) for label in ("Person", "Publication", "Repository")
    }
    # Validate the complete alias graph before writes and before splitting it
    # into chunks: a chain can span two different chunks or source groups.
    merge_plans = {
        label: flatten_merges([*pairs, *known_merges[label].items()], label=label)
        for label, pairs in (
            ("Person", person_merges),
            ("Publication", node_merges["publication"]),
            ("Repository", node_merges["repository"]),
        )
    }
    known_merges["Repository"] = {
        alias: canonical for alias, canonical in known_merges["Repository"].items()
        if same_repository(alias, canonical)
    }
    merge_plans["Repository"] = flatten_merges(
        [*node_merges["repository"], *known_merges["Repository"].items()], label="Repository",
    )
    merged_id_maps = {label: dict(plan) for label, plan in merge_plans.items()}
    _keep_graph_merges(client, "Person", person_nodes, known_merges["Person"])
    publication_aliases = dict(merge_plans["Publication"])
    repository_aliases = dict(merge_plans["Repository"])
    dropped_mentions = {
        (publication_aliases.get(pub, pub), repository_aliases.get(target, target))
        for src, rel, tgt, pub, target in dropped_relationships or ()
        if (src, rel, tgt) == MENTION_RELATIONSHIP
    }
    claims = claimed_relationships or set()
    mention_claims = claims | _resolved_mention_claims(claims, lookup, references)
    for src, rel, tgt, pub, target in mention_claims:
        if (src, rel, tgt) == MENTION_RELATIONSHIP:
            repo = repository_ids_by_url.get(target, target)
            pair = publication_aliases.get(pub, pub), repository_aliases.get(repo, repo)
            if (*MENTION_RELATIONSHIP, *pair) not in (dropped_relationships or ()):
                dropped_mentions.discard(pair)
    dropped_implements = {
        (repository_aliases.get(src_id, src_id), publication_aliases.get(tgt_id, tgt_id))
        for src_label, rel_type, tgt_label, src_id, tgt_id in dropped_relationships or ()
        if (src_label, rel_type, tgt_label) == ("Repository", "IMPLEMENTS", "Publication")
    }
    # A decision made on the survivor supersedes an older deletion inherited from an alias.
    dropped_implements.difference_update(
        (repo, paper) for src, rel, tgt, repo, paper in claimed_relationships or ()
        if (src, rel, tgt) == ("Repository", "IMPLEMENTS", "Publication")
        and (src, rel, tgt, repo, paper) not in (dropped_relationships or ())
    )
    publications = rows_by_file.get("publications.jsonl") or []
    partial_mentions, other_publications, other_links = _mention_coverage(
        publications, repo_links_rows or [], publication_aliases, mentions_scope, prepared,
    )
    revoked_pdfs, renewed = _revoked_mention_pdfs(
        repo_links_rows or [], [*publications, *other_publications], publication_aliases, other_links, prepared,
    )
    # A sibling can look empty only because its snapshot predates renewed approval.
    sibling_renewals: set[str] = set()
    if other_links:
        _, sibling_renewals = _revoked_mention_pdfs(
            other_links, [*publications, *other_publications], publication_aliases, [], prepared,
        )
    partial_mentions.update(renewed | sibling_renewals)
    for key in list(implements_scope):
        if publication_aliases.get(key, key) in renewed:
            implements_scope.remove(key)
            incomplete_relevance_scope.add(key)
            confirmed_links.pop(key, None)
    deleted_publications = tombstoned_ids(prepared.db, "Publication") if prepared is not None and other_publications else set()
    # A folded publication is a complete snapshot only when every known alias
    # is covered here, or was explicitly consolidated into a versioned survivor.
    complete_publication_rows = {
        row["id"]: row for row in publications if row["id"] in implements_scope
    }
    publication_members: dict[str, set[str]] = defaultdict(set)
    for alias, survivor in publication_aliases.items():
        publication_members[survivor].update((alias, survivor))
    touched_implement_survivors = {
        publication_aliases.get(publication_id, publication_id) for publication_id in implements_scope
    }
    missing_implement_aliases = set().union(*(
        publication_members.get(survivor, {survivor}) - implements_scope
        for survivor in touched_implement_survivors
    )) if touched_implement_survivors else set()
    other_implement_publications = (
        list(prepared.get_rows("publications", missing_implement_aliases))
        if prepared is not None and missing_implement_aliases else []
    )
    independent_implement_ids = {row["id"] for row in other_implement_publications}
    independent_mention_ids = {row["publication_id"] for row in other_links}
    partial_implements = set(sibling_renewals)
    complete_rows_by_survivor: dict[str, list[dict]] = defaultdict(list)
    for publication_id, row in complete_publication_rows.items():
        complete_rows_by_survivor[publication_aliases.get(publication_id, publication_id)].append(row)
    complete_siblings, incomplete_siblings, confirmations = _relevance_scopes(other_publications, other_links)
    no_code = {
        row["id"] for row in other_publications
        if _stage_succeeded(row, "code_links") and confirmations.get(row["id"]) == set()
        and not row.get("has_code") and not row.get("code_url")
    }
    empty = {row["publication_id"] for row in other_links if row.get("links") == []} & no_code
    graph_only: dict[str, set[str]] = {}
    for survivor in touched_implement_survivors:
        members = publication_members.get(survivor, {survivor})
        missing = members - implements_scope
        if not missing:
            continue
        if survivor in sibling_renewals:
            continue
        if survivor in implements_scope and missing <= no_code and not (missing & incomplete_relevance_scope):
            if members - mentions_scope <= empty:
                partial_mentions.discard(survivor)
            continue
        verified_consolidation = any(
            missing.issubset({
                version.get("openalex_id") for version in row.get("versions") or ()
                if isinstance(version, dict) and version.get("openalex_id")
            })
            and not (missing & independent_implement_ids)
            for row in complete_rows_by_survivor.get(survivor, ())
        )
        if verified_consolidation:
            continue
        if prepared is None or missing & (independent_implement_ids | independent_mention_ids):
            partial_implements.add(survivor)
        elif not any(missing.issubset(row.get("merged_ids") or ()) for row in complete_rows_by_survivor.get(survivor, ())):
            graph_only[survivor] = missing
    partial_implements.update(_unpublished_positive_sources(client, graph_only, publication_aliases))
    keep_published_code = partial_implements | renewed | {
        publication_aliases.get(key, key) for key in (complete_siblings - no_code) | incomplete_siblings
    }
    for node_id, props in node_batches.get("Publication", []):
        if publication_aliases.get(node_id, node_id) in keep_published_code:
            props.pop("has_code", None)
            props.pop("code_url", None)
    pdf_sources, replaced_pdf_sources = _published_pdf_sources(
        node_batches.get("Publication", []), publication_aliases,
        [row for row in other_publications if row["id"] not in deleted_publications],
    )
    withdrawn_implements, withdrawn_publication_props, current_assessments = _reconcile_revoked_implements(
        client,
        publication_aliases,
        repository_aliases,
        revoked_pdfs,
        publications,
        other_publications,
        [*(repo_links_rows or []), *other_links],
        [*references.values(), *(rows_by_file.get("repositories.jsonl") or [])],
        claimed_relationships,
        dropped_implements,
        node_batches,
        desired_implements,
        touched_implement_survivors - keep_published_code,
        accepted_implements,
    )
    for label in ("Publication", "Repository"):
        _keep_graph_merges(client, label, node_batches.get(label) or [], known_merges[label])

    incomplete = {publication_aliases.get(key, key) for key in incomplete_relevance_scope}
    prepared_claims: dict[str, set[str]] = defaultdict(set)
    confirmed_by_publication: dict[str, set[str]] = defaultdict(set)
    if accepted_implements is not None:
        scope = {publication_aliases.get(key, key) for key in implements_scope} - incomplete
        identities: dict[str, set[str]] = defaultdict(set)
        for alias, canonical in repository_aliases.items():
            identities[canonical].add(alias)
        for key, links in confirmed_links.items():
            approved = confirmed_by_publication[publication_aliases.get(key, key)]
            for citation in links:
                if repo_id := repositories_by_citation[key].get(citation):
                    canonical = repository_aliases.get(repo_id, repo_id)
                    approved.add(canonical)
                    approved.update(identities[canonical])
        related = {key: confirmed_by_publication.get(key) for key in scope}
        related.update({alias: related[canonical] for alias, canonical in publication_aliases.items() if canonical in scope})
        if related:
            for repo, pub in accepted_implements(related):
                prepared_claims[publication_aliases.get(pub, pub)].add(repository_aliases.get(repo, repo))

    def keep_implements(repo: str, pub: str) -> bool:
        if pub not in automatic_claims.get(repo, ()):
            return True
        canonical_pub = publication_aliases.get(pub, pub)
        return canonical_pub not in incomplete and (
            canonical_pub not in confirmed_by_publication
            or repository_aliases.get(repo, repo) in prepared_claims.get(canonical_pub, ())
        )

    if automatic_claims and (incomplete or confirmed_by_publication):
        for key, rels in rel_batches.items():
            if key[2] == "IMPLEMENTS":
                rels[:] = [(repo, pub, props) for repo, pub, props in rels if keep_implements(repo, pub)]
    if repo_links_rows:
        mentions_key = ("Publication", "LinkCandidate", "MENTIONS_LINK", "id")
        mentions_repo_key = ("Publication", "Repository", "MENTIONS_LINK", "url")
        relevance_times = {row["id"]: ((row.get("_processing") or {}).get("link_relevance") or {}).get("finished_at")
                           for row in publications}
        for row in repo_links_rows:
            publication_id = row["publication_id"]
            relevance_sync = (
                True
                if publication_id in implements_scope
                else (False if publication_id in incomplete_relevance_scope else None)
            )
            candidate_nodes, repo_edges, candidate_edges, promotions = extract_repo_links(
                row,
                {key: references[repo_id]["url"] for key, repo_id in repositories_by_citation[publication_id].items()},
                dropped_candidates=(dropped_candidates or set()) | ambiguous_urls[publication_id],
                synchronize_relevance=relevance_sync,
                revoked_pdf_ids=revoked_pdfs.get(publication_aliases.get(publication_id, publication_id), frozenset()),
                assessment_finished_at=relevance_times.get(publication_id),
            )
            node_batches["LinkCandidate"].extend(candidate_nodes)
            rel_batches[mentions_repo_key].extend(repo_edges)
            rel_batches[mentions_key].extend(candidate_edges)
            candidate_promotions.update(((publication_id, url), target) for url, target in promotions)
    else:
        logger.info("repo_links.jsonl: no rows, skipping")

    node_total = len(person_nodes) + sum(len(nodes) for nodes in node_batches.values())
    written = 0
    for labels, nodes in node_batches.items():
        batches = [nodes]
        if labels == "Repository":
            nodes_by_level = defaultdict(list)
            for node in nodes:
                nodes_by_level[repository_write_levels[node[0]]].append(node)
            batches = [nodes_by_level[level] for level in sorted(nodes_by_level)]
        for batch in batches:
            for chunk in chunked(batch):
                client.upsert_nodes_batch(labels, chunk)
                written += len(chunk)
                _tick(report, "выкладка узлов", written, node_total)
        logger.info("nodes (:%s): loaded %d", labels, len(nodes))

    for chunk in chunked(person_nodes):
        client.upsert_person_nodes_batch(chunk)
        written += len(chunk)
        _tick(report, "выкладка узлов", written, node_total)
    itmo_count = sum(1 for _, props in person_nodes if props.get("is_itmo"))
    logger.info(
        "nodes (:Person): loaded %d (itmo=%d, external=%d)",
        len(person_nodes), itmo_count, len(person_nodes) - itmo_count,
    )

    # A single URL may resolve differently for each publication.
    for chunk in chunked([(url, target, pub) for (pub, url), target in candidate_promotions.items()]):
        client.promote_link_candidates_batch(chunk)

    withdrawn_by_source = {
        **revoked_pdfs,
        **{alias: revoked_pdfs[survivor] for alias, survivor in publication_aliases.items() if survivor in revoked_pdfs},
    }
    rel_total = sum(len(rels) for rels in rel_batches.values())
    linked = 0
    for (src_label, tgt_label, rel_type, tgt_match_prop), rels in rel_batches.items():
        if dropped_relationships:
            implements_by_id = (src_label, rel_type, tgt_label, tgt_match_prop) == (
                "Repository", "IMPLEMENTS", "Publication", "id",
            )
            if implements_by_id:
                kept = [(repo, pub, props) for repo, pub, props in rels
                        if (repository_aliases.get(repo, repo), publication_aliases.get(pub, pub)) not in dropped_implements]
            elif (src_label, rel_type, tgt_label) == MENTION_RELATIONSHIP:
                kept = []
                for pub, url, props in rels:
                    paper = publication_aliases.get(pub, pub)
                    repo = repository_ids_by_url.get(url, url)
                    if (paper, url) in dropped_mentions or (paper, repository_aliases.get(repo, repo)) in dropped_mentions:
                        continue
                    kept.append((pub, url, props))
            else:
                kept = [(src_id, tgt_id, props) for src_id, tgt_id, props in rels
                        if (src_label, rel_type, tgt_label, src_id, tgt_id) not in dropped_relationships]
            if len(kept) != len(rels):
                logger.info("relationships (:%s)-[:%s]->(:%s): %d skipped as unlinked by hand",
                            src_label, rel_type, tgt_label, len(rels) - len(kept))
                # Skipped edges still count toward completed progress.
                linked += len(rels) - len(kept)
            rels = kept
        for chunk in chunked(rels):
            if rel_type == "MENTIONS_LINK" and (partial_mentions or withdrawn_by_source or incomplete_relevance_scope):
                _preserve_partial_mentions(
                    client, tgt_label, chunk, partial_mentions, withdrawn_by_source, incomplete_relevance_scope,
                )
            client.upsert_relationships_batch(src_label, tgt_label, rel_type, chunk, tgt_match_prop)
            linked += len(chunk)
            _tick(report, "выкладка связей", linked, rel_total)
        logger.info("relationships (:%s)-[:%s]->(:%s): requested %d", src_label, rel_type, tgt_label, len(rels))

    # Fold only after upserts: an incoming relationship may still name an
    # alias present in this batch. Deleting it earlier makes MATCH lose that edge.
    for chunk in chunked(person_merges):
        client.merge_person_nodes_batch(chunk)
    for chunk in chunked(node_merges["publication"]):
        client.merge_publication_nodes_batch(chunk)
    for chunk in chunked(node_merges["repository"]):
        client.merge_repository_nodes_batch(chunk)

    # Reapply graph-only folds after an older group's rows recreated their aliases.
    for label, fold in (
        ("Person", client.merge_person_nodes_batch),
        ("Publication", client.merge_publication_nodes_batch),
        ("Repository", client.merge_repository_nodes_batch),
    ):
        for chunk in chunked(merge_plans[label]):
            fold(chunk)

    _sync_github_withdrawals(client, rows_by_file.get("persons.jsonl") or [],
                             merged_id_maps["Person"], repository_aliases,
                             dropped_relationships, claimed_relationships)
    desired_mentions: dict[str, tuple[set[str], set[str]]] = {}
    for publication_id in mentions_scope:
        canonical_id = publication_aliases.get(publication_id, publication_id)
        if canonical_id not in partial_mentions:
            desired_mentions.setdefault(canonical_id, (set(), set()))

    claimed_mentions: dict[str, tuple[set[str], set[str]]] = {key: (set(), set()) for key in revoked_pdfs}

    def keep_mention(scope: dict[str, tuple[set[str], set[str]]], publication_id: str,
                     target_label: str, target_id: str) -> None:
        canonical_id = publication_aliases.get(publication_id, publication_id)
        if canonical_id not in scope:
            return
        repositories, candidates = scope[canonical_id]
        if target_label == "LinkCandidate" and (repository_url := candidate_promotions.get((publication_id, target_id))):
            target_label, target_id = "Repository", repository_url
        if target_label == "Repository":
            repository_id = repository_ids_by_url.get(target_id, target_id)
            repositories.add(repository_aliases.get(repository_id, repository_id))
        elif target_label == "LinkCandidate":
            candidates.add(target_id)

    for (src_label, tgt_label, rel_type, _), rels in rel_batches.items():
        if src_label == "Publication" and rel_type == "MENTIONS_LINK":
            for src_id, tgt_id, _ in rels:
                keep_mention(desired_mentions, src_id, tgt_label, tgt_id)
    for src_label, rel_type, tgt_label, src_id, tgt_id in mention_claims:
        if src_label == "Publication" and rel_type == "MENTIONS_LINK":
            keep_mention(desired_mentions, src_id, tgt_label, tgt_id)
            keep_mention(claimed_mentions, src_id, tgt_label, tgt_id)
    withdrawn_repositories: dict[str, list[str]] = defaultdict(list)
    for repository_id, publication_id in sorted(withdrawn_implements):
        withdrawn_repositories[publication_id].append(repository_id)
    excluded_code = withdrawn_implements | dropped_implements
    positive_candidates = {
        (source, url)
        for source, url, props in rel_batches.get(("Publication", "LinkCandidate", "MENTIONS_LINK", "id"), ())
        if props.get("is_relevant") is True
        and ("Publication", "MENTIONS_LINK", "LinkCandidate", source, url) not in (dropped_relationships or ())
    } if partial_implements else set()
    confirmed_code_urls = _partial_code_urls(
        repo_links_rows or [], confirmed_links, repositories_by_citation, publication_aliases,
        repository_aliases, partial_implements, revoked_pdfs, excluded_code, positive_candidates,
    )
    revocation_rows = []
    for key in sorted(revoked_pdfs.keys() | confirmed_code_urls.keys()):
        ids = revoked_pdfs.get(key, set())
        repositories, candidates = claimed_mentions.get(key, (set(), set()))
        row = {"publication_id": key, "pdf_ids": sorted(ids),
               "repository_keys": sorted(repositories), "candidate_ids": sorted(candidates)}
        if key in withdrawn_repositories:
            row["withdrawn_repository_ids"] = withdrawn_repositories[key]
        if key in withdrawn_publication_props:
            row["publication_props"] = withdrawn_publication_props[key]
        if assessments := current_assessments.get(key):
            row["prepared_assessments"] = {repo: [item.encode() for item in items] for repo, items in assessments.items()}
        if urls := confirmed_code_urls.get(key):
            row["confirmed_code_urls"] = urls
        revocation_rows.append(row)
    for chunk in chunked(revocation_rows):
        client.revoke_mention_pdfs_batch(chunk)
    mentions_rows = [
        (publication_id, sorted(repositories), sorted(candidates))
        for publication_id, (repositories, candidates) in sorted(desired_mentions.items())
    ]
    removed_mentions = 0
    synchronized_mentions = 0
    for chunk in chunked(mentions_rows):
        removed_mentions += client.sync_mentions_links_batch(chunk)
        synchronized_mentions += len(chunk)
        _tick(report, "синхронизация упоминаний", synchronized_mentions, len(mentions_rows))
    if mentions_rows:
        logger.info("MENTIONS_LINK: synchronized %d publication(s), removed %d stale edge(s)",
                    len(mentions_rows), removed_mentions)

    resolved_implements: dict[str, set[str]] = defaultdict(set)
    for publication_id, repository_ids in desired_implements.items():
        canonical_publication_id = publication_aliases.get(publication_id, publication_id)
        resolved_implements[canonical_publication_id].update(
            repository_aliases.get(repository_id, repository_id)
            for repository_id in repository_ids
            if keep_implements(repository_id, publication_id)
        )
    for repository_id, publication_id in dropped_implements:
        resolved_implements.get(publication_id, set()).discard(repository_id)
    for publication_id in incomplete:
        resolved_implements.pop(publication_id, None)
    for publication_id, repositories in prepared_claims.items():
        if publication_id in resolved_implements:
            resolved_implements[publication_id].update(repositories)
    # Manual claims are independent provenance, not stale model verdicts.
    for src_label, rel_type, tgt_label, src_id, tgt_id in claimed_relationships or ():
        if (src_label, rel_type, tgt_label) != ("Repository", "IMPLEMENTS", "Publication"):
            continue
        canonical_publication_id = publication_aliases.get(tgt_id, tgt_id)
        canonical_repository_id = repository_aliases.get(src_id, src_id)
        if (canonical_publication_id in resolved_implements
                and (canonical_repository_id, canonical_publication_id) not in dropped_implements):
            resolved_implements[canonical_publication_id].add(canonical_repository_id)
    implements_rows = [
        (publication_id, sorted(repository_ids))
        for publication_id, repository_ids in sorted(resolved_implements.items())
        if publication_id not in partial_implements
    ]
    removed_implements = 0
    for chunk in chunked(implements_rows):
        removed_implements += client.sync_implements_relationships_batch(chunk)
    if implements_rows:
        logger.info(
            "relationships (:Repository)-[:IMPLEMENTS]->(:Publication): "
            "synchronized %d publication(s), removed %d stale edge(s)",
            len(implements_rows),
            removed_implements,
        )
    if pdf_source_result is not None:
        pdf_source_result["pdf_urls"] = pdf_sources
        pdf_source_result["replaced_publications"] = replaced_pdf_sources
    return incomplete | partial_implements
