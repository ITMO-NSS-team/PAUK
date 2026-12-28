"""Publication code fields affected by a manual implementation decision."""

import json
from collections.abc import Iterable, Mapping

from pauk.urls import normalize_repo_url, normalize_repo_url_query


def _url_key(url: str) -> str:
    if not url.strip():
        return ""
    try:
        return normalize_repo_url_query(url) or normalize_repo_url(url)
    except ValueError:
        return url


def _stored_urls(code_url: object) -> list[str]:
    if isinstance(code_url, str):
        try:
            code_url = json.loads(code_url)
        except ValueError:
            code_url = [code_url]
    if isinstance(code_url, str):
        code_url = [code_url]
    if not isinstance(code_url, (list, tuple)):
        return []
    return [url for url in code_url if isinstance(url, str)]


def removed_code_urls(before: object, after: object) -> list[str]:
    """Return original URL spellings lost in an edit, ignoring normalization changes."""
    retained = {_url_key(url) for url in _stored_urls(after)}
    return [url for url in _stored_urls(before) if _url_key(url) not in retained and url.strip()]


def implementation_code_properties(
    code_url: object,
    *,
    added_urls: Iterable[str] = (),
    removed_urls: Iterable[str] = (),
    supported_urls: Iterable[str] = (),
) -> dict[str, bool | str | None]:
    """Apply one or more decisions to stored code URLs, preserving unrelated evidence.

    Args:
        code_url: The publication's stored JSON list or legacy single URL.
        added_urls: URLs newly confirmed by a manual decision.
        removed_urls: URLs covered by a rejected implementation.
        supported_urls: URLs confirmed independently of the removed claims.

    Returns:
        Properties to write together, clearing code_url when the list is empty.
    """
    supported = {_url_key(url): url for url in supported_urls if url.strip()}
    removed = {_url_key(url) for url in removed_urls} - supported.keys()
    retained: dict[str, str] = {}
    for url in [*_stored_urls(code_url), *added_urls, *supported.values()]:
        key = _url_key(url)
        if key and key not in removed:
            retained.setdefault(key, url)
    return {
        "has_code": bool(retained),
        "code_url": json.dumps(list(retained.values()), ensure_ascii=False) if retained else None,
    }


def repository_code_urls(
    repository: Mapping[str, object], *, ambiguous_urls: Iterable[str] = (),
) -> list[str]:
    """Read the repository's URL and unambiguous aliases.

    Args:
        repository: Current graph properties or a prepared repository row.
        ambiguous_urls: Historical addresses also claimed by another repository.

    Returns:
        The current URL followed by unambiguous cited URLs, without duplicates.
    """
    blocked = {_url_key(url) for url in ambiguous_urls}
    aliases = repository.get("cited_urls")
    current = repository.get("url")
    urls: dict[str, str] = {}
    if isinstance(current, str) and (key := _url_key(current)):
        urls[key] = current
    for url in aliases if isinstance(aliases, (list, tuple)) else ():
        if isinstance(url, str) and (key := _url_key(url)) and key not in blocked:
            urls.setdefault(key, url)
    return list(urls.values())
