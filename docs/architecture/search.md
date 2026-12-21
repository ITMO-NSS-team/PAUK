# `pauk/search/`: natural language questions to graph

**What it covers:** How question in Russian/English is converted to Cypher query for graph

**Files:** `pauk/search/*.py`

## Overview

Depending on the search strategy, the question may be of type:

- **Graph search** — querying graph relationships and node properties.

- **Semantic search (RAG)** — retrieving entities relevant to a research topic.

- **Mixed search** — combining semantic retrieval with structural graph constraints.

## Basic workflow components:
```
  → Determine type of search (question) type
  → Resolve named entities (when required)
  → Construct Cypher query (when required)
  → Orchestrate graph queries and semantic retrieval
```

Different Text-to-Cypher approaches implemented in this workflow, **in reverse chronological order**:

[LLM-based Cypher generation](#llm-generation-baseline)

[Cypher template combination](#old_cypher-templates)

How [RAG](#rag) is used:

<a id="llm-generation-baseline"></a>
## LLM-based Cypher generation

**Files:** `llm_baseline.py`, `t2c_run.py`, `entities.py`,
`t2c_metrics.py`.

Unlike the template-based approach, the LLM generates Cypher
directly instead of selecting predefined query templates.
Entity resolution and semantic retrieval are handled separately.

### Workflow

```text
Natural-language question
  → LLM generates a JSON query plan
  → Plan validation (retry once on failure)
  → Entity resolution
  → Route by question type
      ├─ graph → Bind entity IDs → Execute Cypher
      ├─ rag   → Semantic retrieval
      └─ mixed → Semantic retrieval
               → Bind retrieved and resolved IDs
               → Execute Cypher
  → Structured results
```

For evaluation purposes, mixed queries are executed with
pre-labelled relevant IDs instead of retrieved IDs, allowing
Cypher generation and semantic retrieval to be evaluated
independently.

### Query planning

Implemented in `llm_baseline.py`.

The planner converts a question into a structured JSON plan:

| Field | Description |
|---|---|
| `type` | Search strategy: `graph`, `rag`, `mixed` |
| `answer_type` | Expected result format: `list`, `scalar`, `table` |
| `entities` | Named persons and departments to resolve, with corresponding Cypher parameter names |
| `rag` | Semantic search targets and keywords |
| `rag_param` | Parameter receiving relevant entity IDs for mixed queries |
| `cypher` | Generated read-only Cypher query; null for RAG-only questions |

The LLM generates query logic but does not generate graph node IDs.

The system prompt contains:

- Graph schema: node labels, properties and relationship directions.
- Domain-specific rules consistent with gold answer labelling.
- Question types and JSON output contract.
- Keyword generation rules shared with the RAG subsystem.
- Few-shot examples outside the validation bank.

The generated plan is validated using Pydantic. Validation
checks the required fields, consistency of the search strategy,
Cypher parameters and read-only restrictions.

An invalid or missing response triggers one additional LLM
attempt. If both attempts fail, the question is marked as
an invalid plan.

### Query execution

Implemented in `t2c_run.py`.

**Entity resolution** (`entities.py`) is shared by both
Text-to-Cypher approaches. Named persons and departments
are matched against local name indexes using normalization,
transliteration and fuzzy matching.

The resolver accounts for initials and alternative spellings.
ITMO entities are preferred by default. The best candidate
is selected automatically, while ambiguity is recorded.
An unresolved entity prevents further Cypher execution.

**Cypher execution** is performed in read-only Neo4j
transactions with a configurable timeout. Resolved IDs
are passed as query parameters.

Query results are normalized into one of three formats:
a scalar value, a list of first-column values, or a table.

**Evaluation-specific execution.** The baseline runner
processes the validation bank in three stages:

1. Generate and validate plans.
2. Resolve entities and execute graph and mixed queries.
3. Build semantic retrieval pools for RAG and mixed questions.

For mixed questions, the Cypher input consists of IDs
with relevance grades >= 1 from existing judgments.
Semantic retrieval pools are evaluated separately.

### Evaluation

Implemented in `t2c_metrics.py`.

Graph and mixed query results are compared against gold
answers obtained from manually constructed Cypher queries.
Semantic retrieval is evaluated against relevance judgments.

Questions are divided into four evaluation categories:
`graph`, `mixed`, `rag`, `no_answer`.

#### Validation dataset

The validation bank contains 180 natural-language questions.
Questions and gold answers are stored in `data/search/validation/`.

**Important:** the validation dataset is snapshot-specific.

The CURRENT dataset is labelled against the FOLLOWING Neo4j DUMP:

`20261206T205301Z-aaffb7/neo4j.dump`

To reproduce the experimental results, use this EXACT snapshot.

**Question bank (`questions.csv`):**

| Field         | Description | Notes |
|---------------|---|---|
| `id`          | Unique question identifier | Format: `q<number>t<group>`, e.g. `q101t1`. Groups: `t1` — graph, `t2` — mixed, `t3` — RAG |
| `question`    | Original natural-language question | Input to the query planner |
| `question_en`  | English translation of the question | |
| `type`        | Question category: `graph`, `mixed`, `topic*`, `code`, `no_answer` | `topic*` and `code` correspond to RAG questions |
| `answer_type` | Expected answer format: `list`, `scalar`, `table` | `list` for RAG questions; empty for `no_answer` |
| `targets`     | Comma-separated RAG target types: `persons`, `publications`, `repositories` | Empty for graph questions |
| `expected`    | Description of what constitutes a relevant answer, used for relevance judging | Empty for graph questions |
| `expected_en` | English version of `expected` | Empty for graph questions |
| `entities`    | Named entities requiring resolution, represented as `[{kind, name, role}]` | Empty for purely thematic questions |

Only the question text is passed to the query planner.
The remaining fields are used for validation and evaluation.

`no_answer` is an evaluation category, not search type

**Gold answers (`gold_graph_mixed.json`):**

For graph and mixed questions, the gold file contains resolved
entity IDs, manually constructed Cypher queries and reference
answers in the corresponding answer format.

For mixed questions, both gold and generated Cypher queries
receive the same set of IDs with relevance grades >= 1.

**Semantic relevance judgments:**

- Mixed questions: `mixed/judgments_luna.json`.
- RAG questions: `judgments_luna_new.json` and
  `judgments_qwen50_new.json` under `data/rag/runs/validation/`.

#### Answer quality

Each question receives a score in [0, 1] and a binary
strict pass indicator.

The runner checks required judgments before planning. If a built pool lacks
grades for a scored target, its score and strict result for that judge are
unavailable and excluded from the averages.

**Cypher metrics:**

- EM — exact match.
- EM@10% — exact match with a 10% relative tolerance
  for numeric values.
- F1 — set-based matching for lists and row-based matching
  for tables (with numeric tolerance).

**Semantic retrieval metrics:**

- nDCG@50.
- F1@50.

Retrieval metrics are averaged across the expected target
types. The selected variant for baseline scoring is
`full@qwen3:hybrid:en+kw`.

| Question category | Score | Strict pass |
|---|---|---|
| Graph | EM@10% for scalars; F1 for lists and tables | EM@10% for scalars; EM otherwise |
| RAG | (nDCG@50 + F1@50) / 2 | RAG strict condition |
| Mixed | (EM + EM@10% + nDCG@50 + F1@50) / 4 | RAG strict condition and Cypher score >= 0.9 |
| No answer | 1 for a correct empty answer, 0 otherwise | Score = 1 |

For mixed lists and tables, both EM terms in the score
are replaced with F1.

The RAG strict condition requires, for every target type:

- Recall of grade-2 items >= 0.9 (relative to the maximum
  possible number of such items in the top 50).
- Share of grade-0 items among returned top-50 results <= 0.1.

The overall macro score is the mean of the category scores.

#### Error classification

Errors are classified independently of answer quality.
Only the first error in pipeline order is recorded.

| Class | Description |
|---|---|
| 1 | Invalid or missing query plan |
| 2 | Incorrect question type |
| 3 | Unresolved or incorrectly resolved entity |
| 4 | Incorrect RAG targets |
| 5 | Rejected Cypher query |
| 6 | Neo4j failure or timeout |

A question without a classified error may still receive
an incorrect or partially correct answer.

Median and p95 are also calculated for LLM token consumption
and processing time. Processing time includes planning,
entity resolution and Cypher execution, excluding RAG
pool construction.

#### Experimental results

These results use the Neo4j snapshot from 2026-12-06.

| Question category | Questions | Mean score | Strict pass rate | Pipeline error rate |
|---|---:|---:|---:|---:|
| Graph | 38 | 0.588 | 55.3% | 18.4% |
| Mixed | 24 | 0.667 | 4.2% | 25.0% |
| RAG | 89 | 0.633 | 5.6% | 6.7% |
| No answer | 29 | 0.828 | 82.8% | 17.2% |
| Overall | 180 | 0.679 | 28.3% | 13.3% |

The table reports Luna-based evaluation. The overall score
is a macro-average across the four question categories;
the overall strict pass rate is calculated across all questions.

With Qwen50 judgments for RAG questions, the RAG score is
0.627, the RAG strict pass rate is 11.2%, and the overall
macro score is 0.677.

**Error distribution:**

| Error class | Graph | Mixed | RAG | No answer | Total |
|---|---:|---:|---:|---:|---:|
| 1 — Invalid plan | 0 | 0 | 0 | 1 | 1 |
| 2 — Wrong question type | 0 | 0 | 4 | 0 | 4 |
| 3 — Wrong entity | 7 | 1 | 0 | 2 | 10 |
| 4 — Wrong RAG targets | 0 | 5 | 2 | 2 | 9 |
| 5 — Cypher rejected | 0 | 0 | 0 | 0 | 0 |
| 6 — Neo4j failure | 0 | 0 | 0 | 0 | 0 |
| No classified error | 31 | 18 | 83 | 24 | 156 |

**Computational cost per question:**

| Metric | Median | p95 |
|---|---:|---:|
| LLM tokens | 3,933.5 | 4,056.05 |
| Processing time, s | 3.370 | 14.015 |

**Main findings and limitations:**

- Entity resolution is the main source of classified errors
  (10 out of 24), followed by incorrect RAG targets (9 out of 24).
- Both rejected Cypher queries had an earlier entity-resolution error.
  The table reports the first error for each question.
- Low strict pass rates for RAG and mixed questions indicate
  that retrieval quality remains a major limitation.
- Successful pipeline execution does not guarantee a correct
  answer: answer quality is evaluated independently.
- Mixed query scores measure Cypher generation on pre-labelled
  relevant IDs and semantic retrieval separately, rather than
  end-to-end mixed search quality.


### Running the baseline

[Как получить данные для макета PAUK](../search-for-mocks.md)

For a live question, use `uv run --extra rag --extra search pauk search t2c-ask "Who works on microscopy?"`.
The runner in `ask.py` needs OpenRouter, Neo4j, local name indexes for named
entities and the full Qwen3 RAG profile for semantic questions. It uses the
current year and skips validation files, judges and answer generation.
RAG returns ranked IDs per requested target. Mixed queries bind live IDs to
`rag_param` before executing Cypher. Both use `full@qwen3:hybrid:en+kw`;
`--top-k` defaults to 50 per kind. If the best dense match for a kind is
below the model threshold, the entire kind is dropped before ranking authors.
Counts in mixed answers are therefore limited to the retrieved candidates.
See the [CLI reference](cli.md#llm-based-cypher-generation) for run files.

#### Prerequisites

On the `feature/text-to-cypher` branch, from the project root:

```bash
git pull
uv sync --extra rag --extra search
```

Required:

- `OPENROUTER_API_KEY` and `NEO4J_*` configured in `.env`.
- Neo4j database matching the validation dataset snapshot.
- All 9 RAG indexes available in Neo4j.
- Search indexes built under `data/search/`.
- Validation data and relevance judgments available
  (see directory structure below).

Check RAG indexes:

```bash
uv run --extra rag pauk rag profiles
```

Build search indexes if missing:

```bash
uv run --extra rag pauk search build-index
```

#### Commands

Smoke test on a single question, without retrieval pools:

```bash
uv run --extra rag pauk search t2c-run --run smoke --ids q101t1 --no-pool
```

Full validation run:

```bash
uv run --extra rag pauk search t2c-run --run <name> 2>&1 | tee <name>.log
```

Approximate runtime: 30 minutes on GPU, 1.5 hours on CPU.

Calculate metrics:

```bash
uv run --extra rag pauk search t2c-metrics --run <name>
```

Optional `t2c-run` arguments:

| Argument | Description |
|---|---|
| `--ids q001t3,q002t3` | Run selected questions only |
| `--no-pool` | Skip retrieval pool construction and exclude previous pools from scoring |
| `--replan` | Regenerate previously saved plans |
| `--timeout 30` | Cypher transaction timeout in seconds (default: 30) |

Re-running with the same run name reuses valid plans from
`plans.jsonl` if the LLM model and prompt have not changed.
Failed plans are regenerated. A new run name starts a new
experiment.

#### Data and run artifacts

```text
data/search/
├── batch/                       # Template-based approach runs
├── readmes/
├── validation/
│   ├── mixed/
│   │   └── judgments_luna.json  # Mixed question relevance judgments
│   ├── runs/
│   │   └── <run_name>/
│   │       ├── mixed/           # Mixed retrieval pools and metrics
│   │       ├── rag/             # RAG retrieval pools and metrics
│   │       ├── answers.jsonl    # Query execution results
│   │       ├── errors.csv       # Error distribution
│   │       ├── keywords.json    # Planner-generated keywords
│   │       ├── metrics_questions.csv  # Per-question metrics
│   │       ├── plans.jsonl      # LLM plans, raw responses and usage
│   │       ├── run.json         # Run summary
│   │       └── summary.json     # Aggregated evaluation metrics
│   ├── gold_graph_mixed.json    # Gold Cypher queries and answers
│   ├── keywords.json            # Manually labelled keywords
│   ├── questions.csv            # Validation question bank
├── departments.json
├── manifest.json
├── persons.json
├── publications.json
├── publications.npy
├── repositories.json
└── repositories.npy
```

Search indexes and embeddings are generated by
`pauk search build-index`.

Additional files required for semantic retrieval evaluation:

```text
data/rag/runs/validation/
├── judgments_luna_new.json
├── judgments_qwen50_new.json
└── variants.txt
```

The manually labelled `validation/keywords.json` is not used
by the current baseline: retrieval keywords are generated by the
query planner.

Each line of `answers.jsonl` corresponds to one question:

| Field | Contents |
|---|---|
| `id`, `question` | Question identifier and text |
| `plan` | Generated query plan |
| `planner` | Model, prompt ID, attempts, token usage and planning time |
| `entities` | Resolved entities with IDs, labels, matching scores and ambiguity flags |
| `params` | Bound Cypher parameters |
| `answer` | Cypher answer in the gold answer format |
| `error_class`, `error` | Execution error class and description |
| `seconds` | Planning, entity resolution and Cypher execution times |

For RAG-only questions, `answer` is null: retrieval results
are stored in `rag/pool.json`.

<a id="old_cypher-templates"></a>
## Cypher template combination

**Files:** `llm.py`, `plan.py`, `templates.py`, `pipeline.py`,
`reader.py`, `batch.py`.

An earlier experimental Text-to-Cypher approach based on
a predefined set of parameterized Cypher templates.
The LLM selects a template and extracts query parameters
instead of generating Cypher directly.

### Workflow

```mermaid
flowchart TD
    Q([Natural-language question]) --> LLM["LLM: select template and extract parameters"]
    LLM --> PLAN["Validate query plan"]
    PLAN --> ER["Resolve named entities"]
    ER --> CHECK{"Entities resolved?"}
    CHECK -- No --> ERROR["Resolution error"]
    CHECK -- Yes / not required --> TYPE{"Template ID"}

    TYPE -- "1–5" --> CYPHER["Select predefined Cypher query"]
    CYPHER --> BIND["Bind parameters"]
    BIND --> EXEC["Execute Cypher"]
    EXEC --> POST["Filter and aggregate results"]

    TYPE -- "6–7 / none" --> LEGACY["Topic retrieval / profile pipeline"]
    TYPE -- "8–10" --> MIXED["Retrieve publication candidates and apply graph constraints"]
    LEGACY --> RANK["Subgraph extraction and ranking"]
    MIXED --> RANK
    RANK -- "Text requested" --> ANSWER["Compose text with the LLM"]

    POST --> RESULT([Return results])
    RANK -- "Text skipped" --> RESULT
    ANSWER --> RESULT
```

The expected template is checked only for batch CSV rows with a not-null `type`.

### Template-based query planning

The approach defines 10 question types, divided into
three search strategies:

| ID | Search strategy | Question type |
|---|---|---|
| 1 | Graph | Persons by attributes and affiliation |
| 2 | Graph | Publications and publication statistics |
| 3 | Graph | Co-authorship |
| 4 | Graph | Repositories and contributors |
| 5 | Graph | Person–publication–repository patterns |
| 6 | Semantic | Persons relevant to a research topic |
| 7 | Semantic | Publications relevant to a research topic |
| 8 | Mixed | Topic search restricted by department |
| 9 | Mixed | Topic search with repository-related constraints |
| 10 | Mixed | Topic search restricted by publication period |

Templates 3 and 5 are further divided into subtypes
(`3a`–`3e` and `5a`–`5c`, respectively).

The LLM produces a structured query plan containing:

- Template ID and template-specific parameters (`params`).
- Named entities requiring resolution (`entities`).
- Topic phrases for semantic retrieval (`core`).
- Common search filters (`filter`).

The plan is validated against template specifications
defined in `plan.py`, including allowed targets, parameters,
filter fields and operators.

Questions that cannot be represented by the available
templates are assigned `template = "none"`.

Named entity resolution is shared with the
[LLM baseline](#query-execution).

### Query execution

Implemented in `pipeline.Engine.ask()`.

For graph templates (1–5), a predefined Cypher query is
selected based on the template, subtype and resolved entities.
The query is executed through `GraphReader`.

Python filters the returned rows, assembles entities and their links, and
computes metrics before applying the requested ordering and limit.

For `ratio`, `filters` define the denominator and `ratio_filters` select the
numerator from it, with `null` returned for an empty denominator.

Templates 6–10 start with semantic retrieval and use the same subgraph ranking
(`retrieval.py`, `ranking.py`). Templates 8–10 constrain the retrieved
publications before ranking. Template 8 checks author membership in the
specified department. Template 9 checks the requested repository relationship
and repository filters, with an optional department constraint. Template 10
restricts the publication period. Templates 9 and 10 work without a named
entity. Templates 6–10 were outside the reported graph-template experiment.

The response contains retrieval candidates in `entry_points` and ranked
results limited by `--top` in `sections`, including with `--no-llm-answer`.

### Preliminary results

The 16.10.2026 experiment covered 120 questions for graph templates 1–5.

44 questions resulted in errors (36.7% of the test set).

| Error cause | Share of errors |
|---|---:|
| Template resolution failure | ~25% |
| Incorrect template selection | ~65% |
| Named entity resolution failure | ~10% |

The error distribution was obtained through manual analysis.
Answer quality metrics such as EM and F1 were not calculated.

The results are therefore not directly comparable with
the evaluation of the LLM-based baseline.

**Main limitations:**

- Limited coverage of natural-language questions by
  predefined templates and supported parameters.
- Dependence on correct template classification.
- Additional implementation effort required to support
  new query patterns and combinations of constraints.
- Incomplete execution support for some parameters
  accepted by the query planner.

### Running the experiment

Labelled test questions are stored as CSV files under
`pauk/search/tests/`.

This directory is excluded from Git because it contains
sensitive data.

The labelled dataset can be checked using
`pauk/search/validate_questions.py`.

The legacy pipeline requires search indexes generated by:

```bash
uv run pauk search build-index
```

Run the experiment from the project root:

```bash
uv run pauk search batch <test_file_name> --force
```

Without `--force`, previously obtained results may be
reused when the batch options have not changed.

Each run gets its own directory under
`data/search/batch/<name>_<timestamp>/` (or under the directory passed to
`batch --out`). If the name and timestamp collide, a numeric suffix
distinguishes the runs.

| File | Contents |
|---|---|
| `results.jsonl` | Full pipeline results with plans as JSON objects, resolved entities, answers and timings |
| `review.csv` | Per-question results for manual review |
| `run.log` | Execution logs |

Build a pool for an exact run using the `run_dir` reported by `batch`:

```bash
uv run pauk search pool --run <run_dir>
```

Without `--run`, `pool` selects the most recently completed run under
`data/search/batch/`. Earlier batch files remain on disk. A rerun
can carry over review marks from them and recomputes answers whose
plans were stored as strings.

The review CSV contains three fields for manual evaluation:
`correct`, `broken_step` and `comment`.


<a id="rag"></a>
## RAG
In the LLM baseline, the RAG subsystem (`pauk.rag.retrieve.Rag`)
is initialized in `build_pools()` in `pauk/search/t2c_run.py`.

Retrieval pools are constructed via `pauk.rag.evaluation.build_pool()`
using the target entity types and keywords generated by the query
planner for RAG and mixed questions.
