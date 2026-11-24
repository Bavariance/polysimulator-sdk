"""``503 VENUE_UNAVAILABLE`` raises ``VenueUnavailableError`` and is NOT retried.

PolySim halts market and IOC/FOK orders while Polymarket itself is down, so
there is no book to execute against (see ``backend/app/venue_gate.py``). That
503 is a deliberate, long-lived halt — the 2026-09-03 outage ran 2 h 39 m — not
the transient wobble the transport's 503 back-off is for.

Two properties, and the second is the one that actually costs a caller if it
regresses:

1. it surfaces as ``VenueUnavailableError`` carrying ``.retry_after``, so a bot
   can branch on the class instead of parsing prose;
2. the transport does **not** spend its retry budget on it. Left in
   ``_TRANSIENT_STATUS`` it would sleep through the whole back-off ladder and
   then raise a generic ``RETRIES_EXHAUSTED`` ``ApiError``, hiding both the
   cause and the suggested wait.

Every other 503 must keep its existing retry behaviour — that is the negative
control at the bottom.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import httpx
import pytest

import polysim_sdk._http as http_core
from polysim_sdk import ApiError, PolySimClient, VenueUnavailableError
from polysim_sdk._http import raise_for_status

BASE_URL = "https://api.polysimulator.test"
API_KEY = "ps_live_testkey"

_BODY = {
    "error": "VENUE_UNAVAILABLE",
    "message": "Polymarket is down; market orders are paused. Limit orders still rest.",
    "retry_after": 60,
}
_HEADERS = {"X-Polysim-Code": "VENUE_UNAVAILABLE", "Retry-After": "60"}


@pytest.fixture
def sleeps(monkeypatch):
    recorded: list[float] = []
    monkeypatch.setattr(http_core.time, "sleep", lambda s: recorded.append(s))
    # Pin the retry jitter to 0 so the recorded waits are the exact
    # un-jittered values (rand=0 shortens nothing and adds nothing).
    monkeypatch.setattr(http_core.random, "random", lambda: 0.0)
    return recorded


def _client(max_retries=3, floor=0.0):
    return PolySimClient(
        api_key=API_KEY, base_url=BASE_URL, max_retries=max_retries, floor_interval=floor
    )


def _resp(status=503, *, json_body=None, headers=None) -> httpx.Response:
    req = httpx.Request("POST", f"{BASE_URL}/v1/orders")
    return httpx.Response(
        status, json=json_body if json_body is not None else _BODY,
        request=req, headers=headers if headers is not None else _HEADERS,
    )


class TestClassification:
    def test_raises_venue_unavailable(self):
        with pytest.raises(VenueUnavailableError) as ei:
            raise_for_status(_resp())
        err = ei.value
        assert err.status_code == 503
        assert err.code == "VENUE_UNAVAILABLE"
        assert err.retry_after == 60.0
        assert "market orders are paused" in str(err)

    def test_is_an_apierror_so_broad_handlers_still_catch_it(self):
        # Adding a class must not break a caller that only knows ApiError.
        with pytest.raises(ApiError):
            raise_for_status(_resp())

    def test_retry_after_falls_back_to_the_body(self):
        # A proxy that strips response headers must not cost the caller the
        # back-off interval — it is in the body precisely for this case.
        with pytest.raises(VenueUnavailableError) as ei:
            raise_for_status(_resp(headers={"X-Polysim-Code": "VENUE_UNAVAILABLE"}))
        assert ei.value.retry_after == 60.0

    def test_recognised_from_the_body_when_the_header_is_stripped(self):
        with pytest.raises(VenueUnavailableError):
            raise_for_status(_resp(headers={}))

    def test_retry_after_accepts_an_http_date(self):
        # RFC 9110: `Retry-After = delay-seconds / HTTP-date`. Reading only the
        # first form and substituting the 60 s default for the second sends a
        # caller that backs off on `.retry_after` straight back into an outage
        # measured in hours.
        #
        # The date is built relative to now so the assertion is on the DELTA,
        # not on a fixed string that becomes a past date as the clock moves —
        # and 60 s is deliberately avoided as the offset, because the body's
        # `retry_after` is 60 and a fixture that agreed with it would pass
        # whether or not the header was parsed at all.
        when = datetime.now(timezone.utc) + timedelta(seconds=1800)
        with pytest.raises(VenueUnavailableError) as ei:
            raise_for_status(_resp(headers={
                "X-Polysim-Code": "VENUE_UNAVAILABLE",
                "Retry-After": format_datetime(when, usegmt=True),
            }))
        assert 1740 <= ei.value.retry_after <= 1800

    def test_an_http_date_already_past_means_retry_now(self):
        when = datetime.now(timezone.utc) - timedelta(hours=1)
        with pytest.raises(VenueUnavailableError) as ei:
            raise_for_status(_resp(headers={
                "X-Polysim-Code": "VENUE_UNAVAILABLE",
                "Retry-After": format_datetime(when, usegmt=True),
            }))
        assert ei.value.retry_after == 0.0

    def test_unparseable_retry_after_falls_back_to_the_body(self):
        # Neither form. The body still names one, and it is preferred over the
        # constant — a proxy that mangles a header's CONTENTS is the same class
        # of problem as one that strips it.
        with pytest.raises(VenueUnavailableError) as ei:
            raise_for_status(_resp(headers={"X-Polysim-Code": "VENUE_UNAVAILABLE",
                                            "Retry-After": "soon-ish"}))
        assert ei.value.retry_after == 60.0

    def test_unparseable_everywhere_defaults_rather_than_raising(self):
        with pytest.raises(VenueUnavailableError) as ei:
            raise_for_status(_resp(
                json_body={"error": "VENUE_UNAVAILABLE", "message": "paused",
                           "retry_after": "whenever"},
                headers={"X-Polysim-Code": "VENUE_UNAVAILABLE",
                         "Retry-After": "soon-ish"},
            ))
        assert ei.value.retry_after == 60.0

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("120", 120.0),
            ("  120  ", 120.0),
            ("0", 0.0),
            ("-5", 0.0),          # a negative delay is "now", never a rewind
            ("", None),
            ("   ", None),
            (None, None),
            ("not-a-date", None),
            ("Wed, 21 Oct 2020 07:28:00 GMT", 0.0),   # IMF-fixdate, long past
            ("Wednesday, 21-Oct-20 07:28:00 GMT", 0.0),  # RFC 850, still legal
        ],
    )
    def test_parse_retry_after_covers_both_forms(self, raw, expected):
        from polysim_sdk._http import _parse_retry_after

        assert _parse_retry_after(raw) == expected

    @pytest.mark.parametrize(
        "raw",
        ["nan", "NaN", "-nan", "inf", "-inf", "Infinity", "-Infinity",
         "1e400", "1e309"],
    )
    def test_a_non_finite_delay_is_unreadable_not_a_delay(self, raw):
        # RFC 9110 says ``delay-seconds = 1*DIGIT``. ``float()`` is wider than
        # that grammar and happily returns ``nan``/``inf`` — including for an
        # exponent that merely overflows to infinity. Neither is a number of
        # seconds, and each broke differently: ``nan`` clamped to 0.0 and
        # retried instantly, ``inf`` stayed infinite. Both must read as
        # unparseable so the documented fallback (body, then default) wins.
        from polysim_sdk._http import _parse_retry_after

        assert _parse_retry_after(raw) is None

    def test_a_non_finite_header_falls_back_to_the_body(self):
        # The consequence on the halt path: ``.retry_after`` is what a bot
        # sleeps on, so 0.0 means it retries straight back into an outage
        # measured in hours and ``inf`` means ``time.sleep`` raises
        # ``OverflowError`` in the caller's own code.
        for raw in ("nan", "inf"):
            with pytest.raises(VenueUnavailableError) as ei:
                raise_for_status(_resp(headers={**_HEADERS, "Retry-After": raw}))
            assert ei.value.retry_after == 60.0, raw

    def test_a_non_finite_429_header_reads_as_the_default(self, sleeps, respx_mock):
        # The consequence on the rate-limit path, end to end: the transport
        # sleeps on this value itself. ``inf`` reached ``time.sleep`` and raised
        # ``OverflowError: timestamp too large to convert to C _PyTime_t``,
        # turning a rate limit into a crash; the async twin never woke at all.
        respx_mock.get(f"{BASE_URL}/v1/me").mock(
            side_effect=[
                httpx.Response(429, headers={"Retry-After": "inf"}),
                httpx.Response(200, json={"id": "ok"}),
            ]
        )
        c = _client()
        assert c.me()["id"] == "ok"
        c.close()
        assert sleeps == [1.0], sleeps

    def test_a_429_http_date_is_not_read_as_one_second(self):
        # The same field on the rate-limit path. Reading a date as the 1 s
        # default retries into the window the limiter has just shed us from.
        from polysim_sdk._http import _retry_after_seconds

        when = datetime.now(timezone.utc) + timedelta(seconds=300)
        resp = _resp(status=429,
                     headers={"Retry-After": format_datetime(when, usegmt=True)})
        assert 240 <= _retry_after_seconds(resp) <= 300
        assert _retry_after_seconds(_resp(status=429, headers={})) == 1.0


class TestNotRetried:
    def test_sync_transport_raises_immediately(self, sleeps, respx_mock):
        route = respx_mock.post(f"{BASE_URL}/v1/orders").mock(return_value=_resp())
        c = _client()
        with pytest.raises(VenueUnavailableError) as ei:
            c.place_order(
                market_id="0x" + "c" * 40, side="BUY", outcome="Yes",
                quantity="10", order_type="market", price="0.60",
            )
        c.close()
        assert route.call_count == 1, "the halt must not be retried"
        assert sleeps == [], "no back-off should be spent on a deliberate halt"
        assert ei.value.retry_after == 60.0

    @pytest.mark.asyncio
    async def test_async_transport_raises_immediately(self, respx_mock, monkeypatch):
        import asyncio

        from polysim_sdk import AsyncPolySimClient

        slept: list[float] = []

        async def _no_sleep(s):
            slept.append(s)

        monkeypatch.setattr(asyncio, "sleep", _no_sleep)
        route = respx_mock.post(f"{BASE_URL}/v1/orders").mock(return_value=_resp())
        c = AsyncPolySimClient(
            api_key=API_KEY, base_url=BASE_URL, max_retries=3, floor_interval=0.0
        )
        with pytest.raises(VenueUnavailableError):
            await c.place_order(
                market_id="0x" + "c" * 40, side="BUY", outcome="Yes",
                quantity="10", order_type="market", price="0.60",
            )
        await c.aclose()
        assert route.call_count == 1
        assert slept == []

    def test_an_ordinary_503_is_still_retried(self, sleeps, respx_mock):
        # Negative control: the venue check must not disarm the transient
        # back-off that every other 503 relies on.
        respx_mock.get(f"{BASE_URL}/v1/me").mock(
            side_effect=[httpx.Response(503), httpx.Response(200, json={"id": "ok"})]
        )
        c = _client()
        assert c.me()["id"] == "ok"
        c.close()
        assert len(sleeps) == 1

    def test_a_503_with_a_different_code_is_still_retried(self, sleeps, respx_mock):
        respx_mock.get(f"{BASE_URL}/v1/me").mock(
            side_effect=[
                httpx.Response(503, json={"error": "SERVER_BUSY"},
                               headers={"X-Polysim-Code": "SERVER_BUSY"}),
                httpx.Response(200, json={"id": "ok"}),
            ]
        )
        c = _client()
        assert c.me()["id"] == "ok"
        c.close()
        assert len(sleeps) == 1


class TestExport:
    def test_exported_from_the_package_root(self):
        import polysim_sdk

        assert "VenueUnavailableError" in polysim_sdk.__all__
        assert polysim_sdk.VenueUnavailableError is VenueUnavailableError
