"""Feature-dark ``/v1/simulation`` helpers.

These methods exist so typed clients can call the declared public contract.
The live router returns 404 until ``FEATURE_SIMULATION_API_ENABLED`` is on.
This module does not flip that flag and does not claim commercial activation.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Mapping
from typing import Any


class SimulationNamespace:
    """Sync helpers for fill, coverage, book, and backtest jobs."""

    def __init__(self, transport: Any) -> None:
        self._transport = transport

    def fill(
        self,
        *,
        condition_id: str,
        shares: str,
        at: str,
        side: str = "BUY",
        outcome: str = "Yes",
        fill_model: str = "depth_walk",
        token_id: str | None = None,
        limit_price: str | None = None,
    ) -> dict[str, Any]:
        """``POST /v1/simulation/fill`` — point-in-time counterfactual fill."""
        body: dict[str, Any] = {
            "condition_id": condition_id,
            "shares": str(shares),
            "at": at,
            "side": side,
            "outcome": outcome,
            "fill_model": fill_model,
        }
        if token_id is not None:
            body["token_id"] = token_id
        if limit_price is not None:
            body["limit_price"] = str(limit_price)
        # A counterfactual: no position or balance changes, so a retry is
        # safe (at worst it charges the fill meter a second time).
        return self._transport.request(
            "POST", "/v1/simulation/fill", json_body=body, retry_safe=True
        )

    def coverage(
        self,
        condition_id: str,
        *,
        start: str | None = None,
        end: str | None = None,
    ) -> dict[str, Any]:
        """``GET /v1/simulation/coverage``."""
        params: dict[str, Any] = {"condition_id": condition_id}
        if start is not None:
            params["start"] = start
        if end is not None:
            params["end"] = end
        return self._transport.request("GET", "/v1/simulation/coverage", params=params)

    def fill_models(self) -> dict[str, Any]:
        """``GET /v1/simulation/fill-models``."""
        return self._transport.request("GET", "/v1/simulation/fill-models")

    def book(
        self,
        *,
        condition_id: str,
        at: str,
        token_id: str | None = None,
        outcome: str = "Yes",
        depth: int = 10,
    ) -> dict[str, Any]:
        """``GET /v1/simulation/book`` — reconstructed book at one timestamp."""
        params: dict[str, Any] = {
            "condition_id": condition_id,
            "at": at,
            "outcome": outcome,
            "depth": depth,
        }
        if token_id is not None:
            params["token_id"] = token_id
        return self._transport.request("GET", "/v1/simulation/book", params=params)

    def create_backtest(
        self,
        *,
        condition_ids: list[str],
        start: str,
        end: str,
        strategy: Mapping[str, Any],
        initial_bankroll: str = "1000",
        token_ids: Mapping[str, str] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """``POST /v1/simulation/backtests`` — enqueue a declarative job."""
        body: dict[str, Any] = {
            "condition_ids": list(condition_ids),
            "start": start,
            "end": end,
            "strategy": dict(strategy),
            "initial_bankroll": str(initial_bankroll),
        }
        if token_ids is not None:
            body["token_ids"] = dict(token_ids)
        return self._transport.request(
            "POST",
            "/v1/simulation/backtests",
            json_body=body,
            # The server dedupes on the key, so a retry cannot enqueue a second
            # job; a fresh UUID4 is sent when the caller passes none.
            idempotency_key=idempotency_key or str(uuid.uuid4()),
            retry_safe=True,
        )

    def list_backtests(
        self, *, cursor: str | None = None, limit: int = 20
    ) -> dict[str, Any]:
        """``GET /v1/simulation/backtests``."""
        params: dict[str, Any] = {"limit": limit}
        if cursor is not None:
            params["cursor"] = cursor
        return self._transport.request("GET", "/v1/simulation/backtests", params=params)

    def get_backtest(self, job_id: str) -> dict[str, Any]:
        """``GET /v1/simulation/backtests/{job_id}``."""
        return self._transport.request("GET", f"/v1/simulation/backtests/{job_id}")

    def list_trades(
        self,
        job_id: str,
        *,
        cursor: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """``GET /v1/simulation/backtests/{job_id}/trades``."""
        params: dict[str, Any] = {"limit": limit}
        if cursor is not None:
            params["cursor"] = cursor
        return self._transport.request(
            "GET", f"/v1/simulation/backtests/{job_id}/trades", params=params
        )

    def list_equity(
        self,
        job_id: str,
        *,
        cursor: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """``GET /v1/simulation/backtests/{job_id}/equity`` — keyset, not a dump."""
        params: dict[str, Any] = {"limit": limit}
        if cursor is not None:
            params["cursor"] = cursor
        return self._transport.request(
            "GET", f"/v1/simulation/backtests/{job_id}/equity", params=params
        )

    def cancel_backtest(self, job_id: str) -> dict[str, Any]:
        """``DELETE /v1/simulation/backtests/{job_id}``."""
        return self._transport.request("DELETE", f"/v1/simulation/backtests/{job_id}")

    def wait(
        self,
        job_id: str,
        *,
        timeout: float = 30.0,
        interval: float = 0.25,
    ) -> dict[str, Any]:
        """Poll ``get_backtest`` until a terminal status or timeout."""
        deadline = time.monotonic() + timeout
        last: dict[str, Any] = {}
        while time.monotonic() < deadline:
            last = self.get_backtest(job_id)
            if last.get("status") in {"completed", "failed", "cancelled"}:
                return last
            time.sleep(interval)
        return last


class AsyncSimulationNamespace:
    """Async twin of :class:`SimulationNamespace`."""

    def __init__(self, transport: Any) -> None:
        self._transport = transport

    async def fill(
        self,
        *,
        condition_id: str,
        shares: str,
        at: str,
        side: str = "BUY",
        outcome: str = "Yes",
        fill_model: str = "depth_walk",
        token_id: str | None = None,
        limit_price: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "condition_id": condition_id,
            "shares": str(shares),
            "at": at,
            "side": side,
            "outcome": outcome,
            "fill_model": fill_model,
        }
        if token_id is not None:
            body["token_id"] = token_id
        if limit_price is not None:
            body["limit_price"] = str(limit_price)
        # A counterfactual: no position or balance changes, so a retry is
        # safe (at worst it charges the fill meter a second time).
        return await self._transport.request(
            "POST", "/v1/simulation/fill", json_body=body, retry_safe=True
        )

    async def coverage(
        self,
        condition_id: str,
        *,
        start: str | None = None,
        end: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"condition_id": condition_id}
        if start is not None:
            params["start"] = start
        if end is not None:
            params["end"] = end
        return await self._transport.request("GET", "/v1/simulation/coverage", params=params)

    async def fill_models(self) -> dict[str, Any]:
        return await self._transport.request("GET", "/v1/simulation/fill-models")

    async def book(
        self,
        *,
        condition_id: str,
        at: str,
        token_id: str | None = None,
        outcome: str = "Yes",
        depth: int = 10,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "condition_id": condition_id,
            "at": at,
            "outcome": outcome,
            "depth": depth,
        }
        if token_id is not None:
            params["token_id"] = token_id
        return await self._transport.request("GET", "/v1/simulation/book", params=params)

    async def create_backtest(
        self,
        *,
        condition_ids: list[str],
        start: str,
        end: str,
        strategy: Mapping[str, Any],
        initial_bankroll: str = "1000",
        token_ids: Mapping[str, str] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "condition_ids": list(condition_ids),
            "start": start,
            "end": end,
            "strategy": dict(strategy),
            "initial_bankroll": str(initial_bankroll),
        }
        if token_ids is not None:
            body["token_ids"] = dict(token_ids)
        return await self._transport.request(
            "POST",
            "/v1/simulation/backtests",
            json_body=body,
            # The server dedupes on the key, so a retry cannot enqueue a second
            # job; a fresh UUID4 is sent when the caller passes none.
            idempotency_key=idempotency_key or str(uuid.uuid4()),
            retry_safe=True,
        )

    async def list_backtests(
        self, *, cursor: str | None = None, limit: int = 20
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": limit}
        if cursor is not None:
            params["cursor"] = cursor
        return await self._transport.request("GET", "/v1/simulation/backtests", params=params)

    async def get_backtest(self, job_id: str) -> dict[str, Any]:
        return await self._transport.request("GET", f"/v1/simulation/backtests/{job_id}")

    async def list_trades(
        self,
        job_id: str,
        *,
        cursor: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": limit}
        if cursor is not None:
            params["cursor"] = cursor
        return await self._transport.request(
            "GET", f"/v1/simulation/backtests/{job_id}/trades", params=params
        )

    async def list_equity(
        self,
        job_id: str,
        *,
        cursor: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": limit}
        if cursor is not None:
            params["cursor"] = cursor
        return await self._transport.request(
            "GET", f"/v1/simulation/backtests/{job_id}/equity", params=params
        )

    async def cancel_backtest(self, job_id: str) -> dict[str, Any]:
        return await self._transport.request("DELETE", f"/v1/simulation/backtests/{job_id}")

    async def wait(
        self,
        job_id: str,
        *,
        timeout: float = 30.0,
        interval: float = 0.25,
    ) -> dict[str, Any]:
        import asyncio

        deadline = time.monotonic() + timeout
        last: dict[str, Any] = {}
        while time.monotonic() < deadline:
            last = await self.get_backtest(job_id)
            if last.get("status") in {"completed", "failed", "cancelled"}:
                return last
            await asyncio.sleep(interval)
        return last
