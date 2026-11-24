"""Generate the polysim_polymarket parity artefacts from the real polymarket-client.

Run from ``examples/python-sdk`` with the pinned ``polymarket-client`` installed
(``pip install -e ".[dev]"``)::

    python scripts/gen_polymarket_parity.py          # rewrite the three outputs
    python scripts/gen_polymarket_parity.py --check  # exit 1 if any is stale

It introspects the four real clients (``PublicClient``, ``AsyncPublicClient``,
``SecureClient``, ``AsyncSecureClient``) and writes:

* ``polysim_polymarket/clients/_not_supported.py`` - one mixin per client with
  every public py-sdk method the mirror does not implement by hand. Each stub
  keeps py-sdk's parameter names, kinds and sync/async flavour and raises
  :class:`polysim_polymarket.errors.NotSupportedOnPaper` naming the method.
* ``PARITY.md`` - the per-method parity table (served / paper / not supported,
  with the PolySimulator route).
* the generated block of ``README.md`` listing the unsupported methods.

Every hand-implemented method must have an entry in :data:`ROUTES`, and every
stubbed method a category in :data:`UNSUPPORTED`; a new upstream method that is
in neither makes the script fail, so a version bump cannot slip through
undocumented. ``tests/test_polymarket_parity_generated.py`` runs ``--check``.
"""

from __future__ import annotations

import argparse
import importlib
import inspect
import sys
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STUB_PATH = ROOT / "polysim_polymarket" / "clients" / "_not_supported.py"
PARITY_PATH = ROOT / "PARITY.md"
README_PATH = ROOT / "README.md"
README_BEGIN = (
    "<!-- BEGIN GENERATED: polymarket-not-supported (scripts/gen_polymarket_parity.py) -->"
)
README_END = "<!-- END GENERATED: polymarket-not-supported -->"

#: The polymarket-client release the mirror tracks. Keep in step with pyproject's dev pin.
PIN = "0.20.1"

CLIENTS = ("PublicClient", "AsyncPublicClient", "SecureClient", "AsyncSecureClient")

#: Mirror-only names allowed on the mirror clients (not py-sdk methods).
MIRROR_ONLY = {
    "aclose": "Async close alias kept for the polysim_sdk transport.",
    "get_price_history": (
        "Deprecated alias of `list_price_history` (removed from polymarket-client in "
        "0.10.0); kept until polysim_polymarket 0.9.0. `GET /v1/prices-history`."
    ),
}

# ── hand-implemented methods: (kind, PolySimulator route / behaviour) ─────────
# kind: "served" = answered by the PolySimulator API; "paper" = answered locally
# with paper semantics (no-op, honest empty, inert-signed order);
# "unsupported" = hand-written NotSupportedOnPaper (kept for its docstring).
BOOK = "`GET /v1/book` (derived from the paper order book)"
ROUTES: dict[str, tuple[str, str]] = {
    "close": ("paper", "Closes the HTTP client."),
    "create": (
        "paper",
        "Builds the client; `api_key` (or `POLYSIM_API_KEY`) authenticates. `private_key`, "
        "`wallet`, `nonce`, `on_rate_limit_update` and the on-chain kwargs are accepted "
        "and inert.",
    ),
    "subscribe": (
        "served",
        "`/v1/ws/market`, `/v1/ws/user`, `/v1/ws/prices` for `MarketSpec` / `UserSpec` / "
        "`CryptoPricesSpec`; other specs are not supported (see Streams).",
    ),
    "get_order_book": ("served", BOOK),
    "get_order_books": ("served", BOOK),
    "get_midpoint": ("served", BOOK),
    "get_midpoints": ("served", BOOK),
    "get_price": ("served", BOOK),
    "get_prices": ("served", BOOK),
    "get_spread": ("served", BOOK),
    "get_spreads": ("served", BOOK),
    "get_last_trade_price": ("served", BOOK),
    "get_last_trade_prices": ("served", BOOK),
    "estimate_market_price": ("served", BOOK),
    "list_price_history": (
        "served",
        "`GET /v1/prices-history` (`interval`, `startTs`/`endTs`, `fidelity`); "
        "`as_of=` raises NotSupportedOnPaper.",
    ),
    "get_market": ("served", "`GET /v1/markets/{condition_id}`, `GET /v1/markets/by-slug/{slug}`"),
    "list_markets": (
        "served",
        "`GET /v1/markets`; `onchain_event_ids` / `request_ids` / `resolution_status` / "
        "`version` raise NotSupportedOnPaper.",
    ),
    "get_trading_approvals_state": ("paper", "Always fully approved (no on-chain allowances)."),
    "list_current_rewards": ("paper", "Empty paginator (no rewards programme)."),
    "list_market_rewards": ("paper", "Empty paginator (no rewards programme)."),
    "fetch_api_keys": ("served", "`GET /v1/keys`"),
    "delete_api_key": ("paper", "No-op (keys are managed in the console)."),
    "is_gasless_ready": ("paper", "Always ready."),
    "get_balance_allowance": ("served", "`GET /v1/account/balance`, `GET /v1/account/positions`"),
    "get_closed_only_mode": ("paper", "Always `False`."),
    "get_notifications": ("paper", "Empty tuple."),
    "get_order": ("served", "`GET /v1/orders/{order_id}`"),
    "list_open_orders": (
        "served",
        "`GET /v1/data/orders`; an asset filter needs `market` (0.20 rule).",
    ),
    "list_account_trades": ("served", "`GET /v1/data/trades`"),
    "create_limit_order": ("paper", "Builds an inert-signed `SignedOrder` locally."),
    "create_market_order": ("paper", "Builds an inert-signed `SignedOrder` locally."),
    "place_limit_order": ("served", "`POST /v1/orders`"),
    "place_market_order": ("served", "`POST /v1/orders`"),
    "post_order": ("served", "`POST /v1/orders`"),
    "post_orders": ("served", "`POST /v1/orders/batch`"),
    "cancel_order": ("served", "`DELETE /v1/orders/{order_id}`"),
    "cancel_orders": ("served", "`DELETE /v1/orders/{order_id}` per id"),
    "cancel_all": ("served", "`POST /v1/cancel-all`"),
    "cancel_market_orders": ("served", "`DELETE /v1/cancel-market-orders`"),
    "send_order_heartbeat": (
        "served",
        "`POST /v1/heartbeats` with `heartbeat_id`. Needs an API with the "
        "Polymarket heartbeat contract; an API still on the legacy `interval_ms` "
        "heartbeat raises NotSupportedOnPaper and arms nothing.",
    ),
    "approve_erc20": ("paper", "No-op transaction handle."),
    "approve_erc1155_for_all": ("paper", "No-op transaction handle."),
    "transfer_erc20": ("paper", "No-op transaction handle."),
    "split_position": (
        "served",
        "`POST /v1/split` where the server offers it, else a logged no-op; "
        "`legs=` raises NotSupportedOnPaper.",
    ),
    "merge_positions": (
        "served",
        "`POST /v1/merge` where the server offers it, else a logged no-op; "
        "`legs=` raises NotSupportedOnPaper.",
    ),
    "merge_multiple_positions": ("paper", "No-op transaction handle."),
    "redeem_positions": ("paper", "No-op (positions settle automatically)."),
    "setup_trading_approvals": ("paper", "No-op."),
    "setup_gasless_wallet": ("paper", "No-op."),
    "get_order_scoring": ("paper", "Always `False`."),
    "get_orders_scoring": ("paper", "Every order `False`."),
    "list_user_earnings_for_day": ("paper", "Empty paginator."),
    "get_total_earnings_for_user_for_day": ("paper", "Empty tuple."),
    "list_user_earnings_and_markets_config": ("paper", "Empty paginator."),
    "get_reward_percentages": ("paper", "Empty dict."),
    "get_builder_volumes": ("unsupported", "Builder attribution is not simulated."),
    "list_builder_trades": ("unsupported", "Builder attribution is not simulated."),
    "get_builder_fee_rates": ("unsupported", "Builder attribution is not simulated."),
    "list_builder_leaderboard": ("unsupported", "Builder attribution is not simulated."),
}

# ── generated stubs: category -> (reason, methods) ────────────────────────────
UNSUPPORTED: dict[str, tuple[str, tuple[str, ...]]] = {
    "gamma": (
        "Polymarket's Gamma events, series, tags, comments, clarifications, sports and "
        "profiles are not mirrored; markets are (get_market / list_markets)",
        (
            "get_comment_thread", "get_event", "get_event_tags", "get_market_tags",
            "get_public_profile", "get_related_tag_resources", "get_related_tags",
            "get_series", "get_sports", "get_sports_market_types", "get_tag",
            "list_comments", "list_comments_by_user_address", "list_events",
            "list_market_clarifications", "list_series", "list_tags", "list_teams",
            "search",
        ),
    ),
    "data_wallet": (
        "Polymarket's public Data API reads keyed by a Polygon wallet have no paper "
        "equivalent; for your own paper account use list_account_trades, "
        "list_open_orders and get_balance_allowance",
        (
            "get_portfolio_value", "get_user_pnl", "get_user_stats", "get_user_volume",
            "get_trader_leaderboard_standing", "list_activity", "list_positions",
            "list_trader_leaderboard", "list_trades",
        ),
    ),
    "data_venue": (
        "venue-wide Data API analytics (holders, open interest, live volume, "
        "resolutions, token references, winners) are not mirrored",
        (
            "get_event_live_volume", "get_open_interests", "get_resolutions",
            "get_token_references", "list_biggest_winners", "list_market_holders",
        ),
    ),
    "rewards": (
        "maker rebates and the reward-market catalogue are not simulated",
        ("get_current_rebates", "list_reward_markets"),
    ),
    "builder": (
        "builder attribution is not simulated",
        (
            "create_builder_api_key", "fetch_builder_api_keys", "get_builder_volumes",
            "list_builder_leaderboard", "list_builder_trades", "revoke_builder_api_key",
        ),
    ),
    "combo_rfq": (
        "RFQ quoting and combo markets are not simulated",
        (
            "accept_combo_quote", "fetch_rfq_status", "list_combo_activity",
            "list_combo_markets", "list_combo_positions", "open_rfq_session",
            "request_combo_quote", "wait_for_combo_fill",
        ),
    ),
    "wallet_wide": (
        "Deposit Wallet session signers are not simulated; use list_open_orders, "
        "cancel_orders and cancel_all for the paper account",
        ("cancel_all_wallet_orders", "cancel_wallet_orders", "list_wallet_open_orders"),
    ),
    "session_keys": (
        "session keys need an on-chain wallet; paper auth is one ps_live_ API key",
        ("authorize_session_key", "fetch_session_keys", "revoke_session_key"),
    ),
    "onchain": (
        "relayer transactions, collateral returns and on-chain settlement are not "
        "simulated (fills settle on the paper ledger)",
        (
            "end_authentication", "execute_collateral_return_plan", "execute_transaction",
            "plan_collateral_return", "wait_for_order_fill_settlement",
        ),
    ),
    "notifications": (
        "PolySimulator has no notification feed to clear",
        ("drop_notifications",),
    ),
    "perps": (
        "Polymarket Perps (perpetual futures) are not simulated",
        (
            "deposit_to_perps", "fetch_perps_book", "fetch_perps_builder_status",
            "fetch_perps_fees", "fetch_perps_instruments", "fetch_perps_position_snapshots",
            "fetch_perps_registration", "fetch_perps_ticker", "fetch_perps_tickers",
            "list_perps_candles", "list_perps_funding_history", "list_perps_trades",
            "open_perps_session", "revoke_perps_credentials", "withdraw_from_perps",
        ),
    ),
}

CATEGORY_TITLES = {
    "gamma": "Gamma events, series, tags, comments, clarifications, sports, profiles",
    "data_wallet": "Data API reads by wallet address",
    "data_venue": "Venue-wide Data API analytics",
    "rewards": "Rebates and reward-market catalogue",
    "builder": "Builder attribution and builder API keys",
    "combo_rfq": "RFQ and combo markets",
    "wallet_wide": "Deposit Wallet wide orders",
    "session_keys": "Session keys",
    "onchain": "Relayer, collateral return, on-chain settlement",
    "notifications": "Notifications write",
    "perps": "Perps",
}


def _category_of(method: str) -> str:
    for key, (_reason, names) in UNSUPPORTED.items():
        if method in names:
            return key
    raise SystemExit(
        f"gen_polymarket_parity: py-sdk method {method!r} is neither hand-implemented in "
        "polysim_polymarket nor categorised in UNSUPPORTED; implement it or add it there."
    )


def _method_kind(cls: type, name: str) -> str | None:
    """``"method"`` / ``"classmethod"`` / ``"staticmethod"``, or ``None`` (not a method).

    Read from the raw class attribute, so a classmethod (``SecureClient.create``)
    counts: ``inspect.isfunction`` on ``getattr(cls, name)`` sees a bound method
    and would leave it out of the inventory.
    """
    raw = inspect.getattr_static(cls, name)
    if isinstance(raw, classmethod):
        return "classmethod"
    if isinstance(raw, staticmethod):
        return "staticmethod"
    if inspect.isfunction(raw):
        return "method"
    return None


def _public_methods(cls: type) -> dict[str, Callable[..., object]]:
    """Every public method of ``cls``: instance, class and static methods."""
    return {
        name: getattr(cls, name)
        for name in dir(cls)
        if not name.startswith("_") and _method_kind(cls, name) is not None
    }


def _is_stub(fn: Callable[..., object]) -> bool:
    return getattr(fn, "__module__", "").endswith("._not_supported")


def collect() -> dict[str, dict[str, object]]:
    """Per client: real methods, hand-implemented set, stub set, mirror-only extras."""
    import polymarket

    if polymarket.__version__ != PIN:
        raise SystemExit(
            f"gen_polymarket_parity: polymarket-client {polymarket.__version__} is "
            f"installed; the mirror tracks {PIN}. Install the pin or move PIN."
        )
    import polysim_polymarket

    out: dict[str, dict[str, object]] = {}
    for name in CLIENTS:
        real = getattr(polymarket, name)
        mirror = getattr(polysim_polymarket, name)
        real_methods = _public_methods(real)
        mirror_methods = _public_methods(mirror)
        kinds = {m: _method_kind(real, m) for m in real_methods}
        hand = {m for m, fn in mirror_methods.items() if m in real_methods and not _is_stub(fn)}
        stubs = sorted(set(real_methods) - hand)
        extras = sorted(set(mirror_methods) - set(real_methods))
        out[name] = {
            "real": real_methods,
            "kinds": kinds,
            "hand": hand,
            "stubs": stubs,
            "extras": extras,
        }
        for method in sorted(hand):
            if method not in ROUTES:
                raise SystemExit(
                    f"gen_polymarket_parity: {name}.{method} is hand-implemented but has "
                    "no ROUTES entry (route/behaviour for PARITY.md)."
                )
        for method in stubs:
            _category_of(method)
        unknown = set(extras) - set(MIRROR_ONLY)
        if unknown:
            raise SystemExit(
                f"gen_polymarket_parity: {name} has mirror-only methods {sorted(unknown)}; "
                "a ported bot could not move them to polymarket-client."
            )
    return out


# ── stub module ───────────────────────────────────────────────────────────────


def _render_param(param: inspect.Parameter) -> str:
    if param.kind is inspect.Parameter.VAR_POSITIONAL:
        return f"*{param.name}: Any"
    if param.kind is inspect.Parameter.VAR_KEYWORD:
        return f"**{param.name}: Any"
    default = "" if param.default is inspect.Parameter.empty else " = None"
    return f"{param.name}: Any{default}"


def _render_signature(fn: Callable[..., object], kind: str = "method") -> list[str]:
    params = [p for p in inspect.signature(fn).parameters.values() if p.name != "self"]
    first = {"method": ["self"], "classmethod": ["cls"], "staticmethod": []}[kind]
    parts: list[str] = list(first)
    seen_kw_marker = False
    positional_only_done = False
    for p in params:
        if p.kind is inspect.Parameter.POSITIONAL_ONLY:
            parts.append(_render_param(p))
            continue
        if not positional_only_done and any(
            q.kind is inspect.Parameter.POSITIONAL_ONLY for q in params
        ):
            parts.append("/")
            positional_only_done = True
        if p.kind is inspect.Parameter.KEYWORD_ONLY and not seen_kw_marker:
            if not any(q.kind is inspect.Parameter.VAR_POSITIONAL for q in params):
                parts.append("*")
            seen_kw_marker = True
        parts.append(_render_param(p))
    return parts


def render_stubs(data: dict[str, dict[str, object]]) -> str:
    lines = [
        "# GENERATED by scripts/gen_polymarket_parity.py from polymarket-client",
        f"# {PIN}. Do not edit by hand; rerun the script after a pin move.",
        '"""py-sdk methods PolySimulator cannot serve, as ``NotSupportedOnPaper`` stubs.',
        "",
        "Each mixin carries every public ``polymarket-client`` method of one client",
        "that ``polysim_polymarket`` does not implement. The stubs keep py-sdk's",
        "parameter names, kinds and sync/async flavour, so a ported bot imports and",
        "binds every call unchanged; calling one raises",
        ":class:`~polysim_polymarket.errors.NotSupportedOnPaper` naming the method.",
        '"""',
        "",
        "from __future__ import annotations",
        "",
        "from typing import Any, NoReturn",
        "",
        "from polysim_polymarket.errors import NotSupportedOnPaper",
        "",
    ]
    for key, (reason, _names) in UNSUPPORTED.items():
        const = f"_{key.upper()}"
        lines.append(f"{const} = (")
        words = reason.split(" ")
        chunk = ""
        chunks: list[str] = []
        for word in words:
            candidate = f"{chunk} {word}" if chunk else word
            if len(candidate) > 80:
                chunks.append(chunk + " ")
                chunk = word
            else:
                chunk = candidate
        chunks.append(chunk)
        for c in chunks:
            lines.append(f'    "{c}"' if '"' not in c else f"    {c!r}")
        lines.append(")")
    for name in CLIENTS:
        info = data[name]
        real = info["real"]
        stubs = info["stubs"]
        kinds = info["kinds"]
        assert isinstance(real, dict) and isinstance(stubs, list) and isinstance(kinds, dict)
        lines += ["", "", f"class {name}NotSupported:"]
        lines.append(
            f'    """``{name}`` methods with no paper equivalent ({len(stubs)}; '
            'see ``PARITY.md``)."""'
        )
        for method in stubs:
            fn = real[method]
            is_async = inspect.iscoroutinefunction(fn)
            const = f"_{_category_of(method).upper()}"
            prefix = "async def" if is_async else "def"
            kind = kinds[method]
            params = _render_signature(fn, kind)
            lines.append("")
            if kind != "method":
                lines.append(f"    @{kind}")
            lines.append(f"    {prefix} {method}(")
            for p in params:
                lines.append(f"        {p},")
            lines.append("    ) -> NoReturn:")
            lines.append(f'        raise NotSupportedOnPaper("{method}", {const})')
    lines += [
        "",
        "",
        "__all__ = [",
        *[f'    "{name}NotSupported",' for name in CLIENTS],
        "]",
        "",
    ]
    return "\n".join(lines)


# ── PARITY.md + README block ──────────────────────────────────────────────────

_MARK = {"served": "✅ served", "paper": "📝 paper", "unsupported": "❌ not supported"}


def _cell(info: dict[str, object], method: str) -> str:
    real = info["real"]
    hand = info["hand"]
    extras = info["extras"]
    assert isinstance(real, dict) and isinstance(hand, set) and isinstance(extras, list)
    if method in extras:
        return "⚠️ deprecated" if method == "get_price_history" else "mirror-only"
    if method not in real:
        return "—"
    if method in hand:
        return _MARK[ROUTES[method][0]]
    return _MARK["unsupported"]


def render_parity(data: dict[str, dict[str, object]]) -> str:
    import polymarket

    import polysim_polymarket

    methods: set[str] = set()
    for info in data.values():
        real = info["real"]
        extras = info["extras"]
        assert isinstance(real, dict) and isinstance(extras, list)
        methods |= set(real) | set(extras)
    counts = {"served": 0, "paper": 0, "unsupported": 0}
    for method in methods:
        if method in MIRROR_ONLY:
            continue
        if method in ROUTES:
            counts[ROUTES[method][0]] += 1
        else:
            counts["unsupported"] += 1
    root_real = set(polymarket.__all__)
    root_mirror = set(polysim_polymarket.__all__)
    lines = [
        "# polysim_polymarket parity with polymarket-client " + PIN,
        "",
        "<!-- GENERATED by scripts/gen_polymarket_parity.py; do not edit by hand. -->",
        "",
        "`polysim_polymarket` mirrors Polymarket's unified Python SDK",
        f"([`polymarket-client`](https://pypi.org/project/polymarket-client/{PIN}/)) for",
        "paper trading on PolySimulator. **Every public method of the four clients exists",
        "with the same name, parameter names and kinds, and sync/async flavour** (checked",
        "against the installed `polymarket-client` by",
        "`tests/test_polymarket_full_surface_parity.py`).",
        "",
        "- ✅ **served**: answered by the PolySimulator API (route shown).",
        "- 📝 **paper**: answered locally with paper semantics (no-op, honest empty,",
        "  inert-signed order).",
        "- ❌ **not supported**: raises `polysim_polymarket.NotSupportedOnPaper` naming the",
        "  method (also a `NotImplementedError`).",
        "- — : the method does not exist on that client upstream either.",
        "",
        f"Distinct methods: {counts['served']} served, {counts['paper']} paper, "
        f"{counts['unsupported']} not supported.",
        f"Root exports: {len(root_mirror & root_real)} of polymarket's {len(root_real)} names,",
        "plus `NotSupportedOnPaper` and the shared `PolyException` / `PolyApiException`",
        "bases. Every exported model keeps py-sdk's field names.",
        "",
        "| Method | PublicClient | AsyncPublicClient | SecureClient | AsyncSecureClient "
        "| PolySimulator |",
        "|---|---|---|---|---|---|",
    ]
    for method in sorted(methods):
        cells = [_cell(data[name], method) for name in CLIENTS]
        if method in MIRROR_ONLY:
            note = MIRROR_ONLY[method]
        elif method in ROUTES:
            note = ROUTES[method][1]
        else:
            reason = UNSUPPORTED[_category_of(method)][0]
            note = reason[0].upper() + reason[1:] + "."
        lines.append(f"| `{method}` | " + " | ".join(cells) + f" | {note} |")
    lines += [
        "",
        "## Streams",
        "",
        "`subscribe` serves `MarketSpec`, `UserSpec` (secure clients) and",
        "`CryptoPricesSpec`. The other `polymarket.streams` specs (sports, comments,",
        "equity prices, PolyBolt `CryptoPriceSpec` / `CryptoTwapPriceSpec` /",
        "`EquityPriceSpec` / `EquityTwapPriceSpec`, Chainlink TWAP, Perps) are not",
        "exported by `polysim_polymarket.streams`; use `/v1/ws/prices` or",
        "`polysim_sdk` spot streams for prices.",
        "",
    ]
    return "\n".join(lines)


def render_readme_block() -> str:
    lines = [README_BEGIN, ""]
    for key, (reason, names) in UNSUPPORTED.items():
        lines.append(
            f"- **{CATEGORY_TITLES[key]}** ({reason}): "
            + ", ".join(f"`{n}`" for n in sorted(names))
        )
    hand_unsupported = sorted(m for m, (kind, _) in ROUTES.items() if kind == "unsupported")
    lines.append(
        "- **Hand-written** (same error): "
        + ", ".join(f"`{n}`" for n in hand_unsupported)
        + "; `split_position` / `merge_positions` with `legs=`; `list_price_history` with"
        " `as_of=`; `list_markets` with `onchain_event_ids` / `request_ids` /"
        " `resolution_status` / `version`."
    )
    lines += ["", README_END]
    return "\n".join(lines)


def _readme_with_block(text: str, block: str) -> str:
    if README_BEGIN not in text or README_END not in text:
        raise SystemExit("gen_polymarket_parity: README.md lacks the generated-block markers")
    head, rest = text.split(README_BEGIN, 1)
    _old, tail = rest.split(README_END, 1)
    return head + block + tail


def outputs() -> dict[Path, str]:
    data = collect()
    readme = README_PATH.read_text(encoding="utf-8")
    return {
        STUB_PATH: render_stubs(data),
        PARITY_PATH: render_parity(data),
        README_PATH: _readme_with_block(readme, render_readme_block()),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--check", action="store_true", help="fail if an output is stale")
    args = parser.parse_args(argv)
    sys.path.insert(0, str(ROOT))
    importlib.invalidate_caches()
    stale = []
    for path, content in outputs().items():
        current = path.read_text(encoding="utf-8") if path.exists() else None
        if current == content:
            continue
        if args.check:
            stale.append(path.relative_to(ROOT))
        else:
            path.write_text(content, encoding="utf-8")
            print(f"wrote {path.relative_to(ROOT)}")
    if stale:
        print("stale (run scripts/gen_polymarket_parity.py): " + ", ".join(map(str, stale)))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
