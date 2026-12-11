"""Rebuild the static index of publication videos from the served directory."""

import argparse
import json
import os
import re
from pathlib import Path

from pauk.storage.atomic import AtomicWriter

VIDEO_FILENAME = re.compile(
    r"(?:W[0-9]+|pub_[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.mp4"
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="directory containing <publication key>.mp4 files")
    args = parser.parse_args()
    if not args.directory.is_dir():
        parser.error(f"directory does not exist: {args.directory}")

    keys = sorted(
        path.stem
        for path in args.directory.iterdir()
        if VIDEO_FILENAME.fullmatch(path.name)
        and path.is_file()
        and path.stat().st_size > 0
    )
    with AtomicWriter(args.directory / "index.json") as index:
        json.dump(keys, index)
        index.write("\n")
        os.fchmod(index.fileno(), 0o644)
    print(f"Indexed {len(keys)} publication videos")


if __name__ == "__main__":
    main()
