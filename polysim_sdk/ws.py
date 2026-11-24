"""WebSocket streaming helpers for the PolySimulator real-time API.

The flow for every stream is the same:

1. Mint a short-lived (60s) WS JWT via ``POST /v1/keys/ws-token``.
2. Open ``wss://<host>/v1/ws/<channel>?token=<jwt>``.
3. (prices) send a subscribe frame naming the markets you want.
4. Yield decoded JSON events until the socket closes, then reconnect with a
   freshly-minted token and capped exponential back-off.

Every reconnect is counted against ``max_reconnects`` and waits out the
back-off first, whatever caused it: a socket error, a clean close by the
server, or a token mint that failed with a retryable error (``429``, ``5xx``,
or a network error). A ``401`` / ``403`` (bad or revoked key) and any other
``4xx`` raise immediately — retrying cannot fix them. The back-off starts at
0.5 s, doubles to a 30 s ceiling, and resets once a connection has stayed open
for 10 s. Each wait is randomly shortened by up to half (the series itself is
unchanged), so the many sockets one server-side worker recycle closes at once
do not all re-mint and reconnect on the same instant.

When ``max_reconnects`` is spent, the last error is raised; if the last event
was a clean close, the stream simply ends.

A ``429`` from the token mint carries the server's ``Retry-After``: the stream
waits at least that long before reconnecting, and raises the ``RateLimitError``
instead when it exceeds the client's ``max_retry_after`` (default 60 s), rather
than re-minting every 30 s until a long quota window resets.

Async generators are the primary interface; thin synchronous wrappers drive a
private event loop so blocking strategy code can ``for event in
prices_stream(...)`` directly.

The exact subscribe-frame and event shapes follow the server's native
``/v1/ws/prices`` and ``/v1/ws/executions`` channels. Pass ``subscribe=`` to
override the frame if the server expects a different envelope (e.g. the
PM-compat ``/v1/ws/market`` channel).
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterator,
    Sequence,
)
from typing import TYPE_CHECKING, Any

import websockets

from polysim_sdk._http import DEFAULT_MAX_RETRY_AFTER_SECONDS
from polysim_sdk.exceptions import ApiError

if TYPE_CHECKING:
    from polysim_sdk.aio import AsyncPolySimClient
    from polysim_sdk.client import PolySimClient

_MAX_BACKOFF_SECONDS = 30.0
_BASE_BACKOFF_SECONDS = 0.5
#: A connection that stays open at least this long resets the back-off. A
#: successful handshake alone does not: a server that accepts and immediately
#: closes would otherwise be reconnected to at the base delay forever.
_HEALTHY_CONNECTION_SECONDS = 10.0
#: Each back-off wait is drawn from ``[delay * (1 - _JITTER_FRACTION), delay]``
#: ("equal jitter"). Bounded above by the documented series, so jitter can only
#: make a reconnect sooner, never later; a server's ``Retry-After`` still floors it.
_JITTER_FRACTION = 0.5


def _retry_after_ceiling(client: Any) -> float | None:
    """The client's own ``max_retry_after`` (``None`` = no ceiling)."""
    transport = getattr(client, "_transport", None)
    return getattr(transport, "_max_retry_after", DEFAULT_MAX_RETRY_AFTER_SECONDS)


def _is_retryable_mint_error(exc: ApiError) -> bool:
    """Whether a failed ``ws_token()`` call is worth another attempt.

    ``status_code`` 0 is the transport's ``NETWORK_ERROR`` (it already retried
    the connection and gave up); ``429`` is a rate limit; ``425`` and ``5xx``
    are the transient statuses the HTTP transport itself retries. Everything
    else — above all ``401`` / ``403`` for a bad or revoked key — is permanent.
    """
    status = exc.status_code
    return status == 0 or status in (425, 429) or status >= 500


def _exhausted(attempts: int, max_reconnects: int | None) -> bool:
    return max_reconnects is not None and attempts > max_reconnects


def _ws_base(base_url: str) -> str:
    if base_url.startswith("https://"):
        return "wss://" + base_url[len("https://") :]
    if base_url.startswith("http://"):
        return "ws://" + base_url[len("http://") :]
    return base_url


def _extract_token(resp: dict[str, Any]) -> str:
    for key in ("token", "ws_token", "access_token", "jwt"):
        val = resp.get(key)
        if isinstance(val, str) and val:
            return val
    raise ValueError(f"ws-token response had no recognisable token field: {list(resp)}")


def _default_subscribe(condition_ids: Sequence[str] | None) -> dict[str, Any] | None:
    # The backend ``/v1/ws/prices`` subscribe dispatch only recognises the
    # ``markets`` (PolySim-native) and ``conditions`` (PM-compat) keys. Any
    # other key — the legacy ``condition_ids`` included — falls through to the
    # else branch, subscribes nothing, and acks ``{"type":"subscribed",
    # "markets":[]}`` → the socket stays open but never delivers a single tick.
    # PolySim broadcasts by condition_id, so the values are condition_ids; only
    # the *envelope key* must be ``markets``.
    if not condition_ids:
        return None
    return {"action": "subscribe", "markets": list(condition_ids)}


# ── Async core ──────────────────────────────────────────────────────────


async def _astream(
    *,
    ws_base: str,
    channel: str,
    mint_token: Callable[[], Awaitable[dict[str, Any]]],
    subscribe: dict[str, Any] | None,
    max_reconnects: int | None,
    max_retry_after: float | None = DEFAULT_MAX_RETRY_AFTER_SECONDS,
    sleep: Callable[[float], Awaitable[Any]] | None = None,
    connect: Callable[..., Any] | None = None,
    clock: Callable[[], float] | None = None,
    jitter: Callable[[], float] | None = None,
) -> AsyncGenerator[dict[str, Any], None]:
    """The reconnect loop behind every public stream.

    ``sleep``, ``connect``, ``clock`` and ``jitter`` are test seams (default
    ``asyncio.sleep``, ``websockets.connect``, ``time.monotonic`` and
    ``random.random``). They are resolved per call rather than bound as
    parameter defaults, so a monkeypatched module attribute is still honoured.
    """
    sleep_fn = asyncio.sleep if sleep is None else sleep
    connect_fn = websockets.connect if connect is None else connect
    now = time.monotonic if clock is None else clock
    rand: Callable[[], float] = random.random if jitter is None else jitter
    attempts = 0
    backoff = _BASE_BACKOFF_SECONDS
    while True:
        opened_at: float | None = None
        server_wait: float | None = None
        try:
            token = _extract_token(await mint_token())
            url = f"{ws_base}/v1/ws/{channel}?token={token}"
            async with connect_fn(url, ping_interval=20, ping_timeout=20) as ws:
                opened_at = now()
                if subscribe is not None:
                    await ws.send(json.dumps(subscribe))
                async for raw in ws:
                    try:
                        yield json.loads(raw)
                    except (ValueError, TypeError):
                        yield {"raw": raw}
            # The server closed the socket cleanly. Reconnecting is still a
            # reconnect: it is counted and it waits out the back-off. It used to
            # do neither, so a server that kept closing was re-dialled in a tight
            # loop that ``max_reconnects`` could not stop.
            attempts += 1
            if _exhausted(attempts, max_reconnects):
                return
        except ApiError as exc:
            # The token mint failed. A rate limit, a 5xx or a network error is a
            # reconnect like any other; a bad key (401/403) is not.
            if not _is_retryable_mint_error(exc):
                raise
            # A 429 names when the limit resets. Wait at least that long; past
            # the client's ``max_retry_after`` ceiling (a monthly quota can reset
            # next month) raise instead of re-minting every 30 s until then.
            retry_after = getattr(exc, "retry_after", None)
            if retry_after is not None:
                if max_retry_after is not None and retry_after > max_retry_after:
                    raise
                server_wait = float(retry_after)
            attempts += 1
            if _exhausted(attempts, max_reconnects):
                raise
        except (OSError, websockets.WebSocketException):
            attempts += 1
            if _exhausted(attempts, max_reconnects):
                raise
        if opened_at is not None and now() - opened_at >= _HEALTHY_CONNECTION_SECONDS:
            backoff = _BASE_BACKOFF_SECONDS
        delay = min(backoff, _MAX_BACKOFF_SECONDS)
        delay *= 1.0 - _JITTER_FRACTION * min(max(rand(), 0.0), 1.0)
        if server_wait is not None:
            delay = max(delay, server_wait)
        await sleep_fn(delay)
        backoff = min(backoff * 2, _MAX_BACKOFF_SECONDS)


async def aprices_stream(
    client: AsyncPolySimClient,
    condition_ids: Sequence[str] | None = None,
    *,
    subscribe: dict[str, Any] | None = None,
    max_reconnects: int | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Async: yield real-time price events from ``/v1/ws/prices``.

    ``max_reconnects`` caps how many times the stream reconnects over its
    whole life (``None``, the default, never gives up). Every reconnect counts,
    whatever caused it; see the module docstring for the back-off and for what
    happens when the budget runs out.
    """
    frame = subscribe if subscribe is not None else _default_subscribe(condition_ids)
    async for event in _astream(
        ws_base=_ws_base(client.base_url),
        channel="prices",
        mint_token=client.ws_token,
        subscribe=frame,
        max_reconnects=max_reconnects,
        max_retry_after=_retry_after_ceiling(client),
    ):
        yield event


async def aexecutions_stream(
    client: AsyncPolySimClient,
    *,
    subscribe: dict[str, Any] | None = None,
    max_reconnects: int | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Async: yield real-time fill/execution events from ``/v1/ws/executions``.

    ``max_reconnects`` caps how many times the stream reconnects over its
    whole life (``None``, the default, never gives up). Every reconnect counts,
    whatever caused it; see the module docstring for the back-off and for what
    happens when the budget runs out.
    """
    async for event in _astream(
        ws_base=_ws_base(client.base_url),
        channel="executions",
        mint_token=client.ws_token,
        subscribe=subscribe,
        max_reconnects=max_reconnects,
        max_retry_after=_retry_after_ceiling(client),
    ):
        yield event


# ── Sync bridge ─────────────────────────────────────────────────────────


def _drive(agen: AsyncGenerator[dict[str, Any], None]) -> Iterator[dict[str, Any]]:
    """Pump an async generator from synchronous code via a private loop."""
    loop = asyncio.new_event_loop()
    try:
        while True:
            try:
                yield loop.run_until_complete(agen.__anext__())
            except StopAsyncIteration:
                return
    finally:
        loop.run_until_complete(agen.aclose())
        loop.close()


def prices_stream(
    client: PolySimClient,
    condition_ids: Sequence[str] | None = None,
    *,
    subscribe: dict[str, Any] | None = None,
    max_reconnects: int | None = None,
) -> Iterator[dict[str, Any]]:
    """Blocking: yield real-time price events from ``/v1/ws/prices``.

    Takes the sync :class:`PolySimClient`; only its ``base_url`` and
    ``ws_token`` are used, both bridged onto the private event loop.

    ``max_reconnects`` caps how many times the stream reconnects over its
    whole life (``None``, the default, never gives up). Every reconnect counts,
    whatever caused it; see the module docstring for the back-off and for what
    happens when the budget runs out.
    """
    frame = subscribe if subscribe is not None else _default_subscribe(condition_ids)

    async def _mint() -> dict[str, Any]:
        return client.ws_token()

    return _drive(
        _astream(
            ws_base=_ws_base(client.base_url),
            channel="prices",
            mint_token=_mint,
            subscribe=frame,
            max_reconnects=max_reconnects,
        max_retry_after=_retry_after_ceiling(client),
        )
    )


def executions_stream(
    client: PolySimClient,
    *,
    subscribe: dict[str, Any] | None = None,
    max_reconnects: int | None = None,
) -> Iterator[dict[str, Any]]:
    """Blocking: yield real-time fill/execution events from ``/v1/ws/executions``.

    ``max_reconnects`` caps how many times the stream reconnects over its
    whole life (``None``, the default, never gives up). Every reconnect counts,
    whatever caused it; see the module docstring for the back-off and for what
    happens when the budget runs out.
    """

    async def _mint() -> dict[str, Any]:
        return client.ws_token()

    return _drive(
        _astream(
            ws_base=_ws_base(client.base_url),
            channel="executions",
            mint_token=_mint,
            subscribe=subscribe,
            max_reconnects=max_reconnects,
        max_retry_after=_retry_after_ceiling(client),
        )
    )


__all__ = [
    "aprices_stream",
    "aexecutions_stream",
    "prices_stream",
    "executions_stream",
]
