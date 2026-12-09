# `pauk/cli.py`: commands

**What it covers:** reference for the `pauk ...` commands: what each does
and which flags it takes.

**Files:** `pauk/cli.py`, `pauk/admin/cli.py` (the `admin` subcommands).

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

## `versions link` / `versions report`

```
pauk versions link [--llm] [--force]
pauk versions report [--output <path>]
```

Both find publication pairs that look like versions of one work under
different DOIs, which `dedup` keeps as separate nodes (preprint → publication,
original → translation, conference paper → journal article, a revision under
its own DOI), plus look-alikes explained by their bucket (an erratum, a cover,
a series entry). Neither merges anything.

`link` takes the graph lock and writes every pair as an
`(:Publication)-[:IS_VERSION {bucket, ...}]->(:Publication)` edge, removes
edges the rules no longer produce, and puts mergeable pairs into the review
queue (`/review`, "Версии публикаций"). `--llm` asks the LLM
(the standard `PAUK_LLM_MODEL`) about MEDIUM_FUZZY pairs no earlier run asked
about; `--force` asks again. The admin panel runs it as the `versions` job.

`report` only reads the graph (MongoDB is not needed) and writes the journal
(by default `data/cache/version_candidates_report.jsonl`, MEDIUM_FUZZY
unrouted); `link` writes its own routed one to `data/cache/version_candidates.jsonl`.
See [pipeline/version-candidates.md](pipeline/version-candidates.md).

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
uv sync --frozen --extra similarity
uv run --frozen --extra similarity pauk similarity build --snapshot <graph_snapshot.json> --out <new-run-directory>
```

Builds GUI data with the selected experimental profile: pinned BGE-M3,
`metadata-cleaned`, 512 tokens, union top-K 3, cosine >= 0.66, semantic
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
limit. `--corpus` alone skips collection but encodes a new index. `--refresh`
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
requires the `similarity` extra and a machine supported by its PyTorch build.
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
entries through GitHub. The snapshot's historical `has_readme` value is
informational. A 404 is cached until refresh or a later enrichment.
Transient failures and unusable payloads are retried on the next run.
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

## `similarity index`

```
uv sync --extra similarity
pauk similarity index --corpus <corpus-dir-or-version.json> --out <index-dir> [--batch-size 8] [--max-tokens 512] [--text-variant cleaned|fork|metadata-cleaned]
```

The command encodes prepared corpus texts with the pinned BGE-M3 revision
`5617a9f61b028005a4858fdac845db406aefb181`, with 512 input tokens by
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
`--text-variant fork` uses name, description, topics and the first 4000
characters of the original README, matching the comparison input from
the search prototype. It uses the same eligible IDs as the cleaned corpus
and validates the original README blob digest. This is an experimental
comparison, not a quality judgment.
`--text-variant metadata-cleaned` uses name, cleaned description, topics,
then cleaned README fragments, separated by newlines. Description is not
duplicated. Fragment text must reconstruct the verified prepared corpus
text, with description fragments preceding README fragments. Missing name
or topics is allowed; the eligible IDs remain those of the cleaned corpus.
Use `similarity neighbors` to rank this experimental index, or the stratified
`similarity pool` mode below to compare it with other verified representations.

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
pauk similarity pool --corpus <corpus-dir> --index <index-dir> --graph <graph-data.json> --out <new-dir> [--sample-size 60] [--top-k 3] [--seed 42] [--fork-index <index-dir>] [--sampling balanced|stratified] [--comparison-index NAME CORPUS INDEX] [--controls-per-stratum N] [--snapshot <snapshot.json>]
```

Creates a blinded review CSV and separate ranking metadata. The corpus and
index must match exactly. The graph's repository ID set is checked against
the corpus and its SHA-256 is recorded; the caller must supply a GUI build
made from the same snapshot. A seeded sample attempts to select equal numbers
of isolated and linked repositories, then combines the top-K dense and
TF-IDF results for each. TF-IDF uses the same prepared texts, sublinear
term frequency, unigrams and bigrams, and a 35% maximum document frequency.
It does not include zero-score candidates. Only candidate generation is
performed; the output has no automatic quality judgments.
Edges whose only reason in `repo_edges[].via` is `semantic` are excluded
from the baseline when determining isolation and existing pairs. Mixed
edges, such as `pub` plus `semantic`, remain baseline edges. Legacy edges
without reasons also remain baseline edges.
If TF-IDF cannot build a vocabulary (including a two-document corpus with
this `max_df`), the command logs a warning and keeps dense candidates and
any valid fork-index candidates. `pool.json` records `tfidf.available=false`
and `tfidf.unavailable_reason`; `methods` omits `tfidf`. Unavailable TF-IDF
is not represented by fabricated zero scores. Missing optional dependencies
still require installing the similarity extra.
`--fork-index` adds results from a fork-style index built from the same
corpus; its input hashes are checked against the original README blobs.

The description above is the backward-compatible `balanced` mode (schema 1).
`--sampling stratified`, named comparisons, diagnostic controls or an explicit
snapshot select schema 2. Add one `--comparison-index NAME CORPUS INDEX` per
additional representation. Names must be unique lowercase identifiers and
cannot be `dense` or start with `tfidf`; the primary index is named `dense`.
This mode accepts cleaned, metadata-cleaned and fork-style indexes, verifying
their actual input text hashes and aligning rows by repository ID. All corpora
must share the same snapshot and repository/eligible ID sets. Each distinct
corpus contributes one cleaned TF-IDF baseline. Use a named comparison instead
of `--fork-index` in this mode.

Stratified sampling balances isolated/connected anchors crossed with
short/regular descriptions, then retains the complete union of their directed
top-K results. `--controls-per-stratum` adds separately traceable diagnostic
pairs: similar README wording/boilerplate, possible copies/forks, short
descriptions, shared stack and pairs outside **every method's global top-K
in both directions**. It never fabricates missing cases; shortfalls are
recorded. `--snapshot` must match the exact corpus fingerprint and adds known
fork flags. These are sampling heuristics, not automatic judgments. See
[similarity.md](similarity.md) for selection definitions and probabilities.

Schema 2 writes `review.csv`, the standalone `instructions.md`, and private
`pool.json` with the selection sources, populations, conditional probabilities,
all methods' pair scores/ranks and input fingerprints. Output must be new or
empty and separate from all input directory trees. No model inference or
database service is needed when the indexes already exist. Only NumPy and
scikit-learn are needed for the actual comparison calculations.
Install the lightweight dependency set with `uv sync --extra similarity-eval`;
the full `similarity` extra remains necessary for encoding new vectors.

`review.csv` contains pairs, prepared texts, original README excerpts and
their paths and blob SHAs, without method, scores or
existing-edge labels. Mark `judgment` as `same_function`, `related`,
`unrelated` or `insufficient`, describe the shared function, and mark
duplicates or forks separately. `pool.json` records methods, ranks, scores,
existing edges, selected repository IDs, parameters and input digests. Keep
it away from reviewers during blind labeling. Both files can contain README
text and must be handled as private working data. Existing `review.csv` is
never replaced: use a new output directory for another run. CSV text cells
are capped at 32,000 characters for spreadsheet compatibility and flagged
when truncated; the complete prepared text and original README blobs remain
in the corpus. Prepared text is displayed in full up to the CSV limit, while
the dense model sees only the configured maximum number of tokens.

In schema 2, `related` is replaced by separate `complementary` and `same_topic`
judgments. The remaining labels are `same_function`, `unrelated` and
`insufficient`; duplicate/fork status remains independent. Schema-1 reviews
are not automatically reinterpreted. Annotators should receive only the CSV
and instruction file, without the selection metadata.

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
No population weighting is applied to the deliberately balanced anchor sample;
these are descriptive pilot metrics, not corpus-wide recall or held-out quality.

## `reports build`

```
pauk reports build [<repo id> ...] [--cache <snapshot>] [--force] [--workers 6]
```

Runs OSA on every repository of the snapshot that has no report yet, except
third-party ones (cited, never `IMPLEMENTS`, no ITMO contributor), and
writes `data/gui/private/reports/<lang>/<repo id>.pdf` plus the site's
`reports/index.json`. Repository ids limit the run, `--force` regenerates
existing reports. Needs `OPENROUTER_API_KEY` and OpenRouter access; on the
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
(masked names, no personal or service fields) for GitHub Pages. See
[gui.md](gui.md).

`--similarity PATH` adds candidate neighbors to repository cards only.
`--similarity-edges` additionally exports semantic edges while preserving
the baseline coordinates exactly. `--similarity-layout` exports those edges
and also includes their weight in ForceAtlas2. Both flags require
`--similarity`; map edges require positive scores. The repository tab can
toggle each reason independently, using OR for mixed edges. Semantic
visibility starts off; toggling it never moves points. To compare the signal
itself, use `--similarity-edges` and the same snapshot/seed as the baseline.
