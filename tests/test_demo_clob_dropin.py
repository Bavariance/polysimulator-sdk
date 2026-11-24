"""``scripts/02_clob_dropin_demo.py`` must trade on an open market with a live book.

On production it took the first row of ``GET /v1/markets``, which was a
closed market, and every read and the demo order then failed with
``404 BOOK_UNAVAILABLE``. The demo now skips closed / inactive markets and,
when a candidate's book is unavailable or has nothing to buy, moves on to the
next one.

The script is run in-process against respx: no network, no key, no order.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import httpx
import pytest

BASE_URL = "https://api.polysimulator.test"
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "02_clob_dropin_demo.py"

CLOSED = {"condition_id": "0xclosed", "question": "Closed?", "active": True, "closed": True}
INACTIVE = {"condition_id": "0xinactive", "question": "Inactive?", "active": False}
NO_BOOK = {"condition_id": "0xnobook", "question": "No book?", "active": True, "closed": False}
EMPTY = {"condition_id": "0xempty", "question": "Empty?", "active": True, "closed": False}
LIVE = {"condition_id": "0xlive", "question": "Live?", "active": True, "closed": False}


def _load_demo():
    spec = importlib.util.spec_from_file_location("clob_dropin_demo", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _markets(request: httpx.Request) -> httpx.Response:
    # The first rows are the ones that broke the demo on prod.
    return httpx.Response(200, json=[CLOSED, INACTIVE, NO_BOOK, EMPTY, LIVE])


# A bare condition id reads GET /v1/markets/{id}/book?outcome=YES. It used to be
# sent to the token-native GET /v1/book?token_id=, which on prod 404s
# BOOK_UNAVAILABLE for EVERY condition id (2026-09-19), so the demo found no
# market at all; this mock had answered that route and hidden it.
BOOK_ROUTE = rf"{BASE_URL}/v1/markets/[^/]+/book"


def _book_market(request: httpx.Request) -> str:
    return request.url.path.split("/")[3]


def _book(request: httpx.Request) -> httpx.Response:
    assert request.url.params.get("outcome") == "YES"
    token = _book_market(request)
    if token == NO_BOOK["condition_id"]:
        return httpx.Response(
            404,
            json={"error": "BOOK_UNAVAILABLE", "message": "Order book unavailable for this token"},
            headers={"X-Polysim-Code": "BOOK_UNAVAILABLE"},
        )
    if token == EMPTY["condition_id"]:
        return httpx.Response(200, json={"market": token, "bids": [], "asks": []})
    if token == LIVE["condition_id"]:
        return httpx.Response(
            200,
            json={
                "market": token,
                "bids": [{"price": "0.40", "size": "100"}],
                "asks": [{"price": "0.42", "size": "100"}],
            },
        )
    raise AssertionError(f"the demo read the book of a market it should have skipped: {token}")


@pytest.fixture
def demo_env(monkeypatch):
    monkeypatch.setenv("POLYSIM_API_KEY", "ps_live_testkey")
    monkeypatch.setenv("POLYSIM_BASE_URL", BASE_URL)


def test_demo_trades_on_the_first_open_market_with_a_live_book(demo_env, respx_mock):
    respx_mock.get(f"{BASE_URL}/v1/health/live").mock(
        return_value=httpx.Response(200, json={"status": "ok"})
    )
    respx_mock.get(f"{BASE_URL}/v1/markets").mock(side_effect=_markets)
    book = respx_mock.get(url__regex=BOOK_ROUTE).mock(side_effect=_book)
    order = respx_mock.post(f"{BASE_URL}/v1/orders").mock(
        return_value=httpx.Response(
            200, json={"status": "FILLED", "price": "0.42", "quantity": "11.9", "fee": "0.01"}
        )
    )

    assert _load_demo().main() == 0

    booked = [_book_market(c.request) for c in book.calls]
    assert CLOSED["condition_id"] not in booked, "a closed market must not be tried"
    assert INACTIVE["condition_id"] not in booked, "an inactive market must not be tried"
    assert order.call_count == 1
    assert json.loads(order.calls.last.request.read())["market_id"] == LIVE["condition_id"]


def test_demo_exits_non_zero_when_no_market_has_a_live_book(demo_env, respx_mock):
    respx_mock.get(f"{BASE_URL}/v1/health/live").mock(
        return_value=httpx.Response(200, json={"status": "ok"})
    )
    respx_mock.get(f"{BASE_URL}/v1/markets").mock(
        return_value=httpx.Response(200, json=[CLOSED, NO_BOOK])
    )
    respx_mock.get(url__regex=BOOK_ROUTE).mock(side_effect=_book)

    # No POST /v1/orders route: respx fails the test if the demo still orders.
    assert _load_demo().main() == 1
