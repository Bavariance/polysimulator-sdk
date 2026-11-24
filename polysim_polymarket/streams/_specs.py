"""Subscription specs for the CORE realtime stream topics.

Mirrors ``polymarket.streams._specs`` for the CORE subset the mirror ships:

* :class:`MarketSpec`   — topic ``"market"``   (book / price_change / last_trade)
* :class:`UserSpec`     — topic ``"user"``     (authenticated fills)
* :class:`CryptoPricesSpec` — topic ``"prices.crypto.{binance,chainlink}"``

The dataclass shape (frozen / slots / kw_only, the ``topic`` ``init=False``
field on Market/User) and the ``__post_init__`` validation are kept identical
to py-sdk so a ported bot constructs them the same way across the prefix swap.

DEFERRED (intentionally absent — py-sdk has them, the mirror does not): the
``sports`` (``SportsSpec``), ``comments`` (``CommentsSpec``), and
``prices.equity.pyth`` (``EquityPricesSpec``) topics, plus the ``RtdsSpec``
alias. See the package README for the deferral rationale.
"""

# pyright: reportUnnecessaryIsInstance=false
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

from polysim_polymarket.errors import UserInputError

_CRYPTO_PRICES_TOPICS: frozenset[str] = frozenset(
    {"prices.crypto.binance", "prices.crypto.chainlink"}
)

CryptoPricesTopic = Literal["prices.crypto.binance", "prices.crypto.chainlink"]


@dataclass(frozen=True, slots=True, kw_only=True, init=False)
class MarketSpec:
    """Subscribe to realtime market updates for one or more CLOB asset IDs.

    Set ``custom_feature_enabled=True`` to additionally receive
    ``MarketBestBidAskEvent``, ``NewMarketEvent``, and ``MarketResolvedEvent``.

    Note: against PolySimulator the custom-feature top-of-book and lifecycle
    events are **not emitted** by the paper stream — the flag is accepted for
    py-sdk parity but only ``book`` / ``price_change`` / ``last_trade_price``
    events arrive. See the adapter module for the seam.

    py-sdk 0.8.0 renamed ``token_ids`` to ``asset_ids`` and replaced the
    ``__post_init__`` validation with an explicit ``__init__`` that accepts
    **exactly one** of the two (they are mutually exclusive). ``token_ids``
    survives as a read-only deprecated property, so an existing bot that
    constructs ``MarketSpec(token_ids=[...])`` and later reads ``spec.token_ids``
    keeps working unchanged.

    The error strings below are upstream's verbatim — note they always name
    ``asset_id`` / ``asset_ids`` for the element and empty-sequence cases even
    when the caller passed ``token_ids=``, which is upstream's behaviour (only
    the mutually-exclusive / provide-exactly-one messages are symmetric).
    """

    asset_ids: Sequence[str]
    """Asset IDs whose market events should be delivered."""
    custom_feature_enabled: bool = False
    """Whether to enable top-of-book and market lifecycle events."""
    topic: Literal["market"] = field(default="market", init=False)

    def __init__(
        self,
        *,
        asset_ids: Sequence[str] | None = None,
        token_ids: Sequence[str] | None = None,
        custom_feature_enabled: bool = False,
    ) -> None:
        if asset_ids is not None and token_ids is not None:
            raise UserInputError("asset_ids and token_ids are mutually exclusive")
        values = asset_ids if asset_ids is not None else token_ids
        if values is None:
            raise UserInputError("Provide exactly one of asset_ids or token_ids")
        if not isinstance(custom_feature_enabled, bool):
            raise UserInputError("custom_feature_enabled must be a bool")
        if isinstance(values, str | bytes):
            raise UserInputError("asset_ids must be a sequence of asset ids, not a single string")
        normalized: list[str] = []
        for asset_id in values:
            if not isinstance(asset_id, str):
                raise UserInputError(f"asset_id must be a string, got {type(asset_id).__name__}")
            if not asset_id:
                raise UserInputError("asset_id must be non-empty")
            normalized.append(asset_id)
        if not normalized:
            raise UserInputError("asset_ids must be a non-empty sequence")
        object.__setattr__(self, "asset_ids", tuple(normalized))
        object.__setattr__(self, "custom_feature_enabled", custom_feature_enabled)
        object.__setattr__(self, "topic", "market")

    @property
    def token_ids(self) -> Sequence[str]:
        """Deprecated alias for :attr:`asset_ids`."""

        return self.asset_ids


@dataclass(frozen=True, slots=True, kw_only=True)
class CryptoPricesSpec:
    """Subscribe to realtime crypto price updates for a topic.

    When ``symbols`` is omitted, the subscription receives all symbols for the
    selected topic.
    """

    topic: CryptoPricesTopic
    symbols: Sequence[str] | None = None

    def __post_init__(self) -> None:
        if self.topic not in _CRYPTO_PRICES_TOPICS:
            raise UserInputError(
                f"topic must be one of {sorted(_CRYPTO_PRICES_TOPICS)}, got {self.topic!r}"
            )
        if self.symbols is not None:
            if isinstance(self.symbols, str | bytes):
                raise UserInputError("symbols must be a sequence of symbols, not a single string")
            normalized: list[str] = []
            for s in self.symbols:
                if not isinstance(s, str):
                    raise UserInputError(f"symbol must be a string, got {type(s).__name__}")
                if not s:
                    raise UserInputError("symbol must be non-empty")
                normalized.append(s)
            if not normalized:
                raise UserInputError("symbols must be non-empty when provided")
            object.__setattr__(self, "symbols", tuple(normalized))


@dataclass(frozen=True, slots=True, kw_only=True)
class UserSpec:
    """Subscribe to authenticated user order and trade events.

    When ``markets`` is omitted, the subscription receives user events for all
    markets available to the authenticated account.
    """

    markets: Sequence[str] | None = None
    topic: Literal["user"] = field(default="user", init=False)

    def __post_init__(self) -> None:
        if self.markets is None:
            return
        if isinstance(self.markets, str | bytes):
            raise UserInputError("markets must be a sequence of market ids, not a single string")
        normalized: list[str] = []
        for m in self.markets:
            if isinstance(m, bool) or not isinstance(m, str):
                raise UserInputError(f"market must be a string, got {type(m).__name__}")
            if not m:
                raise UserInputError("market must be non-empty")
            normalized.append(m)
        object.__setattr__(self, "markets", tuple(normalized) if normalized else None)


# CORE-subset aliases. py-sdk's ``PublicSubscription`` / ``SecureSubscription``
# also fold in SportsSpec / CommentsSpec / EquityPricesSpec — those topics are
# DEFERRED here, so the mirror's aliases name only the core specs.
PublicSubscription = MarketSpec | CryptoPricesSpec
SecureSubscription = PublicSubscription | UserSpec
Subscription = SecureSubscription


__all__ = [
    "CryptoPricesSpec",
    "CryptoPricesTopic",
    "MarketSpec",
    "PublicSubscription",
    "SecureSubscription",
    "Subscription",
    "UserSpec",
]
