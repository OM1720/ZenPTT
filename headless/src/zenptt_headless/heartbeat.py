"""One matched ping stream and transport-local clock samples."""

# Matches one outstanding ping per transport and retains validated samples for server clock mapping.

from dataclasses import dataclass, field

from .protocol import AudioPolicy, MAX_SAFE_INTEGER, integer


@dataclass(frozen=True)
class ClockSample:
    transport_id: int
    ping_id: int
    c1: int
    s2: int
    s3: int
    c4: int

    def mapping(self, policy):
        for value in (self.c1, self.s2, self.s3, self.c4):
            integer(value, 0, MAX_SAFE_INTEGER)
        duration = self.c4 - self.c1
        rtt = self.rtt
        if (self.s3 < self.s2 or rtt < 0 or duration < 0
                or duration >= min(policy.audio_lifetime_ms,
                                   policy.initial_lease_ms, policy.active_lease_ms)):
            raise ValueError('Invalid clock sample')
        numerator = integer((self.s2 - self.c1) + (self.s3 - self.c4),
                            -MAX_SAFE_INTEGER, MAX_SAFE_INTEGER)
        return numerator // 2, (rtt + 1) // 2 + 1

    @property
    def rtt(self):
        return (self.c4 - self.c1) - (self.s3 - self.s2)


class LatePong(Exception):
    """A reply matched the current exchange after its deadline."""


@dataclass
class HeartbeatState:
    transport_id: int
    outstanding: tuple[int, int] | None = None
    last_send_ms: int | None = None
    samples: list[ClockSample] = field(default_factory=list)
    trace: object = field(default=None, repr=False, compare=False)

    def due(self, now, policy):
        return self.outstanding is None and (
            self.last_send_ms is None or now >= self.last_send_ms + policy.heartbeat_interval_ms)

    def expired(self, now, policy):
        return self.outstanding is not None and now > self.outstanding[1] + policy.pong_timeout_ms

    def sent(self, ping_id, now):
        if self.outstanding is not None:
            raise ValueError('Only one outstanding ping is allowed')
        self.outstanding = (ping_id, now)
        self.last_send_ms = now

    def pong(self, message, now, policy, transport_id):
        if (transport_id != self.transport_id
                or self.outstanding != (message['id'], message['client_send_ms'])):
            if self.trace:
                self.trace('heartbeat', action='ignored', ping_id=message['id'], c1=message['client_send_ms'])
            return False
        if self.expired(now, policy):
            raise LatePong
        sample = ClockSample(transport_id, message['id'], message['client_send_ms'],
                             message['server_receive_ms'], message['server_send_ms'], now)
        self.outstanding = None
        try:
            offset, error = sample.mapping(policy)
        except ValueError:
            if self.trace:
                self.trace('clock_sample', action='rejected', ping_id=sample.ping_id,
                           c1=sample.c1, s2=sample.s2, s3=sample.s3, c4=sample.c4, cause='invalid_clock')
            return True
        self.samples.append(sample)
        self.samples[:] = self.samples[-2:]
        if self.trace:
            self.trace('clock_sample', action='accepted', ping_id=sample.ping_id,
                       c1=sample.c1, s2=sample.s2, s3=sample.s3, c4=sample.c4,
                       offset_ms=offset, error_ms=error)
        return True

    def next_wake(self, policy: AudioPolicy):
        if self.outstanding is not None:
            return self.outstanding[1] + policy.pong_timeout_ms + 1
        return (self.last_send_ms or 0) + policy.heartbeat_interval_ms
