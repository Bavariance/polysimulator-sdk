"""Writes are retried only when a repeat cannot apply them twice (0.7.0).

Before 0.7.0 the transport retried every request, writes included, after a
read timeout or a ``502``/``503``/``504``. Those failures can arrive after the
server has already applied the request, so a timed-out ``create_key`` could
mint two keys, ``reset_wallet`` reset twice and ``rotate_key`` rotate past the
key it had just returned.

Now:

* writes the server dedupes on their ``Idempotency-Key`` (orders, batch orders
  via each entry's ``client_order_id``, split/merge, backtests) retry, and
  every attempt carries the same key;
* writes that are harmless to repeat (a rename, a WS-token mint, a simulated
  fill) retry;
* every other write raises :class:`OutcomeUnknownError` on an ambiguous
  failure, without retrying, but still retries a failure that provably never
  reached the server (connect error, ``425``, ``429``);
* every write carries an ``Idempotency-Key``.

``time.sleep`` / ``asyncio.sleep`` are recorders and the jitter is pinned, so
nothing here waits for real.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest

import polysim_sdk
import polysim_sdk._http as http_core
from polysim_sdk import AsyncPolySimClient, OutcomeUnknownError, PolySimClient
from polysim_sdk.exceptions import ApiError

BASE_URL = "https://api.polysimulator.test"
API_KEY = "ps_live_retrykey"
OK = {"ok": True}


@pytest.fixture
def sleeps(monkeypatch):
    recorded: list[float] = []
    monkeypatch.setattr(http_core.time, "sleep", lambda s: recorded.append(s))
    monkeypatch.setattr(http_core.random, "random", lambda: 0.0)
    return recorded


@pytest.fixture
def async_sleeps(monkeypatch):
    recorded: list[float] = []

    async def _record(seconds: float) -> None:
        recorded.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", _record)
    monkeypatch.setattr(http_core.random, "random", lambda: 0.0)
    return recorded


def _client(**kwargs: Any) -> PolySimClient:
    return PolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0, **kwargs)


# (id, HTTP method, path, call) for the writes the backend does NOT dedupe.
NOT_DEDUPED: list[tuple[str, str, str, Callable[[PolySimClient], Any]]] = [
    ("create_key", "POST", "/v1/keys", lambda c: c.create_key(name="bot")),
    ("rotate_key", "POST", "/v1/keys/k1/rotate", lambda c: c.rotate_key("k1")),
    (
        "bootstrap_key",
        "POST",
        "/v1/keys/bootstrap",
        lambda c: c.bootstrap_key(jwt="header.payload.sig", name="first"),
    ),
    (
        "create_wallet",
        "POST",
        "/v1/me/wallets",
        lambda c: c.create_wallet(name="lab", kind="SANDBOX"),
    ),
    ("reset_wallet", "POST", "/v1/me/wallets/7/reset", lambda c: c.reset_wallet("7")),
    (
        "reset_api_balance",
        "POST",
        "/v1/account/reset-api-balance",
        lambda c: c.reset_api_balance(),
    ),
    ("cancel_all", "POST", "/v1/cancel-all", lambda c: c.cancel_all()),
]

# Failures that may have reached the server. Factories, so no test reuses
# another's response or exception object.
AMBIGUOUS: list[tuple[str, Callable[[], Any], int]] = [
    ("read-timeout", lambda: httpx.ReadTimeout("timed out"), 0),
    ("write-timeout", lambda: httpx.WriteTimeout("timed out"), 0),
    ("dropped", lambda: httpx.RemoteProtocolError("Server disconnected"), 0),
    ("502", lambda: httpx.Response(502, json={"error": "BAD_GATEWAY"}), 502),
    ("503", lambda: httpx.Response(503, json={"error": "SERVICE_UNAVAILABLE"}), 503),
    ("504", lambda: httpx.Response(504), 504),
]

# Failures the server never acted on: retried for every method.
REFUSED: list[tuple[str, Callable[[], Any]]] = [
    ("connect-error", lambda: httpx.ConnectError("refused")),
    ("connect-timeout", lambda: httpx.ConnectTimeout("connect timed out")),
    ("425", lambda: httpx.Response(425)),
    ("429", lambda: httpx.Response(429, headers={"Retry-After": "1"})),
]


def _route(respx_mock, method: str, path: str):
    return respx_mock.route(method=method, url=f"{BASE_URL}{path}")


# ── writes the server does not dedupe ───────────────────────────────────────


@pytest.mark.parametrize("failure_id,failure,status", AMBIGUOUS, ids=[a[0] for a in AMBIGUOUS])
@pytest.mark.parametrize("name,method,path,call", NOT_DEDUPED, ids=[w[0] for w in NOT_DEDUPED])
def test_ambiguous_failure_on_a_non_deduped_write_is_not_retried(
    sleeps, respx_mock, name, method, path, call, failure_id, failure, status
):
    route = _route(respx_mock, method, path).mock(
        side_effect=[failure(), httpx.Response(200, json=OK)]
    )
    c = _client()
    try:
        with pytest.raises(OutcomeUnknownError) as ei:
            call(c)
    finally:
        c.close()
    assert route.call_count == 1, "a second attempt could apply the write twice"
    assert sleeps == []
    err = ei.value
    assert isinstance(err, ApiError)
    assert err.code == "OUTCOME_UNKNOWN"
    assert err.status_code == status
    assert (err.method, err.path) == (method, path)
    assert "may or may not have been applied" in str(err)


@pytest.mark.parametrize("failure_id,failure", REFUSED, ids=[r[0] for r in REFUSED])
@pytest.mark.parametrize("name,method,path,call", NOT_DEDUPED, ids=[w[0] for w in NOT_DEDUPED])
def test_a_failure_that_never_reached_the_server_is_retried(
    sleeps, respx_mock, name, method, path, call, failure_id, failure
):
    route = _route(respx_mock, method, path).mock(
        side_effect=[failure(), httpx.Response(200, json=OK)]
    )
    c = _client()
    try:
        assert call(c) == OK
    finally:
        c.close()
    assert route.call_count == 2
    assert len(sleeps) == 1


@pytest.mark.parametrize("name,method,path,call", NOT_DEDUPED, ids=[w[0] for w in NOT_DEDUPED])
def test_every_write_sends_a_fresh_idempotency_key(respx_mock, name, method, path, call):
    route = _route(respx_mock, method, path).mock(return_value=httpx.Response(200, json=OK))
    c = _client()
    try:
        call(c)
        call(c)
    finally:
        c.close()
    keys = [req.headers.get("Idempotency-Key") for req, _ in route.calls]
    assert all(keys), keys
    for key in keys:
        uuid.UUID(key)
    assert keys[0] != keys[1], "each call is a new operation"


def test_bootstrap_classmethod_sends_a_key_and_does_not_retry_a_timeout(sleeps, respx_mock):
    route = respx_mock.post(f"{BASE_URL}/v1/keys/bootstrap").mock(
        side_effect=[httpx.ReadTimeout("timed out"), httpx.Response(200, json=OK)]
    )
    with pytest.raises(OutcomeUnknownError):
        PolySimClient.bootstrap(jwt="header.payload.sig", name="first", base_url=BASE_URL)
    assert route.call_count == 1
    assert route.calls[0].request.headers.get("Idempotency-Key")


def test_cancel_all_keeps_its_confirmation_header(respx_mock):
    route = respx_mock.post(f"{BASE_URL}/v1/cancel-all").mock(
        return_value=httpx.Response(200, json=OK)
    )
    c = _client()
    try:
        c.cancel_all()
    finally:
        c.close()
    headers = route.calls[0].request.headers
    assert headers["X-Confirm-Cancel-All"] == "true"
    assert headers.get("Idempotency-Key")


# ── writes the server dedupes: retried with the SAME key ────────────────────


@pytest.mark.parametrize("failure_id,failure,status", AMBIGUOUS, ids=[a[0] for a in AMBIGUOUS])
def test_place_order_retries_with_the_same_idempotency_key(
    sleeps, respx_mock, failure_id, failure, status
):
    route = respx_mock.post(f"{BASE_URL}/v1/orders").mock(
        side_effect=[failure(), httpx.Response(200, json={"order_id": 1})]
    )
    c = _client()
    try:
        out = c.place_order(
            market_id="0xabc", side="BUY", outcome="Yes", quantity=5, price="0.5"
        )
    finally:
        c.close()
    assert out == {"order_id": 1}
    assert route.call_count == 2
    keys = {req.headers["Idempotency-Key"] for req, _ in route.calls}
    assert len(keys) == 1, "the retry must carry the key the server dedupes on"


def test_place_order_key_defaults_to_the_client_order_id(sleeps, respx_mock):
    route = respx_mock.post(f"{BASE_URL}/v1/orders").mock(
        side_effect=[httpx.Response(504), httpx.Response(200, json={"order_id": 1})]
    )
    c = _client()
    try:
        c.place_order(
            market_id="0xabc",
            side="BUY",
            outcome="Yes",
            quantity=5,
            price="0.5",
            client_order_id="my-dedupe-id",
        )
    finally:
        c.close()
    assert [req.headers["Idempotency-Key"] for req, _ in route.calls] == ["my-dedupe-id"] * 2


def test_place_orders_retries_with_the_same_client_order_ids(sleeps, respx_mock):
    route = respx_mock.post(f"{BASE_URL}/v1/orders/batch").mock(
        side_effect=[httpx.ReadTimeout("timed out"), httpx.Response(200, json={"orders": []})]
    )
    c = _client()
    try:
        c.place_orders(
            [
                {"market_id": "0xa", "side": "BUY", "outcome": "Yes", "quantity": 1},
                {"market_id": "0xb", "side": "BUY", "outcome": "No", "quantity": 1},
            ]
        )
    finally:
        c.close()
    assert route.call_count == 2
    bodies = [json.loads(req.content) for req, _ in route.calls]
    ids = [[o["client_order_id"] for o in b["orders"]] for b in bodies]
    assert ids[0] == ids[1]
    assert len(set(ids[0])) == 2


@pytest.mark.parametrize("path,call", [
    ("/v1/split", lambda c: c.split_position("0xcond", "10")),
    ("/v1/merge", lambda c: c.merge_positions("0xcond", "10")),
])
def test_split_and_merge_retry_with_the_same_key(sleeps, respx_mock, path, call):
    route = respx_mock.post(f"{BASE_URL}{path}").mock(
        side_effect=[httpx.Response(502), httpx.Response(200, json=OK)]
    )
    c = _client()
    try:
        call(c)
    finally:
        c.close()
    keys = {req.headers["Idempotency-Key"] for req, _ in route.calls}
    assert route.call_count == 2 and len(keys) == 1


def test_create_backtest_always_sends_a_key_and_retries_with_it(sleeps, respx_mock):
    route = respx_mock.post(f"{BASE_URL}/v1/simulation/backtests").mock(
        side_effect=[httpx.ReadTimeout("timed out"), httpx.Response(202, json={"job_id": "j"})]
    )
    c = _client()
    try:
        c.simulation.create_backtest(
            condition_ids=["0xcond"],
            start="2026-11-01T00:00:00Z",
            end="2026-11-02T00:00:00Z",
            strategy={"kind": "buy_and_hold"},
        )
    finally:
        c.close()
    keys = [req.headers.get("Idempotency-Key") for req, _ in route.calls]
    assert route.call_count == 2
    assert keys[0] and keys[0] == keys[1]


# ── writes that are harmless to repeat ──────────────────────────────────────


@pytest.mark.parametrize("method,path,call", [
    ("POST", "/v1/keys/ws-token", lambda c: c.ws_token()),
    ("PATCH", "/v1/keys/k1", lambda c: c.rename_key("k1", name="new")),
    ("PATCH", "/v1/me/wallets/7", lambda c: c.update_wallet("7", name="new")),
    (
        "POST",
        "/v1/simulation/fill",
        lambda c: c.simulation.fill(condition_id="0xcond", shares="5", at="2026-11-01T00:00:00Z"),
    ),
])
def test_repeatable_writes_are_retried(sleeps, respx_mock, method, path, call):
    route = _route(respx_mock, method, path).mock(
        side_effect=[httpx.ReadTimeout("timed out"), httpx.Response(200, json=OK)]
    )
    c = _client()
    try:
        assert call(c) == OK
    finally:
        c.close()
    assert route.call_count == 2


# ── reads and DELETEs: unchanged ────────────────────────────────────────────


@pytest.mark.parametrize("method,path,call", [
    ("GET", "/v1/me", lambda c: c.me()),
    ("DELETE", "/v1/orders/9", lambda c: c.cancel_order(9)),
    ("DELETE", "/v1/keys/k1", lambda c: c.delete_key("k1")),
])
def test_reads_and_deletes_still_retry_ambiguous_failures(sleeps, respx_mock, method, path, call):
    route = _route(respx_mock, method, path).mock(
        side_effect=[
            httpx.ReadTimeout("timed out"),
            httpx.Response(502),
            httpx.Response(200, json=OK),
        ]
    )
    c = _client()
    try:
        assert call(c) == OK
    finally:
        c.close()
    assert route.call_count == 3


def test_transport_retry_safe_flag_overrides_the_method(sleeps, respx_mock):
    route = respx_mock.post(f"{BASE_URL}/v1/custom").mock(
        side_effect=[httpx.Response(502), httpx.Response(200, json=OK)]
    )
    c = _client()
    try:
        assert c._transport.request("POST", "/v1/custom", json_body={}, retry_safe=True) == OK
    finally:
        c.close()
    assert route.call_count == 2


def test_get_marked_unsafe_is_not_retried(sleeps, respx_mock):
    route = respx_mock.get(f"{BASE_URL}/v1/custom").mock(
        side_effect=[httpx.Response(504), httpx.Response(200, json=OK)]
    )
    c = _client()
    try:
        with pytest.raises(OutcomeUnknownError):
            c._transport.request("GET", "/v1/custom", retry_safe=False)
    finally:
        c.close()
    assert route.call_count == 1


def test_a_venue_halt_still_wins_over_the_retry_rule(sleeps, respx_mock):
    from polysim_sdk.exceptions import VenueUnavailableError

    respx_mock.post(f"{BASE_URL}/v1/keys").mock(
        return_value=httpx.Response(
            503,
            headers={"X-Polysim-Code": "VENUE_UNAVAILABLE"},
            json={"error": "VENUE_UNAVAILABLE"},
        )
    )
    c = _client()
    try:
        with pytest.raises(VenueUnavailableError):
            c.create_key(name="bot")
    finally:
        c.close()


# ── exhaustion bookkeeping ──────────────────────────────────────────────────


def test_no_sleep_after_the_final_attempt(sleeps, respx_mock):
    route = respx_mock.get(f"{BASE_URL}/v1/me").mock(return_value=httpx.Response(503))
    c = _client(max_retries=2)
    try:
        with pytest.raises(ApiError) as ei:
            c.me()
    finally:
        c.close()
    assert route.call_count == 3
    assert sleeps == [1.0, 1.5], "back off between attempts, not after the last one"
    assert ei.value.code == "RETRIES_EXHAUSTED"


def test_exhaustion_reports_the_last_status_not_an_earlier_network_error(sleeps, respx_mock):
    respx_mock.get(f"{BASE_URL}/v1/me").mock(
        side_effect=[httpx.ConnectError("refused"), httpx.Response(503), httpx.Response(503)]
    )
    c = _client(max_retries=2)
    try:
        with pytest.raises(ApiError) as ei:
            c.me()
    finally:
        c.close()
    assert ei.value.code == "RETRIES_EXHAUSTED"
    assert ei.value.status_code == 503


def test_outcome_unknown_error_is_exported_and_catchable_as_api_error():
    assert "OutcomeUnknownError" in polysim_sdk.__all__
    err = OutcomeUnknownError(method="POST", path="/v1/keys", cause="HTTP 502", status_code=502)
    assert isinstance(err, ApiError)
    assert err.code == "OUTCOME_UNKNOWN"
    assert err.status_code == 502
    assert "POST /v1/keys failed (HTTP 502)" in str(err)


# ── async twin ──────────────────────────────────────────────────────────────


async def test_async_create_key_502_raises_outcome_unknown(async_sleeps, respx_mock):
    route = respx_mock.post(f"{BASE_URL}/v1/keys").mock(
        side_effect=[httpx.Response(502), httpx.Response(200, json=OK)]
    )
    c = AsyncPolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0)
    try:
        with pytest.raises(OutcomeUnknownError) as ei:
            await c.create_key(name="bot")
    finally:
        await c.aclose()
    assert route.call_count == 1
    assert async_sleeps == []
    assert ei.value.status_code == 502
    assert route.calls[0].request.headers.get("Idempotency-Key")


async def test_async_reset_wallet_timeout_raises_outcome_unknown(async_sleeps, respx_mock):
    route = respx_mock.post(f"{BASE_URL}/v1/me/wallets/7/reset").mock(
        side_effect=[httpx.ReadTimeout("timed out"), httpx.Response(200, json=OK)]
    )
    c = AsyncPolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0)
    try:
        with pytest.raises(OutcomeUnknownError):
            await c.reset_wallet("7")
    finally:
        await c.aclose()
    assert route.call_count == 1


async def test_async_place_order_retries_with_the_same_key(async_sleeps, respx_mock):
    route = respx_mock.post(f"{BASE_URL}/v1/orders").mock(
        side_effect=[httpx.ReadTimeout("timed out"), httpx.Response(200, json={"order_id": 1})]
    )
    c = AsyncPolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0)
    try:
        await c.place_order(market_id="0xabc", side="BUY", outcome="Yes", quantity=5, price="0.5")
    finally:
        await c.aclose()
    keys = {req.headers["Idempotency-Key"] for req, _ in route.calls}
    assert route.call_count == 2 and len(keys) == 1


async def test_async_connect_error_on_a_non_deduped_write_is_retried(async_sleeps, respx_mock):
    route = respx_mock.post(f"{BASE_URL}/v1/cancel-all").mock(
        side_effect=[httpx.ConnectError("refused"), httpx.Response(200, json=OK)]
    )
    c = AsyncPolySimClient(api_key=API_KEY, base_url=BASE_URL, floor_interval=0.0)
    try:
        assert await c.cancel_all() == OK
    finally:
        await c.aclose()
    assert route.call_count == 2
    assert len(async_sleeps) == 1
