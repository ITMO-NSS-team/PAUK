# `author_names`: Russian and English name parts

**What this covers:** the LLM response contract, guards, retries and the repair
of invalid names from earlier runs.

**Files involved:** `pauk/pipeline/stages/author_names.py`,
`pauk/sources/llm.py`, `scripts/plan_author_names_repair.py`.

The stage handles both ITMO staff and external coauthors. The staff catalog
provides candidates and the academic degree, and the LLM splits `name_raw` and
the name variants into surname, first name and, when known, second name
(patronymic), in two languages.

## Completion condition

`author_names=completed` means `surname_ru`, `first_name_ru`, `surname_en` and
`first_name_en` are non-empty strings. The required Russian fields must consist
of Cyrillic letters and the English ones of Latin letters; hyphens, spaces and
apostrophes are allowed. `second_name_ru` and `second_name_en` may be empty.

The check belongs to the stage: the shared client validates the JSON transport,
while each call site has its own response schema. Before checking the required
fields, the stage normalizes strings and validates `matched_candidate`, then
runs guards for an invented or misclassified second name and for broken
transliteration. The final check comes after the guards, because a guard can
itself declare a required field unreliable.

The candidate lookup uses the surname position in each spelling. It uses the
last word in given-name-first spellings, the part before a comma in forms like
`Sokolov, Dmitry`, and the first word when followed only by initials. It also
recognizes complete surname-first names that match an exact catalog key. A catalog
name needs a matching full given name or initial next to that surname. A
conflicting display name with the same surname takes precedence over variants.
For a single given name followed by a middle name or initial, the catalog
patronymic must agree when present. This applies to both the model and
deterministic degree and staff identity lookups. The spellings `K. V. Bogdanov`
and `Bogdanov K.V.` impose the same constraint. When only the patronymic
conflicts, an unmarked copy must include that patronymic to trigger a retry.
Both returned surnames and given names must agree with the selected record.
If the model selects an incompatible record, copies its surname and given
name without an index, or returns different names under a valid index, the
stage retries using only the source spellings.

A full name part supported by the input in one language must not become an
initial or disappear in the other language. The same applies to full parts
of the selected staff record; unselected namesakes are not evidence for
expanding an initial. If both languages give initials, the validator looks
for a unique full spelling in the source alongside the same surname (or the
same given name for a shortened surname). It excludes words already used
by other fields and distinguishes patronymics from given names. If both
patronymic fields are blank, a unique patronymic alongside the matching
surname and given name in the same source spelling triggers a retry.
Without a catalog match, the stage also rejects a blank pair that would
erase a previously stored full patronymic for the same surname and given
name. It never uses the previous split to supply a missing value to the model.

An incomplete semantic response gets one retry with the exact reason for the
rejection. A catalog conflict gets a catalog-free retry even after an
incomplete reply. If the retries are exhausted, the row is marked `failed` and the
partial response is not copied into `Person`. A full name already stored is not
erased by a forced run. For a new row only a safe fallback remains, the
composite `name_ru`/`name_en`; name components are never guessed from word
order.

`ChatCompletionsClient` separately retries a network error, `429` and
`500`/`502`/`503`/`504`: at most three transport attempts with exponential
backoff, honoring `Retry-After`. Other `4xx` errors are not retried. Every
semantic attempt is logged to `llm_logs_author_names` with its own
`context.response_attempt`; a transport retry stays inside one such call.

## Repairing invalid `completed` rows

Build a plan without writing to Mongo:

```bash
uv run python scripts/plan_author_names_repair.py \
  --out data/reports/author-names-repair
```

The script looks for `_processing.author_names.status=completed` rows that
violate the same contract: a required field is missing, `null`, empty,
whitespace, not a string, has no letters, or uses the wrong alphabet. `Person`
is global and can belong to several groups, so each id is assigned to exactly
one group; a greedy cover minimizes the number of runs. The manifest keeps the
original groups, the field violations and the exact commands:

```bash
uv run pauk enrich author_names --group <group> \
  --input <group>.txt --entity persons --force
```

Run `snapshot_mongo.py` before executing the commands. Run them sequentially:
separate `pauk enrich` invocations take no cross-group lock, and two groups can
reference the same global `Person`.

After the repair, rerunning the planner should report zero. Then publish the
affected groups with `pauk publish graph --group <group>` and rebuild the
cache and web data; fixing Mongo does not update Neo4j by itself.

To find a different class of older mistakes, saved `name_ru` values copied
from the catalog without a compatible source spelling, use the same planner:

```bash
uv run python scripts/plan_author_names_repair.py --catalog-contradictions \
  --out data/reports/author-names-catalog-repair
```

Review the saved `name_ru` in the manifest before replay. The scan flags exact
catalog copies when every source given initial differs, with allowances for
common transliteration differences. It also flags a conflicting patronymic
when the display surname and given name match, even if a shorter variant
omits the patronymic. This identifies likely conflicts while
leaving some bad matches involving the same initial for manual review. The
rerun writes prepared people; graph publication reapplies manual `graph_overrides`.
