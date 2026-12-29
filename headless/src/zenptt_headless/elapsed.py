"""Suspend-inclusive elapsed clock; injected clocks remain the test boundary."""

# Uses OS clocks that keep running during suspend so protocol deadlines still age.

import sys
import time


def elapsed_ms() -> int:
    if sys.platform == "linux":
        return time.clock_gettime_ns(time.CLOCK_BOOTTIME) // 1_000_000
    if sys.platform == "win32":
        import ctypes

        clock = ctypes.windll.kernel32.GetTickCount64
        clock.restype = ctypes.c_ulonglong
        return clock()
    raise RuntimeError("A suspend-inclusive elapsed clock is required")
