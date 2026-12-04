from collections import defaultdict
from datetime import UTC, date, datetime
from urllib.parse import urlparse

from pauk.models import GitHubProfile, RepoLink, Repository
from pauk.models.processing import ProcessingState, ProcessingStatus
from pauk.redaction import redact_text
from pauk.sources.base import HttpRequestError
from pauk.sources.github import GitHubClient

from .base import EnrichmentStage

GITHUB_HOSTS = {"github.com", "www.github.com"}

def _payload_date(value: str | None) -> date | None:
    """GitHub timestamps are ISO-8601 with a `Z` and a time, which we don't keep."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _github_owner_name(url: str | None) -> tuple[str, str] | None:
    """(owner, name) for a github.com URL of exactly two path segments.

    Anything else (a gist, a subdirectory link, another host) is not a
    repository this stage can fetch.
    """
    parsed = urlparse((url or "").rstrip("/"))
    parts = parsed.path.strip("/").split("/")
    if parsed.netloc.lower() not in GITHUB_HOSTS or len(parts) != 2:
        return None
    return parts[0], parts[1]


def _url_repo_id(url: str | None) -> str | None:
    """`github_{owner}_{name}` for a repository URL, or None if it is not one.

    The id a row is reached by, as opposed to `_canonical_repo_id`, which is
    the identity the fetched payload gives it.
    """
    parsed = _github_owner_name(url)
    return f"github_{parsed[0].lower()}_{parsed[1].lower()}" if parsed else None


def _fold_into(winner: Repository, loser: Repository) -> None:
    """Fold one row of a repository into another row of the same repository.

    Keep citation provenance and processing history with the surviving row.
    Fetched metadata comes from the winner.
    """
    winner.publication_ids = list(dict.fromkeys([
        *winner.publication_ids, *loser.publication_ids,
    ]))
    winner.cited_urls = list(dict.fromkeys([
        *winner.cited_urls, *loser.cited_urls,
    ]))
    for stage, state in loser.processing.items():
        kept = winner.processing.setdefault(stage, state)
        kept.attempts = max(kept.attempts, state.attempts)


def _canonical_repo_id(repo: Repository) -> str:
    """github_{owner}_{name} from the fetched payload, not from the cited URL.

    A repository renamed on GitHub (or cited in a different letter case)
    yields a row keyed by the cited URL but carrying the canonical html_url.
    Without re-keying, two rows would share one URL and violate the
    Repository.url uniqueness constraint at publish time.
    """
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
                           fetched_orgs: set[str]) -> tuple[str, str | None]:
        """One repository's metadata, README status and owner profile stub.

        The people behind it are collected by repo_people.py.

        `source_url` is the URL the repository was reached by (the cited one
        when a publication led here). It is what the raw store records and the
        fallback when the payload carries no html_url. `fetched_orgs` is the
        run's set of organizations already looked up, keeping the owner-profile
        call to one per organization.
        """
        fetched = False
        try:
            payload = client.get_repository(owner, name)
            github_id = payload.get("id")
            if repo.github_id is not None and github_id is not None and repo.github_id != github_id:
                raise ValueError(f"GitHub URL now identifies repository {github_id}, expected {repo.github_id}")
            fetched = True
            self.raw.append("github", payload, {"repository": source_url})
            repo.url = payload.get("html_url") or source_url
            repo.name = payload.get("name") or name
            # Survives renames and owner transfers; dedup uses it to recognise
            # rows created before a rename.
            if github_id is not None:
                repo.github_id = github_id
            repo.description = payload.get("description")
            repo.stars_num = payload.get("stargazers_count")
            repo.topics = payload.get("topics") or []
            repo.language = payload.get("language")
            repo.forks_num = payload.get("forks_count")
            repo.archived = payload.get("archived")
            repo.is_fork = payload.get("fork")
            # `pushed_at` is the last commit; `updated_at` also moves on
            # a star or a description edit, which says nothing about
            # whether the code is still alive.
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
                # The nested owner object carries a login, a type and
                # a URL, never a name or a location. Writing a fresh
                # profile from it would drop the emails and commit
                # names an earlier repository revealed about the same
                # person. `or ""` and not a .get() default: the API
                # serves explicit nulls, which .get(key, "") passes on.
                known.html_url = owner_data.get("html_url") or known.html_url
                known.type = (owner_data.get("type") or "").lower() or known.type
                # The people stage skips organizations, so the stub above would be
                # all their profile gets, leaving social_graph nothing to
                # recognise an ITMO lab by. One call per organization fills it.
                if known.type == "organization" and profile_id not in fetched_orgs:
                    fetched_orgs.add(profile_id)
                    try:
                        org = client.get_user(repo.owner_login)
                    except Exception:
                        org = {}
                    self.raw.append("github_user", org, {"login": repo.owner_login})
                    known.profile_fetched = known.profile_fetched or bool(org)
                    # Organizations carry `description`; users carry `bio`.
                    known.name = org.get("name") or known.name
                    known.description = (org.get("description") or org.get("bio")
                                         or known.description)
                    known.location = org.get("location") or known.location
                    known.company = org.get("company") or known.company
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

    def _fold_known_repositories(self, repositories: dict[str, Repository]) -> None:
        """Group saved rows by GitHub ID, or by current URL without conflicting IDs."""
        by_github_id: dict[int, list[Repository]] = defaultdict(list)
        for repo in repositories.values():
            if repo.github_id is not None and self.in_scope("repositories", repo.id):
                by_github_id[repo.github_id].append(repo)
        for group in by_github_id.values():
            if len(group) > 1:
                self._fold_duplicates(group, repositories)

        by_url: dict[str, list[Repository]] = defaultdict(list)
        for repo in repositories.values():
            url_id = _url_repo_id(repo.url)
            if url_id is not None and self.in_scope("repositories", repo.id):
                by_url[url_id].append(repo)
        for group in by_url.values():
            ids = {repo.github_id for repo in group if repo.github_id is not None}
            if len(group) > 1 and len(ids) <= 1:
                self._fold_duplicates(group, repositories)

    @staticmethod
    def _known_aliases(repositories: dict[str, Repository]) -> dict[str, Repository]:
        """Prefer current URLs to historical claims and leave ties unresolved."""
        claims: dict[str, list[tuple[int, Repository]]] = defaultdict(list)
        for repo in repositories.values():
            if url_id := _url_repo_id(repo.url):
                claims[url_id].append((0, repo))
            for key in {repo.id, _canonical_repo_id(repo)}:
                claims[key].append((1, repo))
            for key in {*repo.merged_ids, *(_url_repo_id(url) for url in repo.cited_urls)} - {None}:
                claims[key].append((2, repo))

        aliases = {}
        for key, candidates in claims.items():
            strongest = min(priority for priority, _ in candidates)
            matches = {repo.id: repo for priority, repo in candidates if priority == strongest}
            if len(matches) == 1:
                aliases[key] = next(iter(matches.values()))
        return aliases

    def _fold_duplicates(self, rows: list[Repository],
                         repositories: dict[str, Repository]) -> Repository:
        """The one row of a URL group worth fetching, with the rest folded in.

        The row that has been to the API wins: `github_id` only comes from a
        payload, so its name and URL are canonical, and its `processing` entry
        is attempt history that would otherwise be lost. Ties fall back to the
        id, so the winner is independent of read order. Losers leave their id
        in `merged_ids` so the graph loader can resolve links pointing at them.
        """
        def rank(repo: Repository) -> tuple[bool, bool, bool, int, str]:
            state = repo.processing.get(self.name)
            return (repo.github_id is None,
                    not (state and state.status == ProcessingStatus.COMPLETED),
                    state is None,
                    -state.attempts if state else 0,
                    repo.id)

        winner, *losers = sorted(rows, key=rank)
        for loser in losers:
            _fold_into(winner, loser)
            aliases = [*winner.merged_ids, loser.id, *loser.merged_ids]
            if url_id := _url_repo_id(loser.url):
                aliases.append(url_id)
            winner.merged_ids = list(dict.fromkeys(key for key in aliases if key != winner.id))
            repositories.pop(loser.id, None)
        return winner

    def run(self) -> dict[str, int]:
        rows = list(self.prepared.read_models("repo_links", RepoLink))
        repositories = {
            repository.id: repository for repository in self.prepared.read_models("repositories", Repository)
        }
        profiles = {profile.id: profile for profile in self.prepared.read_models("github_profiles", GitHubProfile)}
        client = GitHubClient(self.config.request_timeout, self.config.github_token)
        self._fold_known_repositories(repositories)
        aliases = self._known_aliases(repositories)
        link_targets: dict[str, str] = {}
        attempts: dict[str, tuple[Repository, str]] = {}
        availability: dict[str, tuple[str, str | None]] = {}
        for row in rows:
            if not self._row_in_scope(row):
                continue
            refreshed: set[str] = set()
            for link in row.links:
                url = link.url.rstrip("/")
                parsed = _github_owner_name(url)
                if parsed is None:
                    continue
                owner, name = parsed
                url_id = f"github_{owner.lower()}_{name.lower()}"
                repo = aliases.get(url_id) or repositories.get(url_id)
                repo_id = repo.id if repo else url_id
                if not self.in_scope("repositories", repo_id):
                    continue
                if repo is None:
                    repo = Repository(id=repo_id, url=url, name=name)
                    repositories[repo_id] = repo
                link_targets[url_id] = repo_id
                # Refresh only this publication's claim, leaving curated claims with no link intact.
                if repo_id not in refreshed:
                    if row.publication_id in repo.publication_ids:
                        repo.publication_ids.remove(row.publication_id)
                    refreshed.add(repo_id)
                if (link.is_relevant is True and not link.url_ambiguous
                        and row.publication_id not in repo.publication_ids):
                    repo.publication_ids.append(row.publication_id)
                if url not in repo.cited_urls:
                    repo.cited_urls.append(url)
                state = repo.processing.get(self.name)
                if self.needs_attempt(state):
                    source_url = repo.url if _github_owner_name(repo.url) else url
                    attempts.setdefault(repo_id, (repo, source_url))
                elif state.status == ProcessingStatus.COMPLETED:
                    availability[repo_id] = ("available", None)

        # Curated and imported rows may have no links. Snapshot the work before
        # fetching: fresh redirects can merge results, but never change its count.
        for repo in sorted(repositories.values(), key=lambda item: item.id):
            if (self.in_scope("repositories", repo.id) and _github_owner_name(repo.url)
                    and self.needs_attempt(repo.processing.get(self.name))):
                attempts.setdefault(repo.id, (repo, repo.url))

        fetched_orgs: set[str] = set()
        with self.progress_bar(total=len(attempts), unit="repository") as progress:
            for repo_id, (repo, source_url) in attempts.items():
                owner, name = _github_owner_name(source_url)
                availability[repo_id] = self._enrich_repository(
                    client, repo, owner, name, source_url, profiles, repo.processing.get(self.name), fetched_orgs,
                )
                progress.update()

        updated_rows = []
        for row in rows:
            if not self._row_in_scope(row):
                continue
            updated = False
            for link in row.links:
                result = availability.get(link_targets.get(_url_repo_id(link.url)))
                if result is not None:
                    link.availability, link.availability_error = result
                    updated = True
            if updated:
                updated_rows.append(row)
        self.prepared.upsert_models("repo_links", updated_rows)
        self.prepared.write_models("repositories", self._canonical_rows(repositories))
        self.prepared.write_models("github_profiles", profiles.values())
        return {"repositories": len(attempts), "github_profiles": len(profiles)}

    def _canonical_rows(self, repositories: dict[str, Repository]) -> list[Repository]:
        """Keep old IDs for graph edges when a fetched repository is re-keyed."""
        groups: dict[str, list[Repository]] = defaultdict(list)
        for repo in repositories.values():
            groups[_canonical_repo_id(repo)].append(repo)

        canonical = []
        for key, group in groups.items():
            ids = {repo.github_id for repo in group if repo.github_id is not None}
            occupying = repositories.get(key)
            if len(ids) > 1 or (occupying is not None and occupying not in group):
                # A name is not sufficient evidence to overwrite a different GitHub ID.
                canonical.extend(group)
                continue
            repo = self._fold_duplicates(group, repositories)
            repo.merged_ids = [
                alias for alias in dict.fromkeys([*repo.merged_ids, repo.id]) if alias != key
            ]
            repo.id = key
            canonical.append(repo)
        return canonical
