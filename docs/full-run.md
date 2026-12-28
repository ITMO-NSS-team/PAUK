# Full PAUK run (end to end)

The full cycle goes from collecting papers to opening the map in a browser.
Start with empty local databases for a new graph. If you are rehearsing an
update to the lab graph, restore a MongoDB dump locally and verify the run
before updating production (section 7).

## Requirements

- Docker and `uv` installed. Install Node.js and npm to open the map locally.
- A clone of the repository with dependencies: `git clone <repo> pauk && cd pauk && uv sync`.
- The file `data/static/russian_names.csv` (the staff directory; it contains
  personal data and is not stored in the repository). The `author_names` stage
  needs it, and a full enrich fails without it. Put it in `data/static/` or set
  its path in `PAUK_RUSSIAN_NAMES_FILE`.

## 0. Pre-flight

Check disk space and busy ports:

```bash
df -h
docker ps
```

Ports `27018`, `7688` and `5173` must be free. You also need free RAM for Mongo
and Neo4j (on Linux, `free -g`). API keys are checked after `.env` is set up
(section 1).

A full cycle needs `OPENALEX_API_KEY`, `GITHUB_TOKEN` and `CLOUDRU_API_KEY`.
Cloud.ru is the default LLM provider. Set `PAUK_LLM_PROVIDER=openrouter` and
`OPENROUTER_API_KEY` to use OpenRouter instead; `OPENROUTER_PROXY_URL` applies
only to that provider.

A full run needs about 10 GB of disk: it leaves about 5 GB of downloaded PDFs
and about 1.5 GB of LLM call logs in Mongo. Before a full run, verify the
selected model and the provider's account limits with a small request.

Set the LLM stage threads in advance: `PAUK_PERSON_RESOLUTION_CONCURRENCY`
(dedup; 8 by default) and
`PAUK_AUTHOR_NAMES_CONCURRENCY` (names; at 16 it takes an hour instead of
sixteen), and `PAUK_LINK_RELEVANCE_CONCURRENCY` (link assessment; default 8).
Cloud.ru allows at most 20 concurrent requests across the entire organization,
not per API key or PAUK instance. Keep each concurrency setting between 1 and
20, including `pauk reports build --workers` (6 by default), and lower it when
other jobs or users share the organization. The enrichment stages run one
after the other in a full pipeline, but separate PAUK runs can overlap.

### LLM provider

`PAUK_LLM_PROVIDER` defaults to `cloudru`. Cloud.ru uses
`PAUK_CLOUDRU_BASE_URL=https://foundation-models.api.cloud.ru/v1` and
`PAUK_CLOUDRU_MODEL=GigaChat/GigaChat-4-708B-A41`. Per-stage settings
`PAUK_LINK_RELEVANCE_PROVIDER`, `PAUK_AUTHOR_NAMES_PROVIDER`,
`PAUK_PERSON_RESOLUTION_PROVIDER`, `PAUK_VERSIONS_PROVIDER` and
`PAUK_REPORTS_PROVIDER` override the default. `cloudru:<model>` selects a
Cloud.ru model for one stage. Reports support HTTP providers only.

Changing provider does not erase existing completed records, publication
verdicts or PDFs. Use the stage's explicit rerun/force operation when comparing
providers on previously processed data.

### Subscription CLI

`link_relevance`, `author_names` and person resolution in dedup can run
through a subscription CLI instead of OpenRouter: `claude` (`claude -p` on a
Claude subscription) or `codex` (`codex exec` on a ChatGPT subscription). The
model comes from `PAUK_CLAUDE_CLI_MODEL` (Haiku by default) and
`PAUK_CODEX_CLI_MODEL` (no default, because the CLI's own changes between
versions and `~/.codex/config.toml` is ignored). `claude:sonnet` or
`codex:<model>` picks a model for one setting. Codex has not been measured on a
full run yet. There
is no Gemini option: since June 2026 Gemini CLI serves no individual Google
accounts, and Antigravity's terms do not support calling `agy` from third-party
applications on consumer plans. Gemini models are available through OpenRouter.
`run`, `enrich`, `dedup` and `versions link --llm` check the providers needed
by the selected stages before work starts: malformed selectors, missing HTTP
keys and CLIs missing from `PATH` stop the command. After checking the public
Cloud.ru catalogue, PAUK sends one authenticated test completion per distinct
selected model. Each probe uses synthetic input and a one-token output limit
and may incur a charge. HTTP 401/404 and access-related
403 stop processing rather than producing failed records or manual-review
entries. OpenRouter content-blocked 403 remains a per-record failure. Twenty
consecutive HTTP 400/422 responses also stop the run, since they may indicate
a broken request configuration.
The failed response is saved in the stage's LLM log with credentials redacted.
Deterministic stages and version linking without `--llm` need no LLM key.
Whether a subscription CLI is signed in is not checked at start. Interrupting
an LLM command terminates its subscription CLI children.

This mode is for local runs by the owner of the subscription, on their own
machine. Do not sign in to a subscription on a shared server or share its
login. Anthropic's terms allow only individual use of a Claude subscription.
Team runs use the configured HTTP provider.

The CLI must be on `PATH` and signed in to the subscription: `claude auth
status` shows `"authMethod": "claude.ai"`, `codex login status` shows a
ChatGPT login. PAUK gives the CLI only the system variables it needs and its own `CLAUDE_*`
or `CODEX_*` ones, so API keys and database passwords stay out of it, and
Codex runs without shell tools: prompts carry text from third-party PDFs.
Variables that would bill the API instead of the subscription are dropped too. A CLI call times out after
`PAUK_REQUEST_TIMEOUT`, but not sooner than 120 s. Ctrl-C, SIGTERM and closing the
terminal kill the CLIs that are still running; `kill -9` cannot.

One full run on Haiku with Claude Max 5x:

| Stage | Requests | Share of a 5-hour window | Time |
|---|---|---|---|
| `link_relevance` | ~560 | ~2% | 35 min (one thread) |
| `author_names` | ~14,000 | ~90% | 2 h at 8 threads |
| person resolution | ~11,500 | ~80% | 1.7 h at 8 threads |

On OpenRouter the same stages cost about $0.65, $28 (Haiku) and $3 (Qwen) per
run. By the plans' stated ratios, Max 20x holds about four times as much and
Pro about a fifth; these were not measured. Sonnet uses
about three times as much of the limit as Haiku. The limit is shared with any
other use of the account. `author_names` and person resolution do not fit in
one 5-hour window together on Max 5x. When the limit runs out, the command
stops with `subscription limit reached`. What it finished is saved, and running
the same command after the limit resets picks up the rest. A short rate limit
stops it the same way, with `rate limited`. A signed-out CLI, or 20 failed calls
in a row, stops the command too: fix the CLI and run it again. A CLI answers
without temperature 0, so a repeated call can answer differently. Set a full
model id rather than an alias such as `haiku`: the name is part of the
person-resolution cache key as written, so answers cached under an alias stay
in use after it moves to a new model.

Person-resolution answers are cached per model, so switching
`PAUK_PERSON_RESOLUTION_PROVIDER` asks every pair again, and another model
makes other merge decisions. Check the merge plan before switching.

`PAUK_PDF_CRAWLER_URL` turns on the PDF-Crawler-Service fallback; an empty
value turns it off. If the service cannot find PDFs by DOI from your network,
every publication wastes minutes and gets a 422 - then it is better to turn
the fallback off.

## 1. Local databases

### Start MongoDB and Neo4j

These containers start with empty databases and bind their ports to localhost.
Run the commands from the repository root.

```bash
docker run -d --name pauk-mongo-local -p 127.0.0.1:27018:27017 mongo:4.4 --wiredTigerCacheSizeGB 0.5

docker run -d --name pauk-neo4j-local -p 127.0.0.1:7688:7687 \
  -e NEO4J_AUTH=neo4j/testtest \
  -e NEO4J_server_memory_heap_max__size=1G \
  -e NEO4J_server_memory_pagecache_size=512m \
  neo4j:2026.05.0
```

Wait for the databases to be ready. Both of these checks should succeed before
you continue.

```bash
docker exec pauk-mongo-local mongo --quiet --eval 'db.runCommand({ping:1}).ok'
docker exec pauk-neo4j-local cypher-shell -u neo4j -p testtest 'RETURN 1'
```

### Restore a lab dump (optional)

For a new graph, skip to [Configure PAUK](#configure-pauk). Restoring the lab
data requires SSH access to the server. On the server, take a Mongo archive
using the credentials already present in the running container. Save it
outside the checkout:

```bash
cd ~/pauk/code
sudo docker compose --env-file /home/asteb/pauk/secrets/pauk.env -f deploy/compose.yml exec -T mongo sh -c 'exec mongodump --username="$MONGO_INITDB_ROOT_USERNAME" --password="$MONGO_INITDB_ROOT_PASSWORD" --authenticationDatabase=admin --archive --gzip' > /var/essdata/pauk/dumps/itmo/mongo.archive.gz
```

Choose a new backup path rather than overwriting an existing archive. Copy the
archive to your workstation with `scp` and use its local path in the restore
command below. The archive contains only MongoDB. A full PAUK backup also
needs dumps of the Neo4j `neo4j` and `system` databases. An offline Neo4j dump
requires a separately approved maintenance window.

Restore the archive into the empty local MongoDB container.

```bash
docker exec -i pauk-mongo-local mongorestore --archive --gzip < /path/to/mongo.archive.gz
```

### Configure PAUK

Put the local database addresses and the keys in the repository's `.env`:

```
MONGO_URI=mongodb://localhost:27018
MONGO_DB=pauk
NEO4J_URI=bolt://localhost:7688
NEO4J_USER=neo4j
NEO4J_PASSWORD=testtest
OPENALEX_API_KEY=<key>
GITHUB_TOKEN=<key>
OPENROUTER_API_KEY=<key>
OPENROUTER_PROXY_URL=<url, if OpenRouter is not reachable directly>
```

Check that PAUK is using the local addresses and that the keys for your
configuration are set:

```bash
uv run python -c "from pauk.settings import settings as s; print('db:', s.mongo_uri, s.neo4j_uri); print('keys:', {k:bool(getattr(s,k)) for k in ['openalex_api_key','github_token','openrouter_api_key']})"
```

## 2. Collect and enrich

`testrun` in the examples is a group name you choose and reuse in every step
(`--name` sets it, `--group` refers to it). Without `--name` a name with the
date is generated; for a multi-day run, fix `--name`. Adjust `--from`/`--to`
to your run. A date range selects ITMO-affiliated publications. For a list of
your own OpenAlex work IDs, use `--ids-file works.txt` in place of the date
flags, with one OpenAlex work ID per line.

All at once (collect + normalize + enrich; publish is separate):

```bash
uv run pauk run --from <start-date> --to <end-date> --name testrun
```

Phase by phase:

```bash
uv run pauk collect --from <start-date> --to <end-date> --name testrun
uv run pauk normalize --group testrun
uv run pauk enrich --group testrun
```

Stages, in execution order: `persons -> departments -> code_links ->
arxiv_versions -> link_relevance -> emails -> repositories -> repo_people ->
dedup -> github_match -> author_names` (plus the optional `social_graph`).
In a full run, `code_links` first reads known PDFs. Then `arxiv_versions` looks
for preprints for papers still missing text. A second `code_links` pass reads
newly discovered PDFs before `link_relevance`.

One stage: `uv run pauk enrich <stage> --group testrun`.

`departments`, `code_links`, `link_relevance`, `emails`, `github_match` and
`dedup` normally write their final results at the end. These writes are
per document, not a transaction over the stage; an interruption while saving
can leave partial updates. Watch the log while external requests run.
`persons`, `arxiv_versions` and `author_names` persist the responses they have
completed.
`repo_people` upserts accumulated changes at the end of its pass; it does not
persist every request immediately.

`arxiv_versions` asks Semantic Scholar for the arXiv copies of papers without
full text. Without `SEMANTIC_SCHOLAR_API_KEY` the shared pool often answers
429 and the stage waits it out; for the whole ITMO corpus that is minutes.

Person dedup runs through the resolver: a logistic model separates and merges
the confident pairs itself, and the LLM (`PAUK_PERSON_RESOLUTION_MODEL`)
decides the rest. That is why the stage needs `OPENROUTER_API_KEY`; with
`PAUK_PERSON_RESOLUTION_ENABLED=false` it runs on the old rules, without an
LLM.

Resolver cost and duration depend on corpus size, cache hits and concurrency.
Verdicts are cached in `llm_person_resolution_cache` and survive pair
renumbering after merges, so a resumed run reuses completed decisions.

The `dedup` stage folds duplicates within one group. Deduplicating the whole
graph is a separate command (section 3).

## 3. Graph

```bash
uv run pauk publish graph --group testrun     # per group
uv run pauk dedup graph                         # whole graph
```

Resolver progress is in the log (`person resolution qwen_first: N/M`).
Runtime depends on graph size and the verdict cache. Merges it held back and deferred pairs go to
`data/cache/dedup_candidates_graph.jsonl`.

## 4. Update the web

```bash
uv run pauk cache export
uv run pauk gui build
```

For a local preview, run `npm ci` and `npm run dev` in
`pauk/gui/web/`, then open the URL printed by Vite. For a static build, run
`npm run build` there. Vite includes
the generated private data in `dist/`.

On the server, the worker writes `~/pauk/gui/itmo`, while nginx serves
`~/pauk/site/itmo/main`. Publishing a reviewed frontend build is a separate
approved operation; a map rebuild does not replace the live site. Follow
[deployment](architecture/deploy.md#static-site-and-reports), including
permissions on JSON and shared reports. `scripts/deploy.sh` targets the
legacy screen server and does not update the Compose site.

## 5. Verification

Graph counters:

```bash
uv run python -c "from neo4j import GraphDatabase; from pauk.settings import settings as s; d=GraphDatabase.driver(s.neo4j_uri,auth=(s.neo4j_user,s.neo4j_password)); ses=d.session(); print({l:ses.run(f'MATCH (n:{l}) RETURN count(n) AS c').single()['c'] for l in ['Publication','Repository','Person','Department']}); d.close()"
```

## 6. Catching up a partial run

What did not finish is visible from:

- groups in Mongo versus what was published to the graph;
- graph counters versus Mongo (fewer in the graph means a group is not fully
  published);
- the distribution of stage statuses (`_processing` is a field in every
  document holding the status of each stage):

  ```bash
  uv run python -c "from pymongo import MongoClient; from pauk.settings import settings as s; import collections,pprint; db=MongoClient(s.mongo_uri)[s.mongo_db]; c=collections.Counter(); [c.update({(k,(v or {}).get('status')):1 for k,v in (p.get('_processing') or {}).items()}) for p in db.persons.find({},{'_processing':1})]; pprint.pprint(dict(c))"
  ```

  Statuses: `completed` / `completed_empty` / `failed` / `not_started` /
  `not_applicable`.

Targeted catch-up:

| Situation | Command |
|---|---|
| a stage did not finish / has `failed` | `uv run pauk enrich <stage> --group <group>` (takes non-completed rows) |
| redo `completed` rows too | add `--force` |
| only specific ids | `--input ids.txt --entity <entity>` |
| group not fully published | `uv run pauk publish graph --group <group>` |
| duplicates after a top-up | `uv run pauk dedup graph` |
| graph changed, web is stale | `cache export -> gui build` |

`--entity` accepts the keys of `PreparedStore.COLLECTIONS`: publications,
persons, departments, organizations, repositories, github_profiles, repo_links.

Rows with a wrongly recorded `author_names=completed` are first planned with a
read-only script, because `Person` is global and one shared file for one group
would not cover all ids:

```bash
uv run python scripts/plan_author_names_repair.py --out data/reports/author-names-repair
```

Take a `snapshot_mongo.py` snapshot before running the commands the script
prints. Run them sequentially, then re-run the planner to confirm zero
remaining rows, publish the affected groups and rebuild cache and web.

## 7. Promote to production

After the copy checks out, repeat sections 2-5 against production: in the
repository's `.env`, restore the production database addresses (from the
server's Compose env file) instead of the local ones.

On the server, settings come from `~/pauk/secrets/pauk.env` and are passed
explicitly by Compose. Keep Mongo and Neo4j selection consistent. Switching
only `MONGO_DB` leaves the shared Neo4j graph unchanged; it is not an isolated
stand. Accounts, sessions, overrides and review decisions also live in Mongo
and must be accounted for when replacing that database.

After an approved configuration change, recreate the relevant services with
`docker compose --env-file ... -f deploy/compose.yml up -d`; a plain restart
does not apply a changed container environment. Rebuild the image as well if
code changed. Check the worker queue before recreating it. Publish the static
site separately after inspecting the generated data.

Stop the local containers when done. To resume later, use `docker start` with
the same container names.

```bash
docker stop pauk-mongo-local pauk-neo4j-local
```
