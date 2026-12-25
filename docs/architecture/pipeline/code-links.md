# `code_links` stage

**What this covers:** how a publication gets its list of GitHub repository
links: text sources, the regex and its defenses against PDF text-extraction
artifacts, the cache, and the fallback through an external service.

**Files involved:** `pauk/pipeline/stages/code_links.py`, `pauk/sources/pdf.py`.

Looks for mentions of GitHub repositories in the abstract (always), in the full
PDF text (if a PDF could be obtained), and, for archived Zenodo deposits, in
the title.

## Link sources and their order

1. **Archived repository of a deposit** (`_archived_repository_url`): Zenodo
   mints a DOI for every GitHub release, and OpenAlex indexes it as a separate
   work of type `software` or `dataset` with a title like
   `"asl/BandageNG: Continuous build"`. `REPOSITORY_ARCHIVE` parses
   `owner/name:` at the start of the title (a space after the colon is
   required, which rules out prose like `"A/B testing: results"`). If it
   matches, this link goes first, before the abstract: for a deposit it is not
   a "mention", it is the point of the record.
2. **Abstract**: the same regex as for PDF pages, see below.
3. **PDF, page by page**: page text plus real PDF hyperlinks (annotations), see
   below.

Each `CodeLink` holds one repository URL and all extracted occurrences.
Repeated mentions in an abstract retain their own text offsets even when they
share the same context.
`link_relevance` computes `has_code` and `code_url` from the collected evidence.
`code_links` clears that stage's status when it replaces links or changes
automatic evidence.

Extraction persistence is row-scoped: first mark the attempt retryable and
invalidate dependent relevance, then save `RepoLink` evidence, then commit the
publication's extraction outcome. Interruption at any boundary remains retryable,
including a forced attempt on a previously completed row. Point lookups retain
evidence recorded by another group; unselected rows never lose group membership.
Independent positive links with no occurrences are preserved as manual evidence,
even when automatic extraction later rediscovers their canonical URL.

PDF cache lookup accepts legacy flat work IDs, hashed source keys and their
stored filename pointers, including source metadata on UUID publications.
Pointers are constrained to the configured PDF directory; arbitrary paths and
escaping symlinks are rejected.

## The regex `GITHUB_URL`

```python
_LINE_BREAK = r"[ \t]*\r?\n[ \t]*"
_LINE_WRAP = r"(?:-" + _LINE_BREAK + r"|(?<=_)" + _LINE_BREAK + r")"
_WRAP = _LINE_WRAP + "?"
_CHAR = r"(?:-(?!" + _LINE_BREAK + r")|[\w.])"
_SEGMENT = _CHAR + r"+(?:" + _LINE_WRAP + _CHAR + r"+)*"
GITHUB_URL = re.compile(
    r"(?<![\w.])(?:https?://)?(?:www\.)?github" + _WRAP + r"\.com" + _WRAP + r"/"
    + "(?>" + _SEGMENT + r")/" + _SEGMENT, re.IGNORECASE)
```

- **The scheme is optional**: it catches a bare `github.com/org/repo` in prose,
  not only `https://...`. The lookbehind `(?<![\w.])` stops a match inside a
  longer host (`mygithub.com` and `sub.github.com` do not match).
- **A repeated group requires a line break**: making it optional causes
  exponential backtracking on a long `github.com/owner` without `/repo`.
- **A hyphenated line break is recognized, but only inside an already started
  match**: `_LINE_WRAP` is built into the pattern's segments rather than applied as
  preprocessing of the whole text. A break is handled only while the regex
  engine is still parsing `github.com/owner/repo`, not after it. The next
  line's continuation may be ordinary text, so the joined result is kept as a
  candidate. The atomic owner group avoids retrying shorter prefixes when
  `/` is absent.
- **A break after `_` is also recognized**: both the short address and the one
  with the next line's continuation are kept. Other ordinary line breaks are not
  joined. LF and CRLF, including horizontal padding around the break, are
  supported without changing the source text or its offsets; blank lines and
  page boundaries are not crossed.
- **A deep path collapses to `owner/repo`** (`_canonical_github_url`):
  `.../org/repo/blob/main/README.md` becomes `.../org/repo`. This matters for
  PDF hyperlinks: unlike regex matches in text (which cannot go beyond two
  segments, since `/` is not in the character class), a real annotation `href`
  can point anywhere inside a repository.
- **PDF font ligatures are normalized** (`_normalize_ligatures`,
  `unicodedata.normalize("NFKC", ...)`) before matching: some fonts render
  `ff`/`fi`/`fl` as a single Unicode character, which `\w` matches as an
  ordinary letter. Without normalization the same link with and without a
  ligature would become two different URLs.
- **Dotted repository names**. In visible text, `_text_url_end` keeps
  uppercase suffixes such as `FEDOT.MAS`, hyphenated suffixes such as
  `FEDOT.MAS-Demo` and version numbers such as `designer-v1.4`. A slash
  after the name fixes its boundary, as in `FEDOT.Algs/blob/master/…`.
  PDF hyperlink targets already have an explicit boundary.
- **Glued prose and footnotes**. A PDF may join the next sentence to a
  URL. A capitalized word after a dot is trimmed only if another word
  follows after whitespace. For example, `repo.We evaluate…` yields
  `repo`, while a standalone `repo.Algs` stays intact. A dotted number
  after a non-digit is treated as a footnote (`repo.12` becomes `repo`).
  The source offsets and raw URL exclude any trimmed tail.

## Alternatives at line breaks

`_url_candidates` keeps both readings of `-\n` (with and without the hyphen),
and for `_\n` the address with and without the continuation. Several breaks
produce combinations; beyond 32 variants PDF extraction fails with an error
instead of truncating silently. `LinkOccurrence.raw_url` holds the original
fragment, `raw_fragments` holds fragments of that occurrence, `candidate_urls`
holds its alternatives, and `continuous` marks an unbroken spelling in the
visible text. Repeated spellings of one URL on the same page remain separate
`LinkOccurrence` entries; `text_start`/`text_end` retain their page-text offsets.
`pdf_id` identifies the source PDF, and `page_number` stays local to that file,
including PDFs of merged versions.

`_collect_occurrences` checks all pages of the same PDF. Only a full
`owner/repo` with no line breaks (compared case-insensitively) counts as
confirmation, including in the bibliography: a `reference` source still
represents visible text. Confirmation is scoped to one `pdf_id`. The abstract,
an annotation URI and a different way of joining breaks do not resolve the
ambiguity. If one variant appears continuously, it stays; if both do, both
stay; if neither, the alternatives are kept.

`repositories` requests each address once per run regardless of the number of
publications. The result is stored in `CodeLink.availability`: `available`,
`not_found` (HTTP 404), `failed` (other errors), or `unchecked` before the
check; the reason goes to `availability_error`. Availability does not prove a
reconstruction is right, so by itself it does not remove alternatives. Errors
keep being retried according to the usual repository statuses.

If an address has only ambiguous occurrences, `url_ambiguous=true`: it does
not enter `Publication.code_url` or `Repository.publication_ids`.
`link_relevance` skips the model call and stores a deterministic undetermined
result (`classified`, `is_relevant=null`, reason `"ambiguous_url_extraction"`).
In the graph the alternatives are marked with `MENTIONS_LINK.url_ambiguous`,
`candidate_urls` and `availability`; the edge's `is_relevant` stays undefined.

## Text sources on one PDF page

`_pdf_page_occurrences()` combines two sources:

1. The plain regex over `page.get_text()`.
2. **Real PDF hyperlinks** (`page.get_links()`, `kind == fitz.LINK_URI`): links
   whose visible text does not show the URL (for example the word "here"
   pointing to a repository). `_annotation_context` locates the clickable
   label and includes the surrounding page-text window. If the label occurs
   several times, the match nearest the annotation rectangle is selected.
   Like `Page.search_for()`, matching ignores ASCII case so hit positions stay
   aligned. If label matching fails, words at least half covered by the
   annotation rectangle recover the location; words are extracted at most
   once per page. If neither method works, only the label is saved rather
   than a potentially wrong window. An annotation remains a separate
   occurrence even when the same URL is visible in the text: deduplicating
   one source must not erase the other.

## Numbered footnotes and bibliography

After all pages are extracted, `_link_reference_contexts()` finds
`References`/`Bibliography`/`Литература`/`Список литературы`, parses entries
labeled `[9]`, `9.` or `9)`, and connects an entry's GitHub URL with each
in-text use of `[9]`. Ranges and lists (`[8-10]`, `[8, 9; 10]`) are expanded.
Both pieces of evidence survive: the entry with `source=reference` and the
in-text window with `source=citation`; `reference_label` stores the number.
`Appendix`, `Supplementary`, `Supporting Information` and their Russian
equivalents end the bibliography, so later text is treated as body text again.
Lettered headings such as `A Comment Extraction` are recognized too, even
when the letter and title are extracted on separate lines. An entry's number
may occupy its own line and an entry may continue onto the next page. Bare
numbers require confirmation by an in-text citation or sequential numbering
so years and page numbers do not become reference labels. An unnumbered
bibliography retains `reference` without `reference_label`, with no attempt
to connect it to numeric citations.

A numbered footnote with no heading is recognized conservatively: the same
marker must already appear higher on the same page. This avoids treating an
ordinary numbered list with a URL as footnotes. Footnote labels are scoped
to their page so equal numbers from different pages do not mix.

Superscript markers (`¹` or an ordinary digit raised by the PDF font) are
recognized by `_pdf_footnotes()` using position, size and font flags, not by
searching for a bare digit in flattened text. A marker after a word is linked
to the same number in a smaller font lower on the page; text-block boundaries
and the next footnote bound the entry. Exponents after single variables and
italic mathematical fragments are excluded. On the first page, numbers before
`Abstract`/`Аннотация` are not linked because they are often author
affiliations. Superscript `¹` and bibliographic `[1]` use separate label
namespaces. The normalized source text and offsets do not change; ambiguous
URL alternatives survive in added citation contexts too. Font analysis only
runs on pages with repository links. This is conservative: cross-page
footnotes and scans without a text layer are not recovered.

## Fallback through PDF-Crawler-Service

The selected source record's own `pdf_urls` are tried before other records'
URLs and aggregate candidates. Every fallback retains its actual source key,
or its URL when ownership is unknown: a W2 download must never replace W1's
cache or evidence. Native `10.48550/arXiv.<id>` DOIs also supply a direct
`arxiv.org/pdf/<id>` candidate independently of the optional crawler.

A full run tries known PDFs and the crawler before preprint discovery.
The arXiv links discovered by [`arxiv_versions`](arxiv-versions.md) are
processed separately, even if a primary PDF was read. They are tried before
falling back to the crawler and use the same download queue, with arXiv paced
at one request every 15 seconds per host. After a shared arXiv download,
waiters check both the verified preprint cache and the URL cache again.
If a publication needs the crawler, has a DOI and
`PAUK_PDF_CRAWLER_URL` is set, the stage queues `GET {url}/health`. All
publications needing the crawler share that check. On success they queue
`GET {url}/download?url=<urlencoded doi>`. Cached PDFs and direct downloads
can proceed while the check is pending. See [../deploy.md](../deploy.md).
The crawler can recover an unavailable primary source even when another
PDF was read. Recovering one source leaves the others eligible for retry.

## Download and cache

The stage checks the cache before scheduling a publication and saves
fully cached results even when downloads are busy. A publication waiting
for its first request is queued by host. If it has no parsed result yet, it
rechecks the cache when ready. If a crawler health check is already queued or
running, publications that only need its result wait outside the window.
The window holds at most twice as many publications as workers, with up to
half for one host. The scheduler checks admission at each source change.
Host waits, retries and waits for a shared download release the window slot.
The stage keeps extracted text and links in temporary files while a publication
waits for its next request, including after a partial cache hit. It reads those
results when work resumes or when saving progress on cancellation.
A redirect to another host releases the source slot and queues the next
request with the same deadline and download cookies.
Queued redirects are ordered by deadline. Expired attempts use the usual retry
policy without taking a network slot.
Each download thread has its own session. Downloads and cache writes share
a worker pool; PDF extraction runs on the coordinating thread.
`PDF_HOST_RPS` in `pauk/settings.py` sets request rates for specific publishers.

Settings in `pauk/settings.py`:

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `PAUK_CODE_LINKS_CONCURRENCY` | `8` | Parallel download and cache-write tasks |
| `PAUK_PDF_HOST_CONCURRENCY` | `2` | Concurrent requests per host |
| `PAUK_PDF_CONNECT_TIMEOUT` | `5` | Connection timeout, seconds |
| `PAUK_PDF_READ_TIMEOUT` | `15` | Socket read timeout, seconds |
| `PAUK_PDF_DOWNLOAD_DEADLINE` | `120` | Seconds from admission of the first request through redirects, headers and body reads |
| `PAUK_PDF_RETRIES` | `2` | Retries per direct URL after the first attempt; `0` disables retries |
| `PAUK_PDF_MAX_RETRY_WAIT` | `120` | Maximum retry/shared-host wait, seconds |

Concurrent downloaders share the lowest active per-host cap.
Read timeout limits silence on the socket, not total download time.
If a retry or host pause exceeds `PAUK_PDF_MAX_RETRY_WAIT`, that URL fails
without waiting; the shared host pause remains in force. `0` rejects any
positive pause. A failed extraction stays eligible for a later `enrich` run.
The crawler has no retries and uses a 180-second read
timeout and deadline.

Results update the current publication and link records. If source inputs
change, the stage discards the outdated result. Before replacing links, it
makes the relevant stages retryable. If inputs changed during the link write,
it reverts its own write. A subsequent edit can prevent that rollback and
stop the stage with a write conflict.
On cancellation, including Ctrl+C during a MongoDB write, the stage finishes
queued cache writes and saves the ready results. Publications with unfinished
primary sources stay retryable.
A later run reuses saved PDFs and continues pending sources and crawler fallback.
Cancellation interrupts proxy CONNECT, response reads and retry/host waits.
TCP and TLS setup use socket timeouts. OS DNS lookup has no hard deadline.
Sessions close after workers finish.

`PdfStore` writes the parsed PDF to a filename with the record-key hash and
PDF digest. It then rechecks the publication inputs and updates the MongoDB
pointer conditionally. The pointer records the PDF URLs and DOI fingerprint.
Legacy `W….pdf` files remain readable.
A changed fingerprint, missing file or mismatched digest triggers a fresh
download when the record has a source. Only downloads with verified arXiv
provenance can be reused for a specific arXiv revision. For older entries without a fingerprint, the
stage uses the publication revision at the cache's fetch date to detect changes
in primary PDF URLs or DOI. If history is unavailable, the old cache stays usable.
After retiring a primary PDF, the stage rereads cached preprints before
deciding whether to call the crawler.
A cache write error retries the same bytes once. If that write
also fails, the stage records the error and stops processing that PDF.
If an old cached file cannot be read, direct links and the crawler are tried.
Normalized page texts are joined with `"\n\n"`. Up to 1 MiB stays inline as
`Publication.full_text`. Larger texts are stored in GridFS (up to 64 MiB of
UTF-8 text), with a 64 KiB preview in the publication and a `full_text_ref`
for the emails stage. Link extraction scans the complete page text before
storage limits apply. The graph receives only the inline `full_text` field.

After the highest-ranked source record, the stage reads already-cached files
from the other `source_keys`, `merged_ids` and `versions[].openalex_id`.
If no cached PDF is usable, it tries the source records' URLs and DOIs in
rank order. A corrupt cache or missing PDF with saved evidence can trigger a
download, including when another group saved that evidence.

Every occurrence keeps its own `pdf_id`
and local page number. Caches are read even without `pdf_urls`. Failure or
disappearance of a version's cached PDF preserves its old occurrences and
keeps it retryable even when a supplemental arXiv PDF succeeded. A changed
PDF source or removal of a known source record retires its
occurrences. A record still referenced by `merged_ids`, the version ledger or
an active arXiv source remains eligible for reuse. After retirement, `full_text`
is rebuilt from available PDFs.
Evidence from a successfully reread PDF replaces its previous occurrences.
For supplemental arXiv sources, the stage records which cache key supplied
the evidence so a refresh can replace it even if the cache key changes.
URL spellings differing only by HTTP/HTTPS, case or cosmetic suffixes are
combined into one `CodeLink` with all occurrences.

During the compatibility release, `openalex:W…` and legacy `W….pdf` may resolve
to the same file. Reading that file once replaces earlier link evidence under
either key. A current source record can also replace evidence from its
missing legacy file. Separate files keep separate evidence.

Editor-approved additional PDF URLs are extracted independently of the primary PDF
and merged versions. Their cache and occurrence IDs use `approved-<SHA256 of URL>`.
If a parsed native cache already records that exact URL, its occurrences are reused.
The stage records the active IDs in its processing request key. Adding or removing
an approval triggers extraction on the next run, including for completed publications.
Withdrawal removes evidence and text unique to that file and invalidates the
publication's previous relevance verdict. The inline preview and its GridFS
reference are cleared together before rebuilding text from remaining PDFs.
The prepared `RepoLink.revoked_pdf_ids` retains withdrawn IDs across retries
until the source becomes active again.
On retry, older rows recover those IDs from approved full-text decisions and
retained PDF overrides, including decisions for a merged publication ID.
When Neo4j is configured, the stage also checks the published alias map for
folds recorded only in the graph. If that lookup fails, it keeps previously
seen PDF inputs whose reviews are still active and uses the prepared aliases
for other decisions. Publishing reapplies approved URLs to the survivor.
The decisions keep their original IDs for history and undo, which takes
effect on the current survivor.
Publishing applies those withdrawals even if another PDF timed out. A mention
survives when another source supports it or an editor claimed the relationship.
For older primary caches without
provenance, a cache potentially downloaded after a recorded PDF decision is
excluded until it can be rebuilt from a current source.

The approved-URL downloader connects directly to a validated public DNS address
and repeats validation for every redirect. HTTPS retains the original host for TLS
verification. The download accepts at most five redirects and 100 MiB.

## Statuses

If a completed publication lacks a `repo_links` row in the current group, the
stage reuses an existing row from another group, including its verdicts.
Pending mentions from the abstract alone stay in their original group until
assessment starts. A manual deletion suppresses recovery of missing rows.
Changes in PDF approvals still trigger a review of inherited evidence.

If no group has a row, extraction runs again, including completed arXiv
sources and active approved PDFs. This invalidates the previous relevance
assessment even when the rebuilt row is empty. A saved empty row counts
as evidence on later runs.

- No PDF candidates and (the crawler is off, or the publication has no `doi`):
  the stage still works from the abstract, `COMPLETED` or `COMPLETED_EMPTY`
  depending on whether links were found.
- PDF download or parsing failed (from `pdf_urls` or the crawler): `FAILED`
  with details in `error`. Abstract evidence and previously extracted
  occurrences from still-active PDF sources are kept. The next `enrich`
  run retries the failed work even without `--force`.
- A crawler health check that itself fails does not move publications to
  `FAILED`: it disables the fallback for that run and counts as "nothing to
  try".

## `is_relevant`, `llm_confidence`, `llm_reason`

`code_links` leaves ordinary found links with classification status `pending`
and no verdict. The next stage, `link_relevance`, sends up to 12 unique contexts
of one link per request. At the limit, at least one context of each available
source type is kept first, then different PDFs/pages are prioritized, then
remaining slots are filled in discovery order. Windows of the same source,
reference label, PDF and page overlapping by at least 80% of the smaller
window are not repeated in the request; they remain in prepared data. The
overlap threshold is a heuristic against many partial annotations of one link.

The limit is heuristic, not imposed by the model: each occurrence contains up
to 500 characters on either side, so 12 contexts keep the evidence near 12,000
characters while leaving room for all six source types and repeated
confirmations. All occurrences remain in prepared data and the full exported
context. The abstract and each PDF context are labeled with their source.
The prompt and source labels are English; original evidence is not translated.
The response is validated strictly:

- `is_relevant=true`: the repository was published by the authors of the
  publication;
- `is_relevant=false`: it is a third-party tool or an ordinary link;
- `is_relevant=null`: the model answered successfully, but the context is
  insufficient or contradictory.

`CodeLink.classification_status` separates `pending`, `classified` and
`failed`, so a successful undetermined answer (`classified` plus
`is_relevant=null`) is not confused with a link not yet processed or with a
failed call. An explicit undetermined decision stores `llm_confidence` and
`llm_reason`; an error clears the earlier verdict, sets `failed` and leaves the
stage in `FAILED`, so the next run repeats the request. The stage's
`result_count` counts all links with status `classified`, undetermined ones
included. Two cases are deterministic and need no model call:

- the Zenodo archived repository: `classified`, `true`, confidence `1.0`,
  reason `"repository_archived_by_this_deposit"`;
- a URL with only ambiguous occurrences: `classified`, `null`, no confidence,
  reason `"ambiguous_url_extraction"`.

After classification, `has_code=true` only if at least one unambiguous
`CodeLink.is_relevant=true` exists. `code_url` holds a JSON list of those URLs
in discovery order. HTTP/HTTPS, case, `www.`, trailing slash and `.git` do not
create duplicates; the first spelling is retained. It is a string field to
preserve the prepared/Neo4j contract, and the GUI generator decodes it into a
plain list while still accepting the legacy single-string form. Third-party
and undetermined links are not in the list. If at least one model request
failed, publication-level `has_code` and `code_url` keep the last fully
classified state until a successful retry. An explicit PDF withdrawal
also invalidates any graph verdict that depended on that PDF, even if
reassessment fails. A surviving occurrence of the same URL can still
be shown as a mention. It needs an independent positive assessment or
a manual confirmation to count as the authors' code.

`link_relevance` processes up to `PAUK_LINK_RELEVANCE_CONCURRENCY`
publications at a time (default 8). Each worker has its own client and checks
one publication's links in order. CLI workers share the consecutive-failure
limit. Confirmed OpenRouter budget or daily free quota exhaustion stops the stage.
Direct stage calls require HTTP credentials only when links need a model verdict,
checking before any reset or write. Cached, manual and archived verdicts, ambiguous
URLs and empty link lists can be finalized offline. Fresh evidence is checked
again before preparing each publication.
OpenRouter attempts use `PAUK_REQUEST_TIMEOUT` as a deadline for the response.
Cancellation interrupts active reads. On quota exhaustion, in-flight responses
can still be saved within that deadline.

Overlapping `link_relevance` runs take turns per publication. Link verdicts
are saved before the publication's result. A regular run reuses valid verdicts
after a stop. `code_links` updates evidence on the current record and keeps
verdicts for unchanged evidence. Before writing changed contexts, it marks
extraction and assessment as pending. After normalization changes a source
record, assessment waits for refreshed links. A title change also triggers
reassessment. Manual links and archived deposits keep their verdicts under
`--force`. Extraction keeps a retained URL's GitHub ID or
its pending lookup in the published graph.

`repositories` withdraws tracked automatic `IMPLEMENTS` claims when a
completed assessment drops their last confirming link. Curated and untracked
legacy claims persist. Scoped runs resolve older GitHub URLs through
`cited_urls` and `merged_ids` before selecting the repository to update.
