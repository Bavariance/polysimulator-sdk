"""Environment configuration, mirroring ``polymarket.environments``.

**As of py-sdk 0.7.1, ``polymarket.environments.Environment`` is NOT publicly
constructible and exposes only ``.name`` publicly.** It is
``@dataclass(frozen=True, slots=True, init=False)``: calling
``Environment()`` — with or without arguments — raises ``TypeError``
unconditionally. Every host/URL/chain field (``clob_url``, ``data_url``,
``gamma_url``, ``rfq_url``, the CLOB market/user WebSocket URLs, the on-chain
contract addresses, …) now lives on a private ``_config`` object; the only
supported way to get an ``Environment`` at all is the pre-built
``polymarket.PRODUCTION`` singleton. (This is a real upstream API
*contraction*, not a mirror decision — an earlier ``0.1.0b13``-era version of
this docstring described a freely-constructible, field-compatible
``Environment`` that matched py-sdk's shape at the time; that shape no longer
exists on real Polymarket.)

So on **real Polymarket 0.7.1**, the sim->real swap is NOT "reconstruct an
``Environment`` with different URLs" — that call no longer type-checks or
runs. It's: swap in ``polymarket.PRODUCTION`` wholesale (the only environment
that exists), and if a bot needs to point at something other than production
(a staging/test host), py-sdk 0.7.1 offers no supported mechanism to do that —
that limitation is real py-sdk's, not this mirror's.

The mirror's own :class:`Environment` below stays a **freely-constructible,
field-compatible dataclass** — intentionally more permissive than 0.7.1's real
one. This is safe for the drop-in premise (extra permissiveness on the paper
side never breaks a port to a narrower real target: a bot that never
constructs a custom ``Environment`` itself is unaffected either way), and it
is *useful*: PolySimulator's own paper-mode host override doesn't route
through ``Environment`` construction at all — the drop-in, ALWAYS-available
way to point a paper client at a different host (a local test server, a
staging PolySimulator deployment, …) is the ``host=`` keyword every client
constructor accepts (``PublicClient(host=..., api_key=...)``), independent of
``Environment`` entirely. ``Environment`` here exists so ``client.environment``
+ its field names resolve for a bot's type hints, exactly as py-sdk's
``client.environment.name`` does — not as the paper host-override mechanism.

The on-chain contract-address fields from py-sdk's (pre-0.7.1) ``Environment``
are deliberately omitted here: paper trading has no chain, no wallet, and no
contracts, so there is nothing to mirror. ``chain_id`` is kept (py-sdk has it,
even privately, on 0.7.1) but is inert.
"""

from __future__ import annotations

from dataclasses import dataclass

_API_HOST = "https://api.polysimulator.com"
_WS_HOST = "wss://api.polysimulator.com"


@dataclass(frozen=True, slots=True, kw_only=True)
class Environment:
    """A PolySimulator environment. Deliberately MORE permissive than 0.7.1's
    real ``polymarket.environments.Environment`` (see the module docstring for
    why): it stays a freely-constructible dataclass with the same field names
    py-sdk's Environment had pre-0.7.1, rather than the current
    ``init=False``/``.name``-only opaque singleton. A bot's
    ``client.environment.name`` read (the ONE field real py-sdk still exposes
    publicly) resolves identically either way; reading any other field (e.g.
    ``client.environment.clob_url``) is a **paper-mode-only** convenience that
    has no counterpart on real Polymarket 0.7.1.

    To point a paper client at a different host, use the ``host=`` keyword on
    the client constructor (e.g. ``PublicClient(host=..., api_key=...)``) —
    that is the drop-in-safe override, independent of ``Environment``. This
    class's own free constructibility is a paper-only convenience, kept for
    back-compat with bots written against the pre-0.7.1 py-sdk shape.
    """

    name: str
    chain_id: int
    clob_url: str
    clob_market_ws_url: str
    clob_user_ws_url: str
    gamma_url: str
    data_url: str
    rfq_url: str


PRODUCTION = Environment(
    name="production",
    # Mirrors py-sdk's Polygon chain id for signature parity; inert on paper.
    chain_id=137,
    # PolySimulator serves every CLOB/data/gamma read off one unified REST host.
    clob_url=_API_HOST,
    clob_market_ws_url=f"{_WS_HOST}/v1/ws/market",
    clob_user_ws_url=f"{_WS_HOST}/v1/ws/user",
    gamma_url=_API_HOST,
    data_url=_API_HOST,
    rfq_url=_API_HOST,
)


__all__ = ["Environment", "PRODUCTION"]
