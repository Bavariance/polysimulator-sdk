"""Shared HTTP transport core for the PolySimulator SDK.

Both the synchronous :class:`~polysim_sdk.client.PolySimClient` and the
asynchronous :class:`~polysim_sdk.aio.AsyncPolySimClient` delegate every
network call through a transport defined here, so pacing, retry and error
mapping live in exactly one place. The drop-in ``polysim_clob_client``
parity layer holds a ``PolySimClient`` and therefore inherits the same
behaviour for free.

Behaviour:
* **Pacing** — a tiny floor gap between requests, raised to the server's own
  per-second limit as soon as a response names it
  (``X-RateLimit-Limit-Per-Second``: a free key's 2 req/s becomes one request
  every 0.55 s). When ``X-RateLimit-Remaining`` reaches 0, the next request
  waits for ``X-RateLimit-Reset`` instead of spending a ``429`` on the closed
  window. ``pace_from_headers=False`` keeps only the floor. Concurrent
  requests on one client (threads, ``asyncio.gather``) take turns: one at a
  time waits for its start, and the start recorded is the real one.
* **Retry** — transport errors and ``425/502/503/504`` are retried with
  exponential back-off; ``429`` honours ``Retry-After`` then raises
  :class:`RateLimitError` once ``max_retries`` is exhausted. A ``Retry-After``
  longer than ``max_retry_after`` (default 60 s) is not slept on at all: the
  call raises :class:`RateLimitError` at once, carrying the server's value.
  Every back-off wait is jittered, so clients that failed together do not
  retry in lockstep; a ``Retry-After`` is a floor the jitter only adds to.
* **Retry safety** — a write the server does not dedupe (``POST``/``PATCH``
  without ``retry_safe=True``) is never retried after a failure that may have
  reached the server (a read timeout, a dropped connection, ``502/503/504``):
  it raises :class:`OutcomeUnknownError` instead of risking a second key,
  wallet or reset. Failures that provably stopped before the server acted on
  the request (connect errors, ``425``, ``429``) are still retried.
* **Errors** — ``400/422`` raise :class:`ValidationError`; a ``401`` to a
  client built without an API key raises :class:`ApiKeyRequiredError`, which
  says where to get one; every other non-2xx raises :class:`ApiError`. Both
  the server's ``{error, code, message}`` shape and FastAPI's ``{detail}``
  shape are normalised, and ``x-request-id`` is captured for support.
"""

from __future__ import annotations

import asyncio
import logging
import math
import random
import re
import threading
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urljoin

import httpx

from polysim_sdk._version import DEFAULT_USER_AGENT
from polysim_sdk.exceptions import (
    FREE_TIER_DAILY_LIMIT_CODE,
    ApiError,
    ApiKeyRequiredError,
    DailyLimitReached,
    EdgeBlockedError,
    OutcomeUnknownError,
    RateLimitError,
    ValidationError,
    VenueUnavailableError,
)

_log = logging.getLogger("polysim_sdk")

DEFAULT_BASE_URL = "https://api.polysimulator.com"
DEFAULT_TIMEOUT_SECONDS = 15.0
DEFAULT_MAX_RETRIES = 3
BACKOFF_BASE_SECONDS = 1.5

#: The longest ``Retry-After`` the transport will sleep on inside a call. A
#: server asking for more (``Retry-After: 3600`` blocked a thread for an hour
#: inside an ordinary request, once per retry) gets a :class:`RateLimitError`
#: immediately instead, with ``retry_after`` set to what the server asked for.
#: Override per client with ``max_retry_after=``; ``None`` removes the ceiling.
DEFAULT_MAX_RETRY_AFTER_SECONDS = 60.0

# Even with the X-RateLimit headers reporting many requests remaining, hold to
# a tiny floor so a tight loop can't trip the per-second bucket before the
# first response has said what the bucket is.
DEFAULT_FLOOR_INTERVAL_SECONDS = 0.05

# Status codes treated as transient (retry with back-off). 425 = the
# Polymarket CLOB engine restart window.
_TRANSIENT_STATUS = (425, 502, 503, 504)

#: Methods a repeat cannot double-apply (RFC 9110 §9.2.2): sending one twice
#: leaves the server as one call would. ``POST`` and ``PATCH`` are retried after
#: an ambiguous failure only when the call is marked ``retry_safe``, which the
#: client does for the routes the server dedupes on their ``Idempotency-Key``.
_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})

#: Transport errors raised before the request left the client: no connection
#: was made (DNS, refused, TLS) or none came free in the pool. Retrying these
#: cannot double-apply anything, so even a write the server does not dedupe
#: is retried. Every other transport error (a read or write timeout, a dropped
#: connection) may have reached the server.
_NOT_SENT_ERRORS: tuple[type[Exception], ...] = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
)

#: Statuses with which the server refuses a request before acting on it (425:
#: CLOB restart window; 429: rate limit), so any method may be retried.
#: ``502``/``503``/``504`` are absent on purpose: a gateway can give up while
#: the origin goes on to commit the write.
_REFUSED_UNPROCESSED_STATUS = frozenset({425, 429})

#: Each back-off wait is drawn from ``[delay * (1 - JITTER_FRACTION), delay]``
#: ("equal jitter", as the WS helpers do), so clients that failed together do
#: not retry together. The un-jittered series is the upper bound.
JITTER_FRACTION = 0.5

#: A ``Retry-After`` is a floor. The 429 wait adds up to 10 % of it (at most
#: 1 s) on top, never less, so clients sharing a rate-limit window do not all
#: return on its first instant.
RATE_LIMIT_JITTER_FRACTION = 0.1
RATE_LIMIT_JITTER_MAX_SECONDS = 1.0

#: Once the server names its per-second limit N, request starts are spaced
#: ``PACING_MARGIN / N`` seconds apart. The limiter counts fixed clock-second
#: windows, so a gap slightly over 1/N keeps every window at N or fewer even
#: when network jitter bunches arrivals a little. Free tier (2 req/s): 0.55 s.
PACING_MARGIN = 1.1

#: The longest wait for a spent per-minute window to reopen. The reset header
#: names a clock-minute boundary, so the real wait is at most ~60 s; a skewed
#: clock must not stretch it further.
_MAX_WINDOW_WAIT_SECONDS = 61.0


def build_headers(api_key: str | None, user_agent: str) -> dict[str, str]:
    headers = {
        "Content-Type": "application/json",
        "User-Agent": user_agent,
    }
    # Omit the auth header entirely when there's no key, rather than sending an
    # empty ``X-API-Key:``. Two callers have no key: a client built without one
    # (public market data needs none), and the JWT-authed bootstrap flow
    # (:meth:`PolySimClient.bootstrap`), which carries ``Authorization: Bearer``.
    if api_key:
        headers["X-API-Key"] = api_key
    return headers


def resolve_url(base_url: str, path: str) -> str:
    return path if path.startswith("http") else urljoin(base_url + "/", path.lstrip("/"))


def safe_json(resp: httpx.Response) -> dict[str, Any]:
    """Decode a response body to a dict.

    Endpoints that return a top-level array (e.g. ``/v1/markets``) are wrapped
    under a ``_list`` sentinel so the rest of the client can keep treating
    every response as a dict and unwrap at the public-method level.
    """
    try:
        decoded = resp.json()
    except Exception:
        return {"raw": resp.text}
    if isinstance(decoded, dict):
        return decoded
    return {"_list": decoded}


def unwrap_list(result: dict[str, Any], *, keys: tuple[str, ...]) -> list[dict[str, Any]]:
    """Return the list inside a response that may be a bare array or a
    dict-with-list-key. Honours the ``_list`` sentinel from :func:`safe_json`
    plus the conventional ``markets``/``orders``/``items`` keys."""
    if "_list" in result and isinstance(result["_list"], list):
        return result["_list"]
    for key in keys:
        v = result.get(key)
        if isinstance(v, list):
            return v
    return []


def safe_error_message(resp: httpx.Response) -> str:
    body = safe_json(resp)
    message = body.get("message") or body.get("error") or body.get("detail")
    if isinstance(message, str):
        return message
    return resp.text or f"HTTP {resp.status_code}"


# Cloudflare-style edge errors carry a plain-text ``error code: 1XXX`` marker
# (1010 = blocked browser/UA signature, 1020 = access rule, etc.). We match the
# whole ``1XXX`` family so a tightened edge rule still surfaces cleanly.
_CF_EDGE_RE = re.compile(r"error code:\s*1\d{3}", re.IGNORECASE)


def _edge_block_code(resp: httpx.Response) -> str | None:
    """Return the Cloudflare ``error code: 1XXX`` string if this response looks
    like a CDN edge block, else ``None``.

    Guarded so our own JSON 403s are never misread: a JSON content-type, or a
    body that decodes to a dict, is treated as a real API error, not an edge
    block. The plain-text ``error code: 1XXX`` marker is the discriminator.
    """
    if "json" in resp.headers.get("content-type", "").lower():
        return None
    text = resp.text or ""
    match = _CF_EDGE_RE.search(text)
    return match.group(0) if match else None


#: Machine code for the venue-outage trading halt. A 503 carrying it is NOT
#: transient: PolySim has deliberately paused market and IOC/FOK orders because
#: Polymarket is down, and that lasts as long as the outage does (2 h 39 m on
#: 2026-09-03). Retrying it inside the transport would spend the retry budget
#: and then report ``RETRIES_EXHAUSTED``, hiding the one thing the caller needs
#: to know.
VENUE_UNAVAILABLE_CODE = "VENUE_UNAVAILABLE"

#: Fallback wait when neither the header nor the body names one. Matches the
#: server's ``venue_gate.VENUE_UNAVAILABLE_RETRY_AFTER``.
VENUE_UNAVAILABLE_RETRY_AFTER = 60.0


def _parse_retry_after(value: Any, *, now: datetime | None = None) -> float | None:
    """Seconds to wait, from a ``Retry-After`` in EITHER of its RFC 9110 forms.

    The field is ``delay-seconds / HTTP-date`` — a bare integer, OR an absolute
    timestamp such as ``Wed, 21 Oct 2026 07:28:00 GMT``. Parsing only the first
    and substituting a constant for the second is worse than it sounds: a caller
    backing off on the substituted value retries while the stated wait is still
    running, which on the venue halt means retrying straight back into an outage
    measured in hours, and on a 429 means hammering the bucket that just shed us.

    Returns ``None`` for absent, empty or genuinely unparseable input — which
    includes a non-finite number, since ``nan`` and ``inf`` are outside the
    ``delay-seconds`` grammar however readily ``float()`` accepts them — so each
    caller applies its own default rather than inheriting a shared one.

    An HTTP-date is resolved against ``now`` (UTC) and floored at zero: a date
    already in the past means "retry now", not "retry in the past". A date
    without a zone is read as GMT, which is what the field is defined to carry.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except (TypeError, ValueError):
        pass
    else:
        # ``delay-seconds`` is ``1*DIGIT``; ``float()`` is wider than the
        # grammar and also returns a non-finite value for ``nan``, ``inf``,
        # ``Infinity`` and for an exponent that merely overflows (``1e400``).
        # Neither is a number of seconds, and each failed in its own way: a
        # ``nan`` clamped to 0.0 below and retried instantly into the outage the
        # header was asking us to wait out, while an ``inf`` survived intact and
        # reached the caller's clock — ``time.sleep(inf)`` raises
        # ``OverflowError: timestamp too large to convert to C _PyTime_t`` on
        # the sync path and ``asyncio.sleep(inf)`` simply never wakes on the
        # async one. Unreadable is the honest answer, and it is the one the
        # documented fallback chain is built on: the body's ``retry_after``,
        # then the default.
        if math.isfinite(seconds):
            return max(0.0, seconds)
        return None
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if when is None:  # pragma: no cover - only on very old Pythons
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - (now or datetime.now(timezone.utc))).total_seconds())


def _is_venue_unavailable(resp: httpx.Response) -> bool:
    """True for the venue-outage 503, by machine code — never by prose.

    Prefers the ``X-Polysim-Code`` header (the docs-promised, always-exposed
    channel) and falls back to the body's ``error`` field, so this works
    against a proxy that strips response headers.
    """
    if resp.status_code != 503:
        return False
    header_code = (resp.headers.get("X-Polysim-Code") or "").strip()
    if header_code:
        return header_code == VENUE_UNAVAILABLE_CODE
    body = safe_json(resp)
    return body.get("error") == VENUE_UNAVAILABLE_CODE


def _venue_unavailable_error(resp: httpx.Response) -> VenueUnavailableError:
    """Build the typed error, preferring ``Retry-After`` over the body field.

    The header wins when it says anything we can read, in either RFC 9110 form.
    A header we cannot read falls through to the body's ``retry_after`` rather
    than straight to the default — the body is the channel that survives a proxy
    mangling headers, so it should also survive one mangling their contents.
    """
    payload = safe_json(resp)
    retry_after_s = _parse_retry_after(resp.headers.get("Retry-After"))
    if retry_after_s is None:
        retry_after_s = _parse_retry_after(payload.get("retry_after"))
    if retry_after_s is None:
        retry_after_s = VENUE_UNAVAILABLE_RETRY_AFTER
    return VenueUnavailableError(
        message=safe_error_message(resp),
        retry_after=retry_after_s,
        payload=payload,
        request_id=resp.headers.get("x-request-id"),
    )


def raise_for_status(resp: httpx.Response) -> None:
    """Map a non-2xx response to the right exception and raise it."""
    raise status_error(resp)


def status_error(resp: httpx.Response) -> ApiError:
    """The exception :func:`raise_for_status` raises for this response."""
    edge = _edge_block_code(resp)
    if edge is not None:
        return EdgeBlockedError(
            status_code=resp.status_code,
            message=(
                f"Request blocked at the CDN edge ({edge}). This is almost "
                "always a disallowed User-Agent — Python's stdlib urllib "
                "default (Python-urllib/x.y) is blocked at the edge. Use this "
                "SDK, requests, or httpx, or set a custom User-Agent header."
            ),
            code="EDGE_BLOCKED",
            payload={"raw": (resp.text or "")[:500]},
            request_id=resp.headers.get("x-request-id"),
        )
    payload = safe_json(resp)
    message = (
        payload.get("message")
        or payload.get("error")
        or payload.get("detail")
        or resp.reason_phrase
        or f"HTTP {resp.status_code}"
    )
    if isinstance(message, dict):
        message = message.get("message") or message.get("msg") or str(message)
    code = _response_code(resp, payload)
    request_id = resp.headers.get("x-request-id")

    if code == VENUE_UNAVAILABLE_CODE and resp.status_code == 503:
        return _venue_unavailable_error(resp)
    if resp.status_code in (400, 422):
        return ValidationError(
            status_code=resp.status_code,
            message=str(message),
            code=code,
            payload=payload,
            request_id=request_id,
        )
    return ApiError(
        status_code=resp.status_code,
        message=str(message),
        code=code,
        payload=payload,
        request_id=request_id,
    )


def _response_code(resp: httpx.Response, payload: dict[str, Any]) -> str | None:
    """The machine-readable error code of a non-2xx response, or ``None``."""
    code = payload.get("code") or payload.get("error")
    if isinstance(code, dict):
        code = code.get("code") or code.get("error")
    # The authoritative, docs-promised machine code rides in the
    # ``X-Polysim-Code`` response header (always exposed). The body's ``error``
    # field is the PM single-field shape — a human sentence, not a stable code
    # — so the header wins when present. We only fall back to the body-derived
    # value (the back-compat ``{error: <CODE>, message: <text>}`` inline shape)
    # when the header is absent. Header lookup is case-insensitive (httpx
    # ``Headers``); strip stray whitespace and ignore an empty value.
    header_code = (resp.headers.get("X-Polysim-Code") or "").strip()
    if header_code:
        code = header_code
    return code if isinstance(code, str) else None


def _needs_api_key(resp: httpx.Response, has_key: bool, headers: dict[str, str]) -> bool:
    """Whether this ``401`` means "you have no API key" rather than a bad one.

    True only for a client built without a key, on a request that carried no
    other credential: the bootstrap flow is keyless too, but it sends a Bearer
    JWT, so its ``401`` is about the token and keeps the server's own message.
    """
    return (
        resp.status_code == 401
        and not has_key
        and not any(name.lower() == "authorization" for name in headers)
    )


def _api_key_required_error(resp: httpx.Response) -> ApiKeyRequiredError:
    payload = safe_json(resp)
    return ApiKeyRequiredError(
        code=_response_code(resp, payload),
        payload=payload,
        request_id=resp.headers.get("x-request-id"),
    )


def _check_max_retry_after(max_retry_after: float | None) -> float | None:
    # ``nan`` compares false against every delay, so it would silently disable
    # the ceiling; ``inf`` does the same openly. ``None`` is the spelling for
    # "no ceiling", so both are refused rather than read as one.
    if max_retry_after is not None and (
        not math.isfinite(max_retry_after) or max_retry_after < 0
    ):
        raise ValueError(
            f"max_retry_after must be a finite number >= 0, or None for no "
            f"ceiling; got {max_retry_after!r}"
        )
    return max_retry_after


def _over_ceiling(retry_after: float, max_retry_after: float | None) -> bool:
    return max_retry_after is not None and retry_after > max_retry_after


def _rate_limit_error(
    resp: httpx.Response, retry_after: float, *, ceiling: float | None = None
) -> RateLimitError:
    """The terminal 429. ``ceiling`` is set when we refused to wait that long.

    A Free key's daily-order 429 becomes :class:`DailyLimitReached`, a
    :class:`RateLimitError` subclass whose message says when the allowance
    resets. The sync and async transports both build their 429 here.
    """
    payload = safe_json(resp)
    request_id = resp.headers.get("x-request-id")
    if payload.get("error") == FREE_TIER_DAILY_LIMIT_CODE:
        return DailyLimitReached(
            retry_after=retry_after, payload=payload, request_id=request_id
        )
    message = safe_error_message(resp)
    if ceiling is not None:
        message = (
            f"{message} (server asked to wait {retry_after:.0f}s, more than "
            f"max_retry_after={ceiling:g}s, so the SDK did not sleep; retry after "
            "retry_after seconds)"
        )
    return RateLimitError(
        message=message,
        retry_after=retry_after,
        payload=payload,
        request_id=request_id,
    )


def _retry_after_seconds(resp: httpx.Response) -> float:
    """The 429 back-off, in seconds. 1 s when the server names nothing readable.

    Same two-form parse as the halt path (:func:`_parse_retry_after`): a
    rate-limiter that answers with an HTTP-date used to be read as the 1 s
    default, which retried straight back into the window it had just shed us
    from.
    """
    parsed = _parse_retry_after(resp.headers.get("Retry-After"))
    return 1.0 if parsed is None else parsed


def _rate_limit_wait(
    retry_after: float, ceiling: float | None, rand: Callable[[], float]
) -> float:
    """How long to sleep on a 429 the caller has decided to wait out.

    ``Retry-After`` (floored at 0.1 s) is a floor; up to 10 % of it, at most
    1 s, is added on top. The total never exceeds the client's
    ``max_retry_after``, so a ``Retry-After`` right at the ceiling is slept on
    exactly.
    """
    floor = max(retry_after, 0.1)
    spread = min(retry_after * RATE_LIMIT_JITTER_FRACTION, RATE_LIMIT_JITTER_MAX_SECONDS)
    wait = floor + spread * _unit(rand())
    if ceiling is not None:
        wait = min(wait, max(ceiling, floor))
    return wait


def _equal_jitter(delay: float, rand: Callable[[], float]) -> float:
    """``delay`` shortened by a random share of up to :data:`JITTER_FRACTION`."""
    return delay * (1.0 - JITTER_FRACTION * _unit(rand()))


def _unit(value: float) -> float:
    return min(max(value, 0.0), 1.0)


def _transport_error_delay(attempt: int) -> float:
    """Un-jittered wait after a transport error on ``attempt`` (0-based)."""
    return (BACKOFF_BASE_SECONDS**attempt) * 0.5


def _transient_status_delay(attempt: int) -> float:
    """Un-jittered wait after a ``425/502/503/504`` on ``attempt`` (0-based)."""
    return BACKOFF_BASE_SECONDS**attempt


def _is_retry_safe(method: str, retry_safe: bool | None) -> bool:
    """Whether a failure that may have reached the server can be retried.

    ``retry_safe`` set by the caller wins: the client marks the writes the
    server dedupes on their ``Idempotency-Key`` (orders, split/merge,
    backtests) and the ones that are naturally repeatable (a rename, a WS
    token mint). Otherwise the HTTP method decides.
    """
    if retry_safe is not None:
        return retry_safe
    return method.upper() in _IDEMPOTENT_METHODS


def _outcome_unknown_error(
    method: str,
    path: str,
    *,
    resp: httpx.Response | None = None,
    exc: BaseException | None = None,
) -> OutcomeUnknownError:
    if resp is not None:
        return OutcomeUnknownError(
            method=method.upper(),
            path=path,
            cause=f"HTTP {resp.status_code}",
            status_code=resp.status_code,
            payload=safe_json(resp),
            request_id=resp.headers.get("x-request-id"),
        )
    cause = f"{type(exc).__name__}: {exc}" if exc is not None else "no response"
    return OutcomeUnknownError(method=method.upper(), path=path, cause=cause)


def _header_int(headers: Mapping[str, str], name: str) -> int | None:
    raw = headers.get(name)
    if raw is None:
        return None
    try:
        return int(str(raw).strip())
    except ValueError:
        return None


def _seconds_until_reset(headers: Mapping[str, str], wall_now: float) -> float | None:
    """Seconds until the per-minute window in ``X-RateLimit-Reset`` reopens.

    The header is a Unix epoch (the server's next minute boundary). It is
    compared with the server's own ``Date`` header when there is one, so a
    skewed local clock does not distort the wait; ``Date`` has whole-second
    resolution, which can only make the wait up to a second longer. A small
    value (below 10^9) is read as a delta in seconds rather than an epoch.
    The result is clamped to ``[0, _MAX_WINDOW_WAIT_SECONDS]``.
    """
    reset = _header_int(headers, "X-RateLimit-Reset")
    if reset is None or reset <= 0:
        return None
    if reset < 1_000_000_000:
        seconds = float(reset)
    else:
        server_now = wall_now
        date = headers.get("Date")
        if date:
            try:
                parsed = parsedate_to_datetime(date)
            except (TypeError, ValueError):
                parsed = None
            if parsed is not None:
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                server_now = parsed.timestamp()
        seconds = reset - server_now
    return min(max(seconds, 0.0), _MAX_WINDOW_WAIT_SECONDS)


class _RateLimitPacer:
    """When the next request may start, from the server's ``X-RateLimit-*``.

    Pure bookkeeping (no sleeping, no I/O) shared by both transports. It
    holds only facts: when the last request really went out
    (:meth:`started`, called with the time it went out) and what the server
    said. Nothing is reserved ahead of time. The transports take turns
    (one request at a time waits for its start, under a lock held across the
    sleep), look again after every sleep, and record the real start time. So
    a sleep that wakes late, a cancelled or interrupted wait, or a response
    that arrives during the sleep cannot leave the bookkeeping describing
    starts that never happened (reserving future slots instead is exactly the
    state in which those bugs hide).

    * ``X-RateLimit-Limit-Per-Second: N`` sets the gap between request starts
      to ``max(floor_interval, PACING_MARGIN / N)``.
    * ``X-RateLimit-Remaining: 0`` (the per-minute allowance) holds the next
      request until ``X-RateLimit-Reset``. That hold is skipped when it is
      longer than the client's ``max_retry_after``: the request then goes out
      and the server's ``429`` decides, exactly as it would without pacing.

    ``X-RateLimit-Remaining-Per-Second`` is deliberately not used. The window
    is a fixed clock second whose phase the client cannot see, so the only
    safe reading of "0 left" would be "wait a full second", which halves a
    free key's throughput every time two spaced requests share a window. The
    spacing above already keeps one client inside the limit.
    """

    def __init__(self, floor_interval: float, *, enabled: bool) -> None:
        self.floor_interval = floor_interval
        self.enabled = enabled
        self.interval = floor_interval
        self.window_open_at = 0.0
        #: The latest start the next one is spaced from: the last request that
        #: really went out, or a later slot a no-wait request reserved.
        self.last_start: float | None = None
        #: When the last request really went out (reservations excluded). A
        #: woken reservation backs off only for this, never for another
        #: reservation, so two sleeping reservations cannot keep pushing each
        #: other later.
        self.last_out: float | None = None

    def earliest_start(self, now: float, ceiling: float | None) -> float:
        """The earliest monotonic time the next request may go out (``<= now``: at once).

        Recomputing it with unchanged state gives the identical value, so a
        transport can tell "woke a hair early" (same value: go) from "the
        server moved the start later while I slept" (larger value: wait again).
        """
        earliest = now
        if self.last_start is not None:
            earliest = max(earliest, self.last_start + self.interval)
        window_wait = self.window_open_at - now
        if window_wait > 0 and (ceiling is None or window_wait <= ceiling):
            earliest = max(earliest, self.window_open_at)
        return earliest

    def wait(self, now: float, ceiling: float | None) -> float:
        """Seconds until :meth:`earliest_start` (never negative)."""
        return max(self.earliest_start(now, ceiling) - now, 0.0)

    def started(self, at: float) -> None:
        """A request went out at ``at`` (the real time, after any wait)."""
        self.last_start = at
        self.last_out = at

    def _claim(self, slot: float) -> None:
        """A no-wait request will go out at ``slot`` (a reservation, not a start)."""
        self.last_start = slot

    def reserve(self, now: float) -> tuple[float, float | None]:
        """Claim the next per-second slot now, for a request that sleeps until it.

        Returns ``(slot, previous last start)``. Claimed before the sleep, so
        a request pacing meanwhile is spaced one interval after ``slot`` rather
        than computing the same start. Ignores a spent minute window (the
        no-wait path's rule).
        """
        previous = self.last_start
        slot = self.earliest_start(now, 0.0)
        if slot <= now:
            self.started(slot)  # goes out at once, without sleeping
        else:
            self._claim(slot)
        return slot, previous

    def release(self, slot: float, previous: float | None) -> None:
        """Undo :meth:`reserve` when its sleep was interrupted (nothing went out)."""
        if self.last_start == slot:
            self.last_start = previous

    def woke(self, slot: float, now: float) -> bool:
        """The reserved request woke at ``now``: may it go out now?

        ``True`` records the real start (a late wakeup moves it to ``now``).
        ``False`` means a request really went out after this reservation
        while it slept and lies within one interval of ``now`` (one that
        paced one interval after ``slot`` and went first because this wakeup
        was late): the caller reserves again and sleeps the rest.

        Only a real start makes it back off. Another reservation made while
        this one slept was spaced after ``slot``, so it is no reason to wait:
        backing off for it would let two concurrent heartbeats push each
        other later forever (each new reservation overwrites the other's).
        That later reservation stays recorded, so the next request is still
        spaced after it.

        A wakeup a hair before ``slot`` counts as on time (as it would through
        :meth:`earliest_start`): the start is recorded at ``slot``.
        """
        at = max(now, slot)
        if self.last_out is not None and at < self.last_out + self.interval:
            return False
        if self.last_start is None or at > self.last_start:
            self.last_start = at
        self.last_out = at
        return True

    def observe(self, headers: Mapping[str, str], now: float, wall_now: float) -> None:
        if not self.enabled:
            return
        per_second = _header_int(headers, "X-RateLimit-Limit-Per-Second")
        if per_second is not None and per_second > 0:
            self.interval = max(self.floor_interval, PACING_MARGIN / per_second)
        remaining = _header_int(headers, "X-RateLimit-Remaining")
        if remaining is not None and remaining <= 0:
            wait = _seconds_until_reset(headers, wall_now)
            if wait:
                self.window_open_at = max(self.window_open_at, now + wait)


def _exhausted_error(
    method: str,
    path: str,
    max_retries: int,
    last_error: Exception | None,
    last_status: int,
) -> ApiError:
    if last_error is not None:
        return ApiError(
            status_code=0,
            message=f"Network error after {max_retries + 1} attempts: {last_error}",
            code="NETWORK_ERROR",
        )
    return ApiError(
        status_code=last_status,
        message=(
            f"Exhausted retries for {method} {path}"
            + (f" (last status {last_status})" if last_status else "")
        ),
        code="RETRIES_EXHAUSTED",
    )


class SyncTransport:
    """Owns an ``httpx.Client`` and applies pacing + retry + error mapping."""

    def __init__(
        self,
        api_key: str | None,
        base_url: str,
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        floor_interval: float = DEFAULT_FLOOR_INTERVAL_SECONDS,
        user_agent: str = DEFAULT_USER_AGENT,
        max_retry_after: float | None = DEFAULT_MAX_RETRY_AFTER_SECONDS,
        pace_from_headers: bool = True,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._has_key = bool(api_key)
        self._max_retries = max_retries
        self._max_retry_after = _check_max_retry_after(max_retry_after)
        self._floor_interval = floor_interval
        self._pacer = _RateLimitPacer(floor_interval, enabled=pace_from_headers)
        # Two locks. ``_pace_turn`` lets one thread at a time wait for its
        # start and is held across that sleep, so threads sharing one client
        # go out one interval apart instead of in one burst. ``_pace_lock``
        # guards the pacer's bookkeeping only and is never held across a
        # sleep, so a thread recording its response's headers never waits
        # behind another thread's pacing sleep.
        self._pace_turn = threading.Lock()
        self._pace_lock = threading.Lock()
        #: Jitter source (test seam): a callable returning a float in [0, 1).
        #: Looked up per call, so patching ``random.random`` also reaches it.
        self._rand: Callable[[], float] = lambda: random.random()
        self._http = httpx.Client(
            base_url=self.base_url,
            headers=build_headers(api_key, user_agent),
            timeout=httpx.Timeout(timeout, connect=5.0),
            limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
        )

    def close(self) -> None:
        self._http.close()

    def _pace(self, *, wait_on_rate_limit: bool = True) -> None:
        # Wait for this request's turn, then until the pacer allows a start,
        # looking again after every sleep: another thread's response may have
        # spent the minute window meanwhile. The start recorded is the real
        # time the request goes out, so a late wakeup spaces the next request
        # from when this one really left. An interrupted sleep (Ctrl-C)
        # records nothing.
        # No waiting out a spent minute window when the caller cannot afford
        # to: the request goes out and a 429 surfaces at once instead.
        if not wait_on_rate_limit:
            # Nor does it queue for the turn: the turn is held across another
            # request's sleep, which can be a whole minute window. Only the
            # per-second spacing (one interval at most) is kept.
            # The slot is reserved before sleeping, so a request that paces
            # while this one sleeps spaces itself after it instead of going
            # out in the same instant.
            # A late wakeup looks again: a request that went out meanwhile
            # within one interval of now is waited out (one interval at most
            # per round), and the next slot is reserved the same way.
            with self._pace_lock:
                now = time.monotonic()
                slot, previous = self._pacer.reserve(now)
            while slot > now:
                try:
                    time.sleep(slot - now)
                except BaseException:
                    with self._pace_lock:
                        self._pacer.release(slot, previous)
                    raise
                with self._pace_lock:
                    now = time.monotonic()
                    if self._pacer.woke(slot, now):
                        return
                    slot, previous = self._pacer.reserve(now)
            return
        ceiling = self._max_retry_after
        with self._pace_turn:
            target: float | None = None
            while True:
                with self._pace_lock:
                    now = time.monotonic()
                    earliest = self._pacer.earliest_start(now, ceiling)
                    if earliest <= now or (target is not None and earliest <= target):
                        self._pacer.started(now)
                        return
                target = earliest
                time.sleep(earliest - now)

    def _observe(self, resp: httpx.Response) -> None:
        with self._pace_lock:
            self._pacer.observe(resp.headers, time.monotonic(), time.time())

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        idempotency_key: str | None = None,
        extra_headers: dict[str, str] | None = None,
        raw: bool = False,
        retry_safe: bool | None = None,
        wait_on_rate_limit: bool = True,
        response_headers: dict[str, str] | None = None,
    ) -> Any:
        """Send one API call with pacing, retries and error mapping.

        ``retry_safe`` says whether a failure that may have reached the server
        (a read timeout, a dropped connection, ``502/503/504``) can be retried.
        ``None`` (the default) decides by method: ``GET``/``HEAD``/``OPTIONS``/
        ``PUT``/``DELETE`` yes, ``POST``/``PATCH`` no. Pass ``True`` only for a
        call the server dedupes or that is harmless to repeat; otherwise such a
        failure raises :class:`OutcomeUnknownError`.

        ``wait_on_rate_limit=False`` is for calls with a deadline shorter than
        a rate-limit wait (order heartbeats): the request does not wait out a
        spent minute window nor queue behind other requests' pacing sleeps
        (only the per-second spacing applies), and a ``429`` raises :class:`RateLimitError` at
        once (``retry_after`` set) instead of sleeping and retrying.

        ``response_headers``, when given, receives the successful response's
        headers (names lower-cased).
        """
        url = resolve_url(self.base_url, path)
        headers: dict[str, str] = dict(extra_headers) if extra_headers else {}
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        safe = _is_retry_safe(method, retry_safe)

        last_error: Exception | None = None
        last_status = 0
        for attempt in range(self._max_retries + 1):
            final = attempt >= self._max_retries
            self._pace(wait_on_rate_limit=wait_on_rate_limit)
            try:
                resp = self._http.request(
                    method, url, params=params, json=json_body, headers=headers or None
                )
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                if not safe and not isinstance(exc, _NOT_SENT_ERRORS):
                    raise _outcome_unknown_error(method, path, exc=exc) from exc
                last_error, last_status = exc, 0
                if final:
                    break
                wait = _equal_jitter(_transport_error_delay(attempt), self._rand)
                _log.warning("transport error: %s (sleep %.2fs, attempt %d)", exc, wait, attempt)
                time.sleep(wait)
                continue

            last_error = None
            self._observe(resp)

            # Checked BEFORE the transient branch: a venue-outage 503 is a
            # deliberate halt, not a wobble, and must surface immediately.
            if _is_venue_unavailable(resp):
                raise _venue_unavailable_error(resp)

            if resp.status_code in _TRANSIENT_STATUS:
                if not safe and resp.status_code not in _REFUSED_UNPROCESSED_STATUS:
                    raise _outcome_unknown_error(method, path, resp=resp)
                last_status = resp.status_code
                if final:
                    break
                wait = _equal_jitter(_transient_status_delay(attempt), self._rand)
                _log.info(
                    "transient %d on %s %s — retrying in %.2fs",
                    resp.status_code,
                    method,
                    url,
                    wait,
                )
                time.sleep(wait)
                continue

            if resp.status_code == 429:
                retry_after = _retry_after_seconds(resp)
                if _over_ceiling(retry_after, self._max_retry_after):
                    raise _rate_limit_error(resp, retry_after, ceiling=self._max_retry_after)
                if not final and wait_on_rate_limit:
                    wait = _rate_limit_wait(retry_after, self._max_retry_after, self._rand)
                    _log.info("429 on %s %s — sleeping %.2fs", method, url, wait)
                    time.sleep(wait)
                    continue
                raise _rate_limit_error(resp, retry_after)

            if resp.is_error:
                if _needs_api_key(resp, self._has_key, headers):
                    raise _api_key_required_error(resp)
                raise_for_status(resp)

            if response_headers is not None:
                response_headers.update((k.lower(), v) for k, v in resp.headers.items())
            return resp.text if raw else safe_json(resp)

        raise _exhausted_error(method, path, self._max_retries, last_error, last_status)


class AsyncTransport:
    """Async twin of :class:`SyncTransport` over ``httpx.AsyncClient``."""

    def __init__(
        self,
        api_key: str | None,
        base_url: str,
        *,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        floor_interval: float = DEFAULT_FLOOR_INTERVAL_SECONDS,
        user_agent: str = DEFAULT_USER_AGENT,
        max_retry_after: float | None = DEFAULT_MAX_RETRY_AFTER_SECONDS,
        pace_from_headers: bool = True,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._has_key = bool(api_key)
        self._max_retries = max_retries
        self._max_retry_after = _check_max_retry_after(max_retry_after)
        self._floor_interval = floor_interval
        self._pacer = _RateLimitPacer(floor_interval, enabled=pace_from_headers)
        # One request at a time waits for its start (see ``_pace``).
        self._pace_turn = asyncio.Lock()
        #: Jitter source (test seam): a callable returning a float in [0, 1).
        #: Looked up per call, so patching ``random.random`` also reaches it.
        self._rand: Callable[[], float] = lambda: random.random()
        self._http = httpx.AsyncClient(
            base_url=self.base_url,
            headers=build_headers(api_key, user_agent),
            timeout=httpx.Timeout(timeout, connect=5.0),
            limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _pace(self, *, wait_on_rate_limit: bool = True) -> None:
        # The sync twin's turn-taking: one request at a time waits for its
        # start, under a lock held across the sleep, so ``asyncio.gather``-ed
        # requests go out one interval apart instead of in one burst. After
        # every sleep it looks again (a response that arrived meanwhile may
        # have spent the minute window), and it records the real start, so a
        # busy event loop that wakes the sleep late cannot send the next
        # requests together. A cancelled wait records nothing.
        if not wait_on_rate_limit:
            # The sync twin's no-wait path: no turn queue (held across other
            # requests' window sleeps), only the per-second spacing.
            # And its late-wakeup recheck.
            now = time.monotonic()
            slot, previous = self._pacer.reserve(now)
            while slot > now:
                try:
                    await asyncio.sleep(slot - now)
                except BaseException:
                    self._pacer.release(slot, previous)
                    raise
                now = time.monotonic()
                if self._pacer.woke(slot, now):
                    return
                slot, previous = self._pacer.reserve(now)
            return
        ceiling = self._max_retry_after
        async with self._pace_turn:
            target: float | None = None
            while True:
                now = time.monotonic()
                earliest = self._pacer.earliest_start(now, ceiling)
                if earliest <= now or (target is not None and earliest <= target):
                    self._pacer.started(now)
                    return
                target = earliest
                await asyncio.sleep(earliest - now)

    def _observe(self, resp: httpx.Response) -> None:
        # No await between read and write, so no lock is needed on one loop.
        self._pacer.observe(resp.headers, time.monotonic(), time.time())

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        idempotency_key: str | None = None,
        extra_headers: dict[str, str] | None = None,
        raw: bool = False,
        retry_safe: bool | None = None,
        wait_on_rate_limit: bool = True,
        response_headers: dict[str, str] | None = None,
    ) -> Any:
        """Async twin of :meth:`SyncTransport.request`; same ``retry_safe`` and
        ``wait_on_rate_limit`` rules."""
        url = resolve_url(self.base_url, path)
        headers: dict[str, str] = dict(extra_headers) if extra_headers else {}
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        safe = _is_retry_safe(method, retry_safe)

        last_error: Exception | None = None
        last_status = 0
        for attempt in range(self._max_retries + 1):
            final = attempt >= self._max_retries
            await self._pace(wait_on_rate_limit=wait_on_rate_limit)
            try:
                resp = await self._http.request(
                    method, url, params=params, json=json_body, headers=headers or None
                )
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                if not safe and not isinstance(exc, _NOT_SENT_ERRORS):
                    raise _outcome_unknown_error(method, path, exc=exc) from exc
                last_error, last_status = exc, 0
                if final:
                    break
                wait = _equal_jitter(_transport_error_delay(attempt), self._rand)
                _log.warning("transport error: %s (sleep %.2fs, attempt %d)", exc, wait, attempt)
                await asyncio.sleep(wait)
                continue

            last_error = None
            self._observe(resp)

            # Checked BEFORE the transient branch — see the sync twin.
            if _is_venue_unavailable(resp):
                raise _venue_unavailable_error(resp)

            if resp.status_code in _TRANSIENT_STATUS:
                if not safe and resp.status_code not in _REFUSED_UNPROCESSED_STATUS:
                    raise _outcome_unknown_error(method, path, resp=resp)
                last_status = resp.status_code
                if final:
                    break
                wait = _equal_jitter(_transient_status_delay(attempt), self._rand)
                _log.info(
                    "transient %d on %s %s — retrying in %.2fs",
                    resp.status_code,
                    method,
                    url,
                    wait,
                )
                await asyncio.sleep(wait)
                continue

            if resp.status_code == 429:
                retry_after = _retry_after_seconds(resp)
                if _over_ceiling(retry_after, self._max_retry_after):
                    raise _rate_limit_error(resp, retry_after, ceiling=self._max_retry_after)
                if not final and wait_on_rate_limit:
                    wait = _rate_limit_wait(retry_after, self._max_retry_after, self._rand)
                    _log.info("429 on %s %s — sleeping %.2fs", method, url, wait)
                    await asyncio.sleep(wait)
                    continue
                raise _rate_limit_error(resp, retry_after)

            if resp.is_error:
                if _needs_api_key(resp, self._has_key, headers):
                    raise _api_key_required_error(resp)
                raise_for_status(resp)

            if response_headers is not None:
                response_headers.update((k.lower(), v) for k, v in resp.headers.items())
            return resp.text if raw else safe_json(resp)

        raise _exhausted_error(method, path, self._max_retries, last_error, last_status)
