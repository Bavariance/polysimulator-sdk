"""Synchronous public client mirroring py-sdk's ``polymarket.clients.public``.

This is the Phase-1 CLOB market-data READ surface. It holds an internal
:class:`polysim_sdk.PolySimClient` and routes HTTP through it, reusing the
proven read-path helpers in :mod:`polysim_sdk._shared`.

The sim->real swap: a bot constructs this ``PublicClient`` with a PolySim host +
``ps_live_*`` key for paper testing, then on real Polymarket swaps the import
prefix (``polysim_polymarket`` -> ``polymarket``), the host, and the auth. py-sdk's
real ``PublicClient`` takes an ``Environment`` (+ ``logger``); here we also accept
``host`` / ``api_key`` directly (the PolySim auth model is a single API key, not
an on-chain wallet) and accept-and-ignore the on-chain kwargs a porting author
leaves in place, so neither shape ``TypeError``s.

**DRY note:** every transport-free piece of logic this client uses — the
validation guards, the marginal-price walk, the book/market model adaptation,
the derived scalar reads (midpoint/price/spread/last-trade), the
``estimate_market_price`` input validation + band check — lives in
:mod:`polysim_polymarket.clients._common` and is shared *by import* with the
asynchronous :class:`~polysim_polymarket.clients.async_public.AsyncPublicClient`.
The two clients differ only in how they perform the HTTP read (this one blocks;
the async one ``await``\\s). Behaviour parity is structural, not copy-pasted.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any

from polysim_polymarket.clients import _common
from polysim_polymarket.clients._not_supported import PublicClientNotSupported
from polysim_polymarket.environments import PRODUCTION, Environment
from polysim_polymarket.models import (
    CurrentReward,
    LastTradePrice,
    LastTradePriceForToken,
    Market,
    MarketReward,
    MissingTradingApprovals,
    OrderBook,
    OrderSide,
    PriceHistoryInterval,
    PriceHistoryPoint,
    PriceRequest,
    TradingApprovalsState,
)
from polysim_polymarket.pagination import Page, Paginator, _EmptyPaginator
from polysim_sdk import PolySimClient
from polysim_sdk._http import DEFAULT_BASE_URL
from polysim_sdk._shared import _decode_cursor, _next_cursor


class PublicClient(PublicClientNotSupported):
    """Public, read-only Polymarket-compatible client over the PolySim API.

    Drop-in constructor: ``host`` + ``api_key`` cover the PolySim paper path,
    ``environment`` mirrors py-sdk's ``PublicClient(environment=...)``, and any
    on-chain kwargs a ported bot still passes (``chain_id``, ``signature_type``,
    ``funder``, ``private_key``, ``logger``, …) are accepted and ignored — paper
    trading has no chain, no signer, no funder. The API key is resolved from
    ``api_key=`` then the ``POLYSIM_API_KEY`` env (via ``PolySimClient``). It is
    optional, as on py-sdk's ``PublicClient``: without one, public reads work.

    Requests go to ``environment.clob_url``, so a custom :class:`Environment`
    actually changes where the client talks — a **paper-mode-only**
    convenience, since real py-sdk 0.7.1's ``Environment`` is opaque and not
    publicly constructible (see :mod:`polysim_polymarket.environments`). The
    drop-in-safe way to point a paper client at a different host is the
    explicit ``host=`` keyword below, which overrides the environment's
    ``clob_url`` and has no dependency on ``Environment`` at all; without it,
    ``client.environment.clob_url`` is the real target host.
    """

    def __init__(
        self,
        environment: Environment = PRODUCTION,
        *,
        host: str | None = None,
        api_key: str | None = None,
        **_ignored: Any,
    ) -> None:
        # On-chain / py-sdk-only kwargs (chain_id, signature_type, funder,
        # private_key, logger, …) land in **_ignored and have no effect.
        self._environment = environment
        # py-sdk internally routes every transport off the Environment's
        # (private, on 0.7.1) clob_url, so when no explicit host= override is
        # given we route to our own (public, paper-only) environment.clob_url
        # — that keeps ``client.environment.clob_url`` honest about where
        # requests actually go (a custom Environment is respected here, not
        # silently ignored — this is a paper-mode convenience with no
        # equivalent on real Polymarket 0.7.1, see the class docstring).
        # host= still wins as the explicit override; DEFAULT_BASE_URL is the
        # final fallback only if the environment carries no clob_url.
        base_url = host or environment.clob_url or DEFAULT_BASE_URL
        # PolySimClient falls back to POLYSIM_API_KEY when api_key is None.
        self._client = PolySimClient(api_key=api_key, base_url=base_url)

    # ── environment / lifecycle ─────────────────────────────────────────────

    @property
    def environment(self) -> Environment:
        """The :class:`Environment` this client is configured against.

        A **property** (not a method), mirroring py-sdk's
        ``PublicClient.environment`` so a ported bot reads
        ``client.environment.clob_url`` without the call parens.
        """
        return self._environment

    def close(self) -> None:
        """Close the underlying HTTP transport."""
        self._client.close()

    def __enter__(self) -> PublicClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # ── order book ──────────────────────────────────────────────────────────

    def _book_for_token(self, token_id: str) -> dict[str, Any]:
        """Fetch the raw order-book payload for a token id (true-parity read).

        A **bare** token id routes to the token-native ``GET /v1/book?token_id=``
        endpoint — the parity path, since py-sdk always passes a real
        outcome-token id. The ``condition_id:YES`` / ``:NO`` **colon form** (plus
        ``:UP`` / ``:DOWN`` for UpDown markets) is our convenience extension: it
        keeps condition-id routing and threads the outcome through as a query
        param so ``:NO`` reads the NO book and ``:UP`` reads the UP book.
        """
        tid = str(token_id)
        if ":" in tid:
            market_id, _, outcome = tid.rpartition(":")
            outcome = outcome.upper()
            if outcome in ("YES", "NO", "UP", "DOWN") and market_id:
                return self._client.get_book(market_id, outcome=outcome)
        return self._client.get_book_by_token(tid)

    def get_order_book(
        self,
        *,
        asset_id: str | None = None,
        token_id: str | None = None,
    ) -> OrderBook:
        """Get the order book for a token. Mirrors py-sdk's ``get_order_book``.

        Delegates to the proven v1 read path: route the token, fetch the book
        via :class:`polysim_sdk.PolySimClient`, and adapt onto the py-sdk-shape
        :class:`~polysim_polymarket.models.OrderBook`. An empty ``token_id``
        raises ``UserInputError("token_id is required")`` (py-sdk's guard).
        """
        token_id = _common.resolve_asset_id(asset_id=asset_id, token_id=token_id)
        return _common.adapt_book(token_id, self._book_for_token(token_id))

    def get_order_books(
        self,
        *,
        asset_ids: Sequence[str] | None = None,
        token_ids: Sequence[str] | None = None,
    ) -> tuple[OrderBook, ...]:
        """Get order books for multiple tokens. Mirrors py-sdk's ``get_order_books``.

        One REST read per token (PolySim has no batch-book endpoint), returned
        in request order as a ``tuple[OrderBook, ...]`` — py-sdk's return shape.
        A bare ``str`` / empty ``token_ids`` raises ``UserInputError`` (py-sdk's
        guard), so ``token_ids="711"`` doesn't char-iterate into three reads.
        """
        validated = _common.resolve_asset_ids(asset_ids=asset_ids, token_ids=token_ids)
        return tuple(self.get_order_book(token_id=tid) for tid in validated)

    # ── midpoints / prices / spreads ────────────────────────────────────────

    def get_midpoint(self, *, asset_id: str | None = None, token_id: str | None = None) -> Decimal:
        """Get the midpoint price for a token. Mirrors py-sdk's ``get_midpoint``.

        ``(best_bid + best_ask) / 2`` on the token's book, as a ``Decimal``.

        Up/Down warning: an Up/Down outcome trades on a synthetic ~0.99 ladder,
        so this midpoint is *not* the underlying spot. Use the native client's
        spot/strike reads for the underlying.

        An empty / non-string ``token_id`` raises ``UserInputError`` (py-sdk's
        guard) before any read.
        """
        token_id = _common.resolve_asset_id(asset_id=asset_id, token_id=token_id)
        return _common.midpoint_from_book(self._book_for_token(token_id))

    def get_midpoints(
        self,
        *,
        asset_ids: Sequence[str] | None = None,
        token_ids: Sequence[str] | None = None,
    ) -> dict[str, Decimal]:
        """Get midpoint prices for multiple tokens, keyed by token id.

        A bare ``str`` / empty ``token_ids`` raises ``UserInputError`` (py-sdk's
        guard), so ``token_ids="711"`` doesn't char-iterate into three reads.
        """
        validated = _common.resolve_asset_ids(asset_ids=asset_ids, token_ids=token_ids)
        return {tid: self.get_midpoint(token_id=tid) for tid in validated}

    def get_price(
        self,
        *,
        asset_id: str | None = None,
        token_id: str | None = None,
        side: OrderSide,
    ) -> Decimal:
        """Get the executable price for a token side. Mirrors py-sdk's ``get_price``.

        Polymarket convention (the price a marketable order would *execute* at):
        ``BUY`` -> best **ASK** (the price you'd pay to buy the token), ``SELL``
        -> best **BID** (the price you'd receive to sell it). Computed from the
        token's current book and returned as a ``Decimal``.

        ``token_id`` is validated BEFORE ``side`` (py-sdk's ``build_price_request``
        order): an empty / non-string ``token_id`` raises ``UserInputError``
        even when ``side`` is also invalid. ``side`` is then case-SENSITIVE
        (py-sdk's contract): anything other than exactly ``"BUY"`` / ``"SELL"``
        raises ``UserInputError``.
        """
        token_id = _common.resolve_asset_id(asset_id=asset_id, token_id=token_id)
        _common.validate_side(side)
        return _common.price_from_book(self._book_for_token(token_id), side)

    def get_prices(
        self, *, requests: Sequence[PriceRequest]
    ) -> dict[str, dict[OrderSide, Decimal]]:
        """Get prices for multiple token-side requests. Mirrors ``get_prices``.

        Returns py-sdk's nested shape ``{token_id: {side: Decimal}}``. A bare
        ``str`` / ``PriceRequest`` / empty ``requests`` raises ``UserInputError``
        (py-sdk's guard) before any read.
        """
        validated = _common.require_nonempty_price_requests(requests)
        out: dict[str, dict[OrderSide, Decimal]] = {}
        for req in validated:
            out.setdefault(req.asset_id, {})[req.side] = self.get_price(
                asset_id=req.asset_id, side=req.side
            )
        return out

    def get_spread(self, *, asset_id: str | None = None, token_id: str | None = None) -> Decimal:
        """Get the bid-ask spread for a token. Mirrors py-sdk's ``get_spread``.

        ``best_ask - best_bid`` on the token's book, as a ``Decimal``. An empty /
        non-string ``token_id`` raises ``UserInputError`` (py-sdk's guard) before
        any read.
        """
        token_id = _common.resolve_asset_id(asset_id=asset_id, token_id=token_id)
        return _common.spread_from_book(self._book_for_token(token_id))

    def get_spreads(
        self,
        *,
        asset_ids: Sequence[str] | None = None,
        token_ids: Sequence[str] | None = None,
    ) -> dict[str, Decimal]:
        """Get bid-ask spreads for multiple tokens, keyed by token id.

        A bare ``str`` / empty ``token_ids`` raises ``UserInputError`` (py-sdk's
        guard), so ``token_ids="711"`` doesn't char-iterate into three reads.
        """
        validated = _common.resolve_asset_ids(asset_ids=asset_ids, token_ids=token_ids)
        return {tid: self.get_spread(token_id=tid) for tid in validated}

    # ── last trade price ────────────────────────────────────────────────────

    def get_last_trade_price(
        self,
        *,
        asset_id: str | None = None,
        token_id: str | None = None,
    ) -> LastTradePrice | None:
        """Get the most recent trade price for a token. Mirrors ``get_last_trade_price``.

        Returns ``None`` when the token has no trade history (py-sdk 0.6.0's
        "return None for tokens without trade history" fix — this mirror used to
        fabricate a ``side="BUY"`` sentinel for that case; that fabrication is
        exactly the gap py-sdk's fix closes, so we now return ``None`` too). An
        empty / non-string ``token_id`` raises ``UserInputError`` (py-sdk's guard)
        before any read.
        """
        token_id = _common.resolve_asset_id(asset_id=asset_id, token_id=token_id)
        price, side = _common.last_trade_from_book(self._book_for_token(token_id))
        if price is None:
            return None
        return LastTradePrice(price=price, side=side)

    def get_last_trade_prices(
        self,
        *,
        asset_ids: Sequence[str] | None = None,
        token_ids: Sequence[str] | None = None,
    ) -> tuple[LastTradePriceForToken, ...]:
        """Get the most recent trade prices for multiple tokens. Mirrors the plural.

        Returns a ``tuple[LastTradePriceForToken, ...]`` (py-sdk's shape) — the
        per-token element carries ``token_id`` alongside the price + side. A bare
        ``str`` / empty ``token_ids`` raises ``UserInputError`` (py-sdk's guard).
        """
        validated = _common.resolve_asset_ids(asset_ids=asset_ids, token_ids=token_ids)
        out: list[LastTradePriceForToken] = []
        for tid in validated:
            price, side = _common.last_trade_from_book(self._book_for_token(tid))
            out.append(
                LastTradePriceForToken(
                    asset_id=str(tid),
                    price=price if price is not None else Decimal("0"),
                    side=side,
                )
            )
        return tuple(out)

    # ── price history ───────────────────────────────────────────────────────

    def list_price_history(
        self,
        *,
        asset_id: str,
        interval: PriceHistoryInterval | None = None,
        start: int | datetime | None = None,
        end: int | datetime | None = None,
        as_of: int | datetime | None = None,
        bucket_seconds: int | None = None,
        page_size: int | None = None,
    ) -> Paginator[PriceHistoryPoint]:
        """List historical prices in USDC per share, oldest first.

        Mirrors py-sdk 0.10.0+'s ``list_price_history`` (the Data API v2 read
        that replaced ``get_price_history``). Validation is py-sdk's, before any
        request: exactly one of ``interval`` / ``start`` / ``as_of``; ``end``
        requires ``start``; windows span at most 15 days and ``end`` is
        exclusive (a point stamped at ``end`` is not served); ``bucket_seconds``
        bounds; ``page_size`` 1..10000 (default 10000).

        Served by ``GET /v1/prices-history`` (``interval``, ``startTs`` /
        ``endTs``, ``fidelity`` = ``bucket_seconds`` in minutes). The history is
        fetched once and paged locally; a ``start`` / ``end`` window wider than
        7 days is fetched as consecutive 7-day requests, since the upstream
        refuses a bounded window much past two weeks. A history the API sampled down to its
        720-point cap (its ``X-Polysim-History-Sampled`` header; on an older API,
        an ``interval``-only history that reaches the cap) ends on a page with
        ``limit_reached=True`` (completeness unknown). Pass ``start`` / ``end``
        for every point. An upstream history failure the API flags raises
        ``PolyApiException`` (503) instead of yielding an empty history, and a
        cursor whose rolling window has moved past its last point raises
        ``UserInputError`` (restart from the first page). ``as_of`` (an exact historical tick) and
        a ``bucket_seconds`` that is not a whole number of minutes raise
        :class:`~polysim_polymarket.errors.NotSupportedOnPaper`.
        """
        params, size = _common.build_list_price_history_query(
            method="list_price_history",
            asset_id=asset_id,
            interval=interval,
            start=start,
            end=end,
            as_of=as_of,
            bucket_seconds=bucket_seconds,
            page_size=page_size,
        )
        query_key = _common.price_history_query_key(params)
        fetched: list[tuple[tuple[PriceHistoryPoint, ...], bool]] = []

        def fetch(cursor: str | None) -> Page[PriceHistoryPoint]:
            resume = _common.decode_price_history_cursor(cursor, query_key)
            if not fetched:
                parts = []
                for chunk in _common.price_history_request_params(params):
                    headers: dict[str, str] = {}
                    payload = self._client._transport.request(
                        "GET", "/v1/prices-history", params=chunk, response_headers=headers
                    )
                    parts.append(
                        _common.price_history_from_response(
                            payload, headers, params=chunk, resolution_seconds=bucket_seconds
                        )
                    )
                fetched.append(_common.merge_price_history_parts(parts))
            points, sampled = fetched[0]
            return _common.price_history_page(
                points, resume, size, query_key=query_key, sampled=sampled
            )

        return Paginator(fetch=fetch)

    def get_price_history(
        self,
        *,
        asset_id: str | None = None,
        token_id: str | None = None,
        start_ts: int | None = None,
        end_ts: int | None = None,
        fidelity: int | None = None,
        interval: PriceHistoryInterval | None = None,
    ) -> tuple[PriceHistoryPoint, ...]:
        """Deprecated: removed from polymarket-client in 0.10.0; use :meth:`list_price_history`.

        Kept for one minor version (removed in polysim_polymarket 0.9.0) with
        the 0.9 contract: same parameters and ``UserInputError`` validation,
        ``GET /v1/prices-history``, a bare ``tuple[PriceHistoryPoint, ...]``.
        The points are the 0.10+ model; the old ``point.t`` / ``point.p`` still
        read as deprecated properties. Emits ``DeprecationWarning``.
        """
        _common.warn_get_price_history_deprecated()
        return self._price_history_legacy(
            asset_id=asset_id,
            token_id=token_id,
            start_ts=start_ts,
            end_ts=end_ts,
            fidelity=fidelity,
            interval=interval,
        )

    def _price_history_legacy(
        self,
        *,
        asset_id: str | None = None,
        token_id: str | None = None,
        start_ts: int | None = None,
        end_ts: int | None = None,
        fidelity: int | None = None,
        interval: PriceHistoryInterval | None = None,
    ) -> tuple[PriceHistoryPoint, ...]:
        token_id = _common.resolve_asset_id(asset_id=asset_id, token_id=token_id)
        params = _common.build_price_history_params(
            token_id=token_id,
            start_ts=start_ts,
            end_ts=end_ts,
            fidelity=fidelity,
            interval=interval,
        )
        headers: dict[str, str] = {}
        payload = self._client._transport.request(
            "GET", "/v1/prices-history", params=params, response_headers=headers
        )
        history = _common.parse_price_history(payload)
        return _common.map_price_history_with_headers(
            history, headers, resolution_seconds=fidelity * 60 if fidelity is not None else None
        )

    # ── market-order price estimation ───────────────────────────────────────

    def estimate_market_price(
        self,
        *,
        asset_id: str | None = None,
        token_id: str | None = None,
        side: OrderSide,
        amount: Decimal | int | float | str | None = None,
        shares: Decimal | int | float | str | None = None,
        order_type: str = "FOK",
    ) -> Decimal:
        """Estimate the execution (marginal) price for a market order.

        Mirrors py-sdk's ``estimate_market_price``: it returns the **marginal
        (limit) price** — the price of the worst book level the order has to
        touch to fill — NOT a size-weighted average. A ``BUY`` walks the asks
        cheapest-first accumulating *notional* (``size * price``) against
        ``amount`` (USD); a ``SELL`` walks the bids highest-first accumulating
        *shares* against ``shares``. The price of the level at which the
        cumulative first reaches the target is the result.

        ``order_type`` (``"FOK"`` default / ``"FAK"``) controls under-fill
        handling, mirroring py-sdk: an ``FOK`` order the book cannot fully fill
        raises :class:`~polysim_polymarket.errors.InsufficientLiquidityError`; an
        ``FAK`` order falls back to the worst (deepest) resting level's price. A
        resolved price outside the ``[tick_size, 1 - tick_size]`` band raises
        :class:`~polysim_polymarket.errors.UnexpectedResponseError`.

        Input validation mirrors py-sdk's ``UserInputError`` contract: ``token_id``
        must be a non-empty string; ``side`` is case-SENSITIVE (exactly ``"BUY"``
        / ``"SELL"``); a ``BUY`` requires ``amount`` and forbids ``shares``; a
        ``SELL`` requires ``shares`` and forbids ``amount``; the side-specific
        quantity must be a positive number; ``order_type`` must be ``"FOK"`` or
        ``"FAK"``.

        Up/Down warning: walks the outcome's synthetic ~0.99 ladder, so the
        result is the cost of the *outcome* token, not the underlying asset.
        """
        token_id = _common.resolve_asset_id(asset_id=asset_id, token_id=token_id)
        notional = _common.validate_estimate_inputs(
            token_id=token_id, side=side, amount=amount, shares=shares, order_type=order_type
        )
        book = self._book_for_token(token_id)
        return _common.estimate_from_book(
            book, side=side, notional=notional, order_type=order_type
        )

    # ── markets (gamma reads) ───────────────────────────────────────────────

    def get_market(
        self,
        *,
        id: str | None = None,
        slug: str | None = None,
        url: str | None = None,
        include_tag: bool | None = None,
        locale: str | None = None,
    ) -> Market:
        """Get a market. Mirrors py-sdk's ``get_market``.

        ``id`` (a condition id here) routes to ``GET /v1/markets/{id}`` and
        ``slug`` to ``GET /v1/markets/by-slug/{slug}``. ``url`` / ``include_tag``
        / ``locale`` are accepted for py-sdk signature parity and ignored — the
        PolySim market read has no URL-resolution, tag-inclusion or locale knob.

        Exactly one of ``id`` / ``slug`` must be given: zero (no-arg) or both
        raise ``UserInputError`` with py-sdk's exact market-lookup message
        (via :func:`_common.require_market_lookup_arg`), before any read.
        """
        _common.require_market_lookup_arg(id, slug)
        # require_market_lookup_arg guarantees exactly one of id/slug is set, so
        # the elif narrows ``slug`` to ``str`` for the type-checker.
        if id is not None:
            raw = self._client.get_market(id)
        elif slug is not None:
            raw = self._client.get_market_by_slug(slug)
        return _common.adapt_market(raw)

    def list_markets(
        self,
        *,
        ascending: bool | None = None,
        closed: bool | None = None,
        clob_token_ids: str | Sequence[str] | None = None,
        condition_ids: str | Sequence[str] | None = None,
        cyom: bool | None = None,
        decimalized: bool | None = None,
        end_date_max: str | datetime | None = None,
        end_date_min: str | datetime | None = None,
        game_id: str | None = None,
        ids: int | Sequence[int] | None = None,
        include_tag: bool | None = None,
        liquidity_num_max: float | None = None,
        liquidity_num_min: float | None = None,
        locale: str | None = None,
        market_maker_addresses: str | Sequence[str] | None = None,
        order: str | None = None,
        onchain_event_ids: str | Sequence[str] | None = None,
        position_ids: str | Sequence[str] | None = None,
        question_ids: str | Sequence[str] | None = None,
        related_tags: bool | None = None,
        request_ids: str | Sequence[str] | None = None,
        resolution_status: str | None = None,
        rfq_enabled: bool | None = None,
        rewards_min_size: float | None = None,
        slug: str | Sequence[str] | None = None,
        sports_market_types: str | Sequence[str] | None = None,
        start_date_max: str | datetime | None = None,
        start_date_min: str | datetime | None = None,
        tag_id: int | None = None,
        tag_match: str | None = None,
        uma_resolution_status: str | None = None,
        version: str | Sequence[str] | None = None,
        volume_num_max: float | None = None,
        volume_num_min: float | None = None,
        page_size: int = 20,
    ) -> Paginator[Market]:
        """List markets. Mirrors py-sdk's ``list_markets``.

        Returns a :class:`~polysim_polymarket.pagination.Paginator` of
        :class:`~polysim_polymarket.models.Market`, so a ported bot drives it
        with ``.first_page()`` / ``.iter_items()`` exactly as on real Polymarket.

        The signature carries py-sdk's full gamma keyword set for a mechanical
        swap; the filters PolySimulator's ``GET /v1/markets`` supports
        (``closed`` and the common ones) forward server-side, and the gamma-only
        knobs PolySim has no analog for are accepted and ignored. Pagination is
        adapted from PolySim's offset model onto py-sdk's cursor surface via the
        shared cursor<->offset helpers.
        """
        _common.reject_unserved_market_filters(
            onchain_event_ids=onchain_event_ids,
            request_ids=request_ids,
            resolution_status=resolution_status,
            version=version,
        )
        forward = _common.list_markets_forward(closed=closed, order=order, ascending=ascending)
        limit = _common.resolve_page_size(page_size)

        def fetch(cursor: str | None) -> Page[Market]:
            offset = _decode_cursor(cursor)
            if offset < 0:
                return Page(items=(), has_more=False)
            rows = self._client.list_markets(limit=limit, offset=offset, **forward)
            items = tuple(_common.adapt_market(row) for row in rows)
            next_cur = _next_cursor(offset, len(rows), limit)
            return Page(items=items, has_more=len(rows) >= limit, next_cursor=next_cur)

        return Paginator(fetch=fetch)

    # ── rewards (paper: honest empties, as on the secure client) ────────────

    def list_current_rewards(self, *, sponsored: bool | None = None) -> Paginator[CurrentReward]:
        """List current rewards — PAPER stub (empty paginator, no request).

        Mirrors py-sdk's public ``list_current_rewards``. PolySimulator runs no
        liquidity-rewards programme, so there is nothing to list; ``sponsored``
        is accepted for parity and inert. Same result as the secure client.
        """
        return _EmptyPaginator()  # type: ignore[return-value]

    def list_market_rewards(
        self, *, condition_id: str, sponsored: bool | None = None
    ) -> Paginator[MarketReward]:
        """List a market's rewards — PAPER stub (empty paginator, no request).

        Mirrors py-sdk's public ``list_market_rewards``; ``condition_id`` /
        ``sponsored`` are accepted for parity and inert.
        """
        return _EmptyPaginator()  # type: ignore[return-value]

    # ── trading approvals ───────────────────────────────────────────────────

    def get_trading_approvals_state(self, *, wallet: str) -> TradingApprovalsState:
        """Get a wallet's current on-chain trading-approval state — PAPER stub.

        Mirrors py-sdk's ``PublicClient.get_trading_approvals_state`` (v0.7.0,
        "DEV-565"). Paper trading has no on-chain allowances to lack, so this is
        an HONEST always-approved read (no network call): it does not validate
        or look up ``wallet`` — it always reports full approval, no matter what
        wallet address is passed. Pairs with the existing
        ``SecureClient.setup_trading_approvals`` no-op: a bot ported to real
        Polymarket calls this right after to confirm approvals landed.
        """
        return TradingApprovalsState(missing=MissingTradingApprovals(), is_fully_approved=True)
