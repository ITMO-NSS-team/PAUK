"""Mock external clients backed by the synthetic universe."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from contextlib import suppress
from hashlib import sha1

import requests

from pauk.models import Person
from pauk.pipeline.stages.author_names import (
    _CYR_TO_LAT,
    RussianNamesCatalog,
    required_name_field_issues,
    to_cyrillic,
)
from pauk.sources.base import HttpRequestError
from pauk.sources.github import Readme


def _http_404(url: str) -> requests.HTTPError:
    return requests.HTTPError(f"404 Client Error: Not Found for url: {url}")


class NetworkAccessDenied(BaseException):
    """A bench test reached for a live socket.

    Deliberately not an Exception subclass: conftest.py raises this from
    every requests.Session.send as a backstop, and several stages wrap their
    client calls in `except Exception` to turn a failure into a FAILED row
    (repositories.py, emails.py, code_links.py). An Exception subclass would
    be swallowed there and the suite would stay green while making a live
    call. BaseException passes straight through.
    """


class MockOpenAlexClient:
    def __init__(self, universe: dict) -> None:
        self.works = {w["id"].rsplit("/", 1)[-1]: w for w in universe["works"]}
        # Complete records the single-work endpoint serves for works whose
        # list payload is truncated.
        self.works_full = dict(universe.get("works_full") or {})
        self.authors_api = universe["authors_api"]

    @staticmethod
    def normalize_work_id(work_id: str) -> str:
        return work_id.rstrip("/").split("/")[-1].upper()

    def get_work(self, work_id: str) -> dict:
        normalized = self.normalize_work_id(work_id)
        if normalized in self.works_full:
            return self.works_full[normalized]
        if normalized not in self.works:
            raise _http_404(f"https://api.openalex.org/works/{normalized}")
        return self.works[normalized]

    def iter_works(self, ror_id: str, date_from: str, date_to: str):
        yield from self.works.values()

    def get_author(self, author_id: str) -> dict:
        normalized = author_id.rstrip("/").split("/")[-1].upper()
        payload = self.authors_api.get(normalized)
        if payload is None:
            raise _http_404(f"https://api.openalex.org/authors/{normalized}")
        return payload

    def get_authors(self, author_ids) -> dict:
        return {identifier: self.get_author(identifier) for identifier in author_ids if self.authors_api.get(identifier)}

    def close(self) -> None:
        pass


class MockGitHubClient:
    def __init__(self, universe: dict) -> None:
        self.repos = universe["github"]
        self.renamed = universe["renamed"]
        self.calls: list[tuple[str, str]] = []

    def prefetch_repositories(self, pairs) -> None:
        pass

    def get_repository(self, owner: str, name: str) -> dict:
        self.calls.append((owner, name))
        key = (owner.lower(), name.lower())
        key = self.renamed.get(key, key)
        payload = self.repos.get(key)
        if payload is None:
            raise _http_404(f"https://api.github.com/repos/{owner}/{name}")
        return payload

    def has_readme(self, owner: str, name: str, *, on_result: Callable[[Readme], None] | None = None) -> bool:
        key = (owner.lower(), name.lower())
        payload = self.repos.get(self.renamed.get(key, key))
        result = Readme(status="missing")
        if payload is not None:
            body = f"# {name}\n\n{payload.get('description') or 'Repository example.'}\n".encode()
            digest = sha1(b"blob " + str(len(body)).encode() + b"\0" + body, usedforsecurity=False).hexdigest()
            result = Readme(status="available", path="README.md", sha=digest, body=body)
        if on_result is not None:
            with suppress(OSError):
                on_result(result)
        return result.status != "missing"

    # Empty answers, because the universe models no contributors: these are
    # here for the bench's first promise, "no network".
    def contributors(self, owner: str, name: str) -> list[dict]:
        self.calls.append((owner, name))
        return []

    def commits(self, owner: str, name: str, pages: int) -> list[dict]:
        self.calls.append((owner, name))
        return []

    def get_user(self, login: str) -> dict:
        return {}

    def get_users(self, logins) -> dict:
        return {login: {"login": login} for login in logins}


class MockCrossrefClient:
    def __init__(self, universe: dict) -> None:
        self.works = universe["crossref"]

    def get_work(self, doi: str) -> dict:
        clean = doi.removeprefix("https://doi.org/").removeprefix("http://dx.doi.org/")
        if clean not in self.works:
            raise HttpRequestError("GET", f"https://api.crossref.org/works/{clean}", status_code=404)
        return self.works[clean]

    def close(self) -> None:
        pass


class MockOrcidClient:
    def __init__(self, universe: dict) -> None:
        self.records = universe["orcid"]

    def get_record(self, orcid: str) -> dict:
        if orcid not in self.records:
            raise _http_404(f"https://pub.orcid.org/v3.0/{orcid}/record")
        return self.records[orcid]

    def authorize(self) -> None:
        pass

    def close(self) -> None:
        pass


class MockOpenRouterClient:
    """Fakes author_names.py's LLM name-split call for the bench run.

    Answers the way the real prompt asks a model to: copy a catalog
    candidate verbatim when the folded surname matches (via
    RussianNamesCatalog.match()), otherwise transliterate (via to_cyrillic).
    Output quality is validated elsewhere; this checks that the pipeline
    wires the step in and consumes its reply.
    """

    _RAW_NAME_RE = re.compile(r"mixed:\n {2}(.+)")

    def __init__(self, catalog_rows: list[str]) -> None:
        """Build the double from the strings of the bench's russian_names.csv.

        Args:
            catalog_rows: "name_ru,surname,name,patronymic,degree" strings, as
                the bench fixture writes them (see
                tests.bench.universe.RUSSIAN_NAMES_CATALOG).
        """
        self.last_response = None
        self.model = "bench-mock"
        self.last_usage = None
        self.last_error = None
        self._catalog = RussianNamesCatalog([
            dict(zip(("name_ru", "surname", "name", "patronymic", "degree"), row.split(","), strict=True))
            for row in catalog_rows
        ])

    @staticmethod
    def _without_diacritics(value: str) -> str:
        return "".join(
            char
            for char in unicodedata.normalize("NFKD", value)
            if not unicodedata.combining(char)
        )

    @staticmethod
    def _to_latin(value: str | None) -> str | None:
        if not value:
            return None
        result = []
        for char in value:
            replacement = _CYR_TO_LAT.get(char.casefold())
            if replacement is None:
                result.append(char)
            elif char.isupper():
                result.append(replacement.capitalize())
            else:
                result.append(replacement)
        return "".join(result)

    @staticmethod
    def _split_name(value: str) -> tuple[str | None, str | None]:
        words = value.split()
        if len(words) < 2:
            return None, None
        surname_start = 1
        while surname_start < len(words) - 1:
            initial = words[surname_start].strip(".-")
            if len(initial) != 1 or not initial.isalpha():
                break
            surname_start += 1
        return " ".join(words[:surname_start]), " ".join(words[surname_start:])

    def _reply(self, result: dict) -> dict:
        issues = required_name_field_issues(result)
        if issues:
            raise AssertionError(f"MockOpenRouterClient generated invalid required name fields: {issues}")
        self.last_response = result
        return result

    def chat_json(self, prompt: str) -> dict | None:
        match = self._RAW_NAME_RE.search(prompt)
        name_raw = match.group(1).strip() if match else ""
        row = self._catalog.match(Person(id="_mock", is_itmo=True, name_raw=name_raw))
        if row is not None:
            surname_ru = (row.get("surname") or "").strip() or None
            first_ru = (row.get("name") or "").strip() or None
            second_ru = (row.get("patronymic") or "").strip() or None
            first_en, surname_en = self._split_name(self._to_latin(name_raw) or "")
            return self._reply({
                "matched_candidate": 0,
                "surname_ru": surname_ru, "first_name_ru": first_ru, "second_name_ru": second_ru,
                "surname_en": surname_en,
                "first_name_en": first_en,
                "second_name_en": self._to_latin(second_ru),
                "reason": "mock: exact catalog match",
            })
        latin_name = self._to_latin(name_raw) or ""
        russian_name = to_cyrillic(self._without_diacritics(name_raw))
        first_ru, surname_ru = self._split_name(russian_name)
        first_en, surname_en = self._split_name(latin_name)
        return self._reply({
            "matched_candidate": None,
            "surname_ru": surname_ru,
            "first_name_ru": first_ru,
            "second_name_ru": None,
            "surname_en": surname_en,
            "first_name_en": first_en,
            "second_name_en": None,
            "reason": "mock: no catalog match, transliterated",
        })


class MockPdfHttpClient:
    """Stands in for code_links.py's raw HttpClient.

    The stage's PDF-fetch fallback, used when a publication carries a
    pdf_url but the universe models no PDF bytes for it (e.g. W020), always
    fails here like a real 404, and the code-links stage falls back to the
    abstract. This keeps that outcome local instead of reaching example.org.
    """

    def __init__(self, *args, **kwargs) -> None:
        pass

    def get_bytes(self, url: str, **kwargs) -> bytes:
        raise HttpRequestError("GET", url, status_code=404)

    def cancel(self) -> None:
        pass

    def close(self) -> None:
        pass


class MockLinkRelevanceClient:
    """A fixed link-relevance verdict, so the bench never calls a real model.

    Every link is judged the authors' own. The bench measures structure, and
    a live model would make counts such as IMPLEMENTS depend on its
    judgments. Verdict handling is covered in test_link_relevance_verdicts.py.
    """

    def __init__(self, *args, **kwargs) -> None:
        self.last_error = None
        self.last_response = None
        self.model = "bench-mock"
        self.last_usage = None
        self.calls: list[str] = []

    def chat_json(self, prompt: str) -> dict:
        self.calls.append(prompt)
        self.last_response = '{"is_authors_artifact": true}'
        return {"is_authors_artifact": True, "confidence": 1.0,
                "reason": "bench: fixed verdict"}
