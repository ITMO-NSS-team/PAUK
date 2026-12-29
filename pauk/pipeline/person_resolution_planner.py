"""Pipeline adapter for confidence-based person resolution."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import asdict, replace
from typing import Any

from pauk.graph.person_resolution import (
    DEFAULT_POLICY,
    Decision,
    ModelVerdict,
    PairEvidence,
    ResearcherContext,
    ResolverPolicy,
    SecondStageContext,
    _identifier_relation,
    _normalize_orcid,
    _orcid_relation,
    _surname,
    _tokens,
    apply_first_verdict,
    apply_second_verdict,
    is_multi_person_name,
    resolve_pair,
    shared_identity_facts,
)
from pauk.graph.person_resolution_model import LogisticModel
from pauk.graph.person_resolution_single import SingleVerdict, apply_verdict
from pauk.models import Person
from pauk.pipeline.person_name_blocking import NAME_RESCUE_TEAM_LIMIT
from pauk.pipeline.person_name_facts import name_comparison_facts
from pauk.pipeline.publication_identity import publication_identity_map
from pauk.pipeline.work_authorships import WorkAuthorships

SAME = "same"
DIFFERENT = "different"


def plan_person_merges_resolved(
    people: list[Person],
    trusted_orcid: dict[str, str | None],
    *,
    in_scope: set[str] | None = None,
    fields_of: dict[str, set[str]] | None = None,
    publication_details: Mapping[str, Mapping[str, Any]] | None = None,
    confirmed_versions: Iterable[Iterable[str]] = (),
    publication_context_source: str = "prepared",
    person_affiliations: Mapping[str, list[Mapping[str, Any]] | None] | None = None,
    staff_ids: dict[str, str] | None = None,
    decisions: dict[frozenset[str], str] | None = None,
    unchecked_ids: set[str] | None = None,
    models=None,
    policy: ResolverPolicy = DEFAULT_POLICY,
    logreg_model: LogisticModel | None = None,
) -> tuple[list[tuple[Person, list[Person]]], list[dict]]:
    """Plan folds with LogReg, full-context adjudication and component checks."""
    # Imported lazily to avoid a module cycle: DedupStage calls this adapter,
    # and these helpers are the shared candidate generation and component safety checks.
    from pauk.pipeline.stages.dedup import (
        _disjoint_contact_emails,
        _finalize_person_merge_groups,
        _initials_conflict,
        _is_pooled_record,
        _paired_persons,
        _profiles_conflict,
    )

    by_id = {person.id: person for person in people}
    trusted_orcid = {
        person.id: _normalize_orcid(trusted_orcid.get(person.id, person.orcid)) or None
        for person in people
    }
    fields_of = fields_of or {}
    staff_ids = staff_ids or {}
    decisions = decisions or {}
    work_identity = publication_identity_map(
        (entry.publication_id for person in people for entry in person.authored), publication_details,
        confirmed_versions=confirmed_versions,
    )
    authorships = WorkAuthorships(people, work_identity, publication_details)
    publication_ids = authorships.families
    source_work_ids: dict[str, list[str]] = defaultdict(list)
    for source_id, identity in sorted(work_identity.items()):
        if not (publication_details or {}).get(source_id, {}).get("source_record_container"):
            source_work_ids[identity].append(source_id)
    identity_details: dict[str, dict[str, Any]] = {}
    identity_fields: dict[str, set[str]] = defaultdict(set)
    source_years: dict[str, int | None] = {}
    source_owners: dict[str, set[str]] = {}
    historical_records: set[str] = set()
    conflicted_identities: set[str] = set()
    identity_years: dict[str, set[int]] = defaultdict(set)
    # Prefer the stored publication's display metadata over its source snapshots.
    for source_id, identity in sorted(
        work_identity.items(), key=lambda item: (item[0] not in authorships.record_authors, item[0]),
    ):
        identity_fields[identity].update(fields_of.get(source_id, ()))
        target = identity_details.setdefault(identity, {})
        source_details = (publication_details or {}).get(source_id, {})
        if source_details.get("source_record_conflict") is True:
            conflicted_identities.add(identity)
        owners = source_details.get("source_person_ids")
        if "source_person_ids" in source_details:
            historical_records.add(source_id)
            source_owners[source_id] = {
                owner for owner in owners if isinstance(owner, str) and owner
            } if isinstance(owners, (list, tuple)) else set()
        aliases = source_details.get("merged_ids")
        if isinstance(aliases, (list, tuple)) and aliases:
            historical_records.add(source_id)
        year = source_details.get("year")
        source_years[source_id] = year if type(year) is int and year > 0 else None
        if source_years[source_id] is not None:
            identity_years[identity].add(source_years[source_id])
        for key, value in source_details.items():
            if value is not None and key not in target:
                target[key] = value
    fields_of = identity_fields
    publication_authors: dict[str, set[str]] = defaultdict(set)
    for person_id, families in publication_ids.items():
        for family in families:
            publication_authors[family].add(person_id)
    all_coauthors = authorships.coauthors

    def corroborating_coauthors(first_id: str, second_id: str, *, small_team_only: bool = False) -> set[str]:
        together = publication_ids[first_id] & publication_ids[second_id]
        team_limit = NAME_RESCUE_TEAM_LIMIT if small_team_only else None
        shared = all_coauthors(first_id, together, team_limit=team_limit) & all_coauthors(
            second_id, together, team_limit=team_limit
        )
        return shared - {first_id, second_id}

    def research_fields(person_id: str) -> set[str]:
        return {field for publication_id in publication_ids[person_id] for field in fields_of.get(publication_id, ())}

    surname_counts: Counter[str] = Counter()
    for person in people:
        surname = _surname(_tokens(person.name_raw or ""))
        if surname:
            surname_counts[surname] += 1

    pair_data: dict[int, tuple[Person, Person, PairEvidence, set[str], set[str]]] = {}
    merge_pairs: list[tuple[str, str]] = []
    pair_rules: dict[frozenset[str], str] = {}
    pair_details: dict[frozenset[str], dict] = {}
    report: list[dict] = []
    pending_first: list[tuple[int, PairEvidence]] = []
    input_routes: dict[int, str] = {}

    def separate(first: Person, second: Person, resolution, **details) -> None:
        report.append(
            {
                "status": "separate",
                "person_a": first.id,
                "name_a": first.name_raw,
                "person_b": second.id,
                "name_b": second.name_raw,
                "route": resolution.route,
                "reason": resolution.reason,
                "logreg_probability": round(resolution.probability, 6),
                **details,
            }
        )

    def plan_merge(first: Person, second: Person, route: str, **details) -> None:
        pair = tuple(sorted((first.id, second.id)))
        if decisions.get(frozenset(pair)) == DIFFERENT:
            report.append(
                {
                    "status": "disputed",
                    "person_a": first.id,
                    "name_a": first.name_raw,
                    "person_b": second.id,
                    "name_b": second.name_raw,
                    "rule": route,
                }
            )
            return
        merge_pairs.append(pair)
        pair_rules[frozenset(pair)] = route
        pair_details[frozenset(pair)] = {
            "person_a": first.id, "person_b": second.id, "route": route, **details
        }

    def hold(
        first: Person,
        second: Person,
        evidence: PairEvidence,
        shared_fields: set[str],
        route: str,
        reason: str,
        confidence: float | None = None,
        *,
        input_route: str | None = None,
        first_verdict: ModelVerdict | None = None,
        second_verdict: ModelVerdict | None = None,
        single_verdict: SingleVerdict | None = None,
    ) -> None:
        if frozenset((first.id, second.id)) in decisions:
            return
        row = {
            "status": "held",
            "person_a": first.id,
            "name_a": first.name_raw,
            "person_b": second.id,
            "name_b": second.name_raw,
            "shared_coauthors": evidence.shared_coauthors,
            "small_team_shared_coauthors": evidence.small_team_shared_coauthors,
            "small_team_shared_publications": evidence.small_team_shared_publications,
            "shared_departments": evidence.shared_departments,
            "shared_publications": evidence.shared_publications,
            "shared_fields": sorted(shared_fields),
            "logreg_probability": round(resolve_pair(evidence, policy, logreg_model).probability, 6),
            "route": route,
            "reason": reason,
            "held_because": [reason],
        }
        if confidence is not None:
            row["model_confidence"] = confidence
        if input_route is not None:
            row["input_route"] = input_route
            row["model_verdicts"] = {
                "first": asdict(first_verdict) if first_verdict is not None else None,
                "second": asdict(second_verdict) if second_verdict is not None else None,
            }
            if single_mode:
                row["model_verdicts"] = {"single": asdict(single_verdict) if single_verdict is not None else None}
        report.append(row)

    def weak_contact_disagreement(first: Person, second: Person, evidence: PairEvidence) -> bool:
        same_orcid = bool(evidence.orcid_a) and evidence.orcid_a == evidence.orcid_b
        same_staff = bool(evidence.staff_id_a) and evidence.staff_id_a == evidence.staff_id_b
        return (
            _disjoint_contact_emails(first, second)
            and not (same_orcid or same_staff)
            and evidence.small_team_shared_coauthors == 0
        )

    def name_the_model() -> None:
        model = getattr(models, "model", None)
        if isinstance(model, str):
            for row in report:
                if row.get("route", "").startswith("qwen") or "input_route" in row:
                    row["model"] = model

    single_mode = models is not None and callable(getattr(type(models), "single_many", None))
    candidates = list(_paired_persons(people, in_scope, staff_ids, trusted_orcid))
    seen = {frozenset((first.id, second.id)) for first, second in candidates}
    for members, verdict in decisions.items():
        if verdict != SAME or len(members) != 2:
            continue
        first_id, second_id = sorted(members)
        if first_id not in by_id or second_id not in by_id or members in seen:
            continue
        if in_scope is not None and first_id not in in_scope and second_id not in in_scope:
            continue
        candidates.append((by_id[first_id], by_id[second_id]))

    for pair_id, (first, second) in enumerate(candidates):
        if _is_pooled_record(first) or _is_pooled_record(second):
            continue
        answer = decisions.get(frozenset((first.id, second.id)))
        malformed = is_multi_person_name(first.name_raw or "") or is_multi_person_name(second.name_raw or "")
        if answer == SAME and not malformed:
            plan_merge(first, second, "manual")
            continue

        shared_coauthors = corroborating_coauthors(first.id, second.id)
        small_team_coauthors = corroborating_coauthors(first.id, second.id, small_team_only=True)
        shared_departments = set(first.department_ids) & set(second.department_ids)
        shared_fields = research_fields(first.id) & research_fields(second.id)
        shared_publications = publication_ids[first.id] & publication_ids[second.id]
        surname_a = _surname(_tokens(first.name_raw or ""))
        surname_b = _surname(_tokens(second.name_raw or ""))
        evidence = PairEvidence(
            person_a=first.id,
            name_a=first.name_raw or "",
            person_b=second.id,
            name_b=second.name_raw or "",
            orcid_a=trusted_orcid.get(first.id, first.orcid),
            orcid_b=trusted_orcid.get(second.id, second.orcid),
            staff_id_a=staff_ids.get(first.id),
            staff_id_b=staff_ids.get(second.id),
            catalog_status_a="trusted_staff_identity" if first.id in staff_ids else "",
            catalog_status_b="trusted_staff_identity" if second.id in staff_ids else "",
            shared_coauthors=len(shared_coauthors),
            small_team_shared_coauthors=len(small_team_coauthors),
            small_team_shared_publications=sum(
                len(publication_authors[work]) <= NAME_RESCUE_TEAM_LIMIT for work in shared_publications
            ),
            shared_departments=len(shared_departments),
            shared_fields=len(shared_fields),
            shared_publications=len(shared_publications),
            works_a=len(publication_ids[first.id]),
            works_b=len(publication_ids[second.id]),
            surname_occurrences_a=surname_counts.get(surname_a, 0),
            surname_occurrences_b=surname_counts.get(surname_b, 0),
            profile_conflict=_profiles_conflict(first, second),
            initials_conflict=_initials_conflict(first, second),
        )
        pair_data[pair_id] = (first, second, evidence, shared_coauthors, shared_fields)
        resolution = resolve_pair(evidence, policy, logreg_model)
        if resolution.decision is Decision.MERGE:
            if weak_contact_disagreement(first, second, evidence):
                hold(first, second, evidence, shared_fields, "weak_contact_review",
                     "distinct contact emails without independent corroboration")
            else:
                plan_merge(
                    first, second, resolution.route, reason=resolution.reason,
                    logreg_probability=round(resolution.probability, 6),
                )
        elif resolution.decision is Decision.SEPARATE:
            separate(first, second, resolution)
        elif resolution.decision is Decision.FIRST_MODEL:
            input_routes[pair_id] = resolution.route
            evidence = replace(evidence, name_facts=name_comparison_facts(first, second))
            pair_data[pair_id] = (first, second, evidence, shared_coauthors, shared_fields)
            pending_first.append((pair_id, evidence))
        elif resolution.decision is Decision.REVIEW:
            if answer == SAME:
                report.append(
                    {
                        "status": "disputed",
                        "person_a": first.id,
                        "name_a": first.name_raw,
                        "person_b": second.id,
                        "name_b": second.name_raw,
                        "rule": resolution.route,
                    }
                )
            else:
                hold(first, second, evidence, shared_fields, resolution.route, resolution.reason)

    first_results = models.first_many(pending_first) if models is not None and not single_mode else {}
    pending_second: list[SecondStageContext] = []
    first_verdicts: dict[int, ModelVerdict] = {}

    context_cache: dict[str, ResearcherContext] = {}
    authorship_cache: dict[str, dict[str, list[Any]]] = {}
    year_source_cache: dict[tuple[str, str], list[tuple[str, int | None]]] = {}

    def year_sources(person: Person, source_id: str) -> list[tuple[str, int | None]]:
        """Recover per-author years after a fold without borrowing the survivor's year."""
        key = (person.id, source_id)
        if key not in year_source_cache:
            if source_id in historical_records:
                owner_ids = {person.id, *person.merged_ids}
                details = (publication_details or {}).get(source_id, {})
                records = details.get("source_record_ids")
                if records is None:
                    aliases = details.get("merged_ids")
                    records = [source_id, *(aliases if isinstance(aliases, (list, tuple)) else ())]
                record_ids = sorted({
                    record_id for record_id in records
                    if source_owners.get(record_id, set()) & owner_ids
                })
            else:
                record_ids = [source_id]
            year_source_cache[key] = [(record_id, source_years[record_id]) for record_id in record_ids]
        return year_source_cache[key]

    def authored_on(person: Person, work_id: str) -> list[Any]:
        if person.id not in authorship_cache:
            by_work: dict[str, list[Any]] = defaultdict(list)
            for authorship in person.authored:
                by_work[work_identity[authorship.publication_id]].append(authorship)
            authorship_cache[person.id] = by_work
        return authorship_cache[person.id].get(work_id, [])

    def source_context(first: Person, second: Person, shared_coauthors: set[str]) -> dict[str, Any] | None:
        if publication_details is None:
            return None
        shared_works = publication_ids[first.id] & publication_ids[second.id]
        selected = set(sorted(shared_works)[:3])
        for person in (first, second):
            selected.update(sorted(publication_ids[person.id] - shared_works)[:2])
        collaborator_options = []
        small_team = corroborating_coauthors(first.id, second.id, small_team_only=True)
        for coauthor_id in sorted(
            shared_coauthors, key=lambda identifier: (identifier not in small_team, identifier)
        )[:3]:
            path_options = {}
            for side, person in (("a", first), ("b", second)):
                path_options[side] = sorted({
                    family for family, authors in authorships.collaborations(person.id, shared_works)
                    if coauthor_id in authors
                })[:2]
            required = {path_options[side][0] for side in ("a", "b") if path_options[side]}
            if not all(path_options.values()):
                continue
            if len(selected | required) > 10:
                continue
            selected.update(required)
            collaborator_options.append((coauthor_id, path_options))
        for _, path_options in collaborator_options:
            for side in ("a", "b"):
                if len(path_options[side]) > 1 and len(selected) < 10:
                    selected.add(path_options[side][1])
        collaborators = [
            {
                "id": coauthor_id,
                "name": (by_id[coauthor_id].name_raw or "")[:120] if coauthor_id in by_id else None,
                "a_work_ids": [work_id for work_id in path_options["a"] if work_id in selected],
                "b_work_ids": [work_id for work_id in path_options["b"] if work_id in selected],
            }
            for coauthor_id, path_options in collaborator_options
        ]

        def clipped(value: Any, limit: int) -> str | None:
            return value[:limit] if isinstance(value, str) else None

        persons = {}
        for side, person in (("a", first), ("b", second)):
            years = sorted({
                year
                for row in person.authored
                for _, year in year_sources(person, row.publication_id)
                if year is not None
            })
            affiliations = (
                person_affiliations.get(person.id)
                if person_affiliations is not None
                else [item.model_dump() for item in person.affiliations]
            )
            shown_affiliations = None if affiliations is None else [
                {
                    "name": clipped(item.get("name"), 160),
                    "ror": clipped(item.get("ror"), 120),
                    "years": [year for year in item.get("years") or () if type(year) is int][:4],
                    "source": clipped(item.get("source"), 80),
                }
                for item in affiliations[:8] if isinstance(item, Mapping)
            ]
            persons[side] = {
                "observed_work_year_range": [years[0], years[-1]] if years else [],
                "observed_affiliations": shown_affiliations,
                "affiliations_total": len(affiliations) if affiliations is not None else None,
                "orcid_owner_verified": None,
                "original_authorship_raw_name": None,
                "original_authorship_raw_orcid": None,
            }

        documents = []
        for work_id in sorted(selected):
            details = identity_details.get(work_id, {})
            years = identity_years[work_id]
            shown_sources = source_work_ids[work_id][:10]
            document = {
                "id": work_id,
                "source_record_ids": shown_sources,
                "source_records_available": len(source_work_ids[work_id]),
                "source_record_years": [
                    {"publication_id": source_id, "year": source_years[source_id]}
                    for source_id in shown_sources
                ],
                "doi": clipped(details.get("doi"), 120),
                "title": clipped(details.get("title"), 180),
                "year": next(iter(years)) if len(years) == 1 and work_id not in conflicted_identities else None,
                "year_conflict": len(years) > 1,
                "source_record_conflict": work_id in conflicted_identities,
                "observed_team_size": len(publication_authors.get(work_id, ())),
                "source_team_complete": None,
            }
            for side, person in (("a", first), ("b", second)):
                records = sorted(
                    authored_on(person, work_id),
                    key=lambda row: (row.position is None, row.position or 0, row.affiliation or ""),
                )
                stored_authorships = []
                for row in records[:3]:
                    original_records = year_sources(person, row.publication_id)
                    original_years = {year for _, year in original_records if year is not None}
                    stored_authorships.append({
                        "publication_id": row.publication_id,
                        "publication_year": next(iter(original_years)) if len(original_years) == 1 else None,
                        "source_records": [
                            {"publication_id": record_id, "year": year}
                            for record_id, year in original_records[:10]
                        ],
                        "source_records_available": len(original_records),
                        "position": row.position,
                        "affiliation": clipped(row.affiliation, 160),
                        "affiliation_source": clipped(row.affiliation_source, 80),
                        "is_corresponding": True if row.is_corresponding else None,
                    })
                document[f"{side}_stored_authorships"] = stored_authorships
                document[f"{side}_authorships_available"] = len(records)
            documents.append(document)
        return {
            "basis": f"{publication_context_source} records; observed authorships and known publication families",
            "original_source_team_completeness_verified": False,
            "publication_version_families_verified": False,
            "work_identity_basis": "validated source records, normalized DOI, merged IDs or confirmed publication versions",
            "nonshared_work_collaborator_paths": collaborators,
            "collaborators_available": len(shared_coauthors),
            "collaborators_shown": len(collaborators),
            "document_selection": "Up to 3 shared works, 2 separate works per side, and 2 per side for 3 shared collaborators; 10 works total",
            "documents": documents,
            "documents_shown": len(documents),
            "documents_available": len(publication_ids[first.id] | publication_ids[second.id]),
            "persons": persons,
        }

    def researcher_context(person: Person) -> ResearcherContext:
        if person.id in context_cache:
            return context_cache[person.id]
        field_counts = Counter(
            field for publication_id in publication_ids[person.id] for field in fields_of.get(publication_id, ())
        )
        coauthor_counts = authorships.collaborator_counts(person.id)
        small_team_counts = authorships.collaborator_counts(person.id, team_limit=NAME_RESCUE_TEAM_LIMIT)
        context = ResearcherContext(
            person_id=person.id,
            name=person.name_raw or "",
            aliases=tuple(person.name_variants),
            fallback_record=person.id.startswith(("name_", "orcid_")),
            works=len(publication_ids[person.id]),
            top_fields=tuple(
                name for name, _ in sorted(field_counts.items(), key=lambda item: (-item[1], item[0]))[:8]
            ),
            departments=tuple({"id": value} for value in person.department_ids[:8]),
            top_coauthors=tuple(
                {
                    "id": coauthor_id,
                    "name": by_id[coauthor_id].name_raw if coauthor_id in by_id else "",
                    "shared_works": count,
                    "small_team_shared_works": small_team_counts.get(coauthor_id, 0),
                }
                for coauthor_id, count in sorted(
                    coauthor_counts.items(), key=lambda item: (-small_team_counts.get(item[0], 0), -item[1], item[0])
                )[:12]
            ),
        )
        context_cache[person.id] = context
        return context

    for pair_id, _evidence in pending_first:
        first, second, evidence, shared_coauthors, shared_fields = pair_data[pair_id]
        verdict = first_results.get(pair_id)
        if verdict is None and not single_mode:
            hold(
                first,
                second,
                evidence,
                shared_fields,
                "qwen_first",
                "first model unavailable",
                input_route=input_routes[pair_id],
            )
            continue
        if verdict is not None:
            first_verdicts[pair_id] = verdict
        coauthors_a = all_coauthors(first.id)
        coauthors_b = all_coauthors(second.id)
        small_team_coauthors = corroborating_coauthors(first.id, second.id, small_team_only=True)
        pending_second.append(
            SecondStageContext(
                pair_id=pair_id,
                researcher_a=researcher_context(first),
                researcher_b=researcher_context(second),
                trusted_orcid_relation=_orcid_relation(evidence.orcid_a, evidence.orcid_b),
                staff_identity_relation=_identifier_relation(evidence.staff_id_a, evidence.staff_id_b),
                shared_work_ids=tuple(sorted(publication_ids[first.id] & publication_ids[second.id])[:12]),
                shared_coauthors=tuple(
                    {
                        "id": coauthor_id,
                        "name": (by_id[coauthor_id].name_raw if coauthor_id in by_id else ""),
                        "small_team_supported": coauthor_id in small_team_coauthors,
                    }
                    for coauthor_id in sorted(
                        shared_coauthors, key=lambda identifier: (identifier not in small_team_coauthors, identifier)
                    )[:12]
                ),
                shared_fields=tuple(sorted(shared_fields)[:12]),
                logreg_probability=resolve_pair(evidence, policy, logreg_model).probability,
                first_verdict=verdict,
                identity_facts=shared_identity_facts(evidence),
                collaboration_evidence={
                    "small_team_size_limit": NAME_RESCUE_TEAM_LIMIT,
                    "shared_coauthors": evidence.shared_coauthors,
                    "small_team_shared_coauthors": evidence.small_team_shared_coauthors,
                    "shared_publications": evidence.shared_publications,
                    "small_team_shared_publications": evidence.small_team_shared_publications,
                },
                impact_not_identity_evidence={
                    "distinct_neighbors_a": len(coauthors_a - coauthors_b),
                    "distinct_neighbors_b": len(coauthors_b - coauthors_a),
                    "shared_neighbors": len(coauthors_a & coauthors_b),
                    "potential_cross_neighbor_pairs": len(coauthors_a - coauthors_b) * len(coauthors_b - coauthors_a),
                },
                source_context=source_context(first, second, shared_coauthors),
            )
        )

    if single_mode:
        second_results = models.single_many([(context, pair_data[context.pair_id][2]) for context in pending_second])
    else:
        second_results = models.second_many(pending_second) if models is not None else {}
    for context in pending_second:
        pair_id = context.pair_id
        first, second, evidence, _shared_coauthors, shared_fields = pair_data[pair_id]
        verdict = second_results.get(pair_id)
        if verdict is None:
            hold(
                first,
                second,
                evidence,
                shared_fields,
                "qwen_single" if single_mode else "qwen_second",
                "model unavailable" if single_mode else "second model unavailable",
                input_route=input_routes[pair_id],
                first_verdict=first_verdicts.get(pair_id),
            )
            continue
        if single_mode:
            resolution = apply_verdict(resolve_pair(evidence, policy, logreg_model), evidence, verdict)
        else:
            resolution = apply_second_verdict(
                apply_first_verdict(resolve_pair(evidence, policy, logreg_model), first_verdicts[pair_id]),
                verdict,
            )
        if resolution.decision is Decision.MERGE:
            if weak_contact_disagreement(first, second, evidence):
                hold(
                    first, second, evidence, shared_fields, "weak_contact_review",
                    "distinct contact emails without independent corroboration", verdict.confidence,
                    input_route=input_routes[pair_id],
                    first_verdict=first_verdicts.get(pair_id),
                    second_verdict=None if single_mode else verdict,
                    single_verdict=verdict if single_mode else None,
                )
            else:
                plan_merge(
                    first, second, resolution.route,
                    reason=resolution.reason, model_confidence=verdict.confidence,
                    logreg_probability=round(resolution.probability, 6),
                    input_route=input_routes[pair_id],
                    model_verdicts={"single": asdict(verdict)} if single_mode else {
                        "first": asdict(first_verdicts[pair_id]), "second": asdict(verdict)
                    },
                )
        elif resolution.decision is Decision.SEPARATE:
            separate(
                first,
                second,
                resolution,
                input_route=input_routes[pair_id],
                model_verdicts={"single": asdict(verdict)}
                if single_mode
                else {"first": asdict(first_verdicts[pair_id]), "second": asdict(verdict)},
            )
        elif resolution.decision is Decision.REVIEW:
            hold(
                first,
                second,
                evidence,
                shared_fields,
                resolution.route,
                resolution.reason,
                verdict.confidence,
                input_route=input_routes[pair_id],
                first_verdict=first_verdicts.get(pair_id),
                second_verdict=None if single_mode else verdict,
                single_verdict=verdict if single_mode else None,
            )

    groups, group_report = _finalize_person_merge_groups(
        merge_pairs,
        pair_rules,
        by_id,
        trusted_orcid,
        staff_ids,
        decisions,
        unchecked_ids,
    )
    # Keep the actual pair verdicts, including the edges of a transitive fold.
    # A decision about A/B must never be attributed to an unasked A/C pair.
    component_evidence: dict[str, list[dict]] = {}
    component_of: dict[str, str] = {}
    for canonical, duplicates in groups:
        component_evidence[canonical.id] = []
        for person in (canonical, *duplicates):
            component_of[person.id] = canonical.id
    for detail in pair_details.values():
        canonical_id = component_of.get(detail["person_a"])
        if canonical_id is not None and component_of.get(detail["person_b"]) == canonical_id:
            component_evidence[canonical_id].append(detail)
    for row in group_report:
        if row.get("status") != "merged":
            continue
        direct = pair_details.get(frozenset((row["person_a"], row["person_b"])))
        if direct:
            row.update({key: value for key, value in direct.items() if key not in {"person_a", "person_b", "route"}})
        row["merge_evidence"] = component_evidence[row["merged_into"]]
    report.extend(group_report)
    name_the_model()
    return groups, report
