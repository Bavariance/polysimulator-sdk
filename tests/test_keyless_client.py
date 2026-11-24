"""Keyless construction: public market data works without an API key.

``/v1/markets``, ``/v1/markets/updown``, ``/v1/keys/tiers``, ``/v1/health``
and ``/prices/live/*`` answer without ``X-API-Key``, so a developer can try the
SDK before creating a key. A client built with no key sends no ``X-API-Key``
header at all; when the server answers ``401`` to such a client, the SDK
raises :class:`ApiKeyRequiredError` telling the caller where to get a key.
With a key configured, nothing changes: a ``401`` is the plain ``ApiError``
it always was.
"""

from __future__ import annotations

import httpx
import pytest

from polysim_clob_client import ClobClient
from polysim_clob_client.exceptions import PolyApiException
from polysim_polymarket import PublicClient
from polysim_sdk import ApiError, ApiKeyRequiredError, AsyncPolySimClient, PolySimClient

BASE_URL = "https://api.polysimulator.test"
API_KEY = "ps_live_testkey"
NEEDS_KEY = (
    "This call needs an API key. Create one at https://polysimulator.com/console "
    "and set POLYSIM_API_KEY."
)
MISSING_AUTH_BODY = {
    "error": "MISSING_AUTH",
    "message": "Authentication required. Provide either X-API-Key or a Bearer token.",
}


@pytest.fixture(autouse=True)
def _no_env_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("POLYSIM_API_KEY", raising=False)


@pytest.fixture
def keyless() -> PolySimClient:
    c = PolySimClient(base_url=BASE_URL, floor_interval=0.0)
    yield c
    c.close()


@pytest.fixture
async def akeyless() -> AsyncPolySimClient:
    c = AsyncPolySimClient(base_url=BASE_URL, floor_interval=0.0)
    yield c
    await c.aclose()


def _missing_auth() -> httpx.Response:
    return httpx.Response(
        401,
        json=MISSING_AUTH_BODY,
        headers={"X-Polysim-Code": "MISSING_AUTH", "x-request-id": "req-401"},
    )


# ── construction ─────────────────────────────────────────────────────────────


def test_sync_client_constructs_without_a_key() -> None:
    with PolySimClient(base_url=BASE_URL) as c:
        assert c._api_key is None


async def test_async_client_constructs_without_a_key() -> None:
    async with AsyncPolySimClient(base_url=BASE_URL) as c:
        assert c._api_key is None


def test_empty_string_key_is_no_key() -> None:
    with PolySimClient(api_key="", base_url=BASE_URL) as c:
        assert c._api_key is None


def test_env_key_is_still_picked_up(monkeypatch: pytest.MonkeyPatch, respx_mock) -> None:
    monkeypatch.setenv("POLYSIM_API_KEY", "ps_live_fromenv")
    route = respx_mock.get(f"{BASE_URL}/v1/me").mock(
        return_value=httpx.Response(200, json={"id": "u_1"})
    )
    with PolySimClient(base_url=BASE_URL, floor_interval=0.0) as c:
        c.me()
    assert route.calls.last.request.headers["X-API-Key"] == "ps_live_fromenv"


# ── public reads go out with no X-API-Key header ─────────────────────────────


def test_keyless_public_reads_send_no_api_key_header(keyless, respx_mock) -> None:
    markets = respx_mock.get(f"{BASE_URL}/v1/markets").mock(
        return_value=httpx.Response(200, json={"markets": [{"condition_id": "c1"}]})
    )
    updown = respx_mock.get(f"{BASE_URL}/v1/markets/updown").mock(
        return_value=httpx.Response(200, json={"markets": [{"slug": "btc-5m"}]})
    )
    tiers = respx_mock.get(f"{BASE_URL}/v1/keys/tiers").mock(
        return_value=httpx.Response(200, json=[{"tier": "free", "requests_per_minute": 120}])
    )
    spot = respx_mock.get(f"{BASE_URL}/prices/live/BTC").mock(
        return_value=httpx.Response(200, json={"symbol": "BTC", "price": 1.0})
    )

    assert keyless.list_markets(limit=1)[0]["condition_id"] == "c1"
    assert keyless.list_updown(asset="BTC", interval="5M")[0]["slug"] == "btc-5m"
    assert keyless.tiers()[0]["tier"] == "free"
    assert keyless.get_spot("BTC")["symbol"] == "BTC"

    for route in (markets, updown, tiers, spot):
        assert "X-API-Key" not in route.calls.last.request.headers


async def test_async_keyless_public_read_sends_no_api_key_header(
    akeyless, respx_mock
) -> None:
    route = respx_mock.get(f"{BASE_URL}/v1/markets").mock(
        return_value=httpx.Response(200, json={"markets": [{"condition_id": "c1"}]})
    )
    assert (await akeyless.list_markets(limit=1))[0]["condition_id"] == "c1"
    assert "X-API-Key" not in route.calls.last.request.headers


# ── a 401 to a keyless client says how to get a key ──────────────────────────


def test_keyless_401_raises_api_key_required(keyless, respx_mock) -> None:
    respx_mock.get(f"{BASE_URL}/v1/account/balance").mock(return_value=_missing_auth())

    with pytest.raises(ApiKeyRequiredError) as excinfo:
        keyless.balance()

    err = excinfo.value
    assert NEEDS_KEY in str(err)
    assert err.status_code == 401
    assert err.code == "MISSING_AUTH"
    assert err.request_id == "req-401"
    assert err.payload == MISSING_AUTH_BODY
    # Still an ApiError, so existing ``except ApiError`` handlers catch it.
    assert isinstance(err, ApiError)


def test_keyless_401_is_not_retried(keyless, respx_mock) -> None:
    route = respx_mock.post(f"{BASE_URL}/v1/orders").mock(return_value=_missing_auth())
    with pytest.raises(ApiKeyRequiredError):
        keyless.place_order(
            market_id="c1", side="BUY", outcome="YES", quantity=1, order_type="market"
        )
    assert route.call_count == 1


async def test_async_keyless_401_raises_api_key_required(akeyless, respx_mock) -> None:
    respx_mock.get(f"{BASE_URL}/v1/me").mock(return_value=_missing_auth())
    with pytest.raises(ApiKeyRequiredError) as excinfo:
        await akeyless.me()
    assert NEEDS_KEY in str(excinfo.value)
    assert excinfo.value.status_code == 401


def test_keyless_non_401_errors_are_unchanged(keyless, respx_mock) -> None:
    respx_mock.get(f"{BASE_URL}/v1/markets/nope").mock(
        return_value=httpx.Response(404, json={"error": "NOT_FOUND", "message": "no market"})
    )
    with pytest.raises(ApiError) as excinfo:
        keyless.get_market("nope")
    assert not isinstance(excinfo.value, ApiKeyRequiredError)
    assert excinfo.value.status_code == 404


def test_keyless_ws_token_raises_api_key_required(keyless, respx_mock) -> None:
    respx_mock.post(f"{BASE_URL}/v1/keys/ws-token").mock(return_value=_missing_auth())
    with pytest.raises(ApiKeyRequiredError):
        keyless.ws_token()


# ── with a key, a 401 is exactly what it was ─────────────────────────────────


def test_keyed_401_is_plain_api_error(respx_mock) -> None:
    respx_mock.get(f"{BASE_URL}/v1/account/balance").mock(
        return_value=httpx.Response(
            401,
            json={"error": "INVALID_KEY", "message": "Invalid API key"},
            headers={"X-Polysim-Code": "INVALID_KEY"},
        )
    )
    with PolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0) as c:
        with pytest.raises(ApiError) as excinfo:
            c.balance()
    err = excinfo.value
    assert type(err) is ApiError
    assert str(err) == "HTTP 401: Invalid API key [code=INVALID_KEY]"


def test_keyed_client_still_sends_the_header(respx_mock) -> None:
    route = respx_mock.get(f"{BASE_URL}/v1/markets").mock(
        return_value=httpx.Response(200, json={"markets": []})
    )
    with PolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0) as c:
        c.list_markets(limit=1)
    assert route.calls.last.request.headers["X-API-Key"] == API_KEY


def test_bootstrap_401_is_about_the_jwt_not_a_missing_key(respx_mock) -> None:
    # bootstrap() runs keyless by design and authenticates with a Bearer JWT,
    # so its 401 means "bad token", and must not tell the caller to set a key.
    respx_mock.post(f"{BASE_URL}/v1/keys/bootstrap").mock(
        return_value=httpx.Response(
            401, json={"error": "INVALID_TOKEN", "message": "Invalid or expired token"}
        )
    )
    with pytest.raises(ApiError) as excinfo:
        PolySimClient.bootstrap(jwt="bad.jwt.value", name="bot", base_url=BASE_URL)
    assert type(excinfo.value) is ApiError
    assert NEEDS_KEY not in str(excinfo.value)


# ── the drop-in mirrors inherit it ───────────────────────────────────────────


def test_clob_client_constructs_without_a_key(respx_mock) -> None:
    route = respx_mock.get(f"{BASE_URL}/v1/health/live").mock(
        return_value=httpx.Response(200, json={"status": "ok"})
    )
    with ClobClient(host=BASE_URL) as clob:
        assert clob.get_ok() == {"status": "ok"}
        # L2 (API-key) assertion still refuses a keyless client.
        with pytest.raises(PolyApiException):
            clob.assert_level_2_auth()
    assert "X-API-Key" not in route.calls.last.request.headers


def test_polymarket_public_client_constructs_without_a_key() -> None:
    client = PublicClient(host=BASE_URL)
    try:
        assert client._client._api_key is None
    finally:
        client.close()
