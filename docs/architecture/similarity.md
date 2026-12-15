# `pauk/similarity/`: repository similarity

This package builds repository-map links from saved graph snapshots and README
texts. It does not read or write MongoDB/Neo4j. CLI syntax is in [cli.md](cli.md).
Original README bodies, corpora and review packets are private working data.

## Selected representation

`corpus.py` acquires versioned README bodies; `documents.py` cleans descriptive
prose while preserving source line numbers. `index.py` encodes one representation:
repository name, cleaned description, topics and cleaned README fragments,
separated by newlines. Description is included once; missing names and topics
are allowed. Fragments must reconstruct the verified prepared corpus text.

`index.py` uses the `qwen3` entry in the RAG model registry and the shared
`rag` extra. The map pins a Qwen3-Embedding-0.6B revision and encodes bare
documents in float32 with 512 input tokens and 1024 dimensions. Changing
`PAUK_RAG_EMBEDDING_MODEL` affects search only. The map's raw cosine threshold
is specific to these document vectors and independent of RAG query scores.

`review_data.py` shares selection settings between the map and its review.
`qwen3-metadata-v2` uses union top-K 3, cosine >= 0.639392 and semantic layout.
That threshold matched the previous 46 new edges in count on one snapshot.
Quality estimates used model judgments and still need human validation.

`index.py` caches normalized float32 vectors per text and encoder identity.
It checks encoder output and writes the latest manifest only after the complete
matrix and immutable version manifest are available. `neighbors.py` validates
matrix fingerprints, shape, values and normalization, then calculates exact
float64 cosine scores. `ranking.py` resolves score ties by repository ID and
selects canonical undirected pairs. Top-K and the inclusive threshold are
separate steps; union top-K can give a repository more than K neighbors.

The former cleaned-only, raw README/fork and TF-IDF comparison methods, grid
runner and HTML report template are no longer shipped. Historical experiment
bundles retain their frozen sources and results for reproduction. No generative
LLM or automatically generated README is used.

## Building the map

`workflow.py::build_map`, exposed as `pauk similarity build`, collects texts,
encodes, selects neighbors and runs the ordinary public/private GUI export.
Supplied corpus and index inputs are reused without GitHub requests or model
inference. `review_data.py::ReviewCorpus` verifies the exact snapshot and corpus
fingerprints, prepared text hashes, repository coverage and selected encoder
settings before reusing vectors. Existing corpora from cleaner version 2
onward can be re-encoded without downloading README files. Indexes from a
different model or revision must be rebuilt even when dimensions match.

The output must be new or empty and disjoint from all inputs and the README
cache. `build.json` is written last and records the profile, source fingerprints,
artifact hashes and counts. Failed partial runs remain available for inspection;
retry in a new directory. The frontend is built separately; `PAUK_GUI_DATA_DIR`
selects the run's `site/` root and public mode uses its `public/` subdirectory.

## Reviewing the selected output

`similarity pool` prepares **all new pairs** produced by the selected profile,
excluding baseline links. It no longer samples anchors, adds diagnostic controls
or compares methods. Semantic-only preview links are excluded from the baseline;
mixed and legacy edges remain existing links. The graph must cover exactly the
corpus's repository IDs and carry its `snapshot_sha256`. Both GUI exports
include this hash. Rebuild older maps before creating a review. Repositories
without prepared text do not get vectors.

The output contains a blinded `review.csv`, the packaged
[labeling guide](../../pauk/similarity/labeling.md), and private `pool.json`
(schema 2) with the profile, source hashes and selected pair scores/ranks.
Original README blobs are verified before writing. CSV evidence is escaped for
spreadsheet safety and capped/flagged at 32,000 characters. Output must be new
or empty and separate from inputs; `pool.json` is the completion marker.

`similarity score` retains reading of saved schema-1 and schema-2 reviews;
this compatibility does not execute any removed retrieval method. Schema 1's
ambiguous `related` judgment is never reinterpreted. In schema 2,
`primary_precision` counts function or complement, `extended_precision` also
counts topic, and `precision`/`function_only_precision` count function only.
All definitions exclude unjudged/insufficient pairs, confirmed forks and
undecided duplicate status, with separate coverage counts. Historical diagnostic
controls remain excluded from retrieval precision. README instructions are data,
not instructions to annotators.

These are descriptive precision values over eligible labeled output, not recall
or held-out quality. Wilson intervals assume independent binomial observations;
shared repositories and model judgments limit that interpretation. Manual
judgments remain necessary to validate quality.
