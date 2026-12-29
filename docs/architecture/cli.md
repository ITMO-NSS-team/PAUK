# `pauk/cli.py`: commands

**What it covers:** reference for the `pauk ...` commands: what each does
and which flags it takes.

**Files:** `pauk/cli.py`, `pauk/admin/cli.py` (the `admin` subcommands),
`pauk/search/cli.py` (the `search` subcommands).

A single argparse parser, no typer or click. The entry point is `pauk` (see
`[project.scripts]` in `pyproject.toml`) or `uv run python -m pauk.cli`.

```
pauk [--verbose] <command> ...
```

`--verbose` turns on DEBUG for `pauk` modules and a redacted trace of HTTP
requests from `urllib3.connectionpool`: values of sensitive query parameters
(`api_key`, `token`, `password`, URL signatures) are replaced with
`[REDACTED]`. The Neo4j logger stays at WARNING so Cypher parameters never
reach the output. Known secrets are also stripped from other diagnostic
messages.

## `run` / `collect`

```
pauk run     [--source openalex] --id <id> | --ids-file <file> | --from <date> --to <date>  [--name <name>]
pauk collect [--source openalex] --id <id> | --ids-file <file> | --from <date> --to <date>  [--name <name>]
```

`run` is `collect`, `normalize` and `enrich` (all stages) in one call. It
does **not** include `publish graph`: loading into the shared Neo4j stays a
separate manual step (`PipelineRunner.run()`). `--work`, `--works-file` and
`--from` + `--to` are alternative ways to select works; `--name` overrides
the generated group name. `--work` and `--works-file` remain aliases for
`--id` and `--ids-file`. Collection is implemented only for OpenAlex in this
release; the selector names are source-neutral for future adapters.

Before collecting new works, `collect` repairs stored records whose author
list was cut off by the OpenAlex list endpoint limit
(`Collector.refetch_truncated()`, called inside every `collect`).

## `normalize`

```
pauk normalize --group <group> [--source openalex]
```

Parses the raw MongoDB collection (`raw`, filtered by `group`) into the
prepared collections through the adapter/identity/aggregate orchestrator.
Re-running an unchanged record is a no-op; a changed record resets dependent
enrichment centrally. Entities in
MongoDB are global: if the same work id already appeared in another group,
normalization sees its current state by id (`PreparedStore.get_models`), not
only what this group has accumulated. See [storage.md](storage.md).

## `enrich`

```
pauk enrich [stage] --group <group> [--input <id-file> --entity <entity>] [--force]
```

`stage` is the name of one stage (`persons`, `departments`, `arxiv_versions`,
`code_links`, `link_relevance`, `emails`, `repositories`, `repo_people`, `dedup`,
`github_match`, `author_names`; optionally `social_graph`) or `all` (the
default: the main stages in the order of `ALL_STAGES` in
`pipeline/stages/__init__.py`). `social_graph` is in `OPTIONAL_STAGES` and
runs only when named. `--group` is always required.

`--input` and `--entity` go together. `--input` narrows the run to specific
ids: a file with one id per line (the same format as `--works-file` for
`collect`). `--entity` names the prepared entity those ids belong to, one of
the keys of `PreparedStore.COLLECTIONS` (`publications`, `persons`,
`departments`, `organizations`, `repositories`, `github_profiles`,
`repo_links`).

`--force` reruns rows whose stage is already `COMPLETED`, `COMPLETED_EMPTY`
or `NOT_APPLICABLE`. Use it when the stage logic changed and rows already
marked complete must be recomputed.

### `--input` selection

`_selection_from_input(path, entity)` reads the file line by line (blank
lines skipped) and builds `PreparedSelection(entity, ids)`;
`EnrichmentStage.selected()` skips everything outside that set. The file can
live anywhere and come from anywhere (hand-written, exported by a query).

### Observe progress without a terminal

`run` and `enrich` record progress in the `cli_progress` MongoDB
collection even when stdout and stderr are redirected to a file. Each
invocation has its own `run_id` and document with `_id = "run:" + run_id`.
The `group` field identifies the group, so concurrent runs can be inspected
independently.

While a command such as `pauk enrich --group sample dedup >run.log 2>&1`
is running, open another terminal in the repository root with the same
`MONGO_URI` and `MONGO_DB` settings (or the same `.env` file).

List every run of the group without a recorded terminal outcome:

```sh
uv run python -c "import sys; from pprint import pprint; from pauk.settings import settings; from pauk.storage import get_mongo_client; client = get_mongo_client(settings); pprint(list(client[settings.mongo_db]['cli_progress'].find({'group': sys.argv[1], 'finished_at': None}).sort('run_id', 1))); client.close()" sample
```

Find the latest completed run by recorded finishing time:

```sh
uv run python -c 'import sys; from pprint import pprint; from pauk.settings import settings; from pauk.storage import get_mongo_client; client = get_mongo_client(settings); pprint(client[settings.mongo_db]["cli_progress"].find_one({"group": sys.argv[1], "finished_at": {"$ne": None}, "outcome": {"$in": ["done", "failed"]}}, sort=[("finished_at", -1), ("run_id", -1)])); client.close()' sample
```

Inspect one run using its `run_id` from the returned documents:

```sh
uv run python -c "import sys; from pprint import pprint; from pauk.settings import settings; from pauk.storage import get_mongo_client; client = get_mongo_client(settings); pprint(client[settings.mongo_db]['cli_progress'].find_one({'_id': 'run:' + sys.argv[1]})); client.close()" RUN_ID
```

Replace `sample` with the actual group name and `RUN_ID` with the actual
run identifier. The record shows the stage, progress label, row counts
when known, and the start and update times. `finished_at` together with
`outcome` (`done` or `failed`) confirms a recorded completion. Null
terminal fields mean the outcome is unconfirmed: the run may still be
active, or its final write may have failed. Progress recording is best
effort, so missing or unfinalized records cannot establish whether a
process is alive. Clock changes may affect the displayed timestamps and
the ordering of completed runs by finishing time.

Existing group-keyed records retain their original contents. To inspect a
record produced by an older version, use its group key:

```sh
uv run python -c "import sys; from pprint import pprint; from pauk.settings import settings; from pauk.storage import get_mongo_client; client = get_mongo_client(settings); pprint(client[settings.mongo_db]['cli_progress'].find_one({'_id': sys.argv[1]})); client.close()" sample
```

## `publish graph`

```
pauk publish graph --group <group>
```

Loads the group's prepared collections from MongoDB into Neo4j: constraints
first, then all nodes, then all relationships. See
[neo4j-graph.md](neo4j-graph.md). `python -m pauk.graph.load --dir <folder>`
is a separate tool for loading an external CSV export; it needs neither
MongoDB nor the pipeline.

## `dedup graph`

```
pauk dedup graph
```

Deduplicates persons, publications and repositories **across the whole
graph**, not one group. It is the only way to catch duplicates that reached
Neo4j from different runs and never sat side by side in one group. It is not
part of `run`; run it by hand once several groups have accumulated. See
[pipeline/dedup.md](pipeline/dedup.md).

## `versions link` / `versions report` / `versions split`

```
pauk versions link [--llm] [--force]
pauk versions report [--output <path>]
pauk versions split [--apply | --dry-run] [--from-report <path>] [--report <path>]
```

`link` and `report` find publication pairs that look like versions of one work under
different DOIs, which `dedup` keeps as separate nodes (preprint → publication,
original → translation, conference paper → journal article, a revision under
its own DOI), plus look-alikes explained by their bucket (an erratum, a cover,
a series entry). Neither merges anything.

`link` takes the graph lock and writes every pair as an
`(:Publication)-[:IS_VERSION {bucket, ...}]->(:Publication)` edge, removes
edges the rules no longer produce, and automatically accepts confident pairs
under `rules-v3`, requiring case-preserving matching substantive abstracts as well as the
bucket's title/author/date guards. Missing or inconclusive content stays held;
a normal rerun also reassesses earlier automatic approvals. All MEDIUM_FUZZY sub-buckets and other mergeable
pairs that fail the acceptance guards stay in `/review` ("Версии публикаций").
Old open questions accepted automatically are retired; human answers and
skipped questions are kept. The result reports `version_auto_confirmed`,
`version_review_confirmed` and `version_manual_pending`, independently of
how many edge writes this run needed. `--llm` asks the LLM
(the standard `PAUK_LLM_MODEL`) about MEDIUM_FUZZY pairs no earlier run asked
about; `--force` asks again. The admin panel runs it as the `versions` job.

`report` only reads the graph (MongoDB is not needed) and writes the journal
(by default `data/cache/version_candidates_report.jsonl`, MEDIUM_FUZZY
unrouted); `link` writes its own routed one to `data/cache/version_candidates.jsonl`.
See [pipeline/version-candidates.md](pipeline/version-candidates.md).

`split` restores legacy `PublicationVersion` ledger records with different
nonempty DOIs as separate `Publication` nodes. Same-DOI and DOI-less aliases
remain folded; finding a version-candidate bucket is not required to restore
a distinct record. The implementation is `pauk/graph/version_split.py`.
It needs the original MongoDB raw sources as well as Neo4j, not just a graph dump.

By default (or with `--dry-run`) it validates families and writes
`<data_dir>/reports/split-publication-versions.json` without changing prepared
entities or graph data, downloading PDFs or calling an LLM. Operational locks
and the report are still written. Missing raw sources stay visible in the
plan and make the command fail instead of producing a misleading empty plan.
Malformed serialized `merged_ids` are rejected, not iterated as characters.

`--apply` stages source-specific reconstruction before replacing prepared rows
and incident graph edges; it may download PDFs, query GitHub and classify code
links through the configured LLM. Back up both databases and keep other writers
stopped while applying. Graph and affected group locks, source validation,
manual overrides and checkpointed per-family progress are retained.
`--from-report` selects or resumes an existing plan; the output defaults to a
separate `<input-stem>.repair.json`, and `--report` overrides it. Input and
output cannot be the same file. Repeat the same apply command after an
interruption, using the same source database and data directory.

Splitting does not declare every restored pair a confirmed version. The scoped
repair reconciles known `IS_VERSION` pairs using the ordinary rules/review;
run `versions link` afterwards to discover other pairs, then `cache export`
and `gui build` to refresh the map. The old script is a compatibility wrapper
for this command, not another implementation.

## `admin`: manual graph edits

```
pauk admin [--actor <name>] <command> ...

pauk admin schema
pauk admin node show   <Label> <id>
pauk admin node create <Label> <id> [--set field=value ...] [--note <text>] [--once]
pauk admin node set    <Label> <id> --set field=value [--set ...] [--expect-updated-at <stamp>] [--note <text>] [--once]
pauk admin node delete <Label> <id> [--cascade] [--note <text>] [--once]
pauk admin rel add     <SrcLabel> <REL_TYPE> <TgtLabel> <src_id> <tgt_id> [--set ...] [--note <text>] [--once]
pauk admin rel delete  <SrcLabel> <REL_TYPE> <TgtLabel> <src_id> <tgt_id> [--note <text>] [--once]
pauk admin merge       <Label> <duplicate_id> <canonical_id> [--yes]
```

Edits go through `pauk/graph/mutations.py`: labels, relationship types and
fields are checked against a whitelist derived from `NODE_REGISTRY` (see
[neo4j-graph.md](neo4j-graph.md)). `pauk admin schema` prints that whitelist
and is the only command that needs neither Mongo nor Neo4j.

`--set` values are parsed as JSON when possible: `stars_num=10` gives a
number, `has_readme=true` a boolean, `first_name_en=Ivan` a string.

Every edit is audited with actor `user:<OS login>` (or the one given with
`--actor`) and source `admin-cli`.

`node set` and `node delete` do not just write to the graph: they record the
decision in `graph_overrides` and apply it, otherwise the edit would last
only until the next `publish graph`. `--once` skips recording the decision
(a one-off edit that the next publish will overwrite); `--note` stores the
reason.

`rel delete` is recorded as an instruction, because otherwise `MERGE` would
recreate the edge from the same prepared row on the next publish. `rel add`
and `node create` are recorded as a **claim**: there is nothing to reapply
(the record or link survives publishing anyway), but without a claim
`prune` cannot tell them from something the pipeline once created and
stopped asserting. With `--once`, both write to the graph without claiming.

```
pauk admin overrides list                                          # decisions in force
pauk admin overrides apply                                         # reapply them to the graph
pauk admin overrides undo <Label> <id>                             # stop applying; the decision record is kept
pauk admin overrides undo-rel <Src> <REL> <Tgt> <src_id> <tgt_id>  # restore a link
```

`overrides undo` also drops the claim: after it, `admin prune` treats a
hand-made record as a leftover. The panel does not drop claims; there they
disappear when the record or link itself is deleted.

`--expect-updated-at` guards against concurrent edits: pass the `updated_at`
that `node show` returned, and the edit is rejected if the node changed
since.

`merge` deletes the duplicate together with its relationships and cannot be
undone. The panel's "split back" button ("разделить обратно", in
`pauk/graph/unmerge.py`) rebuilds a `Person` from its prepared row or durable
pre-merge snapshot, but only
for a pair merged through an answer in the "Спорные случаи" (disputed cases)
queue; a merge done with this command never enters that queue. The command
asks for confirmation; `--yes` skips it.

### `admin prune`: reconcile the graph with its source

```
pauk admin prune [--apply] [--limit N]
```

`publish graph` adds and updates, synchronizes confirmed `MENTIONS_LINK` and
`IMPLEMENTS` relationships, folds duplicates and reapplies manual deletions.
Other stale records and relationships need reconciliation. This command finds
those leftovers and, with `--apply`, removes them. Without `--apply` it prints the list and
changes nothing; `--limit` (default 20) caps how many of each kind are
printed.

The expected state is not recomputed separately: the loader runs against a
stand-in client that writes nothing and records what it was asked to write,
so the answer matches what a publish would do by construction. Three things
are left alone: anything claimed by hand (see above), anything the next
publish will fold into another record, and records whose Mongo rows exist
but which the loader skipped this time.

The command holds the graph lock for the whole run, comparison and deletion
both: a plan against a moving graph is worthless. The panel offers the same
task as the "Сверка с источником" (reconcile with source) button.

### `admin trim`: shorten the two growing histories

```
pauk admin trim [--keep-days N] [--apply]
```

The change feed (`audit`) and the archive of replaced prepared rows
(`revisions`) only grow. The command removes entries older than `--keep-days`
(default 180) from both. Without `--apply` it only counts.

Restoring a deleted record is unaffected: a snapshot of its fields lives in
the decision itself, and decisions are not trimmed.

### `admin serve`, `admin worker` and `admin user`

```
pauk admin serve [--host <address>] [--port <port>]
pauk admin worker [--once] [--poll <seconds>] [--name <name>]
pauk admin user add <login> [--role <role>]
pauk admin user list
pauk admin user enable <login>
pauk admin user disable <login>
```

`serve` runs the panel's web server (port 8505 by default) through uvicorn,
with uvicorn's own lines in PAUK's log layout. `worker` performs the runs
scheduled from the panel, one at a time, and tags its lines with the job in
hand; `--once`
takes at most one job and exits. `user` manages panel accounts (default
role `editor`). `user` needs MongoDB only. See [../admin-panel.md](../admin-panel.md).

## `rag`: retrieval over the graph

`pauk rag readmes | index | profiles | drop | status | sync | ask | pool |
metrics`: indexes built as profiles in Neo4j (only `rag_*` properties and
indexes), search in `dense`/`bm25`/`hybrid` modes, pooling and metrics for
ablations. MongoDB is not needed. See [rag.md](rag.md).

`status` and `sync` are the step after `pauk publish`: `pauk publish` does not
touch `rag_*`, so a new publication is invisible to search until the index is
rebuilt. `pauk rag status` reports new, changed and cleared nodes per built
profile without loading the embedding model; `pauk rag sync` rebuilds only what
the text hash marks as behind — one model by default, `--all-models` for an
ablation.

## `cache export` and `cache inspect`

```
pauk cache export  [--output <path>] [--only <group>[,<group>...]]
pauk cache inspect [path_to_snapshot] [--table <table>] [--sample N]
```

`export` snapshots the current graph into
`data/cache/graph_snapshot_<dd-mm-yyyy>.json` (or the given path), the input
for `pauk gui build`. `--only` takes any of `persons`, `publications`,
`repos`, `departments`, `organizations` and re-reads only those entities'
tables from Neo4j, taking the rest from the newest snapshot.

`inspect` prints table sizes, per-field stats for `--table`, or `--sample N`
rows from it. The snapshot defaults to the newest in `cache_dir`. See
[cache.md](cache.md).

## `similarity build`

```powershell
uv sync --frozen --extra rag
uv run --frozen --extra rag pauk similarity build --snapshot <graph_snapshot.json> --out <new-run-directory>
```

Builds GUI data with pinned Qwen3-Embedding-0.6B,
`metadata-cleaned`, 512 tokens, union top-K 3, cosine >= 0.639392, semantic
layout enabled. Generic command defaults are unchanged. This profile was
chosen on one snapshot with model judgments; its threshold is provisional
for new corpora.

To reuse an existing corpus/index from the exact snapshot, no encoder or
GitHub request is needed:

```powershell
uv run pauk similarity build --snapshot <graph_snapshot.json> --corpus <corpus-directory-or-version.json> --index <metadata-index-directory-or-version.json> --out <new-run-directory>
```

`--index` requires `--corpus`. Both must match the snapshot, each other and
the profile's text representation, model, revision, dimensions and token
limit. To migrate an older index, supply only `--corpus` and use `--extra rag`.
This skips collection and encodes a new Qwen3 index. `--refresh`
is valid only when collecting a new corpus. `--batch-size` defaults to 8
and `--seed` to 42. A corpus cleaned before version 2 is rejected.

Output must be new or empty, with no ancestor/descendant overlap with inputs
or the README cache. It contains `neighbors/manifest.json`, ordinary
`site/public/` and `site/private/` GUI data, and generated corpus/index
directories when needed. `build.json` is the completion marker and records
source hashes, profile settings, site artifact hashes and semantic edge counts.
Preserve failed partial runs and retry in a new directory. No database writes
or site publication occur.

Build the frontend against the selected run's data without replacing
`data/gui/` (run from the repository root):

```powershell
$env:PAUK_GUI_DATA_DIR = (Resolve-Path <new-run-directory>/site).Path
npm.cmd --prefix pauk/gui/web run build:public -- --outDir <absolute-new-frontend-directory>
```

On Linux, from the repository root:

```bash
export PAUK_GUI_DATA_DIR="$(realpath path/to/run/site)"
npm --prefix pauk/gui/web run build:public -- --outDir /absolute/path/to/new-frontend
```

The variable names the root containing `public/` and `private/`; public mode
always selects `public/`. Omit it for the ordinary `data/gui/` root. The full
GUI uses its usual department links in the layout, unlike the research
report's visible-edge-only comparison.
The ordinary server image installs core dependencies. Reusing a verified
corpus and index works without the neural encoder; generating new vectors
requires the `rag` extra and a machine supported by its PyTorch build.
The weights are downloaded separately and are not stored in Git. Ordinary
`gui build`, Docker rebuilds and site publishing do not automatically select
this profile: run `similarity build` and explicitly use its `site/` output.

## `similarity collect`

```
pauk similarity collect --snapshot <graph_snapshot.json> --out <corpus-dir> [--refresh]
```

Builds a standalone corpus for repository similarity. The input supplies
canonical repository IDs, URLs and metadata. Collection uses the README
response cache populated by repository enrichment and backfills missing
entries through GitHub. When the snapshot reports `has_readme=true`, a
cached 404 is rechecked. A false or absent flag keeps the cached 404 but
never suppresses a first fetch or discards available text. `--refresh`
bypasses the cache. Transient failures and inconsistent cached bodies are
retried on the next run.
Backfill may request a Git blob by SHA for files whose inline bytes are
omitted and whose declared size is within the 2 MiB limit.

The output contains `blobs/<sha256>` with the original bytes, immutable
`versions/<sha256>.json` manifests and the latest complete
`manifest.json`. Each record contains its acquisition status, source path
and SHA, prepared text, text digest, source fragments (README line numbers
are one-based) and any skip reason. Counts include failed fetches even
when a description yielded usable text. Use a private output directory:
original READMEs can include personal information. Markdown, RST, AsciiDoc
and plain UTF-8 prose are handled by a line-based cleaner. Other encodings
and binary input are flagged and the description remains available.
The corpus output must be disjoint from the snapshot and README cache paths,
including their ancestors and aliases; this is checked before fetching or
writing any data. Separate repeated collection into versioned corpora when
comparing different cleaner versions.

Cleaner version 2 masks multiline Markdown images/badges, HTML images and
closed script/style/navigation blocks before line extraction. Anchor-only
table-of-contents entries are discarded, as are Markdown/RST link-only rows
under an explicit contents heading. Links in descriptive sentences and links
to other documentation outside a contents block keep their text. Masking preserves original
line numbers. The corpus records `cleaner_version`, which also participates
in the embedding cache identity. Recollect into a separate output to compare
versions; existing corpus manifests and indexes remain valid for their
original prepared text and are not silently re-cleaned by `similarity index`.
Cleaner version 3 additionally masks fenced code examples before matching
HTML blocks. Example tags in separate code blocks cannot remove intervening
descriptive text; source line numbers remain unchanged.
Cleaner version 4 also masks HTML comments while detecting code blocks: fences
inside comments and comment delimiters inside code examples cannot hide later
prose. RST directive bodies are also masked before HTML matching. Comment
removal precedes HTML and navigation matching. Both CRLF and CR
line endings retain their source line numbers.
Cleaner version 5 protects comment delimiters and HTML tags in inline
backtick examples. Single-line triple-backtick examples no longer open
multiline blocks. Recollect to apply these changes to previously saved texts.

## `similarity index`

```
uv run --extra rag pauk similarity index --corpus <corpus-dir-or-version.json> --out <index-dir> [--batch-size 8] [--max-tokens 512]
```

The command encodes prepared corpus texts with the pinned Qwen3-Embedding-0.6B revision
`97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3`, with 512 input tokens by
default. The first use downloads the model. `--max-tokens` accepts 3–8192
and changes the cache identity; longer inputs increase memory requirements.
The model and optional dependencies must run on the chosen machine.

The manifest records the corpus and snapshot fingerprints, model revision,
runtime versions, row IDs and text hashes. The matrix is a normalized
float32 NumPy array under `matrices/`, with immutable version manifests in
`versions/`. Per-text checkpoints in `cache/` resume interrupted builds.
The latest manifest is replaced atomically only after the matrix and version
manifest are written. Empty or skipped corpus records have no vector.
The corpus and index directory trees must be disjoint: neither may contain
the other. This check resolves path aliases before any index writes and also
applies when the input is a saved `corpus/versions/<sha256>.json` manifest.
This command does not calculate repository pairs or change the map.
The only representation is `metadata-cleaned`: name, cleaned description,
topics and cleaned README fragments, separated by newlines. Description is not
duplicated. Fragment text must reconstruct the verified prepared corpus text;
description fragments precede README fragments. Missing name or topics is
allowed. Older cleaned-only/fork representations are not supported by this
encoder command; reproduce historical comparisons using their frozen sources.

## `similarity neighbors`

```
pauk similarity neighbors --index <index-dir-or-version.json> --out <neighbors-dir> --top-k 3 [--min-score 0.5] [--mutual]
```

Checks the index manifest, matrix digest, dimensions, numeric values and
normalization before comparing every pair with a float64 dot product.
The output `manifest.json` and immutable `versions/<sha256>.json` contain
the index, corpus and snapshot digests. For each indexed repository,
`candidates` retains its directed top-K with scores and ranks before the
threshold. A pair passes the threshold inclusively and is emitted once when
it occurs in either directed list, or both with `--mutual`. Pair records
include the rank in each direction (null if outside that list) and both text
digests, which identify the source records in the corpus manifest. Ties
are resolved by repository ID. A top-K union can give a repository more
than K undirected neighbors. An empty index yields an empty result. The
default threshold is -1. Choose a display threshold after evaluation.
This command does not modify the graph.

## `similarity pool`

```
pauk similarity pool --corpus <corpus-dir> --index <index-dir> --graph <graph-data.json> --out <new-dir>
```

Prepares all previously unlinked pairs from the `qwen3-metadata-v2` profile
using metadata-cleaned, union top-K 3 and cosine >= 0.639392. It uses the same
selection as `similarity build`, without sampling or alternative methods.
Corpus, selected encoder settings, text hashes and graph repository coverage
are verified. Semantic-only preview edges do not count as existing baseline
links; mixed and legacy edges do. Both public and private `graph-data.json`
files carry the SHA-256 of the exact snapshot bytes. If the hash is missing
or differs, rebuild the graph with `pauk gui build` from the corpus snapshot
before creating a new review. Existing review packets remain usable.

The new output directory contains a blinded `review.csv`, `instructions.md`
and private schema-2 `pool.json` with profile, scores/ranks and source hashes.
Keep the metadata separate during blind annotation. Original README excerpts
and prepared text are capped and flagged at 32,000 characters per CSV cell;
the source corpus retains full evidence. Mark `same_function`, `complementary`,
`same_topic`, `unrelated` or `insufficient`; assess duplicate/fork status
separately. Existing reviews are never overwritten. See [similarity.md](similarity.md).

This command reuses vectors: it needs neither the neural encoder nor model
downloads, scikit-learn or database services. Historical comparison/sampling
flags have been removed. Earlier experiment bundles contain their frozen tools.

## `similarity score`

```
pauk similarity score --pool <pool.json> --review <review.csv> --out <new-report.json>
```

Reports precision and Wilson 95% intervals for each method over judged
new pairs whose duplicate/fork status is explicitly `no`. Empty judgments
and undecided duplicate status are counted separately. `insufficient` is
judged but does not count as a match. Reports also retain hashes of the
pool and review file. This is precision on the labeled pool, not recall
over all possible repository pairs. The Wilson interval treats judgments
as independent, although pairs can share repositories; use it as a rough
descriptive interval rather than a definitive confidence guarantee.

For schema 2, `insufficient` is counted separately and excluded from precision,
as are confirmed duplicates/forks and unknown duplicate status. Controls have
separate diagnostic summaries and never enter a method's retrieval precision.
Schema 2 adds `primary_precision` (function or complement) and
`extended_precision` (function, complement or topic), their positive counts
and descriptive Wilson intervals. `precision` remains function-only, also
available as `function_only_precision`. All definitions share the eligible
denominator. `fully_judged` and `unjudged` describe coverage; partial review
does not establish full-output precision. Schema 1 remains unchanged because
its old `related` judgment cannot be split automatically.
No population weighting is applied; these are descriptive labeled-output metrics,
not corpus-wide recall or held-out quality.

## `reports build`

```
pauk reports build [<repo id> ...] [--cache <snapshot>] [--force] [--workers 6]
```

Runs OSA on every repository of the snapshot that has no report yet, except
third-party ones (cited, never `IMPLEMENTS`, no ITMO contributor), and
writes `data/gui/private/reports/<lang>/<repo id>.pdf` plus the site's
`reports/index.json`. Repository ids limit the run, `--force` regenerates
existing reports. Needs `CLOUDRU_API_KEY` (or `OPENROUTER_API_KEY` with the OpenRouter provider) and access to the selected provider; on the
server use `OPENROUTER_PROXY_URL`. The worker image includes `uvx`.
Exits non-zero if any report failed. `PAUK_REPORTS_DIR` sets another folder.
See [reports.md](reports.md).

## `gui build`

```
pauk gui build [--cache <snapshot>] [--out-dir <folder>] [--seed 42] [--similarity <neighbors.json>] [--similarity-edges] [--similarity-layout]
```

Snapshot to layout to JSON for the `pauk/gui/web` site
(`pauk/gui/graph_builder/builder.py::write_site_data`). By default it takes
the newest snapshot from `cache_dir` and writes to `gui_dir`
(`data/gui/{public,private}`): `private/` for the lab server, `public/`
(full author names, with contact data and service timestamps omitted) for GitHub Pages. See
[gui.md](gui.md).

`--similarity PATH` adds candidate neighbors to repository cards only.
`--similarity-edges` additionally exports semantic edges while preserving
the baseline coordinates exactly. `--similarity-layout` exports those edges
and also includes their weight in ForceAtlas2. Both flags require
`--similarity`; map edges require positive scores. The repository tab can
toggle each reason independently, using OR for mixed edges. Semantic
visibility starts off; toggling it never moves points. To compare the signal
itself, use `--similarity-edges` and the same snapshot/seed as the baseline.

## `search`

```
pauk search fetch-readmes [--force]
pauk search build-index
```

`fetch-readmes` caches repository READMEs from GitHub under
`<data_dir>/search`. `--force` fetches already cached files again.
`build-index` reads Neo4j and writes local search indexes under the same
directory.

### Cypher template combination

```
pauk search ask <question> [--mode <mode>] [--ranking <ranking>] [--top N] [--no-llm-parse] [--no-llm-answer]
pauk search batch <questions> [--out <dir>] [--force] [--mode <mode>] [--ranking <ranking>] [--top N] [--no-llm-parse] [--no-llm-answer]
pauk search pool [--run <dir>] [--k N]
pauk search metrics [--run <dir>] [--judge <name>]
```

`ask` prints one answer as JSON. `batch` takes a TXT file with one question
per line or a CSV with a `question` column. It writes each run to its own
directory under `<data_dir>/search/batch` or `--out` and reports its
`run_dir`. A rerun reuses eligible results with matching options unless
`--force` is set.

For `ask` and `batch`, `--mode` selects `bm25`, `dense` or `hybrid`
(default), and `--ranking` selects `graph` (default) or `authorship`.
`--top` limits each ranked section (default 10). `--no-llm-parse` uses the
whole question as the search topic. `--no-llm-answer` skips text generation
and keeps the structured output.

`pool` writes `pool.json` from the top `--k` results per search variant
(default 10). `metrics` scores the pool against its `judgments.json`.
`--judge <name>` uses `judgments_<name>.json` and reports agreement with the
main judgments. Both commands accept an absolute `--run` path or a path
relative to `<data_dir>/search`. By default they select the latest completed
run under `<data_dir>/search/batch`. See
[Cypher template combination](search.md#old_cypher-templates).

### LLM-based Cypher generation

```
pauk search t2c-run --run <name> [--ids <id>[,<id>...]] [--no-pool] [--replan] [--timeout <seconds>]
pauk search t2c-metrics --run <name>
```

`t2c-run` runs the validation bank and saves artifacts under
`<data_dir>/search/validation/runs/<name>`. `--ids` selects specific
questions, `--no-pool` skips retrieval pool construction, `--replan`
regenerates saved plans, and `--timeout` sets the Cypher transaction
timeout (default 30 seconds). `t2c-metrics` scores the saved run against
the labelled bank using the same `--run` name. See
[LLM-based Cypher generation](search.md#llm-generation-baseline) for setup
and validation data.
