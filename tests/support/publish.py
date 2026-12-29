from pauk.graph.jsonl_loader import load_prepared_rows
from pauk.graph.load import ENTITY_FILES
from pauk.storage import PreparedStore


def group_rows(prepared: PreparedStore) -> dict[str, list[dict]]:
    """Read the current group in the format expected by load_prepared_rows."""
    return {filename: list(prepared.read_rows(entity)) for entity, filename in ENTITY_FILES.items()}


def load_group(client, prepared: PreparedStore) -> set[str]:
    """Exercise the row loader without the locks and overrides of a full publish."""
    return load_prepared_rows(client, group_rows(prepared))
