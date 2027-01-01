"""Merge prepared rows that describe the same real-world entity.

Persons
    OpenAlex sometimes splits one researcher into several author records
    (e.g. "Nikolay Nikitin" and "Nikolay O. Nikitin"). Person identity is the
    OpenAlex author ID, so each record is its own person until folded:

    1. ORCID: two persons carrying the same ORCID are the same author.
    2. Name variant: one person's display name is among the other's OpenAlex
       name variants, both are ITMO-affiliated, and they share a coauthor.
    3. Identical name plus corroboration: two ITMO-affiliated persons with
       identical full display names who also share a coauthor, a department
       or a research field. Disjoint contact addresses make department/field
       corroboration too weak for an automatic merge.
    4. Staff record: two ITMO-affiliated persons whose names resolve to the
       same row of the official staff catalog (one row is one employee). This
       bridges spellings the other rules cannot, e.g. "Alexey Valentinovich
       Dukhanov" and "A. V. Dukhanov".

    Merge policy: a name is evidence, never proof. Transliteration collapses
    distinct Russian names and common surnames (Smirnov, Ivanov) collide
    within one university, so rule 3 requires an independent signal and a name
    given as initials is never enough alone. An explicitly different identity
    field (ORCID, GitHub login, Google Scholar id, staff record) always
    keeps a pair separate. Pairs with weaker evidence (a variant match without
    a shared coauthor, a namesake outside ITMO, a single-token name, an
    identical name with nothing corroborating it) are not merged automatically;
    they go to the review journal with the reason.

    The corroboration signals are coarse: a shared field is weak on its own,
    and a shared department is only as good as the affiliation strings.

    Every heuristic decision is journalled to dedup_candidates.jsonl in the
    group directory: merges carry status "merged" with the rule(s) that
    justified them, held-back pairs and groups carry status "held" with the
    reasons. The same rules serve the graph-wide pass (pauk/graph/dedup.py),
    which compares persons across published groups.

Publications
    Rows sharing a DOI are one publication. The historical title rule remains
    only for schema-v1 rows; schema-v2 title/author matches wait for a review
    answer. Merging is lossless: every record folds into `source_records` and
    OpenAlex records are dual-written to `versions` during compatibility.

Repositories
    A renamed or transferred GitHub repository keeps its numeric id, so rows
    sharing one are the same repository. All URLs it was cited by survive in
    `cited_urls`.

The stage re-examines the whole group on every run instead of using per-row
processing states to skip it; person resolution may call the LLM. Merged-away
ids are recorded on the surviving row (merged_ids) so re-normalization keeps
routing the old id to the canonical row and the graph loader can fold
previously published duplicate nodes.
"""

from __future__ import annotations

import json
import logging
import re
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from copy import deepcopy
from datetime import UTC, date, datetime
from functools import partial
from itertools import combinations
from typing import Any

from pauk.aliases import flatten_merges
from pauk.models import (
    ClassificationStatus,
    CodeLink,
    LinkOccurrence,
    Person,
    Publication,
    PublicationSourceRecord,
    PublicationVersion,
    RepoLink,
    Repository,
    VersionAuthor,
)
from pauk.models.processing import ProcessingState, ProcessingStatus
from pauk.models.publication import ArxivSource
from pauk.pipeline.github_matches import apply_matches, retract_matches
from pauk.pipeline.membership import apply_membership, coalesce_authorships, source_observed_at
from pauk.pipeline.normalize import (
    NOT_A_PERSON_NAME,
    _abstract,
    _fallback_person_id,
    _merge_person,
    _short_id,
)
from pauk.pipeline.person_identity import (
    missing_external_profile,
    person_openalex_ids,
    trusted_person_orcid,
)
from pauk.pipeline.publication_identity import (
    normalize_publication_doi,
    publication_details_with_versions,
    publication_identity_map,
)
from pauk.pipeline.work_authorships import WorkAuthorships
from pauk.storage import review
from pauk.storage.atomic import AtomicWriter
from pauk.storage.identity_refs import repoint_person_references
from pauk.storage.person_identity import openalex_orcid_references
from pauk.storage.person_merge_sources import preserve as preserve_person_sources
from pauk.storage.review import DIFFERENT, SAME
from pauk.urls import deduplicate_repo_urls, normalize_repo_url, repository_merge_groups

from .author_names import (
    RussianNamesCatalog,
    _record_id,
    _unmix_alphabets,
    catalog_path,
)
from .base import EnrichmentStage
from .code_links import ARCHIVED_DEPOSIT_REASON, merged_pdf_request_key

logger = logging.getLogger(__name__)

CANDIDATES_FILENAME = "dedup_candidates.jsonl"

# normalize.py stores works without a title under this placeholder; it says
# nothing about the work, so it must never be treated as a shared title.
PLACEHOLDER_TITLES = {"", "untitled"}

def _publication_rank_key(publication_type: str | None, publication_date_ordinal: int,
                          author_count: int, publication_id: str) -> tuple[int, int, int, str]:
    """Sort key for the representative record of one work.

    A journal article is the preferred face of a work and a preprint the
    least preferred one. Other OpenAlex work types (and a missing type) are
    deliberately equal between those two extremes. Within a status, newer
    records win, then the record with more authors; the id makes ties stable.
    """
    status_rank = {"article": 0, "preprint": 2}.get((publication_type or "").casefold(), 1)
    return status_rank, -publication_date_ordinal, -author_count, publication_id


def _norm(name: str | None) -> str:
    return " ".join((name or "").split()).casefold()


def _norm_name(name: str | None) -> str:
    """A person's name, with mixed alphabets settled before comparing.

    OpenAlex serves the same author both as "Alexander A. Shtil" and with a
    Cyrillic А in place of the Latin one; casefold() treats these as two
    names, so the pair would never reach a merge rule.
    """
    return _norm(_unmix_alphabets(name or ""))


def _norm_doi(doi: str | None) -> str | None:
    """Bare lowercase DOI, so a resolver prefix never splits one work."""
    return normalize_publication_doi(doi)


def publication_buckets(rows: Iterable, doi_of: Callable, title_of: Callable) -> list[tuple[str, list]]:
    """Records of one work, as (rule, records) buckets to fold together.

    A shared DOI is one work. A shared title is one only where it cannot
    join two DOIs: two records with different DOIs and one title are a
    preprint and its article, an original and its translation, two talks.
    Those stay apart, and `pauk versions link` relates them. A record with
    no DOI still folds into the one DOI its title carries; where the title
    carries several, it folds only with the other records that have none,
    since nothing says which of the DOIs it belongs to.

    Grouping these buckets transitively can never put two DOIs together:
    a record has one DOI and one title, and no title bucket holds two DOIs.

    Args:
        doi_of, title_of: The normalized key of a record, or None.
    """
    by_doi: dict[str, list] = defaultdict(list)
    by_title: dict[str, list] = defaultdict(list)
    for row in rows:
        if doi := doi_of(row):
            by_doi[doi].append(row)
        if title := title_of(row):
            by_title[title].append(row)
    buckets = [("doi", bucket) for bucket in by_doi.values()]
    for bucket in by_title.values():
        if len({doi_of(row) for row in bucket} - {None}) > 1:
            bucket = [row for row in bucket if not doi_of(row)]
        buckets.append(("title", bucket))
    return buckets


def publication_merge_plan(
    ids: Iterable[str],
    pairs: Iterable[tuple[str, str]],
    historical: list[tuple[str, str]],
    rank: Callable,
    answers: dict[frozenset[str], str] | None = None,
    *,
    doi_of: Callable[[str], str | None],
    in_scope: set[str] | None = None,
) -> list[tuple[str, str]]:
    """Plan identity folds without reversing durable aliases or a human refusal.

    Historical components are validated before considering saved confirmations
    and new evidence. Refusals and distinct DOIs constrain whole components, so
    neither a manual confirmation nor a third record can bypass a conflict.
    """
    aliases = dict(flatten_merges(historical, label="Publication"))
    known = set(ids)
    edges = [(alias, owner) for alias, owner in aliases.items() if alias in known and owner in known]
    components = {identifier: {identifier} for identifier in known}

    def join(first: str, second: str, *, durable: bool = False) -> None:
        combined = components[first] | components[second]
        canonical_members = frozenset(aliases.get(member, member) for member in combined)
        if not durable:
            if len({doi_of(member) for member in combined} - {None}) > 1:
                return
            if any(
                verdict == DIFFERENT and members <= canonical_members for members, verdict in (answers or {}).items()
            ):
                return
        for member in combined:
            components[member] = combined

    for first, second in edges:
        join(first, second, durable=True)
    confirmations = sorted(
        tuple(sorted(members))
        for members, verdict in (answers or {}).items()
        if verdict == SAME and len(members) == 2 and members <= known and (in_scope is None or members & in_scope)
    )
    for first, second in confirmations:
        join(first, second)
    for first, second in sorted(set(tuple(sorted(pair)) for pair in pairs)):
        join(first, second)
    merges = []
    seen: set[str] = set()
    for identifier in sorted(known):
        members = components[identifier]
        if identifier in seen or len(members) < 2:
            continue
        seen.update(members)
        eligible = members - aliases.keys()
        if not eligible:
            raise ValueError("durable publication owner is outside the merge plan")
        owner = min(eligible, key=lambda member: (member not in aliases.values(), rank(member)))
        merges.extend((member, owner) for member in sorted(members - {owner}))
    flatten_merges([*historical, *merges], label="Publication")
    return merges


def _variant_set(person: Person) -> set[str]:
    return {_norm_name(variant) for variant in person.name_variants if _norm_name(variant)}


# Conflicting contact addresses alone do not establish distinct identities.
PROFILE_FIELDS = ("github", "google_scholar")


def _profiles_conflict(first: Person, second: Person) -> bool:
    return any(
        getattr(first, field) and getattr(second, field)
        and getattr(first, field) != getattr(second, field)
        for field in PROFILE_FIELDS
    )


def _disjoint_contact_emails(first: Person, second: Person) -> bool:
    def addresses(person: Person) -> set[str]:
        return {
            address.strip().casefold()
            for address in (person.email, *person.emails)
            if isinstance(address, str) and "@" in address
        }

    first_addresses, second_addresses = addresses(first), addresses(second)
    return bool(
        first_addresses
        and second_addresses
        and first_addresses.isdisjoint(second_addresses)
    )


def _initials_conflict(first: Person, second: Person) -> bool:
    """Whether an initial in one display name rules out the other name.

    An OpenAlex record is not always one person: the one displayed as
    "А. В. Иванов" also lists "A S Ivanov" among its variants, which alone
    would pair it with a real A. S. Ivanov. The display names settle it: an
    initial V where the other name says S is two people, whatever a variant
    claims.

    Only initials are judged; two spelled-out names ("Ivan Petrov", "Igor
    Petrov") may still be one person under a rule with better evidence.
    Comparison runs in the folded space (Cyrillic "В" meets Latin "V"), and an
    initial never contradicts the name it abbreviates.
    """
    from pauk.pipeline.person_name_blocking import conflicting_initials

    return conflicting_initials(first, second)


# An author record listing far more institutions than works is not a person:
# OpenAlex pools authors it cannot tell apart under one common name. It can be
# merged with nothing, since it already stands for a crowd.
JUNK_AFFILIATION_RATIO = 30


def _is_pooled_record(person: Person) -> bool:
    institutions = {affiliation.name for affiliation in person.affiliations}
    return len(institutions) > JUNK_AFFILIATION_RATIO * max(len(person.authored), 1)


def _paired_persons(people: list[Person], in_scope: set[str] | None,
                    staff_ids: dict[str, str] | None = None, trusted_orcids: dict[str, str | None] | None = None):
    """Shared candidate generation for the legacy and confidence resolvers."""
    from pauk.pipeline.person_name_blocking import candidate_person_pairs

    yield from candidate_person_pairs(people, in_scope, staff_ids, trusted_orcids)


# Names given as initials ("I. V. Smirnov") stand for a whole range of first
# names, so an identical one says far less than an identical full name.
INITIALS_NAME = re.compile(r"^(?:\w\.\s*){1,3}\S")


def _is_initials_name(name: str) -> bool:
    return bool(INITIALS_NAME.match(name.strip()))


def merge_rank(authored: int, orcid: str | None, node_id: str) -> tuple:
    """Sort key deciding which record for one person survives a fold.

    The one that carries the most work, then the one with an ORCID, then
    the lower id so runs agree. Shared with the panel so both fold a pair
    the same way round.
    """
    return (-authored, orcid is None, node_id)


def plan_person_merges(
    people: list[Person],
    trusted_orcid: dict[str, str | None],
    in_scope: set[str] | None = None,
    fields_of: dict[str, set[str]] | None = None,
    staff_ids: dict[str, str] | None = None,
    decisions: dict[frozenset[str], str] | None = None,
    publication_details: Mapping[str, Mapping[str, Any]] | None = None,
    confirmed_versions: Iterable[Iterable[str]] = (),
    unchecked_ids: set[str] | None = None,
) -> tuple[list[tuple[Person, list[Person]]], list[dict]]:
    """Decide which persons are one author and which pairs need human eyes.

    Shared by the per-group dedup stage and the graph-wide pass; only the
    storage they apply the result to differs.

    Args:
        staff_ids: Staff-record identity per person id, for the people the
            official catalog resolves unambiguously (see staff_identities).
            Absent entries simply leave rule 4 out of that person's pairs.
        decisions: Answers people gave about pairs the rules could not
            settle (see pauk.storage.review). An answer outranks the rules:
            "different" keeps a pair apart and out of the report, "same"
            merges it. It does not outrank a self-contradicting group (see
            _group_conflict).

    Returns:
        (groups, report): groups as (canonical, duplicates) tuples, where the
        canonical person has the most authored works (ties: having an ORCID,
        then the smallest id), and review-journal rows. Applied merges carry
        status "merged" plus their rule(s); held-back pairs and groups carry
        status "held" plus the reasons.
    """
    from pauk.graph.person_resolution import _normalize_orcid, _orcid_relation

    trusted_orcid = {identifier: _normalize_orcid(value) or None for identifier, value in trusted_orcid.items()}
    by_id = {person.id: person for person in people}
    fields_of = fields_of or {}
    staff_ids = staff_ids or {}
    decisions = decisions or {}

    work_identity = publication_identity_map(
        (entry.publication_id for person in people for entry in person.authored), publication_details,
        confirmed_versions=confirmed_versions,
    )
    authorships = WorkAuthorships(people, work_identity, publication_details)

    def corroborating_coauthors(first: Person, second: Person) -> set[str]:
        """Coauthors the two share outside the works they wrote together.

        A pair listed on one work shares that work's whole author list by
        construction (the two "Yong Li" of W7166343300 share four coauthors
        with no evidence between them). Only coauthors each met elsewhere
        say anything about identity.
        """
        together = frozenset(
            authorships.families[first.id] & authorships.families[second.id]
        )
        shared = (authorships.coauthors(first.id, together)
                  & authorships.coauthors(second.id, together))
        return shared - {first.id, second.id}

    def research_fields(person: Person) -> set[str]:
        return {
            field for authorship in person.authored
            for field in fields_of.get(authorship.publication_id, ())
        }

    merge_pairs: list[tuple[str, str]] = []
    pair_rules: dict[frozenset, str] = {}
    report: list[dict] = []

    def plan_pair(first: Person, second: Person, rule: str) -> None:
        """Put a pair up for merging, unless somebody said they are two people.

        A refusal is not final: the pair may have gained a shared coauthor
        since. That is shown for review rather than acted on, because the
        person who answered knew something the rules do not.
        """
        if decisions.get(frozenset((first.id, second.id))) == DIFFERENT:
            report.append({
                "status": "disputed",
                "person_a": first.id, "name_a": first.name_raw,
                "person_b": second.id, "name_b": second.name_raw,
                "rule": rule,
            })
            return
        merge_pairs.append((first.id, second.id))
        pair_rules[frozenset((first.id, second.id))] = rule

    malformed_pairs: set[frozenset[str]] = set()

    def hold_multi_person(first: Person, second: Person) -> bool:
        from pauk.graph.person_resolution import _normalize_orcid, is_multi_person_name

        if not (is_multi_person_name(first.name_raw or "") or is_multi_person_name(second.name_raw or "")):
            return False
        first_identity = _normalize_orcid(trusted_orcid.get(first.id, first.orcid))
        second_identity = _normalize_orcid(trusted_orcid.get(second.id, second.orcid))
        if _orcid_relation(first_identity, second_identity) == "conflict":
            return True
        if staff_ids.get(first.id) and staff_ids.get(second.id) and staff_ids[first.id] != staff_ids[second.id]:
            return True
        members = frozenset((first.id, second.id))
        if members not in malformed_pairs:
            malformed_pairs.add(members)
            row = {
                "status": "held", "person_a": first.id, "name_a": first.name_raw,
                "person_b": second.id, "name_b": second.name_raw,
                "route": "multiple_people_record", "reason": "record contains multiple people",
                "held_because": ["record contains multiple people"],
            }
            if decisions.get(members) == SAME:
                row.update(status="disputed", rule="multiple_people_record")
            report.append(row)
        return True

    for first, second in _paired_persons(people, in_scope, staff_ids, trusted_orcid):
        if hold_multi_person(first, second):
            continue
        # A pooled record stands for everyone OpenAlex could not tell apart,
        # so it is nobody in particular and merges with nothing. Ahead of the
        # answers below: such a pair never reaches the queue to be asked about.
        if _is_pooled_record(first) or _is_pooled_record(second):
            continue
        # A confirmed merge skips the rules; a refusal does not, because the
        # evidence may have moved since. See plan_pair.
        if decisions.get(frozenset((first.id, second.id))) == SAME:
            plan_pair(first, second, "manual")
            continue
        # Two names that disagree on a part both spell out are two people,
        # however well a name variant of one fits the other.
        if _initials_conflict(first, second):
            continue
        first_orcid = trusted_orcid.get(first.id)
        second_orcid = trusted_orcid.get(second.id)
        relation = _orcid_relation(trusted_orcid.get(first.id, first.orcid), trusted_orcid.get(second.id, second.orcid))
        first_staff, second_staff = staff_ids.get(first.id), staff_ids.get(second.id)
        if first_staff and second_staff and first_staff != second_staff:
            continue
        if relation == "unverified":
            report.append({
                "status": "held", "person_a": first.id, "name_a": first.name_raw,
                "person_b": second.id, "name_b": second.name_raw,
                "route": "invalid_orcid_reference",
                "reason": "unverified ORCID reference cannot establish identity or conflict",
            })
            continue
        if first_orcid and second_orcid and first_orcid == second_orcid:
            plan_pair(first, second, "orcid")
            continue
        # A fetched source can explicitly clear a stale backfilled ORCID.
        if relation == "conflict":
            # Different ORCIDs are explicit evidence of two distinct people:
            # never merge and not worth reporting.
            continue
        if _profiles_conflict(first, second):
            continue

        same_staff = bool(first_staff and first_staff == second_staff)
        first_name, second_name = _norm_name(first.name_raw), _norm_name(second.name_raw)
        if not first_name or not second_name:
            continue
        variant_evidence = (
            first_name != second_name
            and (first_name in _variant_set(second) or second_name in _variant_set(first))
        )
        same_name = first_name == second_name
        if not variant_evidence and not same_name and not same_staff:
            continue
        both_itmo = first.is_itmo and second.is_itmo
        multi_token = len(first_name.split()) > 1
        shared = corroborating_coauthors(first, second)
        shared_departments = set(first.department_ids) & set(second.department_ids)
        shared_fields = research_fields(first) & research_fields(second)
        weak_email_disagreement = not shared and _disjoint_contact_emails(first, second)
        # A name on its own is never enough; see the merge policy above.
        corroboration = bool(shared or shared_departments or shared_fields)
        initials_only = _is_initials_name(first.name_raw or "")

        if same_staff and both_itmo:
            plan_pair(first, second, "staff_catalog")
        elif variant_evidence and both_itmo and shared:
            plan_pair(first, second, "name_variant")
        elif (
            same_name
            and both_itmo
            and multi_token
            and not initials_only
            and corroboration
            and not weak_email_disagreement
        ):
            plan_pair(first, second, "same_name")
        elif (first.is_itmo or second.is_itmo) and frozenset(
                (first.id, second.id)) not in decisions:
            # Already asked and answered; re-asking every run would flood the queue.
            reasons = []
            if not both_itmo:
                reasons.append("only one person is ITMO-affiliated")
            if same_name and both_itmo and not multi_token:
                reasons.append("single-token display name")
            if same_name and both_itmo and multi_token and initials_only:
                reasons.append("name is given as initials")
            if same_name and both_itmo and multi_token and not initials_only and not corroboration:
                reasons.append("identical name with nothing corroborating it")
            if variant_evidence and both_itmo and not shared:
                reasons.append("no shared coauthors")
            if same_name and corroboration and weak_email_disagreement:
                reasons.append("distinct contact emails with only department or field corroboration")
            reason = "; ".join(reasons)
            report.append({
                "status": "held",
                "person_a": first.id, "name_a": first.name_raw,
                "person_b": second.id, "name_b": second.name_raw,
                "shared_coauthors": len(shared),
                "shared_departments": len(shared_departments),
                "shared_fields": sorted(shared_fields),
                "route": "heuristic_review",
                "reason": reason,
                "held_because": reasons,
            })

    # A merge somebody asked for, on a pair the blocking never offered.
    # _paired_persons only yields people with matching surname blocks, ORCID
    # or staff records; a person who renamed, or whose namesake left the
    # selection, would silently lose the answer made about them.
    for members, verdict in decisions.items():
        if verdict != SAME or len(members) != 2:
            continue
        first_id, second_id = sorted(members)
        if first_id not in by_id or second_id not in by_id:
            continue
        if frozenset((first_id, second_id)) in pair_rules:
            continue
        if in_scope is not None and first_id not in in_scope and second_id not in in_scope:
            continue
        if hold_multi_person(by_id[first_id], by_id[second_id]):
            continue
        plan_pair(by_id[first_id], by_id[second_id], "manual")

    groups, group_report = _finalize_person_merge_groups(
        merge_pairs,
        pair_rules,
        by_id,
        trusted_orcid,
        staff_ids,
        decisions,
        unchecked_ids,
    )
    report.extend(group_report)
    return groups, report


def _finalize_person_merge_groups(
    merge_pairs: list[tuple[str, str]],
    pair_rules: dict[frozenset[str], str],
    by_id: dict[str, Person],
    trusted_orcid: dict[str, str | None],
    staff_ids: dict[str, str] | None = None,
    decisions: dict[frozenset[str], str] | None = None,
    unchecked_ids: set[str] | None = None,
) -> tuple[list[tuple[Person, list[Person]]], list[dict]]:
    """Split a conflicted component instead of discarding every valid fold.

    Pair decisions form transitive components. A single inferred bridge can
    therefore connect two real people and make the old all-or-nothing safety
    check discard every valid fold elsewhere in the component. Distinct
    identity values act as fixed roots. Records without that identity are
    attached to the uniquely nearest root; an equal-distance boundary stays
    unresolved. The process repeats for every remaining identity conflict,
    so every emitted group is internally consistent.

    Contradictory manual answers remain all-or-nothing. Choosing an arbitrary
    half of A=B, B=C, A!=C would silently reinterpret a human decision.
    """
    staff_ids = staff_ids or {}
    decisions = decisions or {}
    effective_rules = dict(pair_rules)
    accepted: list[list[str]] = []
    conflicts: list[tuple[list[str], str, set[str], list[tuple[str, str]]]] = []

    def contact_ambiguity(
        members: list[str], strong_component: dict[str, int]
    ) -> tuple[str, str] | None:
        contact_members = [member for member in members if by_id[member].email or by_id[member].emails]
        if len(contact_members) < 2:
            return None
        return next(
            (
                (first, second)
                for first, second in combinations(contact_members, 2)
                if _disjoint_contact_emails(by_id[first], by_id[second])
                and frozenset((first, second)) not in direct_pairs
                and not (first in strong_component and strong_component[first] == strong_component.get(second))
            ),
            None,
        )

    report: list[dict] = []
    if unchecked_ids:
        verified = []
        for first, second in merge_pairs:
            pair = frozenset((first, second))
            if unchecked_ids.isdisjoint(pair) or decisions.get(pair) == SAME:
                verified.append((first, second))
                continue
            report.append({
                "status": "held", "route": "missing_openalex_profile",
                "person_a": first, "name_a": by_id[first].name_raw,
                "person_b": second, "name_b": by_id[second].name_raw,
                "held_because": ["external author identity not checked against OpenAlex"],
            })
        merge_pairs = verified
    direct_pairs = {frozenset(pair) for pair in merge_pairs}
    for members in _grouped(merge_pairs):
        manual_conflicts = [
            tuple(sorted(pair))
            for pair in combinations(members, 2)
            if decisions.get(frozenset(pair)) == DIFFERENT
        ]
        if manual_conflicts:
            conflicts.append((members, "manual decision", set(), manual_conflicts))
            continue

        conflict = _group_conflict(members, by_id, trusted_orcid, staff_ids)
        if conflict is None:
            subgroups = [members]
        else:
            field, values = conflict
            member_set = set(members)
            component_pairs = [
                pair for pair in merge_pairs if pair[0] in member_set and pair[1] in member_set
            ]
            subgroups = _partition_conflicted_component(
                members, component_pairs, by_id, trusted_orcid, staff_ids,
            )
            conflicts.append((members, field, values, []))

        for subgroup in subgroups:
            if len(subgroup) < 2:
                continue
            subgroup_members = set(subgroup)
            verified_pairs = [
                pair for pair in merge_pairs
                if pair[0] in subgroup_members and pair[1] in subgroup_members
                and (
                    decisions.get(frozenset(pair)) == SAME
                    or (trusted_orcid.get(pair[0]) and trusted_orcid[pair[0]] == trusted_orcid.get(pair[1]))
                    or (staff_ids.get(pair[0]) and staff_ids[pair[0]] == staff_ids.get(pair[1]))
                )
            ]
            verified_groups = list(_grouped(verified_pairs))
            strong_component = {
                member: index
                for index, group in enumerate(verified_groups)
                for member in group
            }
            ambiguous_pair = contact_ambiguity(subgroup, strong_component)
            if ambiguous_pair is None:
                accepted.append(subgroup)
                continue
            accepted.extend(verified_groups)
            conflicts.append((subgroup, "contact email ambiguity", set(ambiguous_pair), []))

    groups: list[tuple[Person, list[Person]]] = []
    representative: dict[str, str] = {}
    for members in accepted:
        member_set = set(members)
        ranked = sorted(
            (by_id[member] for member in members),
            key=lambda person: merge_rank(
                len(person.authored), person.orcid, person.id
            ),
        )
        canonical, duplicates = ranked[0], ranked[1:]
        groups.append((canonical, duplicates))
        for member in members:
            representative[member] = canonical.id
        for duplicate in duplicates:
            rule_set = {
                rule
                for pair, rule in effective_rules.items()
                if duplicate.id in pair and pair <= member_set
            }
            if (
                trusted_orcid.get(duplicate.id)
                and trusted_orcid.get(duplicate.id) == trusted_orcid.get(canonical.id)
                and not rule_set.intersection({"orcid", "same_orcid"})
            ):
                rule_set.add("same_orcid")
            if (
                staff_ids.get(duplicate.id)
                and staff_ids.get(duplicate.id) == staff_ids.get(canonical.id)
                and not rule_set.intersection({"staff_catalog", "same_staff"})
            ):
                rule_set.add("same_staff")
            rules = sorted(rule_set)
            if "same_orcid" in rule_set:
                route = "same_orcid"
            elif "same_staff" in rule_set:
                route = "same_staff"
            else:
                route = rules[0] if len(rules) == 1 else "transitive_merge"
            report.append(
                {
                    "status": "merged",
                    "person_a": duplicate.id,
                    "name_a": duplicate.name_raw,
                    "person_b": canonical.id,
                    "name_b": canonical.name_raw,
                    "merged_into": canonical.id,
                    "route": route,
                    "rules": rules,
                }
            )

    for members, field, values, manual_conflicts in conflicts:
        collapsed = sorted({representative.get(member, member) for member in members})
        if len(collapsed) < 2:
            continue
        row = {
            "status": "held",
            "persons": collapsed,
            "names": [by_id[member].name_raw for member in collapsed],
        }
        if manual_conflicts:
            reason = "component contradicts a manual different-people decision"
            row.update(
                {
                    "held_because": [reason],
                    "reason": reason,
                    "manual_conflicts": [
                        list(pair) for pair in sorted(manual_conflicts)
                    ],
                    "route": "manual_conflict",
                }
            )
        else:
            if field == "contact email ambiguity":
                reason = "component has disjoint contact emails without a corroborated direct pair"
            else:
                reason = f"group spans {len(values)} distinct {field} values"
            logger.warning("dedup: keeping the conflicted remainder of group %s for review: %s",
                           sorted(members), reason)
            row.update(
                {
                    "held_because": [reason],
                    "reason": reason,
                    "route": "component_conflict",
                }
            )
        report.append(row)

    return groups, report


def _partition_conflicted_component(
    members: list[str],
    pairs: list[tuple[str, str]],
    by_id: dict[str, Person],
    trusted_orcid: dict[str, str | None],
    staff_ids: dict[str, str],
) -> list[list[str]]:
    """Return deterministic, conflict-free pieces of one connected component.

    For the first conflicting identity field, every distinct non-empty value
    is a fixed root. Identity-less records are assigned by shortest-path
    distance over positive merge edges. A strict winner is safe to attach;
    ties form their own unresolved boundary. Resulting induced components are
    partitioned recursively when another identity field still conflicts.

    The function deliberately does not choose between equally close roots.
    Such a choice would make an arbitrary edge decide an identity and recreate
    the false-merge risk this safety check exists to prevent.
    """
    from pauk.graph.person_resolution import _normalize_orcid, _unverified_orcid_reference

    member_set = set(members)
    adjacency: dict[str, set[str]] = {member: set() for member in members}
    for first, second in pairs:
        if first in member_set and second in member_set:
            adjacency[first].add(second)
            adjacency[second].add(first)

    def connected_parts(nodes: set[str]) -> list[list[str]]:
        remaining = set(nodes)
        parts: list[list[str]] = []
        while remaining:
            start = min(remaining)
            queue = [start]
            remaining.remove(start)
            part: list[str] = []
            while queue:
                current = queue.pop()
                part.append(current)
                for neighbor in sorted(adjacency[current] & remaining, reverse=True):
                    remaining.remove(neighbor)
                    queue.append(neighbor)
            parts.append(sorted(part))
        return parts

    def value_for(member: str, field: str) -> str | None:
        if field == "ORCID":
            value = _normalize_orcid(trusted_orcid.get(member))
            return value if value and not _unverified_orcid_reference(value) else None
        if field == "staff record":
            return staff_ids.get(member) or None
        value = getattr(by_id[member], field)
        return value if isinstance(value, str) and value else None

    def split(part: list[str]) -> list[list[str]]:
        conflict = _group_conflict(part, by_id, trusted_orcid, staff_ids)
        if conflict is None:
            return [sorted(part)]

        field, values = conflict
        part_set = set(part)
        explicit = {member: value_for(member, field) for member in part}
        distances: dict[str, dict[str, int]] = {}
        for value in sorted(values):
            distance = {
                member: 0 for member in part if explicit[member] == value
            }
            queue = deque(sorted(distance))
            while queue:
                current = queue.popleft()
                for neighbor in sorted(adjacency[current] & part_set):
                    # A different explicit identity is a boundary, not a path
                    # through which this root may claim records on the far side.
                    if explicit[neighbor] not in (None, value):
                        continue
                    if neighbor not in distance:
                        distance[neighbor] = distance[current] + 1
                        queue.append(neighbor)
            distances[value] = distance

        buckets: dict[str | None, set[str]] = defaultdict(set)
        for member in part:
            if explicit[member] is not None:
                buckets[explicit[member]].add(member)
                continue
            candidates = [
                (distance[member], value)
                for value, distance in distances.items()
                if member in distance
            ]
            if not candidates:
                buckets[None].add(member)
                continue
            nearest = min(distance for distance, _value in candidates)
            winners = [
                value for distance, value in candidates if distance == nearest
            ]
            buckets[winners[0] if len(winners) == 1 else None].add(member)

        if any(bucket == part_set for bucket in buckets.values()):
            # Nothing was separated, so recursing would repeat this step for
            # ever. Every record goes back alone: the component keeps its
            # conflict and a human decides, which is what the old refusal did.
            return [[member] for member in sorted(part)]

        result: list[list[str]] = []
        for value, bucket in buckets.items():
            if value is None:
                # An edge between two ambiguous records does not identify
                # which conflicting root either one belongs to.
                result.extend([member] for member in sorted(bucket))
                continue
            for connected in connected_parts(bucket):
                result.extend(split(connected))
        return result

    return split(sorted(members))


def _group_conflict(
    members: list[str], by_id: dict[str, Person],
    trusted_orcid: dict[str, str | None],
    staff_ids: dict[str, str] | None = None,
) -> tuple[str, set[str]] | None:
    """The first identity field whose values split the group, if any."""
    from pauk.graph.person_resolution import _normalize_orcid, _unverified_orcid_reference

    # An empty string is an absent identity, not a second one: counting it
    # as a value splits a group on nothing, and the partitioner reads the
    # same field back as absent, so the two disagree about the same record.
    orcids = {
        orcid for member in members
        if (orcid := _normalize_orcid(trusted_orcid.get(member))) and not _unverified_orcid_reference(orcid)
    }
    if len(orcids) > 1:
        return "ORCID", orcids
    staff = {(staff_ids or {}).get(member) for member in members} - {None, ""}
    if len(staff) > 1:
        return "staff record", staff
    for field in PROFILE_FIELDS:
        values = {getattr(by_id[member], field) for member in members} - {None, ""}
        if len(values) > 1:
            return field, values
    return None


def _grouped(pairs: Iterable[tuple[str, str]]) -> Iterator[list[str]]:
    """Union-find over merge pairs, yielding each group of 2+ members.

    Merging is transitive: A folds into B and B into C means all three are
    one entity even though A and C were never compared directly.
    """
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b in pairs:
        parent[find(a)] = find(b)

    groups: dict[str, list[str]] = {}
    for member in parent:
        groups.setdefault(find(member), []).append(member)
    for members in groups.values():
        if len(members) > 1:
            yield members


def folded_ids(people: Iterable[Person]) -> dict[str, str]:
    """Ids folded away, pointing at the person who survived.

    An answer given about somebody who has since been merged is stored under
    an id nothing carries any more. Every reader of those answers needs this,
    which is why it lives here rather than on one stage.
    """
    return dict(flatten_merges([(folded, person.id) for person in people for folded in person.merged_ids], label="Person"))


def staff_identities(catalog: RussianNamesCatalog | None,
                     people: Iterable[Person],
                     chosen: dict[str, str] | None = None) -> dict[str, str]:
    """Staff-record identity per person id, for the ones the catalog knows.

    An empty mapping (no catalog, or nobody matched) leaves rule 4 out.

    Args:
        chosen: Records people picked for the names the catalog cannot tell
            apart (see `RussianNamesCatalog.namesakes`).
    """
    if catalog is None:
        return {}
    chosen = chosen or {}
    found = {}
    for person in people:
        staff_id = catalog.staff_id(person) or chosen.get(person.id)
        if staff_id:
            found[person.id] = staff_id
    return found


def staff_questions(catalog: RussianNamesCatalog | None, people: Iterable[Person],
                    chosen: dict[str, str] | None = None) -> list[dict]:
    """People whose name the catalog holds twice, for somebody to sort out.

    Only asked where it would change something: a person the catalog
    already places needs no question, and neither does one already answered.
    """
    if catalog is None:
        return []
    chosen = chosen or {}
    questions = []
    for person in people:
        if catalog.staff_id(person) or person.id in chosen:
            continue
        rows = catalog.namesakes(person)
        if not rows:
            continue
        questions.append({
            "status": "held",
            "person": person.id,
            "name_raw": person.name_raw,
            "records": [_record_id(row) for row in rows],
            "record_names": [row.get("name_ru") or _record_id(row) for row in rows],
            "record_degrees": [row.get("degree") for row in rows],
            "held_because": ["the catalog holds several people under this name"],
        })
    return questions


def _union(*lists: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(value for values in lists for value in values))


def _stored_code_urls(value: str | None) -> list[str]:
    if not value:
        return []
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return [value]
    if isinstance(parsed, str):
        return [parsed]
    if isinstance(parsed, list):
        return [url for url in parsed if isinstance(url, str)]
    return []


def _occurrence_key(occurrence: LinkOccurrence) -> tuple:
    return (
        occurrence.context,
        occurrence.page_number,
        occurrence.pdf_id,
        occurrence.source,
        occurrence.reference_label,
        occurrence.text_start,
        occurrence.text_end,
        occurrence.raw_url,
        tuple(occurrence.raw_fragments),
        tuple(occurrence.candidate_urls),
        occurrence.continuous,
    )


def _merge_code_link(base: CodeLink, extra: CodeLink) -> None:
    """Keep every occurrence and reconcile judgments made before the merge."""
    if base.repository_github_id is not None and extra.repository_github_id not in (None, base.repository_github_id):
        raise ValueError(f"Cannot merge different GitHub identities for {base.url}")
    base_keys = {_occurrence_key(occurrence) for occurrence in base.occurrences}
    extra_keys = {_occurrence_key(occurrence) for occurrence in extra.occurrences}
    seen = set(base_keys)
    for occurrence in extra.occurrences:
        if (key := _occurrence_key(occurrence)) not in seen:
            seen.add(key)
            base.occurrences.append(occurrence)
    base.host = base.host or extra.host
    if base.repository_github_id is None and extra.repository_github_id is not None:
        base.bind_repository(extra.repository_github_id)
    elif base.repository_github_id is None and (base.needs_repository_history or extra.needs_repository_history):
        base.repository_history_pending = True
        candidate = extra.repository_candidate_github_id
        if candidate is not None:
            base.repository_candidate_github_id = (
                candidate if base.repository_candidate_github_id in (None, candidate) else None
            )

    base_classified = base.classification_status == ClassificationStatus.CLASSIFIED
    extra_classified = extra.classification_status == ClassificationStatus.CLASSIFIED
    base_covers_merge = base_classified and extra_keys <= base_keys
    extra_covers_merge = extra_classified and base_keys <= extra_keys
    if extra.llm_reason == ARCHIVED_DEPOSIT_REASON:
        base.copy_verdict_from(extra)
    elif base.llm_reason == ARCHIVED_DEPOSIT_REASON:
        pass
    elif base_classified and extra_classified and base.is_relevant != extra.is_relevant:
        base.set_verdict(ClassificationStatus.PENDING)
    elif extra_covers_merge and (not base_covers_merge or (extra.llm_confidence or 0.0) > (base.llm_confidence or 0.0)):
        base.copy_verdict_from(extra)
    elif (base_classified or extra_classified) and not base_covers_merge:
        base.set_verdict(ClassificationStatus.PENDING)
    elif (
        base.classification_status == ClassificationStatus.FAILED
        or extra.classification_status == ClassificationStatus.FAILED
    ):
        base.classification_status = ClassificationStatus.FAILED

    availability_rank = {"unchecked": 0, "failed": 1, "not_found": 2, "available": 3}
    if availability_rank[extra.availability] > availability_rank[base.availability]:
        base.availability = extra.availability
        base.availability_error = extra.availability_error


def _version_of(publication: Publication,
                authors: Iterable[VersionAuthor] = ()) -> PublicationVersion:
    return PublicationVersion(
        openalex_id=publication.id,
        title=publication.title,
        doi=publication.doi,
        journal=publication.journal,
        publication_date=publication.publication_date,
        year=publication.year,
        openalex_url=publication.openalex_url,
        pdf_urls=publication.pdf_urls,
        abstract=publication.abstract,
        abstract_provenance=publication.abstract_provenance,
        authors=list(authors),
    )


def _merge_versions(*sources: Iterable[PublicationVersion]) -> list[PublicationVersion]:
    """One entry per record: the first source naming it wins, later ones fill empty fields."""
    merged: dict[str, PublicationVersion] = {}
    for versions in sources:
        for version in versions:
            existing = merged.setdefault(version.openalex_id, version)
            if existing is version:
                continue
            for field in ("title", "doi", "journal", "publication_date", "year", "openalex_url"):
                if getattr(existing, field) is None:
                    setattr(existing, field, getattr(version, field))
            if existing.abstract is None:
                existing.abstract = version.abstract
                existing.abstract_provenance = version.abstract_provenance
            if not existing.authors:
                existing.authors = version.authors
            existing.pdf_urls = _union(existing.pdf_urls, version.pdf_urls)
    return list(merged.values())


def _merge_publication_sources(base: Publication, extra: Publication) -> None:
    """Keep identity keys and each source's freshness watermark through a fold."""
    records: dict[str, PublicationSourceRecord] = {}
    for record in [*base.source_records, *extra.source_records]:
        record = deepcopy(record)
        previous = records.get(record.key)
        if previous is None:
            records[record.key] = record
            continue
        before = source_observed_at(previous.metadata.get("observed_at"))
        after = source_observed_at(record.metadata.get("observed_at"))
        newer, older = (
            (record, previous) if after is not None and (before is None or after > before) else (previous, record)
        )
        records[record.key] = PublicationSourceRecord.model_validate(
            {
                **older.model_dump(mode="python"),
                **newer.model_dump(mode="python"),
                "metadata": {**older.metadata, **newer.metadata},
            }
        )
    base.source_records = list(records.values())
    identifiers = {}
    for identifier in [*base.identifiers, *extra.identifiers]:
        identifiers.setdefault(identifier.normalized_key, deepcopy(identifier))
    base.identifiers = list(identifiers.values())
    base.sources = _union(base.sources, extra.sources)
    base.source_keys = _union(base.source_keys, extra.source_keys)
    base.schema_version = max(base.schema_version, extra.schema_version)


_ARXIV_SOURCE_STATUS_RANK = {
    ProcessingStatus.NOT_STARTED: 0,
    ProcessingStatus.FAILED: 1,
    ProcessingStatus.COMPLETED_EMPTY: 2,
    ProcessingStatus.COMPLETED: 3,
}


def _arxiv_source_rank(source: ArxivSource) -> tuple[int, int, float]:
    """Order arXiv source states so failed/completed attempts are never overwritten by unstarted ones."""
    state = source.state
    finished = state.finished_at
    if finished is None:
        timestamp = float("-inf")
    else:
        normalized = finished.replace(tzinfo=UTC) if finished.tzinfo is None else finished.astimezone(UTC)
        timestamp = normalized.timestamp()
    return _ARXIV_SOURCE_STATUS_RANK[state.status], state.attempts, timestamp


def _merge_publication_pdfs(base: Publication, extra: Publication) -> None:
    """Keep PDF approvals for inherited links even when the survivor keeps its own text."""
    if not (base.full_text or base.full_text_ref):
        base.full_text, base.full_text_ref = extra.full_text, extra.full_text_ref
    current = base.processing.get("code_links")
    donor = extra.processing.get("code_links")
    if current is None or donor is None or not donor.request_key:
        return
    merged = merged_pdf_request_key(current.request_key, donor.request_key)
    if merged != current.request_key:
        base.processing["code_links"] = ProcessingState(attempts=current.attempts, request_key=merged)


def _merge_publication(
    base: Publication, extra: Publication, extra_authors: Iterable[VersionAuthor] = ()
) -> Publication:
    """Fold one publication record into the record that survives.

    The surviving row keeps its own identity and bibliographic fields (it
    was chosen as the best-documented record); lists become deduplicated
    unions and scalar gaps are filled from the record being merged away, so
    an abstract or a PDF link present on only one record is never lost.
    """
    _merge_publication_sources(base, extra)
    base.has_code = base.has_code or extra.has_code
    code_urls = deduplicate_repo_urls(
        [
            *_stored_code_urls(base.code_url),
            *_stored_code_urls(extra.code_url),
        ]
    )
    base.code_url = json.dumps(code_urls, ensure_ascii=False) if code_urls else None
    base.pdf_urls = _union(base.pdf_urls, extra.pdf_urls)
    arxiv_sources = {source.url: source for source in base.arxiv_sources}
    for source in extra.arxiv_sources:
        current = arxiv_sources.get(source.url)
        if current is None or _arxiv_source_rank(source) > _arxiv_source_rank(current):
            arxiv_sources[source.url] = source
    base.arxiv_sources = list(arxiv_sources.values())
    _merge_publication_pdfs(base, extra)
    base.versions = _merge_versions(base.versions, extra.versions, [_version_of(extra, extra_authors)])
    base.merged_ids = _union(base.merged_ids, extra.merged_ids)
    base.department_ids = _union(base.department_ids, extra.department_ids)
    for link in extra.mentions_links:
        if link not in base.mentions_links:
            base.mentions_links.append(link)
    for grant in extra.funding:
        if grant not in base.funding:
            base.funding.append(grant)
    if base.abstract is None:
        base.abstract = extra.abstract
        base.abstract_provenance = extra.abstract_provenance
    for field in ("type", "doi", "journal", "publication_date", "year", "openalex_url"):
        if getattr(base, field) is None:
            setattr(base, field, getattr(extra, field))
    for stage, state in extra.processing.items():
        base.processing.setdefault(stage, state)
    if base.schema_version >= 2:
        base.versions = Publication.model_validate(base.model_dump(mode="python")).versions
    return base


def _merge_repository(base: Repository, extra: Repository) -> Repository:
    """Fold one repository row into the row that survives.

    Every URL the merged row was cited by (and the URL it was stored under,
    which is the repository's name before a rename) moves to cited_urls, so
    links published against the old name still resolve to this repository.
    """
    base.cited_urls = _union(base.cited_urls, [extra.url], extra.cited_urls)
    base.merged_ids = _union(base.merged_ids, extra.merged_ids)
    base.merge_publication_claims(extra)
    base.department_ids = _union(base.department_ids, extra.department_ids)
    base.contributors = _union(base.contributors, extra.contributors)
    for field in ("github_id", "description", "access_date", "stars_num",
                  "last_updated", "license", "owner_login"):
        if getattr(base, field) is None:
            setattr(base, field, getattr(extra, field))
    base.has_readme = base.has_readme or extra.has_readme
    for stage, state in extra.processing.items():
        base.processing.setdefault(stage, state)
    return base


class DedupStage(EnrichmentStage):
    name = "dedup"
    progress_label = "Deduplication"

    def run(self) -> dict[str, int]:
        with self._progress_scope():
            return self._run()

    def _run(self) -> dict[str, int]:
        steps = (
            ("publications", self._dedup_publications),
            ("repositories", self._dedup_repositories),
            ("authors", self._dedup_persons),
        )
        with self.progress_bar(total=len(steps), unit="step") as progress:
            for done, (entity, step) in enumerate(steps):
                label = f"{self.progress_label}: {entity}"
                progress.set_description_str(label)
                if self.check_cancel is None:
                    self._report_progress(label, done, len(steps), force=True)
                else:
                    self._progress_checkpoint()
                    self._report_progress(label, done, len(steps))
                if entity == "publications":
                    publication_merges = step()
                elif entity == "repositories":
                    repository_merges = step()
                else:
                    report_progress = partial(self._report_progress, done=done, total=len(steps))
                    merged_persons, candidates, component_conflicts = step(report_progress=report_progress)
                progress.update()
            self._finish_saved_progress(partial(self._report_progress, label, len(steps), len(steps), force=True))
        return {
            "dedup_publications_merged": len(publication_merges),
            "dedup_repositories_merged": len(repository_merges),
            "dedup_merged": merged_persons,
            "dedup_candidates": candidates,
            "dedup_component_conflicts": component_conflicts,
        }

    def _refresh_version_ledger(
        self,
        publications: list[Publication],
        version_authors: dict[str, list[VersionAuthor]],
        known_persons: dict[str, Person],
    ) -> int:
        """Rebuild the compatibility ledger from source records or legacy raw.

        V2 source records are authoritative and already contain resolved PAUK
        person ids. Raw OpenAlex payloads remain the fallback for legacy rows
        that do not have that provenance ledger yet.
        """
        if not any(publication.versions for publication in publications):
            return 0

        identities = [
            (f"openalex:{identifier}", person.id)
            for person in {person.id: person for person in known_persons.values()}.values()
            for identifier in person_openalex_ids(person)
        ]
        identities.extend((f"openalex:{identifier}", person.id) for identifier, person in known_persons.items())
        for publication in publications:
            for record in publication.source_records:
                if record.source != "openalex":
                    continue
                for author in record.authors:
                    person = known_persons.get(author.person_id)
                    if person is None:
                        continue
                    if author.source_author_id and not author.source_author_id.startswith("name_"):
                        identities.append((f"openalex:{author.source_author_id}", person.id))
                    identities.extend(
                        (identifier.normalized_key, person.id)
                        for identifier in author.identifiers
                        if identifier.scheme == "openalex" and not identifier.value.startswith("name_")
                    )
        for identity in self.prepared.db.identity_keys.find({"entity_id": {"$in": list(known_persons)}}):
            key = identity.get("_id", "")
            if key.startswith("person:openalex:"):
                identities.append((key.removeprefix("person:"), known_persons[identity["entity_id"]].id))
        source_people = {key: known_persons[owner] for key, owner in flatten_merges(identities, label="Person")}

        raw_works: dict[str, dict] = {}
        for envelope in self.raw.read("openalex_works"):
            payload = envelope.get("payload") or {}
            work_id = _short_id(payload.get("id"))
            if work_id:
                raw_works[work_id] = payload

        refreshed = 0
        for publication in publications:
            source_records = {
                record.source_id: record for record in publication.source_records if record.source == "openalex"
            }
            for version in publication.versions:
                source_record = source_records.get(version.openalex_id)
                if publication.schema_version >= 2 and source_record is not None:
                    authors = [
                        VersionAuthor(
                            person_id=author.person_id,
                            name=author.name,
                            position=author.position,
                        )
                        for author in source_record.authors
                    ]
                    if authors != version.authors:
                        version.authors = authors
                        refreshed += 1
                    if version.abstract is None and source_record.abstract is not None:
                        version.abstract = source_record.abstract
                        version.abstract_provenance = source_record.abstract_provenance
                        refreshed += 1
                    continue
                work = raw_works.get(version.openalex_id)
                if work is None:
                    # No raw payload: keep whatever the entry already carries.
                    if (not version.authors and version.openalex_id == publication.id
                            and not publication.merged_ids):
                        version.authors = list(version_authors.get(publication.id, ()))
                        refreshed += bool(version.authors)
                    continue
                local_authors = {
                    (saved.position, saved.source_author_id): saved.person_id
                    for saved in source_record.authors
                } if source_record is not None else {}
                authors = []
                for position, authorship in enumerate(work.get("authorships") or [], start=1):
                    author = authorship.get("author") or {}
                    if NOT_A_PERSON_NAME.search(author.get("display_name") or ""):
                        continue
                    person_id = _short_id(author.get("id")) or _fallback_person_id(author)
                    if not person_id:
                        continue
                    if person_id.startswith("name_"):
                        saved_id = local_authors.get((position, person_id))
                        person = known_persons.get(saved_id) if saved_id else None
                    else:
                        person = source_people.get(f"openalex:{person_id}")
                    if person is None:
                        continue
                    authors.append(VersionAuthor(person_id=person.id, name=person.name_raw, position=position))
                if version.abstract is None:
                    version.abstract = _abstract(work)
                    version.abstract_provenance = None
                if authors != version.authors:
                    version.authors = authors
                    refreshed += 1
        if refreshed:
            logger.info("dedup: rebuilt %d version-ledger entry(ies) from raw payloads", refreshed)
        return refreshed

    def _dedup_publications(self) -> dict[str, str]:
        """Fold duplicate publication records and repoint every reference.

        Returns a mapping of merged-away publication id to the surviving id.
        """
        publications = list(self.prepared.read_models("publications", Publication))
        if not publications:
            return {}
        by_id = {publication.id: publication for publication in publications}
        in_scope = self._scope("publications", set(by_id))
        historical = [(alias, row["id"])
                      for row in self.prepared.db.publications.find({}, {"id": 1, "merged_ids": 1})
                      for alias in row.get("merged_ids") or []]
        aliases = dict(flatten_merges(historical, label="Publication"))
        owners = {aliases[identifier] for identifier in by_id if identifier in aliases} - by_id.keys()
        for owner in self.prepared.get_models("publications", sorted(owners), Publication):
            publications.append(owner)
            by_id[owner.id] = owner
        answers = review.decisions(self.prepared.db, aliases, kinds=(review.PUBLICATION,))

        # The per-record author lists go into the version ledger before
        # merging repoints them all to the survivor.
        author_counts: Counter[str] = Counter()
        version_authors: dict[str, list[VersionAuthor]] = {}
        known_persons: dict[str, Person] = {}
        for person in self.prepared.read_models("persons", Person):
            known_persons[person.id] = person
            for merged_id in person.merged_ids:
                known_persons.setdefault(merged_id, person)
            for authorship in person.authored:
                author_counts[authorship.publication_id] += 1
                version_authors.setdefault(authorship.publication_id, []).append(
                    VersionAuthor(person_id=person.id, name=person.name_raw,
                                  position=authorship.position))
        for authors in version_authors.values():
            authors.sort(key=lambda author: (author.position is None,
                                             author.position, author.person_id))
        refreshed = self._refresh_version_ledger(publications, version_authors, known_persons)

        buckets = publication_buckets(
            publications,
            lambda publication: _norm_doi(publication.doi),
            lambda publication: (
                title
                if publication.schema_version < 2
                and (title := _norm(publication.title)) not in PLACEHOLDER_TITLES
                else None
            ),
        )
        pairs = self._bucket_pairs([bucket for _, bucket in buckets], in_scope)
        merges = publication_merge_plan(
            by_id,
            pairs,
            historical,
            lambda identifier: _publication_rank_key(
                by_id[identifier].type,
                (by_id[identifier].publication_date or date.min).toordinal(),
                author_counts[identifier],
                identifier,
            ),
            answers,
            doi_of=lambda identifier: _norm_doi(by_id[identifier].doi),
            in_scope=in_scope,
        )
        planned: dict[str, list[str]] = defaultdict(list)
        for duplicate, canonical in merges:
            planned[canonical].append(duplicate)

        id_map: dict[str, str] = {}
        for canonical_id, duplicate_ids in planned.items():
            canonical = by_id[canonical_id]
            duplicates = [by_id[identifier] for identifier in duplicate_ids]
            canonical.versions = _merge_versions(
                canonical.versions,
                [_version_of(canonical, version_authors.get(canonical.id, ()))])
            for duplicate in duplicates:
                logger.debug("dedup: merging publication %s (%s) into %s (%s)",
                            duplicate.id, duplicate.journal, canonical.id, canonical.journal)
                _merge_publication(canonical, duplicate,
                                   version_authors.get(duplicate.id, ()))
                canonical.merged_ids = _union(canonical.merged_ids, [duplicate.id])
                id_map[duplicate.id] = canonical.id
            self._record_state(canonical, len(duplicates))
        logger.info("dedup: merged %d publication(s)", len(id_map))

        if not id_map:
            # Ledger rebuilds still have to reach disk when nothing merged.
            if refreshed:
                self.prepared.write_models("publications", publications)
            return {}
        self.prepared.write_models(
            "publications", [row for row in publications if row.id not in id_map])
        self._repoint_publication_references(id_map)
        for members, verdict in answers.items():
            if verdict == review.SAME and len({id_map.get(member, member) for member in members}) == 1:
                review.mark_applied(self.prepared.db, review.PUBLICATION, sorted(members))
        return id_map

    def _repoint_publication_references(self, id_map: dict[str, str]) -> None:
        """Rewrite every prepared row that referenced a merged publication."""
        for duplicate_id, canonical_id in id_map.items():
            self.prepared.db.identity_keys.update_many(
                {"entity": "publication", "entity_id": duplicate_id},
                {"$set": {"entity_id": canonical_id}},
            )
        people = list(self.prepared.read_models("persons", Person))
        for person in people:
            authored = []
            for authorship in person.authored:
                authorship.publication_id = id_map.get(
                    authorship.publication_id, authorship.publication_id)
                # Exact duplicates only: one author legitimately appears
                # twice on one work (different positions), and both records
                # of a merged work list the same authors in the same order.
                if authorship not in authored:
                    authored.append(authorship)
            person.authored = authored
            for source in person.membership_work_sources:
                source.publication_id = id_map.get(source.publication_id, source.publication_id)
            coalesce_authorships(person)
            apply_membership(person)
        self.prepared.write_models("persons", people)

        repositories = list(self.prepared.read_models("repositories", Repository))
        for repository in repositories:
            repository.repoint_publication_claims(id_map)

        merged_links: dict[str, RepoLink] = {}
        for row in self.prepared.read_models("repo_links", RepoLink):
            row.publication_id = id_map.get(row.publication_id, row.publication_id)
            existing = merged_links.get(row.publication_id)
            if existing is None:
                merged_links[row.publication_id] = row
                continue
            existing.revoked_pdf_ids = _union(existing.revoked_pdf_ids, row.revoked_pdf_ids)
            known = {link.repository_citation: link for link in existing.links}
            for link in row.links:
                key = link.repository_citation
                if key in known:
                    _merge_code_link(known[key], link)
                else:
                    known[key] = link
                    existing.links.append(link)
        affected_publications = set(id_map.values())
        retry_publications = {
            publication_id
            for publication_id, row in merged_links.items()
            if publication_id in affected_publications
            and any(
                link.classification_status != ClassificationStatus.CLASSIFIED
                for link in row.links
            )
        }
        if retry_publications:
            publications = list(self.prepared.read_models("publications", Publication))
            for publication in publications:
                if publication.id in retry_publications:
                    # Keep the last complete publication/repository claims
                    # until the combined evidence has been judged successfully.
                    publication.invalidate_link_relevance()
            self.prepared.write_models("publications", publications)
        self.prepared.write_models("repo_links", merged_links.values())
        self.prepared.write_models("repositories", repositories)

    def _repoint_person_references(self, id_map: dict[str, str]) -> None:
        """Rewrite identity and provenance references to merged people."""
        repoint_person_references(self.prepared.db, id_map)

    def _dedup_repositories(self) -> dict[str, str]:
        """Fold repository rows that GitHub considers one repository."""
        repositories = list(self.prepared.read_models("repositories", Repository))
        if not repositories:
            return {}
        by_id = {repository.id: repository for repository in repositories}
        in_scope = self._scope("repositories", set(by_id))

        pairs = self._pairs_by_key(repositories, in_scope, (
            lambda repository: str(repository.github_id) if repository.github_id else None,
            # Safety net for rows stored before re-keying to the canonical
            # identity: one stored URL, one repository.
            lambda repository: normalize_repo_url(repository.url),
        ))
        # A URL cited on two rows means the repository was renamed between
        # runs: the old row kept the citation, the new row was created from
        # the canonical URL served afterwards.
        by_cited: dict[str, list[Repository]] = defaultdict(list)
        for repository in repositories:
            for cited in repository.cited_urls:
                by_cited[normalize_repo_url(cited)].append(repository)
        pairs.extend(self._bucket_pairs(by_cited.values(), in_scope))

        id_map: dict[str, str] = {}
        for members in repository_merge_groups(_grouped(pairs), {repo.id: repo.github_id for repo in repositories}):
            ranked = sorted(
                (by_id[member] for member in members),
                # An enriched row carries GitHub's current canonical URL; the
                # freshest one of those wins, then the most cited row.
                key=lambda repository: (
                    (repository.processing.get("repositories") or ProcessingState()).status
                    != ProcessingStatus.COMPLETED,
                    -(repository.access_date or date.min).toordinal(),
                    -len(repository.publication_ids),
                    repository.id,
                ),
            )
            canonical, duplicates = ranked[0], ranked[1:]
            for duplicate in duplicates:
                logger.debug("dedup: merging repository %s (%s) into %s (%s)",
                            duplicate.id, duplicate.url, canonical.id, canonical.url)
                _merge_repository(canonical, duplicate)
                canonical.merged_ids = _union(canonical.merged_ids, [duplicate.id])
                id_map[duplicate.id] = canonical.id
            self._record_state(canonical, len(duplicates))
        logger.info("dedup: merged %d repository(ies)", len(id_map))

        if not id_map:
            return {}
        self.prepared.write_models(
            "repositories", [row for row in repositories if row.id not in id_map])
        people = list(self.prepared.read_models("persons", Person))
        for person in people:
            tracked = person.github_match is not None
            # Rebuild provenance after renaming: a match may now overlap an independent contribution.
            matches = retract_matches(person)
            contributions = list(person.contributed_to)
            if person.github_match:
                contributions.extend(person.github_match.cleared_contributions)
            for match in matches:
                contributions.extend(match.contributed_to)
            for contribution in contributions:
                contribution.repository_id = id_map.get(
                    contribution.repository_id, contribution.repository_id)
            if tracked:
                apply_matches(person, matches)
        self.prepared.write_models("persons", people)
        return id_map


    def _dedup_persons(self, *, report_progress: Callable[[str], None] | None = None) -> tuple[int, int, int]:
        if report_progress is not None:
            report_progress(f"{self.progress_label}: authors: loading context")
        people = list(self.prepared.read_models("persons", Person))
        fields_of: dict[str, set[str]] = {}
        publication_details: dict[str, dict[str, Any]] = {}
        publications: dict[str, Publication] = {}
        pending = {entry.publication_id for person in people for entry in person.authored}
        checked: set[str] = set()
        while pending:
            checked.update(pending)
            discovered: set[str] = set()
            ids = sorted(pending)
            for offset in range(0, len(ids), 1000):
                for publication in self.prepared.get_models(
                    "publications", ids[offset:offset + 1000], Publication, include_merged=True,
                ):
                    publications[publication.id] = publication
                    discovered.update((publication.id, *publication.merged_ids))
                if report_progress is not None:
                    report_progress(f"{self.progress_label}: authors: loading publications")
            pending = discovered - checked
        for publication in publications.values():
            if publication.fields:
                fields_of[publication.id] = set(publication.fields)
            publication_details[publication.id] = {
                "doi": publication.doi,
                "title": publication.title,
                "year": publication.year,
                "merged_ids": publication.merged_ids,
                "schema_version": publication.schema_version,
                "versions": publication.versions,
                "source_records": publication.source_records,
            }
        publication_details = publication_details_with_versions(publication_details)
        publication_aliases = dict(flatten_merges([
            (alias, publication.id) for publication in publications.values() for alias in publication.merged_ids
        ], label="Publication"))
        confirmed_versions = {
            pair for pair, verdict in review.version_decisions(self.prepared.db, publication_aliases).items()
            if verdict == SAME
        }
        if confirmed_versions:
            from pauk.graph.overrides import version_relationship_overrides

            _, deleted = version_relationship_overrides(self.prepared.db, publication_aliases)
            confirmed_versions.difference_update(deleted)
        raw_orcids = openalex_orcid_references(self.prepared.db)
        trusted_orcids = self._trusted_orcids(people, raw_orcids)
        unchecked_ids = {p.id for p in people if missing_external_profile(p, raw_orcids)}
        staff_ids = self._staff_ids(people)
        answers = review.decisions(self.prepared.db, folded_ids(people))
        if report_progress is not None:
            report_progress(f"{self.progress_label}: authors: planning merges")
        if self.config.person_resolution_enabled:
            from pauk.graph.person_resolution import MODEL_FEATURES, ResolverPolicy
            from pauk.graph.person_resolution_model import load_logistic_model
            from pauk.pipeline.person_resolution import ResolutionModels
            from pauk.pipeline.person_resolution_planner import plan_person_merges_resolved

            groups, report = plan_person_merges_resolved(
                people,
                trusted_orcids,
                in_scope=self._person_scope(people),
                fields_of=fields_of,
                publication_details=publication_details,
                confirmed_versions=confirmed_versions,
                staff_ids=staff_ids,
                unchecked_ids=unchecked_ids,
                decisions=answers,
                models=ResolutionModels(self.config, self.prepared.db, self.prepared.group),
                policy=ResolverPolicy(
                    separate_below=self.config.person_resolution_separate_below,
                    merge_from=self.config.person_resolution_merge_from,
                ),
                logreg_model=load_logistic_model(
                    self.config.person_resolution_logreg_model_path,
                    MODEL_FEATURES,
                ),
            )
        else:
            groups, report = plan_person_merges(
                people,
                trusted_orcids,
                self._person_scope(people),
                fields_of=fields_of,
                publication_details=publication_details,
                confirmed_versions=confirmed_versions,
                staff_ids=staff_ids,
                unchecked_ids=unchecked_ids,
                decisions=answers,
            )

        if report_progress is not None:
            report_progress(f"{self.progress_label}: authors: saving merges")
        self._progress_checkpoint()
        preserve_person_sources(
            self.prepared.db,
            [person.id for canonical, duplicates in groups for person in (canonical, *duplicates)],
        )
        removed: set[str] = set()
        id_map: dict[str, str] = {}
        for canonical, duplicates in groups:
            for duplicate in duplicates:
                logger.debug("dedup: merging %s (%s) into %s (%s)",
                            duplicate.id, duplicate.name_raw, canonical.id, canonical.name_raw)
                _merge_person(canonical, duplicate)
                if duplicate.name_raw:
                    canonical.name_variants = _union(canonical.name_variants, [duplicate.name_raw])
                canonical.merged_ids = _union(canonical.merged_ids, [duplicate.id])
                removed.add(duplicate.id)
                id_map[duplicate.id] = canonical.id
            apply_membership(canonical)
            self._record_state(canonical, len(duplicates))
        logger.info("dedup: merged %d person(s)", len(removed))
        if removed:
            self._repoint_person_references(id_map)
            people = [person for person in people if person.id not in removed]
            self.prepared.write_models("persons", people)
        # Which answers this fold carried out. Read off the rows rather than
        # off the plan: the same pair can be folded through a third person,
        # and the rows are what the next run will believe anyway.
        review.mark_applied_merges(self.prepared.db, folded_ids(people))

        held = sum(1 for row in report if row["status"] == "held")
        component_conflicts = sum(
            row.get("route") == "component_conflict" for row in report
        )
        # The queue the panel reads. The file below stays: it is the whole
        # run in one place, merges included, and people read it by eye.
        review.record_held(self.prepared.db, report, source=review.STAGE, aliases=folded_ids(people))
        review.record_disputed(self.prepared.db, report, aliases=folded_ids(people))
        report_path = self.config.audit_dir / self.prepared.group / CANDIDATES_FILENAME
        with AtomicWriter(report_path) as fh:
            for row in report:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        if report:
            logger.info("dedup: review journal in %s: %d merge(s) applied, %d pair(s) held",
                        report_path, len(removed), held)
        return len(removed), held, component_conflicts

    def _staff_ids(self, people: list[Person]) -> dict[str, str]:
        """Staff-record identity per person, empty without a staff catalog.

        Unlike the naming stage, this one runs without the catalog and only
        loses rule 4, because the personal data may not be on this machine.
        """
        path = catalog_path(self.config)
        catalog = RussianNamesCatalog.load_if_present(path)
        if catalog is None:
            logger.info("dedup: no staff catalog at %s, merging on names and profiles alone", path)
            return {}
        chosen = review.staff_choices(self.prepared.db, folded_ids(people))
        # Asked here rather than in the naming stage: this is the rule the answer
        # unblocks, and spotting the ambiguity needs no model call.
        review.record_held(self.prepared.db, staff_questions(catalog, people, chosen),
                           source=review.STAGE)
        return staff_identities(catalog, people, chosen)

    def _trusted_orcids(
        self, people: list[Person], raw_orcids: dict[str, str | None] | None = None,
    ) -> dict[str, str | None]:
        """ORCID per person id, preferring the raw OpenAlex author record.

        The prepared orcid field is not authoritative: the crossref backfill
        in the persons stage matches by surname alone and can stamp a
        namesake's ORCID onto the wrong person (e.g. "Li Li"). Where a raw
        OpenAlex author record was fetched it overrides the prepared value,
        including with None when OpenAlex knows no ORCID.
        """
        from pauk.graph.person_resolution import _normalize_orcid

        if raw_orcids is None:
            raw_orcids = openalex_orcid_references(self.prepared.db)
        return {person.id: _normalize_orcid(trusted_person_orcid(person, raw_orcids)) or None for person in people}

    def _person_scope(self, people: list[Person]) -> set[str] | None:
        """Person ids the selection allows to participate in merging."""
        if self.selection is None:
            return None
        if self.selection.entity == "persons":
            return set(self.selection.ids)
        if self.selection.entity == "publications":
            return {
                person.id for person in people
                if any(a.publication_id in self.selection.ids for a in person.authored)
            }
        return set()


    def _scope(self, entity: str, all_ids: set[str]) -> set[str] | None:
        """Ids of `entity` the selection allows to participate in merging."""
        if self.selection is None:
            return None
        return set(self.selection.ids) & all_ids if self.selection.entity == entity else set()

    def _pairs_by_key(self, rows: list, in_scope: set[str] | None,
                      key_functions: tuple[Callable, ...]) -> list[tuple[str, str]]:
        """Pair rows that share a key under any of the given key functions."""
        pairs: list[tuple[str, str]] = []
        for key_of in key_functions:
            buckets: dict[str, list] = defaultdict(list)
            for row in rows:
                key = key_of(row)
                if key:
                    buckets[key].append(row)
            pairs.extend(self._bucket_pairs(buckets.values(), in_scope))
        return pairs

    @staticmethod
    def _bucket_pairs(buckets: Iterable[list], in_scope: set[str] | None) -> list[tuple[str, str]]:
        pairs: list[tuple[str, str]] = []
        for bucket in buckets:
            unique = list({row.id: row for row in bucket})
            for other in unique[1:]:
                if in_scope is not None and unique[0] not in in_scope and other not in in_scope:
                    continue
                pairs.append((unique[0], other))
        return pairs

    def _record_state(self, row, merged_count: int) -> None:
        state = row.processing.get(self.name)
        row.processing[self.name] = ProcessingState(
            status=ProcessingStatus.COMPLETED,
            attempts=(state.attempts if state else 0) + 1,
            finished_at=datetime.now(UTC),
            result_count=merged_count,
        )
