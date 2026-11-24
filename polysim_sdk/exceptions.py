"""Exception hierarchy.

All SDK errors derive from ``PolySimError`` so callers can catch the
whole tree with a single ``except PolySimError`` and still get
fine-grained classes (rate-limit vs. invalid request vs. server error)
when they want them.
"""

from __future__ import annotations

from typing import Any


class PolySimError(Exception):
    """Base class for every error this SDK raises.

    ``status_code`` is the HTTP status for errors from a response
    (:class:`ApiError` and its subclasses set it) and ``None`` for errors the
    SDK raises before or without a request, so a generic
    ``except PolySimError as exc: ... exc.status_code`` handler works for
    every error in the tree.
    """

    status_code: int | None = None


class ApiError(PolySimError):
    """The server returned a non-2xx response.

    ``status_code`` is the HTTP status; ``code`` is the
    ``error.code`` field from the JSON body (e.g. ``"INVALID_KEY"``,
    ``"INSUFFICIENT_BALANCE"``); ``payload`` is the full body.

    ``retry_after`` is the wait in seconds the server named, on the errors
    that carry one: always on :class:`RateLimitError` and
    :class:`VenueUnavailableError`, and on any status an SSE stream refused to
    wait out because it was longer than ``max_retry_after`` (a ``503`` with
    ``Retry-After: 3600``). ``None`` when the server named no wait.
    """

    status_code: int
    retry_after: float | None = None

    def __init__(
        self,
        status_code: int,
        message: str,
        *,
        code: str | None = None,
        payload: dict[str, Any] | None = None,
        request_id: str | None = None,
    ) -> None:
        self.status_code = status_code
        self.code = code
        self.payload = payload or {}
        self.request_id = request_id
        suffix = f" [code={code}]" if code else ""
        rid = f" [request_id={request_id}]" if request_id else ""
        super().__init__(f"HTTP {status_code}: {message}{suffix}{rid}")


#: What a client built without an API key says when the server answers ``401``.
API_KEY_REQUIRED_MESSAGE = (
    "This call needs an API key. Create one at https://polysimulator.com/console "
    "and set POLYSIM_API_KEY."
)


class ApiKeyRequiredError(ApiError):
    """HTTP 401 to a client that was built without an API key.

    Public market data (markets, Up/Down markets, spot prices, tiers, health)
    needs no key, so ``PolySimClient()`` works without one. Account, order and
    key-management calls do; this is what they raise when no key is set. The
    message says where to create one. ``status_code`` is ``401`` and ``code``,
    ``payload`` and ``request_id`` carry the server's response, as on any
    :class:`ApiError`.

    A client that has a key still raises plain :class:`ApiError` on a ``401``
    (the key was rejected, which is a different problem).
    """

    def __init__(
        self,
        *,
        code: str | None = None,
        payload: dict[str, Any] | None = None,
        request_id: str | None = None,
    ) -> None:
        super().__init__(
            status_code=401,
            message=API_KEY_REQUIRED_MESSAGE,
            code=code,
            payload=payload,
            request_id=request_id,
        )


class RateLimitError(ApiError):
    """HTTP 429 — caller exceeded the per-key or per-IP rate limit.

    ``retry_after`` is the number of seconds the server suggested
    waiting (from the ``Retry-After`` header). The auto-pacing in
    ``PolySimClient`` consumes this and sleeps before retrying;
    callers that catch this directly can read it themselves.
    """

    def __init__(
        self,
        message: str = "Rate limit exceeded",
        *,
        retry_after: float = 1.0,
        payload: dict[str, Any] | None = None,
        request_id: str | None = None,
    ) -> None:
        self.retry_after: float = retry_after
        super().__init__(
            status_code=429,
            message=message,
            code="RATE_LIMIT_EXCEEDED",
            payload=payload,
            request_id=request_id,
        )


#: ``error`` code of the 429 a Free key gets once its UTC day's orders are spent.
FREE_TIER_DAILY_LIMIT_CODE = "FREE_TIER_DAILY_LIMIT"


class DailyLimitReached(RateLimitError):
    """HTTP 429 ``FREE_TIER_DAILY_LIMIT`` — a Free key spent its day's orders.

    A subclass of :class:`RateLimitError`, so existing ``except RateLimitError``
    handlers keep working. Unlike a per-second rate limit, waiting a few
    seconds does not help: the allowance returns at ``resets_at`` (next UTC
    midnight), which is also what ``retry_after`` counts down to.

    ``orders_per_day``, ``used``, ``resets_at`` and ``upgrade_url`` are read
    from the response body's ``limit`` and ``upgrade`` objects and are ``None``
    when the server did not send them. Pro has no daily order cap.
    """

    def __init__(
        self,
        message: str | None = None,
        *,
        retry_after: float = 1.0,
        payload: dict[str, Any] | None = None,
        request_id: str | None = None,
    ) -> None:
        body = payload or {}
        raw_limit = body.get("limit")
        raw_upgrade = body.get("upgrade")
        limit: dict[str, Any] = raw_limit if isinstance(raw_limit, dict) else {}
        upgrade: dict[str, Any] = raw_upgrade if isinstance(raw_upgrade, dict) else {}
        self.orders_per_day: int | None = limit.get("orders_per_day")
        self.used: int | None = limit.get("used")
        self.resets_at: str | None = limit.get("resets_at")
        self.upgrade_url: str | None = upgrade.get("url") or body.get("upgrade_url")
        if message is None:
            message = self._readable_message()
        super().__init__(
            message, retry_after=retry_after, payload=payload, request_id=request_id
        )
        self.code = FREE_TIER_DAILY_LIMIT_CODE

    def _readable_message(self) -> str:
        if self.orders_per_day is not None:
            text = (
                "Free-tier daily order limit reached "
                f"({self.orders_per_day} orders per UTC day)."
            )
        else:
            text = "Free-tier daily order limit reached."
        if self.resets_at:
            text += f" The allowance resets at {self.resets_at}."
        text += " Pro has no daily order cap"
        if self.upgrade_url:
            text += f": {self.upgrade_url}"
        return text + "."


class OutcomeUnknownError(ApiError):
    """A write failed in a way that may have reached the server, and the SDK
    did not retry it.

    A read timeout, a dropped connection or a gateway ``502``/``503``/``504``
    can arrive after the server has already applied the request. Calls the
    server dedupes on their ``Idempotency-Key`` (orders, batch orders,
    split/merge, backtests) are retried safely. For the rest (creating or
    rotating a key, creating or resetting a wallet, resetting the API balance,
    cancel-all) a blind retry could apply the call twice, so the SDK raises
    this instead. Check the resulting state (``list_keys()``,
    ``list_wallets()``, ``balance()``, ``list_orders()``) before calling again.

    ``status_code`` is the HTTP status, or ``0`` when no response arrived;
    ``code`` is ``"OUTCOME_UNKNOWN"``; ``method``, ``path`` and ``cause`` name
    the call and the failure. ``payload`` and ``request_id`` carry the
    response when there was one.
    """

    def __init__(
        self,
        *,
        method: str,
        path: str,
        cause: str,
        status_code: int = 0,
        payload: dict[str, Any] | None = None,
        request_id: str | None = None,
    ) -> None:
        self.method = method
        self.path = path
        self.cause = cause
        super().__init__(
            status_code=status_code,
            message=(
                f"{method} {path} failed ({cause}) and may or may not have been "
                "applied. The SDK did not retry it because a repeat could apply "
                "it twice; check the resulting state before calling again."
            ),
            code="OUTCOME_UNKNOWN",
            payload=payload,
            request_id=request_id,
        )


class ValidationError(ApiError):
    """HTTP 400/422 — the request was malformed or violated business rules."""


class VenueUnavailableError(ApiError):
    """HTTP 503 ``VENUE_UNAVAILABLE`` — Polymarket is down and PolySim has
    halted the order shapes that need a live book.

    While the halt is on:

    * **market orders and IOC / FOK / FAK orders are rejected** with this
      error — there is no book to execute against, and filling against the
      last cached one would invent a price;
    * **limit orders are still accepted and still rest.** They report
      ``hold_reason="venue_outage"`` in ``GET /v1/orders`` until the venue
      recovers, at which point matching resumes on its own with no action
      from you.

    ``retry_after`` is the server's suggested wait in seconds (from the
    ``Retry-After`` header, falling back to the body's ``retry_after``).
    Deliberately **not** auto-retried by the transport, unlike other 503s: a
    venue outage is measured in hours — 2 h 39 m on 2026-09-03 — so burning
    the retry budget on it would turn a clear, actionable error into a slow
    ``RETRIES_EXHAUSTED``. Back off on ``retry_after`` and retry when you are
    ready, or place a limit order instead.
    """

    def __init__(
        self,
        message: str = "Polymarket is unavailable; immediate orders are paused",
        *,
        retry_after: float = 60.0,
        payload: dict[str, Any] | None = None,
        request_id: str | None = None,
    ) -> None:
        self.retry_after: float = retry_after
        super().__init__(
            status_code=503,
            message=message,
            code="VENUE_UNAVAILABLE",
            payload=payload,
            request_id=request_id,
        )


class EdgeBlockedError(ApiError):
    """The CDN edge (Cloudflare WAF / Bot-Fight Mode) blocked the request
    before it ever reached the API.

    The give-away is a non-JSON body carrying Cloudflare's plain-text
    ``error code: 1XXX`` marker (e.g. ``error code: 1010``) rather than our
    ``{error, code, message}`` shape. The usual cause is a disallowed
    ``User-Agent``: Python's stdlib ``urllib`` default ``Python-urllib/x.y``
    is blocked at the edge. This SDK sends a branded UA that passes, so you'll
    normally only see this if you override the UA, sit behind a proxy that
    rewrites it, or the edge tightens its rules. Fix: use this SDK,
    ``requests``, or ``httpx`` — or set a custom ``User-Agent`` header.

    ``code`` is ``"EDGE_BLOCKED"`` and ``status_code`` is whatever the edge
    returned (typically ``403``).
    """
