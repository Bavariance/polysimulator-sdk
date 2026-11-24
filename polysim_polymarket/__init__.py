"""``polysim_polymarket`` — a drop-in mirror of Polymarket's unified **py-sdk**.

Polymarket ships an official unified Python SDK published to PyPI as
``polymarket-client`` and imported as ``polymarket``. This package mirrors its
**unified client surface** in paper mode so a strategy author can:

1. develop and paper-test a bot against PolySimulator using
   ``from polysim_polymarket import PublicClient, SecureClient`` (no on-chain
   wallet, no private key, no gas — paper trading); then
2. run the **same code** on real Polymarket by swapping only three things:

   * the import prefix — ``polysim_polymarket`` -> ``polymarket``
   * the host — swap in ``polymarket.PRODUCTION`` (the only ``Environment``
     real py-sdk 0.7.1 offers — it is opaque and not publicly constructible,
     see :mod:`polysim_polymarket.environments`), which points the client at
     ``https://clob.polymarket.com`` instead of PolySimulator's
     ``api.polysimulator.com``. For PAPER testing against a non-default host
     (a local test server, a staging PolySimulator deployment), use the
     ``host=`` keyword every client constructor accepts instead — it has no
     dependency on ``Environment`` and is always available
   * the auth — supply real Polymarket credentials instead of a ``ps_live_*``
     PolySimulator API key

Everything else — method names, keyword-only call signatures, and the returned
model field names/types (``OrderBook``, ``LastTradePrice``, ``Market``, …) —
is kept identical to py-sdk so the swap is mechanical.

This ships the full mirrored surface: sync + async ``PublicClient`` /
``SecureClient`` covering CLOB market-data reads, account/auth, and the trading
write surface, plus on-chain paper no-ops, rewards/builder/RFQ stubs, and the
core realtime streams (``market`` / ``user`` / ``crypto_prices``) — a paper-mode
mirror of ``polymarket-client`` ``0.20.1``, returning typed pydantic models.
Every public ``polymarket-client`` method exists here with the same name and
parameters; the ones PolySimulator cannot serve raise
:class:`~polysim_polymarket.errors.NotSupportedOnPaper` (see ``PARITY.md``).
"""

from __future__ import annotations

from polysim_polymarket.clients._onchain import SyncTransactionHandle, TransactionHandle
from polysim_polymarket.clients.async_public import AsyncPublicClient
from polysim_polymarket.clients.async_secure import AsyncSecureClient
from polysim_polymarket.clients.public import PublicClient
from polysim_polymarket.clients.secure import SecureClient
from polysim_polymarket.environments import PRODUCTION, Environment
from polysim_polymarket.errors import (
    InsufficientLiquidityError,
    NotSupportedOnPaper,
    OrderHeartbeatMismatchError,
    PolyApiException,
    PolyException,
    RequestRejectedError,
    UnexpectedResponseError,
    UserInputError,
)
from polysim_polymarket.models import (
    AcceptedOrder,
    ApiKeyCreds,
    AssetType,
    BalanceAllowance,
    BuilderFeeRates,
    BuilderStanding,
    BuilderTrade,
    BuilderVolumeInterval,
    BuilderVolumePoint,
    CancelOrdersResponse,
    ClobTrade,
    CurrentReward,
    CurrentRewardConfig,
    EarningBreakdown,
    LastTradePrice,
    LastTradePriceForAsset,
    LastTradePriceForToken,
    LeaderboardWindow,
    MakerOrder,
    Market,
    MarketClarification,
    MarketClarificationState,
    MarketOrderType,
    MarketReward,
    MarketRewardConfig,
    MarketRewardToken,
    Notification,
    OpenOrder,
    OrderBook,
    OrderBookLevel,
    OrderHeartbeat,
    OrderPostStatus,
    OrderResponse,
    OrderResponseErrorCode,
    OrderSide,
    OrderType,
    PriceHistoryInterval,
    PriceHistoryPoint,
    PriceRequest,
    RejectedOrder,
    RewardsPercentages,
    SignedOrder,
    TickSize,
    TotalUserEarning,
    TransactionHash,
    TransactionOutcome,
    UserEarning,
    UserRewardsConfig,
    UserRewardsEarning,
)
from polysim_polymarket.pagination import AsyncPaginator, Page, Paginator
from polysim_polymarket.rfq import (
    ComboAcceptFailureReason,
    ComboFillResult,
    ComboQuote,
    ComboQuoteAcceptance,
    ComboQuoteResult,
    ComboQuoteUnavailableReason,
    RfqCancelQuoteAck,
    RfqCancelQuoteRejectedError,
    RfqConfirmationAck,
    RfqConfirmationDecision,
    RfqConfirmationRejectedError,
    RfqConfirmationRequestEvent,
    RfqDirection,
    RfqErrorCode,
    RfqErrorDetail,
    RfqEvent,
    RfqExecutionStatus,
    RfqExecutionUpdateEvent,
    RfqId,
    RfqQuoteId,
    RfqQuoteReference,
    RfqQuoteRejectedError,
    RfqQuoteRequestEvent,
    RfqQuoteSource,
    RfqRejectionCode,
    RfqRequestedSize,
    RfqRequestedSizeUnit,
    RfqRequestorPublicId,
    RfqRequestRejectedError,
    RfqSession,
    RfqSide,
    RfqStatus,
    RfqStatusResult,
    RfqTradeEvent,
)
from polysim_sdk import __version__

# Names py-sdk removed in 0.10.0. They stay importable from the package root for
# one minor version (removed in polysim_polymarket 0.9.0) but are no longer in
# ``__all__``: the root must stay a subset of ``polymarket``'s root.
_DEPRECATED_ROOT_NAMES = {
    "BuilderVolumeEntry": "BuilderVolumePoint",
    "BuilderVolumeTimePeriod": "BuilderVolumeInterval",
    "LeaderboardTimePeriod": "LeaderboardWindow",
}


def __getattr__(name: str) -> object:
    replacement = _DEPRECATED_ROOT_NAMES.get(name)
    if replacement is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import warnings

    from polysim_polymarket import models as _models

    warnings.warn(
        f"polysim_polymarket.{name} is deprecated (polymarket-client removed it in "
        f"0.10.0); use {replacement}. It will be removed in polysim_polymarket 0.9.0.",
        DeprecationWarning,
        stacklevel=2,
    )
    return getattr(_models, name)


# py-sdk exports ``SyncTransactionHandle`` (a ``TypeAlias`` for the
# gasless|EOA sync-handle union) off its root; a ported bot type-hints
# ``handle: SyncTransactionHandle``. The mirror has ONE paper handle that plays
# both roles; ``SyncTransactionHandle`` is defined in ``_onchain`` (the canonical
# home of the paper handle) as an alias of it and re-exported here — the on-chain
# methods return this class, and the annotation resolves across the prefix swap.
# (We do NOT promote the mirror-internal ``PaperSyncTransactionHandle`` name to the
# root — it isn't a py-sdk name, so it would break the "root is a subset of
# py-sdk's root" contract.)

# Re-export the Phase-1 public surface so a bot's prefix swap
# (``from polymarket import X`` -> ``from polysim_polymarket import X``) resolves
# every name straight off the package root, exactly as py-sdk's top-level
# ``polymarket`` package does. Names track py-sdk's ``src/polymarket/__init__.py``
# for the subset we ship — including the async surface: ``AsyncPublicClient`` (the
# async twin of ``PublicClient``) and ``AsyncPaginator`` (returned by the async
# client's ``list_markets``) are exported at root, exactly as py-sdk exports them.
# The named errors the Phase-1 surface raises
# (``UserInputError`` / ``InsufficientLiquidityError`` / ``UnexpectedResponseError``)
# are promoted to the root here so ``from polymarket import UserInputError``
# survives the prefix swap. The ONE deliberate divergence is the error-tree
# BASE name: we re-export the py-clob-client-lineage ``PolyException`` /
# ``PolyApiException`` base (shared by identity with the v1 ``polysim_clob_client``
# mirror, see ``errors.py``) rather than py-sdk's ``PolymarketError`` — the three
# named errors above subclass that base, not py-sdk's.
#
# G4 adds the on-chain / rewards / builder / RFQ type surface those new
# SecureClient methods touch, promoted to the root exactly where py-sdk promotes
# the same names: ``TransactionOutcome`` / ``TransactionHash`` /
# ``SyncTransactionHandle`` (the on-chain return surface), the reward types
# (``CurrentReward`` & co + the ``RewardsPercentages`` dict alias), the builder
# types (``BuilderFeeRates`` / ``BuilderTrade`` / ``BuilderStanding`` /
# ``BuilderVolumePoint`` and the ``BuilderVolumeInterval`` / ``LeaderboardWindow``
# aliases of py-sdk 0.10.0+), and the ``Rfq*`` types py-sdk re-exports at root.
# The 0.20 sync adds ``OrderHeartbeat`` / ``OrderHeartbeatMismatchError``
# (``send_order_heartbeat``) and the PolySimulator-only ``NotSupportedOnPaper``,
# the error every method PolySimulator cannot serve raises (allow-listed in the
# re-export subset test as the second deliberate divergence).
# Each is verified present on py-sdk's root by the re-export subset test.
__all__ = [
    "PRODUCTION",
    "__version__",
    "AcceptedOrder",
    "ApiKeyCreds",
    "AssetType",
    "AsyncPaginator",
    "AsyncPublicClient",
    "AsyncSecureClient",
    "BalanceAllowance",
    "BuilderFeeRates",
    "BuilderStanding",
    "BuilderTrade",
    "BuilderVolumeInterval",
    "BuilderVolumePoint",
    "CancelOrdersResponse",
    "ClobTrade",
    "ComboAcceptFailureReason",
    "ComboFillResult",
    "ComboQuote",
    "ComboQuoteAcceptance",
    "ComboQuoteResult",
    "ComboQuoteUnavailableReason",
    "CurrentReward",
    "CurrentRewardConfig",
    "EarningBreakdown",
    "Environment",
    "InsufficientLiquidityError",
    "LastTradePrice",
    "LastTradePriceForAsset",
    "LastTradePriceForToken",
    "LeaderboardWindow",
    "MakerOrder",
    "Market",
    "MarketClarification",
    "MarketClarificationState",
    "MarketOrderType",
    "MarketReward",
    "MarketRewardConfig",
    "MarketRewardToken",
    "NotSupportedOnPaper",
    "Notification",
    "OpenOrder",
    "OrderBook",
    "OrderBookLevel",
    "OrderHeartbeat",
    "OrderHeartbeatMismatchError",
    "OrderPostStatus",
    "OrderResponse",
    "OrderResponseErrorCode",
    "OrderSide",
    "OrderType",
    "Page",
    "Paginator",
    "PolyApiException",
    "PolyException",
    "PriceHistoryInterval",
    "PriceHistoryPoint",
    "PriceRequest",
    "PublicClient",
    "RejectedOrder",
    "RequestRejectedError",
    "RewardsPercentages",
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
    "SecureClient",
    "SignedOrder",
    "SyncTransactionHandle",
    "TickSize",
    "TotalUserEarning",
    "TransactionHandle",
    "TransactionHash",
    "TransactionOutcome",
    "UnexpectedResponseError",
    "UserEarning",
    "UserInputError",
    "UserRewardsConfig",
    "UserRewardsEarning",
]
