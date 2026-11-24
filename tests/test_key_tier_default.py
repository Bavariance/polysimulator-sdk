"""``create_key`` / ``bootstrap`` omit ``tier`` unless the caller names one.

The backend mints a key at the caller's entitlement only when ``tier`` is
absent from the body (``CreateKeyRequest.tier`` defaults to ``None`` and the
handler resolves it from the subscription or grant). Sending ``"free"`` by
default meant a paying Pro subscriber on SDK defaults got a free 2 rps key.
An explicit tier must still be sent as given, e.g. to mint a deliberately
lower-tier key.
"""

from __future__ import annotations

import json

import httpx
import pytest

from polysim_sdk import AsyncPolySimClient, PolySimClient

BASE_URL = "https://api.polysimulator.test"


def _body(route) -> dict:
    return json.loads(route.calls.last.request.read().decode())


def test_create_key_omits_tier_by_default(client, respx_mock):
    route = respx_mock.post(f"{BASE_URL}/v1/keys").mock(
        return_value=httpx.Response(201, json={"raw_key": "ps_live_newkey"})
    )
    client.create_key(name="bot key")
    assert _body(route) == {"name": "bot key"}


@pytest.mark.parametrize("tier", ["free", "pro", "pro_plus"])
def test_create_key_sends_an_explicit_tier(client, respx_mock, tier):
    route = respx_mock.post(f"{BASE_URL}/v1/keys").mock(
        return_value=httpx.Response(201, json={"raw_key": "ps_live_newkey"})
    )
    client.create_key(name="bot key", tier=tier)
    assert _body(route)["tier"] == tier


def test_bootstrap_omits_tier_by_default_and_keeps_an_explicit_one(respx_mock):
    route = respx_mock.post(f"{BASE_URL}/v1/keys/bootstrap").mock(
        return_value=httpx.Response(201, json={"raw_key": "ps_live_firstkey"})
    )
    PolySimClient.bootstrap(jwt="jwt-abc", name="first", base_url=BASE_URL, floor_interval=0.0)
    assert _body(route) == {"name": "first"}

    PolySimClient.bootstrap(
        jwt="jwt-abc", name="first", base_url=BASE_URL, floor_interval=0.0, tier="pro"
    )
    assert _body(route) == {"name": "first", "tier": "pro"}


async def test_async_create_key_omits_tier_by_default(aclient, respx_mock):
    route = respx_mock.post(f"{BASE_URL}/v1/keys").mock(
        return_value=httpx.Response(201, json={"raw_key": "ps_live_newkey"})
    )
    await aclient.create_key(name="bot key")
    assert _body(route) == {"name": "bot key"}

    await aclient.create_key(name="bot key", tier="free", permissions=["read"])
    assert _body(route) == {"name": "bot key", "tier": "free", "permissions": ["read"]}


async def test_async_bootstrap_omits_tier_by_default_and_keeps_an_explicit_one(respx_mock):
    route = respx_mock.post(f"{BASE_URL}/v1/keys/bootstrap").mock(
        return_value=httpx.Response(201, json={"raw_key": "ps_live_firstkey"})
    )
    await AsyncPolySimClient.bootstrap(
        jwt="jwt-abc", name="first", base_url=BASE_URL, floor_interval=0.0
    )
    assert _body(route) == {"name": "first"}

    await AsyncPolySimClient.bootstrap(
        jwt="jwt-abc", name="first", base_url=BASE_URL, floor_interval=0.0, tier="pro_plus"
    )
    assert _body(route) == {"name": "first", "tier": "pro_plus"}
