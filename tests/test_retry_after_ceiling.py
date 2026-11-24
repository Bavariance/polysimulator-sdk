"""A ``429`` whose ``Retry-After`` exceeds the client's ceiling is not slept on.

Before the ceiling, ``Retry-After: 3600`` blocked the calling thread for an
hour inside an ordinary ``client.me()`` — and did it ``max_retries`` times.
Now anything above ``max_retry_after`` (default 60 s) raises
:class:`RateLimitError` immediately, carrying the server's value so the caller
can decide what to do with the hour.

``time.sleep`` / ``asyncio.sleep`` are replaced by recorders: nothing here
waits for real, including when run against the unfixed transport.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import httpx
import pytest

import polysim_sdk._http as http_core
from polysim_sdk import AsyncPolySimClient, PolySimClient
from polysim_sdk.exceptions import RateLimitError

BASE_URL = "https://api.polysimulator.test"
API_KEY = "ps_live_testkey"


@pytest.fixture
def sleeps(monkeypatch):
    recorded: list[float] = []
    monkeypatch.setattr(http_core.time, "sleep", lambda s: recorded.append(s))
    # Pin the retry jitter to 0 so the recorded waits are the exact
    # un-jittered values (rand=0 shortens nothing and adds nothing).
    monkeypatch.setattr(http_core.random, "random", lambda: 0.0)
    return recorded


@pytest.fixture
def async_sleeps(monkeypatch):
    recorded: list[float] = []

    async def _record(seconds: float) -> None:
        recorded.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", _record)
    monkeypatch.setattr(http_core.random, "random", lambda: 0.0)  # no jitter
    return recorded


def _429(retry_after: str) -> httpx.Response:
    return httpx.Response(
        429,
        headers={"Retry-After": retry_after},
        json={"error": "RATE_LIMIT_EXCEEDED", "message": "slow down"},
    )


def test_default_ceiling_is_sixty_seconds():
    assert http_core.DEFAULT_MAX_RETRY_AFTER_SECONDS == 60.0


def test_retry_after_above_the_default_ceiling_raises_without_sleeping(sleeps, respx_mock):
    route = respx_mock.get(f"{BASE_URL}/v1/me").mock(return_value=_429("3600"))
    c = PolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0)
    try:
        with pytest.raises(RateLimitError) as ei:
            c.me()
    finally:
        c.close()

    assert ei.value.retry_after == 3600.0, "the server's value is carried, not the ceiling"
    assert route.call_count == 1, "no retry: waiting an hour is the caller's decision"
    assert sleeps == []
    assert "max_retry_after" in str(ei.value)


def test_retry_after_at_the_ceiling_is_still_honoured(sleeps, respx_mock):
    respx_mock.get(f"{BASE_URL}/v1/me").mock(
        side_effect=[_429("60"), httpx.Response(200, json={"id": "ok"})]
    )
    c = PolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0)
    try:
        assert c.me()["id"] == "ok"
    finally:
        c.close()
    assert sleeps == [60.0]


def test_http_date_retry_after_beyond_the_ceiling_raises(sleeps, respx_mock):
    when = datetime.now(timezone.utc) + timedelta(hours=2)
    route = respx_mock.get(f"{BASE_URL}/v1/me").mock(
        return_value=_429(format_datetime(when, usegmt=True))
    )
    c = PolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0)
    try:
        with pytest.raises(RateLimitError) as ei:
            c.me()
    finally:
        c.close()
    assert 7000 < ei.value.retry_after <= 7200
    assert route.call_count == 1
    assert sleeps == []


def test_custom_ceiling_on_the_client(sleeps, respx_mock):
    route = respx_mock.get(f"{BASE_URL}/v1/me").mock(return_value=_429("10"))
    c = PolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0, max_retry_after=5)
    try:
        with pytest.raises(RateLimitError) as ei:
            c.me()
    finally:
        c.close()
    assert ei.value.retry_after == 10.0
    assert route.call_count == 1
    assert sleeps == []


def test_ceiling_can_be_disabled(sleeps, respx_mock):
    respx_mock.get(f"{BASE_URL}/v1/me").mock(
        side_effect=[_429("3600"), httpx.Response(200, json={"id": "ok"})]
    )
    c = PolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0, max_retry_after=None)
    try:
        assert c.me()["id"] == "ok"
    finally:
        c.close()
    assert sleeps == [3600.0]


@pytest.mark.parametrize("bad", [-1, float("nan"), float("inf"), float("-inf")])
def test_negative_or_non_finite_ceiling_is_rejected(bad):
    """``nan`` would compare false against every delay and silently disable the
    ceiling; ``None`` is the only way to turn it off."""
    with pytest.raises(ValueError):
        PolySimClient(api_key=API_KEY, base_url=BASE_URL, max_retry_after=bad)


@pytest.mark.parametrize("bad", [-1, float("nan"), float("inf")])
async def test_async_negative_or_non_finite_ceiling_is_rejected(bad):
    with pytest.raises(ValueError):
        AsyncPolySimClient(api_key=API_KEY, base_url=BASE_URL, max_retry_after=bad)


async def test_async_retry_after_above_the_ceiling_raises_without_sleeping(
    async_sleeps, respx_mock
):
    route = respx_mock.get(f"{BASE_URL}/v1/me").mock(return_value=_429("3600"))
    c = AsyncPolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0)
    try:
        with pytest.raises(RateLimitError) as ei:
            await c.me()
    finally:
        await c.aclose()

    assert ei.value.retry_after == 3600.0
    assert route.call_count == 1
    assert 3600.0 not in async_sleeps


async def test_async_custom_ceiling_and_within_ceiling_retry(async_sleeps, respx_mock):
    respx_mock.get(f"{BASE_URL}/v1/me").mock(
        side_effect=[_429("2"), httpx.Response(200, json={"id": "ok"})]
    )
    c = AsyncPolySimClient(
        api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0, max_retry_after=5
    )
    try:
        assert (await c.me())["id"] == "ok"
    finally:
        await c.aclose()
    assert 2.0 in async_sleeps
