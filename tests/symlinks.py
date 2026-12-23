"""Filesystem capabilities required by tests that use real symlinks."""

import os
import tempfile
import unittest
from pathlib import Path


def _directory_links() -> tuple[bool, bool]:
    """Check Windows directory symlink creation and atomic replacement separately."""
    if os.name != "nt":
        return True, True
    with tempfile.TemporaryDirectory() as root:
        target = Path(root) / "target"
        target.mkdir()
        old, new = Path(root) / "old", Path(root) / "new"
        try:
            old.symlink_to(target.name, target_is_directory=True)
        except OSError as error:
            if error.winerror == 1314:
                return False, False
            raise
        new.symlink_to(target.name, target_is_directory=True)
        try:
            new.replace(old)
        except PermissionError as error:
            if error.winerror == 5:
                return True, False
            raise
        return True, True


_links, _replace = _directory_links()
requires_symlinks = unittest.skipUnless(_links, "Windows symlink privilege required")
requires_atomic_replace = unittest.skipUnless(_replace, "Atomic directory symlink replacement required")
