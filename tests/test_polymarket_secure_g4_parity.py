"""Surface-parity tests for the G4 SecureClient surface: on-chain paper no-ops,
the rewards/scoring honest stubs, and the builder/RFQ NotImplementedError methods.

The same premise as the G2/G3 parity suites: a bot ported from
``polysim_polymarket`` to ``polymarket`` swaps only the import prefix + host +
auth, so for every G4 method a bot can call, the keyword names + parameter kinds
must be byte-for-byte identical to py-sdk's. These tests load the real
``polymarket`` package (skipped if absent) and diff our ``SecureClient`` against
it method-by-method.

We compare **parameter names + kinds** (not annotations/defaults) — a port is
mechanical iff the same call expression binds the same way on both clients.
"""

from __future__ import annotations

import pytest

polymarket = pytest.importorskip("polymarket")

from polymarket.clients.secure import SecureClient as RealSecureClient  # noqa: E402

from polysim_polymarket import SecureClient as MirrorSecureClient  # noqa: E402
from tests._parity_helpers import _param_signature  # noqa: E402

# Bucket 1 — on-chain paper no-ops.
G4_ONCHAIN_METHODS = [
    "approve_erc20",
    "approve_erc1155_for_all",
    "transfer_erc20",
    "split_position",
    "merge_positions",
    "merge_multiple_positions",
    "redeem_positions",
    "setup_trading_approvals",
    "get_trading_approvals_state",
    "setup_gasless_wallet",
]

# Bucket 2 — rewards + scoring honest stubs.
G4_REWARDS_METHODS = [
    "get_order_scoring",
    "get_orders_scoring",
    "list_current_rewards",
    "list_market_rewards",
    "list_user_earnings_for_day",
    "get_total_earnings_for_user_for_day",
    "list_user_earnings_and_markets_config",
    "get_reward_percentages",
]

# Bucket 3 — builder + RFQ (importable types, NotImplementedError on use).
G4_BUILDER_METHODS = [
    "get_builder_volumes",
    "list_builder_trades",
    "get_builder_fee_rates",
    "list_builder_leaderboard",
]

G4_METHODS = G4_ONCHAIN_METHODS + G4_REWARDS_METHODS + G4_BUILDER_METHODS


def test_g4_methods_exist_on_mirror() -> None:
    """Every G4 method py-sdk exposes must exist on the mirror."""
    for name in G4_METHODS:
        assert hasattr(RealSecureClient, name), f"py-sdk lacks {name} (test list stale?)"
        assert hasattr(MirrorSecureClient, name), f"mirror is missing SecureClient.{name}"


@pytest.mark.parametrize("name", G4_METHODS)
def test_g4_method_signature_matches_pysdk(name: str) -> None:
    """The mirror's keyword names + parameter kinds match py-sdk's exactly."""
    real = _param_signature(RealSecureClient, name)
    mirror = _param_signature(MirrorSecureClient, name)
    assert mirror == real, (
        f"SecureClient.{name} signature drift:\n  py-sdk: {real}\n  mirror: {mirror}"
    )


# py-sdk 0.6.0 added the requester-side Combo RFQ flow to the SYNC SecureClient
# (previously RFQ was async-only, streaming-session-based). Of that flow, only
# ``fetch_rfq_status`` has "rfq" in its name — ``request_combo_quote`` /
# ``accept_combo_quote`` / ``wait_for_combo_fill`` don't. All four are
# documented-deferred (see ``_SECURE_DEFERRED`` in
# ``test_polymarket_full_surface_parity.py``): the mirror simulates no live
# combo-RFQ session, so none of them are implemented.
_RFQ_NAMED_SECURE_METHODS = frozenset({"fetch_rfq_status"})


def test_no_rfq_method_on_secure_client() -> None:
    """py-sdk's SecureClient RFQ-named method surface is exactly the documented
    Combo RFQ set — the mirror implements none of them.

    Pre-0.6.0 py-sdk's (sync) SecureClient had NO rfq-named method at all (RFQ
    was async-only); this test used to assert exactly that. 0.6.0 added
    ``fetch_rfq_status`` as part of the requester-side Combo RFQ flow, so the
    assertion is updated to the new (still fully enumerated) set rather than
    dropped — a THIRD rfq-named method appearing here would still fail this
    test, same as before. The mirror invents none of them (NOT simulated on
    paper — see ``polysim_polymarket/rfq.py``'s module docstring); RFQ *types*
    still re-export at root regardless.
    """
    real_rfq = {n for n in dir(RealSecureClient) if "rfq" in n.lower()}
    mirror_rfq = {n for n in dir(MirrorSecureClient) if "rfq" in n.lower()}
    assert real_rfq == _RFQ_NAMED_SECURE_METHODS, (
        f"py-sdk's SecureClient rfq-named method set drifted from documented "
        f"{sorted(_RFQ_NAMED_SECURE_METHODS)}: {sorted(real_rfq)}"
    )
    # Since 0.8.0 the mirror carries py-sdk's rfq-named methods as generated
    # NotSupportedOnPaper stubs (same names, nothing invented).
    assert mirror_rfq == real_rfq, f"mirror RFQ SecureClient methods drifted: {sorted(mirror_rfq)}"
    from polysim_polymarket import NotSupportedOnPaper

    for name in sorted(mirror_rfq):
        with pytest.raises(NotSupportedOnPaper, match=name):
            getattr(MirrorSecureClient(api_key="ps_live_x"), name)(rfq_id="r1")
