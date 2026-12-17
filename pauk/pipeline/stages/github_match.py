"""Link a collected GitHub account to the ITMO author behind it.

An address decides alone, an exact name needs a bridge or corroboration, a
fuzzy name needs both. Signals and weights: docs/architecture/pipeline/github-match.md.
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from collections import defaultdict
from datetime import UTC, datetime
from difflib import SequenceMatcher
from typing import NamedTuple

from pymongo.collation import Collation

from pauk.jobs.locks import held
from pauk.jobs.models import GITHUB_MATCH
from pauk.models import Contribution, GitHubMatchResult, GitHubProfile, Person, Repository
from pauk.models.person import distinct_github_logins
from pauk.models.processing import ProcessingState, ProcessingStatus
from pauk.pipeline.github_matches import apply_matches, retract_matches, withdraw_matches
from pauk.pipeline.normalize import _merge_person
from pauk.pipeline.stages.dedup import folded_ids
from pauk.storage import review
from pauk.storage.atomic import AtomicWriter

from .base import EnrichmentStage
from .emails import author_surnames, pick_email

logger = logging.getLogger(__name__)

MATCHES_FILENAME = "github_matches.jsonl"

# Loose on purpose: "Ivan Petrov" and "Ivan Petrovsky" score 0.88, so a fuzzy
# name never decides alone.
NAME_EXACT = 0.999
NAME_FUZZY = 0.86

# An email alone reaches 1.0, a name alone does not.
SIGNAL_WEIGHTS = {
    "email_exact": 1.0,
    "name_exact": 0.6,
    "name_alternative": 0.6,
    "name_fuzzy": 0.4,
    "itmo_email": 0.3,
    "login_surname": 0.3,
    "owner": 0.3,
    "org_itmo": 0.3,
    "itmo_profile": 0.2,
}

# Signals that stand behind a name without identifying anyone by themselves.
CORROBORATING = ("itmo_profile", "itmo_email", "login_surname", "owner", "org_itmo")

# Signals about the person rather than the university; they make a match `high`.
STRONG = ("email_exact", "login_surname", "owner")

# As a word: "RITMO, University of Oslo" is a Norwegian centre. social_graph seeds on it too.
ITMO_IDENTITY_PATTERN = re.compile(r"\b(?:itmo|итмо)\b", re.I)

# A weak signal; a bare "Sankt" would match unrelated text.
PETERSBURG_PATTERN = re.compile(
    r"\b(?:saint|st\.?|sankt)[-\s]*peters?burg\b|\bсанкт[-\s]?петербург",
    re.I,
)

# Both, for `itmo_profile`; social_graph uses the identity pattern alone.
ITMO_IN_TEXT = re.compile(
    f"{ITMO_IDENTITY_PATTERN.pattern}|{PETERSBURG_PATTERN.pattern}", re.I,
)

ITMO_EMAIL_DOMAIN = "@itmo.ru"


def _norm_name(value: str | None) -> str:
    """A name reduced to lowercase latin words, for comparing spellings."""
    if not value:
        return ""
    stripped = "".join(char for char in unicodedata.normalize("NFKD", value)
                       if not unicodedata.combining(char))
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", stripped.lower())).strip()


def _norm_email(value: str | None) -> str:
    return (value or "").strip().lower()


def name_similarity(first: str, second: str) -> float:
    """How alike two normalized names are, from 0 to 1, whatever the word order.

    The same words give 1.0 only for two or more: single surnames would match each other.
    """
    if not first or not second:
        return 0.0
    first_words, second_words = set(first.split()), set(second.split())
    if len(first_words) >= 2 and first_words == second_words:
        return 1.0
    return SequenceMatcher(None, " ".join(sorted(first_words)),
                           " ".join(sorted(second_words))).ratio()


def best_name_similarity(candidates: set[str], author: set[str]) -> tuple[float, tuple[str, str]]:
    """The closest pair among every spelling of both sides."""
    best, pair = 0.0, ("", "")
    for candidate in candidates:
        for known in author:
            similarity = name_similarity(candidate, known)
            if similarity > best:
                best, pair = similarity, (candidate, known)
    return best, pair


def login_carries_surname(login: str, surnames: set[str]) -> bool:
    """Whether the login is built from any spelling of the author's surname."""
    lowered = login.lower()
    return any(surname in lowered or SequenceMatcher(None, lowered, surname).ratio() >= 0.85
               for surname in surnames)


def score_account(account: dict, author: dict, email_hit: bool) -> tuple[float, list[str], dict]:
    """Signals the pair produces, their total weight, and what backs them."""
    signals: list[str] = []
    evidence: dict = {}

    if email_hit:
        signals.append("email_exact")
        evidence["email"] = sorted(account["emails"] & author["emails"])

    similarity, pair = best_name_similarity(account["names"], author["trusted"])
    if similarity >= NAME_EXACT:
        signals.append("name_exact")
    else:
        similarity, pair = best_name_similarity(account["names"], author["names"])
        if similarity >= NAME_EXACT:
            signals.append("name_alternative")
        elif similarity >= NAME_FUZZY:
            signals.append("name_fuzzy")
    if similarity >= NAME_FUZZY:
        evidence["name_pair"], evidence["name_similarity"] = pair, round(similarity, 2)

    if account["itmo_text"]:
        signals.append("itmo_profile")
    if any(email.endswith(ITMO_EMAIL_DOMAIN) for email in account["emails"]):
        signals.append("itmo_email")
    if login_carries_surname(account["login"], author["surnames"]):
        signals.append("login_surname")
    if account["is_owner"]:
        signals.append("owner")
    if account["org_itmo"]:
        signals.append("org_itmo")

    score = min(1.0, sum(SIGNAL_WEIGHTS[signal] for signal in signals))
    return score, signals, evidence


def confidence(signals: list[str], in_bridge: bool) -> str:
    """How much the match rests on evidence about this person.

    "probable" is a name plus an ITMO-wide signal, not a doubt: doubtful pairs go to review.
    """
    return "high" if in_bridge or any(signal in signals for signal in STRONG) else "probable"


def hold_reason(signals: list[str], ambiguous: bool = False, contested: bool = False) -> str:
    """Why a pair sent to review goes to a person, in the words the queue files it under."""
    if contested:
        return "answered before, but the question did not name every author that fits"
    if ambiguous:
        return "several authors fit this account equally well"
    if "name_exact" in signals:
        return "the name matches exactly and nothing else backs it"
    return "a similar name and a shared publication, nothing more"


def decide(signals: list[str], in_bridge: bool) -> str:
    """What to do with a pair: merge it, show it to a human, or drop it."""
    if "email_exact" in signals:
        return "matched"
    corroborated = any(signal in signals for signal in CORROBORATING)
    if "name_exact" in signals or "name_alternative" in signals:
        if in_bridge or corroborated:
            return "matched"
        # OpenAlex lumps namesakes together: a spelling the main name does not back asks nobody alone.
        return "review" if "name_exact" in signals else "rejected"
    if "name_fuzzy" in signals:
        if not in_bridge:
            return "rejected"
        return "matched" if corroborated else "review"
    return "rejected"


class Fit(NamedTuple):
    """One author scored against one account."""

    author_id: str
    score: float
    signals: list[str]
    evidence: dict
    decision: str


class Match(NamedTuple):
    """What the rules make of one account.

    Attributes:
        best: The author to link or to ask about, or None when nobody fits.
        candidates: Every author still in the running, best first; the one question
            about the account names them all.
        refused: Authors a person said the account is not theirs, as the rules see them
            now; "matched" only where the rules alone would link that author.
    """

    best: Fit | None
    candidates: list[Fit]
    refused: list[Fit]


def match_account(account: dict, authors: dict[str, dict], email_index: dict[str, set[str]],
                  name_index: dict[str, set[str]], bridge: dict[str, set[str]],
                  verdicts: dict[str, str] | None = None) -> Match:
    """The author this account belongs to, and every other author it could be.

    Authors reachable by publication, address, full name or a manual
    confirmation are scored. A tie on score goes to a shared address, then
    to a bridge; a tie on all three goes to a person. What people answered
    about this account (`verdicts`, by author) comes first. A "no" leaves
    the author out. A "yes" wins the choice,
    even where the signals alone would reject the pair, unless an author the
    rules would link fits as well or better: the "yes" was given without that
    author in view, so the account is asked about again, with all of them.
    """
    verdicts = verdicts or {}
    bridge_ids: set[str] = set()
    for publication_id in account["publication_ids"]:
        bridge_ids |= bridge.get(publication_id, set())
    email_ids = {author_id for email in account["emails"] for author_id in email_index.get(email, ())}
    name_ids: set[str] = set()
    for name in account["names"]:
        if len(name.split()) >= 2:
            name_ids |= name_index.get(name, set())
    # A changed profile must not make a saved confirmation unreachable.
    confirmed_ids = {author_id for author_id, verdict in verdicts.items() if verdict == review.SAME}

    ranked: list[tuple[tuple[bool, float, bool, bool], Fit]] = []
    refusals: list[tuple[tuple[bool, float, bool, bool], Fit]] = []
    # Sorted: on a tie the question must name the same author on every run.
    for author_id in sorted(bridge_ids | email_ids | name_ids | confirmed_ids):
        author = authors.get(author_id)
        if author is None:
            continue
        in_bridge = author_id in bridge_ids
        score, signals, evidence = score_account(account, author, author_id in email_ids)
        decision = decide(signals, in_bridge)
        said = verdicts.get(author_id)
        if decision == "rejected" and said != review.SAME:
            continue
        evidence["in_bridge"] = in_bridge
        fit = Fit(author_id, score, signals, evidence, decision)
        rank = (decision == "matched", score, "email_exact" in signals, in_bridge)
        (refusals if said == review.DIFFERENT else ranked).append((rank, fit))

    everyone = sorted([*ranked, *refusals], key=lambda item: item[0], reverse=True)
    lone = (everyone[0][1] if everyone and (len(everyone) == 1 or everyone[1][0] < everyone[0][0])
            else None)
    # A refusal disagrees with the rules only where they alone would link that author.
    refused = [fit if fit is lone or fit.decision != "matched" else fit._replace(decision="review")
               for _, fit in refusals]
    if not ranked:
        return Match(None, [], refused)
    # Stable: equal ranks keep the id order they were scored in.
    ranked.sort(key=lambda item: item[0], reverse=True)
    best = ranked[0][1]
    confirmed = next(((rank, fit) for rank, fit in ranked
                      if verdicts.get(fit.author_id) == review.SAME), None)
    if confirmed is not None:
        yes_rank, yes_fit = confirmed
        if any(other is not yes_fit and (verdicts.get(other.author_id) == review.SAME
                                        or (other.decision == "matched" and other_rank >= yes_rank))
               for other_rank, other in ranked):
            # The "yes" was given without this rival in view: the person has to see both.
            best.evidence["contested"] = True
            best = best._replace(decision="review")
        else:
            best = yes_fit._replace(decision="matched")
    elif best.decision == "matched" and len(ranked) > 1 and ranked[1][0] == ranked[0][0]:
        # Two authors fit equally well; picking either would be a guess.
        best.evidence["ambiguous"] = True
        best = best._replace(decision="review")
    return Match(best, [best, *(fit for _, fit in ranked if fit.author_id != best.author_id)],
                 refused)


class GitHubMatchStage(EnrichmentStage):
    name = "github_match"

    @staticmethod
    def _answered(decisions: list[dict], verdicts: dict[str, dict[str, str]]) -> list[dict]:
        """Apply people's refusals and pick out what goes to the queue.

        A "yes" has already chosen its author in `match_account`.

        Args:
            decisions: The rows the rules produced, changed in place.
            verdicts: What people said, by login and then by person.

        Returns:
            Rows for the queue: unanswered accounts a person has to settle, and
            answered ones the rules now dispute.
        """
        questions: list[dict] = []
        for row in decisions:
            answered = verdicts.get(row["login"].casefold(), {}).get(row["person"])
            if answered is not None:
                # So the journal shows a person overruled the signals, not the rules themselves.
                row["rule"] = "manual"
            if answered == review.DIFFERENT:
                if row["decision"] == "matched":
                    # The answer stands; the rules now disagreeing is worth a look.
                    questions.append({**row, "status": "disputed",
                                      "rule": ", ".join(row["signals"])})
                row["decision"] = "rejected"
            elif row["decision"] == "review":
                questions.append({
                    **row, "status": "held",
                    "held_because": [hold_reason(row["signals"],
                                                 row["evidence"].get("ambiguous", False),
                                                 row["evidence"].get("contested", False))],
                })
        return questions

    def _authors(self, people: list[Person]) -> tuple[dict, dict, dict]:
        """ITMO authors keyed by id, plus lookups by email and by full name."""
        authors: dict[str, dict] = {}
        for person in people:
            if not person.is_itmo:
                continue
            # ORCID spellings too: an account may be signed with any of them.
            names = {_norm_name(name) for name in
                     (person.name_raw, *person.name_variants, *person.other_names)}
            main = _norm_name(person.name_raw)
            # An OpenAlex spelling stands alone only when it says no more than the main name.
            variants = {_norm_name(name) for name in person.name_variants}
            trusted = {main, *(_norm_name(name) for name in person.other_names),
                       *(name for name in variants
                         if not person.name_raw or set(name.split()) <= set(main.split()))}
            authors[person.id] = {
                "names": {name for name in names if name},
                "trusted": {name for name in trusted if name},
                # Every known address: an account is recognised by whichever it used.
                "emails": {email for email in
                           {_norm_email(address) for address in (person.email, *person.emails)}
                           if email},
                # The email collector's rule, so both read a surname the same way.
                "surnames": author_surnames(person),
                "github": person.github,
            }

        email_index: dict[str, set[str]] = {}
        name_index: dict[str, set[str]] = {}
        for author_id, author in authors.items():
            for email in author["emails"]:
                email_index.setdefault(email, set()).add(author_id)
            for name in author["names"]:
                if len(name.split()) >= 2:
                    name_index.setdefault(name, set()).add(author_id)
        return authors, email_index, name_index

    def _accounts(self, profiles: list[GitHubProfile],
                  repositories: list[Repository]) -> dict[str, dict]:
        """Harvested accounts, aggregated across every repository they appear on."""
        by_url = {repository.url: repository for repository in repositories}
        owners = {repository.owner_login for repository in repositories if repository.owner_login}
        itmo_orgs = {owner.lower() for owner in owners if ITMO_IDENTITY_PATTERN.search(owner)}

        accounts: dict[str, dict] = {}
        for profile in profiles:
            if profile.type == "organization":
                continue
            text = f"{profile.company or ''} {profile.location or ''} {profile.description or ''}"
            names = {_norm_name(name) for name in (profile.name, profile.login, *profile.commit_names)}
            publication_ids: set[str] = set()
            is_owner = False
            for url in profile.repos:
                repository = by_url.get(url)
                if repository is None:
                    continue
                publication_ids |= set(repository.publication_ids)
                is_owner = is_owner or (repository.owner_login or "").casefold() == profile.login.casefold()
            accounts[profile.login] = {
                "login": profile.login,
                "url": profile.html_url or f"https://github.com/{profile.login}",
                # Shown beside the question: a different name or a far city settles most at a glance.
                "profile": {"name": profile.name, "company": profile.company,
                            "location": profile.location},
                "names": {name for name in names if name},
                "emails": {_norm_email(email) for email in profile.emails if _norm_email(email)},
                "itmo_text": bool(ITMO_IN_TEXT.search(text)),
                "org_itmo": any((by_url[url].owner_login or "").lower() in itmo_orgs
                                for url in profile.repos if url in by_url),
                "publication_ids": publication_ids,
                "repos": set(profile.repos),
                "is_owner": is_owner,
            }
        return accounts

    @staticmethod
    def _bridge(people: list[Person]) -> dict[str, set[str]]:
        """publication id -> the ITMO authors who wrote it."""
        bridge: dict[str, set[str]] = {}
        for person in people:
            if not person.is_itmo:
                continue
            for authorship in person.authored:
                bridge.setdefault(authorship.publication_id, set()).add(person.id)
        return bridge

    def run(self) -> dict[str, int]:
        # Ownership changes can update people from several groups.
        with held(self.prepared.db, GITHUB_MATCH):
            return self._run_locked()

    def _run_locked(self) -> dict[str, int]:
        people = list(self.prepared.read_models("persons", Person))
        profiles = list(self.prepared.read_models("github_profiles", GitHubProfile))
        known_logins = {profile.login for profile in profiles} | {
            person.github for person in people if person.github
        } | {login for person in people for login in person.github_accounts
        } | {match.login for person in people if person.github_match for match in person.github_match.matches} | {
            login for person in people if person.github_match for login in person.github_match.withdrawn_logins}
        known_logins = {login.casefold() for login in known_logins}
        answers = review.github_decisions(self.prepared.db)
        answered_ids = {member for members in answers if any(value.casefold() in known_logins for value in members)
                        for member in members if member.casefold() not in known_logins}
        # Older rows and author-supplied links can use different casing from GitHub.
        owner_logins = sorted(known_logins)
        # Keep person IDs case-sensitive even when matching logins without regard to case.
        owners = self.prepared.db["persons"].find(
            {"$or": [{field: {"$in": owner_logins}} for field in (
                "github", "github_accounts", "github_match.matches.login", "github_match.withdrawn_logins",
            )]},
            {"id": 1, "_id": 0},
            collation=Collation(locale="en", strength=2),
        ) if owner_logins else []
        local_ids = {person.id for person in people}
        # Answers are global: an owner in another group must still compete with this group's candidates.
        context = [person for person in self.prepared.get_models(
            "persons", (answered_ids | {row["id"] for row in owners if "id" in row}) - local_ids, Person,
            include_merged=True) if person.id not in local_ids]
        candidates = [*people, *context]
        aliases = folded_ids(candidates)
        if aliases:
            answers = review.github_decisions(self.prepared.db, aliases)
        repositories = list(self.prepared.read_models("repositories", Repository))
        # Reevaluate known evidence even when only another group holds its repository now.
        known_repository_ids = {
            contribution.repository_id for person in candidates if person.github_match
            for match in person.github_match.matches for contribution in match.contributed_to
        }
        repositories.extend(self.prepared.get_models(
            "repositories", known_repository_ids - {repository.id for repository in repositories}, Repository))
        # A previous match's copied address is an output, not independent evidence.
        independent = [person.model_copy(deep=True) for person in candidates]
        for person in independent:
            retract_matches(person)
        source_owners: dict[str, set[str]] = defaultdict(set)
        for person in independent:
            for login in distinct_github_logins(person.github, *person.github_accounts):
                source_owners[login.casefold()].add(aliases.get(person.id, person.id))
        matching_people: dict[str, Person] = {}
        for person in sorted(independent, key=lambda person: (person.id in aliases, person.id)):
            canonical = aliases.get(person.id, person.id)
            if canonical in matching_people:
                _merge_person(matching_people[canonical], person)
            else:
                person.id = canonical
                matching_people[canonical] = person
        authors, email_index, name_index = self._authors(list(matching_people.values()))
        accounts = self._accounts(profiles, repositories)
        login_spellings = {login.casefold(): login for login in accounts}
        bridge = self._bridge(list(matching_people.values()))
        logger.info("github_match: %d accounts against %d ITMO authors",
                    len(accounts), len(authors))

        verdicts: dict[str, dict[str, str]] = {}
        for members, verdict in answers.items():
            for login in (member for member in members if member.casefold() in known_logins):
                for person_id in members - {login}:
                    verdicts.setdefault(login.casefold(), {})[person_id] = verdict

        by_id = {person.id: person for person in candidates}
        covered = {aliases.get(person.id, person.id) for person in people if self.selected("persons", person.id)}
        question_scope = covered | {aliases.get(person.id, person.id) for person in context}
        repositories_by_url = {repository.url: repository for repository in repositories}

        def row_of(login: str, fit: Fit) -> dict:
            return {
                "login": login,
                "url": accounts[login]["url"],
                "profile": accounts[login]["profile"],
                "person": fit.author_id,
                "name_raw": matching_people[fit.author_id].name_raw,
                "score": round(fit.score, 2),
                "signals": fit.signals,
                "evidence": fit.evidence,
                "decision": fit.decision,
                "confidence": ("high" if fit.author_id in source_owners[login.casefold()]
                               else confidence(fit.signals, fit.evidence.get("in_bridge", False))),
                "repos": sorted(accounts[login]["repos"]),
            }

        decisions: list[dict] = []
        chosen: dict[str, dict] = {}
        evaluated: set[str] = set()
        # Sorted: two runs over the same data must reach the same decisions.
        for login in sorted(accounts):
            claims = {person_id: review.SAME for person_id in source_owners[login.casefold()]}
            claims.update(verdicts.get(login.casefold(), {}))
            unavailable = sorted(person_id for person_id, verdict in claims.items()
                                 if verdict == review.SAME and person_id not in authors)
            if unavailable:
                logger.warning("github_match: skipping %s; confirmed author(s) unavailable: %s",
                               login, ", ".join(unavailable))
                continue
            evaluated.add(login)
            match = match_account(accounts[login], authors, email_index, name_index, bridge,
                                  claims)
            decisions += [row_of(login, fit) for fit in match.refused]
            if match.best is not None:
                chosen[login] = row_of(login, match.best)
                chosen[login]["candidates"] = [
                    {"person": fit.author_id, "name_raw": matching_people[fit.author_id].name_raw,
                     "signals": fit.signals}
                    for fit in match.candidates]
                decisions.append(chosen[login])

        reports = self._answered(decisions, verdicts)
        questions = []
        for row in reports:
            subjects = {row["person"], *(candidate["person"] for candidate in row.get("candidates") or [])}
            if row["status"] == "held" and subjects <= question_scope and subjects & covered:
                questions.append(row)

        stats = {"matched": 0, "review": 0}
        filled_emails = 0
        linked: set[str] = set()
        results: dict[str, list[GitHubMatchResult]] = defaultdict(list)
        attempts_before = {person.id: (person.processing[self.name].attempts if self.name in person.processing else 0)
                           for person in candidates}

        def record_result(person: Person) -> None:
            person.processing[self.name] = ProcessingState(
                status=(ProcessingStatus.COMPLETED if person.github_match.matches
                        else ProcessingStatus.COMPLETED_EMPTY),
                attempts=attempts_before[person.id] + 1, finished_at=datetime.now(UTC),
                result_count=len(person.github_match.matches),
            )
        for row in decisions:
            stats[row["decision"]] = stats.get(row["decision"], 0) + 1
            if row["decision"] != "matched":
                continue
            person = by_id[row["person"]]
            if person.id not in covered:
                continue
            linked.add(row["login"])
            contributions = []
            for url in sorted(accounts[row["login"]]["repos"]):
                repository = repositories_by_url.get(url)
                if repository is None:
                    continue
                role = "owner" if (repository.owner_login or "").casefold() == row["login"].casefold() else "contributor"
                contributions.append(Contribution(repository_id=repository.id, role=role))
            account = accounts[row["login"]]
            profile_name = _norm_name(account["profile"]["name"])
            name_matches = any(
                len(trusted.split()) >= 2 and name_similarity(profile_name, trusted) == 1
                for trusted in authors[person.id]["trusted"]
            )
            results[person.id].append(GitHubMatchResult(
                login=row["login"], email=pick_email(account["emails"]),
                profile_name_matches=name_matches, repository_count=len(account["repos"]),
                contributed_to=contributions,
            ))

        asked = {row["login"] for row in questions if row["status"] == "held"}
        invalidated = asked | {login for login in evaluated if self.selection is None and login not in chosen}
        invalidated_keys = {login.casefold() for login in invalidated}
        evaluated_keys = {login.casefold() for login in evaluated}
        answered = {login_spellings.get(login, login) for login, said in verdicts.items() if covered & said.keys()}
        action_logins = linked | invalidated | answered
        review_scopes = {login: covered | (verdicts.get(login.casefold(), {}).keys() & matching_people.keys()
                                          if login in linked | answered else set())
                         for login in evaluated}
        write_ids = local_ids | results.keys()
        for person in candidates:
            subject = aliases.get(person.id, person.id)
            withdrawn = {login for login in action_logins
                         if (login in linked and chosen[login]["person"] != subject)
                         or verdicts.get(login.casefold(), {}).get(subject) == review.DIFFERENT}
            retired = {login.casefold() for login in person.github_match.withdrawn_logins} if person.github_match else set()
            pending = {login for login in action_logins if login.casefold() in retired}
            tracked = person.github_match.matches if person.github_match else ()
            known = {login.casefold() for login in distinct_github_logins(person.github, *person.github_accounts,
                                                                         *(match.login for match in tracked))}
            removed = {login for login in withdrawn if login.casefold() in known}
            retired_matches = {match.login.casefold() for match in tracked} & invalidated_keys
            affected = pending | removed | {login for login in invalidated if login.casefold() in retired_matches}
            if not affected:
                continue

            def remove_accounts(current: Person, withdrawn=withdrawn) -> None:
                changed = withdraw_matches(current, withdrawn)
                changed = withdraw_matches(current, invalidated - withdrawn, clear_login=False) or changed
                if changed:
                    record_result(current)

            # Persist removals before assigning a new owner; a failed run can safely resume.
            person = self.prepared.modify_model("persons", person.id, Person, remove_accounts)
            by_id[person.id] = person
            for login in affected:
                if login in review_scopes:
                    review_scopes[login].add(subject)
            write_ids.add(person.id)

        for person_id in sorted(write_ids & covered):
            person = by_id[person_id]
            refused = verdicts.get((person.github or "").casefold(), {}).get(person.id) == review.DIFFERENT
            if person.github_match is None and person.id not in results and not refused:
                continue
            assigned = results.get(person.id, [])
            filled = False

            def assign_accounts(current: Person, assigned=assigned) -> None:
                nonlocal filled
                filled = False
                refused = verdicts.get((current.github or "").casefold(), {}).get(current.id) == review.DIFFERENT
                if current.github_match is None and not assigned and not refused:
                    return
                previous_email = current.email
                previous = retract_matches(current)
                still_matched = {match.login.casefold() for match in assigned}
                # Group reads may omit profiles or repositories collected by another group.
                retained = [match for match in previous
                            if (match.login.casefold() not in evaluated_keys or match.login.casefold() in still_matched)
                            and verdicts.get(match.login.casefold(), {}).get(current.id) != review.DIFFERENT]
                if refused:
                    current.github = None
                apply_matches(current, [*assigned, *retained], cleared_fields=("github",) if refused else ())
                filled = previous_email is None and current.email is not None
                record_result(current)

            self.prepared.modify_model("persons", person.id, Person, assign_accounts)
            filled_emails += filled

        questions.extend(row for row in reports if row["status"] == "disputed"
                         and row["person"] in review_scopes.get(row["login"], set()))
        review.record_held(self.prepared.db, questions, source=review.STAGE)
        login_aliases = {
            member: login_spellings[member.casefold()]
            for members in answers for member in members if member.casefold() in login_spellings
        }
        review.record_disputed(self.prepared.db, questions, aliases={**aliases, **login_aliases},
                               github_scope=review_scopes)
        # A committed handoff must not widen the scope of another account's questions.
        settled = {login: chosen.get(login) for login in evaluated
                   if login in linked or login in asked
                   or chosen.get(login, {}).get("decision") not in ("matched", "review")}
        review.retire_github(self.prepared.db, settled, covered, aliases, account_scopes=review_scopes)
        # A file beside dedup's journal: it is read by people, not by the pipeline.
        journal_path = self.config.audit_dir / self.prepared.group / MATCHES_FILENAME
        with AtomicWriter(journal_path) as handle:
            for row in decisions:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        logger.info("github_match: %d matched, %d for review, %d emails filled; see %s",
                    stats["matched"], stats.get("review", 0), filled_emails, journal_path)
        return {"github_matched": stats["matched"],
                "github_review": stats.get("review", 0),
                "github_emails": filled_emails,
                "github_accounts": len(accounts)}
