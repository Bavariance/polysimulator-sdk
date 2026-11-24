"""Replay adjacent Data API windows through the Python SDK's public client."""

import json
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from polysim_polymarket import PublicClient
from polysim_polymarket.clients import _common

CAPTURE = (
    Path(__file__).resolve().parents[3]
    / "backend/tests/fixtures/polymarket/data_api_price_history.json"
)
TOKEN = "72716950071817586350358662256648624626414484498244896541572920514699729259391"
START, BOUNDARY, END = 1795185780, 1795185960, 1795186050

# The replay pins chunked price-history requests, which the SDK does not have
# yet. Until that lands the test must fail at the missing span constant, and
# nowhere else; once it lands the marker no longer applies (#9186).
pytestmark = pytest.mark.xfail(
    not hasattr(_common, "PRICE_HISTORY_REQUEST_SPAN_SECONDS"),
    reason="SDK price-history chunking has not landed yet (#9186)",
    raises=AttributeError,
    strict=True,
)


def sdk_response(rows):
    # The SDK receives the simulator's CLOB-compatible format. The Data API's
    # terminal rows also become ordinary {t, p} rows at this boundary.
    return httpx.Response(200, json={"history": [
        {"t": row["timestamp"], "p": row["price"]} for row in rows
    ]})


@pytest.mark.parametrize("variant", ["captured", "overshoot", "duplicate-timestamp"])
def test_sdk_keeps_every_point_in_its_chunk_window(monkeypatch, respx_mock, variant):
    capture = json.loads(CAPTURE.read_text(encoding="utf-8"))
    first, second = capture["first"]["data"], capture["second"]["data"]
    assert first[-1]["timestamp"] == second[0]["timestamp"] == BOUNDARY
    assert second[-1]["timestamp"] == END
    if variant == "overshoot":
        first[-1]["timestamp"] = END - 1
    elif variant == "duplicate-timestamp":
        second.insert(1, {**second[0], "price": first[0]["price"]})

    # Exercise actual chunking with the two short windows captured upstream.
    monkeypatch.setattr(_common, "PRICE_HISTORY_REQUEST_SPAN_SECONDS", BOUNDARY - START)
    host = "https://api.polysimulator.test"
    route = respx_mock.get(f"{host}/v1/prices-history")
    route.side_effect = [sdk_response(first), sdk_response(second)]
    with PublicClient(host=host) as client:
        points = client.list_price_history(
            asset_id=TOKEN, start=START, end=END, bucket_seconds=60,
        ).first_page().items

    assert [
        (call.request.url.params["startTs"], call.request.url.params["endTs"])
        for call in route.calls
    ] == [(str(START), str(BOUNDARY)), (str(BOUNDARY), str(END))]
    assert [(int(point.timestamp.timestamp()), point.price) for point in points] == [
        (row["timestamp"], Decimal(str(row["price"])))
        for row in first[:-1] + second[:-1]
    ]
