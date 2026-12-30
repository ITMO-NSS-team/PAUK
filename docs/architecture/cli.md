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
metrics | web`: indexes built as profiles in Neo4j (only `rag_*` properties and
indexes), search in `dense`/`bm25`/`hybrid` modes, pooling and metrics for
ablations. MongoDB is not needed. See [rag.md](rag.md).

`status` and `sync` are the step after `pauk publish`: `pauk publish` does not
touch `rag_*`, so a new publication is invisible to search until the index is
rebuilt. `pauk rag status` reports new, changed and cleared nodes per built
profile without loading the embedding model; `pauk rag sync` rebuilds only what
the text hash marks as behind — one model by default, `--all-models` for an
ablation.

`pauk rag web` serves local pages on `127.0.0.1`: `/` labels a pool run and
`/ask` is a live demo of one `Rag.ask` question (answer, experts and retrieved
sources); `--port` selects the port.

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
pauk gui build [--cache <snapshot>] [--out-dir <folder>] [--seed 42]
```

Snapshot to layout to JSON for the `pauk/gui/web` site
(`pauk/gui/graph_builder/builder.py::write_site_data`). By default it takes
the newest snapshot from `cache_dir` and writes to `gui_dir`
(`data/gui/{public,private}`): `private/` for the lab server, `public/`
(masked names, no personal or service fields) for GitHub Pages. See
[gui.md](gui.md).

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

