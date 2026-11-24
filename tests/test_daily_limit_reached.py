"""A Free key's daily-order 429 raises ``DailyLimitReached``, a ``RateLimitError``.

Sync and async transports share ``_rate_limit_error``; both are exercised so a
future split cannot silently drop the subclass from one of them.
"""

from __future__ import annotations

import httpx
import pytest

from polysim_sdk import AsyncPolySimClient, DailyLimitReached, PolySimClient, RateLimitError

BASE_URL = "https://api.polysimulator.test"
API_KEY = "ps_live_testkey"

_BODY = {
    "error": "FREE_TIER_DAILY_LIMIT",
    "message": "free tier allows 100 orders per UTC day",
    "limit": {
        "orders_per_day": 100,
        "used": 100,
        "resets_at": "2026-10-04T00:00:00Z",
        "tier": "free",
    },
    "upgrade": {
        "plan": "pro",
        "price_usd_month": 9.99,
        "url": "/pricing?checkout=pro&billing=monthly&from=api_daily_limit",
    },
    "docs": "https://docs.polysimulator.com/concepts/rate-limits#free-tier-daily-order-cap",
    "upgrade_url": "/pricing",
    "next_tier": "pro",
}


def _daily_429(retry_after: str = "3600") -> httpx.Response:
    return httpx.Response(429, headers={"Retry-After": retry_after}, json=_BODY)


def _assert_daily(exc: DailyLimitReached) -> None:
    assert isinstance(exc, RateLimitError)
    assert exc.status_code == 429
    assert exc.code == "FREE_TIER_DAILY_LIMIT"
    assert exc.orders_per_day == 100
    assert exc.used == 100
    assert exc.resets_at == "2026-10-04T00:00:00Z"
    assert exc.upgrade_url == "/pricing?checkout=pro&billing=monthly&from=api_daily_limit"
    assert exc.retry_after == 3600.0
    text = str(exc)
    assert "100 orders per UTC day" in text
    assert "2026-10-04T00:00:00Z" in text
    assert "Pro has no daily order cap" in text


def test_sync_daily_cap_raises_daily_limit_reached(respx_mock):
    route = respx_mock.get(f"{BASE_URL}/v1/me").mock(return_value=_daily_429())
    c = PolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0)
    try:
        with pytest.raises(DailyLimitReached) as ei:
            c.me()
    finally:
        c.close()
    _assert_daily(ei.value)
    assert route.call_count == 1


async def test_async_daily_cap_raises_daily_limit_reached(respx_mock):
    route = respx_mock.get(f"{BASE_URL}/v1/me").mock(return_value=_daily_429())
    c = AsyncPolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0)
    try:
        with pytest.raises(DailyLimitReached) as ei:
            await c.me()
    finally:
        await c.aclose()
    _assert_daily(ei.value)
    assert route.call_count == 1


def test_an_ordinary_429_stays_a_plain_rate_limit_error(respx_mock):
    """Control: only the daily-cap code gets the subclass."""
    respx_mock.get(f"{BASE_URL}/v1/me").mock(
        return_value=httpx.Response(
            429,
            headers={"Retry-After": "3600"},
            json={"error": "RATE_LIMIT_EXCEEDED", "message": "slow down"},
        )
    )
    c = PolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0)
    try:
        with pytest.raises(RateLimitError) as ei:
            c.me()
    finally:
        c.close()
    assert not isinstance(ei.value, DailyLimitReached)
    assert ei.value.code == "RATE_LIMIT_EXCEEDED"


def test_a_body_without_the_nested_objects_still_reads_cleanly(respx_mock):
    """An older server sends only the flat fields; the message must not break."""
    respx_mock.get(f"{BASE_URL}/v1/me").mock(
        return_value=httpx.Response(
            429,
            headers={"Retry-After": "3600"},
            json={"error": "FREE_TIER_DAILY_LIMIT", "message": "x", "upgrade_url": "/pricing"},
        )
    )
    c = PolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0)
    try:
        with pytest.raises(DailyLimitReached) as ei:
            c.me()
    finally:
        c.close()
    assert ei.value.orders_per_day is None
    assert ei.value.upgrade_url == "/pricing"
    assert "Pro has no daily order cap: /pricing" in str(ei.value)
