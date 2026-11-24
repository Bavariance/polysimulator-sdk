"""WebSocket reconnect loop: token-mint failures, backoff and ``max_reconnects``.

Every test drives ``ws._astream`` (or a public wrapper) against a fake
transport — a scripted ``connect`` and ``mint_token`` — with an injected
``sleep`` that records the requested back-off instead of waiting. Nothing here
opens a socket or sleeps for real.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from polysim_sdk import ws as wsmod
from polysim_sdk.exceptions import ApiError, RateLimitError

BASE_URL = "https://api.polysimulator.test"
WS_BASE = "wss://api.polysimulator.test"


# ── fakes ─────────────────────────────────────────────────────────────────


class FakeSocket:
    """An accepted connection that delivers ``frames`` and then closes cleanly."""

    def __init__(self, frames: list[str], on_close: Callable[[], None] | None = None):
        self._frames = frames
        self._on_close = on_close
        self.sent: list[str] = []

    async def __aenter__(self) -> FakeSocket:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def send(self, data: str) -> None:
        self.sent.append(data)

    def __aiter__(self):
        async def gen():
            for frame in self._frames:
                yield frame
            if self._on_close is not None:
                self._on_close()

        return gen()


class Runaway(Exception):
    """Raised by the fakes when the loop reconnects far more than any test allows.

    Deliberately not an ``OSError`` / ``WebSocketException`` / ``ApiError``, so
    the stream cannot swallow it: an unbounded reconnect loop fails the test
    loudly instead of hanging it.
    """


class FakeConnect:
    """Scripted ``websockets.connect``: one entry per connection attempt.

    An entry is either a ``FakeSocket`` (the handshake succeeds) or an exception
    instance (the handshake fails with it).
    """

    def __init__(self, script: list[Any], limit: int = 50):
        self._script = list(script)
        self._limit = limit
        self.urls: list[str] = []

    def __call__(self, url: str, **kwargs: Any) -> Any:
        self.urls.append(url)
        if len(self.urls) > self._limit:
            raise Runaway(f"{len(self.urls)} connects")
        step = self._script.pop(0) if self._script else OSError("no more scripted sockets")
        if isinstance(step, BaseException):
            raise step
        return step


class FakeMint:
    """Scripted ``ws_token``: returns ``T1``, ``T2`` … or raises a scripted error."""

    def __init__(self, failures: list[BaseException | None] | None = None, limit: int = 50):
        self._failures = list(failures or [])
        self._limit = limit
        self.calls = 0
        self.issued: list[str] = []

    async def __call__(self) -> dict[str, Any]:
        self.calls += 1
        if self.calls > self._limit:
            raise Runaway(f"{self.calls} token mints")
        failure = self._failures.pop(0) if self._failures else None
        if failure is not None:
            raise failure
        token = f"T{len(self.issued) + 1}"
        self.issued.append(token)
        return {"token": token}


class Sleeps(list):
    """Injected ``sleep``: records each requested delay, never waits."""

    async def __call__(self, seconds: float) -> None:
        self.append(seconds)


def _frame(n: int) -> str:
    return json.dumps({"type": "price", "n": n})


async def _collect(agen, limit: int = 100) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    async for event in agen:
        out.append(event)
        if len(out) >= limit:
            break
    return out


def _stream(mint: FakeMint, connect: FakeConnect, sleeps: Sleeps, **kwargs: Any):
    kwargs.setdefault("subscribe", None)
    kwargs.setdefault("max_reconnects", None)
    # No jitter unless a test asks for it, so the series is asserted exactly.
    kwargs.setdefault("jitter", lambda: 0.0)
    return wsmod._astream(
        ws_base=WS_BASE,
        channel="prices",
        mint_token=mint,
        sleep=sleeps,
        connect=connect,
        **kwargs,
    )


# ── fix 1: a failed token mint is a reconnect, not the end of the stream ──────


@pytest.mark.parametrize(
    "failure",
    [
        RateLimitError(retry_after=1.0),
        ApiError(503, "Service Unavailable", code="RETRIES_EXHAUSTED"),
        ApiError(500, "Internal Server Error"),
        ApiError(0, "Network error after 4 attempts", code="NETWORK_ERROR"),
    ],
    ids=["429", "503", "500", "network"],
)
async def test_retryable_mint_error_reconnects_with_backoff(failure):
    mint = FakeMint(failures=[failure])
    connect = FakeConnect([FakeSocket([_frame(1)]), Runaway("stop")])
    sleeps = Sleeps()

    events: list[dict[str, Any]] = []
    with pytest.raises(Runaway):
        async for event in _stream(mint, connect, sleeps):
            events.append(event)

    assert events == [{"type": "price", "n": 1}]
    assert mint.calls >= 2, "the failed mint must be retried"
    # A 429 carries the server's Retry-After (1.0 here), which is longer than the
    # base back-off, so the first wait is the server's.
    expected = max(wsmod._BASE_BACKOFF_SECONDS, getattr(failure, "retry_after", None) or 0.0)
    assert sleeps[0] == expected, "the retry must back off first"
    assert "token=T1" in connect.urls[0]


@pytest.mark.parametrize("status", [401, 403])
async def test_auth_error_on_mint_raises_immediately(status):
    mint = FakeMint(failures=[ApiError(status, "Invalid API key", code="INVALID_KEY")])
    connect = FakeConnect([])
    sleeps = Sleeps()

    with pytest.raises(ApiError) as ei:
        await _collect(_stream(mint, connect, sleeps))

    assert ei.value.status_code == status
    assert mint.calls == 1, "a bad key must not be retried"
    assert sleeps == []
    assert connect.urls == []


async def test_other_4xx_on_mint_raises_immediately():
    mint = FakeMint(failures=[ApiError(400, "bad request", code="BAD_REQUEST")])
    sleeps = Sleeps()
    with pytest.raises(ApiError):
        await _collect(_stream(mint, FakeConnect([]), sleeps))
    assert mint.calls == 1
    assert sleeps == []


async def test_mint_failures_count_against_max_reconnects():
    # A retryable failure with no server delay: the plain capped exponential
    # back-off applies (a 429's Retry-After is covered by the tests below).
    mint = FakeMint(failures=[ApiError(503, "Service Unavailable", code="RETRIES_EXHAUSTED")] * 10)
    sleeps = Sleeps()

    with pytest.raises(ApiError):
        await _collect(_stream(mint, FakeConnect([]), sleeps, max_reconnects=2))

    assert mint.calls == 3, "one initial attempt + max_reconnects=2 retries"
    assert sleeps == [0.5, 1.0], "same capped exponential back-off as a socket error"


async def test_async_wrapper_survives_a_429_from_the_real_ws_token_call(respx_mock):
    # End to end through AsyncPolySimClient.ws_token: the transport gives up on
    # the 429 at once (max_retries=0) and raises RateLimitError; the stream
    # must treat that as a reconnect and mint again.
    from polysim_sdk import AsyncPolySimClient

    route = respx_mock.post(f"{BASE_URL}/v1/keys/ws-token").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "1"}),
            httpx.Response(200, json={"token": "jwt-after-429"}),
            httpx.Response(200, json={"token": "jwt-next"}),
        ]
    )
    # Second connection attempt stops the loop once the first socket closes.
    connect = FakeConnect([FakeSocket([_frame(7)]), Runaway("stop")])
    sleeps = Sleeps()
    client = AsyncPolySimClient(
        api_key="ps_live_testkey", base_url=BASE_URL, floor_interval=0.0, max_retries=0
    )
    try:
        events: list[dict[str, Any]] = []
        with pytest.raises(Runaway):
            async for event in wsmod._astream(
                ws_base=wsmod._ws_base(client.base_url),
                channel="prices",
                mint_token=client.ws_token,
                subscribe=None,
                max_reconnects=None,
                sleep=sleeps,
                connect=connect,
            ):
                events.append(event)
    finally:
        await client.aclose()

    assert events == [{"type": "price", "n": 7}]
    assert route.call_count >= 2
    assert "token=jwt-after-429" in connect.urls[0]
    assert sleeps[0] == 1.0, "the 429's Retry-After: 1 is honoured over the 0.5 s back-off"


# ── Codex P2 on #5232: honour Retry-After on token-mint retries ───────────


async def test_a_429_waits_out_a_retry_after_longer_than_the_backoff():
    mint = FakeMint(failures=[RateLimitError(retry_after=12.0)])
    connect = FakeConnect([FakeSocket([_frame(1)]), Runaway("stop")])
    sleeps = Sleeps()
    with pytest.raises(Runaway):
        await _collect(_stream(mint, connect, sleeps))
    assert sleeps[0] == 12.0


async def test_a_429_beyond_the_ceiling_raises_instead_of_re_minting():
    """A monthly quota can reset next month: surface it, do not retry every 30 s."""
    mint = FakeMint(failures=[RateLimitError(retry_after=3600.0)] * 10)
    sleeps = Sleeps()
    with pytest.raises(RateLimitError) as ei:
        await _collect(_stream(mint, FakeConnect([]), sleeps, max_retry_after=60.0))
    assert ei.value.retry_after == 3600.0
    assert mint.calls == 1
    assert sleeps == []


async def test_without_a_ceiling_any_retry_after_is_waited_out():
    mint = FakeMint(failures=[RateLimitError(retry_after=3600.0)])
    connect = FakeConnect([FakeSocket([_frame(1)]), Runaway("stop")])
    sleeps = Sleeps()
    with pytest.raises(Runaway):
        await _collect(_stream(mint, connect, sleeps, max_retry_after=None))
    assert sleeps[0] == 3600.0


@pytest.mark.parametrize("ceiling", [5.0, None])
async def test_the_ceiling_is_the_clients_own_max_retry_after(ceiling):
    from polysim_sdk import AsyncPolySimClient

    client = AsyncPolySimClient(
        api_key="ps_live_testkey", base_url=BASE_URL, max_retry_after=ceiling
    )
    try:
        assert wsmod._retry_after_ceiling(client) == ceiling
    finally:
        await client.aclose()


def test_sync_stream_raises_a_bad_key_immediately(respx_mock, monkeypatch):
    from polysim_sdk import PolySimClient

    route = respx_mock.post(f"{BASE_URL}/v1/keys/ws-token").mock(
        return_value=httpx.Response(401, json={"error": "INVALID_KEY", "message": "bad key"})
    )
    connect = FakeConnect([])
    monkeypatch.setattr(wsmod.websockets, "connect", connect)
    client = PolySimClient(
        api_key="ps_live_testkey", base_url=BASE_URL, floor_interval=0.0, max_retries=0
    )
    try:
        with pytest.raises(ApiError) as ei:
            next(wsmod.prices_stream(client, ["c1"]))
    finally:
        client.close()

    assert ei.value.status_code == 401
    assert route.call_count == 1
    assert connect.urls == []


def test_sync_stream_retries_a_429_mint(respx_mock, monkeypatch):
    from polysim_sdk import PolySimClient

    route = respx_mock.post(f"{BASE_URL}/v1/keys/ws-token").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "1"}),
            httpx.Response(200, json={"token": "jwt-sync"}),
        ]
    )
    connect = FakeConnect([FakeSocket([_frame(3)])])
    monkeypatch.setattr(wsmod.websockets, "connect", connect)
    # No real waiting: a zero base back-off makes the reconnect sleep 0 s.
    monkeypatch.setattr(wsmod, "_BASE_BACKOFF_SECONDS", 0.0)
    client = PolySimClient(
        api_key="ps_live_testkey", base_url=BASE_URL, floor_interval=0.0, max_retries=0
    )
    try:
        stream = wsmod.prices_stream(client, ["c1"])
        first = next(stream)
        stream.close()
    finally:
        client.close()

    assert first == {"type": "price", "n": 3}
    assert route.call_count == 2
    assert "token=jwt-sync" in connect.urls[0]


# ── fix 2: every reconnect backs off and counts, a clean close included ───────


class FakeClock:
    """Injected monotonic clock; a socket advances it to simulate its lifetime."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> Callable[[], None]:
        def _tick() -> None:
            self.now += seconds

        return _tick


async def test_each_reconnect_mints_a_fresh_token():
    mint = FakeMint()
    connect = FakeConnect(
        [FakeSocket([_frame(1)]), FakeSocket([_frame(2)]), FakeSocket([_frame(3)]), Runaway("x")]
    )
    sleeps = Sleeps()

    with pytest.raises(Runaway):
        await _collect(_stream(mint, connect, sleeps))

    assert [u.rsplit("token=", 1)[1] for u in connect.urls[:3]] == ["T1", "T2", "T3"]
    assert mint.calls == 4, "one mint per connection attempt, never a reused token"
    assert sleeps == [0.5, 1.0, 2.0], "a reconnect after a clean close still backs off"


async def test_backoff_grows_and_caps_on_repeated_failures():
    connect = FakeConnect([OSError(f"refused {i}") for i in range(8)] + [Runaway("x")])
    sleeps = Sleeps()

    with pytest.raises(Runaway):
        await _collect(_stream(FakeMint(), connect, sleeps))

    assert sleeps == [0.5, 1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0]


async def test_short_lived_connections_do_not_reset_the_backoff():
    # A server that accepts and immediately closes must not be hammered: a
    # handshake alone is not proof the connection is healthy.
    connect = FakeConnect([FakeSocket([]) for _ in range(4)] + [Runaway("x")], limit=10)
    sleeps = Sleeps()

    with pytest.raises(Runaway):
        await _collect(_stream(FakeMint(), connect, sleeps, clock=FakeClock()))

    assert sleeps == [0.5, 1.0, 2.0, 4.0]


async def test_backoff_resets_after_a_healthy_connection():
    clock = FakeClock()
    healthy = FakeSocket([_frame(1)], on_close=clock.advance(wsmod._HEALTHY_CONNECTION_SECONDS))
    connect = FakeConnect([OSError("a"), OSError("b"), healthy, OSError("c"), Runaway("x")])
    sleeps = Sleeps()

    with pytest.raises(Runaway):
        await _collect(_stream(FakeMint(), connect, sleeps, clock=clock))

    # 0.5 and 1.0 for the two failures; the connection that then stayed up for
    # the healthy window resets the back-off, so the next waits restart at 0.5.
    assert sleeps == [0.5, 1.0, 0.5, 1.0]


async def test_clean_close_counts_against_max_reconnects():
    # The probe that found this made 47 connections in 0.5 s with
    # max_reconnects=3: a clean close reconnected at once and was never counted.
    connect = FakeConnect([FakeSocket([_frame(i)]) for i in range(10)])
    sleeps = Sleeps()

    events = await _collect(_stream(FakeMint(), connect, sleeps, max_reconnects=3))

    assert len(connect.urls) == 4, "one initial connection + 3 reconnects, then stop"
    assert [e["n"] for e in events] == [0, 1, 2, 3]
    assert sleeps == [0.5, 1.0, 2.0]


async def test_max_reconnects_exhausted_by_errors_raises_the_last_error():
    connect = FakeConnect([OSError("boom 1"), OSError("boom 2"), OSError("boom 3")])
    sleeps = Sleeps()

    with pytest.raises(OSError, match="boom 3"):
        await _collect(_stream(FakeMint(), connect, sleeps, max_reconnects=2))

    assert len(connect.urls) == 3
    assert sleeps == [0.5, 1.0]


async def test_clean_closes_and_errors_share_one_budget():
    connect = FakeConnect([FakeSocket([_frame(1)]), OSError("boom a"), OSError("boom b")])
    sleeps = Sleeps()

    with pytest.raises(OSError, match="boom b"):
        await _collect(_stream(FakeMint(), connect, sleeps, max_reconnects=2))

    assert len(connect.urls) == 3
    assert sleeps == [0.5, 1.0]


async def test_max_reconnects_zero_is_a_single_connection():
    connect = FakeConnect([FakeSocket([_frame(1), _frame(2)]), Runaway("x")])
    sleeps = Sleeps()

    events = await _collect(_stream(FakeMint(), connect, sleeps, max_reconnects=0))

    assert [e["n"] for e in events] == [1, 2]
    assert len(connect.urls) == 1
    assert sleeps == []


# ── jitter: sockets closed together must not reconnect together ─────────────


async def test_jitter_shortens_each_wait_by_up_to_half_and_keeps_the_series():
    """A worker recycle closes many sockets at once; with a deterministic
    schedule they all re-mint on the same instant. Each wait is drawn from
    ``[d/2, d]`` of the documented series, and the series itself still doubles."""
    draws = iter([1.0, 0.0, 0.5, 1.0])
    connect = FakeConnect([OSError("boom")] * 4 + [Runaway("stop")])
    sleeps = Sleeps()
    with pytest.raises(Runaway):
        await _collect(_stream(FakeMint(), connect, sleeps, jitter=lambda: next(draws)))

    assert sleeps == [0.25, 1.0, 1.5, 2.0]


async def test_jitter_never_waits_less_than_the_servers_retry_after():
    mint = FakeMint(failures=[RateLimitError(retry_after=1.0)])
    connect = FakeConnect([Runaway("stop")])
    sleeps = Sleeps()
    with pytest.raises(Runaway):
        await _collect(_stream(mint, connect, sleeps, jitter=lambda: 1.0))

    assert sleeps == [1.0]


async def test_default_jitter_varies_the_first_wait_within_bounds():
    """Without a seam the stream uses ``random.random``: two streams given the
    same failures do not wait the same (with overwhelming probability over 20
    draws), and every wait stays inside ``[d/2, d]``."""
    firsts = []
    for _ in range(20):
        connect = FakeConnect([OSError("boom"), Runaway("stop")])
        sleeps = Sleeps()
        agen = wsmod._astream(
            ws_base=WS_BASE, channel="prices", mint_token=FakeMint(), subscribe=None,
            max_reconnects=None, sleep=sleeps, connect=connect,
        )
        with pytest.raises(Runaway):
            await _collect(agen)
        firsts.append(sleeps[0])

    base = wsmod._BASE_BACKOFF_SECONDS
    assert all(base * (1 - wsmod._JITTER_FRACTION) <= d <= base for d in firsts)
    assert len(set(firsts)) > 1

