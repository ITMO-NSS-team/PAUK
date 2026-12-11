"""Compatibility entry point for ``pauk versions split``."""

import sys

from pauk.cli import main as pauk_main


def main() -> None:
    pauk_main(["versions", "split", *sys.argv[1:]])


if __name__ == "__main__":
    main()
