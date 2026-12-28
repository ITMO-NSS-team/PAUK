# `pauk/models/`: prepared-layer schema

**What it covers:** which entities and fields exist in the prepared layer
and what each field means.

**Files:** `pauk/models/identity.py`, `publication.py`, `person.py`, `department.py`,
`organization.py`, `repository.py`, `relations.py`, `processing.py`,
`__init__.py`.

Pydantic models of the rows stored in the prepared MongoDB collections (see
[storage.md](storage.md)). Nothing here touches the network or holds business
logic: only the shape of the data, plus a few small computed properties on
the relation-like models.

## `publication.py`

- **`Publication`**: `id` is an opaque PAUK identity. Existing rows keep their
  `W…` ids; newly ingested rows use `pub_<uuid4>`.
  - `identifiers` holds normalized external identifiers. `source_records`
    keeps every provider-owned bibliographic record; `sources` and
    `source_keys` are indexed projections of that ledger. `schema_version=2`
    marks rows governed by this identity model.
  - `type` is the OpenAlex work type (`article`, `preprint`, `software`,
    `dataset`, ...); `code_links.py` uses it, for example, to detect
    archived Zenodo deposits ([pipeline/code-links.md](pipeline/code-links.md)).
  - `fields` are top-level OpenAlex topics; person dedup uses them as a weak
    same-research-area signal.
  - `full_text` is text extracted from the PDF. It is `None` if no PDF was
    found or it could not be parsed; do not confuse it with `abstract`, which
    comes straight from OpenAlex.
  - `abstract_provenance` binds the semantic normalization policy to a hash of
    the exact abstract. Missing or mismatched provenance prevents automatic
    version confirmation, including for legacy abstracts whose formula markup
    was flattened. It is published alongside the abstract; it is not a human
    decision or evidence that two records describe the same work.
  - `mentions_links: list[MentionsLink]` is a parallel representation of code
    links. The path that actually loads `MENTIONS_LINK` relationships into the
    graph goes through `repo_links` (`RepoLink`/`CodeLink`); see
    [neo4j-graph.md](neo4j-graph.md).
  - `versions` and `merged_ids` are the merge ledger (below).
  - `venue_type` is the OpenAlex source type of the primary venue
    (`journal`, `conference`, `repository`, ...); the version rules use it
    to tell a conference paper's journal extension from two talks.
  - `pdf_urls` are unique candidates from `best_oa_location` and `locations`,
    in load order, plus any supplemental arXiv URL recorded in `arxiv_sources`;
    they are combined on re-normalization and dedup.
- **`arxiv_sources`**: optional per-URL `ArxivSource(url, state)` tracking
  supplemental arXiv PDFs found by `arxiv_versions`.
- **`PublicationSourceRecord`** is the source-neutral replacement for the
  OpenAlex-only version ledger. It owns its title, DOI, venue, type, dates,
  subjects, PDFs, abstract, authors and metadata. Canonical fields are a
  deterministic projection of all records.
- **`PublicationVersion`**: compatibility projection of an OpenAlex record
  folded into this publication by dedup. A preprint or translation with its
  own DOI remains a separate `Publication` related by `IS_VERSION`
  ([pipeline/version-candidates.md](pipeline/version-candidates.md)). It keeps
  the title, DOI, journal, date, abstract and authors of
  **that specific record**, so merging loses no source; everything stays
  available through `versions` even if the surviving publication took other
  field values. It is not enough to rebuild the record as a node (no type,
  fields, funding or departments); the raw OpenAlex payload is.
- **`VersionAuthor`**: an author of one version as OpenAlex listed them
  (`person_id`, `name`, `position`). It is not the publication's current
  author list, which comes from `Authorship` relations to `Person`.
- **`Funding`**: a grant: `funder`, `grant_id`.

## `person.py`

- **`Affiliation`**: a person's workplace as one source states it (`name`,
  `ror`, `years`, `source`: `"openalex"` or `"orcid"`). Self-deposit
  platforms (Zenodo, SSRN) often omit a coauthor's affiliation on a given
  work; `PersonsStage` then picks the affiliation for that year from the
  author's own OpenAlex/ORCID records instead of what the work says.
- **`Person`**: `id` is opaque. Existing rows keep bare OpenAlex ids; new
  people use `per_<uuid4>`. `identifiers` owns OpenAlex/ORCID/occurrence
  identity; `openalex_id` remains a transition compatibility field. ITMO and
  external authors share the `Person` label.
  - `is_itmo` remains the boolean used by existing consumers. Membership
    status and source-specific evidence explain how it was calculated.
    An explicit institution ROR for this author on a collected work or an
    ORCID employment can support it; OpenAlex author-profile affiliation
    alone cannot. Legacy records with incomplete evidence remain unknown.
  - `membership_evidence` records the original source owner and work or ORCID
    record. `membership_status` is `supported`, `unsupported` or `unknown`;
    only a complete source assessment can produce an unsupported result.
    Authorship institution observations retain their fetch time, so replaying
    an older source group cannot restore a withdrawn claim.
    `membership_orcid_sources` retains the source owner even after a successful
    ORCID refresh returns no qualifying employment.
    `membership_work_sources` retains each original work version's institution
    evidence when publication dedup leaves a single display authorship.
  - `membership_owner_sources` is the inventory of expected original works
    and ORCID records for each original person. Unknown inventories differ
    from known empty lists. A negative result requires every owner and every
    expected source to be accounted for; a completed assessment can therefore
    clear an old positive flag, including on a merged person.
  - Russian name parts (`first_name_ru`, `second_name_ru`, `surname_ru`) and
    `name_ru`/`name_en` are filled by the `author_names` stage.
  - `email` is the one address shown on the card; `emails` are all known
    addresses, which `github_match` uses to recognize an account (an account
    is identified by the address it commits with, not the one chosen for
    display).
  - `github_accounts` lists GitHub logins from ORCID and the `github_match`
    stage. `github` keeps the primary login for existing callers.
    `google_scholar` comes from ORCID links.
  - `github_match` records applied account matches and their additions over
    independent sources. `GitHubMatchResult` holds one account's login, address
    and contributions; `GitHubMatchState` also records which displayed values
    and contributions were added by applying those results. This metadata stays
    in Mongo and is not part of the graph schema.
    `cleared_fields` and `cleared_contributions` retain explicit withdrawals for
    publishing; `withdrawn_logins` carries earlier owners into later handoffs.
- The block under the `# Stubs` comment (`scopus_id`, `researcher_id`,
  `h_index`, `wikipedia` and others) holds fields no pipeline stage fills.
  The exceptions are `other_names`, `homepage`, `linkedin`, `gitlab_username`
  and `name_ru`/`name_en`, filled by `persons` from ORCID
  ([pipeline/persons.md](pipeline/persons.md)) and by `author_names`. The
  stubs are kept on purpose so the model, connector and visualization
  already know the data shape when a real source appears.

## `department.py`

- **`Department`**: `id`, `name_en`, `name_ru`, `name_variants` (spellings
  that `departments.py` uses to match a department in affiliation text),
  `context_aliases` (generic names that match only inside an affiliation
  segment carrying an ITMO marker; both lists are also the department's search
  spellings on the site), `parent_id` or `organization_id` (at most
  one is set: a sub-unit points to its parent department, a top-level unit to
  its organization), and `kind` (`megafaculty`, `school`, `faculty`,
  `institute`, `center`, `department`, `lab`, `unit`; used for styling). The
  source is `data/static/departments_catalog.json`
  (`pauk/storage/static.py::StaticStore`); the id is the human-readable `uid`
  of the catalog entry.

## `organization.py`

- **`Organization`**: a top-level organization (university, institute,
  company) at the root of the hierarchy: `id`, `name_en`, `name_ru`,
  `ror_id`, `country`, `type`. Departments attach to it through
  `Department-[:PART_OF]->Organization`.

## `repository.py`

- **`Repository`**: id is `github_{owner}_{name}` in lower case after
  canonicalization (see [pipeline/dedup.md](pipeline/dedup.md)).
  - `github_id` is the numeric GitHub id; it survives renames and ownership
    transfers and is the dedup key.
  - `cited_urls` are all URLs under which the repository was ever cited
    (before canonicalization); the graph loader uses them to resolve old
    links to this node.
  - `publication_ids` are only the publications whose authors produced the
    repository. `automatic_publication_ids` and `curated_publication_ids`
    track which claims came from link assessment or curated import in MongoDB.
    Legacy claims with neither marker are kept during reassessment and alias merges.
    Plain mentions stay in `RepoLink`.
  - `merged_ids` are ids of repositories folded into this one.
- **`GitHubProfile`**: an account found behind a repository, as its owner or
  commit author (`login` is unique, separate from `id`). Besides the profile's
  own fields (`name`, `company`, `location`, `description`) it carries what
  authors are matched against: `emails` and `commit_names` (from the git
  identity in commits, because profile pages usually hide the address) and
  `repos` (repositories where the account appeared). `profile_fetched` marks
  whether `GET /users/{login}` has answered, as opposed to a stub built from a
  nested owner object. Profile fields `login`, `name`, `html_url`,
  `description`, `location`, `company` and `type` go into the graph; matcher
  evidence `emails`, `commit_names` and `repos` stays in Mongo (see
  [neo4j-graph.md](neo4j-graph.md)).
- **`LinkCandidate`**: a code link found in a paper but not yet matched to a
  known `Repository` (`id` is the URL itself).
- **`LinkOccurrence`**: one occurrence of a link: `context` (surrounding
  text), `pdf_id` (the primary or merged version's source PDF), and
  `page_number` (`None` means the abstract; PDF pages start at 1). Page
  numbers and `text_start`/`text_end` offsets are local to that PDF; old
  data and abstract occurrences may have no `pdf_id`.
  `source` is `abstract`, `pdf_text`, `pdf_annotation`, `reference`,
  `citation` or `deposit_title`; `reference_label` connects a footnote or
  bibliography entry with its in-text use. `raw_url`, `raw_fragments`,
  `candidate_urls` and `continuous` preserve the original and alternative
  readings of a URL broken across lines. Repeats on the same page are separate
  occurrences too. The extra fields are optional for legacy prepared rows.
- **`CodeLink`**: `url`, `host`, `occurrences: list[LinkOccurrence]`,
  `classification_status` (`pending`, `classified`, `failed`),
  `is_relevant`/`llm_confidence`/`llm_reason`, and `availability`
  (`unchecked`, `available`, `not_found`, `failed`). Model verdicts also
  store `llm_title_key` in MongoDB. `repository_github_id` records which GitHub
  repository this publication cites. Both fields are optional.
  `repository_history_pending` marks a retained GitHub link whose repository ID
  still needs to be recovered. `repository_candidate_github_id` holds a GitHub
  lookup result awaiting confirmation against the published graph.
  `url_ambiguous` is true when every occurrence
  has more than one candidate URL. See [pipeline/code-links.md](pipeline/code-links.md).
- **`RepoLink`**: a wrapper `{publication_id, links: list[CodeLink]}`, one
  document per publication in the `repo_links` collection.

## `relations.py`

Relation models embedded in the parent row (not separate collections):

- **`Authorship`**: `publication_id`, `position`, `affiliation`,
  `affiliation_source` (`None` if the paper itself gave the affiliation;
  `"openalex"` or `"orcid"` if `PersonsStage` filled it in because the
  source record had none), `is_corresponding`.
- **`Contribution`**: `repository_id`, `role`.
- **`MentionsLink`**: `target_kind: "repository" | "candidate"` plus
  `context`, `page_number`, `is_relevant` and so on, the same discriminated
  shape as `CodeLink`. `graph/extract.py` has a recipe for this field
  (`NODE_REGISTRY["publication"]`), but the path that actually loads links
  goes through `repo_links` and `graph/jsonl_loader.py::extract_repo_links()`;
  see [neo4j-graph.md](neo4j-graph.md).

## `processing.py`

- **`ProcessingStatus`**: a `StrEnum`: `not_started`, `completed`,
  `completed_empty`, `not_applicable`, `failed`. It is shared by all stages,
  and its only real job is to control retries in
  `EnrichmentStage.needs_attempt()` (`NOT_STARTED`/`FAILED` retry, anything
  else is skipped without `--force`). Do not read extra meaning into it: the
  reason for a failure goes into `ProcessingState.error` as text, not into a
  separate status.
- **`ClassificationStatus`**: `pending`, `classified`, `failed`, used by
  `CodeLink` and `MentionsLink`.
- **`ProcessingState`**: `status`, `request_key`, `attempts`, `finished_at`,
  `error`, `result_count`. `request_key` ties the result to a specific
  external API input (OpenAlex id, ORCID, DOI).

## `__init__.py`

Re-exports the main models (everything above except the processing types, apart from `ClassificationStatus`) as one flat list. Other code always writes
`from pauk.models import X` and does not reach into the internal modules.
