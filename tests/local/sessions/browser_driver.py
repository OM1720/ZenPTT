"""Wait for the job-owned browser observer to close the assigned session."""

import argparse
from pathlib import Path
import time


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--path", type=Path, required=True)
    args, _ = parser.parse_known_args()
    deadline = time.monotonic() + 40
    while not (args.path / "browser-finished.json").exists():
        if (
            args.path / "browser-failure.json"
        ).exists() or time.monotonic() >= deadline:
            raise RuntimeError("Linux Chrome observation did not complete")
        time.sleep(0.02)


if __name__ == "__main__":
    main()
