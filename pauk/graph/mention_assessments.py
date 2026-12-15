"""Preserve the evidence evaluated together for a repository mention."""

import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

from pauk.urls import normalize_repo_url

ASSESSMENTS = "source_assessments"
_VERDICTS = {"positive", "rejected", "unclassified"}
_NON_PDF_SOURCES = {"abstract", "deposit_title"}


@dataclass(frozen=True)
class MentionAssessment:
    """One relevance judgment and the sources on which it depended."""

    publication_id: str | None
    verdict: str
    pdf_ids: tuple[str, ...]
    other_sources: tuple[str, ...]
    finished_at: str = ""
    citation_url: str = ""

    @property
    def key(self) -> tuple[str | None, str]:
        """Identify judgments of the same originally cited link."""
        return self.publication_id, self.citation_url

    @property
    def repository_url(self) -> str:
        """Resolve the repository independently of the spelling used for this assessment."""
        return normalize_repo_url(self.citation_url) if self.citation_url else ""

    def encode(self) -> str:
        """Serialize a judgment into a Neo4j string-list entry."""
        return json.dumps(
            [self.publication_id, self.verdict, self.pdf_ids, self.other_sources, self.finished_at, self.citation_url],
            ensure_ascii=False, separators=(",", ":"),
        )

    def supports(self, pdf_id: str, source: str) -> bool:
        """Check whether the judgment covers the occurrence's source."""
        return pdf_id in self.pdf_ids if pdf_id else source in self.other_sources


def assessment_for(
    publication_id: str | None, verdict: str, occurrences: Iterable[tuple[str, str]], finished_at: object = None,
    *, citation_url: str = "",
) -> MentionAssessment:
    """Use all attributed evidence from a link to bind its judgment."""
    pdf_ids: set[str] = set()
    other_sources: set[str] = set()
    for pdf_id, source in occurrences:
        if pdf_id:
            pdf_ids.add(pdf_id)
        elif source in _NON_PDF_SOURCES:
            other_sources.add(source)
    if isinstance(finished_at, str):
        try:
            finished_at = datetime.fromisoformat(finished_at)
        except ValueError:
            finished_at = None
    stamp = ""
    if isinstance(finished_at, datetime):
        stamp = finished_at.replace(tzinfo=finished_at.tzinfo or UTC).astimezone(UTC).isoformat()
    return MentionAssessment(publication_id, verdict, tuple(sorted(pdf_ids)), tuple(sorted(other_sources)),
                             stamp, citation_url)


def _decode(value: object) -> MentionAssessment | None:
    if not isinstance(value, str):
        return None
    try:
        fields = json.loads(value)
        origin, verdict, pdf_ids, other_sources, finished_at, citation_url = (
            [*fields, ""] if isinstance(fields, list) and len(fields) == 5 else fields
        )
    except (ValueError, TypeError):
        return None
    if ((origin is not None and not isinstance(origin, str))
            or not isinstance(verdict, str) or verdict not in _VERDICTS
            or not isinstance(pdf_ids, list) or not all(isinstance(item, str) for item in pdf_ids)
            or not isinstance(other_sources, list) or not all(isinstance(item, str) for item in other_sources)
            or not isinstance(finished_at, str) or not isinstance(citation_url, str)):
        return None
    return MentionAssessment(origin, verdict, tuple(pdf_ids), tuple(other_sources), finished_at, citation_url)


def read_assessments(properties: dict) -> list[MentionAssessment]:
    """Read typed judgments or infer the evidence of a legacy graph edge."""
    stored = properties.get(ASSESSMENTS)
    if isinstance(stored, list):
        return [assessment for item in stored if (assessment := _decode(item)) is not None]
    return _legacy_assessments(properties)


def positive_source_state(assessments: Iterable[MentionAssessment], revoked: set[str]) -> tuple[bool, bool]:
    """Report lost and independent positive judgments for one mention."""
    lost = active = False
    for assessment in assessments:
        if assessment.verdict != "positive":
            continue
        if revoked.intersection(assessment.pdf_ids):
            lost = True
        elif assessment.pdf_ids or assessment.other_sources:
            active = True
    return lost, active


def replace_assessments(
    previous: list[MentionAssessment], current: Iterable[MentionAssessment],
) -> list[MentionAssessment]:
    """Replace published judgments when the same citation has newer prepared data."""
    updates: dict[tuple[str | None, str], list[MentionAssessment]] = {}
    for item in current:
        updates.setdefault((item.publication_id, item.repository_url), []).append(item)
    result: dict[MentionAssessment, None] = {}
    for item in previous:
        matches = updates.get((item.publication_id, item.repository_url), ())
        replacements = [new for new in matches if new.finished_at >= item.finished_at]
        result.update(dict.fromkeys(replacements or [item]))
    return list(result)


def _legacy_assessments(properties: dict) -> list[MentionAssessment]:
    pdf_ids, contexts, pages = (properties.get(key) for key in ("pdf_id", "context", "page_number"))
    if not all(isinstance(value, list) for value in (pdf_ids, contexts, pages)):
        return []
    if not pdf_ids or len(pdf_ids) != len(contexts) or len(pdf_ids) != len(pages):
        return []
    verdicts = properties.get("source_relevance")
    if not isinstance(verdicts, list) or len(verdicts) != len(pdf_ids):
        if len(pdf_ids) != 1 or properties.get("url_ambiguous") is True or type(properties.get("is_relevant")) is not bool:
            return []
        verdicts = ["positive" if properties["is_relevant"] else "rejected"]
    sources = properties.get("context_source")
    if isinstance(sources, str):
        sources = [sources]
    elif not isinstance(sources, list):
        sources = []
    evidence: dict[str, list[tuple[str, str]]] = {}
    for index, (pdf_id, verdict) in enumerate(zip(pdf_ids, verdicts, strict=True)):
        if isinstance(verdict, str) and verdict in _VERDICTS:
            source = sources[index] if index < len(sources) else ""
            evidence.setdefault(verdict, []).append((pdf_id, source))
    # Legacy tags never recorded which occurrences were assessed independently.
    return [assessment_for(None, verdict, occurrences) for verdict, occurrences in evidence.items()]


def merge_assessments(sources: list[dict]) -> list[str]:
    """Keep distinct source judgments and replace an earlier judgment of the same version."""
    current: dict[tuple[str | None, str], MentionAssessment] = {}
    legacy: dict[MentionAssessment, None] = {}
    for source in sources:
        for assessment in read_assessments(source):
            origin = assessment.publication_id
            if origin is None:
                legacy[assessment] = None
            elif assessment.key not in current or assessment.finished_at >= current[assessment.key].finished_at:
                current[assessment.key] = assessment
    latest: dict[tuple[str | None, str], str] = {}
    for item in current.values():
        key = item.publication_id, item.repository_url
        latest[key] = max(latest.get(key, ""), item.finished_at)
    active = [item for item in current.values() if item.finished_at == latest[item.publication_id, item.repository_url]]
    covered = {(item.pdf_ids, item.other_sources) for item in active}
    return [item.encode() for item in [*active, *(x for x in legacy if (x.pdf_ids, x.other_sources) not in covered)]]


def withdraw_assessments(
    properties: dict, revoked: set[str], lost_automatic: bool, current: list[str] | None = None,
) -> dict:
    """Clear affected judgments and their occurrence tags before pruning PDFs."""
    previous = read_assessments(properties)
    assessments = replace_assessments(previous, read_assessments({ASSESSMENTS: current or []}))
    removed = [item for item in assessments if revoked.intersection(item.pdf_ids)
               or (lost_automatic and item.verdict == "positive")]
    has_ledger = isinstance(properties.get(ASSESSMENTS), list)
    if not removed and not lost_automatic and not has_ledger:
        return {}
    kept = [item for item in assessments if item not in removed]
    patch: dict = {ASSESSMENTS: [item.encode() for item in kept]} if kept != previous or lost_automatic else {}
    verdicts = properties.get("source_relevance")
    if isinstance(verdicts, list):
        tags = _surviving_tags(properties, verdicts, removed, kept, has_ledger or lost_automatic)
        if tags != verdicts:
            patch["source_relevance"] = tags
    edge_verdict = properties.get("is_relevant")
    tag = "positive" if edge_verdict is True else "rejected" if edge_verdict is False else "unclassified"
    invalidated = any(item.verdict == tag for item in removed)
    tracked_flag = type(edge_verdict) is bool and (has_ledger or (tag == "positive" and lost_automatic))
    if (invalidated or tracked_flag) and not any(item.verdict == tag for item in kept):
        patch.update(dict.fromkeys(("is_relevant", "classification_status", "llm_confidence", "llm_reason")))
    elif invalidated:
        # The edge has one explanation and cannot attribute it to a surviving assessment.
        patch.update(llm_confidence=None, llm_reason=None)
    return patch


def _surviving_tags(
    properties: dict, verdicts: list[str], removed: list[MentionAssessment],
    kept: list[MentionAssessment], authoritative: bool,
) -> list[str]:
    pdf_ids, sources = properties.get("pdf_id") or [], properties.get("context_source") or []
    tags = []
    for index, verdict in enumerate(verdicts):
        pdf_id = pdf_ids[index] if index < len(pdf_ids) else ""
        source = sources[index] if index < len(sources) else ""
        if verdict in _VERDICTS:
            removed_support = any(item.verdict == verdict and item.supports(pdf_id, source) for item in removed)
            retained = [item.verdict for item in kept if item.supports(pdf_id, source)]
            if (authoritative or removed_support) and verdict not in retained:
                verdict = next(iter(retained), "unknown")
        tags.append(verdict)
    return tags
