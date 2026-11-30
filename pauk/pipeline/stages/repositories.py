import logging
from collections import defaultdict
from datetime import UTC, date, datetime
from urllib.parse import urlparse

from pauk.models import CodeLink, GitHubProfile, Publication, RepoLink, Repository
from pauk.models.processing import ProcessingState, ProcessingStatus
from pauk.redaction import redact_text
from pauk.sources.base import HttpRequestError
from pauk.sources.github import GitHubClient
from pauk.storage.prepared import REVISIONS, PreparedRowMissing

from .base import EnrichmentStage

logger = logging.getLogger(__name__)
GITHUB_HOSTS = {"github.com", "www.github.com"}

def _payload_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _github_owner_name(url: str | None) -> tuple[str, str] | None:
    """Extract owner and name from a two-segment GitHub URL."""
    parsed = urlparse((url or "").rstrip("/"))
    parts = parsed.path.strip("/").split("/")
    if parsed.netloc.lower() not in GITHUB_HOSTS or len(parts) != 2:
        return None
    return parts[0], parts[1]


def _url_repo_id(url: str | None) -> str | None:
    """Derive a lookup ID from a repository URL."""
    parsed = _github_owner_name(url)
    return f"github_{parsed[0].lower()}_{parsed[1].lower()}" if parsed else None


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
        unlinked: dict[str, list[Repository]],
    ) -> dict[str, str]:
        pending: dict[str, str] = {}
        for row in rows:
            if not self._row_in_scope(row):
                continue
            for link in row.links:
                repo_id = _url_repo_id(link.url)
                if repo_id is None or not self.in_scope("repositories", repo_id):
                    continue
                repo = repositories.get(repo_id)
                if repo is None or self.needs_attempt(repo.processing.get(self.name)):
                    pending.setdefault(repo_id, link.url)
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
            url_id = _url_repo_id(repo.url)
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
        self, repositories: dict[str, Repository], before: list[RepoLink], current: list[RepoLink],
        folded_ids: dict[str, str],
    ) -> None:
        """Refresh IMPLEMENTS claims from the latest link verdicts."""
        selected_repository_ids = (
            self.selection.ids
            if self.selection is not None and self.selection.entity == "repositories"
            else None
        )
        refreshed_ids = {row.publication_id for row in current}
        fully_assessed = set()
        for pub in self.prepared.get_models("publications", refreshed_ids, Publication, in_group=True):
            state = pub.processing.get("link_relevance")
            if state is None:
                continue
            if state.status in {ProcessingStatus.COMPLETED, ProcessingStatus.COMPLETED_EMPTY}:
                fully_assessed.add(pub.id)
            else:
                refreshed_ids.discard(pub.id)

        scoped_repos = [
            repo for repo in repositories.values()
            if selected_repository_ids is None or repo.id in selected_repository_ids
        ]
        repository_ids_by_citation: dict[str, set[str]] = defaultdict(set)
        for repo in scoped_repos:
            repository_ids_by_citation[repo.id].add(repo.id)
            for citation in [repo.url, *repo.cited_urls]:
                citation_id = _url_repo_id(citation)
                if citation_id is not None:
                    repository_ids_by_citation[citation_id].add(repo.id)

        mentioned: dict[str, set[str]] = defaultdict(set)
        for row in (*before, *current):
            if row.publication_id not in refreshed_ids:
                continue
            for link in row.links:
                repo_id = _url_repo_id(link.url)
                if repo_id is None or not self.in_scope("repositories", repo_id):
                    continue
                for existing_id in repository_ids_by_citation.get(repo_id, ()):
                    mentioned[existing_id].add(row.publication_id)
        legacy = {
            repo.id: fully_assessed.intersection(repo.publication_ids).difference(
                repo.automatic_publication_ids, repo.curated_publication_ids, mentioned.get(repo.id, ()),
            )
            for repo in scoped_repos if repo.publication_ids
        }
        legacy_mentions = self._previous_automatic_claims(legacy, repository_ids_by_citation)
        for repo in scoped_repos:
            touched = (refreshed_ids & set(repo.automatic_publication_ids)) | mentioned[repo.id] | legacy_mentions[repo.id]
            if touched:
                repo.drop_automatic_claims(touched)
        for row in current:
            if row.publication_id not in refreshed_ids:
                continue
            for link in row.links:
                repo_id = _url_repo_id(link.url)
                if repo_id is None or not self.in_scope("repositories", repo_id):
                    continue
                repo = repositories.get(folded_ids.get(repo_id, repo_id))
                if (repo is not None and link.is_relevant is True and not link.url_ambiguous
                        and row.publication_id not in repo.publication_ids):
                    repo.publication_ids.append(row.publication_id)
                    repo.automatic_publication_ids.append(row.publication_id)

    def _previous_automatic_claims(
        self, candidates: dict[str, set[str]], repositories_by_url: dict[str, set[str]],
    ) -> dict[str, set[str]]:
        """Recognize legacy claims only where a saved model verdict supports them."""
        found: dict[str, set[str]] = defaultdict(set)
        publications = set().union(*candidates.values())
        if not publications:
            return found
        revisions = self.prepared.db[REVISIONS].find({
            "entity_type": "repo_links",
            "entity_id": {"$in": sorted(publications)},
            "snapshot.links": {"$elemMatch": {"is_relevant": True, "llm_confidence": {"$ne": None}}},
        }, {"entity_id": 1, "snapshot.links": 1})
        for revision in revisions:
            pub_id = revision["entity_id"]
            for data in revision["snapshot"]["links"]:
                if data.get("is_relevant") is not True or data.get("llm_confidence") is None:
                    continue
                link = CodeLink.model_validate(data)
                if link.url_ambiguous:
                    continue
                for repo_id in repositories_by_url.get(_url_repo_id(link.url), ()):
                    if pub_id in candidates.get(repo_id, ()):
                        found[repo_id].add(pub_id)
        return found

    def run(self) -> dict[str, int]:
        rows = list(self.prepared.read_models("repo_links", RepoLink))
        repositories = {
            repository.id: repository for repository in self.prepared.read_models("repositories", Repository)
        }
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
        pending = self._pending_repository_urls(rows, repositories, unlinked)
        client.prefetch_repositories(pair for url in pending.values() if (pair := _github_owner_name(url)))
        progress = self.progress_bar(total=len(pending), unit="repository")
        for row in rows:
            if not self._row_in_scope(row):
                continue
            for link in row.links:
                url = link.url.rstrip("/")
                parsed = _github_owner_name(url)
                if parsed is None:
                    continue
                owner, name = parsed
                repo_id = f"github_{owner.lower()}_{name.lower()}"
                if not self.in_scope("repositories", repo_id):
                    continue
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
                attempted_repo_ids.add(_url_repo_id(repo.url) or repo_id)
                availability[repo_id] = self._enrich_repository(
                    client, repo, owner, name, url, profiles, state, pending_orgs,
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
            owner, name = _github_owner_name(repo.url)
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
                result = availability.get(_url_repo_id(link.url))
                if result is not None:
                    link.availability, link.availability_error = result

        updated_rows = []
        for row in current:
            if any(_url_repo_id(link.url) in availability for link in row.links):
                try:
                    row = self.prepared.modify_model("repo_links", row.publication_id, RepoLink,
                                                     update_availability, in_group=True)
                except PreparedRowMissing:
                    continue
            updated_rows.append(row)
        self._refresh_publication_claims(repositories, scoped, updated_rows, folded_ids)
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
