# `pauk/gui/`: the map

**What it covers:** how a graph snapshot becomes a layout and JSON for the
site, and how the site itself is organized.

**Files:** the `pauk/gui/graph_builder/` package (`builder.py`,
`authorship.py`, `departments.py`, `layout.py`, `nodes.py`, `edges.py`, `public.py`,
`grants.py`, `config.py`, tests in `tests/`) and the site in
`pauk/gui/web/`.

Of the `pauk/gui` chain, only `pauk/cache/export.py` touches Neo4j;
`pauk/gui/` reads a finished snapshot from disk, not the database (see
[cache.md](cache.md)).

## `builder.py`: snapshot to layout to JSON

```bash
pauk gui build [--cache data/cache/graph_snapshot_<dd-mm-yyyy>.json] [--out-dir ...] [--seed 42]
```

By default it takes the newest snapshot from `data/cache/` and writes to
`data/gui/` (`pauk.settings.Settings.gui_dir`), into two subfolders. Every
file is written atomically through `AtomicWriter` (`pauk.storage`).

- `graph-data.json`: the summary for the map: the department table, nodes
  (`key`, `kind`, `dept`, `label`, `rank`, `gx`, `gy` plus one summary
  number) and all edges;
- `authors-detail.json`, `repos-detail.json`, `pubs-detail.json`: extended
  fields that the site loads lazily after the map.

**Publication versions.** `EdgeBuilder` reads `pub_versions` from the snapshot
and emits `version_edges` containing `{s: version_pid, t: pid, bucket?}` for
`status == "same"`, with both publications present on the map. Acceptance may
come from the version rules or manual review; the map does not require a
human answer for a rule-confirmed pair. Pending, missing
and unknown statuses are excluded even if an LLM approved the candidate. Old
snapshots without this table yield an empty array. Review/LLM metadata never
reaches this collection; `pub_edges` still means shared authors and `all_edges`
still means authorship. The snapshot must be refreshed and GUI data rebuilt to
pick up new review decisions.

On the Publications tab, accepted version links bypass `minSharedAuthors` but
respect node filters and the usual edge zoom threshold. `core/data.ts` combines
publication edges by unordered pair: a version and a shared-author link draw
one line without overwriting the real shared-author weight. The card shows
IS_VERSION with its original direction and clickable endpoints, alongside
shared authors when applicable; a version-only link has no numeric weight.
The same pair index supports selection URLs, including reversed endpoints.
Publication cards list both outgoing ("Version of") and incoming ("Related
versions") links, with clickable publication titles and a localized, readable
bucket label. The bucket is carried by the summary edge, so this information
is available before detail files finish loading. Missing buckets in older
site JSON get a neutral label; unknown future buckets do not expose raw rule
IDs. The legacy `PubDetail.versions` deduplication ledger is not treated as
confirmed version links. Public data explicitly whitelists `s`, `t` and
`bucket` on these edges; review and LLM metadata stay private.
Older site JSON without `version_edges` continues to work.

Both folders contain all four files. Maps, Quick Search and the sandbox show
surnames with spaced initials from the structured Person fields. If neither
language has a surname, the display name is kept in its original order.
Cards and search terms retain full names. Alternate spellings stay private. `public.py::to_public` assigns
sequential author keys. The public cards omit the
Service section. The exporter remaps edges, whitelists fields and strips
emails and scraped author blocks from abstracts. The source snapshot and
private output remain intact. `npm run build:public` selects `data/gui/public`
and emits `dist-public` with relative URLs; the default build uses private
files. `scripts/publish_pages.sh` validates and uploads the public data for
GitHub Pages. The layout stages are `authorship.py`, `departments.py`,
`layout.py`, `nodes.py` and `edges.py`.

**Loading and filters.** Detail files load independently through `core/details.ts`.
A failed request leaves summary data available and shows an error with Retry,
both globally and in the affected card. Successful loads update publication
labels and an already-open search without resetting its query. Sidebar lists
use the same node visibility predicate as the map. Global search covers all
entities; selecting a hidden node enables only the filters needed to reveal it
and announces the changed filters. Explicitly hiding a selected node still clears
the selection.

**Narrow screens.** At widths up to 900 CSS pixels, the list/filter panel and
information card overlay a full-width map. The bottom buttons toggle each panel;
a selected result opens its card. The backdrop, close button and Escape dismiss
the panel. The map retains positive dimensions even while a panel is open.

For an isolated data build, `PAUK_GUI_DATA_DIR` overrides the frontend's
`data/gui/` root. Vite selects `public/` or `private/` below that root by
build mode; it does not copy the other scope. `pauk similarity build` writes
its selected-profile data to `<run>/site/`, which can be used directly as
this root without replacing the ordinary map data. See [cli.md](cli.md).

An optional `pauk gui build --similarity <neighbors.json>` adds candidate
neighbors to repository detail cards. The input snapshot fingerprint must
match exactly; malformed pairs and missing IDs abort the build. The public
output keeps only neighbor IDs and cosine scores, and the card labels these
as possible matches by description. No threshold is imposed here: choose
the selection in `pauk similarity neighbors` and validate it before
publishing. The candidate list by itself does not change map edges or layout.
Adding `--similarity-edges` exports these pairs as `semantic` repository
edges without changing any layout inputs or coordinates. Adding
`--similarity-layout` instead also includes their weight (0.5 times the
cosine score) in the repository layout, preserving the earlier experimental
behavior; it implies exporting the edges. Both flags require `--similarity`,
and map edges require positive scores. Existing repository edges remain
after their ordinary top-K cut. The edge card shows
the original cosine separately from the combined edge weight. This is an
experimental layout, not a calibrated relevance classification.

The repositories tab has independent filters for shared publication, ITMO
contributor, author of related papers, owner and semantic similarity. An
edge stays visible while any of its reasons is enabled. Ordinary reasons
start enabled and semantic similarity starts disabled. Legacy edges without
reasons remain visible. Filters operate on exported pairs, without reranking,
recalculating weights or moving nodes. A direct link to a hidden repository
edge enables its first reason and announces the change. Explicitly hiding
the selected edge clears the selection.
Semantic-only edges are dashed and use the theme accent; mixed edges are
solid. Hover shows all reasons (including disabled ones) and the original
cosine; only a selected repository edge has a persistent map label.
Reasons from ordinary pairs discarded by the baseline top-K do not carry
over to a semantic-only addition. Disabling semantic similarity therefore
restores the exported baseline pairs, including when a dense ordinary group
had weaker connections before its top-K cut.
The repository edge programs keep a wider picking area for thin lines;
`SemanticEdgeProgram` uses screen-space WebGL dashes and continuous picking,
so the gaps remain clickable. The hover explanation uses safe DOM
text and is cleared on navigation, camera and view-setting changes.
Repositories without an enriched name use the final repository URL path
segment as their label, then their opaque key if no usable URL is available.
Older exports with empty labels also fall back to keys in the frontend and
edge tooltips. Map labels over 28 characters are shortened with an ellipsis;
their length does not remove the endpoint names from the tooltip.
Sigma allows transient zero-size containers while a browser pane is hidden;
its resize observer restores canvas dimensions when the pane becomes visible.

For a controlled comparison, build the same snapshot with the same seed
into separate output directories, first without similarity and then with
`--similarity PATH --similarity-edges`. All author, publication and repository
node rows, including `gx`/`gy`, must be identical. Toggle semantic visibility
in the second site; enabling it does not recalculate ForceAtlas2. Publication
reasons still use `IMPLEMENTS`, not bare `MENTIONS_LINK` occurrences.

**External authors.** The export takes every `Person` (with `is_itmo`) and
every `AUTHORED`. A publication reaches the map if it has at least one ITMO
author, along with all its authors. External coauthors follow the same
department rule and get the same statistics, with `is_itmo: false` on the
node; the site uses it to hide them behind the "Show external authors"
filter (off by default). Only ITMO authors go into ForceAtlas2: there are
roughly three times as many external ones, and laying them out together
smeared the department clusters. An external author is placed at the
centroid of their ITMO coauthors (weighted by shared papers) with some
jitter (`layout.py::place_external_authors`), so the filter does not move the
ITMO map. Publication layout and department-to-department links also use ITMO
authors only. An external author with no ITMO publication is left out of the
graph. For a collaboration paper with more than `hyperauthor_pub_size`
authors (`config.py`), coauthor edges are built only from ITMO authors
rather than every pair, which would otherwise produce millions of pairs. A
snapshot row without `is_itmo` is rejected as incompatible before layout;
rebuild older snapshots with `pauk cache export`.

**Department assignment (`departments.py`):**
- a publication gets the majority vote of its authors (only ITMO authors
  vote, since only they have `BELONGS_TO`); the full list is in `depts` and
  one primary department in `dept` for colour;
- an author gets the department of their most recent publication;
- a repository gets the majority of the departments of the publications it
  implements, else `DEVELOPED_BY`, else the majority of its ITMO
  contributors' departments.

Ties are broken by id, deliberately not by global popularity: otherwise big
departments would pull in everything contested and grow on their own.

**Repository groups (`departments.py::repo_groups`).** A department is known
for fewer than half of the repositories, so the repositories tab is coloured
by group: the department, else the owning GitHub organization, else the
`fields` of the publications it implements. An org or field group smaller
than `REPO_EDGES.group_min` does not count, and a personal account never
forms a group. A department group uses the department's own id; org and
field groups get ids after the department table
(`graph-data.json["repo_groups"]`), so department selection, regions and URLs
on the site handle them without a separate branch
(`core/data.ts::groupIdOf` and `groupsById`).

**Grants (`grants.py`).** Authors write the grant numbers in
`Publication.funding` inconsistently (`Project 075-15-2019-1896`,
`075-15-2019-1896?`, different dashes), and some are cut short (`18-19-`,
`075-15`). `add_grant_keys` adds a normalized `grant_key` to every `funding`
entry in `pubs-detail.json`. A truncated number that is a prefix of exactly
one other number merges with it; a prefix shared by several numbers (`075-15`
is a common prefix of Ministry of Science contracts) gets `null`. Programs
(`Priority 2030`, `Horizon 2020`) currently count as grants. The site builds
a grant-to-publications index from `pubs-detail.json`
(`core/data.ts::grantIndex`): a number on a publication card opens a grant
card listing its publications, with CSV export.

**FA2 layout (`layout.py::fa2_blended_layout`).** Three separate
ForceAtlas2 runs, one each for authors, publications and repositories, each
with its own proximity measure: authors use shared publications, shared
repositories and sparse "same department" edges; publications use shared
authors, with the top-K strongest links per publication; repositories use
four signals (below). All three go through `fa2_blended_layout` and
`spread_min_distance`.

FA2 runs only on the giant connected component. Disconnected components
just repel each other without bound, and after scaling the real content
collapses to a point in the middle. Everything else (small components,
singletons) is blended in afterwards, with jitter on a coarse occupancy
grid. A final `spread_min_distance` pass (using `scipy.spatial.cKDTree`)
pushes nodes apart where they are closer than a minimum distance. Check the
layout visually: the metrics do not reflect how the result looks.

ForceAtlas2 comes from `fa2_modified` with the Barnes-Hut approximation
(`layout.py::fa2_layout`), not `networkx.forceatlas2_layout`, which builds a
dense n x n distance matrix on every iteration (O(n^2) time and memory) and
does not scale to the author graph. The layout is deterministic: start
positions come from `seed` and the algorithm has no other randomness.

**Repository edges (`config.py::RepoEdges`).** A single shared publication
left most repositories with no edges, so there are four signals, each with a
weight: a shared publication (3), a shared ITMO contributor (2), a shared
ITMO coauthor of their publications (1), a shared GitHub owner (1). A group
of `k` repositories gives each pair `weight / (k - 1)`
(`co_membership_weights`); groups larger than `group_cap` are dropped, and
each repository keeps its `top_k` strongest edges. The signals that linked a
pair are recorded in `repo_edges[].via`, and the site shows them on the edge
card.

FA2 iteration counts and edge thresholds live in `config.py`; constants used
by exactly one function (`COORD_MIN`/`COORD_MAX`, `STRANDED_JITTER`/
`STRANDED_MIN_SEP`) live directly in `layout.py`.

## `pauk/gui/web/`: the site

TypeScript + Vite; the map uses Sigma.js (graphology).
`vite.config.ts::publicDir` points at `data/gui/private/`, so the data is
picked up both by `npm run dev` and by the build.

```bash
cd pauk/gui/web
npm ci
npm run dev        # local
npm run build      # dist/: static files together with the data
npm test && npm run typecheck && npm run lint
```

Layers in `src/` (import order is enforced by eslint-boundaries: a layer may
import only from itself and the layers below): `contracts` (JSON shapes,
mirroring the generator) then `core` (the `Store` state, config, i18n, data
loading) then `map` (graph population, department regions) then `features`
(tabs, panel, filters, search, selection) then `app` (entry point).

Initial navigation reads the URL after graph data and selection/reveal
subscriptions are ready, before the first history replacement. Direct links
and refresh therefore restore the same tab/selection as Back/Forward;
detail files enrich the selected card later without changing navigation.
Empty or unknown tabs retain the menu default. Publication-edge links use
the combined version/shared-author pair index, including reversed endpoints.
Tab lookup is an own-key Map: prototype-like slugs such as `constructor` or
`__proto__` are unknown and open the menu. Filter controls keep their DOM across
ordinary state notifications; incoming values update checked/value labels
without discarding an unrelated pending slider edit. Rebuild/unmount cancels
old debounces. Hidden-author reveal reacts to node-selection/navigation changes,
not explicit filter toggles, so the first checkbox click can hide the selected
author and the existing graph logic clears that selection. Restoring an edge
while zoomed out beyond `edgeZoomThreshold` focuses the camera inside that
threshold so the selected edge is visible on the map; clicking an already
visible edge leaves the camera in place.

### Navigation and search

- The three tabs share the same map renderer and camera. Quick Search shows five
  matching rows per page within the active tab, respects its node filters
  and sits at the bottom of the sidebar.
- Global search opens with the sidebar button or `/`. An empty query lists the
  largest departments. Matches are grouped by entity type with distinct shapes.
  Each group previews three results and expands with **Show more**. Enter in the
  search field selects the first result and Escape closes the search.
- Selection opens a detail card. Longer lists and abstracts expand in place,
  with **Show less** below the expanded content. The toolbar back button
  restores the previous tab's selection, filters, camera and expanded
  neighborhoods after a tab jump.

### Graph display

- **Sandbox** opens a workspace with its own selection. Open it from the menu
  or map header, or transfer all retained nodes with **To sandbox** next to
  **Keep branches**. The workspace survives closing and reopening in the same
  page session. Adding a node without a direct link requires confirmation and
  distinguishes an indirect path from a disconnected node.
  Sandbox navigation uses `?view=sandbox`. Leaving a map releases its
  renderer and graph. Columns view also releases the sandbox renderer.
  The screens share loaded snapshot data and retain view state.
- The sandbox indexes the snapshot's author, publication and repository edges
  in the browser. It includes all repository signals independently of the
  main map filters. Suggestions, routes and direct connections show the
  reasons for a repository pair and its cosine score when available.
  Distance is the shortest number of hops between two nodes,
  ignoring direction and weights. The path can include nodes outside the
  workspace. Graph view uses Sigma for the camera, picking and labels. It
  lays out the selected nodes in connected components, draws their direct
  edges and uses a distinct shape for each node type. Columns view groups the
  same nodes by type.
  Selecting a node shows its general information. Route details appear when
  the selected node differs from the starting node.
  Both views share the selection and workspace. Undo and redo cover workspace
  edits and use a separate history from map navigation.

- **Keep branches** accumulates the neighborhoods of nodes on the same
  explored branch. Selecting a node outside the accumulated neighborhood
  starts a new branch. **Connected only** hides nodes outside the active
  neighborhoods. Clearing the node selection or opening a new tab view turns
  it off. Back and Forward restore it with the saved tab view.
- **Show isolated authors** includes authors with at most one publication,
  no counted coauthors and no repository links. External coauthors count
  when **Show external authors** is enabled.
- **Display settings** has sliders for edge and label visibility, node size,
  region visibility and minimum nodes per region. The sandbox keeps its own
  values below the neighbor list and draws regions from the sandbox layout.
  Slider values apply after release and a short pause. Edges and node labels
  are eligible at or below their thresholds (`0.01–0.25` on the maps and
  `0.01–2.00` in the sandbox). Labels that would overlap are suppressed.
  Regions fill and show their labels above the region threshold
  (`0.25–1.00`, default `0.25`) and are interactive on the map tabs.
- The controls at the bottom left zoom out, show the camera ratio, and zoom
  in. A smaller ratio means a closer view. Clicking the ratio resets the
  camera. Camera movement redraws the viewport, with graph processing on
  edge-threshold crossings or when entering region mode clears node hover.

There is no database health tab on the site: the graph checks
(`pauk/admin/checks.py`, run and statistics in `pauk/admin/graph_stats.py`) are
shown by the "Здоровье БД" (database health) page of the admin panel
(`pauk/admin/health.py`); see [../admin-panel.md](../admin-panel.md). In those
queries an ITMO employee is `p.is_itmo`, not a label;
`tests/unit/test_checks.py` checks every label and relationship type in the
queries against the schema.

On the server, the worker writes these files under `~/pauk/gui/itmo/`, while
nginx reads a separate built site at `~/pauk/site/itmo/main/`. A data rebuild
does not publish a release. Publishing must also make generated files readable
by nginx; atomic JSON output starts with mode 600. See [deploy.md](deploy.md).

## `ops.html`: operations interface

The separate Vite entry `src/app/ops.ts` mounts `features/operations/`.
It reuses the map's themes and branding, with top navigation for service
status, backups, site releases and operation logs. It reads open `/api/ops/` endpoints without accounts or sessions and does not
simulate results.
The dedicated OPS image builds without map data and serves `/ops/` from FastAPI.
The map remains a separate nginx service. See [ops.md](ops.md) for execution,
permissions and deployment configuration.

Backup dates use Moscow calendar days; labels refresh with server polling.
Unsupported mobile devices see a desktop-only screen and do not poll the API.
`npm run build` emits both `dist/index.html` and `dist/ops.html` for local checks;
production OPS and map builds select only their own entry.
Visual rules and screen rationale: [../design/ops.md](../design/ops.md).
