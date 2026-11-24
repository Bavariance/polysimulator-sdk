"""Asynchronous public client mirroring py-sdk's ``polymarket.clients.async_public``.

The async twin of :class:`polysim_polymarket.clients.public.PublicClient`. It
holds an internal :class:`polysim_sdk.aio.AsyncPolySimClient` and routes HTTP
through it over ``httpx.AsyncClient``, so a fan-out workload (polling many
markets concurrently with ``asyncio.gather``) does N reads without N threads.

The sim->real swap is identical to the sync client's: a bot built against
``polysim_polymarket.AsyncPublicClient`` runs unchanged on real Polymarket by
swapping the import prefix (``polysim_polymarket`` -> ``polymarket``), the host,
and the auth.

**DRY note:** this client shares *all* of its transport-free logic with the sync
:class:`~polysim_polymarket.clients.public.PublicClient` by importing
:mod:`polysim_polymarket.clients._common`. The validation guards, the
marginal-price walk, the book/market adaptation, and the derived scalar reads are
literally the same functions both clients call — the *only* difference here is
that every HTTP read is ``await``\\ed. Behaviour parity with the sync client (and
hence with py-sdk) is structural, not copy-pasted: there is no second copy of the
pure logic that could drift.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from types import TracebackType
from typing import Any, overload

from polysim_polymarket.clients import _common
from polysim_polymarket.clients._not_supported import AsyncPublicClientNotSupported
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
from polysim_polymarket.pagination import AsyncPaginator, Page, _EmptyAsyncPaginator
from polysim_polymarket.streams import (
    CryptoPricesEvent,
    CryptoPricesSpec,
    MarketEvent,
    MarketSpec,
    SubscriptionHandle,
)
from polysim_polymarket.streams._stream_open import open_public_stream as _open_public_stream
from polysim_sdk._http import DEFAULT_BASE_URL
from polysim_sdk._shared import _decode_cursor, _next_cursor
from polysim_sdk.aio import AsyncPolySimClient


class AsyncPublicClient(AsyncPublicClientNotSupported):
    """Async, read-only Polymarket-compatible client over the PolySim API.

    Drop-in constructor identical to the sync client: ``host`` + ``api_key`` cover
    the PolySim paper path, ``environment`` mirrors py-sdk's
    ``AsyncPublicClient(environment=...)``, and any on-chain kwargs a ported bot
    still passes are accepted and ignored. The API key resolves from ``api_key=``
    then the ``POLYSIM_API_KEY`` env (via ``AsyncPolySimClient``). It is
    optional, as on py-sdk's ``AsyncPublicClient``: without one, public reads work.

    Lifecycle is async (matching py-sdk): ``await client.close()`` /
    ``await client.aclose()`` close the transport, and the client is an async
    context manager (``async with AsyncPublicClient(...) as client:``).

    Requests go to ``environment.clob_url`` unless an explicit ``host=``
    overrides it; ``client.environment.clob_url`` is honest about where
    requests actually go. This is a **paper-mode-only** convenience — real
    py-sdk 0.7.1's ``Environment`` is opaque and not publicly constructible
    (see :mod:`polysim_polymarket.environments`), so ``host=`` (not a custom
    ``Environment``) is the drop-in-safe way to point a paper client at a
    different host.
    """

    def __init__(
        self,
        environment: Environment = PRODUCTION,
        *,
        host: str | None = None,
        api_key: str | None = None,
        **_ignored: Any,
    ) -> None:
        # On-chain / py-sdk-only kwargs land in **_ignored and have no effect.
        self._environment = environment
        base_url = host or environment.clob_url or DEFAULT_BASE_URL
        # AsyncPolySimClient falls back to POLYSIM_API_KEY when api_key is None.
        self._client = AsyncPolySimClient(api_key=api_key, base_url=base_url)

    # ── environment / lifecycle ─────────────────────────────────────────────

    @property
    def environment(self) -> Environment:
        """The :class:`Environment` this client is configured against.

        A **property** (not a method), mirroring py-sdk's
        ``AsyncPublicClient.environment``.
        """
        return self._environment

    # ── realtime streams (CORE topics) ──────────────────────────────────────

    @overload
    async def subscribe(
        self, specs: MarketSpec, /, *, queue_size: int = ...
    ) -> SubscriptionHandle[MarketEvent]: ...
    @overload
    async def subscribe(
        self, specs: CryptoPricesSpec, /, *, queue_size: int = ...
    ) -> SubscriptionHandle[CryptoPricesEvent]: ...
    async def subscribe(
        self,
        specs: MarketSpec | CryptoPricesSpec,
        *,
        queue_size: int = 1024,
    ) -> SubscriptionHandle[Any]:
        """Subscribe to a CORE public realtime stream (``market`` / ``crypto_prices``).

        Mirrors py-sdk's positional-only ``specs`` ``subscribe`` for the CORE
        public specs. Pass one :class:`~polysim_polymarket.streams.MarketSpec` or
        :class:`~polysim_polymarket.streams.CryptoPricesSpec`. Returns a
        :class:`~polysim_polymarket.streams.SubscriptionHandle` — iterate it for
        events and ``close()`` it (or use it as an async context manager) when
        done.

        ``queue_size`` (a mirror-only keyword) sizes the handle's bounded queue;
        the handle drops oldest events under backpressure and counts losses in
        ``handle.dropped``.

        SCOPE: a single CORE spec per call. The DEFERRED topics
        (sports / comments / equity) and py-sdk's merged multi-spec
        ``subscribe(Sequence[...])`` (which returns one merged handle) are out of
        scope — pass specs one at a time and merge in application code if needed.
        """
        return _open_public_stream(self._client, specs, queue_size=queue_size)

    async def close(self) -> None:
        """Close the underlying async HTTP transport.

        Mirrors py-sdk's ``AsyncPublicClient.close`` (an ``async def``).
        """
        await self._client.aclose()

    async def aclose(self) -> None:
        """Alias for :meth:`close` matching ``AsyncPolySimClient.aclose`` naming.

        A mirror convenience (py-sdk's async public client ships only ``close``);
        provided so both spellings work for a bot used to either convention.
        """
        await self.close()

    async def __aenter__(self) -> AsyncPublicClient:
        return self

    async def __aexit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _tb: TracebackType | None,
    ) -> None:
        await self.close()

    # ── order book ──────────────────────────────────────────────────────────

    async def _book_for_token(self, token_id: str) -> dict[str, Any]:
        """Fetch the raw order-book payload for a token id (true-parity read).

        Same routing as the sync client's ``_book_for_token``: a bare token id
        routes to the token-native ``GET /v1/book?token_id=`` endpoint; the
        ``condition_id:YES`` / ``:NO`` colon form (plus ``:UP`` / ``:DOWN`` for
        UpDown markets) keeps condition-id routing and threads the outcome
        through as a query param so ``:NO`` reads the NO book and ``:UP`` reads
        the UP book.
        """
        tid = str(token_id)
        if ":" in tid:
            market_id, _, outcome = tid.rpartition(":")
            outcome = outcome.upper()
            if outcome in ("YES", "NO", "UP", "DOWN") and market_id:
                return await self._client.get_book(market_id, outcome=outcome)
        return await self._client.get_book_by_token(tid)

    async def get_order_book(
        self,
        *,
        asset_id: str | None = None,
        token_id: str | None = None,
    ) -> OrderBook:
        """Get the order book for a token. Mirrors py-sdk's ``get_order_book``."""
        token_id = _common.resolve_asset_id(asset_id=asset_id, token_id=token_id)
        return _common.adapt_book(token_id, await self._book_for_token(token_id))

    async def get_order_books(
        self,
        *,
        asset_ids: Sequence[str] | None = None,
        token_ids: Sequence[str] | None = None,
    ) -> tuple[OrderBook, ...]:
        """Get order books for multiple tokens. Mirrors ``get_order_books``.

        One REST read per token in request order. A bare ``str`` / empty
        ``token_ids`` raises ``UserInputError`` (py-sdk's guard) before any read.
        """
        validated = _common.resolve_asset_ids(asset_ids=asset_ids, token_ids=token_ids)
        out: list[OrderBook] = []
        for tid in validated:
            out.append(await self.get_order_book(token_id=tid))
        return tuple(out)

    # ── midpoints / prices / spreads ────────────────────────────────────────

    async def get_midpoint(
        self,
        *,
        asset_id: str | None = None,
        token_id: str | None = None,
    ) -> Decimal:
        """Get the midpoint price for a token. Mirrors py-sdk's ``get_midpoint``.

        An empty / non-string ``token_id`` raises ``UserInputError`` (py-sdk's
        guard) before any read.
        """
        token_id = _common.resolve_asset_id(asset_id=asset_id, token_id=token_id)
        return _common.midpoint_from_book(await self._book_for_token(token_id))

    async def get_midpoints(
        self,
        *,
        asset_ids: Sequence[str] | None = None,
        token_ids: Sequence[str] | None = None,
    ) -> dict[str, Decimal]:
        """Get midpoint prices for multiple tokens, keyed by token id."""
        validated = _common.resolve_asset_ids(asset_ids=asset_ids, token_ids=token_ids)
        out: dict[str, Decimal] = {}
        for tid in validated:
            out[tid] = await self.get_midpoint(token_id=tid)
        return out

    async def get_price(
        self,
        *,
        asset_id: str | None = None,
        token_id: str | None = None,
        side: OrderSide,
    ) -> Decimal:
        """Get the executable price for a token side. Mirrors ``get_price``.

        Polymarket convention: ``BUY`` -> best **ASK**, ``SELL`` -> best **BID**.
        ``token_id`` is validated BEFORE ``side`` (py-sdk's ``build_price_request``
        order): an empty / non-string ``token_id`` raises ``UserInputError`` even
        when ``side`` is also invalid. ``side`` is then case-SENSITIVE — anything
        else raises ``UserInputError``.
        """
        token_id = _common.resolve_asset_id(asset_id=asset_id, token_id=token_id)
        _common.validate_side(side)
        return _common.price_from_book(await self._book_for_token(token_id), side)

    async def get_prices(
        self, *, requests: Sequence[PriceRequest]
    ) -> dict[str, dict[OrderSide, Decimal]]:
        """Get prices for multiple token-side requests. Mirrors ``get_prices``.

        Returns py-sdk's nested shape ``{token_id: {side: Decimal}}``. A bare
        ``str`` / ``PriceRequest`` / empty ``requests`` raises ``UserInputError``
        before any read.
        """
        validated = _common.require_nonempty_price_requests(requests)
        out: dict[str, dict[OrderSide, Decimal]] = {}
        for req in validated:
            out.setdefault(req.asset_id, {})[req.side] = await self.get_price(
                asset_id=req.asset_id, side=req.side
            )
        return out

    async def get_spread(
        self,
        *,
        asset_id: str | None = None,
        token_id: str | None = None,
    ) -> Decimal:
        """Get the bid-ask spread for a token. Mirrors py-sdk's ``get_spread``.

        An empty / non-string ``token_id`` raises ``UserInputError`` (py-sdk's
        guard) before any read.
        """
        token_id = _common.resolve_asset_id(asset_id=asset_id, token_id=token_id)
        return _common.spread_from_book(await self._book_for_token(token_id))

    async def get_spreads(
        self,
        *,
        asset_ids: Sequence[str] | None = None,
        token_ids: Sequence[str] | None = None,
    ) -> dict[str, Decimal]:
        """Get bid-ask spreads for multiple tokens, keyed by token id."""
        validated = _common.resolve_asset_ids(asset_ids=asset_ids, token_ids=token_ids)
        out: dict[str, Decimal] = {}
        for tid in validated:
            out[tid] = await self.get_spread(token_id=tid)
        return out

    # ── last trade price ────────────────────────────────────────────────────

    async def get_last_trade_price(
        self,
        *,
        asset_id: str | None = None,
        token_id: str | None = None,
    ) -> LastTradePrice | None:
        """Get the most recent trade price for a token. Mirrors the singular.

        Returns ``None`` when the token has no trade history (py-sdk 0.6.0's
        "return None for tokens without trade history" fix — see the sync
        ``PublicClient.get_last_trade_price`` docstring for the full rationale).
        An empty / non-string ``token_id`` raises ``UserInputError`` (py-sdk's
        guard) before any read.
        """
        token_id = _common.resolve_asset_id(asset_id=asset_id, token_id=token_id)
        price, side = _common.last_trade_from_book(await self._book_for_token(token_id))
        if price is None:
            return None
        return LastTradePrice(price=price, side=side)

    async def get_last_trade_prices(
        self,
        *,
        asset_ids: Sequence[str] | None = None,
        token_ids: Sequence[str] | None = None,
    ) -> tuple[LastTradePriceForToken, ...]:
        """Get the most recent trade prices for multiple tokens. Mirrors the plural.

        Returns a ``tuple[LastTradePriceForToken, ...]`` — the per-token element
        carries ``token_id`` alongside the price + side. A bare ``str`` / empty
        ``token_ids`` raises ``UserInputError`` (py-sdk's guard).
        """
        validated = _common.resolve_asset_ids(asset_ids=asset_ids, token_ids=token_ids)
        out: list[LastTradePriceForToken] = []
        for tid in validated:
            price, side = _common.last_trade_from_book(await self._book_for_token(tid))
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
    ) -> AsyncPaginator[PriceHistoryPoint]:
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

        async def fetch(cursor: str | None) -> Page[PriceHistoryPoint]:
            resume = _common.decode_price_history_cursor(cursor, query_key)
            if not fetched:
                parts = []
                for chunk in _common.price_history_request_params(params):
                    headers: dict[str, str] = {}
                    payload = await self._client._transport.request(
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

        return AsyncPaginator(fetch=fetch)

    async def get_price_history(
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
        return await self._price_history_legacy(
            asset_id=asset_id,
            token_id=token_id,
            start_ts=start_ts,
            end_ts=end_ts,
            fidelity=fidelity,
            interval=interval,
        )

    async def _price_history_legacy(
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
        payload = await self._client._transport.request(
            "GET", "/v1/prices-history", params=params, response_headers=headers
        )
        history = _common.parse_price_history(payload)
        return _common.map_price_history_with_headers(
            history, headers, resolution_seconds=fidelity * 60 if fidelity is not None else None
        )

    # ── market-order price estimation ───────────────────────────────────────

    async def estimate_market_price(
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

        Mirrors py-sdk's ``estimate_market_price`` exactly (the shared ``_common``
        logic): the **marginal (limit) price**, not a size-weighted average. A
        BUY walks the asks cheapest-first against ``amount`` (USD); a SELL walks
        the bids highest-first against ``shares``. ``order_type`` FOK/FAK controls
        under-fill handling; a resolved price outside ``[tick, 1-tick]`` raises
        ``UnexpectedResponseError``. All input validation matches py-sdk.
        """
        token_id = _common.resolve_asset_id(asset_id=asset_id, token_id=token_id)
        notional = _common.validate_estimate_inputs(
            token_id=token_id, side=side, amount=amount, shares=shares, order_type=order_type
        )
        book = await self._book_for_token(token_id)
        return _common.estimate_from_book(
            book, side=side, notional=notional, order_type=order_type
        )

    # ── markets (gamma reads) ───────────────────────────────────────────────

    async def get_market(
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
        / ``locale`` are accepted for signature parity and ignored.

        Exactly one of ``id`` / ``slug`` must be given: zero (no-arg) or both
        raise ``UserInputError`` with py-sdk's exact market-lookup message
        (via :func:`_common.require_market_lookup_arg`), before any read.
        """
        _common.require_market_lookup_arg(id, slug)
        # require_market_lookup_arg guarantees exactly one of id/slug is set, so
        # the elif narrows ``slug`` to ``str`` for the type-checker.
        if id is not None:
            raw = await self._client.get_market(id)
        elif slug is not None:
            raw = await self._client.get_market_by_slug(slug)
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
    ) -> AsyncPaginator[Market]:
        """List markets. Mirrors py-sdk's async ``list_markets``.

        Returns an :class:`~polysim_polymarket.pagination.AsyncPaginator` of
        :class:`~polysim_polymarket.models.Market` — **synchronously** (no
        ``await``), exactly like py-sdk's async client: the awaiting happens when
        the bot drives the paginator (``await pag.first_page()`` /
        ``async for m in pag.iter_items()``).

        Same filter-forwarding contract as the sync client: only the filters
        PolySim's ``/v1/markets`` honours (``closed`` / ``order`` / ``ascending``)
        forward; the rest of py-sdk's gamma keyword set is accepted for signature
        parity and ignored.
        """
        _common.reject_unserved_market_filters(
            onchain_event_ids=onchain_event_ids,
            request_ids=request_ids,
            resolution_status=resolution_status,
            version=version,
        )
        forward = _common.list_markets_forward(closed=closed, order=order, ascending=ascending)
        limit = _common.resolve_page_size(page_size)

        async def fetch(cursor: str | None) -> Page[Market]:
            offset = _decode_cursor(cursor)
            if offset < 0:
                return Page(items=(), has_more=False)
            rows = await self._client.list_markets(limit=limit, offset=offset, **forward)
            items = tuple(_common.adapt_market(row) for row in rows)
            next_cur = _next_cursor(offset, len(rows), limit)
            return Page(items=items, has_more=len(rows) >= limit, next_cursor=next_cur)

        return AsyncPaginator(fetch=fetch)

    # ── rewards (paper: honest empties, as on the secure client) ────────────

    def list_current_rewards(
        self, *, sponsored: bool | None = None
    ) -> AsyncPaginator[CurrentReward]:
        """List current rewards — PAPER stub (empty paginator, no request).

        Mirrors py-sdk's public ``list_current_rewards``. PolySimulator runs no
        liquidity-rewards programme, so there is nothing to list; ``sponsored``
        is accepted for parity and inert. Same result as the secure client.
        """
        return _EmptyAsyncPaginator()  # type: ignore[return-value]

    def list_market_rewards(
        self, *, condition_id: str, sponsored: bool | None = None
    ) -> AsyncPaginator[MarketReward]:
        """List a market's rewards — PAPER stub (empty paginator, no request).

        Mirrors py-sdk's public ``list_market_rewards``; ``condition_id`` /
        ``sponsored`` are accepted for parity and inert.
        """
        return _EmptyAsyncPaginator()  # type: ignore[return-value]

    # ── trading approvals ───────────────────────────────────────────────────

    async def get_trading_approvals_state(self, *, wallet: str) -> TradingApprovalsState:
        """Get a wallet's current on-chain trading-approval state — PAPER stub.

        Mirrors the sync ``PublicClient.get_trading_approvals_state``: an
        HONEST always-approved read (no network call, no validation of
        ``wallet``) since paper trading has no on-chain allowances to lack.
        """
        return TradingApprovalsState(missing=MissingTradingApprovals(), is_fully_approved=True)
