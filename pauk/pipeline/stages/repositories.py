import logging
from collections import defaultdict
from datetime import UTC, date, datetime

from pauk.models import GitHubProfile, Publication, RepoLink, Repository
from pauk.models.processing import ProcessingState, ProcessingStatus
from pauk.redaction import redact_text
from pauk.sources.base import HttpRequestError
from pauk.sources.github import GitHubClient
from pauk.storage.prepared import PreparedRowMissing
from pauk.urls import github_owner_name, github_repo_id

from .base import EnrichmentStage

logger = logging.getLogger(__name__)


def _payload_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _repository_aliases(repositories: dict[str, Repository]) -> dict[str, str]:
    aliases = {}
    for repo in repositories.values():
        for alias in repo.merged_ids:
            aliases.setdefault(alias, repo.id)
        for url in repo.cited_urls:
            if alias := github_repo_id(url):
                aliases.setdefault(alias, repo.id)
    # A retired URL can be reused by an independent repository.
    return {alias: repo_id for alias, repo_id in aliases.items() if alias not in repositories}


def _resolve_repo_id(url: str, aliases: dict[str, str]) -> str | None:
    repo_id = github_repo_id(url)
    return aliases.get(repo_id, repo_id) if repo_id else None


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
                           pending_orgs: set[str]) -> tuple[str, str | None]:
        """Fetch metadata and retain the source URL in the raw record."""
        fetched = False
        try:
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
        unlinked: dict[str, list[Repository]], aliases: dict[str, str],
    ) -> dict[str, str]:
        pending: dict[str, str] = {}
        for row in rows:
            if not self._row_in_scope(row):
                continue
            for link in row.links:
                repo_id = _resolve_repo_id(link.url, aliases)
                if repo_id is None or not self.in_scope("repositories", repo_id):
                    continue
                repo = repositories.get(repo_id)
                if repo is None or self.needs_attempt(repo.processing.get(self.name)):
                    current_url = repo.url if repo and github_repo_id(repo.url) else link.url
                    pending.setdefault(repo_id, current_url)
        for url_id, group in unlinked.items():
            pending.setdefault(url_id, group[0].url)
        return pending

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
        aliases: dict[str, str], folded_ids: dict[str, str],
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

        for repo in repositories.values():
            if self.in_scope("repositories", repo.id):
                repo.drop_automatic_claims(refreshed_ids)
        for row in current:
            if row.publication_id not in refreshed_ids:
                continue
            for link in row.links:
                repo_id = _resolve_repo_id(link.url, aliases)
                if repo_id is None or not self.in_scope("repositories", repo_id):
                    continue
                repo = repositories.get(folded_ids.get(repo_id, repo_id))
                if (repo is not None and link.is_relevant is True and not link.url_ambiguous
                        and row.publication_id not in repo.publication_ids):
                    repo.publication_ids.append(row.publication_id)
                    repo.automatic_publication_ids.append(row.publication_id)

    def run(self) -> dict[str, int]:
        rows = list(self.prepared.read_models("repo_links", RepoLink))
        repositories = {
            repository.id: repository for repository in self.prepared.read_models("repositories", Repository)
        }
        aliases = _repository_aliases(repositories)
        profiles = {profile.id: profile for profile in self.prepared.read_models("github_profiles", GitHubProfile)}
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
        pending = self._pending_repository_urls(rows, repositories, unlinked, aliases)
        client.prefetch_repositories(pair for url in pending.values() if (pair := github_owner_name(url)))
        progress = self.progress_bar(total=len(pending), unit="repository")
        for row in rows:
            if not self._row_in_scope(row):
                continue
            for link in row.links:
                url = link.url.rstrip("/")
                repo_id = _resolve_repo_id(url, aliases)
                if repo_id is None or not self.in_scope("repositories", repo_id):
                    continue
                request_url = pending.get(repo_id, url)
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
                    client, repo, owner, name, request_url, profiles, state, pending_orgs,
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

        def update_availability(row: RepoLink) -> None:
            for link in row.links:
                result = availability.get(_resolve_repo_id(link.url, aliases))
                if result is not None:
                    link.availability, link.availability_error = result

        updated_rows = []
        for row in current:
            if any(_resolve_repo_id(link.url, aliases) in availability for link in row.links):
                try:
                    row = self.prepared.modify_model("repo_links", row.publication_id, RepoLink,
                                                     update_availability, in_group=True)
                except PreparedRowMissing:
                    continue
            updated_rows.append(row)
        self._refresh_publication_claims(repositories, updated_rows, aliases, folded_ids)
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
        repositories = canonical

        self.prepared.write_models("repositories", repositories.values())
        self.prepared.write_models("github_profiles", profiles.values())
        return {"repositories": changed, "github_profiles": len(profiles)}
