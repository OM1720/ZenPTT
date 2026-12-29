"""Run one verification command with a hard wall-clock limit."""

from __future__ import annotations

import os
import signal
import subprocess
import sys


def stop_tree(process):
    if os.name == 'nt':
        subprocess.run(['taskkill', '/pid', str(process.pid), '/t', '/f'],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
        if process.poll() is None:
            process.kill()
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait(timeout=15)


def main() -> int:
    if len(sys.argv) < 3:
        raise SystemExit("usage: run-bounded.py SECONDS COMMAND [ARG ...]")
    timeout = float(sys.argv[1])
    process = subprocess.Popen(sys.argv[2:], start_new_session=os.name != 'nt')
    try:
        return process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        stop_tree(process)
        print(f"Command exceeded {timeout:g} seconds: {' '.join(sys.argv[2:])}", file=sys.stderr)
        return 124
    except KeyboardInterrupt:
        stop_tree(process)
        raise


if __name__ == "__main__":
    raise SystemExit(main())
