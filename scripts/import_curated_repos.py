"""Import a hand-curated `title,repo_url` list into the prepared repositories.

The list pairs a paper with the repository holding its code, a human judgement
the pipeline cannot find in the text. It becomes `Repository.publication_ids`,
which the graph loader turns into `(:Repository)-[:IMPLEMENTS]->(:Publication)`,
not `MENTIONS_LINK` (that edge claims the URL was found inside the publication).

Two steps, on purpose. `plan` only reads: it matches titles against the
publications already in Mongo, asks GitHub for repository metadata, and writes
a JSON file plus a report of everything it refused to touch. `apply` writes that
reviewed file into Mongo and nothing else, so what is written is exactly what
was reviewed.

`backfill` marks existing pairs from old, already applied plans as curated.

A paper the graph has never heard of is never created here: a Publication
invented from a title alone would have no OpenAlex id to reconcile with. Those
rows go to the report.
"""

from __future__ import annotations

import argparse
import csv
import difflib
import json
import logging
import re
import sys
import unicodedata
from collections import defaultdict
from datetime import UTC, date, datetime
from pathlib import Path

from pymongo.database import Database

from pauk.models import Repository
from pauk.models.processing import ProcessingState, ProcessingStatus
from pauk.settings import Settings, settings
from pauk.sources.github import GitHubClient
from pauk.storage import PreparedStore
from pauk.storage.mongo import get_mongo_client
from pauk.storage.prepared import PreparedRowMissing
from pauk.urls import GITHUB_ID_PREFIX, RepositoryLookup, normalize_repo_url

logger = logging.getLogger("import_curated_repos")

# Only `owner/name` is a repository. The list also holds organisation pages
# and hosted project sites, which address no repository and are reported instead.
REPO_URL = re.compile(r"^https?://github\.com/([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", re.I)

# Above this ratio two titles are the same paper with a typo on one side
# ("Bayesain", "ofquantum" are both real cases in the current data). Below it
# they start being different papers that share a topic, so the row is reported
# rather than guessed at. Every fuzzy match is listed in the plan for review.
FUZZY_CUTOFF = 0.90

STAGE = "repositories"


def normalize_title(title: str) -> str:
    """Fold a title to what two records of the same paper always share.

    Case, punctuation and whitespace differ between a curated list and OpenAlex;
    letters and digits do not.
    """
    folded = unicodedata.normalize("NFKD", title or "").lower()
    return " ".join(re.sub(r"[^0-9a-zа-яё]+", " ", folded).split())


def repo_id_for(owner: str, name: str) -> str:
    return f"github_{owner.lower()}_{name.lower()}"


def read_csv(path: Path) -> list[dict]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def load_publications(db: Database) -> dict[str, list[dict]]:
    """Normalized title -> the publications carrying it.

    A title matching more than one publication is reported, not resolved.
    """
    by_title: dict[str, list[dict]] = defaultdict(list)
    for doc in db.publications.find({}, {"_id": 0, "id": 1, "title": 1, "year": 1}):
        key = normalize_title(doc.get("title", ""))
        if key:
            by_title[key].append(doc)
    return by_title


def classify(rows: list[dict], by_title: dict[str, list[dict]],
             confidences: set[str]) -> tuple[list[dict], list[dict]]:
    """Split the CSV into rows to import and rows to report.

    Returns (selected, rejected); every input row lands in exactly one, so the
    report accounts for the whole file.
    """
    keys = list(by_title)
    selected: list[dict] = []
    rejected: list[dict] = []
    for row in rows:
        url = (row.get("repo_url") or "").strip()
        title = (row.get("title") or "").strip()
        confidence = (row.get("confidence") or "").strip()
        record = {"title": title, "repo_url": url, "confidence": confidence,
                  "note": (row.get("note") or "").strip()}

        match = REPO_URL.match(url)
        if not url or url.lower() == "none":
            rejected.append(record | {"reason": "no_repo_url"})
            continue
        if not match:
            rejected.append(record | {"reason": "not_a_repository_url"})
            continue

        key = normalize_title(title)
        hits = by_title.get(key, [])
        match_kind = "exact"
        if len(hits) > 1:
            rejected.append(record | {"reason": "ambiguous_title",
                                      "publication_ids": [h["id"] for h in hits]})
            continue
        if not hits:
            close = difflib.get_close_matches(key, keys, n=1, cutoff=FUZZY_CUTOFF)
            if not close:
                rejected.append(record | {"reason": "publication_not_in_graph"})
                continue
            hits = by_title[close[0]]
            match_kind = "fuzzy"
            if len(hits) > 1:
                rejected.append(record | {"reason": "ambiguous_title",
                                          "publication_ids": [h["id"] for h in hits]})
                continue

        # Confidence is checked last so the report can say *why* a low-trust
        # row was skipped even when everything else about it was fine.
        if confidence not in confidences:
            rejected.append(record | {"reason": f"confidence_{confidence or 'missing'}",
                                      "publication_id": hits[0]["id"]})
            continue

        owner, name = match.group(1), match.group(2)
        selected.append(record | {
            "owner": owner,
            "name": name,
            "repo_id": repo_id_for(owner, name),
            "publication_id": hits[0]["id"],
            "publication_title": hits[0].get("title"),
            "match": match_kind,
            "ratio": round(difflib.SequenceMatcher(None, key, normalize_title(hits[0]["title"])).ratio(), 4),
        })
    return selected, rejected


def _license_of(payload: dict) -> str | None:
    """SPDX id of the repository licence, or None when GitHub found none.

    GitHub answers `"license": null` for unlicensed repositories and
    `"spdx_id": "NOASSERTION"` for one it cannot identify; neither is worth storing.
    """
    licence = payload.get("license") or {}
    spdx = licence.get("spdx_id")
    return spdx if spdx and spdx != "NOASSERTION" else None


def _pushed_date(payload: dict) -> date | None:
    stamp = payload.get("pushed_at") or payload.get("updated_at")
    if not stamp:
        return None
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).date()


def fetch_metadata(client: GitHubClient, selected: list[dict]) -> dict[str, dict]:
    """One GitHub call per distinct repository, keyed by the CSV-derived id.

    A failure is recorded rather than raised so one dead repository does not
    cost the others.
    """
    payloads: dict[str, dict] = {}
    repos = {row["repo_id"]: (row["owner"], row["name"]) for row in selected}
    for index, (repo_id, (owner, name)) in enumerate(sorted(repos.items()), 1):
        logger.info("github %d/%d %s/%s", index, len(repos), owner, name)
        try:
            payload = client.get_repository(owner, name)
            payloads[repo_id] = {"ok": True, "payload": payload,
                                 "has_readme": client.has_readme(owner, name)}
        except Exception as exc:  # noqa: BLE001 - recorded, reported, not fatal
            logger.warning("github %s/%s failed: %s", owner, name, exc)
            payloads[repo_id] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    return payloads


def build_documents(db: Database, selected: list[dict],
                    payloads: dict[str, dict]) -> tuple[list[dict], list[dict]]:
    """Plan claims against GitHub identities, retaining prior keys for renamed rows."""
    existing = {doc["id"]: doc for doc in db.repositories.find({"url": {"$type": "string"}})}
    lookup = RepositoryLookup.from_rows(existing.values())
    built: dict[str, Repository] = {}
    selected_publications: dict[str, set[str]] = defaultdict(set)
    planned_urls = {}
    failures: list[dict] = []
    superseded: dict[str, str] = {}

    for row in selected:
        result = payloads.get(row["repo_id"], {})
        if not result.get("ok"):
            failures.append({**row, "reason": "github_fetch_failed",
                             "error": result.get("error", "not fetched")})
            continue
        payload = result["payload"]
        owner_login = (payload.get("owner") or {}).get("login") or row["owner"]
        canonical_id = repo_id_for(owner_login, payload.get("name") or row["name"])
        cited_url = f"https://github.com/{row['owner']}/{row['name']}"
        github_id = payload.get("id")
        url = payload.get("html_url") or cited_url
        url_key = normalize_repo_url(url)
        if type(github_id) is not int or github_id <= 0:
            failures.append({**row, "reason": "github_fetch_failed", "error": "GitHub returned no repository ID"})
            continue
        conflicting = {key for key in lookup.citation_matches(url)
                       if normalize_repo_url(existing[key]["url"]) == url_key
                       and existing[key].get("github_id") not in (None, github_id)}
        if conflicting or planned_urls.get(url_key, github_id) != github_id:
            failures.append({**row, "reason": "github_identity_conflict",
                             "error": "Refresh the repository addresses before importing this URL"})
            continue

        canonical = existing.get(canonical_id)
        source_id = next(iter(lookup.matches(url, github_id)), None)
        if source_id is None:
            for key, address in ((canonical_id, url_key), (row["repo_id"], normalize_repo_url(cited_url))):
                source = existing.get(key)
                if source and source.get("github_id") is None and normalize_repo_url(source["url"]) == address:
                    source_id = key
                    break
        source = existing.get(source_id)
        if source and (source.get("github_id") is not None or len(source.get("groups") or ()) > 1):
            repo_id = source_id
        elif canonical and source_id != canonical_id:
            repo_id = f"{GITHUB_ID_PREFIX}{github_id}"
        else:
            repo_id = canonical_id
        if ((occupant := existing.get(repo_id)) and occupant.get("github_id") not in (None, github_id)
                or repo_id in built and built[repo_id].github_id != github_id):
            failures.append({**row, "reason": "github_identity_conflict", "error": f"Repository key {repo_id} is in use"})
            continue
        planned_urls[url_key] = github_id
        repo = built.get(repo_id)
        if repo is None:
            repo = Repository.model_validate(source) if source else Repository(
                id=repo_id, name=payload.get("name") or row["name"], url=url)
            repo.id = repo_id
            if source_id is not None and source_id != repo_id:
                superseded[repo_id] = source_id
                repo.merged_ids = sorted(
                    (set(repo.merged_ids) | {source_id}) - {repo_id})
            built[repo_id] = repo

        repo.name = payload.get("name") or repo.name
        if repo.id != canonical_id and (repo.url != url or canonical is not None):
            repo.keep_id_on_rename = True
        previous_url, repo.url = repo.url, url
        repo.github_id = github_id
        repo.description = payload.get("description") or repo.description
        repo.stars_num = payload.get("stargazers_count")
        repo.has_readme = bool(result.get("has_readme"))
        repo.license = _license_of(payload) or repo.license
        repo.last_updated = _pushed_date(payload) or repo.last_updated
        repo.owner_login = owner_login
        repo.access_date = date.today()

        repo.add_curated_publication(row["publication_id"])
        selected_publications[repo.id].add(row["publication_id"])
        for address in (cited_url, previous_url, repo.url):
            if address not in repo.cited_urls:
                repo.cited_urls.append(address)

        # The graph loader skips a repository row whose `repositories` stage is
        # recorded as failed. These rows were just fetched successfully, so the
        # state is written to say so.
        state = repo.processing.get(STAGE)
        repo.processing[STAGE] = ProcessingState(
            status=ProcessingStatus.COMPLETED,
            attempts=(state.attempts if state else 0) + 1,
            finished_at=datetime.now(UTC),
            result_count=1,
        )

    documents = []
    for repo in built.values():
        before = existing.get(repo.id)
        documents.append({
            "id": repo.id,
            "is_new": before is None,
            "superseded_id": superseded.get(repo.id),
            "previous_url": before["url"] if before else None,
            "selected_publication_ids": sorted(selected_publications[repo.id]),
            "added_publication_ids": sorted(
                set(repo.publication_ids) - set((before or {}).get("publication_ids") or [])),
            "document": repo.model_dump(mode="json", by_alias=True),
        })
    return sorted(documents, key=lambda d: d["id"]), failures


def write_report(path: Path, rejected: list[dict], failures: list[dict],
                 selected: list[dict], documents: list[dict]) -> None:
    """Everything the import refused to do, and why."""
    by_reason: dict[str, list[dict]] = defaultdict(list)
    for row in rejected:
        by_reason[row["reason"]].append(row)
    for row in failures:
        by_reason[row["reason"]].append(row)

    titles = {
        "publication_not_in_graph": "Статьи нет в графе",
        "ambiguous_title": "Заголовок совпал с несколькими публикациями",
        "no_repo_url": "В строке нет ссылки на репозиторий",
        "not_a_repository_url": "Ссылка не адресует репозиторий",
        "github_fetch_failed": "GitHub не отдал репозиторий",
        "github_identity_conflict": "GitHub-адрес нужно обновить перед импортом",
    }
    lines = [
        "# Строки, не попавшие в граф",
        "",
        f"Сформировано {date.today().isoformat()} из `itmo-github-repos.csv`.",
        "",
        f"- строк в файле: **{len(selected) + len(rejected)}**",
        f"- импортировано пар «статья → репозиторий»: **{len(selected) - len(failures)}**",
        f"- затронуто репозиториев: **{len(documents)}** "
        f"(новых {sum(1 for d in documents if d['is_new'])})",
        f"- не импортировано строк: **{len(rejected) + len(failures)}**",
        "",
        "Ни одна из перечисленных ниже строк граф не меняла.",
        "",
    ]
    for reason, rows in sorted(by_reason.items(), key=lambda item: -len(item[1])):
        heading = titles.get(reason) or (
            f"Уровень доверия `{reason.removeprefix('confidence_')}`"
            if reason.startswith("confidence_") else reason)
        lines += [f"## {heading} — {len(rows)}", ""]
        if reason == "publication_not_in_graph":
            lines += ["Репозиторий известен, но публикации с таким заголовком в базе нет. "
                      "Чтобы связать, статью сначала нужно собрать пайплайном.", ""]
        lines += ["| Заголовок | Репозиторий | Доверие | Примечание |",
                  "|---|---|---|---|"]
        for row in sorted(rows, key=lambda r: r["title"]):
            note = row.get("error") or row.get("note") or ""
            url = row.get("repo_url") or "—"
            lines.append(
                f"| {_cell(row['title'])} | {_cell(url)} | {row.get('confidence', '')} "
                f"| {_cell(note)} |")
        lines.append("")

    fuzzy = [row for row in selected if row["match"] == "fuzzy"]
    if fuzzy:
        lines += ["## Импортировано по неточному совпадению заголовка", "",
                  "Заголовок в CSV и в базе различаются — совпадение выше "
                  f"{FUZZY_CUTOFF}. Стоит проглядеть глазами.", "",
                  "| Заголовок в CSV | Заголовок в базе | ID | Совпадение |",
                  "|---|---|---|---|"]
        for row in sorted(fuzzy, key=lambda r: r["ratio"]):
            lines.append(f"| {_cell(row['title'])} | {_cell(row['publication_title'])} "
                         f"| {row['publication_id']} | {row['ratio']} |")
        lines.append("")

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    logger.info("report written: %s", path)


def _cell(text: str) -> str:
    return (text or "").replace("|", "\\|").replace("\n", " ")


def command_plan(args, config: Settings, db: Database) -> None:
    group = args.group or f"curated-repos-{date.today().isoformat()}"
    rows = read_csv(args.csv)
    logger.info("csv rows: %d", len(rows))
    by_title = load_publications(db)
    logger.info("publications in mongo: %d distinct titles", len(by_title))

    selected, rejected = classify(rows, by_title, set(args.confidence))
    logger.info("selected %d pair(s), rejected %d row(s)", len(selected), len(rejected))

    client = GitHubClient(config.request_timeout, config.github_token)
    payloads = fetch_metadata(client, selected)
    documents, failures = build_documents(db, selected, payloads)

    plan = {
        "created_at": datetime.now(UTC).isoformat(),
        "csv": str(args.csv),
        "group": group,
        "confidence": sorted(args.confidence),
        "selected": selected,
        "failures": failures,
        "documents": documents,
    }
    args.plan.parent.mkdir(parents=True, exist_ok=True)
    args.plan.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("plan written: %s", args.plan)
    write_report(args.report, rejected, failures, selected, documents)

    new = sum(1 for doc in documents if doc["is_new"])
    print(f"\nplan: {len(documents)} repository row(s): {new} new, {len(documents)-new} updated")
    print(f"      {sum(len(d['added_publication_ids']) for d in documents)} new IMPLEMENTS pair(s)")
    print(f"      {len(rejected) + len(failures)} row(s) reported, nothing written")
    renamed = sum(1 for doc in documents if doc.get("superseded_id"))
    if renamed:
        print(f"      {renamed} row(s) renamed on GitHub; apply retires the old id")


def _planned_curated_pairs(plan: dict) -> dict[str, set[str]]:
    """Recover selected pairs even when they were already present before import."""
    if all("selected_publication_ids" in item for item in plan["documents"]):
        return {item["id"]: set(item["selected_publication_ids"]) for item in plan["documents"]}
    documents = {
        item["id"]: Repository.model_validate(item["document"]) for item in plan["documents"]
    }
    candidates: dict[str, set[str]] = defaultdict(set)
    for repo_id, repo in documents.items():
        aliases = {repo_id, *repo.merged_ids}
        for url in (repo.url, *repo.cited_urls):
            if match := REPO_URL.fullmatch(url):
                aliases.add(repo_id_for(*match.groups()))
        for alias in aliases:
            candidates[alias].add(repo_id)

    failed = {(row["repo_id"], row["publication_id"]) for row in plan.get("failures", ())}
    pairs: dict[str, set[str]] = defaultdict(set)
    for row in plan.get("selected", ()):
        cited, publication = row["repo_id"], row["publication_id"]
        if (cited, publication) in failed:
            continue
        matching = [repo_id for repo_id in candidates[cited] if publication in documents[repo_id].publication_ids]
        if len(matching) == 1:
            pairs[matching[0]].add(publication)
        else:
            logger.warning("skipping %s / %s: plan has no unique repository document", cited, publication)
    return pairs


def _live_ids(store: PreparedStore, entity: str, keys: set[str], *, in_group: bool = False) -> dict[str, str]:
    matches: dict[str, set[str]] = defaultdict(set)
    for row in store.get_rows(entity, keys, include_merged=True, in_group=in_group):
        for key in keys.intersection([row["id"], *row.get("merged_ids", [])]):
            matches[key].add(row["id"])
    return {key: next(iter(ids)) for key, ids in matches.items() if len(ids) == 1}


def command_backfill(args, config: Settings, db: Database) -> None:
    """Mark existing claims from an already applied, reviewed plan."""
    plan = json.loads(args.plan.read_text(encoding="utf-8"))
    pairs = _planned_curated_pairs(plan)
    group = args.group or plan["group"]
    store = PreparedStore(db, group)
    planned = {item["id"]: Repository.model_validate(item["document"]) for item in plan["documents"]}
    live_rows = {row["id"]: row for row in store.read_rows("repositories")}
    lookup = RepositoryLookup.from_rows(live_rows.values())
    aliases = _live_ids(store, "repositories", set(pairs), in_group=True)
    repositories = {}
    for key in pairs:
        identity = planned[key].github_id
        if identity is not None:
            matches = lookup.matches(planned[key].url, identity)
            if matches:
                repositories[key] = next(iter(matches))
        elif key in aliases and live_rows[aliases[key]].get("github_id") is None:
            repositories[key] = aliases[key]
    publications = _live_ids(store, "publications", set().union(*pairs.values()))
    live: dict[str, set[str]] = defaultdict(set)
    identities = {}
    for repo_id, publication_ids in pairs.items():
        for publication_id in sorted(publication_ids):
            if repo_id in repositories and publication_id in publications:
                live_key = repositories[repo_id]
                live[live_key].add(publications[publication_id])
                identities[live_key] = planned[repo_id].github_id
            else:
                logger.warning("skipping %s / %s: no unique live pair in %s", repo_id, publication_id, group)
    print(f"checking {sum(map(len, live.values()))} planned pair(s) in {db.name}, group {group!r}")
    if not live or (not args.yes and input("type 'write' to continue: ").strip() != "write"):
        return
    for repo_id, publication_ids in live.items():
        def mark(repo: Repository, ids: set[str] = publication_ids, expected=identities[repo_id]) -> None:
            if repo.github_id != expected:
                raise PreparedRowMissing(repo.id)
            for publication_id in sorted(ids.intersection(repo.publication_ids)):
                repo.add_curated_publication(publication_id)

        try:
            repo = store.modify_model("repositories", repo_id, Repository, mark, in_group=True)
        except PreparedRowMissing:
            logger.warning("skipping %s: repository changed or no longer belongs to group %s", repo_id, group)
            continue
        for missing in sorted(publication_ids.difference(repo.publication_ids)):
            logger.warning("skipping %s / %s: claim is absent", repo_id, missing)
        logger.info("%s: %d planned claim(s) marked curated",
                    repo_id, len(publication_ids.intersection(repo.curated_publication_ids)))


def _validate_import_target(current, planned: Repository, previous_url: str | None) -> None:
    if current.get("github_id") not in (None, planned.github_id):
        raise ValueError(f"{planned.id}: GitHub ID changed; make a new import plan")
    accepted_urls = {normalize_repo_url(url) for url in (planned.url, previous_url) if url}
    if normalize_repo_url(current["url"]) not in accepted_urls:
        raise ValueError(f"{planned.id}: repository URL changed; make a new import plan")


def _update_import(current: Repository, planned: Repository, previous_url: str | None,
                   source: Repository | None) -> None:
    _validate_import_target(current.model_dump(), planned, previous_url)
    existing_state = current.processing.get(STAGE)
    proposed_state = planned.processing.get(STAGE)
    if existing_state is None or (
        proposed_state and (existing_state.finished_at is None or (
            proposed_state.finished_at is not None and proposed_state.finished_at >= existing_state.finished_at
        ))
    ):
        for field in ("name", "url", "github_id", "description", "stars_num", "has_readme",
                      "license", "last_updated", "owner_login", "access_date"):
            setattr(current, field, getattr(planned, field))
        if proposed_state:
            current.processing[STAGE] = proposed_state
    current.keep_id_on_rename |= planned.keep_id_on_rename
    current.cited_urls = list(dict.fromkeys([*current.cited_urls, *planned.cited_urls]))
    current.merged_ids = list(dict.fromkeys([*current.merged_ids, *planned.merged_ids]))
    if source:
        current.merge_publication_claims(source)
        current.contributors = list(dict.fromkeys([*current.contributors, *source.contributors]))
        current.department_ids = list(dict.fromkeys([*current.department_ids, *source.department_ids]))
        for stage, state in source.processing.items():
            current.processing.setdefault(stage, state)
    for key in planned.curated_publication_ids:
        current.add_curated_publication(key)


def command_apply(args, config: Settings, db: Database) -> None:
    plan = json.loads(args.plan.read_text(encoding="utf-8"))
    documents = plan["documents"]
    group = args.group or plan["group"]
    if not documents:
        print("plan holds no documents; nothing to do")
        return

    print(f"about to write {len(documents)} repository row(s) into "
          f"{db.name}.repositories, group {group!r}")
    if not args.yes and input("type 'write' to continue: ").strip() != "write":
        print("aborted")
        return

    store = PreparedStore(db, group)
    pairs = _planned_curated_pairs(plan)
    repositories = {doc["id"]: Repository.model_validate(doc["document"]) for doc in documents}
    collection = db.repositories
    sources = {}
    live = {row["_id"]: row for row in collection.find({"url": {"$type": "string"}})}
    by_address = defaultdict(set)
    by_github_id = defaultdict(set)
    for key, row in live.items():
        by_address[normalize_repo_url(row["url"])].add(key)
        if (github_id := row.get("github_id")) is not None:
            by_github_id[github_id].add(key)
    for doc in documents:
        repo = repositories[doc["id"]]
        if current := live.get(repo.id):
            _validate_import_target(current, repo, doc.get("previous_url"))
        elif doc.get("previous_url") is not None:
            raise ValueError(f"{repo.id}: repository was removed; make a new import plan")
        retired = doc.get("superseded_id")
        known = by_github_id[repo.github_id]
        if (current or {}).get("github_id") != repo.github_id and known - {repo.id, retired}:
            raise ValueError(f"{repo.id}: GitHub ID is stored under another key; make a new import plan")
        occupants = by_address[normalize_repo_url(repo.url)] - {repo.id, retired}
        if occupants:
            raise ValueError(f"{repo.id}: repository URL is occupied; make a new import plan")
        if retired in live and retired not in repositories:
            source = live[retired]
            if (source.get("github_id") not in (None, repo.github_id)
                    or normalize_repo_url(source["url"]) not in {normalize_repo_url(url) for url in repo.cited_urls}):
                raise ValueError(f"{retired}: superseded repository changed; make a new import plan")
            sources[repo.id] = source
        elif retired and retired not in repositories and current is None:
            raise ValueError(f"{retired}: superseded repository was removed; make a new import plan")

    for doc in documents:
        repo = repositories[doc["id"]]
        selected = pairs.get(repo.id, ())
        if "selected" not in plan and "selected_publication_ids" not in doc:
            selected = repo.curated_publication_ids
        repo.curated_publication_ids = []
        for publication_id in sorted(selected):
            repo.add_curated_publication(publication_id)
        source = sources.get(repo.id)
        source_repo = Repository.model_validate(source) if source else None
        previous_url = doc.get("previous_url")

        def update(current: Repository, planned=repo, previous=previous_url, origin=source_repo) -> None:
            _update_import(current, planned, previous, origin)

        store.modify_model("repositories", repo.id, Repository, update, create=Repository(
            id=repo.id, name=repo.name, url=repo.url,
        ))
        if source:
            for source_group in source.get("groups") or ():
                source_store = PreparedStore(db, source_group)
                source_store.modify_model("repositories", repo.id, Repository, update)
                source_store.detach_row("repositories", source["_id"], source.get("_version"))
            if collection.find_one(source["_id"], {"_id": 1}) is not None:
                logger.warning("repository %s changed while applying the rename; kept its source row", source["_id"])

    logger.info("wrote %d repository row(s) to group %s", len(documents), group)
    print(f"done. next: uv run python -m pauk.cli publish graph --group {group}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--csv", type=Path, default=Path("itmo-github-repos.csv"))
    parser.add_argument("--plan", type=Path, default=Path("data/reports/curated-repos-plan.json"))
    parser.add_argument("--report", type=Path,
                        default=Path("data/reports/curated-repos-unmatched.md"))
    # No default: apply falls back to the group recorded in the plan, and a
    # default here would always win over it, silently retagging the import.
    parser.add_argument("--group", default=None,
                        help="group to write under (plan: today's date; apply: the plan's group)")
    parser.add_argument("--confidence", nargs="+", default=["high"],
                        help="which CSV confidence levels to import (default: high)")
    parser.add_argument("--yes", action="store_true", help="skip the write confirmation")
    parser.add_argument("command", choices=("plan", "apply", "backfill"))
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    client = get_mongo_client(settings)
    try:
        db = client[settings.mongo_db]
        if args.command == "plan":
            command_plan(args, settings, db)
        elif args.command == "backfill":
            command_backfill(args, settings, db)
        else:
            command_apply(args, settings, db)
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(main())
