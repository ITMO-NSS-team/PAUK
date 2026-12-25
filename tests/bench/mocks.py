"""Mock external clients backed by the synthetic universe, plus an
in-memory Neo4j stand-in that records what the loader would upsert."""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Callable
from contextlib import suppress
from hashlib import sha1

import requests

from pauk.aliases import flatten_merges
from pauk.graph.client import (
    MEMBERSHIP_FIELDS,
    _merge_duplicate_properties,
    _merge_mention_occurrences,
    _person_membership_update,
    _preserve_merged_person_lists,
)
from pauk.graph.implementation_code import implementation_code_properties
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


class RecordingNeo4jClient:
    """In-memory double of Neo4jClient with just enough MERGE semantics.

    Nodes are stored per primary label; persons follow the sticky is_itmo
    property rule of upsert_person_nodes_batch. Relationships resolve their
    endpoints the way the Cypher MATCH would; anything unresolvable is
    recorded in `unresolved` so tests can assert it never happens.
    """

    def __init__(self) -> None:
        self.nodes: dict[str, dict[str, dict]] = defaultdict(dict)
        self.edges: dict[tuple[str, str, str, str, str], dict] = {}
        self.unresolved: list[tuple[str, str, str, str, str]] = []

    @staticmethod
    def _set_properties(target: dict, properties: dict) -> None:
        """Mirror Neo4j SET += semantics, where a scalar null removes a property."""
        for key, value in properties.items():
            if value is None:
                target.pop(key, None)
            else:
                target[key] = value

    def upsert_nodes_batch(self, labels, nodes) -> None:
        label_str = ":".join(labels) if isinstance(labels, list) else labels
        primary = label_str.split(":")[0]
        for node_id, props in nodes:
            clean = {k: v for k, v in props.items() if k not in ("id", "created_at", "updated_at")}
            if primary == "Repository" and (url := clean.get("url")):
                previous = self.nodes[primary].get(node_id, {}).get("url")
                if previous and previous != url:
                    for edge in list(self.edges):
                        if edge[1:3] == ("MENTIONS_LINK", "Repository") and edge[4] == previous:
                            self.edges[(*edge[:4], url)] = self.edges.pop(edge)
            self._set_properties(self.nodes[primary].setdefault(node_id, {}), clean)

    def upsert_person_nodes_batch(self, nodes) -> None:
        for node_id, props in nodes:
            clean = {k: v for k, v in props.items() if k not in ("id", "created_at", "updated_at")}
            existing = self.nodes["Person"].get(node_id, {})
            membership = _person_membership_update(existing, clean, node_id)
            clean = _preserve_merged_person_lists(existing, clean)
            clean = {key: value for key, value in clean.items() if key not in MEMBERSHIP_FIELDS}
            clean.update(membership)
            self._set_properties(self.nodes["Person"].setdefault(node_id, {}), clean)

    def upsert_relationships_batch(self, src_label, tgt_label, rel_type, relationships,
                                   tgt_match_prop: str = "id") -> int:
        src_primary = src_label.split(":")[0]
        tgt_primary = tgt_label.split(":")[0]
        matched = 0
        batch = []
        authored = {}
        for src_id, tgt_id, props in relationships:
            key = (src_id, tgt_id)
            if rel_type == "AUTHORED" and key in authored:
                row = authored[key]
                previous = row[2].get("is_corresponding")
                incoming = props.get("is_corresponding")
                row[2].update(props)
                if previous is not None or incoming is not None:
                    row[2]["is_corresponding"] = bool(previous or incoming)
                row[3] += 1
            else:
                row = [src_id, tgt_id, dict(props), 1]
                batch.append(row)
                if rel_type == "AUTHORED":
                    authored[key] = row
        for src_id, tgt_id, props, input_count in batch:
            src_ok = src_id in self.nodes.get(src_primary, {})
            if tgt_match_prop == "id":
                tgt_ok = tgt_id in self.nodes.get(tgt_primary, {})
            else:
                tgt_ok = any(node.get(tgt_match_prop) == tgt_id
                             for node in self.nodes.get(tgt_primary, {}).values())
            if src_ok and tgt_ok:
                key = (src_primary, rel_type, tgt_primary, src_id, tgt_id)
                edge = self.edges.setdefault(key, {})
                corresponding = edge.get("is_corresponding") or props.get("is_corresponding")
                has_corresponding = any(value is not None for value in (
                    edge.get("is_corresponding"), props.get("is_corresponding")
                ))
                self._set_properties(edge, props)
                preserve = bool(
                    self.nodes[src_primary][src_id].get("merged_ids")
                    or self.nodes[tgt_primary].get(tgt_id, {}).get("merged_ids")
                )
                if rel_type == "AUTHORED" and has_corresponding and preserve:
                    edge["is_corresponding"] = bool(corresponding)
                matched += input_count
            else:
                self.unresolved.extend([(src_label, rel_type, tgt_label, src_id, tgt_id)] * input_count)
        return matched

    def set_relationship_properties_batch(self, src_label, tgt_label, rel_type, relationships,
                                         tgt_match_prop="id") -> int:
        matched = 0
        for src, tgt, props in relationships:
            edge = self.edges.get((src_label, rel_type, tgt_label, src, tgt))
            if edge is not None:
                self._set_properties(edge, props)
                matched += 1
        return matched

    def fetch_mention_occurrences_batch(self, label, pairs):
        return {pair: dict(self.edges.get(("Publication", "MENTIONS_LINK", label, *pair), {})) for pair in pairs}

    def revoke_mention_pdfs_batch(self, publications: list[dict]) -> int:
        """Record additions from partial publishes without simulating PDF removal."""
        for row in publications:
            if row["pdf_ids"]:
                raise NotImplementedError("PDF withdrawal requires the Neo4j integration tests")
            paper = row["publication_id"]
            urls = []
            for citation in row["confirmed_code_urls"]:
                repo, url = citation["repository_id"], citation["url"]
                edge = (("Repository", "IMPLEMENTS", "Publication", repo, paper) if repo is not None
                        else ("Publication", "MENTIONS_LINK", "LinkCandidate", paper, url))
                if edge in self.edges:
                    urls.append(url)
            if urls:
                node = self.nodes["Publication"][paper]
                self._set_properties(node, implementation_code_properties(node.get("code_url"), added_urls=sorted(urls)))
        return 0

    def sync_mentions_links_batch(self, publications) -> int:
        removed = 0
        for publication_id, repository_keys, candidate_ids in publications:
            for key in list(self.edges):
                src_label, rel_type, tgt_label, src_id, tgt_id = key
                if src_label != "Publication" or rel_type != "MENTIONS_LINK" or src_id != publication_id:
                    continue
                if tgt_label == "Repository":
                    repository_id = next((node_id for node_id, props in self.nodes[tgt_label].items()
                                          if props.get("url") == tgt_id), tgt_id)
                    keep = repository_id in repository_keys or tgt_id in repository_keys
                elif tgt_label == "LinkCandidate":
                    keep = tgt_id in candidate_ids
                else:
                    continue
                if not keep:
                    del self.edges[key]
                    removed += 1
        return removed

    def sync_implements_relationships_batch(self, publications) -> int:
        removed = 0
        for publication_id, repository_ids in publications:
            desired = set(repository_ids)
            for key in list(self.edges):
                src_label, rel_type, tgt_label, src_id, tgt_id = key
                if (
                    src_label == "Repository"
                    and rel_type == "IMPLEMENTS"
                    and tgt_label == "Publication"
                    and tgt_id == publication_id
                    and src_id not in desired
                ):
                    del self.edges[key]
                    removed += 1
        return removed

    def promote_link_candidates_batch(self, candidates) -> None:
        """Mirror of Neo4jClient.promote_link_candidates_batch: move
        MENTIONS_LINK edges from a LinkCandidate to the now-known Repository
        (matched by url) and delete the candidate node."""
        for candidate_id, repository_url, *publication in candidates:
            if candidate_id not in self.nodes.get("LinkCandidate", {}):
                continue
            repo_exists = any(props.get("url") == repository_url
                              for props in self.nodes.get("Repository", {}).values())
            if not repo_exists:
                continue
            moved = {}
            for key, props in list(self.edges.items()):
                _src, rel_type, tgt_primary, src_id, tgt_id = key
                if tgt_primary != "LinkCandidate" or tgt_id != candidate_id or rel_type != "MENTIONS_LINK":
                    continue
                if publication and src_id != publication[0]:
                    continue
                del self.edges[key]
                moved[("Publication", "MENTIONS_LINK", "Repository", src_id, repository_url)] = props
            for key, props in moved.items():
                existing = self.edges.setdefault(key, {})
                occurrences = _merge_mention_occurrences([existing, props])
                existing.update(props)
                existing.update(occurrences)
            if not any(tgt == "LinkCandidate" and node == candidate_id for _, _, tgt, _, node in self.edges):
                del self.nodes["LinkCandidate"][candidate_id]

    def _fold_nodes(self, label: str, merges) -> int:
        """Mirror of Neo4jClient._fold_nodes_batch: move the duplicate node's
        edges (both directions) onto the canonical node and delete the
        duplicate. On both nodes and edges the canonical's own values win,
        but anything only the duplicate knew fills the gap."""
        removed = 0
        for dup_id, canonical_id in flatten_merges(merges, label=label):
            if dup_id == canonical_id:
                continue
            if dup_id not in self.nodes.get(label, {}):
                continue
            if canonical_id not in self.nodes.get(label, {}):
                continue
            duplicate_url = self.nodes[label][dup_id].get("url") if label == "Repository" else None
            canonical_url = self.nodes[label][canonical_id].get("url") if label == "Repository" else None
            for key, props in list(self.edges.items()):
                src_primary, rel_type, tgt_primary, src_id, tgt_id = key
                if src_primary == label and src_id == dup_id:
                    moved_key = (src_primary, rel_type, tgt_primary, canonical_id, tgt_id)
                elif tgt_primary == label and tgt_id == dup_id:
                    moved_key = (src_primary, rel_type, tgt_primary, src_id, canonical_id)
                elif tgt_primary == label and duplicate_url is not None and tgt_id == duplicate_url:
                    moved_key = (src_primary, rel_type, tgt_primary, src_id, canonical_url)
                else:
                    continue
                del self.edges[key]
                if src_primary == tgt_primary and moved_key[3] == moved_key[4]:
                    # An edge between the two halves of a fold goes with the duplicate.
                    continue
                existing = self.edges.get(moved_key, {})
                merged = {**props, **existing}
                if rel_type == "MENTIONS_LINK":
                    merged.update(_merge_mention_occurrences([existing, props]))
                if rel_type == "AUTHORED" and any(value is not None for value in (
                    props.get("is_corresponding"), existing.get("is_corresponding")
                )):
                    merged["is_corresponding"] = bool(
                        props.get("is_corresponding") or existing.get("is_corresponding")
                    )
                self.edges[moved_key] = merged
            dup_props = self.nodes[label].pop(dup_id)
            canonical_props = self.nodes[label][canonical_id]
            canonical_props.update(_merge_duplicate_properties(label, canonical_props, dup_props))
            canonical_props["merged_ids"] = list(dict.fromkeys(
                alias for alias in [*(canonical_props.get("merged_ids") or []), dup_id]
                if alias != canonical_id
            ))
            removed += 1
        return removed

    def fetch_persons_for_dedup(self) -> list[dict]:
        """Mirror of Neo4jClient.fetch_persons_for_dedup over recorded state."""
        rows = []
        for person_id, props in self.nodes.get("Person", {}).items():
            rows.append({
                "id": person_id,
                **{field: props.get(field) for field in (
                    "openalex_id", "identifiers", "name_raw", "name_variants", "orcid", "email",
                    "github", "google_scholar", "merged_ids", "membership_policy")},
                "is_itmo": bool(props.get("is_itmo")),
                "publication_ids": sorted({
                    tgt_id for (src_primary, rel_type, _tgt, src_id, tgt_id) in self.edges
                    if src_primary == "Person" and rel_type == "AUTHORED" and src_id == person_id
                }),
                "department_ids": sorted({
                    tgt_id for (src_primary, rel_type, _tgt, src_id, tgt_id) in self.edges
                    if src_primary == "Person" and rel_type == "BELONGS_TO" and src_id == person_id
                }),
            })
        return rows

    def fetch_person_publications_for_dedup(self) -> list[dict]:
        """Mirror the graph's single bulk publication evidence read."""
        authored_ids = {
            target_id for (source_label, relation, _target_label, source_id, target_id) in self.edges
            if source_label == "Person" and relation == "AUTHORED"
            and source_id in self.nodes.get("Person", {})
        }
        return [
            {"id": publication_id, **{field: props.get(field) for field in (
                "doi", "title", "year", "merged_ids", "versions", "schema_version", "source_records", "fields",
            )}}
            for publication_id, props in self.nodes.get("Publication", {}).items()
            if publication_id in authored_ids
        ]

    def fetch_publication_fields(self) -> dict[str, set[str]]:
        """Mirror of Neo4jClient.fetch_publication_fields."""
        return {
            publication_id: set(props["fields"])
            for publication_id, props in self.nodes.get("Publication", {}).items()
            if props.get("fields")
        }

    def fetch_publications_for_dedup(self, ids=None, *, folded_only=False) -> list[dict]:
        """Mirror of Neo4jClient.fetch_publications_for_dedup."""
        rows = []
        for publication_id, props in self.nodes.get("Publication", {}).items():
            if (ids is not None and publication_id not in ids) or (folded_only and not props.get("merged_ids")):
                continue
            authors = [
                {"person_id": src_id,
                 "name": self.nodes.get("Person", {}).get(src_id, {}).get("name_raw"),
                 "position": edge_props.get("position")}
                for (_src, rel_type, tgt_primary, src_id, tgt_id), edge_props in self.edges.items()
                if rel_type == "AUTHORED" and tgt_primary == "Publication" and tgt_id == publication_id
            ]
            rows.append({
                "id": publication_id,
                **{field: props.get(field) for field in (
                    "schema_version", "type", "doi", "title", "journal", "venue_type", "publication_date", "year",
                    "openalex_url", "pdf_urls", "abstract", "abstract_provenance", "versions", "merged_ids")},
                "author_count": len(authors),
                "authors": authors,
            })
        return rows

    def fetch_confirmed_version_pairs(self):
        return [pair for pair, props in self.fetch_version_edges().items() if props.get("status") == "same"]

    def fetch_version_edges(self, members=None):
        return {(src, tgt): props.copy() for (sl, rel, tl, src, tgt), props in self.edges.items()
                if (sl, rel, tl) == ("Publication", "IS_VERSION", "Publication")
                and (members is None or (src in members and tgt in members))}

    def fetch_canonical_id(self, label, node_id):
        return self.fetch_merged_id_map(label).get(node_id)

    def fetch_node_properties(self, label, node_id):
        props = self.nodes.get(label, {}).get(node_id)
        return {"id": node_id, **props} if props is not None else None

    def fetch_node_relationships(self, label, node_id):
        from pauk.graph.mutations import RELATIONSHIPS

        result = []
        for (src, rel, tgt, src_id, tgt_key), props in self.edges.items():
            match = RELATIONSHIPS.get((src, rel, tgt), "id")
            target = next((other for other, node in self.nodes[tgt].items()
                           if node.get(match, other) == tgt_key), tgt_key)
            if src == label and src_id == node_id:
                result.append({"type": rel, "labels": [tgt], "other_id": target,
                               "other_props": self.nodes[tgt].get(target, {}),
                               "relationship_props": props.copy(), "outgoing": True})
            elif tgt == label and target == node_id:
                result.append({"type": rel, "labels": [src], "other_id": src_id,
                               "other_props": self.nodes[src].get(src_id, {}),
                               "relationship_props": props.copy(), "outgoing": False})
        return result

    def fetch_repositories_for_dedup(self) -> list[dict]:
        """Mirror of Neo4jClient.fetch_repositories_for_dedup."""
        return [{
            "id": repository_id,
            **{field: props.get(field) for field in (
                "url", "github_id", "cited_urls", "access_date", "merged_ids")},
            "publication_count": sum(
                1 for (src_primary, rel_type, _tgt, src_id, _tid) in self.edges
                if rel_type == "IMPLEMENTS" and src_primary == "Repository" and src_id == repository_id),
        } for repository_id, props in self.nodes.get("Repository", {}).items()]

    def fetch_node_ids(self, label: str) -> set[str]:
        return set(self.nodes.get(label, ()))

    def fetch_repository_references(self) -> list[dict]:
        return [{"id": repo_id, **props} for repo_id, props in self.nodes.get("Repository", {}).items()
                if props.get("url")]

    def fetch_relationship_pairs(self, src_label, rel_type, tgt_label, tgt_match_prop="id", *, source_ids=None):
        return {(src_id, tgt_id) for (src, rel, tgt, src_id, tgt_id) in self.edges
                if (src, rel, tgt) == (src_label, rel_type, tgt_label)
                and (source_ids is None or src_id in source_ids)}

    def fetch_merged_id_map(self, label: str) -> dict[str, str]:
        """Mirror of Neo4jClient.fetch_merged_id_map over recorded state."""
        return {
            merged_id: node_id
            for node_id, props in self.nodes.get(label, {}).items()
            for merged_id in props.get("merged_ids") or []
        }

    def merge_person_nodes_batch(self, merges) -> int:
        return self._fold_nodes("Person", merges)

    def merge_publication_nodes_batch(self, merges) -> int:
        return self._fold_nodes("Publication", merges)

    def merge_repository_nodes_batch(self, merges) -> int:
        return self._fold_nodes("Repository", merges)

    def delete_relationships_batch(self, src_label, tgt_label, rel_type, pairs, tgt_match_prop="id") -> int:
        removed = 0
        for source, target in pairs:
            key = src_label, rel_type, tgt_label, source, target
            if key in self.edges:
                del self.edges[key]
                removed += 1
        return removed

    def close(self) -> None:
        pass

    def edge_pairs(self, rel_type: str) -> set[tuple[str, str]]:
        return {(src_id, tgt_id) for (_, rel, _, src_id, tgt_id) in self.edges if rel == rel_type}

    def snapshot(self):
        return (
            {label: dict(items) for label, items in self.nodes.items()},
            set(self.edges),
        )


class MockLinkRelevanceClient:
    """A fixed link-relevance verdict, so the bench never calls a real model.

    Every link is judged the authors' own. The bench measures structure, and
    a live model would make counts such as IMPLEMENTS depend on its
    judgments. Whether the judgment itself is right is settled in
    tests/unit/test_stages.py.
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
