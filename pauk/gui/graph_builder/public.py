"""The public variant of the site data: what GitHub Pages may serve.

The private files are rewritten, not filtered by the site: a field hidden by
CSS is still in the JSON anyone can download. Every row is cut down to a
whitelist, so a field added to the builder later stays private until someone
adds it here on purpose.

- Author labels show surnames and initials. Full names are stored in the cards.
- Author keys are renumbered (`a0`, `a1`, ...). The real ones are OpenAlex ids,
  which lead to the full name in one lookup, or `manual_person_<surname>_<name>`,
  which spell it out. Sequential keys mean a shared public link to an author
  card does not survive a rebuild; that is the price of keys that carry nothing.
- `authors-detail.json` keeps full names and the per-publication author position
  and corresponding flag. Emails, ORCID/GitHub/Scholar ids, degrees, affiliations,
  name variants and the record timestamps stay in the private build.
"""

from __future__ import annotations

import re

from .nodes import author_label

AUTHOR_FIELDS = ("key", "kind", "is_itmo", "dept", "label", "label_en", "pubs_count", "rank", "gx", "gy")
REPO_FIELDS = ("key", "kind", "dept", "group", "label", "stars", "rank", "gx", "gy")
PUB_FIELDS = ("key", "kind", "dept", "depts", "year", "n_authors", "rank", "gx", "gy")
AUTHOR_DETAIL_FIELDS = ("key", "name_ru", "name_en", "pub_roles")
REPO_DETAIL_FIELDS = ("key", "description", "url", "has_readme", "license", "contributors", "owner_type")


PUB_DETAIL_FIELDS = (
    "key",
    "label",
    "journal",
    "doi",
    "has_code",
    "code_url",
    "type",
    "fields",
    "funding",
    "openalex_url",
    "abstract",
)

EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


SCRAPED_AUTHOR_BLOCK = re.compile(r"orcid\.org/|More by ", re.IGNORECASE)


AUTHOR_EDGE_ENDS = {"coauth_edges": ("s", "t"), "repo_author_edges": ("t",), "all_edges": ("s",)}


def _full_name(row: dict, lang: str) -> str:
    """Prefer the structured name, with the original display name as a fallback."""
    parts = [row.get(f"{part}_{lang}") for part in ("surname", "first_name", "second_name")]
    if parts[0] and any(parts[1:]):
        return " ".join(part.strip() for part in parts if part and part.strip())
    return (row.get(f"name_{lang}") or parts[0] or "").strip()


def _short_name(row: dict, lang: str) -> str:
    surname, first, second = (row.get(f"{part}_{lang}") for part in ("surname", "first_name", "second_name"))
    if surname and (first or second):
        return author_label(surname, first, second)
    parts = _full_name(row, lang).split(maxsplit=1)
    if len(parts) < 2:
        return " ".join(parts)
    surname, given = parts
    initials = "".join(f"{word[0].upper()}." for word in given.replace(".", " ").split())
    return f"{surname} {initials}" if initials else surname


def public_author_labels(row: dict) -> tuple[str, str]:
    """Short Russian and English labels for map nodes."""
    label_ru = _short_name(row, "ru")
    label_en = _short_name(row, "en")
    return label_ru or label_en, label_en or label_ru


def _pick(row: dict, fields: tuple[str, ...]) -> dict:
    return {field: row[field] for field in fields if field in row}


def public_abstract(text: str) -> str:
    """The abstract without emails, or "" when it carries a scraped author block."""
    if SCRAPED_AUTHOR_BLOCK.search(text):
        return ""
    return EMAIL.sub("", text)


def to_public(summary: dict, detail: dict[str, list[dict]], persons: list[dict]) -> tuple[dict, dict[str, list[dict]]]:
    """Rewrites the private `(summary, detail)` of `GraphDataBuilder.build()` for publishing.

    Args:
        summary: Contents of the private `graph-data.json`.
        detail: `{"authors": [...], "repos": [...], "pubs": [...]}`, the private detail files.
        persons: Snapshot person rows, the source of the full author names.

    Returns:
        The same shape, safe to publish.
    """
    person_by_id = {row["id"]: row for row in persons}
    new_key = {author["key"]: f"a{i}" for i, author in enumerate(summary["authors"])}

    authors = []
    for author in summary["authors"]:
        label, label_en = public_author_labels(person_by_id.get(author["key"], {}))
        authors.append(
            {**_pick(author, AUTHOR_FIELDS), "key": new_key[author["key"]], "label": label, "label_en": label_en}
        )

    public_summary = {
        **summary,
        "authors": authors,
        "repos": [_pick(row, REPO_FIELDS) for row in summary["repos"]],
        "pubs": [_pick(row, PUB_FIELDS) for row in summary["pubs"]],
    }
    for edges, ends in AUTHOR_EDGE_ENDS.items():
        public_summary[edges] = [{**edge, **{end: new_key[edge[end]] for end in ends}} for edge in summary[edges]]

    public_detail = {
        "authors": [
            {
                **_pick(row, AUTHOR_DETAIL_FIELDS),
                "key": new_key[row["key"]],
                "name_ru": _full_name(person_by_id.get(row["key"], {}), "ru"),
                "name_en": _full_name(person_by_id.get(row["key"], {}), "en"),
            }
            for row in detail["authors"]
            if row["key"] in new_key
        ],
        "repos": [_pick(row, REPO_DETAIL_FIELDS) for row in detail["repos"]],
        "pubs": [
            {**_pick(row, PUB_DETAIL_FIELDS), "abstract": public_abstract(row.get("abstract") or "")}
            for row in detail["pubs"]
        ],
    }
    return public_summary, public_detail
