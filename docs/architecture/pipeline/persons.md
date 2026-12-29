# `persons` stage

**What this covers:** how a person is enriched from the author's own records,
and the separate Crossref pass over publications in the same stage.

**Files involved:** `pauk/pipeline/stages/persons.py`, `pauk/sources/openalex.py`,
`pauk/sources/orcid.py`.

Enriches `Person` from the author's own records: the OpenAlex author API and
ORCID. The same stage also contains a separate Crossref pass, unrelated in
code: a backfill of coauthors' ORCIDs by the publication's DOI.

## Author requests

After Crossref, OpenAlex runs before ORCID so it can supply missing ORCID IDs.
Requests use a sliding window of `PAUK_PERSONS_CONCURRENCY` workers (default
`8`), each with its own session and a shared host limiter. The main thread
applies and saves responses.

Coauthors whose works list only non-ITMO institutions skip Crossref
backfill and ORCID requests. Only potential duplicates among them get
an OpenAlex profile check, batched with the other authors. Each run
rechecks work history. Missing institutions, incomplete history or ITMO
evidence keep an author eligible. A targeted `--force` bypasses the filter.

OpenAlex batches up to 100 IDs and resolves merged IDs. Missing or ambiguous
records and batches rejected with HTTP 400 get individual lookups. Duplicate
IDs share one response and one raw entry per source.
If an individual lookup returns a different author ID, the list endpoint
confirms the merge before the profile is applied.

The lookup uses a verified `openalex_id` as the deliberate primary, including
when older merged identities remain in the ledger. Without a valid primary,
it recovers a single normalized OpenAlex entry from `identifiers`, then a
legacy author ID if no ledger identity is present. Several distinct ledger
IDs without a primary mark only that author's OpenAlex step as failed.
`person_identity.py` validates recovery and persists the recovered key in
`openalex_id`; foreign URL suffixes never become requests. A recovered key
reopens old `NOT_APPLICABLE` source states.

Profiles are parsed before they enter raw storage. An invalid response leaves
the source in `FAILED` for retry. Missing ORCID employment lists also remain
retryable rather than being accepted as complete observations. A validated
empty employment list can clear earlier employment evidence.

For each `Person` that needs attention (`needs_attempt`):

1. The OpenAlex author response updates `name_raw`, collects name
   variants (`name_variants`), a valid ORCID (if not yet known) and the author's
   affiliations from their own record (`affiliations` plus
   `last_known_institutions`; the latter has no years and is a fallback for a
   year with no explicit entry), fills the citation metrics `works_count`,
   `cited_by_count`, `counts_by_year` and `summary_stats`' `h_index` and
   `i10_index`, and `country` from the first `last_known_institutions[].country_code`.
   Metrics and country only fill empty fields and never overwrite.
2. With an ORCID, `GET /record`: affiliations from ORCID employments
   (`start`/`end` year; an open employment covers everything from its start to
   the current year), plus what the author wrote about themselves:
   - **all** listed addresses (`Person.emails`), not just the first: a third of
     those who list an address list several, and an account is recognized by
     the one its commits are signed with. `Person.email` gets the first one if
     there is none yet;
   - name spellings (`other_names`): the preferred `credit-name` and the
     registered variants; a commit signed `Dangana, RS` is recognized only
     through them;
   - profile links (`researcher-urls`): GitHub, Google Scholar, GitLab,
     LinkedIn, the first of each kind. A GitHub link given by the author is the
     most reliable tie there is: there is nothing to match. Other links, except
     known directories (ResearchGate, Scopus, Web of Science and similar),
     become `homepage`, from which the `emails` stage later extracts an
     address.
3. Membership is evaluated from source-specific evidence. A matching ROR in
   this author's collected work or ORCID employment supports membership.
   OpenAlex author-profile affiliations remain available for display and
   missing-affiliation fill, but do not establish membership on their own.
   Incomplete legacy evidence leaves the membership status unknown rather
   than treating a missing record as a negative result.
4. **Filling a missing authorship affiliation**
   (`_fill_missing_affiliations`): self-deposit venues (Zenodo, SSRN) often do
   not say where a given coauthor worked at the time. The author's own records
   know this, so the affiliation covering the publication year is filled in
   (`_affiliation_for_year`: an exact year match first, then the most recent
   dated one, then an undated one as a last fallback). `affiliation_source`
   records that the value was *filled in*, not declared by the work itself, in
   case better data with an explicit affiliation arrives later and must not
   silently lose to the filled value.

ORCID employment completeness is independent of profile/display enrichment.
Only a validated `activities-summary.employments.affiliation-group` list can
replace prior employment evidence; an explicit empty list is authoritative.
The raw response's observation timestamp is forwarded to membership refresh:
older or equal-time observations cannot replace a newer accepted source slot.
Missing blocks, malformed groups and partial summaries do not revoke the last
accepted observation. Name-only affiliations without a resolved ROR may enrich
display, but cannot certify complete negative membership coverage. The offline
membership rebuild uses the same conservative rule.

HTTP admission, rate-limit and retry waits report through the stage's existing
progress/cancellation callback at one-second seams. Cancellation propagates as
the original reporter exception, not as an ordinary failed source response.
An already running HTTP request remains bounded by its configured timeout.

`Person.github` is filled from the link the author gave in ORCID and by the
`github_match` stage, which matches collected accounts to authors by e-mail,
name and citation ([github-match.md](github-match.md)). Neither overwrites an
already known login.

`Person.google_scholar` is filled from the ORCID link.

Resumability state is kept per source: `openalex_author` and `orcid` on
`Person`, `crossref` on `Publication`. After each response the changed row is
saved to Mongo immediately, so an interruption does not force finished
responses to be fetched again. The state has a `request_key` (OpenAlex id, ORCID
or DOI with matching scope). Changing the key reopens the step.

Cancellation interrupts queued requests and retry waits. In-flight requests
can take until their socket timeout. Cancelled requests stay eligible for the
next run. ORCID authorization is checked before starting record requests.

## Crossref pass: per publication, not per author

Crossref backfills ORCIDs per publication. It checks surname uniqueness
in the Crossref response and across prepared records with the same normalized
DOI, including other groups. It ignores repeated ORCIDs and those already
assigned to a coauthor. Only eligible authors of the current group's
publication receive an ORCID. Publications processed without a DOI
are marked `NOT_APPLICABLE`.

The Crossref request key records the DOI and the authors considered for
matching. If eligibility, names or known ORCIDs change, the stage can apply the saved
response for the same DOI. It uses this group's latest response first,
falling back to other groups only when none exists here. A forced run,
a failed request or an invalid latest response requires a fresh lookup.

Matching is by surname alone, so dedup (`pipeline/stages/dedup.py`) treats
`Person.orcid` as not fully authoritative: if a raw OpenAlex record exists for
the author, dedup uses its ORCID, including an explicit absence. Both dedup
layers use the same raw author history across groups, including chains of
requested-author redirects. When OpenAlex merges an author, both
IDs refer to the latest profile of the survivor. Conflicting nonempty
authoritative ORCIDs fail closed instead of silently falling back to a
permissive unknown identity.
