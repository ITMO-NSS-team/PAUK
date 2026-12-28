"""Content-bound provenance for abstracts normalized without flattening formulas."""

from hashlib import sha256

SEMANTIC_ABSTRACT_POLICY = "openalex-semantic-v2"


def semantic_abstract_provenance(abstract: str | None) -> str | None:
    """Mark text produced by the semantic parser, not arbitrary legacy text."""
    if abstract is None:
        return None
    return f"{SEMANTIC_ABSTRACT_POLICY}:{sha256(abstract.encode()).hexdigest()}"


def has_semantic_abstract(row: dict) -> bool:
    """Reject unknown normalization and markers inherited from different text."""
    provenance = row.get("abstract_provenance")
    return bool(provenance) and provenance == semantic_abstract_provenance(row.get("abstract"))
