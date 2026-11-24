"""Server-Sent-Events helper for the public ``/prices/stream`` firehose.

``/prices/stream`` is the only **push** source for live *underlying spot*
prices — the ``crypto_price`` / ``crypto_price_batch`` events carry BTC / ETH /
SOL / … ticks (Polymarket RTDS: Chainlink preferred, Binance fallback). The
JWT-gated ``/v1/ws/prices`` channel carries *market* prices only, never the
underlying. So an HFT Up/Down strategy that wants a streaming tap on the asset
it's betting on comes here, not to the WS.

Unlike the WS channels this endpoint is **public and unauthenticated** — no
ws-token round-trip. With ``condition_ids`` it additionally streams
``market_price`` / ``market_price_batch`` / ``orderbook`` / ``orderbook_batch``
and an initial ``snapshot``; ``keepalive`` events arrive every ~5 s on quiet
markets.

Each connection appends a unique ``_=`` cache-buster so a CDN/edge can't
coalesce multiple subscribers onto one shared stream that's missing their
per-connection snapshot (2026-05-26 SSE-coalesce RCA).

Reconnect and resume
--------------------
Reconnection follows the :mod:`polysim_sdk.ws` helpers. Every reconnect is
counted against ``max_reconnects`` and waits out the back-off first, whatever
caused it: a transport error, a retryable status (``425``, ``429``, ``5xx``)
or a clean close by the server. (A clean close used to re-dial at once and
uncounted, so a server that kept closing was hammered in a tight loop that
``max_reconnects`` could not stop.) The back-off starts at
``reconnect_min_interval`` (0.5 s), doubles to a 30 s ceiling, is randomly
shortened by up to half so many clients dropped together do not return
together, and resets once a connection has stayed open for 10 s.

The server's own wait is a floor under that back-off: a ``Retry-After`` on a
``429``/``503``, the ``retry_after`` of an ``event: error`` frame (``Too many
SSE connections``: 30 s; ``slow_consumer``: 1 s), and the SSE ``retry:``
field. A server wait longer than the client's ``max_retry_after`` (default
60 s) raises instead of sleeping on it: a ``429``, an ``event: error`` frame or
a ``retry:`` field raises :class:`~polysim_sdk.exceptions.RateLimitError`; any
other status (a ``503``) raises its own
:class:`~polysim_sdk.exceptions.ApiError`. Either way ``retry_after`` carries
the server's wait. A ``retry:`` field is checked when a reconnect would apply
it, so the stream that carried it keeps delivering until it ends. A permanent
``4xx`` raises at once.

Each reconnect resumes the same subscription (the same ``crypto``,
``condition_ids`` and source filters). The server re-seeds a new connection
with a fresh ``snapshot`` (and the current books and spot prices) rather than
replaying missed ticks, so state rebuilt from the snapshot is current again.
If the server tags events with an SSE ``id:``, the last one is sent back as
``Last-Event-ID`` on reconnect, as browsers do; ``/prices/stream`` does not
tag events today, so this is forward-compatible only.

When ``max_reconnects`` is spent the last error is raised; if the last event
was a clean close, the stream simply ends.
"""

from __future__ import annotations

import asyncio
import json
import random
import time
import uuid
from collections.abc import AsyncIterator, Iterator, Sequence
from typing import TYPE_CHECKING, Any

import httpx

from polysim_sdk._http import (
    DEFAULT_MAX_RETRY_AFTER_SECONDS,
    _parse_retry_after,
    _rate_limit_error,
    raise_for_status,
    resolve_url,
    status_error,
)
from polysim_sdk._version import DEFAULT_USER_AGENT
from polysim_sdk.exceptions import ApiError, RateLimitError

if TYPE_CHECKING:
    from polysim_sdk.aio import AsyncPolySimClient
    from polysim_sdk.client import PolySimClient

_MAX_BACKOFF_SECONDS = 30.0
_BASE_BACKOFF_SECONDS = 0.5
#: A connection that stays open at least this long resets the back-off. A
#: successful ``200`` alone does not: a server that accepts and immediately
#: closes would otherwise be re-dialled at the base delay forever.
_HEALTHY_CONNECTION_SECONDS = 10.0
#: Each back-off wait is drawn from ``[delay * (1 - _JITTER_FRACTION), delay]``
#: ("equal jitter", as in :mod:`polysim_sdk.ws`). A server-named wait floors it.
_JITTER_FRACTION = 0.5
# Keepalives arrive every ~5 s, so a 30 s read gap means the connection is
# dead — let httpx raise a ReadTimeout and reconnect. Connect stays short.
_READ_TIMEOUT_SECONDS = 30.0
_CONNECT_TIMEOUT_SECONDS = 5.0

# Retry (reconnect + back off) on these; everything else 4xx is permanent.
_RETRYABLE_STATUS = frozenset({425, 429, 500, 502, 503, 504})


class _StreamRetry(Exception):
    """Internal: a retryable HTTP status opened the stream; reconnect."""

    def __init__(self, status_code: int, retry_after: float | None = None) -> None:
        self.status_code = status_code
        self.retry_after = retry_after
        super().__init__(f"retryable SSE status {status_code}")


def _is_retryable_status(code: int) -> bool:
    return code in _RETRYABLE_STATUS or code >= 500


def _build_params(
    crypto: Sequence[str] | None,
    crypto_source: str | None,
    condition_ids: Sequence[str] | None,
    background: bool,
) -> dict[str, str]:
    """Build the ``/prices/stream`` query string for one connection.

    A fresh ``_`` cache-buster is minted on every call so each (re)connect is a
    distinct URL the edge can't coalesce.
    """
    params: dict[str, str] = {}
    if crypto:
        params["crypto"] = ",".join(crypto)
    if crypto_source:
        params["crypto_source"] = crypto_source
    if condition_ids:
        params["condition_ids"] = ",".join(condition_ids)
    if background:
        params["background"] = "true"
    params["_"] = uuid.uuid4().hex
    return params


def _sse_headers(api_key: str | None, user_agent: str) -> dict[str, str]:
    headers = {"Accept": "text/event-stream", "User-Agent": user_agent}
    # The endpoint is public, but sending the key keeps rate-limit attribution
    # consistent with the rest of the SDK and future-proofs an auth gate.
    if api_key:
        headers["X-API-Key"] = api_key
    return headers


def _parse_event_fields(
    block: str,
) -> tuple[dict[str, Any] | None, str | None, int | None]:
    """Parse one SSE block into ``(event, id, retry_ms)``.

    ``event`` is ``{"event": <type>, "data": <decoded>}`` or ``None`` for a
    block with no ``event``/``data`` field (a pure keepalive-padding comment).
    ``id`` is the block's ``id:`` value (``""`` resets it, per the spec; a value
    containing NUL is ignored); ``retry_ms`` is a valid ``retry:`` value in
    milliseconds. Both are ``None`` when absent.

    Fields are newline-separated; ``data:`` lines concatenate with newlines per
    the SSE spec, then JSON-decode (falling back to the raw string). A single
    space after the field colon is stripped. Comment lines (``:`` prefix) are
    ignored.
    """
    event_type = "message"
    data_lines: list[str] = []
    saw_field = False
    event_id: str | None = None
    retry_ms: int | None = None
    for line in block.split("\n"):
        if not line or line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "event":
            event_type = value
            saw_field = True
        elif field == "data":
            data_lines.append(value)
            saw_field = True
        elif field == "id":
            if "\x00" not in value:
                event_id = value
        elif field == "retry":
            if value.isdigit():
                retry_ms = int(value)
    if not saw_field:
        return None, event_id, retry_ms
    raw = "\n".join(data_lines)
    data: Any
    try:
        data = json.loads(raw) if raw else None
    except (ValueError, TypeError):
        data = raw
    return {"event": event_type, "data": data}, event_id, retry_ms


def _parse_event_block(block: str) -> dict[str, Any] | None:
    """Parse one SSE event block into ``{"event": <type>, "data": <decoded>}``.

    Returns ``None`` for a block with no usable fields — e.g. a pure
    keepalive-padding comment block. See :func:`_parse_event_fields`.
    """
    return _parse_event_fields(block)[0]


def _stream_timeout() -> httpx.Timeout:
    # No write/pool limits matter for a GET stream; cap connect + read only.
    return httpx.Timeout(_READ_TIMEOUT_SECONDS, connect=_CONNECT_TIMEOUT_SECONDS)


def _retry_after_ceiling(client: Any) -> float | None:
    """The client's own ``max_retry_after`` (``None`` = no ceiling)."""
    transport = getattr(client, "_transport", None)
    return getattr(transport, "_max_retry_after", DEFAULT_MAX_RETRY_AFTER_SECONDS)


class _Reconnect:
    """Reconnect and resume bookkeeping for one stream (sync and async alike).

    Holds no I/O: the loops call :meth:`connecting`, :meth:`opened`,
    :meth:`on_block`, :meth:`on_error_response`, :meth:`spend` and
    :meth:`next_delay`, and do the sleeping themselves.
    """

    def __init__(
        self,
        *,
        min_interval: float,
        max_reconnects: int | None,
        ceiling: float | None,
    ) -> None:
        self.min_interval = min_interval
        self.backoff = min_interval
        self.max_reconnects = max_reconnects
        self.ceiling = ceiling
        self.attempts = 0
        self.last_event_id: str | None = None
        #: The SSE ``retry:`` field, in seconds; persists across connections.
        self.retry_floor = 0.0
        #: A wait the server named for THIS connection's reconnect.
        self.server_wait: float | None = None
        self.opened_at: float | None = None

    def headers(self, base: dict[str, str]) -> dict[str, str]:
        if not self.last_event_id:
            return base
        return {**base, "Last-Event-ID": self.last_event_id}

    def connecting(self) -> None:
        self.server_wait = None
        self.opened_at = None

    def opened(self, now: float) -> None:
        self.opened_at = now

    def on_block(self, block: str) -> dict[str, Any] | None:
        event, event_id, retry_ms = _parse_event_fields(block)
        if event_id is not None:
            self.last_event_id = event_id or None
        if retry_ms is not None:
            self.retry_floor = retry_ms / 1000.0
        if event is not None and event["event"] == "error":
            data = event["data"]
            if isinstance(data, dict):
                wait = _parse_retry_after(data.get("retry_after"))
                if wait is not None:
                    self._server_asks(wait)
        return event

    def on_error_response(self, resp: httpx.Response) -> None:
        """Turn a non-2xx stream open into a raise or a :class:`_StreamRetry`."""
        if not _is_retryable_status(resp.status_code):
            raise_for_status(resp)
        wait = _parse_retry_after(resp.headers.get("Retry-After"))
        if wait is not None and self.ceiling is not None and wait > self.ceiling:
            if resp.status_code == 429:
                raise _rate_limit_error(resp, wait, ceiling=self.ceiling)
            # Not a rate limit, so the status keeps its own error type; the
            # wait the server named rides along, since the caller has nothing
            # else to back off on once the SDK has refused to sleep it out.
            err = status_error(resp)
            if err.retry_after is None:
                err.retry_after = wait
            raise err
        raise _StreamRetry(resp.status_code, wait)

    def _too_long(self, wait: float, what: str) -> RateLimitError | None:
        if self.ceiling is None or wait <= self.ceiling:
            return None
        return RateLimitError(
            message=(
                f"SSE stream: {what} asked to wait {wait:.0f}s before "
                f"reconnecting, more than max_retry_after={self.ceiling:g}s"
            ),
            retry_after=wait,
        )

    def _server_asks(self, wait: float) -> None:
        err = self._too_long(wait, "the server")
        if err is not None:
            raise err
        self.server_wait = max(self.server_wait or 0.0, wait)

    def spend(self) -> bool:
        """Count one reconnect; ``True`` when the budget is now exhausted."""
        self.attempts += 1
        return self.max_reconnects is not None and self.attempts > self.max_reconnects

    def next_delay(self, now: float, rand: float) -> float:
        # The ``retry:`` field arrives on a healthy stream and only governs the
        # reconnect, so it is checked against the ceiling here, not on arrival.
        # (``server_wait`` never exceeds the ceiling: both of its sources raise.)
        err = self._too_long(self.retry_floor, "the SSE retry: field")
        if err is not None:
            raise err
        if self.opened_at is not None and now - self.opened_at >= _HEALTHY_CONNECTION_SECONDS:
            self.backoff = self.min_interval
        delay = min(self.backoff, _MAX_BACKOFF_SECONDS)
        delay *= 1.0 - _JITTER_FRACTION * min(max(rand, 0.0), 1.0)
        floor = max(self.retry_floor, self.server_wait or 0.0)
        self.backoff = min(max(self.backoff, _BASE_BACKOFF_SECONDS) * 2, _MAX_BACKOFF_SECONDS)
        return max(delay, floor)


# ── sync ────────────────────────────────────────────────────────────────────


def spot_stream(
    client: PolySimClient,
    crypto: Sequence[str] | None = None,
    *,
    crypto_source: str | None = None,
    condition_ids: Sequence[str] | None = None,
    background: bool = False,
    max_reconnects: int | None = None,
    reconnect_min_interval: float = _BASE_BACKOFF_SECONDS,
) -> Iterator[dict[str, Any]]:
    """Blocking iterator over the public ``/prices/stream`` SSE feed.

    Yields decoded events ``{"event": <type>, "data": <payload>}``. The event
    types that matter for Up/Down spot are ``crypto_price`` and
    ``crypto_price_batch`` (live underlying — the reason to use this over the
    WS); with ``condition_ids`` you also get ``snapshot`` / ``market_price`` /
    ``market_price_batch`` / ``orderbook`` / ``orderbook_batch``, plus periodic
    ``keepalive``. A new ``snapshot`` after a reconnect is the server re-seeding
    the subscription; see the module docstring for the reconnect contract.

    Args:
        crypto: symbols to filter (e.g. ``["BTC", "ETH"]``); omit for all.
        crypto_source: ``"chainlink"`` (authoritative for 5m/15m UpDown
            settlement) or ``"binance"`` (~10 Hz exchange ticks, denser for
            longer intervals); omit to receive both sources.
        condition_ids: market condition ids to also stream prices/books for.
        background: filter-only mode (skips priority CLOB polling) for passive
            consumers like portfolio PnL.
        max_reconnects: cap on reconnects over the stream's whole life, clean
            server closes included; ``None`` (the default) never gives up.
        reconnect_min_interval: starting back-off before a reconnect.
    """
    state = _Reconnect(
        min_interval=reconnect_min_interval,
        max_reconnects=max_reconnects,
        ceiling=_retry_after_ceiling(client),
    )
    url = resolve_url(client.base_url, "/prices/stream")
    base_headers = _sse_headers(client._api_key, DEFAULT_USER_AGENT)
    with httpx.Client(timeout=_stream_timeout()) as http:
        while True:
            state.connecting()
            try:
                params = _build_params(crypto, crypto_source, condition_ids, background)
                with http.stream(
                    "GET", url, params=params, headers=state.headers(base_headers)
                ) as resp:
                    if resp.is_error:
                        resp.read()
                        state.on_error_response(resp)
                    state.opened(time.monotonic())
                    buf: list[str] = []
                    for line in resp.iter_lines():
                        if line == "":
                            ev = state.on_block("\n".join(buf))
                            buf = []
                            if ev is not None:
                                yield ev
                        else:
                            buf.append(line)
                # The server closed the stream cleanly: still a reconnect.
                if state.spend():
                    return
            except _StreamRetry as exc:
                if state.spend():
                    # _StreamRetry is an internal marker; don't chain it into
                    # the user-facing traceback.
                    raise _exhausted_error(exc.status_code) from None
                if exc.retry_after is not None:
                    state.server_wait = max(state.server_wait or 0.0, exc.retry_after)
            except (httpx.TransportError, httpx.TimeoutException):
                if state.spend():
                    raise
            time.sleep(state.next_delay(time.monotonic(), random.random()))


# ── async ───────────────────────────────────────────────────────────────────


async def aspot_stream(
    client: AsyncPolySimClient,
    crypto: Sequence[str] | None = None,
    *,
    crypto_source: str | None = None,
    condition_ids: Sequence[str] | None = None,
    background: bool = False,
    max_reconnects: int | None = None,
    reconnect_min_interval: float = _BASE_BACKOFF_SECONDS,
) -> AsyncIterator[dict[str, Any]]:
    """Async twin of :func:`spot_stream`. See it for the full contract."""
    state = _Reconnect(
        min_interval=reconnect_min_interval,
        max_reconnects=max_reconnects,
        ceiling=_retry_after_ceiling(client),
    )
    url = resolve_url(client.base_url, "/prices/stream")
    base_headers = _sse_headers(client._api_key, DEFAULT_USER_AGENT)
    async with httpx.AsyncClient(timeout=_stream_timeout()) as http:
        while True:
            state.connecting()
            try:
                params = _build_params(crypto, crypto_source, condition_ids, background)
                async with http.stream(
                    "GET", url, params=params, headers=state.headers(base_headers)
                ) as resp:
                    if resp.is_error:
                        await resp.aread()
                        state.on_error_response(resp)
                    state.opened(time.monotonic())
                    buf: list[str] = []
                    async for line in resp.aiter_lines():
                        if line == "":
                            ev = state.on_block("\n".join(buf))
                            buf = []
                            if ev is not None:
                                yield ev
                        else:
                            buf.append(line)
                if state.spend():
                    return
            except _StreamRetry as exc:
                if state.spend():
                    raise _exhausted_error(exc.status_code) from None
                if exc.retry_after is not None:
                    state.server_wait = max(state.server_wait or 0.0, exc.retry_after)
            except (httpx.TransportError, httpx.TimeoutException):
                if state.spend():
                    raise
            await asyncio.sleep(state.next_delay(time.monotonic(), random.random()))


def _exhausted_error(status_code: int) -> Exception:
    """Build the terminal error raised when SSE reconnects are exhausted."""
    return ApiError(
        status_code=status_code,
        message=f"SSE stream failed after exhausting reconnects (HTTP {status_code})",
        code="SSE_RETRIES_EXHAUSTED",
    )


__all__ = ["spot_stream", "aspot_stream"]
