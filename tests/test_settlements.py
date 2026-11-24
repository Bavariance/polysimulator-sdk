"""Settlement history: ``settlements()``, its cursor iterator and the CSV export."""

from __future__ import annotations

import httpx
import respx

from polysim_sdk.pagination import aiter_settlements, iter_settlements

BASE_URL = "https://api.polysimulator.test"


def test_settlements_sends_filters_under_wire_names(client, respx_mock):
    route = respx_mock.get(f"{BASE_URL}/v1/account/settlements").mock(
        return_value=httpx.Response(200, json={"data": [{"position_id": 9}], "next_cursor": ""})
    )
    page = client.settlements(
        limit=50, cursor="120", wallet_id="all", market_id="c1", from_="2026-09-01", to="2026-09-19"
    )
    assert page == {"data": [{"position_id": 9}], "next_cursor": ""}
    assert dict(route.calls.last.request.url.params) == {
        "limit": "50",
        "cursor": "120",
        "wallet_id": "all",
        "market_id": "c1",
        "from": "2026-09-01",
        "to": "2026-09-19",
    }


def test_settlements_defaults_send_only_limit(client, respx_mock):
    route = respx_mock.get(f"{BASE_URL}/v1/account/settlements").mock(
        return_value=httpx.Response(200, json={"data": [], "next_cursor": ""})
    )
    client.settlements()
    assert dict(route.calls.last.request.url.params) == {"limit": "100"}


def test_iter_settlements_follows_next_cursor_until_empty(client, respx_mock):
    pages = {
        None: {"data": [{"position_id": 3}, {"position_id": 2}], "next_cursor": "2"},
        "2": {"data": [{"position_id": 1}], "next_cursor": ""},
    }

    def responder(request):
        return httpx.Response(200, json=pages[dict(request.url.params).get("cursor")])

    route = respx_mock.get(f"{BASE_URL}/v1/account/settlements").mock(side_effect=responder)
    rows = list(iter_settlements(client, page_size=2, wallet_id="all"))
    assert [r["position_id"] for r in rows] == [3, 2, 1]
    assert route.call_count == 2
    assert dict(route.calls[0].request.url.params) == {"limit": "2", "wallet_id": "all"}


def test_iter_settlements_stops_on_a_cursor_that_does_not_move(client, respx_mock):
    route = respx_mock.get(f"{BASE_URL}/v1/account/settlements").mock(
        return_value=httpx.Response(200, json={"data": [{"position_id": 5}], "next_cursor": "5"})
    )
    rows = list(iter_settlements(client))
    # First page (no cursor) -> "5"; second page (cursor "5") -> "5" again: stop.
    assert route.call_count == 2
    assert len(rows) == 2


def test_export_settlements_csv_returns_raw_text(client, respx_mock):
    csv = "position_id,settled_at\r\n9,2026-09-19T10:00:00+00:00\r\n"
    route = respx_mock.get(f"{BASE_URL}/v1/export/settlements.csv").mock(
        return_value=httpx.Response(200, text=csv)
    )
    assert client.export_settlements_csv(wallet_id=7, from_="2026-09-01", market_id="c1") == csv
    assert dict(route.calls.last.request.url.params) == {
        "wallet_id": "7",
        "from": "2026-09-01",
        "market_id": "c1",
    }


@respx.mock
async def test_async_settlements_and_iterator(aclient):
    pages = {
        None: {"data": [{"position_id": 2}], "next_cursor": "2"},
        "2": {"data": [{"position_id": 1}], "next_cursor": ""},
    }
    route = respx.get(f"{BASE_URL}/v1/account/settlements").mock(
        side_effect=lambda request: httpx.Response(
            200, json=pages[dict(request.url.params).get("cursor")]
        )
    )
    rows = [r async for r in aiter_settlements(aclient, page_size=1)]
    assert [r["position_id"] for r in rows] == [2, 1]
    assert route.call_count == 2


@respx.mock
async def test_async_export_settlements_csv(aclient):
    route = respx.get(f"{BASE_URL}/v1/export/settlements.csv").mock(
        return_value=httpx.Response(200, text="x\r\n")
    )
    assert await aclient.export_settlements_csv(to="2026-09-19") == "x\r\n"
    assert dict(route.calls.last.request.url.params) == {"to": "2026-09-19"}
