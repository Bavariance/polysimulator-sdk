"""The client paces itself from the server's ``X-RateLimit-*`` headers (0.7.0).

A free key is limited to 2 requests per second and 120 per minute, in fixed
clock windows that count rejected requests too. Before 0.7.0 the SDK only kept
a 50 ms floor between requests, so a plain loop on a free key hit ``429`` on
its third call (measured on staging, 2026-11-10). Now:

* ``X-RateLimit-Limit-Per-Second: N`` spaces request starts ``1.1 / N`` s apart;
* ``X-RateLimit-Remaining: 0`` holds the next request until
  ``X-RateLimit-Reset`` (the per-minute window), unless that is longer than
  ``max_retry_after``;
* ``pace_from_headers=False`` turns both off.

Also here: the retry jitter (equal jitter on back-off, an add-only spread on a
``429``'s ``Retry-After``).
"""

from __future__ import annotations

import asyncio
from email.utils import formatdate

import httpx
import pytest

import polysim_sdk._http as http_core
from polysim_sdk import AsyncPolySimClient, PolySimClient
from polysim_sdk._http import (
    PACING_MARGIN,
    _equal_jitter,
    _rate_limit_wait,
    _RateLimitPacer,
    _seconds_until_reset,
)

BASE_URL = "https://api.polysimulator.test"
API_KEY = "ps_live_pacingkey"

EPOCH = 1_800_000_000  # 2027-01-15T08:00:00Z, a whole minute


def _free_tier_headers(remaining: int = 100, reset_in: int = 30) -> dict[str, str]:
    return {
        "X-RateLimit-Limit": "120",
        "X-RateLimit-Remaining": str(remaining),
        "X-RateLimit-Reset": str(EPOCH + reset_in),
        "X-RateLimit-Limit-Per-Second": "2",
        "X-RateLimit-Remaining-Per-Second": "1",
        "Date": formatdate(EPOCH, usegmt=True),
    }


class FakeClock:
    """Stands in for ``_http``'s ``time`` module: sleeping advances the clock.

    Pacing records when each request really went out, so a recorder that does
    not move the clock would make every start look simultaneous; this one
    behaves like real time without waiting.
    """

    def __init__(self) -> None:
        self.now = 5000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return EPOCH + self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch) -> FakeClock:
    fake = FakeClock()
    monkeypatch.setattr(http_core, "time", fake)
    monkeypatch.setattr(http_core.random, "random", lambda: 0.0)
    return fake


@pytest.fixture
def async_clock(monkeypatch, clock) -> FakeClock:
    async def _sleep(seconds: float) -> None:
        clock.sleep(seconds)

    monkeypatch.setattr(asyncio, "sleep", _sleep)
    return clock


def _record_starts(transport, clock: FakeClock) -> list[float]:
    """When each request really went out: the clock at ``started()``."""
    starts: list[float] = []
    started = transport._pacer.started

    def _started(at: float) -> None:
        starts.append(clock.now)
        started(at)

    transport._pacer.started = _started
    return starts


def _gaps(starts: list[float]) -> list[float]:
    ordered = sorted(starts)
    return [ordered[i + 1] - ordered[i] for i in range(len(ordered) - 1)]


# ── the pacer on its own ────────────────────────────────────────────────────


def test_no_headers_means_floor_only():
    pacer = _RateLimitPacer(0.05, enabled=True)
    assert pacer.wait(100.0, 60.0) == 0.0  # first request never waits
    pacer.started(100.0)
    pacer.observe(httpx.Headers({}), 100.01, EPOCH)
    assert pacer.wait(100.01, 60.0) == pytest.approx(0.04)


def test_per_second_limit_sets_the_spacing():
    pacer = _RateLimitPacer(0.05, enabled=True)
    pacer.observe(httpx.Headers(_free_tier_headers()), 100.0, EPOCH)
    assert pacer.interval == pytest.approx(PACING_MARGIN / 2) == pytest.approx(0.55)
    pacer.started(100.0)
    assert pacer.wait(100.1, 60.0) == pytest.approx(0.45)
    assert pacer.wait(100.6, 60.0) == 0.0


def test_a_larger_floor_still_wins():
    pacer = _RateLimitPacer(0.5, enabled=True)
    pacer.observe(httpx.Headers({"X-RateLimit-Limit-Per-Second": "60"}), 0.0, EPOCH)
    assert pacer.interval == 0.5


def test_spent_minute_window_waits_for_the_reset():
    pacer = _RateLimitPacer(0.0, enabled=True)
    pacer.observe(httpx.Headers(_free_tier_headers(remaining=0, reset_in=30)), 100.0, EPOCH)
    assert pacer.wait(100.0, 60.0) == pytest.approx(30.0)
    assert pacer.wait(125.0, 60.0) == pytest.approx(5.0)
    assert pacer.wait(131.0, 60.0) == 0.0


def test_window_longer_than_the_ceiling_is_not_waited_on():
    pacer = _RateLimitPacer(0.0, enabled=True)
    pacer.observe(httpx.Headers(_free_tier_headers(remaining=0, reset_in=30)), 100.0, EPOCH)
    # The request goes out; the server's 429 + Retry-After decides, exactly
    # as without pacing.
    assert pacer.wait(100.0, 10.0) == 0.0
    assert pacer.wait(100.0, None) == pytest.approx(30.0)


def test_disabled_pacer_ignores_headers():
    pacer = _RateLimitPacer(0.05, enabled=False)
    pacer.observe(httpx.Headers(_free_tier_headers(remaining=0)), 100.0, EPOCH)
    assert pacer.interval == 0.05
    assert pacer.wait(100.0, None) == 0.0


def test_garbage_headers_are_ignored():
    pacer = _RateLimitPacer(0.05, enabled=True)
    pacer.observe(
        httpx.Headers(
            {
                "X-RateLimit-Limit-Per-Second": "lots",
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": "soon",
            }
        ),
        100.0,
        EPOCH,
    )
    assert pacer.interval == 0.05
    assert pacer.wait(100.0, None) == 0.0


def test_remaining_per_second_zero_does_not_add_a_full_second():
    # The per-second window's phase is invisible to the client; spacing alone
    # keeps one client inside the limit (see _RateLimitPacer's docstring).
    pacer = _RateLimitPacer(0.0, enabled=True)
    headers = _free_tier_headers()
    headers["X-RateLimit-Remaining-Per-Second"] = "0"
    pacer.observe(httpx.Headers(headers), 100.0, EPOCH)
    pacer.started(100.0)
    assert pacer.wait(100.0, None) == pytest.approx(0.55)


@pytest.mark.parametrize(
    "headers,wall_now,expected",
    [
        # Server Date wins over a skewed local clock.
        ({"X-RateLimit-Reset": str(EPOCH + 20), "Date": formatdate(EPOCH, usegmt=True)},
         EPOCH + 500, 20.0),
        # No Date: the local wall clock.
        ({"X-RateLimit-Reset": str(EPOCH + 20)}, EPOCH + 5, 15.0),
        # A small value is a delta in seconds.
        ({"X-RateLimit-Reset": "12"}, EPOCH, 12.0),
        # Never more than ~a minute, never negative.
        ({"X-RateLimit-Reset": str(EPOCH + 3600)}, EPOCH, 61.0),
        ({"X-RateLimit-Reset": str(EPOCH - 10)}, EPOCH, 0.0),
        ({}, EPOCH, None),
        ({"X-RateLimit-Reset": "0"}, EPOCH, None),
    ],
)
def test_seconds_until_reset(headers, wall_now, expected):
    got = _seconds_until_reset(httpx.Headers(headers), wall_now)
    assert got == (pytest.approx(expected) if expected is not None else None)


# ── through the client ──────────────────────────────────────────────────────


def test_free_key_loop_is_spaced_to_two_per_second(clock, respx_mock):
    respx_mock.get(f"{BASE_URL}/v1/me").mock(
        return_value=httpx.Response(200, headers=_free_tier_headers(), json={"id": "ok"})
    )
    c = PolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0)
    try:
        for _ in range(5):
            c.me()
    finally:
        c.close()
    assert clock.sleeps == [pytest.approx(0.55)] * 4


def test_spent_minute_window_holds_the_next_request(clock, respx_mock):
    respx_mock.get(f"{BASE_URL}/v1/me").mock(
        return_value=httpx.Response(
            200, headers=_free_tier_headers(remaining=0, reset_in=20), json={"id": "ok"}
        )
    )
    c = PolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0)
    try:
        c.me()
        c.me()
    finally:
        c.close()
    assert clock.sleeps == [pytest.approx(20.0)]


def test_pacing_threads_go_out_one_interval_apart(clock, respx_mock):
    # Three threads that start together go out 0.55 s, 1.10 s and 1.65 s after
    # the last request, one after another, instead of all waiting the same
    # 0.55 s and firing together.
    import threading

    respx_mock.get(f"{BASE_URL}/v1/me").mock(
        return_value=httpx.Response(200, headers=_free_tier_headers(), json={"id": "ok"})
    )
    c = PolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0)
    starts = _record_starts(c._transport, clock)
    try:
        c.me()
        threads = [threading.Thread(target=c.me) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        c.close()
    assert sorted(starts) == [
        5000.0, pytest.approx(5000.55), pytest.approx(5001.10), pytest.approx(5001.65)
    ]
    assert clock.sleeps == [pytest.approx(0.55)] * 3


def test_a_late_wakeup_is_spaced_from_the_real_start(clock, respx_mock):
    # Codex round 2 on #8747: a pacing sleep that wakes late (a suspended
    # process, a busy machine) must not let the next request go out with no
    # gap. The next request is spaced from when the late one really went out,
    # not from the time it was meant to.
    respx_mock.get(f"{BASE_URL}/v1/me").mock(
        return_value=httpx.Response(200, headers=_free_tier_headers(), json={"id": "ok"})
    )
    c = PolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0)
    starts = _record_starts(c._transport, clock)
    stalled: list[float] = []

    def _stall_once(seconds: float) -> None:
        clock.sleeps.append(seconds)
        clock.now += seconds + (0.0 if stalled else 10.0)
        stalled.append(seconds)

    clock.sleep = _stall_once  # type: ignore[method-assign]
    try:
        c.me()
        c.me()  # due at 5000.55, wakes at 5010.55
        c.me()
    finally:
        c.close()
    assert starts == [5000.0, pytest.approx(5010.55), pytest.approx(5011.10)]
    assert all(gap >= 0.55 - 1e-9 for gap in _gaps(starts))


def test_a_hold_that_arrives_during_the_sleep_is_waited_out(clock, respx_mock):
    # Codex round 2 on #8747: eligibility is checked again after the sleep.
    # Another thread's response spends the minute window while this request
    # waits out its spacing; the request must then wait for the reset too.
    respx_mock.get(f"{BASE_URL}/v1/me").mock(
        return_value=httpx.Response(200, headers=_free_tier_headers(), json={"id": "ok"})
    )
    c = PolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0)
    starts = _record_starts(c._transport, clock)
    spent = httpx.Response(200, headers=_free_tier_headers(remaining=0, reset_in=20))
    advance = clock.sleep

    def _spend_during_first_sleep(seconds: float) -> None:
        if not clock.sleeps:
            c._transport._observe(spent)  # as another thread's response would
        advance(seconds)

    clock.sleep = _spend_during_first_sleep  # type: ignore[method-assign]
    try:
        c.me()
        c.me()
    finally:
        c.close()
    assert clock.sleeps == [pytest.approx(0.55), pytest.approx(19.45)]
    assert starts == [5000.0, pytest.approx(5020.0)]


def test_pacing_can_be_turned_off(clock, respx_mock):
    respx_mock.get(f"{BASE_URL}/v1/me").mock(
        return_value=httpx.Response(
            200, headers=_free_tier_headers(remaining=0), json={"id": "ok"}
        )
    )
    c = PolySimClient(
        api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0, pace_from_headers=False
    )
    try:
        c.me()
        c.me()
    finally:
        c.close()
    assert clock.sleeps == []


def test_a_429_still_teaches_the_pacer(clock, respx_mock):
    # The 429 carries the limit headers too; the retry waits Retry-After and
    # the request after it is spaced like any other.
    headers = _free_tier_headers()
    headers["Retry-After"] = "1"
    respx_mock.get(f"{BASE_URL}/v1/me").mock(
        side_effect=[
            httpx.Response(429, headers=headers, json={"error": "RATE_LIMIT_EXCEEDED"}),
            httpx.Response(200, headers=_free_tier_headers(), json={"id": "ok"}),
            httpx.Response(200, headers=_free_tier_headers(), json={"id": "ok"}),
        ]
    )
    c = PolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0)
    try:
        c.me()
        c.me()
    finally:
        c.close()
    # The 429's Retry-After (1 s) already covers the 0.55 s spacing, so the
    # retry goes straight out; the next call is spaced from the retry.
    assert clock.sleeps == [1.0, pytest.approx(0.55)]
    assert c._transport._pacer.interval == pytest.approx(0.55)


async def test_async_free_key_requests_go_out_one_interval_apart(async_clock, respx_mock):
    # Three gathered requests after the first go out 0.55 s, 1.10 s and 1.65 s
    # later, one after another, not after one shared 0.55 s wait in a burst.
    respx_mock.get(f"{BASE_URL}/v1/me").mock(
        return_value=httpx.Response(200, headers=_free_tier_headers(), json={"id": "ok"})
    )
    c = AsyncPolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0)
    starts = _record_starts(c._transport, async_clock)
    try:
        await c.me()
        await asyncio.gather(c.me(), c.me(), c.me())
    finally:
        await c.aclose()
    assert sorted(starts) == [
        5000.0, pytest.approx(5000.55), pytest.approx(5001.10), pytest.approx(5001.65)
    ]
    assert async_clock.sleeps == [pytest.approx(0.55)] * 3


async def test_async_late_wakeups_do_not_send_a_burst(clock, monkeypatch, respx_mock):
    # Codex round 2 on #8747: two gathered requests wait for their turn; the
    # event loop then stalls for 10 s, so every pending sleep has expired by
    # the time a task resumes. They must still go out 0.55 s apart, spaced
    # from when each really went out, not together on stale timestamps.
    real_sleep = asyncio.sleep
    stalled: list[float] = []

    async def _stall_once(seconds: float) -> None:
        clock.sleeps.append(seconds)
        clock.now += seconds + (0.0 if stalled else 10.0)
        stalled.append(seconds)
        await real_sleep(0)  # let the other task run, as a real sleep would

    monkeypatch.setattr(asyncio, "sleep", _stall_once)
    respx_mock.get(f"{BASE_URL}/v1/me").mock(
        return_value=httpx.Response(200, headers=_free_tier_headers(), json={"id": "ok"})
    )
    c = AsyncPolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0)
    starts = _record_starts(c._transport, clock)
    try:
        await c.me()
        await asyncio.gather(c.me(), c.me())
    finally:
        await c.aclose()
    assert len(starts) == 3
    assert all(gap >= 0.55 - 1e-9 for gap in _gaps(starts)), starts


async def test_async_hold_that_arrives_during_the_sleep_is_waited_out(
    async_clock, monkeypatch, respx_mock
):
    # The async twin of the recheck: a response that spends the minute window
    # while this request waits out its spacing holds it until the reset.
    respx_mock.get(f"{BASE_URL}/v1/me").mock(
        return_value=httpx.Response(200, headers=_free_tier_headers(), json={"id": "ok"})
    )
    c = AsyncPolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0)
    starts = _record_starts(c._transport, async_clock)
    spent = httpx.Response(200, headers=_free_tier_headers(remaining=0, reset_in=20))

    async def _spend_during_first_sleep(seconds: float) -> None:
        if not async_clock.sleeps:
            c._transport._observe(spent)  # as another task's response would
        async_clock.sleep(seconds)

    monkeypatch.setattr(asyncio, "sleep", _spend_during_first_sleep)
    try:
        await c.me()
        await c.me()
    finally:
        await c.aclose()
    assert async_clock.sleeps == [pytest.approx(0.55), pytest.approx(19.45)]
    assert starts == [5000.0, pytest.approx(5020.0)]


async def test_async_cancelled_requests_leave_no_queue_behind(clock, monkeypatch, respx_mock):
    # Five gathered requests are cancelled while they wait for their turn
    # (``asyncio.wait_for``, a cancelled ``gather``). The next request must be
    # spaced from the last request that went out (0.55 s), not queued behind
    # five starts that never happened (3.30 s on the 0.7.0 draft).
    real_sleep = asyncio.sleep
    parked: list[float] = []

    async def _park(seconds: float) -> None:  # waits until cancelled
        parked.append(seconds)
        await asyncio.Event().wait()

    respx_mock.get(f"{BASE_URL}/v1/me").mock(
        return_value=httpx.Response(200, headers=_free_tier_headers(), json={"id": "ok"})
    )
    c = AsyncPolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0)
    try:
        await c.me()
        monkeypatch.setattr(asyncio, "sleep", _park)
        tasks = [asyncio.ensure_future(c.me()) for _ in range(5)]
        while not parked:
            await real_sleep(0)
        for _ in range(5):  # the other four reach their wait as well
            await real_sleep(0)
        for t in tasks:
            t.cancel()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        assert all(isinstance(r, asyncio.CancelledError) for r in results)

        waits: list[float] = []

        async def _record(seconds: float) -> None:
            waits.append(seconds)

        monkeypatch.setattr(asyncio, "sleep", _record)
        await c.me()
    finally:
        await c.aclose()
    assert parked and all(p == pytest.approx(0.55) for p in parked)
    assert waits == [pytest.approx(0.55)]


def test_interrupted_pacing_sleep_leaves_nothing_behind(clock, respx_mock):
    # The sync twin: a pacing sleep interrupted by an exception (Ctrl-C in a
    # notebook) must not leave a start behind for the next call to wait on.
    respx_mock.get(f"{BASE_URL}/v1/me").mock(
        return_value=httpx.Response(200, headers=_free_tier_headers(), json={"id": "ok"})
    )
    c = PolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0)
    waits: list[float] = []

    def _interrupt(seconds: float) -> None:
        raise KeyboardInterrupt

    try:
        c.me()
        clock.sleep = _interrupt  # type: ignore[method-assign]
        with pytest.raises(KeyboardInterrupt):
            c.me()
        clock.sleep = waits.append  # type: ignore[method-assign]
        c.me()
    finally:
        c.close()
    assert waits == [pytest.approx(0.55)]


async def test_async_pacing_can_be_turned_off(async_clock, respx_mock):
    respx_mock.get(f"{BASE_URL}/v1/me").mock(
        return_value=httpx.Response(200, headers=_free_tier_headers(), json={"id": "ok"})
    )
    c = AsyncPolySimClient(
        api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0, pace_from_headers=False
    )
    try:
        await c.me()
        await c.me()
    finally:
        await c.aclose()
    assert async_clock.sleeps == []


# ── jitter ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "rand,expected", [(0.0, 2.0), (0.5, 1.5), (1.0, 1.0), (-3.0, 2.0), (7.0, 1.0)]
)
def test_equal_jitter_shortens_by_at_most_half(rand, expected):
    assert _equal_jitter(2.0, lambda: rand) == pytest.approx(expected)


@pytest.mark.parametrize(
    "retry_after,ceiling,rand,expected",
    [
        (2.0, 60.0, 0.0, 2.0),  # never earlier than the server asked
        (2.0, 60.0, 1.0, 2.2),  # up to 10 % on top
        (30.0, 60.0, 1.0, 31.0),  # ...at most 1 s
        (60.0, 60.0, 1.0, 60.0),  # never past the ceiling
        (0.0, 60.0, 1.0, 0.1),  # the 0.1 s floor
        (3600.0, None, 1.0, 3601.0),  # no ceiling
    ],
)
def test_rate_limit_wait(retry_after, ceiling, rand, expected):
    assert _rate_limit_wait(retry_after, ceiling, lambda: rand) == pytest.approx(expected)


def test_transient_backoff_is_jittered(monkeypatch, respx_mock):
    recorded: list[float] = []
    monkeypatch.setattr(http_core.time, "sleep", lambda s: recorded.append(s))
    respx_mock.get(f"{BASE_URL}/v1/me").mock(
        side_effect=[httpx.Response(503), httpx.Response(503), httpx.Response(200, json={})]
    )
    c = PolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0)
    c._transport._rand = lambda: 1.0  # the most a wait can be shortened
    try:
        c.me()
    finally:
        c.close()
    assert recorded == [pytest.approx(0.5), pytest.approx(0.75)]  # half of 1.0, 1.5


def test_transport_error_backoff_is_jittered(monkeypatch, respx_mock):
    recorded: list[float] = []
    monkeypatch.setattr(http_core.time, "sleep", lambda s: recorded.append(s))
    respx_mock.get(f"{BASE_URL}/v1/me").mock(
        side_effect=[httpx.ReadTimeout("t"), httpx.ReadTimeout("t"), httpx.Response(200, json={})]
    )
    c = PolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0)
    c._transport._rand = lambda: 0.5
    try:
        c.me()
    finally:
        c.close()
    assert recorded == [pytest.approx(0.375), pytest.approx(0.5625)]  # 0.75 x 0.5, 0.75


# ── a no-wait (heartbeat) start reserves its slot before sleeping ───────────


def _record_slots(pacer) -> list[float]:
    """Every start the pacer records (``at``), reservations included."""
    slots: list[float] = []
    started = pacer.started
    claim = pacer._claim

    def _started(at: float) -> None:
        slots.append(at)
        started(at)

    def _claim(at: float) -> None:
        slots.append(at)
        claim(at)

    pacer.started = _started
    pacer._claim = _claim
    return slots


def test_no_wait_start_is_not_doubled_by_a_request_pacing_during_its_sleep(clock):
    """A request that paces while a heartbeat sleeps for its slot goes out one interval later."""
    from polysim_sdk._http import SyncTransport

    transport = SyncTransport(None, BASE_URL, floor_interval=0.5)
    try:
        transport._pacer.last_start = clock.now  # a request just went out
        slots = _record_slots(transport._pacer)
        advance = clock.sleep
        nested: list[bool] = []

        def sleep(seconds: float) -> None:
            if nested:
                advance(seconds)
                return
            nested.append(True)
            advance(seconds / 2)
            transport._pace()  # another thread's request, mid-way through the sleep
            advance(seconds / 2)

        clock.sleep = sleep
        transport._pace(wait_on_rate_limit=False)
    finally:
        transport.close()
    # The heartbeat woke 0.25 s after the other request went out, so it
    # reserved again one interval later: three spaced slots, the last of
    # which is when it really went out.
    assert len(slots) == 3
    assert min(_gaps(slots)) >= 0.5 - 1e-9
    assert max(slots) == pytest.approx(clock.now)


def test_no_wait_interrupted_sleep_releases_its_slot(clock):
    from polysim_sdk._http import SyncTransport

    transport = SyncTransport(None, BASE_URL, floor_interval=0.5)
    try:
        transport._pacer.last_start = before = clock.now

        def sleep(seconds: float) -> None:
            raise KeyboardInterrupt

        clock.sleep = sleep
        with pytest.raises(KeyboardInterrupt):
            transport._pace(wait_on_rate_limit=False)
        assert transport._pacer.last_start == before
    finally:
        transport.close()


def test_no_wait_late_wakeup_spaces_the_next_request_from_the_real_start(clock):
    pacer = _RateLimitPacer(0.5, enabled=True)
    pacer.last_start = 100.0
    slot, _previous = pacer.reserve(100.1)
    assert slot == pytest.approx(100.5)
    pacer.woke(slot, 100.9)
    assert pacer.last_start == pytest.approx(100.9)


async def test_async_no_wait_start_is_not_doubled_by_a_request_pacing_during_its_sleep(
    clock, monkeypatch
):
    from polysim_sdk._http import AsyncTransport

    transport = AsyncTransport(None, BASE_URL, floor_interval=0.5)
    try:
        transport._pacer.last_start = clock.now
        slots = _record_slots(transport._pacer)
        nested: list[bool] = []

        async def sleep(seconds: float) -> None:
            if nested:
                clock.sleep(seconds)
                return
            nested.append(True)
            clock.sleep(seconds / 2)
            await transport._pace()  # another task's request, mid-way through the sleep
            clock.sleep(seconds / 2)

        monkeypatch.setattr(asyncio, "sleep", sleep)
        await transport._pace(wait_on_rate_limit=False)
    finally:
        await transport.aclose()
    # The heartbeat woke 0.25 s after the other request went out, so it
    # reserved again one interval later: three spaced slots, the last of
    # which is when it really went out.
    assert len(slots) == 3
    assert min(_gaps(slots)) >= 0.5 - 1e-9
    assert max(slots) == pytest.approx(clock.now)


# ── a late heartbeat wakeup rechecks the spacing (PR #9113 review, P2) ──────


def test_pacer_late_wakeup_behind_a_newer_start_must_wait_again():
    pacer = _RateLimitPacer(0.5, enabled=True)
    pacer.last_start = 100.0
    slot, _previous = pacer.reserve(100.0)  # 100.5
    pacer.started(101.0)  # a request paced after the slot and went out first
    assert pacer.woke(slot, 101.05) is False
    assert pacer.last_start == pytest.approx(101.0)
    assert pacer.woke(slot, 101.5) is True
    assert pacer.last_start == pytest.approx(101.5)


def _late_wakeup_sleep(transport, clock, nested: list[float]):
    """The heartbeat's first sleep: another request paces and goes out
    meanwhile, then the heartbeat wakes 0.05 s after that request's start."""
    advance = clock.sleep

    def sleep(seconds: float) -> None:
        if nested:
            advance(seconds)
            return
        nested.append(clock.now)
        transport._pace()  # goes out one interval after the reserved slot
        nested.append(clock.now)
        advance(0.05)  # the heartbeat's late wakeup

    return sleep


def test_no_wait_late_wakeup_waits_out_a_request_that_went_first(clock):
    from polysim_sdk._http import SyncTransport

    transport = SyncTransport(None, BASE_URL, floor_interval=0.5)
    try:
        transport._pacer.last_start = clock.now
        nested: list[float] = []
        clock.sleep = _late_wakeup_sleep(transport, clock, nested)
        transport._pace(wait_on_rate_limit=False)
        other_start = nested[1]
        assert clock.now - other_start >= 0.5 - 1e-9
        assert transport._pacer.last_start == pytest.approx(clock.now)
    finally:
        transport.close()


async def test_async_no_wait_late_wakeup_waits_out_a_request_that_went_first(
    clock, monkeypatch
):
    from polysim_sdk._http import AsyncTransport

    transport = AsyncTransport(None, BASE_URL, floor_interval=0.5)
    try:
        transport._pacer.last_start = clock.now
        nested: list[float] = []

        async def sleep(seconds: float) -> None:
            if nested:
                clock.sleep(seconds)
                return
            nested.append(clock.now)
            await transport._pace()
            nested.append(clock.now)
            clock.sleep(0.05)

        monkeypatch.setattr(asyncio, "sleep", sleep)
        await transport._pace(wait_on_rate_limit=False)
        other_start = nested[1]
        assert clock.now - other_start >= 0.5 - 1e-9
        assert transport._pacer.last_start == pytest.approx(clock.now)
    finally:
        await transport.aclose()


# ── concurrent heartbeats do not starve each other (PR #9113 review, P1) ────


def test_pacer_two_sleeping_reservations_both_go_out_on_time():
    """B reserved after A, so A waking on time must go: B's reservation is no start."""
    pacer = _RateLimitPacer(0.5, enabled=True)
    pacer.started(100.0)
    a, _ = pacer.reserve(100.0)
    b, _ = pacer.reserve(100.0)
    assert (a, b) == (pytest.approx(100.5), pytest.approx(101.0))
    assert pacer.woke(a, a) is True
    assert pacer.last_start == pytest.approx(b)  # B's reservation survives A's start
    assert pacer.woke(b, b) is True
    assert pacer.last_out == pytest.approx(b)


def test_pacer_many_concurrent_reservations_all_go_out_spaced():
    """N heartbeats reserved together all go out at their own slot, one interval apart."""
    pacer = _RateLimitPacer(0.5, enabled=True)
    pacer.started(100.0)
    slots = [pacer.reserve(100.0)[0] for _ in range(5)]
    outs = []
    for slot in slots:  # each wakes on time, in slot order
        assert pacer.woke(slot, slot) is True
        outs.append(pacer.last_out)
    assert min(_gaps(outs)) >= 0.5 - 1e-9
    # A request pacing now is spaced after the last of them.
    assert pacer.earliest_start(100.0, None) == pytest.approx(slots[-1] + 0.5)


def test_pacer_later_reservation_backs_off_for_an_earlier_one_that_went_out_late():
    """A woke late, close to B's slot: A goes, B (now within one interval of A) waits."""
    pacer = _RateLimitPacer(0.5, enabled=True)
    pacer.started(100.0)
    a, _ = pacer.reserve(100.0)  # 100.5
    b, _ = pacer.reserve(100.0)  # 101.0
    assert pacer.woke(a, 100.9) is True
    assert pacer.woke(b, b) is False
    again, _ = pacer.reserve(b)
    assert again == pytest.approx(101.5)
    assert pacer.woke(again, again) is True
