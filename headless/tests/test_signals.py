"""Checks standalone signal handlers leave host-owned handlers intact."""

import signal

import pytest

from zenptt_headless.signals import temporary_signal_handlers


@pytest.mark.parametrize("fail_during_run", [False, True])
def test_temporary_handlers_restore_host_handlers(monkeypatch, fail_during_run) -> None:
    host = {signal.SIGINT: object(), signal.SIGTERM: object()}
    current = host.copy()

    monkeypatch.setattr(signal, "getsignal", lambda signum: current[signum])
    monkeypatch.setattr(signal, "signal", lambda signum, handler: current.__setitem__(signum, handler))

    def handler(_signum, _frame) -> None:
        pass

    if fail_during_run:
        with pytest.raises(RuntimeError, match="startup failed"):
            with temporary_signal_handlers(handler):
                assert all(current[signum] is handler for signum in host)
                raise RuntimeError("startup failed")
    else:
        with temporary_signal_handlers(handler):
            assert all(current[signum] is handler for signum in host)

    assert current == host


def test_temporary_handlers_skip_unavailable_signal(monkeypatch) -> None:
    host = {signal.SIGINT: object(), signal.SIGTERM: object()}
    current = host.copy()

    monkeypatch.setattr(signal, "getsignal", lambda signum: current[signum])

    def install(signum, handler) -> None:
        if signum == signal.SIGTERM and handler is temporary:
            raise ValueError("not main thread")
        current[signum] = handler

    monkeypatch.setattr(signal, "signal", install)

    def temporary(_signum, _frame) -> None:
        pass

    with temporary_signal_handlers(temporary):
        assert current[signal.SIGINT] is temporary
        assert current[signal.SIGTERM] is host[signal.SIGTERM]
    assert current == host
