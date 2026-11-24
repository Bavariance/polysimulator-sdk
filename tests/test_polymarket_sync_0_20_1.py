"""Behaviour of the polymarket-client 0.20.1 surface.

All respx-mocked (no network). 0.20.1 changed two things the mirror tracks:

* ``get_order`` raises ``RequestRejectedError("Order <id> not found",
  status=404)`` for an order id the account has no order for (the CLOB answers
  ``null``; PolySimulator answers 404, or 422 for a non-integer id);
* the new Gamma read ``list_market_clarifications`` (and its
  ``MarketClarification`` model). PolySimulator does not mirror Gamma beyond
  markets, so the method is a ``NotSupportedOnPaper`` stub with py-sdk's
  signature on all four clients.
"""

from __future__ import annotations

import inspect

import httpx
import pytest

from polysim_polymarket import (
    AsyncPublicClient,
    AsyncSecureClient,
    MarketClarification,
    MarketClarificationState,
    NotSupportedOnPaper,
    PolyApiException,
    PublicClient,
    RequestRejectedError,
    SecureClient,
)

BASE_URL = "https://api.polysimulator.test"
API_KEY = "ps_live_0201"  # pragma: allowlist secret (dummy test key)
NOT_FOUND = {"detail": {"error": "ORDER_NOT_FOUND", "message": "Order not found: 999999"}}


def _fast(client):  # zero the floor pacing on the internal transport
    client._client._transport._floor_interval = 0.0
    return client


@pytest.fixture
def secure():
    c = _fast(SecureClient(host=BASE_URL, api_key=API_KEY))
    yield c
    c.close()


@pytest.fixture
async def asecure():
    c = _fast(AsyncSecureClient(host=BASE_URL, api_key=API_KEY))
    yield c
    await c.close()


# ── get_order: unknown id -> RequestRejectedError(status=404) ───────────────


@pytest.mark.parametrize(
    ("order_id", "status", "body"),
    [
        ("999999", 404, NOT_FOUND),  # unknown or another account's id
        ("0xabc123", 422, {"detail": [{"loc": ["path", "order_id"]}]}),  # not one of our ids
    ],
)
def test_get_order_unknown_id_raises_request_rejected_404(
    secure, respx_mock, order_id, status, body
):
    respx_mock.get(f"{BASE_URL}/v1/orders/{order_id}").mock(
        return_value=httpx.Response(status, json=body)
    )
    with pytest.raises(RequestRejectedError) as excinfo:
        secure.get_order(order_id=order_id)
    err = excinfo.value
    assert err.status == 404
    assert err.status_code == 404
    assert f"Order {order_id} not found" in str(err)
    assert isinstance(err, PolyApiException)  # the old except clause still catches it


@pytest.mark.parametrize(
    ("order_id", "status"), [("999999", 404), ("0xabc123", 422)]
)
async def test_async_get_order_unknown_id_raises_request_rejected_404(
    asecure, respx_mock, order_id, status
):
    respx_mock.get(f"{BASE_URL}/v1/orders/{order_id}").mock(
        return_value=httpx.Response(status, json=NOT_FOUND)
    )
    with pytest.raises(RequestRejectedError) as excinfo:
        await asecure.get_order(order_id=order_id)
    assert excinfo.value.status == 404


def test_get_order_null_body_is_not_found(secure, respx_mock):
    """py-sdk 0.20.1's ``parse_open_order``: a ``null`` answer means not found."""
    respx_mock.get(f"{BASE_URL}/v1/orders/7").mock(
        return_value=httpx.Response(
            200, content=b"null", headers={"content-type": "application/json"}
        )
    )
    with pytest.raises(RequestRejectedError, match="Order 7 not found"):
        secure.get_order(order_id="7")


def test_get_order_other_errors_pass_through(secure, respx_mock):
    respx_mock.get(f"{BASE_URL}/v1/orders/7").mock(
        return_value=httpx.Response(403, json={"detail": {"error": "FORBIDDEN"}})
    )
    with pytest.raises(PolyApiException) as excinfo:
        secure.get_order(order_id="7")
    assert not isinstance(excinfo.value, RequestRejectedError)
    assert excinfo.value.status_code == 403


def test_get_order_not_found_matches_real_client():
    """The real 0.20.1 client raises the same message and status for ``null``."""
    pytest.importorskip("polymarket")
    from polymarket._internal.actions import account as real_account
    from polymarket.errors import RequestRejectedError as RealRequestRejectedError

    from polysim_polymarket.clients import _account

    if "order_id" not in inspect.signature(real_account.parse_open_order).parameters:
        pytest.skip("installed polymarket-client predates 0.20.1")
    with pytest.raises(RealRequestRejectedError) as real:
        real_account.parse_open_order(None, order_id="999999")
    with pytest.raises(RequestRejectedError) as mirror:
        _account.parse_open_order(None, order_id="999999")
    assert str(mirror.value).endswith(str(real.value))
    assert mirror.value.status == real.value.status == 404


# ── list_market_clarifications (Gamma, not mirrored) ────────────────────────


@pytest.mark.parametrize("cls", [PublicClient, SecureClient])
def test_list_market_clarifications_is_not_supported(cls):
    client = _fast(cls(host=BASE_URL, api_key=API_KEY))
    try:
        with pytest.raises(NotSupportedOnPaper) as excinfo:
            client.list_market_clarifications(market_ids=["1"], page_size=5)
        assert excinfo.value.method == "list_market_clarifications"
    finally:
        client.close()


@pytest.mark.parametrize("cls", [AsyncPublicClient, AsyncSecureClient])
async def test_async_list_market_clarifications_is_not_supported(cls):
    client = _fast(cls(host=BASE_URL, api_key=API_KEY))
    try:
        with pytest.raises(NotSupportedOnPaper):
            client.list_market_clarifications(event_ids="1")
    finally:
        await client.close()


@pytest.mark.parametrize(
    "name", ["PublicClient", "AsyncPublicClient", "SecureClient", "AsyncSecureClient"]
)
def test_list_market_clarifications_signature_matches_real_client(name):
    polymarket = pytest.importorskip("polymarket")
    real_cls = getattr(polymarket, name)
    if not hasattr(real_cls, "list_market_clarifications"):
        pytest.skip("installed polymarket-client predates 0.20.1")
    import polysim_polymarket

    real = inspect.signature(real_cls.list_market_clarifications).parameters
    mirror = inspect.signature(
        getattr(polysim_polymarket, name).list_market_clarifications
    ).parameters
    assert [(p.name, p.kind) for p in mirror.values()] == [
        (p.name, p.kind) for p in real.values()
    ]


def test_market_clarification_model_parses_gamma_row():
    row = {
        "id": 12,
        "marketId": 512345,
        "eventId": 9001,
        "questionId": "0xq",
        "content": "Resolves on the official tally.",
        "state": "success",
        "clearBook": False,
        "showInFrontend": True,
        "txHash": "0xtx",
        "createdAt": "2026-11-20T10:00:00Z",
    }
    item = MarketClarification.model_validate(row)
    assert item.id == 12
    assert item.market_id == "512345"  # numeric ids are normalised to str
    assert item.event_id == "9001"
    assert item.state is MarketClarificationState.SUCCESS
    assert item.clear_book is False
    assert item.created_at is not None and item.created_at.year == 2026


def test_market_clarification_fields_match_real_model():
    pytest.importorskip("polymarket")
    try:
        from polymarket import MarketClarification as Real
        from polymarket import MarketClarificationState as RealState
    except ImportError:
        pytest.skip("installed polymarket-client predates 0.20.1")
    assert set(MarketClarification.model_fields) == set(Real.model_fields)
    assert [s.value for s in MarketClarificationState] == [s.value for s in RealState]
