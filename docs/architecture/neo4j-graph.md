# `pauk/graph/`: connector and the actual graph schema

**What it covers:** the Neo4j graph schema as the code builds it, and how
the connector works: prepared rows from MongoDB to nodes and relationships,
loading, and graph-level dedup.

**Files:** `pauk/graph/extract.py`, `jsonl_loader.py`, `client.py`,
`audit.py`, `mutations.py`, `overrides.py`, `schema.py`, `csv_loader.py`,
`dedup.py`, `load.py`, `version_link.py`, `pauk/urls.py`.

The same schema as a Mermaid diagram:
[`diagrams/neo4j-schema.md`](../diagrams/neo4j-schema.md). Field-by-field
description of all nodes and relationships:
[`diagrams/neo4j-schema-desc.md`](../diagrams/neo4j-schema-desc.md).

## Nodes and relationships

**Offline display-field audit.**

`python -m pauk.graph.field_audit <snapshot.json>` checks saved graph tables
for missing IDs, repository names/URLs, publication titles and usable node
names. It emits JSON with row IDs and observed values, without database
connections or writes. `Untitled` publication titles are reported as
placeholders. Departments and organizations require a nonempty string
`name_en`, even when `name_ru` is filled. Optional descriptions, emails and
other missing translations are not treated as missing identities.
`display_findings` separately identifies people with no usable GUI name
fields: `name_raw` alone is not rendered.
The frontend falls back to the available language when a translated label
is absent; it uses the already prepared private or masked public labels.

Use `--complete-properties` only for a dump containing all node properties.
For a cache projection, an absent column is reported as `not_exported`,
not as proof that the property is missing in Neo4j. Record the export date
and compare flagged IDs against prepared/source records before repairing
data; a historical snapshot cannot establish the current graph's state.

Ordinary Repository creation requires nonblank string `name` and `url` fields;
explicit edits to either field must keep that value valid.
Prepared-group publication checks both fields of every publishable repository before
schema or entity writes; failed repository rows remain excluded. Manual CSV
imports skip individual rows with malformed JSON, unsupported property values,
or invalid repository names/URLs,
reporting the file, physical line, ID and reason. A repository update may omit
either field only if the exact matched node already has a valid value; this check and
the update share a write transaction. Explicit invalid names reject the whole
row, including updates addressed through a repository's secondary label.
Ambiguous label/ID matches are rejected. Consecutive nodes with identical
labels are written in input order in a batch, including publications with
only a title. Each row is checked against the actual node labels and the
repository name and URL after applying that row. A rejected batch is rolled back
and replayed row by row to report the offending lines.
Relationship batches check both endpoints in the transaction that writes them.
Within one CSV file, repeated AUTHORED rows for the same two nodes combine
the corresponding-author flag and institutional evidence across batches and
different endpoint labels. A later file can correct the flag.
Malformed `AUTHORED` evidence is rejected per row before aggregation:
`is_corresponding` must be boolean, `institution_rors` a list of strings,
and source identifiers strings; each also accepts null.
Correct rows and subsequent files continue; the final report counts loaded
and skipped node/relationship rows, including edges with missing endpoints.
Invalid UTF-8 or a CSV parsing error stops only the affected file. Complete
records before the error are imported. The report lists the file, physical
line and cause without counting unread records as skipped rows.
Uniqueness conflicts reject only the affected node row; database failures
abort the import rather than being hidden as bad input rows.
Admin forms treat repository names as text, including numeric-looking strings.
Unchanged invalid legacy fields remain untouched during unrelated edits.
Repository merges use the duplicate's nonblank string name if the survivor's
name is missing, blank or has a legacy non-string value. Historical snapshot and
override restoration keep stored values unchanged. These checks do not
repair existing nodes; restoration of historical decisions can reintroduce
historical empty values and must be audited separately.

`Publication.pdf_urls` holds the ordered unique PDF links as a Neo4j string
array. In the `versions` ledger each version has its own `pdf_urls`.
Publish records which URLs came from prepared rows under the surviving
publication ID. The source list includes independent prepared versions from
other groups. Undoing a manual PDF addition preserves URLs the pipeline
found for those versions.

`Publication.abstract_provenance` binds the semantic normalization policy to
its exact abstract text. Version auto-confirmation requires a current matching
marker on both records; unverified legacy text stays held. Publishing an
abstract without provenance clears a previous marker rather than inheriting
an unrelated normalization claim.

| Node | Unique key | Labels |
|---|---|---|
| Person | `id` (opaque PAUK/legacy identity) | `Person` |
| Department | `id` (the catalog `uid`) | `Department` |
| Organization | `id` and `name_en` (both unique) | `Organization` |
| Publication | `id` (opaque PAUK/legacy identity) | `Publication` |
| Repository | `id` and `url` (both unique) | `Repository` |
| GitHubProfile | `id` and `login` (both unique) | `GitHubProfile` |
| LinkCandidate | `id` (the URL itself) | `LinkCandidate` |

```text
(:Person {is_itmo: true})  -[:BELONGS_TO]->     (:Department)
(:Person {is_itmo: true})  -[:AUTHORED]->       (:Publication)
(:Person {is_itmo: false}) -[:AUTHORED]->       (:Publication)
(:Person {is_itmo: true})  -[:CONTRIBUTED_TO]-> (:Repository)

(:Department)  -[:PART_OF]->       (:Department | :Organization)

(:Publication) -[:PRODUCED_BY]->   (:Department)
(:Publication) -[:MENTIONS_LINK]-> (:Repository | :LinkCandidate)
(:Publication) -[:IS_VERSION]->    (:Publication)

(:Repository) -[:DEVELOPED_BY]-> (:Department)
(:Repository) -[:IMPLEMENTS]->   (:Publication)
(:Repository) -[:OWNED_BY]->     (:GitHubProfile)
```

Besides `name`, `url`, `description` and `stars_num`, `Repository` carries
`topics`, `language`, `forks_num`, `archived`, `is_fork`, `license` and
`last_updated`. They come in the same `GET /repos/{owner}/{name}` response as
the main fields, at no extra request
([pipeline/repositories.md](pipeline/repositories.md)). One mapping,
`github_repo_metadata` in the stage, feeds both the pipeline and
`scripts/import_curated_repos.py`. `RepositoriesStage` recomputes the
automatic `Repository.department_ids` from the publications a repository
implements on every run, tracking them in `auto_department_ids`; the curated
import and admin edits add manual ones that are kept, and `DEVELOPED_BY` edges
come from the combined list.

`AUTHORED` carries `position`, `affiliation`, `affiliation_source` and
`is_corresponding`. It also carries institution RORs and source IDs when one
source supplies the edge. After publication dedup, the person node's source
coverage retains each original work version separately; an unknown institution
list differs from an explicitly empty one. `CONTRIBUTED_TO` carries `role`; `MENTIONS_LINK` carries
`context` (a list), `page_number` (a list; `0` means the abstract, because
Neo4j cannot store `null` inside an array property, so the sentinel is not
`None`; see [pipeline/code-links.md](pipeline/code-links.md)), the parallel
arrays `pdf_id`, `context_source` and `reference_label` (an empty string means
no value), `is_relevant`, `classification_status`, `llm_confidence` and
`llm_reason`. `pdf_id` distinguishes PDFs of merged versions: page numbers
are local to that file. New occurrences store the source-record key here;
legacy OpenAlex ids remain readable during the compatibility release. The
array is always sent alongside the contexts,
including empty strings for unknown sources, so republishing cannot leave old
PDF ids attached to new evidence.

One relevance assessment covers all occurrences of a link in one source
publication. The parallel `source_relevance` tags describe those occurrences.
Two positive tags from the same assessment count as one decision.
`MENTIONS_LINK.source_assessments` stores a list of JSON strings. Each
entry identifies the source publication, the cited URL, the verdict,
the sources assessed together, and the assessment time. The loader groups
citations by publication and resolved target before batching. Old and new
URLs of one repository share an edge but keep separate assessments. A
pinned GitHub ID distinguishes repositories that reused the same URL.
Graph merges preserve independent assessments even when their occurrences
overlap. Publishing and pruning resolve manual mentions through unambiguous
repository aliases and defer cleanup while a renewed PDF awaits extraction.
Withdrawing a PDF invalidates every assessment that used it. Remaining
contexts stay visible, and only independent evidence or a manual claim
can keep the implementation. For older edges without assessment history,
matching positive tags are conservatively treated as a single assessment.

Approving an `implements` or `not_implements` suggestion, editing the
relationship in the panel, and using the CLI all update `IMPLEMENTS`
and the publication's `has_code` and `code_url` in one Neo4j transaction.
Undo restores an earlier manual claim. When only a URL was removed, undo
restores it without creating an edge. The URL list retains unrelated evidence, including
links without a `Repository` node. After publishing, active decisions are
reapplied to the surviving nodes so an older snapshot cannot restore a
rejected URL or hide a confirmed one. A decision recorded on the surviving
pair takes precedence over decisions inherited from merged IDs.

Person merges and repeated publication preserve accumulated names, emails and
affiliations. An aggregated `AUTHORED.is_corresponding` stays true if any source
record is true. Explicit edits and verified unmerge operations can restore or
remove values; a partial source record cannot erase another merged record's data.
For an ordinary edge with neither endpoint merged, a later source correction
can change `is_corresponding` from true to false. Duplicate AUTHORED rows within
one write batch are still combined by OR; graph folds also retain any true value.

`IS_VERSION` points from a version (a preprint, a translation, a conference
paper, a cover, an erratum) to the work it relates to, and carries `bucket`,
`mergeable`, `status` (`held`, `same` once accepted by policy or a person,
absent for a look-alike bucket), `title_sim`, `llm_verdict` and `llm_reason`.
Confirmed edges also carry `confirmation_source` (`auto` or `review`);
automatic ones carry `confirmation_policy` (`rules-v3`: case-preserving matching substantive
abstracts plus the bucket's title/author/date guards). Returning to held
or an unconfirmed state removes both properties. No publish
writes it: `pauk versions link` (`version_link.py`) reconciles it with
current graph data and review decisions, and `GRAPH_OWNED_RELATIONSHIPS` in `extract.py` keeps `pauk admin
prune` from reading its absence in the prepared rows as staleness; see
[pipeline/version-candidates.md](pipeline/version-candidates.md).
`Publication.venue_type` is the OpenAlex source type of the primary venue
(`journal`, `conference`, `repository`, ...). `cited_by_count` and
`counts_by_year` are the OpenAlex citation metrics observed at ingest; their
change alone is not a source-record change and does not reset enrichment.

For links extracted with line-break alternatives, `MENTIONS_LINK` also
stores `url_ambiguous`, `candidate_urls` (a flat list of strings) and
`availability`. An ambiguous occurrence does not confirm an authored
repository: the edge's `is_relevant` stays `null` and it does not create
`IMPLEMENTS`. The original break fragment stays in the prepared data.

`MENTIONS_LINK` records the bare fact that a link is present and is created
for `is_relevant` of `true`, `false` and `null`. `IMPLEMENTS` has stronger
semantics: the repository is a confirmed authored result of the publication,
so it is built only from `Repository.publication_ids`, which holds the links
with `is_relevant=true`.

`CONTRIBUTED_TO` is built by the `github_match` stage: a confirmed account is
the same person, so the account's repositories become their work. `role` is
`owner` if the account owns the repository, otherwise `contributor`. The edge
is created only to a repository present in the prepared `repositories`
collection: the social graph walks uncited repositories too but does not
store them, and a relationship cannot point at a missing node.

`Person.email` and `Person.emails` are published to the graph. Profile fields
`login`, `name`, `html_url`, `description`, `location`, `company` and `type`
are published from `GitHubProfile`. Matcher evidence `GitHubProfile.emails`,
`commit_names` and `repos` stays in Mongo and the `github_matches.jsonl`
journal; it is not in the profile's graph-property whitelist.

An explicit `github` or `email` withdrawal in `Person.github_match.cleared_fields`
is published as a null property update. This removes the old graph value even
after Mongo has unset the field. Unmarked missing or null values remain unknown
source data and do not erase graph properties. The withdrawal markers stay in Mongo.
`cleared_contributions` removes only the named generated `CONTRIBUTED_TO` edges.
After folds, GitHub field updates and withdrawals target the surviving ids;
independent source values and manual relationship claims remain protected.

A person always has the single label `:Person`; `is_itmo` is a boolean
property used by existing consumers. A membership result based on complete
source evidence may update it in either direction. Legacy or incomplete
records cannot lower a previously true value. Source evidence is retained
through person folds so a later split can restore the original owners.
The graph also records source coverage and observation times. A partial or
older import cannot withdraw a newer claim. Existing graph rows without this
provenance need a full source re-evaluation before their historical membership
can be corrected safely.

`membership_owner_sources` is serialized as JSON alongside source coverage.
Before clearing membership, the graph checks the complete owner inventory
against observations and the live cluster. A partial import, missing owner,
or older contradictory observation cannot clear the cluster's flag. Folding
preserves the inventories; splitting restores them with their original owners.

After a complete reassessment sets a person's current-policy status to
`unsupported / false`, publishing also removes the ITMO ROR from that person's
`AUTHORED` summaries, including edges previously aggregated by a merge. Unknown
ROR lists stay unknown, other institutions remain untouched, and contact-author
information is preserved. Partial or supported person imports still union edge
RORs to avoid discarding another owner's evidence. These edge summaries are not
a general source-version ledger: retracting a particular institution on one
work while other work still supports membership requires source-specific data;
membership itself is decided from the person's evidence and coverage.

The department hierarchy is recursive: each `Department` is `PART_OF` at most
one parent, either another `Department` (`parent_id`) or a root
`Organization` (`organization_id`); the model rejects a department that sets
both. A chain such as department, faculty,
megafaculty, organization is therefore a chain of edges of one type.

## `extract.py`: declarative registry

`NODE_REGISTRY: dict[str, NodeSpec]` has one recipe per prepared row type. A
`NodeSpec` carries a whitelist of simple properties (`prop_fields`; anything
not listed does not reach the node, which keeps stray fields such as debug
values out) and a list of `RelSpec`: which row fields are really hidden
relationships. A `RelSpec` can describe:

- a **scalar field** (`scalar=True`): one value, not a list
  (`Repository.owner_login` to `OWNED_BY`);
- a **list of bare ids** (`tgt_id_field=None`), for example `department_ids`;
- a **list of objects with relationship properties**: `authored` to
  `AUTHORED`, with `prop_fields=("position", "affiliation", ...)`;
- a **discriminated field** (`guard`): `mentions_links` / `repo_links` lead
  either to `Repository` or to `LinkCandidate`, told apart by `target_kind`;
  these are two `RelSpec`s on one data field, each with its own `guard`.

`extract_node` and `extract_relationships` are pure `dict -> dict` functions
that never touch the network, so they are tested without a live Neo4j
(`tests/unit/test_graph_extract.py`).

Neo4j cannot store nested maps or lists of maps (`funding`, `versions`,
`identifiers`, `source_records`, `affiliations`, `counts_by_year`) as node properties, so `extract_node`
serializes them to JSON text (`JSON_TEXT_FIELDS`).

Publication nodes also carry native string arrays `sources`/`source_keys`.
`openalex_url` and `versions` remain during the compatibility release. The
admin editor treats identity and provenance properties as read-only; they
must enter through the raw/adapter pipeline.

## `jsonl_loader.py`: load order

Hard rule: **all** nodes are loaded first, then **all** relationships. If a
relationship refers to a node that does not exist, it is simply not created
(a warning with the exact count goes to the log). A placeholder node is never
created; that is deliberate.

`extract_repo_links()` resolves citations against repositories in the current
batch and those already published by other groups. It prefers a current URL
over an old citation or merged ID. A match gives `MENTIONS_LINK` to the
`Repository`. An unknown URL becomes a `LinkCandidate`. If historical
aliases match multiple repositories, publishing keeps the existing edges
until the URL can be resolved.
`Publication.mentions_links` remains a legacy fallback, but is not used when
a complete result from successful `code_links` is available.

A `repositories` row whose `repositories` stage ended as `failed` is skipped:
the `name`/`url` stub from an unsuccessful GitHub API request is not loaded
until a retry succeeds, and the link to it stays a `LinkCandidate`.

Publishing resolves `MENTIONS_LINK` and `IMPLEMENTS` using each citation's
GitHub ID. Folded publication versions can cite the same address with
different GitHub IDs and retain both links. For older citations, publishing can recover the ID from an existing
`MENTIONS_LINK` or `IMPLEMENTS`. If a reused address still has multiple possible identities,
publishing and pruning preserve existing edges.
`promote_link_candidates_batch` moves that
publication's earlier `LinkCandidate` edge to the `Repository`, keeping its
properties. The candidate is deleted once no edges reference it.
Publishing commits moves in dependency order so each URL is free before its
next occupant takes it, including across groups. Cycles and blocked moves
keep their published URLs.
`fetch_merged_id_map` runs for each label: if this publish brought
an id that graph dedup had already folded into another node, it is folded
again immediately, without waiting for the next `pauk dedup graph`.
Folding runs after relationship upserts: deleting an alias earlier would
prevent `MATCH` from creating a relationship from the current batch.

Person alias conflicts found by publish or graph dedup are recorded in the
admin review queue as `merge_alias_conflict`, with the affected component and
its alias edges. Conflicting targets and cycles still stop the operation;
the loader does not select a survivor or silently discard the conflicting
data. Existing alias corruption needs repair before retrying. A review answer
alone does not rewrite historical `merged_ids`.

`sync_mentions_links_batch` removes stale `MENTIONS_LINK` edges after
completed extraction with an explicit `RepoLink.links` list, including an
explicit empty list. When an assessment is in progress or its saved key no
longer matches, the previous
verdicts and contexts stay in the graph and cleanup waits. Alias
results are combined; an incomplete alias blocks cleanup of the folded
publication. Manual claims (`graph_overrides.op=link`) are preserved; cleanup
does not delete nodes. Deletions are audited.

On publish, `RepoLink.revoked_pdf_ids` identifies occurrences to remove
from the surviving publication's mention edges even if another PDF timed
out. If an older group's snapshot still supplies an occurrence from that
approved PDF, the loader checks the sibling withdrawal and the active
editorial decision before creating the edge. Evidence from other PDFs and
manual claims continues to support the edge.

After loading and alias folding, `sync_implements_relationships_batch`
reconciles existing `IMPLEMENTS` edges with the publication's full set of
confirmed repositories. Stale edges are removed only when every publication
version represented by the surviving node has a `link_relevance` result of
`completed` or `completed_empty`. A saved key, when present, must match the
title and link row being published. Pending, failed
or mismatched assessments preserve the last published code fields and
block automatic `IMPLEMENTS` upserts. Manual `IMPLEMENTS` claims (`graph_overrides.op=link`)
are protected from cleanup, including after publication or repository ids
are folded. A claim neither recreates an absent edge nor expands the cleanup
scope. Curated imports and untracked legacy claims recorded in MongoDB are
also protected, including when their repository belongs to another group.
Cross-group automatic claims are preserved when the current assessment confirms
the repository URL or an alias. An already rejected automatic claim is skipped
even if the repositories stage has yet to refresh its record.
Manual deletions apply to the recorded and surviving pairs when IDs are folded.

Classified mention occurrences carry their own relevance verdict through
publication and repository folds. When a withdrawn PDF supplied the last
positive evidence for a publication-repository pair, one transaction
removes its occurrences and the automatic `IMPLEMENTS` edge and updates
`has_code` and `code_url` on the surviving publication. Independent
positive evidence and manual claims keep their repository confirmed.
For legacy mentions with several occurrences and only one edge-level
verdict, that verdict cannot identify which source confirmed the link.

## `client.py`: talking to Neo4j

Batched `UNWIND ... MERGE`, in chunks of `CHUNK_SIZE = 2000`.
`upsert_relationships_batch` returns the number of source/target pairs that
actually matched. The Neo4j counter `relationships_created` is no good for
this: it stays `0` when `MERGE` finds an existing relationship (a rerun),
which is normal, not an error.

`Neo4jClient.__init__` does not create constraints. That is a separate
explicit step, `schema.create_constraints()`, before the first data run. An
empty password raises a clear `ValueError` instead of a late authentication
error from the driver.

`_fold_nodes_batch` is the shared duplicate-folding mechanism (used by
`merge_person_nodes_batch`, `merge_publication_nodes_batch` and
`merge_repository_nodes_batch`, called from `pauk/graph/dedup.py`). It moves
all outgoing and incoming relationships from the duplicate to the canonical
node (an existing relationship of the canonical node wins; the duplicate's
properties only fill gaps: `SET new += properties(old); SET new += keep`).
When two `MENTIONS_LINK` edges converge, the graph keeps the distinct
occurrences from both edges. Each occurrence keeps its PDF ID, page, context,
source and reference label together. Withdrawing one version's PDF therefore
leaves the evidence from other versions on the surviving edge.

Node fields go through Python logic in `_merge_duplicate_properties` (lists
are unioned preserving order, booleans OR-ed, JSON lists unpacked, unioned and
repacked), then the duplicate is `DETACH DELETE`d. An edge between the
duplicate and the canonical node (an `IS_VERSION` between the two halves of a
fold) is not moved: it would become a loop, so it goes with the duplicate.
Node properties cannot be
merged directly in Cypher with the same trick: it would briefly set
`canonical.id` to the duplicate's id while the duplicate still exists, and
fail on the uniqueness constraint.

## `audit.py`: change log

`AuditedNeo4jClient` is a transparent wrapper around `Neo4jClient`. It
intercepts only mutating methods (`upsert_*_batch`, `merge_*_batch`,
`delete_*_batch`, `revoke_mention_pdfs_batch`, `sync_mentions_links_batch`, `sync_implements_relationships_batch`,
`promote_link_candidates_batch`); everything else (`fetch_*`, `close`, access
to `driver`) goes to the wrapped client through `__getattr__`. For each
intercepted call it takes a snapshot of the affected nodes and relationships
**before**, makes the call, takes a snapshot **after**, diffs the fields and
writes to an `AuditSink`. If the wrapped call raises, nothing is logged:
the audit never claims a change that did not happen.

The actor (who) and source (from where) come from `contextvars`, not from an
argument: `actor_context("user:...", source="admin-ui")`. The loader and any
CRUD code do not have to pass the actor through every signature; one `with`
around the calling code is enough.

Batches of `diff_threshold` (default 50) rows or more write one coarse
`bulk_write` entry (a count only) with no per-field diff: diffing every node
of a two-thousand-row ETL chunk would double the number of queries for almost
no audit value. Smaller batches get a full `AuditEntry` per row with `diff:
dict[field, (before, after)]`. `created_at` and `updated_at`
(`TECHNICAL_DIFF_FIELDS`) are excluded from the diff in all three branches
(`created`, `updated`, `deleted`).

There are two sinks, used together (`MultiAuditSink`, assembled by
`build_audit_sink`):

- `JSONLAuditSink`: append-only JSONL, `audit.jsonl` in `audit_dir`
  (`{timestamp, actor, source, operation, entity_type, entity_id,
  change_kind, diff}` per line). It stays because it is easy to grep from a
  shell. Without a Mongo database, only this sink is used.
- `MongoAuditSink`: the `audit` collection, indexed by `(entity_type,
  entity_id, timestamp)` and `(actor, timestamp)`. A file cannot do what the
  panel's change feed needs: filtering and pagination. Values BSON cannot
  accept (the driver returns its own types such as `neo4j.time.DateTime`) are
  stored as text, since the audit must never be what crashes a write.

`audited_client(config, db)` is how the graph should be opened wherever it is
modified. `publish graph` and `dedup graph` open it this way.

One gap remains: an audit entry is written *after* the Neo4j transaction
commits, as a separate step, so a crash in that narrow window leaves a graph
change with no entry. Closing it fully would require writing the audit in the
same transaction as the data (a possible `Neo4jAuditSink` writing `:AuditEvent`
nodes in the same `execute_write`; it does not exist).

## `mutations.py`: manual graph edits

Everything that changes the graph outside the pipeline goes through this
module: the `pauk admin` commands and the panel's routes. Callers keep only
argument parsing and `actor_context`; what counts as a valid edit is defined
here and nowhere else.

`normalize_fields` also handles `Publication.code_url`: a single URL or list
becomes JSON text. Node mutations and saved overrides use the same conversion;
form comparisons use it before deciding which fields changed.
List fields are derived from the existing model annotations. String lists
accept one element or JSON; structured lists accept one JSON object or a list.
`as_stored` uses the loader's `JSON_TEXT_FIELDS` to serialize nested values.
`field_values_equal` ignores JSON formatting and object-key order, so these
alone do not create edits or source disagreements.
Rollback and undo use `from_snapshot=True` to preserve legacy values.
Saved decisions are normalized where possible and retain legacy values otherwise.
The field whitelist, audit and version checks still apply; new input remains validated.
Unchanged legacy fields that fail validation do not block editing other fields.
`persist_decision` is shared by the panel and CLI: a confirmed write failure
compensates the graph mutation, while an uncertain commit does not trigger rollback.
Withdrawal can require the decision's write token, rejecting changes made since
the form was rendered. `apply_overrides(document_id=...)` limits an undo to its target.

Why a separate layer instead of calling `Neo4jClient` from a handler:

- **Labels and relationship types reach Cypher by interpolation.** They are
  identifiers and cannot be passed as parameters; `client.py` builds
  `f"MERGE (n:{label} ...)"` as a string. While the source of those strings
  is our own literals, that is fine; once the source is an HTTP request,
  the lack of a whitelist becomes an injection. The whitelists (`NODE_FIELDS`,
  `NODE_SNAPSHOT_FIELDS`, `RELATIONSHIPS`) are derived from
  `extract.py::NODE_REGISTRY` rather than rewritten beside it. `NODE_FIELDS`
  contains only properties an operator may edit. `NODE_SNAPSHOT_FIELDS`
  additionally contains pipeline-owned identity and provenance properties,
  so deleting and restoring a node preserves them without making them
  manually editable. A field the loader does not publish cannot be set by
  hand or restored from an untrusted snapshot.
- **The same rules for all callers.** A CLI and a web form, each with its own
  validation, would drift apart.
- **Concurrent editors.** `update_node` accepts the `updated_at` the editor
  saw when opening the record and rejects the write if the node has changed
  since. `update_node_properties` takes a write lock before reading that
  version and keeps comparison and update in one Neo4j transaction. It uses
  `MATCH`, so a concurrently deleted node cannot be recreated by an edit.
  Before/after images for auditing come from that same transaction. The
  temporary lock property is removed before reading the node's properties;
  it never appears in committed data. This follows Neo4j's documented
  [write-lock pattern](https://neo4j.com/docs/operations-manual/current/database-internals/concurrent-data-access/#_lost_updates).

Service fields (`id`, `created_at`, `updated_at`) cannot be edited: `client.py`
sets them itself, and they are excluded from the editable list, otherwise
`pauk admin schema` would promise a field every write rejects.
Manual updates advance `updated_at` even if the clock has not moved past its
previous value, so two saves cannot accidentally reuse the same version.

For cascade-delete compensation, `snapshot_relationships` reads all incident
edges before deletion and converts them to `create_relationship` arguments.
The target key comes from each relationship's specification: `CONTRIBUTED_TO`
uses a repository's `id`, while `MENTIONS_LINK` uses its `url`. Edge properties
are preserved except DB-owned timestamps. The panel keeps this snapshot in
memory and restores the node before reconnecting its edges if Mongo fails.

New `Publication` nodes cannot be created in the graph editor: they must enter
through raw data, an adapter and identity resolution. Restoration is a separate
operation and remains available for a publication deleted in the editor; it
recreates the node from the audited tombstone rather than inventing identity or
provenance.

`merge_nodes` appends `merged_ids` to the canonical node **before** folding:
without that, `fetch_merged_id_map` cannot hold the duplicate down, and the
next publish would create it again. The operation is irreversible: the
duplicate is deleted with its relationships, and the audit diff covers node
properties only, so there is nothing to restore the edges from. The CLI
therefore asks for confirmation.

The graph fold itself also records each removed ID and inherited aliases, so
direct callers retain provenance even without a prepared canonical row.

## `overrides.py`: edits that survive publishing

Neo4j is a display copy, not the source of truth: `publish graph` pours the
prepared documents into it with `MERGE ... ON MATCH SET n += row.properties`.
A field corrected by hand and also written by the pipeline is overwritten on
the next publish, and a node deleted by hand comes back because `MERGE`
creates it again.

Publishing normally adds and updates records. Exceptions are the
`MENTIONS_LINK`/`IMPLEMENTS` synchronization after successful stages, explicit PDF withdrawals,
duplicate folding and reapplication of manual deletions. Mongo cleans itself
(a row no group claims is deleted), so `pauk admin prune` ([cli.md](cli.md))
reconciles the rest of the display copy with the source as a separate,
on-demand step. It preserves citation edges and their endpoints while the
assessment is pending or the repository is ambiguous. Explicit deletions
still apply.

So a manual edit is stored as a **decision**, not only as a value in the
graph: one document per target in the `graph_overrides` collection, and the
decisions are reapplied after every publish and every graph dedup.

| Field | Meaning |
|---|---|
| `_id` | `node:<Label>:<id>`, deterministic, so editing the same node updates one document |
| `op` | `set`, `delete`, or `create` (a claim on a hand-made record) |
| `fields` | what to set; **merged** with what is already stored, not replacing it |
| `created` | the record was created by hand; unlike `op`, a delete does not overwrite it, and restoring uses it to bring the claim back |
| `auto_value` | what the field held before the first edit, for the conflicts screen |
| `snapshot` | for a deletion, every restorable field the node carried, including read-only identity and provenance, so restoring does not depend on the audit feed |
| `active` | cleared on undo; the document stays so the panel can show that an edit existed |
| `write_id` | unique token for a complete decision change; detects concurrent writes and confirms a commit after a lost reply |
| `graph_version` | latest graph edit represented in the decision; orders actor and note |
| `field_versions` | latest graph version for each manually edited field |
| `auto_value_versions` | earliest graph version for each versioned original value; absent for legacy originals |
| `generation` | changes on creation, deletion and undo; rejects pending field writes from a previous decision state |

Decision fields, the first `auto_value`, operation, claim marker and metadata
are saved together by `find_one_and_update`, which also returns the stored
document. `_write_decision` checks the previous `write_id`; a concurrent
change causes a fresh read and retry rather than overwriting its decision.
`MAX_DECISION_WRITE_ATTEMPTS` caps contention at five total attempts,
including the first. Exhaustion reports a conflict, not a database outage.
Network errors are verified separately rather than retried by this loop.
Legacy documents gain a token on their next change. Publication updates to
`source_value` remain separate and are not replaced by the decision write.

The panel and CLI read `override_generation` before updating a node, then pass
it and the returned `updated_at` into `record_override`. `_field_updates`
merges each field independently: newest graph version for the value, oldest
for its original. Versions are UTC ISO strings retaining nanoseconds, so
Mongo delivery order and timestamp truncation cannot reverse successive
edits. A Mongo conflict rebuilds the merge from the current decision.

The generation defaults to zero on legacy documents. Lifecycle changes advance
it and clear version markers; a pending edit with the previous generation is
refused. Editing after an inactive decision starts fresh fields, originals and
source values instead of reviving cancelled fields. Legacy originals without
versions remain trusted; their timestamps cannot be reconstructed. Calls
without graph metadata retain the existing arrival-order behavior.

Applying (`apply_overrides`) must be idempotent: the value is compared with
what is already in the graph and no write is made if they match. Otherwise
every publish would rewrite the overrides and stamp audit entries for
changes that never happened.

`op: "delete"` also works as a tombstone: `load.py::_drop_tombstoned` drops
such rows **before** loading. If filtering happened afterwards, `MERGE` would
create the node and reapplying would delete it, so the state would be right
while every run showed a create and a delete nobody made.

Call sites: right when an edit is saved (`pauk admin node set`), at the end
of `publish graph`, at the end of `dedup graph`, and manually with
`pauk admin overrides apply`.

**Claims.** `op: "create"` on a node and `op: "link"` on an edge are not
instructions but claims: the record or link was added by a person. There is
nothing to reapply for a link, but its claim protects manual `MENTIONS_LINK`
and `IMPLEMENTS` edges from synchronization. Without a claim, `pauk admin
prune` cannot tell a hand-made record from something the pipeline once
created and stopped asserting. `apply_overrides` skips claims on links; for
a claim on a node it reapplies the fields, which are values a person chose.
Editing a field of a hand-made record keeps it a claim (`op` is not
overwritten with `set`); otherwise undoing the edit would drop the claim and
the next reconciliation would delete the record.

`IS_VERSION` has an explicit existence owner: `versions link` also enumerates
active LINK-only pairs and can recreate their unconfirmed edges. Version
relationship overrides preserve `manual_exists`/`manual_direction` through a
DELETE, and undo restores the LINK claim even for a bare edge with no snapshot
properties. This does not preserve old automatic confirmation: latest human
answers and acceptance policy derive status independently. Legacy DELETE alone
is not proof of manual origin. Other relationship claims keep the existing
protect-only behavior.

**Relationships.** Deleting an edge is recorded as an instruction (`kind:
"rel"`, `op: "delete"`): a deleted edge would be recreated by `MERGE` from the
same prepared row, so `load_prepared_rows` accepts a set
`dropped_relationships` and discards those pairs before loading, for the same
reason as node tombstones. The decision key is the five-tuple `(source label,
type, target label, source id, target id)`, where the target id is in the form
the loader looks it up by: `url` for a repository, `login` for a GitHub
profile.

The panel also saves the deleted relationship's properties in `snapshot`.
For non-version relationships, compensation after a Mongo write failure and
the later undo button pass them back to `create_relationship`. Version undo
instead commits a durable repair obligation and derives current status; it
never treats snapshot confirmation fields as authority. `created_at` and
`updated_at` are excluded:
the graph assigns new timestamps on recreation. Legacy decisions without a
snapshot restore a bare edge until publishing supplies its properties again.

Order in the CLI matters: the edit goes to the graph first and only then is
recorded as a decision. Otherwise a rejected edit (version conflict or
validation) would leave a decision that the next publish silently applies,
doing exactly what the person was just refused.

## `csv_loader.py`

A parallel path for a shared CSV format (`id/labels/properties`), kept in
reserve. No pipeline stage produces such a CSV today, so there is nothing to
load with it, but the code works.

## `dedup.py`: graph-wide dedup

See [pipeline/dedup.md](pipeline/dedup.md), which also covers in-group dedup.
The merge rules are shared; only the source of rows (Cypher instead of
MongoDB) and the place where the result is written differ.

## `load.py`

The entry point of `pauk publish graph`: `load_jsonl_group(config, mongo_db,
group)` reads the group's prepared collections from MongoDB
(`PreparedStore.read_rows`) and passes the rows to
`jsonl_loader.load_prepared_rows` (a shared function that does not care where
rows come from). Separately, `uv run python -m pauk.graph.load --dir
<folder>` runs a standalone tool for an external CSV export, with no MongoDB,
using `csv_loader.load_csv_dir`. Both paths create constraints, then load,
and close the connection in `finally`.
For GitHub changes, the Mongo publisher also reads related person aliases and
repository dependencies across groups. These reads do not change group membership.
Publishing holds the `github_match` resource alongside the graph lock so it cannot
read a partially saved account handoff.

## `urls.py`

The one function outside `graph/`, `storage/` and `pipeline/` used by both
the pipeline and the graph layer: `normalize_repo_url()`, the comparison key
for repository URLs (HTTP/HTTPS, case, `www.`, trailing slash and `.git` are cosmetic;
without normalization the same repository would split into a `Repository` and
a `LinkCandidate`).
