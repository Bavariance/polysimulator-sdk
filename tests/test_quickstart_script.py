"""``scripts/01_balance_and_market.py`` must not report an unfilled FOK as a fill.

A FOK that cannot fill in full comes back 200 with ``status: CANCELLED``
(``cancelled_reason: fok_not_fillable``), not as an error (Codex on #5232).
"""
from __future__ import annotations

import importlib.util
import pathlib

import pytest

_SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "01_balance_and_market.py"


def _load():
    spec = importlib.util.spec_from_file_location("quickstart_01", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeClient:
    def __init__(self, fill, polled=()):
        self._fill = fill
        self._polled = list(polled)
        self.polls = 0
        self.sources = []

    def me(self):
        # No e-mail: the public mirror refuses any address outside polysimulator.com.
        return {"tier": "pro", "balance": "100.00"}

    def place_order(self, **_kw):
        return self._fill

    def get_order(self, _order_id, source=None):
        self.polls += 1
        self.sources.append(source)
        return self._polled.pop(0) if self._polled else {"status": "ACCEPTED"}


@pytest.mark.parametrize(
    "fill,rc,filled",
    [
        ({"order_id": "o1", "status": "CANCELLED", "cancelled_reason": "fok_not_fillable"},
         3, False),
        ({"order_id": "o2", "status": "FILLED", "quantity": "5", "price": "0.42",
          "notional": "2.10", "account_balance": "97.90"}, 0, True),
    ],
)
def test_the_quickstart_reports_only_real_fills(monkeypatch, capsys, fill, rc, filled):
    module = _load()
    monkeypatch.setattr(module, "PolySimClient", lambda: _FakeClient(fill))
    monkeypatch.setattr(module.sys, "argv", ["01_balance_and_market.py", "0xmarket"])

    assert module.main() == rc
    out = capsys.readouterr()
    assert ("✓ Filled" in out.out) is filled
    if not filled:
        assert "fok_not_fillable" in out.err


def test_an_accepted_order_is_polled_to_its_fill(monkeypatch, capsys):
    """Order Pipeline V2 acks with ACCEPTED and fills asynchronously (Codex on
    #5232): the script polls instead of telling the user to retry."""
    module = _load()
    client = _FakeClient(
        {"order_id": "o3", "status": "accepted"},
        # The order-record shape a real poll returns: fill_price, no notional,
        # no balance (Codex round 3 on #5232).
        polled=[
            {"status": "ACCEPTED"},
            {"status": "FILLED", "quantity": "5", "fill_price": "0.42"},
        ],
    )
    monkeypatch.setattr(module, "PolySimClient", lambda: client)
    monkeypatch.setattr(module.time, "sleep", lambda _s: None)
    monkeypatch.setattr(module.sys, "argv", ["01_balance_and_market.py", "0xmarket"])

    assert module.main() == 0
    assert client.polls == 2
    assert client.sources == ["filled", "filled"]
    out = capsys.readouterr().out
    assert "✓ Filled" in out
    assert "fill price  = 0.42" in out and "notional    = $2.1000" in out
    # The polled record has no balance, and me() would be the cached pre-trade one.
    assert "new balance = (not in this response" in out


def test_an_order_still_in_flight_is_not_reported_as_a_failure(monkeypatch, capsys):
    module = _load()
    client = _FakeClient({"order_id": "o4", "status": "ACCEPTED"})
    monkeypatch.setattr(module, "PolySimClient", lambda: client)
    monkeypatch.setattr(module.time, "sleep", lambda _s: None)
    monkeypatch.setattr(module.sys, "argv", ["01_balance_and_market.py", "0xmarket"])

    assert module.main() == 4
    err = capsys.readouterr().err
    assert "still ACCEPTED" in err and "before placing another" in err
    assert "try another market" not in err


def test_a_post_ack_rejection_that_is_not_liquidity_gets_no_retry_advice(monkeypatch, capsys):
    module = _load()
    client = _FakeClient(
        {"order_id": "o5", "status": "ACCEPTED"},
        # The real record shape: GET /v1/orders/{id} does not serialize the
        # reconcile error, so no reason field is present (Codex round 4).
        polled=[{"status": "REJECTED_POSTACK", "quantity": "5"}],
    )
    monkeypatch.setattr(module, "PolySimClient", lambda: client)
    monkeypatch.setattr(module.time, "sleep", lambda _s: None)
    monkeypatch.setattr(module.sys, "argv", ["01_balance_and_market.py", "0xmarket"])

    assert module.main() == 3
    err = capsys.readouterr().err
    assert "REJECTED_POSTACK" in err and "does not report why" in err
    assert "try another market" not in err

