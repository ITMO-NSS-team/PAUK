import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime

from pauk.models import GitHubProfile, Publication, RepoLink, Repository
from pauk.models.processing import ProcessingState, ProcessingStatus
from pauk.redaction import redact_text
from pauk.sources.base import HttpRequestError
from pauk.sources.github import GitHubClient
from pauk.storage.prepared import PreparedRowMissing
from pauk.urls import RepositoryLookup, github_owner_name, github_repo_id, normalize_repo_url

from .base import EnrichmentStage

logger = logging.getLogger(__name__)

REPOSITORY_METADATA_FIELDS = (
    "url", "name", "github_id", "description", "stars_num", "topics", "language",
    "forks_num", "archived", "is_fork", "last_updated", "license", "has_readme",
    "owner_login", "access_date",
)
OWNER_PROFILE_FIELDS = ("html_url", "type", "name", "description", "location", "company", "profile_fetched")


def _payload_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except ValueError:
        return None


@dataclass(frozen=True)
class _CheckedCitation:
    repository_id: str | None
    status: str
    error: str | None = None


def _resolve_repo_id(url: str, lookup: RepositoryLookup,
                     checked: dict[str, _CheckedCitation] | None = None) -> str | None:
    if checked and (citation := checked.get(normalize_repo_url(url))) is not None:
        return citation.repository_id
    if (repo_id := github_repo_id(url)) is None:
        return None
    matches = lookup.matches(url)
    if not matches:
        return repo_id
    if len(matches) == 1:
        return next(iter(matches))
    return None


def _fold_into(winner: Repository, loser: Repository) -> None:
    """Carry publication claims and citations into the retained row."""
    winner.merge_publication_claims(loser)
    winner.cited_urls = list(dict.fromkeys([
        *winner.cited_urls, *loser.cited_urls,
    ]))


def _canonical_repo_id(repo: Repository) -> str:
    """Derive the canonical ID from GitHub's current owner and name."""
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
                           pending_orgs: set[str], *, payload: dict | None = None) -> tuple[str, str | None]:
        """Fetch metadata and retain the source URL in the raw record."""
        fetched = False
        try:
            if payload is None:
                payload = client.get_repository(owner, name)
            fetched = True
            self.raw.append("github", payload, {"repository": source_url})
            repo.url = payload.get("html_url") or source_url
            repo.name = payload.get("name") or name
            # Dedup uses the stable GitHub ID across renames and transfers.
            repo.github_id = payload.get("id")
            repo.description = payload.get("description")
            repo.stars_num = payload.get("stargazers_count")
            repo.topics = payload.get("topics") or []
            repo.language = payload.get("language")
            repo.forks_num = payload.get("forks_count")
            repo.archived = payload.get("archived")
            repo.is_fork = payload.get("fork")
            # Use push time to exclude metadata edits from code activity.
            repo.last_updated = _payload_date(payload.get("pushed_at"))
            repo.license = (payload.get("license") or {}).get("spdx_id")
            repo.has_readme = client.has_readme(owner, name)
            owner_data = payload.get("owner") or {}
            repo.owner_login = owner_data.get("login")
            repo.access_date = date.today()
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
            repo.processing[self.name] = ProcessingState(
                status=ProcessingStatus.FAILED,
                attempts=(state.attempts if state else 0) + 1,
                finished_at=datetime.now(UTC),
                error=redact_text(exc),
            )
            # A later README failure cannot turn a fetched repository into a 404.
            if fetched:
                return "available", None
            status = "not_found" if isinstance(exc, HttpRequestError) and exc.status_code == 404 else "failed"
            return status, redact_text(exc)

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
        for login, org in client.get_users(pending).items():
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
            if not self._row_in_scope(row):
                continue
            for link in row.links:
                repo_id = _resolve_repo_id(link.url, lookup)
                if repo_id is None or not self.in_scope("repositories", repo_id):
                    continue
                repo = repositories.get(repo_id)
                if repo is None or self.needs_attempt(repo.processing.get(self.name)):
                    current_url = repo.url if repo and github_repo_id(repo.url) else link.url
                    pending.setdefault(repo_id, current_url)
        for url_id, group in unlinked.items():
            url = group[0].url
            pending.setdefault(_resolve_repo_id(url, lookup) or url_id, url)
        return pending

    def _historical_citations(
        self, rows: list[RepoLink], repositories: dict[str, Repository], lookup: RepositoryLookup,
    ) -> dict[str, str]:
        """Check each historical address once when it is needed for a citation."""
        citations = {}
        for row in rows:
            if not self._row_in_scope(row):
                continue
            for link in row.links:
                url = normalize_repo_url(link.url)
                derived_id = github_repo_id(url)
                matches = lookup.matches(url)
                if derived_id is None or not matches or any(
                    normalize_repo_url(repositories[repo_id].url) == url for repo_id in matches
                ):
                    continue
                if not any(self.in_scope("repositories", repo_id) for repo_id in matches | {derived_id}):
                    continue
                has_claim = any(row.publication_id in repositories[repo_id].publication_ids for repo_id in matches)
                if self.force or link.availability != "available" or (link.is_relevant is True and not has_claim):
                    citations.setdefault(url, link.url)
        return citations

    def _check_historical_citations(
        self, client: GitHubClient, citations: dict[str, str], repositories: dict[str, Repository],
        lookup: RepositoryLookup,
    ) -> tuple[dict[str, _CheckedCitation], dict[str, tuple[str, dict]]]:
        checked = {}
        fetched = {}
        for url, citation in citations.items():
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
            actual_url = payload.get("html_url") or citation
            github_id = payload.get("id")
            canonical_id = github_repo_id(actual_url)
            if canonical_id is None or github_id is None:
                checked[url] = _CheckedCitation(None, "failed", "GitHub returned no repository identity")
                continue
            same_identity = {
                repo_id for repo_id in lookup.matches(url) if repositories[repo_id].github_id == github_id
            }
            repo = repositories.get(canonical_id)
            if repo is None and len(same_identity) == 1:
                repo = repositories[next(iter(same_identity))]
            repo_id = repo.id if repo else canonical_id
            if not self.in_scope("repositories", repo_id):
                checked[url] = _CheckedCitation(None, "available")
                continue
            if repo is None:
                # The canonical ID can already be in use by another group.
                repo = next(self.prepared.get_models("repositories", [repo_id], Repository), None)
            if repo and repo.github_id not in (None, github_id):
                checked[url] = _CheckedCitation(None, "failed", "Canonical repository has a different GitHub ID")
                continue
            if repo_id not in repositories:
                repositories[repo_id] = Repository(id=repo_id, name=name, url=actual_url, github_id=github_id)
            checked[url] = _CheckedCitation(repo_id, "available")
            fetched.setdefault(repo_id, (url, payload))
        return checked, fetched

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
        lookup: RepositoryLookup, folded_ids: dict[str, str], checked: dict[str, _CheckedCitation],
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
                and _resolve_repo_id(link.url, lookup, checked) is None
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
                repo_id = _resolve_repo_id(link.url, lookup, checked)
                if repo_id is None or not self.in_scope("repositories", repo_id):
                    continue
                repo = repositories.get(folded_ids.get(repo_id, repo_id))
                if (repo is not None and link.is_relevant is True and not link.url_ambiguous
                        and row.publication_id not in repo.publication_ids):
                    repo.publication_ids.append(row.publication_id)
                    repo.automatic_publication_ids.append(row.publication_id)

    def _save_repositories(self, repositories: dict[str, Repository], original: dict[str, Repository]) -> None:
        retired_ids = original.keys() - repositories.keys()
        retired_rows = {row["id"]: row for row in self.prepared.get_rows(
            "repositories", retired_ids, in_group=True, include_version=True,
        )}
        for repo in repositories.values():
            self._save_repository(repo, original, [retired_rows[key] for key in repo.merged_ids if key in retired_rows])

    def _save_repository(self, repo: Repository, original: dict[str, Repository], source_rows: list[dict]) -> None:
        before = original.get(repo.id)
        sources = [Repository.model_validate(row) for row in source_rows]
        previously_automatic = {key for source in sources for key in original[source.id].automatic_publication_ids}
        if before is not None:
            previously_automatic.update(before.automatic_publication_ids)
        removed = previously_automatic.difference(repo.automatic_publication_ids)
        added = [key for key in repo.automatic_publication_ids if key not in previously_automatic]
        changed = {
            field: getattr(repo, field) for field in REPOSITORY_METADATA_FIELDS
            if before is None or getattr(repo, field) != getattr(before, field)
        }
        cited = [url for url in repo.cited_urls if before is None or url not in before.cited_urls]
        aliases = [key for key in repo.merged_ids if before is None or key not in before.merged_ids]
        state = repo.processing.get(self.name)
        if before is not None and state == before.processing.get(self.name):
            state = None
        if before is not None and not (changed or removed or added or cited or aliases or sources or state):
            return

        def update(current: Repository) -> None:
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
            current.drop_automatic_claims(removed)
            for key in added:
                if key not in current.publication_ids:
                    current.publication_ids.append(key)
                    current.automatic_publication_ids.append(key)

        seed = None
        if before is None:
            seed = repo.model_copy(update={
                "publication_ids": [], "automatic_publication_ids": [], "curated_publication_ids": [],
                "contributors": [], "department_ids": [], "processing": {},
            })
        try:
            self.prepared.modify_model(
                "repositories", repo.id, Repository, update, create=seed, in_group=before is not None,
            )
        except PreparedRowMissing:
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

    def run(self) -> dict[str, int]:
        rows = list(self.prepared.read_models("repo_links", RepoLink))
        repositories = {
            repository.id: repository for repository in self.prepared.read_models("repositories", Repository)
        }
        lookup = RepositoryLookup()
        for repo in repositories.values():
            lookup.add(repo.id, repo.url, repo.cited_urls, repo.merged_ids, github_id=repo.github_id)
        profiles = {profile.id: profile for profile in self.prepared.read_models("github_profiles", GitHubProfile)}
        original_repositories = {key: repo.model_copy(deep=True) for key, repo in repositories.items()}
        original_profiles = {key: profile.model_copy(deep=True) for key, profile in profiles.items()}
        client = GitHubClient(self.config.request_timeout, self.config.github_token)
        changed = 0
        attempted_repo_ids: set[str] = set()
        availability: dict[str, tuple[str, str | None]] = {}
        # Save the lookup keys before GitHub redirects can change repo.url.
        unlinked = self._unlinked_repositories(repositories)
        pending_orgs: set[str] = set()
        if self.selection is None or self.selection.entity == "repositories":
            for repo in repositories.values():
                if self.in_scope("repositories", repo.id):
                    self._queue_unfilled_organization(repo, profiles, pending_orgs)
        pending = self._pending_repository_urls(rows, repositories, unlinked, lookup)
        citations = self._historical_citations(rows, repositories, lookup)
        client.prefetch_repositories(pair for url in (*pending.values(), *citations) if (pair := github_owner_name(url)))
        checked, fetched = self._check_historical_citations(client, citations, repositories, lookup)
        progress = self.progress_bar(total=len(pending.keys() | fetched.keys()), unit="repository")
        for row in rows:
            if not self._row_in_scope(row):
                continue
            for link in row.links:
                url = link.url.rstrip("/")
                repo_id = _resolve_repo_id(url, lookup, checked)
                if repo_id is None or not self.in_scope("repositories", repo_id):
                    continue
                request_url, payload = fetched.get(repo_id, (pending.get(repo_id, url), None))
                owner, name = github_owner_name(request_url)
                repo = repositories.get(repo_id)
                if repo is not None:
                    if url not in repo.cited_urls:
                        repo.cited_urls.append(url)
                    state = repo.processing.get(self.name)
                    if not self.needs_attempt(state):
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
                # Even with --force, multiple citations share one fetch.
                if repo_id in attempted_repo_ids:
                    continue
                attempted_repo_ids.add(repo_id)
                # Record the stored URL too so the second pass can skip it.
                attempted_repo_ids.add(github_repo_id(repo.url) or repo_id)
                availability[repo_id] = self._enrich_repository(
                    client, repo, owner, name, request_url, profiles, state, pending_orgs, payload=payload,
                )
                progress.update()
                changed += 1

        folded_ids: dict[str, str] = {}
        for url_id, group in sorted(unlinked.items()):
            repo = self._fold_duplicates(group, repositories)
            folded_ids.update((row.id, repo.id) for row in group if row.id != repo.id)
            if url_id in attempted_repo_ids:
                continue
            attempted_repo_ids.add(url_id)
            owner, name = github_owner_name(repo.url)
            self._enrich_repository(client, repo, owner, name, repo.url,
                                    profiles, repo.processing.get(self.name),
                                    pending_orgs)
            progress.update()
            changed += 1
        progress.close()
        self._refresh_organizations(client, profiles, pending_orgs)
        scoped = [row for row in rows if self._row_in_scope(row)]
        current = self.prepared.get_models("repo_links", [row.publication_id for row in scoped], RepoLink, in_group=True)

        def link_availability(url: str) -> tuple[str, str | None] | None:
            if (citation := checked.get(normalize_repo_url(url))) is not None:
                return citation.status, citation.error
            return availability.get(_resolve_repo_id(url, lookup))

        def update_availability(row: RepoLink) -> None:
            for link in row.links:
                result = link_availability(link.url)
                if result is not None:
                    link.availability, link.availability_error = result

        updated_rows = []
        for row in current:
            if any(link_availability(link.url) is not None for link in row.links):
                try:
                    row = self.prepared.modify_model("repo_links", row.publication_id, RepoLink,
                                                     update_availability, in_group=True)
                except PreparedRowMissing:
                    continue
            updated_rows.append(row)
        self._refresh_publication_claims(repositories, updated_rows, lookup, folded_ids, checked)
        # Collapse aliases to satisfy Neo4j's unique Repository.url constraint.
        canonical: dict[str, Repository] = {}
        for repo in repositories.values():
            canonical_id = _canonical_repo_id(repo)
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
        self._save_repositories(canonical, original_repositories)
        self._save_profiles(profiles, original_profiles)
        return {"repositories": changed, "github_profiles": len(profiles)}
