from __future__ import annotations

from copy import deepcopy
from datetime import date

from pauk.abstracts import has_semantic_abstract
from pauk.models import Funding, Publication, PublicationSourceRecord
from pauk.models.identity import merge_identifiers
from pauk.models.processing import ProcessingState


def _record_rank(record: PublicationSourceRecord) -> tuple:
    publication_type = (record.type or "").casefold()
    type_rank = 0 if publication_type == "article" else 2 if publication_type == "preprint" else 1
    effective_date = record.publication_date
    if effective_date is None and record.year:
        effective_date = date(record.year, 12, 31)
    newest = -(effective_date or date.min).toordinal()
    completeness = -sum(
        bool(value)
        for value in (
            record.title,
            record.doi,
            record.journal,
            record.publication_date,
            record.venue_type,
            record.abstract,
            record.pdf_urls,
            record.fields,
            record.authors,
        )
    )
    return type_rank, newest, completeness, record.key


def _source_content(records: list[PublicationSourceRecord]) -> list[dict]:
    """Compare source facts, not fetch recency or ledger insertion order."""
    result = []
    for record in sorted(records, key=lambda item: item.key):
        content = record.model_dump(mode="json")
        content["metadata"].pop("observed_at", None)
        # Citation metrics move on their own without any bibliographic change;
        # they must not reset code_links and link_relevance.
        content.pop("cited_by_count", None)
        content.pop("counts_by_year", None)
        for author in content["authors"]:
            author.pop("observed_at", None)
        result.append(content)
    return result


def build_publication(
    entity_id: str,
    records: list[PublicationSourceRecord],
    existing: Publication | None = None,
    *,
    reset_enrichment: bool = True,
) -> Publication:
    """Deterministically project source records into the canonical view."""
    ranked = sorted(records, key=_record_rank)

    def first(name: str):
        return next((value for record in ranked if (value := getattr(record, name))), None)

    fields = list(dict.fromkeys(value for record in ranked for value in record.fields))
    pdf_urls = list(dict.fromkeys(value for record in ranked for value in record.pdf_urls))
    abstract_record = next((record for record in ranked if record.abstract), None)
    abstract_provenance = (
        abstract_record.abstract_provenance
        if abstract_record and has_semantic_abstract(abstract_record.model_dump())
        else None
    )
    funding: list[Funding] = []
    for record in ranked:
        for value in record.metadata.get("funding") or []:
            item = Funding.model_validate(value)
            if item not in funding:
                funding.append(item)
    publication = Publication(
        id=entity_id,
        schema_version=2,
        title=first("title") or "Untitled",
        type=first("type"),
        fields=fields,
        journal=first("journal"),
        venue_type=first("venue_type"),
        # first() skips falsy values, which would drop a legitimate 0 citations.
        cited_by_count=next((r.cited_by_count for r in ranked if r.cited_by_count is not None), None),
        counts_by_year=first("counts_by_year"),
        doi=first("doi"),
        publication_date=first("publication_date"),
        year=first("year"),
        pdf_urls=pdf_urls,
        abstract=first("abstract"),
        abstract_provenance=abstract_provenance,
        funding=funding,
        source_records=ranked,
    )
    if existing:
        publication.identifiers = merge_identifiers(existing.identifiers, publication.identifiers)
        for name in (
            "has_code",
            "code_url",
            "full_text",
            "full_text_ref",
            "department_ids",
            "mentions_links",
            "merged_ids",
            "processing",
            "arxiv_sources",
        ):
            setattr(publication, name, deepcopy(getattr(existing, name)))
        if reset_enrichment and _source_content(ranked) != _source_content(existing.source_records):
            # Every publication enrichment consumes bibliographic data or
            # source PDF evidence, so it must be recomputed after a real
            # source-record change. An identical record never reaches here.
            had_link_relevance = "link_relevance" in publication.processing
            had_code_links = "code_links" in publication.processing
            publication.processing.clear()
            if had_code_links or had_link_relevance:
                publication.processing["code_links"] = ProcessingState()
            if had_link_relevance:
                publication.invalidate_link_relevance()
            publication.arxiv_sources = []
            publication.full_text = None
            publication.full_text_ref = None
            publication.mentions_links = []
            publication.has_code = False
            publication.code_url = None
        elif publication.arxiv_sources:
            publication.pdf_urls = list(
                dict.fromkeys(
                    [
                        *publication.pdf_urls,
                        *(source.url for source in publication.arxiv_sources),
                    ]
                )
            )
    return publication
