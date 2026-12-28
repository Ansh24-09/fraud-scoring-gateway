"""A failure-rate circuit breaker with closed, open and half-open states."""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from enum import IntEnum


class State(IntEnum):
    closed = 0
    half_open = 1
    open = 2


class CircuitBreaker:
    """Opens when the failure *rate* over a rolling window crosses a threshold.

    A count-based breaker ("20 failures in 5 s") trips at high traffic on a
    harmless 0.5% timeout rate. A rate with a minimum call volume does not: an
    occasional slow call just falls back on its own, while a model that is
    really sick (say half its calls blow the budget) trips the breaker and
    stops costing anything on the hot path.

    Calls are counted in one-second buckets, so memory stays constant at any RPS.
    While open, ``allow()`` returns False. After ``cooldown_s`` a few probes are
    let through (half-open); ``probes`` successes close it, one failure reopens it.

    Every allowed call must end in ``record_success``, ``record_failure`` or ``release``.
    As a backstop, probes that never report back expire after another cooldown, so the
    breaker can't stay half-open forever.
    """

    def __init__(
        self,
        name: str,
        failure_rate: float = 0.5,
        min_calls: int = 50,
        window_s: int = 10,
        cooldown_s: float = 2.0,
        probes: int = 3,
        clock: Callable[[], float] = time.monotonic,
        on_change: Callable[[str, State], None] | None = None,
    ) -> None:
        self.name = name
        self._rate = failure_rate
        self._min_calls = min_calls
        self._window = int(window_s)
        self._cooldown = cooldown_s
        self._probes = probes
        self._clock = clock
        self._on_change = on_change
        self._buckets: dict[int, list[int]] = {}  # second -> [ok, fail]
        self._state = State.closed
        self._opened_at = 0.0
        self._probes_out = 0
        self._probe_ok = 0
        self._last_probe_at = 0.0
        self._lock = threading.Lock()

    @property
    def state(self) -> State:
        with self._lock:
            self._maybe_half_open()
            return self._state

    def _set(self, st: State) -> None:
        if st != self._state:
            self._state = st
            if self._on_change:
                self._on_change(self.name, st)

    def _maybe_half_open(self) -> None:
        if self._state == State.open and self._clock() - self._opened_at >= self._cooldown:
            self._set(State.half_open)
            self._probes_out = 0
            self._probe_ok = 0

    def allow(self) -> bool:
        with self._lock:
            self._maybe_half_open()
            if self._state == State.closed:
                return True
            if self._state == State.half_open:
                now = self._clock()
                if self._probes_out >= self._probes and now - self._last_probe_at >= self._cooldown:
                    self._probes_out = self._probe_ok
                if self._probes_out < self._probes:
                    self._probes_out += 1
                    self._last_probe_at = now
                    return True
            return False

    def release(self) -> None:
        """Give back an allowed call that ended with no verdict, such as a cancelled request."""
        with self._lock:
            if self._state == State.half_open and self._probes_out > self._probe_ok:
                self._probes_out -= 1

    def _bucket(self, now: float) -> list[int]:
        sec = math.floor(now)
        b = self._buckets.get(sec)
        if b is None:
            b = self._buckets[sec] = [0, 0]
            for old in [k for k in self._buckets if k <= sec - self._window]:
                del self._buckets[old]
        return b

    def failure_rate(self) -> tuple[float, int]:
        now = math.floor(self._clock())
        ok = fail = 0
        for sec, (o, f) in self._buckets.items():
            if sec > now - self._window:
                ok += o
                fail += f
        n = ok + fail
        return (fail / n if n else 0.0), n

    def record_success(self) -> None:
        with self._lock:
            if self._state == State.half_open:
                self._probe_ok += 1
                if self._probe_ok >= self._probes:
                    self._buckets.clear()
                    self._set(State.closed)
                return
            if self._state == State.closed:
                self._bucket(self._clock())[0] += 1

    def record_failure(self) -> None:
        with self._lock:
            now = self._clock()
            if self._state == State.half_open:
                self._trip(now)
                return
            if self._state != State.closed:
                return
            self._bucket(now)[1] += 1
            rate, n = self.failure_rate()
            if n >= self._min_calls and rate >= self._rate:
                self._trip(now)

    def _trip(self, now: float) -> None:
        self._opened_at = now
        self._buckets.clear()
        self._set(State.open)
