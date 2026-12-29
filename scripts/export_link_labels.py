"""Export code links (or whole papers) to CSV for manual annotation.

The only harness in this repository that measures how well link extraction
works. Two modes, because precision and recall need different inputs:

  links  (default)  One row per extracted link, with two independent label
                    columns because the pipeline makes two independent
                    decisions: `url_ok` scores the extractor (PRECISION), and
                    `authors_own` scores the model, which predicts exactly that
                    one binary. Whether the repository exists at all is already
                    answered by the GitHub lookup and carried in
                    `resolved_on_github`.

  papers            One row per sampled publication. The annotator opens the
                    PDF and lists every repository it actually references,
                    which measures extraction RECALL.

In papers mode the URLs PAUK found are withheld by default, since showing them
turns an independent search into a confirmation task and inflates recall. Pass
--show-extracted only when reviewing the extractor, never when producing ground
truth.

Usage:
    uv run python scripts/export_link_labels.py --group <group> [--mode links]
        [--limit 150] [--seed 42] [--out path.csv]
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import sys
from pathlib import Path

from pauk.models import Publication, RepoLink, Repository
from pauk.models.processing import ProcessingStatus
from pauk.pipeline.stages.code_links import ARCHIVED_DEPOSIT_REASON
from pauk.pipeline.stages.link_relevance import _format_contexts, _model_occurrences
from pauk.settings import settings
from pauk.storage import PdfStore, PreparedStore
from pauk.storage.mongo import get_mongo_client
from pauk.storage.pdf import PdfCacheMismatch, legacy_pdf_source_check, publication_pdf_inputs
from pauk.urls import normalize_repo_url

LINK_COLUMNS = [
    # Annotator fills these three. They are deliberately separate: the pipeline
    # makes three independent decisions about a link, and collapsing them into
    # one label would score the regex, the GitHub lookup and the model with a
    # single prediction.
    "authors_own",  # yes | no | unclear - the ONLY column the model predicts
    "url_ok",  # ok | mangled - scores the extractor, not the model
    "notes",
    "publication_id",
    "title",
    "doi",
    "url",
    # Whether code_links decided this one itself (archived deposit, no LLM call)
    # or the model did. Deterministic rows must be excluded from model metrics.
    "verdict_source",
    "model_verdict",
    "model_confidence",
    "model_reason",
    # Exactly what went into the prompt. Scoring the model against evidence it
    # never saw would be unfair.
    "model_context",
    "model_page",
    # Every stored occurrence, for the human establishing ground truth.
    "full_context",
    "full_page",
    "occurrences",
    # Did the repositories stage resolve this on GitHub? Answers "is this a
    # real repository" deterministically, so no one needs to label it.
    "resolved_on_github",
]

PAPER_COLUMNS = [
    "ground_truth_urls",  # annotator fills: repo URLs found in the PDF, space-separated
    "notes",
    "publication_id",
    "title",
    "doi",
    "pdf_urls",
    "local_pdf",
    "has_abstract",
]

LABEL_GUIDE = """\
# Manual annotation guide

## Mode `links` - one row per extracted link

PAUK makes three independent decisions about a link, so there are two label
columns rather than one combined class. Fill both on every row.

### `authors_own` - yes | no | unclear

The only judgement the model also makes, and the only column it is scored
against.

  yes      The artifact was released by the authors of THIS paper as supporting
           material for it. "our code is available at", "we release", "code:
           github.com/...". The owner or org in the URL often matches an author
           or their affiliation.

  no       A repository the paper only uses or cites - PyTorch, a baseline
           implementation, anything in the reference list.

  unclear  You genuinely cannot tell. Say why in `notes`. These rows are
           EXCLUDED from the metric, not counted as a third class - the model
           has no "unclear" output to compare against.

### `url_ok` - ok | mangled

Scores the extractor, not the model.

  ok       `url` is a well-formed owner/repo reference.

  mangled  PDF text extraction corrupted it and the defenses missed: a repo
           name truncated at a line break with no hyphen (`github.com/org/re`),
           or a footnote digit glued onto the name.

Note what CANNOT appear here, so you do not go looking for it: gist URLs and
hosts like `mygithub.com` are rejected by the pattern outright, and links to an
issue, a blob or a deep path are truncated to `owner/repo` before you see them.
A URL that is well-formed but points at a repository that no longer exists is
also NOT `mangled` - that is what `resolved_on_github` records, decided by the
GitHub API rather than by you.

### While labelling

Ignore `model_verdict`, `model_confidence` and `model_reason`. They are the
prediction being scored, and reading them first will pull your judgement toward
them.

Use `full_context` to decide. `model_context` is the bounded subset sent in
the model prompt, with source labels, so the model's evidence stays auditable
without hiding additional stored occurrences from the annotator.

Rows whose `verdict_source` is `deterministic` were decided by code_links
without any model call (a Zenodo deposit archiving its own repository). Label
them anyway - they still measure the extractor - but they are excluded from the
model's precision.

## Mode `papers` - one row per publication

Open the PDF and list EVERY repository URL the paper references, in the
`ground_truth_urls` column, separated by spaces. Include the paper's own code
and third-party tools alike; note in `notes` which are the authors' own if it
is not obvious. An empty cell means "this paper references no repository" -
leave the row in, do not delete it. That is a real and useful observation.
"""


def _occurrence_pages(occurrences) -> str:
    pages = ["abstract" if occurrence.page_number is None else str(occurrence.page_number)
             for occurrence in occurrences]
    return ", ".join(dict.fromkeys(pages))


def _verdict_source(link) -> str:
    if link.is_relevant is None:
        return "none"
    return "deterministic" if link.llm_reason == ARCHIVED_DEPOSIT_REASON else "model"


def _resolution_index(store: PreparedStore) -> dict[str, str]:
    """Map every URL a repository is known by to whether GitHub resolved it."""
    index: dict[str, str] = {}
    for repo in store.read_models("repositories", Repository):
        state = repo.processing.get("repositories")
        if state is None or state.status == ProcessingStatus.NOT_STARTED:
            resolved = "not_checked"
        elif state.status == ProcessingStatus.FAILED:
            resolved = "failed"
        else:
            resolved = "yes"
        for url in [repo.url, *repo.cited_urls]:
            if url:
                index[normalize_repo_url(url)] = resolved
    return index


def export_links(store: PreparedStore, limit: int | None, seed: int) -> list[dict]:
    publications = {p.id: p for p in store.read_models("publications", Publication)}
    resolution = _resolution_index(store)

    rows: list[dict] = []
    for repo_link in store.read_models("repo_links", RepoLink):
        pub = publications.get(repo_link.publication_id)
        for link in repo_link.links:
            model_context = _format_contexts(link.occurrences)
            model_page = _occurrence_pages(_model_occurrences(link.occurrences))
            full_context = _format_contexts(link.occurrences, limit=None)
            full_page = _occurrence_pages(link.occurrences)
            resolved = {
                "available": "yes",
                "not_found": "no",
                "failed": "failed",
            }.get(link.availability)
            rows.append({
                "authors_own": "",
                "url_ok": "",
                "notes": "",
                "publication_id": repo_link.publication_id,
                "title": (pub.title if pub else "") or "",
                "doi": (pub.doi if pub else "") or "",
                "url": link.url,
                "verdict_source": _verdict_source(link),
                "model_verdict": "" if link.is_relevant is None else str(link.is_relevant),
                "model_confidence": "" if link.llm_confidence is None else link.llm_confidence,
                "model_reason": link.llm_reason or "",
                "model_context": model_context,
                "model_page": model_page,
                "full_context": full_context,
                "full_page": full_page,
                "occurrences": len(link.occurrences),
                "resolved_on_github": resolved or resolution.get(
                    normalize_repo_url(link.url), "not_checked"
                ),
            })

    return _sample(rows, limit, seed)


def export_papers(
    store: PreparedStore, limit: int | None, seed: int, show_extracted: bool
) -> list[dict]:
    extracted: dict[str, list[str]] = {}
    for repo_link in store.read_models("repo_links", RepoLink):
        extracted[repo_link.publication_id] = [link.url for link in repo_link.links]

    pdfs = PdfStore(store.db, settings.pdf_dir)
    rows: list[dict] = []
    pdf_lookups: dict[str, tuple[dict[str, str], dict[str, str]]] = {}
    for pub in store.read_models("publications", Publication):
        # Only papers whose PDF the annotator can actually open - a recall
        # sample over papers with no retrievable full text measures nothing.
        if not (pub.pdf_urls or pub.full_text):
            continue
        inputs = publication_pdf_inputs(pub)
        candidates = {key: inputs[key] for key in (*pub.source_keys, pub.id) if key in inputs}
        primary_inputs = publication_pdf_inputs(pub, primary_only=True) if pub.arxiv_sources else inputs
        pdf_lookups[pub.id] = candidates, primary_inputs
        row = {
            "ground_truth_urls": "",
            "notes": "",
            "publication_id": pub.id,
            "title": pub.title or "",
            "doi": pub.doi or "",
            "pdf_urls": " ".join(pub.pdf_urls),
            "local_pdf": "",
            "has_abstract": "yes" if pub.abstract else "no",
        }
        if show_extracted:
            row["extracted_urls"] = " ".join(extracted.get(pub.id, []))
        rows.append(row)

    sampled = _sample(rows, limit, seed)
    for row in sampled:
        publication_id = row["publication_id"]
        candidates, primary_inputs = pdf_lookups[publication_id]
        legacy_changed = legacy_pdf_source_check(store.db, publication_id, primary_inputs)
        for key, inputs_key in candidates.items():
            try:
                inputs_key = pdfs.compatible_inputs_key(key, primary_inputs[key], inputs_key)
                path = pdfs.verified_cache_path(key, inputs_key=inputs_key, legacy_changed=legacy_changed)
            except (OSError, PdfCacheMismatch):
                continue
            row["local_pdf"] = str(path)
            break
    return sampled


def _row_key(row: dict) -> str:
    """Identity of a row, independent of where Mongo happened to store it."""
    return f"{row.get('publication_id', '')}|{row.get('url', '')}"


def _sample(rows: list[dict], limit: int | None, seed: int) -> list[dict]:
    """Seeded sample so the same --limit/--seed always yields the same sheet.

    Selection is by a hash of the row's own identity, not its position, because
    Mongo returns rows in a shifting order and a positional sample would redraw
    the sheet whenever the group gains a row.
    """
    ordered = sorted(rows, key=_row_key)
    if limit is None or limit >= len(ordered):
        return ordered
    chosen = sorted(ordered, key=lambda row: hashlib.md5(
        f"{seed}:{_row_key(row)}".encode()).hexdigest())[:limit]
    return sorted(chosen, key=_row_key)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--group", required=True, help="pipeline group to export")
    parser.add_argument("--mode", choices=("links", "papers"), default="links")
    parser.add_argument("--limit", type=int, default=None, help="sample size")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument(
        "--show-extracted",
        action="store_true",
        help="papers mode: reveal the URLs PAUK found (biases recall - see module docstring)",
    )
    args = parser.parse_args(argv)

    out = args.out or Path("data/labeling") / f"{args.mode}__{args.group}.csv"
    out.parent.mkdir(parents=True, exist_ok=True)

    mongo = get_mongo_client(settings)
    try:
        store = PreparedStore(mongo[settings.mongo_db], args.group)
        if args.mode == "links":
            rows = export_links(store, args.limit, args.seed)
            columns = LINK_COLUMNS
        else:
            rows = export_papers(store, args.limit, args.seed, args.show_extracted)
            columns = PAPER_COLUMNS + (["extracted_urls"] if args.show_extracted else [])
    finally:
        mongo.close()

    if not rows:
        print(f"nothing to export for group {args.group!r} in mode {args.mode}", file=sys.stderr)
        return 1

    with out.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)

    guide = out.parent / "ANNOTATION_GUIDE.md"
    guide.write_text(LABEL_GUIDE, encoding="utf-8")

    print(f"wrote {len(rows)} rows to {out}")
    print(f"annotation guide: {guide}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
