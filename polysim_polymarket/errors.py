"""py-clob-client-compatible exception names, shared with the v1 mirror.

Both PolySimulator mirrors expose the same ``PolyException`` (base) ->
``PolyApiException`` tree, and they do so by **re-export, not redeclaration** —
``polysim_polymarket.errors.PolyException is polysim_clob_client.exceptions.PolyException``.

That shared identity matters: a bot that mixes both mirrors (or catches
``PolyException`` after a call into either) sees one exception hierarchy, so a
single ``except PolyException`` reliably catches errors raised anywhere.

py-sdk additionally raises a few **named** error types from its market-data
surface (``UserInputError`` for pre-request input validation,
``InsufficientLiquidityError`` when resting liquidity can't satisfy a market
order, ``UnexpectedResponseError`` when a resolved value falls outside its valid
range). The mirror raises classes with the **same names** so the prefix swap to
real Polymarket leaves a bot's ``except UserInputError`` / ``except
InsufficientLiquidityError`` blocks working unchanged. We make them subclasses
of the shared ``PolyException`` base too, so a bot that wraps calls in the
broader ``except PolyException`` still catches them.
"""

from __future__ import annotations

from polysim_clob_client.exceptions import PolyApiException, PolyException


class UserInputError(PolyException):
    """Input failed SDK validation before any request was sent.

    Mirrors ``polymarket.errors.UserInputError``. Raised for missing /
    contradictory / out-of-range call arguments (e.g. a BUY estimate with
    ``shares=`` set, or a non-positive ``amount``).
    """


class InsufficientLiquidityError(PolyException):
    """Resting liquidity cannot satisfy the requested execution.

    Mirrors ``polymarket.errors.InsufficientLiquidityError``. Raised by an
    ``FOK`` market-price estimate the book can't fully fill.
    """


class NotSupportedOnPaper(PolyException, NotImplementedError):
    """The called py-sdk method has no PolySimulator paper-trading equivalent.

    PolySimulator-only (real ``polymarket-client`` never raises it). Every
    public method of ``polymarket-client`` exists on the mirror with the same
    name and parameters, so a ported bot imports and calls cleanly; the methods
    PolySimulator's API cannot serve (on-chain relayer flows, perps, session
    keys, the public Data API reads keyed by a Polygon wallet address, ...)
    raise this error naming the method. ``method`` holds that name.

    It subclasses :class:`NotImplementedError` as well as the shared
    ``PolyException`` base, so existing ``except NotImplementedError`` handlers
    (the 0.7-era builder/RFQ/combo stubs raised that) keep catching it.
    """

    def __init__(self, method: str, reason: str | None = None) -> None:
        self.method = method
        self.reason = reason
        detail = f": {reason}" if reason else ""
        super().__init__(
            f"{method} is not supported on PolySimulator paper trading{detail}. "
            "See the polysim_polymarket parity table (PARITY.md) for the "
            "supported surface."
        )


class OrderHeartbeatMismatchError(PolyApiException):
    """An order heartbeat used a stale id.

    Mirrors ``polymarket.errors.OrderHeartbeatMismatchError`` (py-sdk 0.14.0).
    Retry explicitly with ``heartbeat_id`` (the id the server expects; empty
    when no heartbeat chain is live) and keep the next successful id. A
    rejected send does not refresh the deadline.
    """

    def __init__(self, heartbeat_id: str, *, payload: dict[str, object] | None = None) -> None:
        super().__init__(400, "Invalid Heartbeat ID", payload=dict(payload or {}))
        self.heartbeat_id = heartbeat_id


class RequestRejectedError(PolyApiException):
    """A request was answered with a non-success status.

    Mirrors ``polymarket.errors.RequestRejectedError``: ``status`` is the HTTP
    status, ``code`` the machine-readable error code (``None`` when the response
    names none) and ``retry_after`` the server-suggested wait in seconds. The
    mirror raises it where py-sdk raises it by name, so ``except
    RequestRejectedError as exc: if exc.status == 404`` ports unchanged; today
    that is ``get_order`` for an order id the account does not hold
    (py-sdk 0.20.1). It subclasses the shared ``PolyApiException``, so
    ``status_code`` is set too and ``except PolyApiException`` still catches it.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int,
        code: str | None = None,
        retry_after: float | None = None,
        payload: dict[str, object] | None = None,
    ) -> None:
        super().__init__(status, message, code=code, payload=dict(payload or {}))
        self.status = status
        self.retry_after = retry_after


class UnexpectedResponseError(PolyException):
    """A resolved value did not match the expected shape / range.

    Mirrors ``polymarket.errors.UnexpectedResponseError``. Raised when a
    resolved market price falls outside the valid ``[tick_size, 1 - tick_size]``
    band for the token's tick size.
    """


__all__ = [
    "InsufficientLiquidityError",
    "NotSupportedOnPaper",
    "OrderHeartbeatMismatchError",
    "PolyApiException",
    "PolyException",
    "RequestRejectedError",
    "UnexpectedResponseError",
    "UserInputError",
]
