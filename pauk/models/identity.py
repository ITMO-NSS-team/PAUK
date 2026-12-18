from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

DOI_PREFIXES = (
    "https://doi.org/",
    "http://doi.org/",
    "https://dx.doi.org/",
    "http://dx.doi.org/",
    "doi:",
)

ORCID_ID_PATTERN = r"[0-9]{4}-[0-9]{4}-[0-9]{4}-[0-9]{3}[0-9X]"


def verified_orcid(value: str | None) -> str | None:
    """Normalize a bare/orcid.org ORCID, rejecting lookalike foreign URLs."""
    normalized = normalize_orcid_reference(value)
    return normalized if re.fullmatch(ORCID_ID_PATTERN, normalized) else None


def normalize_orcid_reference(value: str | None) -> str:
    """Normalize a real ORCID reference while preserving untrusted evidence."""
    cleaned = (value or "").strip()
    match = re.fullmatch(
        rf"(?:https?://orcid\.org/)?({ORCID_ID_PATTERN})/?",
        cleaned,
        re.IGNORECASE,
    )
    return match[1].upper() if match else cleaned


def normalize_external_value(scheme: str, value: str) -> str:
    """Return the stable comparison value for one external identifier."""
    scheme = scheme.strip().casefold()
    cleaned = value.strip()
    if scheme == "doi":
        cleaned = cleaned.casefold()
        for prefix in DOI_PREFIXES:
            cleaned = cleaned.removeprefix(prefix)
        return cleaned.rstrip("/")
    if scheme == "openalex":
        match = re.fullmatch(r"(?:https?://openalex\.org/)?([AWI][0-9]+)/?", cleaned, re.IGNORECASE)
        return match[1].upper() if match else cleaned
    if scheme == "orcid":
        return normalize_orcid_reference(cleaned)
    return cleaned


def verified_openalex_author_id(value: str | None) -> str | None:
    """Return a normalized OpenAlex author ID when the value has author ID syntax."""
    match = (
        re.fullmatch(r"(?:https?://openalex\.org/)?(A[0-9]+)/?", value.strip(), re.IGNORECASE)
        if isinstance(value, str)
        else None
    )
    return match[1].upper() if match else None


class ExternalIdentifier(BaseModel):
    """An identifier owned by a system outside PAUK, including unknown provenance."""

    model_config = ConfigDict(extra="allow")

    scheme: str
    value: str
    normalized_key: str = ""
    url: str | None = None

    @model_validator(mode="before")
    @classmethod
    def normalize(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        values = dict(data)
        key_scheme, separator, key_value = str(values.get("normalized_key") or "").partition(":")
        scheme = str(values.get("scheme") or (key_scheme if separator else "")).strip().casefold()
        value = normalize_external_value(scheme, str(values.get("value") or (key_value if separator else "")))
        if not scheme or not value:
            raise ValueError("external identifier scheme and value must be non-empty")
        if separator and (key_scheme.casefold() != scheme or normalize_external_value(scheme, key_value) != value):
            raise ValueError("external identifier normalized_key conflicts with scheme/value")
        values["scheme"] = scheme
        values["value"] = value
        values["normalized_key"] = f"{scheme}:{value}"
        return values


def merge_identifiers(
    previous: list[ExternalIdentifier],
    incoming: list[ExternalIdentifier],
) -> list[ExternalIdentifier]:
    """Refresh exact keys without discarding unknown, source-owned provenance."""
    merged = {item.normalized_key: item.model_copy(deep=True) for item in previous}
    for item in incoming:
        old = merged.get(item.normalized_key)
        values = {**(old.model_dump() if old else {}), **item.model_dump(exclude_none=True)}
        merged[item.normalized_key] = ExternalIdentifier.model_validate(values)
    return list(merged.values())


class SourceAuthor(BaseModel):
    """An author as one source record stated it, after identity resolution."""

    model_config = ConfigDict(extra="allow")

    person_id: str
    source_author_id: str | None = None
    name: str | None = None
    position: int | None = None
    identifiers: list[ExternalIdentifier] = Field(default_factory=list)
    affiliation: str | None = None
    institution_rors: list[str] | None = None
    observed_at: datetime | None = None
    is_corresponding: bool = False


class PublicationSourceRecord(BaseModel):
    """One lossless, source-owned description of a publication."""

    model_config = ConfigDict(extra="allow")

    key: str = ""
    source: str
    source_id: str
    source_url: str | None = None
    title: str | None = None
    type: str | None = None
    fields: list[str] = Field(default_factory=list)
    journal: str | None = None
    venue_type: str | None = None
    doi: str | None = None
    publication_date: date | None = None
    year: int | None = None
    pdf_urls: list[str] = Field(default_factory=list)
    abstract: str | None = None
    abstract_provenance: str | None = None
    cited_by_count: int | None = None
    counts_by_year: list[dict] | None = None
    authors: list[SourceAuthor] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def normalize_key(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        values = dict(data)
        key_source, separator, key_id = str(values.get("key") or "").partition(":")
        source = str(values.get("source") or (key_source if separator else "")).strip().casefold()
        source_id = normalize_external_value(source, str(values.get("source_id") or (key_id if separator else "")))
        if not source or not source_id:
            raise ValueError("source record source and source_id must be non-empty")
        values["source"] = source
        values["source_id"] = source_id
        values["key"] = values.get("key") or f"{source}:{source_id}"
        return values
