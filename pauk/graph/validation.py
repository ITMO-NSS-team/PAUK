"""Required values at graph publication and ordinary editing boundaries."""


class CsvNodeError(ValueError):
    """A CSV node cannot be safely applied to its matched graph records."""


class RepositoryNameError(CsvNodeError):
    """A repository row would leave the node without a usable name."""


class RepositoryUrlError(CsvNodeError):
    """A repository row would leave the node without a usable URL."""


def usable_repository_name(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def validate_repository_name(value: object) -> None:
    """Require a supplied name without inventing or rewriting its value."""
    if not usable_repository_name(value):
        raise RepositoryNameError("Repository.name must be a non-empty string")


def validate_repository_url(value: object) -> None:
    """Require a stored address without restricting it to one hosting service."""
    if not isinstance(value, str) or not value.strip():
        raise RepositoryUrlError("Repository.url must be a non-empty string")


def validate_authorship_properties(properties: dict) -> None:
    """Reject values that would corrupt evidence when duplicate rows are merged."""
    value = properties.get("is_corresponding")
    if value is not None and type(value) is not bool:
        raise ValueError("AUTHORED.is_corresponding must be a boolean or null")
    value = properties.get("institution_rors")
    if value is not None and (not isinstance(value, list) or not all(isinstance(item, str) for item in value)):
        raise ValueError("AUTHORED.institution_rors must be a list of strings or null")
    for field in ("institution_source_person_id", "institution_source_id"):
        value = properties.get(field)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"AUTHORED.{field} must be a string or null")
