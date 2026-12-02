"""URL comparison keys shared by the pipeline and the graph layer."""

from __future__ import annotations

from collections.abc import Iterable
from urllib.parse import urlparse, urlunparse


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


def github_owner_name(url: str | None) -> tuple[str, str] | None:
    """Extract owner and name from a two-segment GitHub URL."""
    parsed = urlparse((url or "").rstrip("/"))
    parts = parsed.path.strip("/").split("/")
    if parsed.netloc.lower() in {"github.com", "www.github.com"} and len(parts) == 2:
        return parts[0], parts[1]
    return None


def github_repo_id(url: str | None) -> str | None:
    """Derive a prepared repository ID from a GitHub URL."""
    if url and (parts := github_owner_name(normalize_repo_url(url))):
        return f"github_{parts[0]}_{parts[1]}"
    return None


def deduplicate_repo_urls(urls: Iterable[str]) -> list[str]:
    """Keep the first spelling of each repository URL identity."""
    unique: dict[str, str] = {}
    for url in urls:
        unique.setdefault(normalize_repo_url(url), url)
    return list(unique.values())
