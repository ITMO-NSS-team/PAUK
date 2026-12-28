"""The queue of pairs the deduplicator could not settle, as a page.

An answer is stored first and the rules read it on their next run (see
`pauk.storage.review`); when both records are already published the fold also
happens at once. Undoing is the reverse: the graph comes apart first and the
answer is rewritten only if it did (`split_back`).
"""

from __future__ import annotations

import logging
import re
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from neo4j.exceptions import AuthError, ServiceUnavailable, SessionExpired
from pymongo.errors import PyMongoError

from pauk.admin.deps import (
    CsrfChecked,
    CurrentUser,
    Db,
    Editor,
    MaybeGraph,
    Session,
    StoresReady,
    plural,
    templates,
)
from pauk.graph.mutations import (
    MutationError,
    NotFound,
    merge_nodes,
    person_facts,
    read_node,
)
from pauk.graph.overrides import refresh_merged_person
from pauk.graph.unmerge import NothingToRebuild, rebuildable, split_person
from pauk.graph.version_link import reconcile_version_pair
from pauk.graph.version_repair import apply_pending_version_repair_locked
from pauk.jobs import store
from pauk.jobs.locks import Busy, held
from pauk.jobs.models import GRAPH, JobKind, JobState, VersionRepairRef
from pauk.pipeline.stages.dedup import merge_rank
from pauk.storage import review, version_repair

logger = logging.getLogger("pauk.admin")

router = APIRouter()

PAGE = 50

#: The tabs, and what each one asks the store for.
TABS = {
    "pressing": {"pressing": True, "answered": False, "skipped": False},
    "open": {"answered": False, "skipped": False},
    "disputed": {"disputed": True},
    "skipped": {"skipped": True, "answered": False},
    "answered": {"answered": True},
    "versions": {"kind": review.PUB_VERSION, "answered": False, "skipped": False},
}

#: Version buckets in the words the page uses.
BUCKETS = {
    "MISSED_BY_NORM": "одинаковый заголовок, разные DOI",
    "DOI_SIBLING": "DOI отличается суффиксом версии",
    "PREPRINT_PUBLISHED": "препринт и публикация",
    "RU_EN_TRANSLATION": "перевод",
    "STRONG_FUZZY": "очень похожий заголовок, общие авторы",
    "MEDIUM_FUZZY": "похожий заголовок, LLM не спрашивали",
    "MEDIUM_FUZZY_STRONG": "похожий заголовок и аннотация или препринт",
    "MEDIUM_FUZZY_LLM_SAME": "похожий заголовок, LLM: одна работа",
    "MEDIUM_FUZZY_CONF_JOURNAL": "доклад и журнальная статья, LLM: разные",
}

#: Rules in the words the page uses.
RULES = {
    "orcid": "совпал ORCID",
    "staff_catalog": "одна запись в каталоге сотрудников",
    "name_variant": "имя одного есть среди вариантов имени другого",
    "same_name": "одинаковое имя и есть подтверждение",
    "manual": "решение человека",
}

WORDS = {
    "external author identity not checked against OpenAlex": "не удалось проверить профиль внешнего автора в OpenAlex",
    "only one person is ITMO-affiliated": "только один из двоих в ИТМО",
    "no shared coauthors": "нет общих соавторов",
    "single-token display name": "имя из одного слова",
    "name is given as initials": "имя указано инициалами",
    "identical name with nothing corroborating it": "одинаковое имя, ничем не подтверждено",
    # Beside the signals column, which already says the name matched.
    "the name matches exactly and nothing else backs it": "кроме имени, подтверждений нет",
    "a similar name and a shared publication, nothing more":
        "кроме похожего имени и общей статьи, подтверждений нет",
    "several authors fit this account equally well": "одинаково подходят несколько авторов",
    "answered before, but the question did not name every author that fits":
        "уже отвечали, но тогда в вопросе были не все подходящие авторы",
    "the catalog holds several people under this name":
        "каталог имеет нескольких человек с таким именем",
}


#: Composed when the group is refused, so matched rather than looked up.
GROUP_SPANS = re.compile(r"group spans (\d+) distinct (.+) values")

#: Identity fields the page names differently from the code.
FIELD_WORDS = {"staff record": "«запись в каталоге»"}


def _reason_words(reason: str) -> str:
    """A held_because line in the words the page uses for it."""
    if reason in WORDS:
        return WORDS[reason]
    spans = GROUP_SPANS.fullmatch(reason)
    if spans:
        count, field = int(spans.group(1)), spans.group(2)
        values = plural(count, "разное значение", "разных значения", "разных значений")
        return f"в группе {count} {values} поля {FIELD_WORDS.get(field, field)}"
    return reason


#: What each github signal says, for the column that explains a match.
SIGNALS = {
    "email_exact": "совпала почта",
    "name_exact": "имя совпадает целиком",
    "name_alternative": "имя совпадает с вариантом из OpenAlex",
    "name_fuzzy": "имя похоже",
    "itmo_email": "почта на itmo.ru",
    "login_surname": "фамилия в логине",
    "owner": "владелец репозитория",
    "org_itmo": "репозиторий организации ИТМО",
    "itmo_profile": "ИТМО указан в профиле",
}


def _asks(row: dict) -> str:
    """What this row is a question about, in two or three words."""
    kind = row["kind"]
    if kind == review.ALIAS:
        return "конфликт алиасов"
    if kind == review.GROUP:
        return f"группа из {len(row['members'])}"
    if kind == review.GITHUB:
        return "аккаунт GitHub"
    if kind == review.STAFF:
        return "запись каталога"
    if kind in {review.PUB_VERSION, review.PUBLICATION}:
        return "две публикации"
    return "две записи"


def _people(row: dict, evidence: dict, back: str = "") -> list[dict]:
    """The subjects of one question, each with somewhere to look.

    A person is a node the panel can open; a GitHub account is not.
    """
    names = evidence.get("names") or []
    login = evidence.get("login")
    # In a staff question only the person has a card to open.
    person = row.get("person") or evidence.get("person")
    # Several authors fit one account, each for reasons of their own.
    signals = {candidate["person"]: candidate.get("signals") or []
               for candidate in evidence.get("candidates") or []} if _is_choice(row) else {}
    shown = []
    for index, member in enumerate(row["members"]):
        # An answer given before the question has no names to pair with.
        name = names[index] if index < len(names) else None
        account = row["kind"] == review.GITHUB and member == login
        record = row["kind"] == review.STAFF and member != person
        publication = row["kind"] in {review.PUB_VERSION, review.PUBLICATION}
        label = "Publication" if publication else "Person"
        shown.append({
            "id": member,
            "name": name or member,
            # The card carries the way back; the search is the only other exit.
            "href": None if record else
                    (evidence.get("url") if account
                     else f"/nodes/{label}/{quote(member)}?back={quote(back, safe='')}"),
            "account": account,
            "record": record,
            "publication": publication,
            # A person's facts come from the graph; an account's from its profile.
            "facts": (evidence.get("profile") or {}) if account else {},
            "signals": [SIGNALS.get(name, name) for name in signals.get(member, [])],
        })
    # The account on top: sorted ids can put it between two people.
    return sorted(shown, key=lambda who: not who["account"])


def _is_choice(row: dict) -> bool:
    """Whether an account question names several authors to choose from."""
    return row["kind"] == review.GITHUB and len(row["members"]) > 2


def _shown(row: dict, back: str = "") -> dict:
    """One question as the page reads it."""
    evidence = row.get("evidence", {})
    if row["kind"] == review.GITHUB and row.get("login") and not evidence.get("login"):
        # A choice can be recorded before a run supplies any evidence.
        evidence = {**evidence, "login": row["login"]}
    shared_coauthors = evidence.get("shared_coauthors")
    if shared_coauthors is None and "shared_authors" in evidence:
        shared_coauthors = len(evidence["shared_authors"])
    return {
        "id": row["_id"],
        # Colons do not belong in a fragment, and a question id is built of them.
        "anchor": "q-" + row["_id"].replace(":", "-"),
        "kind": row["kind"],
        # Four kinds of question run one after another; the names do not say which.
        "asks": _asks(row),
        # A flag rather than a literal in the template.
        "is_group": row["kind"] == review.GROUP,
        "is_alias": row["kind"] == review.ALIAS,
        "alias_edges": evidence.get("alias_edges") or [],
        "operation": evidence.get("operation"),
        "is_github": row["kind"] == review.GITHUB,
        "is_staff": row["kind"] == review.STAFF,
        "is_version": row["kind"] == review.PUB_VERSION,
        "is_publication": row["kind"] == review.PUBLICATION,
        "bucket": BUCKETS.get(evidence.get("bucket"), evidence.get("bucket")),
        # By position, like `members`: a missing venue must not shift the other one.
        "venues": [evidence.get("venue_a"), evidence.get("venue_b")],
        "title_sim": evidence.get("title_sim"),
        "abstract_sim": evidence.get("abstract_sim"),
        "llm_reason": evidence.get("llm_reason"),
        "is_choice": _is_choice(row),
        "chosen": row.get("chosen"),
        "login": evidence.get("login"),
        "members": row["members"],
        # Bare OpenAlex ids ask a question nobody can answer.
        "people": _people(row, evidence,
                          f"{back}#q-" + row["_id"].replace(":", "-") if back else ""),
        "url": evidence.get("url"),
        "signals": [SIGNALS.get(name, name) for name in evidence.get("signals") or []],
        "repos": evidence.get("repos") or [],
        # A degree is what tells two namesakes apart.
        "degrees": dict(zip(evidence.get("records") or [],
                            evidence.get("record_degrees") or [], strict=False)),
        "reasons": [
            _reason_words(reason)
            for reason in (
                [evidence.get("held_because")]
                if isinstance(evidence.get("held_because"), str)
                else evidence.get("held_because") or []
            )
        ],
        "shared_coauthors": shared_coauthors,
        "shared_departments": evidence.get("shared_departments"),
        "shared_fields": evidence.get("shared_fields") or [],
        "input_route": evidence.get("input_route"),
        "model_verdicts": evidence.get("model_verdicts") or {},
        "seen_at": row.get("seen_at"),
        "verdict": row.get("verdict"),
        "actor": row.get("actor"),
        "note": row.get("note"),
        "person": row.get("person") or row.get("evidence", {}).get("person"),
        "skipped_by": row.get("skipped_by"),
        "applied_at": row.get("applied_at"),
        "disputed_at": row.get("disputed_at"),
        "disputed_token": row.get("disputed_token"),
        "disputed_rule": RULES.get(row.get("disputed_rule"), row.get("disputed_rule")),
    }


def _tab(value: object, default: str) -> str:
    """A tab a form sent back, if it is one.

    It goes straight into a redirect address, so "&" or "#" must not pass.
    """
    return value if value in TABS else default


@router.get("/review", response_class=HTMLResponse)
def queue(request: Request, user: CurrentUser, session: Session, db: Db,
          graph: MaybeGraph, tab: str = "pressing", page: int = 1):
    """Questions the rules left open, the longest-waiting first, readable by anyone who can sign in."""
    if tab not in TABS:
        tab = "pressing"
    page = max(page, 1)
    aliases = {}
    if graph is not None and hasattr(graph, "fetch_merged_id_map"):
        try:
            aliases = graph.fetch_merged_id_map("Publication")
        except (ServiceUnavailable, SessionExpired, AuthError):
            logger.warning("version aliases unavailable while showing review queue")
    queue_options = {}
    if aliases:
        queue_options["active_version_ids"] = {
            row["_id"] for row in review.version_queue_state(review.version_snapshot(db), aliases).values()
        }
    counts = {name: review.count(db, **filters, **queue_options) for name, filters in TABS.items()}
    total = counts[tab]
    back = f"/review?tab={tab}&page={page}"
    return templates.TemplateResponse(request, "review.html", {
        "user": user, "csrf": session["csrf"], "tab": tab, "page": page,
        "pages": max((total + PAGE - 1) // PAGE, 1), "total": total,
        "rows": _with_facts(graph, _splittable(db, [
            _shown(row, back) for row in
            review.questions(db, limit=PAGE, skip=(page - 1) * PAGE, **TABS[tab], **queue_options)])),
        "counts": counts,
    })


def _with_facts(graph, rows: list[dict]) -> list[dict]:
    """Put a few known fields beside each person on the page.

    Asked in one query for the whole page, and skipped when the graph is silent.
    """
    if graph is None:
        return rows
    wanted = sorted({person["id"] for row in rows for person in row["people"]
                     if not person["account"] and not person["record"] and not person["publication"]})
    try:
        facts = person_facts(graph, wanted)
    except (ServiceUnavailable, AuthError) as error:
        logger.warning("queue shown without the facts, the graph did not answer: %s", error)
        return rows
    for row in rows:
        for person in row["people"]:
            if not person["account"] and not person["record"]:
                person["facts"] = facts.get(person["id"], {})
    return rows


def _splittable(db, rows: list[dict]) -> list[dict]:
    """Say which folded pairs can still be taken apart.

    A fold is undone by rebuilding the record from its prepared row, so both
    rows must still exist.
    """
    wanted = {member for row in rows if row["applied_at"] for member in row["members"]}
    have = rebuildable(db, wanted) if wanted else set()
    for row in rows:
        row["can_split"] = bool(row["applied_at"]) and set(row["members"]) <= have
    return rows


def _fold_now(graph, db, members: list[str], actor: str) -> str:
    """Fold a confirmed pair straight away, when there is anything to fold.

    A pair held by the collection stage names prepared rows with no node yet,
    so the answer simply waits. A pair held by the graph-wide pass names two
    live nodes and is merged now.

    Under the graph lock, so the fold does not land in the middle of a
    publish or a graph-wide dedup that read both nodes before it.

    Returns:
        "merged", or "waiting" when the graph cannot do it now or is held.
        Either way the decision is already stored and the next run applies
        it.
    """
    if graph is None:
        return "waiting"
    try:
        with held(db, GRAPH):
            return _fold_held(graph, db, members, actor)
    except Busy as error:
        logger.info("fold of %s waits for the graph: %s", members, error)
        return "waiting"


def _fold_held(graph, db, members: list[str], actor: str) -> str:
    try:
        rows = {node_id: read_node(graph, "Person", node_id) for node_id in members}
    except NotFound:
        return "waiting"
    ranked = sorted(members, key=lambda node_id: merge_rank(
        len([edge for edge in graph.fetch_node_relationships("Person", node_id)
             if edge["type"] == "AUTHORED" and edge["outgoing"]]),
        rows[node_id].get("orcid"), node_id))
    canonical, duplicate = ranked[0], ranked[1]
    try:
        merge_nodes(graph, "Person", duplicate, canonical)
    except MutationError as error:
        # The answer stands; the next dedup folds the pair with the rest.
        logger.warning("could not fold %s into %s now: %s", duplicate, canonical, error)
        return "waiting"
    review.mark_applied(db, review.PAIR, members)
    refresh_merged_person(graph, db, canonical)
    logger.info("%s folded %s into %s from the review queue", actor, duplicate, canonical)
    return "merged"


def _version_answer_to_graph(graph, db, members: list[str], actor: str) -> str:
    source_id = review.question_id(review.PUB_VERSION, members)
    try:
        source = db[review.COLLECTION].find_one({"_id": source_id}) or {}
    except PyMongoError:
        return "version_waiting"
    intent = source.get(version_repair.FIELD)
    if graph is not None:
        try:
            with held(db, GRAPH):
                if intent:
                    done, result = apply_pending_version_repair_locked(
                        graph, db, review.COLLECTION, source_id, intent["token"],
                    )
                    if result.get("version_repairs_pending") or result.get("version_repairs_obsolete"):
                        _queue_version_pair(db, members, actor)
                        return "version_waiting"
                else:
                    done, _, _ = reconcile_version_pair(graph, db, members, reopen=True)
            return done
        except Busy:
            _queue_version_pair(db, members, actor)
            return "version_busy"
        except (ServiceUnavailable, SessionExpired, AuthError, PyMongoError, MutationError) as error:
            logger.warning("version answer for %s saved; projection pending: %s", members, error)
    _queue_version_pair(db, members, actor)
    return "version_waiting"


def _queue_version_pair(db, members: list[str], actor: str) -> None:
    members = sorted(members)
    try:
        source_id = review.question_id(review.PUB_VERSION, members)
        source = db[review.COLLECTION].find_one({"_id": source_id}) or {}
        intent = source.get(version_repair.FIELD)
        if intent:
            repair = VersionRepairRef(collection_name=review.COLLECTION, document_id=source_id, token=intent["token"])
            if not store.has_live_version_repair(db, repair):
                store.enqueue(db, JobKind.VERSIONS,
                              {"members": members, "mode": intent["mode"], "repair": repair.model_dump()}, actor=actor)
            return
        queued = db[store.COLLECTION].find_one({
            "kind": str(JobKind.VERSIONS), "state": str(JobState.QUEUED), "payload.members": members,
        }, {"_id": 1})
        if queued is None:
            store.enqueue(db, JobKind.VERSIONS, {"members": members}, actor=actor)
    except PyMongoError:
        # New actions already own an atomic source intent; worker polling repairs
        # even the gap where enqueue never reached Mongo.
        logger.warning("version decision saved; worker will rediscover its pending repair")


@router.post("/review/answer")
async def answer(request: Request, user: Editor, db: Db, graph: MaybeGraph,
                 _: CsrfChecked, __: StoresReady):
    """Write down what somebody decided about one question.

    The decision is stored before any fold, so it survives a failed fold and
    the rules can apply it themselves.
    """
    form = await request.form()
    kind = str(form.get("kind", review.PAIR))
    members = [part for part in str(form.get("members", "")).split(",") if part]
    verdict = str(form.get("verdict", ""))
    tab = _tab(form.get("tab"), "pressing")
    note = str(form.get("note", "")).strip()
    dispute_token = str(form.get("dispute_token", ""))

    def back(problem: str = "", done: str = ""):
        """To the queue, with a word about what happened.

        A wrongly filled form returns to the queue instead of an error page.
        """
        query = f"?tab={tab}"
        if problem:
            query += f"&problem={quote(problem)}"
        if done:
            query += f"&done={done}"
        return RedirectResponse(f"/review{query}", status_code=status.HTTP_303_SEE_OTHER)

    try:
        review.require_answerable(db, kind, members)
        if verdict == "skip":
            if not review.skip(db, kind, members, actor=user.actor):
                raise HTTPException(status.HTTP_404_NOT_FOUND, "такого вопроса нет")
        elif verdict == "choose" and kind == review.GITHUB:
            # The answer names an author; "none of them" comes as "different".
            login = str(form.get("login", ""))
            if login not in members:
                raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                    "не указано, о каком аккаунте вопрос")
            chosen = str(form.get("chosen", "")).strip()
            if not chosen:
                return back("Отметьте, чей это аккаунт.")
            review.record_account_choice(db, login,
                                         [member for member in members if member != login],
                                         chosen, actor=user.actor, note=note, dispute_token=dispute_token)
        elif verdict == "choose":
            # Not a yes or no: the answer names a record. Empty means none fits.
            person = str(form.get("person", ""))
            if person not in members:
                # An empty person would build a key with a blank segment.
                raise HTTPException(status.HTTP_400_BAD_REQUEST,
                                    "не указано, о ком вопрос")
            chosen = str(form.get("chosen", "")).strip()
            review.record_choice(db, person,
                                 [member for member in members if member != person],
                                 chosen or None, actor=user.actor, note=note)
            return back(done="chosen")
        elif verdict == "split":
            # The store guards this too; this is what a person reads.
            same = form.getlist("same")
            if len(same) < 2:
                return back("Отметьте хотя бы двоих, кого считаете одним человеком.")
            if len(same) >= len(members):
                return back("Вся группа не может быть одним человеком – её отклонили "
                            "как раз потому, что внутри разные люди.")
            # Nothing is folded here: later merges would name a swallowed node.
            review.record_split(db, members, same, actor=user.actor, note=note)
            return back(done="split")
        else:
            review.record_verdict(db, kind, members, verdict, actor=user.actor, note=note,
                                  dispute_token=dispute_token)
    except review.ReviewError as error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error)) from None
    logger.info("%s answered %s %s: %s", user.actor, kind, members, verdict)
    done = ""
    if verdict == review.SAME and kind == review.PAIR:
        done = _fold_now(graph, db, members, user.actor)
    elif verdict in review.VERDICTS and kind == review.PUB_VERSION:
        done = _version_answer_to_graph(graph, db, members, user.actor)
    return RedirectResponse(f"/review?tab={tab}&done={done}" if done else f"/review?tab={tab}",
                            status_code=status.HTTP_303_SEE_OTHER)


@router.post("/review/split-back")
async def split_back(request: Request, user: Editor, db: Db, graph: MaybeGraph,
                     _: CsrfChecked, __: StoresReady):
    """Take a fold apart again: the record merged away comes back.

    The graph goes first and the store second, the opposite of answering:
    "different" written over a fold that refused to open would describe a
    graph that does not exist.
    """
    form = await request.form()
    kind = str(form.get("kind", review.PAIR))
    members = [part for part in str(form.get("members", "")).split(",") if part]
    tab = _tab(form.get("tab"), "answered")

    def back(problem: str = "", done: str = ""):
        query = f"?tab={tab}"
        if problem:
            query += f"&problem={quote(problem)}"
        if done:
            query += f"&done={done}"
        return RedirectResponse(f"/review{query}", status_code=status.HTTP_303_SEE_OTHER)

    if kind != review.PAIR:
        # Only a pair is ever folded; the other kinds link rather than merge.
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "склеенной была только пара")
    if graph is None:
        return back("Граф недоступен, разделить записи сейчас нельзя.")
    # Before the graph is touched: an undo the store refuses would strand it.
    try:
        applied = review.applied(db, kind, members)
    except review.ReviewError as error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error)) from None
    if not applied:
        return back("Это решение ничего не сливало, разделять нечего.")
    try:
        with held(db, GRAPH):
            split_person(graph, db, members)
            review.record_undo(db, kind, members, actor=user.actor)
    except Busy:
        return back("Граф занят. Повторите разделение позже.")
    except NothingToRebuild as error:
        logger.warning("%s could not split %s: %s", user.actor, members, error)
        return back("Вернуть запись нечем: подготовленных строк для неё не осталось "
                    "или её удалили вручную.")
    except NotFound as error:
        logger.warning("%s could not split %s: %s", user.actor, members, error)
        return back("В графе нет этой склейки. Возможно, записи уже разделили.")
    except MutationError as error:
        logger.warning("%s could not split %s: %s", user.actor, members, error)
        return back("Разделить не удалось, подробности в журнале сервиса.")
    logger.info("%s split %s back apart", user.actor, members)
    return back(done="apart")


@router.post("/review/withdraw")
async def withdraw(request: Request, user: Editor, db: Db, graph: MaybeGraph,
                   _: CsrfChecked, __: StoresReady):
    """Take an answer back, leaving the question in the queue.

    A version answer has already reached its edge, so withdrawing it also
    reconciles the pair. Confident pairs return to automatic acceptance;
    candidates still requiring a human remain in the queue.
    """
    form = await request.form()
    kind = str(form.get("kind", review.PAIR))
    members = [part for part in str(form.get("members", "")).split(",") if part]
    try:
        dropped = review.withdraw(db, kind, members, actor=user.actor)
    except review.ReviewError as error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error)) from None
    if not dropped:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "такого вопроса нет")
    logger.info("%s withdrew the answer about %s %s", user.actor, kind, members)
    tab = _tab(form.get("tab"), "answered")
    if kind == review.PUB_VERSION:
        done = _version_answer_to_graph(graph, db, members, user.actor)
        return RedirectResponse(f"/review?tab={tab}&done={done}",
                                status_code=status.HTTP_303_SEE_OTHER)
    return RedirectResponse(f"/review?tab={tab}", status_code=status.HTTP_303_SEE_OTHER)
