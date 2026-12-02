"""Observed coauthorships and the publication families used to count independent works."""

from collections import OrderedDict, defaultdict
from collections.abc import Iterable, Iterator, Mapping, Set
from typing import Any

from pauk.aliases import flatten_merges
from pauk.models import Person


class WorkAuthorships:
    """Count work families separately from the source records that identify collaborators."""

    def __init__(
        self, people: Iterable[Person], identities: Mapping[str, str],
        details: Mapping[str, Mapping[str, Any]] | None = None,
    ):
        details = details or {}
        self.families: dict[str, set[str]] = {}
        self.record_authors: dict[str, set[str]] = defaultdict(set)
        self._teams: dict[str, list[tuple[str, set[str], int]]] = defaultdict(list)
        person_merges = []
        for person in people:
            records = {row.publication_id for row in person.authored}
            person_merges.extend((alias, person.id) for alias in person.merged_ids)
            self.families[person.id] = {identities[record] for record in records}
            for record in records:
                self.record_authors[record].add(person.id)

        ambiguous: set[str] = set()
        aliases = dict(flatten_merges(person_merges, label="Person", ambiguous=ambiguous))
        for record, observed in self.record_authors.items():
            row = details.get(record, {})
            sources = row.get("source_record_ids")
            if sources is None:
                folded = row.get("merged_ids")
                sources = (record, *(folded if isinstance(folded, (list, tuple)) else ()))
            source_rows = [details.get(source, {}) for source in sources]
            source_teams = [owners for item in source_rows if (owners := item.get("source_person_ids"))]
            conflicted = any(item.get("source_record_conflict") for item in source_rows)
            family = identities[record]
            if source_teams or row.get("source_record_container") or conflicted:
                for owners in source_teams:
                    team = observed.intersection(
                        aliases.get(owner, owner) for owner in owners if owner not in ambiguous
                    )
                    self._add_team(family, team, len(owners))
            else:
                self._add_team(family, observed, len(observed))
        # Repeated names compare the same author against many candidates.
        self._unexcluded: OrderedDict[tuple[str, int | None], set[str]] = OrderedDict()

    def _add_team(self, family: str, team: set[str], size: int) -> None:
        if len(team) > 1:
            group = (family, team, size)
            for person_id in team:
                self._teams[person_id].append(group)

    def collaborations(
        self, person_id: str, excluded: Set[str] = frozenset(), *, team_limit: int | None = None,
    ) -> Iterator[tuple[str, set[str]]]:
        for family, authors, size in self._teams.get(person_id, ()):
            if family not in excluded and (team_limit is None or size <= team_limit):
                yield family, authors

    def coauthors(
        self, person_id: str, excluded: Set[str] = frozenset(), *, team_limit: int | None = None,
    ) -> set[str]:
        key = (person_id, team_limit)
        if not excluded and key in self._unexcluded:
            self._unexcluded.move_to_end(key)
            return self._unexcluded[key]
        found: set[str] = set()
        for _, authors in self.collaborations(person_id, excluded, team_limit=team_limit):
            found.update(authors)
        found.discard(person_id)
        if not excluded:
            self._unexcluded[key] = found
            if len(self._unexcluded) > 128:
                self._unexcluded.popitem(last=False)
        return found

    def collaborator_counts(self, person_id: str, *, team_limit: int | None = None) -> dict[str, int]:
        families: dict[str, set[str]] = defaultdict(set)
        for family, authors in self.collaborations(person_id, team_limit=team_limit):
            for coauthor in authors - {person_id}:
                families[coauthor].add(family)
        return {coauthor: len(works) for coauthor, works in families.items()}
