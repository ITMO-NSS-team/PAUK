"""Moderation screen for agent-submitted link evidence (`/suggestions`).

CoScientist submissions live in MongoDB (`link_suggestions`) and never mutate
Neo4j directly. An editor inspects each suggestion against live graph state and
explicitly approves (writing to Neo4j + `graph_overrides`) or rejects it.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import datetime
from hashlib import sha256
from typing import Annotated, Any
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from neo4j.exceptions import AuthError, DriverError, Neo4jError, ServiceUnavailable
from pymongo.errors import PyMongoError

from pauk.admin.deps import (
    MONGO_SILENT,
    CsrfChecked,
    CurrentUser,
    Db,
    Editor,
    Graph,
    MaybeGraph,
    Session,
    StoresReady,
    templates,
)
from pauk.admin.nodes import _record
from pauk.graph.implementation_code import removed_code_urls
from pauk.graph.implementation_edits import ImplementationWriteUncertain
from pauk.graph.mutations import (
    MutationError,
    NotFound,
    VersionConflict,
    create_node,
    create_relationship,
    delete_node,
    delete_relationship,
    edit_implementation,
    find_repositories_by_url,
    read_node,
    read_relationship,
    rollback_implementation,
    update_node,
)
from pauk.graph.overrides import (
    COLLECTION as OVERRIDES,
)
from pauk.graph.overrides import (
    CREATE,
    DELETE,
    LINK,
    SET,
    active_pdf_decisions,
    deactivate_override,
    effective_implementation_overrides,
    override_generation,
    override_id,
    pdf_source_urls,
    record_override,
    record_relationship_override,
)
from pauk.jobs.locks import Busy, held
from pauk.jobs.models import GRAPH
from pauk.mcp.contracts import normalize_repo_url_query, safe_evidence_url, safe_url
from pauk.storage import link_suggestions

logger = logging.getLogger("pauk.admin")

router = APIRouter()

PAGE = 50
TABS = (link_suggestions.PENDING, link_suggestions.APPROVED, link_suggestions.REJECTED)

RELATION_LABELS = {
    link_suggestions.IMPLEMENTS: "авторский код (IMPLEMENTS)",
    link_suggestions.NOT_IMPLEMENTS: "не авторский код (снять IMPLEMENTS)",
    link_suggestions.MENTIONS: "упоминание кода (MENTIONS_LINK)",
    link_suggestions.FULL_TEXT: "ссылка на полный текст (pdf_urls)",
}


def _tab(value: object, default: str = link_suggestions.PENDING) -> str:
    """Restrict tab parameters to known redirect targets."""
    return value if value in TABS else default


def _redirect(tab: str, *, problem: str = "", done: str = "") -> RedirectResponse:
    query = f"?tab={tab}"
    if problem:
        query += f"&problem={quote(problem)}"
    if done:
        query += f"&done={done}"
    return RedirectResponse(f"/suggestions{query}", status_code=status.HTTP_303_SEE_OTHER)


def _node_href(label: str, node_id: str, back: str) -> str:
    return f"/nodes/{label}/{quote(node_id, safe='/')}?back={quote(back, safe='')}"


def _new_repository_id(graph, normalized_url: str) -> tuple[str, str | None]:
    """Derive a deterministic Repository id and short display name from a normalized URL."""
    parsed = urlsplit(normalized_url)
    segments = [segment for segment in parsed.path.split("/") if segment]
    name = segments[-1] if segments else None
    if parsed.hostname == "github.com" and len(segments) == 2:
        candidate = f"github_{segments[0].lower()}_{segments[1].lower()}"
        if len(candidate) <= 256 and graph.fetch_node_properties("Repository", candidate) is None:
            return candidate, name
    return f"repo_{sha256(normalized_url.encode('utf-8')).hexdigest()[:16]}", name


def _resolve_publication(graph, publication_id: str) -> tuple[str, dict[str, Any]] | None:
    try:
        return publication_id, read_node(graph, "Publication", publication_id)
    except NotFound:
        survivor = graph.fetch_canonical_id("Publication", publication_id, require_unique=True)
        if survivor:
            try:
                return survivor, read_node(graph, "Publication", survivor)
            except NotFound:
                return None
        return None


def _resolve_repository(
    graph,
    repository_id: str | None,
    repository_url: str | None,
) -> tuple[str | None, dict[str, Any] | None, bool]:
    """Resolve a stored ID through merges. Only unbound suggestions can follow a URL."""
    if repository_id:
        try:
            return repository_id, read_node(graph, "Repository", repository_id), False
        except NotFound:
            survivor = graph.fetch_canonical_id("Repository", repository_id, require_unique=True)
            if survivor:
                try:
                    return survivor, read_node(graph, "Repository", survivor), False
                except NotFound:
                    pass
            return None, None, False
    if repository_url:
        matches = find_repositories_by_url(graph, repository_url)
        if len(matches) == 1:
            matched = matches[0]
            return str(matched["id"]), matched, False
        if len(matches) > 1:
            return None, None, True
    return None, None, False


def _repository_for_approval(graph, claimed: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
    repo_id, repo_props, ambiguous = _resolve_repository(
        graph, claimed.get("repository_id"), claimed.get("repository_url")
    )
    if ambiguous:
        raise ValueError("По этому адресу найдено несколько репозиториев в графе; свяжите вручную.")
    if claimed.get("repository_id") and repo_id is None:
        raise ValueError("Репозиторий с указанным ID не найден. Проверьте предложение вручную.")
    return repo_id, repo_props


def _edge_exists(
    graph,
    src_label: str,
    rel_type: str,
    tgt_label: str,
    src_id: str,
    tgt_id: str,
) -> dict[str, Any] | None:
    try:
        return read_relationship(graph, src_label, rel_type, tgt_label, src_id, tgt_id)
    except NotFound:
        return None


def _safe_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _safe_datetime(value: object) -> datetime | None:
    return value if isinstance(value, datetime) else None


def _safe_prior(prior: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(prior, dict):
        return None
    return {
        **prior,
        "status": (
            prior.get("status")
            if prior.get("status") in (link_suggestions.APPROVED, link_suggestions.REJECTED)
            else None
        ),
        "reviewed_by": _safe_str(prior.get("reviewed_by")) or "?",
        "reviewed_at": _safe_datetime(prior.get("reviewed_at")),
    }


def _describe_row(
    row: dict[str, Any],
    *,
    prior: dict[str, Any] | None,
    graph,
    back: str,
) -> dict[str, Any]:
    """Attach safe display links and current graph state for one moderation card."""
    pub_id = _safe_str(row.get("publication_id")) or ""
    repo_id = _safe_str(row.get("repository_id"))
    relation = _safe_str(row.get("proposed_relation")) or ""
    raw_repo_url = _safe_str(row.get("repository_url"))
    safe_repo_url = safe_url(raw_repo_url)
    raw_evidence_url = _safe_str(row.get("evidence_url"))
    safe_ev_url = safe_evidence_url(raw_evidence_url)
    raw_count = row.get("submission_count")
    submission_count = raw_count if type(raw_count) is int and raw_count >= 1 else 1

    pub_title = None
    pub_doi = None
    pub_year = None
    pub_href = _node_href("Publication", pub_id, back) if pub_id else "#"
    pub_missing = not pub_id
    resolved_pub_id = pub_id or "?"

    resolved_repo_id = repo_id
    repo_href = _node_href("Repository", repo_id, back) if repo_id else None
    repo_name = None
    repo_graph_url = None
    repo_ambiguous = False
    implements_exists = False
    graph_up = graph is not None

    if graph is not None:
        if pub_id:
            pub = _resolve_publication(graph, pub_id)
            if pub is None:
                pub_missing = True
            else:
                resolved_pub_id, pub_props = pub
                pub_href = _node_href("Publication", resolved_pub_id, back)
                pub_title = pub_props.get("title")
                pub_doi = pub_props.get("doi")
                pub_year = pub_props.get("year")
        if relation != link_suggestions.FULL_TEXT:
            matched_id, repo_props, repo_ambiguous = _resolve_repository(graph, repo_id, raw_repo_url)
            if matched_id and repo_props is not None:
                resolved_repo_id = matched_id
                repo_href = _node_href("Repository", matched_id, back)
                repo_name = repo_props.get("name")
                repo_graph_url = safe_url(repo_props.get("url"))
                if not pub_missing:
                    implements_exists = (
                        _edge_exists(
                            graph, "Repository", "IMPLEMENTS", "Publication", matched_id, resolved_pub_id
                        )
                        is not None
                    )
            else:
                resolved_repo_id = None
                repo_href = None

    return {
        **row,
        "id": _safe_str(row.get("_id")) or "",
        "proposed_relation": relation,
        "relation_label": RELATION_LABELS.get(relation, relation or "неизвестно"),
        "rationale": _safe_str(row.get("rationale")) or "",
        "quote": _safe_str(row.get("quote")),
        "submitted_by": _safe_str(row.get("submitted_by")) or "?",
        "applying_by": _safe_str(row.get("applying_by")) or "?",
        "submitted_at": _safe_datetime(row.get("submitted_at")),
        "reviewed_at": _safe_datetime(row.get("reviewed_at")),
        "reviewed_by": _safe_str(row.get("reviewed_by")),
        "review_note": _safe_str(row.get("review_note")),
        "submission_count": submission_count,
        "pub_id_display": resolved_pub_id,
        "pub_href": pub_href,
        "pub_title": pub_title,
        "pub_doi": pub_doi,
        "pub_year": pub_year,
        "pub_missing": pub_missing,
        "repo_id_display": resolved_repo_id,
        "repo_href": repo_href,
        "repo_name": repo_name,
        "repo_graph_url": repo_graph_url,
        "repo_ambiguous": repo_ambiguous,
        "safe_repository_url": safe_repo_url,
        "safe_evidence_url": safe_ev_url,
        "implements_exists": implements_exists,
        "graph_up": graph_up,
        "prior": _safe_prior(prior),
        "can_recover": link_suggestions.is_recoverable(row),
        "recovery_reason": _safe_str(row.get("recovery_reason")),
    }


@router.get("/suggestions", response_class=HTMLResponse)
def queue(
    request: Request,
    user: CurrentUser,
    session: Session,
    db: Db,
    graph: MaybeGraph,
    tab: str = link_suggestions.PENDING,
    page: int = 1,
):
    """Display agent-submitted link evidence awaiting review or already moderated."""
    tab = _tab(tab, link_suggestions.PENDING)
    page = max(page, 1)
    try:
        counts = {name: link_suggestions.count(db, status=name) for name in TABS}
        total = counts[tab]
        rows = link_suggestions.list_suggestions(db, status=tab, limit=PAGE, skip=(page - 1) * PAGE)
        dedup_keys = [k for row in rows if isinstance(k := row.get("dedup_key"), str) and k]
        priors = (
            link_suggestions.prior_decisions(db, dedup_keys, pending=rows)
            if tab == link_suggestions.PENDING
            else {}
        )
    except PyMongoError as error:
        logger.warning("mongo failed while reading suggestions queue: %s", error)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, MONGO_SILENT) from None
    back = f"/suggestions?tab={tab}&page={page}"

    active_graph = graph
    shown: list[dict[str, Any]] = []
    for row in rows:
        key = row.get("dedup_key")
        prior = priors.get(key) if isinstance(key, str) else None
        if prior and prior.get("_id") == row.get("_id"):
            prior = None
        if active_graph is not None:
            try:
                shown.append(_describe_row(row, prior=prior, graph=active_graph, back=back))
                continue
            except (ServiceUnavailable, AuthError, DriverError, Neo4jError) as error:
                logger.warning("suggestions page shown without graph facts: %s", error)
                active_graph = None
        shown.append(_describe_row(row, prior=prior, graph=None, back=back))

    return templates.TemplateResponse(
        request,
        "suggestions.html",
        {
            "user": user,
            "csrf": session["csrf"],
            "tab": tab,
            "page": page,
            "pages": max((total + PAGE - 1) // PAGE, 1),
            "total": total,
            "counts": counts,
            "rows": shown,
            "graph_up": active_graph is not None,
        },
    )


class _UncertainGraphState(Exception):
    """Graph mutation outcome could not be verified or post-failure compensation failed."""


def _compensate_created_node(graph, db, label: str, node_id: str) -> bool:
    """Undo a newly created node and its CREATE override; False if cleanup could not finish."""
    ok = True
    try:
        delete_node(graph, label, node_id)
    except NotFound:
        pass
    except (MutationError, Neo4jError, DriverError) as error:
        logger.warning("could not delete compensated %s %s: %s", label, node_id, error)
        ok = False
    try:
        deactivate_override(db, label, node_id, only_op=CREATE)
    except PyMongoError as error:
        logger.warning("could not deactivate compensated CREATE override for %s %s: %s", label, node_id, error)
        ok = False
    return ok


def _compensate_claimed_override(db, label: str, node_id: str) -> bool:
    try:
        deactivate_override(db, label, node_id, only_op=CREATE)
        return True
    except PyMongoError as error:
        logger.warning("could not deactivate compensated %s claim %s: %s", label, node_id, error)
        return False


def _safe_release_claim(db, suggestion_id: str, apply_token: str) -> None:
    try:
        link_suggestions.release_claim(db, suggestion_id, apply_token)
    except PyMongoError as error:
        logger.warning("could not release apply claim for %s: %s", suggestion_id, error)


def _safe_mark_needs_recovery(db, suggestion_id: str, apply_token: str, reason: str = "") -> None:
    try:
        link_suggestions.mark_needs_recovery(db, suggestion_id, apply_token, reason=reason)
    except PyMongoError as error:
        logger.warning("could not mark recovery flag for %s: %s", suggestion_id, error)


def _create_node_checked(
    graph,
    label: str,
    node_id: str,
    props: dict[str, Any],
    *,
    uncertain_msg: str,
) -> None:
    """Create a node and probe Neo4j on DriverError before letting caller release the claim."""
    try:
        create_node(graph, label, node_id, props)
    except DriverError as error:
        try:
            probed = graph.fetch_node_properties(label, node_id)
        except (MutationError, Neo4jError, DriverError):
            raise _UncertainGraphState(uncertain_msg) from error
        if probed is None:
            raise


def _prepare_node_creation(graph, db: Db, claimed: dict[str, Any], label: str, node_id: str) -> None:
    """Keep earlier manual decisions and folded identities intact on creation and rollback."""
    if db[OVERRIDES].find_one({"_id": override_id(label, node_id), "active": True}, {"_id": 1}):
        raise ValueError("Для этого узла есть ручное решение. Проверьте его перед созданием узла.")
    if label == "Repository" and graph.fetch_canonical_id(label, node_id, require_unique=False):
        raise ValueError("ID репозитория уже принадлежит объединённому узлу. Проверьте предложение вручную.")
    link_suggestions.record_apply_target(db, claimed, label, node_id, creating=True)


def _resolve_or_create_implementation_repository(
    graph,
    db,
    claimed: dict[str, Any],
    *,
    actor: str,
    note: str,
) -> tuple[str, bool]:
    repo_id, _ = _repository_for_approval(graph, claimed)
    if repo_id is not None:
        link_suggestions.record_apply_target(db, claimed, "Repository", repo_id)
        return repo_id, False
    normalized_url = normalize_repo_url_query(claimed.get("repository_url"))
    if normalized_url is None:
        raise ValueError("Не удалось создать репозиторий: некорректный адрес репозитория.")
    repo_id, repo_name = _new_repository_id(graph, normalized_url)
    _prepare_node_creation(graph, db, claimed, "Repository", repo_id)
    props = {"url": normalized_url, **({"name": repo_name} if repo_name else {})}
    _create_node_checked(
        graph, "Repository", repo_id, props,
        uncertain_msg=(
            "Связь с Neo4j оборвалась при создании узла репозитория; "
            "проверьте и восстановите предложение после восстановления графа."
        ),
    )
    _record(
        undo=lambda: delete_node(graph, "Repository", repo_id),
        write=lambda: record_override(
            db, "Repository", repo_id, CREATE, actor=actor, note=note,
            applied_suggestion_id=str(claimed["_id"]),
        ),
    )
    return repo_id, True


def _apply_implements(
    graph,
    db,
    claimed: dict[str, Any],
    pub_id: str,
    *,
    actor: str,
    note: str,
) -> dict[str, Any]:
    repo_id, created_repo = _resolve_or_create_implementation_repository(graph, db, claimed, actor=actor, note=note)
    try:
        change = edit_implementation(graph, repo_id, pub_id, linked=True)
    except ImplementationWriteUncertain as error:
        raise _UncertainGraphState(
            "Neo4j не подтвердила добавление IMPLEMENTS и обновление полей публикации. "
            "Проверьте и восстановите предложение после восстановления графа."
        ) from error
    except (MutationError, Neo4jError, DriverError):
        if created_repo and not _compensate_created_node(graph, db, "Repository", repo_id):
            raise _UncertainGraphState(
                "Не удалось откатить созданный репозиторий после сбоя создания связи IMPLEMENTS."
            ) from None
        raise

    def undo() -> None:
        rollback_implementation(graph, repo_id, pub_id, change)
        if created_repo and not _compensate_created_node(graph, db, "Repository", repo_id):
            raise MutationError("не удалось завершить откат созданного репозитория")

    _record(
        undo=undo,
        write=lambda: record_relationship_override(
            db, "Repository", "IMPLEMENTS", "Publication", repo_id, pub_id,
            op=LINK, actor=actor, note=note, applied_suggestion_id=str(claimed["_id"]),
        ),
    )
    return {
        "action": "implements",
        "publication_id": pub_id,
        "repository_id": repo_id,
        "created_repository": created_repo,
        "created_edge": change.before.edge is None,
    }


def _apply_not_implements(
    graph,
    db,
    claimed: dict[str, Any],
    pub_id: str,
    *,
    actor: str,
    note: str,
) -> dict[str, Any]:
    repo_id, _ = _repository_for_approval(graph, claimed)
    if repo_id is None:
        return {"action": "noop_repo_absent", "publication_id": pub_id}
    link_suggestions.record_apply_target(db, claimed, "Repository", repo_id)
    try:
        change = edit_implementation(graph, repo_id, pub_id, linked=False)
    except ImplementationWriteUncertain as error:
        raise _UncertainGraphState(
            "Neo4j не подтвердила снятие IMPLEMENTS и обновление полей публикации. "
            "Проверьте и восстановите предложение после восстановления графа."
        ) from error
    snapshot = change.before.edge
    if snapshot is not None:
        snapshot = {name: value for name, value in snapshot.items() if name not in ("created_at", "updated_at")}
    _record(
        undo=lambda: rollback_implementation(graph, repo_id, pub_id, change),
        write=lambda: record_relationship_override(
            db, "Repository", "IMPLEMENTS", "Publication", repo_id, pub_id,
            op=DELETE, actor=actor, note=note, snapshot=snapshot,
            removed_urls=removed_code_urls(change.before.publication.get("code_url"),
                                           change.after.publication.get("code_url")),
            applied_suggestion_id=str(claimed["_id"]),
        ),
    )
    return {
        "action": "removed_implements" if snapshot is not None else "tombstoned_implements",
        "publication_id": pub_id,
        "repository_id": repo_id,
    }


def _apply_mentions(
    graph,
    db,
    claimed: dict[str, Any],
    pub_id: str,
    *,
    actor: str,
    note: str,
) -> dict[str, Any]:
    repo_id, repo_props = _repository_for_approval(graph, claimed)
    quote_text = claimed.get("quote")
    manual_quote = quote_text if isinstance(quote_text, str) else ""
    if repo_id is not None and repo_props is not None:
        repo_url = repo_props.get("url")
        if not isinstance(repo_url, str) or not repo_url:
            raise ValueError("У найденного репозитория не заполнено поле url для связи MENTIONS_LINK.")
        link_suggestions.record_apply_target(db, claimed, "Repository", repo_id)
        edge = _edge_exists(
            graph, "Publication", "MENTIONS_LINK", "Repository", pub_id, repo_url
        )
        previous_manual = edge.get("manual_evidence") if edge else None
        manual_values = list(previous_manual) if isinstance(previous_manual, list) else []
        value = manual_quote or ("" if not manual_values else None)
        if value is not None and value not in manual_values:
            manual_values.append(value)
        try:
            create_relationship(
                graph, "Publication", "MENTIONS_LINK", "Repository", pub_id, repo_url,
                {"manual_evidence": manual_values},
            )
        except DriverError as error:
            try:
                probed = _edge_exists(graph, "Publication", "MENTIONS_LINK", "Repository", pub_id, repo_url)
            except (MutationError, Neo4jError, DriverError):
                raise _UncertainGraphState(
                    "Связь с Neo4j оборвалась при добавлении MENTIONS_LINK; "
                    "проверьте и восстановите предложение после восстановления графа."
                ) from error
            if probed is None or probed.get("manual_evidence") != manual_values:
                raise
        def _undo_repository_mention() -> None:
            if edge is None:
                delete_relationship(graph, "Publication", "MENTIONS_LINK", "Repository", pub_id, repo_url)
            else:
                create_relationship(
                    graph, "Publication", "MENTIONS_LINK", "Repository", pub_id, repo_url,
                    {"manual_evidence": previous_manual if isinstance(previous_manual, list) else []},
                )

        _record(
            undo=_undo_repository_mention,
            write=lambda: record_relationship_override(
                db, "Publication", "MENTIONS_LINK", "Repository", pub_id, repo_url,
                mention_repository_id=repo_id, op=LINK, actor=actor, note=note, applied_suggestion_id=str(claimed["_id"]),
            ),
        )
        return {
            "action": "mentions_repository",
            "publication_id": pub_id,
            "repository_id": repo_id,
            "created_edge": edge is None,
        }

    normalized_url = normalize_repo_url_query(claimed.get("repository_url"))
    if normalized_url is None:
        raise ValueError("Не удалось создать кандидата: некорректный адрес репозитория.")
    host = urlsplit(normalized_url).hostname or ""
    cand_props = {"url": normalized_url, "host": host}
    created_candidate = False
    claimed_candidate = False
    if graph.fetch_node_properties("LinkCandidate", normalized_url) is None:
        _prepare_node_creation(graph, db, claimed, "LinkCandidate", normalized_url)
        _create_node_checked(
            graph,
            "LinkCandidate",
            normalized_url,
            cand_props,
            uncertain_msg=(
                "Связь с Neo4j оборвалась при создании узла LinkCandidate; "
                "проверьте и восстановите предложение после восстановления графа."
            ),
        )
        _record(
            undo=lambda: delete_node(graph, "LinkCandidate", normalized_url),
            write=lambda: record_override(
                db, "LinkCandidate", normalized_url, CREATE, cand_props, actor=actor, note=note,
                applied_suggestion_id=str(claimed["_id"]),
            ),
        )
        created_candidate = True
    else:
        existing_override = db[OVERRIDES].find_one(
            {"_id": override_id("LinkCandidate", normalized_url), "active": True}, {"op": 1},
        )
        if existing_override and existing_override["op"] == DELETE:
            raise ValueError("Для этого кандидата есть ручное удаление. Проверьте его перед одобрением.")
        link_suggestions.record_apply_target(db, claimed, "LinkCandidate", normalized_url)
        if existing_override is None:
            _record(
                undo=lambda: None,
                write=lambda: record_override(
                    db, "LinkCandidate", normalized_url, CREATE, cand_props, actor=actor, note=note,
                    applied_suggestion_id=str(claimed["_id"]),
                ),
            )
            claimed_candidate = True

    def _cleanup_candidate() -> bool:
        if created_candidate:
            return _compensate_created_node(graph, db, "LinkCandidate", normalized_url)
        if claimed_candidate:
            return _compensate_claimed_override(db, "LinkCandidate", normalized_url)
        return True

    try:
        edge = _edge_exists(
            graph, "Publication", "MENTIONS_LINK", "LinkCandidate", pub_id, normalized_url
        )
    except (MutationError, Neo4jError, DriverError):
        if not _cleanup_candidate():
            raise _UncertainGraphState(
                "Не удалось откатить LinkCandidate после сбоя проверки связи MENTIONS_LINK."
            ) from None
        raise
    previous_manual = edge.get("manual_evidence") if edge else None
    manual_values = list(previous_manual) if isinstance(previous_manual, list) else []
    value = manual_quote or ("" if not manual_values else None)
    if value is not None and value not in manual_values:
        manual_values.append(value)
    try:
        create_relationship(
            graph, "Publication", "MENTIONS_LINK", "LinkCandidate", pub_id, normalized_url,
            {"manual_evidence": manual_values},
        )
    except (MutationError, Neo4jError):
        if not _cleanup_candidate():
            raise _UncertainGraphState(
                "Не удалось откатить LinkCandidate после сбоя создания связи MENTIONS_LINK."
            ) from None
        raise
    except DriverError as error:
        try:
            probed = _edge_exists(
                graph, "Publication", "MENTIONS_LINK", "LinkCandidate", pub_id, normalized_url
            )
        except (MutationError, Neo4jError, DriverError):
            raise _UncertainGraphState(
                "Связь с Neo4j оборвалась при добавлении MENTIONS_LINK для кандидата; "
                "проверьте и восстановите предложение после восстановления графа."
            ) from error
        if probed is None or probed.get("manual_evidence") != manual_values:
            if not _cleanup_candidate():
                raise _UncertainGraphState(
                    "Связь MENTIONS_LINK не создалась, но откат LinkCandidate не завершился; "
                    "проверьте и восстановите предложение."
                ) from error
            raise

    def _undo_mentions_candidate() -> None:
        if edge is None:
            delete_relationship(graph, "Publication", "MENTIONS_LINK", "LinkCandidate", pub_id, normalized_url)
        else:
            create_relationship(
                graph, "Publication", "MENTIONS_LINK", "LinkCandidate", pub_id, normalized_url,
                {"manual_evidence": previous_manual if isinstance(previous_manual, list) else []},
            )
        if not _cleanup_candidate():
            raise MutationError("не удалось завершить откат LinkCandidate")

    _record(
        undo=_undo_mentions_candidate,
        write=lambda: record_relationship_override(
            db, "Publication", "MENTIONS_LINK", "LinkCandidate", pub_id, normalized_url,
            op=LINK, actor=actor, note=note, applied_suggestion_id=str(claimed["_id"]),
        ),
    )
    return {
        "action": "mentions_candidate",
        "publication_id": pub_id,
        "candidate_id": normalized_url,
        "created_candidate": created_candidate,
        "created_edge": edge is None,
    }


def _apply_full_text(
    graph,
    db,
    claimed: dict[str, Any],
    pub_id: str,
    pub_props: dict[str, Any],
    *,
    actor: str,
    note: str,
) -> dict[str, Any]:
    evidence_url = safe_evidence_url(claimed.get("evidence_url"))
    if evidence_url is None:
        raise ValueError("Некорректный URL полного текста.")
    previous = pub_props.get("pdf_urls")
    existing = [item for item in previous if isinstance(item, str)] if isinstance(previous, list) else []
    baseline = _pdf_approval_baseline(db, pub_id, pub_props, existing)
    generation = override_generation(db, "Publication", pub_id)
    if evidence_url in existing:
        _record(
            undo=lambda: None,
            write=lambda: record_override(
                db,
                "Publication",
                pub_id,
                SET,
                actor=actor,
                note=note,
                auto_value={"pdf_urls": baseline},
                graph_updated_at=pub_props.get("updated_at"),
                expected_generation=generation,
                append_fields={"pdf_urls": [evidence_url]},
                applied_suggestion_id=str(claimed["_id"]),
            ),
        )
        return {"action": "full_text_already_present", "publication_id": pub_id, "evidence_url": evidence_url}
    new_pdfs = [*existing, evidence_url]
    try:
        updated = update_node(
            graph,
            "Publication",
            pub_id,
            {"pdf_urls": new_pdfs},
            expected_updated_at=pub_props.get("updated_at"),
        )
    except DriverError as error:
        try:
            probed = read_node(graph, "Publication", pub_id)
        except (MutationError, Neo4jError, DriverError):
            raise _UncertainGraphState(
                "Связь с Neo4j оборвалась при добавлении ссылки PDF; "
                "проверьте и восстановите предложение после восстановления графа."
            ) from error
        probed_urls = probed.get("pdf_urls")
        if isinstance(probed_urls, list) and evidence_url in probed_urls:
            updated = probed
        else:
            raise
    _record(
        undo=lambda: update_node(
            graph,
            "Publication",
            pub_id,
            {"pdf_urls": previous},
            expected_updated_at=updated.get("updated_at"),
        ),
        write=lambda: record_override(
            db,
            "Publication",
            pub_id,
            SET,
            actor=actor,
            note=note,
            auto_value={"pdf_urls": baseline},
            graph_updated_at=updated.get("updated_at"),
            expected_generation=generation,
            append_fields={"pdf_urls": [evidence_url]},
            applied_suggestion_id=str(claimed["_id"]),
        ),
    )
    return {"action": "full_text_added", "publication_id": pub_id, "evidence_url": evidence_url}


def _pdf_approval_baseline(db, pub_id: str, props: dict[str, Any], existing: list[str]) -> list[str]:
    aliases = props.get("merged_ids") or []
    if not aliases or not existing:
        return existing
    decisions = active_pdf_decisions(db, {pub_id, *aliases})
    appended = {url for row in decisions for url in row["append_fields"]["pdf_urls"] if isinstance(url, str)}
    confirmed = {url for row in decisions for url in pdf_source_urls(row)}
    return [url for url in existing if url not in appended or url in confirmed]


def _has_suggestion_provenance(override_doc: dict[str, Any] | None, suggestion_id: str) -> bool:
    """Whether an override explicitly records this suggestion as its source."""
    ids = (override_doc or {}).get("applied_suggestion_ids")
    return isinstance(ids, list) and suggestion_id in ids


def _belongs_to_another_suggestion(override_doc: dict[str, Any] | None, suggestion_id: str) -> bool:
    """Whether modern provenance proves this override belongs to another suggestion."""
    ids = (override_doc or {}).get("applied_suggestion_ids")
    return isinstance(ids, list) and bool(ids) and suggestion_id not in ids


_Inspection = tuple[str, dict[str, Any] | str | None]
_Node = tuple[str, dict[str, Any]]


def _mention_links(
    db: Db, publication: _Node, label: str, target: str, repository: _Node | None = None,
) -> list[dict[str, Any]]:
    pub_id, pub_props = publication
    sources = [pub_id, *(pub_props.get("merged_ids") or ())]
    query = {
        "src_label": "Publication", "rel_type": "MENTIONS_LINK", "tgt_label": label,
        "src_id": {"$in": sources}, "active": True, "op": LINK,
    }
    if repository is None:
        return list(db[OVERRIDES].find({**query, "target_id": target}))
    repo_id, props = repository
    return list(db[OVERRIDES].find({**query, "$or": [
        {"mention_repository_id": {"$in": [repo_id, *(props.get("merged_ids") or ())]}},
        {"mention_repository_keys": {"$in": [target, repo_id, *(props.get("merged_ids") or ())]}},
        {"target_id": target, "mention_repository_keys": {"$exists": False},
         "mention_repository_id": {"$exists": False}},
    ]}))


def _mention_link_state(
    edge: dict[str, Any] | None, links: list[dict[str, Any]], suggestion: dict[str, Any],
) -> str:
    """Check the live edge, including its quote, against the recorded decisions."""
    sid = suggestion["_id"]
    if edge is None:
        return "partial" if links else "not_applied"
    quote_text = suggestion.get("quote")
    evidence = edge.get("manual_evidence") or []
    if any(_has_suggestion_provenance(link, sid) for link in links):
        return "applied" if evidence and (not quote_text or quote_text in evidence) else "partial"
    # The graph write can append a quote before MongoDB records the new source.
    foreign = links and all(_belongs_to_another_suggestion(link, sid) for link in links)
    if foreign and (not quote_text or quote_text not in evidence):
        return "not_applied"
    return "partial"


def _promoted_mention(graph, pub_id: str, url: str, suggestion: dict[str, Any]) -> dict[str, Any] | None:
    """Look for evidence transferred to a unique repository by candidate promotion."""
    repo_id, props, _ = _resolve_repository(graph, None, url)
    if not repo_id or not props or not props.get("url"):
        return None
    edge = _edge_exists(graph, "Publication", "MENTIONS_LINK", "Repository", pub_id, props["url"])
    if edge and (suggestion.get("quote") or "") in (edge.get("manual_evidence") or []):
        return edge
    return None


def _inspect_candidate(
    graph, db: Db, suggestion: dict[str, Any], publication: _Node, url: str,
) -> _Inspection:
    decision = db[OVERRIDES].find_one(
        {"_id": override_id("LinkCandidate", url), "active": True, "op": {"$ne": DELETE}}
    )
    links = _mention_links(db, publication, "LinkCandidate", url)
    edge = _edge_exists(graph, "Publication", "MENTIONS_LINK", "LinkCandidate", publication[0], url)
    if edge is None:
        edge = _promoted_mention(graph, publication[0], url, suggestion)
        if edge and not suggestion.get("quote"):
            return "partial", "Для перенесённой связи без цитаты нужно проверить источник вручную."
    state = _mention_link_state(edge, links, suggestion)
    if state == "applied" and decision:
        return "applied", {
            "action": "mentions_candidate",
            "publication_id": publication[0],
            "candidate_id": url,
            "created_candidate": _has_suggestion_provenance(decision, suggestion["_id"]),
            "created_edge": True,
        }
    if state == "not_applied" and not _has_suggestion_provenance(decision, suggestion["_id"]):
        return "not_applied", None
    return "partial", "Осталась незавершённая правка LinkCandidate. Проверьте карточку."


def _inspect_mentions(
    graph, db: Db, suggestion: dict[str, Any], publication: _Node,
) -> _Inspection:
    """An earlier candidate can still own the mention after a repository appears."""
    url = normalize_repo_url_query(suggestion.get("repository_url"))
    target = suggestion.get("apply_target") or {}
    candidate: _Inspection = ("not_applied", None)
    if url and target.get("label") != "Repository":
        candidate = _inspect_candidate(graph, db, suggestion, publication, url)
    if candidate[0] == "applied" or target.get("label") == "LinkCandidate":
        return candidate
    repo_id, props, ambiguous = _recovery_repository(graph, suggestion)
    if ambiguous:
        return "partial", "По этому адресу найдено несколько репозиториев в графе. Свяжите вручную."
    if repo_id is None or props is None:
        return candidate
    repo_url = props.get("url")
    if not isinstance(repo_url, str) or not repo_url:
        return "partial", "У репозитория не заполнено поле url. Проверьте связь MENTIONS_LINK."
    links = _mention_links(db, publication, "Repository", repo_url, (repo_id, props))
    edge = _edge_exists(graph, "Publication", "MENTIONS_LINK", "Repository", publication[0], repo_url)
    state = _mention_link_state(edge, links, suggestion)
    if state == "applied":
        return "applied", {
            "action": "mentions_repository",
            "publication_id": publication[0],
            "repository_id": repo_id,
            "created_edge": True,
        }
    if state == "partial":
        return "partial", "Осталась незавершённая правка MENTIONS_LINK. Проверьте карточку."
    return candidate


def _recovery_repository(
    graph, suggestion: dict[str, Any],
) -> tuple[str | None, dict[str, Any] | None, bool]:
    target = suggestion.get("apply_target") or {}
    repo_id = suggestion.get("repository_id")
    if target.get("label") == "Repository":
        repo_id = target["id"]
    result = _resolve_repository(graph, repo_id, suggestion.get("repository_url"))
    if repo_id and result[0] is None and graph.fetch_canonical_id("Repository", repo_id, require_unique=False):
        return None, None, True
    return result


def _implementation_override_for_recovery(
    db: Db,
    publication: tuple[str, dict[str, Any]],
    repository: tuple[str, dict[str, Any]],
    *,
    op: str,
    suggestion_id: str,
) -> dict[str, Any] | None:
    """Find the effective decision attributable to this suggestion, if present."""
    pub_id, pub_props = publication
    repo_id, repo_props = repository
    publications = {old: pub_id for old in pub_props.get("merged_ids") or () if old != pub_id}
    repositories = {old: repo_id for old in repo_props.get("merged_ids") or () if old != repo_id}
    overrides = list(db[OVERRIDES].find({
        "kind": "rel", "src_label": "Repository", "rel_type": "IMPLEMENTS", "tgt_label": "Publication",
        "active": True, "op": {"$in": [LINK, DELETE]},
        "src_id": {"$in": [repo_id, *repositories]}, "target_id": {"$in": [pub_id, *publications]},
    }))
    effective = [
        row for row in effective_implementation_overrides(overrides, repositories, publications) if row["op"] == op
    ]
    return next(
        (row for row in effective if _has_suggestion_provenance(row, suggestion_id)),
        effective[0] if effective else None,
    )


def _inspect_implementation(
    graph, db: Db, sid: str, pub: _Node, repository: _Node,
) -> _Inspection:
    pub_id = pub[0]
    repo_id, repo_props = repository
    edge = _edge_exists(graph, "Repository", "IMPLEMENTS", "Publication", repo_id, pub_id)
    rel_ov = _implementation_override_for_recovery(db, pub, (repo_id, repo_props), op=LINK, suggestion_id=sid)
    node_overrides = db[OVERRIDES].find(
        {
            "_id": {"$in": [
                override_id("Repository", candidate)
                for candidate in (repo_id, *(repo_props.get("merged_ids") or ()))
            ]},
            "active": True, "op": CREATE,
        }
    )
    created_by_this = any(_has_suggestion_provenance(row, sid) for row in node_overrides)
    if edge is not None and _has_suggestion_provenance(rel_ov, sid):
        change = edit_implementation(graph, repo_id, pub_id, linked=True, mutate_edge=False)
        if change.after.edge is None:
            return "partial", "Связь IMPLEMENTS изменилась во время восстановления."
        return (
            "applied",
            {
                "action": "implements",
                "publication_id": pub_id,
                "repository_id": repo_id,
                "created_repository": created_by_this,
                "created_edge": True,
            },
        )
    if _belongs_to_another_suggestion(rel_ov, sid) and edge is not None and not created_by_this:
        return "not_applied", None
    if edge is None and rel_ov is None and not created_by_this:
        return "not_applied", None
    return (
        "partial",
        "В графе или ручных решениях осталась незавершённая правка IMPLEMENTS; проверьте карточку.",
    )


def _inspect_removal(
    graph, db: Db, sid: str, pub: _Node, repository: _Node,
) -> _Inspection:
    pub_id = pub[0]
    repo_id, repo_props = repository
    edge = _edge_exists(graph, "Repository", "IMPLEMENTS", "Publication", repo_id, pub_id)
    del_ov = _implementation_override_for_recovery(db, pub, (repo_id, repo_props), op=DELETE, suggestion_id=sid)
    if edge is None and _has_suggestion_provenance(del_ov, sid):
        change = edit_implementation(graph, repo_id, pub_id, linked=False, mutate_edge=False)
        if change.after.edge is not None:
            return "partial", "Связь IMPLEMENTS изменилась во время восстановления."
        return (
            "applied",
            {"action": "removed_implements", "publication_id": pub_id, "repository_id": repo_id},
        )
    if _belongs_to_another_suggestion(del_ov, sid) and edge is None:
        return "not_applied", None
    if edge is not None and del_ov is None:
        return "not_applied", None
    return (
        "partial",
        "Состояние снятия IMPLEMENTS между графом и ручными решениями расходится; проверьте карточку.",
    )


def _inspect_pdf(db: Db, suggestion: dict[str, Any], pub: _Node) -> _Inspection:
    sid = suggestion["_id"]
    pub_id, pub_props = pub
    evidence_url = safe_evidence_url(suggestion.get("evidence_url"))
    if evidence_url is None:
        return "not_applied", None
    existing = pub_props.get("pdf_urls")
    pdf_list = [item for item in existing if isinstance(item, str)] if isinstance(existing, list) else []
    overrides = active_pdf_decisions(db, {pub_id, *(pub_props.get("merged_ids") or ())})
    matching = [row for row in overrides if evidence_url in row["append_fields"]["pdf_urls"]]
    if evidence_url in pdf_list and any(_has_suggestion_provenance(row, sid) for row in matching):
        return (
            "applied",
            {"action": "full_text_added", "publication_id": pub_id, "evidence_url": evidence_url},
        )
    owned = any(_has_suggestion_provenance(row, sid) for row in overrides)
    if (not owned and evidence_url in pdf_list and matching
            and all(_belongs_to_another_suggestion(row, sid) for row in matching)):
        return "not_applied", None
    if not owned and evidence_url not in pdf_list and not matching:
        return "not_applied", None
    return (
        "partial",
        "Состояние pdf_urls в графе и ручных решениях расходится; проверьте карточку публикации.",
    )


def _inspect_graph_effect(graph, db: Db, suggestion: dict[str, Any]) -> _Inspection:
    if not isinstance(suggestion.get("publication_id"), str) or not suggestion.get("proposed_relation"):
        return "partial", "Не удалось определить публикацию или тип предложения."
    pub = _resolve_publication(graph, suggestion["publication_id"])
    if pub is None:
        if graph.fetch_canonical_id("Publication", suggestion["publication_id"], require_unique=False):
            return "partial", "Нельзя однозначно определить публикацию после объединения. Проверьте карточку."
        return "not_applied", None
    relation = suggestion["proposed_relation"]
    if relation == link_suggestions.FULL_TEXT:
        return _inspect_pdf(db, suggestion, pub)
    if relation == link_suggestions.MENTIONS:
        return _inspect_mentions(graph, db, suggestion, pub)
    repo_id, repo_props, ambiguous = _recovery_repository(graph, suggestion)
    if ambiguous:
        return "partial", "По этому адресу найдено несколько репозиториев в графе. Проверьте связь вручную."
    if repo_id is None or repo_props is None:
        return "not_applied", None
    if relation == link_suggestions.IMPLEMENTS:
        return _inspect_implementation(graph, db, suggestion["_id"], pub, (repo_id, repo_props))
    if relation == link_suggestions.NOT_IMPLEMENTS:
        return _inspect_removal(graph, db, suggestion["_id"], pub, (repo_id, repo_props))
    return "partial", "Неизвестный тип предложения. Проверьте карточку."


def _inspect_applied_state(graph, db: Db, suggestion: dict[str, Any]) -> _Inspection:
    """Never release a claim while a decision or a possible node creation survives."""
    target = suggestion.get("apply_target") or {}
    outcome = _inspect_graph_effect(graph, db, suggestion)
    if outcome[0] == "applied" and target.get("creating"):
        effect = outcome[1]
        if not isinstance(effect, dict) or not (effect.get("created_repository") or effect.get("created_candidate")):
            return "partial", "Не найдено ручное решение о создании узла. Проверьте карточку."
    if outcome[0] != "not_applied":
        return outcome
    if db[OVERRIDES].find_one({"active": True, "applied_suggestion_ids": suggestion["_id"]}, {"_id": 1}):
        return "partial", "Осталось активное ручное решение по этому предложению. Проверьте карточку."
    if target.get("creating") and graph.fetch_node_properties(target["label"], target["id"]) is not None:
        return "partial", "Узел создан без подтверждённого ручного решения. Проверьте карточку."
    return outcome


def _locked_suggestion(suggestion_id: str, db: Db) -> Iterator[dict[str, Any]]:
    """Serialize approval and recovery with graph publication and decision withdrawal."""
    try:
        row = link_suggestions.get(db, suggestion_id)
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "такого предложения нет")
        is_pdf = row.get("proposed_relation") == link_suggestions.FULL_TEXT
        with held(db, GRAPH, best_effort_release=is_pdf):
            yield row
    except Busy:
        raise HTTPException(status.HTTP_409_CONFLICT, "Граф занят. Повторите операцию позже.") from None
    except PyMongoError as error:
        logger.warning("mongo failed while locking suggestion %s: %s", suggestion_id, error)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, MONGO_SILENT) from None


@router.post("/suggestions/{suggestion_id}/approve")
async def approve(
    suggestion_id: str,
    request: Request,
    user: Editor,
    db: Db,
    graph: Graph,
    _: CsrfChecked,
    __: StoresReady,
    current: Annotated[dict[str, Any], Depends(_locked_suggestion)],
):
    """Apply an agent suggestion to Neo4j and persist a surviving override/claim."""
    form = await request.form()
    note = str(form.get("note", "")).strip()[:500]
    tab = _tab(form.get("tab"), link_suggestions.PENDING)
    try:
        claimed = link_suggestions.claim_for_apply(db, suggestion_id, user.actor)
        latest = current if claimed is not None else (link_suggestions.get(db, suggestion_id) or current)
    except PyMongoError as error:
        logger.warning("mongo failed before applying suggestion %s: %s", suggestion_id, error)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, MONGO_SILENT) from None
    if claimed is None:
        if latest.get("status") == link_suggestions.APPLYING:
            return _redirect(
                tab,
                problem="Предложение в статусе обработки; при зависании используйте проверку и восстановление.",
            )
        return _redirect(tab, problem="Это предложение уже рассмотрено или обрабатывается.")

    token = claimed["apply_token"]
    override_note = f"предложение {suggestion_id}: {note}" if note else f"предложение {suggestion_id}"
    try:
        pub = _resolve_publication(graph, claimed["publication_id"])
        if pub is None:
            _safe_release_claim(db, suggestion_id, token)
            return _redirect(tab, problem="Публикация не найдена в графе.")
        pub_id, pub_props = pub
        relation = claimed["proposed_relation"]
        if relation == link_suggestions.IMPLEMENTS:
            effect = _apply_implements(graph, db, claimed, pub_id, actor=user.actor, note=override_note)
        elif relation == link_suggestions.NOT_IMPLEMENTS:
            effect = _apply_not_implements(graph, db, claimed, pub_id, actor=user.actor, note=override_note)
        elif relation == link_suggestions.MENTIONS:
            effect = _apply_mentions(graph, db, claimed, pub_id, actor=user.actor, note=override_note)
        elif relation == link_suggestions.FULL_TEXT:
            effect = _apply_full_text(
                graph, db, claimed, pub_id, pub_props, actor=user.actor, note=override_note
            )
        else:
            raise ValueError(f"Неизвестный тип предложения: {relation}")
    except _UncertainGraphState as error:
        _safe_mark_needs_recovery(db, suggestion_id, token, reason=str(error))
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(error)) from None
    except (ValueError, link_suggestions.SuggestionError) as error:
        _safe_release_claim(db, suggestion_id, token)
        return _redirect(tab, problem=str(error))
    except VersionConflict:
        _safe_release_claim(db, suggestion_id, token)
        return _redirect(tab, problem="Публикация обновилась параллельно. Повторите одобрение.")
    except MutationError as error:
        _safe_release_claim(db, suggestion_id, token)
        return _redirect(tab, problem=f"Не удалось применить изменение в графе: {error}")
    except (ServiceUnavailable, AuthError, DriverError) as error:
        _safe_release_claim(db, suggestion_id, token)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            f"Граф Neo4j недоступен; изменение не применено ({error}).",
        ) from None
    except Neo4jError as error:
        _safe_release_claim(db, suggestion_id, token)
        return _redirect(
            tab,
            problem=f"Ошибка Neo4j при применении: {error.code or type(error).__name__}",
        )
    except PyMongoError as error:
        logger.warning("mongo failed while preparing suggestion %s: %s", suggestion_id, error)
        _safe_release_claim(db, suggestion_id, token)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, MONGO_SILENT) from None
    except HTTPException as exc:
        detail = str(exc.detail)
        if "не откатывали" in detail or "не откатилась" in detail:
            _safe_mark_needs_recovery(db, suggestion_id, token, reason=detail)
        else:
            _safe_release_claim(db, suggestion_id, token)
        raise

    try:
        completed = link_suggestions.complete_approval(
            db,
            suggestion_id,
            token,
            actor=user.actor,
            note=note,
            applied_effect=effect,
        )
    except PyMongoError as error:
        logger.exception("mongo failed completing approval of %s after graph commit: %s", suggestion_id, error)
        msg = (
            "Изменение записано в граф и ручные решения, но статус предложения в MongoDB не обновился; "
            "восстановите статус на странице предложений после восстановления соединения."
        )
        _safe_mark_needs_recovery(db, suggestion_id, token, reason=msg)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, msg) from None
    if completed is None:
        logger.warning("%s applied suggestion %s, but claim token expired before completion", user.actor, suggestion_id)
        return _redirect(
            tab,
            problem=(
                "Изменение применено в граф, но срок блокировки предложения истёк; "
                "обновите страницу и проверьте статус."
            ),
        )
    logger.info("%s approved suggestion %s (%s)", user.actor, suggestion_id, effect.get("action"))
    return _redirect(tab, done="approved")


@router.post("/suggestions/{suggestion_id}/recover")
async def recover(
    suggestion_id: str,
    request: Request,
    user: Editor,
    db: Db,
    graph: Graph,
    _: CsrfChecked,
    __: StoresReady,
    previous: Annotated[dict[str, Any], Depends(_locked_suggestion)],
):
    """Reconcile a stuck `applying` suggestion against Neo4j and `graph_overrides`."""
    form = await request.form()
    note = str(form.get("note", "")).strip()[:500]
    tab = _tab(form.get("tab"), link_suggestions.PENDING)
    try:
        prev_reason = _safe_str(previous.get("recovery_reason")) or ""
        claimed = link_suggestions.claim_for_recovery(db, suggestion_id, user.actor)
    except PyMongoError as error:
        logger.warning("mongo failed before recovering suggestion %s: %s", suggestion_id, error)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, MONGO_SILENT) from None
    if claimed is None:
        return _redirect(
            tab,
            problem="Восстановление сейчас недоступно: предложение уже завершено или ещё активно обрабатывается.",
        )

    token = claimed["apply_token"]
    try:
        state, detail = _inspect_applied_state(graph, db, claimed)
    except MutationError as error:
        _safe_mark_needs_recovery(db, suggestion_id, token, reason=prev_reason)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            f"Neo4j не подтвердила состояние реализации. Повторите восстановление ({error}).",
        ) from None
    except (ServiceUnavailable, AuthError, DriverError, Neo4jError) as error:
        _safe_mark_needs_recovery(db, suggestion_id, token, reason=prev_reason)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            f"Граф Neo4j недоступен; проверить состояние предложения не удалось ({error}).",
        ) from None
    except PyMongoError as error:
        logger.warning("mongo failed while inspecting suggestion %s: %s", suggestion_id, error)
        _safe_mark_needs_recovery(db, suggestion_id, token, reason=prev_reason)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, MONGO_SILENT) from None

    try:
        if state == "applied":
            completed = link_suggestions.complete_approval(
                db,
                suggestion_id,
                token,
                actor=user.actor,
                note=note or "восстановлено после сбоя",
                applied_effect=detail if isinstance(detail, dict) else {},
            )
            if completed is None:
                return _redirect(tab, problem="Предложение обновилось параллельно; обновите страницу.")
            logger.info("%s recovered suggestion %s as approved", user.actor, suggestion_id)
            return _redirect(tab, done="recovered_approved")
        if state == "not_applied":
            if not link_suggestions.release_claim(db, suggestion_id, token):
                return _redirect(tab, problem="Предложение обновилось параллельно; обновите страницу.")
            logger.info("%s recovered suggestion %s back to pending", user.actor, suggestion_id)
            return _redirect(tab, done="recovered_pending")
        diag = str(detail or "Состояние в графе частично применено; проверьте и разберите вручную.")
        link_suggestions.mark_needs_recovery(db, suggestion_id, token, reason=diag)
        return _redirect(tab, problem=diag)
    except PyMongoError as error:
        logger.warning("mongo failed while finalizing recovery for %s: %s", suggestion_id, error)
        _safe_mark_needs_recovery(db, suggestion_id, token, reason=prev_reason)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, MONGO_SILENT) from None


@router.post("/suggestions/{suggestion_id}/reject")
async def reject(
    suggestion_id: str,
    request: Request,
    user: Editor,
    db: Db,
    _: CsrfChecked,
    __: StoresReady,
):
    """Reject a pending suggestion without touching Neo4j or graph_overrides."""
    form = await request.form()
    note = str(form.get("note", "")).strip()[:500]
    tab = _tab(form.get("tab"), link_suggestions.PENDING)
    try:
        current = link_suggestions.get(db, suggestion_id)
        if current is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "такого предложения нет")
        updated = link_suggestions.reject(db, suggestion_id, actor=user.actor, note=note)
        latest = current if updated is not None else (link_suggestions.get(db, suggestion_id) or current)
    except PyMongoError as error:
        logger.warning("mongo failed while rejecting suggestion %s: %s", suggestion_id, error)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, MONGO_SILENT) from None
    if updated is None:
        if latest.get("status") == link_suggestions.APPLYING:
            return _redirect(
                tab,
                problem=(
                    "Предложение находится в статусе обработки; отклонить напрямую нельзя — "
                    "сначала проверьте и восстановите статус."
                ),
            )
        return _redirect(tab, problem="Это предложение уже рассмотрено или обрабатывается.")
    logger.info("%s rejected suggestion %s", user.actor, suggestion_id)
    return _redirect(tab, done="rejected")
