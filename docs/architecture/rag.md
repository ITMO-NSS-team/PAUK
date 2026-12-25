# RAG over the graph (`pauk/rag`)

**What this covers:** finding experts from a free-form question via vector and
full-text search in Neo4j, assembling experts along graph relationships, an
LLM answer citing retrieved sources; building profile indexes and validation
with ablations.

**Files involved:** `pauk/rag/*.py`, `pauk/sources/github.py`
(`get_readme`), `pauk/urls.py` (`github_owner_name`); on disk —
`data/rag/` (README cache, vector cache, profile manifests, validation runs;
directory in `.gitignore`).

## Flow

```
question
  │ extract_keywords (LLM) or query_keywords from outside → English keywords
  │ embedder.encode / escape_lucene
Neo4j: profile's vector index + full-text index   retrieve: dense | bm25 | hybrid
  │ top-k publications and repositories with scores
Neo4j: AUTHORED, CONTRIBUTED_TO                  experts: Σ relevance² over a person's works
  │
LLM                                              answer: text with [n] only on retrieved sources
```

By default both BM25 and the encoder receive the question's English keywords,
not the question itself (see "Search modes" and the results below); if the LLM
fails, search runs on the question as is with a note in `notes`. RAG does not
apply filters (years, departments) — that is the text-to-Cypher template layer.
The answer context (`answer`) includes the first sources of each kind plus the
best work of every shown expert, even if deeper: an expert without a citable
source is not passed to the model.

## Index profiles (`profiles.py`)

A profile defines which node fields make up the embedded text. It is the unit
of an ablation: two profiles differing in one field are built side by side and
compared on the same questions.

| Node | Fields |
|---|---|
| `Publication` | `title`, `abstract`, `fields` (OpenAlex domains), `journal`, `full_text` (first 2000 characters) |
| `Repository` | `name`, `description`, `readme` (cleaned head, ≥20 words), `readme_raw` (as GitHub serves it), `implemented` (titles of the papers it implements) |

Presets: `full` (the reasoned choice) and variants changing exactly one thing
in it — `no_readme`, `raw_readme`, `no_implemented`, `with_fields`,
`with_full_text`, plus the lower bound `title_only`. An arbitrary profile is
set via `--publication-fields` / `--repository-fields`.

Why this `full` (data as of 2026-10-06): 81% of papers have an abstract (median
1030 characters — fits the model window entirely); repositories have short
descriptions (median 65 characters), there are no `topics` in the graph at
all, and 384 of 409 have a README, which is almost always more informative than
the description; 14 repositories have neither description nor README, 11 of
them implement a paper — they are found only by `implemented`. Records of
types `paratext`, `peer-review` and figures without an abstract (`other`,
`dataset`) are not indexed: a short caption like "Graphical Abstract" is close
to any vague question.

## Storage in Neo4j (`graph.py`, `index.py`)

Per node of profile `p` and model `m`: `rag_text_p` (composed text shared by
all models), `rag_vec_p_m` (float32, via `db.create.setNodeVectorProperty`),
`rag_hash_p_m` (sha1 of the model and text). Indexes: `rag_vec_p_m_<label>`
(vector, cosine, one per model) and `rag_text_p_<label>` (Lucene full-text, one
per profile — BM25 does not depend on the model; BM25 ranking, analyzer
`english`: English stop words and stemming; a Russian question reaches it via
English keywords).

- `pauk publish` writes nodes through `SET n += ...` and does not touch `rag_*`.
  If a node's text changes, its hash stops matching, and the next `pauk rag
  index` recomputes only that node.
- Therefore a separate step is needed after publishing: `pauk rag status` shows
  how many nodes are new, changed and emptied per built profile (without
  loading the model), `pauk rag sync` recomputes only those. Without
  `--all-models` one model from `PAUK_RAG_EMBEDDING_MODEL` is taken — the
  production one; with `--all-models` — all built profile/model combinations,
  and `--profile` with `--model` narrow that list.
  A new repository with `has_readme` and no cached README counts as `new`
  (stale): `sync` fetches the README via `--fetch-readmes` and only then builds
  the text; an already indexed node without cache is not rebuilt (otherwise the
  text would lose the README) — including with `--fetch-readmes`: if the fetch
  failed, `sync` stops instead of building text without the README. If a
  repository has `has_readme=False`, the cached README is ignored. `sync` owns
  the Neo4j connection itself if `graph` is not passed. Besides hashes, `status`
  and `sync` check that all required vector and full-text indexes exist, are
  `ONLINE`, and match the config they were built with: node properties survive
  index deletion (moving between instances, manual `DROP`), while a vector
  index of another dimensionality stays `ONLINE` but silently finds nothing.
  If such an index is unusable while embeddings are up to date, `sync` recreates
  it from stored properties without recomputing embeddings — both a missing
  index and a non-`ONLINE` one (`FAILED`), or one with the wrong
  dimensionality/analyzer. Dimensionality is taken from the manifest or from
  one stored vector; if there is nowhere to take it (an old manifest without
  `dimensions` and no stored vector), `sync` stops with an error and asks for a
  full `pauk rag index` instead of loading the model. `status --check` returns
  1 on an unusable index.
- Profile text is shared by all models, while vectors and hashes are per model.
  Indexing with one model rewrites the shared text the others were built from:
  their dense search runs on the old text while BM25 already uses the new one,
  and the mismatch lasts until their own `sync`. In production we keep one
  model; the others are ablation artifacts and are dropped after experiments
  (`pauk rag drop`).
- Vectors are cached on disk by text hash (`data/rag/vectors/`): profiles with
  identical publication fields do not re-embed 13 thousand abstracts.
- `pauk rag drop --profile p` removes the profile's properties and indexes
  entirely, `--model m` only the vectors of one model. The manifest is
  `data/rag/profiles/p@m.json`.
- `queryNodes` of a vector index returns cosine mapped to [0, 1] as
  (1 + cos) / 2 (and `SEARCH`, which queries it, does the same); this does not
  matter for ranking, but does for reading raw scores.

## Search modes (`retrieve.py`)

- `dense` — vector index; finds by meaning, including a Russian question
  against an English abstract.
- `bm25` — full-text index over the question's words (Lucene operators are
  escaped: `RT-DETR` is not "RT without DETR"). A Russian question against
  English text matches only by names and numbers — an expected limitation of
  the mode, not a bug.
- `hybrid` — both result sets at depth 2k, each min-max normalised,
  0.7·dense + 0.3·bm25; `--fusion rrf` — reciprocal rank fusion by rank.

Keywords: by default `ask` extracts them itself (`extract_keywords`, cache in
`data/rag/keywords.json`). Calling code that already has them passes them in
`query_keywords` — this is how the text-to-Cypher planner gets them in its own
LLM call and saves a second one. The rules are shared: `KEYWORDS_RULES` is
inserted into the planner prompt. Validation (`pool`) always extracts keywords
itself, so the metrics are about `extract_keywords`; the planner's keywords
should be compared with them on the same sample before trusting them.

Experts (`Rag.experts`): a person's score is the sum over their retrieved works
of (relevance normalised within a kind)²; a repository weighs 0.5 of a
publication. The square makes one exact work outweigh several adjacent ones.

## Empty answer

Vector search always returns nearest neighbours, even if the graph has nothing
on the topic. Therefore each model has a `min_score` threshold (`models.py`, on
the index scale (1 + cos) / 2): if the best match of a kind is below the
threshold, `ask` drops that kind from the results, and if everything is empty
answers "nothing found on this topic" without an LLM call (`--no-abstain`
disables).

The threshold is not set from validation but from separate questions on topics
absent from the graph (`data/rag/calibration/offtopic.csv`, 40 questions): it
is the 95th percentile of their best matches, i.e. about 5% of such questions
still get an answer (`pauk rag calibrate --variant …`). The threshold is valid
only for the query it was calibrated on — for default `ask` that is keywords
in both BM25 and the embedder. On validation, which calibration never sees,
`pauk rag metrics` prints the number of correctly and wrongly empty answers.
An answer here counts as empty as `ask` produces it: a kind is dropped by its
best match, and the answer is empty when both kinds are below the threshold.

Validation 2026-10-16 (100 questions, variant `hybrid:en+kw`, profile `full`):

| model | `min_score` | correctly empty out of 11 no-answer | wrongly empty out of 89 |
|---|---|---|---|
| Qwen3-Embedding | 0.770 | 8 | 1 (0 for `raw_readme` and `no_readme`) |
| Arctic-Embed-L v2.0 | 0.696 | 6 | 0 |
| BGE-M3 | 0.798 | 9 | 11 |

## Validation (`evaluation.py`)

A variant is `profile[@model]:mode[:options]`, options joined by `+`: `en` —
keywords in BM25, `kw` — keywords in the encoder, `rrf` — rank fusion (e.g.
`full@qwen3:hybrid:en+kw`; without `@` — bge-m3). Questions are read from the
shared bank (`questions.csv`), which also holds graph (`q…t1`) and mixed
(`q…t2`) questions — they are routed by a separate pipeline; by default only
the semantic group `q…t3` is taken. The group is determined from the `id`, not
from `type` (`no_answer` occurs in every group); rows without such an `id` —
for example off-topic questions for `calibrate` — are all kept. The mixed
question pipeline builds its pool with the same code: `pauk rag pool --groups 2
--keywords-file <its keywords.json> --run-dir <its directory>` (`--run-dir` is
also accepted by `judge`, `tails`, `metrics`); manual keywords are keyed by the
question's `id`, by default from `data/rag/keywords.json`. All variants answer
all questions; top-k persons, publications and repositories are pooled together
(TREC pooling), and only the pool is judged (0/1/2). A question without a
single relevant item of a kind is excluded from that kind's metrics. Cutoffs
are set by `--k` (default 5 and pool k) and cannot exceed the k the pool was
built with: deeper there is neither a result nor judgements. Recall@k is
pooled: the denominator holds relevant items found by at least one variant, not
all relevant items in the graph, so it is inflated and useful for comparing
variants, not for estimating completeness. `compute_metrics` gives P@k, R@k,
nDCG@k, MRR, judged@k per kind and variant (only for the kinds the question asks
for — the `targets` column), and with `--baseline` a sign test over questions
(wins, losses, two-sided p) on nDCG at the largest cutoff. Agreement of two
judges (`--judge X --against Y`, without `--against` — with manual judgements
`judgments.json`): exact agreement share, Cohen's κ, weighted κ and its 95%
interval bootstrapped by question.

## LLM judging

The judge (`judge_pool`) grades publications and repositories one per request
with the `JUDGE_SYSTEM` prompt (methodology text, 2026-10-16): the question,
the relevance rule and one item — for a publication, title, abstract and the
first 3000 characters of the full text; for a repository, name, description and
the first 3000 characters of the README as is (not cleaned: the README ablation
must not be judged through its own preprocessing). The judge does not grade
people: their grade is the maximum of their works' grades, computed by code.

For external audit, next to the judgements are `judge_<judge>.config.json`
(model, prompt text and id, limits, runs) and `judge_<judge>.log.jsonl` — every
request with the exact message, raw response and tokens. One judgement file —
one judge: another model or prompt does not write into the same `--judge`.

The pool stores the keywords the variants searched with (`keywords`: text, LLM
and prompt id), so it does not depend on the `keywords.json` cache. Judges are
never shown the keywords: a judge reading the system's own rewrite would grade
by it.

If a person entered the results through a work not in the question's pool (a
repository in a question about people), the pool stores it in `extra`, and the
judge grades it too: a person's grade always rests on judged works.

For reasoning models (GPT-6 Luna) use `--reasoning-effort minimal`: the model
thinks within `max_tokens`, and without it the answer can arrive empty.

Pool depth is 50. It was chosen from tails (`pauk rag tails`, run `tails`):
10 questions of different types, 21 variants, pool depth 100. The rule "depth =
last relevant item" gave 100: on broad topics partially relevant works go to
the end of the list. At depth 50 the pool covers 94–100% of directly relevant
(grade 2) works on narrow, deep, code and paraphrased questions and 55–68% on
broad ones — for them recall is incomplete at any reasonable depth.

Runs in `data/rag/runs/`: `validation` (100 questions, 25 variants, judges
`qwen50` and `luna`), `human_check` (6 questions, 184 works — manual judgement
for kappa against the judges), `tails` (depth measurement), `conditions` (6
questions with a year or department constraint — for the template layer; RAG
does not solve them).

## Commands

```bash
uv run pauk rag readmes --seed data/search/readmes       # README cache (network only for missing ones)
uv run pauk rag index --profile full                     # build / update a profile
uv run pauk rag index --profile no_readme
uv run pauk rag index --profile full --model qwen3       # same profile, another model's vectors alongside
uv run pauk rag profiles                                 # presets, fields, what is built
uv run pauk rag ask "who works on federated learning" --no-answer   # qwen3, keywords in BM25 and in the encoder; --no-dense-keywords, --no-keywords
uv run pauk rag ask "who works on federated learning" --keywords "federated learning" --no-answer   # own keywords, no LLM call
uv run pauk rag pool --run validation --variants "$(cat data/rag/runs/validation/variants.txt)" --k 50
uv run pauk rag pool --run validation                    # without --variants: the same variants already in the pool
uv run pauk rag judge --run validation --judge qwen50 --workers 12          # judge from PAUK_LLM_MODEL
uv run pauk rag judge --run validation --judge luna --model openai/gpt-6-luna --reasoning-effort minimal --workers 12
uv run pauk rag judge --run validation --judge luna --model openai/gpt-6-luna --reasoning-effort minimal --limit 10   # trial
uv run pauk rag metrics --run validation --judge qwen50 --baseline full:hybrid:en+kw --k 10,50
uv run pauk rag metrics --run validation --judge luna --against qwen50    # + agreement of two judges
uv run pauk rag metrics --run human_check --judge qwen50                  # agreement with manual judgements
uv run pauk rag tails --run tails --judge qwen        # position of the last relevant item per variant -> pool depth
uv run pauk rag drop --profile no_readme
```

## Embedding models (`models.py`)

`--model` on `index`, `ask` and `drop`; by default — `PAUK_RAG_EMBEDDING_MODEL`
(`Qwen/Qwen3-Embedding-0.6B`, since 2026-10-15). In validation the model is part
of the variant: `full@qwen3:dense`; a variant without `@` is always bge-m3, not
the default model, so judged variants do not change meaning when the default
changes. `Rag.profile` refuses to search with vectors of a model the profile was
not built with: the question and documents must be embedded by the same model,
otherwise search silently returns noise.

| alias | model | parameters | query prefix |
|---|---|---|---|
| `bge` | `BAAI/bge-m3` | 568M, 1024 | — |
| `arctic` | `Snowflake/snowflake-arctic-embed-l-v2.0` | 568M, 1024 | `query: ` |
| `qwen3` | `Qwen/Qwen3-Embedding-0.6B` | 600M, 1024 | `Instruct: <task>\nQuery:` |

`arctic` shares the XLM-R large backbone with bge-m3; `qwen3` is an
LLM-based embedding model. Instruction-tuned models are trained with the task
before the question (documents go without a prefix); without it they degrade
noticeably.

`intfloat/multilingual-e5-large-instruct` was tested and rejected (2026-10-14):
nDCG@10 on persons 0.20 vs 0.65 for bge-m3 in dense mode, losing on 22 of 23
questions. The model gravitates to the language of the question: on a Russian
query whose word means both education and training, the top results are Russian
texts about education rather than English papers on federated learning; an
instruction before the question does not fix this.

Dependency — the `rag` extra (`sentence-transformers`).

## Validation results (2026-10-16)

Run `data/rag/runs/validation`: 100 questions (69 about persons and
publications, 24 about code, 11 without an answer; 6 questions with a year or
department restriction moved to `conditions`), 25 variants, pool depth 50 —
20,121 works. Two judges marked them with the same prompt: Qwen2.5-72B-Instruct
(`qwen50`) and GPT-6 Luna (`luna`). Full tables are in `results_qwen50.md` in
the run; below is nDCG@10 (Qwen / Luna), the baseline is bge
`full:hybrid:en+kw`, p is the sign test on nDCG@10 (Luna):

| variant | persons | publications | repositories |
|---|---|---|---|
| `full:bm25` (question as is) | 0.130 / 0.106 | 0.096 / 0.072 | 0.126 / 0.104 |
| `full:bm25:en` | 0.797 / 0.782 | 0.719 / 0.678 | 0.690 / 0.689 |
| `full:hybrid` (without keywords) | 0.749 / 0.721 | 0.615 / 0.576 | 0.570 / 0.543 |
| `full:hybrid:en+kw` (baseline) | 0.823 / 0.806 | 0.726 / 0.697 | 0.721 / 0.706 |
| `full@arctic:hybrid:en+kw` | 0.895 / 0.876 | 0.817 / 0.783 | 0.764 / 0.744 |
| `full@qwen3:dense:kw` | 0.910 / 0.905 | 0.823 / 0.795 | 0.792 / 0.777 |
| **`full@qwen3:hybrid:en+kw`** | **0.902 / 0.905** (p < 0.001) | **0.845 / 0.811** (p < 0.001) | **0.805 / 0.791** (p = 0.003) |
| `raw_readme@qwen3:hybrid:en+kw` | 0.902 / 0.904 | 0.845 / 0.811 | 0.830 / 0.816 |
| `no_readme@qwen3:hybrid:en+kw` | 0.904 / 0.904 | 0.845 / 0.811 | 0.748 / 0.745 |

- Qwen3 is the best and significantly better than the baseline; the order is
  Qwen3 > Arctic > bge-m3.
- Keywords are essential for BM25 (0.13 → 0.80 on persons) and for the bge
  hybrid; they add almost nothing to the bge encoder.
- With a strong encoder BM25 adds almost nothing: dense Qwen3 ≈ hybrid Qwen3.
- README is needed for code search (all models do worse without it). The
  effect of README cleaning depends on the model (Qwen3: raw is better, Arctic:
  cleaned is better, bge: no difference) and on 24 questions is not significant
  after correction for three comparisons.
- Judges agree: weighted κ = 0.78 [0.75; 0.81] on the whole pool (0.67 on 184
  works of `human_check`); the ordering of 25 variants by nDCG@10 matches
  (Kendall τ 0.97 / 0.91 / 0.95), and the best variant is the same for both.
  Luna is stricter: its values are 0.01–0.04 lower.
- Limitations: both judgements are LLM; agreement with humans is measured on
  `human_check`; Qwen2.5 both judges and extracts keywords; recall on broad
  topics is incomplete; 24 code questions; one university.
