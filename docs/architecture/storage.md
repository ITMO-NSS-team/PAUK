# `pauk/storage/`: raw and prepared storage in MongoDB

**What it covers:** the pipeline's intermediate layer between `collect` and
`publish graph`: raw responses from external APIs and prepared entities,
stored in MongoDB. `data/static/` stays file-based: it is a versioned
reference catalog, not intermediate pipeline data.

**Files:** `pauk/storage/raw.py`, `prepared.py`, `mongo.py`, `review.py`,
`atomic.py`, `naming.py`, `static.py`, `llm_log.py`, `pdf.py`, `person_identity.py`,
`person_merge_sources.py`, `identity_refs.py`.

`identity_keys` is global rather than group-scoped. Its `_id` is
`<entity>:<scheme>:<normalized-value>` and `entity_id` is the immutable
canonical owner. Exact source ids, DOI and ORCID resolve through it before a
prepared row is built.

Legacy `Person.orcid` is not automatically an identity key: the persons stage
may have inferred it from a Crossref surname match. Migration and legacy
compatibility lookup trust an ORCID only when the latest raw OpenAlex author
record confirms it (or when a source-neutral `identifiers` entry already owns
its provenance).

PDF bytes live on disk (`Settings.pdf_dir`); Mongo holds only a pointer (the
`pdfs` collection). `pauk/pipeline/stages/code_links.py` reads and writes
them through `pdf.py::PdfStore`.

A close-up of this layer (collections, both read paths, the three write
steps) is in [`../diagrams/mongodb-storage.md`](../diagrams/mongodb-storage.md).

## Entities are global, not per group

There is one Mongo document per entity. Its `_id` is the entity's stable id
(an opaque PAUK id; legacy OpenAlex ids are preserved for existing rows), and
a `groups: [...]` field lists the names of the groups that touched it. New
publications and people use `pub_<uuid4>` and `per_<uuid4>` respectively;
external ids belong in `identifiers` and `source_records`. If two
overlapping selections hit the same publication, it is enriched once: the
enrichment stage of a new group sees the document already enriched by the
previous group (same `processing` status, `pdf_urls`, and so on).

**Reads are scoped to the group.** `read_rows` and `read_models` filter by
`{"groups": self.group}`: a stage sees and writes only documents its group
touched. A stage is therefore blind to rows that only another group wrote.
Do not assume that a row visible in Mongo is visible to a stage. A separate
pair, `get_rows` and `get_models(entity, ids, model)`, is a point lookup by id
**without** the group filter, for code that must see an entity's global state
even if its own group has not touched it yet (consumers:
`pauk/pipeline/normalize.py::OpenAlexNormalizer._seed`,
`pauk/graph/unmerge.py` and `github_match`, which reads authors named in saved
answers and repositories named by its earlier results). `include_merged=True`
also finds a surviving row by an id in its `merged_ids`.

What this does not solve: the same real-world entity under **different** ids
(several OpenAlex author ids for one person, an ORCID-fallback id, and so on)
is the job of the dedup stages (`enrich dedup`, `pauk dedup graph`).

## `raw.py::RawStore`

Append-only, collection `raw`. V2 documents add `provider`, `record_type`,
`record_key` and `schema_version` to `{source, group, fetched_at, request,
payload}`. `append(...)` is an `insert_one` with no
upsert, so fetch history is never overwritten. `read(source)` reads the
group's history in `fetched_at` order. Its optional `request` filter matches
fields of the saved request.

`append()` returns the exact timestamp persisted in `fetched_at`. ORCID
membership uses that timestamp for `observed_at`, so replaying the same
stored response cannot falsely look older than its prepared facts.

`raw` has compound indexes for group and cross-group reads ordered by
`fetched_at` and a partial index for Crossref DOIs.
`person_identity.py::openalex_orcid_references` reads only author IDs and
ORCIDs across all groups, resolving OpenAlex redirects in fetch order.
Normalization and both dedup passes share this lookup.

## `prepared.py::PreparedStore`

Seven collections, `COLLECTIONS = {"publications": "publications", ...}`;
the collection name equals the entity name: `publications`, `persons`,
`departments`, `organizations`, `repositories`, `github_profiles`,
`repo_links`. `_id` is the value of the entity's key field (`KEY_FIELDS`):
`id` for all entities except `repo_links`, whose `RepoLink` has no `id` and is
keyed by `publication_id`.

- **`read_rows`/`read_models`**: `find({"groups": self.group})`, as plain
  dicts or validated pydantic models.
- **`get_rows`/`get_models`**: the same by specific ids (`$in`), with no group
  filter.
- **`publication_dois`/`authors_outside_group`**: Crossref reads DOI references
  across groups and looks up missing coauthors by indexed publication ID.
- **`write_rows`/`write_models`**: set the **complete** state of the group for
  an entity. Each given row is an `update_one(upsert=True)` with `$set` of all
  fields and `$addToSet: {groups: self.group}`. Then any row the group held
  before but did not reconfirm (folded by dedup, renamed on re-normalization)
  loses the group mark (`$pull`), and a document left with no group is
  deleted so it does not linger unreachable. Only the rows passed in are
  touched.
- **`upsert_models`**: persists changed rows without redefining the group's
  full membership; it never removes the group mark from untouched rows.
  Enrichment stages use it after an external request completes. Passing a
  subset to `write_models` would retract the group's claim on everything not
  in the subset, which is why `upsert_models` exists.
- **`modify_model`**: applies a callback to the current row and retries if its
  version changes. A `create` seed allows the callback to insert a new row.
  Both `get_models` and `modify_model` look up records by `_id`. Pass
  `in_group=True` to restrict reads and updates to the group's current members.
  An optional confirmation can reject the edit and revert its written version.

### Versioning: `_version` and `revisions`

Before writing, the store compares content, ignoring `_id`, `groups` and
`_version`. An identical row only records group membership and creates no
revision.

If the content differs, the entire old document goes into the shared
`revisions` collection (one for all entities, like `raw`), and `_version`
grows by 1:

```python
{
    "entity_type": "publications",  # prepared collection name
    "entity_id": "W123",
    "version": 1,                   # the version number being archived
    "snapshot": {...},              # the full document as it was BEFORE replacement
    "replaced_by_group": "period-2024",
    "replaced_at": "<UTC timestamp>",
}
```

The live document is the current version; `revisions` archives all earlier
ones. The index `{entity_type, entity_id, version}` is created by
`ensure_indexes`. Real versions appear where facts really change: dedup
merged two ids, the LLM reclassified a link (`--force`), a field was filled
in a later run.

The admin panel reads the archive on a record card, in the "Что говорил
источник" (what the source said) block (`pauk/admin/source.py`). It shows
transitions between versions, that is, what each run changed. The most recent
transition is computed against the live row; if the live row no longer
exists (dedup folded it into another), the most recent transition is not
shown, because comparing with an empty document would look like a run that
erased every field. The archive grows without bound and is trimmed by age
with `pauk admin trim` ([cli.md](cli.md)).

Ordinary batch writes read and update separately. Concurrent batch writes
from different groups can overwrite each other. `PipelineRunner.run` holds a
group lock, publishing holds the graph lock, and `link_relevance` takes a lease
per publication.

### Durable person merge sources

`person_merge_sources` stores complete prepared-person rows before deduplication
changes or removes them, including source groups. Content hashes make repeated
preservation idempotent; `(person_id, saved_at)` supports newest-first lookup.
These snapshots are separate from `revisions` and are not removed by revision
trimming. Unmerge prefers independent live rows, falling back to compatible
pre-merge snapshots for deleted or aggregated rows. It also restores prepared
rows and their groups, returns exclusive identity keys to their original
owners, and repairs source-record/version author ownership so a later normalize
or publish does not silently reapply the fold.
If the live aggregate contains later content changes not explained by its source
snapshots, undo refuses before mutation rather than overwriting that enrichment.
Missing historical originals cannot be reconstructed without a surviving copy.

`person_split_checkpoints` retains the validated reconstruction plan before
restoration starts. Prepared rows, source-identity/reference restoration, graph
nodes/edges and relevant overrides can be replayed after interruption. The
graph's fold marker is removed only after restoration succeeds; retries accept
only the planned before/after states and reject newer conflicting edits or
source ownership. A completed checkpoint makes a lost final response retryable
without hiding a later, different fold.

## `mongo.py`

`get_mongo_client(config, timeout_ms=None) -> MongoClient` is a thin factory.
There is one client per process, opened at the command's entry point
(`pauk/cli.py`) and closed in `try/finally`. `timeout_ms` is how long to wait
for a server; the driver default is thirty seconds, which suits a command but
not a web request, so the admin panel passes a short one.

`ensure_indexes(db)` creates indexes on `revisions`, `raw`, `audit`,
`graph_overrides`, `jobs`, `job_workers` (TTL), `review_pairs` and others. It
is idempotent and called when each command starts, next to
`get_mongo_client`, the same place where Neo4j gets `create_constraints`.

`ensure_compression(db)` is called from `ensure_indexes` and creates `raw` and
`revisions` with zstd compression if they do not exist yet. They are the two
heaviest collections: verbatim API responses and full row snapshots. An
existing collection cannot change its compressor this way (WiredTiger takes
it at creation); live-database maintenance is described in
[admin-panel.md](../admin-panel.md#mongo-compression). A server or test double that does not
accept the option keeps the default compressor.

## `review.py`: questions a person answers

Collection `review_pairs`: what the pipeline could not decide by itself, and
people's answers. It lives here rather than in `pauk/graph/` (unlike
`graph_overrides`) because the collection stage writes the questions long
before publishing, and `pauk/pipeline/` imports nothing from the graph layer.

One document per question, with a deterministic key: refusing the same pair
again updates the document instead of creating a second one.

| Field | Meaning |
|---|---|
| `_id` | `<kind>:<id>:<id>...` with members sorted, so (a, b) and (b, a) are one question |
| `kind` | `person_pair`, `person_group`, `github_person`, `staff_record`, `publication_version`, historical duplicate decisions `publication_pair`, or the read-only diagnostic `person_alias_conflict` |
| `members` | who the question is about: person records, an account login, catalog records |
| `evidence` | what the rules gathered: names, shared coauthors, departments, refusal reasons (`held_because`); refreshed on every repeated refusal so there is something to compare against |
| `seen_at`, `source` | when the question was last asked and by whom: the collection stage (`stage`) or a graph pass (`graph`) |
| `verdict`, `actor`, `note`, `decided_at` | the answer: `same` or `different`, by whom, why, when |
| `applied_at` | when a "same" answer actually merged the records; empty while it waits for a run |
| `chosen` | the catalog record or GitHub author picked by a positive choice; a binary answer clears a previous choice |
| `skipped_at`, `skipped_by`, `disputed_at`, `disputed_rule` | the question was postponed; the rules changed their mind after a "different" answer |
| `disputed_members`, `disputed_token` | the original members involved in a GitHub discrepancy and a fingerprint of its evidence |
| `acknowledged_dispute_token` | the GitHub evidence a reviewer explicitly accepted with "оставить как есть" |
| `write_id` (publication versions) | opaque token advanced by evidence/answer/skip/withdraw/retirement; CAS protects snapshot-based retirement from ABA changes |
| `version_decided_order`, `version_withdrawn_order`, `version_skipped_order` | durable cross-row human-event order, allocated in `review_event_counters`; evidence refresh never advances it |
| `withdrawn_at`, `withdrawn_by`, `withdrawn_answer` (publication versions) | original human withdrawal provenance, separate from automatic evidence freshness |
| `version_retired_at` (publication versions) | inactive queue marker preserving withdrawal history or a pending repair; genuine reasks reactivate it |
| `version_repair` | obligation stored atomically with a version answer/withdrawal: unique token, unordered members, current/reopen mode, due time and last error |

Publication-version queue projection resolves aliases across original rows, so
an old skipped source does not gain an unskipped canonical duplicate. New human
answers/withdrawals take precedence without copying actor/time into another row;
`seen_at` never changes human recency. A global event counter orders publication-version
human actions even in one BSON millisecond or across clock rollback. New ordered
actions outrank historical timestamp-only rows; an ambiguous legacy timestamp tie
favors withdrawal. Restore `review_event_counters` together with `review_pairs`
during selective recovery, and upgrade every writer together. The successful LLM
verdict cache retains separate timestamp-based selection and cannot confirm a pair.
Repair intents are also used by version relationship overrides. Worker polling
rediscovers them independently of jobs; token-CAS acknowledgement happens after
graph and questions both succeed. Sparse deadline indexes support this polling.
All API, CLI and worker writers must be upgraded together: an old writer that
does not advance review tokens defeats CAS assumptions. Legacy tokenless rows
are supported and acquire tokens lazily; person/GitHub transitions are unchanged.

An answer and its application are different things and live in different
fields. Applying changes the graph once; the answer keeps all later runs in
agreement with the person. A "different" answer has nothing to apply: it
exists so the rules do not merge the pair tomorrow when it gains a shared
coauthor.

Answer transitions belong to `review.py`. Replacing a choice with "different"
clears `chosen` in the same Mongo update as the verdict. GitHub decisions also
check the verdict before applying a choice, so an older document that still
has `chosen` beside "different" cannot turn a refusal into a confirmation.
GitHub disagreements resolve aliases through the same answer reader and mark
the original question behind the effective refusal, including refusals implied
by choosing another author. A newer answer takes precedence over an older one.
Person-pair answers use the same source-question lookup after merges; both dedup
passes supply their alias maps. When aliases collapse several answers to one
pair, the most recent `decided_at` wins.

GitHub confirmation checks the displayed evidence token in the same Mongo update
as the answer. It closes identical future discrepancies; changed evidence needs
another review. A repeated confirmation is a no-op. Ordinary answer forms do not
acknowledge evidence they never displayed. Superseded discrepancy flags are retired
without changing the old answer itself.
The caller supplies the evaluated GitHub accounts and selected authors separately
from the report: an empty report retracts old rule conflicts only inside that scope.
Question retirement also uses per-account coverage: changing an author for one
account cannot close that author's questions about another account.

`applied_at` is set by whoever merged: the panel (`mark_applied`) or a run
(`mark_applied_merges`, which matches answers against the map of what was
folded into what). A merged answer cannot be withdrawn (`withdraw` refuses);
it is taken apart with `record_undo` after `pauk.graph.unmerge.split_person`.

Indexes include `{verdict, seen_at}` (the queue opens on unanswered, oldest
first) and `{members}` (all questions about one person).

Alias-conflict diagnostics have their own keys and are never identity decisions.
They carry competing alias edges and the operation that stopped. Normal answers
and skips cannot dismiss them or create identity decisions inside the affected
component. Recording a diagnostic preserves existing ordinary group questions;
repair and validated closure are separate from this queue.

## PDFs: on disk, Mongo holds only a pointer (`pdf.py::PdfStore`)

`PdfStore(db, pdf_dir)` stores PDF bytes on disk and pointers in MongoDB.
A stage download uses `<record-key hash>-<content digest>.pdf`. The stage
atomically writes the file, checks its inputs again and updates the pointer
conditionally. Readers verify the input fingerprint and digest. Files stay
on disk when a pointer changes or a concurrent write wins.

`PdfStore.exists(record_key)` resolves the stored filename before checking
the disk, keeping resolved paths (including symlinks) bounded inside `pdf_dir`.
Legacy pointers, OpenAlex `W….pdf` files, publication source-record aliases, and
URL-keyed `sources/<sha256(identity)>.pdf` caches remain readable.
`cache_identity()` identifies the resolved physical file so aliases do not
cause duplicate parsing. `PdfStore.read()` closes the file before returning the
bytes to the parser.

Extracted text over 1 MiB is stored separately through
`publication_text.py::PublicationTextStore`. The two Mongo GridFS collections,
`publication_text.files` and `publication_text.chunks`, keep the full retained
text (up to 64 MiB) out of publication documents and their revisions. Keep
both collections in snapshots alongside the publications that refer to them.
When splitting publication versions, the repair copies staged GridFS data
into the destination database before saving each publication. It reuses
matching text by SHA-256 so a resumed repair keeps the same reference.

## LLM logs: `llm_log.py::LlmLogStore`

The prompt and final provider response of each LLM assessment go into a separate
collection **per use case**, not one shared collection with a tag:
`llm_logs_link_relevance` for link classification and `llm_logs_author_names`
for name splitting. New call sites should get their own collections the same
way.

Person resolution uses `llm_logs_person_resolution` and caches validated
responses in `llm_person_resolution_cache`. Unresolved pairs are stored in
`review_pairs` with the input route and Qwen verdict for the admin panel.

```python
llm_log = LlmLogStore(self.prepared.db, "llm_logs_link_relevance")
llm_log.record(
    group=..., model=..., prompt=..., raw_response=client.last_response,
    parsed=result, usage=client.last_usage, error=..., context={...},
)
```

Every call is logged in full, with no diff filter (unlike prepared
versioning): each LLM call is a real event on its own. Replies that stop a stage
for quota, login or HTTP configuration errors are logged too. `author_names`
writes a separate document for each corrective semantic retry; its number is in
`context.response_attempt`. `ChatCompletionsClient.last_response`
(`pauk/sources/llm.py`) is the provider body of the latest
`chat_json()`, alongside `last_usage`.

`capture_failure` saves fatal HTTP configuration errors before re-raising them,
including the response and record context, with credentials redacted. These
diagnostics are not classification results and do not enter the verdict cache.
If Mongo cannot save the diagnostic, the original provider error still stops
the stage and a logging failure is reported.

## `atomic.py`

- **`AtomicWriter`**: writes to a temporary file next to the target and
  replaces it via `os.replace()` only after a successful close. Used for
  snapshots (`pauk/cache/graph_snapshot.py`), the site data
  (`pauk/gui/graph_builder/builder.py`) and local journals such as the dedup
  candidates (`data/audit/<group>/dedup_candidates.jsonl`, path from
  `Settings.audit_dir`). Temporary files use mode 600, retained after
  replacement; publishing generated JSON for another service requires setting
  readable permissions. Text mode only (`mode="w", encoding="utf-8"`); it
  does not suit binary data.
- **`atomic_write_bytes(target, data)`**: the same trick for bytes already in
  memory (PDFs from `PdfStore.save`).

## `naming.py`

- **`group_name(work_id=..., date_from=..., date_to=..., name=...)`**
  generates the group name: an explicit `name` wins, otherwise
  `<today>__<work_id>` or `<today>__from_<start>__to_<end>`.
- **`validate_group(group)`**: the regex `^[A-Za-z0-9][A-Za-z0-9_.-]*$`. A
  group is just a value of the `groups` field in Mongo, but the format stays
  restricted to something sensible.

## `static.py::StaticStore`

File-based: a versioned reference, not intermediate pipeline data. The
department catalog is read first from `data/static/departments.jsonl` if it
exists, otherwise from `data/static/departments_catalog.json`. A department's
id is the `uid` of its catalog entry; `parent` references another entry's
`uid` (an unknown parent raises `ValueError`), and entries with `kind:
organization` become `Organization` rows.

## Configuration

`MONGO_URI` (default `mongodb://localhost:27017`) and `MONGO_DB` (default
`pauk`) in `.env`, the same pattern as `NEO4J_URI`/`NEO4J_USER`/
`NEO4J_PASSWORD` in `pauk/settings.py`.
