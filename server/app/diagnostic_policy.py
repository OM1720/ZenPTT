"""Operator control for Android and browser support collection."""

import argparse
from pathlib import Path

from .settings import Settings

_MARKER_NAME = ".client-diagnostics-enabled"


def collection_enabled(directory: Path) -> bool:
    return (directory / _MARKER_NAME).is_file()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("on", "off", "status"))
    args = parser.parse_args()
    directory = Settings().diagnostics_directory
    marker = directory / _MARKER_NAME
    if args.action == "on":
        directory.mkdir(parents=True, exist_ok=True)
        marker.touch(mode=0o600)
    elif args.action == "off":
        marker.unlink(missing_ok=True)
    print("on" if collection_enabled(directory) else "off")


if __name__ == "__main__":
    main()
