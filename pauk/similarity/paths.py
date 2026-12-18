"""Protect source artifacts when CLI stages write derived output."""

from collections.abc import Iterable
from pathlib import Path


def manifest_root(source: Path) -> Path:
    """Find the artifact root for a directory, current manifest or version, including aliases."""
    path = (source / "manifest.json" if source.is_dir() else source).resolve()
    if path.parent.name == "versions" and path.name != "manifest.json":
        return path.parent.parent
    return path.parent


def separate_output(out: Path, sources: Iterable[Path], *, label: str, new_or_empty: bool = False) -> None:
    """Resolve aliases before checking both ancestor directions, without creating paths."""
    output = out.resolve()
    if any(output.is_relative_to(root) or root.is_relative_to(output)
           for source in sources for root in (source.resolve(),)):
        raise ValueError(f"{label} output must be separate from all input paths")
    if new_or_empty and output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise ValueError(f"{label} output must be new or empty to preserve previous results")
