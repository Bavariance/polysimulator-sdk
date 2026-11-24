"""``ClobClient.get_fee_rate_bps`` reports the fee the engine actually charges.

It used to return a hardcoded ``0`` ("paper trading is fee-free") while the
matching engine charges a per-category taker fee (300-700 bps; 0 on
geopolitics) and exposes it on ``GET /v1/fee-rate`` as ``fee_rate_bps``. A
ported bot that sizes orders off this number was pricing every trade as free.
"""

from __future__ import annotations

import httpx
import pytest

from polysim_clob_client.exceptions import PolyApiException, PolyException

BASE_URL = "https://api.polysimulator.test"
API_KEY = "ps_live_testkey"
# Real CLOB outcome-token ids are long all-digit strings (see _resolve_token).
YES_TOKEN = "7" * 40
NO_TOKEN = "8" * 40


@pytest.fixture
def clob():
    from polysim_clob_client.client import ClobClient

    c = ClobClient(host=BASE_URL, key=API_KEY)
    c._client._transport._floor_interval = 0.0
    yield c
    c.close()


def _fee_route(respx_mock, body, status=200):
    return respx_mock.get(f"{BASE_URL}/v1/fee-rate").mock(
        return_value=httpx.Response(status, json=body)
    )


def test_real_token_returns_the_effective_rate_not_base_fee(clob, respx_mock):
    route = _fee_route(respx_mock, {"base_fee": 1000, "fee_rate_bps": 700})

    assert clob.get_fee_rate_bps(YES_TOKEN) == 700
    assert route.call_count == 1
    assert route.calls.last.request.url.params["token_id"] == YES_TOKEN


def test_fee_free_market_reports_zero_from_the_server(clob, respx_mock):
    route = _fee_route(respx_mock, {"base_fee": 0, "fee_rate_bps": 0})

    assert clob.get_fee_rate_bps(YES_TOKEN) == 0
    assert route.call_count == 1, "0 must come from the server, not be assumed"


def test_rate_is_cached_per_token(clob, respx_mock):
    route = _fee_route(respx_mock, {"base_fee": 1000, "fee_rate_bps": 300})

    assert clob.get_fee_rate_bps(YES_TOKEN) == 300
    assert clob.get_fee_rate_bps(YES_TOKEN) == 300
    assert route.call_count == 1


def test_condition_id_form_resolves_through_the_market_tokens(clob, respx_mock):
    market = respx_mock.get(f"{BASE_URL}/v1/markets/0xabc").mock(
        return_value=httpx.Response(
            200, json={"condition_id": "0xabc", "clob_token_ids": [YES_TOKEN, NO_TOKEN]}
        )
    )
    fee = _fee_route(respx_mock, {"base_fee": 1000, "fee_rate_bps": 400})

    assert clob.get_fee_rate_bps("0xabc:NO") == 400
    assert market.call_count == 1
    # The rate is per market, so either outcome token resolves it.
    assert fee.calls.last.request.url.params["token_id"] in (YES_TOKEN, NO_TOKEN)


def test_condition_id_form_reads_the_pm_tokens_list_too(clob, respx_mock):
    respx_mock.get(f"{BASE_URL}/v1/markets/0xdef").mock(
        return_value=httpx.Response(
            200,
            json={
                "condition_id": "0xdef",
                "tokens": [
                    {"token_id": YES_TOKEN, "outcome": "Yes"},
                    {"token_id": NO_TOKEN, "outcome": "No"},
                ],
            },
        )
    )
    _fee_route(respx_mock, {"base_fee": 1000, "fee_rate_bps": 500})

    assert clob.get_fee_rate_bps("0xdef") == 500


def test_market_without_clob_tokens_fails_loudly(clob, respx_mock):
    # No /v1/fee-rate route is registered: respx fails the test if the shim
    # calls it anyway, or guesses a rate instead of raising.
    respx_mock.get(f"{BASE_URL}/v1/markets/0xnone").mock(
        return_value=httpx.Response(200, json={"condition_id": "0xnone", "clob_token_ids": None})
    )

    with pytest.raises(PolyApiException) as ei:
        clob.get_fee_rate_bps("0xnone")
    assert ei.value.code == "TOKEN_NOT_FOUND"


def test_unknown_token_is_an_error_not_a_zero(clob, respx_mock):
    respx_mock.get(f"{BASE_URL}/v1/fee-rate").mock(
        return_value=httpx.Response(
            404,
            json={
                "error": "TOKEN_NOT_FOUND",
                "message": "fee rate not found for market",
                "code": "TOKEN_NOT_FOUND",
            },
            headers={"X-Polysim-Code": "TOKEN_NOT_FOUND"},
        )
    )
    with pytest.raises(PolyApiException) as ei:
        clob.get_fee_rate_bps(YES_TOKEN)
    assert ei.value.status_code == 404


def test_response_without_fee_rate_bps_is_an_error(clob, respx_mock):
    _fee_route(respx_mock, {"base_fee": 1000})

    with pytest.raises(PolyException, match="fee_rate_bps"):
        clob.get_fee_rate_bps(YES_TOKEN)
