"""Temporarily install process shutdown handlers for standalone entry points."""

# Restores the caller's SIGINT and SIGTERM handlers when the standalone runner exits.

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import signal


@contextmanager
def temporary_signal_handlers(handler: Callable[..., None]) -> Iterator[None]:
    previous: list[tuple[signal.Signals, signal.Handlers]] = []
    try:
        for signum in (signal.SIGINT, signal.SIGTERM):
            try:
                current = signal.getsignal(signum)
                signal.signal(signum, handler)
                previous.append((signum, current))
            except ValueError:
                pass
        yield
    finally:
        for signum, current in previous:
            signal.signal(signum, current)
