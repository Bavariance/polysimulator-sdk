"""``ClobClient.set_api_creds`` must not leak the client it replaces.

It rebuilt the internal ``PolySimClient`` on every call and never closed the
old one, so its ``httpx.Client`` (and pooled connections) stayed open ("old
httpx closed: False"). A bot that re-applies the same creds on a timer leaked
one client per call.
"""

from __future__ import annotations

import httpx
import pytest

from polysim_clob_client.clob_types import ApiCreds

BASE_URL = "https://api.polysimulator.test"


@pytest.fixture
def clob():
    from polysim_clob_client.client import ClobClient

    c = ClobClient(host=BASE_URL, key="ps_live_firstkey")
    yield c
    c.close()


def test_new_key_closes_the_replaced_client(clob, respx_mock):
    old = clob._client
    clob.set_api_creds(ApiCreds(api_key="ps_live_secondkey"))

    assert clob._client is not old
    assert old._transport._http.is_closed, "the replaced httpx client must be closed"
    assert not clob._client._transport._http.is_closed
    assert clob._client.base_url == BASE_URL

    route = respx_mock.get(f"{BASE_URL}/v1/me").mock(
        return_value=httpx.Response(200, json={"id": 1})
    )
    clob.get_address()
    assert route.calls.last.request.headers["X-API-Key"] == "ps_live_secondkey"


def test_same_key_keeps_the_existing_client(clob):
    old = clob._client
    creds = ApiCreds(api_key="ps_live_firstkey")

    clob.set_api_creds(creds)

    assert clob._client is old, "no rebuild when the key did not change"
    assert not old._transport._http.is_closed
    assert clob._creds is creds


def test_creds_without_a_key_keep_the_existing_client(clob):
    old = clob._client
    creds = ApiCreds(api_key="")

    clob.set_api_creds(creds)

    assert clob._client is old
    assert not old._transport._http.is_closed
    assert clob._creds is creds
