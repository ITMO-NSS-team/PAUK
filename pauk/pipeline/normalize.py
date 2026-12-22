from __future__ import annotations

import html
import re
from copy import deepcopy
from hashlib import sha1
from xml.etree import ElementTree

from pauk.models import Funding, Person
from pauk.models.person import MembershipOwnerSources, distinct_github_logins
from pauk.pipeline.github_matches import apply_matches, retract_matches
from pauk.pipeline.membership import (
    apply_membership,
    coalesce_authorships,
    membership_source_owners,
    merge_owner_sources,
)
from pauk.storage import PreparedStore, RawStore

ITMO_ROR_ID = "04txgxn49"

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
        for owner in membership_source_owners(person) - inventoried:
            person.membership_owner_sources.append(MembershipOwnerSources(source_person_id=owner))
    tracked = base.github_match is not None or extra.github_match is not None
    matches = []
    if tracked:
        matches = retract_matches(base)
        for match in retract_matches(extra):
            if match not in matches:
                matches.append(match)
    base.github_accounts = distinct_github_logins(
        base.github, *base.github_accounts, extra.github, *extra.github_accounts
    )
    base.is_itmo = base.is_itmo or extra.is_itmo
    base.schema_version = max(base.schema_version, extra.schema_version)
    if base.id != extra.id:
        base.merged_ids = list(dict.fromkeys([*base.merged_ids, extra.id, *extra.merged_ids]))
    base.membership_owner_sources = merge_owner_sources(
        base.membership_owner_sources,
        extra.membership_owner_sources,
    )
    for field in Person.model_fields:
        if field in {
            "id",
            "openalex_id",
            "is_itmo",
            "processing",
            "github_match",
            "github_accounts",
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
            cleared_contributions=(extra.github_match.cleared_contributions if extra.github_match else ()),
            withdrawn_logins=extra.github_match.withdrawn_logins if extra.github_match else (),
        )
    return base


class OpenAlexNormalizer:
    """Compatibility facade for the source-neutral normalization pipeline."""

    def __init__(self, raw: RawStore, prepared: PreparedStore) -> None:
        self.raw = raw
        self.prepared = prepared

    def run(self) -> dict[str, int]:
        from pauk.ingest.normalizer import PublicationNormalizer

        return PublicationNormalizer(self.raw, self.prepared).run("openalex")
