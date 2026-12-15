"""URL comparison keys shared by the pipeline and the graph layer."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from urllib.parse import urlparse, urlunparse

type RepositoryCitation = tuple[str, int | None]
GITHUB_ID_PREFIX = "github-id:"


def normalize_repo_url(url: str) -> str:
    """Comparison key for repository URLs.

    GitHub treats owner/name case-insensitively and the canonical html_url
    returned by its API may differ in case from the URL found in an abstract;
    HTTP/HTTPS, a "www." host prefix, a trailing slash or a ".git" suffix are also
    cosmetic. Without this normalization the same repository would split
    into a Repository node and a LinkCandidate node.
    """
    normalized = url.strip().rstrip("/").lower().removesuffix(".git")
    parsed = urlparse(normalized)
    if parsed.scheme in {"http", "https"}:
        parsed = parsed._replace(scheme="https")
    if parsed.netloc == "www.github.com":
        parsed = parsed._replace(netloc="github.com")
    return urlunparse(parsed)


def repository_citation(url: str, github_id: int | None = None) -> RepositoryCitation:
    """Distinguish confirmed repositories that have shared a cited address."""
    return normalize_repo_url(url), github_id


def github_owner_name(url: str | None) -> tuple[str, str] | None:
    """Extract owner and name from a two-segment GitHub URL."""
    parsed = urlparse((url or "").strip().rstrip("/"))
    parts = parsed.path.strip("/").split("/")
    if parsed.netloc.lower() in {"github.com", "www.github.com"} and len(parts) == 2:
        return parts[0], parts[1]
    return None


def github_repo_id(url: str | None) -> str | None:
    """Derive a prepared repository ID from a GitHub URL."""
    if url and (parts := github_owner_name(normalize_repo_url(url))):
        return f"github_{parts[0]}_{parts[1]}"
    return None


def repository_merge_groups(
    candidates: Iterable[Iterable[str]], github_ids: Mapping[str, int | None],
) -> Iterator[list[str]]:
    """Keep distinct GitHub IDs separate, even through a row with an unknown ID."""
    for members in candidates:
        by_github_id: dict[int | None, list[str]] = defaultdict(list)
        for member in members:
            by_github_id[github_ids[member]].append(member)
        known = [group for github_id, group in by_github_id.items() if github_id is not None]
        if len(known) < 2:
            yield [member for group in by_github_id.values() for member in group]
        else:
            yield from (group for group in known if len(group) > 1)


class RepositoryLookup:
    """Resolve repository URLs with current addresses ahead of historical aliases."""

    def __init__(self) -> None:
        self._current: dict[str, set[str]] = defaultdict(set)
        self._citations: dict[str, set[str]] = defaultdict(set)
        self._ids: dict[str, set[str]] = defaultdict(set)
        self._github_ids: dict[str, int | None] = {}
        self._by_github_id: dict[int, set[str]] = defaultdict(set)

    @classmethod
    def from_rows(cls, rows: Iterable[dict]) -> RepositoryLookup:
        lookup = cls()
        for row in rows:
            repo_id = row["id"] if "id" in row else row["_id"]
            lookup.add(repo_id, row["url"], row.get("cited_urls") or (), row.get("merged_ids") or (),
                       github_id=row.get("github_id"))
        return lookup

    def add(self, repo_id: str, url: str, cited_urls: Iterable[str], merged_ids: Iterable[str],
            *, github_id: int | None = None) -> None:
        self._current[normalize_repo_url(url)].add(repo_id)
        self._github_ids[repo_id] = github_id
        if github_id is not None:
            self._by_github_id[github_id].add(repo_id)
        self._ids[repo_id].add(repo_id)
        for alias in merged_ids:
            self._ids[alias].add(repo_id)
        for cited in cited_urls:
            self._citations[normalize_repo_url(cited)].add(repo_id)

    def citation_matches(self, url: str) -> set[str]:
        key = normalize_repo_url(url)
        return (self._current.get(key, set()) | self._citations.get(key, set())
                | self._ids.get(github_repo_id(key), set()))

    def has_citation_conflict(self, url: str) -> bool:
        matches = self.citation_matches(url)
        identities = {self._github_ids[key] for key in matches}
        return len(matches) > 1 and (len(identities) > 1 or None in identities)

    def claimed_github_id(self, url: str, claims: Iterable[str]) -> int | None:
        identities = {self._github_ids[key] for key in self.citation_matches(url).intersection(claims)}
        return next(iter(identities)) if len(identities) == 1 else None

    def matches(self, url: str, github_id: int | None = None) -> set[str]:
        key = normalize_repo_url(url)
        repo_id = github_repo_id(key)
        if github_id is not None:
            matches = self._by_github_id.get(github_id, set())
            if matches:
                return {min(matches, key=lambda match: (match != repo_id, match not in self._current.get(key, ()), match))}
            return set()
        if current := self._current.get(key):
            return {repo_id} if repo_id in current else current
        ids = self._ids.get(repo_id, set())
        matches = self._citations.get(key, set()) | ids
        if len(matches) > 1:
            github_ids = {self._github_ids[match] for match in matches}
            if len(github_ids) == 1 and None not in github_ids:
                # Pending dedup may leave several rows for one GitHub identity.
                return {min(ids or matches)}
        return matches


def deduplicate_repo_urls(urls: Iterable[str]) -> list[str]:
    """Keep the first spelling of each repository URL identity."""
    unique: dict[str, str] = {}
    for url in urls:
        unique.setdefault(normalize_repo_url(url), url)
    return list(unique.values())


def github_owner_name(url: str | None) -> tuple[str, str] | None:
    """(owner, name) for a github.com URL of exactly two path segments.

    Anything else — a gist, a subdirectory link, another host — is not a
    repository the GitHub API can be asked about.
    """
    parsed = urlparse((url or "").rstrip("/"))
    parts = parsed.path.strip("/").split("/")
    if parsed.netloc.lower() not in GITHUB_HOSTS or len(parts) != 2:
        return None
    return parts[0], parts[1]
