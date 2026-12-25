# Scripts in `scripts/`

**What it covers:** an index of one-off and helper utilities: what each does,
when it is needed, and whether it writes anything. Details live in the
scripts' own docstrings and are not repeated here.

**Files:** the whole `scripts/` directory.

General rule: a script is something that did not fit in the pipeline because
it needs a human decision (a curated list), covers a gap in a stage (a
repository the stage does not reach), or repairs data already written
(cleanup after a bug fix). Regular work is done by `pauk` from
`pauk/cli.py`, not by these files.

The "Writes" column is the one thing worth knowing before you run a script.

## Server operations

| Script | What it does | Writes |
|---|---|---|
| `publish_pages.sh` | Validates public map data, uploads the `pages-data` release asset and waits for the Pages workflow; see [ops.md](ops.md) | GitHub release and deployment |
| `deploy.sh` | Legacy screen-based publication to `~/pauk-gui`; does not update the Compose site. Do not use for the active deployment; see [deploy.md](deploy.md) | server |
| `serve_static.py` | Legacy static server used by `deploy.sh`; the active site uses nginx | no |
| `mongo-up.sh` | Legacy standalone Mongo container manager; do not run alongside the active Compose Mongo service | server |
| `systemd/` | Legacy panel/worker units; not used by the Compose deployment | no |
| `snapshot_mongo.py` | Reads prepared collections into Extended JSON with a manifest and sha256; not a full MongoDB backup | output files only |

`snapshot_mongo.py` is the rollback point. Take a snapshot before any
operation that overwrites prepared data; it also prepares the input for the
rehearsal stand. Its default collection list is what the stand imports:
`rehearsal_up.sh` reads the list from the snapshot's manifest instead of
keeping its own, and refuses to start if a file is missing. A rehearsal
without `publications`, `departments` and `organizations` is not a rehearsal:
every author it meets is created anew instead of merged with an existing one.

## Rehearsal stand

| Script | What it does | Writes |
|---|---|---|
| `rehearsal_up.sh` | Brings up a throwaway copy of production: Neo4j from a dump, Mongo from `snapshot_mongo.py` snapshots | local docker |
| `rehearsal_down.sh` | Removes the stand's containers and the volume holding the restored graph | local docker |

Run these from a normal terminal: they need membership in the `docker` group,
which a process started before `usermod -aG docker` does not have.

## Manual data additions

- `index_videos.py <directory>` rebuilds the static publication video index from
  the MP4 filenames. See [Publication videos](deploy.md#publication-videos).

`reassess_membership.py` prepares a reviewable membership correction plan and
can explicitly apply it to MongoDB. It accepts either a complete local JSONL
snapshot (`--snapshot-dir`, containing `persons`, `publications`,
`person_merge_sources`, and `raw`) or an explicit Mongo connection (`--mongo-uri`
and `--db`). It reads all source groups and writes proposed `persons.jsonl`,
original `originals.jsonl`, `summary.json` and a checksummed `manifest.json` to
a new `--out` directory. Connection defaults are never read from `.env`.

Stop collectors, enrichment, merges, admin edits and publication for the entire
plan/review/apply window; take a backup first. A standalone Mongo deployment
cannot atomically freeze all source collections. Planning refuses a detected
concurrent change, and apply checks source fingerprints before and after writing.

From the repository root, with an explicitly selected database and connection:

```bash
uv run python -m scripts.reassess_membership --mongo-uri "$MONGO_URI" --db pauk --out data/reports/membership-plan
```

Review `persons.jsonl` and `summary.json`, then copy the summary's `plan_id` into
`PLAN_ID`. Validate without writes, then apply the same reviewed plan:

```bash
uv run python -m scripts.reassess_membership --mongo-uri "$MONGO_URI" --db pauk --apply-plan data/reports/membership-plan --plan-id "$PLAN_ID"
uv run python -m scripts.reassess_membership --mongo-uri "$MONGO_URI" --db pauk --apply-plan data/reports/membership-plan --plan-id "$PLAN_ID" --apply
```

Apply refuses modified plan files, changed source collections, or stale person
rows before writing. It updates only membership and its source metadata, keeps
groups and unrelated fields, and increments `_version` once per changed person.
Every changed row has a durable original in `membership_reassessments` and a
normal `revisions` entry. Per-person compare-and-set prevents overwriting a
concurrent edit. An interrupted run may already have applied earlier rows;
repeat the exact command to finish pending revisions and remaining rows without
duplicating revisions or version increments. A source-change error requires
stopping writers and generating/reviewing a new plan before publication.

This command does not write Neo4j. After successful apply, publish every affected
group with the existing `pauk publish graph --group <group>` command. Keep the
reviewed plan and backup until the graph has been checked. Do not import
`persons.jsonl` with `write_models`: it would redefine group membership.

Reassessment is a later correction, not an undo of a merge. Splitting a merged
person may therefore refuse to restore older source snapshots until that
correction is reconciled with the originals; it must not resurrect withdrawn
membership evidence. The refusal leaves both stores unchanged.

| Script | What it does | Writes |
|---|---|---|
| `import_curated_repos.py` | Imports a human-labelled `title,repo_url` list into `Repository.publication_ids`, that is, into `IMPLEMENTS`. Two steps: `plan` only reads and saves its decision as JSON; `apply` writes exactly the reviewed plan | `apply`: Mongo |
| `verify_curated_repos.py` | Checks each row of the source CSV against reality: is there a repository node, is there a publication node, is there an edge between them | no |
| `resolve_missing_works.py` | Asks OpenAlex which work a title (absent from the graph) corresponds to; outputs a list of ids for `pauk collect --works-file` | no |
| `harvest_orphan_repos.py` | Collects the people behind chosen repositories in a targeted way, by calling `RepoPeopleStage._harvest`. The `repo_people` stage now walks every row in the collection, so this remains a manual tool for a single targeted run | Mongo |

`verify_curated_repos.py` intentionally does not reuse the matching from
`import_curated_repos.py`: a verifier that shares logic with its subject
cannot catch a bug in that logic.

The import matches existing rows by GitHub ID. When a reused address still
belongs to another repository in prepared data, refresh its address in
`repositories` before importing. If the stored identity or address changes
after planning, `apply` rejects the stale plan. For a legacy rename that
changes the PAUK key, `apply` transfers group memberships before retiring
the superseded row.

Order for a curated list: `plan`, review the report, `apply`,
`harvest_orphan_repos.py`, `pauk publish graph`, `verify_curated_repos.py`.
The verifier flags reused addresses with multiple matches because the CSV
only carries a URL.

When a reviewed plan was applied before curated claim tracking existed, run
`uv run python scripts/import_curated_repos.py backfill --plan <path>`.
Use the plan's original apply group (`--group` if it was overridden).
The command marks existing selected pairs in that group, including pairs
already present before import. It resolves GitHub IDs and unverified legacy
aliases, and reports pairs that need a fresh plan.

The list itself is not in the repository: it is kept by whoever maintains
it, and its path is passed with `--csv`. The flag's default
(`itmo-github-repos.csv` in the repository root) assumes that file sits next
to the checkout.

## Repairing already-written data

| Script | What it does | Writes |
|---|---|---|
| `repair_implements.py` | Removes tracked automatic `IMPLEMENTS` when every citation to that repository was classified and none confirmed it. Ambiguous addresses, unfinished assessments, curated and untracked claims are preserved. Dry run by default, `--apply` writes | Mongo |
| `migrate_source_neutral.py` | Plans/backfills source records (including legacy authors from prepared authorships), identity keys, DOI/person components, references and PDF pointers. It also imports legacy graph-only publications and people into the `legacy-graph` prepared group, then repoints source-record authors through existing graph aliases. Only source-owned raw OpenAlex ORCIDs or existing explicit identifiers become identity keys; enriched `Person.orcid` values are not migration evidence, and conflicting trusted ORCIDs block apply. Dry run by default; `--apply` is resumable and refuses to start while a worker or job is active. During DOI and person-identity folding the complete survivor is persisted before references are repointed and each duplicate is removed, so an interrupted phase can be replayed without losing the duplicate's data. The plan reads Neo4j even with `--mongo-only`, because graph aliases and graph-only rows are migration inputs. Without `--mongo-only`, apply republishes groups, reapplies overrides through the normal graph loader, exports the cache and rebuilds the GUI. Heuristic graph dedup remains a separate explicit command | `--apply`: Mongo, Neo4j and derived files |
| `plan_author_names_repair.py` | Finds invalid completed name parts or, with `--catalog-contradictions`, saved catalog names that disagree with the source. Builds a manifest and unique per-group id files for a targeted `--force` rerun | only `data/reports/` |
| `prune_stranger_profiles.py` | Deletes GitHub profiles harvested only from repositories nobody implements. Dry run by default, `--apply` writes | Mongo |
| `split_publication_versions.py` | Compatibility wrapper for `pauk versions split`: reconstructs distinct-DOI legacy ledger records from their own raw sources. Dry run by default; `--apply` writes and may call external APIs. See [version-candidates.md](pipeline/version-candidates.md#records-the-old-rule-folded). | Mongo, Neo4j |

Publication repair preserves the GitHub ID recorded for each citation when
rebuilding `IMPLEMENTS` and `MENTIONS_LINK`. Repository moves use the same
dependency order as ordinary publishing.

## Catalogs and quality measurement

| Script | What it does | Writes |
|---|---|---|
| `build_department_catalog.py` | One-off generation of a draft catalog of ITMO units from the structure page: faculties, institutes, centers, laboratories | draft in `data/static/` |
| `generate_projects_overview.py` | Builds a Markdown catalog of ITMO projects by year from a complete local graph snapshot; optionally updates a marked page in place | stdout, `--output` file, or `--template` file only; no database/network access |
| `export_link_labels.py` | Exports links (or whole papers) to CSV for manual labelling; the only tooling in the repository for measuring precision and recall of link extraction | no |

### Project overview

Run from the PAUK checkout. The default input is the latest dated graph snapshot
in `settings.cache_dir`; `--cache` selects an explicit snapshot. The generator
never exports or refreshes the graph itself. If needed, create a snapshot
separately with `pauk cache export` (see [cache.md](cache.md)).

```bash
# Markdown list only, without a page introduction; diagnostics go to stderr.
uv run python -m scripts.generate_projects_overview
uv run python -m scripts.generate_projects_overview --cache /path/snapshot.json --output /path/projects.md

# Copy the starter page once, then refresh only its project list in place.
cp scripts/templates/projects_overview.md /path/projects.md
uv run python -m scripts.generate_projects_overview --cache /path/snapshot.json --template /path/projects.md
```

`--output` and `--template` are mutually exclusive. A template must contain
exactly one `<!-- PAUK:PROJECTS:START -->` and one
`<!-- PAUK:PROJECTS:END -->`, each on its own line, in that order. The script
replaces only the text between them, preserving the rest of the page, its line
endings and EOF newline. Repeated runs replace the previous list; an unchanged
page is not rewritten. Malformed input/markers fail before writing. Output uses
an atomic replacement and cannot overwrite the input snapshot. Template updates
copy the existing page's permission bits to the temporary file before replacement
(`os.fchmod` on Unix, falling back to `os.chmod` on platforms without it such as
Windows); they do not change a readable `0644` page into a private `0600` file.

A project qualifies through `IMPLEMENTS` to an ITMO publication, a confirmed
ITMO `CONTRIBUTED_TO` owner, `DEVELOPED_BY` to an existing catalog department,
or a confirmed ITMO GitHub organization owner (`owner_type=organization` on a
GitHub URL). Organization recognition reuses `itmo_organization_status` from
`pauk/pipeline/stages/social_graph.py`: it matches `data/static/itmo_github_orgs.json`
(`StaticStore`, respecting `PAUK_DATA_DIR`), the organization login, and the
exported `GitHubProfile` identity fields (`owner_name`, `owner_description`,
`owner_company`). Personal accounts (`owner_type=user`) and weak signals
(`possible`, e.g. city only) do not qualify. A missing static catalog does not
fail and still allows login/profile recognition.

For each publication author, an explicit `AUTHORED.institution_rors` list takes
precedence over `Person.is_itmo`. It must contain ITMO's ROR; an empty or
external-only list does not qualify. Only an absent/null list falls back to
the person's historical flag. Mentions alone, unknown authors and
contributor-only links do not qualify. There are no discipline, license,
fork/archive, language or popularity filters. Projects without papers can
qualify through ownership, a catalog organization or a department.

One normalized repository URL appears once. This local linear-time grouping
is a presentation guard for legacy snapshots and alternate URL spellings,
not another graph-level identity resolution or a database operation.
A project's year is the earliest known year among its `IMPLEMENTS` papers
and all their transitively connected confirmed versions in `pub_versions`
(`status="same"` only, independent of edge direction). Unconfirmed and dangling
version links do not affect it; `publication_date` is a fallback. The year is
**not** the repository creation date. Unknown years appear under «Без года»,
after dated projects. Years descend; entries are sorted by title.

The earliest titled directly linked paper with a usable address supplies the
entry title and bibliographic link (DOI first, then an explicitly stored source
URL, then OpenAlex). If no addressed paper has a title, an untitled addressed
paper can still supply the link. If no linked paper has an address, the earliest
titled paper supplies the title without a bibliographic link. Selecting a later
paper for its link never changes the project's year. The link label is mapped
from the selected paper's `type` (`article`/`conference-paper`/`review`/
`data-paper`/`software-paper` → «статья», `preprint` → «препринт», `dataset` →
«датасет», `software` → «ПО», `book` → «книга», `book-chapter` → «глава книги»,
`dissertation` → «диссертация»), falling back to the neutral «публикация» for
other or missing types. With no paper title, the entry uses the repository name
and a short existing description. No new descriptions or translations are
generated.

The snapshot must contain `persons`, `publications`, `repositories`,
`authorship`, `repo_pubs`, `repo_persons`, `repo_depts` and `departments`, even if
some tables are empty. `pub_versions` is optional for older snapshots; when
present it must be a valid table. The snapshot is private input: do not publish
it alongside the page. Output contains only public repository metadata and
bibliographic fields — `Person` records (names, GitHub profiles, contacts,
affiliations), internal IDs and raw source provenance are never rendered. The
starter page is intended for `aimclub/open-source-ops` and covers all ITMO
fields, not only AIM/AI/ML. Publishing the generated page is a separate manual
operation.

### Link labelling

`export_link_labels.py` has two modes: `links` measures precision over links
already extracted, and `papers` measures recall, which cannot be seen from the
extracted set. In `papers` mode the links PAUK found are hidden by default:
showing them to the annotator would turn an independent search into a
confirmation and inflate recall. The `pdf_urls` column in `papers` mode holds
all PDF links separated by spaces. `local_pdf` points to a cache file only
after its source inputs and recorded digest have been checked.
