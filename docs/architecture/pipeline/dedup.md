# `dedup` stage (and `pauk dedup graph`)

**What this covers:** the rules for merging duplicate persons, publications and
repositories, and how dedup within a group differs from dedup across the whole
graph.

**Files involved:** `pauk/pipeline/stages/dedup.py`, `pauk/graph/dedup.py`,
`pauk/pipeline/publication_components.py`.

Collapses prepared-layer records that describe the same real entity: a person,
a publication or a repository. It runs after every stage that loads anything,
since it works on their output. Only the stages that need already-folded
records come after it in `ALL_STAGES`: `github_match` and `author_names`.

Two levels share the logic but differ in where rows come from:

| | `pipeline/stages/dedup.py` | `graph/dedup.py` |
|---|---|---|
| Command | part of `pauk enrich` / `pauk run` | `pauk dedup graph`, separate |
| Sees | one group | the whole Neo4j graph, all published groups |
| Row source | MongoDB (prepared, own group) | Cypher queries on the graph |
| Writes to | MongoDB + journal in `data/audit/<group>/` | Neo4j + journal in `data/cache/` |
| Why separate | catches duplicates within one collection run | catches duplicates whose records came from **different** runs and never met in one group |

The merge rules (`plan_person_merges`, the ranking of publications and
repositories) are shared: `graph/dedup.py` imports them from
`pipeline/stages/dedup.py` rather than duplicating them.

## Persons

Both passes send proposed automatic matches to review if an external author
has no OpenAlex ID, no saved profile or a failed refresh. A successful lookup
with no ORCID counts as checked. Both passes read the same latest author
profiles across groups. Graph dedup also holds published external authors
with missing profiles if their prepared records are no longer available.
If a later run merges the pair, its unanswered question leaves the queue.
Manual matches still go through the component conflict checks.

The rule-based planner (`plan_person_merges`, the fallback when the resolver
below is disabled) uses four sources of evidence for a match:

1. **ORCID**: two persons with the same ORCID are one person. Different ORCIDs
   are explicit evidence to the contrary: the pair is never merged and does not
   even enter the journal (there is nothing to report).
2. **Name variant**: one person's display name is among the other's
   `name_variants`, both are ITMO, and they share at least one coauthor.
3. **Identical full name plus corroboration**: both are ITMO, the name has
   several tokens, it is not given as initials, and at least one of these
   holds: a shared coauthor, a shared department, a shared research field
   (`Publication.fields`).
4. **Staff record**: both are ITMO and their names resolve to the same row of
   the official ITMO staff catalog. One row is one employee, so this bridges
   spellings the other rules cannot.

**A name is evidence, not proof.** Transliteration collapses distinct Russian
names into one Latin string, and common surnames (Smirnov, Novikov, Ivanov)
collide inside one university's author pool. An audit of name-only merging
found a real case: "I. V. Smirnov", a reviewer on medical anthropology, merged
with "I. V. Smirnov" the chemist. An explicitly different identity field
(ORCID, GitHub login, Google Scholar id, staff record) keeps a pair
apart for good, even if everything else matches. Pairs with weak evidence (a
variant without a shared coauthor, a namesake outside ITMO, a single-token
name, an identical name with no corroboration) are never merged automatically.
They go into the journal with a reason and stay separate until someone confirms
them by hand.

Different email addresses are not an identity conflict: one person may have
several addresses over time. A shared address also does not establish a match
by itself. This applies to both pair decisions and conflict checks on a
proposed merge group.
When contact addresses are disjoint and the only corroboration is a shared
department or broad field, the pair is held for review. A matching trusted
identifier or independent coauthor evidence can still support merging.
Both paths use the primary `email` and additional `emails` together.
They resolve raw OpenAlex ORCID references through the person's external
identifiers. An explicitly empty raw reference clears a stale card value.
Independent coauthor evidence excludes shared works after resolving valid
normalized DOIs, recorded publication folds and confirmed version links.
A preprint and its final article remain separate nodes. A collaborator listed
on both versions supplies no independent evidence. For source-neutral data,
coauthorship requires both people to appear in the same source record. The graph pass uses
`IS_VERSION` edges with status `same`; the prepared pass uses confirmed review
answers and respects active manual edge deletions.
Publication and person passes share DOI normalization, including a trailing
slash. The prepared person pass looks up authored publications across groups
in batches, including merged IDs, without expanding the set of people to merge.
Conflicting or cyclic publication aliases fail before person merges; titles
alone do not establish work identity for this check.
An uncorroborated third record with no address cannot bridge two such
records into one merge group. If a larger group remains ambiguous, directly
verified ORCID, staff or manual subgroups are retained for merging.

**Candidate generation.** Surname-aware blocking handles token order,
transliteration and compound names. Given names and initials alone are not
blocking keys. Matching ORCID and staff IDs are independent channels.
Ambiguous name matches require additional context; bucket size is not silently
truncated.

**Group conflict.** Identity-compatible subgroups may merge, but ambiguous
bridges remain in review. Explicit operator separations and conflicting identity
fields cannot be bypassed through a third person.

### Confidence-based resolver

Both the prepared-data stage and graph dedup use the same resolver by default:

`pipeline/person_role_features.py` defines the fitted features;
`graph/person_resolution_single.py` defines the single-judge contract.
`pipeline/person_resolution_planner.py` builds the plan, while
`pipeline/person_resolution.py` handles model calls and caching.

```mermaid
flowchart LR
    A[56 role-aware features] --> B[LogReg]
    B -->|p below 0.13| C[Separate]
    B -->|p at least 0.94| D[Merge safety checks]
    B -->|otherwise| E[One full-context Qwen request]
    E -->|merge| D
    E -->|separate| C
    E -->|review or unavailable| F[Admin review]
    D -->|supported| G[Merge plan]
    D -->|ambiguous| F
```

`graph/artifacts/person_resolution_logreg.pkl` contains the fitted scaler,
coefficients and frozen surname frequencies for the `roles_v3_raw56` contract.
The feature schema is validated before inference. Training used 388 annotated
pairs and 360 synthetic training examples. Replace the trusted data-only pickle
through `PAUK_PERSON_RESOLUTION_LOGREG_MODEL_PATH`; code and feature contract
must match the artifact.

Offline reproduction uses `scripts/person_resolution_model.py`. Supply JSON
with `surname_counts` and `rows` containing `evidence` (PairEvidence fields),
binary `label`, and `origin` (`annotated` or `synthetic`). Run
`python scripts/person_resolution_model.py dataset.json --report replay.json`
to replay an artifact, or add `--fit-output candidate.pkl` to fit a new file
with scikit-learn installed. Fitting uses the production features, StandardScaler
and liblinear LogReg (`C=0.03`, equal class weights, seed 20260921). Inputs and
artifacts are hashed; existing output files are not overwritten. Synthetic rows
are training-only. Replay is not an independent accuracy estimate and does not
call Qwen. Production artifacts and thresholds are never replaced automatically.

The features combine role-aligned surname/given-name compatibility, token and
transliteration similarity, identifiers, catalog status, publications,
collaborators and institutional context. The single Qwen request includes
both researcher contexts and computed name facts, without the LogReg score or
a previous model verdict. It returns `merge`, `separate` or `review`.

For unresolved pairs, the request also includes bounded publication evidence:
DOI, title, year, stored author positions and affiliations, plus the specific
works linking up to three shared collaborators to each side outside the pair's
shared-work set.
Prepared-data and graph runs use their own stored authorships; missing source
fields remain missing, and the payload marks source ownership and publication
version families as unverified. These details inform the judge but do not
create an automatic merge rule. The extra evidence is assembled only for
pairs routed to the model, with no database query per pair.
Grouped documents retain their source record IDs and each stored authorship's
original publication ID. Years from different source records remain separate:
each person's observed year range uses their own authored record IDs. After a
publication fold, version-ledger authors identify the source records for each
person; an empty ledger is not filled from the merged author union.
Conflicting historical records cannot supply a year and an author from different
versions; their provenance remains unknown and is flagged in the model context.
Documents expose source years and conflict flags instead of assigning the first
record's year to both people.
Missing historical years remain unknown. Graph reads include the stored
publication version ledger in both rule-only and model passes. The graph loads
publication metadata once per work in a bulk query; person and
authorship rows carry work IDs and relationship data, without repeating the
publication ledger. The same bulk result supplies research fields.
Both paths read source records by schema. V2 uses provider-scoped
`source_records` for historical DOIs, authors and years, even when the internal
publication ID differs from the external ID. In legacy data only the
publication's own ID or a recorded merged ID can contribute a historical DOI.
Live source records take precedence over copied ledger entries, and conflicting
historical candidates cannot establish a DOI match. Malformed ledger entries
without a source ID are omitted. Invalid optional metadata does
not discard a valid historical DOI or source author ID. Individual version
authors without a valid ID are filtered independently:
an invalid author entry does not remove other confirmed authors of that version.
Invalid author positions
become unknown and malformed affiliation years are omitted with a warning.
This does not rewrite the stored graph data.

Role alignment prefers explicit and primary readings over alphabetical order.
Unresolved reversed names use the more frequent surname interpretation; missing
surname frequencies provide no rarity evidence. Identical or reordered full names
without shared publications or collaborators require Qwen even above the local
merge threshold, unless a matching trusted identifier establishes identity.
Shared publications without independent small-team collaborators likewise require
Qwen instead of a local high-score merge. A shared work, its coauthors and its
topic labels are not independent confirmations; the prompt requests review when
compatible names have no support beyond that shared source.

Matching identifiers with incompatible primary names require review. Initials-only
matches without independent small-team collaborators also require review unless
a matching trusted identifier supports them. These checks apply to both local
and Qwen merge proposals. Missing evidence alone is not a separation rule.

Settings: `PAUK_PERSON_RESOLUTION_ENABLED`,
`PAUK_PERSON_RESOLUTION_MODEL`, `PAUK_PERSON_RESOLUTION_LOGREG_MODEL_PATH`,
`PAUK_PERSON_RESOLUTION_CONCURRENCY`, `PAUK_PERSON_RESOLUTION_SEPARATE_BELOW`,
`PAUK_PERSON_RESOLUTION_MERGE_FROM`, `PAUK_PERSON_RESOLUTION_PROVIDER` and
`PAUK_PERSON_RESOLUTION_BATCH_SIZE`. The model default is in
`pauk/settings.py`, the threshold defaults are in
`pauk/person_resolution_defaults.py`. Qwen confidence is descriptive; it is
not an additional merge threshold. Missing/invalid responses go to review.
Compact prompt features use the same configured artifact's surname counts as
LogReg. Complete short Latin surnames such as Yi/Ji are preserved for blocking
without changing the fitted feature normalization. Explicit conflicting ORCID
or staff IDs take precedence over the multiple-person-name review guard.
Cache keys include the model, prompt and evidence, but not the transient pair
number. Retries are reserved for failed or invalid responses.

Person resolution inherits `PAUK_LLM_PROVIDER` (Cloud.ru by default).
`PAUK_PERSON_RESOLUTION_PROVIDER` overrides it for dedup: `cloudru[:<model>]`,
`openrouter`, or a subscription CLI (see `docs/full-run.md`). Cloud.ru uses
`PAUK_CLOUDRU_MODEL`; the existing `PAUK_PERSON_RESOLUTION_MODEL` selects the
OpenRouter model. Cloud.ru cache keys also include its endpoint; existing
OpenRouter cache keys remain valid.
`PAUK_CLOUDRU_PERSON_RESOLUTION_MAX_TOKENS` (default 8192) sets the Cloud.ru
completion budget per pair, including reasoning. It is sent as
`max_completion_tokens`; OpenRouter keeps its existing `max_tokens` budgets.
Length-truncated responses are rejected even if their JSON parses. Cached
responses explicitly marked as truncated are ignored; complete cached answers
remain reusable when the budget changes.
Cloud.ru dedup allows at least 180 seconds per pair for reasoning; a larger
`PAUK_REQUEST_TIMEOUT` is respected. Batch timeouts scale with batch size.

`PAUK_PERSON_RESOLUTION_MAX_PAIRS` limits uncached pairs per dedup run
(default 20,000), regardless of batch size. Above the limit, prepared and
graph dedup stop before sending any pairs to the model. The job error reports
the count and limit. Earlier publication and repository merges in MongoDB
persist. Cache-only runs and unavailable providers bypass the pair limit.
Missing HTTP credentials still raise a configuration error for uncached
work outside cache-only mode.

`PAUK_PERSON_RESOLUTION_BATCH_SIZE` (default 1) sends that many uncached pairs
in one request `{"pairs": [...]}` and expects `{"results": [...]}`. A pair
missing from the reply, repeated or invalid is asked again alone; a failed
batch request is retried once, then its pairs go to review. The batch call
and the records of the pairs it answered share a `batch_id` in the LLM log, and
the request timeout is multiplied by the batch size. The dedup report names the
model that decided, because the `qwen_*` routes keep their names on any provider.
The batch completion budget is the sum of its per-pair budgets. Batch answers are
cached under the batch prompt: batch mode reuses single answers, single mode
does not reuse batch answers. Keep 1 for production runs.

Held pairs are stored in `review_pairs` with their input route and model verdict
for the admin panel. Automatically separated pairs retire obsolete unanswered
questions. Existing operator decisions remain authoritative.

Merge journal rows retain model reason, confidence, input route and verdicts.
`merge_evidence` identifies the actual accepted pair decisions within the final
component, so a transitive fold is not presented as a direct model judgment.
Competing historical alias targets still fail validation before publication;
they must not be resolved by silently selecting one survivor. Publish and graph
dedup record the conflicting person component as a separate read-only alias
diagnostic in admin review, with its edges and the failing operation. Historical
aliases need repair before retrying; ordinary identity answers cannot dismiss or
repair this diagnostic.

Before prepared-person merges, complete source rows are preserved in
`person_merge_sources`. Failure to preserve any participant aborts before the
merge writes. Unmerge uses these durable copies when live rows were removed or
already aggregate the returning person. It restores the prepared rows before
changing the graph, gives exclusive `identity_keys` back to the returning
person and repairs `person_id` in publication source/version author ledgers.
The next normalize or publish therefore keeps the split instead of immediately
folding the person back into the survivor. Graph restoration keeps the folded
id on the survivor until the returning node, its edges and manual overrides
are restored; that final marker write makes an interrupted split resumable.

## Publications

One work can reach PAUK through several source records: a preprint and a
version of record, a dataset or software deposit, or a re-indexed duplicate.
Rows sharing a normalized DOI are merged automatically. Title matching is an
automatic rule only for legacy schema-v1 rows; schema-v2 rows with the same
title and a shared author are written to `review_pairs` and remain separate.
The source-neutral ledger is `source_records`; OpenAlex entries are also
dual-written to legacy `versions` for the transition release.
Records with different DOI values remain separate even when their titles are
similar; `pauk versions link` can relate them with `IS_VERSION`
([version-candidates.md](version-candidates.md)).

The representative of the surviving row: `article` > other types (including a
missing type) > `preprint`; on a tie, the newer date, then more authors, then
the id as the last tiebreaker.

**The version ledger (`versions`) is rebuilt from raw data, not from the
previous state** (`_refresh_version_ledger`). An entry written after a merge
would describe the merged state (the union of authors of all merged records)
instead of what that record carried. Only the raw `openalex_works` collection
remains a correct per-record source.

When publications merge, `Publication.code_url` is combined alongside
`versions` and `pdf_urls`. `RepoLink` rows are repointed to the survivor;
equal normalized URLs become one `CodeLink` whose occurrences are the
deduplicated union of all versions' `LinkOccurrence` entries. A preprint's
context therefore survives even when the journal record is canonical.
An automatic verdict is reused when it covers all merged occurrences and
agrees with any other verdict. Otherwise the combined `CodeLink` becomes
`pending` and `link_relevance` judges the evidence together. The last fully
calculated `code_url` and `Repository.publication_ids` are kept until the
retry succeeds, as they are on a transient LLM failure.

### Versions under their own DOI

Two records of one work with different DOIs stay separate publications,
whether the title is the same or edited (a preprint whose title was polished
for the journal, a translation into another language, a revision under its
own DOI). The heuristic search that relates them is a separate graph-level
command; see [version-candidates.md](version-candidates.md). Records the
older title rule had folded are taken apart by `pauk versions split`
(`pauk/graph/version_split.py`), preview-only unless `--apply` is given.
The old script delegates to the same command.

Publication planning in both dedup layers validates the combined historical
alias map before writes and keeps its terminal existing owner authoritative,
even if a resurrected alias now ranks higher by date/type. Ambiguous survivors
and cycles are errors. Eligible saved `publication_pair` SAME decisions also
join records whose current titles differ; distinct-DOI and DIFFERENT guards
apply to the whole proposed component, including transitive joins. Saved
refusals still veto folds through aliases. Neither kind is reinterpreted as a
`publication_version` answer. When the preferred record has no full text, a removed duplicate's
text is retained rather than inheriting a completed extraction state with no
text; its ID and PDF provenance remain in the ledger.

### Manual publication decisions

Manual publication answers are folded with their negative constraints. If
`A=B` and `B=C` but `A!=C`, the second positive edge is not allowed to create
an `A-B-C` component. After any person fold, both global `identity_keys` and
person ids embedded in publication source/version author ledgers are repointed
to the survivor.

## Repositories

The same `github_id` means the same repository even if the URLs have diverged
(rename or ownership transfer). For rows whose `github_id` is not known yet
(the `repositories` stage did not finish or failed), the fallback is a match on
the normalized `url`. A shared citation can also identify an old address.
When the same address connects distinct GitHub IDs, both repositories stay
separate. Any row without a GitHub ID in that component stays separate until
its identity is known. Every cited address is recorded in `cited_urls`.

## The journal: nothing is lost, nothing is trusted blindly

`dedup_candidates.jsonl` (in `data/audit/<group>/`) and
`dedup_candidates_graph.jsonl` (in `data/cache/`) record every decision. Applied
merges have status `merged` and the rule that justified them (for audit and a
possible rollback through `merged_ids`); deferred pairs and groups have status
`held` and their reasons. No heuristic stays invisible.

Held items also go to Mongo, into the question queue (`pauk/storage/review.py`,
collection `review_pairs`), where a person answers them in the admin panel.
Answers are read **before** the rules, by both call sites of
`plan_person_merges`: "same person" merges the pair with the rule `manual`,
"different" keeps it apart. The rules are still evaluated in full: if a pair
answered "different" would now pass by a rule, it is not merged but written as a
`disputed` row for a person to look at. An answer does not override the group
contradiction check: a group with two ORCIDs is rejected even if someone said
"same person". An answer is stored under ids that dedup may have already
folded, so answers are read through the `merged_ids` map (`folded_ids` for
rows, `fetch_merged_id_map` for the graph). `merge_rank` decides which of a
pair survives, one rule for dedup and for the panel.

## Graph dedup does not break published links

`Neo4jClient._fold_nodes_batch` moves all incoming and outgoing relationships
from the duplicate to the canonical node (an existing relationship of the
canonical node wins on conflict; the duplicate's properties only fill gaps) and
deletes the duplicate only after the move. `merged_ids` stays on the canonical
node. If a later `publish graph` from an **older** group tries to resurrect an
id already folded by graph dedup, `jsonl_loader.py` re-folds it at the end of
the load (`fetch_merged_id_map`) without waiting for the next
`pauk dedup graph`.
