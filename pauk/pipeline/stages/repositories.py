import logging
from collections import Counter, defaultdict
from datetime import UTC, date, datetime
from urllib.parse import urlparse

from requests.exceptions import Timeout

from pauk.models import CodeLink, GitHubProfile, RepoLink, Repository
from pauk.models.processing import ProcessingState, ProcessingStatus
from pauk.redaction import redact_text
from pauk.sources.base import HttpRequestError
from pauk.sources.github import GitHubClient

from .base import EnrichmentStage

logger = logging.getLogger(__name__)
GITHUB_HOSTS = {"github.com", "www.github.com"}

class RepositoryIdentityConflict(ValueError):
    """A fetched repository cannot safely use an existing key."""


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

    Fetched metadata comes from the winner and accumulated links survive.
    """
    if winner.github_id is not None and loser.github_id is not None and winner.github_id != loser.github_id:
        raise RepositoryIdentityConflict(f"Conflicting GitHub IDs for {winner.id} and {loser.id}")
    if winner.github_id is None:
        winner.github_id = loser.github_id
    winner.publication_ids = list(dict.fromkeys([
        *winner.publication_ids, *loser.publication_ids,
    ]))
    winner.cited_urls = list(dict.fromkeys([
        *winner.cited_urls, *loser.cited_urls,
    ]))
    winner.contributors = list(dict.fromkeys([*winner.contributors, *loser.contributors]))
    winner.department_ids = list(dict.fromkeys([*winner.department_ids, *loser.department_ids]))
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
                           pending_orgs: set[str]) -> tuple[str, str | None]:
        """One repository's metadata, README status and owner profile stub.

        The people behind it are collected by repo_people.py.

        `source_url` is the URL the repository was reached by (the cited one
        when a publication led here). It is what the raw store records and the
        fallback when the payload carries no html_url. Checking a retired URL
        for a completed row counts as a metadata lookup but does not refresh it.
        """
        current_url_id = _url_repo_id(repo.url)
        verification_only = not self.needs_attempt(state)
        historical_key = self._is_historical_lookup(repo, _url_repo_id(source_url))
        try:
            payload = client.get_repository(owner, name)
        except (HttpRequestError, Timeout, TimeoutError) as error:
            if not historical_key:
                self._record_failed_attempt(repo, state, error)
            status = "not_found" if isinstance(error, HttpRequestError) and error.status_code == 404 else "failed"
            return status, redact_text(error)

        github_id = payload.get("id")
        if repo.github_id is not None and github_id is not None and repo.github_id != github_id:
            raise RepositoryIdentityConflict(f"Repository {source_url} has a different GitHub ID")
        if historical_key and (
            github_id is None or (
                repo.github_id is None and _url_repo_id(payload.get("html_url")) != current_url_id
            )
        ):
            raise RepositoryIdentityConflict(f"Could not verify the repository for {source_url}")
        if verification_only:
            self._queue_unfilled_organization(repo, profiles, pending_orgs)
            return "available", None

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
        try:
            repo.has_readme = client.has_readme(owner, name)
        except (HttpRequestError, Timeout, TimeoutError) as error:
            self._record_failed_attempt(repo, state, error)
            # A later README failure cannot turn a fetched repository into a 404.
            return "available", None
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
            if known.type == "organization":
                pending_orgs.add(profile_id)
        repo.processing[self.name] = ProcessingState(
            status=ProcessingStatus.COMPLETED,
            attempts=(state.attempts if state else 0) + 1,
            finished_at=datetime.now(UTC),
            result_count=1,
        )
        return "available", None

    def _record_failed_attempt(self, repo: Repository, state: ProcessingState | None, error: Exception) -> None:
        repo.processing[self.name] = ProcessingState(
            status=ProcessingStatus.FAILED,
            attempts=(state.attempts if state else 0) + 1,
            finished_at=datetime.now(UTC),
            error=redact_text(error),
        )

    def _is_historical_lookup(self, repo: Repository, url_id: str | None) -> bool:
        stored_url_id = _url_repo_id(repo.url)
        return not self.needs_attempt(repo.processing.get(self.name)) or stored_url_id not in (None, url_id)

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

    def _needs_repository_attempt(self, url_id: str, repo: Repository | None) -> bool:
        return (repo is None or _url_repo_id(repo.url) != url_id
                or self.needs_attempt(repo.processing.get(self.name)))

    def _completed_retired_keys(self, repositories: dict[str, Repository]) -> dict[str, Repository]:
        """Find candidates to verify after re-keying; a retired key alone proves nothing."""
        active = repositories.keys() | {_url_repo_id(repo.url) for repo in repositories.values()}
        claims: dict[str, list[Repository]] = defaultdict(list)
        for repo in repositories.values():
            for key in set(repo.merged_ids) - active:
                claims[key].append(repo)
        retired = {}
        for key, candidates in claims.items():
            if len(candidates) != 1:
                continue
            repo, = candidates
            state = repo.processing.get(self.name)
            if (repo.github_id is not None and self.in_scope("repositories", repo.id)
                    and state is not None and state.status not in {
                        ProcessingStatus.NOT_STARTED, ProcessingStatus.FAILED,
                    }):
                retired[key] = repo
        return retired

    def _pending_repository_urls(
        self, rows: list[RepoLink], repositories: dict[str, Repository],
        unlinked: dict[str, list[Repository]], retired: dict[str, Repository],
    ) -> dict[str, str]:
        """Plan metadata attempts once, before requests can change stored URLs."""
        identities_by_url: dict[str, set[int]] = defaultdict(set)
        for repo in repositories.values():
            if repo.github_id is not None and (url_id := _url_repo_id(repo.url)):
                identities_by_url[url_id].add(repo.github_id)
        pending: dict[str, str] = {}
        covered: set[str] = set()
        for row in rows:
            if not self._row_in_scope(row):
                continue
            for link in row.links:
                url_id = _url_repo_id(link.url)
                if url_id is None or url_id in covered or not self.in_scope("repositories", url_id):
                    continue
                if len(identities_by_url[url_id]) > 1:
                    raise RepositoryIdentityConflict(f"URL {link.url} has multiple GitHub IDs")
                repo = repositories.get(url_id) or retired.get(url_id)
                if self._needs_repository_attempt(url_id, repo):
                    pending[url_id] = link.url.rstrip("/")
                    covered.add(url_id)
                    if repo is not None and (stored_url_id := _url_repo_id(repo.url)):
                        covered.add(stored_url_id)
        for url_id, group in sorted(unlinked.items()):
            if len(identities_by_url[url_id]) > 1:
                raise RepositoryIdentityConflict(f"URL {group[0].url} has multiple GitHub IDs")
            if url_id not in covered:
                pending[url_id] = group[0].url
        return pending

    def _unlinked_repositories(
        self, repositories: dict[str, Repository],
    ) -> dict[str, list[Repository]]:
        """Rows still needing an attempt, grouped by the id their own URL gives.

        A curated import writes the Repository row with no link behind it, so a
        work list built only from repo_links cannot reach it.

        Keyed by the URL-derived id, not `repo.id`, because those differ once a
        row has been re-keyed to its canonical identity; without a shared key a
        forced run would fetch such a row twice.

        A key can hold more than one row (a curated import brings its own id and
        the link pass derives another for the same owner/name). They are grouped
        rather than overwritten: `run()` fetches the group once and folds the
        rest in. Overwriting would starve the same row on every run.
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
        """The one row of a URL group worth fetching, with the rest folded in.

        The row that has been to the API wins: `github_id` only comes from a
        payload, so its name and URL are canonical, and its `processing` entry
        is attempt history that would otherwise be lost. Ties fall back to the
        id, so the winner is independent of read order. Losers leave their id
        in `merged_ids` so the graph loader can resolve links pointing at them.
        """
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

    def run(self) -> dict[str, int]:
        rows = list(self.prepared.read_models("repo_links", RepoLink))
        repositories = {
            repository.id: repository for repository in self.prepared.read_models("repositories", Repository)
        }
        profiles = {profile.id: profile for profile in self.prepared.read_models("github_profiles", GitHubProfile)}
        client = GitHubClient(self.config.request_timeout, self.config.github_token)
        availability: dict[str, tuple[str, str | None]] = {}
        # A lookup can rewrite a repository URL, so keep its original lookup key.
        unlinked = self._unlinked_repositories(repositories)
        pending_orgs: set[str] = set()
        if self.selection is None or self.selection.entity == "repositories":
            for repo in repositories.values():
                if self.in_scope("repositories", repo.id):
                    self._queue_unfilled_organization(repo, profiles, pending_orgs)
        selected_repository_ids = (
            self.selection.ids
            if self.selection is not None and self.selection.entity == "repositories"
            else None
        )

        repository_ids_by_citation: dict[str, set[str]] = {}
        for repo in repositories.values():
            if selected_repository_ids is not None and repo.id not in selected_repository_ids:
                continue
            repository_ids_by_citation.setdefault(repo.id, set()).add(repo.id)
            for citation in [repo.url, *repo.cited_urls]:
                citation_id = _url_repo_id(citation)
                if citation_id is not None:
                    repository_ids_by_citation.setdefault(citation_id, set()).add(repo.id)

        retired = self._completed_retired_keys(repositories)
        pending = self._pending_repository_urls(rows, repositories, unlinked, retired)
        total = len(pending)
        # Prefetch only unconditional lookups. A stored current URL is a
        # fallback if none of its planned alias lookups verifies the repository.
        alias_targets: dict[str, str] = {}
        deferred_repos: dict[str, Repository] = {}
        deferred_urls = unlinked.keys() - pending.keys()
        for key in pending:
            repo = repositories.get(key) or retired.get(key)
            if repo is not None and (current := _url_repo_id(repo.url)) in deferred_urls:
                alias_targets[key] = current
                deferred_repos.setdefault(current, repo)
        aliases_left = Counter(alias_targets.values())
        fallback_urls: dict[str, str] = {}
        pairs = [pair for url in pending.values() if (pair := _github_owner_name(url))]
        prefetched = False

        def report_batch(done: int, batches: int) -> None:
            nonlocal prefetched
            prefetched = True
            if self.on_progress is not None:
                self.on_progress("Fetching GitHub metadata (batches)", done, batches)

        if self.config.github_token and self.on_progress is not None:
            client.prefetch_repositories(pairs, on_batch=report_batch)
        else:
            client.prefetch_repositories(pairs)

        unverified_urls: set[str] = set()
        claims_to_refresh: dict[str, set[str]] = defaultdict(set)
        claims_to_keep: dict[str, set[str]] = defaultdict(set)
        linked: list[tuple[str, CodeLink, str, Repository]] = []
        with self.progress_bar(total=total, unit="repository") as progress:
            def attempt(repo: Repository, url_id: str, url: str, owner: str, name: str) -> None:
                nonlocal total
                historical = self._is_historical_lookup(repo, url_id)
                try:
                    result = self._enrich_repository(
                        client, repo, owner, name, url, profiles, repo.processing.get(self.name), pending_orgs,
                    )
                except RepositoryIdentityConflict as error:
                    result = ("failed", redact_text(error))
                    unverified_urls.add(url_id)
                if (historical or url_id in deferred_repos) and result[0] != "available":
                    unverified_urls.add(url_id)
                availability[url_id] = result

                if (current := alias_targets.get(url_id)) is not None:
                    aliases_left[current] -= 1
                    if result[0] == "available" and _url_repo_id(repo.url) == current:
                        availability[current] = result
                    elif not aliases_left[current] and current not in availability:
                        fallback_urls[current] = unlinked[current][0].url
                        total += 1
                        progress.add_to_total(1)
                progress.update()

            if prefetched:
                progress.report()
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
                    repo = repositories.get(repo_id) or retired.get(repo_id) or deferred_repos.get(repo_id)
                    if repo is None:
                        repo = Repository(id=repo_id, url=url, name=name)
                        repositories[repo_id] = repo
                    state = repo.processing.get(self.name)
                    if pending.pop(repo_id, None) is not None:
                        attempt(repo, repo_id, url, owner, name)
                    elif repo_id not in availability and not self._needs_repository_attempt(repo_id, repo):
                        self._queue_unfilled_organization(repo, profiles, pending_orgs)
                        if state.status == ProcessingStatus.COMPLETED:
                            availability[repo_id] = ("available", None)
                    linked.append((row.publication_id, link, repo_id, repo))

            for url_id, source_url in fallback_urls.items():
                owner, name = _github_owner_name(source_url)
                attempt(deferred_repos[url_id], url_id, source_url, owner, name)

            for publication_id, link, repo_id, repo in linked:
                if repo_id in unverified_urls:
                    claims_to_keep[repo.id].add(publication_id)
                    for existing_id in repository_ids_by_citation.get(repo_id, ()):
                        claims_to_keep[existing_id].add(publication_id)
                    continue
                for existing_id in repository_ids_by_citation.get(repo_id, ()):
                    claims_to_refresh[existing_id].add(publication_id)
                if link.is_relevant is True and not link.url_ambiguous:
                    claims_to_keep[repo.id].add(publication_id)
                    if publication_id not in repo.publication_ids:
                        repo.publication_ids.append(publication_id)
                url = link.url.rstrip("/")
                if url not in repo.cited_urls:
                    repo.cited_urls.append(url)

            # Only matching links can replace existing claims. Keep old claims
            # when a historical URL could not be verified and retain claims
            # backed by another relevant link from the same publication.
            for existing_id, claimed in claims_to_refresh.items():
                repo = repositories[existing_id]
                stale = claimed - claims_to_keep.get(existing_id, set())
                repo.publication_ids = [identifier for identifier in repo.publication_ids if identifier not in stale]

            # Second pass: rows the links never reach. The loop above discovers
            # repositories; this keeps already-known ones enriched, including
            # curated rows that arrived without a link.
            for url_id, group in sorted(unlinked.items()):
                repo = self._fold_duplicates(group, repositories)
                source_url = pending.pop(url_id, None)
                if source_url is None:
                    continue
                owner, name = _github_owner_name(source_url)
                self._enrich_repository(client, repo, owner, name, source_url,
                                        profiles, repo.processing.get(self.name),
                                        pending_orgs)
                progress.update()
        self._refresh_organizations(client, profiles, pending_orgs)
        updated_rows = []
        for row in rows:
            if not self._row_in_scope(row):
                continue
            updated = False
            for link in row.links:
                result = availability.get(_url_repo_id(link.url))
                if result is not None:
                    link.availability, link.availability_error = result
                    updated = True
            if updated:
                updated_rows.append(row)
        # Re-key fetched rows to their canonical identity: a renamed repo (the
        # API redirects the old URL) or a case-variant citation must collapse
        # into one row, otherwise two rows share one canonical URL.
        reserved: dict[str, set[int]] = defaultdict(set)
        for repo in repositories.values():
            if repo.github_id is not None:
                for alias in repo.merged_ids:
                    reserved[alias].add(repo.github_id)
        canonical: dict[str, Repository] = {}
        for repo in repositories.values():
            canonical_id = _canonical_repo_id(repo)
            if repo.github_id is not None and reserved[canonical_id] - {repo.github_id}:
                raise RepositoryIdentityConflict(f"Repository key {canonical_id} belongs to a different GitHub ID")
            winner = canonical.get(canonical_id)
            if winner is None:
                # Re-keying is a merge like any other: the id the row was
                # stored under is what already-published edges point at, so it
                # becomes an alias rather than being overwritten and lost.
                winner, aliases = repo, [*repo.merged_ids, repo.id]
                repo.id = canonical_id
                canonical[canonical_id] = repo
            else:
                # The loser leaves behind its own id and every id it had
                # already absorbed (same bookkeeping as _fold_duplicates).
                _fold_into(winner, repo)
                aliases = [*winner.merged_ids, repo.id, *repo.merged_ids]
            # A row folded away earlier can have been keyed by the very id the
            # winner now holds; nothing should list itself as merged away,
            # least of all the graph loader's alias table.
            winner.merged_ids = [
                alias for alias in dict.fromkeys(aliases) if alias != canonical_id
            ]
        repositories = canonical

        for repo in repositories.values():
            repo.publication_ids = list(dict.fromkeys(repo.publication_ids))
        self.prepared.write_models("repositories", repositories.values())
        self.prepared.upsert_models("repo_links", updated_rows)
        self.prepared.write_models("github_profiles", profiles.values())
        return {"repositories": total, "github_profiles": len(profiles)}
