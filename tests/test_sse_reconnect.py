"""SSE ``spot_stream`` reconnect and resume (0.7.0).

Before 0.7.0 a clean server close re-dialled ``/prices/stream`` at once and was
not counted against ``max_reconnects``, so a server that kept closing was hit
in a tight loop nothing could stop; the back-off also reset on every ``200``
and ignored the server's own waits. The contract now matches the WS helpers:
every reconnect counts and waits out a jittered back-off, which resets only
after a connection stayed up 10 s; the server's ``Retry-After``,
``event: error`` ``retry_after`` and SSE ``retry:`` floor the wait; the last
SSE ``id:`` is sent back as ``Last-Event-ID``.

``sse.time`` / ``sse.random`` / ``sse.asyncio`` are swapped for fakes: nothing
here sleeps for real, and the clock and jitter are under the test's control.
"""

from __future__ import annotations

import types
from collections.abc import Callable

import httpx
import pytest

import polysim_sdk.sse as sse
from polysim_sdk.exceptions import ApiError, RateLimitError
from polysim_sdk.sse import _parse_event_fields, aspot_stream, spot_stream

BASE_URL = "https://api.polysimulator.test"
URL = f"{BASE_URL}/prices/stream"

ONE_TICK = 'event: crypto_price\ndata: {"symbol": "BTC", "price": 1}\n\n'


class FakeClock:
    """``time`` stand-in: ``sleep`` records, ``monotonic`` advances by ``step``."""

    def __init__(self, step: float = 0.0) -> None:
        self.now = 1000.0
        self.step = step
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        value = self.now
        self.now += self.step
        return value

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)


@pytest.fixture
def clock(monkeypatch) -> FakeClock:
    fake = FakeClock()
    monkeypatch.setattr(sse, "time", fake)
    monkeypatch.setattr(sse, "random", types.SimpleNamespace(random=lambda: 0.0))
    return fake


def _set_jitter(monkeypatch, value: float) -> None:
    monkeypatch.setattr(sse, "random", types.SimpleNamespace(random=lambda: value))


def _serve(*bodies: str | httpx.Response) -> Callable[[httpx.Request], httpx.Response]:
    """Serve ``bodies`` in order, then keep serving the last one."""
    queue = list(bodies)

    def handler(request: httpx.Request) -> httpx.Response:
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, httpx.Response):
            return httpx.Response(item.status_code, headers=item.headers, content=item.content)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=item)

    return handler


def _drain(gen, limit: int = 50) -> list[dict]:
    events = []
    for ev in gen:
        events.append(ev)
        if len(events) >= limit:
            break
    return events


# ── clean close ─────────────────────────────────────────────────────────────


def test_clean_close_is_counted_and_backs_off(client, respx_mock, clock):
    route = respx_mock.get(URL).mock(side_effect=_serve(ONE_TICK))
    events = _drain(spot_stream(client, ["BTC"], max_reconnects=2))
    # 3 connections (1 + 2 reconnects), then the stream ends quietly.
    assert len(events) == 3
    assert route.call_count == 3
    assert clock.sleeps == [0.5, 1.0], "doubling back-off, not an instant re-dial"


def test_clean_close_with_no_budget_ends_the_stream(client, respx_mock, clock):
    respx_mock.get(URL).mock(side_effect=_serve(ONE_TICK))
    assert len(_drain(spot_stream(client, ["BTC"], max_reconnects=0))) == 1
    assert clock.sleeps == []


def test_backoff_is_jittered(client, respx_mock, clock, monkeypatch):
    _set_jitter(monkeypatch, 1.0)
    respx_mock.get(URL).mock(side_effect=_serve(ONE_TICK))
    _drain(spot_stream(client, ["BTC"], max_reconnects=3))
    assert clock.sleeps == [0.25, 0.5, 1.0], "each wait shortened by up to half"


def test_backoff_resets_only_after_a_healthy_connection(client, respx_mock, clock):
    respx_mock.get(URL).mock(side_effect=_serve(ONE_TICK))
    clock.step = 11.0  # every connection appears to have lived 11 s
    _drain(spot_stream(client, ["BTC"], max_reconnects=3))
    assert clock.sleeps == [0.5, 0.5, 0.5]


def test_short_lived_connections_keep_backing_off(client, respx_mock, clock):
    respx_mock.get(URL).mock(side_effect=_serve(ONE_TICK))
    clock.step = 1.0  # 1 s connections: the 200 alone must not reset
    _drain(spot_stream(client, ["BTC"], max_reconnects=4))
    assert clock.sleeps == [0.5, 1.0, 2.0, 4.0]


def test_backoff_caps_at_thirty_seconds(client, respx_mock, clock):
    respx_mock.get(URL).mock(side_effect=_serve(ONE_TICK))
    _drain(spot_stream(client, ["BTC"], max_reconnects=9))
    assert max(clock.sleeps) == 30.0
    assert clock.sleeps[-1] == 30.0


# ── the server's own wait ───────────────────────────────────────────────────


def test_retry_after_on_503_floors_the_wait(client, respx_mock, clock):
    respx_mock.get(URL).mock(
        side_effect=_serve(httpx.Response(503, headers={"Retry-After": "7"}), ONE_TICK)
    )
    events = _drain(spot_stream(client, ["BTC"], max_reconnects=1))
    assert [e["event"] for e in events] == ["crypto_price"]
    assert clock.sleeps == [7.0]


def test_429_beyond_the_ceiling_raises_without_sleeping(client, respx_mock, clock):
    respx_mock.get(URL).mock(
        return_value=httpx.Response(429, headers={"Retry-After": "3600"}, json={})
    )
    with pytest.raises(RateLimitError) as ei:
        next(spot_stream(client, ["BTC"]))
    assert ei.value.retry_after == 3600.0
    assert clock.sleeps == []


def test_error_event_retry_after_floors_the_wait(client, respx_mock, clock):
    too_many = (
        "event: error\n"
        'data: {"error": "Too many SSE connections", "retry_after": 30}\n\n'
    )
    respx_mock.get(URL).mock(side_effect=_serve(too_many, ONE_TICK))
    events = _drain(spot_stream(client, ["BTC"], max_reconnects=1))
    assert [e["event"] for e in events] == ["error", "crypto_price"]
    assert clock.sleeps == [30.0]


def test_error_event_beyond_the_ceiling_raises(client, respx_mock, clock):
    respx_mock.get(URL).mock(
        side_effect=_serve('event: error\ndata: {"error": "x", "retry_after": 600}\n\n')
    )
    with pytest.raises(RateLimitError):
        _drain(spot_stream(client, ["BTC"]))


def test_sse_retry_field_floors_every_later_wait(client, respx_mock, clock):
    respx_mock.get(URL).mock(side_effect=_serve("retry: 4000\n" + ONE_TICK, ONE_TICK))
    _drain(spot_stream(client, ["BTC"], max_reconnects=2))
    assert clock.sleeps == [4.0, 4.0]


def test_503_beyond_the_ceiling_raises_with_the_servers_wait(client, respx_mock, clock):
    # A 503 is not a rate limit, so it keeps its own status and type, but the
    # wait the server named must survive: the caller has nothing else to back
    # off on once the SDK has refused to sleep it out.
    respx_mock.get(URL).mock(
        return_value=httpx.Response(503, headers={"Retry-After": "3600"}, json={})
    )
    with pytest.raises(ApiError) as ei:
        next(spot_stream(client, ["BTC"]))
    assert not isinstance(ei.value, RateLimitError)
    assert ei.value.status_code == 503
    assert ei.value.retry_after == 3600.0
    assert clock.sleeps == []


def test_sse_retry_field_beyond_the_ceiling_raises_at_reconnect(client, respx_mock, clock):
    # The ``retry:`` field is a server-named wait like the others: past
    # ``max_retry_after`` it raises instead of being quietly cut to the ceiling.
    # It only applies to a reconnect, so the stream that carried it keeps
    # delivering until it ends.
    route = respx_mock.get(URL).mock(side_effect=_serve("retry: 3600000\n" + ONE_TICK))
    gen = spot_stream(client, ["BTC"])
    assert next(gen)["event"] == "crypto_price"
    with pytest.raises(RateLimitError) as ei:
        next(gen)
    assert ei.value.retry_after == 3600.0
    assert clock.sleeps == []
    assert route.call_count == 1


def test_sse_retry_field_is_honoured_without_a_ceiling(respx_mock, clock):
    from polysim_sdk import PolySimClient

    c = PolySimClient(
        api_key="ps_live_ssekey", base_url=BASE_URL, floor_interval=0.0, max_retry_after=None
    )
    try:
        respx_mock.get(URL).mock(side_effect=_serve("retry: 3600000\n" + ONE_TICK, ONE_TICK))
        _drain(spot_stream(c, ["BTC"], max_reconnects=1))
    finally:
        c.close()
    assert clock.sleeps == [3600.0]


# ── resume ──────────────────────────────────────────────────────────────────


def test_last_event_id_is_sent_on_reconnect(client, respx_mock, clock):
    route = respx_mock.get(URL).mock(
        side_effect=_serve(
            "id: 42\n" + ONE_TICK,
            ONE_TICK,  # no id: the last one sticks
            "id:\n" + ONE_TICK,  # an empty id resets it
            ONE_TICK,
        )
    )
    _drain(spot_stream(client, ["BTC"], max_reconnects=3))
    sent = [req.headers.get("Last-Event-ID") for req, _ in route.calls]
    assert sent == [None, "42", "42", None]


def test_reconnect_resumes_the_same_subscription(client, respx_mock, clock):
    route = respx_mock.get(URL).mock(side_effect=_serve(ONE_TICK))
    _drain(
        spot_stream(
            client, ["BTC", "ETH"], crypto_source="chainlink", condition_ids=["0xA"],
            max_reconnects=1,
        )
    )
    params = [dict(req.url.params) for req, _ in route.calls]
    assert len(params) == 2
    for p in params:
        assert (p["crypto"], p["crypto_source"], p["condition_ids"]) == (
            "BTC,ETH",
            "chainlink",
            "0xA",
        )
    assert params[0]["_"] != params[1]["_"], "fresh cache-buster per connection"


def test_permanent_4xx_still_raises_at_once(client, respx_mock, clock):
    respx_mock.get(URL).mock(return_value=httpx.Response(404, json={"error": "nope"}))
    with pytest.raises(ApiError) as ei:
        next(spot_stream(client, ["BTC"]))
    assert ei.value.status_code == 404
    assert clock.sleeps == []


# ── parser ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "block,event_type,event_id,retry_ms",
    [
        ('id: 7\nevent: x\ndata: {"a": 1}', "x", "7", None),
        ("retry: 2500\nevent: x\ndata: 1", "x", None, 2500),
        ("retry: soon\nevent: x\ndata: 1", "x", None, None),
        ("id: a\x00b\nevent: x\ndata: 1", "x", None, None),
        ("id:\nevent: x\ndata: 1", "x", "", None),
    ],
)
def test_parse_event_fields(block, event_type, event_id, retry_ms):
    event, got_id, got_retry = _parse_event_fields(block)
    assert event is not None and event["event"] == event_type
    assert got_id == event_id
    assert got_retry == retry_ms


def test_parse_event_fields_comment_only_block():
    assert _parse_event_fields(": padding") == (None, None, None)
    assert _parse_event_fields("id: 9\n: padding") == (None, "9", None)


# ── async twin ──────────────────────────────────────────────────────────────


@pytest.fixture
def async_clock(monkeypatch) -> FakeClock:
    fake = FakeClock()

    async def _sleep(seconds: float) -> None:
        fake.sleeps.append(seconds)

    monkeypatch.setattr(sse, "time", fake)
    monkeypatch.setattr(sse, "random", types.SimpleNamespace(random=lambda: 0.0))
    monkeypatch.setattr(sse, "asyncio", types.SimpleNamespace(sleep=_sleep))
    return fake


async def test_async_clean_close_is_counted_and_backs_off(aclient, respx_mock, async_clock):
    route = respx_mock.get(URL).mock(side_effect=_serve(ONE_TICK))
    events = [ev async for ev in aspot_stream(aclient, ["BTC"], max_reconnects=2)]
    assert len(events) == 3
    assert route.call_count == 3
    assert async_clock.sleeps == [0.5, 1.0]


async def test_async_last_event_id_and_server_wait(aclient, respx_mock, async_clock):
    route = respx_mock.get(URL).mock(
        side_effect=_serve(httpx.Response(503, headers={"Retry-After": "3"}), "id: 5\n" + ONE_TICK)
    )
    events = [ev async for ev in aspot_stream(aclient, ["BTC"], max_reconnects=2)]
    assert len(events) == 2
    assert async_clock.sleeps[0] == 3.0
    assert [req.headers.get("Last-Event-ID") for req, _ in route.calls] == [None, None, "5"]


async def test_async_ceiling_rejections_keep_the_servers_wait(aclient, respx_mock, async_clock):
    respx_mock.get(URL).mock(
        return_value=httpx.Response(503, headers={"Retry-After": "3600"}, json={})
    )
    with pytest.raises(ApiError) as ei:
        async for _ in aspot_stream(aclient, ["BTC"]):
            pass
    assert ei.value.status_code == 503
    assert ei.value.retry_after == 3600.0

    respx_mock.get(URL).mock(side_effect=_serve("retry: 3600000\n" + ONE_TICK))
    seen = []
    with pytest.raises(RateLimitError) as ei2:
        async for ev in aspot_stream(aclient, ["BTC"]):
            seen.append(ev["event"])
    assert seen == ["crypto_price"]
    assert ei2.value.retry_after == 3600.0
    assert async_clock.sleeps == []
