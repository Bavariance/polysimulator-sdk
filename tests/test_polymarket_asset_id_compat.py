"""py-sdk 0.8.0's ``token_id`` -> ``asset_id`` rename: both spellings must WORK.

Upstream renamed the CLOB "token" concept to "asset" so one identifier can name
either a CTF outcome-token id or a protocol-v2 position id. The rename is
backward compatible by construction: every call site gained an ``asset_id`` /
``asset_ids`` keyword alongside the now-optional legacy ``token_id`` /
``token_ids``, and every renamed read model kept ``token_id`` readable as a
deprecated property.

**Why this module exists.** The signature-parity gate
(``test_polymarket_full_surface_parity``) compares parameter NAMES and KINDS, so
a method that merely *declares* ``asset_id`` and then ignores it passes that gate
while being broken for every caller who uses the canonical spelling. That is
exactly what happened while porting to 0.8.0: 20 methods accepted ``asset_id``
and dropped it — six raised a baffling ``"token_id must be a string, got
NoneType."`` and, worse, four ``list_*`` reads silently ignored the filter and
returned UNFILTERED results. Signatures alone cannot catch that; these tests can.

Two layers:

1. A **structural** gate that walks the AST of every shipped client and asserts
   that a method accepting an asset id actually references it. This covers
   methods that do not exist yet, which a hand-written call list never would.
2. **Behavioural** probes that call each affected method with the canonical
   ``asset_id=`` spelling and assert the error names ``asset_id`` — proving the
   value reached the resolver rather than being discarded.
"""

from __future__ import annotations

import ast
import pathlib

import pytest

from polysim_polymarket import (
    AsyncPublicClient,
    AsyncSecureClient,
    PublicClient,
    SecureClient,
)
from polysim_polymarket.errors import UserInputError

HOST = "https://asset-id.parity.test"
API_KEY = "ps_live_assetidkey"

_CLIENTS_DIR = pathlib.Path(__file__).resolve().parent.parent / "polysim_polymarket" / "clients"


# ── 1. structural: an accepted asset id must actually be read ────────────────


def _methods_ignoring_their_asset_id(path: pathlib.Path) -> list[str]:
    """Names of functions in ``path`` that take an asset id and never read it.

    Only ``ast.Name`` loads count as a read. A keyword ARGUMENT spelled
    ``asset_id=`` (e.g. ``data_orders(asset_id=token_id)``) is emphatically NOT a
    read of the parameter — missing that distinction is what hid the two
    silent ``list_*`` filter-drops during the port.
    """
    offenders: list[str] = []
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        params = {a.arg for a in node.args.kwonlyargs} | {a.arg for a in node.args.args}
        targets = params & {"asset_id", "asset_ids"}
        if not targets:
            continue
        used = {n.id for stmt in node.body for n in ast.walk(stmt) if isinstance(n, ast.Name)}
        if targets - used:
            offenders.append(node.name)
    return offenders


@pytest.mark.parametrize(
    "module",
    ["public.py", "async_public.py", "secure.py", "async_secure.py"],
)
def test_no_client_method_accepts_an_asset_id_and_ignores_it(module: str) -> None:
    """Declaring ``asset_id`` without using it is a silent break for callers."""
    offenders = _methods_ignoring_their_asset_id(_CLIENTS_DIR / module)
    assert offenders == [], (
        f"{module}: these methods accept an asset id and never read it, so a caller "
        f"passing the canonical asset_id= spelling is either rejected with a "
        f"token_id error or silently unfiltered: {offenders}"
    )


# ── 2. behavioural: the canonical spelling reaches the resolver ──────────────

# Minimal extra kwargs so argument BINDING succeeds and the asset-id resolver is
# what rejects the call. A non-string asset id is the probe: if the value were
# dropped the error would name token_id (or there would be no error at all).
_PUBLIC_CALLS = [
    ("get_order_book", {}),
    ("get_midpoint", {}),
    ("get_spread", {}),
    ("get_last_trade_price", {}),
    ("get_price", {"side": "BUY"}),
    ("get_price_history", {}),
    ("estimate_market_price", {"side": "BUY", "amount": "1"}),
]

_SECURE_CALLS = _PUBLIC_CALLS + [
    ("get_balance_allowance", {"asset_type": "CONDITIONAL"}),
    ("list_open_orders", {}),
    ("list_account_trades", {}),
    ("list_builder_trades", {"builder_code": "0x" + "ab" * 32}),
    ("create_limit_order", {"price": "0.5", "size": "10", "side": "BUY"}),
    ("place_limit_order", {"price": "0.5", "size": "10", "side": "BUY"}),
    ("create_market_order", {"side": "BUY", "amount": "10"}),
    ("place_market_order", {"side": "BUY", "amount": "10"}),
    ("cancel_market_orders", {}),
]


@pytest.fixture
def public_client():
    c = PublicClient(host=HOST, api_key=API_KEY)
    c._client._transport._floor_interval = 0.0
    yield c
    c.close()


@pytest.fixture
def secure_client():
    c = SecureClient(host=HOST, api_key=API_KEY)
    c._client._transport._floor_interval = 0.0
    yield c
    c.close()


@pytest.mark.parametrize("method, extra", _PUBLIC_CALLS)
def test_public_asset_id_reaches_the_resolver(public_client, method, extra) -> None:
    """A non-string ``asset_id`` is rejected UNDER ITS OWN NAME on PublicClient."""
    with pytest.raises(UserInputError) as excinfo:
        getattr(public_client, method)(asset_id=123, **extra)
    assert str(excinfo.value) == "asset_id must be a string, got int."


@pytest.mark.parametrize("method, extra", _SECURE_CALLS)
def test_secure_asset_id_reaches_the_resolver(secure_client, method, extra) -> None:
    """Same on SecureClient — including the list_* filters that silently dropped it."""
    with pytest.raises(UserInputError) as excinfo:
        getattr(secure_client, method)(asset_id=123, **extra)
    assert str(excinfo.value) == "asset_id must be a string, got int."


@pytest.mark.parametrize("method, extra", _PUBLIC_CALLS)
async def test_async_public_asset_id_reaches_the_resolver(method, extra) -> None:
    """The async twin must behave identically — it is a separate code path."""
    client = AsyncPublicClient(host=HOST, api_key=API_KEY)
    client._client._transport._floor_interval = 0.0
    try:
        with pytest.raises(UserInputError) as excinfo:
            await getattr(client, method)(asset_id=123, **extra)
        assert str(excinfo.value) == "asset_id must be a string, got int."
    finally:
        await client.close()


@pytest.mark.parametrize("method, extra", _SECURE_CALLS)
async def test_async_secure_asset_id_reaches_the_resolver(method, extra) -> None:
    """The async secure twin — the other half of the silent-drop surface."""
    client = AsyncSecureClient(host=HOST, api_key=API_KEY)
    client._client._transport._floor_interval = 0.0
    try:
        with pytest.raises(UserInputError) as excinfo:
            await getattr(client, method)(asset_id=123, **extra)
        assert str(excinfo.value) == "asset_id must be a string, got int."
    finally:
        await client.close()


# ── 3. read models: the deprecated token_id spelling still resolves ──────────

_BOOK_WIRE = {
    "market": "0xcond",
    "bids": [],
    "asks": [],
    "min_order_size": "1",
    "tick_size": "0.01",
    "neg_risk": False,
    "hash": "h",
}


def test_order_book_exposes_both_spellings() -> None:
    """``OrderBook`` binds the wire's ``asset_id`` and still answers ``token_id``."""
    from polysim_polymarket import OrderBook

    book = OrderBook.model_validate({**_BOOK_WIRE, "asset_id": "711"})
    assert book.asset_id == "711"
    assert book.token_id == "711"
    # @computed_field (not a bare property) keeps the legacy key in serialised
    # output, so a bot that round-trips the model still sees token_id.
    assert book.model_dump()["token_id"] == "711"


def test_order_book_still_accepts_a_legacy_token_id_wire_key() -> None:
    """A payload keyed ``token_id`` binds via AliasChoices, as upstream allows."""
    from polysim_polymarket import OrderBook

    assert OrderBook.model_validate({**_BOOK_WIRE, "token_id": "711"}).asset_id == "711"


def test_last_trade_price_for_asset_is_the_same_class() -> None:
    """py-sdk 0.8.0's canonical class name aliases the original object."""
    from polysim_polymarket import LastTradePriceForAsset, LastTradePriceForToken

    assert LastTradePriceForAsset is LastTradePriceForToken


# ── 4. PriceRequest: dataclass with the old tuple ergonomics ─────────────────


def test_price_request_accepts_either_spelling() -> None:
    from polysim_polymarket import PriceRequest

    assert PriceRequest("711", "BUY").asset_id == "711"
    assert PriceRequest(token_id="711", side="BUY").asset_id == "711"
    assert PriceRequest("711", "BUY").token_id == "711"


def test_price_request_keeps_tuple_ergonomics() -> None:
    """It was a NamedTuple before 0.8.0 — unpacking and tuple equality must survive."""
    from polysim_polymarket import PriceRequest

    req = PriceRequest("711", "BUY")
    asset_id, side = req
    assert (asset_id, side) == ("711", "BUY")
    assert req == ("711", "BUY")
    assert len(req) == 2
    assert req[0] == "711"
    assert hash(req) == hash(("711", "BUY"))


def test_price_request_rejects_both_and_neither() -> None:
    from polysim_polymarket import PriceRequest

    with pytest.raises(UserInputError) as exc:
        PriceRequest("a", "BUY", token_id="b")
    assert str(exc.value) == "asset_id and token_id are mutually exclusive"
    with pytest.raises(UserInputError) as exc:
        PriceRequest(side="BUY")
    assert str(exc.value) == "Provide exactly one of asset_id or token_id"
    with pytest.raises(UserInputError) as exc:
        PriceRequest("711")
    assert str(exc.value) == "side is required"


# ── 5. MarketSpec: asset_ids canonical, token_ids deprecated ─────────────────


def test_market_spec_accepts_either_spelling() -> None:
    from polysim_polymarket.streams import MarketSpec

    assert MarketSpec(asset_ids=["a"]).asset_ids == ("a",)
    assert MarketSpec(token_ids=["a"]).asset_ids == ("a",)
    assert MarketSpec(asset_ids=["a"]).token_ids == ("a",)


def test_market_spec_matches_real_pysdk_messages() -> None:
    """Guard wording is compared against the REAL installed py-sdk, not a literal."""
    polymarket = pytest.importorskip("polymarket")
    from polysim_polymarket.streams import MarketSpec as Mirror

    real_spec = polymarket.streams._specs.MarketSpec
    bad_inputs = [
        {"asset_ids": ["a"], "token_ids": ["b"]},
        {},
        {"asset_ids": "711"},
        {"asset_ids": []},
        {"asset_ids": [7]},
        {"asset_ids": [""]},
        {"asset_ids": ["a"], "custom_feature_enabled": "x"},
    ]
    for kwargs in bad_inputs:
        with pytest.raises(Exception) as real_exc:
            real_spec(**kwargs)
        with pytest.raises(Exception) as mirror_exc:
            Mirror(**kwargs)
        assert type(real_exc.value).__name__ == type(mirror_exc.value).__name__
        assert str(real_exc.value) == str(mirror_exc.value), kwargs
