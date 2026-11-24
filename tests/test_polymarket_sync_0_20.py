"""Behaviour of the polymarket-client 0.10-0.20 surface the 0.8.0 sync added.

All respx-mocked (no network). Where py-sdk validates input before any
request, the mirror's ``UserInputError`` text is compared with the real
``polymarket-client`` (installed at the pin) byte for byte.

Covers ``list_price_history`` (+ the deprecated ``get_price_history`` alias),
the 0.14 ``list_markets`` filters, ``send_order_heartbeat``, the 0.14
``sponsored`` keyword on ``get_total_earnings_for_user_for_day`` and the
``NotSupportedOnPaper`` error.
"""

from __future__ import annotations

import warnings
from datetime import datetime, timezone
from decimal import Decimal

import httpx
import pytest

from polysim_polymarket import (
    AsyncPublicClient,
    AsyncSecureClient,
    NotSupportedOnPaper,
    OrderHeartbeat,
    OrderHeartbeatMismatchError,
    PolyApiException,
    PolyException,
    PublicClient,
    SecureClient,
    UnexpectedResponseError,
    UserInputError,
)

BASE_URL = "https://api.polysimulator.test"
API_KEY = "ps_live_test"
TOKEN = "71321045679252212594626385532706912750332728571942532289631379312455583992563"
HISTORY = {
    "history": [
        {"t": 1763500000, "p": 0.41},
        {"t": 1763500300, "p": 0.42},
        {"t": 1763500600, "p": 0.43},
        {"t": 1763500900, "p": 0.44},
        {"t": 1763501200, "p": 0.45},
    ]
}
NOW = int(datetime.now(timezone.utc).timestamp())


def _fast(client):  # zero the floor pacing on the internal transport
    client._client._transport._floor_interval = 0.0
    return client


@pytest.fixture
def public():
    c = _fast(PublicClient(host=BASE_URL, api_key=API_KEY))
    yield c
    c.close()


@pytest.fixture
def secure():
    c = _fast(SecureClient(host=BASE_URL, api_key=API_KEY))
    yield c
    c.close()


# ── list_price_history: validation parity with the real client ──────────────

_BAD_PRICE_HISTORY = [
    {"asset_id": TOKEN, "interval": "2h"},
    {"asset_id": "", "interval": "1d"},
    {"asset_id": 7, "interval": "1d"},
    {"asset_id": TOKEN},
    {"asset_id": TOKEN, "interval": "1d", "start": NOW - 60},
    {"asset_id": TOKEN, "interval": "1d", "end": NOW},
    {"asset_id": TOKEN, "start": datetime(2026, 11, 1)},
    {"asset_id": TOKEN, "start": -5},
    {"asset_id": TOKEN, "start": NOW - 16 * 86400},
    {"asset_id": TOKEN, "start": NOW - 60, "end": NOW - 120},
    {"asset_id": TOKEN, "as_of": NOW - 60, "page_size": 5},
    {"asset_id": TOKEN, "interval": "max", "bucket_seconds": 300},
    {"asset_id": TOKEN, "interval": "1d", "bucket_seconds": 59},
    {"asset_id": TOKEN, "interval": "1d", "page_size": 0},
    {"asset_id": TOKEN, "interval": "1d", "page_size": 10001},
]


@pytest.mark.parametrize("kwargs", _BAD_PRICE_HISTORY)
def test_list_price_history_rejects_like_pysdk(public, respx_mock, kwargs):
    polymarket = pytest.importorskip("polymarket")
    real = polymarket.PublicClient()
    try:
        with pytest.raises(Exception) as real_exc:
            real.list_price_history(**kwargs)
    finally:
        real.close()
    route = respx_mock.get(f"{BASE_URL}/v1/prices-history")
    with pytest.raises(UserInputError) as mirror_exc:
        public.list_price_history(**kwargs)
    assert type(real_exc.value).__name__ == "UserInputError"
    assert str(mirror_exc.value) == str(real_exc.value)
    assert not route.called


def test_list_price_history_maps_interval_and_points(public, respx_mock):
    route = respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(
        return_value=httpx.Response(200, json=HISTORY)
    )
    page = public.list_price_history(asset_id=TOKEN, interval="1d").first_page()
    params = dict(route.calls[0].request.url.params)
    assert params == {"market": TOKEN, "format": "pm", "interval": "1d"}
    assert len(page.items) == 5 and not page.has_more
    first = page.items[0]
    assert first.timestamp == datetime.fromtimestamp(1763500000, tz=timezone.utc)
    assert first.price == Decimal("0.41")
    # No served-width header (an older API) and no bucket asked for: PM's
    # one-minute default, never a width guessed from the point spacing.
    assert first.resolution_seconds == 60


def test_list_price_history_window_and_bucket(public, respx_mock):
    route = respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(
        return_value=httpx.Response(200, json=HISTORY)
    )
    start = datetime.fromtimestamp(HISTORY["history"][0]["t"], timezone.utc)
    end = int(start.timestamp()) + 86400
    items = list(
        public.list_price_history(
            asset_id=TOKEN, start=start, end=end, bucket_seconds=600
        ).iter_items()
    )
    params = dict(route.calls[0].request.url.params)
    assert params["startTs"] == str(int(start.timestamp()))
    assert params["endTs"] == str(end)
    assert params["fidelity"] == "10"
    assert "interval" not in params
    # No served-width header: the 600 s asked for, not HISTORY's 300 s spacing.
    assert {p.resolution_seconds for p in items} == {600}


def test_list_price_history_reports_coarser_served_resolution(public, respx_mock):
    # Asked for 60 s buckets; the server floored to 30-minute buckets and one
    # bucket was empty. The points report the served 1800 s, not 60 s.
    served = {"history": [{"t": 1763500000 + k * 1800, "p": 0.5} for k in (0, 1, 3, 4)]}
    respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(
        return_value=httpx.Response(
            200, json=served, headers={"X-Polysim-History-Resolution-Seconds": "1800"}
        )
    )
    items = list(
        public.list_price_history(asset_id=TOKEN, interval="1d", bucket_seconds=60).iter_items()
    )
    assert {p.resolution_seconds for p in items} == {1800}


def test_list_price_history_single_point_keeps_requested_resolution(public, respx_mock):
    respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(
        return_value=httpx.Response(200, json={"history": [{"t": 1763500000, "p": 0.5}]})
    )
    pag = public.list_price_history(asset_id=TOKEN, interval="1d", bucket_seconds=600)
    assert [p.resolution_seconds for p in pag.iter_items()] == [600]


def test_list_price_history_pages_locally_with_one_request(public, respx_mock):
    route = respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(
        return_value=httpx.Response(200, json=HISTORY)
    )
    pag = public.list_price_history(asset_id=TOKEN, interval="1h", page_size=2)
    pages = [pag.first_page()]
    while pages[-1].has_more:
        pages.append(pag.from_cursor(pages[-1].next_cursor).first_page())
    assert [len(p.items) for p in pages] == [2, 2, 1]
    assert [p.price for page in pages for p in page.items] == [
        Decimal(x) for x in ("0.41", "0.42", "0.43", "0.44", "0.45")
    ]
    assert len(list(pag.iter_items())) == 5
    assert route.call_count == 1


def _shifted(history, by):
    """The same rolling window ``by`` buckets later: oldest points gone, new ones appended."""
    points = history["history"]
    step = points[1]["t"] - points[0]["t"]
    tail = [{"t": points[-1]["t"] + step * (i + 1), "p": 0.5} for i in range(by)]
    return {"history": points[by:] + tail}


def test_list_price_history_cursor_resumes_after_the_last_point_served(public, respx_mock):
    """A rolling window re-fetched later must not skip or repeat points at the cursor."""
    route = respx_mock.get(f"{BASE_URL}/v1/prices-history")
    route.side_effect = [
        httpx.Response(200, json=HISTORY),
        httpx.Response(200, json=_shifted(HISTORY, 1)),
    ]
    first = public.list_price_history(asset_id=TOKEN, interval="1h", page_size=2).first_page()
    assert [p.price for p in first.items] == [Decimal("0.41"), Decimal("0.42")]
    later = public.list_price_history(asset_id=TOKEN, interval="1h", page_size=2)
    resumed = later.from_cursor(first.next_cursor).first_page()
    assert [p.price for p in resumed.items] == [Decimal("0.43"), Decimal("0.44")]


def test_list_price_history_cursor_keeps_its_page_size(public, respx_mock):
    """py-sdk: resuming a cursor uses the page size stored by that cursor."""
    respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(
        return_value=httpx.Response(200, json=HISTORY)
    )
    first = public.list_price_history(asset_id=TOKEN, interval="1h", page_size=2).first_page()
    other = public.list_price_history(asset_id=TOKEN, interval="1h", page_size=4)
    assert len(other.from_cursor(first.next_cursor).first_page().items) == 2


@pytest.mark.parametrize(
    "other",
    [
        {"asset_id": TOKEN[:-1] + "9", "interval": "1h"},
        {"asset_id": TOKEN, "interval": "1d"},
        {"asset_id": TOKEN, "interval": "1h", "bucket_seconds": 600},
    ],
)
def test_list_price_history_rejects_a_cursor_from_another_query(public, respx_mock, other):
    respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(
        return_value=httpx.Response(200, json=HISTORY)
    )
    first = public.list_price_history(asset_id=TOKEN, interval="1h", page_size=2).first_page()
    pag = public.list_price_history(**other)
    with pytest.raises(UserInputError):
        pag.from_cursor(first.next_cursor).first_page()


@pytest.mark.parametrize("cursor", ["MTA=", "not-a-cursor", "eyJ4IjogMX0="])
def test_list_price_history_rejects_a_malformed_cursor(public, respx_mock, cursor):
    respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(
        return_value=httpx.Response(200, json=HISTORY)
    )
    pag = public.list_price_history(asset_id=TOKEN, interval="1h")
    with pytest.raises(UserInputError):
        pag.from_cursor(cursor).first_page()


async def test_async_list_price_history_cursor_is_bound_to_its_query(respx_mock):
    route = respx_mock.get(f"{BASE_URL}/v1/prices-history")
    route.side_effect = [
        httpx.Response(200, json=HISTORY),
        httpx.Response(200, json=_shifted(HISTORY, 1)),
        httpx.Response(200, json=HISTORY),
    ]
    client = _fast(AsyncPublicClient(host=BASE_URL, api_key=API_KEY))
    try:
        pag = client.list_price_history(asset_id=TOKEN, interval="1h", page_size=2)
        first = await pag.first_page()
        later = client.list_price_history(asset_id=TOKEN, interval="1h", page_size=2)
        resumed = await later.from_cursor(first.next_cursor).first_page()
        assert [p.price for p in resumed.items] == [Decimal("0.43"), Decimal("0.44")]
        other = client.list_price_history(asset_id=TOKEN, interval="1d")
        with pytest.raises(UserInputError):
            await other.from_cursor(first.next_cursor).first_page()
    finally:
        await client.close()


@pytest.mark.parametrize(
    ("kwargs", "method"),
    [
        ({"as_of": NOW - 60}, "list_price_history(as_of=...)"),
        ({"interval": "1d", "bucket_seconds": 90}, "list_price_history(bucket_seconds=90)"),
    ],
)
def test_list_price_history_unservable_options_raise(public, respx_mock, kwargs, method):
    route = respx_mock.get(f"{BASE_URL}/v1/prices-history")
    with pytest.raises(NotSupportedOnPaper) as exc:
        public.list_price_history(asset_id=TOKEN, **kwargs)
    assert exc.value.method == method
    assert not route.called


async def test_async_list_price_history(respx_mock):
    respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(
        return_value=httpx.Response(200, json=HISTORY)
    )
    client = _fast(AsyncPublicClient(host=BASE_URL, api_key=API_KEY))
    try:
        pag = client.list_price_history(asset_id=TOKEN, interval="6h", page_size=3)
        items = [p async for p in pag.iter_items()]
    finally:
        await client.close()
    expected = [Decimal(x) for x in ("0.41", "0.42", "0.43", "0.44", "0.45")]
    assert [p.price for p in items] == expected


def test_secure_list_price_history_delegates(secure, respx_mock):
    respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(
        return_value=httpx.Response(200, json=HISTORY)
    )
    assert len(secure.list_price_history(asset_id=TOKEN, interval="1w").first_page().items) == 5


# ── get_price_history: deprecated alias for one minor version ───────────────


def test_get_price_history_still_works_and_warns(public, respx_mock):
    route = respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(
        return_value=httpx.Response(200, json=HISTORY)
    )
    with pytest.warns(DeprecationWarning, match="list_price_history"):
        out = public.get_price_history(token_id=TOKEN, start_ts=1, fidelity=5)
    assert isinstance(out, tuple) and len(out) == 5
    assert (out[0].t, out[0].p) == (1763500000, 0.41)  # 0.9 attribute names
    assert out[0].resolution_seconds == 300
    assert dict(route.calls[0].request.url.params)["startTs"] == "1"


async def test_async_secure_get_price_history_warns(respx_mock):
    respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(
        return_value=httpx.Response(200, json=HISTORY)
    )
    client = _fast(AsyncSecureClient(host=BASE_URL, api_key=API_KEY))
    try:
        with pytest.warns(DeprecationWarning):
            out = await client.get_price_history(asset_id=TOKEN)
    finally:
        await client.close()
    assert len(out) == 5


# ── list_markets: the 0.14 filters PolySimulator cannot apply ───────────────


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("onchain_event_ids", "1"),
        ("request_ids", ["0xabc"]),
        ("resolution_status", "resolved"),
        ("version", "v2"),
    ],
)
def test_list_markets_unserved_filter_raises(secure, respx_mock, name, value):
    route = respx_mock.get(f"{BASE_URL}/v1/markets")
    with pytest.raises(NotSupportedOnPaper) as exc:
        secure.list_markets(**{name: value})
    assert exc.value.method == f"list_markets({name}=...)"
    assert not route.called


def test_list_markets_accepts_the_new_filters_as_none(public, respx_mock):
    respx_mock.get(f"{BASE_URL}/v1/markets").mock(return_value=httpx.Response(200, json=[]))
    page = public.list_markets(
        onchain_event_ids=None, request_ids=None, resolution_status=None, version=None
    ).first_page()
    assert page.items == ()


# ── send_order_heartbeat ─────────────────────────────────────────────────────


def test_send_order_heartbeat_chains_ids(secure, respx_mock):
    route = respx_mock.post(f"{BASE_URL}/v1/heartbeats").mock(
        side_effect=[
            httpx.Response(200, json={"heartbeat_id": "hb-1"}),
            httpx.Response(200, json={"heartbeat_id": "hb-2"}),
        ]
    )
    first = secure.send_order_heartbeat()
    second = secure.send_order_heartbeat(heartbeat_id=first.heartbeat_id)
    assert first == OrderHeartbeat(heartbeat_id="hb-1")
    assert second.heartbeat_id == "hb-2"
    import json

    bodies = [json.loads(call.request.content) for call in route.calls]
    assert bodies == [{"heartbeat_id": ""}, {"heartbeat_id": "hb-1"}]


async def test_async_send_order_heartbeat_mismatch(respx_mock):
    respx_mock.post(f"{BASE_URL}/v1/heartbeats").mock(
        return_value=httpx.Response(
            400, json={"error_msg": "Invalid Heartbeat ID", "heartbeat_id": "hb-expected"}
        )
    )
    client = _fast(AsyncSecureClient(host=BASE_URL, api_key=API_KEY))
    try:
        with pytest.raises(OrderHeartbeatMismatchError) as exc:
            await client.send_order_heartbeat(heartbeat_id="stale")
    finally:
        await client.close()
    assert exc.value.heartbeat_id == "hb-expected"
    assert isinstance(exc.value, PolyApiException)
    assert exc.value.status_code == 400


def test_send_order_heartbeat_other_errors_propagate(secure, respx_mock):
    respx_mock.post(f"{BASE_URL}/v1/heartbeats").mock(
        return_value=httpx.Response(
            422, json={"error": "VALIDATION_FAILED", "message": "heartbeat_id: too long"}
        )
    )
    with pytest.raises(PolyApiException) as exc:
        secure.send_order_heartbeat()
    assert not isinstance(exc.value, OrderHeartbeatMismatchError)
    assert exc.value.status_code == 422


def test_send_order_heartbeat_bad_response_shape(secure, respx_mock):
    respx_mock.post(f"{BASE_URL}/v1/heartbeats").mock(
        return_value=httpx.Response(200, json={"ok": True, "expires_at_ms": 1})
    )
    with pytest.raises(UnexpectedResponseError):
        secure.send_order_heartbeat()


def test_send_order_heartbeat_rejects_non_string_like_pysdk(secure, respx_mock):
    polymarket = pytest.importorskip("polymarket")
    from polymarket._internal.actions.order_heartbeats import (
        build_send_order_heartbeat_request,
    )

    with pytest.raises(Exception) as real_exc:
        build_send_order_heartbeat_request(heartbeat_id=None)  # type: ignore[arg-type]
    route = respx_mock.post(f"{BASE_URL}/v1/heartbeats")
    with pytest.raises(UserInputError) as mirror_exc:
        secure.send_order_heartbeat(heartbeat_id=None)  # type: ignore[arg-type]
    assert str(mirror_exc.value) == str(real_exc.value)
    assert not route.called
    assert polymarket.OrderHeartbeat.model_fields.keys() == OrderHeartbeat.model_fields.keys()


# ── rewards / errors ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("value", [1, 2.5, "3.25", Decimal("4")])
def test_total_user_earning_breakdown_accepts_numbers(value):
    """py-sdk 0.20 coerces every TotalUserEarning decimal with ``_coerce_decimalish``."""
    from polysim_polymarket.models import TotalUserEarning

    row = {
        "asset_address": "0xabc",
        "asset_rate": value,
        "earnings": value,
        "maker_address": "0xdef",
        "native_earnings": value,
        "sponsored_earnings": value,
    }
    mine = TotalUserEarning.model_validate(row)
    expected = Decimal(str(value))
    assert (mine.asset_rate, mine.earnings) == (expected, expected)
    assert (mine.native_earnings, mine.sponsored_earnings) == (expected, expected)
    rewards = pytest.importorskip("polymarket.models.clob.rewards")
    real = rewards.TotalUserEarning.model_validate({**row, "date": "2026-11-18T00:00:00Z"})
    assert (real.native_earnings, real.sponsored_earnings) == (expected, expected)


def test_total_user_earning_breakdown_rejects_bool():
    from pydantic import ValidationError

    from polysim_polymarket.models import TotalUserEarning

    with pytest.raises(ValidationError):
        TotalUserEarning.model_validate(
            {
                "asset_address": "0xabc",
                "asset_rate": "1",
                "earnings": "1",
                "maker_address": "0xdef",
                "native_earnings": True,
            }
        )


def test_total_earnings_accepts_sponsored(secure):
    assert secure.get_total_earnings_for_user_for_day(date="2026-11-18", sponsored=True) == ()


def test_not_supported_on_paper_is_catchable_three_ways(secure):
    with pytest.raises(NotSupportedOnPaper) as exc:
        secure.list_positions(user="0x" + "0" * 40)
    err = exc.value
    assert err.method == "list_positions"
    assert isinstance(err, NotImplementedError)
    assert isinstance(err, PolyException)
    assert "list_positions is not supported on PolySimulator paper trading" in str(err)


def test_wallet_wide_orders_are_not_supported(secure):
    for call in (
        lambda: secure.list_wallet_open_orders(),
        lambda: secure.cancel_wallet_orders(order_ids=["1"]),
        lambda: secure.cancel_all_wallet_orders(),
    ):
        with pytest.raises(NotSupportedOnPaper, match="Deposit Wallet"):
            call()


def test_no_warning_on_import_and_new_names():
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        from polysim_polymarket import (  # noqa: F401
            BuilderStanding,
            BuilderVolumeInterval,
            BuilderVolumePoint,
            LeaderboardWindow,
        )


# ── Page.limit_reached (py-sdk 0.20.0 pagination depth flag) ────────────────


def test_page_fields_match_pysdk():
    import dataclasses

    RealPage = pytest.importorskip("polymarket.pagination").Page

    from polysim_polymarket.pagination import Page

    assert [f.name for f in dataclasses.fields(Page)] == [
        f.name for f in dataclasses.fields(RealPage)
    ]
    assert Page(items=(), has_more=False).limit_reached is False


def test_paginator_stops_after_limit_reached_page():
    from polysim_polymarket.pagination import Page, Paginator

    calls: list[str | None] = []

    def fetch(cursor):
        calls.append(cursor)
        return Page(items=(cursor,), has_more=True, next_cursor="c2", limit_reached=True)

    pages = list(Paginator(fetch))
    assert len(pages) == 1 and pages[0].limit_reached and pages[0].has_more
    assert calls == [None]


async def test_async_paginator_stops_after_limit_reached_page():
    from polysim_polymarket.pagination import AsyncPaginator, Page

    calls: list[str | None] = []

    async def fetch(cursor):
        calls.append(cursor)
        return Page(items=(1,), has_more=True, next_cursor="c2", limit_reached=True)

    items = [item async for item in AsyncPaginator(fetch).iter_items()]
    assert items == [1] and calls == [None]


def test_list_price_history_pages_report_no_depth_limit(public, respx_mock):
    respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(
        return_value=httpx.Response(200, json=HISTORY)
    )
    pag = public.list_price_history(asset_id=TOKEN, interval="1h", page_size=2)
    assert [p.limit_reached for p in pag] == [False, False, False]


def _long_history(n, start=1763000000, step=60):
    return {"history": [{"t": start + i * step, "p": 0.5} for i in range(n)]}


def test_list_price_history_capped_interval_history_is_not_reported_complete(
    public, respx_mock
):
    """The API evenly samples an interval-only history down to 720 points.

    A series that reaches the cap may have been downsampled, so its last page
    says completeness is unknown (``limit_reached``) instead of claiming it all.
    """
    respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(
        return_value=httpx.Response(200, json=_long_history(720))
    )
    pages = list(public.list_price_history(asset_id=TOKEN, interval="1w", page_size=500))
    assert [len(p.items) for p in pages] == [500, 220]
    assert [p.limit_reached for p in pages] == [False, True]
    assert pages[-1].has_more is False


def test_list_price_history_explicit_window_is_never_downsampled(public, respx_mock):
    respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(
        return_value=httpx.Response(200, json=_long_history(720, start=NOW - 86400))
    )
    pag = public.list_price_history(asset_id=TOKEN, start=NOW - 86400)
    assert [p.limit_reached for p in pag] == [False]


async def test_async_list_price_history_capped_interval_history_is_not_complete(respx_mock):
    respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(
        return_value=httpx.Response(200, json=_long_history(800))
    )
    client = _fast(AsyncPublicClient(host=BASE_URL, api_key=API_KEY))
    try:
        pages = [p async for p in client.list_price_history(asset_id=TOKEN, interval="max")]
    finally:
        await client.close()
    assert [p.limit_reached for p in pages] == [True]


# ── list_price_history: server history headers, cursor checks, paging cost ──


def test_list_price_history_validates_the_cursor_before_fetching(public, respx_mock):
    route = respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(
        return_value=httpx.Response(200, json=HISTORY)
    )
    with pytest.raises(UserInputError):
        public.list_price_history(asset_id=TOKEN, interval="1h").from_cursor(
            "not-a-cursor"
        ).first_page()
    assert not route.called


# ── a bounded window wider than one request may span (PR #9113 review, P2) ──

DAY = 86400


def _window_route(respx_mock):
    """Serve each requested window with one point per day inside it; the
    point at ``endTs`` (upstream's terminal row) is outside the half-open
    window and is the next window's ``startTs`` point."""

    def _respond(request):
        params = dict(request.url.params)
        lo, hi = int(params["startTs"]), int(params["endTs"])
        assert hi - lo <= 7 * DAY, "a single request must not exceed 7 days"
        return httpx.Response(
            200, json={"history": [{"t": t, "p": 0.5} for t in range(lo, hi + 1, DAY)]}
        )

    return respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(side_effect=_respond)


def test_list_price_history_serves_a_fifteen_day_window_in_chunks(public, respx_mock):
    route = _window_route(respx_mock)
    start = (NOW - 20 * DAY) // DAY * DAY
    end = start + 15 * DAY
    items = list(public.list_price_history(asset_id=TOKEN, start=start, end=end).iter_items())
    windows = [
        (int(c.request.url.params["startTs"]), int(c.request.url.params["endTs"]))
        for c in route.calls
    ]
    assert windows == [
        (start, start + 7 * DAY),
        (start + 7 * DAY, start + 14 * DAY),
        (start + 14 * DAY, end),
    ]
    stamps = [int(p.timestamp.timestamp()) for p in items]
    # Oldest first, boundaries not repeated, ``end`` exclusive (py-sdk: "end exclusive").
    assert stamps == list(range(start, end, DAY))


def test_list_price_history_window_within_one_request_is_not_split(public, respx_mock):
    route = _window_route(respx_mock)
    start = (NOW - 20 * DAY) // DAY * DAY
    list(public.list_price_history(asset_id=TOKEN, start=start, end=start + 7 * DAY).iter_items())
    assert route.call_count == 1


async def test_async_list_price_history_serves_a_fifteen_day_window_in_chunks(respx_mock):
    route = _window_route(respx_mock)
    start = (NOW - 20 * DAY) // DAY * DAY
    end = start + 15 * DAY
    client = _fast(AsyncPublicClient(host=BASE_URL, api_key=API_KEY))
    try:
        pag = client.list_price_history(asset_id=TOKEN, start=start, end=end, page_size=4)
        first = await pag.first_page()
        rest = await pag.from_cursor(first.next_cursor).first_page()
    finally:
        await client.close()
    assert route.call_count == 3  # fetched once, in three chunks; the cursor page reuses it
    stamps = [int(p.timestamp.timestamp()) for p in (*first.items, *rest.items)]
    assert stamps == list(range(start, start + 8 * DAY, DAY))


def _live_tail_route(respx_mock, *, step: int):
    """Serve each window's in-range points, then append a live point at NOW.

    The money check on PR #9113 (Nov 4-18, five-minute buckets): the first
    seven-day response ended with the live price, two days past its
    ``endTs``. Merging used it as the cutoff and dropped the whole second
    chunk."""

    def _respond(request):
        params = dict(request.url.params)
        lo, hi = int(params["startTs"]), int(params["endTs"])
        history = [{"t": t, "p": 0.21} for t in range(lo, hi + 1, step)]
        history.append({"t": NOW, "p": 0.2085})
        return httpx.Response(200, json={"history": history})

    return respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(side_effect=_respond)


def test_list_price_history_drops_points_outside_each_chunk_window(public, respx_mock):
    step = 300
    start = (NOW - 17 * DAY) // DAY * DAY
    end = start + 14 * DAY
    route = _live_tail_route(respx_mock, step=step)
    items = list(public.list_price_history(asset_id=TOKEN, start=start, end=end).iter_items())
    assert route.call_count == 2
    stamps = [int(p.timestamp.timestamp()) for p in items]
    assert stamps == list(range(start, end, step))  # 4,032 points, none at or past end


async def test_async_list_price_history_drops_points_outside_each_chunk_window(respx_mock):
    step = 300
    start = (NOW - 17 * DAY) // DAY * DAY
    end = start + 14 * DAY
    _live_tail_route(respx_mock, step=step)
    client = _fast(AsyncPublicClient(host=BASE_URL, api_key=API_KEY))
    try:
        page = await client.list_price_history(asset_id=TOKEN, start=start, end=end).first_page()
    finally:
        await client.close()
    stamps = [int(p.timestamp.timestamp()) for p in page.items]
    assert stamps == list(range(start, end, step))


def test_list_price_history_drops_points_outside_a_single_request_window(public, respx_mock):
    start = (NOW - 17 * DAY) // DAY * DAY
    end = start + 3 * DAY
    _live_tail_route(respx_mock, step=DAY)
    items = list(public.list_price_history(asset_id=TOKEN, start=start, end=end).iter_items())
    assert [int(p.timestamp.timestamp()) for p in items] == list(range(start, end, DAY))


def _forged_cursor(public, after_json: str, *, suffix: str = "") -> str:
    """A cursor for the ``interval="1h"`` query with ``t`` set to raw JSON."""
    import base64

    from polysim_polymarket.clients import _common

    key = _common.price_history_query_key({"market": TOKEN, "format": "pm", "interval": "1h"})
    body = f'{{"q":"{key}","t":{after_json},"n":1,"s":2}}'
    return base64.urlsafe_b64encode(body.encode()).decode() + suffix


@pytest.mark.parametrize(
    ("after_json", "suffix"),
    [
        ("NaN", ""),
        ("Infinity", ""),
        ("-Infinity", ""),
        ("1e400", ""),
        ("-5", ""),
        ("0", ""),
        ("253402300800", ""),  # past 9999-12-31
        ("1763500300", "!!"),  # junk the lenient decoder would drop
    ],
)
def test_list_price_history_rejects_a_forged_cursor_before_fetching(
    public, respx_mock, after_json, suffix
):
    """PR #9113 review (P3): a cursor whose last point is not a real epoch
    second, or that carries characters outside the URL-safe alphabet, is
    refused before the history is fetched."""
    route = respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(
        return_value=httpx.Response(200, json=HISTORY)
    )
    cursor = _forged_cursor(public, after_json, suffix=suffix)
    with pytest.raises(UserInputError, match="Invalid price history cursor"):
        public.list_price_history(asset_id=TOKEN, interval="1h").from_cursor(cursor).first_page()
    assert not route.called


def test_list_price_history_accepts_a_wellformed_forged_cursor(public, respx_mock):
    """The forging helper itself yields a usable cursor (the cases above are not vacuous)."""
    respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(
        return_value=httpx.Response(200, json=HISTORY)
    )
    page = public.list_price_history(asset_id=TOKEN, interval="1h").from_cursor(
        _forged_cursor(public, "1763500300")
    ).first_page()
    assert [p.price for p in page.items] == [Decimal("0.43"), Decimal("0.44")]


async def test_async_list_price_history_validates_the_cursor_before_fetching(respx_mock):
    route = respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(
        return_value=httpx.Response(200, json=HISTORY)
    )
    client = _fast(AsyncPublicClient(host=BASE_URL, api_key=API_KEY))
    try:
        first = await client.list_price_history(
            asset_id=TOKEN, interval="1h", page_size=2
        ).first_page()
        calls = route.call_count
        other = client.list_price_history(asset_id=TOKEN, interval="1d")
        with pytest.raises(UserInputError):
            await other.from_cursor(first.next_cursor).first_page()
    finally:
        await client.close()
    assert route.call_count == calls


def test_list_price_history_cursor_whose_window_moved_past_it_is_refused(public, respx_mock):
    """Resuming after the rolling window dropped the cursor's point would skip points."""
    route = respx_mock.get(f"{BASE_URL}/v1/prices-history")
    route.side_effect = [
        httpx.Response(200, json=HISTORY),
        httpx.Response(200, json=_shifted(HISTORY, 3)),
    ]
    first = public.list_price_history(asset_id=TOKEN, interval="1h", page_size=2).first_page()
    later = public.list_price_history(asset_id=TOKEN, interval="1h", page_size=2)
    with pytest.raises(UserInputError, match="expired"):
        later.from_cursor(first.next_cursor).first_page()


def test_list_price_history_cursor_resumes_when_the_window_starts_at_the_next_bucket(
    public, respx_mock
):
    """No bucket fits between the cursor's point and a window starting one bucket later."""
    route = respx_mock.get(f"{BASE_URL}/v1/prices-history")
    width = {"X-Polysim-History-Resolution-Seconds": "300"}  # HISTORY's 300 s buckets
    route.side_effect = [
        httpx.Response(200, json=HISTORY, headers=width),
        httpx.Response(200, json=_shifted(HISTORY, 2), headers=width),
    ]
    first = public.list_price_history(asset_id=TOKEN, interval="1h", page_size=2).first_page()
    later = public.list_price_history(asset_id=TOKEN, interval="1h", page_size=2)
    resumed = later.from_cursor(first.next_cursor).first_page()
    assert [p.price for p in resumed.items] == [Decimal("0.43"), Decimal("0.44")]


def test_list_price_history_pages_without_rescanning_the_prefix(
    public, respx_mock, monkeypatch
):
    from polysim_polymarket.clients import _common

    respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(
        return_value=httpx.Response(200, json=_long_history(4000, start=NOW - 86400))
    )
    calls = [0]
    seconds = _common._point_seconds

    def counted(point):
        calls[0] += 1
        return seconds(point)

    monkeypatch.setattr(_common, "_point_seconds", counted)
    pag = public.list_price_history(asset_id=TOKEN, start=NOW - 86400, page_size=10)
    page = pag.first_page()
    pages = 1
    while page.has_more:
        page = pag.from_cursor(page.next_cursor).first_page()
        pages += 1
    assert pages == 400
    # Two bisections per resumed page (~2 * log2(4000) ≈ 24), not a prefix scan.
    assert calls[0] <= pages * 30


# The money check's window (PR #9113): three hours of PM CLOB points at
# irregular timestamps, 31 s apart at the closest, asked for without a bucket.
# polymarket-client 0.20.1 reads Data API v2, which serves that window at
# 60 s buckets. The smallest gap (31 s) is not the width.
_IRREGULAR_START = 1763500000
_IRREGULAR = {
    "history": [
        {"t": _IRREGULAR_START + k * 60 + (29 if k % 2 else 0), "p": 0.1 + k / 10000}
        for k in range(180)
    ]
}


@pytest.mark.parametrize(
    "headers",
    [
        {},  # CLOB path: no fidelity was sent, so the API reports no width
        {"X-Polysim-History-Resolution-Seconds": "60"},  # Data API fallback path
    ],
)
@pytest.mark.parametrize("bucket", [None, 60])
async def test_list_price_history_never_infers_width_from_irregular_gaps(
    public, respx_mock, headers, bucket
):
    stamps = [point["t"] for point in _IRREGULAR["history"]]
    gaps = [b - a for a, b in zip(stamps, stamps[1:], strict=False)]
    assert min(gaps) == 31
    respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(
        return_value=httpx.Response(200, json=_IRREGULAR, headers=headers)
    )
    kwargs = {"start": _IRREGULAR_START, "end": _IRREGULAR_START + 3 * 3600}
    if bucket is not None:
        kwargs["bucket_seconds"] = bucket
    items = list(public.list_price_history(asset_id=TOKEN, **kwargs).iter_items())
    assert len(items) == 180
    assert {p.resolution_seconds for p in items} == {60}
    client = _fast(AsyncPublicClient(host=BASE_URL, api_key=API_KEY))
    try:
        pag = client.list_price_history(asset_id=TOKEN, **kwargs)
        async_items = [p async for p in pag.iter_items()]
    finally:
        await client.close()
    assert {p.resolution_seconds for p in async_items} == {60}


# The same window through the Data API fallback: 60 s bucket rows plus v2's
# terminal exact tick, which polymarket-client 0.20.1 reports at width 0.
_TERMINAL = _IRREGULAR_START + 179 * 60 + 31
_FALLBACK = {
    "history": [{"t": _IRREGULAR_START + k * 60, "p": 0.1} for k in range(180)]
    + [{"t": _TERMINAL, "p": 0.11}]
}
_FALLBACK_HEADERS = {
    "X-Polysim-History-Resolution-Seconds": "60",
    "X-Polysim-History-Exact-Ticks": str(_TERMINAL),
}


async def test_list_price_history_fallback_keeps_exact_ticks_at_zero(public, respx_mock):
    respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(
        return_value=httpx.Response(200, json=_FALLBACK, headers=_FALLBACK_HEADERS)
    )
    kwargs = {"start": _IRREGULAR_START, "end": _IRREGULAR_START + 3 * 3600, "bucket_seconds": 60}
    expected = [60] * 180 + [0]
    items = list(public.list_price_history(asset_id=TOKEN, **kwargs).iter_items())
    assert [p.resolution_seconds for p in items] == expected
    client = _fast(AsyncPublicClient(host=BASE_URL, api_key=API_KEY))
    try:
        pag = client.list_price_history(asset_id=TOKEN, **kwargs)
        async_items = [p async for p in pag.iter_items()]
    finally:
        await client.close()
    assert [p.resolution_seconds for p in async_items] == expected


def test_list_price_history_uses_the_served_bucket_width_header(public, respx_mock):
    # Hourly buckets plus a live point 10 s after the last: the gap is not the width.
    served = {
        "history": [
            {"t": 1763496400, "p": 0.40},
            {"t": 1763500000, "p": 0.41},
            {"t": 1763500010, "p": 0.42},
        ]
    }
    respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(
        return_value=httpx.Response(
            200, json=served, headers={"X-Polysim-History-Resolution-Seconds": "3600"}
        )
    )
    items = list(public.list_price_history(asset_id=TOKEN, interval="1d").iter_items())
    assert {p.resolution_seconds for p in items} == {3600}


@pytest.mark.parametrize(
    ("n", "header", "expected"),
    [
        (720, "false", False),  # reached the cap but the API says it served every point
        (300, "true", True),  # under the cap but the API says it sampled
        (720, None, True),  # older API: the cap heuristic
    ],
)
def test_list_price_history_uses_the_servers_sampling_signal(
    public, respx_mock, n, header, expected
):
    headers = {} if header is None else {"X-Polysim-History-Sampled": header}
    respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(
        return_value=httpx.Response(200, json=_long_history(n), headers=headers)
    )
    pages = list(public.list_price_history(asset_id=TOKEN, interval="1w"))
    assert pages[-1].limit_reached is expected


def test_list_price_history_upstream_failure_is_not_an_empty_history(public, respx_mock):
    respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(
        return_value=httpx.Response(
            200, json={"history": []}, headers={"X-Polysim-History-Unavailable": "true"}
        )
    )
    with pytest.raises(PolyApiException) as exc:
        public.list_price_history(asset_id=TOKEN, interval="1h").first_page()
    assert exc.value.status_code == 503
    assert exc.value.code == "PRICE_HISTORY_UNAVAILABLE"


async def test_async_list_price_history_upstream_failure_is_not_an_empty_history(respx_mock):
    respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(
        return_value=httpx.Response(
            200, json={"history": []}, headers={"X-Polysim-History-Unavailable": "true"}
        )
    )
    client = _fast(AsyncPublicClient(host=BASE_URL, api_key=API_KEY))
    try:
        with pytest.raises(PolyApiException):
            await client.list_price_history(asset_id=TOKEN, interval="1h").first_page()
    finally:
        await client.close()


def test_list_price_history_genuinely_empty_history_is_empty(public, respx_mock):
    respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(
        return_value=httpx.Response(
            200, json={"history": []}, headers={"X-Polysim-History-Unavailable": "false"}
        )
    )
    page = public.list_price_history(asset_id=TOKEN, interval="1h").first_page()
    assert page.items == () and page.has_more is False


# ── send_order_heartbeat: the stale-id mapping needs py-sdk's marker ────────


@pytest.mark.parametrize(
    "body",
    [
        {"error_msg": "heartbeat_id too long", "heartbeat_id": "hb-x"},
        {"error": "BAD_REQUEST", "heartbeat_id": "hb-x"},
    ],
)
def test_send_order_heartbeat_400_without_marker_is_not_a_mismatch(secure, respx_mock, body):
    respx_mock.post(f"{BASE_URL}/v1/heartbeats").mock(
        return_value=httpx.Response(400, json=body)
    )
    with pytest.raises(PolyApiException) as exc:
        secure.send_order_heartbeat(heartbeat_id="hb-1")
    assert not isinstance(exc.value, OrderHeartbeatMismatchError)


# ── send_order_heartbeat: rate limits surface before the deadline ───────────


def test_send_order_heartbeat_429_raises_at_once(secure, respx_mock, monkeypatch):
    import time as _time

    from polysim_sdk.exceptions import RateLimitError

    sleeps: list[float] = []
    monkeypatch.setattr(_time, "sleep", lambda s: sleeps.append(s))
    route = respx_mock.post(f"{BASE_URL}/v1/heartbeats").mock(
        return_value=httpx.Response(
            429, headers={"Retry-After": "5"}, json={"error": "RATE_LIMITED"}
        )
    )
    with pytest.raises(RateLimitError) as exc:
        secure.send_order_heartbeat(heartbeat_id="hb-1")
    assert isinstance(exc.value, PolyApiException)
    assert exc.value.retry_after == 5
    assert route.call_count == 1
    assert sleeps == []


def test_send_order_heartbeat_does_not_wait_out_a_spent_window(secure, respx_mock, monkeypatch):
    import time as _time

    sleeps: list[float] = []
    monkeypatch.setattr(_time, "sleep", lambda s: sleeps.append(s))
    respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(
        return_value=httpx.Response(
            200,
            json=HISTORY,
            headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "30"},
        )
    )
    route = respx_mock.post(f"{BASE_URL}/v1/heartbeats").mock(
        return_value=httpx.Response(200, json={"heartbeat_id": "hb-2"})
    )
    secure.list_price_history(asset_id=TOKEN, interval="1d").first_page()
    assert secure.send_order_heartbeat(heartbeat_id="hb-1").heartbeat_id == "hb-2"
    assert route.call_count == 1
    assert all(s < 1 for s in sleeps), sleeps


def test_send_order_heartbeat_does_not_queue_behind_a_window_wait(secure, respx_mock):
    """A request sleeping out a spent window holds the pacing turn; a heartbeat skips it."""
    import threading

    route = respx_mock.post(f"{BASE_URL}/v1/heartbeats").mock(
        return_value=httpx.Response(200, json={"heartbeat_id": "hb-2"})
    )
    transport = secure._client._transport
    result: list[object] = []
    with transport._pace_turn:  # another thread mid-way through a long pacing sleep
        worker = threading.Thread(
            target=lambda: result.append(secure.send_order_heartbeat(heartbeat_id="hb-1")),
            daemon=True,
        )
        worker.start()
        worker.join(timeout=5)
        assert not worker.is_alive(), "heartbeat waited for the pacing turn"
    assert route.call_count == 1
    assert result[0].heartbeat_id == "hb-2"


async def test_async_send_order_heartbeat_does_not_queue_behind_a_window_wait(respx_mock):
    import asyncio as _asyncio

    route = respx_mock.post(f"{BASE_URL}/v1/heartbeats").mock(
        return_value=httpx.Response(200, json={"heartbeat_id": "hb-2"})
    )
    client = _fast(AsyncSecureClient(host=BASE_URL, api_key=API_KEY))
    try:
        async with client._client._transport._pace_turn:
            hb = await _asyncio.wait_for(client.send_order_heartbeat(heartbeat_id="hb-1"), 5)
    finally:
        await client.close()
    assert hb.heartbeat_id == "hb-2"
    assert route.call_count == 1


async def test_async_send_order_heartbeat_429_raises_at_once(respx_mock, monkeypatch):
    import asyncio as _asyncio

    from polysim_sdk.exceptions import RateLimitError

    sleeps: list[float] = []

    async def fake_sleep(s):
        sleeps.append(s)

    monkeypatch.setattr(_asyncio, "sleep", fake_sleep)
    route = respx_mock.post(f"{BASE_URL}/v1/heartbeats").mock(
        return_value=httpx.Response(
            429, headers={"Retry-After": "5"}, json={"error": "RATE_LIMITED"}
        )
    )
    client = _fast(AsyncSecureClient(host=BASE_URL, api_key=API_KEY))
    try:
        with pytest.raises(RateLimitError):
            await client.send_order_heartbeat(heartbeat_id="hb-1")
    finally:
        await client.close()
    assert route.call_count == 1
    assert sleeps == []


# ── send_order_heartbeat against an API on the legacy interval_ms contract ──

#: The 422 today's API (pre-2.0 heartbeat, ``{"interval_ms": ...}``) returns
#: for a ``{"heartbeat_id": ...}`` body: its default /v1 error envelope.
LEGACY_HEARTBEAT_422 = {"error": "VALIDATION_FAILED", "message": "missing interval_ms"}


def test_send_order_heartbeat_on_legacy_api_raises_not_supported(secure, respx_mock):
    route = respx_mock.post(f"{BASE_URL}/v1/heartbeats").mock(
        return_value=httpx.Response(422, json=LEGACY_HEARTBEAT_422)
    )
    with pytest.raises(NotSupportedOnPaper) as exc:
        secure.send_order_heartbeat()
    assert exc.value.method == "send_order_heartbeat"
    assert "NOT protected" in str(exc.value)
    assert route.call_count == 1


async def test_async_send_order_heartbeat_on_legacy_api_raises_not_supported(respx_mock):
    respx_mock.post(f"{BASE_URL}/v1/heartbeats").mock(
        return_value=httpx.Response(422, json=LEGACY_HEARTBEAT_422)
    )
    client = _fast(AsyncSecureClient(host=BASE_URL, api_key=API_KEY))
    try:
        with pytest.raises(NotSupportedOnPaper):
            await client.send_order_heartbeat(heartbeat_id="hb-1")
    finally:
        await client.close()


async def test_get_price_history_reads_the_served_width_and_exact_ticks(public, secure, respx_mock):
    # interval="1d" without fidelity: the API serves hourly points and says so
    # in its headers; the deprecated alias must not label them 60. Every entry
    # point (sync/async, public/secure) shares the legacy read.
    hourly = {
        "history": [
            {"t": 1763496400, "p": 0.40},
            {"t": 1763500000, "p": 0.41},
            {"t": 1763500031, "p": 0.42},
        ]
    }
    respx_mock.get(f"{BASE_URL}/v1/prices-history").mock(
        return_value=httpx.Response(
            200,
            json=hourly,
            headers={
                "X-Polysim-History-Resolution-Seconds": "3600",
                "X-Polysim-History-Exact-Ticks": "1763500031",
            },
        )
    )
    expected = [3600, 3600, 0]
    with pytest.warns(DeprecationWarning):
        for client in (public, secure):
            out = client.get_price_history(token_id=TOKEN, interval="1d")
            assert [p.resolution_seconds for p in out] == expected
        for cls in (AsyncPublicClient, AsyncSecureClient):
            aclient = _fast(cls(host=BASE_URL, api_key=API_KEY))
            try:
                out = await aclient.get_price_history(token_id=TOKEN, interval="1d")
            finally:
                await aclient.close()
            assert [p.resolution_seconds for p in out] == expected
