"""Node screens: search, one node's page, editing it, removing it.

Every write repeats what `pauk admin node set|delete` does, in the same order:
the graph write goes first because it can be refused, and the decision is
recorded only after it succeeds, so a rejected edit is never reapplied by the
next publish.

Nothing here talks to the driver directly. Labels and field names are
interpolated into Cypher, so they come only from the whitelists in
`pauk.graph.mutations`, never from the request.
"""

from __future__ import annotations

import json
import logging
from contextlib import suppress
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse

from pauk.admin import decisions, feed, source
from pauk.admin.deps import (
    CsrfChecked,
    CurrentUser,
    Db,
    Editor,
    Graph,
    Session,
    StoresReady,
    safe_path,
    templates,
)
from pauk.graph.mutations import (
    LIST_ORDER,
    NODE_FIELDS,
    NODE_LIST_FIELDS,
    NODE_SCALAR_FIELDS,
    RELATIONSHIPS,
    RESERVED_FIELDS,
    SEARCH_FIELDS,
    SEARCH_LIMIT,
    MutationError,
    NotFound,
    VersionConflict,
    columns,
    create_node,
    create_relationship,
    delete_node,
    delete_relationship,
    field_values_equal,
    folded_into,
    node_relationships,
    normalize_fields,
    read_node,
    read_relationship,
    restore_node,
    search_nodes,
    snapshot_fields,
    snapshot_relationships,
    update_node,
)
from pauk.graph.overrides import (
    CREATE,
    IMPLEMENTATION_RELATIONSHIP,
    LINK,
    VERSION_RELATIONSHIP,
    deactivate_override,
    mention_repository_id,
    original_node_fields,
    override_generation,
    record_override,
    record_relationship_override,
    save_implementation_edit,
)
from pauk.graph.version_repair import try_apply_version_override_locked, version_mutation_lock
from pauk.jobs.locks import Busy

logger = logging.getLogger("pauk.admin")

router = APIRouter()

_record = decisions.record_change


def _worded(relationships: list[dict], label: str) -> list[dict]:
    """Add the human phrase for each edge, read from this node's side."""
    for rel in relationships:
        other = rel["labels"][0]
        triple = (label, rel["type"], other) if rel["outgoing"] else (other, rel["type"], label)
        forward, backward = LINK_WORDS.get(triple, (rel["type"], rel["type"]))
        rel["words"] = forward if rel["outgoing"] else backward
    return relationships


def _parse_new_value(raw: str):
    """Parse a new non-list field using the CLI's JSON-first rule."""
    text = raw.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return text


def _node_url(label: str, node_id: str, query: str = "") -> str:
    """The panel's address for one node.

    A LinkCandidate id is a URL and may hold "?" and "#", which are escaped.
    Slashes stay, since the routes match the id with `{node_id:path}`.
    """
    address = f"/nodes/{label}/{quote(node_id, safe='/')}"
    return f"{address}?{query}" if query else address


def _known_label(label: str) -> str:
    """Reject an unknown label with 404 rather than let it reach Cypher."""
    if label not in NODE_FIELDS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"unknown label: {label}")
    return label


def _parse_value(raw: str, current: object = None):
    """Parse remaining form fields using their stored types; blank clears."""
    text = raw.strip()
    if not text:
        return None
    if isinstance(current, bool):
        # Before int: a bool is an int in Python, and True would become 1.
        return text.lower() in ("true", "1", "да", "yes", "on")
    if isinstance(current, int):
        try:
            return int(text)
        except ValueError:
            return text
    if isinstance(current, float):
        try:
            return float(text)
        except ValueError:
            return text
    if isinstance(current, (list, dict)):
        try:
            parsed = json.loads(text)
        except ValueError:
            return text
        return parsed if isinstance(parsed, type(current)) else text
    return text


def _form_fields(label: str, form, current: dict | None = None) -> dict:
    """Parse submitted fields, leaving untouched invalid legacy values out."""
    fields = {}
    for name in NODE_FIELDS[label]:
        if name not in form:
            continue
        raw = str(form[name])
        if name in NODE_SCALAR_FIELDS[label]:
            if current is None and not raw.strip():
                continue
            if current is not None and raw == _displayed_value(current.get(name)):
                continue
            fields[name] = raw
        elif name in NODE_LIST_FIELDS[label]:
            if name == "github_accounts" and current is None and not raw.strip():
                continue
            if current is not None and raw == _displayed_value(previous := current.get(name)):
                if name == "github_accounts":
                    continue
                try:
                    normalize_fields(label, {name: previous})
                except MutationError:
                    continue
            fields[name] = raw
        else:
            fields[name] = (_parse_new_value(raw) if current is None
                            else _parse_value(raw, current.get(name)))
    return normalize_fields(label, fields, scalar_text=True, current=current)


def _displayed_value(value: object) -> str:
    """Match the form's text so untouched legacy fields can be left alone."""
    if value is None:
        return ""
    if isinstance(value, (list, dict)):
        return str(templates.env.call_filter("tojson", value))
    return str(value)


def _field_hints(label: str) -> dict[str, str]:
    hints = {name: ("Одно значение или JSON-список строк." if item_type is str
                    else "JSON-объект или список объектов.")
             for name, item_type in NODE_LIST_FIELDS[label].items()}
    if "code_url" in hints:
        hints["code_url"] = "Одна ссылка или JSON-список ссылок."
    if "github_accounts" in hints:
        hints["github_accounts"] = "Один логин или JSON-список логинов. Первый логин считается основным."
    return hints


@router.get("/nodes/{label}", response_class=HTMLResponse)
def search(request: Request, label: str, user: CurrentUser, session: Session,
           graph: Graph, q: str = "", page: int = 1):
    """Nodes of one label, a page at a time.

    Whether a next page exists is a separate one-row query: the page cap lives
    in the mutation layer, so fetching one extra row would be clipped.
    """
    _known_label(label)
    page = max(page, 1)
    rows = search_nodes(graph, label, q, SEARCH_LIMIT, skip=(page - 1) * SEARCH_LIMIT)
    more = bool(rows) and bool(search_nodes(graph, label, q, 1, skip=page * SEARCH_LIMIT))
    return templates.TemplateResponse(request, "search.html", {
        "user": user, "csrf": session["csrf"], "label": label, "query": q,
        "rows": rows[:SEARCH_LIMIT], "limit": SEARCH_LIMIT, "page": page, "more": more,
        "fields": columns(label), "searched": SEARCH_FIELDS[label],
        "order": LIST_ORDER.get(label), "labels": sorted(NODE_FIELDS)})


@router.get("/nodes/{label}/new", response_class=HTMLResponse)
def create_form(request: Request, label: str, user: Editor, session: Session):
    """The form for a node the pipeline does not know about.

    Declared before the node page, or `/nodes/Person/new` would match it as a
    node with id "new".
    """
    _known_label(label)
    return templates.TemplateResponse(request, "create.html", {
        "user": user, "csrf": session["csrf"], "label": label,
        "editable": sorted(NODE_FIELDS[label]), "labels": sorted(NODE_FIELDS),
        "field_hints": _field_hints(label)})


@router.post("/nodes/{label}/new")
async def create(request: Request, label: str, user: Editor,
                 db: Db, graph: Graph, _: CsrfChecked, __: StoresReady):
    """Add a node by hand.

    A creation claim keeps a prune from removing the node and replaces any
    earlier deletion decision in the same atomic write.
    """
    _known_label(label)
    form = await request.form()
    node_id = str(form.get("id", "")).strip()
    if not node_id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "the node needs an id")
    # Such a node would list in the search and answer 404 on its own link.
    if any(character < " " or character == "\x7f" for character in node_id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            "the id cannot hold line breaks or control characters")
    try:
        fields = {name: value for name, value in _form_fields(label, form).items() if value is not None}
        create_node(graph, label, node_id, fields)
    except MutationError as error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error)) from None
    decisions.record_change(undo=lambda: delete_node(graph, label, node_id),
            write=lambda: record_override(db, label, node_id, CREATE, fields, actor=user.actor))
    logger.info("%s created %s %s", user.actor, label, node_id)
    return RedirectResponse(_node_url(label, node_id, "created=1"),
                            status_code=status.HTTP_303_SEE_OTHER)


@router.post("/nodes/{label}/restore/{node_id:path}")
async def restore(request: Request, label: str, node_id: str, user: Editor,
                  db: Db, graph: Graph, _: CsrfChecked, __: StoresReady):
    """Put a deleted node back as it was, from the snapshot on its decision.

    The tombstone goes with it, or the next publish would delete the node again.
    """
    _known_label(label)
    fields = decisions.deleted_fields(db, label, node_id)
    if not fields:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            "не сохранилось данных, чтобы восстановить эту запись")
    form = await request.form()
    version = decisions.decision_version(db, label, node_id)
    if "seen_write" not in form or str(form["seen_write"]) != version:
        raise HTTPException(status.HTTP_409_CONFLICT, "Решение изменилось. Обновите страницу перед восстановлением.")
    try:
        restore_node(graph, label, node_id, snapshot_fields(label, fields))
    except MutationError as error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error)) from None
    decisions.record_change(undo=lambda: delete_node(graph, label, node_id),
                            write=lambda: deactivate_override(db, label, node_id, only_op="delete",
                                                              expected_write_id=version))
    logger.info("%s restored %s %s", user.actor, label, node_id)
    return RedirectResponse(_node_url(label, node_id, "restored=1"),
                            status_code=status.HTTP_303_SEE_OTHER)


@router.get("/nodes/{label}/{node_id:path}", response_class=HTMLResponse)
def show(request: Request, label: str, node_id: str, user: CurrentUser,
         session: Session, graph: Graph, db: Db, folded: str = "", back: str = ""):
    _known_label(label)
    try:
        props = read_node(graph, label, node_id)
    except NotFound:
        # A folded id has no node of its own; send the reader to the survivor.
        survivor = folded_into(graph, label, node_id)
        if survivor:
            # An id can be a URL of its own: escape it whole for the query.
            query = f"folded={quote(node_id, safe='')}"
            if back:
                query += f"&back={quote(back, safe='')}"
            return RedirectResponse(_node_url(label, survivor, query),
                                    status_code=status.HTTP_303_SEE_OTHER)
        # Feed links outlive their nodes: answer "what happened to it", not 404.
        gone = feed.history(db, label, node_id, limit=20)
        # Restoring reads the snapshot on the decision, not the feed.
        restorable = decisions.deleted_fields(db, label, node_id)
        return templates.TemplateResponse(request, "gone.html", {
            "user": user, "csrf": session["csrf"], "label": label, "node_id": node_id,
            "history": gone, "restorable": restorable,
            "decision_version": decisions.decision_version(db, label, node_id),
            "labels": sorted(NODE_FIELDS)},
            status_code=status.HTTP_404_NOT_FOUND)
    editable = sorted(NODE_FIELDS[label])
    return templates.TemplateResponse(request, "node.html", {
        "user": user, "csrf": session["csrf"], "label": label, "node_id": node_id,
        "props": props, "editable": editable, "reserved": sorted(RESERVED_FIELDS),
        "field_hints": _field_hints(label),
        # Only an id this record really swallowed: the value comes from the URL.
        "folded": folded if folded in (props.get("merged_ids") or []) else "",
        # Where the reader came from, when that was not the search.
        "back": safe_path(back, default="") if back else "",
        "relationships": _worded(node_relationships(graph, label, node_id), label),
        "history": feed.history(db, label, node_id, limit=10),
        "source_history": source.history(db, label, node_id),
        "source_versions": source.count(db, label, node_id),
        "links": _links_for(label), "labels": sorted(NODE_FIELDS)})


@router.post("/nodes/{label}/delete/{node_id:path}")
async def remove(request: Request, label: str, node_id: str, user: Editor,
                 db: Db, graph: Graph, _: CsrfChecked, __: StoresReady):
    """Remove a node and tombstone it, so publishing does not bring it back."""
    _known_label(label)
    form = await request.form()
    cascade = bool(form.get("cascade"))
    try:
        # Snapshot first: after the delete there is nothing left to read.
        snapshot = read_node(graph, label, node_id)
        kept = snapshot_fields(label, snapshot)
        relationships = snapshot_relationships(graph, label, node_id, snapshot) if cascade else []
        delete_node(graph, label, node_id, cascade=cascade)

        def undo():
            restore_node(graph, label, node_id, kept)
            for relationship in relationships:
                create_relationship(graph, **relationship)

        # Without the tombstone the next publish brings the record back.
        decisions.record_change(undo=undo,
                write=lambda: record_override(
                    db, label, node_id, "delete", actor=user.actor,
                    note=str(form.get("note", "")).strip(), snapshot=kept))
    except MutationError as error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error)) from None
    logger.info("%s deleted %s %s", user.actor, label, node_id)
    return RedirectResponse(f"/nodes/{label}?deleted={quote(node_id, safe='')}",
                            status_code=status.HTTP_303_SEE_OTHER)


def _links_for(label: str) -> dict[str, list[dict]]:
    """The relationships this label is allowed to have, split by direction.

    Read off `RELATIONSHIPS`. The match property travels with each one, since a
    Repository is matched by `url` and a GitHubProfile by `login`, not by id.
    """
    outgoing, incoming = [], []
    for (src_label, rel_type, tgt_label), match_prop in sorted(RELATIONSHIPS.items()):
        forward, backward = LINK_WORDS.get((src_label, rel_type, tgt_label), (rel_type, rel_type))
        entry = {"src_label": src_label, "rel_type": rel_type, "tgt_label": tgt_label,
                 "match_prop": match_prop, "forward": forward, "backward": backward,
                 "key": f"{src_label}|{rel_type}|{tgt_label}"}
        if src_label == label:
            outgoing.append(entry)
        if tgt_label == label:
            # The source is what gets typed here, and it is addressed by id.
            incoming.append({**entry, "match_prop": "id"})
    return {"outgoing": outgoing, "incoming": incoming}


def _triple(raw: str) -> tuple[str, str, str]:
    """Split the form's `Label|TYPE|Label` into a triple.

    Only the shape is checked; `validate_relationship` owns the whitelist.
    """
    parts = raw.split("|")
    if len(parts) != 3:
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            f"expected Label|TYPE|Label, got {raw!r}")
    return parts[0], parts[1], parts[2]


def _relationship_choice(label: str, raw: str) -> tuple[str, str, str, bool]:
    """Read the card's side of a relationship, including older unambiguous forms."""
    direction, _, triple = raw.partition("|")
    if direction in ("outgoing", "incoming"):
        src_label, rel_type, tgt_label = _triple(triple)
        outgoing = direction == "outgoing"
    else:
        src_label, rel_type, tgt_label = _triple(raw)
        if src_label == tgt_label == label:
            raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                "В старой форме не указано направление связи. Откройте карточку заново.")
        outgoing = src_label == label
    if label != (src_label if outgoing else tgt_label):
        raise HTTPException(status.HTTP_400_BAD_REQUEST,
                            "Выбранная сторона связи не относится к этой карточке.")
    return src_label, rel_type, tgt_label, outgoing


# How each link reads in Russian: leaving the node, then entering it.
LINK_WORDS = {
    ("Department", "PART_OF", "Department"): ("входит в подразделение", "включает подразделение"),
    ("Department", "PART_OF", "Organization"): ("входит в организацию", "включает подразделение"),
    ("Person", "AUTHORED", "Publication"): ("написал публикацию", "написана автором"),
    ("Person", "BELONGS_TO", "Department"): ("работает в подразделении", "здесь работает"),
    ("Person", "CONTRIBUTED_TO", "Repository"): ("участвовал в разработке", "в разработке участвовал"),
    ("Publication", "IS_VERSION", "Publication"): ("версия публикации", "у публикации есть версия"),
    ("Publication", "MENTIONS_LINK", "LinkCandidate"): ("ссылается на адрес", "упомянут в публикации"),
    ("Publication", "MENTIONS_LINK", "Repository"): ("ссылается на репозиторий", "упомянут в публикации"),
    ("Publication", "PRODUCED_BY", "Department"): ("сделана в подразделении", "здесь сделана публикация"),
    ("Repository", "DEVELOPED_BY", "Department"): ("разработан в подразделении", "здесь разработан репозиторий"),
    ("Repository", "IMPLEMENTS", "Publication"): ("реализует публикацию", "реализована в репозитории"),
    ("Repository", "OWNED_BY", "GitHubProfile"): ("принадлежит аккаунту", "владеет репозиторием"),
}

_FIELD_HINTS = {"url": "адрес репозитория целиком", "login": "логин аккаунта на GitHub"}


def _hint(match_prop: str) -> str:
    return _FIELD_HINTS.get(match_prop, f"значение поля {match_prop}")


def _link_failed(label: str, node_id: str, message: str) -> RedirectResponse:
    """Back to the node page with the reason, instead of a bare 400."""
    return RedirectResponse(_node_url(label, node_id, f"error={quote(message, safe='')}"),
                            status_code=status.HTTP_303_SEE_OTHER)


@router.post("/nodes/{label}/rel/add/{node_id:path}")
async def link(request: Request, label: str, node_id: str, user: Editor,
               db: Db, graph: Graph, _: CsrfChecked, __: StoresReady):
    """Connect this node to another one.

    Recorded as a decision, though nothing reapplies it: publishing leaves an
    edge it has no row for alone. A prune would otherwise remove it, since it
    cannot tell a hand-added edge from one the pipeline stopped making.
    """
    _known_label(label)
    form = await request.form()
    choice = _relationship_choice(label, str(form.get("triple", "")))
    try:
        with version_mutation_lock(db, choice[:3]):
            return _link_locked(label, node_id, user, db, graph, form, choice)
    except Busy:
        raise HTTPException(status.HTTP_409_CONFLICT, "Граф занят; повторите изменение связи позже.") from None


def _link_locked(label, node_id, user, db, graph, form, choice):
    """Persist a link while the version writer lock, if needed, is held."""
    src_label, rel_type, tgt_label, outgoing = choice
    other = str(form.get("other_id", "")).strip()
    if not other:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "the other end is empty")

    match_prop = RELATIONSHIPS.get((src_label, rel_type, tgt_label))
    if match_prop is None:
        return _link_failed(label, node_id,
                            f"Граф не знает связи ({src_label})-[:{rel_type}]->({tgt_label}).")
    existing_link = False
    try:
        if outgoing:
            src_id, tgt_id, other_label, wanted = node_id, other, tgt_label, match_prop
        else:
            # This node is the target, and a target is matched by match_prop.
            src_id, other_label, wanted = other, src_label, "id"
            tgt_id = node_id if match_prop == "id" else read_node(graph, label, node_id).get(match_prop)
            if not tgt_id:
                return _link_failed(
                    label, node_id,
                    f"У этого узла не заполнено поле {match_prop}, а связь ищет по нему. "
                    f"Заполните {match_prop} и повторите.")
        if (src_label, rel_type, tgt_label) == IMPLEMENTATION_RELATIONSHIP:
            save_implementation_edit(
                graph, db, src_id, tgt_id, linked=True, actor=user.actor, persist=decisions.record_change,
            )
            return RedirectResponse(_node_url(label, node_id, "linked=1"), status_code=status.HTTP_303_SEE_OTHER)
        repo_id = mention_repository_id(graph, choice[:3], tgt_id)
        if (src_label, rel_type, tgt_label) == VERSION_RELATIONSHIP or repo_id:
            with suppress(NotFound):
                read_relationship(graph, src_label, rel_type, tgt_label, src_id, tgt_id)
                existing_link = True
        create_relationship(graph, src_label, rel_type, tgt_label, src_id, tgt_id)
    except NotFound:
        # Usually an id pasted where the link matches on a url or a login.
        return _link_failed(
            label, node_id,
            f"{other_label} с {wanted} = «{other}» в графе нет. "
            f"Эта связь ищет вторую сторону по полю {wanted}"
            + (f", а не по идентификатору – впишите {_hint(wanted)}."
               if wanted != "id" else ". Проверьте идентификатор."))
    except MutationError as error:
        return _link_failed(label, node_id, str(error))
    # Claimed so a prune tells it from an edge the pipeline stopped making.
    decisions.record_change(undo=lambda: None if existing_link else delete_relationship(
                graph, src_label, rel_type, tgt_label, src_id, tgt_id),
            write=lambda: record_relationship_override(
                db, src_label, rel_type, tgt_label, src_id, tgt_id,
                op=LINK, actor=user.actor, mention_repository_id=repo_id))
    logger.info("%s linked (%s %s)-[:%s]->(%s %s)",
                user.actor, src_label, src_id, rel_type, tgt_label, tgt_id)
    pending = ((src_label, rel_type, tgt_label) == VERSION_RELATIONSHIP
               and try_apply_version_override_locked(graph, db, src_id, tgt_id))
    return RedirectResponse(_node_url(label, node_id, "linked=1" + ("&version_pending=1" if pending else "")),
                            status_code=status.HTTP_303_SEE_OTHER)


def _self_match_value(graph, label: str, node_id: str, match_prop: str) -> str:
    """This node's own value for the property an incoming edge is stored against.

    Raises:
        HTTPException: 400 when the field is empty and the edge cannot be named.
    """
    value = read_node(graph, label, node_id).get(match_prop)
    if not value:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"у этого узла не заполнено поле {match_prop}, а связь хранится по нему")
    return str(value)


@router.post("/nodes/{label}/rel/delete/{node_id:path}")
async def unlink(request: Request, label: str, node_id: str, user: Editor,
                 db: Db, graph: Graph, _: CsrfChecked, __: StoresReady):
    """Disconnect two nodes and remember it, so a publish cannot relink them.

    The edge comes from a prepared row and `MERGE` would recreate it, so the
    loader skips tombstoned ones.
    """
    _known_label(label)
    form = await request.form()
    choice = _relationship_choice(label, str(form.get("triple", "")))
    try:
        with version_mutation_lock(db, choice[:3]):
            return _unlink_locked(label, node_id, user, db, graph, form, choice)
    except Busy:
        raise HTTPException(status.HTTP_409_CONFLICT, "Граф занят; повторите изменение связи позже.") from None


def _unlink_locked(label, node_id, user, db, graph, form, choice):
    """Keep deletion snapshots and their compensation inside the same version lock."""
    src_label, rel_type, tgt_label, outgoing = choice
    other = str(form.get("other_id", "")).strip()
    # As in the link form: a target is addressed by match_prop, not always by id.
    match_prop = RELATIONSHIPS.get((src_label, rel_type, tgt_label), "id")
    if outgoing:
        src_id, tgt_id = node_id, other
    else:
        src_id = other
        tgt_id = node_id if match_prop == "id" else _self_match_value(graph, label, node_id, match_prop)
    try:
        if (src_label, rel_type, tgt_label) == IMPLEMENTATION_RELATIONSHIP:
            save_implementation_edit(
                graph, db, src_id, tgt_id, linked=False, actor=user.actor,
                note=str(form.get("note", "")).strip(), persist=decisions.record_change, require_existing=True,
            )
            return RedirectResponse(_node_url(label, node_id, "unlinked=1"), status_code=status.HTTP_303_SEE_OTHER)
        repo_id = mention_repository_id(graph, choice[:3], tgt_id)
        snapshot = read_relationship(graph, src_label, rel_type, tgt_label, src_id, tgt_id)
        removed = delete_relationship(graph, src_label, rel_type, tgt_label, src_id, tgt_id)
        if not removed:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "there is no such link")
        decisions.record_change(
            undo=lambda: create_relationship(graph, src_label, rel_type, tgt_label,
                                             src_id, tgt_id, snapshot),
            write=lambda: record_relationship_override(
                db, src_label, rel_type, tgt_label, src_id, tgt_id,
                actor=user.actor, note=str(form.get("note", "")).strip(), snapshot=snapshot,
                mention_repository_id=repo_id))
    except NotFound as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(error)) from None
    except MutationError as error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error)) from None
    logger.info("%s unlinked (%s %s)-[:%s]->(%s %s)",
                user.actor, src_label, src_id, rel_type, tgt_label, tgt_id)
    pending = ((src_label, rel_type, tgt_label) == VERSION_RELATIONSHIP
               and try_apply_version_override_locked(graph, db, src_id, tgt_id))
    return RedirectResponse(_node_url(label, node_id, "unlinked=1" + ("&version_pending=1" if pending else "")),
                            status_code=status.HTTP_303_SEE_OTHER)


# Last on purpose: {node_id:path} is greedy and would swallow the routes above.
@router.post("/nodes/{label}/{node_id:path}")
async def edit(request: Request, label: str, node_id: str, user: Editor,
               db: Db, graph: Graph, _: CsrfChecked, __: StoresReady):
    """Change fields, and remember the decision so a publish cannot undo it."""
    _known_label(label)
    form = await request.form()
    note = str(form.get("note", "")).strip()
    try:
        # Inside the try: the record can be deleted while the form is open.
        before = read_node(graph, label, node_id)
        fields = _form_fields(label, form, before)
        if not fields:
            return RedirectResponse(_node_url(label, node_id),
                                    status_code=status.HTTP_303_SEE_OTHER)
        # Only what differs: an unchanged form must not stamp every field.
        changed = {name: value for name, value in fields.items()
                   if not field_values_equal(name, before.get(name), value)}
        if "github_accounts" in changed:
            changed["github"] = fields["github"]
        if not changed:
            return RedirectResponse(_node_url(label, node_id, "unchanged=1"),
                                    status_code=status.HTTP_303_SEE_OTHER)
        # The updated_at the form was rendered with: parallel saves collide.
        generation = override_generation(db, label, node_id)
        original = original_node_fields(db, label, before, changed)
        updated = update_node(graph, label, node_id, changed,
                              expected_updated_at=str(form.get("seen_at") or "") or None)
        decisions.record_change(
            undo=lambda: update_node(graph, label, node_id,
                                     {name: before.get(name) for name in changed},
                                     expected_updated_at=updated["updated_at"], from_snapshot=True),
            write=lambda: record_override(
                db, label, node_id, "set", changed, actor=user.actor, note=note,
                auto_value=original,
                graph_updated_at=updated["updated_at"], expected_generation=generation))
    except VersionConflict:
        # Someone got there first: hand the page back with what is there now.
        logger.info("%s hit a version conflict on %s %s", user.actor, label, node_id)
        return RedirectResponse(_node_url(label, node_id, "stale=1"),
                                status_code=status.HTTP_303_SEE_OTHER)
    except NotFound:
        # Deleted while the form was open; its own page explains that.
        logger.info("%s saved %s %s after it was deleted", user.actor, label, node_id)
        return RedirectResponse(_node_url(label, node_id),
                                status_code=status.HTTP_303_SEE_OTHER)
    except MutationError as error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error)) from None
    logger.info("%s edited %s %s: %s", user.actor, label, node_id, ", ".join(sorted(changed)))
    return RedirectResponse(_node_url(label, node_id, "saved=1"),
                            status_code=status.HTTP_303_SEE_OTHER)
