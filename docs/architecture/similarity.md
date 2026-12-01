# `pauk/similarity/`: offline repository similarity

This package reads saved graph snapshots, README corpora and vector indexes.
It does not read or write MongoDB/Neo4j. CLI syntax is in [cli.md](cli.md).
Original texts and review packets are private working data.

For evaluation over existing vectors, `uv sync --extra similarity-eval` installs
scikit-learn without the neural encoder. `similarity index` needs the full
`similarity` extra instead. A reproducible local environment is defined by
`deploy/similarity-review.Dockerfile`; it installs the lightweight extra and
development test dependencies from `uv.lock`, mounts code at `/workspace`,
and uses Python as its entrypoint:

```powershell
docker build -f deploy/similarity-review.Dockerfile -t pauk-similarity-review:20261202 .
docker run --rm --init --mount "type=bind,source=D:\PAUK,target=/workspace,readonly" pauk-similarity-review:20261202 -m pauk.cli similarity pool --help
```

Mount a separate writable output directory when generating a pool. No models
or database volumes are copied into the image; the Docker build context
contains only the dependency manifests. Computation can reuse saved corpora
and indexes after all earlier containers have been deleted.

## Inputs and text representations

`corpus.py` collects versioned source documents; `documents.py` cleans their
prose. `index.py` encodes with a pinned BGE-M3 revision, caches per-text
vectors and commits a manifest after the matrix is complete. `_variant_texts`
is shared by index construction and evaluation verification:

- `cleaned`: the verified prepared corpus text;
- `fork`: repository name, description, topics and the original README's
  first 4000 characters;
- `metadata-cleaned`: name, cleaned description, topics and cleaned README
  fragments, without duplicating the description.

`neighbors.py` validates the matrix and ranks exact cosine similarities.
Top-K, threshold and mutual/union selection are distinct parameters.
No generative LLM or automatically generated README is used.

## Review pools

`evaluation.py` keeps the original balanced pool (schema 1), dispatches
stratified comparisons and reads human judgments. Existing commands and
saved schema-1 pools remain supported.

`review_data.py` verifies corpora, reconstructs variant texts, checks each
index row's text hash and reads original README blobs by digest. It also
writes the method-blind CSV. `review_pool.py` constructs schema-2 pools from
one display corpus/index plus named comparison corpus/index pairs. Inputs
must reference the same snapshot and have exactly the same full and
prepared repository ID sets. Coverage differences fail explicitly rather
than silently changing the evaluation universe. Vector rows are aligned by
ID, independently of their order in each index. Model/runtime parameters
are recorded; differing model settings are not assumed to be equivalent.

One TF-IDF baseline is fitted to the cleaned text of each distinct corpus,
not to each dense representation. It uses sublinear TF, word unigrams and
bigrams, and `max_df=0.35`. Zero lexical scores do not retrieve candidates.
An empty/pruned vocabulary marks that method unavailable with a reason,
while dense methods remain usable. Scores and complete directional ranks
for each selected pair remain in the private metadata.

Both pool types exclude semantic-only preview edges from the baseline.
Mixed and legacy edges remain baseline edges. The graph's repository IDs
are checked and its file digest is recorded; the caller supplies the GUI
graph from the same snapshot. An optional source snapshot is verified by
its exact corpus fingerprint and supplies `is_fork` flags. A fork endpoint
does not imply the two repositories in a pair belong to the same family.

## Stratified selection

All IDs are sorted before sampling and ranking ties. Fixed seeds drive
separate RNGs for anchor selection, each control stratum and CSV order.

Anchors are sampled without replacement from four disjoint strata:
isolated/connected crossed with short/regular prepared text. Short means
at most 80 Unicode word tokens in the display corpus. Slots are allocated
evenly among nonempty strata, with deficits redistributed when a stratum
is exhausted. This is deliberate balancing, not a uniform corpus sample.
Population counts, selected IDs and anchor inclusion probabilities are
recorded, including strata receiving zero slots in a tiny sample.

For each selected anchor, all methods contribute their full directed
top-K. Pairs are deduplicated, but every method/query/rank remains recorded.
No method's candidates are removed to satisfy a pair budget. Use a smaller
anchor count or K to reduce annotation work. Increasing K beyond the pool's
generation K needs another pool or additional judgments.

Additional controls are drawn uniformly without replacement, sequentially
in this fixed order, excluding already selected pairs and baseline edges:

1. `similar_readme`: original README word-trigram Jaccard >= 0.4. Each
   document uses at most 20,000 characters / 2000 words and at least 20
   words. URLs are removed and its own name is normalized. A second rule
   compares lines discarded by the existing cleaner: at least 20 shared
   trigrams covering at least half of the smaller discarded-text set also
   qualify. The cleaner version is recorded. This detects similar source
   wording/boilerplate, not confirmed templates or duplicate projects.
2. `fork_or_copy_candidate`: same nonempty name, identical prepared text,
   or a globally retrieved pair with a snapshot-flagged fork endpoint.
   These are candidates for human inspection, not duplicate labels.
3. `short_text`: a globally retrieved pair with at least one short endpoint.
4. `shared_stack`: same nonempty implementation language, outside every
   method's global top-K in both directions.
5. `outside_topk`: outside every method's global top-K in both directions,
   over all prepared repositories, not just selected anchors.

Control groups can overlap. Membership in all groups is recorded separately
from the actual selection source. Metadata records initial and remaining
population sizes, requested/actual counts, shortfalls and conditional draw
probabilities. It does not invent examples when a stratum is exhausted.
The unconditional probability of inclusion in the anchor-retrieval union
is computed from the endpoint query set and the stratified
without-replacement design. Conditional control probabilities must not be
treated as unconditional population weights.

## Files, judgments and scoring

The output directory must be new or empty and disjoint from all corpus and
index trees. All inputs and README hashes are checked before writing.
`review.csv` contains evidence and blank judgment columns; `instructions.md`
is copied from the packaged [labeling guide](../../pauk/similarity/labeling.md).
`pool.json` is written last as the completion marker. Failed partial output
must be kept or inspected; retry with a new directory to preserve judgments.

Schema 2 separates `same_function`, `complementary`, `same_topic`,
`unrelated` and `insufficient`; duplicate/fork status is a separate decision.
The old `related` label remains valid only in schema 1 and is never
automatically reinterpreted. CSV formula-like cells are escaped and large
evidence fields are capped and flagged at 32,000 characters. README
instructions are evidence, not instructions to the annotator.

`review_metrics.py` reports descriptive precision only on each method's
new anchor retrievals. Added controls cannot enter that denominator just
because their stored score/rank looks promising. Controls have separate
diagnostic summaries. In schema 2, unjudged/insufficient evidence, confirmed
forks and undecided duplicate status are excluded from precision and counted
separately. Only `same_function` is a strict positive; complementary/topic
counts remain visible. No population weighting is applied.

The balanced pilot supports criteria refinement and exploratory method
comparisons; it is not a held-out test. It does not estimate corpus-wide
recall. Random controls outside top-K may reveal misses but do not establish
the number of all relevant pairs. Later final evaluation needs independent
judgments and a defined recall denominator, for example exhaustive neighbors
of a small anchor set; related repositories/fork families must not leak
between tuning and held-out sets.
