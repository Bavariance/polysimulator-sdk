# PolySimulator Python SDK

Paper trade Polymarket with PolySimulator to test a trading bot or strategy without real money. With a free key from PolySimulator (an independent service with no Polymarket affiliation), your paper orders fill against Polymarket's live order book and are never sent to Polymarket.

## Install

Requires Python 3.10 or later.

```sh
pip install polysimulator
```

## Get an API key

Create a free key in the [developer console](https://developers.polysimulator.com/console) and set `POLYSIM_API_KEY` to its value in your environment. The SDK uses `https://api.polysimulator.com` by default.

## Place a paper order

This example picks an active Yes/No market and uses the best Yes ask as the most it will pay per share. The order can fill partially or cancel if liquidity at that price changes.

```python
from decimal import Decimal
from polysim_sdk import PolySimClient

with PolySimClient() as client:
    markets = client.list_markets(limit=20, active_only=True, hot_only=True)
    market_id = next(m["condition_id"] for m in markets if "Yes" in m["outcomes"])
    book = client.get_book(market_id, outcome="Yes")
    if not book["asks"]:
        raise SystemExit("No asks available. Try another market.")
    best_ask = min(Decimal(level["price"]) for level in book["asks"])
    order = client.place_order(
        market_id=market_id, outcome="Yes", side="BUY",
        quantity=book["min_order_size"], price=str(best_ask), time_in_force="FAK",
    )
    positions = client.positions(wallet_id="api", status="OPEN")
    print(order["status"], [p for p in positions if p["market_id"] == market_id])
```

## Use an existing Polymarket bot

- If you use **`py-clob-client` (v1)**, change `py_clob_client` imports to `polysim_clob_client`. Construct `ClobClient` with `host="https://api.polysimulator.com"` and your PolySimulator API key as `key`. Remove wallet signing, the call to create Polymarket API credentials, and on-chain setup. [Migration guide](https://github.com/Bavariance/polysimulator-sdk/blob/main/docs/reference.md#migrating-from-py-clob-client)
- If you use **Polymarket's unified Python SDK** (`polymarket-client`, imported as `polymarket`), change the import prefix to `polysim_polymarket`. Construct `SecureClient` or `AsyncSecureClient` with `host="https://api.polysimulator.com"` and your PolySimulator `api_key` in place of wallet authentication. Check the [method support table](https://github.com/Bavariance/polysimulator-sdk/blob/main/PARITY.md) for paper no-ops and methods that raise `NotSupportedOnPaper`.

For the separate `py-clob-client-v2` package, see the [CLOB v2 setup and API requirements](https://github.com/Bavariance/polysimulator-sdk/blob/main/docs/reference.md#polymarket-compatibility).

## Use it from Claude or another AI tool

The [PolySimulator MCP server](https://github.com/Bavariance/polysimulator-mcp) lets Claude, Cursor and other AI tools find markets, read order books, and place and cancel paper orders. In Claude Code:

```sh
claude mcp add --transport stdio polysimulator-trading -- uvx polysimulator-trading-mcp
```

Market data works without a key. For orders, set `POLYSIMULATOR_API_KEY`.

## Free tier and limits

The free API key lets you read market data and place orders with a virtual API wallet. See the [API plans](https://polysimulator.com/pricing#api) and [rate and order limits](https://docs.polysimulator.com/concepts/rate-limits).

## What it does not do

- Send orders to Polymarket, move real funds, or settle trades on-chain.
- Reproduce your exchange queue position or your order's impact on the live book.
- Predict live fills or profitability.

## Does Polymarket have paper trading?

Polymarket offers a [NEX sandbox](https://docs.polymarket.com/nex/overview) with test funds and order books separate from production. To test against Polymarket's live order book with virtual money, use PolySimulator.

## How do I test a Polymarket bot without real money?

Get a free PolySimulator API key and send the bot's orders to the PolySimulator API. Check its paper fills and positions in the virtual API wallet.

## Does it use the real order book?

Yes, PolySimulator simulates fills against Polymarket's live order book. Your paper orders stay in the simulator and cannot change the live book.

## Can I run my existing py-clob-client bot?

Yes, for supported `py-clob-client` v1 calls, switch the import, host and credentials as shown above. Leave out wallet signing and on-chain setup when running on paper.

## Is it free?

Yes, you can get a free API key and paper trade within the free tier's limits. Paid plans raise the limits.

## More documentation

- [SDK reference and examples](https://github.com/Bavariance/polysimulator-sdk/blob/main/docs/reference.md)
- [Changelog](https://github.com/Bavariance/polysimulator-sdk/blob/main/CHANGELOG.md)
- [License](https://github.com/Bavariance/polysimulator-sdk/blob/main/LICENSE)
