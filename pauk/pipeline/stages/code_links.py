from __future__ import annotations

import logging
import re
import unicodedata
from bisect import bisect_right
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Collection, Generator, Iterable, Mapping
from concurrent.futures import FIRST_COMPLETED, CancelledError, Future, ThreadPoolExecutor, wait
from contextlib import ExitStack, closing, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from heapq import heappop, heappush
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from typing import NamedTuple, cast
from urllib.parse import quote, unquote, urlencode, urlparse

import pymupdf as fitz
from neo4j.exceptions import DriverError, Neo4jError
from pydantic import TypeAdapter
from pymongo.database import Database
from pymongo.errors import PyMongoError

from pauk.aliases import MergeAliasConflict
from pauk.graph.client import Neo4jClient
from pauk.graph.overrides import COLLECTION, appended_field_values, tombstoned_ids
from pauk.models import ClassificationStatus, CodeLink, LinkOccurrence, Publication, PublicationSourceRecord, RepoLink
from pauk.models.processing import ProcessingState, ProcessingStatus
from pauk.redaction import redact_text
from pauk.settings import Settings
from pauk.sources.base import DownloadState, HttpClient
from pauk.sources.pdf import PdfDownloader
from pauk.sources.public_pdf import download_public_pdf, download_public_pdf_with_url
from pauk.sources.rate_limit import RequestDeferred
from pauk.storage import PdfStore, link_suggestions
from pauk.storage.pdf import (
    PdfCacheMismatch,
    PdfSourcesChanged,
    legacy_pdf_source_check,
    pdf_inputs_key,
    publication_pdf_inputs,
)
from pauk.storage.prepared import PreparedRowMissing, PreparedWriteRejected
from pauk.storage.publication_text import PublicationTextStore
from pauk.urls import approved_pdf_id as _approved_pdf_id
from pauk.urls import normalize_repo_url, safe_evidence_url

from .arxiv_versions import (
    ArxivPreprint,
    ArxivVersionsStage,
    arxiv_doi_identity,
    arxiv_pdf_identity,
    arxiv_preprints,
    wants_arxiv_copy,
)
from .base import EnrichmentStage

logger = logging.getLogger(__name__)

_LINE_WRAP = r"(?:-\n[ \t]*|(?<=_)\n[ \t]*)"
_WRAP = _LINE_WRAP + "?"
_CHAR = r"(?:-(?!\n)|[\w.])"
_SEGMENT = _CHAR + r"+(?:" + _LINE_WRAP + _CHAR + r"+)*"
GITHUB_URL = re.compile(
    r"(?<![\w.])(?:https?://)?(?:www\.)?github"
    + _WRAP
    + r"\.com"
    + _WRAP
    + r"/"
    + "(?>"
    + _SEGMENT
    + r")/"
    + _SEGMENT,
    re.IGNORECASE,
)
_EMBEDDED_WRAP = re.compile(r"-\n[ \t]*")
_AMBIGUOUS_WRAP = re.compile(r"-\n[ \t]*|(?<=_)\n[ \t]*")
URL_TRAILING_PUNCT = ".,;:!?)]}>\"'-"
GITHUB_HOST = "github.com"
_GLUED_TAIL = re.compile(r"\.(?P<word>[A-Z][a-z]+)$|(?<!\d)\.\d+(?:\.\d+)*\.*$")
_FOLLOWING_WORD = re.compile(r"\s+\w")
_REFERENCE_HEADING = re.compile(
    r"(?im)^[ \t]*(?:\d+(?:\.\d+)*\.?[ \t]+)?"
    r"(?:references|bibliography|литература|список (?:использованной )?литературы)"
    r"[ \t]*:?[ \t]*$"
)
_POST_REFERENCE_HEADING = re.compile(
    r"(?im)^[ \t]*(?:(?:S\d+|[A-Z]|\d+(?:\.\d+)*)[.)]?[ \t]+)?"
    r"(?:append(?:ix|ices)(?:[ \t]+[A-Z])?|"
    r"supplement(?:ary)?(?:[ \t]+(?:material(?:s)?|information|data))?|"
    r"supporting[ \t]+information|приложени[ея](?:[ \t]+[A-ZА-Я])?|"
    r"дополнительные[ \t]+материалы)"
    r"(?:[ \t]*[:.\u2013\u2014-][ \t]*[^\n]+)?[ \t]*$"
    r"|^[ \t]*(?-i:[A-Z](?:\.\d+)*(?:[ \t]+|[ \t]*\n[ \t]*)[A-Z][A-Za-z -]{2,80})[ \t]*$"
)
_REFERENCE_ENTRY = re.compile(
    r"(?m)^[ \t]*(?:\[(?P<bracket>\d{1,4})\][.):]?|(?P<plain>\d{1,4})[.)])"
    r"(?:[ \t]+|[ \t]*\n[ \t]*)"
)
_CITATION = re.compile(r"\[(?P<labels>\d[\d,; \t\u2013\u2014-]{0,80})\]")
_SUPERSCRIPT_NUMBER = re.compile(r"[⁰¹²³⁴⁵⁶⁷⁸⁹]{1,3}")
_FOOTNOTE_NUMBER = re.compile(r"^[ \t]*(\d{1,3})(?!\d)[.)]?")
_BODY_HEADING = re.compile(r"(?im)^[ \t]*(?:abstract|аннотация)(?=[\s:.\u2013\u2014-])")

CONTEXT_WINDOW = 500
CRAWLER_DOWNLOAD_TIMEOUT = 180
PDF_POLL_SECONDS = 0.05
PDF_CACHE_WRITE_ATTEMPTS = 2


def _arxiv_pdf_url(doi: str | None) -> str | None:
    """Resolve native arXiv DOIs independently of supplemental discovery."""
    identity = arxiv_doi_identity(doi or "")
    return f"https://arxiv.org/pdf/{''.join(identity)}" if identity else None


def _normalize_ligatures(text: str) -> str:
    """Decompose typographic ligatures ("ﬀ", "ﬁ") back to plain letters.

    PDF fonts render "ff"/"fi"/"fl" as one glyph, which splits one repo into
    two URLs ("caﬀe" vs "caffe"). NFKC is character-for-character, so unlike
    line-wrap handling it cannot glue unrelated text together.
    """
    return unicodedata.normalize("NFKC", text)


DEPOSIT_TYPES = {"software", "dataset"}
REPOSITORY_ARCHIVE = re.compile(r"^([\w.-]+)/([\w.-]+):\s")
ARCHIVED_DEPOSIT_REASON = "repository_archived_by_this_deposit"


def _canonical_github_url(url: str) -> str:
    """Collapse to https://github.com/owner/repo, the repo's identity.

    Ignores a deeper path (/tree/main, /blob/..., a trailing slash) and a
    "www." host. PDF hyperlinks can point deep into a repo, so a 2-segment
    path cannot be assumed.
    """
    parsed = urlparse(url)
    netloc = "github.com" if parsed.netloc.lower() == "www.github.com" else parsed.netloc
    segments = [s for s in parsed.path.split("/") if s]
    if len(segments) < 2:
        return parsed._replace(netloc=netloc).geturl()
    owner, repo = segments[0], segments[1].removesuffix(".git")
    return f"{parsed.scheme}://{netloc}/{owner}/{repo}"


def _text_url_end(match: re.Match[str]) -> int:
    """Trim a glued sentence or footnote only in prose, never in a PDF hyperlink."""
    end = match.end()
    if match.string.startswith("/", end):
        return end
    tail = _GLUED_TAIL.search(match.group())
    if tail is None or (tail["word"] and not _FOLLOWING_WORD.match(match.string, end)):
        return end
    return match.start() + tail.start()


def _clean_match(raw: str) -> str:
    """Canonicalize the URL after its boundary has been established."""
    url = _EMBEDDED_WRAP.sub("", raw.strip()).rstrip(URL_TRAILING_PUNCT)
    if not url.lower().startswith(("http://", "https://")):
        url = "https://" + url
    return _canonical_github_url(url)


def _slice_context(text: str, start: int, end: int) -> str | None:
    window = text[max(0, start - CONTEXT_WINDOW) : end + CONTEXT_WINDOW]
    return " ".join(window.split()) or None


def _url_candidates(raw: str) -> list[str]:
    variants = [""]
    finished: list[str] = []
    start = 0
    for match in _AMBIGUOUS_WRAP.finditer(raw):
        variants = [prefix + raw[start:match.start()] for prefix in variants]
        if match.group().startswith("-"):
            variants = [prefix + suffix for prefix in variants for suffix in ("", "-")]
        else:
            finished.extend(variants)
        if len(variants) + len(finished) > 32:
            raise ValueError("Too many ambiguous line breaks in a GitHub URL")
        start = match.end()
    variants = finished + [prefix + raw[start:] for prefix in variants]
    return list(dict.fromkeys(
        url for variant in variants
        if urlparse(url := _clean_match(variant)).netloc.lower() == GITHUB_HOST
        and len(urlparse(url).path.strip("/").split("/")) == 2
    ))


def _occurrences_in_text(text: str, page_number: int | None) -> dict[str, list[LinkOccurrence]]:
    """Canonical URL -> every occurrence found in this text."""
    source = "abstract" if page_number is None else "pdf_text"
    found: dict[str, list[LinkOccurrence]] = defaultdict(list)
    for match in GITHUB_URL.finditer(text):
        end = _text_url_end(match)
        raw = text[match.start():end]
        candidates = _url_candidates(raw)
        continuous = "\n" not in raw
        for url in candidates:
            found[url].append(LinkOccurrence(
                context=_slice_context(text, match.start(), end), page_number=page_number,
                source=source, text_start=match.start(), text_end=end,
                raw_url=raw, raw_fragments=[raw],
                candidate_urls=candidates, continuous=continuous,
            ))
    return dict(found)


def _annotation_context(
    page: fitz.Page, page_text: str, rect
) -> tuple[str | None, int | None, int | None]:
    """Context around a clickable label, e.g. a hyperlinked "here"."""
    if rect is None:
        return None, None, None
    try:
        raw_visible = cast(str, page.get_text("text", clip=rect)).strip()
        visible = _normalize_ligatures(raw_visible)
    except Exception:
        return None, None, None
    if not visible:
        return None, None, None
    # Match MuPDF's ASCII case folding so geometry and text offsets stay aligned.
    matches = list(re.finditer(re.escape(visible), page_text, re.IGNORECASE | re.ASCII))
    if not matches:
        return " ".join(visible.split()) or None, None, None
    match = matches[0]
    if len(matches) > 1:
        try:
            hits = page.search_for(raw_visible)
            if len(hits) != len(matches):
                return " ".join(visible.split()) or None, None, None
            target = fitz.Rect(rect)
            index = min(
                range(len(hits)),
                key=lambda current: (
                    hits[current].x0 + hits[current].x1 - target.x0 - target.x1
                ) ** 2 + (
                    hits[current].y0 + hits[current].y1 - target.y0 - target.y1
                ) ** 2,
            )
            match = matches[index]
        except Exception:
            return " ".join(visible.split()) or None, None, None
    return _slice_context(page_text, match.start(), match.end()), match.start(), match.end()


def _pdf_page_occurrences(
    page: fitz.Page, text: str, page_number: int
) -> dict[str, list[LinkOccurrence]]:
    """Everything found on one page.

    URLs spelled out in the text, plus GitHub links reachable only through an
    annotation whose visible label does not spell out the URL.
    """
    found = _occurrences_in_text(text, page_number)
    word_offsets = None
    for link in page.get_links() or []:
        uri = link.get("uri")
        if not uri or link.get("kind") != fitz.LINK_URI:
            continue
        url = _clean_match(uri)
        parsed = urlparse(url)
        if (
            parsed.netloc.lower() != GITHUB_HOST
            or len(parsed.path.strip("/").split("/")) != 2
        ):
            continue
        context, start, end = _annotation_context(page, text, link.get("from"))
        if start is None and link.get("from") is not None:
            if word_offsets is None:
                word_offsets = []
                cursor = 0
                try:
                    words = page.get_text("words")
                except Exception:
                    words = []
                for word in words:
                    visible = _normalize_ligatures(word[4])
                    offset = text.find(visible, cursor)
                    if offset >= 0:
                        cursor = offset + len(visible)
                        word_offsets.append((fitz.Rect(word[:4]), offset, cursor))
            target = fitz.Rect(link["from"])
            overlapping = [
                (offset, stop) for bounds, offset, stop in word_offsets
                if bounds.get_area() and (bounds & target).get_area() >= bounds.get_area() / 2
            ]
            if overlapping:
                start = min(offset for offset, _ in overlapping)
                end = max(stop for _, stop in overlapping)
                context = _slice_context(text, start, end)
        found.setdefault(url, []).append(LinkOccurrence(
            context=context, page_number=page_number, source="pdf_annotation",
            text_start=start, text_end=end, raw_url=uri, raw_fragments=[uri],
            candidate_urls=[url],
        ))
    return found


def _citation_labels(raw: str) -> set[str]:
    """Reference numbers named by one bracketed citation."""
    labels: set[str] = set()
    normalized = raw.replace("\u2013", "-").replace("\u2014", "-")
    for part in re.split(r"[,;]", normalized):
        part = part.strip()
        if not part:
            continue
        if match := re.fullmatch(r"(\d{1,4})\s*-\s*(\d{1,4})", part):
            start, end = map(int, match.groups())
            if start <= end <= start + 50:
                labels.update(str(number) for number in range(start, end + 1))
            continue
        if part.isdigit():
            labels.add(str(int(part)))
    return labels


def _pdf_footnotes(page: fitz.Page, text: str) -> tuple[list[tuple[int, int, str]], list[tuple[int, int, str]]]:
    """Find raised body markers and smaller numbered notes without changing text offsets."""
    markers = []
    definitions = []
    cursor = 0
    heading = _BODY_HEADING.search(text) if page.number == 0 else None
    body_start = heading.end() if heading else 0
    for block in page.get_text("dict", flags=fitz.TEXTFLAGS_TEXT)["blocks"]:
        lines = []
        for line in block.get("lines", []):
            spans = []
            for span in line["spans"]:
                normalized = _normalize_ligatures(span["text"])
                start = text.find(normalized, cursor)
                if start < 0 or not normalized:
                    continue
                cursor = start + len(normalized)
                spans.append((span, start, cursor))
                numbers = list(_SUPERSCRIPT_NUMBER.finditer(span["text"]))
                if span["flags"] & fitz.TEXT_FONT_SUPERSCRIPT and re.fullmatch(r"\d{1,3}", normalized.strip()):
                    numbers = list(re.finditer(r"\d{1,3}", span["text"]))
                for number in numbers:
                    marker_start = start + len(_normalize_ligatures(span["text"][:number.start()]))
                    marker_end = marker_start + len(_normalize_ligatures(number.group()))
                    if marker_start < body_start:
                        continue
                    # Exponents after a single variable or an italic math span
                    # must not become footnotes just because the label matches.
                    if not re.search(r"[^\W\d_]{2,}\d*[.!?)]?\s*$", text[max(0, marker_start - 80):marker_start]):
                        continue
                    previous = spans[-2][0] if len(spans) > 1 else span
                    if previous["flags"] & fitz.TEXT_FONT_ITALIC:
                        continue
                    markers.append((marker_start, marker_end, str(int(_normalize_ligatures(number.group()))),
                                    span["origin"][1], previous["size"]))
            if spans:
                lines.append(spans)
        for index, spans in enumerate(lines):
            first, start, _ = spans[0]
            line_end = spans[-1][2]
            number = _FOOTNOTE_NUMBER.match(text[start:line_end])
            if number is None or not text[start + number.end():line_end].strip():
                continue
            label = str(int(number.group(1)))
            # Several notes may share a block; a note never owns the next one.
            end = next((following[0][1] for following in lines[index + 1:]
                        if _FOOTNOTE_NUMBER.match(text[following[0][1]:following[-1][2]])),
                       lines[-1][-1][2])
            definitions.append((start, end, label, first["origin"][1], first["size"]))
    # The margin keeps body lists out despite small font-size rounding differences.
    notes = [
        (start, end, label) for start, end, label, y, size in definitions
        if any(marker_label == label and marker_y < y and size < body_size * 0.95
               for _, _, marker_label, marker_y, body_size in markers)
    ]
    return [(start, end, label) for start, end, label, _, _ in markers], notes


def _link_reference_contexts(
    pages: list[str], page_occurrences: list[dict[str, list[LinkOccurrence]]],
    footnotes: dict[int, tuple[list[tuple[int, int, str]], list[tuple[int, int, str]]]] | None = None,
) -> None:
    """Attach body citations to repository URLs found in numbered references."""
    if not any(page_occurrences):
        return
    reference_urls: dict[tuple[int | None, str], set[str]] = defaultdict(set)
    reference_candidates: dict[tuple[int | None, str], dict[str, set[str]]] = defaultdict(
        lambda: defaultdict(set)
    )
    excluded_ranges: list[list[tuple[int, int]]] = [[] for _ in pages]
    in_references = False
    references_finished = False
    sections = []

    def record_reference(label: str | None, url: str, occurrence: LinkOccurrence,
                         scope: int | None = None, superscript: bool = False) -> None:
        occurrence.source = "reference"
        occurrence.reference_label = label
        if label is not None:
            key = (scope, "^" + label if superscript else label)
            reference_urls[key].add(url)
            reference_candidates[key][url].update(occurrence.candidate_urls or [url])

    for page_index, text in enumerate(pages):
        if references_finished:
            continue
        section_start = 0
        reference_start = 0
        if not in_references:
            heading = _REFERENCE_HEADING.search(text)
            if heading is None:
                continue
            in_references = True
            section_start = heading.end()
            reference_start = heading.start()

        next_section = _POST_REFERENCE_HEADING.search(text, section_start)
        section_end = next_section.start() if next_section else len(text)
        excluded_ranges[page_index].append((reference_start, section_end))
        sections.append((page_index, section_start, section_end))
        if next_section:
            in_references = False
            references_finished = True

    # A PDF can put the number on its own line or split an entry across pages.
    reference_text = "\n".join(pages[index][start:end] for index, start, end in sections)
    cited_labels = {
        label for text in pages for citation in _CITATION.finditer(text)
        for label in _citation_labels(citation.group("labels"))
    }
    entries = list(_REFERENCE_ENTRY.finditer(reference_text))
    numbers = [int(entry.group("bracket") or entry.group("plain")) for entry in entries]
    entries = [
        entry for index, entry in enumerate(entries)
        if entry.group("bracket") or str(numbers[index]) in cited_labels
        or (numbers[index] < 1000 and (
            (index > 0 and numbers[index - 1] + 1 == numbers[index])
            or (index + 1 < len(numbers) and numbers[index] + 1 == numbers[index + 1])
        ))
    ]
    entry_starts = [entry.start() for entry in entries]
    section_offset = 0
    for page_index, start, end in sections:
        for url, occurrences in page_occurrences[page_index].items():
            for occurrence in occurrences:
                if occurrence.text_start is None or not start <= occurrence.text_start < end:
                    continue
                entry_index = bisect_right(entry_starts, section_offset + occurrence.text_start - start) - 1
                entry = entries[entry_index] if entry_index >= 0 else None
                label = str(int(entry.group("bracket") or entry.group("plain"))) if entry else None
                record_reference(label, url, occurrence)
        section_offset += end - start + 1

    # Numbered footnotes often have no heading. Link one only when the same
    # marker occurs earlier on that page, which keeps ordinary numbered lists
    # from being treated as references merely because they contain a URL.
    for page_index, text in enumerate(pages):
        _, notes = (footnotes or {}).get(page_index, ([], []))
        for start, end, label in notes:
            if any(left <= start < right for left, right in excluded_ranges[page_index]):
                continue
            linked = False
            for url, occurrences in page_occurrences[page_index].items():
                for occurrence in occurrences:
                    if occurrence.text_start is not None and start <= occurrence.text_start < end:
                        record_reference(label, url, occurrence, page_index, superscript=True)
                        linked = True
            if linked:
                excluded_ranges[page_index].append((start, end))
        entries = list(_REFERENCE_ENTRY.finditer(text))
        for index, entry in enumerate(entries):
            if any(start <= entry.start() < end
                   for start, end in excluded_ranges[page_index]):
                continue
            label = str(int(entry.group("bracket") or entry.group("plain")))
            cited_before = any(
                label in _citation_labels(citation.group("labels"))
                for citation in _CITATION.finditer(text, 0, entry.start())
            )
            if not cited_before:
                continue
            entry_end = entries[index + 1].start() if index + 1 < len(entries) else len(text)
            linked = False
            for url, occurrences in page_occurrences[page_index].items():
                for occurrence in occurrences:
                    if occurrence.text_start is None or not entry.start() <= occurrence.text_start < entry_end:
                        continue
                    record_reference(label, url, occurrence, page_index)
                    linked = True
            if linked:
                excluded_ranges[page_index].append((entry.start(), entry_end))

    if not reference_urls:
        return

    for page_index, text in enumerate(pages):
        citations = [
            (citation.start(), citation.end(), _citation_labels(citation.group("labels")), False)
            for citation in _CITATION.finditer(text)
        ]
        markers, _ = (footnotes or {}).get(page_index, ([], []))
        citations.extend((start, end, {label}, True) for start, end, label in markers)
        for citation_start, citation_end, labels, page_scoped in sorted(citations):
            if any(start <= citation_start < end
                   for start, end in excluded_ranges[page_index]):
                continue
            for label in sorted(labels):
                key = ((page_index, "^" + label) if page_scoped else
                       ((page_index, label) if (page_index, label) in reference_urls else (None, label)))
                urls = sorted(reference_urls.get(key, ()))
                for url in urls:
                    page_occurrences[page_index].setdefault(url, []).append(LinkOccurrence(
                        context=_slice_context(text, citation_start, citation_end),
                        page_number=page_index + 1,
                        source="citation",
                        reference_label=label,
                        text_start=citation_start,
                        text_end=citation_end,
                        candidate_urls=sorted(reference_candidates[key][url]),
                    ))


def _extract_pdf(data: bytes) -> tuple[list[str], list[dict[str, list[LinkOccurrence]]]]:
    """Per-page text (for full_text) and per-page link occurrences."""
    with fitz.open(stream=data, filetype="pdf") as doc:
        if not doc.is_pdf or doc.page_count == 0:
            raise ValueError("Response is not a non-empty PDF document")
        pages: list[str] = []
        page_occurrences: list[dict[str, list[LinkOccurrence]]] = []
        footnotes = {}
        for page in doc:
            text = _normalize_ligatures(cast(str, page.get_text()))
            pages.append(text)
            page_occurrences.append(_pdf_page_occurrences(page, text, len(pages)))
            if page_occurrences[-1]:
                footnotes[len(pages) - 1] = _pdf_footnotes(page, text)
        _link_reference_contexts(pages, page_occurrences, footnotes)
    return pages, page_occurrences


def _collect_occurrences(
    abstract: str,
    pdf_page_occurrences: list[dict[str, list[LinkOccurrence]]],
) -> dict[str, list[LinkOccurrence]]:
    """Canonical URL -> every place it was found, abstract first then PDF pages in order.

    Abstract occurrences have no page number. PDF page numbers start at 1.
    """
    occurrences: dict[str, list[LinkOccurrence]] = defaultdict(list)
    for url, found in _occurrences_in_text(abstract, None).items():
        occurrences[url].extend(found)
    # Only uninterrupted visible text in this PDF can settle a wrapped spelling.
    confirmed = {
        (occurrence.pdf_id, urlparse(url).path.casefold()) for page_found in pdf_page_occurrences
        for url, found in page_found.items() for occurrence in found
        if occurrence.source in {"pdf_text", "reference"} and occurrence.continuous
    }
    for page_found in pdf_page_occurrences:
        for url, found in page_found.items():
            for occ in found:
                if len(occ.candidate_urls) > 1:
                    identity = urlparse(url).path.casefold()
                    groups = [_url_candidates(raw) for raw in occ.raw_fragments] or [occ.candidate_urls]
                    remaining = []
                    for group in groups:
                        supported = [candidate for candidate in group
                                     if (occ.pdf_id, urlparse(candidate).path.casefold()) in confirmed]
                        choices = supported or group
                        if identity in {urlparse(candidate).path.casefold() for candidate in choices}:
                            remaining.append(choices)
                    if not remaining:
                        continue
                    resolved = (occ.pdf_id, identity) in confirmed or any(len(group) == 1 for group in remaining)
                    choices = [url] if resolved else list(dict.fromkeys(
                        candidate for group in remaining for candidate in group
                    ))
                    occ = occ.model_copy(update={"candidate_urls": choices})
                occurrences[url].append(occ)
    return _merge_url_spellings(occurrences)


def _merge_url_spellings(occurrences: dict[str, list[LinkOccurrence]]) -> dict[str, list[LinkOccurrence]]:
    merged: dict[str, list[LinkOccurrence]] = {}
    spellings: dict[str, str] = {}
    for url, found in occurrences.items():
        spelling = spellings.setdefault(normalize_repo_url(url), url.strip())
        merged.setdefault(spelling, []).extend(found)
    return merged


def _preserve_pdf_occurrences(
    occurrences_by_url: dict[str, list[LinkOccurrence]],
    previous: RepoLink | None,
    failed_pdf_ids: set[str] | None = None,
    *, keep_unattributed: bool = True,
) -> dict[str, list[LinkOccurrence]]:
    """Keep evidence from the last readable PDF when a retry cannot read it."""
    if previous is None:
        return occurrences_by_url
    for link in previous.links:
        preserved = [
            occ for occ in link.occurrences if occ.page_number is not None
            and (failed_pdf_ids is None or (occ.pdf_id is None and keep_unattributed) or occ.pdf_id in failed_pdf_ids)
        ]
        if not preserved:
            continue
        current = occurrences_by_url.setdefault(link.url, [])
        seen = {occ.model_dump_json() for occ in current}
        for occurrence in preserved:
            key = occurrence.model_dump_json()
            if key in seen:
                continue
            seen.add(key)
            current.append(occurrence)
    return occurrences_by_url


def _tag_pdf_occurrences(
    page_occurrences: list[dict[str, list[LinkOccurrence]]],
    pdf_id: str,
) -> None:
    """Attach one source-record cache identity to extracted occurrences."""
    for page_found in page_occurrences:
        for found in page_found.values():
            for occurrence in found:
                occurrence.pdf_id = pdf_id


def _archived_repository_url(publication: Publication) -> str | None:
    """The repository a software or dataset deposit is an archive of.

    Zenodo mints a DOI for every GitHub release and OpenAlex indexes each as a
    work of its own (e.g. "asl/BandageNG: Continuous build"). The archived
    repository is named in the title, so the deposit can point at it.
    """
    if publication.type not in DEPOSIT_TYPES:
        return None
    match = REPOSITORY_ARCHIVE.match(publication.title or "")
    if not match:
        return None
    return f"https://github.com/{match.group(1)}/{match.group(2)}"


class _PdfCacheWriteError(RuntimeError):
    """A parsed PDF could not be stored."""


class _PdfInputsChanged(Exception):
    """Extraction used a publication snapshot that is no longer current."""


@dataclass
class _PdfResult:
    primary: dict[str, tuple[list[str], PdfEvidence] | None] = field(default_factory=dict)
    primary_errors: dict[str, str] = field(default_factory=dict)
    legacy_primary_aliases: dict[str, str] = field(default_factory=dict)
    download_errors: list[str] = field(default_factory=list)
    error: str | None = None
    parsed_ids: set[str] = field(default_factory=set)
    run_main: bool = True
    missing_evidence: bool = False
    main_finalized: bool = False
    cache_write_failed: bool = False
    reviewed_revocations: set[str] = field(default_factory=set)
    superseded_ids: set[str] = field(default_factory=set)
    supplemental_text: list[list[str]] = field(default_factory=list)
    supplemental_evidence: dict[str, list[LinkOccurrence]] = field(default_factory=dict)
    arxiv_states: dict[str, ProcessingState] = field(default_factory=dict)

    def add_primary(self, key: str, pages: list[str], occurrences: PdfEvidence) -> None:
        _tag_pdf_occurrences(occurrences, key)
        self.primary[key] = pages, occurrences
        self.parsed_ids.add(key)
        self.clear_primary_error(key)

    def clear_primary_error(self, key: str) -> None:
        self.primary_errors.pop(key, None)
        if legacy_id := self.legacy_primary_aliases.get(key):
            self.primary_errors.pop(legacy_id, None)
            self.superseded_ids.add(legacy_id)

    @property
    def has_primary(self) -> bool:
        """A reviewed supplement cannot substitute for a failed native download."""
        return any(document is not None and not key.startswith("approved-") for key, document in self.primary.items())

    def missing_evidence_for(self, key: str, missing: set[str]) -> bool:
        return key in missing or self.legacy_primary_aliases.get(key) in missing

    def primary_content(self) -> tuple[list[str], PdfEvidence]:
        pages, occurrences = [], []
        for document in self.primary.values():
            if document is not None:
                text, evidence = document
                pages.extend(text)
                occurrences.extend(evidence)
        return pages, occurrences

    def checkpoint(self, path: Path) -> None:
        path.write_bytes(_PDF_CHECKPOINT.dump_json((self.primary, self.supplemental_text, self.supplemental_evidence)))

    def clear_payload(self) -> None:
        self.primary.clear()
        self.supplemental_text.clear()
        self.supplemental_evidence.clear()

    def restore(self, path: Path) -> None:
        self.primary, self.supplemental_text, self.supplemental_evidence = _PDF_CHECKPOINT.validate_json(path.read_bytes())


@dataclass(frozen=True)
class _PdfRequest:
    publication: Publication
    url: str
    options: dict[str, int]
    state: DownloadState = field(default_factory=DownloadState)
    crawler_probe: bool = False
    reviewed: bool = False

    @property
    def host(self) -> str:
        prepared = self.state.prepared
        return _pdf_host(prepared.url if prepared is not None else self.url)


@dataclass(frozen=True)
class _PdfSave:
    publication: Publication
    record_key: str
    data: bytes
    source_url: str | None = None
    inputs_key: str | None = None
    target_publication_id: str | None = None

    @property
    def host(self) -> str:
        return ""


@dataclass(frozen=True)
class _ArxivCacheMiss:
    publication: Publication
    url: str

    @property
    def key(self) -> str:
        return _canonical_arxiv_pdf(self.url) or self.url

    @property
    def host(self) -> str:
        return _pdf_host(self.url)


@dataclass(frozen=True)
class _ArxivLease:
    waited: bool
    release: Callable[[], None]


_PdfTask = _PdfRequest | _PdfSave
_PdfStep = _PdfTask | _ArxivCacheMiss
_PdfResponse = bytes | tuple[bytes, str] | None
_PdfResume = _PdfResponse | _ArxivLease
_PdfWorkflow = Generator[_PdfStep, _PdfResume, _PdfResult]


def _pdf_host(url: str) -> str:
    with suppress(ValueError):
        return urlparse(url).hostname or ""
    return ""


def _primary_pdf_record(publication: Publication) -> PublicationSourceRecord | None:
    return next((record for record in publication.source_records if record.pdf_urls or record.doi), None)


def _pdf_record_ids(pub: Publication, primary_id: str) -> dict[str, None]:
    return dict.fromkeys([
        primary_id,
        *(pub.source_keys if pub.schema_version >= 2 else []),
        *pub.merged_ids,
        *(version.openalex_id for version in pub.versions),
    ])


def _clear_verdict(link: CodeLink) -> bool:
    """Reset a link verdict to pending so relevance is re-assessed."""
    link.set_verdict(ClassificationStatus.PENDING)
    return True


def _invalidate_automatic_verdict(link: CodeLink) -> bool:
    """Clear the verdict for changed automatic evidence, but keep deterministic archives."""
    if link.llm_reason == ARCHIVED_DEPOSIT_REASON:
        return False
    return _clear_verdict(link)


def _is_manual_link(link: CodeLink) -> bool:
    """Recognize the evidence-free positive verdict written by the manual-add recipe."""
    return not link.occurrences and link.is_relevant is True


def _legacy_abstract(occurrence: LinkOccurrence) -> bool:
    return occurrence.source == "abstract" and occurrence.text_start is None and occurrence.text_end is None


def _remove_stale_evidence(
    row: RepoLink,
    fresh: dict[str, list[LinkOccurrence]],
    reread: set[str],
    *,
    reconcile_abstract: bool = False,
    drop_unattributed_pdf: bool = False,
    archived: str | None = None,
) -> bool:
    """Remove only automatic evidence absent from refreshed abstracts or reread PDFs."""
    extracted_pdf_sources = {"pdf_text", "pdf_annotation", "reference", "citation"}
    abstract_sources = {"abstract", "deposit_title"}
    archived_identity = normalize_repo_url(archived) if archived else None
    fresh_keys = {
        normalize_repo_url(url): {o.model_dump_json() for o in occurrences}
        for url, occurrences in fresh.items()
    }
    fresh_abstract = {
        normalize_repo_url(url): {o.context for o in occurrences if o.source == "abstract"}
        for url, occurrences in fresh.items()
    }
    bindings = defaultdict(set)
    for link in row.links:
        url, github_id = link.repository_citation
        bindings[url].add(github_id)
    retained = []
    reopen = False
    for link in row.links:
        if _is_manual_link(link):
            retained.append(link)
            continue
        identity = normalize_repo_url(link.url)
        known = fresh_keys.get(identity, set())
        known_abstract = fresh_abstract.get(identity, set())
        stale_archived = (
            reconcile_abstract
            and link.llm_reason == ARCHIVED_DEPOSIT_REASON
            and identity != archived_identity
        )
        occurrences = []
        for o in link.occurrences:
            is_pdf = o.source in extracted_pdf_sources or (o.source is None and o.page_number is not None)
            stale_pdf = is_pdf and (o.pdf_id in reread or (drop_unattributed_pdf and o.pdf_id is None)) and (
                o.model_dump_json() not in known
            )
            stale_abstract = (
                reconcile_abstract
                and o.page_number is None
                and o.source in abstract_sources
                and o.model_dump_json() not in known
                and not (_legacy_abstract(o) and o.context in known_abstract)
            )
            if not stale_pdf and not stale_abstract:
                occurrences.append(o)
        if len(occurrences) != len(link.occurrences):
            link.occurrences = occurrences
            keep_archived = link.llm_reason == ARCHIVED_DEPOSIT_REASON and not stale_archived
            if not occurrences and (not known or len(bindings[identity]) > 1) and not keep_archived:
                reopen = True
                continue
            reopen |= _clear_verdict(link) if stale_archived else _invalidate_automatic_verdict(link)
        elif stale_archived:
            reopen |= _clear_verdict(link)
        retained.append(link)
    row.links = retained
    return reopen


def _merge_additional_evidence(
    row: RepoLink, evidence: dict[str, list[LinkOccurrence]], archived: str | None,
) -> bool:
    """Append distinct occurrences and reopen only verdicts touched by new evidence."""
    by_url: dict[str, list[CodeLink]] = defaultdict(list)
    for link in row.links:
        by_url[normalize_repo_url(link.url)].append(link)
    archived_identity = normalize_repo_url(archived) if archived else None
    reopen = False
    for url, occurrences in evidence.items():
        identity = normalize_repo_url(url)
        links = by_url[identity]
        if len({link.repository_github_id for link in links}) > 1:
            seen = {o.model_dump_json() for link in links for o in link.occurrences}
            occurrences = [o for o in occurrences if o.model_dump_json() not in seen]
            if not occurrences:
                continue
            links = [link for link in links if link.repository_github_id is None]
        link = min(links, key=_is_manual_link, default=None)
        if link is not None and _is_manual_link(link):
            continue
        if link is None:
            link = CodeLink(url=url, host=urlparse(url).netloc)
            row.links.append(link)
            by_url[identity].append(link)
            reopen = True
        if archived_identity and identity == archived_identity and (
            link.classification_status != ClassificationStatus.CLASSIFIED
            or link.is_relevant is not True
            or link.llm_confidence != 1.0
            or link.llm_reason != ARCHIVED_DEPOSIT_REASON
        ):
            link.set_verdict(ClassificationStatus.CLASSIFIED, True, 1.0, ARCHIVED_DEPOSIT_REASON)
            reopen = True
        seen = {occ.model_dump_json() for occ in link.occurrences}
        legacy_abstract = {
            occ.context: index for index, occ in enumerate(link.occurrences) if _legacy_abstract(occ)
        }
        added = False
        for occurrence in occurrences:
            key = occurrence.model_dump_json()
            if key in seen:
                continue
            seen.add(key)
            if occurrence.source == "abstract" and not _legacy_abstract(occurrence):
                index = legacy_abstract.pop(occurrence.context, None)
                if index is not None:
                    # Fill missing offsets without reopening the verdict for the same context.
                    link.occurrences[index] = occurrence
                    continue
            link.occurrences.append(occurrence)
            added = True
        if added:
            _invalidate_automatic_verdict(link)
        reopen |= link.classification_status == ClassificationStatus.PENDING
    return reopen


PdfEvidence = list[dict[str, list[LinkOccurrence]]]
PdfPages = tuple[list[str], PdfEvidence, str | None]
ArxivPdfPages = tuple[list[str], PdfEvidence, str | None, str | None]
_PDF_CHECKPOINT = TypeAdapter(tuple[
    dict[str, tuple[list[str], PdfEvidence] | None], list[list[str]], dict[str, list[LinkOccurrence]],
])


def _canonical_arxiv_pdf(url: str) -> str | None:
    """Record the public arXiv identity without URL query parameters or fragments."""
    identity = arxiv_pdf_identity(url, pdf_only=True)
    return f"https://arxiv.org/pdf/{''.join(identity)}" if identity else None


def _compatible_arxiv_pdf(requested: str, actual: str | None) -> bool:
    """An explicit revision requires an exact match; an unversioned URL does not claim one."""
    expected = arxiv_pdf_identity(requested)
    observed = arxiv_pdf_identity(actual, pdf_only=True) if actual else None
    return bool(expected and observed and expected[0] == observed[0]
                and (not expected[1] or expected[1] == observed[1]))


def _validate_arxiv_redirect(requested: str, actual: str) -> None:
    if not _compatible_arxiv_pdf(requested, actual):
        raise ValueError("arXiv PDF response does not match the requested work or revision")


_ARXIV_PREPRINT_QUERY = {
    "$or": [
        {"doi": {"$regex": "arxiv", "$options": "i"}},
        {"pdf_urls": {"$regex": r"arxiv\.org", "$options": "i"}},
        {"source_records.doi": {"$regex": "arxiv", "$options": "i"}},
        {"source_records.pdf_urls": {"$regex": r"arxiv\.org", "$options": "i"}},
    ]
}


_PdfDownloadErrors = dict[tuple[str, str, str], str]


def _published_aliases(config: Settings) -> dict[str, set[str]] | None:
    """Find each publication's graph identities, or signal an unavailable lookup."""
    if not config.neo4j_password:
        return None
    try:
        client = Neo4jClient(config.neo4j_uri, config.neo4j_user, config.neo4j_password,
                            connection_timeout=2, retry_time=0)
        try:
            aliases = client.fetch_merged_id_map("Publication")
        finally:
            client.close()
    except (DriverError, Neo4jError, MergeAliasConflict, ValueError) as error:
        logger.warning("code_links: cannot resolve publication aliases in Neo4j (%s)", type(error).__name__)
        return None
    by_id: dict[str, set[str]] = defaultdict(set)
    for alias, survivor in aliases.items():
        by_id[survivor].update((alias, survivor))
    return {node_id: ids for ids in by_id.values() for node_id in ids}


def _publication_pdf_aliases(publication: Publication, published: Mapping[str, set[str]] | None) -> list[str]:
    """Resolve graph identities even when a prepared merge has not yet been published."""
    prepared = {
        publication.id, *publication.merged_ids, *publication.source_keys,
        *(record.source_id for record in publication.source_records if record.source == "openalex"),
        *(version.openalex_id for version in publication.versions),
    }
    if not published:
        return sorted(prepared)
    return sorted(prepared.union(*(published[key] for key in prepared if key in published)))


def _unowned_pdf_ids(keys: set[str]) -> set[str]:
    """Legacy keys lack owners for every PDF. Mixed keys mark just those still unresolved."""
    if any(key.startswith("pdf-owner-") for key in keys):
        return {key.removeprefix("unowned-") for key in keys if key.startswith("unowned-approved-")}
    return {key for key in keys if key.startswith("approved-")}


def merged_pdf_request_key(current: str | None, donor: str) -> str | None:
    """Keep unknown owner information before combining approvals from two publications."""
    known = set(current.split(",")) if current else set()
    inherited = {key for key in donor.split(",") if key.startswith(("approved-", "pdf-owner-", "unowned-approved-"))}
    if not inherited:
        return current
    combined = known | inherited
    if any(key.startswith("pdf-owner-") for key in combined):
        combined.update("unowned-" + key for key in _unowned_pdf_ids(known) | _unowned_pdf_ids(inherited))
    return ",".join(sorted(combined))


def _offline_pdf_sources(approved: Mapping[str, Iterable[object]]) -> dict[str, tuple[str, set[str]]]:
    """Index active approvals once when the graph cannot resolve publication aliases."""
    sources: dict[str, tuple[str, set[str]]] = {}
    for alias, urls in approved.items():
        for url in urls:
            if isinstance(url, str):
                sources.setdefault(_approved_pdf_id(url), (url, set()))[1].add(alias)
    return sources


def _approved_pdf_inputs(
    aliases: list[str], approved: Mapping[str, Iterable[object]], state: ProcessingState | None,
    previous: RepoLink | None, offline_urls: dict[str, tuple[str, set[str]]] | None,
) -> tuple[dict[str, str], set[str]]:
    """Keep graph-only approvals scoped to their original targets during an outage."""
    if not approved:
        return {}, set()
    known = set((state.request_key or "").split(",")) if state else set()
    targets = {unquote(key.removeprefix("pdf-owner-")) for key in known if key.startswith("pdf-owner-")}
    current = set(aliases)
    if offline_urls is not None:
        current.update(targets)
    extra: dict[str, str] = {}
    owners: set[str] = set()
    for alias in sorted(current):
        for url in approved.get(alias, ()):
            if not isinstance(url, str):
                continue
            source_id = _approved_pdf_id(url)
            if alias in aliases or source_id in known:
                extra[source_id] = url
                owners.add("pdf-owner-" + quote(alias, safe=""))
    if offline_urls:
        if previous and not targets:
            known.update(occ.pdf_id for link in previous.links for occ in link.occurrences if occ.pdf_id)
        for key in sorted(_unowned_pdf_ids(known) & offline_urls.keys()):
            url, approving_ids = offline_urls[key]
            if approving_ids - current:
                extra[key] = url
                if owners:
                    owners.add("unowned-" + key)
    return extra, owners


def _pdf_decision_history(mongo_db: Database | None) -> tuple[dict[str, datetime | None], dict[str, set[str]]]:
    # Older releases could put a reviewed download under the primary id.
    history: dict[str, datetime | None] = {}
    source_ids: dict[str, set[str]] = defaultdict(set)
    if mongo_db is None:
        return history, source_ids
    for row in mongo_db[COLLECTION].find(
        {"label": "Publication", "append_fields.pdf_urls": {"$exists": True}},
        {"target_id": 1, "created_at": 1, "append_fields.pdf_urls": 1},
    ):
        target = row["target_id"]
        history[target] = row.get("created_at")
        urls = row["append_fields"]["pdf_urls"]
        if isinstance(urls, list):
            source_ids[target].update(_approved_pdf_id(url) for url in urls if isinstance(url, str))
    # A later full-field edit can remove append_fields from the override record.
    for row in mongo_db[link_suggestions.COLLECTION].find(
        {"proposed_relation": link_suggestions.FULL_TEXT, "status": link_suggestions.APPROVED},
        {"publication_id": 1, "submitted_at": 1, "evidence_url": 1, "applied_effect": 1},
    ):
        target = row["publication_id"]
        submitted = row.get("submitted_at")
        if target not in history or (submitted and history[target] and submitted < history[target]):
            history[target] = submitted
        receipt = row.get("applied_effect") or {}
        url = safe_evidence_url(receipt.get("evidence_url") or row.get("evidence_url"))
        if url:
            source_ids[receipt.get("publication_id") or target].add(_approved_pdf_id(url))
    return history, source_ids


class _PublicationPdfs(NamedTuple):
    publication: Publication
    approved: dict[str, str]
    request_key: str | None
    legacy: set[str]
    historical_approvals: set[str]

    def reviews_changed(self, state: ProcessingState | None, previous: RepoLink | None) -> bool:
        """A dedup survivor may inherit occurrences absent from its own request key."""
        if self.request_key != (state.request_key if state else None):
            return True
        return previous is not None and any(
            occ.pdf_id and occ.pdf_id.startswith("approved-") and occ.pdf_id not in self.approved
            for link in previous.links for occ in link.occurrences
        )


class CodeLinksStage(EnrichmentStage):
    name = "code_links"
    progress_label = "Publications: finding code links in abstracts and PDFs"

    def _candidates(
        self, publications: list[Publication], previous_links: dict[str, RepoLink], group_ids: Collection[str],
    ) -> list[Publication]:
        mongo_db = getattr(self.prepared, "db", None)
        approved_pdfs = (
            appended_field_values(mongo_db, "Publication", "pdf_urls")
            if mongo_db is not None
            else {}
        )
        deleted = tombstoned_ids(mongo_db, "Publication") if mongo_db is not None else set()
        history, source_ids = _pdf_decision_history(mongo_db)
        published = _published_aliases(self.config) if publications and (approved_pdfs or history) else {}
        active = _offline_pdf_sources(approved_pdfs) if published is None else None
        self.reviewed_inputs: dict[str, _PublicationPdfs] = {}
        candidates = []
        for publication in publications:
            if not self.selected("publications", publication.id):
                continue
            state = publication.processing.get(self.name)
            aliases = _publication_pdf_aliases(publication, published)
            previous = previous_links.get(publication.id)
            extra, owners = _approved_pdf_inputs(aliases, approved_pdfs, state, previous, active)
            legacy = self._unattributed_ids(publication, previous, aliases, history)
            request_key = ",".join(sorted([*extra, *owners, *("excluded-" + key for key in legacy)])) or None
            if not request_key and state and state.request_key:
                request_key = "reviewed"
            past = {source_id for alias in aliases for source_id in source_ids.get(alias, ())}
            inputs = _PublicationPdfs(publication, extra, request_key, legacy, past)
            self.reviewed_inputs[publication.id] = inputs
            if (
                self.needs_attempt(state)
                or inputs.reviews_changed(state, previous)
                or any(self.needs_attempt(source.state) for source in publication.arxiv_sources)
                or (
                    publication.id not in group_ids and publication.id not in deleted
                    and (previous is None or self._should_claim_links(publication, previous))
                )
            ):
                candidates.append(publication)
        return candidates

    @staticmethod
    def _should_claim_links(publication: Publication, previous: RepoLink) -> bool:
        """Leave pending abstract-only mentions scoped to the group that extracted them."""
        assessment = publication.processing.get("link_relevance")
        if not previous.links or (assessment and assessment.status != ProcessingStatus.NOT_STARTED):
            return True
        return any(
            link.classification_status != ClassificationStatus.PENDING
            or not link.occurrences
            or any(occ.source != "abstract" for occ in link.occurrences)
            for link in previous.links
        )

    def _unattributed_ids(
        self, publication: Publication, previous: RepoLink | None, aliases: list[str], history: dict[str, datetime | None],
    ) -> set[str]:
        if not any(alias in history for alias in aliases):
            return set()
        state = publication.processing.get(self.name)
        old_ids = set((state.request_key or "").split(",")) if state else set()
        legacy_results = (state is None or not state.request_key) and (
            publication.full_text_ref or publication.full_text or publication.has_code or publication.code_url or
            (previous and any(occ.page_number is not None for link in previous.links for occ in link.occurrences))
        )
        legacy: set[str] = set()
        for alias in aliases:
            if alias in history:
                for pdf_id in {publication.id, alias}:
                    if self.pdf_store.unattributed_since(
                        pdf_id, history[alias], missing_evidence=bool(legacy_results) or "excluded-" + pdf_id in old_ids
                    ):
                        legacy.add(pdf_id)
        # Source-record keys and legacy work IDs can resolve to the same file.
        # Reject its contents under every alias if the pointer lacks provenance.
        if legacy:
            excluded_files = {self.pdf_store.cache_identity(key) for key in legacy if self.pdf_store.exists(key)}
            legacy.update(key for key in aliases if self.pdf_store.cache_identity(key) in excluded_files)
        return legacy

    def _all_arxiv_publications(self) -> list[Publication]:
        """Load candidate arXiv publications across every group so shared caches reuse safely."""
        rows = self.prepared.db["publications"].find(
            _ARXIV_PREPRINT_QUERY,
            {"_id": False, "groups": False, "_version": False},
        )
        return [Publication.model_validate(row) for row in rows]

    def run(self, *, for_preprint_discovery: bool = False,
            previous_download_errors: _PdfDownloadErrors | None = None,
            crawler_available: bool | None = None) -> dict[str, int]:
        self.for_preprint_discovery = for_preprint_discovery
        self.previous_download_errors = previous_download_errors or {}
        self.download_errors: _PdfDownloadErrors = {}
        self.cache_failures: set[str] = set()
        if self.selection is not None and self.selection.entity == "publications":
            publications = self.prepared.get_models("publications", self.selection.ids, Publication, in_group=True)
        else:
            publications = self.prepared.read_models("publications", Publication)
        publications = list(publications)
        stats: dict[str, int] = {}
        if for_preprint_discovery:
            arxiv = ArxivVersionsStage(self.prepared, self.raw, self.config, self.selection, self.force)
            stats["arxiv_found"] = len(arxiv.seed_native_pdfs(publications))
        links_by_publication = {
            row.publication_id: row for row in self.prepared.read_models("repo_links", RepoLink)
        }
        self.pdf_store = PdfStore(self.prepared.db, self.config.pdf_dir)
        # A merged publication can inherit evidence absent from its own request
        # key even when only another group has processed its links so far.
        missing = (
            pub.id for pub in publications
            if pub.id not in links_by_publication and self.selected("publications", pub.id)
        )
        other_groups = self.prepared.get_models("repo_links", missing, RepoLink)
        previous_links = links_by_publication | {row.publication_id: row for row in other_groups}
        candidates = self._candidates(publications, previous_links, links_by_publication.keys())
        self.preprints = (
            arxiv_preprints(self._all_arxiv_publications()) if any(pub.arxiv_sources for pub in candidates) else {}
        )
        self.crawler_available = crawler_available
        self.http = PdfDownloader(self.config, client_factory=HttpClient)
        self.processed_publications: set[str] = set()

        def persist(pub: Publication, fetched: _PdfResult) -> None:
            try:
                links_by_publication[pub.id] = self._save_result(pub, fetched)
            except (_PdfInputsChanged, PreparedRowMissing, PreparedWriteRejected):
                logger.info("code_links: inputs changed for %s", pub.id)
            else:
                self.processed_publications.add(pub.id)

        # Windows can resolve a missing file and its parent under different
        # path namespaces if another worker creates the directory mid-check.
        if candidates:
            with suppress(OSError):
                self.config.pdf_dir.mkdir(parents=True, exist_ok=True)
        with closing(self.http):
            self._fetch_all(candidates, previous_links, persist)
        return {**stats, "publications": len(self.processed_publications), "repo_links": len(links_by_publication)}

    def _perform_pdf_io(self, task: _PdfTask) -> _PdfResponse:
        if isinstance(task, _PdfSave):
            self._save_pdf(task)
            return None
        if task.reviewed:
            if arxiv_pdf_identity(task.url):
                data, actual_url = download_public_pdf_with_url(task.url, self.config.request_timeout)
                _validate_arxiv_redirect(task.url, actual_url)
                return data
            return download_public_pdf(task.url, self.config.request_timeout)
        approved = self.reviewed_inputs[task.publication.id].approved
        if task.url in approved.values() or (_canonical_arxiv_pdf(task.url) and any(
            _canonical_arxiv_pdf(url) == _canonical_arxiv_pdf(task.url) for url in approved.values()
        )):
            if _canonical_arxiv_pdf(task.url):
                return download_public_pdf_with_url(task.url, self.config.request_timeout)
            return download_public_pdf(task.url, self.config.request_timeout)
        if _canonical_arxiv_pdf(task.url):
            return self.http.get_bytes_with_url(task.url, state=task.state, **task.options)
        return self.http.get_bytes(task.url, state=task.state, **task.options)

    def _save_pdf(self, task: _PdfSave) -> None:
        def confirm_inputs() -> None:
            current = next(self.prepared.get_models(
                "publications", [task.publication.id], Publication, in_group=True,
            ), None)
            self._check_inputs(task.publication, current)
            if task.target_publication_id is not None:
                target = next(self.prepared.get_models(
                    "publications", [task.target_publication_id], Publication,
                ), None)
                if target is None or publication_pdf_inputs(target).get(task.record_key) != task.inputs_key:
                    raise _PdfInputsChanged

        for attempt in range(PDF_CACHE_WRITE_ATTEMPTS):
            try:
                if task.inputs_key is None:
                    confirm_inputs()
                    self.pdf_store.save_source(task.record_key, task.data)
                else:
                    self.pdf_store.save(task.record_key, task.data, source_url=task.source_url,
                                        inputs_key=task.inputs_key, confirm=confirm_inputs)
                return
            except (OSError, PyMongoError) as error:
                if attempt + 1 == PDF_CACHE_WRITE_ATTEMPTS:
                    reason = redact_text(error) or type(error).__name__
                    raise _PdfCacheWriteError(f"PDF cache write failed: {reason}") from None

    def _group_by_primary_host(self, candidates: list[Publication]) -> dict[str, deque[Publication]]:
        groups: dict[str, deque[Publication]] = {}
        for publication in candidates:
            record = _primary_pdf_record(publication)
            urls = record.pdf_urls if record else publication.pdf_urls
            doi = record.doi if record else publication.doi
            source = next(iter(urls), self.config.pdf_crawler_url if doi else "")
            groups.setdefault(_pdf_host(source), deque()).append(publication)
        return groups

    def _fetch_all(self, candidates: list[Publication], previous_links: dict[str, RepoLink],
                   persist: Callable[[Publication, _PdfResult], None]) -> None:
        """Queue individual sources and checkpoint their results on the caller thread."""
        workers = self.config.code_links_concurrency
        workflow_limit = 2 * workers
        pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="pauk-pdf")
        pending: dict[Future[_PdfResponse], tuple[_PdfWorkflow, _PdfTask, str]] = {}
        remaining: dict[str, list[tuple[float, int, _PdfWorkflow, _PdfTask]]] = {}
        deferred: list[tuple[float, int, _PdfWorkflow, _PdfTask]] = []
        sequence = count()
        workflows: set[_PdfWorkflow] = set()
        workflow_hosts: dict[_PdfWorkflow, str] = {}
        parked: dict[_PdfWorkflow, tuple[Publication, _PdfResult, Path | None]] = {}
        ready_network: dict[str, list[tuple[float, int, _PdfWorkflow, _PdfTask]]] = {}
        checkpoint_resources = ExitStack()
        checkpoint_dir: Path | None = None
        checkpoint_failed = False
        first_requests: set[_PdfWorkflow] = set()
        completed: deque[tuple[Publication, _PdfResult]] = deque()
        partial: dict[str, tuple[Publication, _PdfResult]] = {}
        crawler_waiters: list[tuple[Publication, _PdfWorkflow]] = []
        ready_crawler: deque[tuple[Publication, _PdfWorkflow]] = deque()
        waiting_for_crawler: deque[Publication] = deque()
        publications = self._group_by_primary_host(candidates)
        waiting_for_network: dict[str, deque[Publication]] = {}
        active_arxiv: set[str] = set()
        waiting_arxiv: dict[str, list[Publication]] = defaultdict(list)
        arxiv_waiters: dict[str, deque[tuple[_PdfWorkflow, _ArxivCacheMiss]]] = defaultdict(deque)
        ready_arxiv: deque[tuple[_PdfWorkflow, _ArxivCacheMiss, bool]] = deque()
        ready_publications: deque[Publication] = deque()
        host_ready_at: dict[str, float] = {}
        reserved = Counter()
        done_count = 0
        reported = 0.0
        stopped: Exception | KeyboardInterrupt | None = None

        def heartbeat() -> bool:
            nonlocal reported, stopped
            if stopped is None and self.on_progress is not None and monotonic() - reported >= self.REPORT_SECONDS:
                reported = monotonic()
                try:
                    self.on_progress(self.progress_label, done_count, len(candidates))
                except (Exception, KeyboardInterrupt) as error:
                    stopped = error
            return stopped is None

        def enqueue(workflow: _PdfWorkflow, task: _PdfTask) -> None:
            deadline = task.state.deadline if isinstance(task, _PdfRequest) else None
            queues = ready_network if workflow in parked else remaining
            heappush(queues.setdefault(task.host, []), (
                deadline if deadline is not None else float("inf"), next(sequence), workflow, task,
            ))

        def host_can_start(host: str, now: float) -> bool:
            return not host or (reserved[host] < self.config.pdf_host_concurrency and host_ready_at.get(host, 0) <= now)

        def has_workflow_space() -> bool:
            return len(workflows) - len(parked) < workflow_limit

        def can_admit_host(host: str, now: float, *, continuing: _PdfWorkflow | None = None) -> bool:
            # Keep part of the window available when one host's partial results wait for retries.
            return host_can_start(host, now) and (
                not host or sum(current == host and workflow != continuing
                                for workflow, current in workflow_hosts.items()) < workers
            )

        def park(workflow: _PdfWorkflow, publication: Publication) -> None:
            nonlocal checkpoint_dir, checkpoint_failed
            if workflow in parked or stopped is not None:
                return
            _, result = partial[publication.id]
            path = None
            if result.parsed_ids:
                try:
                    if checkpoint_dir is None:
                        checkpoint_dir = Path(checkpoint_resources.enter_context(
                            TemporaryDirectory(prefix=".code-links-", dir=self.config.pdf_dir),
                        ))
                    path = checkpoint_dir / f"{next(sequence)}.json"
                    result.checkpoint(path)
                except OSError as error:
                    if not checkpoint_failed:
                        logger.warning("code_links: could not park parsed PDFs: %s", redact_text(error))
                        checkpoint_failed = True
                    return
            parked[workflow] = publication, result, path
            del partial[publication.id]
            workflow_hosts.pop(workflow, None)
            if path is not None:
                result.clear_payload()

        def restore(workflow: _PdfWorkflow) -> None:
            if workflow in parked:
                publication, result, path = parked[workflow]
                if path is not None:
                    result.restore(path)
                partial[publication.id] = publication, result
                del parked[workflow]
                if path is not None:
                    with suppress(OSError):
                        path.unlink()

        def release_arxiv(key: str) -> None:
            active_arxiv.remove(key)
            ready_arxiv.extend((workflow, task, True) for workflow, task in arxiv_waiters.pop(key, ()))
            ready_publications.extend(waiting_arxiv.pop(key, ()))

        def release(publication: Publication, workflow: _PdfWorkflow) -> None:
            partial.pop(publication.id, None)
            workflows.remove(workflow)
            workflow_hosts.pop(workflow, None)
            first_requests.discard(workflow)

        def queue_step(workflow: _PdfWorkflow, task: _PdfStep) -> None:
            if isinstance(task, _ArxivCacheMiss):
                if task.key in active_arxiv:
                    park(workflow, task.publication)
                    arxiv_waiters[task.key].append((workflow, task))
                else:
                    if workflow not in parked:
                        workflow_hosts[workflow] = task.host
                    ready_arxiv.append((workflow, task, False))
                return
            if isinstance(task, _PdfRequest) and task.crawler_probe:
                crawler_waiters.append((task.publication, workflow))
                if len(crawler_waiters) > 1:
                    park(workflow, task.publication)
                    return
            if isinstance(task, _PdfRequest):
                if (len(workflows) - len(parked) > workflow_limit
                        or not can_admit_host(task.host, monotonic(), continuing=workflow)):
                    park(workflow, task.publication)
                if workflow not in parked:
                    workflow_hosts[workflow] = task.host
            enqueue(workflow, task)

        def advance(publication: Publication, workflow: _PdfWorkflow, *, data: _PdfResume = None,
                    error: Exception | None = None) -> None:
            try:
                if error is not None:
                    task = workflow.throw(error)
                elif data is not None:
                    task = workflow.send(data)
                else:
                    task = next(workflow)
            except (StopIteration, _PdfInputsChanged) as finished:
                release(publication, workflow)
                if isinstance(finished, StopIteration):
                    completed.append((publication, finished.value))
                else:
                    logger.info("code_links: inputs changed for %s", publication.id)
            else:
                queue_step(workflow, task)

        def probe_cache(publication: Publication, *, admit_network: bool) -> None:
            """Keep parsed evidence when the next request cannot start."""
            workflow = self._pdf_workflow(publication, previous_links.get(publication.id), partial)
            try:
                task = next(workflow)
            except StopIteration as finished:
                partial.pop(publication.id, None)
                completed.append((publication, finished.value))
                return
            crawler_probe = isinstance(task, _PdfRequest) and task.crawler_probe
            waits_for_crawler = crawler_probe and bool(crawler_waiters)
            waits_for_arxiv = isinstance(task, _ArxivCacheMiss) and task.key in active_arxiv
            can_start = (admit_network and len(pending) < workers and not waits_for_crawler
                         and not waits_for_arxiv and can_admit_host(task.host, monotonic()))
            if can_start or partial[publication.id][1].parsed_ids:
                workflows.add(workflow)
                if not can_start:
                    park(workflow, publication)
                elif not crawler_probe:
                    first_requests.add(workflow)
                queue_step(workflow, task)
                return

            if waits_for_crawler:
                waiting_for_crawler.append(publication)
            elif waits_for_arxiv:
                waiting_arxiv[task.key].append(publication)
            else:
                waiting_for_network.setdefault(task.host, deque()).append(publication)
            partial.pop(publication.id, None)
            workflow.close()

        def finish_task(workflow: _PdfWorkflow, task: _PdfTask, *,
                        data: _PdfResponse = None, error: Exception | None = None) -> None:
            if isinstance(error, _PdfCacheWriteError):
                self.cache_failures.add(task.publication.id)
            if isinstance(task, _PdfRequest) and task.crawler_probe:
                self.crawler_available = error is None
                if error is not None:
                    logger.warning("code_links: PDF-Crawler-Service unavailable: %s", redact_text(error))
                ready_crawler.extend(crawler_waiters)
                crawler_waiters.clear()
                ready_publications.extend(waiting_for_crawler)
                waiting_for_crawler.clear()
            else:
                advance(task.publication, workflow, data=data, error=error)

        def handle_attempt(workflow: _PdfWorkflow, task: _PdfTask, result: Callable[[], _PdfResponse]) -> None:
            first_request = workflow in first_requests
            first_requests.discard(workflow)
            try:
                data = result()
            except RequestDeferred as retry:
                if retry.host is not None:
                    host_ready_at[retry.host] = max(retry.ready_at, host_ready_at.get(retry.host, 0))
                    if (first_request and isinstance(task, _PdfRequest) and task.state.deadline is None
                            and task.state.attempt == 0 and task.state.prepared is None
                            and not partial[task.publication.id][1].parsed_ids):
                        # The shared limiter can reject the first request before it opens a connection.
                        waiting_for_network.setdefault(retry.host, deque()).append(task.publication)
                        release(task.publication, workflow)
                        workflow.close()
                        return
                park(workflow, task.publication)
                if workflow not in parked:
                    workflow_hosts[workflow] = task.host
                heappush(deferred, (retry.ready_at, next(sequence), workflow, task))
            except Exception as error:
                finish_task(workflow, task, error=error)
            else:
                finish_task(workflow, task, data=data)

        def receive_result(future: Future[_PdfResponse]) -> _PdfResponse:
            # Keep completed writes available to the cancellation handler until their result is received.
            error = None
            data = None
            try:
                data = future.result()
            except Exception as failure:
                error = failure
            _, _, host = pending.pop(future)
            reserved[host] -= 1
            if error is not None:
                raise error
            return data

        def ready_host(queues: Collection[str], now: float) -> str | None:
            return next((host for host in queues if can_admit_host(host, now)), None)

        def can_resume_arxiv(workflow: _PdfWorkflow, miss: _ArxivCacheMiss, waited: bool, now: float) -> bool:
            return workflow not in parked or (has_workflow_space() and (
                waited or (len(pending) < workers and can_admit_host(miss.host, now))
            ))

        def can_check_publication() -> bool:
            now = monotonic()
            space = has_workflow_space()
            if (publications or ready_publications) and (space or not checkpoint_failed):
                return True
            if any(can_resume_arxiv(wf, miss, waited, now) for wf, miss, waited in ready_arxiv):
                return True
            if any(wf not in parked or space for _, wf in ready_crawler):
                return True
            return space and len(pending) < workers and ready_host(
                waiting_for_network.keys() | ready_network.keys(), now,
            ) is not None

        def take_publication(now: float, *, admit_network: bool) -> Publication | None:
            if ready_publications:
                return ready_publications.popleft()
            queues = publications
            host = None
            if admit_network and len(pending) < workers:
                host = ready_host(waiting_for_network, now)
                if host is not None:
                    queues = waiting_for_network
                else:
                    host = ready_host(publications, now)
            if host is None:
                if not publications:
                    return None
                host = next(iter(publications))
            group = queues.pop(host)
            publication = group.popleft()
            if group:
                queues[host] = group
            return publication

        def dispatch_ready(now: float) -> bool:
            submitted = False
            hosts = dict.fromkeys((*remaining, *ready_network))
            # Start cache writes first and keep redirect deadlines ordered for each host.
            for host in sorted(hosts, key=bool):
                queues = [queue for queue in (remaining, ready_network) if host in queue]
                for queue in sorted(queues, key=lambda queue: queue[host][0][:2]):
                    deadline, _, workflow, task = queue[host][0]
                    expired = deadline <= now
                    if not expired and (len(pending) >= workers or not host_can_start(host, now)):
                        continue
                    if (workflow in parked and not expired
                            and (not has_workflow_space() or not can_admit_host(host, now))):
                        continue
                    heappop(queue[host])
                    if not queue[host]:
                        del queue[host]
                    restore(workflow)
                    if isinstance(task, _PdfRequest):
                        workflow_hosts[workflow] = host
                    if expired:
                        # The HTTP client applies its retry policy without opening a socket.
                        handle_attempt(workflow, task, lambda task=task: self._perform_pdf_io(task))
                    else:
                        pending[pool.submit(self._perform_pdf_io, task)] = (workflow, task, host)
                        reserved[host] += 1
                    submitted = True
                    break
            return submitted

        def fill_window() -> None:
            checked = 0
            while heartbeat():
                for _ in range(len(ready_crawler)):
                    publication, workflow = ready_crawler.popleft()
                    if workflow in parked and not has_workflow_space():
                        ready_crawler.append((publication, workflow))
                    else:
                        restore(workflow)
                        advance(publication, workflow)
                for _ in range(len(ready_arxiv)):
                    workflow, miss, waited = ready_arxiv.popleft()
                    key = miss.key
                    if key in active_arxiv:
                        park(workflow, miss.publication)
                        arxiv_waiters[key].append((workflow, miss))
                    elif not can_resume_arxiv(workflow, miss, waited, monotonic()):
                        ready_arxiv.append((workflow, miss, waited))
                    else:
                        recheck_cache = waited or workflow in parked
                        restore(workflow)
                        active_arxiv.add(key)
                        advance(miss.publication, workflow,
                                data=_ArxivLease(recheck_cache, lambda key=key: release_arxiv(key)))
                now = monotonic()
                while deferred and deferred[0][0] <= now:
                    _, _, workflow, task = heappop(deferred)
                    enqueue(workflow, task)
                submitted = dispatch_ready(now)
                if completed:
                    return
                if submitted:
                    continue
                admit_network = has_workflow_space()
                if checked == workers or (checkpoint_failed and not admit_network):
                    return
                publication = take_publication(now, admit_network=admit_network)
                if publication is None:
                    return
                checked += 1
                probe_cache(publication, admit_network=admit_network)

        try:
            if not candidates:
                return
            with self.progress_bar(total=len(candidates)) as bar:
                try:
                    while (pending or remaining or deferred or completed or publications or waiting_for_network
                           or ready_publications or ready_arxiv or ready_crawler or ready_network) and heartbeat():
                        fill_window()
                        while completed and stopped is None:
                            persist(*completed[0])
                            completed.popleft()
                            done_count += 1
                            bar.update()
                            fill_window()
                        if stopped is not None:
                            break
                        starting_work = can_check_publication()
                        if not pending:
                            if not starting_work:
                                now = monotonic()
                                waiting_hosts = remaining.keys() | waiting_for_network.keys() | ready_network.keys()
                                waiting_hosts.update(miss.host for _, miss, _ in ready_arxiv)
                                wakeups = [host_ready_at[host] for host in waiting_hosts
                                           if host_ready_at.get(host, 0) > now]
                                wakeups.extend(queue[0][0] for queue in ready_network.values() if queue[0][0] > now)
                                if deferred:
                                    wakeups.append(deferred[0][0])
                                if wakeups:
                                    sleep(min(PDF_POLL_SECONDS, max(0., min(wakeups) - now)))
                            continue
                        ready, _ = wait(pending, timeout=0 if starting_work else PDF_POLL_SECONDS,
                                        return_when=FIRST_COMPLETED)
                        for future in ready:
                            workflow, task, _host = pending[future]
                            handle_attempt(workflow, task, lambda future=future: receive_result(future))
                    heartbeat()
                except KeyboardInterrupt as error:
                    stopped = error
                if stopped is not None:
                    self.http.cancel()
                    for future, (workflow, task, _host) in pending.items():
                        if isinstance(task, _PdfSave):
                            # The workflow already parsed these bytes. Finish its cache write before saving evidence.
                            try:
                                future.result()
                            except Exception:
                                continue
                            advance(task.publication, workflow)
                        else:
                            future.cancel()
                    while queued := remaining.pop("", None):
                        for _, _, workflow, task in sorted(queued):
                            if not isinstance(task, _PdfSave):
                                continue
                            try:
                                self._perform_pdf_io(task)
                            except Exception:
                                continue
                            advance(task.publication, workflow)
                    while completed:
                        persist(*completed.popleft())
                    parked_ids = {publication.id for publication, _, _ in parked.values()}
                    for publication, result in partial.values():
                        if result.parsed_ids and publication.id not in parked_ids:
                            persist(publication, result)
                    for publication, result, path in parked.values():
                        if path is not None:
                            result.restore(path)
                            persist(publication, result)
                            result.clear_payload()
                    raise stopped
        finally:
            with checkpoint_resources:
                self.http.cancel()
                for future in pending:
                    future.cancel()
                pool.shutdown(wait=True, cancel_futures=True)
                for workflow in workflows:
                    workflow.close()

    def _missing_pdf_ids(self, previous: RepoLink | None, parsed_ids: Collection[str],
                         superseded_ids: Collection[str] = ()) -> set[str]:
        if previous is None:
            return set()
        missing = {
            occ.pdf_id for link in previous.links for occ in link.occurrences
            if occ.pdf_id and occ.pdf_id not in parsed_ids and occ.pdf_id not in superseded_ids
        }
        if missing and parsed_ids:
            parsed_files = {self.pdf_store.cache_identity(key) for key in parsed_ids}
            missing = {key for key in missing if self.pdf_store.cache_identity(key) not in parsed_files}
        return missing

    @staticmethod
    def _retired_pdf_ids(pub: Publication, current_ids: set[str], missing: set[str]) -> set[str]:
        """Find removed source records among the publication's historical identifiers."""
        if not missing:
            return set()
        supplemental = {source.state.request_key or source.url for source in pub.arxiv_sources}
        retained = current_ids | supplemental
        legacy = {*pub.merged_ids, *(version.openalex_id for version in pub.versions), *supplemental}
        retired = set()
        for identifier in pub.identifiers:
            if identifier.normalized_key in retained:
                continue
            if identifier.scheme == "openalex":
                if identifier.value in legacy:
                    continue
                retired.add(identifier.value)
            retired.add(identifier.normalized_key)
        return (missing & retired) - retained

    def _check_inputs(self, before: Publication, current: Publication | None) -> None:
        fields = ("title", "type", "abstract", "doi", "pdf_urls", "source_records",
                  "source_keys", "merged_ids", "versions", "schema_version", "arxiv_sources")
        if (current is None or any(getattr(current, field) != getattr(before, field) for field in fields)
                or current.processing.get(self.name) != before.processing.get(self.name)):
            raise _PdfInputsChanged

    def _save_result(self, pub: Publication, fetched: _PdfResult) -> RepoLink:
        archived = _archived_repository_url(pub)
        pages, occurrences = fetched.primary_content()
        evidence = {}
        if fetched.run_main:
            evidence = _collect_occurrences(_normalize_ligatures(pub.abstract or ""), occurrences)
            if archived and (pub.arxiv_sources or archived not in evidence):
                evidence = {
                    archived: [LinkOccurrence(source="deposit_title"), *evidence.pop(archived, [])],
                    **evidence,
                }
        for url, occurrences in fetched.supplemental_evidence.items():
            evidence.setdefault(url, []).extend(occurrences)

        checkpoint = pub
        discovery_pub = pub.model_copy(update={"full_text": None, "full_text_ref": None}) if fetched.superseded_ids else pub
        discovery_pending = (self.for_preprint_discovery and wants_arxiv_copy(discovery_pub)
                             and not any(page.strip() for page in pages))
        replace = self.force and fetched.main_finalized and not pub.arxiv_sources
        superseded_arxiv = self._superseded_arxiv_ids(pub, fetched)

        def update_links(row: RepoLink) -> None:
            nonlocal checkpoint
            previous = [link.model_copy(update={"occurrences": list(link.occurrences)}) for link in row.links]
            fresh = evidence
            if replace and fetched.error:
                fresh = _preserve_pdf_occurrences(
                    {url: list(occurrences) for url, occurrences in evidence.items()},
                    row, self._missing_pdf_ids(row, fetched.parsed_ids, fetched.superseded_ids),
                    keep_unattributed=not fetched.reviewed_revocations,
                )
            fresh = _merge_url_spellings(fresh)
            if replace:
                # A preprint may add evidence later in this run. Keep the
                # existing verdict when the first pass found identical evidence.
                unchanged = {
                    normalize_repo_url(url): {occ.model_dump_json() for occ in occurrences}
                    for url, occurrences in fresh.items()
                } if discovery_pending else {}
                row.links = [
                    link for link in row.links
                    if _is_manual_link(link)
                    or unchanged.get(normalize_repo_url(link.url)) == {occ.model_dump_json() for occ in link.occurrences}
                ]
                reopen = True
            else:
                reopen = _remove_stale_evidence(
                    row, fresh,
                    self._reread_pdf_ids(row, fetched.parsed_ids) | fetched.superseded_ids | superseded_arxiv,
                    reconcile_abstract=fetched.run_main, archived=archived,
                    drop_unattributed_pdf=bool(fetched.reviewed_revocations),
                )
            reopen |= _merge_additional_evidence(row, fresh, archived if fetched.run_main else None)
            row.restore_repository_state(previous)
            if fetched.run_main:
                inputs = self.reviewed_inputs[pub.id]
                row.revoked_pdf_ids = sorted(
                    (set(row.revoked_pdf_ids) | fetched.reviewed_revocations | inputs.historical_approvals)
                    - inputs.approved.keys() - fetched.parsed_ids
                )

            def begin(current: Publication) -> None:
                self._check_inputs(checkpoint, current)
                state = current.processing.get(self.name)
                if fetched.run_main and state is not None and not self._can_retry(state):
                    current.processing[self.name] = ProcessingState(attempts=state.attempts)
                for item in current.arxiv_sources:
                    if (fetched.missing_evidence or item.url in fetched.arxiv_states) and not self._can_retry(item.state):
                        item.state = ProcessingState(attempts=item.state.attempts, request_key=item.state.request_key)
                if (
                    reopen
                    or (fetched.missing_evidence and "link_relevance" in current.processing)
                    or (fetched.reviewed_revocations and (current.has_code or current.code_url))
                ):
                    current.invalidate_link_relevance()

            # Make the publication retryable before replacing evidence. A
            # conditional retry can repeat the same invalidation.
            checkpoint = self.prepared.modify_model("publications", pub.id, Publication, begin, in_group=True)

        def confirm(row: RepoLink) -> bool:
            def finish(current: Publication) -> None:
                self._check_inputs(checkpoint, current)
                if fetched.reviewed_revocations:
                    current.has_code = False
                    current.code_url = None
                if fetched.superseded_ids or (
                    superseded_arxiv and fetched.run_main and fetched.main_finalized and not pages and not fetched.error
                ):
                    current.full_text = None
                    current.full_text_ref = None
                if fetched.main_finalized or not current.has_full_text:
                    self._update_full_text(current, pages, fetched.error, fetched.supplemental_text)
                if fetched.run_main and fetched.main_finalized:
                    current.processing[self.name] = self._extraction_state(
                        current.processing.get(self.name), len(row.links), fetched.error,
                        request_key=self.reviewed_inputs[pub.id].request_key,
                    )
                for item in current.arxiv_sources:
                    if item.url in fetched.arxiv_states:
                        item.state = fetched.arxiv_states[item.url]

            try:
                self.prepared.modify_model("publications", pub.id, Publication, finish, in_group=True)
            except (_PdfInputsChanged, PreparedRowMissing):
                return False
            return True

        return self.prepared.modify_model(
            "repo_links", pub.id, RepoLink, update_links,
            create=RepoLink(publication_id=pub.id) if fetched.run_main else None, confirm=confirm,
        )

    @staticmethod
    def _superseded_arxiv_ids(pub: Publication, fetched: _PdfResult) -> set[str]:
        """Retire an older cache ID when the same supplemental source was read elsewhere."""
        if not fetched.arxiv_states:
            return set()
        primary = _primary_pdf_record(pub)
        retained = {*_pdf_record_ids(pub, primary.key if primary else pub.id), pub.id, *fetched.parsed_ids}
        replaced = set()
        for source in pub.arxiv_sources:
            before = source.state.request_key or source.url
            state = fetched.arxiv_states.get(source.url, source.state)
            after = state.request_key or source.url
            if before != after:
                replaced.add(before)
            retained.add(after)
        return replaced - retained

    @staticmethod
    def _can_retry(state: ProcessingState) -> bool:
        return state.status in {ProcessingStatus.NOT_STARTED, ProcessingStatus.FAILED}

    def _reread_pdf_ids(self, previous: RepoLink | None, parsed_ids: set[str]) -> set[str]:
        if not previous or not parsed_ids:
            return parsed_ids
        old_ids = {occ.pdf_id for link in previous.links for occ in link.occurrences if occ.pdf_id}
        return parsed_ids | ((old_ids - parsed_ids) - self._missing_pdf_ids(previous, parsed_ids))

    def _update_full_text(
        self,
        pub: Publication,
        primary_pages: list[str],
        primary_error: str | None,
        supplemental_pages: Iterable[list[str]],
    ) -> None:
        """Update full text from a clean primary read, or fill an empty gap from preprints."""
        primary_text = "\n\n".join(primary_pages)
        if primary_text.strip() and (not primary_error or not pub.has_full_text):
            PublicationTextStore(self.prepared.db).save(pub, primary_text)
            return
        if not pub.has_full_text:
            for pages in supplemental_pages:
                if (text := "\n\n".join(pages)).strip():
                    PublicationTextStore(self.prepared.db).save(pub, text)
                    break

    @staticmethod
    def _extraction_state(previous: ProcessingState | None, count: int, error: str | None, *,
                          request_key: str | None = None) -> ProcessingState:
        """Record an extraction attempt without coupling independent sources."""
        return ProcessingState(
            status=ProcessingStatus.FAILED if error else (
                ProcessingStatus.COMPLETED if count else ProcessingStatus.COMPLETED_EMPTY
            ),
            request_key=request_key or (previous.request_key if previous else None),
            attempts=(previous.attempts if previous else 0) + 1,
            finished_at=datetime.now(UTC),
            result_count=count,
            error=error,
        )

    def _arxiv_pdf_pages(
        self, pub: Publication, url: str,
    ) -> Generator[_PdfStep, _PdfResume, ArxivPdfPages]:
        """Use a verified preprint cache or keep the targeted PDF under its own identity."""
        identity = arxiv_pdf_identity(url, pdf_only=True)
        if identity is None:
            return [], [], None, "Invalid arXiv PDF source"
        base, revision = identity
        matches = [preprint for preprint in self.preprints.get(base, [])
                   if preprint.publication_id != pub.id and (not revision or preprint.revision == revision)]
        if len({match.publication_id for match in matches}) != 1:
            matches = []
        compatible = [match for match in matches if match.cache_compatible]

        def find_cached_preprint() -> tuple[list[str], PdfEvidence, str] | None:
            for candidate in compatible:
                candidate_url = url + candidate.revision if not revision and candidate.revision else url
                if cached := self._verified_arxiv_cache(candidate.cache_key, candidate.inputs_key, candidate_url):
                    return *cached, candidate.cache_key
            return None

        if cached := find_cached_preprint():
            pages, evidence, pdf_id = cached
            _tag_pdf_occurrences(evidence, pdf_id)
            return pages, evidence, pdf_id, None
        target = compatible[0] if len(compatible) == 1 and not self.pdf_store.exists(compatible[0].cache_key) else None
        download_url = url + target.revision if target and not revision else url
        try:
            return (yield from self._read_or_download_arxiv(pub, download_url, target, find_cached_preprint))
        except (CancelledError, _PdfCacheWriteError):
            raise
        except Exception as exc:
            return [], [], None, redact_text(exc) or type(exc).__name__

    def _verified_arxiv_cache(self, key: str, inputs_key: str, url: str) -> tuple[list[str], PdfEvidence] | None:
        try:
            data, source = self.pdf_store.read_with_source(key, inputs_key=inputs_key)
            if _compatible_arxiv_pdf(url, source):
                return _extract_pdf(data)
        except FileNotFoundError:
            return None
        except Exception as exc:
            logger.debug("code_links: could not parse arXiv cache %s: %s", key, redact_text(exc))
        return None

    def _arxiv_source_pages(self, url: str) -> tuple[list[str], PdfEvidence] | None:
        try:
            return _extract_pdf(self.pdf_store.read_source(url))
        except (OSError, RuntimeError, ValueError):
            return None

    def _read_or_download_arxiv(
        self, pub: Publication, url: str, target: ArxivPreprint | None,
        find_cached_preprint: Callable[[], tuple[list[str], PdfEvidence, str] | None],
    ) -> Generator[_PdfStep, _PdfResume, ArxivPdfPages]:
        """Parse cached source bytes or validate the final URL before caching a download."""
        pdf_id = url
        if cached := self._arxiv_source_pages(url):
            pages, evidence = cached
        else:
            pages, evidence, pdf_id = yield from self._download_arxiv(
                pub, url, {}, cache_key=target.cache_key if target else url,
                inputs_key=target.inputs_key if target else None,
                target_publication_id=target.publication_id if target else None,
                find_cached_preprint=find_cached_preprint,
            )
        _tag_pdf_occurrences(evidence, pdf_id)
        return pages, evidence, pdf_id, None

    def _download_arxiv(
        self, pub: Publication, url: str, options: dict[str, int], *, cache_key: str,
        inputs_key: str | None, target_publication_id: str | None = None,
        find_cached_preprint: Callable[[], tuple[list[str], PdfEvidence, str] | None] | None = None,
    ) -> Generator[_PdfStep, _PdfResume, tuple[list[str], PdfEvidence, str]]:
        lease = cast(_ArxivLease, (yield _ArxivCacheMiss(pub, url)))
        try:
            if lease.waited:
                if find_cached_preprint is not None:
                    if preprint := find_cached_preprint():
                        return preprint
                    if source := self._arxiv_source_pages(url):
                        return *source, url
                elif inputs_key is not None:
                    if cached := self._verified_arxiv_cache(cache_key, inputs_key, url):
                        return *cached, cache_key
            data, provenance = yield from self._request_arxiv_pdf(pub, url, options)
            pages, evidence = _extract_pdf(data)
            if target_publication_id is not None and self.pdf_store.exists(cache_key):
                yield _PdfSave(pub, url, data)
                return pages, evidence, url
            yield _PdfSave(pub, cache_key, data, source_url=provenance, inputs_key=inputs_key,
                           target_publication_id=target_publication_id)
            return pages, evidence, cache_key
        finally:
            lease.release()

    def _pdf_workflow(
        self, pub: Publication, previous: RepoLink | None, partial: dict[str, tuple[Publication, _PdfResult]],
    ) -> _PdfWorkflow:
        inputs = self.reviewed_inputs[pub.id]
        state = pub.processing.get(self.name)
        run_main = previous is None or self.needs_attempt(state) or inputs.reviews_changed(state, previous)
        result = _PdfResult(run_main=run_main, missing_evidence=previous is None)
        partial[pub.id] = pub, result
        if run_main:
            previous_ids = set((state.request_key or "").split(",")) if state else set()
            if previous:
                previous_ids.update(o.pdf_id for link in previous.links for o in link.occurrences if o.pdf_id)
            result.reviewed_revocations = inputs.legacy | {
                key for key in previous_ids if key.startswith("approved-") and key not in inputs.approved
            }
            result.superseded_ids.update(result.reviewed_revocations)
            yield from self._primary_pdf_workflow(pub, previous, result)
            if not result.cache_write_failed and inputs.approved:
                yield from self._approved_workflow(pub, inputs, result)
                self._update_primary_error(pub, previous, result)
        if not pub.arxiv_sources or result.cache_write_failed:
            result.main_finalized = True
            return result

        has_primary = result.has_primary
        result.main_finalized = not run_main or has_primary
        refresh_arxiv_text = run_main and not has_primary and bool(result.superseded_ids)
        for source in pub.arxiv_sources:
            missing_links = result.missing_evidence and source.state.status == ProcessingStatus.COMPLETED
            missing_text = result.missing_evidence and not has_primary and not pub.has_full_text
            reread = missing_links or ((refresh_arxiv_text or missing_text) and source.state.status in {
                ProcessingStatus.COMPLETED, ProcessingStatus.COMPLETED_EMPTY,
            })
            if not reread and not self.needs_attempt(source.state):
                continue
            try:
                pages, page_evidence, pdf_id, error = yield from self._arxiv_pdf_pages(pub, source.url)
            except _PdfCacheWriteError as exc:
                cache_error = str(exc)
                result.arxiv_states[source.url] = self._extraction_state(source.state, 0, cache_error)
                if run_main and not has_primary:
                    result.error = "; ".join(filter(None, (result.error, cache_error)))
                result.main_finalized = True
                return result
            evidence = _collect_occurrences("", page_evidence)
            result.arxiv_states[source.url] = self._extraction_state(
                source.state, len(evidence), error, request_key=pdf_id,
            )
            if pdf_id is not None:
                result.parsed_ids.add(pdf_id)
                result.supplemental_text.append(pages)
                for url in evidence:
                    result.supplemental_evidence.setdefault(url, []).extend(evidence[url])
            del pages, page_evidence, evidence

        if run_main:
            statuses = {result.arxiv_states.get(source.url, source.state).status for source in pub.arxiv_sources}
            has_text = any("\n\n".join(pages).strip() for pages in result.supplemental_text)
            has_text |= not refresh_arxiv_text and pub.has_full_text
            arxiv_readable = ProcessingStatus.COMPLETED in statuses or (
                ProcessingStatus.COMPLETED_EMPTY in statuses and has_text
            )
            yield from self._try_arxiv_crawler_fallback(pub, previous, result, arxiv_readable=arxiv_readable)
        result.main_finalized = True
        return result

    def _try_arxiv_crawler_fallback(
        self, pub: Publication, previous: RepoLink | None, result: _PdfResult, *, arxiv_readable: bool,
    ) -> Generator[_PdfStep, _PdfResume, None]:
        missing = self._update_primary_error(pub, previous, result, arxiv_readable=arxiv_readable)
        targets = [record for record in pub.source_records if record.doi]
        for record in targets or [None]:
            key = record.key if record else pub.id
            required = key in result.primary_errors or result.missing_evidence_for(key, missing)
            if result.primary.get(key) is not None or (not required and (result.has_primary or arxiv_readable)):
                continue
            doi = record.doi if record else pub.doi
            sources = yield from self._crawler_sources(pub, doi)
            try:
                pages, occurrences, error = yield from self._download_primary_pdf(pub, record, sources)
            except _PdfCacheWriteError as exc:
                result.primary_errors[key] = str(exc)
                self._update_primary_error(pub, previous, result, arxiv_readable=arxiv_readable)
                return
            if pages:
                result.add_primary(key, pages, occurrences)
            elif error and required:
                result.primary_errors[key] = "; ".join(filter(None, (result.primary_errors.get(key), error)))
            elif error:
                result.download_errors.append(error)
            del pages, occurrences
            missing = self._update_primary_error(pub, previous, result, arxiv_readable=arxiv_readable)

    def _update_primary_error(
        self, pub: Publication, previous: RepoLink | None, result: _PdfResult, *, arxiv_readable: bool = False,
    ) -> set[str]:
        missing = self._missing_pdf_ids(previous, result.parsed_ids, result.superseded_ids)
        if pub.arxiv_sources:
            missing.intersection_update(result.primary.keys() | set(result.legacy_primary_aliases.values()))
        messages = list(result.primary_errors.values())
        if missing:
            messages.append(f"PDF evidence unavailable: {', '.join(sorted(missing))}")
        if not (result.has_primary or arxiv_readable):
            messages.extend(result.download_errors)
        result.error = "; ".join(messages) or None
        return missing

    def _approved_workflow(
        self, pub: Publication, inputs: _PublicationPdfs, result: _PdfResult,
    ) -> Generator[_PdfStep, _PdfResume, None]:
        native = {self.pdf_store.source_digest(key) for key in result.parsed_ids}
        for pdf_id, url in inputs.approved.items():
            if pdf_id.removeprefix("approved-") in native:
                result.parsed_ids.add(pdf_id)
                continue
            try:
                if self.pdf_store.exists(pdf_id):
                    try:
                        result.add_primary(pdf_id, *_extract_pdf(self.pdf_store.read(pdf_id)))
                        continue
                    except (ValueError, RuntimeError, OSError):
                        logger.warning("Replacing unreadable approved PDF %s", pdf_id)
                data = cast(bytes, (yield _PdfRequest(pub, url, {}, reviewed=True)))
                pages, occurrences = _extract_pdf(data)
                yield _PdfSave(pub, pdf_id, data, source_url=url, inputs_key=pdf_inputs_key([url], None))
                result.add_primary(pdf_id, pages, occurrences)
            except (CancelledError, _PdfInputsChanged):
                raise
            except Exception as exc:
                result.primary_errors[pdf_id] = f"{pdf_id}: {redact_text(exc)}"

    def _primary_pdf_workflow(
        self, pub: Publication, previous: RepoLink | None, result: _PdfResult,
    ) -> Generator[_PdfStep, _PdfResume, None]:
        """Collect source-record and cached-version evidence across queued I/O."""
        primary = _primary_pdf_record(pub)
        primary_id = primary.key if primary else pub.id
        version_ids = _pdf_record_ids(pub, primary_id)
        if previous is not None:
            supplemental = {source.url for source in pub.arxiv_sources}
            for link in previous.links:
                for occurrence in link.occurrences:
                    pdf_id = occurrence.pdf_id
                    if (
                        pdf_id
                        and pdf_id.startswith(("http://", "https://"))
                        and pdf_id not in supplemental
                        and self.pdf_store.exists(pdf_id)
                    ):
                        version_ids.setdefault(pdf_id, None)
        inputs = publication_pdf_inputs(pub, primary_only=True)
        legacy_changed = legacy_pdf_source_check(self.prepared.db, pub.id, inputs)
        if pub.arxiv_sources:
            inputs[pub.id] = self.pdf_store.compatible_inputs_key(
                pub.id, inputs[pub.id], pdf_inputs_key(pub.pdf_urls, pub.doi),
            )

        result.primary.update(version_ids)
        seen_files = set()
        stale = set()
        superseded = result.superseded_ids
        errors = result.primary_errors
        for key in version_ids:
            if key in self.reviewed_inputs[pub.id].legacy:
                continue
            identity = self.pdf_store.cache_identity(key)
            if identity in seen_files:
                continue
            try:
                data = self.pdf_store.read(key, inputs_key=inputs.get(key), legacy_changed=legacy_changed)
                seen_files.add(identity)
                try:
                    result.add_primary(key, *_extract_pdf(data))
                finally:
                    del data
            except FileNotFoundError:
                continue
            except PdfSourcesChanged:
                superseded.add(key)
                stale.add(key)
            except PdfCacheMismatch:
                stale.add(key)
            except CancelledError:
                raise
            except Exception as exc:
                errors[key] = f"{key}: {redact_text(exc)}"

        missing = self._missing_pdf_ids(previous, result.parsed_ids)
        superseded.update(self._retired_pdf_ids(pub, inputs.keys() | version_ids.keys(), missing))
        # A previous occurrence may use a legacy key even after migration left two files.
        superseded.update(key for key in missing - version_ids.keys()
                          if key in inputs and self.pdf_store.sources_changed(
                              key, inputs[key], legacy_changed=legacy_changed,
                          ))
        missing.difference_update(superseded)
        records = [record for record in pub.source_records if record.pdf_urls or record.doi]
        # A current source record can recover its missing legacy file. Keep
        # evidence from a separate legacy file while that file still exists.
        for record in records:
            legacy_id = record.source_id
            if record.source != "openalex" or legacy_id not in missing:
                continue
            if (not self.pdf_store.exists(legacy_id)
                    or self.pdf_store.cache_identity(record.key) == self.pdf_store.cache_identity(legacy_id)):
                result.legacy_primary_aliases[record.key] = legacy_id
                if record.key in result.parsed_ids:
                    result.clear_primary_error(record.key)
        for record in records or [None]:
            key = record.key if record else pub.id
            required = key in errors or result.missing_evidence_for(key, missing)
            if key in result.parsed_ids or (result.has_primary and not required and key not in stale):
                continue
            try:
                pages, occurrences, error = yield from self._download_record(pub, record)
            except _PdfCacheWriteError as exc:
                errors[key] = str(exc)
                result.cache_write_failed = True
                break
            if pages:
                result.add_primary(key, pages, occurrences)
                if key != primary_id and not result.missing_evidence_for(primary_id, missing):
                    errors.pop(primary_id, None)
            elif error:
                if required or key in stale:
                    errors[key] = "; ".join(filter(None, (errors.get(key), error)))
                else:
                    result.download_errors.append(error)
            del pages, occurrences

        self._update_primary_error(pub, previous, result)

    def _download_record(
        self, pub: Publication, record: PublicationSourceRecord | None,
    ) -> Generator[_PdfStep, _PdfResume, PdfPages]:
        """Try direct sources and, for publications without supplemental sources, the crawler."""
        urls = record.pdf_urls if record else pub.pdf_urls
        doi = record.doi if record else pub.doi
        supplemental = {source.url for source in pub.arxiv_sources}
        identities = {arxiv_pdf_identity(url) for url in supplemental} - {None}
        sources = [
            (url, {}) for url in dict.fromkeys(urls)
            if url not in supplemental and (not identities or arxiv_pdf_identity(url) not in identities)
        ]
        if not urls and (identity := arxiv_doi_identity(doi or "")):
            native_url = f"https://arxiv.org/pdf/{''.join(identity)}"
            if native_url not in supplemental:
                sources.append((native_url, {}))
        pages, evidence, direct_error = yield from self._download_primary_pdf(pub, record, sources)
        if pages or supplemental:
            return pages, evidence, direct_error
        fallback = yield from self._crawler_sources(pub, doi)
        pages, evidence, error = yield from self._download_primary_pdf(pub, record, fallback)
        if pages:
            return pages, evidence, None
        return [], [], "; ".join(filter(None, (direct_error, error))) or None

    def _crawler_sources(
        self, pub: Publication, doi: str | None,
    ) -> Generator[_PdfTask, _PdfResume, list[tuple[str, dict[str, int]]]]:
        if not doi or not self.config.pdf_crawler_url:
            return []
        if self.crawler_available is None:
            yield _PdfRequest(pub, f"{self.config.pdf_crawler_url}/health", {"retries": 0}, crawler_probe=True)
        if not self.crawler_available:
            return []
        return [(
            f"{self.config.pdf_crawler_url}/download?" + urlencode({"url": doi}),
            {"timeout": CRAWLER_DOWNLOAD_TIMEOUT, "retries": 0, "deadline": CRAWLER_DOWNLOAD_TIMEOUT},
        )]

    def _download_primary_pdf(
        self, pub: Publication, record: PublicationSourceRecord | None,
        sources: Iterable[tuple[str, dict[str, int]]],
    ) -> Generator[_PdfStep, _PdfResume, PdfPages]:
        key = record.key if record else pub.id
        inputs_key = (pdf_inputs_key(record.pdf_urls, record.doi) if record
                      else publication_pdf_inputs(pub, primary_only=True)[key])
        errors = []
        for source_url, options in sources:
            attempt = (pub.id, key, source_url)
            if error := self.previous_download_errors.get(attempt):
                errors.append(error)
                continue
            data = None
            try:
                if identity := arxiv_pdf_identity(source_url):
                    url = f"https://arxiv.org/pdf/{''.join(identity)}"
                    pages, occurrences, _ = yield from self._download_arxiv(
                        pub, url, options, cache_key=key, inputs_key=inputs_key,
                    )
                    return pages, occurrences, None
                data = cast(bytes, (yield _PdfRequest(pub, source_url, options)))
                pages, occurrences = _extract_pdf(data)
            except (CancelledError, _PdfCacheWriteError, _PdfInputsChanged):
                raise
            except Exception as exc:
                error = redact_text(exc) or type(exc).__name__
                if self.for_preprint_discovery:
                    self.download_errors[attempt] = error
                errors.append(error)
                continue
            provenance = source_url if source_url in (record or pub).pdf_urls else None
            yield _PdfSave(pub, key, data, source_url=provenance, inputs_key=inputs_key)
            return pages, occurrences, None
        return [], [], "; ".join(errors) or None

    def _request_arxiv_pdf(
        self, pub: Publication, url: str, options: dict[str, int],
    ) -> Generator[_PdfTask, _PdfResume, tuple[bytes, str | None]]:
        data, actual_url = cast(tuple[bytes, str], (yield _PdfRequest(pub, url, options)))
        _validate_arxiv_redirect(url, actual_url)
        return data, _canonical_arxiv_pdf(actual_url)
