#!/usr/bin/env python3
"""Smallest possible end-to-end demo.

Reads the caller's profile + balance, then places a tiny IOC market BUY
and prints the realised fill (price, fee, slippage_bps) so a developer
trying the API for the first time has a concrete success-path
template to copy.

Note: the API returns monetary fields (balance, notional, fee, …) as JSON
*strings* — by design, so the thin SDK never lags the server on new fields.
Cast them with ``float()`` before doing arithmetic or ``:.2f`` formatting.
The ``_money`` helper below does exactly that.

Usage:
    POLYSIM_API_KEY=ps_live_… python 01_balance_and_market.py [MARKET_ID]
"""

from __future__ import annotations

import sys
import time

from polysim_sdk import PolySimClient
from polysim_sdk.exceptions import ApiError


def _money(value: object, default: float = 0.0) -> float:
    """Cast a string/number money field to float (API sends them as strings)."""
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


# Non-terminal statuses (Order Pipeline V2 acks with ACCEPTED, then fills).
_IN_FLIGHT = frozenset({"ACCEPTED", "PENDING", "OPEN"})
_NO_LIQUIDITY = frozenset({"fok_not_fillable", "ioc_not_fillable"})
_POLL_ATTEMPTS = 10
_POLL_INTERVAL_S = 1.0


def main() -> int:
    market_id = sys.argv[1] if len(sys.argv) > 1 else None

    client = PolySimClient()
    me = client.me()
    print(f"You: {me.get('email') or '?'}  tier={me.get('tier') or '?'}")
    print(f"Balance: ${_money(me.get('balance')):,.2f}")

    # If no market id given, pick the first hot one.
    if market_id is None:
        markets = client.list_markets(limit=5, hot_only=True)
        if not markets:
            print("No hot markets available. Pass a condition_id explicitly.", file=sys.stderr)
            return 1
        market_id = markets[0]["condition_id"]
        print(f"Using first hot market: {markets[0]['question'][:60]}")

    # Tiny FOK market BUY on Yes — 5 shares, worst-price 0.99 (YES outcomes
    # trade < $1 so any fill is acceptable). FOK fills in full or not at all,
    # and its response carries slippage against the price you saw plus your
    # new balance. PolySim follows Polymarket's
    # "marketable limit" model — every market order requires a worst-price
    # cap. There are no unlimited market orders.
    #
    # Markets enforce a minimum order size (commonly 5 shares — the value
    # GET /v1/markets/{id}/book advertises as ``min_order_size``); a too-small
    # order is rejected with a clear INVALID_ORDER_MIN_SIZE-style message.
    try:
        fill = client.place_order(
            market_id=market_id,
            side="BUY",
            outcome="Yes",
            quantity=5.0,
            order_type="market",
            price="0.99",
            time_in_force="FOK",
        )
    except ApiError as exc:
        print(f"Order failed: {exc}", file=sys.stderr)
        return 2

    # Under Order Pipeline V2 the POST can return ``accepted``: the order is
    # live and fills asynchronously. Poll it to a terminal status instead of
    # reporting a failure, or a user following the advice below would place a
    # second order while the first is still filling.
    order_id = fill.get("order_id") or fill.get("id")
    status = str(fill.get("status") or "").upper()
    for _ in range(_POLL_ATTEMPTS):
        if status not in _IN_FLIGHT or not order_id:
            break
        time.sleep(_POLL_INTERVAL_S)
        # A V2 market ack lives in the filled-order table; without source=
        # the lookup tries the limit-order table first, whose ids are an
        # independent sequence, and could return an unrelated order.
        polled = client.get_order(order_id, source="filled" if status == "ACCEPTED" else None)
        fill = {**fill, **polled}
        status = str(fill.get("status") or "").upper()
    # The polled order is the order-record shape, not the placement response:
    # the price is ``fill_price`` and notional / balance are absent.
    if fill.get("price") is None and fill.get("fill_price") is not None:
        fill["price"] = fill["fill_price"]
    price, shares = fill.get("price"), fill.get("quantity")
    if fill.get("notional") is None and price is not None and shares is not None:
        fill["notional"] = _money(price) * _money(shares)
    if status in _IN_FLIGHT:
        print(
            f"Order {order_id} is still {status} after {_POLL_ATTEMPTS * _POLL_INTERVAL_S:.0f}s. "
            f"It may still fill: check it with client.get_order({order_id!r}) "
            "before placing another.",
            file=sys.stderr,
        )
        return 4

    # A FOK that cannot fill in full is not an error: the API answers 200 with
    # status CANCELLED (cancelled_reason "fok_not_fillable"). Check before
    # reporting a fill.
    if status != "FILLED":
        reason = fill.get("cancelled_reason")
        if reason in _NO_LIQUIDITY:
            advice = "Too little liquidity within the 0.99 cap for 5 shares; try another market."
        elif status == "REJECTED_POSTACK":
            # The reconciler refused it after the ack (insufficient balance, a
            # slippage refusal, ...). GET /v1/orders/{id} does not report which,
            # so do not guess: another market will not fix a balance problem.
            reason = reason or "rejected after acceptance; the API does not report why"
            advice = "Check your balance and the order before placing another."
        else:
            advice = "Check the order before placing another."
        reason = reason or "no reason given"
        print(f"Not filled: order {order_id} is {status or 'UNKNOWN'} ({reason}). {advice}",
              file=sys.stderr)
        return 3

    print()
    print("✓ Filled:")
    print(f"  order_id    = {fill.get('order_id') or fill.get('id')}")
    print(f"  shares      = {fill.get('quantity')}")
    print(f"  fill price  = {fill.get('price')}")
    if fill.get("notional") is not None:
        print(f"  notional    = ${_money(fill.get('notional')):,.4f}")
    else:
        print("  notional    = (unset)")
    if fill.get("fee") is not None:
        print(f"  fee         = ${_money(fill['fee']):,.4f}  (Polymarket V2 — pass-through)")
    if fill.get("slippage_bps") is not None:
        print(f"  slippage    = {fill['slippage_bps']} bps")
    balance = fill.get("account_balance")
    if balance is not None:
        print(f"  new balance = ${_money(balance):,.2f}")
    else:
        # A polled V2 order record carries no balance, and me() would answer
        # from the same 5 s cache the startup call primed: the pre-trade value.
        print("  new balance = (not in this response; read it with client.me() in a few seconds)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
