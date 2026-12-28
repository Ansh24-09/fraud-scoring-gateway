from gateway.breaker import CircuitBreaker, State


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def make(**kw):
    c = Clock()
    args = dict(failure_rate=0.5, min_calls=10, window_s=10, cooldown_s=5, probes=2, clock=c)
    args.update(kw)
    return CircuitBreaker("m", **args), c


def test_occasional_failures_do_not_trip():
    b, c = make()
    for i in range(1000):
        c.t = i * 0.01
        if i % 100 == 0:
            b.record_failure()  # 1% failure rate
        else:
            b.record_success()
    assert b.state == State.closed


def test_needs_minimum_volume():
    b, _ = make()
    for _ in range(5):
        b.record_failure()
    assert b.state == State.closed  # 100% failures but only 5 calls


def test_high_failure_rate_trips_and_recovers():
    b, c = make()
    for _ in range(4):
        b.record_success()
    for _ in range(6):
        b.record_failure()
    assert b.state == State.open and not b.allow()

    c.t = 5.1
    assert b.allow() and b.allow()  # two probes
    assert not b.allow()
    b.record_success()
    assert b.state == State.half_open
    b.record_success()
    assert b.state == State.closed


def test_failed_probe_reopens():
    b, c = make(min_calls=1)
    b.record_failure()
    assert b.state == State.open
    c.t = 6
    assert b.allow()
    b.record_failure()
    assert b.state == State.open
    c.t = 7
    assert not b.allow()


def test_old_failures_age_out():
    b, c = make()
    for _ in range(9):
        b.record_failure()
    c.t = 20
    b.record_failure()
    assert b.state == State.closed


def _half_open():
    b, c = make(min_calls=1)
    b.record_failure()
    c.t = 6
    assert b.allow() and b.allow() and not b.allow()
    return b, c


def test_released_probe_can_be_used_again():
    b, _ = _half_open()
    b.release()
    assert b.allow() and not b.allow()


def test_lost_probes_expire():
    b, c = _half_open()  # both probes vanish without reporting a result
    c.t = 11.5
    assert b.allow() and b.allow()
    b.record_success()
    b.record_success()
    assert b.state == State.closed
