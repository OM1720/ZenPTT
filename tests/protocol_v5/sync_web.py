"""Keep test-only copies inside the existing web Docker context byte-identical."""

import argparse
from pathlib import Path

NAMES = ("policy.json", "controls.json", "binary.json", "traces.json")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="refresh copies after fixture review")
    args = parser.parse_args()
    source = Path(__file__).resolve().parent
    target = source.parents[1] / "web/fixtures/protocol-v5"
    if args.write:
        target.mkdir(parents=True, exist_ok=True)
    for name in NAMES:
        expected = (source / name).read_bytes()
        if args.write:
            (target / name).write_bytes(expected)
        if not (target / name).is_file() or (target / name).read_bytes() != expected:
            raise SystemExit(f"Fixture copy differs: {name}; review then run sync_web.py --write")
    print("Four web fixture copies match canonical bytes")


if __name__ == "__main__":
    main()
