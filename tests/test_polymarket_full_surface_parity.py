"""Consolidated full-surface parity gate against the installed ``polymarket-client``.

The single "nothing silently diverged" gate for the whole ``polysim_polymarket``
family, pinned to ``polymarket-client==0.20.1`` (``pyproject.toml``'s dev pin).

Since 0.8.0 the contract is **every public method of the four real clients
exists on the mirror** (``PublicClient`` / ``AsyncPublicClient`` /
``SecureClient`` / ``AsyncSecureClient``):

1. **Presence + signature parity** — for EVERY real public method, the mirror
   has it with the same parameter names + kinds (``tests._parity_helpers``) and
   the same coroutine/sync flavour. No more "deferred = absent".
2. **Coverage honesty** — the methods the mirror does not implement by hand are
   exactly the generated ``NotSupportedOnPaper`` stubs
   (``polysim_polymarket/clients/_not_supported.py``), each of which raises
   :class:`~polysim_polymarket.errors.NotSupportedOnPaper` naming itself; the
   generated stub module, ``PARITY.md`` and the README list are current
   (``scripts/gen_polymarket_parity.py --check``).
3. **No mirror-only surface** beyond ``aclose`` and the deprecated
   ``get_price_history`` alias (removed in 0.9.0).
4. **Streams** — ``subscribe`` flavour/kind and the exact shipped spec set.
"""

from __future__ import annotations

import importlib.util
import inspect
from pathlib import Path
from typing import Any

import pytest

polymarket = pytest.importorskip("polymarket")

# Real py-sdk clients.
from polymarket.clients.async_public import AsyncPublicClient as RealAsyncPublicClient  # noqa: E402
from polymarket.clients.async_secure import AsyncSecureClient as RealAsyncSecureClient  # noqa: E402
from polymarket.clients.public import PublicClient as RealPublicClient  # noqa: E402
from polymarket.clients.secure import SecureClient as RealSecureClient  # noqa: E402

# Mirror clients.
from polysim_polymarket import (  # noqa: E402
    AsyncPublicClient as MirrorAsyncPublicClient,
)
from polysim_polymarket import (  # noqa: E402
    AsyncSecureClient as MirrorAsyncSecureClient,
)
from polysim_polymarket import (  # noqa: E402
    NotSupportedOnPaper,
)
from polysim_polymarket import (  # noqa: E402
    PublicClient as MirrorPublicClient,
)
from polysim_polymarket import (  # noqa: E402
    SecureClient as MirrorSecureClient,
)
from tests._parity_helpers import _param_signature  # noqa: E402

PIN = "0.20.1"
SDK_ROOT = Path(__file__).resolve().parent.parent

_CLIENT_CASES = [
    ("PublicClient", RealPublicClient, MirrorPublicClient),
    ("AsyncPublicClient", RealAsyncPublicClient, MirrorAsyncPublicClient),
    ("SecureClient", RealSecureClient, MirrorSecureClient),
    ("AsyncSecureClient", RealAsyncSecureClient, MirrorAsyncSecureClient),
]

#: Mirror-only public methods, with the release that removes them (if any).
_MIRROR_ONLY = {"aclose", "get_price_history"}


def _public_method_names(cls: type) -> set[str]:
    """Public (non-dunder, non-underscore) method names on ``cls``.

    Class and static methods count (``SecureClient.create`` is a classmethod,
    which ``inspect.isfunction`` on the bound attribute would miss).
    """
    names = set()
    for name in dir(cls):
        if name.startswith("_"):
            continue
        raw = inspect.getattr_static(cls, name)
        if isinstance(raw, classmethod | staticmethod) or inspect.isfunction(raw):
            names.add(name)
    return names


#: Mirror-only keywords a method may add after py-sdk's parameters.
_MIRROR_EXTRA_PARAMS = {
    "subscribe": {"queue_size"},
    # ``host`` points a paper client at a PolySimulator deployment; ``**_ignored``
    # swallows py-sdk's on-chain-only kwargs on the paper constructor.
    "create": {"host", "_ignored"},
}


def _is_stub(cls: type, name: str) -> bool:
    return getattr(cls, name).__module__.endswith("._not_supported")


def _load_generator() -> Any:
    spec = importlib.util.spec_from_file_location(
        "gen_polymarket_parity", SDK_ROOT / "scripts" / "gen_polymarket_parity.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_ALL_PARAMS = [
    pytest.param(name, real, mirror, method, id=f"{name}.{method}")
    for name, real, mirror in _CLIENT_CASES
    for method in sorted(_public_method_names(real))
]


def test_pin_is_the_installed_polymarket_client() -> None:
    assert polymarket.__version__ == PIN, (
        f"polymarket-client {polymarket.__version__} installed; the mirror tracks {PIN}"
    )


# ── 1. Every real method: present, same parameters, same flavour ──────────────


@pytest.mark.parametrize(("client_name", "real", "mirror", "method"), _ALL_PARAMS)
def test_every_pysdk_method_exists_with_the_same_signature(
    client_name: str, real: type, mirror: type, method: str
) -> None:
    assert hasattr(mirror, method), f"mirror's {client_name} is missing {method}"
    real_sig = _param_signature(real, method)
    mirror_sig = _param_signature(mirror, method)
    extra = _MIRROR_EXTRA_PARAMS.get(method, set())
    mirror_sig = [p for p in mirror_sig if p[0] not in extra]
    assert mirror_sig == real_sig, (
        f"{client_name}.{method} signature drift:\n"
        f"  py-sdk: {real_sig}\n"
        f"  mirror: {mirror_sig}"
    )
    assert inspect.iscoroutinefunction(getattr(mirror, method)) == (
        inspect.iscoroutinefunction(getattr(real, method))
    ), f"{client_name}.{method}: coroutine flavour differs from py-sdk"


def test_inventory_includes_class_and_static_methods() -> None:
    """``create`` is in the gate and the generator's inventory, with its kind."""
    assert "create" in _public_method_names(RealSecureClient)
    assert "create" in _public_method_names(RealAsyncSecureClient)
    gen = _load_generator()

    class Sample:
        def inst(self) -> None: ...

        @classmethod
        def klass(cls) -> None: ...

        @staticmethod
        def static() -> None: ...

        @property
        def prop(self) -> int:
            return 1

    assert set(gen._public_methods(Sample)) == {"inst", "klass", "static"}
    assert [gen._method_kind(Sample, n) for n in ("inst", "klass", "static", "prop")] == [
        "method",
        "classmethod",
        "staticmethod",
        None,
    ]
    assert gen._render_signature(Sample.klass, "classmethod") == ["cls"]
    assert gen._render_signature(Sample.static, "staticmethod") == []
    assert gen._render_signature(Sample.inst) == ["self"]


def test_class_method_stubs_render_as_class_methods() -> None:
    gen = _load_generator()

    class Real:
        @classmethod
        def build(cls, *, key: str) -> None: ...

    data = gen.collect()
    info = dict(data["SecureClient"])
    info["real"] = {"build": Real.build}
    info["kinds"] = {"build": "classmethod"}
    info["stubs"] = ["build"]
    data["SecureClient"] = info
    original = dict(gen.UNSUPPORTED)
    gen.UNSUPPORTED["perps"] = (original["perps"][0], (*original["perps"][1], "build"))
    try:
        source = gen.render_stubs(data)
    finally:
        gen.UNSUPPORTED.clear()
        gen.UNSUPPORTED.update(original)
    namespace: dict[str, Any] = {}
    exec(compile(source, "<stubs>", "exec"), namespace)
    stub_cls = namespace["SecureClientNotSupported"]
    assert isinstance(inspect.getattr_static(stub_cls, "build"), classmethod)
    with pytest.raises(NotSupportedOnPaper):
        stub_cls.build(key="x")


# ── 2. Coverage honesty: stubs == real - hand-implemented, and they raise ─────


def _dummy_args(fn: Any) -> tuple[list[Any], dict[str, Any]]:
    args: list[Any] = []
    kwargs: dict[str, Any] = {}
    for p in inspect.signature(fn).parameters.values():
        if p.name == "self" or p.default is not inspect.Parameter.empty:
            continue
        if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD):
            args.append("x")
        elif p.kind is p.KEYWORD_ONLY:
            kwargs[p.name] = "x"
    return args, kwargs


_STUB_PARAMS = [
    pytest.param(name, mirror, method, id=f"{name}.{method}")
    for name, real, mirror in _CLIENT_CASES
    for method in sorted(_public_method_names(real))
    if _is_stub(mirror, method)
]


@pytest.mark.parametrize(("client_name", "mirror", "method"), _STUB_PARAMS)
async def test_every_stub_raises_not_supported_on_paper_naming_itself(
    client_name: str, mirror: type, method: str
) -> None:
    client = mirror(api_key="ps_live_test")
    fn = getattr(client, method)
    args, kwargs = _dummy_args(fn)
    with pytest.raises(NotSupportedOnPaper) as exc:
        result = fn(*args, **kwargs)
        if inspect.isawaitable(result):
            await result
    assert exc.value.method == method
    assert method in str(exc.value)
    assert isinstance(exc.value, NotImplementedError)
    close = client.close()
    if inspect.isawaitable(close):
        await close


@pytest.mark.parametrize(
    ("client_name", "real", "mirror"),
    [pytest.param(n, r, m, id=n) for n, r, m in _CLIENT_CASES],
)
def test_stubs_are_exactly_the_methods_not_implemented_by_hand(
    client_name: str, real: type, mirror: type
) -> None:
    real_surface = _public_method_names(real)
    stubs = {m for m in _public_method_names(mirror) if _is_stub(mirror, m)}
    hand = {m for m in _public_method_names(mirror) if not _is_stub(mirror, m)}
    assert stubs <= real_surface, f"{client_name}: stub for non-py-sdk {stubs - real_surface}"
    assert stubs | (hand & real_surface) == real_surface
    assert not stubs & hand


def _stale_artefacts(gen: Any, root: Path) -> list[str]:
    """Generator outputs whose file differs from what the generator renders now.

    The stub module is compared at the path it was imported from, so the
    clean-venv wheel run (RELEASING.md) checks the stubs the wheel ships. A
    repo-only document the wheel run does not copy (``PARITY.md``) is skipped
    there; in the source tree (``root`` holds the package) every output must
    exist.
    """
    import polysim_polymarket.clients._not_supported as shipped_stubs

    source_tree = (root / "polysim_polymarket").is_dir()
    stale = []
    for path, content in gen.outputs().items():
        target = Path(shipped_stubs.__file__) if path == gen.STUB_PATH else path
        if not target.exists() and not source_tree:
            continue
        if not target.exists() or target.read_text(encoding="utf-8") != content:
            stale.append(path.name)
    return stale


def test_generated_artefacts_are_current() -> None:
    """``_not_supported.py``, ``PARITY.md`` and the README list match the generator."""
    gen = _load_generator()
    assert gen.PIN == PIN
    stale = _stale_artefacts(gen, SDK_ROOT)
    assert not stale, f"run scripts/gen_polymarket_parity.py: stale {stale}"


def test_artefact_check_runs_from_a_wheel_verification_directory(tmp_path: Path) -> None:
    """RELEASING.md's clean-venv run copies ``tests/``, ``scripts/`` and
    ``README.md`` but not the package or ``PARITY.md``: the check must use the
    installed stubs, skip the missing doc, and still catch a stale README."""
    import types

    import polysim_polymarket.clients._not_supported as shipped_stubs

    stub_text = Path(shipped_stubs.__file__).read_text(encoding="utf-8")
    readme = tmp_path / "README.md"
    readme.write_text("current", encoding="utf-8")
    missing_stub = tmp_path / "polysim_polymarket" / "clients" / "_not_supported.py"
    rendered = {
        missing_stub: stub_text,
        tmp_path / "PARITY.md": "parity",
        readme: "current",
    }
    gen = types.SimpleNamespace(STUB_PATH=missing_stub, outputs=lambda: rendered)
    assert _stale_artefacts(gen, tmp_path) == []
    rendered[readme] = "regenerated"
    assert _stale_artefacts(gen, tmp_path) == ["README.md"]
    rendered[missing_stub] = stub_text + "# drift\n"
    assert _stale_artefacts(gen, tmp_path) == ["_not_supported.py", "README.md"]


def test_artefact_check_requires_every_output_in_the_source_tree(tmp_path: Path) -> None:
    import types

    import polysim_polymarket.clients._not_supported as shipped_stubs

    (tmp_path / "polysim_polymarket").mkdir()
    stub_path = Path(shipped_stubs.__file__)
    rendered = {
        stub_path: stub_path.read_text(encoding="utf-8"),
        tmp_path / "PARITY.md": "parity",
    }
    gen = types.SimpleNamespace(STUB_PATH=stub_path, outputs=lambda: rendered)
    assert _stale_artefacts(gen, tmp_path) == ["PARITY.md"]


def test_no_mirror_only_surface_methods_beyond_known_conveniences() -> None:
    """The mirror exposes no method py-sdk lacks, beyond ``aclose`` and the
    deprecated ``get_price_history`` alias (removed from polymarket-client in
    0.10.0, kept until polysim_polymarket 0.9.0)."""
    for client_name, real, mirror in _CLIENT_CASES:
        extra = _public_method_names(mirror) - _public_method_names(real) - _MIRROR_ONLY
        assert not extra, (
            f"{client_name}: mirror exposes method(s) absent from py-sdk (breaks the "
            f"prefix swap): {sorted(extra)}"
        )


# ── 3. Stream ``subscribe`` surface ──────────────────────────────────────────

# CORE stream specs the mirror ships; the deferred specs are the
# sports/comments/equity/Chainlink-TWAP topics, the RtdsSpec base alias, and the
# whole Perps stream-spec family.
_MIRROR_STREAM_SPECS = frozenset({"MarketSpec", "CryptoPricesSpec", "UserSpec"})
# Perps is a whole product the simulator does not paper-trade (see the
# _PERPS_DEFERRED / _PERPS_SECURE_DEFERRED method sets above), so its six stream
# specs (plus the ``PerpsSpec`` union alias) are deferred as a block rather than
# one at a time. They arrived in py-sdk 0.2.0.
_PERPS_DEFERRED_STREAM_SPECS = frozenset(
    {
        "PerpsSpec",
        "PerpsBboSpec",
        "PerpsBookSpec",
        "PerpsCandlesSpec",
        "PerpsStatisticsSpec",
        "PerpsTickersSpec",
        "PerpsTradesSpec",
    }
)
# py-sdk 0.11.0's PolyBolt price streams (authenticated crypto / TWAP / equity
# prices, plus their ``PriceSpec`` union alias): no PolyBolt feed to proxy.
_POLYBOLT_DEFERRED_STREAM_SPECS = frozenset(
    {
        "PriceSpec",
        "CryptoPriceSpec",
        "CryptoTwapPriceSpec",
        "EquityPriceSpec",
        "EquityTwapPriceSpec",
    }
)
_DEFERRED_STREAM_SPECS = frozenset(
    {
        "SportsSpec",
        "CommentsSpec",
        "EquityPricesSpec",
        "RtdsSpec",
        # A Chainlink-TWAP-specific variant of the already-implemented
        # CryptoPricesSpec (30s/60s averaging window, not py-sdk's live tick
        # feed). No paper-mode analogue: PolySimulator's paper price feed has no
        # Chainlink TWAP source to stream from.
        "CryptoPricesChainlinkTwapSpec",
    }
) | _PERPS_DEFERRED_STREAM_SPECS | _POLYBOLT_DEFERRED_STREAM_SPECS


def test_subscribe_present_on_async_clients_absent_on_sync() -> None:
    """``subscribe`` is async-only on BOTH py-sdk and the mirror.

    Present on the async public + secure clients (both sides), absent from the
    sync clients (both sides). This is the stream-surface anchor of the prefix
    swap: a ported ``await client.subscribe(spec)`` binds identically.
    """
    for real_async, mirror_async in (
        (RealAsyncPublicClient, MirrorAsyncPublicClient),
        (RealAsyncSecureClient, MirrorAsyncSecureClient),
    ):
        assert hasattr(real_async, "subscribe"), "py-sdk async client lost subscribe (pin moved?)"
        assert hasattr(mirror_async, "subscribe"), "mirror async client is missing subscribe"
        assert inspect.iscoroutinefunction(real_async.subscribe)
        assert inspect.iscoroutinefunction(mirror_async.subscribe)
    for real_sync, mirror_sync in (
        (RealPublicClient, MirrorPublicClient),
        (RealSecureClient, MirrorSecureClient),
    ):
        assert not hasattr(real_sync, "subscribe"), "py-sdk grew a sync subscribe (pin moved?)"
        assert not hasattr(mirror_sync, "subscribe"), "mirror grew a sync subscribe"


def test_subscribe_specs_param_kind_matches_pysdk() -> None:
    """The runtime ``specs`` parameter binds identically (POSITIONAL_OR_KEYWORD).

    py-sdk's runtime ``subscribe`` def takes ``specs`` as a plain
    positional-or-keyword arg (the ``/`` is overload-only); the mirror matches, so
    both ``subscribe(spec)`` and ``subscribe(specs=spec)`` port unchanged.
    """
    for real_async, mirror_async in (
        (RealAsyncPublicClient, MirrorAsyncPublicClient),
        (RealAsyncSecureClient, MirrorAsyncSecureClient),
    ):
        real_param = inspect.signature(real_async.subscribe).parameters["specs"]
        mirror_param = inspect.signature(mirror_async.subscribe).parameters["specs"]
        assert mirror_param.kind == real_param.kind, (
            f"subscribe(specs=) kind drift: py-sdk={real_param.kind}, "
            f"mirror={mirror_param.kind}"
        )


def test_stream_spec_coverage_is_exactly_documented() -> None:
    """The mirror's stream specs == CORE topics; the deferred specs == the
    documented sports/comments/equity + RtdsSpec set.

    Computed live from ``polymarket.streams`` vs ``polysim_polymarket.streams``:
    if py-sdk grows a spec we miss, or we ship a deferred one early, this fails.
    """
    import polymarket.streams as real_streams

    import polysim_polymarket.streams as mirror_streams

    real_specs = {n for n in dir(real_streams) if n.endswith("Spec")}
    mirror_specs = {n for n in dir(mirror_streams) if n.endswith("Spec")}

    assert mirror_specs == _MIRROR_STREAM_SPECS, (
        f"mirror stream-spec surface drift: {sorted(mirror_specs)} "
        f"!= documented {sorted(_MIRROR_STREAM_SPECS)}"
    )
    computed_deferred_specs = real_specs - mirror_specs
    assert computed_deferred_specs == _DEFERRED_STREAM_SPECS, (
        f"deferred stream-spec set drift: computed {sorted(computed_deferred_specs)} "
        f"!= documented {sorted(_DEFERRED_STREAM_SPECS)}"
    )


# ── 4. Self-consistency ───────────────────────────────────────────────────────


def test_generator_categories_are_disjoint_and_real() -> None:
    gen = _load_generator()
    seen: set[str] = set()
    real_all = set().union(*(_public_method_names(r) for _n, r, _m in _CLIENT_CASES))
    for _key, (_reason, names) in gen.UNSUPPORTED.items():
        assert not seen & set(names), f"method in two categories: {seen & set(names)}"
        seen |= set(names)
        assert set(names) <= real_all, f"not a py-sdk method: {set(names) - real_all}"
    hand_all = {
        m
        for _n, real, mirror in _CLIENT_CASES
        for m in _public_method_names(real)
        if not _is_stub(mirror, m)
    }
    assert not set(gen.ROUTES) - hand_all, f"stale ROUTES: {set(gen.ROUTES) - hand_all}"
