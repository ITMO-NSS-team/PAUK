import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime
from functools import partial

from pauk.models import CodeLink, GitHubProfile, Publication, RepoLink, Repository
from pauk.models.processing import ProcessingState, ProcessingStatus
from pauk.redaction import redact_text
from pauk.sources.base import HttpRequestError
from pauk.sources.github import GitHubClient
from pauk.storage.prepared import PreparedRowMissing, PreparedWriteConflict
from pauk.storage.readme import store_readme
from pauk.urls import (
    GITHUB_ID_PREFIX,
    RepositoryCitation,
    RepositoryLookup,
    github_owner_name,
    github_repo_id,
    normalize_repo_url,
)

from .base import EnrichmentStage

logger = logging.getLogger(__name__)

REPOSITORY_METADATA_FIELDS = (
    "url", "name", "github_id", "description", "stars_num", "topics", "language",
    "forks_num", "archived", "is_fork", "last_updated", "license", "has_readme",
    "owner_login", "access_date", "keep_id_on_rename", "auto_department_ids",
)
OWNER_PROFILE_FIELDS = ("html_url", "type", "name", "description", "location", "company", "profile_fetched")


def _payload_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def github_repo_metadata(payload: dict) -> dict:
    spdx = (payload.get("license") or {}).get("spdx_id")
    return {
        "url": payload.get("html_url"),
        "name": payload.get("name"),
        "github_id": payload.get("id"),
        "description": payload.get("description"),
        "stars_num": payload.get("stargazers_count"),
        "topics": payload.get("topics") or [],
        "language": payload.get("language"),
        "forks_num": payload.get("forks_count"),
        "archived": payload.get("archived"),
        "is_fork": payload.get("fork"),
        "last_updated": _payload_date(payload.get("pushed_at") or payload.get("updated_at")),
        "license": spdx if spdx and spdx != "NOASSERTION" else None,
        "owner_login": (payload.get("owner") or {}).get("login"),
    }


@dataclass(frozen=True)
class _CheckedCitation:
    repository_id: str | None
    status: str
    error: str | None = None


def _resolve_repo_id(link: CodeLink, lookup: RepositoryLookup,
                     checked: _CheckedCitation | None = None) -> str | None:
    if link.repository_github_id is not None:
        return next(iter(lookup.matches(link.url, link.repository_github_id)), None)
    if checked is not None:
        return checked.repository_id
    if (repo_id := github_repo_id(link.url)) is None:
        return None
    matches = lookup.matches(link.url)
    if not matches:
        return repo_id
    if len(matches) == 1:
        return next(iter(matches))
    return None


def _repository_lookup(repositories: dict[str, Repository]) -> RepositoryLookup:
    lookup = RepositoryLookup()
    for repo in repositories.values():
        lookup.add(repo.id, repo.url, repo.cited_urls, repo.merged_ids, github_id=repo.github_id)
    return lookup


def _fold_into(winner: Repository, loser: Repository) -> None:
    """Carry publication claims and citations into the retained row."""
    if winner.github_id is not None and loser.github_id not in (None, winner.github_id):
        raise PreparedWriteConflict(f"Repositories {winner.id} and {loser.id} have different GitHub IDs")
    winner.merge_publication_claims(loser)
    winner.cited_urls = list(dict.fromkeys([
        *winner.cited_urls, *loser.cited_urls,
    ]))


def _canonical_repo_id(repo: Repository) -> str:
    """Keep keys fixed once a repository has shared an address with another."""
    if repo.keep_id_on_rename or repo.id.startswith(GITHUB_ID_PREFIX):
        return repo.id
    if repo.owner_login and repo.name:
        return f"github_{repo.owner_login.lower()}_{repo.name.lower()}"
    return repo.id


class RepositoriesStage(EnrichmentStage):
    name = "repositories"
    progress_label = "Repositories: retrieving metadata and README status from GitHub"

    def _row_in_scope(self, row: RepoLink) -> bool:
        if self.selection is None:
            return True
        if self.selection.entity in {"repo_links", "publications"}:
            return row.publication_id in self.selection.ids
        return self.selection.entity == "repositories"

    def _enrich_repository(self, client: GitHubClient, repo: Repository, owner: str,
                           name: str, source_url: str, profiles: dict[str, GitHubProfile],
                           state: ProcessingState | None,
                           pending_orgs: set[str], *, payload: dict | None = None,
                           check_readme: bool = True) -> tuple[str, str | None]:
        """Fetch metadata and retain the source URL in the raw record."""
        fetched = False
        try:
            if payload is None:
                payload = client.get_repository(owner, name)
            if repo.github_id is not None and payload.get("id") != repo.github_id:
                raise ValueError(f"GitHub repository identity changed for {source_url}")
            fetched = True
            self.raw.append("github", payload, {"repository": source_url})
            meta = github_repo_metadata(payload)
            repo.url = meta["url"] or source_url
            repo.name = meta["name"] or name
            # Dedup uses the stable GitHub ID across renames and transfers.
            repo.github_id = meta["github_id"]
            for field in ("description", "stars_num", "topics", "language", "forks_num",
                          "archived", "is_fork", "last_updated", "license", "owner_login"):
                setattr(repo, field, meta[field])
            if check_readme:
                repo.has_readme = client.has_readme(
                    owner, name, on_result=lambda readme: store_readme(self.config.cache_dir / "readmes", repo.url, readme),
                )
            repo.access_date = date.today()
            owner_data = payload.get("owner") or {}
            if repo.owner_login:
                profile_id = f"github_{repo.owner_login.lower()}"
                known = profiles.get(profile_id)
                if known is None:
                    known = GitHubProfile(id=profile_id, login=repo.owner_login)
                    profiles[profile_id] = known
                # Update the owner stub in place to keep known emails and commit names.
                known.html_url = owner_data.get("html_url") or known.html_url
                known.type = (owner_data.get("type") or "").lower() or known.type
                if known.type == "organization":
                    pending_orgs.add(profile_id)
            repo.processing[self.name] = ProcessingState(
                status=ProcessingStatus.COMPLETED,
                attempts=(state.attempts if state else 0) + 1,
                finished_at=datetime.now(UTC),
                result_count=1,
            )
            return "available", None
        except Exception as exc:
            error = redact_text(exc)
            self._record_failure(repo, state, error)
            # A later README failure cannot turn a fetched repository into a 404.
            if fetched:
                return "available", None
            status = "not_found" if isinstance(exc, HttpRequestError) and exc.status_code == 404 else "failed"
            return status, error

    def _record_failure(self, repo: Repository, state: ProcessingState | None, error: str | None) -> None:
        repo.processing[self.name] = ProcessingState(
            status=ProcessingStatus.FAILED,
            attempts=(state.attempts if state else 0) + 1,
            finished_at=datetime.now(UTC),
            error=error,
        )

    @staticmethod
    def _queue_unfilled_organization(repo: Repository, profiles: dict[str, GitHubProfile],
                                     pending_orgs: set[str]) -> None:
        if repo.owner_login:
            profile_id = f"github_{repo.owner_login.lower()}"
            profile = profiles.get(profile_id)
            if profile and (profile.type or "").casefold() == "organization" and not profile.profile_fetched:
                pending_orgs.add(profile_id)

    def _refresh_organizations(self, client: GitHubClient, profiles: dict[str, GitHubProfile],
                               pending_orgs: set[str]) -> None:
        pending = {profiles[key].login.lower(): profiles[key] for key in sorted(pending_orgs)}
        if not pending:
            return
        with self.request_window(client, label=f"Repositories: loading {len(pending)} GitHub organizations",
                                 done=0, total=0, show_elapsed=True, shared_progress=True,
                                 independent_cancel=True):
            self._progress_checkpoint()
            organizations = client.get_users(pending)
        self._progress_checkpoint()
        if self.check_cancel is not None:
            self._report_progress("Repositories: applying organization profiles", 0, 0)
        for login, org in organizations.items():
            profile = pending[login]
            if isinstance(org, HttpRequestError):
                logger.warning("repositories: could not fetch GitHub organization %s: %s", login, org)
                continue
            self.raw.append("github_user", org, {"login": profile.login})
            profile.name = org.get("name") or profile.name
            profile.description = org.get("description") or org.get("bio") or profile.description
            profile.location = org.get("location") or profile.location
            profile.company = org.get("company") or profile.company
            profile.profile_fetched = True

    def _pending_repository_urls(
        self, rows: list[RepoLink], repositories: dict[str, Repository],
        unlinked: dict[str, list[Repository]], lookup: RepositoryLookup,
    ) -> dict[str, str]:
        pending: dict[str, str] = {}
        for row in rows:
            for link in row.links:
                repo_id = _resolve_repo_id(link, lookup)
                if repo_id is None or not self.in_scope("repositories", repo_id):
                    continue
                repo = repositories.get(repo_id)
                if repo is None or self.needs_attempt(repo.processing.get(self.name)):
                    current_url = repo.url if repo and github_repo_id(repo.url) else link.url
                    pending.setdefault(repo_id, current_url)
        for url_id, group in unlinked.items():
            url = group[0].url
            pending.setdefault(_resolve_repo_id(CodeLink(url=url), lookup) or url_id, url)
        return pending

    def _citations_to_check(
        self, rows: list[RepoLink], repositories: dict[str, Repository], lookup: RepositoryLookup,
    ) -> set[tuple[str, str]]:
        """Verify unbound citations before using an existing repository's identity."""
        citations = set()
        for row in rows:
            for link in row.links:
                if link.repository_github_id is not None:
                    continue
                url = normalize_repo_url(link.url)
                derived_id = github_repo_id(url)
                matches = lookup.matches(url)
                if derived_id is None:
                    continue
                if not any(self.in_scope("repositories", repo_id) for repo_id in matches | {derived_id}):
                    continue
                if not matches or any(
                    repositories[repo_id].github_id is not None
                    or self.needs_attempt(repositories[repo_id].processing.get(self.name))
                    or normalize_repo_url(repositories[repo_id].url) != url
                    for repo_id in matches
                ):
                    citations.add((row.publication_id, url))
        return citations

    def _check_citations(
        self, client: GitHubClient, citations: set[str], repositories: dict[str, Repository],
        original: dict[str, Repository], lookup: RepositoryLookup,
    ) -> tuple[dict[str, _CheckedCitation], dict[str, tuple[str, dict]], dict[str, dict]]:
        checked = {}
        fetched = {}
        moved = {}
        payloads = []
        for url in sorted(citations):
            owner, name = github_owner_name(url)
            try:
                payload = client.get_repository(owner, name)
            except Exception as exc:
                status = "not_found" if isinstance(exc, HttpRequestError) and exc.status_code == 404 else "failed"
                checked[url] = _CheckedCitation(None, status, redact_text(exc))
                continue
            if not isinstance(payload, dict):
                checked[url] = _CheckedCitation(None, "failed", "Invalid GitHub repository response")
                continue
            actual_url = payload.get("html_url") or url
            github_id = payload.get("id")
            canonical_id = github_repo_id(actual_url) if isinstance(actual_url, str) else None
            if canonical_id is None or type(github_id) is not int or github_id <= 0:
                checked[url] = _CheckedCitation(None, "failed", "GitHub returned no repository identity")
                continue
            payloads.append((url, name, actual_url, canonical_id, github_id, payload))

        if payloads:
            for record in self.prepared.db.repositories.find({"$or": [
                {"_id": {"$in": sorted({item[3] for item in payloads})}},
                {"url": {"$in": sorted({item[2] for item in payloads})}},
                {"github_id": {"$in": sorted({item[4] for item in payloads})}},
            ]}):
                repo = Repository.model_validate(record)
                if repo.id not in repositories:
                    original[repo.id] = repo.model_copy(deep=True)
                    repositories[repo.id] = repo
                    lookup.add(repo.id, repo.url, repo.cited_urls, repo.merged_ids, github_id=repo.github_id)

        for url, name, actual_url, canonical_id, github_id, payload in payloads:
            same_identity = lookup.matches(url, github_id)
            occupant = repositories.get(canonical_id)
            if same_identity:
                repo_id = next(iter(same_identity))
            elif occupant and occupant.github_id not in (None, github_id):
                repo_id = f"{GITHUB_ID_PREFIX}{github_id}"
            else:
                source_stub = repositories.get(github_repo_id(url))
                if (occupant is None and source_stub is not None and source_stub.github_id is None
                        and normalize_repo_url(source_stub.url) == url):
                    repo_id = source_stub.id
                else:
                    repo_id = canonical_id
            if not self.in_scope("repositories", repo_id):
                checked[url] = _CheckedCitation(None, "available")
                continue
            for other_id in sorted(lookup.citation_matches(actual_url)):
                other = repositories.get(other_id)
                if (other is None or other.github_id in (None, github_id)
                        or normalize_repo_url(other.url) != normalize_repo_url(actual_url)):
                    continue
                try:
                    if other_id not in moved:
                        moved[other_id] = self._find_moved_repository(client, other, repositories, lookup)
                except (HttpRequestError, ValueError) as exc:
                    checked[url] = _CheckedCitation(None, "failed", redact_text(exc))
                    break
            else:
                if repo_id not in repositories:
                    repo = next(self.prepared.get_models("repositories", [repo_id], Repository), None)
                    if repo is not None:
                        original[repo_id] = repo.model_copy(deep=True)
                    repo = repo or Repository(id=repo_id, name=name, url=actual_url, github_id=github_id)
                    repositories[repo_id] = repo
                    lookup.add(repo.id, repo.url, repo.cited_urls, repo.merged_ids, github_id=repo.github_id)
                checked[url] = _CheckedCitation(repo_id, "available")
                fetched.setdefault(repo_id, (url, payload))
        return checked, fetched, moved

    def _find_moved_repository(self, client: GitHubClient, repo: Repository,
                               repositories: dict[str, Repository], lookup: RepositoryLookup) -> dict:
        payload = client.get_repository_by_id(repo.github_id)
        url = payload.get("html_url") if isinstance(payload, dict) else None
        if (not isinstance(url, str) or not github_repo_id(url) or payload.get("id") != repo.github_id
                or normalize_repo_url(url) == normalize_repo_url(repo.url)):
            raise ValueError(f"GitHub could not confirm the new address of repository {repo.github_id}")
        if any(
            repositories[key].github_id != repo.github_id
            and normalize_repo_url(repositories[key].url) == normalize_repo_url(url)
            for key in lookup.matches(url)
        ) or self.prepared.db.repositories.find_one({"url": url, "github_id": {"$ne": repo.github_id}}, {"_id": 1}):
            raise ValueError(f"The new address of repository {repo.github_id} is already in use")
        return payload

    def _unlinked_repositories(
        self, repositories: dict[str, Repository],
    ) -> dict[str, list[Repository]]:
        """Group repositories awaiting enrichment by URL, including curated imports.

        Multiple IDs can refer to the same URL. Keep all rows so they can be merged.
        """
        found: dict[str, list[Repository]] = defaultdict(list)
        for repo in repositories.values():
            url_id = github_repo_id(repo.url)
            if url_id is None or not self.in_scope("repositories", repo.id):
                continue
            if not self.needs_attempt(repo.processing.get(self.name)):
                continue
            found[url_id].append(repo)
        return dict(found)

    def _fold_duplicates(self, rows: list[Repository],
                         repositories: dict[str, Repository]) -> Repository:
        """Prefer fetched metadata and keep prior IDs for graph edge resolution."""
        def rank(repo: Repository) -> tuple[int, int, str]:
            return (0 if repo.github_id else 1,
                    0 if self.name in repo.processing else 1,
                    repo.id)

        winner, *losers = sorted(rows, key=rank)
        for loser in losers:
            _fold_into(winner, loser)
            winner.merged_ids = list(dict.fromkeys([
                *winner.merged_ids, loser.id, *loser.merged_ids,
            ]))
            repositories.pop(loser.id, None)
        return winner

    def _refresh_publication_claims(
        self, repositories: dict[str, Repository], current: list[RepoLink],
        lookup: RepositoryLookup, checked: dict[tuple[str, str], _CheckedCitation],
        deferred_citations: set[tuple[str, str]],
    ) -> None:
        """Refresh tracked automatic claims from the latest completed verdicts."""
        rows = {row.publication_id: row for row in current}
        refreshed_ids = set(rows)
        for pub in self.prepared.get_models("publications", rows, Publication, in_group=True):
            state = pub.processing.get("link_relevance")
            if state is None:
                continue
            if (state.status not in {ProcessingStatus.COMPLETED, ProcessingStatus.COMPLETED_EMPTY}
                    or (state.request_key is not None and state.request_key != rows[pub.id].relevance_key(pub.title))):
                refreshed_ids.discard(pub.id)
        for row in current:
            if any(
                link.is_relevant is True
                and not link.url_ambiguous
                and github_repo_id(link.url) is not None
                and (
                    (link.repository_github_id is None and (
                        link.availability in {"not_found", "failed"}
                        or link.repository_history_pending
                        or (row.publication_id, normalize_repo_url(link.url)) in deferred_citations
                    ))
                    or _resolve_repo_id(link, lookup, checked.get((row.publication_id, normalize_repo_url(link.url)))) is None
                )
                for link in row.links
            ):
                refreshed_ids.discard(row.publication_id)

        for repo in repositories.values():
            if self.in_scope("repositories", repo.id):
                repo.drop_automatic_claims(refreshed_ids)
        for row in current:
            if row.publication_id not in refreshed_ids:
                continue
            for link in row.links:
                repo_id = _resolve_repo_id(link, lookup, checked.get((row.publication_id, normalize_repo_url(link.url))))
                if repo_id is None or not self.in_scope("repositories", repo_id):
                    continue
                repo = repositories.get(repo_id)
                if repo is not None and link.is_relevant is True and not link.url_ambiguous:
                    repo.add_automatic_publication(row.publication_id)

    def _fill_department_ids(self, repositories: dict[str, Repository]) -> None:
        publication_ids = {key for repo in repositories.values() for key in repo.automatic_publication_ids}
        pub_departments = {
            row["id"]: row.get("department_ids") or []
            for row in self.prepared.get_rows("publications", publication_ids, in_group=True)
        }
        for repo in repositories.values():
            old_auto = set(repo.auto_department_ids)
            repo.recalculate_auto_departments(pub_departments)
            manual = [d for d in repo.department_ids if d not in old_auto]
            repo.department_ids = list(dict.fromkeys([*repo.auto_department_ids, *manual]))

    def _save_repositories(self, repositories: dict[str, Repository], original: dict[str, Repository],
                           local_ids: set[str], cited_ids: set[str]) -> None:
        retired_ids = local_ids - repositories.keys()
        retired_rows = {row["id"]: row for row in self.prepared.get_rows(
            "repositories", retired_ids, in_group=True, include_version=True,
        )}
        for repo in sorted(repositories.values(), key=lambda row: row.id not in original):
            self._save_repository(repo, original, [retired_rows[key] for key in repo.merged_ids if key in retired_rows],
                                  in_group=repo.id in local_ids,
                                  claim_group=repo.id in cited_ids and repo.id not in local_ids)

    def _save_repository(self, repo: Repository, original: dict[str, Repository], source_rows: list[dict], *,
                         in_group: bool, claim_group: bool) -> None:
        before = original.get(repo.id)
        sources = [Repository.model_validate(row) for row in source_rows]
        previously_automatic = {key for source in sources for key in original[source.id].automatic_publication_ids}
        previously_auto_departments = {
            key for source in sources for key in original[source.id].auto_department_ids
        }
        if before is not None:
            previously_automatic.update(before.automatic_publication_ids)
            previously_auto_departments.update(before.auto_department_ids)
        removed = previously_automatic.difference(repo.automatic_publication_ids)
        added = [key for key in repo.automatic_publication_ids if key not in previously_automatic]
        changed = {
            field: getattr(repo, field) for field in REPOSITORY_METADATA_FIELDS
            if before is None or getattr(repo, field) != getattr(before, field)
        }
        cited = [url for url in repo.cited_urls if before is None or url not in before.cited_urls]
        aliases = [key for key in repo.merged_ids if before is None or key not in before.merged_ids]
        departments = [
            key for key in repo.department_ids if before is None or key not in before.department_ids
        ]
        state = repo.processing.get(self.name)
        if before is not None and state == before.processing.get(self.name):
            state = None
        has_changes = any((changed, removed, added, cited, aliases, departments, sources, state))
        if before is not None and not (has_changes or claim_group):
            return

        def update(current: Repository) -> None:
            if repo.github_id is not None and current.github_id not in (None, repo.github_id):
                raise PreparedWriteConflict(f"Repository {repo.id} has a different GitHub ID; retry enrichment")
            for field, value in changed.items():
                setattr(current, field, value)
            if state is not None:
                current.processing[self.name] = state
            for source in sources:
                _fold_into(current, source)
                current.contributors = list(dict.fromkeys([*current.contributors, *source.contributors]))
                current.department_ids = list(dict.fromkeys([*current.department_ids, *source.department_ids]))
                for stage, source_state in source.processing.items():
                    current.processing.setdefault(stage, source_state)
            current.cited_urls = list(dict.fromkeys([*current.cited_urls, *cited]))
            current.merged_ids = list(dict.fromkeys([*current.merged_ids, *aliases]))
            current.department_ids = list(dict.fromkeys([*current.department_ids, *departments]))
            current.drop_automatic_claims(removed)
            for key in added:
                current.add_automatic_publication(key)
            manual = [key for key in current.department_ids if key not in previously_auto_departments]
            current.auto_department_ids = repo.auto_department_ids
            current.department_ids = list(dict.fromkeys([*repo.auto_department_ids, *manual]))

        seed = None
        if before is None:
            seed = repo.model_copy(update={
                "publication_ids": [], "automatic_publication_ids": [], "curated_publication_ids": [],
                "contributors": [], "department_ids": [], "auto_department_ids": [], "processing": {},
            })
        try:
            self.prepared.modify_model(
                "repositories", repo.id, Repository, update, create=seed, in_group=in_group,
            )
        except PreparedRowMissing:
            if before is not None and repo.keep_id_on_rename and repo.url != before.url:
                raise
            return
        for row in source_rows:
            self.prepared.detach_row("repositories", row["id"], row.get("_version"))

    def _save_profiles(self, profiles: dict[str, GitHubProfile], original: dict[str, GitHubProfile]) -> None:
        for profile in profiles.values():
            before = original.get(profile.id)
            baseline = before or GitHubProfile(id=profile.id, login=profile.login)
            changed = {field: getattr(profile, field) for field in OWNER_PROFILE_FIELDS
                       if getattr(profile, field) != getattr(baseline, field)}
            if before is not None and not changed:
                continue

            def update(current: GitHubProfile, changed=changed) -> None:
                for field, value in changed.items():
                    setattr(current, field, value)

            try:
                self.prepared.modify_model(
                    "github_profiles", profile.id, GitHubProfile, update,
                    create=profile if before is None else None, in_group=before is not None,
                )
            except PreparedRowMissing:
                continue

    def _add_repository_context(self, rows: list[RepoLink], repositories: dict[str, Repository]) -> None:
        urls = {key for row in rows for link in row.links if (key := github_repo_id(link.url))}
        pinned = {link.repository_github_id for row in rows for link in row.links
                  if link.repository_github_id is not None}
        legacy = {row.publication_id for row in rows if any(
            link.repository_github_id is None and github_repo_id(link.url) for link in row.links
        )}
        history_urls = {normalize_repo_url(link.url) for row in rows for link in row.links
                        if link.needs_repository_history}
        urls.update(row["id"] for row in self.prepared.repository_history(history_urls))
        for repo in self.prepared.get_models("repositories", urls - repositories.keys(), Repository, include_merged=True):
            repositories.setdefault(repo.id, repo)
        if pinned or legacy:
            for record in self.prepared.db.repositories.find({"$or": [
                {"github_id": {"$in": sorted(pinned)}},
                {"automatic_publication_ids": {"$in": sorted(legacy)}},
            ]}):
                repo = Repository.model_validate(record)
                repositories.setdefault(repo.id, repo)

    def run(self) -> dict[str, int]:
        with self._progress_scope():
            return self._run()

    def _run(self) -> dict[str, int]:
        rows = [row for row in self.prepared.read_models("repo_links", RepoLink) if self._row_in_scope(row)]
        repositories = {
            repository.id: repository for repository in self.prepared.read_models("repositories", Repository)
        }
        local_ids = set(repositories)
        self._add_repository_context(rows, repositories)
        lookup = _repository_lookup(repositories)
        claims = defaultdict(set)
        for repo in repositories.values():
            for publication_id in repo.automatic_publication_ids:
                claims[publication_id].add(repo.id)
        prior_identity = {}
        for row in rows:
            pinned = {link.repository_citation[0] for link in row.links if link.repository_github_id is not None}
            for link in row.links:
                url, github_id = link.repository_citation
                if github_id is None and url not in pinned:
                    github_id = lookup.claimed_github_id(link.url, claims.get(row.publication_id, ()))
                    if github_id is not None:
                        prior_identity[row.publication_id, url] = github_id
                        link.bind_repository(github_id)
        profiles = {profile.id: profile for profile in self.prepared.read_models("github_profiles", GitHubProfile)}
        original_repositories = {key: repo.model_copy(deep=True) for key, repo in repositories.items()}
        original_profiles = {key: profile.model_copy(deep=True) for key, profile in profiles.items()}
        client = GitHubClient(self.config.request_timeout, self.config.github_token)
        changed = 0
        attempted_repo_ids: set[str] = set()
        availability: dict[str, tuple[str, str | None]] = {}
        # Save the lookup keys before GitHub redirects can change repo.url.
        unlinked = self._unlinked_repositories({key: repositories[key] for key in local_ids})
        pending_orgs: set[str] = set()
        if self.selection is None or self.selection.entity == "repositories":
            for key in local_ids:
                repo = repositories[key]
                if self.in_scope("repositories", repo.id):
                    self._queue_unfilled_organization(repo, profiles, pending_orgs)
        pending = self._pending_repository_urls(rows, repositories, unlinked, lookup)
        citations = self._citations_to_check(rows, repositories, lookup)
        cited_urls = {url for _, url in citations}
        with self.request_window(client, label="Repositories: loading GitHub metadata",
                                 done=0, total=0, show_elapsed=True, shared_progress=True,
                                 independent_cancel=True) as on_batch:
            pairs = (pair for url in (*pending.values(), *cited_urls) if (pair := github_owner_name(url)))
            if on_batch is None:
                client.prefetch_repositories(pairs)
            else:
                client.prefetch_repositories(pairs, on_batch=on_batch)
            checked_urls, fetched, moved = self._check_citations(
                client, cited_urls, repositories, original_repositories, lookup,
            )
        checked = {key: checked_urls[key[1]] for key in citations}
        total = len(moved) + sum(len(row.links) for row in rows) + len(unlinked)
        with (
            self.progress_bar(total=total, label="Repositories: processing candidates",
                              unit="candidate", report_progress=True) as progress,
            self.request_window(client, label="Repositories: processing candidates", done=0, total=total,
                                shared_progress=True, independent_cancel=True,
                                on_wait_progress=partial(progress.report, force=False)),
        ):
            if total:
                progress.report(force=self.check_cancel is None)
            for repo_id, payload in progress.track(moved.items()):
                repo = repositories[repo_id]
                previous_url = repo.url
                owner, name = github_owner_name(payload["html_url"])
                attempted_repo_ids.add(repo_id)
                if previous_id := github_repo_id(previous_url):
                    attempted_repo_ids.add(previous_id)
                availability[repo_id] = self._enrich_repository(
                    client, repo, owner, name, previous_url, profiles, repo.processing.get(self.name), pending_orgs,
                    payload=payload, check_readme=False,
                )
                if repo.processing[self.name].status != ProcessingStatus.COMPLETED:
                    raise PreparedWriteConflict(f"Could not update the address of {repo_id}; retry enrichment")
                repo.keep_id_on_rename = True
                if previous_url not in repo.cited_urls:
                    repo.cited_urls.append(previous_url)
                changed += 1
            resolved: dict[tuple[str, RepositoryCitation], str] = {}
            for row in rows:
                for link in progress.track(row.links):
                    url = link.url.rstrip("/")
                    key = row.publication_id, normalize_repo_url(url)
                    citation = checked.get(key)
                    repo_id = _resolve_repo_id(link, lookup, citation)
                    failed = citation is not None and citation.status != "available"
                    if repo_id is None and failed:
                        # Keep retryable stubs for new URLs without rebinding a known repository.
                        source_id = github_repo_id(url)
                        stub = repositories.get(source_id)
                        if source_id is not None and (
                            (stub is None and not lookup.citation_matches(url))
                            or (stub is not None and stub.github_id is None
                                and normalize_repo_url(stub.url) == key[1])
                        ):
                            repo_id = source_id
                    if repo_id is None or not self.in_scope("repositories", repo_id):
                        continue
                    resolved[row.publication_id, link.repository_citation] = repo_id
                    request_url, payload = fetched.get(repo_id, (pending.get(repo_id, url), None))
                    owner, name = github_owner_name(request_url)
                    repo = repositories.get(repo_id)
                    if repo is not None:
                        if url not in repo.cited_urls:
                            repo.cited_urls.append(url)
                        state = repo.processing.get(self.name)
                        address_changed = payload is not None and payload.get("html_url") and (
                            normalize_repo_url(payload["html_url"]) != normalize_repo_url(repo.url)
                        )
                        if not self.needs_attempt(state) and not address_changed:
                            self._queue_unfilled_organization(repo, profiles, pending_orgs)
                            if state.status == ProcessingStatus.COMPLETED:
                                availability[repo_id] = ("available", None)
                            continue
                    else:
                        repo = Repository(
                            id=repo_id,
                            url=url,
                            name=name,
                            cited_urls=[url],
                        )
                        repositories[repo_id] = repo
                        state = None
                    if repo_id in attempted_repo_ids:
                        continue
                    attempted_repo_ids.add(repo_id)
                    attempted_repo_ids.add(github_repo_id(repo.url) or repo_id)
                    if failed:
                        self._record_failure(repo, state, citation.error)
                        availability[repo_id] = citation.status, citation.error
                    else:
                        availability[repo_id] = self._enrich_repository(
                            client, repo, owner, name, request_url, profiles, state, pending_orgs, payload=payload,
                        )
                    changed += 1

            folded_ids: dict[str, str] = {}
            for url_id, group in progress.track(sorted(unlinked.items())):
                repo = self._fold_duplicates(group, repositories)
                folded_ids.update((row.id, repo.id) for row in group if row.id != repo.id)
                if url_id in attempted_repo_ids:
                    continue
                attempted_repo_ids.add(url_id)
                owner, name = github_owner_name(repo.url)
                self._enrich_repository(client, repo, owner, name, repo.url,
                                        profiles, repo.processing.get(self.name),
                                        pending_orgs)
                changed += 1
        self._refresh_organizations(client, profiles, pending_orgs)
        if self.check_cancel is not None:
            self._report_progress("Repositories: preparing results", 0, 0)
        current = list(self.prepared.get_models(
            "repo_links", [row.publication_id for row in rows], RepoLink, in_group=True,
        ))
        # A GitHub lookup can reveal another identity for this address.
        lookup = _repository_lookup(repositories)

        def needs_history(key: tuple[str, str], link: CodeLink) -> bool:
            if not link.needs_repository_history:
                return False
            citation = checked.get(key)
            return (link.availability != "unchecked" or citation is None or citation.repository_id is None
                    or lookup.has_citation_conflict(link.url))

        deferred_citations = {
            key for row in rows for link in row.links
            if needs_history(key := (row.publication_id, normalize_repo_url(link.url)), link)
        }

        def link_result(publication_id: str, link: CodeLink) -> tuple[tuple[str, str | None] | None, int | None]:
            url, saved_id = link.repository_citation
            key = publication_id, url
            github_id = saved_id if saved_id is not None else prior_identity.get(key)
            repo_id = resolved.get((publication_id, (url, github_id)))
            repo = repositories.get(folded_ids.get(repo_id, repo_id)) if repo_id else None
            if link.repository_github_id is None and key not in prior_identity and (
                key in deferred_citations or needs_history(key, link)
            ):
                # Publishing can recover the original identity from the graph.
                return None, None
            if repo is not None and link.repository_github_id not in (None, repo.github_id):
                return None, None
            if github_id is None and (citation := checked.get(key)) is not None:
                if citation.repository_id is None and citation.status == "available":
                    return None, None
                result = citation.status, citation.error
            else:
                result = availability.get(repo_id) if repo_id else None
            github_id = github_id if repo_id else None
            if github_id is None and repo is not None and result and result[0] == "available":
                github_id = repo.github_id
            return result, github_id

        def update_availability(row: RepoLink) -> None:
            for link in row.links:
                needs_history = link.needs_repository_history
                result, github_id = link_result(row.publication_id, link)
                if result is not None:
                    link.availability, link.availability_error = result
                if github_id is not None and link.repository_github_id is None:
                    key = row.publication_id, normalize_repo_url(link.url)
                    if needs_history and key not in prior_identity:
                        link.repository_candidate_github_id = github_id
                    else:
                        link.bind_repository(github_id)

        to_update = [row for row in current if any(
            link_result(row.publication_id, link) != (None, None) for link in row.links
        )]
        for row in to_update:
            update_availability(row)
        self._refresh_publication_claims(repositories, current, lookup, checked, deferred_citations)
        # Collapse aliases to satisfy Neo4j's unique Repository.url constraint.
        canonical: dict[str, Repository] = {}
        resolved_ids = {folded_ids.get(repo_id, repo_id) for repo_id in resolved.values()}
        cited_ids = set()
        for repo in repositories.values():
            canonical_id = _canonical_repo_id(repo)
            if repo.id in resolved_ids:
                cited_ids.add(canonical_id)
            winner = canonical.get(canonical_id)
            if winner is None:
                # Published edges may still reference the original ID.
                winner, aliases = repo, [*repo.merged_ids, repo.id]
                repo.id = canonical_id
                canonical[canonical_id] = repo
            else:
                _fold_into(winner, repo)
                aliases = [*winner.merged_ids, repo.id, *repo.merged_ids]
            # A prior alias can become the canonical ID.
            winner.merged_ids = [
                alias for alias in dict.fromkeys(aliases) if alias != canonical_id
            ]
        owners = {}
        for repo in canonical.values():
            if repo.github_id is not None:
                url = normalize_repo_url(repo.url)
                if owners.setdefault(url, repo.github_id) != repo.github_id:
                    raise PreparedWriteConflict(f"Different GitHub repositories still use {url}; retry enrichment")
        if self.check_cancel is not None:
            self._report_progress("Repositories: saving results", 0, 0)
            self._progress_checkpoint()
        elif self.on_progress is not None:
            # Legacy reporters can only check for cancellation by being called.
            self.on_progress("Repositories: saving results", 0, 1)
        self._fill_department_ids(canonical)
        self._save_repositories(canonical, original_repositories, local_ids, cited_ids)
        for row in to_update:
            try:
                self.prepared.modify_model("repo_links", row.publication_id, RepoLink,
                                           update_availability, in_group=True)
            except PreparedRowMissing:
                continue
        self._save_profiles(profiles, original_profiles)
        self._finish_saved_progress(progress.report)
        return {"repositories": changed, "github_profiles": len(profiles)}
