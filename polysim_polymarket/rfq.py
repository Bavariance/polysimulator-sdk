"""RFQ (request-for-quote) types mirroring ``polymarket.rfq`` — IMPORTABLE, but
the behaviour is **not simulated** on paper.

Polymarket's RFQ flow is an async streaming protocol: a market-maker opens an
``RfqSession``, receives ``RfqQuoteRequestEvent`` / ``RfqConfirmationRequestEvent``
events, and responds with quotes / confirmations. PolySimulator is paper trading
and does **not** simulate RFQ quoting (there is no maker network, no live quote
auction). So this module mirrors py-sdk's RFQ **type surface** — every enum,
frozen dataclass event, id alias, the ``RfqSession`` protocol, the ``RfqEvent``
union, and the rejection error classes — so a bot's ``from polymarket import
RfqQuoteRequestEvent`` (etc.) survives the prefix swap and its type hints /
``isinstance`` checks resolve. But any RFQ *action* (the event methods that need
a live session) raises :class:`NotImplementedError` with the shared
``RFQ_NOT_SIMULATED`` message — the honest "not simulated in paper" signal.

Field names + kinds track py-sdk's ``polymarket.rfq`` so the shape is identical
across the swap. The one deliberate divergence — consistent with the rest of the
mirror — is the error BASE: our ``Rfq*RejectedError`` subclass the shared
``PolyException`` base (see ``errors.py``), not py-sdk's ``PolymarketError``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Generator
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from types import TracebackType
from typing import Any, Literal, Protocol, TypeAlias, runtime_checkable

from polysim_polymarket.clients._onchain import RFQ_NOT_SIMULATED
from polysim_polymarket.errors import NotSupportedOnPaper, PolyException


class StrEnum(str, Enum):
    """3.10-safe stand-in for ``enum.StrEnum`` (3.11+).

    ``enum.StrEnum`` only exists from 3.11; the package floor is 3.10, so we
    mirror its observable behaviour with the classic ``(str, Enum)`` mixin —
    members compare/hash equal to their string value and ``str(member)`` is the
    value. The one cosmetic difference (``StrEnum``'s ``__str__`` returns the
    value directly) is replicated below so a ported bot's ``str(RfqSide.YES)``
    yields ``"YES"`` on both Python versions.
    """

    def __str__(self) -> str:
        return str(self.value)


# Id aliases — bare ``str`` NewType-equivalents (py-sdk uses ``TypeAlias = str``).
RfqId: TypeAlias = str
RfqQuoteId: TypeAlias = str
RfqRequestorPublicId: TypeAlias = str


class RfqDirection(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class RfqSide(StrEnum):
    YES = "YES"


class RfqQuoteSource(StrEnum):
    COLLATERAL = "collateral"
    INVENTORY = "inventory"


class RfqRequestedSizeUnit(StrEnum):
    NOTIONAL = "notional"
    SHARES = "shares"


class RfqConfirmationDecision(StrEnum):
    CONFIRM = "CONFIRM"
    DECLINE = "DECLINE"


class RfqExecutionStatus(StrEnum):
    MATCHED = "MATCHED"
    MINED = "MINED"
    CONFIRMED = "CONFIRMED"
    RETRYING = "RETRYING"
    FAILED = "FAILED"


class ComboAcceptFailureReason(StrEnum):
    """Why a combo-RFQ quote acceptance failed. Mirrors py-sdk 0.6.0's
    ``polymarket.rfq.ComboAcceptFailureReason`` (requester-side Combo RFQ)."""

    MAKER_DECLINED = "MAKER_DECLINED"
    ACCEPTANCE_WINDOW_EXPIRED = "ACCEPTANCE_WINDOW_EXPIRED"
    EXECUTION_FAILED = "EXECUTION_FAILED"


class ComboQuoteUnavailableReason(StrEnum):
    """Why no combo-RFQ quote was available. Mirrors py-sdk 0.6.0's
    ``polymarket.rfq.ComboQuoteUnavailableReason``."""

    NO_QUOTES = "NO_QUOTES"
    SIZE_TOO_LARGE = "SIZE_TOO_LARGE"


class RfqRejectionCode(StrEnum):
    """Machine-readable reason a combo-RFQ request/acceptance was rejected.

    Mirrors py-sdk 0.6.0's ``polymarket.rfq.RfqRejectionCode`` — the closed set
    :class:`RfqRequestRejectedError` narrows on.
    """

    INVALID_JSON = "INVALID_JSON"
    INVALID_MESSAGE = "INVALID_MESSAGE"
    INVALID_ROLE = "INVALID_ROLE"
    UNAUTHORIZED_ROLE = "UNAUTHORIZED_ROLE"
    UNAUTHENTICATED = "UNAUTHENTICATED"
    ADDRESS_MISMATCH = "ADDRESS_MISMATCH"
    INVALID_RFQ = "INVALID_RFQ"
    CONTRADICTORY_LEGS = "CONTRADICTORY_LEGS"
    LEG_METADATA_UNAVAILABLE = "LEG_METADATA_UNAVAILABLE"
    INVALID_ACCEPTANCE = "INVALID_ACCEPTANCE"
    INVALID_QUOTE = "INVALID_QUOTE"
    INVALID_SIGNATURE = "INVALID_SIGNATURE"
    INVALID_IDENTITY = "INVALID_IDENTITY"
    UNKNOWN_RFQ = "UNKNOWN_RFQ"
    EXPIRED_RFQ = "EXPIRED_RFQ"
    INVALID_RFQ_STATE = "INVALID_RFQ_STATE"
    QUOTE_MISMATCH = "QUOTE_MISMATCH"
    SUBMISSION_WINDOW_CLOSED = "SUBMISSION_WINDOW_CLOSED"
    SERVICE_UNAVAILABLE = "SERVICE_UNAVAILABLE"
    PRE_EXECUTION_BALANCE_RESERVATION_FAILED = "PRE_EXECUTION_BALANCE_RESERVATION_FAILED"
    BALANCE_VALIDATION_FAILED = "BALANCE_VALIDATION_FAILED"
    ALLOWANCE_VALIDATION_FAILED = "ALLOWANCE_VALIDATION_FAILED"
    TRADE_SUBMISSION_FAILED = "TRADE_SUBMISSION_FAILED"
    REQUEST_FAILED = "REQUEST_FAILED"


class RfqStatus(StrEnum):
    """Lifecycle status of a combo RFQ. Mirrors py-sdk 0.6.0's
    ``polymarket.rfq.RfqStatus`` (returned by ``fetch_rfq_status``)."""

    AWAITING_REQUESTER_ACCEPTANCE = "AWAITING_REQUESTER_ACCEPTANCE"
    AWAITING_MAKER_CONFIRMATION = "AWAITING_MAKER_CONFIRMATION"
    EXECUTING = "EXECUTING"
    FILLED = "FILLED"
    FAILED = "FAILED"
    EXPIRED = "EXPIRED"
    CANCELED = "CANCELED"


class RfqErrorCode(StrEnum):
    ADDRESS_MISMATCH = "ADDRESS_MISMATCH"
    ALLOWANCE_VALIDATION_FAILED = "ALLOWANCE_VALIDATION_FAILED"
    BALANCE_VALIDATION_FAILED = "BALANCE_VALIDATION_FAILED"
    CONTRADICTORY_LEGS = "CONTRADICTORY_LEGS"
    EXPIRED_RFQ = "EXPIRED_RFQ"
    INVALID_ACCEPTANCE = "INVALID_ACCEPTANCE"
    INVALID_CONFIRMATION = "INVALID_CONFIRMATION"
    INVALID_EXECUTION_RESULT = "INVALID_EXECUTION_RESULT"
    INVALID_IDENTITY = "INVALID_IDENTITY"
    INVALID_MESSAGE = "INVALID_MESSAGE"
    INVALID_QUOTE = "INVALID_QUOTE"
    INVALID_RFQ = "INVALID_RFQ"
    INVALID_RFQ_STATE = "INVALID_RFQ_STATE"
    INVALID_ROLE = "INVALID_ROLE"
    INVALID_SIGNATURE = "INVALID_SIGNATURE"
    INTERNAL_ERROR = "INTERNAL_ERROR"
    LEG_METADATA_UNAVAILABLE = "LEG_METADATA_UNAVAILABLE"
    MAKER_ALREADY_RESPONDED = "MAKER_ALREADY_RESPONDED"
    MAKER_NOT_REQUIRED = "MAKER_NOT_REQUIRED"
    PRE_EXECUTION_BALANCE_RESERVATION_FAILED = "PRE_EXECUTION_BALANCE_RESERVATION_FAILED"
    QUOTE_MISMATCH = "QUOTE_MISMATCH"
    QUOTE_UNAVAILABLE = "QUOTE_UNAVAILABLE"
    RATE_LIMITED = "RATE_LIMITED"
    REQUEST_FAILED = "REQUEST_FAILED"
    SERVICE_UNAVAILABLE = "SERVICE_UNAVAILABLE"
    SUBMISSION_WINDOW_CLOSED = "SUBMISSION_WINDOW_CLOSED"
    TRADE_SUBMISSION_FAILED = "TRADE_SUBMISSION_FAILED"
    UNAUTHENTICATED = "UNAUTHENTICATED"
    UNAUTHORIZED_ROLE = "UNAUTHORIZED_ROLE"
    UNKNOWN_RFQ = "UNKNOWN_RFQ"
    # New in py-sdk 0.7.1: granular Combo RFQ quote / signed-order validation
    # errors, added alongside the requester-side Combo RFQ flow (v0.6.0+).
    INVALID_ORDER_SIDE = "INVALID_ORDER_SIDE"
    INVALID_SIGNATURE_TYPE = "INVALID_SIGNATURE_TYPE"
    MAKER_DECLINED = "MAKER_DECLINED"
    MAKER_QUOTE_LIMITED = "MAKER_QUOTE_LIMITED"
    MISSING_MAKER_ADDRESS_IN_QUOTE = "MISSING_MAKER_ADDRESS_IN_QUOTE"
    MISSING_MAKER_AMOUNT_IN_SIGNED_ORDER = "MISSING_MAKER_AMOUNT_IN_SIGNED_ORDER"
    MISSING_MAKER_IN_SIGNED_ORDER = "MISSING_MAKER_IN_SIGNED_ORDER"
    MISSING_QUOTE_ID = "MISSING_QUOTE_ID"
    MISSING_RFQ_ID = "MISSING_RFQ_ID"
    MISSING_SALT_IN_SIGNED_ORDER = "MISSING_SALT_IN_SIGNED_ORDER"
    MISSING_SIGNATURE_IN_SIGNED_ORDER = "MISSING_SIGNATURE_IN_SIGNED_ORDER"
    MISSING_SIGNER_ADDRESS_IN_QUOTE = "MISSING_SIGNER_ADDRESS_IN_QUOTE"
    MISSING_SIGNER_IN_SIGNED_ORDER = "MISSING_SIGNER_IN_SIGNED_ORDER"
    MISSING_TAKER_AMOUNT_IN_SIGNED_ORDER = "MISSING_TAKER_AMOUNT_IN_SIGNED_ORDER"
    MISSING_TIMESTAMP_IN_SIGNED_ORDER = "MISSING_TIMESTAMP_IN_SIGNED_ORDER"
    MISSING_TOKEN_ID_IN_SIGNED_ORDER = "MISSING_TOKEN_ID_IN_SIGNED_ORDER"
    NO_QUOTES = "NO_QUOTES"
    ORDER_SIDE_OR_TOKEN_DOES_NOT_MATCH_REQUEST = "ORDER_SIDE_OR_TOKEN_DOES_NOT_MATCH_REQUEST"
    PRICE_E6_NOT_POSITIVE = "PRICE_E6_NOT_POSITIVE"
    QUOTED_PRICE_ABOVE_SAFETY_THRESHOLD = "QUOTED_PRICE_ABOVE_SAFETY_THRESHOLD"
    QUOTED_PRICE_OUT_OF_RANGE = "QUOTED_PRICE_OUT_OF_RANGE"
    SIGNED_ORDER_MAKER_AMOUNT_NOT_POSITIVE = "SIGNED_ORDER_MAKER_AMOUNT_NOT_POSITIVE"
    SIGNED_ORDER_MAKER_DOES_NOT_MATCH_AUTH = "SIGNED_ORDER_MAKER_DOES_NOT_MATCH_AUTH"
    SIGNED_ORDER_PRICE_WORSE_THAN_QUOTE = "SIGNED_ORDER_PRICE_WORSE_THAN_QUOTE"
    SIGNED_ORDER_SIGNATURE_TYPE_DOES_NOT_MATCH_AUTH = (
        "SIGNED_ORDER_SIGNATURE_TYPE_DOES_NOT_MATCH_AUTH"
    )
    SIGNED_ORDER_SIGNER_DOES_NOT_MATCH_AUTH = "SIGNED_ORDER_SIGNER_DOES_NOT_MATCH_AUTH"
    SIGNED_ORDER_SIZE_DOES_NOT_COVER_QUOTE = "SIGNED_ORDER_SIZE_DOES_NOT_COVER_QUOTE"
    SIGNED_ORDER_TAKER_AMOUNT_NOT_POSITIVE = "SIGNED_ORDER_TAKER_AMOUNT_NOT_POSITIVE"
    SIZE_E6_NOT_POSITIVE = "SIZE_E6_NOT_POSITIVE"
    SIZE_TOO_LARGE = "SIZE_TOO_LARGE"


@dataclass(frozen=True, slots=True, kw_only=True)
class RfqRequestedSize:
    unit: RfqRequestedSizeUnit
    value: Decimal


@dataclass(frozen=True, slots=True, kw_only=True)
class RfqQuoteReference:
    rfq_id: RfqId
    quote_id: RfqQuoteId


@dataclass(frozen=True, slots=True, kw_only=True)
class RfqCancelQuoteAck:
    rfq_id: RfqId
    quote_id: RfqQuoteId


@dataclass(frozen=True, slots=True, kw_only=True)
class RfqConfirmationAck:
    rfq_id: RfqId
    quote_id: RfqQuoteId


@dataclass(frozen=True, slots=True, kw_only=True)
class RfqErrorDetail:
    """A structured RFQ error payload. Mirrors py-sdk 0.6.0's
    ``polymarket.rfq.RfqErrorDetail`` — codes outside :class:`RfqErrorCode` /
    :class:`RfqRejectionCode` are carried as plain strings."""

    code: RfqErrorCode | RfqRejectionCode | str
    message: str


@dataclass(frozen=True, slots=True, kw_only=True)
class ComboQuote:
    """A quoted price for a requested combo RFQ. Mirrors py-sdk 0.6.0's
    ``polymarket.rfq.ComboQuote`` (a pydantic model there; a plain frozen
    dataclass here, consistent with the rest of this module's RFQ *types* — no
    parity gate compares its field set, since py-sdk's own type isn't a
    dataclass either).
    """

    rfq_id: RfqId
    quote_id: RfqQuoteId
    builder_code: str
    direction: RfqDirection
    position_id: str
    blended_price: Decimal
    maker_amount: Decimal
    taker_amount: Decimal
    total_required: Decimal
    expires_at: int
    net_receive: Decimal | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ComboQuoteResult:
    """The result of requesting a combo RFQ quote. Mirrors py-sdk 0.6.0's
    ``polymarket.rfq.ComboQuoteResult`` (``request_combo_quote``'s return type —
    NOT simulated on paper, see the module docstring)."""

    rfq_id: RfqId
    quote: ComboQuote | None
    reason: ComboQuoteUnavailableReason | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ComboQuoteAcceptance:
    """The result of accepting a combo RFQ quote. Mirrors py-sdk 0.6.0's
    ``polymarket.rfq.ComboQuoteAcceptance`` (``accept_combo_quote``'s return
    type — NOT simulated on paper)."""

    rfq_id: RfqId
    status: Literal["executing", "failed"]
    taker_order_hash: str | None = None
    reason: ComboAcceptFailureReason | None = None
    error: RfqErrorDetail | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class RfqStatusResult:
    """A combo RFQ's current status. Mirrors py-sdk 0.6.0's
    ``polymarket.rfq.RfqStatusResult`` (``fetch_rfq_status``'s return type —
    NOT simulated on paper)."""

    rfq_id: RfqId
    status: RfqStatus | RfqExecutionStatus
    taker_order_hash: str | None = None
    tx_hash: str | None = None
    error: RfqErrorDetail | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ComboFillResult:
    """The terminal outcome of an accepted combo RFQ. Mirrors py-sdk 0.6.0's
    ``polymarket.rfq.ComboFillResult`` (``wait_for_combo_fill``'s return type —
    NOT simulated on paper)."""

    rfq_id: RfqId
    status: Literal[RfqStatus.FILLED, RfqStatus.FAILED, RfqStatus.EXPIRED, RfqStatus.CANCELED]
    tx_hash: str | None = None
    error: RfqErrorDetail | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class RfqExecutionUpdateEvent:
    type: Literal["execution_update"]
    rfq_id: RfqId
    status: RfqExecutionStatus
    tx_hash: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class RfqTradeEvent:
    """A confirmed-trade broadcast. Mirrors ``polymarket.rfq.RfqTradeEvent`` (py-sdk b9+).

    A pure data event (no live-session methods) — pushed when an RFQ leg trade is
    confirmed. The TYPE is importable so a bot's ``RfqEvent`` handler type-checks
    and ``isinstance`` resolves across the prefix swap. (py-sdk's ``condition_id`` /
    ``leg_position_ids`` carry the ``ComboConditionId`` / ``PositionId`` aliases,
    which are plain ``str`` — the mirror uses bare ``str`` like its sibling events.)
    """

    type: Literal["trade"]
    rfq_id: RfqId
    requester_id: RfqRequestorPublicId
    condition_id: str
    leg_position_ids: tuple[str, ...]
    direction: RfqDirection
    side: RfqSide
    price: Decimal
    size: Decimal
    executed_at: int


@dataclass(frozen=True, slots=True, kw_only=True)
class RfqQuoteRequestEvent:
    """A maker's quote-request event. Mirrors ``polymarket.rfq.RfqQuoteRequestEvent``.

    The TYPE is importable so a bot's handler signature type-checks across the
    prefix swap. ``quote()`` needs a live RFQ session, which paper mode does not
    simulate — it raises :class:`NotImplementedError`.
    """

    type: Literal["quote_request"]
    rfq_id: RfqId
    requestor_public_id: RfqRequestorPublicId
    leg_position_ids: tuple[str, ...]
    condition_id: str
    yes_position_id: str
    no_position_id: str
    direction: RfqDirection
    side: RfqSide
    requested_size: RfqRequestedSize
    submission_deadline: int
    _session: RfqSession | None = field(default=None, repr=False, compare=False)

    async def quote(
        self,
        *,
        price: Decimal | int | float | str,
        size: Decimal | int | float | str | None = None,
        source: RfqQuoteSource | str = RfqQuoteSource.COLLATERAL,
    ) -> RfqQuoteReference:
        """Submit a quote — NOT simulated on paper (raises NotImplementedError)."""
        raise NotSupportedOnPaper("RfqQuoteRequestEvent.quote", RFQ_NOT_SIMULATED)


@dataclass(frozen=True, slots=True, kw_only=True)
class RfqConfirmationRequestEvent:
    """A maker's confirmation-request event. Mirrors ``...RfqConfirmationRequestEvent``.

    Importable type; ``confirm()`` / ``decline()`` need a live RFQ session, which
    paper mode does not simulate — they raise :class:`NotImplementedError`.
    """

    type: Literal["confirmation_request"]
    rfq_id: RfqId
    quote_id: RfqQuoteId
    signer_address: str
    maker_address: str
    signature_type: int
    leg_position_ids: tuple[str, ...]
    condition_id: str
    yes_position_id: str
    no_position_id: str
    direction: RfqDirection
    side: RfqSide
    fill_size: Decimal
    price: Decimal
    confirm_by: int
    _session: RfqSession | None = field(default=None, repr=False, compare=False)

    async def confirm(self) -> RfqConfirmationAck:
        """Confirm a quote — NOT simulated on paper (raises NotImplementedError)."""
        raise NotSupportedOnPaper("RfqConfirmationRequestEvent.confirm", RFQ_NOT_SIMULATED)

    async def decline(self) -> RfqConfirmationAck:
        """Decline a quote — NOT simulated on paper (raises NotImplementedError)."""
        raise NotSupportedOnPaper("RfqConfirmationRequestEvent.decline", RFQ_NOT_SIMULATED)


RfqEvent = (
    RfqQuoteRequestEvent | RfqConfirmationRequestEvent | RfqExecutionUpdateEvent | RfqTradeEvent
)


class RfqQuoteRejectedError(PolyException):
    """A quote was rejected. Mirrors ``polymarket.rfq.RfqQuoteRejectedError``.

    Subclasses the shared ``PolyException`` base (the mirror's one deliberate
    error-tree divergence from py-sdk's ``PolymarketError``).
    """

    def __init__(
        self,
        message: str,
        *,
        rfq_id: RfqId,
        code: RfqErrorCode | None = None,
        error_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.rfq_id = rfq_id
        self.code = code
        self.error_id = error_id


class RfqCancelQuoteRejectedError(PolyException):
    """A quote-cancel was rejected. Mirrors ``...RfqCancelQuoteRejectedError``."""

    def __init__(
        self,
        message: str,
        *,
        rfq_id: RfqId,
        quote_id: RfqQuoteId,
        code: RfqErrorCode | None = None,
        error_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.rfq_id = rfq_id
        self.quote_id = quote_id
        self.code = code
        self.error_id = error_id


class RfqConfirmationRejectedError(PolyException):
    """A confirmation was rejected. Mirrors ``...RfqConfirmationRejectedError``."""

    def __init__(
        self,
        message: str,
        *,
        rfq_id: RfqId,
        quote_id: RfqQuoteId,
        code: RfqErrorCode | None = None,
        error_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.rfq_id = rfq_id
        self.quote_id = quote_id
        self.code = code
        self.error_id = error_id


class RfqRequestRejectedError(PolyException):
    """A combo-RFQ request or acceptance was rejected. Mirrors py-sdk 0.6.0's
    ``polymarket.rfq.RfqRequestRejectedError`` (raised by the requester-side
    Combo RFQ actions — NOT simulated on paper, see the module docstring).

    ``code`` distinguishes permanent input problems (``INVALID_RFQ``,
    ``CONTRADICTORY_LEGS``) from transient conditions
    (``LEG_METADATA_UNAVAILABLE``) that may be retried. Codes not enumerated in
    :class:`RfqRejectionCode` are carried as plain strings. Unlike py-sdk (which
    subclasses its ``PolymarketError`` -> ``RequestRejectedError`` chain), this
    subclasses the shared :class:`~polysim_polymarket.errors.PolyException`
    base — the mirror's one deliberate error-tree divergence (see the module
    docstring).
    """

    def __init__(
        self,
        message: str,
        *,
        status: int,
        code: RfqRejectionCode | str | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.retry_after = retry_after


@runtime_checkable
class RfqSession(Protocol):
    """An RFQ maker session. Mirrors ``polymarket.rfq.RfqSession`` (a Protocol).

    The protocol surface is mirrored so a bot's type hints resolve, but paper mode
    does not simulate RFQ — there is no concrete ``RfqSession`` implementation in
    the mirror, and the event methods raise :class:`NotImplementedError`.
    """

    def __await__(self) -> Generator[Any, None, RfqSession]: ...
    def __aiter__(self) -> AsyncIterator[RfqEvent]: ...
    async def __anext__(self) -> RfqEvent: ...
    async def close(self) -> None: ...
    async def cancel_quote(self, quote: RfqQuoteReference) -> RfqCancelQuoteAck: ...
    async def quote(
        self,
        request: RfqQuoteRequestEvent,
        *,
        price: Decimal | int | float | str,
        size: Decimal | int | float | str | None = None,
        source: RfqQuoteSource | str = RfqQuoteSource.COLLATERAL,
    ) -> RfqQuoteReference: ...
    async def respond_to_confirmation(
        self,
        rfq_id: RfqId,
        quote_id: RfqQuoteId,
        decision: RfqConfirmationDecision,
    ) -> RfqConfirmationAck: ...
    async def __aenter__(self) -> RfqSession: ...
    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...


__all__ = [
    "ComboAcceptFailureReason",
    "ComboFillResult",
    "ComboQuote",
    "ComboQuoteAcceptance",
    "ComboQuoteResult",
    "ComboQuoteUnavailableReason",
    "RfqCancelQuoteAck",
    "RfqCancelQuoteRejectedError",
    "RfqConfirmationAck",
    "RfqConfirmationDecision",
    "RfqConfirmationRejectedError",
    "RfqConfirmationRequestEvent",
    "RfqDirection",
    "RfqErrorCode",
    "RfqErrorDetail",
    "RfqEvent",
    "RfqExecutionStatus",
    "RfqExecutionUpdateEvent",
    "RfqId",
    "RfqQuoteId",
    "RfqQuoteReference",
    "RfqQuoteRejectedError",
    "RfqQuoteRequestEvent",
    "RfqQuoteSource",
    "RfqRejectionCode",
    "RfqRequestRejectedError",
    "RfqRequestedSize",
    "RfqRequestedSizeUnit",
    "RfqRequestorPublicId",
    "RfqSession",
    "RfqSide",
    "RfqStatus",
    "RfqStatusResult",
    "RfqTradeEvent",
]
