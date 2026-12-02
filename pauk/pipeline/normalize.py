from __future__ import annotations

import html
import logging
import re
from collections import OrderedDict
from copy import deepcopy
from datetime import date
from hashlib import sha1
from typing import TypeVar
from xml.etree import ElementTree

from pauk.abstracts import semantic_abstract_provenance
from pauk.aliases import flatten_merges
from pauk.models import Authorship, Funding, Person, Publication
from pauk.models.person import MembershipOwnerSources
from pauk.pipeline.github_matches import apply_matches, retract_matches
from pauk.pipeline.membership import (
    ITMO_ROR_ID,
    apply_membership,
    authorship_institution_rors,
    authorship_snapshot_is_current,
    coalesce_authorships,
    extend_owner_sources,
    iter_work_membership,
    merge_owner_sources,
    reconcile_authorship_snapshot,
    refresh_authorship_membership,
    source_observed_at,
)
from pauk.storage import PreparedStore, RawStore

logger = logging.getLogger(__name__)

# Constrained (not bound) so a call passing Publication resolves _seed's
# return type to list[Publication], not list[Publication | Person].
_PreparedModel = TypeVar("_PreparedModel", Publication, Person)

# An author slot sometimes holds a venue, a collaborator group or a contact
# address. OpenAlex mints author entities for all of them; persons they are not.
NOT_A_PERSON_NAME = re.compile(
    r"\b(association|conference|proceedings|workshop|committee|consortium"
    r"|collaborat\w*|society)\b"
    r"|\S+@\S+"
    r"|\bhttps?://|\bwww\.",
    re.IGNORECASE,
)

# Consortium papers carry hundreds of authors. All ITMO-affiliated ones are
# kept; external coauthors are capped so that a single epidemiology
# consortium does not flood the graph.
EXTERNAL_AUTHORS_LIMIT = 500

MATH_BLOCK = re.compile(r"<mml:math\b[^>]*>.*?</mml:math>", re.DOTALL | re.IGNORECASE)
MATH_LEAF = re.compile(r"<mml:(mi|mn|mo|mtext)\b[^>]*>(.*?)</mml:\1>", re.DOTALL | re.IGNORECASE)
# "CaF <sub>2</sub>": the subscript belongs to the formula before it.
SUBSUP_OPEN = re.compile(r"\s+(<(?:sub|sup)\b[^>]*>)", re.IGNORECASE)
# "Ag <sub>2</sub> B <sub>5</sub>": an element symbol between two
# subscripts continues the same formula, unlike a following word.
SUBSUP_CHAIN = re.compile(r"(</(?:sub|sup)>)\s+(?=[A-Za-z]{1,2}\s*<(?:sub|sup)\b)", re.IGNORECASE)
# "CaCO-=SUB=-3-=/SUB=-": elibrary-style markup that some Russian journals
# deposit instead of HTML. Rewritten into tags so the rules above apply to it.
PSEUDO_TAG = re.compile(r"-=(/?)([A-Za-z][A-Za-z0-9]*)=-")
TAG = re.compile(r"<[^>]+>")
SPACE_AFTER_OPEN = re.compile(r"([(\[])\s+")
SPACE_BEFORE_TIGHT = re.compile(r"\s+([/,;:.)\]@-])")
WHITESPACE = re.compile(r"\s+")
ABSTRACT_INLINE_TAG = re.compile(
    r"</?(?:(?:jats|ce):)?(?:b|i|em|strong|span|italic|bold)\b[^>]*>",
    re.IGNORECASE,
)
ABSTRACT_BLOCK_TAG = re.compile(
    r"</?(?:(?:jats|ce):)?(?:p|div|br|section|sec)\b[^>]*>",
    re.IGNORECASE,
)
ABSTRACT_MATH_BLOCK = re.compile(r"<(?:mml:)?math\b[^>]*>.*?</(?:mml:)?math>", re.DOTALL | re.IGNORECASE)


def _short_id(value: str | None) -> str | None:
    return value.rstrip("/").split("/")[-1] if value else None


def _doi_key(value: str | None) -> str | None:
    if not value:
        return None
    normalized = value.strip().casefold()
    for prefix in ("https://doi.org/", "http://doi.org/", "https://dx.doi.org/", "http://dx.doi.org/", "doi:"):
        normalized = normalized.removeprefix(prefix)
    return f"doi:{normalized.rstrip('/')}" if normalized else None


def _math_text(match: re.Match) -> str:
    """The text of one MathML formula.

    Only leaf elements carry content and whitespace between them is layout,
    so leaves are concatenated directly: "<mml:mi>WSe</mml:mi> <mml:mn>2</mml:mn>"
    is "WSe2". A space that is a leaf of its own survives; publishers use that
    to encode the gap in "ab initio".
    """
    leaves = MATH_LEAF.findall(match.group(0))
    if not leaves:
        return WHITESPACE.sub("", TAG.sub("", match.group(0)))
    return "".join(text for _element, text in leaves)


def _clean_markup(text: str | None) -> str | None:
    """Drop the publisher markup OpenAlex passes through from Crossref.

    Publishers deposit formulas as MathML or HTML (<sub>, <sup>) and OpenAlex
    serves the title verbatim, e.g. "monolayer <mml:math>...</mml:math>" where
    the title reads "monolayer WSe2". A formula collapses to its own text with
    inner spacing removed and stays attached to what it subscripts; everything
    else just loses its tags. elibrary markup is normalized to tags first.
    """
    if not text:
        return text
    cleaned = html.unescape(text)
    cleaned = PSEUDO_TAG.sub(r"<\1\2>", cleaned)
    cleaned = MATH_BLOCK.sub(_math_text, cleaned)
    cleaned = SUBSUP_CHAIN.sub(r"\1", cleaned)
    cleaned = SUBSUP_OPEN.sub(r"\1", cleaned)
    cleaned = TAG.sub("", cleaned)
    cleaned = SPACE_AFTER_OPEN.sub(r"\1", cleaned)
    cleaned = SPACE_BEFORE_TIGHT.sub(r"\1", cleaned)
    return " ".join(cleaned.split())


def _authorship_person_id(author: dict) -> str | None:
    return _short_id(author.get("id")) or _fallback_person_id(author)


def _fallback_person_id(author: dict) -> str | None:
    """Local identity for an author OpenAlex has not disambiguated yet.

    Fresh records arrive with author.id null but the display name (and often
    the ORCID) filled in. Keying on the OpenAlex id alone would drop those
    authorships, so they get a deterministic local id: the ORCID when there is
    one, otherwise a hash of the name. The dedup stage can later fold the
    person into the real author by ORCID or name.
    """
    orcid = _short_id(author.get("orcid"))
    if orcid:
        return f"orcid_{orcid}"
    name = " ".join((author.get("display_name") or "").split())
    if not name:
        return None
    return f"name_{sha1(name.casefold().encode()).hexdigest()[:12]}"


def _semantic_math(match: re.Match) -> str:
    """Render mathematical structure without equating exponents with digits."""

    def render(node: ElementTree.Element) -> str:
        tag = node.tag.rsplit("}", 1)[-1].casefold()
        if tag == "mfenced":
            # Separators and child boundaries carry meaning; keep the full subtree.
            preserved = deepcopy(node)
            preserved.tail = None
            return ElementTree.tostring(preserved, encoding="unicode")
        children = [render(child) for child in node]
        if tag in {"msup", "msub", "msubsup"} and not node.attrib and len(children) >= 2:
            result = children[0] + ("^(" if tag == "msup" else "_(") + children[1] + ")"
            if tag == "msubsup" and len(children) >= 3:
                result += "^(" + children[2] + ")"
            return result
        if tag == "mfrac" and len(children) == 2:
            return f"({children[0]})/({children[1]})"
        if tag in {"msqrt", "mroot"}:
            return tag.removeprefix("m") + "(" + ",".join(children) + ")"
        content = (node.text or "") + "".join(
            text + (child.tail or "") for child, text in zip(node, children, strict=True)
        )
        if tag in {"math", "mrow", "mi", "mn", "mo", "mtext"} and not node.attrib:
            return content
        attributes = "".join(
            f' {key}="{html.escape(value, quote=True)}"' for key, value in sorted(node.attrib.items())
        )
        return f"<{tag}{attributes}>{content}</{tag}>"

    try:
        return render(ElementTree.fromstring(match.group(0).replace("mml:", "")))
    except ElementTree.ParseError:
        # Malformed formulas must not silently become identical to plain text.
        return TAG.sub(lambda tag: "[" + tag[0][1:-1] + "]", match.group(0))


def _abstract(work: dict) -> str | None:
    inverted = work.get("abstract_inverted_index") or {}
    if not inverted:
        return None
    words = sorted(((position, word) for word, positions in inverted.items() for position in positions))
    text = PSEUDO_TAG.sub(r"<\1\2>", html.unescape(" ".join(word for _, word in words)))
    text = ABSTRACT_MATH_BLOCK.sub(_semantic_math, text)
    text = re.sub(
        r"\s*<(sup|sub)\b[^>]*>", lambda tag: "^(" if tag[1].lower() == "sup" else "_(", text, flags=re.IGNORECASE
    )
    text = re.sub(r"</(?:sup|sub)\s*>", ")", text, flags=re.IGNORECASE)
    text = ABSTRACT_BLOCK_TAG.sub(" ", ABSTRACT_INLINE_TAG.sub("", text))
    return " ".join(text.split())


def _fields(work: dict) -> list[str]:
    """The OpenAlex topic fields a work belongs to, deduplicated."""
    return list(
        dict.fromkeys(
            field for topic in work.get("topics") or [] if (field := ((topic.get("field") or {}).get("display_name")))
        )
    )


def _funding(work: dict) -> list[Funding]:
    funders = work.get("funders") or []
    entries: dict[tuple[str | None, str | None], Funding] = {}
    represented_ids = set()
    for award in work.get("awards") or []:
        funder_id = award.get("funder_id")
        name = award.get("funder_display_name") or None
        grant_id = award.get("funder_award_id") or None
        if name or grant_id:
            entries.setdefault((name, grant_id), Funding(funder=name, grant_id=grant_id))
            if funder_id:
                represented_ids.add(funder_id)
    # Funders without an award still describe funding, but an award's funder
    # must not also produce a redundant entry with an unknown grant number.
    for funder in funders:
        name = funder.get("display_name")
        if name and funder.get("id") not in represented_ids:
            entries.setdefault((name, None), Funding(funder=name))
    # A funder-only record adds no information when its numbered grants
    # are already present, regardless of their order in the source.
    named_grant_funders = {name for name, grant_id in entries if name and grant_id}
    return [entry for (name, grant_id), entry in entries.items() if grant_id or name not in named_grant_funders]


def _canonical_person_id(person: Person) -> str:
    """Only affiliation-dependent legacy ids may be renamed.

    Source-neutral PAUK ids stay opaque even when openalex_id is populated.
    """
    if person.id.startswith(("itmo_", "external_")):
        return person.openalex_id or person.id.removeprefix("itmo_").removeprefix("external_")
    return person.id


def _merge_person(base: Person, extra: Person) -> Person:
    """Merge two prepared rows describing the same author (legacy split ids).

    Source evidence is retained as deduplicated unions and membership is
    reevaluated after merging. The legacy boolean survives when evidence is
    incomplete. Scalar gaps and missing processing stages are filled from
    the extra row without replacing existing values.
    """
    extra = deepcopy(extra)
    for person in (base, extra):
        inventoried = {row.source_person_id for row in person.membership_owner_sources}
        for owner in {person.id, *person.merged_ids} - inventoried:
            person.membership_owner_sources.append(MembershipOwnerSources(source_person_id=owner))
    tracked = base.github_match is not None or extra.github_match is not None
    matches = []
    if tracked:
        # Merge independent sources first, or one row's match could erase the other's facts later.
        matches = retract_matches(base)
        for match in retract_matches(extra):
            if match not in matches:
                matches.append(match)
    base.is_itmo = base.is_itmo or extra.is_itmo
    base.schema_version = max(base.schema_version, extra.schema_version)
    if base.id != extra.id:
        base.merged_ids = list(dict.fromkeys([*base.merged_ids, extra.id, *extra.merged_ids]))
    base.membership_owner_sources = merge_owner_sources(base.membership_owner_sources, extra.membership_owner_sources)
    for field in Person.model_fields:
        if field in {
            "id",
            "openalex_id",
            "is_itmo",
            "processing",
            "github_match",
            "membership_owner_sources",
            "membership_status",
            "membership_policy",
        }:
            continue
        current, incoming = getattr(base, field), getattr(extra, field)
        if isinstance(current, list):
            for value in incoming:
                if value not in current:
                    current.append(deepcopy(value))
        elif current is None and incoming is not None:
            setattr(base, field, incoming)
    for address in (base.email, extra.email):
        if address and address not in base.emails:
            base.emails.append(address)
    for stage, state in extra.processing.items():
        base.processing.setdefault(stage, state)
    coalesce_authorships(base)
    apply_membership(base)
    if tracked:
        apply_matches(
            base,
            matches,
            cleared_fields=extra.github_match.cleared_fields if extra.github_match else (),
            cleared_contributions=extra.github_match.cleared_contributions if extra.github_match else (),
            withdrawn_logins=extra.github_match.withdrawn_logins if extra.github_match else (),
        )
    return base


class OpenAlexNormalizer:
    def __init__(self, raw: RawStore, prepared: PreparedStore) -> None:
        self.raw = raw
        self.prepared = prepared

    def _seed(
        self, entity: str, model: type[_PreparedModel], ids: set[str], keys: set[str] | None = None
    ) -> list[_PreparedModel]:
        """Load global exact identities, including every reachable merge survivor.

        Old source-neutral fields and identity_keys remain authoritative; a new
        group must not recreate their W/A aliases as independent documents.
        """
        known = {row.id: row for row in self.prepared.read_models(entity, model)}
        keys = {*(keys or ()), *(f"openalex:{identifier}" for identifier in ids)}
        singular = "publication" if entity == "publications" else "person"
        identities = list(
            self.prepared.db.identity_keys.find(
                {
                    "_id": {"$in": [f"{singular}:{key}" for key in keys]},
                }
            )
        )
        ids = {*ids, *(row["entity_id"] for row in identities if row.get("entity_id"))}
        clauses = [{"identifiers.normalized_key": {"$in": sorted(keys)}}]
        if entity == "publications":
            clauses.extend(
                [
                    {"source_keys": {"$in": sorted(keys)}},
                    {"source_records.key": {"$in": sorted(keys)}},
                    {"openalex_url": {"$in": [f"https://openalex.org/{identifier}" for identifier in ids]}},
                ]
            )
        else:
            clauses.append({"openalex_id": {"$in": sorted(ids)}})
        for row in self.prepared.db[entity].find({"$or": clauses}, {"_id": False, "groups": False, "_version": False}):
            known.setdefault(row["id"], model.model_validate(row))
        pending = {*ids, *known}
        checked: set[str] = set()
        while pending - checked:
            batch = pending - checked
            checked.update(batch)
            for row in self.prepared.get_models(entity, batch, model, include_merged=True):
                known.setdefault(row.id, row)
                pending.update([row.id, *row.merged_ids])
        return list(known.values())

    def _identity_aliases(self, entity: str, rows, keys: set[str]) -> dict[str, str]:
        """Validate merge chains and exact source keys before writing any rows."""
        rows = list(rows)
        aliases = dict(flatten_merges([(alias, row.id) for row in rows for alias in row.merged_ids], label=entity))
        pairs = list(aliases.items())
        for row in rows:
            canonical = aliases.get(row.id, row.id)
            pairs.append((f"openalex:{row.id}", canonical))
            for alias in row.merged_ids:
                pairs.append((f"openalex:{alias}", canonical))
            for identifier in row.identifiers:
                key = identifier.get("normalized_key")
                if not key and identifier.get("scheme") and identifier.get("value"):
                    key = f"{identifier['scheme']}:{identifier['value']}"
                if key:
                    pairs.append((key, canonical))
            if isinstance(row, Person):
                if row.openalex_id:
                    pairs.append((f"openalex:{row.openalex_id}", canonical))
            else:
                pairs.extend((key, canonical) for key in row.source_keys)
                pairs.extend((record["key"], canonical) for record in row.source_records if record.get("key"))
                if work_id := _short_id(row.openalex_url):
                    pairs.append((f"openalex:{work_id}", canonical))
        owners = {row.id for row in rows} | set(aliases)
        for identity in self.prepared.db.identity_keys.find(
            {
                "$or": [
                    {"entity_id": {"$in": sorted(owners)}},
                    {"_id": {"$in": [f"{entity}:{key}" for key in keys]}},
                ]
            }
        ):
            prefix = f"{entity}:"
            if str(identity.get("_id", "")).startswith(prefix):
                key = identity["_id"][len(prefix) :]
                pairs.append((key, aliases.get(identity["entity_id"], identity["entity_id"])))
        return dict(flatten_merges(pairs, label=entity))

    def run(self) -> dict[str, int]:
        # Materialized once: both the id pre-scan below and the main loop
        # walk this same batch, and self.raw.read() is a one-shot cursor.
        envelopes = list(self.raw.read("openalex_works"))
        work_ids = {work_id for e in envelopes if (work_id := _short_id(e["payload"].get("id")))}
        person_ids = {
            person_id
            for e in envelopes
            for authorship in (e["payload"].get("authorships") or [])
            if (person_id := _authorship_person_id(authorship.get("author") or {}))
        }
        person_keys = {
            key
            for envelope in envelopes
            for position, authorship in enumerate(envelope["payload"].get("authorships") or [], start=1)
            for key in (
                f"occurrence:openalex:{_short_id(envelope['payload'].get('id'))}:{position}",
                f"orcid:{_short_id((authorship.get('author') or {}).get('orcid'))}",
            )
        }
        publication_keys = {key for envelope in envelopes if (key := _doi_key(envelope["payload"].get("doi")))}
        publications: OrderedDict[str, Publication] = OrderedDict(
            (row.id, row) for row in self._seed("publications", Publication, work_ids, publication_keys)
        )
        # A complete update must reach omitted authors, including legacy rows
        # without institution provenance and rows owned only by other groups.
        if work_ids or publications:
            person_ids.update(
                row["id"]
                for row in self.prepared.db.persons.find(
                    {
                        "$or": [
                            {"authored.publication_id": {"$in": sorted(work_ids | set(publications))}},
                            {"authored.institution_source_id": {"$in": sorted(work_ids)}},
                            {"membership_work_sources.institution_source_id": {"$in": sorted(work_ids)}},
                        ]
                    },
                    {"id": 1},
                )
                if row.get("id")
            )
        persons: OrderedDict[str, Person] = OrderedDict()
        for row in self._seed("persons", Person, person_ids, person_keys):
            # Re-normalization applies the current non-person rule to rows an
            # earlier, narrower filter let through.
            if NOT_A_PERSON_NAME.search(row.name_raw or ""):
                logger.info("normalize: dropping an author row that is not a person: %s", row.name_raw)
                continue
            canonical = _canonical_person_id(row)
            row.id = canonical
            existing = persons.get(canonical)
            persons[canonical] = _merge_person(existing, row) if existing else row
        # Authors previously folded by the dedup stage keep routing to their
        # canonical person on re-normalization instead of resurfacing as a
        # fresh duplicate row.
        merged_alias = self._identity_aliases(
            "person",
            persons.values(),
            person_keys | {f"openalex:{identifier}" for identifier in person_ids},
        )
        # Source-key and merged-id aliases route into the same durable node.
        publication_alias = self._identity_aliases(
            "publication",
            publications.values(),
            publication_keys | {f"openalex:{identifier}" for identifier in work_ids},
        )
        # Historical alias documents may still belong to another group. Reading
        # them validates routing; it must not give this group a fresh claim.
        persons = OrderedDict(
            (identifier, row) for identifier, row in persons.items() if identifier not in merged_alias
        )
        publications = OrderedDict(
            (identifier, row) for identifier, row in publications.items() if identifier not in publication_alias
        )
        source_people: dict[str, set[str]] = {}
        publication_people: dict[str, set[str]] = {}
        for person in persons.values():
            for row in person.authored:
                publication_people.setdefault(row.publication_id, set()).add(person.id)
            for authored in iter_work_membership(person):
                if authored.institution_source_id:
                    source_people.setdefault(authored.institution_source_id, set()).add(person.id)
        for envelope in envelopes:
            work = envelope["payload"]
            work_id = _short_id(work.get("id"))
            if not work_id:
                continue
            record_key = f"openalex:{work_id}"
            owners = {
                publication_alias[key] for key in (record_key, _doi_key(work.get("doi"))) if key in publication_alias
            }
            if len(owners) > 1:
                raise ValueError(f"Conflicting exact publication identities for {record_key}: {sorted(owners)}")
            publication_id = next(iter(owners), publication_alias.get(work_id, work_id))
            observed_at = source_observed_at(envelope.get("fetched_at"))
            existing_publication = publications.get(publication_id)
            previous_record = (
                next(
                    (record for record in existing_publication.source_records if record.get("key") == record_key), None
                )
                if existing_publication
                else None
            )
            previous_observation = (
                source_observed_at((previous_record.get("metadata") or {}).get("observed_at"))
                if previous_record
                else None
            )
            primary_record = (
                publication_id == work_id
                or existing_publication is None
                or _short_id(existing_publication.openalex_url) == work_id
                or publication_id.startswith("pub_")
                and not existing_publication.openalex_url
            )
            if previous_observation is not None and (observed_at is None or observed_at <= previous_observation):
                if observed_at == previous_observation:
                    # Replay the same observation through the current parser, not stale bibliography.
                    abstract = _abstract(work)
                    provenance = semantic_abstract_provenance(abstract)
                    previous_record.update(abstract=abstract, abstract_provenance=provenance)
                    if primary_record:
                        existing_publication.abstract = abstract
                        existing_publication.abstract_provenance = provenance
                continue
            raw_authorships = work.get("authorships")
            slots = {
                (owner, position): authorship_institution_rors(authorship)
                for position, authorship in enumerate(raw_authorships or [], start=1)
                if isinstance(authorship, dict) and (owner := _authorship_person_id(authorship.get("author") or {}))
            }
            author_count = work.get("authors_count")
            complete = (
                isinstance(raw_authorships, list)
                and not work.get("is_authors_truncated")
                and len(slots) == len(raw_authorships)
                and (author_count is None or isinstance(author_count, int) and author_count <= len(raw_authorships))
            )
            current_owners = {
                owner
                for owner, _ in slots
                if (
                    existing_person := persons.get(
                        merged_alias.get(f"openalex:{owner}", merged_alias.get(owner, owner))
                    )
                )
                is None
                or authorship_snapshot_is_current(existing_person, owner, work_id, observed_at)
            }
            affected_people = source_people.get(work_id, set()) | publication_people.get(publication_id, set())
            for person_id in affected_people:
                person = persons[person_id]
                coalesce_authorships(person)
                affected_rows = [
                    row
                    for row in person.authored
                    if row.publication_id == publication_id and row.institution_source_id in {None, work_id}
                ]
                accepted_owners = {
                    row.institution_source_person_id or person.openalex_id or person.id
                    for row in affected_rows
                    if authorship_snapshot_is_current(
                        person,
                        row.institution_source_person_id or person.openalex_id or person.id,
                        work_id,
                        observed_at,
                    )
                }
                if person.id in source_people.get(work_id, ()):
                    reconcile_authorship_snapshot(person, work_id, slots, observed_at, complete=complete)
                if complete:
                    person.authored = [
                        row
                        for row in person.authored
                        if row not in affected_rows
                        or (row.institution_source_person_id or person.openalex_id or person.id) not in accepted_owners
                        or (row.institution_source_person_id or person.openalex_id or person.id, row.position) in slots
                    ]
            pub_date = work.get("publication_date")
            source = (work.get("primary_location") or {}).get("source") or {}
            normalized_publication = Publication(
                id=publication_id,
                title=_clean_markup(work.get("title")) or "Untitled",
                type=work.get("type"),
                fields=_fields(work),
                doi=work.get("doi"),
                openalex_url=work.get("id"),
                publication_date=date.fromisoformat(pub_date) if pub_date else None,
                year=int(pub_date[:4]) if pub_date else None,
                journal=source.get("display_name"),
                venue_type=source.get("type"),
                pdf_urls=list(
                    dict.fromkeys(
                        url
                        for location in [work.get("best_oa_location"), *(work.get("locations") or [])]
                        if (url := (location or {}).get("pdf_url"))
                    )
                ),
                abstract=_abstract(work),
                funding=_funding(work),
            )
            normalized_publication.abstract_provenance = semantic_abstract_provenance(normalized_publication.abstract)
            publication = deepcopy(existing_publication) if existing_publication else normalized_publication
            if primary_record:
                for field in (
                    "title",
                    "type",
                    "fields",
                    "doi",
                    "openalex_url",
                    "publication_date",
                    "year",
                    "journal",
                    "venue_type",
                    "abstract",
                    "abstract_provenance",
                    "funding",
                ):
                    setattr(publication, field, getattr(normalized_publication, field))
            publication.pdf_urls = list(
                dict.fromkeys(
                    [
                        *normalized_publication.pdf_urls,
                        *publication.pdf_urls,
                    ]
                )
            )
            publication.processing.pop("pdf", None)
            publications[publication_id] = publication
            source_authors = []
            external_kept = 0
            for position, authorship in enumerate(work.get("authorships") or [], start=1):
                author = authorship.get("author") or {}
                name = author.get("display_name") or ""
                if NOT_A_PERSON_NAME.search(name):
                    logger.info("normalize: %s lists a non-person in an author slot, skipping: %s", work_id, name)
                    continue
                openalex_id = _short_id(author.get("id"))
                person_id = openalex_id or _fallback_person_id(author)
                if not person_id:
                    continue
                source_person_id = person_id
                keys = [f"openalex:{person_id}", f"occurrence:{record_key}:{position}"]
                if orcid := _short_id(author.get("orcid")):
                    keys.append(f"orcid:{orcid}")
                owners = {merged_alias[key] for key in keys if key in merged_alias}
                if len(owners) > 1:
                    raise ValueError(
                        f"Conflicting exact author identities for {record_key}:{position}: {sorted(owners)}"
                    )
                person_id = next(iter(owners), merged_alias.get(person_id, person_id))
                institution_rors = authorship_institution_rors(authorship)
                is_itmo = ITMO_ROR_ID in (institution_rors or [])
                if not is_itmo:
                    # Positions keep counting, so the kept authorships stay at
                    # the positions the work listed them under.
                    external_kept += 1
                    if external_kept > EXTERNAL_AUTHORS_LIMIT:
                        continue
                person = persons.setdefault(
                    person_id,
                    Person(
                        id=person_id,
                        openalex_id=openalex_id,
                        is_itmo=False,
                        name_raw=author.get("display_name"),
                        membership_owner_sources=[
                            MembershipOwnerSources(
                                source_person_id=source_person_id,
                                work_ids=[],
                                orcid_ids=[],
                                observed_at=observed_at,
                            )
                        ],
                    ),
                )
                if person.schema_version >= 2 or person.id.startswith("per_"):
                    identifiers = []
                    if openalex_id:
                        identifiers.append(
                            {
                                "scheme": "openalex",
                                "value": openalex_id,
                                "normalized_key": f"openalex:{openalex_id}",
                                "url": author.get("id"),
                            }
                        )
                    if orcid := _short_id(author.get("orcid")):
                        identifiers.append(
                            {
                                "scheme": "orcid",
                                "value": orcid,
                                "normalized_key": f"orcid:{orcid}",
                                "url": author.get("orcid"),
                            }
                        )
                    if not identifiers:
                        value = f"{record_key}:{position}"
                        identifiers.append(
                            {"scheme": "occurrence", "value": value, "normalized_key": f"occurrence:{value}"}
                        )
                    known_keys = {item.get("normalized_key") for item in person.identifiers}
                    for identifier in identifiers:
                        key = identifier["normalized_key"]
                        if key not in known_keys:
                            person.identifiers.append(identifier)
                            known_keys.add(key)
                        merged_alias[key] = person_id
                source_people.setdefault(work_id, set()).add(person_id)
                publication_people.setdefault(publication_id, set()).add(person_id)
                source_authors.append(
                    {
                        "person_id": person_id,
                        "source_author_id": source_person_id,
                        "name": author.get("display_name"),
                        "position": position,
                        "affiliation": "; ".join(authorship.get("raw_affiliation_strings") or []) or None,
                        "institution_rors": institution_rors,
                        "observed_at": observed_at.isoformat() if observed_at else None,
                        "is_corresponding": bool(authorship.get("is_corresponding")),
                    }
                )
                if source_person_id not in current_owners:
                    continue
                person.orcid = person.orcid or _short_id(author.get("orcid"))
                extend_owner_sources(
                    person,
                    source_person_id,
                    work_id=work_id,
                    orcid_id=_short_id(author.get("orcid")),
                    observed_at=observed_at,
                )
                variants = author.get("display_name_alternatives") or []
                person.name_variants = list(dict.fromkeys([*person.name_variants, *variants]))
                authorship_record = Authorship(
                    publication_id=publication_id,
                    position=position,
                    affiliation="; ".join(authorship.get("raw_affiliation_strings") or []) or None,
                    is_corresponding=bool(authorship.get("is_corresponding")),
                    institution_source_person_id=source_person_id,
                    institution_source_id=work_id,
                )
                # Matched on (publication, position) rather than on equality:
                # one author legitimately appears twice on one work, but the
                # same slot must not come back as a second record just because
                # the persons stage filled in an affiliation the work omits.
                existing_authorship = next(
                    (
                        row
                        for row in person.authored
                        if row.publication_id == publication_id and row.position == position
                    ),
                    None,
                )
                if existing_authorship is None:
                    person.authored.append(authorship_record)
                    refresh_authorship_membership(
                        person,
                        authorship_record,
                        authorship,
                        source_person_id,
                        work_id,
                        observed_at,
                        snapshot_accepted=True,
                    )
                    continue
                refresh_authorship_membership(
                    person,
                    existing_authorship,
                    authorship,
                    source_person_id,
                    work_id,
                    observed_at,
                    snapshot_accepted=True,
                )
                existing_authorship.is_corresponding = (
                    existing_authorship.is_corresponding or authorship_record.is_corresponding
                )
                if authorship_record.affiliation:
                    # What the work states always wins over a filled-in value.
                    existing_authorship.affiliation = authorship_record.affiliation
                    existing_authorship.affiliation_source = None
            record = deepcopy(previous_record) if previous_record else {}
            source_fields = normalized_publication.model_dump(mode="json")
            record.update(
                {
                    field: source_fields[field]
                    for field in (
                        "title",
                        "type",
                        "fields",
                        "doi",
                        "publication_date",
                        "year",
                        "journal",
                        "venue_type",
                        "abstract",
                        "abstract_provenance",
                        "pdf_urls",
                    )
                }
            )
            old_authors = record.get("authors") or []
            by_slot = {(author.get("person_id"), author.get("position")): author for author in old_authors}
            for author in source_authors:
                key = (author["person_id"], author["position"])
                by_slot[key] = {**by_slot.get(key, {}), **author}
            record.update(
                {
                    "key": record_key,
                    "source": "openalex",
                    "source_id": work_id,
                    "source_url": work.get("id"),
                    "authors": [by_slot[(author["person_id"], author["position"])] for author in source_authors]
                    if complete
                    else list(by_slot.values()),
                    "metadata": {
                        **(record.get("metadata") or {}),
                        "observed_at": observed_at.isoformat() if observed_at else None,
                        "authorship_snapshot_complete": complete,
                        "funding": [item.model_dump(mode="json") for item in normalized_publication.funding],
                    },
                }
            )
            publication.source_records = [
                item for item in publication.source_records if item.get("key") != record_key
            ] + [record]
            publication.source_keys = list(dict.fromkeys([*publication.source_keys, record_key]))
            publication.sources = list(dict.fromkeys([*publication.sources, "openalex"]))
            publication_alias[record_key] = publication_id
        for person in persons.values():
            coalesce_authorships(person)
        # A withdrawn display slot is not a withdrawn authorship when another
        # retained source still supports the same person and publication.
        active_authorships = {
            (person.id, row.publication_id) for person in persons.values() for row in person.authored
        }
        for publication in publications.values():
            for record in publication.source_records:
                for author in record.get("authors") or []:
                    person_id = merged_alias.get(author.get("person_id"), author.get("person_id"))
                    person = persons.get(person_id)
                    if person is None or (person.id, publication.id) in active_authorships:
                        continue
                    active_authorships.add((person.id, publication.id))
                    openalex_source = record.get("source") == "openalex"
                    person.authored.append(
                        Authorship(
                            publication_id=publication.id,
                            position=author.get("position"),
                            affiliation=author.get("affiliation"),
                            is_corresponding=bool(author.get("is_corresponding")),
                            institution_rors=author.get("institution_rors") if openalex_source else None,
                            institution_source_person_id=author.get("source_author_id") if openalex_source else None,
                            institution_source_id=record.get("source_id") if openalex_source else None,
                            institution_observed_at=source_observed_at(author.get("observed_at"))
                            if openalex_source
                            else None,
                        )
                    )
        for person in persons.values():
            apply_membership(person)
        self.prepared.write_models("publications", publications.values())
        self.prepared.write_models("persons", persons.values())
        return {"publications": len(publications), "persons": len(persons)}
