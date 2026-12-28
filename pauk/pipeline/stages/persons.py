import json
import logging
import re
import threading
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterator
from concurrent.futures import FIRST_COMPLETED, CancelledError, ThreadPoolExecutor, wait
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from itertools import batched
from time import monotonic
from typing import Self

from pauk.models import Affiliation, Person, Publication
from pauk.models.identity import verified_orcid
from pauk.models.person import distinct_github_logins
from pauk.models.processing import ProcessingState, ProcessingStatus
from pauk.pipeline.membership import (
    apply_membership,
    extend_owner_sources,
    has_only_external_works,
    normalize_ror,
    orcid_source_owner,
    refresh_orcid_membership,
)
from pauk.pipeline.person_identity import person_openalex_id, person_openalex_ids
from pauk.pipeline.publication_identity import normalize_publication_doi
from pauk.redaction import redact_text
from pauk.sources import OpenAlexClient
from pauk.sources.base import HttpRequestError
from pauk.sources.crossref import CrossrefClient
from pauk.sources.openalex import AUTHOR_BATCH_SIZE, normalize_author_id
from pauk.sources.orcid import OrcidAuthenticationError, OrcidClient
from pauk.storage import review

from .base import EnrichmentStage
from .dedup import folded_ids

logger = logging.getLogger(__name__)

PERSONS_POLL_SECONDS = 0.1
CROSSREF_LOOKUP_BATCH_SIZE = 1000


def _openalex_affiliations(payload: dict) -> list[Affiliation]:
    """Where the author's own OpenAlex record says they worked."""
    affiliations = []
    for entry in payload.get("affiliations") or []:
        institution = entry.get("institution") or {}
        if institution.get("display_name"):
            affiliations.append(Affiliation(
                name=institution["display_name"],
                ror=normalize_ror(institution.get("ror")),
                years=[int(year) for year in entry.get("years") or []],
                source="openalex",
            ))
    # last_known_institutions carries no years: it is the fallback for works
    # from a year no affiliation entry covers.
    for institution in payload.get("last_known_institutions") or []:
        if institution.get("display_name"):
            affiliations.append(Affiliation(
                name=institution["display_name"],
                ror=normalize_ror(institution.get("ror")),
                source="openalex",
            ))
    return affiliations


# Where a researcher-url points, and which field of the person it fills.
# A GitHub link here is the strongest tie there is: the author stated it
# themselves, so no matching is involved.
PROFILE_HOSTS = (
    ("github.com", "github"),
    ("scholar.google", "google_scholar"),
    ("gitlab.com", "gitlab_username"),
    ("linkedin.com", "linkedin"),
)

# Directories and indexes an author lists beside their own page. None of
# them is a homepage, and none carries an address worth collecting.
NOT_A_HOMEPAGE = (
    "researchgate.net", "webofscience.com", "scopus.com", "publons.com",
    "twitter.com", "x.com", "orcid.org", "ncbi.nlm.nih.gov", "semanticscholar",
    "dblp.org", "facebook", "youtube", "t.me", "vk.com",
)


def _github_login(url: str) -> str | None:
    """The account name inside a GitHub URL.

    Authors paste the address bar as it stands, tab and all
    ("github.com/coralr-1?tab=repositories"), and a link to a repository
    rather than a profile names no account at all.
    """
    match = re.match(r"https?://(?:www\.)?github\.com/([A-Za-z0-9-]+)/?$",
                     url.split("?")[0].split("#")[0].strip())
    return match.group(1) if match else None


def _orcid_profiles(record: dict) -> tuple[dict[str, str], list[str]]:
    """Keep all GitHub logins and the first link for the other profile fields."""
    person = record.get("person") or {}
    found: dict[str, str] = {}
    github_accounts = []
    for entry in (person.get("researcher-urls") or {}).get("researcher-url", []) or []:
        url = ((entry.get("url") or {}).get("value") or "").strip()
        if not url:
            continue
        lowered = url.lower()
        for host, field in PROFILE_HOSTS:
            if host in lowered:
                if field == "github":
                    github_accounts.append(_github_login(url))
                else:
                    found.setdefault(field, url)
                break
        else:
            if not any(host in lowered for host in NOT_A_HOMEPAGE):
                found.setdefault("homepage", url)
    return found, distinct_github_logins(*github_accounts)


def _orcid_other_names(record: dict) -> set[str]:
    """Every alternative spelling ORCID holds for the author."""
    person = record.get("person") or {}
    name = person.get("name") or {}
    found = {(name.get("credit-name") or {}).get("value")}
    found |= {entry.get("content")
              for entry in (person.get("other-names") or {}).get("other-name", [])}
    return {value.strip() for value in found if value and value.strip()}


def _orcid_affiliations(record: dict) -> list[Affiliation]:
    """Employments the author listed on their own ORCID profile."""
    activities = record.get("activities-summary")
    employments = activities.get("employments") if isinstance(activities, dict) else None
    groups = employments.get("affiliation-group") if isinstance(employments, dict) else None
    if not isinstance(groups, list):
        raise ValueError("ORCID employments are missing or malformed")
    affiliations = []
    for group in groups:
        summaries = group.get("summaries") if isinstance(group, dict) else None
        if not isinstance(summaries, list) or not summaries:
            raise ValueError("ORCID employment group has no summaries")
        for summary in summaries:
            employment = summary.get("employment-summary") if isinstance(summary, dict) else None
            organization = employment.get("organization") if isinstance(employment, dict) else None
            name = organization.get("name") if isinstance(organization, dict) else None
            if not isinstance(name, str) or not name.strip():
                raise ValueError("ORCID employment has no organization name")
            disambiguated = organization.get("disambiguated-organization") or {}
            ror = None
            if (disambiguated.get("disambiguation-source") or "").upper() == "ROR":
                ror = normalize_ror(disambiguated.get("disambiguated-organization-identifier"))
            start = ((employment.get("start-date") or {}).get("year") or {}).get("value")
            end = ((employment.get("end-date") or {}).get("year") or {}).get("value")
            years = []
            if start:
                # An open-ended employment covers everything from its start;
                # the year picker only needs the range to contain the work.
                years = list(range(int(start), int(end or datetime.now(UTC).year) + 1))
            affiliations.append(Affiliation(name=name, ror=ror or None, years=years, source="orcid"))
    return affiliations


def _merge_affiliations(*sources: list[Affiliation]) -> list[Affiliation]:
    merged: dict[tuple, Affiliation] = {}
    for affiliations in sources:
        for affiliation in affiliations:
            key = (affiliation.name, affiliation.source, affiliation.ror,
                   affiliation.source_person_id, affiliation.source_id)
            existing = merged.get(key)
            if existing is None:
                merged[key] = affiliation
                continue
            existing.years = sorted({*existing.years, *affiliation.years})
            existing.ror = existing.ror or affiliation.ror
    return list(merged.values())


def _affiliation_for_year(affiliations: list[Affiliation], year: int | None) -> Affiliation | None:
    """The affiliation to place an authorship by.

    An affiliation whose years cover the work wins; failing that the most
    recently dated one, and failing that one without years at all (that is
    what last_known_institutions is).
    """
    if not affiliations:
        return None
    if year is not None:
        covering = [a for a in affiliations if year in a.years]
        if covering:
            return covering[0]
    dated = [a for a in affiliations if a.years]
    if dated:
        return max(dated, key=lambda a: max(a.years))
    return affiliations[0]


@dataclass
class _OpenAlexProfile:
    name: str | None
    variants: list[str]
    orcid: str | None
    affiliations: list[Affiliation]

    @classmethod
    def parse(cls, payload: dict) -> Self:
        normalize_author_id(payload.get("id"))
        name = payload.get("display_name")
        variants = payload.get("display_name_alternatives", [])
        if variants is None:
            variants = []
        if (name is not None and not isinstance(name, str)
                or not isinstance(variants, list) or any(not isinstance(value, str) for value in variants)):
            raise ValueError("Invalid OpenAlex author name fields")
        orcid = payload.get("orcid")
        if orcid is not None and not isinstance(orcid, str):
            raise ValueError("Invalid OpenAlex author ORCID")
        return cls(name, variants, verified_orcid(orcid), _openalex_affiliations(payload))

    def apply(self, person: Person) -> None:
        person.name_raw = self.name or person.name_raw
        person.name_variants = list(dict.fromkeys([*person.name_variants, *self.variants]))
        person.orcid = person.orcid or self.orcid
        extend_owner_sources(person, orcid_source_owner(person, person.orcid or ""), orcid_id=person.orcid)
        person.affiliations = _merge_affiliations(person.affiliations, self.affiliations)


@dataclass
class _OrcidProfile:
    emails: list[str]
    names: set[str]
    profiles: dict[str, str]
    github_accounts: list[str]
    affiliations: list[Affiliation]

    @classmethod
    def parse(cls, payload: dict) -> Self:
        person = payload.get("person")
        activities = payload.get("activities-summary")
        if not isinstance(person, dict) and not isinstance(activities, dict):
            raise ValueError("Invalid ORCID record")
        if person is not None and not isinstance(person, dict):
            raise ValueError("Invalid ORCID person section")
        emails = ((person or {}).get("emails") or {}).get("email") or []
        stated = [item["email"].strip().lower() for item in emails if item.get("email")]
        profiles, github_accounts = _orcid_profiles(payload)
        return cls(stated, _orcid_other_names(payload), profiles, github_accounts, _orcid_affiliations(payload))

    def apply(self, person: Person, key: str, observed_at: datetime | None,
              refused_github: Collection[str] = ()) -> None:
        person.emails = sorted(set(person.emails) | set(self.emails))
        if not person.email and self.emails:
            person.email = self.emails[0]
        person.other_names = sorted(self.names | {name.strip() for name in person.other_names if name.strip()})
        for field, url in self.profiles.items():
            if not getattr(person, field):
                setattr(person, field, url)
        accounts = [login for login in self.github_accounts if login.casefold() not in refused_github]
        if accounts:
            person.github = person.github or accounts[0]
            person.github_accounts = distinct_github_logins(
                person.github, *person.github_accounts, *accounts
            )
            if person.github_match:
                claimed = {login.casefold() for login in accounts}
                matched = person.github_match.github
                if matched and matched.casefold() in claimed:
                    person.github_match.github = None
                if person.github.casefold() in claimed and "github" in person.github_match.cleared_fields:
                    person.github_match.cleared_fields.remove("github")
                person.github_match.github_accounts = [
                    login for login in person.github_match.github_accounts if login.casefold() not in claimed
                ]
        owner = orcid_source_owner(person, key)
        if any(affiliation.ror is None for affiliation in self.affiliations):
            affiliations = [affiliation.model_copy(deep=True) for affiliation in self.affiliations]
            for affiliation in affiliations:
                affiliation.source_person_id = owner
                affiliation.source_id = key
            person.affiliations = _merge_affiliations(person.affiliations, affiliations)
        else:
            refresh_orcid_membership(person, self.affiliations, owner, key, observed_at=observed_at)


class PersonsStage(EnrichmentStage):
    name = "persons"
    progress_label = "Authors: enriching profiles from OpenAlex and ORCID"
    crossref_name = "crossref"
    openalex_name = "openalex_author"
    orcid_name = "orcid"

    def _people_in_scope(self, people: list[Person]) -> list[Person]:
        if self.selection is None:
            return people
        if self.selection.entity == "persons":
            return [person for person in people if person.id in self.selection.ids]
        if self.selection.entity == "publications":
            return [
                person for person in people
                if any(authorship.publication_id in self.selection.ids for authorship in person.authored)
            ]
        return []

    def _fill_missing_affiliations(self, person: Person, publications: dict[str, Publication]) -> int:
        """Place authorships the work itself left without an affiliation.

        Self-deposited records (Zenodo, SSRN) often name a coauthor without
        saying where they work. The author's own records do know, so the
        authorship borrows the affiliation of its own year and records that
        it was filled in rather than stated by the work.
        """
        filled = 0
        for authorship in person.authored:
            if authorship.affiliation:
                continue
            publication = publications.get(authorship.publication_id)
            affiliation = _affiliation_for_year(
                person.affiliations, publication.year if publication else None)
            if affiliation is None:
                continue
            authorship.affiliation = affiliation.name
            authorship.affiliation_source = affiliation.source
            filled += 1
        return filled

    def _needs_source(self, state: ProcessingState | None, request_key: str) -> bool:
        return self.force or state is None or state.request_key != request_key or self.needs_attempt(state)

    @staticmethod
    def _next_attempt(state: ProcessingState | None) -> int:
        return (state.attempts if state else 0) + 1

    def _save_person(self, person: Person) -> None:
        self.prepared.upsert_models("persons", [person])

    def _complete_source(self, person: Person, source: str, key: str, publications: dict[str, Publication], *,
                         profile: _OpenAlexProfile | _OrcidProfile | None = None, observed_at: datetime | None = None,
                         error: Exception | None = None, refused_github: Collection[str] = ()) -> None:
        state = person.processing.get(source)
        if error is None and profile is not None:
            try:
                if isinstance(profile, _OpenAlexProfile):
                    profile.apply(person)
                else:
                    profile.apply(person, key, observed_at, refused_github)
            except Exception as exc:
                error = exc
        status = (ProcessingStatus.FAILED if error is not None else
                  ProcessingStatus.COMPLETED if key else ProcessingStatus.NOT_APPLICABLE)
        person.processing[source] = ProcessingState(
            status=status, request_key=key, attempts=self._next_attempt(state), finished_at=datetime.now(UTC),
            result_count=0 if status == ProcessingStatus.NOT_APPLICABLE else None,
            error=redact_text(error) if error is not None else None,
        )
        apply_membership(person)
        self._fill_missing_affiliations(person, publications)
        self._save_person(person)

    def _requests(self, source: str, jobs: list[tuple[str, ...]], heartbeat: Callable[[], None]
                  ) -> Iterator[tuple[tuple[str, ...], dict[str, dict] | None, Exception | None]]:
        """Keep a bounded request window; sessions belong to individual workers."""
        if not jobs:
            return
        stop = threading.Event()
        local = threading.local()
        clients = []
        lock = threading.Lock()

        def client():
            if stop.is_set():
                raise CancelledError
            if not hasattr(local, "client"):
                if source == self.openalex_name:
                    local.client = OpenAlexClient(self.config.request_timeout, self.config.openalex_api_key,
                                                  requests_per_second=self.config.openalex_rps, cancel=stop)
                else:
                    local.client = OrcidClient(self.config.request_timeout, self.config.orcid_client_id,
                                               self.config.orcid_client_secret,
                                               requests_per_second=self.config.orcid_rps, cancel=stop)
                with lock:
                    clients.append(local.client)
            return local.client

        def fetch(keys):
            request = client()
            if source == self.openalex_name:
                return request.get_authors(keys) if len(keys) > 1 else {keys[0]: request.get_author(keys[0])}
            return {keys[0]: request.get_record(keys[0])}

        def prepare():
            request = client()
            if source == self.orcid_name:
                request.authorize()

        pool = ThreadPoolExecutor(max_workers=self.config.persons_concurrency, thread_name_prefix="pauk-persons")
        pending = {}
        remaining = iter(jobs)

        def submit():
            if (keys := next(remaining, None)) is not None:
                pending[pool.submit(fetch, keys)] = keys

        try:
            startup = pool.submit(prepare)
            while not startup.done():
                heartbeat()
                wait((startup,), timeout=PERSONS_POLL_SECONDS)
            startup.result()
            for _ in range(min(self.config.persons_concurrency, len(jobs))):
                submit()
            while pending:
                heartbeat()
                ready, _ = wait(pending, timeout=PERSONS_POLL_SECONDS, return_when=FIRST_COMPLETED)
                for future in ready:
                    keys = pending.pop(future)
                    try:
                        records = future.result()
                    except (CancelledError, OrcidAuthenticationError):
                        raise
                    except Exception as error:
                        records, failure = None, error
                    else:
                        failure = None
                    submit()
                    yield keys, records, failure
        finally:
            stop.set()
            pool.shutdown(wait=True, cancel_futures=True)
            for request in clients:
                request.close()

    def _enrich_source(self, source: str, people: list[Person], publications: dict[str, Publication]) -> int:
        openalex = source == self.openalex_name
        raw_source, request_key = ("openalex_authors", "author_id") if openalex else ("orcid", "orcid")
        candidates = []
        for person in people:
            try:
                key = (person_openalex_id(person) if openalex else person.orcid) or ""
                if openalex and key:
                    person.openalex_id = key
            except ValueError as error:
                candidates.append((person, "", error))
            else:
                if self._needs_source(person.processing.get(source), key):
                    candidates.append((person, key, None))
        groups: dict[str, list[Person]] = {}
        github_verdicts: dict[str, dict[str, str]] = {}
        if not openalex and candidates:
            aliases = folded_ids(people)
            subjects = {aliases.get(person.id, person.id) for person, key, _ in candidates if key}
            for members, verdict in review.github_decisions(self.prepared.db, aliases).items():
                for subject in members & subjects:
                    for login in members - subjects:
                        github_verdicts.setdefault(subject, {})[login.casefold()] = verdict
        else:
            aliases = {}
        done, reported = 0, 0.0
        label = "Authors: OpenAlex" if openalex else "Authors: ORCID"

        def heartbeat():
            nonlocal reported
            if self.on_progress is not None and monotonic() - reported >= self.REPORT_SECONDS:
                reported = monotonic()
                self.on_progress(label, done, len(candidates))

        with self.progress_bar(total=len(candidates), label=label, unit="author") as bar:
            def complete(person, key, **kwargs):
                nonlocal done
                said = github_verdicts.get(aliases.get(person.id, person.id), {})
                refused = {login for login, verdict in said.items() if verdict == review.DIFFERENT}
                self._complete_source(person, source, key, publications, refused_github=refused, **kwargs)
                done += 1
                bar.update()
                heartbeat()

            for person, key, error in candidates:
                if not key:
                    complete(person, key, error=error)
                else:
                    groups.setdefault(key, []).append(person)
            size = AUTHOR_BATCH_SIZE if openalex else 1
            jobs = list(batched(groups, size))
            while jobs:
                fallbacks = []
                with closing(self._requests(source, jobs, heartbeat)) as responses:
                    for keys, records, error in responses:
                        if len(keys) > 1 and isinstance(error, HttpRequestError) and error.status_code == 400:
                            fallbacks.extend((key,) for key in keys)
                            continue
                        for key in keys:
                            if len(keys) > 1 and records is not None and key not in records:
                                fallbacks.append((key,))
                                continue
                            observed_at = None
                            profile = None
                            payload = records.get(key) if records is not None else None
                            failure = error
                            if failure is None:
                                try:
                                    if not isinstance(payload, dict):
                                        raise ValueError("Invalid author record response")
                                    profile = (_OpenAlexProfile if openalex else _OrcidProfile).parse(payload)
                                    observed_at = self.raw.append(raw_source, payload, {request_key: key})
                                except Exception as exc:
                                    failure = exc
                            for person in groups[key]:
                                complete(person, key, profile=profile, observed_at=observed_at, error=failure)
                jobs = fallbacks
        return done

    @staticmethod
    def _crossref_known_orcids(person: Person) -> set[str]:
        values = [person.orcid, *(item.value for item in person.identifiers if item.scheme == "orcid")]
        return {key for value in values if (key := verified_orcid(value))}

    @classmethod
    def _crossref_key(
        cls, doi: str, authors: dict[str, Person], eligible_ids: set[str],
    ) -> str:
        if not doi:
            return ""
        scope = [
            (key, person.name_raw, key in eligible_ids, bool(person.orcid), sorted(cls._crossref_known_orcids(person)))
            for key, person in sorted(authors.items())
        ]
        return doi + ":" + sha256(json.dumps(scope, ensure_ascii=False).encode()).hexdigest()

    @staticmethod
    def _crossref_orcids(payload: object) -> dict[str, str]:
        """Keep only unambiguous surname and ORCID pairs from a Crossref work."""
        message = payload.get("message") if isinstance(payload, dict) else None
        if not isinstance(message, dict):
            raise ValueError("Invalid Crossref work")
        authors = message.get("author")
        if authors is None:
            return {}
        if not isinstance(authors, list) or not all(isinstance(author, dict) for author in authors):
            raise ValueError("Invalid Crossref author list")
        surnames = Counter()
        identifiers = Counter()
        pairs = {}
        for author in authors:
            family = author.get("family")
            reference = author.get("ORCID")
            surname = family.strip().casefold() if isinstance(family, str) else ""
            orcid = verified_orcid(reference) if isinstance(reference, str) else None
            surnames[surname] += 1
            if orcid:
                identifiers[orcid] += 1
                if surname:
                    pairs[surname] = orcid
        return {name: key for name, key in pairs.items() if surnames[name] == identifiers[key] == 1}

    @classmethod
    def _apply_crossref(
        cls, remote: dict[str, str], authors: dict[str, Person], eligible_ids: set[str],
    ) -> list[Person]:
        local = defaultdict(list)
        assigned = set()
        for person in authors.values():
            assigned.update(cls._crossref_known_orcids(person))
            parts = (person.name_raw or "").split()
            if parts:
                local[parts[-1].casefold()].append(person)
        changed = []
        for family, orcid in remote.items():
            matches = local.get(family, ())
            if len(matches) != 1 or orcid in assigned:
                continue
            person = matches[0]
            if person.id not in eligible_ids or person.orcid:
                continue
            person.orcid = orcid
            extend_owner_sources(person, orcid_source_owner(person, orcid), orcid_id=orcid)
            changed.append(person)
        return changed

    def _saved_crossref(self, dois: dict[str, set[str]]) -> dict[str, dict[str, str]]:
        replay = {}
        for keys in batched(sorted(dois), CROSSREF_LOOKUP_BATCH_SIZE):
            missing = set(keys)
            for all_groups in (False, True):
                if not missing:
                    break
                values = {value for doi in missing for value in dois[doi]}
                request = {"doi": {"$in": sorted(values)}}
                for record in self.raw.read("crossref", request=request, all_groups=all_groups):
                    doi = normalize_publication_doi(record["request"]["doi"])
                    # An invalid latest response requires a fresh lookup, even if another group has a copy.
                    missing.discard(doi)
                    try:
                        replay[doi] = self._crossref_orcids(record.get("payload"))
                    except ValueError:
                        replay.pop(doi, None)
                        logger.warning("persons: ignoring invalid saved Crossref response for %s", doi)
        return replay

    def _crossref_authors(
        self, dois: set[str], people: list[Person],
    ) -> tuple[dict[str, dict[str, Person]], dict[str, set[str]]]:
        """Find all known coauthors of the target works, including other groups."""
        by_doi = {doi: {} for doi in dois}
        variants = {doi: {doi, f"https://doi.org/{doi}"} for doi in dois}
        if not dois:
            return by_doi, variants

        work_dois = {}
        for work_id, value in self.prepared.publication_dois():
            doi = normalize_publication_doi(value)
            if doi in dois:
                work_dois[work_id] = doi
                variants[doi].add(value)

        def add(person: Person) -> None:
            for authored in person.authored:
                if doi := work_dois.get(authored.publication_id):
                    by_doi[doi][person.id] = person

        for person in people:
            add(person)
        for ids in batched(work_dois, CROSSREF_LOOKUP_BATCH_SIZE):
            for person in self.prepared.authors_outside_group(ids):
                add(person)
        return by_doi, variants

    def _enrich_crossref(
        self, people: list[Person], eligible_ids: set[str], publications: dict[str, Publication],
    ) -> int:
        by_publication = defaultdict(set)
        for person in people:
            for authored in person.authored:
                if authored.publication_id in publications:
                    by_publication[authored.publication_id].add(person.id)

        eligible_works = []
        for key, authors in by_publication.items():
            if local_ids := eligible_ids.intersection(authors):
                publication = publications[key]
                eligible_works.append((publication, normalize_publication_doi(publication.doi), local_ids))
        by_doi, variants = self._crossref_authors({doi for _, doi, _ in eligible_works if doi}, people)

        jobs = []
        failed = set()
        for publication, doi, local_ids in eligible_works:
            authors = by_doi[doi] if doi else {}
            state = publication.processing.get(self.crossref_name)
            key = self._crossref_key(doi or "", authors, local_ids)
            if self._needs_source(state, key):
                jobs.append((publication, doi, authors, local_ids, state))
                if state and state.status == ProcessingStatus.FAILED:
                    failed.add(doi)
        if not jobs:
            return 0

        replay = {}
        if not self.force:
            replay = self._saved_crossref({doi: variants[doi] for _, doi, *_ in jobs if doi and doi not in failed})
        crossref = None
        try:
            progress = self.progress(
                jobs, total=len(jobs), label="Publications: finding author ORCIDs via Crossref", unit="publication",
            )
            for done, (publication, doi, authors, local_ids, state) in enumerate(progress):
                changed = []
                error = None
                if doi:
                    remote = replay.get(doi)
                    if remote is None and crossref is None:
                        crossref = CrossrefClient(
                            self.config.request_timeout, self.config.crossref_mailto,
                            requests_per_second=self.config.crossref_rps,
                            max_concurrent=self.config.crossref_concurrency,
                        )
                    if remote is None:
                        with self.request_window(crossref, label="Crossref: finding author ORCIDs",
                                                 done=done, total=len(jobs)):
                            try:
                                payload = crossref.get_work(doi)
                                remote = self._crossref_orcids(payload)
                            except (ValueError, HttpRequestError) as exc:
                                error = redact_text(exc)
                            else:
                                self.raw.append("crossref", payload, {"doi": doi})
                                replay[doi] = remote
                    if remote is not None:
                        changed = self._apply_crossref(remote, authors, local_ids)
                if changed:
                    self.prepared.upsert_models("persons", changed)
                status = (
                    ProcessingStatus.FAILED if error is not None else
                    ProcessingStatus.NOT_APPLICABLE if not doi else
                    ProcessingStatus.COMPLETED if changed else ProcessingStatus.COMPLETED_EMPTY
                )
                publication.processing[self.crossref_name] = ProcessingState(
                    status=status, request_key=self._crossref_key(doi or "", authors, local_ids),
                    attempts=self._next_attempt(state),
                    finished_at=datetime.now(UTC), result_count=None if error is not None else len(changed), error=error,
                )
                self.prepared.upsert_models("publications", [publication])
        finally:
            if crossref is not None:
                crossref.close()
        return len(jobs)

    def run(self) -> dict[str, int]:
        people = list(self.prepared.read_models("persons", Person))
        publications = {row.id: row for row in self.prepared.read_models("publications", Publication)}
        scoped = self._people_in_scope(people)
        eligible_people = scoped
        if not (self.force and self.selection is not None):
            eligible_people = [person for person in scoped if not has_only_external_works(person)]
        eligible_ids = {person.id for person in eligible_people}
        crossref_changed = self._enrich_crossref(people, eligible_ids, publications)

        # A conflicting OpenAlex ORCID can veto an otherwise automatic name-based merge.
        external = {p.id for p in scoped if p.id not in eligible_ids and person_openalex_ids(p)}
        check = set()
        if external:
            from pauk.pipeline.person_name_blocking import candidate_person_pairs

            for pair in candidate_person_pairs(people, external):
                check.update(p.id for p in pair if p.id in external)
        if len(scoped) > len(eligible_people):
            logger.info("persons: %d external coauthors, %d selected for OpenAlex identity checks",
                        len(scoped) - len(eligible_people), len(check))
        profiles = eligible_people + [p for p in scoped if p.id in check]
        changed = self._enrich_source(self.openalex_name, profiles, publications)
        changed += self._enrich_source(self.orcid_name, eligible_people, publications)
        for person in self.progress(eligible_people, total=len(eligible_people), label="Authors: refreshing membership"):
            apply_membership(person)
            self._save_person(person)
        return {"persons": changed, "crossref": crossref_changed}
