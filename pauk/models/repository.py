from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import date
from hashlib import sha256
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from pauk.urls import RepositoryCitation, github_repo_id, normalize_repo_url, repository_citation

from .processing import ClassificationStatus, ProcessingState

LINK_REPOSITORY_FIELDS = {
    "availability", "availability_error", "repository_github_id", "repository_candidate_github_id",
    "repository_history_pending",
}


def citation_needs_repository_history(link: Mapping[str, Any]) -> bool:
    """Recognize saved citations that may already have a published repository."""
    url = link.get("url")
    if link.get("repository_github_id") is not None or not isinstance(url, str) or github_repo_id(url) is None:
        return False
    availability = link.get("availability")
    return (
        bool(link.get("repository_history_pending")) or link.get("repository_candidate_github_id") is not None
        or availability == "available" or (
            availability not in {"not_found", "failed"} and "repository_github_id" not in link
        )
    )


def relevance_title_key(title: str | None) -> str:
    return sha256((title or "").encode()).hexdigest()


class GitHubProfile(BaseModel):
    """A GitHub account, and what it reveals about the person behind it.

    The fields below the profile's own are what an author can be matched
    against: an email identifies a person outright, a name is evidence, and
    company or location corroborate. Emails and commit names come from the
    git identity recorded in commits; the profile page itself usually
    hides the address.
    """

    id: str
    login: str
    name: str | None = None
    html_url: str | None = None
    description: str | None = None
    location: str | None = None
    type: str | None = None
    company: str | None = None
    emails: list[str] = Field(default_factory=list)
    commit_names: list[str] = Field(default_factory=list)
    repos: list[str] = Field(default_factory=list)
    # Whether GitHub returned a full profile for this account. The repositories
    # stage writes a stub from the nested owner object (login, URL, type only);
    # without this marker it looks like a fetched profile with empty optional fields.
    profile_fetched: bool = False


class LinkCandidate(BaseModel):
    id: str
    url: str
    host: str | None = None


class LinkOccurrence(BaseModel):
    context: str | None = None
    page_number: int | None = None
    pdf_id: str | None = None
    source: Literal[
        "abstract", "pdf_text", "pdf_annotation", "reference", "citation", "deposit_title"
    ] | None = None
    reference_label: str | None = None
    text_start: int | None = None
    text_end: int | None = None
    raw_url: str | None = None
    raw_fragments: list[str] = Field(default_factory=list)
    # Alternatives belong to this occurrence, not to every mention of the URL.
    candidate_urls: list[str] = Field(default_factory=list)
    continuous: bool = False


class CodeLink(BaseModel):
    url: str
    host: str | None = None
    occurrences: list[LinkOccurrence] = Field(default_factory=list)
    classification_status: ClassificationStatus = ClassificationStatus.PENDING
    is_relevant: bool | None = None
    llm_confidence: float | None = None
    llm_reason: str | None = None
    llm_title_key: str | None = None
    availability: Literal["unchecked", "available", "not_found", "failed"] = "unchecked"
    availability_error: str | None = None
    repository_github_id: int | None = None
    repository_candidate_github_id: int | None = Field(default=None, exclude_if=lambda value: value is None)
    repository_history_pending: bool = Field(default=False, exclude_if=lambda pending: not pending)

    @property
    def repository_citation(self) -> RepositoryCitation:
        return repository_citation(self.url, self.repository_github_id)

    @property
    def needs_repository_history(self) -> bool:
        return (self.repository_github_id is None
                and (self.repository_history_pending or self.repository_candidate_github_id is not None
                     or self.availability == "available")
                and github_repo_id(self.url) is not None)

    def bind_repository(self, github_id: int) -> None:
        self.repository_github_id = github_id
        self.repository_candidate_github_id = None
        self.repository_history_pending = False

    def set_verdict(
        self, status: ClassificationStatus, relevant: bool | None = None, confidence: float | None = None,
        reason: str | None = None, title_key: str | None = None,
    ) -> None:
        self.classification_status = status
        self.is_relevant = relevant
        self.llm_confidence = confidence
        self.llm_reason = reason
        self.llm_title_key = title_key

    def copy_verdict_from(self, other: "CodeLink") -> None:
        self.set_verdict(other.classification_status, other.is_relevant, other.llm_confidence,
                         other.llm_reason, other.llm_title_key)

    @property
    def url_ambiguous(self) -> bool:
        return bool(self.occurrences) and all(
            len(occurrence.candidate_urls) > 1 for occurrence in self.occurrences
        )

    @model_validator(mode="before")
    @classmethod
    def infer_legacy_classification_status(cls, data: Any) -> Any:
        if not isinstance(data, dict) or data.get("classification_status") is not None:
            return data
        values = dict(data)
        verdict_fields = ("is_relevant", "llm_confidence", "llm_reason")
        if any(values.get(field) is not None for field in verdict_fields):
            values["classification_status"] = ClassificationStatus.CLASSIFIED
        return values


class Repository(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str
    name: str
    url: str
    # GitHub's numeric id: stable across renames and owner transfers, so dedup
    # can recognise rows created before a rename as the same repository.
    github_id: int | None = None
    keep_id_on_rename: bool = False
    # URLs this repo was cited by before canonicalization (renames, case
    # variants); lets the graph loader resolve old links to this node.
    cited_urls: list[str] = Field(default_factory=list)
    merged_ids: list[str] = Field(default_factory=list)
    description: str | None = None
    access_date: date | None = None
    has_readme: bool = False
    stars_num: int | None = None
    last_updated: date | None = None
    license: str | None = None
    # Everything below arrives in the same GET /repos/{owner}/{name} body as
    # the fields above, so it costs no extra request.
    topics: list[str] = Field(default_factory=list)
    language: str | None = None
    forks_num: int | None = None
    archived: bool | None = None
    is_fork: bool | None = None
    contributors: list[str] = Field(default_factory=list)
    owner_login: str | None = None
    department_ids: list[str] = Field(default_factory=list)
    auto_department_ids: list[str] = Field(default_factory=list)
    # Publications whose authors produced this repository. Plain citations
    # stay in RepoLink and become MENTIONS_LINK relationships instead.
    publication_ids: list[str] = Field(default_factory=list)
    automatic_publication_ids: list[str] = Field(default_factory=list)
    curated_publication_ids: list[str] = Field(default_factory=list)
    processing: dict[str, ProcessingState] = Field(default_factory=dict, alias="_processing")

    def add_curated_publication(self, publication_id: str) -> None:
        if publication_id not in self.publication_ids:
            self.publication_ids.append(publication_id)
        if publication_id not in self.curated_publication_ids:
            self.curated_publication_ids.append(publication_id)
        self.automatic_publication_ids = [key for key in self.automatic_publication_ids if key != publication_id]

    def add_automatic_publication(self, publication_id: str) -> None:
        if publication_id not in self.publication_ids:
            self.publication_ids.append(publication_id)
            self.automatic_publication_ids.append(publication_id)

    def drop_automatic_claims(self, publication_ids: set[str]) -> None:
        removable = publication_ids.intersection(self.automatic_publication_ids).difference(self.curated_publication_ids)
        self.publication_ids = [key for key in self.publication_ids if key not in removable]
        self.automatic_publication_ids = [key for key in self.automatic_publication_ids if key not in removable]

    def recalculate_auto_departments(self, pub_departments: dict[str, list[str]]) -> None:
        self.auto_department_ids = list(dict.fromkeys([
            dept for pub_id in self.automatic_publication_ids for dept in pub_departments.get(pub_id, ())
        ]))

    def protected_publication_claims(self) -> set[str]:
        """Return curated and untracked claims that reassessment may not withdraw."""
        automatic = set(self.automatic_publication_ids).difference(self.curated_publication_ids)
        return set(self.publication_ids).difference(automatic)

    def merge_publication_claims(self, other: "Repository") -> None:
        protected = self.protected_publication_claims() | other.protected_publication_claims()
        self.publication_ids = list(dict.fromkeys([*self.publication_ids, *other.publication_ids]))
        self.curated_publication_ids = list(dict.fromkeys([*self.curated_publication_ids, *other.curated_publication_ids]))
        protected.update(self.curated_publication_ids)
        self.automatic_publication_ids = [
            key for key in dict.fromkeys([*self.automatic_publication_ids, *other.automatic_publication_ids])
            if key not in protected
        ]
        self.auto_department_ids = list(dict.fromkeys([*self.auto_department_ids, *other.auto_department_ids]))

    def repoint_publication_claims(self, aliases: dict[str, str]) -> None:
        protected = {aliases.get(key, key) for key in self.protected_publication_claims()}
        self.publication_ids = list(dict.fromkeys(aliases.get(key, key) for key in self.publication_ids))
        self.curated_publication_ids = list(dict.fromkeys(aliases.get(key, key) for key in self.curated_publication_ids))
        protected.update(self.curated_publication_ids)
        self.automatic_publication_ids = [
            key for key in dict.fromkeys(aliases.get(key, key) for key in self.automatic_publication_ids)
            if key not in protected
        ]


class RepoLink(BaseModel):
    publication_id: str
    links: list[CodeLink] = Field(default_factory=list)
    revoked_pdf_ids: list[str] = Field(default_factory=list)

    @field_validator("links", mode="before")
    @classmethod
    def remember_legacy_citations(cls, links: Any) -> Any:
        """Keep legacy detection after serialization writes the default fields."""
        if not isinstance(links, list):
            return links
        return [{**link, "repository_history_pending": True}
                if isinstance(link, dict) and citation_needs_repository_history(link) else link
                for link in links]

    def restore_repository_state(self, previous: Iterable[CodeLink]) -> bool:
        """Carry a binding or pending graph lookup across an evidence rebuild."""
        known: dict[str, dict[int, set[str]]] = defaultdict(lambda: defaultdict(set))
        candidates: dict[str, set[int]] = defaultdict(set)
        pending = set()

        def occurrence_key(occurrence: LinkOccurrence) -> str:
            return occurrence.model_dump_json(exclude={"text_start", "text_end"})

        for link in previous:
            url = normalize_repo_url(link.url)
            if link.repository_github_id is not None:
                known[url][link.repository_github_id].update(map(occurrence_key, link.occurrences))
            elif link.needs_repository_history:
                pending.add(url)
                if link.repository_candidate_github_id is not None:
                    candidates[url].add(link.repository_candidate_github_id)

        changed = False
        restored = []
        current_bindings = {link.repository_citation for link in self.links if link.repository_github_id is not None}
        for link in self.links:
            if link.repository_github_id is not None:
                restored.append(link)
                continue
            url = normalize_repo_url(link.url)
            identities = known[url]
            if len(identities) == 1 and (url, next(iter(identities))) not in current_bindings:
                link.bind_repository(next(iter(identities)))
                restored.append(link)
                changed = True
                continue
            if len(identities) > 1:
                by_occurrence = defaultdict(set)
                for github_id, previous_evidence in identities.items():
                    for key in previous_evidence:
                        by_occurrence[key].add(github_id)
                matched = defaultdict(list)
                unresolved = []
                for occurrence in link.occurrences:
                    github_ids = by_occurrence[occurrence_key(occurrence)]
                    newly_bound = {github_id for github_id in github_ids if (url, github_id) not in current_bindings}
                    if newly_bound:
                        for github_id in sorted(newly_bound):
                            matched[github_id].append(occurrence)
                    else:
                        unresolved.append(occurrence)
                for github_id, occurrences in matched.items():
                    bound = link.model_copy(update={"occurrences": occurrences})
                    bound.bind_repository(github_id)
                    restored.append(bound)
                if matched:
                    link.occurrences = unresolved
                    changed = True
                    if not link.occurrences:
                        continue
            if (url in pending or len(identities) > 1) and not link.repository_history_pending:
                link.repository_history_pending = True
                changed = True
            if not identities and link.repository_candidate_github_id is None and len(candidates[url]) == 1:
                link.repository_candidate_github_id = next(iter(candidates[url]))
                changed = True
            restored.append(link)
        if changed:
            self.links = restored
        return changed

    def relevance_snapshot(self) -> str:
        """Snapshot evidence and verdicts independently of repository availability."""
        return self.model_dump_json(exclude={"links": {"__all__": LINK_REPOSITORY_FIELDS}})

    def relevance_key(self, title: str | None) -> str:
        return f"{relevance_title_key(title)}:{sha256(self.relevance_snapshot().encode()).hexdigest()}"
