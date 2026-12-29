"""A shared budget follows immutable PCM owners, including retained aliases."""

# Charges shared PCM chunks once and returns capacity when the last tracked owner is collected.

from __future__ import annotations

import threading
import weakref

from .types import PcmAudio

MAX_PCM_BYTES = 64 * 1024 * 1024


class PcmBudgetExceeded(RuntimeError):
    pass


class PcmBudget:
    def __init__(self, limit: int = MAX_PCM_BYTES) -> None:
        self._lock = threading.RLock()
        self.used_bytes = 0
        self._audio = {}
        self._buffers = {}
        self.on_capacity = lambda: None
        self.trace = None
        self.set_limit(limit)

    def set_limit(self, limit: int) -> None:
        with self._lock:
            if not 0 < limit <= MAX_PCM_BYTES or self.used_bytes > limit:
                raise ValueError("PCM budget must cover existing audio and be at most 64 MiB")
            self.limit = limit

    def reserve(self, size: int) -> None:
        with self._lock:
            refused = size < 0 or self.used_bytes + size > self.limit
            if not refused:
                self.used_bytes += size
            used, limit = self.used_bytes, self.limit
        self._emit('refused' if refused else 'reserve', max(0, size), used, limit)
        if refused:
            raise PcmBudgetExceeded("pcm_budget_exceeded")

    def release(self, size: int) -> None:
        with self._lock:
            if not 0 <= size <= self.used_bytes:
                raise ValueError("Invalid budget release")
            self.used_bytes -= size
            used, limit = self.used_bytes, self.limit
        if size:
            self._emit('release', size, used, limit)
            self.on_capacity()

    def _emit(self, action, size, used, limit, *, shared=False):
        if self.trace is not None:
            try:
                self.trace('budget', action=action, bytes=size, used_bytes=used,
                           limit_bytes=limit, shared=shared)
            except Exception:
                # Capacity/accounting cannot depend on an observer.
                pass

    def admit(self, audio: PcmAudio, *, prepaid: int = 0) -> bool:
        with self._lock:
            key = id(audio)
            if key in self._audio:
                if not 0 <= prepaid <= self.used_bytes:
                    raise ValueError("Invalid budget release")
                self.used_bytes -= prepaid
                extra, added, refund, refused, shared = 0, 0, prepaid, False, True
            else:
                chunks = {id(c): len(c) for c in audio.chunks}
                extra = sum(size for k, size in chunks.items() if k not in self._buffers)
                added, refund = max(0, extra - prepaid), max(0, prepaid - extra)
                refused = self.used_bytes + added > self.limit
                shared = extra < audio.byte_length
                if not refused:
                    if refund > self.used_bytes:
                        raise ValueError("Invalid budget release")
                    self.used_bytes += added - refund
                    for k, size in chunks.items():
                        _, count = self._buffers.get(k, (size, 0))
                        self._buffers[k] = (size, count + 1)

                    def released(_ref):
                        with self._lock:
                            self._audio.pop(key)
                            freed = 0
                            for k in chunks:
                                size, count = self._buffers[k]
                                if count == 1:
                                    self._buffers.pop(k)
                                    freed += size
                                else:
                                    self._buffers[k] = (size, count - 1)
                            self.used_bytes -= freed
                            used, limit = self.used_bytes, self.limit
                        if freed:
                            self._emit('release', freed, used, limit)
                            self.on_capacity()

                    self._audio[key] = weakref.ref(audio, released)
            used, limit = self.used_bytes, self.limit
        # Publish only after the outer accounting lock, including alias/finalizer paths.
        if refused:
            self._emit('refused', added, used, limit, shared=shared)
            return False
        if added:
            self._emit('reserve', added, used, limit)
        if refund:
            self._emit('release', refund, used, limit)
            self.on_capacity()
        self._emit('admit', extra, used, limit, shared=shared)
        return True
