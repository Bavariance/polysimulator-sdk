"""``split_position`` / ``merge_positions`` call the paper Split/Merge endpoints.

PolySimulator's backend gained ``POST /v1/split`` and ``POST /v1/merge`` behind
the ``SIM_SPLIT_MERGE_ENABLED`` flag. When the server has them, the SDK's
on-chain-shaped methods now perform the paper operation; when it does not (flag
off, or an older server), the route is missing and answers like any unknown
path (404, code ``HTTP_404``) — then the SDK keeps its previous behaviour,
accepting the call as a no-op, and logs ONE warning per client so the caller
knows nothing moved.

All respx-mocked: no real network, no credentials.
"""

from __future__ import annotations

import json
import logging

import httpx
import pytest

from polysim_polymarket import AsyncSecureClient, PolyApiException, SecureClient

BASE_URL = "https://api.polysimulator.test"
API_KEY = "ps_live_testkey"
COND = "0x" + "ef" * 32
PAPER_TX_HASH = "0x" + "00" * 31 + "01"
ONCHAIN_LOGGER = "polysim_polymarket.clients._onchain"

ROUTE_MISSING = httpx.Response(
    404,
    json={"error": "HTTP_404", "message": "Not Found"},
    headers={"X-Polysim-Code": "HTTP_404"},
)


def _ok(op: str, amount: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "operation": op.upper(),
            "operation_id": f"{op}:{COND}:abc",
            "condition_id": COND,
            "wallet_id": 7,
            "amount": amount,
            "cash_delta": ("-" if op == "split" else "") + amount,
            "balance": "90.00",
            "legs": [],
            "realized_pnl": None if op == "split" else "0.000000",
            "is_replay": False,
        },
    )


@pytest.fixture
def client():
    c = SecureClient(host=BASE_URL, api_key=API_KEY)
    c._client._transport._floor_interval = 0.0
    yield c
    c.close()


@pytest.fixture
async def aclient():
    c = AsyncSecureClient(host=BASE_URL, api_key=API_KEY)
    c._client._transport._floor_interval = 0.0
    yield c
    await c.close()


def _noop_warnings(caplog) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.name == ONCHAIN_LOGGER and r.levelno == logging.WARNING and "no-op" in r.getMessage()
    ]


# ── server supports it: the call goes to the endpoint ──────────────────────


def test_split_position_posts_usdc_amount_and_returns_the_operation_id(client, respx_mock):
    route = respx_mock.post(f"{BASE_URL}/v1/split").mock(return_value=_ok("split", "1.50"))

    handle = client.split_position(condition_id=COND, amount=1_500_000)

    assert route.called
    request = route.calls.last.request
    assert json.loads(request.content) == {"condition_id": COND, "amount": "1.5"}
    assert request.headers.get("Idempotency-Key")  # retries of this call are safe
    outcome = handle.wait()
    assert handle.transaction_id == f"split:{COND}:abc"
    assert outcome.transaction_id == f"split:{COND}:abc"
    assert outcome.transaction_hash == PAPER_TX_HASH


def test_merge_positions_forwards_max(client, respx_mock):
    route = respx_mock.post(f"{BASE_URL}/v1/merge").mock(return_value=_ok("merge", "7.25"))

    handle = client.merge_positions(condition_id=COND, amount="max")

    assert json.loads(route.calls.last.request.content) == {"condition_id": COND, "amount": "max"}
    assert handle.wait().transaction_id == f"merge:{COND}:abc"


def test_each_call_carries_its_own_idempotency_key(client, respx_mock):
    route = respx_mock.post(f"{BASE_URL}/v1/split").mock(return_value=_ok("split", "1.00"))

    client.split_position(condition_id=COND, amount=1_000_000)
    client.split_position(condition_id=COND, amount=1_000_000)

    keys = [c.request.headers["Idempotency-Key"] for c in route.calls]
    assert len(keys) == 2 and keys[0] != keys[1]


def test_server_rejection_is_raised_not_swallowed(client, respx_mock):
    respx_mock.post(f"{BASE_URL}/v1/split").mock(
        return_value=httpx.Response(
            400,
            json={"error": "INSUFFICIENT_FUNDS", "message": "Free cash is $1.00"},
            headers={"X-Polysim-Code": "INSUFFICIENT_FUNDS"},
        )
    )

    with pytest.raises(PolyApiException) as excinfo:
        client.split_position(condition_id=COND, amount=5_000_000)
    assert excinfo.value.status_code == 400


def test_a_domain_404_is_raised_not_treated_as_flag_off(client, respx_mock):
    respx_mock.post(f"{BASE_URL}/v1/merge").mock(
        return_value=httpx.Response(
            404,
            json={"error": "MARKET_NOT_FOUND", "message": "Market not found"},
            headers={"X-Polysim-Code": "MARKET_NOT_FOUND"},
        )
    )

    with pytest.raises(PolyApiException) as excinfo:
        client.merge_positions(condition_id=COND, amount=1_000_000)
    assert excinfo.value.status_code == 404


# ── server lacks it (flag off): today's no-op, plus ONE warning ─────────────


def test_route_missing_keeps_the_paper_noop_and_warns_once(client, respx_mock, caplog):
    split = respx_mock.post(f"{BASE_URL}/v1/split").mock(return_value=ROUTE_MISSING)
    merge = respx_mock.post(f"{BASE_URL}/v1/merge").mock(return_value=ROUTE_MISSING)
    caplog.set_level(logging.WARNING, logger=ONCHAIN_LOGGER)

    first = client.split_position(condition_id=COND, amount=1_000_000).wait()
    second = client.split_position(condition_id=COND, amount=1_000_000).wait()
    third = client.merge_positions(condition_id=COND, amount="max").wait()

    assert split.call_count == 2 and merge.call_count == 1
    for outcome in (first, second, third):
        assert outcome.transaction_hash == PAPER_TX_HASH
        assert outcome.transaction_id is None
    warnings = _noop_warnings(caplog)
    assert len(warnings) == 1
    assert "/v1/split" in warnings[0].getMessage() or "split" in warnings[0].getMessage()


@pytest.mark.parametrize("method", ["split_position", "merge_positions"])
def test_combo_legs_are_refused_with_a_clear_message(client, respx_mock, method):
    """Combo positions are not simulated: refuse instead of a silent no-op,
    the same way builder attribution and RFQ are refused."""
    with pytest.raises(NotImplementedError, match="Combo positions"):
        getattr(client, method)(legs=["0x" + "11" * 32, "0x" + "22" * 32], amount=1_000_000)
    assert respx_mock.calls.call_count == 0


def test_a_zero_amount_is_a_no_op_without_a_request(client, respx_mock, caplog):
    """On chain, the adapters accept ``amount=0`` and move nothing; the paper
    API refuses 0, so the SDK answers locally instead of raising."""
    caplog.set_level(logging.WARNING, logger=ONCHAIN_LOGGER)

    split = client.split_position(condition_id=COND, amount=0).wait()
    merge = client.merge_positions(condition_id=COND, amount=0).wait()

    assert respx_mock.calls.call_count == 0
    assert split.transaction_id is None and merge.transaction_id is None
    assert _noop_warnings(caplog) == []


def test_six_decimal_base_units_reach_the_server_exactly(client, respx_mock):
    route = respx_mock.post(f"{BASE_URL}/v1/split").mock(return_value=_ok("split", "0.13"))

    client.split_position(condition_id=COND, amount=123_456)

    assert json.loads(route.calls.last.request.content)["amount"] == "0.123456"


# ── async twin ─────────────────────────────────────────────────────────────


async def test_async_split_posts_and_returns_the_operation_id(aclient, respx_mock):
    route = respx_mock.post(f"{BASE_URL}/v1/split").mock(return_value=_ok("split", "2.00"))

    handle = await aclient.split_position(condition_id=COND, amount=2_000_000)

    assert json.loads(route.calls.last.request.content) == {"condition_id": COND, "amount": "2"}
    assert route.calls.last.request.headers.get("Idempotency-Key")
    assert (await handle.wait()).transaction_id == f"split:{COND}:abc"


async def test_async_merge_posts_max(aclient, respx_mock):
    route = respx_mock.post(f"{BASE_URL}/v1/merge").mock(return_value=_ok("merge", "3.00"))

    handle = await aclient.merge_positions(condition_id=COND, amount="max")

    assert json.loads(route.calls.last.request.content) == {"condition_id": COND, "amount": "max"}
    assert (await handle.wait()).transaction_id == f"merge:{COND}:abc"


async def test_async_route_missing_is_a_noop_with_one_warning(aclient, respx_mock, caplog):
    respx_mock.post(f"{BASE_URL}/v1/split").mock(return_value=ROUTE_MISSING)
    respx_mock.post(f"{BASE_URL}/v1/merge").mock(return_value=ROUTE_MISSING)
    caplog.set_level(logging.WARNING, logger=ONCHAIN_LOGGER)

    a = await (await aclient.split_position(condition_id=COND, amount=1_000_000)).wait()
    b = await (await aclient.merge_positions(condition_id=COND, amount=1_000_000)).wait()

    assert a.transaction_id is None and b.transaction_id is None
    assert a.transaction_hash == PAPER_TX_HASH
    assert len(_noop_warnings(caplog)) == 1


async def test_async_combo_legs_are_refused(aclient, respx_mock):
    with pytest.raises(NotImplementedError, match="Combo positions"):
        await aclient.merge_positions(legs=["0x" + "11" * 32, "0x" + "22" * 32], amount=1)
    assert respx_mock.calls.call_count == 0


async def test_async_zero_amount_is_a_local_no_op(aclient, respx_mock):
    outcome = await (await aclient.split_position(condition_id=COND, amount=0)).wait()

    assert respx_mock.calls.call_count == 0
    assert outcome.transaction_id is None


async def test_async_server_rejection_is_raised(aclient, respx_mock):
    respx_mock.post(f"{BASE_URL}/v1/merge").mock(
        return_value=httpx.Response(
            400,
            json={"error": "INSUFFICIENT_POSITION", "message": "no set"},
            headers={"X-Polysim-Code": "INSUFFICIENT_POSITION"},
        )
    )

    with pytest.raises(PolyApiException):
        await aclient.merge_positions(condition_id=COND, amount=1_000_000)


# ── the native client methods ──────────────────────────────────────────────


def test_native_client_split_and_merge(respx_mock):
    from polysim_sdk import PolySimClient

    split = respx_mock.post(f"{BASE_URL}/v1/split").mock(return_value=_ok("split", "1.00"))
    merge = respx_mock.post(f"{BASE_URL}/v1/merge").mock(return_value=_ok("merge", "1.00"))
    c = PolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0)
    try:
        c.split_position(COND, "1", wallet_id=7, idempotency_key="k-1")
        c.merge_positions(COND, "max")
    finally:
        c.close()

    assert json.loads(split.calls.last.request.content) == {
        "condition_id": COND,
        "amount": "1",
        "wallet_id": 7,
    }
    assert split.calls.last.request.headers["Idempotency-Key"] == "k-1"
    assert json.loads(merge.calls.last.request.content) == {"condition_id": COND, "amount": "max"}
    assert merge.calls.last.request.headers.get("Idempotency-Key")


async def test_async_native_client_split_and_merge(respx_mock):
    from polysim_sdk import AsyncPolySimClient

    split = respx_mock.post(f"{BASE_URL}/v1/split").mock(return_value=_ok("split", "1.00"))
    merge = respx_mock.post(f"{BASE_URL}/v1/merge").mock(return_value=_ok("merge", "1.00"))
    c = AsyncPolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0)
    try:
        await c.split_position(COND, "1", idempotency_key="k-2")
        await c.merge_positions(COND, "2.5", wallet_id=9)
    finally:
        await c.aclose()

    assert json.loads(split.calls.last.request.content) == {"condition_id": COND, "amount": "1"}
    assert split.calls.last.request.headers["Idempotency-Key"] == "k-2"
    assert json.loads(merge.calls.last.request.content) == {
        "condition_id": COND,
        "amount": "2.5",
        "wallet_id": 9,
    }


# The native methods do NOT share the drop-in clients' no-op fallback: a server
# without the endpoints (the hosted API today) raises ApiError 404 HTTP_404.
# CHANGELOG 0.7.0 and the README promise exactly this split between the two
# client families, so pin it.


@pytest.mark.parametrize("method", ["split_position", "merge_positions"])
def test_native_client_raises_when_the_route_is_missing(respx_mock, method):
    from polysim_sdk import ApiError, PolySimClient

    respx_mock.post(f"{BASE_URL}/v1/split").mock(return_value=ROUTE_MISSING)
    respx_mock.post(f"{BASE_URL}/v1/merge").mock(return_value=ROUTE_MISSING)
    c = PolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0)
    try:
        with pytest.raises(ApiError) as excinfo:
            getattr(c, method)(COND, "1")
    finally:
        c.close()
    assert excinfo.value.status_code == 404
    assert excinfo.value.code == "HTTP_404"


@pytest.mark.parametrize("method", ["split_position", "merge_positions"])
async def test_async_native_client_raises_when_the_route_is_missing(respx_mock, method):
    from polysim_sdk import ApiError, AsyncPolySimClient

    respx_mock.post(f"{BASE_URL}/v1/split").mock(return_value=ROUTE_MISSING)
    respx_mock.post(f"{BASE_URL}/v1/merge").mock(return_value=ROUTE_MISSING)
    c = AsyncPolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0)
    try:
        with pytest.raises(ApiError) as excinfo:
            await getattr(c, method)(COND, "1")
    finally:
        await c.aclose()
    assert excinfo.value.status_code == 404
    assert excinfo.value.code == "HTTP_404"
