from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .identity import ExternalIdentifier, verified_openalex_author_id
from .processing import ProcessingState
from .relations import Authorship, Contribution

GitHubMatchField = Literal["github", "email"]


def distinct_github_logins(*logins: object) -> list[str]:
    """Keep the first spelling of each GitHub login in priority order."""
    known: dict[str, str] = {}
    for login in logins:
        if isinstance(login, str) and (login := login.strip()):
            known.setdefault(login.casefold(), login)
    return list(known.values())


class AmbiguousOpenAlexAuthorId(ValueError):
    """A person has several OpenAlex author IDs without a primary one."""


class Affiliation(BaseModel):
    """Where a person worked, as one source states it.

    Self-deposited records (Zenodo, SSRN) routinely omit the affiliation of
    some coauthors, leaving the authorship with nothing to place them by.
    The author's own OpenAlex record and their ORCID employments know it,
    so both are collected here: `source` keeps the two apart, and `years`
    is what lets an authorship pick the affiliation of its own year.
    """

    name: str
    ror: str | None = None
    years: list[int] = Field(default_factory=list)
    source: str
    source_person_id: str | None = None
    source_id: str | None = None


class MembershipEvidence(BaseModel):
    source: Literal["openalex_work", "orcid"]
    source_person_id: str | None = None
    ror: str
    publication_id: str | None = None
    source_id: str | None = None
    position: int | None = None


class MembershipOrcidSource(BaseModel):
    """Successful source observations survive even when they contain no affiliations."""

    source_id: str
    source_person_id: str | None = None
    observed_at: datetime | None = None


class MembershipWorkSource(BaseModel):
    publication_id: str
    position: int | None = None
    institution_rors: list[str] | None = None
    institution_source_person_id: str | None = None
    institution_source_id: str | None = None
    institution_observed_at: datetime | None = None


class MembershipOwnerSources(BaseModel):
    """Inventory of one original person's known sources, independent of a run group."""

    source_person_id: str
    work_ids: list[str] | None = None
    orcid_ids: list[str] | None = None
    observed_at: datetime | None = None
    policy: str = "itmo-membership-v1"


class GitHubMatchResult(BaseModel):
    """One account's contribution to a prepared person."""

    login: str
    profile_name_matches: bool = False
    repository_count: int = 0
    email: str | None = None
    contributed_to: list[Contribution] = Field(default_factory=list)


class GitHubMatchState(BaseModel):
    """Applied results and the values they added over independent sources."""

    matches: list[GitHubMatchResult] = Field(default_factory=list)
    github: str | None = None
    github_accounts: list[str] = Field(default_factory=list)
    email: str | None = None
    contributed_to: list[Contribution] = Field(default_factory=list)
    cleared_fields: list[GitHubMatchField] = Field(default_factory=list)
    cleared_contributions: list[Contribution] = Field(default_factory=list)
    withdrawn_logins: list[str] = Field(default_factory=list)


class Person(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str
    schema_version: int = 1
    identifiers: list[ExternalIdentifier] = Field(default_factory=list)
    openalex_id: str | None = None
    orcid: str | None = None
    is_itmo: bool
    membership_status: Literal["supported", "unsupported", "unknown"] | None = None
    membership_policy: str | None = None
    membership_evidence: list[MembershipEvidence] = Field(default_factory=list)
    membership_orcid_sources: list[MembershipOrcidSource] = Field(default_factory=list)
    membership_work_sources: list[MembershipWorkSource] = Field(default_factory=list)
    membership_owner_sources: list[MembershipOwnerSources] = Field(default_factory=list)
    name_raw: str | None = None
    name_variants: list[str] = Field(default_factory=list)
    first_name_ru: str | None = None
    second_name_ru: str | None = None
    surname_ru: str | None = None
    first_name_en: str | None = None
    second_name_en: str | None = None
    surname_en: str | None = None
    degree: str | None = None
    email: str | None = None
    emails: list[str] = Field(default_factory=list)
    github: str | None = None
    github_accounts: list[str] = Field(default_factory=list)
    google_scholar: str | None = None
    thesis: str | None = None
    department_ids: list[str] = Field(default_factory=list)
    affiliations: list[Affiliation] = Field(default_factory=list)
    merged_ids: list[str] = Field(default_factory=list)
    authored: list[Authorship] = Field(default_factory=list)
    contributed_to: list[Contribution] = Field(default_factory=list)
    github_match: GitHubMatchState | None = None
    processing: dict[str, ProcessingState] = Field(default_factory=dict, alias="_processing")

    # Stubs: no source populates these yet.
    scopus_id: str | None = None
    researcher_id: str | None = None
    dblp_id: str | None = None
    name_ru: str | None = None
    name_en: str | None = None
    other_names: list[str] = Field(default_factory=list)
    biography: str | None = None
    country: str | None = None
    homepage: str | None = None
    gitlab_username: str | None = None
    linkedin: str | None = None
    twitter: str | None = None
    wikipedia: str | None = None
    works_count: int | None = None
    cited_by_count: int | None = None
    h_index: int | None = None
    i10_index: int | None = None
    counts_by_year: dict | None = None
    status: str | None = None
    created_at: datetime | None = None
    enriched_at: datetime | None = None

    def openalex_author_id(self) -> str | None:
        """Use the explicit author ID, a unique source ID, or a legacy person ID."""
        if key := verified_openalex_author_id(self.openalex_id):
            return key
        identifiers = [identifier.value for identifier in self.identifiers if identifier.scheme == "openalex"]
        keys = {key for identifier in identifiers if (key := verified_openalex_author_id(identifier))}
        if len(keys) > 1:
            raise AmbiguousOpenAlexAuthorId("Multiple OpenAlex author IDs without a primary ID")
        if keys:
            return keys.pop()
        if (self.openalex_id or "").strip() or identifiers:
            raise ValueError("Invalid OpenAlex author ID")
        return verified_openalex_author_id(self.id.removeprefix("itmo_").removeprefix("external_"))
