# Publication versions: `IS_VERSION` and `pauk versions`

**What this covers:** why one work can be several Publication nodes, which
signals relate them, how MEDIUM_FUZZY is split further, and how a pair becomes
an `IS_VERSION` edge and a question in the review queue. Nothing here merges.

**Files involved:** `pauk/graph/version_candidates.py` (rules and buckets),
`pauk/graph/version_judge.py` (LLM verdict for MEDIUM_FUZZY),
`pauk/graph/version_link.py` (edges, `pauk versions link`); the CLI wiring is
in `pauk/cli.py`, the job in `pauk/jobs/worker.py`, the answers in
`pauk/storage/review.py` (`publication_version`) and `pauk/admin/review_routes.py`.

## Why this is separate from `dedup`

The `dedup` stage ([dedup.md](dedup.md)) folds publications that share a DOI,
and records with one title only where one of them has no DOI. Two records
under two DOIs are two nodes even with one title: a preprint and its article,
an original and its translation. What relates them is an `IS_VERSION` edge,
and the same goes for the cases where one work has several DOIs **and** a
different title:

- a preprint whose title was edited for the journal (words reordered, the
  subtitle changed);
- a conference paper later extended into a journal article;
- a Russian original and its English translation (Pleiades/MAIK): another
  DOI, another journal, often a title in another language;
- an eLife-style revision under its own DOI (`10.7554/elife.84874.2`) whose
  title differs by an appended note.

Found on the real graph: of ≈460 groups already folded by `dedup`, 81%
carried **two different DOIs**, so the title made the decision, not the DOI.
The same analysis over unfolded publications found ≈400 more likely pairs
(details and method are in the discussion of the `feature/papers-versions`
branch; the numbers are not stored in the repository).

## Why an edge, never a merge

`dedup` treats a name as evidence, not proof (see "Merge policy" in
`pipeline/stages/dedup.py`), and exactly the same holds for a title:
`"Cliques and Constructors in 'Hats' Game. I"` and `"... II"` have an almost
perfect title similarity and share their authors, yet they are two different
papers. And a version is not a duplicate even when it is right: a preprint, a
translation and a journal extension each have their own DOI, venue, text and
sometimes authors. So nothing here writes `merged_ids`: every version keeps
its node, and the pair becomes an `IS_VERSION` edge with the bucket on it.
Confident pairs are accepted automatically under the policy below (`status:
"same"`). Other mergeable pairs become `publication_version` questions in the
review queue (`status: "held"`); a person confirms them (`"same"`) or removes
the edge for good (`"different"`). The historical name `MERGE_BUCKETS` means
eligible version candidates, not permission to collapse Publication nodes.

## Signals and buckets

Candidate pairs come from blocking (a shared author with ≤90 works, a shared
rare title word carried by ≤45 works, a shared arXiv id), and then
`classify_pair()` classifies each pair. An author with >90 works does not drop
out of blocking: among their works, those sharing ≥2 title words that are
rare for this author (≤45 of their works) are paired. Otherwise the most
prolific authors, who have the most preprint/journal pairs, would get none
at all.

| Bucket | Condition | Meaning |
|---|---|---|
| `MISSED_BY_NORM` | titles equal after aggressive normalization (unicode, punctuation), DOIs differ | `dedup` normalization failed (unicode variants `µ`/`μ`, LaTeX, a line break) |
| `DOI_SIBLING` | one DOI = the other + `.vN`/`.N` · title similarity ≥0.75 on ≥4 words after folding · neither record is of type `dataset`/`other`/… | a version of the record under its own DOI (without a similar title, or with a deposit type, it is `SUPPLEMENT_OR_REVIEW`: Cifra `10.60797` and AIP mint such DOIs for an article's figures and tables, whose title is a caption) |
| `PREPRINT_PUBLISHED` | one record on a preprint server, the other not · title similarity ≥0.80 · a shared author · date gap ≤3 years | preprint ↔ publication |
| `RU_EN_TRANSLATION` | Cyrillic in the journal/title of one record and not the other · similarity ≥0.75 · a shared author or abstract similarity ≥0.4 | original ↔ translation (only when the original has an English title: titles are compared as text, not translated) |
| `STRONG_FUZZY` | similarity ≥0.90 · author overlap (Jaccard ≥0.30 or ≥2 shared) · gap ≤1100 days | a reworded title, strong corroboration |
| `MEDIUM_FUZZY` | similarity ≥0.78 · author overlap ≥0.50 or abstract similarity ≥0.45 · gap ≤4 years | the same, weaker: the noisiest bucket, split further below |

Title similarity is `max(word Jaccard, difflib.SequenceMatcher.ratio())` over
the title after NFKD normalization (diacritics removed, Cyrillic kept;
Cyrillic look-alikes of Latin letters inside a Latin word are replaced with
Latin ones) and removal of punctuation and stop words (English and Russian).
The first catches reordered words, the second point edits (a hyphen, an
ending). A Russian title and its English translation share no letters, so
such a pair is not found by the title alone.

Four buckets are not versions but explained look-alike pairs. They get an
edge too, but are never in `MERGE_BUCKETS` and never asked about:

- `ERRATUM`: `"Correction to: …"` / `"Erratum to: …"` / `"RETRACTED: …"` /
  `"Retraction notice to …"`, `"Erratum for: …"`, `"Correction — …"`,
  `"Publisher's Note: …"`, the suffixes `"(Erratum)"` and
  `": publisher's note"`, and records with the
  OpenAlex type `erratum`/`retraction`. The original is matched by the title
  without the marker, and a close one (≥0.75) counts too: an erratum often
  repeats the wording of the translated edition. `for` counts as a separator
  only with a colon and a hyphen only between spaces; otherwise the papers
  `"Correction for motion artifacts…"` and `"Correction-based approach…"`
  would become notices. One title containing the other counts only on whole
  words and only when the shorter one has ≥4 words; otherwise
  `"Correction to: Introduction"` would attach to every paper with
  "introduction" in its title. A notice that does not match the other record
  of the pair does not reach the fuzzy buckets at all;
- `SERIES_NOT_VERSION`: `"Part I"`/`"Part II"`, `"Volume 2"`, a bare section
  number (`"... Applications. II. Applications"`, `"... industries. 2. ..."`,
  `"Lecture notes #2 on …"`), different roman numerals in the same position.
  A bare trailing number or roman numeral is a series only when both titles
  end in one and they differ (`"… COVID-19"` vs `"… COVID"` is not a series);
  an explicit marker (`Part`, `Volume`, `No.`) is enough on one side.
  Different numbers count as a series only when the text before the number
  matches (≥0.9); otherwise `"... Part 3"` and `"... Part 1"` of two
  unrelated series landed here;
- `SUPPLEMENT_OR_REVIEW`: `"Additional file N of …"`, `"Data from: …"`,
  `"Peer Review #…"` whose title actually tracks the other record's title
  (otherwise it is not a pair at all; else every deposit sharing an author
  would land here);
- `COVER`: the publisher's record for an issue cover or a frontispiece, with
  the article's title and authors and a DOI of its own. `"Front Cover: …"`,
  `"Cover Feature: …"`, `"Frontispiece: …"`, the suffix
  `"(Adv. Mater. 13/2022)"`, a record of type `paratext`, or a rubric of up to
  four words before the other record's exact title in the same journal
  (`"Polymer Coatings: <title>"`). Checked before every bucket below it.

The types `software`/`dataset`/`peer-review`/`grant`/`other`/`paratext` reach neither
`MISSED_BY_NORM`, nor `DOI_SIBLING` (a `.N` component of such a type is
`SUPPLEMENT_OR_REVIEW`), nor the fuzzy buckets: software releases and data
deposits have their own versioning (repository dedup handles it), and a
paper-title heuristic says nothing about them.

## Automatic acceptance (`rules-v3`)

`AUTO_CONFIRM_BUCKETS` and `can_auto_confirm_version()` define a separate
acceptance policy after classification. Exact titles alone are insufficient:
`MISSED_BY_NORM` and `DOI_SIBLING` are classified before author/date checks.
All five automatic buckets first require **equal, independently substantive
abstracts**, through the shared `abstract_version_evidence()` helper. Missing,
one-sided, short, boilerplate-only or mismatched text holds a candidate for a
human; it never establishes `different` or removes candidate eligibility.

Abstract equality uses NFC Unicode normalization, HTML entities, known
presentational tags and whitespace normalization, preserving **all** substantive
case. There is no finite whitelist of measurement units: `5 mS` and `5 MS`,
bare/composite units and chemical symbols must not become equal by casefolding.
It does **not** use `_fold_title`: punctuation, numbers, negation and word order
remain. Compatibility folding does not flatten `m²` to `m2`; semantic
sub/superscript markup is not stripped as mere presentation. Raw OpenAlex
abstract normalization also preserves superscripts/subscripts as explicit
`^(...)` / `_(...)` markers, so ingest cannot turn `10<sup>3</sup>` into
plain `103` before the acceptance check sees it. Fenced MathML retains its
separators and child boundaries rather than flattening an ordered pair into
an unseparated product.

Automatic acceptance additionally requires `abstract_provenance` on both
records: the current semantic-parser policy plus a hash of the exact text.
An equal legacy string without that provenance stays held, because its
scientific notation may already have been lost. Replaying the **same** raw
observation with `normalize` regenerates its abstract even when its observation
watermark is unchanged; an older observation cannot replace newer text.
Republish the affected groups before running `versions link` to make the
repaired abstracts and provenance available in Neo4j. A normal link run
reevaluates previous automatic confirmations; human decisions are preserved.

Only legal-fragment recognition and quality word counting ignore case; ordinary case-only abstract
differences deliberately stay held, rather than claiming semantic equivalence.
Only narrow known copyright, Creative Commons and missing-abstract fragments
are removed before checking residual text. Unrecognized or differently worded
scientific text is not treated as equivalent.

The residual abstract on **each** side must meet these explicit engineering
quality floors (`_ABSTRACT_*` constants), not an empirically measured precision
guarantee:

- at least **160 characters**, **24 word tokens**, and **16 distinct words**;
- distinct words / total words **≥0.50**;
- the most frequent word accounts for **≤0.15** of all words;
- the fraction of trigram occurrences belonging to repeated trigrams is
  **≤0.25** (all occurrences of a repeated trigram count, including its first).

Word tokens must contain a letter: numeric padding does not satisfy the word
floors, although every number remains part of equality. These safeguards
reject common placeholders and repetitive padding, but cannot prove that any
arbitrary text is scientific or identify all possible templates. Genuine
translations, rewritten or short abstracts deliberately tend toward review.

Even equal substantive abstracts do not automatically join two known
**conference** venues. `_venue_kind()` first excludes repository/preprint
metadata and hosts, then recognizes publication types `conference-paper` and
`proceedings-article`, explicit conference venues and proceedings-like names.
Conference publication types beat conflicting journal metadata; opaque names
such as ICRA/ICCV need explicit type evidence, not an acronym guess. Explicit
journal metadata and the final nonempty-name fallback follow. Reused conference
content still needs a human. The same precedence is used by MEDIUM routing.
No authoritative version/translation metadata is present in these candidate
rows; `Publication.versions` is a deduplication ledger, not such evidence.
This policy adds no external API or LLM requests. Notice, series, supplement
and cover exclusions remain unchanged.

| Bucket | Further acceptance guards after the shared content/venue gates |
|---|---|
| `MISSED_BY_NORM` | author Jaccard ≥0.50, known date gap ≤1100 days |
| `DOI_SIBLING` | at least one shared author; existing DOI/title/type guards remain |
| `PREPRINT_PUBLISHED` | known date gap ≤1095 days; existing title/shared-author guards remain |
| `RU_EN_TRANSLATION` | unrounded title similarity ≥0.90, author Jaccard ≥0.50, known date gap ≤1100 days |
| `STRONG_FUZZY` | author Jaccard ≥0.50, known date gap ≤1100 days; existing title similarity ≥0.90 remains |

Author overlap uses person IDs, not names. Missing dates do not count as zero;
known years can supply the existing date-gap fallback. A mergeable candidate
failing any guard stays in manual review. Acceptance is pairwise, never
propagated transitively through an entire component.

Candidate/report signals include `abstract_evidence` (`match`, `unknown` or
`mismatch`) and `abstract_evidence_reason`, including early normalized-title
and DOI-sibling candidates. Unknown reasons identify each side's quality
outcome; the other reasons are `equal_substantive_text` and
`different_substantive_text`. These are journal signals, **not new Neo4j
properties**. Normalization/qualification is cached by raw abstract and
reused between classification, reporting and acceptance; content qualification
is not moved ahead of cheap filters for rejected blocked pairs. Existing
shingle similarity and its **0.40/0.45** routing thresholds remain unchanged
and are not evidence permitting automatic acceptance.

Every MEDIUM_FUZZY subtype below still needs a human, including `STRONG`,
`LLM_SAME` and `CONF_JOURNAL`; an LLM verdict does not by itself confirm the
edge. `MEDIUM_FUZZY_RELATED` and the four look-alike buckets are neither
auto-accepted nor queued for confirmation.

Accepted edges carry `confirmation_source: "auto"` or `"review"`; automatic
ones also carry `confirmation_policy: "rules-v3"`. Human decisions and manual
DELETE overrides outrank this policy. An automatically accepted edge returns
to held/unconfirmed or disappears when its evidence changes; its provenance
is cleared, unlike a human `same`, which survives rule changes. Automation
does not fabricate human answers in MongoDB.

The next ordinary `versions link` reevaluates existing automatic candidates
under the current policy; no unconditional cleanup migration is needed. It
retires old open questions that now need no human answer. Answered and
skipped questions remain for history. The result separates effective
`version_auto_confirmed`, `version_review_confirmed` and
`version_manual_pending` counts from changed-edge counts, including on an
idempotent run. Their real distribution is only known after a run on the
selected graph; a backlog size alone does not establish it.

Full runs and immediate/deferred pair reconciliation synchronize questions by
one transition rule: eligible held pairs have a question; automatic, diagnostic,
deleted and human-rejected pairs do not have an unanswered question. Retiring
questions does not erase answered/skipped history. An explicit withdrawal about
a pair no longer classified can retain its existing question; it does not turn
a diagnostic bucket into held or create evidence from an old edge snapshot.

All manual `IS_VERSION` writers use the same GRAPH lock, including UI and CLI
add/delete/undo and CLI `--once`. The lock is taken before pair reads, writes,
persistence and any graph-first compensation. Public wrappers and already-locked
internals keep `held()` non-reentrant.

Version deletion undo is **decision-first**: its token-CAS withdrawal atomically
stores a `version_repair` obligation on the override document, then the current
policy synchronizes graph and questions. It never deletes current pair edges to
restore a stale pre-undo snapshot. Manual `manual_exists`/`manual_direction`
provenance survives LINK → DELETE → undo, including an originally bare `{}` edge;
undo restores an active LINK claim. Full reconciliation includes claim-only
pairs and can recreate their unconfirmed existence. Historical snapshot status
or `confirmation_*` never confirms the work; human DIFFERENT and any active
DELETE still win. Legacy active LINK proves manual origin, but legacy DELETE
alone does not, and no automatic audit backfill is performed.

The repair intent is part of the source decision, not dependent on inserting a
job afterwards. Version answers/withdrawals use the same protocol in review rows.
Worker polling rediscovers due intents, dispatches existing VERSIONS jobs and
acknowledges only the matching intent after graph **and** question success.
Every planned `IS_VERSION` upsert must match all of its endpoints; a short
write count fails projection before stale-edge deletion or question updates.
The durable obligation remains pending for retry instead of being acknowledged
when an endpoint disappears between reading and writing.
Failures, lost job replies, cancellation and stale attempts retain the obligation
with backoff; obsolete attempts cannot acknowledge a newer one. Explicit
`current` versus `reopen` modes prevent undo repair from inheriting withdrawal
semantics. Legacy member-only jobs retain their earlier reopen default. Pending
repairs remain visible/retryable on the manual-decisions page even without a
worker; retrying the original undo form cannot withdraw a newer decision.

Version review rows have opaque `write_id` mutation tokens. Human answers,
withdrawals and skips also receive a durable cross-row order from
`review_event_counters`, independent of millisecond timestamps; evidence refresh
never advances that order. New ordered actions outrank legacy timestamp-only
rows, with withdrawal winning ambiguous legacy ties. Restore the counter with
`review_pairs` and upgrade all writers together. Full/scoped
reconciliation captures original rows before deriving answers and retires only
snapshot-open rows whose token is unchanged. Same-millisecond answer/withdrawal
ABA changes are therefore protected. Pending repair or withdrawal provenance
causes soft retirement (`version_retired_at`), not physical deletion. Alias-aware
queue/counts reuse the original effective skipped/withdrawn source and do not
copy human events into a canonical duplicate; evidence refresh does not advance
human recency.

Successful LLM verdicts carry `judged_at` in UTC. When folded publication IDs
make cache rows collide, the newest successful result wins, followed by current
IDs and a stable key tie-breaker. Timestamp-free legacy rows use those fallback
rules without claiming known recency. A failed forced call preserves the previous
success and its timestamp. This routing cache never supplies a human acceptance.

## Splitting MEDIUM_FUZZY

172 hand-labelled MEDIUM_FUZZY pairs from a copy of the graph: 16 (9%) were
strictly one work (preprint, translation, duplicate record), 53 more a
conference paper and its journal extension, 62 sibling papers of one group, 29
different works, 12 covers. Title similarity does not separate them (median
0.80–0.84 in every class). `route_medium_fuzzy()` uses the signals that do,
in this order:

| Sub-bucket | Condition | Mergeable |
|---|---|---|
| `MEDIUM_FUZZY_STRONG` | abstract similarity ≥0.45, or a preprint in the pair (precision 0.81, no LLM call) | yes |
| `MEDIUM_FUZZY_LLM_SAME` | the LLM says one work (precision 0.94) | yes |
| `MEDIUM_FUZZY_CONF_JOURNAL` | the LLM says two works, but the pair is conference ↔ journal (precision 0.59: the usual journal extension of a talk) | yes |
| `MEDIUM_FUZZY_RELATED` | everything else: two conferences or two journals the LLM declined (precision 0.03) | no |
| `MEDIUM_FUZZY` | no verdict yet: run without `--llm`, or the call failed | yes |

Covers left this bucket for `COVER` (above). The venue kind comes from the
OpenAlex source type (`Publication.venue_type`), and a venue named like
proceedings (`conference`, `proceedings`, `symposium`, …) counts as a
conference whatever its type: OpenAlex types "Journal of Physics: Conference
Series" as a journal.

The model is the project's standard one (`PAUK_LLM_MODEL`), as for every
other LLM stage. The routing was measured with `qwen/qwen3-next-80b-a3b-instruct`:
precision 0.96 against 0.76 for `claude-haiku-4.5`, at $0.03 for the whole
bucket against $0.23; another standard model routes differently, so check
its split on a copy before trusting it. Haiku's extra recall is almost all "one result at two
conferences", which the policy counts as **two works**; the prompt says so.
The prompt sends both records' title, venue, type, date, DOI, up to 8 authors
and up to 1200 characters of abstract; every call is logged in Mongo
`llm_logs_version_candidates`. Every verdict, a "different" included, is kept
in Mongo `version_llm_verdicts` and reused by later runs, with or without
`--llm`, so the routing an earlier run paid for does not regress; `--force`
asks again, and a forced call that fails keeps the old verdict. Verdicts are
looked up through the publications' `merged_ids`, so a fold does not make a
paid-for pair new again.

## Running

```
pauk versions link [--llm] [--force]
pauk versions report [--output <path>]
pauk versions split [--apply | --dry-run] [--from-report <path>] [--report <path>]
```

`link` takes the graph lock, like `pauk dedup graph`, and compares the
current `IS_VERSION` edges with the planned edges. It writes only changes. With `--llm` the model is asked
first, before the lock: a few hundred sequential calls would otherwise keep
every publish waiting on Busy. Then:

- the edge points from the version to the work's face: the notice or the cover
  to its article, otherwise the record dedup's ranking would not keep
  (a preprint to the article, the older to the newer);
- edge properties: `bucket`, `mergeable`, `status` (`held` when human review
  is needed, `same` after policy/manual acceptance, absent for a look-alike),
  `title_sim`, `llm_verdict`, `llm_reason`, `confirmation_source` and
  `confirmation_policy` (above);
- a pair answered `"different"` gets no edge; an edge the rules no longer
  produce is removed, unless somebody added it by hand (`graph_overrides`,
  `op: "link"`) or confirmed it (`"same"`); an edge deleted by hand
  (`op: "delete"`) is not written again and its pair is not asked about.
  Both kinds of hand edit are read through the fold map, so they follow a
  publication folded since onto its survivor;
- one edge per pair: when the rules turn a confirmed pair around (the dates
  changed), the old direction is removed and the new one carries the
  confirmation; a direction added by hand wins over the rules';
- mergeable pairs not accepted automatically become `publication_version`
  questions (the "Версии публикаций" tab of `/review`). An answer changes
  the edge at once. Withdrawing an answer returns the pair to the current
  policy: confident candidates become auto-`same`, MEDIUM candidates remain
  `held`. A withdrawn `different` can therefore restore a confident edge
  immediately. Keep an explicit `different` to prohibit automatic linking.
  An open question the rules no longer ask is dropped; an answered or
  skipped one stays, and an answered pair is not asked again under the ids
  of a fold since;
- an answer of "different" removes a hand-added edge too.

The panel changes the edge under the graph lock. It resolves the original
review IDs through the publication folds and uses the most recent answer
when several questions now refer to the same pair. A confirmed edge survives
a rule change. If the edge has disappeared, `same` can restore it from the
review evidence when both nodes exist. A manual deletion takes precedence.

When the graph is busy or unavailable, the panel queues a `versions` job for
that pair. The job reads the latest decision and classifies just those
publications using stored LLM verdicts. A temporary Neo4j outage delays the
job by one minute. The full `link` run also checks for decisions made while
it was writing and applies the changes before releasing the lock.

The edges belong to this command: no prepared row carries them, so a publish
never writes them, and `pauk admin prune` leaves them alone
(`GRAPH_OWNED_RELATIONSHIPS`). A fold moves them onto the survivor and drops
an edge between the two halves of the fold rather than turning it into a loop.
The admin panel runs it as the `versions` job.

`report` only reads the graph, needs no MongoDB and takes no lock. It writes
the same pairs and leaves MEDIUM_FUZZY unrouted, since the verdicts live in
Mongo. Its journal is `data/cache/version_candidates_report.jsonl`, so it
does not overwrite the routed one `link` writes to
`data/cache/version_candidates.jsonl`.

The journal is
line-delimited JSON, like `dedup_candidates_graph.jsonl`: `status`,
`entity`, `bucket`, `mergeable`, `record_a`/`record_b` and the signals the
decision was based on. Lines are ordered by the `(record_a, record_b)` pair,
so the journals of two runs can be diffed.

Neither is part of `run`/`enrich`; run them by hand, like `pauk dedup graph`,
after publishing.

## Records the old rule folded

Before DOI-only folding, dedup could fold a preprint and its article into
one publication, along with their authorship, PDF evidence and repository
claims. The version ledger preserves bibliographic clues. The repair uses
each record's raw OpenAlex response and attributable PDFs to recover its data.

```sh
uv run pauk versions split --report data/reports/split-plan.json
uv run pauk versions split --from-report data/reports/split-plan.json --apply
```

`pauk/graph/version_split.py` owns this repair; the old
`scripts/split_publication_versions.py` delegates to the same CLI command.
A ledger record with a different nonempty DOI is restored independently of
whether the version classifier recognizes a relationship. Same-DOI and DOI-less
aliases remain folded. Restoring a node does not automatically accept an
`IS_VERSION` edge.

Dry run is the default (`--dry-run` is explicit). It reports the pairs and
checks their raw sources, without external API calls or entity writes; it
still takes operational locks and writes its report. Missing sources are
reported as blocked families, not silently skipped as "nothing to split".
Serialized non-array `merged_ids` cause an explicit data-validation error.
A Neo4j dump without matching MongoDB raw data is not enough for reconstruction.

With `--apply`, the command stages each survivor and its versions in a temporary Mongo database
and a private PDF cache. It replaces the affected prepared rows with revision
history, updates the PDF cache, and reconciles the publications' incident
edges. It keeps repository claims outside the split and claims with separate
manual or imported evidence. The repair records per-family progress in a
separate report when given `--from-report`. To resume after interruption, run
the same command or pass the repair report as input from the same data
directory. A failed reconstruction leaves its source rows available and
reports which source or stage failed. Applying may download PDFs, query GitHub
and invoke the configured link-relevance LLM; it is not an offline-only node
copy. Back up both databases and stop other writers before applying. Run
`pauk versions link` afterwards to discover links involving the restored nodes,
then export a fresh snapshot and rebuild GUI data. Full options and exit behavior:
[../cli.md](../cli.md#versions-link--versions-report--versions-split).

## Where this goes next

- a level-B signal: `relation` from the Crossref response (`is-preprint-of`,
  `has-version`, `is-translation-of`) as authoritative confirmation instead
  of the heuristic for `PREPRINT_PUBLISHED`/`RU_EN_TRANSLATION`;
- the map: versions are separate points today; drawing a confirmed cluster as
  one is left to `pauk/gui/` (the snapshot already carries `pub_versions`).
