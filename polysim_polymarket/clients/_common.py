"""Pure, transport-free logic shared by the sync + async public clients.

Both :class:`polysim_polymarket.clients.public.PublicClient` and
:class:`polysim_polymarket.clients.async_public.AsyncPublicClient` mirror the
**same** py-sdk CLOB-read subset. Only the HTTP call differs between them — the
sync client calls a blocking transport, the async client ``await``\\s an async
transport. Everything else (the parity-verified validation guards, the
side/token validation, the marginal-price walk, the book/market model
adaptation, the get_price BUY->ask mapping inputs) is *identical* by contract.

To keep the two clients from drifting, that identical logic lives here as free
functions of their arguments — never duplicated, never re-implemented per
client. A client method is then just "validate (shared) -> read (its own
transport) -> adapt (shared)". If parity logic changes, it changes in ONE place
and both clients move together.

These were proven in the original synchronous ``public.py`` (parity-verified
against the real py-sdk ``PublicClient``); this module is a pure-logic
extraction of that file, with zero behavioural change.
"""

from __future__ import annotations

import base64
import bisect
import hashlib
import json
import warnings
from collections.abc import Sequence
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from math import floor, isfinite
from typing import Any

from polysim_polymarket.errors import (
    InsufficientLiquidityError,
    NotSupportedOnPaper,
    PolyApiException,
    UnexpectedResponseError,
    UserInputError,
)
from polysim_polymarket.models import (
    Market,
    OrderBook,
    OrderSide,
    PriceHistoryPoint,
    PriceRequest,
    _require_nonempty,
)
from polysim_polymarket.pagination import Page
from polysim_sdk._shared import _book_sides

# Native list_markets reads one offset-page of this many rows per cursor step.
PAGE_LIMIT = 100

# PolySim's standard minimum price increment when a book omits ``tick_size``.
DEFAULT_TICK_SIZE = "0.01"
# Price/size scalars are quantised to 4 decimal places before becoming Decimals
# — the same precision the v1 mirror's string prices use, so a midpoint/spread
# Decimal here matches what a bot would compute on real Polymarket's 4dp grid.
PRICE_QUANT = Decimal("0.0001")

# py-sdk's valid order sides + price-history intervals (case-SENSITIVE).
VALID_ORDER_SIDES: frozenset[str] = frozenset({"BUY", "SELL"})
PRICE_HISTORY_INTERVALS: frozenset[str] = frozenset({"max", "1w", "1d", "6h", "1h"})


# ── validation guards ──────────────────────────────────────────────────────


def require_market_lookup_arg(id: str | None, slug: str | None) -> None:
    """Reject a market lookup that isn't given exactly one of ``id`` / ``slug``.

    Mirrors py-sdk's market-path builder (``_resolve_lookup`` in
    ``polymarket._internal.gamma_paths``): a market lookup must receive **exactly
    one** of ``id`` / ``slug`` / ``url`` — zero (no-arg) and two-or-more both
    raise the SAME ``UserInputError`` with py-sdk's exact message, so a ported
    bot's ``except UserInputError`` behaves identically. The mirror's
    ``get_market`` only routes ``id`` / ``slug`` (``url`` is accepted-and-ignored
    for signature parity), so the guard validates those two; this fires BEFORE
    any read so a bad-arg call never hits the network.
    """
    if (id is None) == (slug is None):
        raise UserInputError("Provide exactly one of id, slug, or url for market lookup.")


def require_nonempty_token_ids(token_ids: Sequence[str]) -> tuple[str, ...]:
    """Reject a bare ``str``/``bytes`` or empty ``token_ids`` like py-sdk.

    Mirrors py-sdk's ``_require_nonempty_token_ids``: a bare ``str``/``bytes``
    would char-iterate (``token_ids="711"`` -> three single-char reads), so it is
    rejected; an empty sequence is rejected too. Returns the validated ids as a
    tuple. Error type + messages match py-sdk exactly so the prefix swap keeps a
    bot's ``except UserInputError`` behaviour identical.

    .. deprecated:: py-sdk 0.8.0
       Superseded by :func:`resolve_asset_ids`, which carries py-sdk 0.8.0's
       ``asset_ids`` / ``token_ids`` dual-argument contract. Retained because the
       plural guard is still reachable through the legacy ``token_ids=`` path and
       because removing it would break any caller that imported it.
    """
    if isinstance(token_ids, (str, bytes)):
        raise UserInputError("token_ids must be a sequence of strings, not a single string.")
    if not token_ids:
        raise UserInputError("token_ids must be a non-empty sequence.")
    return tuple(token_ids)


# ── canonical CLOB asset identifiers (py-sdk 0.8.0 ``token_id`` -> ``asset_id``) ──
#
# py-sdk 0.8.0 renamed the CLOB "token" concept to "asset" so a single identifier
# can name either a CTF outcome-token id (protocol v1) or a v2 *position* id --
# upstream's ``ClobAssetId = TokenId | PositionId``. The rename is deliberately
# backward compatible: every call site gained an ``asset_id`` / ``asset_ids``
# keyword ALONGSIDE the now-optional legacy ``token_id`` / ``token_ids``, and the
# two are mutually exclusive.
#
# These three helpers mirror ``polymarket._internal.actions.exchange_asset``
# one-for-one, INCLUDING its exact error strings (note: unlike the older
# ``require_nonempty_token_ids`` guards above, upstream's plural messages here
# carry NO trailing period, and the message names whichever keyword the CALLER
# actually used). A ported bot's ``except UserInputError`` therefore sees byte-
# identical text across the prefix swap.
#
# PAPER-MODE NOTE: accepting a v2 position id is a *naming* widening only. Paper
# mode has no v2 combo positions, so such an id simply will not resolve against
# PolySimulator's market universe -- the same "unknown id" seam that already
# applies to any Polymarket token id we do not carry. See the README's sim->real
# seam contract.


def require_nonempty(name: str, value: object) -> str:
    """Reject a non-string / empty value, naming the offending keyword.

    Mirrors py-sdk's ``polymarket._internal.validation.require_nonempty``: a
    non-``str`` raises ``"<name> must be a string, got <type>."`` and an empty
    string raises ``"<name> is required"``. The ``name`` is threaded through so
    the message names the keyword the caller actually passed (``asset_id`` vs
    ``token_id``), exactly as upstream does.

    The single implementation lives in :mod:`polysim_polymarket.models` because
    ``PriceRequest.__init__`` needs it and ``_common`` already imports ``models``
    — re-exporting here keeps the import edge acyclic while giving client code
    one obvious place to reach for it.
    """
    return _require_nonempty(name, value)


def resolve_asset_id(*, asset_id: str | None, token_id: str | None) -> str:
    """Resolve exactly one of ``asset_id`` / ``token_id`` to a CLOB asset id.

    Mirrors ``polymarket._internal.actions.exchange_asset.resolve_asset_id``.
    Passing both raises; passing neither raises; the surviving value is then
    validated as a non-empty string under the name the caller used.
    """
    if asset_id is not None and token_id is not None:
        raise UserInputError("asset_id and token_id are mutually exclusive")
    value = asset_id if asset_id is not None else token_id
    if value is None:
        raise UserInputError("Provide exactly one of asset_id or token_id")
    field = "asset_id" if asset_id is not None else "token_id"
    return require_nonempty(field, value)


def resolve_optional_asset_id(*, asset_id: str | None, token_id: str | None) -> str | None:
    """``resolve_asset_id`` for filters where omitting the id entirely is legal.

    Mirrors ``exchange_asset.resolve_optional_asset_id``: both-given still
    raises, but neither-given returns ``None`` instead of raising.
    """
    if asset_id is not None and token_id is not None:
        raise UserInputError("asset_id and token_id are mutually exclusive")
    if asset_id is None and token_id is None:
        return None
    return resolve_asset_id(asset_id=asset_id, token_id=token_id)


def resolve_asset_ids(
    *, asset_ids: Sequence[str] | None, token_ids: Sequence[str] | None
) -> tuple[str, ...]:
    """Resolve exactly one of ``asset_ids`` / ``token_ids`` to a tuple of ids.

    Mirrors ``exchange_asset.resolve_asset_ids``, including the bare-``str``
    guard (so ``asset_ids="711"`` cannot char-iterate into three single-char
    reads) and the per-element ``"<field>[<index>]"`` naming in the element
    error messages.
    """
    if asset_ids is not None and token_ids is not None:
        raise UserInputError("asset_ids and token_ids are mutually exclusive")
    values = asset_ids if asset_ids is not None else token_ids
    if values is None:
        raise UserInputError("Provide exactly one of asset_ids or token_ids")
    field = "asset_ids" if asset_ids is not None else "token_ids"
    if isinstance(values, (str, bytes)):
        raise UserInputError(f"{field} must be a sequence of strings, not a single string")
    if not values:
        raise UserInputError(f"{field} must be a non-empty sequence")
    return tuple(
        require_nonempty(f"{field}[{index}]", value) for index, value in enumerate(values)
    )


def require_nonempty_price_requests(
    requests: Sequence[PriceRequest],
) -> tuple[PriceRequest, ...]:
    """Reject a bare ``str``/``bytes``/``PriceRequest`` or empty ``requests``.

    Mirrors py-sdk's ``_require_nonempty_price_requests`` (the ``get_prices``
    analog of the token-ids guard): a bare scalar would mis-iterate, and an empty
    sequence is rejected. Each entry's ``token_id`` and ``side`` are validated up
    front (before any read) exactly as py-sdk does — a non-``PriceRequest`` entry,
    an empty ``token_id``, or a non-uppercase ``side`` raises ``UserInputError``.
    Error type + messages match py-sdk exactly.
    """
    if isinstance(requests, (str, bytes, PriceRequest)):
        raise UserInputError("requests must be a sequence of PriceRequest values.")
    if not requests:
        raise UserInputError("requests must be a non-empty sequence.")
    validated: list[PriceRequest] = []
    for raw in requests:
        if not isinstance(raw, PriceRequest):
            raise UserInputError(f"each entry must be a PriceRequest, got {type(raw).__name__}.")
        require_nonempty("asset_id", raw.asset_id)
        validate_side(raw.side)
        validated.append(raw)
    return tuple(validated)


def require_nonempty_token_id(token_id: object) -> str:
    """Reject a non-string / empty ``token_id`` like py-sdk's ``require_nonempty``.

    Mirrors py-sdk: a non-``str`` raises ``"token_id must be a string, got
    <type>."`` and an empty string raises ``"token_id is required"``.
    """
    if not isinstance(token_id, str):
        raise UserInputError(f"token_id must be a string, got {type(token_id).__name__}.")
    if not token_id:
        raise UserInputError("token_id is required")
    return token_id


def validate_side(side: object) -> None:
    """Reject any side that is not exactly ``"BUY"`` / ``"SELL"`` (case-SENSITIVE).

    Mirrors py-sdk's ``_validate_side``: there is NO ``.upper()`` — ``"buy"`` /
    ``"Buy"`` are rejected with ``"side must be 'BUY' or 'SELL', got <repr>."``.
    """
    if side not in VALID_ORDER_SIDES:
        raise UserInputError(f"side must be 'BUY' or 'SELL', got {side!r}.")


def require_nonneg_int(name: str, value: object) -> None:
    """Reject a non-int / negative ``value`` like py-sdk's ``_require_nonneg_int``.

    ``None`` passes (the param is optional); ``bool`` is rejected (it is an
    ``int`` subclass); a non-``int`` raises ``"<name> must be an integer."`` and a
    negative value raises ``"<name> must be a non-negative integer."``.
    """
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int):
        raise UserInputError(f"{name} must be an integer.")
    if value < 0:
        raise UserInputError(f"{name} must be a non-negative integer.")


def require_positive_int(name: str, value: object) -> None:
    """Reject a non-int / non-positive ``value`` like py-sdk's ``_require_positive_int``."""
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int):
        raise UserInputError(f"{name} must be an integer.")
    if value <= 0:
        raise UserInputError(f"{name} must be a positive integer.")


def to_decimal(value: float | None) -> Decimal | None:
    """Quantise a float price/size to the 4dp grid as a :class:`Decimal`.

    Routes through ``str`` then ``Decimal`` (never ``Decimal(float)``) so no
    binary-float artefact leaks into the value, then snaps to 4dp.
    """
    if value is None:
        return None
    return Decimal(f"{value:.4f}").quantize(PRICE_QUANT)


def coerce_positive_decimal(name: str, value: object) -> Decimal:
    """Coerce a price/size/amount to a positive :class:`Decimal`.

    Mirrors py-sdk's ``coerce_positive_decimal``: ``bool`` is rejected (it is an
    ``int`` subclass), ``float`` routes through ``str`` to avoid binary-float
    artefacts, and a non-finite or non-positive value raises ``UserInputError``.
    """
    if isinstance(value, bool):
        raise UserInputError(f"{name} must be a positive number.")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, float):
        result = Decimal(str(value))
    elif isinstance(value, str):
        try:
            result = Decimal(value)
        except (ValueError, InvalidOperation) as error:
            raise UserInputError(
                f"{name} must be a valid decimal number: {value!r}"
            ) from error
    else:
        raise UserInputError(f"{name} must be a number, got {type(value).__name__}.")
    if not result.is_finite() or result <= 0:
        raise UserInputError(f"{name} must be a positive number.")
    return result


# ── order-book level parsing (Decimal) ─────────────────────────────────────


def decimal_book_sides(
    book: dict[str, Any],
) -> tuple[list[tuple[Decimal, Decimal]], list[tuple[Decimal, Decimal]]]:
    """Parse a PolySim book's sides as exact ``(price, size)`` Decimals.

    The marginal-price walk uses Decimals (not the float ``_book_sides``) so its
    cumulative-notional / cumulative-shares comparisons match py-sdk's exact
    Decimal arithmetic level-for-level.
    """
    return decimal_levels(book.get("bids")), decimal_levels(book.get("asks"))


def decimal_levels(raw: Any) -> list[tuple[Decimal, Decimal]]:
    """Normalise one side of the book to ``[(Decimal price, Decimal size), …]``."""
    out: list[tuple[Decimal, Decimal]] = []
    for lvl in raw or []:
        price: Any
        size: Any
        if isinstance(lvl, dict):
            price = lvl.get("price")
            size = lvl.get("size", lvl.get("quantity"))
        elif isinstance(lvl, (list, tuple)) and len(lvl) >= 2:
            price, size = lvl[0], lvl[1]
        else:
            continue
        try:
            out.append((Decimal(str(price)), Decimal(str(size))))
        except (TypeError, ValueError, InvalidOperation):
            continue
    return out


def book_tick_size(book: dict[str, Any]) -> Decimal:
    """The book's tick size as a Decimal, defaulting to PolySim's 0.01 grid."""
    raw = book.get("tick_size")
    if raw is None:
        return Decimal(DEFAULT_TICK_SIZE)
    try:
        return Decimal(str(raw))
    except (TypeError, ValueError, InvalidOperation):
        return Decimal(DEFAULT_TICK_SIZE)


def marginal_price(
    levels: list[tuple[Decimal, Decimal]],
    target: Decimal,
    order_type: str,
    *,
    by_notional: bool,
) -> Decimal:
    """Walk ``levels`` best-first; return the marginal (worst-touched) price.

    Mirrors py-sdk's ``_calculate_buy_market_price`` / ``_calculate_sell_market_price``:
    a BUY accumulates notional (``size * price``) toward ``target`` (USD); a SELL
    accumulates shares (``size``) toward ``target`` (share count). The price of
    the first level at which the cumulative reaches ``target`` is returned.

    ``levels`` must already be ordered best-execution-first. On under-fill an
    ``FOK`` raises ``InsufficientLiquidityError``; an ``FAK`` falls back to the
    worst (deepest) level's price (``levels[-1]``), matching py-sdk's fallback.
    """
    if not levels:
        raise InsufficientLiquidityError("No resting liquidity.")
    cumulative = Decimal(0)
    for price, size in levels:
        cumulative += (size * price) if by_notional else size
        if cumulative >= target:
            return price
    if order_type == "FOK":
        raise InsufficientLiquidityError("Insufficient liquidity for full fill.")
    return levels[-1][0]


# ── book / market model adaptation ─────────────────────────────────────────


def adapt_book(token_id: str, book: dict[str, Any]) -> OrderBook:
    """Adapt a raw PolySim book payload onto the py-sdk-shape ``OrderBook``.

    Parses the sides with the shared :func:`polysim_sdk._shared._book_sides`
    helper and formats the normalised float levels as strings (the model's
    ``_DecimalFromString`` accepts str/Decimal only). ``token_id`` echoes
    exactly what the caller asked for — py-sdk's contract is that the book is
    keyed by the requested asset id.

    Levels are normalised to py-sdk's :class:`~polysim_polymarket.models.OrderBook`
    ordering contract regardless of the wire order PolySim served: **bids
    ascending** by price (best/highest bid = ``bids[-1]``) and **asks
    descending** by price (best/lowest ask = ``asks[-1]``). That way a ported
    bot's ``book.bids[-1]`` / ``book.asks[-1]`` best-level reads behave the
    same here as on real Polymarket.
    """
    bids, asks = _book_sides(book)
    # py-sdk OrderBook contract: bids ascending, asks descending by price.
    # NOTE: this re-sort is a deliberate, fidelity-IMPROVING deviation from
    # py-sdk. py-sdk trusts the wire order (its OrderBook binds levels as the
    # server sends them); we instead normalise PolySim's book to the contract
    # ordering regardless of the order PolySim served, so a ported bot's
    # best-level reads (``book.bids[-1]`` / ``book.asks[-1]``) are correct
    # even if PolySim's wire order ever drifts. Safe because re-sorting a
    # correct book is a no-op and a mis-ordered book is repaired, never
    # corrupted.
    bids = sorted(bids, key=lambda lvl: lvl[0])
    asks = sorted(asks, key=lambda lvl: lvl[0], reverse=True)
    return OrderBook.model_validate(
        {
            "market": book.get("market") or str(token_id),
            "asset_id": str(token_id),
            "timestamp": (str(book["timestamp"]) if book.get("timestamp") else None),
            "bids": [{"price": str(p), "size": str(s)} for p, s in bids],
            "asks": [{"price": str(p), "size": str(s)} for p, s in asks],
            "min_order_size": (
                str(book["min_order_size"]) if book.get("min_order_size") is not None else "0"
            ),
            "tick_size": (
                str(book["tick_size"]) if book.get("tick_size") is not None
                else DEFAULT_TICK_SIZE
            ),
            "neg_risk": bool(book.get("neg_risk", False)),
            "last_trade_price": (
                str(book["last_trade_price"])
                if book.get("last_trade_price") is not None
                else None
            ),
            "hash": str(book.get("hash") or ""),
        }
    )


def adapt_market(raw: dict[str, Any]) -> Market:
    """Adapt a raw PolySim market dict onto the py-sdk-shape ``Market``.

    PolySim's ``GET /v1/markets`` ``MarketSummary`` rows identify markets by
    ``condition_id`` and omit top-level ``id`` (whereas Gamma-shaped payloads
    carry both ``id`` and ``conditionId``). Populate ``id`` from ``condition_id``
    (or ``conditionId`` / ``condition`` / ``market_id``) when ``id`` is absent so
    ``list_markets()`` validates cleanly and ``get_market(id=m.id)`` routes back
    to ``GET /v1/markets/{condition_id}``.

    PolySim also returns ``active`` / ``closed`` / ``neg_risk`` at the **top
    level**; py-sdk nests them under ``Market.state``. Build that nested
    ``state`` sub-dict here (unless the payload already nests it) so a ported
    bot reads ``market.state.closed`` exactly as on real Polymarket.
    """
    data = dict(raw)
    if data.get("id") is None:
        fallback_id = (
            data.get("condition_id")
            or data.get("conditionId")
            or data.get("condition")
            or data.get("market_id")
        )
        if isinstance(fallback_id, str) and fallback_id:
            data["id"] = fallback_id
    if "state" not in data:
        data["state"] = {
            "active": data.get("active"),
            "closed": data.get("closed"),
            "neg_risk": data.get("neg_risk"),
        }
    return Market.model_validate(data)


# ── derived scalar reads from a book (best bid/ask → mid/price/spread) ──────


def best_bid_ask_from_book(book: dict[str, Any]) -> tuple[float | None, float | None]:
    """Best bid / best ask floats for a raw book payload."""
    from polysim_sdk._shared import _best_ask, _best_bid

    bids, asks = _book_sides(book)
    return _best_bid(bids), _best_ask(asks)


def midpoint_from_book(book: dict[str, Any]) -> Decimal:
    """``(best_bid + best_ask) / 2`` on a book, as a Decimal (0 if one-sided)."""
    bid, ask = best_bid_ask_from_book(book)
    mid = (bid + ask) / 2 if bid is not None and ask is not None else None
    result = to_decimal(mid)
    return result if result is not None else Decimal("0")


def price_from_book(book: dict[str, Any], side: OrderSide) -> Decimal:
    """Executable price for a side: BUY -> best ASK, SELL -> best BID.

    The caller must have already validated ``side`` via :func:`validate_side`.
    """
    bid, ask = best_bid_ask_from_book(book)
    px = ask if side == "BUY" else bid
    result = to_decimal(px)
    return result if result is not None else Decimal("0")


def spread_from_book(book: dict[str, Any]) -> Decimal:
    """``best_ask - best_bid`` on a book, as a Decimal (0 if one-sided)."""
    bid, ask = best_bid_ask_from_book(book)
    spread = (ask - bid) if bid is not None and ask is not None else None
    result = to_decimal(spread)
    return result if result is not None else Decimal("0")


def last_trade_from_book(book: dict[str, Any]) -> tuple[Decimal | None, OrderSide]:
    """Last trade ``(price, side)`` from a book snapshot.

    PolySim's book carries ``last_trade_price`` but no trade side; py-sdk's
    ``LastTradePrice`` requires a side, so we default to ``BUY`` (the book
    snapshot does not distinguish maker/taker side). Price is ``None`` when the
    book has never traded.
    """
    raw = book.get("last_trade_price")
    price = Decimal(str(raw)) if raw is not None else None
    return price, "BUY"


# ── price-history forwarding + parsing ─────────────────────────────────────


def build_price_history_params(
    *,
    token_id: str,
    start_ts: int | None,
    end_ts: int | None,
    fidelity: int | None,
    interval: str | None,
) -> dict[str, Any]:
    """Validate price-history inputs (py-sdk's contract) and build PM params.

    Validation mirrors py-sdk's ``build_price_history_request``: ``token_id``
    must be a non-empty string; ``start_ts`` / ``end_ts`` are non-negative ints;
    ``fidelity`` is a positive int; ``interval`` must be one of py-sdk's allowed
    values — each bad value raises ``UserInputError`` before any request.
    """
    require_nonempty_token_id(token_id)
    require_nonneg_int("start_ts", start_ts)
    require_nonneg_int("end_ts", end_ts)
    require_positive_int("fidelity", fidelity)
    if interval is not None and interval not in PRICE_HISTORY_INTERVALS:
        raise UserInputError(
            f"interval must be one of {sorted(PRICE_HISTORY_INTERVALS)}, got {interval!r}."
        )
    params: dict[str, Any] = {"market": str(token_id), "format": "pm"}
    if start_ts is not None:
        params["startTs"] = start_ts
    if end_ts is not None:
        params["endTs"] = end_ts
    if fidelity is not None:
        params["fidelity"] = fidelity
    if interval is not None:
        params["interval"] = interval
    return params


def parse_price_history(payload: Any) -> list[Any]:
    """Validate a price-history payload's envelope and return its ``history`` list.

    py-sdk's ``parse_price_history`` contract: the payload must be a dict and its
    ``history`` must be a list — anything else is ``UnexpectedResponseError``, not
    a silent empty tuple. The caller maps the returned list onto
    ``PriceHistoryPoint`` (the mapping itself may raise, which the caller wraps).
    """
    if not isinstance(payload, dict):
        raise UnexpectedResponseError("price history response did not match expected shape")
    history = payload.get("history")
    if not isinstance(history, list):
        raise UnexpectedResponseError("price history response did not match expected shape")
    return history


def map_price_history(
    history: list[Any],
    *,
    resolution_seconds: int | None = None,
    served_resolution_seconds: int | None = None,
    exact_ticks: frozenset[int] = frozenset(),
) -> tuple[PriceHistoryPoint, ...]:
    """Map a validated wire ``history`` list onto ``tuple[PriceHistoryPoint, ...]``.

    The caller has already run :func:`parse_price_history` to obtain the
    envelope's ``history`` list of ``{"t": <epoch s>, "p": <price>}`` entries
    (``GET /v1/prices-history``'s Polymarket CLOB shape). Each becomes a py-sdk
    0.10+ :class:`~polysim_polymarket.models.PriceHistoryPoint`
    (``timestamp`` / ``price`` / ``resolution_seconds``). The bucket width is
    never measured from the spacing of the points: PM's CLOB stamps its
    points irregularly (a 1-minute series can hold points 31 s apart), so the
    smallest gap is not the width. ``served_resolution_seconds`` is the width
    the server reports serving (:data:`PRICE_HISTORY_RESOLUTION_HEADER`) and
    wins: the route may serve a coarser grain than the ``fidelity`` asked for
    (it floors per interval and falls back to the Data API's fixed grains).
    Without it (an older API, or a window sent without ``fidelity``), the
    width is the requested ``resolution_seconds``, else 60 (PM's documented
    one-minute default fidelity). Points stamped at a time in ``exact_ticks``
    (:data:`PRICE_HISTORY_EXACT_TICKS_HEADER`: the Data API's terminal
    observation and settlement point) are exact ticks and keep
    ``resolution_seconds`` 0, as polymarket-client reports them. An entry that
    doesn't match the point shape raises ``UnexpectedResponseError`` (py-sdk's
    contract) rather than being silently dropped.
    """
    try:
        raw = [(entry["t"], entry["p"]) for entry in history]
        if any(isinstance(t, bool) or not isinstance(t, int | float) for t, _ in raw):
            raise TypeError("t must be epoch seconds")
        if any(isinstance(p, bool) or not isinstance(p, int | float | str) for _, p in raw):
            raise TypeError("p must be a number")
        if served_resolution_seconds is not None:
            resolution_seconds = served_resolution_seconds
        elif resolution_seconds is None:
            resolution_seconds = 60
        return tuple(
            PriceHistoryPoint(
                timestamp=t,  # type: ignore[arg-type]  # epoch seconds, validated
                price=p,  # type: ignore[arg-type]  # number, validated
                resolution_seconds=0 if t in exact_ticks else resolution_seconds,
            )
            for t, p in raw
        )
    except (TypeError, ValueError, KeyError) as error:
        raise UnexpectedResponseError(
            "price history response did not match expected shape"
        ) from error


# ── list_price_history (py-sdk 0.10.0+, Data API v2) ───────────────────────


def warn_get_price_history_deprecated() -> None:
    """Warn once per call site that ``get_price_history`` is a deprecated alias."""
    warnings.warn(
        "get_price_history was removed from polymarket-client in 0.10.0; use "
        "list_price_history(asset_id=..., interval=... | start=..., end=...). "
        "polysim_polymarket keeps it until 0.9.0.",
        DeprecationWarning,
        stacklevel=3,
    )


# py-sdk 0.10.0+'s ``PriceHistoryInterval`` values (``1m`` is one MONTH).
LIST_PRICE_HISTORY_INTERVALS: tuple[str, ...] = ("max", "all", "1m", "1w", "1d", "6h", "1h")
_MAX_EPOCH_SECONDS = 253402300799
_PRICE_HISTORY_WINDOW_SECONDS = 15 * 86400
#: The widest ``startTs`` + ``endTs`` window sent in ONE request. Polymarket's
#: CLOB, which serves ``/v1/prices-history`` first, answers 400 "interval is
#: too long" to a bounded window longer than about two weeks (measured
#: 16.11), well inside py-sdk's 15-day limit, and a 400 is not a status the
#: API falls back to Data API v2 on. A longer window is fetched in chunks of
#: at most this span (:func:`price_history_request_params`).
PRICE_HISTORY_REQUEST_SPAN_SECONDS = 7 * 86400
PRICE_HISTORY_MAX_PAGE_SIZE = 10000
#: ``GET /v1/prices-history`` evenly samples an ``interval``-only history (no
#: ``startTs`` / ``endTs``) down to this many points, keeping the first and last
#: (the API's ``MAX_CLOB_MAX_INTERVAL_POINTS`` default). An explicit window is
#: never sampled.
PRICE_HISTORY_INTERVAL_POINT_CAP = 720


#: Response headers ``GET /v1/prices-history`` sets beside PM's ``{history}``
#: body (absent on APIs that predate them): the bucket width it served in
#: seconds, whether it sampled the series down to its point cap, and that the
#: upstream history read failed (the body is then an empty history that does
#: not mean "no history").
PRICE_HISTORY_RESOLUTION_HEADER = "x-polysim-history-resolution-seconds"
PRICE_HISTORY_SAMPLED_HEADER = "x-polysim-history-sampled"
PRICE_HISTORY_UNAVAILABLE_HEADER = "x-polysim-history-unavailable"
#: Comma-separated timestamps of the points the API served as exact ticks
#: (the Data API's ``resolution_seconds`` 0), which PM's body cannot carry.
PRICE_HISTORY_EXACT_TICKS_HEADER = "x-polysim-history-exact-ticks"


def _header_flag(headers: dict[str, str], name: str) -> bool | None:
    raw = (headers.get(name) or "").strip().lower()
    if raw in ("true", "1"):
        return True
    if raw in ("false", "0"):
        return False
    return None


def map_price_history_with_headers(
    history: list[Any], headers: dict[str, str], *, resolution_seconds: int | None
) -> tuple[PriceHistoryPoint, ...]:
    """:func:`map_price_history` with the width and exact ticks the API reported.

    ``headers`` are the response's, lower-cased. Every ``/v1/prices-history``
    read (``list_price_history`` and the deprecated ``get_price_history``)
    labels its points through here, so none falls back to a guessed width
    when the server stated the one it served.
    """
    served_width: int | None = None
    raw_width = (headers.get(PRICE_HISTORY_RESOLUTION_HEADER) or "").strip()
    if raw_width.isdigit() and int(raw_width) > 0:
        served_width = int(raw_width)
    exact_ticks = frozenset(
        int(tick)
        for tick in (headers.get(PRICE_HISTORY_EXACT_TICKS_HEADER) or "").split(",")
        if tick.strip().isdigit()
    )
    return map_price_history(
        history,
        resolution_seconds=resolution_seconds,
        served_resolution_seconds=served_width,
        exact_ticks=exact_ticks,
    )


def price_history_from_response(
    payload: Any,
    headers: dict[str, str],
    *,
    params: dict[str, Any],
    resolution_seconds: int | None,
) -> tuple[tuple[PriceHistoryPoint, ...], bool]:
    """Map one ``/v1/prices-history`` response: ``(points, may be sampled)``.

    ``headers`` are the response's, lower-cased. An upstream failure the API
    flags raises :class:`~polysim_polymarket.errors.PolyApiException` (503)
    instead of reading the empty body as a market without history.
    """
    if _header_flag(headers, PRICE_HISTORY_UNAVAILABLE_HEADER):
        raise PolyApiException(
            503,
            "Price history is unavailable upstream right now; the empty response "
            "does not mean the market has no history. Retry later.",
            code="PRICE_HISTORY_UNAVAILABLE",
        )
    points = map_price_history_with_headers(
        parse_price_history(payload), headers, resolution_seconds=resolution_seconds
    )
    sampled = price_history_may_be_sampled(
        params, len(points), reported=_header_flag(headers, PRICE_HISTORY_SAMPLED_HEADER)
    )
    return _clip_price_history(points, params), sampled


def _clip_price_history(
    points: tuple[PriceHistoryPoint, ...], params: dict[str, Any]
) -> tuple[PriceHistoryPoint, ...]:
    """The points in ``startTs`` <= t < ``endTs`` (``endTs`` is exclusive).

    The window is half-open like CLOB's ``startTs`` / ``endTs`` and Data API
    v2's ``start`` / ``end`` (the API trims to the same bounds). Upstream can
    still serve a terminal row stamped exactly at ``endTs``, or its live price
    after it. Kept, either is a point outside the range the caller asked for;
    in a chunked read it would also repeat the next chunk's first point, or
    make :func:`merge_price_history_parts` drop every point of the following
    chunk at or before it, duplicate timestamps included.
    """
    lo, hi = params.get("startTs"), params.get("endTs")
    if lo is None and hi is None:
        return points
    return tuple(
        p
        for p in points
        if (lo is None or p.timestamp.timestamp() >= lo)
        and (hi is None or p.timestamp.timestamp() < hi)
    )


def price_history_may_be_sampled(
    params: dict[str, Any], served: int, *, reported: bool | None = None
) -> bool:
    """Whether a served history may be a sample, not every point in the range.

    ``reported`` is the API's own answer (:data:`PRICE_HISTORY_SAMPLED_HEADER`)
    and wins. Without it (an older API): true for an ``interval``-only query
    whose response reached the API's point cap, since the series may have been
    thinned and its completeness is unknown.
    """
    if reported is not None:
        return reported
    explicit = "startTs" in params or "endTs" in params
    return not explicit and served >= PRICE_HISTORY_INTERVAL_POINT_CAP


def _price_history_timestamp(value: object) -> int | None:
    """py-sdk's ``_check_timestamp``: epoch-second int or tz-aware datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise UserInputError("datetime must be timezone-aware")
        try:
            seconds = floor(value.timestamp())
        except (OverflowError, OSError, ValueError) as error:
            raise UserInputError("datetime is outside the supported timestamp range") from error
    elif isinstance(value, bool) or type(value) is not int:
        raise UserInputError("Expected integer epoch seconds or a timezone-aware datetime")
    else:
        seconds = value
    if not 0 < seconds <= _MAX_EPOCH_SECONDS:
        raise UserInputError("Timestamp must be positive and no later than 9999-12-31T23:59:59Z")
    return seconds


def build_list_price_history_query(
    *,
    method: str,
    asset_id: object,
    interval: str | None,
    start: object,
    end: object,
    as_of: object,
    bucket_seconds: int | None,
    page_size: int | None,
) -> tuple[dict[str, Any], int]:
    """Validate ``list_price_history`` exactly like py-sdk 0.20, then map it.

    Validation (``UserInputError`` before any request) follows py-sdk's
    ``build_list_price_history_spec`` and keyset ``page_size`` guard, in order.
    The query maps onto ``GET /v1/prices-history``: ``interval`` -> ``interval``,
    ``start`` / ``end`` -> ``startTs`` / ``endTs``, ``bucket_seconds`` ->
    ``fidelity`` (whole minutes). ``as_of`` (an exact historical tick) has no
    PolySimulator route and raises :class:`NotSupportedOnPaper`, as does a
    ``bucket_seconds`` that is not a whole number of minutes.

    Returns ``(params, page_size)``; ``page_size`` defaults to py-sdk's 10000.
    """
    if interval is not None and interval not in LIST_PRICE_HISTORY_INTERVALS:
        raise UserInputError(
            f"interval must be one of {LIST_PRICE_HISTORY_INTERVALS}, got {interval!r}"
        )
    if type(asset_id) is not str or not asset_id:
        raise UserInputError("asset_id must be a non-empty string")
    if sum(value is not None for value in (interval, start, as_of)) != 1:
        raise UserInputError("Provide exactly one of interval, start, or as_of")
    if end is not None and start is None:
        raise UserInputError("end requires start")
    start_s, end_s, as_of_s = (_price_history_timestamp(v) for v in (start, end, as_of))
    if start_s is not None:
        until = end_s if end_s is not None else int(datetime.now(timezone.utc).timestamp())
        if until < start_s or until - start_s > _PRICE_HISTORY_WINDOW_SECONDS:
            raise UserInputError(
                "Price history windows must not end before start or exceed 15 days"
            )
    if as_of_s is not None and (bucket_seconds is not None or page_size is not None):
        raise UserInputError("as_of forbids bucket_seconds and page_size")
    if bucket_seconds is not None:
        minimum = 600 if interval in ("max", "all", "1m") else 300 if interval == "1w" else 60
        if type(bucket_seconds) is not int or not minimum <= bucket_seconds <= 86400:
            raise UserInputError(f"bucket_seconds must be between {minimum} and 86400")
    size = PRICE_HISTORY_MAX_PAGE_SIZE if page_size is None else page_size
    if type(size) is not int or size < 1:
        raise UserInputError("page_size must be a positive integer.")
    if size > PRICE_HISTORY_MAX_PAGE_SIZE:
        raise UserInputError(f"page_size must be at most {PRICE_HISTORY_MAX_PAGE_SIZE}.")
    if as_of_s is not None:
        raise NotSupportedOnPaper(
            f"{method}(as_of=...)",
            "PolySimulator's price history has no exact-tick lookup; "
            "pass interval= or start=/end= instead",
        )
    if bucket_seconds is not None and bucket_seconds % 60:
        raise NotSupportedOnPaper(
            f"{method}(bucket_seconds={bucket_seconds})",
            "PolySimulator buckets price history in whole minutes",
        )
    params: dict[str, Any] = {"market": asset_id, "format": "pm"}
    if interval is not None:
        params["interval"] = interval
    if start_s is not None:
        params["startTs"] = start_s
    if end_s is not None:
        params["endTs"] = end_s
    if bucket_seconds is not None:
        params["fidelity"] = bucket_seconds // 60
    return params, size


def price_history_request_params(params: dict[str, Any]) -> list[dict[str, Any]]:
    """The ``/v1/prices-history`` requests one ``list_price_history`` query needs.

    One, unless the query is a ``startTs`` + ``endTs`` window wider than
    :data:`PRICE_HISTORY_REQUEST_SPAN_SECONDS`: then consecutive windows of at
    most that span, oldest first, that tile it exactly (each ``endTs`` is the
    next ``startTs``; ``endTs`` is exclusive). A ``startTs``-only window is
    not split: the upstream serves it whole.
    """
    start, end = params.get("startTs"), params.get("endTs")
    if start is None or end is None or end - start <= PRICE_HISTORY_REQUEST_SPAN_SECONDS:
        return [params]
    chunks: list[dict[str, Any]] = []
    lo = start
    while lo < end:
        hi = min(lo + PRICE_HISTORY_REQUEST_SPAN_SECONDS, end)
        chunks.append({**params, "startTs": lo, "endTs": hi})
        lo = hi
    return chunks


def merge_price_history_parts(
    parts: Sequence[tuple[tuple[PriceHistoryPoint, ...], bool]],
) -> tuple[tuple[PriceHistoryPoint, ...], bool]:
    """Join the chunks of :func:`price_history_request_params`, oldest first.

    A point at or before the last one already joined is dropped, so a chunk
    boundary the upstream treats as inclusive does not repeat a point. The
    history may be sampled when any chunk may be.
    """
    merged: list[PriceHistoryPoint] = []
    sampled = False
    for points, part_sampled in parts:
        sampled = sampled or part_sampled
        if merged:
            last = merged[-1].timestamp
            points = tuple(p for p in points if p.timestamp > last)
        merged.extend(points)
    return tuple(merged), sampled


def price_history_query_key(params: dict[str, Any]) -> str:
    """A short digest of the ``/v1/prices-history`` query a cursor belongs to."""
    canonical = json.dumps(params, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def _encode_price_history_cursor(
    query_key: str, last: PriceHistoryPoint, same_time: int, page_size: int
) -> str:
    body = {"q": query_key, "t": last.timestamp.timestamp(), "n": same_time, "s": page_size}
    return base64.urlsafe_b64encode(json.dumps(body, separators=(",", ":")).encode()).decode()


def decode_price_history_cursor(
    cursor: str | None, query_key: str
) -> tuple[float, int, int] | None:
    """``(last timestamp served, points at that timestamp served, page size)``.

    ``None`` for no cursor. Called before the history is fetched, so a bad
    cursor costs no request. A cursor that is not one of ours, or that another
    query issued, raises :class:`UserInputError` rather than restarting or
    resuming at a position that means something else in this series.
    """
    if not cursor:
        return None
    try:
        # Strict: characters outside the URL-safe alphabet are an error, not
        # silently dropped (the default decoder skips them).
        raw = base64.b64decode(cursor.encode(), altchars=b"-_", validate=True)
        body = json.loads(raw)
        key, after, same_time, size = body["q"], body["t"], body["n"], body["s"]
        valid = (
            isinstance(key, str)
            and isinstance(after, int | float)
            and not isinstance(after, bool)
            # json.loads reads NaN / Infinity / 1e400; none is a point we served.
            and isfinite(after)
            and 0 < after <= _MAX_EPOCH_SECONDS
            and type(same_time) is int
            and same_time >= 1
            and type(size) is int
            and 1 <= size <= PRICE_HISTORY_MAX_PAGE_SIZE
        )
    except (ValueError, TypeError, KeyError, AttributeError, UnicodeDecodeError):
        valid = False
    if not valid:
        raise UserInputError("Invalid price history cursor")
    if key != query_key:
        raise UserInputError("This cursor belongs to a different price history query")
    return float(after), same_time, size


def _point_seconds(point: PriceHistoryPoint) -> float:
    return point.timestamp.timestamp()


def _continuation_lost(
    points: tuple[PriceHistoryPoint, ...],
    after: float,
    first_after: int,
    at_after: int,
    same_time: int,
) -> bool:
    """Whether the fetched history may be missing points right after the cursor.

    It is intact while it still holds a point at or before the cursor's last
    one (all the points that shared its timestamp, when it starts there), or
    while its first point is the very next bucket: no bucket fits in a gap no
    wider than one bucket.
    """
    if first_after == 0:
        if not points:
            return True
        first = points[0]
        width = first.resolution_seconds
        return not (width > 0 and _point_seconds(first) - after <= width)
    return first_after == at_after and at_after < same_time


def price_history_page(
    points: tuple[PriceHistoryPoint, ...],
    resume: tuple[float, int, int] | None,
    page_size: int,
    *,
    query_key: str,
    sampled: bool = False,
) -> Page[PriceHistoryPoint]:
    """Slice one fetched (oldest-first) history into py-sdk-style pages.

    ``resume`` is :func:`decode_price_history_cursor`'s result. The cursor
    records the query it came from and the last point it served (timestamp,
    plus how many points at that timestamp), not an offset. So a cursor
    resumed against a later fetch of a rolling window (``interval=``)
    continues right after the last point seen, without repeating points as
    the window moves, and a cursor from another query is refused. Like
    py-sdk, a resumed cursor keeps the page size it was issued with.

    A cursor whose last point the fetched history no longer reaches (a
    rolling window that moved more than one bucket past it) raises
    :class:`UserInputError`: points between the two may have dropped out of
    the window, so resuming would skip them silently. Restart from the first
    page.

    Positions are found by bisection, so each page costs ``O(log n)`` plus
    its own size, not a rescan of the history before it.

    ``sampled`` (see :func:`price_history_may_be_sampled`) marks the last page
    ``limit_reached=True``: py-sdk's "completeness unknown" signal, so a caller
    does not take a thinned series for every point in the range.
    """
    start = 0
    if resume is not None:
        after, same_time, page_size = resume
        first_after = bisect.bisect_right(points, after, key=_point_seconds)
        first_at = bisect.bisect_left(points, after, key=_point_seconds)
        at_after = first_after - first_at
        if _continuation_lost(points, after, first_after, at_after, same_time):
            raise UserInputError(
                "This price history cursor has expired: the history no longer "
                "reaches the last point it served. Restart from the first page."
            )
        start = first_at + min(same_time, at_after)
    end = start + page_size
    items = points[start:end]
    has_more = end < len(points)
    next_cursor = None
    if has_more:
        last = items[-1]
        same_time = 0
        index = end - 1
        while index >= 0 and points[index].timestamp == last.timestamp:
            same_time += 1
            index -= 1
        next_cursor = _encode_price_history_cursor(query_key, last, same_time, page_size)
    # The whole history is fetched in one request, so no page-depth limit
    # applies; only the API's sampling of a long interval leaves it unknown.
    return Page(
        items=items,
        has_more=has_more,
        next_cursor=next_cursor,
        limit_reached=sampled and not has_more,
    )


# ── estimate_market_price input validation + result-band check ─────────────


def validate_estimate_inputs(
    *,
    token_id: str,
    side: OrderSide,
    amount: Decimal | int | float | str | None,
    shares: Decimal | int | float | str | None,
    order_type: str,
) -> Decimal:
    """Mirror py-sdk's ``_validate_estimate_inputs`` (raises ``UserInputError``).

    Validation order matches py-sdk: ``token_id`` first (non-empty string),
    then case-SENSITIVE ``side`` ("BUY"/"SELL" only — NO ``.upper()``), then
    the side-specific quantity, then ``order_type``.
    """
    require_nonempty_token_id(token_id)
    if side == "BUY":
        if amount is None:
            raise UserInputError("amount is required for BUY estimates.")
        if shares is not None:
            raise UserInputError("shares must not be set for BUY estimates.")
        notional = coerce_positive_decimal("amount", amount)
    elif side == "SELL":
        if shares is None:
            raise UserInputError("shares is required for SELL estimates.")
        if amount is not None:
            raise UserInputError("amount must not be set for SELL estimates.")
        notional = coerce_positive_decimal("shares", shares)
    else:
        raise UserInputError(f"side must be 'BUY' or 'SELL', got {side!r}.")
    if order_type not in ("FAK", "FOK"):
        raise UserInputError(f"order_type must be 'FAK' or 'FOK', got {order_type!r}.")
    return notional


def estimate_from_book(
    book: dict[str, Any],
    *,
    side: OrderSide,
    notional: Decimal,
    order_type: str,
) -> Decimal:
    """Compute the marginal market-order price from a book (post-validation).

    The caller has already run :func:`validate_estimate_inputs` to obtain
    ``notional`` (USD for BUY, share count for SELL). A BUY walks the asks
    cheapest-first accumulating notional; a SELL walks the bids highest-first
    accumulating shares. A resolved price outside ``[tick_size, 1 - tick_size]``
    raises ``UnexpectedResponseError`` (py-sdk's band check).
    """
    bids, asks = decimal_book_sides(book)
    # py-sdk OrderBook ordering: bids ascending, asks descending. Walk
    # best-first: asks cheapest-first, bids highest-first.
    if side == "BUY":
        levels = sorted(asks, key=lambda lvl: lvl[0])  # cheapest ask first
        price = marginal_price(levels, notional, order_type, by_notional=True)
    else:
        levels = sorted(bids, key=lambda lvl: lvl[0], reverse=True)  # highest bid first
        price = marginal_price(levels, notional, order_type, by_notional=False)
    tick_size = book_tick_size(book)
    if price < tick_size or price > Decimal(1) - tick_size:
        raise UnexpectedResponseError(
            f"Resolved market price {price} fell outside the valid range "
            f"for tick size {tick_size}."
        )
    return price


# ── list_markets filter forwarding ─────────────────────────────────────────


def list_markets_forward(
    *,
    closed: bool | None,
    order: str | None,
    ascending: bool | None,
) -> dict[str, Any]:
    """Build the subset of py-sdk's gamma filters PolySim's ``/v1/markets`` honours.

    Only ``closed`` / ``order`` (-> ``sort``) / ``ascending`` forward server-side;
    the rest of py-sdk's gamma keyword set is accepted for signature parity and
    dropped (no PolySim analog).
    """
    forward: dict[str, Any] = {}
    if closed is not None:
        forward["closed"] = closed
    if order is not None:
        forward["sort"] = order
    if ascending is not None:
        forward["ascending"] = ascending
    return forward


def reject_unserved_market_filters(**filters: object) -> None:
    """Raise :class:`NotSupportedOnPaper` for a ``list_markets`` filter we cannot apply.

    py-sdk 0.14.0 added ``onchain_event_ids`` / ``request_ids`` /
    ``resolution_status`` / ``version``. PolySimulator's ``/v1/markets`` has no
    equivalent, and silently ignoring a filter would return markets the caller
    excluded, so a non-``None`` value raises instead. (The older gamma-only
    knobs keep their accept-and-ignore behaviour.)
    """
    for name, value in filters.items():
        if value is not None:
            raise NotSupportedOnPaper(
                f"list_markets({name}=...)",
                "PolySimulator's market catalogue cannot filter on it",
            )


def resolve_page_size(page_size: int) -> int:
    """Validate + clamp a ``list_markets`` page size to the effective request limit.

    Mirrors py-sdk's ``paginate_offset`` guard — a ``page_size < 1`` raises
    ``UserInputError("page_size must be a positive integer.")`` (a non-int /
    bool is also rejected). PolySimulator's ``/v1/markets`` hard-caps a page at
    :data:`PAGE_LIMIT` (100) rows, so a larger ``page_size`` is clamped down to
    that ceiling — the returned value is the effective ``limit`` the fetch +
    cursor boundary use, so ``page_size`` is honoured rather than ignored.
    """
    if not isinstance(page_size, int) or isinstance(page_size, bool):
        raise UserInputError("page_size must be a positive integer.")
    if page_size < 1:
        raise UserInputError("page_size must be a positive integer.")
    return min(page_size, PAGE_LIMIT)
