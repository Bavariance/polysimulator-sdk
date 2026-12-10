# Changelog — `polysimulator`

The install name is `polysimulator`; the import names are `polysim_sdk`,
`polysim_clob_client` and `polysim_polymarket`. Newest release first.

0.5.0 was never uploaded separately; its changes are included in 0.6.0.
Upgrading from 0.4.3 means reading the 0.6.0 and 0.5.0 sections below.

## 0.8.1 - 2026-12-10

Documentation and package metadata only; the code is the same as 0.8.0. The
README leads with a paper trading quickstart and the MCP server. The previous
README moved unchanged to [the SDK reference](docs/reference.md).

## 0.8.0 — 2026-11-24

PyPI: [`polysimulator` 0.8.0](https://pypi.org/project/polysimulator/0.8.0/).

`polysim_polymarket` moves from `polymarket-client` **0.9.0** to **0.20.1** (it
tracks `polymarket-client` 0.20.1), the version Polymarket's docs now recommend. A minor bump: two 0.9 names are
deprecated, a few renamed types left the package root, and calls that used to
raise `AttributeError` now raise `NotSupportedOnPaper`. `polysim_sdk` and
`polysim_clob_client` are unchanged.

### Added

- **Every public `polymarket-client` 0.20.1 method exists on the four
  `polysim_polymarket` clients** with py-sdk's name, parameter names and kinds,
  and sync/async flavour. The ones PolySimulator's API cannot serve (Gamma
  events/series/tags/comments/clarifications/sports, the Data API reads keyed by a Polygon
  wallet, venue-wide analytics, perps, session keys, Deposit Wallet orders,
  collateral return, relayer transactions, combo markets, builder keys) raise
  the new **`NotSupportedOnPaper`** naming the method. It subclasses both
  `PolyException` and `NotImplementedError`. The list is in the README and,
  per method with the PolySimulator route, in `PARITY.md`.
- **`list_price_history`** (py-sdk 0.10.0) on all four clients, served by
  `GET /v1/prices-history`: `interval`, `start`/`end` (15-day window, `end`
  exclusive as in py-sdk),
  `bucket_seconds` (whole minutes), `page_size` (default 10,000). Validation
  and its `UserInputError` messages match py-sdk. A `start`/`end` window wider
  than 7 days is fetched as consecutive 7-day requests (the upstream refuses a
  bounded window much past two weeks). `as_of=` raises
  `NotSupportedOnPaper`. A cursor is bound to its query and resumes after the
  last point it served (a cursor from another query raises `UserInputError`).
  A cursor whose rolling window has moved more than one bucket past its last
  point raises `UserInputError` (restart from the first page) instead of
  skipping the points in between, and a bad cursor (including a forged one
  whose last point is not a real epoch second) costs no request. A history
  the API sampled down to its 720-point cap ends on `limit_reached=True`
  (completeness unknown); `start`/`end` is never sampled. Points carry the
  bucket width the API served (else the `bucket_seconds` asked for, else 60;
  never a width measured from the irregular point spacing), the Data API's
  exact ticks keep `resolution_seconds` 0, and an upstream history failure
  raises `PolyApiException` (503) instead of reading as an empty history; all
  come from new `X-Polysim-History-*` response headers (an older API falls
  back to the 720-point heuristic for sampling).
- **`send_order_heartbeat(heartbeat_id="")`** (py-sdk 0.14.0) on the secure
  clients: `POST /v1/heartbeats` returns `OrderHeartbeat`; a stale id raises
  `OrderHeartbeatMismatchError` carrying the expected id. Needs an API release
  with Polymarket's heartbeat contract: against an API still on the legacy
  `interval_ms` heartbeat the send registers nothing and raises
  `NotSupportedOnPaper`, so no dead-man's switch is armed. A 429 raises
  `RateLimitError` at once rather than sleeping past the deadline, and a
  heartbeat does not queue behind another request's rate-limit wait (it
  reserves its per-second slot, so a request pacing meanwhile goes out after it,
  and a heartbeat that wakes late behind such a request waits out the spacing;
  concurrent heartbeats each go out in their own slot instead of pushing each
  other later).
- **`list_market_clarifications`** (py-sdk 0.20.1) on all four clients, a
  `NotSupportedOnPaper` stub like the other Gamma reads; its models
  `MarketClarification` / `MarketClarificationState` are exported from the
  package root with py-sdk's fields.
- **`RequestRejectedError`** (`status`, `code`, `retry_after`; a
  `PolyApiException`). `get_order` raises `RequestRejectedError("Order <id> not
  found", status=404)` for an id the account has no order for (unknown, another
  account's, or not a PolySimulator id), as py-sdk 0.20.1 does; it used to raise
  a bare `PolyApiException` with the API's 404 or 422.
- `list_current_rewards` / `list_market_rewards` on the public clients (honest
  empty paginators, as on the secure clients).
- Root exports `BuilderStanding`, `BuilderVolumePoint`, `BuilderVolumeInterval`,
  `LeaderboardWindow`, `OrderHeartbeat`, `OrderHeartbeatMismatchError`,
  `NotSupportedOnPaper`; `TotalUserEarning.native_earnings` /
  `sponsored_earnings` (its decimals accept JSON numbers, as in py-sdk).
- `scripts/gen_polymarket_parity.py` generates the stub module, `PARITY.md` and
  the README list from the installed `polymarket-client`; the test suite fails
  when any of them is stale or a new upstream method is uncategorised.

### Changed

- **`PriceHistoryPoint`** has py-sdk 0.10's fields `timestamp` (UTC
  `datetime`), `price` (`Decimal`) and `resolution_seconds`. `PriceHistoryInterval`
  adds `"all"` and `"1m"` (one month).
- `list_markets` accepts py-sdk 0.14's `onchain_event_ids`, `request_ids`,
  `resolution_status` and `version`; any non-`None` value raises
  `NotSupportedOnPaper` instead of being ignored. The date filters accept
  `datetime`.
- `get_builder_volumes(*, interval, bucket_limit)` and
  `list_builder_leaderboard(*, window, page_size=100)` take py-sdk 0.10's
  parameters; `get_total_earnings_for_user_for_day` takes `sponsored`.
- **`list_open_orders(asset_id=...)` needs `market=`** (py-sdk 0.20.0): an
  asset filter without a market condition id raises `UserInputError` when the
  paginator fetches a page.
- Builder reads, the RFQ session methods and `legs=` split/merge raise
  `NotSupportedOnPaper` instead of a bare `NotImplementedError` (still caught by
  `except NotImplementedError`).

### Deprecated (removed in 0.9.0)

- `get_price_history(...)` on all four clients: same 0.9 contract, emits
  `DeprecationWarning`. `PriceHistoryPoint.t` / `.p` stay readable.
- `from polysim_polymarket import BuilderVolumeEntry` / `BuilderVolumeTimePeriod`
  / `LeaderboardTimePeriod`: still import (with `DeprecationWarning`) but are no
  longer in `__all__`; `polysim_polymarket.models` keeps them.

### Migrating from 0.7

```diff
- points = client.get_price_history(token_id=tid, interval="1d")
- closes = [(pt.t, pt.p) for pt in points]
+ points = client.list_price_history(asset_id=tid, interval="1d").iter_items()
+ closes = [(pt.timestamp, pt.price) for pt in points]

- client.list_open_orders(asset_id=tid)
+ client.list_open_orders(asset_id=tid, market=condition_id)

- client.get_builder_volumes(time_period="WEEK")
+ client.get_builder_volumes(interval="week")

- except AttributeError:          # a py-sdk method the mirror lacked
+ except NotSupportedOnPaper:     # every py-sdk method exists; some cannot run on paper
```

`get_price_history` took `start_ts`/`end_ts`/`fidelity` (minutes);
`list_price_history` takes `start`/`end` (epoch seconds or aware `datetime`) and
`bucket_seconds`, and exactly one of `interval` / `start` / `as_of`.

## 0.7.0 — 2026-11-19

PyPI: [`polysimulator` 0.7.0](https://pypi.org/project/polysimulator/0.7.0/).

A minor bump: split/merge can change paper wallets on a server that offers
them, combo calls that used to succeed now raise, and some writes that used to
be retried after a timeout now raise `OutcomeUnknownError` instead. Tested on
Python 3.10 through 3.14.

### Added

- **Pacing from the server's rate-limit headers.** Once a response carries
  `X-RateLimit-Limit-Per-Second`, request starts are spaced to stay under it (a
  free key's 2 req/s: one request every 0.55 s, instead of a `429` on the third
  call of a plain loop). When `X-RateLimit-Remaining` reaches 0, the next request
  waits for `X-RateLimit-Reset` (at most ~60 s, never longer than
  `max_retry_after`). New constructor option `pace_from_headers=True` on
  `PolySimClient` and `AsyncPolySimClient`; `False` keeps only `floor_interval`.
  The sync client's pacing is now thread-safe. A request cancelled or
  interrupted while it waits for its slot gives the slot back, so cancelling
  queued requests does not hold up the ones after them.
- **`ApiError.retry_after`**: the wait the server named, in seconds, or `None`.
  Always set on `RateLimitError` and `VenueUnavailableError` (as before), and
  now also on the error an SSE stream raises for a status whose `Retry-After`
  exceeds `max_retry_after`.
- **`OutcomeUnknownError`** (an `ApiError`, `code="OUTCOME_UNKNOWN"`, exported
  from `polysim_sdk`): a write failed in a way that may have reached the server,
  and the SDK did not retry it. Carries `method`, `path` and `cause`.
- **An `Idempotency-Key` on every write.** `create_key`, `bootstrap`,
  `bootstrap_key`, `rotate_key`, `create_wallet`, `reset_wallet`,
  `reset_api_balance` and `cancel_all` now send a fresh UUID4 key per call (the
  server does not dedupe these routes yet; the key is forward-compatible).
  `simulation.create_backtest` sends one even when you pass none.
- **Jitter on retries.** Back-off after a transport error or a
  `425`/`502`/`503`/`504` is shortened by a random share of up to half; a
  `429` waits `Retry-After` plus up to 10 % (at most 1 s, never past
  `max_retry_after`), never less.
- Native sync and async `split_position` / `merge_positions` methods call
  `POST /v1/split` / `POST /v1/merge` with an idempotency key.
- `DailyLimitReached`, exported from `polysim_sdk`, subclasses `RateLimitError`
  for `429 FREE_TIER_DAILY_LIMIT` and exposes the allowance, usage, reset time
  and upgrade URL when the server supplies them.
- `OpenOrder.source` and `OpenOrder.parent_order_id` identify the pending/filled
  order ID space and the fill's parent pending order.

### Documentation

- The API-key onboarding link points to `/console`; the first-trade example
  requests active markets instead of taking the first potentially closed one.

### Packaging

- Python 3.13 and 3.14 classifiers: the suite passes on 3.10 through 3.14.
- The `dev` extra installs `polymarket-client` only on Python 3.11+ (it does not
  support 3.10), so `pip install -e ".[dev]"` works on 3.10; the surface-parity
  tests that need it skip there.

### Fixed

- **SSE `spot_stream` / `aspot_stream` no longer re-dial in a tight loop.** A
  clean server close used to reconnect at once and was not counted against
  `max_reconnects`, so a server that kept closing was hammered and the cap could
  not stop it. The SSE helpers now follow the WS reconnect contract: every
  reconnect is counted and waits out a jittered back-off (0.5 s doubling to
  30 s), which resets only after a connection stayed up 10 s, not on every
  `200`. The server's own wait is a floor: `Retry-After` on a `429`/`503`, the
  `retry_after` of an `event: error` frame (30 s for "Too many SSE
  connections"), and the SSE `retry:` field; one longer than `max_retry_after`
  raises with the server's wait in `retry_after`: `RateLimitError` for a `429`,
  an error frame or a `retry:` field (checked at the reconnect it would delay),
  the status's own `ApiError` for a `503`. Reconnects resume the same subscription (the server
  re-seeds it with a fresh `snapshot`) and send the last SSE `id:` back as
  `Last-Event-ID`.
- No back-off sleep after the final failed attempt, and an exhausted retry
  reports the last real status instead of an earlier network error.
- `ruff` and `mypy` are clean again (import order, one long line, and four
  `union-attr` errors in `DailyLimitReached`); the CI gate runs on pull requests
  again.

### Behaviour changes to know before upgrading

- **Writes the server cannot dedupe are no longer retried blindly.** Before,
  every request was retried after a read timeout, a dropped connection or a
  `502`/`503`/`504`, so a slow `create_key` could mint two keys, `reset_wallet`
  reset twice, and `rotate_key` rotate past the key it had just returned. Now
  `create_key`, `bootstrap`, `bootstrap_key`, `rotate_key`, `create_wallet`,
  `reset_wallet`, `reset_api_balance` and `cancel_all` raise
  `OutcomeUnknownError` on such a failure after one attempt; check the state
  (`list_keys()`, `list_wallets()`, `balance()`, `list_orders()`) before calling
  again. Connection-refused errors, `425` and `429` are still retried for every
  call (the server never acted on them). Reads, `DELETE`s, `place_order`,
  `place_orders`, `split_position`, `merge_positions`,
  `simulation.create_backtest`, `simulation.fill`, `ws_token`, `rename_key` and
  `update_wallet` retry as before; the deduped ones reuse the same
  `Idempotency-Key` / `client_order_id` on every attempt. Code that called the
  transport directly can pass `retry_safe=True` to `request()` for a write it
  knows is safe to repeat.
- **`spot_stream(max_reconnects=N)` now counts clean server closes.** A stream
  the server recycles ends after `N` reconnects in total, as the WS streams
  already did. Use `max_reconnects=None` (the default) to never give up.
- **`split_position` / `merge_positions` with a `condition_id` now make a
  network call** on the `polysim_polymarket` clients (`SecureClient` /
  `AsyncSecureClient`). On a server that offers them they call the paper
  `POST /v1/split` / `POST /v1/merge` through the new native `PolySimClient` /
  `AsyncPolySimClient` methods of the same names: split debits cash and adds
  YES + NO shares, merge does the reverse, and errors such as insufficient cash
  are raised. `amount` stays in pUSD base units with all six decimals (cash
  moves to the cent: a sub-cent split debits the next cent up, a sub-cent
  merge credits the cent below); `amount=0` is a local no-op, as on chain. The
  handle's `transaction_id` is the server's operation id. On a server without
  the endpoints (404 `HTTP_404`) `SecureClient` / `AsyncSecureClient` still
  accept the call as a no-op, now with one logged warning per client. The
  native `PolySimClient.split_position` / `merge_positions` (and the
  `AsyncPolySimClient` twins) have no such fallback: there they raise `ApiError`
  with `status_code=404` and `code="HTTP_404"`, so native callers handle that
  error. **The hosted API does not offer split/merge yet**, so on
  `api.polysimulator.com` the `polysim_polymarket` calls are still no-ops today
  and the native calls raise `ApiError`.
- **`split_position` / `merge_positions` with `legs=` (combo positions) now
  raise `NotImplementedError`** instead of silently doing nothing, like builder
  attribution and RFQ. py-sdk's input guards still run first.

## 0.6.0 — 2026-10-02

Published on [PyPI](https://pypi.org/project/polysimulator/0.6.0/).

### Behaviour changes to know before upgrading

- **A client with no API key now constructs instead of raising `ValueError`.**
  `PolySimClient()`, `AsyncPolySimClient()`, `ClobClient()` and the
  `polysim_polymarket` clients used to raise `ValueError("API key required...")`
  when neither `api_key=` nor `POLYSIM_API_KEY` was set. They now construct,
  send no `X-API-Key` header, and read public market data. A call that needs a
  key raises `ApiKeyRequiredError` (a `401` `ApiError`) when it reaches the
  server. Code that relied on the constructor to catch a missing key should
  check `POLYSIM_API_KEY` itself or catch `ApiKeyRequiredError`. With a key
  set, nothing changes.
- **`ClobClient.get_fee_rate_bps(token_id)` now makes a network call and can
  raise.** It used to return `0` without a request. It now reads
  `GET /v1/fee-rate` and returns `fee_rate_bps`, the taker fee the matching
  engine charges for that market's category. A condition id or the
  `condition_id:OUTCOME` form is first resolved to one of the market's CLOB
  token ids. An unknown token, a market with no token ids, or a response with no
  `fee_rate_bps` raises. Nothing falls back to `0`. Results are cached per token
  id. Bots that sized orders on the old `0` were pricing every fill as free.
- **`create_key()` and `bootstrap()` no longer send `tier="free"` by default.**
  `tier` now defaults to `None` and is left out of the request, so the server
  mints the key at the tier your plan entitles you to. Before, a paying Pro
  subscriber who used the defaults got a free-tier key. An explicit tier is
  still sent as given. A tier above your plan is refused with
  `403 TIER_REQUIRES_UPGRADE` / `TIER_NOT_AUTHORIZED`.
- **A long `Retry-After` now raises instead of sleeping.** On a `429` the
  HTTP transports sleep at most `max_retry_after` seconds (default `60`,
  `polysim_sdk._http.DEFAULT_MAX_RETRY_AFTER_SECONDS`). A longer server-requested wait
  raises `RateLimitError` at once, with the server's value in `retry_after`.
  Before, `Retry-After: 3600` blocked the calling thread for an hour, once per
  retry. `max_retry_after=None` restores the old unbounded wait. The option is
  on `PolySimClient`, `AsyncPolySimClient` and both `bootstrap` classmethods.
  `nan` and `inf` are refused with `ValueError`: `nan` compared false against
  every delay and silently switched the ceiling off. `None` is the only way to
  turn it off.
- **`entitlements()` raises `PolySimError` without a network call.** The
  endpoint behind it accepts a web-session login, never an API key, so with the
  SDK's credential it could only return `401`, which looked like a bad key. The
  error names the endpoint and points to `me()` (your key's tier and
  permissions) and `tiers()` (live rate limits).

### Added

- **Try public market data without a key.** Markets, Up/Down markets, spot
  prices, the tier table and health need no API key, so a developer can
  explore before signing up:

  ```python
  from polysim_sdk import PolySimClient

  with PolySimClient() as client:          # POLYSIM_API_KEY unset
      client.list_markets(limit=20, active_only=True)
      client.list_updown(asset="BTC", interval="5M")
      client.get_spot("BTC")
      client.tiers()
      client.balance()   # raises ApiKeyRequiredError
  ```

  The error reads: `HTTP 401: This call needs an API key. Create one at
  https://polysimulator.com/console and set POLYSIM_API_KEY.
  [code=MISSING_AUTH]`. `ApiKeyRequiredError` is exported from `polysim_sdk`
  and subclasses `ApiError`, so existing `except ApiError` handlers still catch
  it. The bootstrap flow, which is keyless but sends a Bearer token, keeps the
  server's own `401` message.
- **Settlement history.** `settlements()` reads `GET /v1/account/settlements`:
  one row per position a market resolution closed, with the size, cost basis,
  payout, realised P&L and result (`won` / `lost` / `split` / `expired` /
  `partial` / `unknown`), newest first. It pages by cursor: pass
  `next_cursor` back as `cursor`, or iterate with
  `polysim_sdk.pagination.iter_settlements` (`aiter_settlements` for the async
  client). `export_settlements_csv()` returns the same rows as CSV
  (`GET /v1/export/settlements.csv`, paid plans).

### Fixes

- **Every SDK error has `status_code`.** `PolySimError.status_code` is `None`
  for an error raised without a response (such as `entitlements()`'s), so a
  generic `except PolySimError as exc: exc.status_code` handler no longer
  raises `AttributeError` itself. `ApiError` still carries the HTTP status.
- **WebSocket reconnects are jittered.** Each back-off wait is now drawn from
  the upper half of the documented series (0.25-0.5 s, then 0.5-1 s, and so on
  up to 15-30 s), so the many sockets one server-side worker recycle closes do
  not all re-mint a token and reconnect on the same instant. Waits are never
  longer than before, and a `429`'s `Retry-After` still sets the minimum.
- **WebSocket streams reconnect when minting a fresh token fails with a
  retryable error.** A `429`, a `5xx`, a `425` or a network failure from the
  token mint used to end the stream, although the README promised a reconnect.
  It now backs off and retries like a socket error. A `401`/`403` (bad or
  revoked key) and other `4xx` still raise immediately.
- **A rate-limited token mint waits out the server's `Retry-After`.** The
  reconnect loop used to ignore it and retry every 0.5-30 s, so a long limit
  window (a monthly quota resets next month) was re-requested every 30 s until
  it lifted. It now waits at least `Retry-After`, and raises the
  `RateLimitError` when that exceeds the client's `max_retry_after` (default
  60 s), the same ceiling the HTTP transport applies.
- **A clean server close now counts against `max_reconnects` and backs off.**
  Before, a server that kept closing cleanly got 47 reconnects in 0.5 s even
  with `max_reconnects=3`. When the budget runs out on a clean close the stream
  ends; when it runs out on an error, the error is raised. The back-off only
  resets after a connection has stayed open for 10 s, so a server that accepts
  and closes cannot hold it at the base delay.
- **`ClobClient.get_order_book()` (and the book-based reads) accept a bare
  condition id.** It is read as the market's YES book, as orders already did.
  Before, a bare `0x…` id went to the token endpoint and always returned
  404 `BOOK_UNAVAILABLE`, so `scripts/02_clob_dropin_demo.py` found no market.
- **`ClobClient.set_api_creds()` closes the client it replaces.** Re-applying
  creds on a timer used to leak one `httpx.Client` and its pooled connections
  per call. Re-applying the same key now keeps the existing client.
- **`scripts/02_clob_dropin_demo.py`** picks an open market with a live order
  book instead of one that may be closed.
- **`scripts/01_balance_and_market.py` reports what actually happened.** It
  places a FOK market order, so the output shows the real slippage and new
  balance (an IOC order went down the limit path and printed `-7869 bps` and
  `$0.00`). A FOK that cannot fill (`200`, status `CANCELLED`) is no longer
  printed as a fill. Under the V2 order pipeline an `ACCEPTED` order is polled
  to a terminal status instead of being called a failure, which could have
  led a user to place a second order.

### Docs

- README: trying the SDK without a key, how to get an API key, the free
  tier's actual limits, no staging instructions, a link to the live API
  reference, `max_reconnects` and `max_retry_after`.
- README quickstart passes the market's own outcome label (`"Yes"`), not
  `"YES"`. On production the two spellings opened separate positions that do
  not net.
- The operator grant scripts under `scripts/` are retired to notices pointing
  at the admin API.

### Mirror sync: `polysim_polymarket` tracks `polymarket-client` 0.9.0

The mirror is pinned to and tested against `polymarket-client` 0.9.0. Newer
upstream releases (0.10.0 to 0.12.0) are not mirrored yet: 0.11.0 removed
`get_price_history` in favour of a paginated `list_price_history` and changed
the builder leaderboard reads. If you swap to the real SDK, pin
`polymarket-client==0.9.0` for a like-for-like surface.

py-sdk 0.8.0 renamed the CLOB "token" concept to "asset", so one identifier can
name a CTF outcome-token id or a protocol-v2 position id. Every client method
now takes `asset_id=` / `asset_ids=`. The legacy `token_id=` / `token_ids=` stay
as mutually exclusive aliases. Every renamed read model exposes `asset_id` plus
a deprecated `token_id` computed field. `PriceRequest` became a tuple-compatible
dataclass, `MarketSpec` takes `asset_ids=`, and `LastTradePriceForAsset`
aliases `LastTradePriceForToken`. **Nothing was removed: no existing call or
attribute read breaks.** The other 0.9.0 changes (protocol-v2 order routing,
`revoke_session_key` returning `None`, Gamma model additions) land in surfaces
that are paper no-ops or documented as deferred.

## 0.5.0 — never uploaded separately; included in 0.6.0

Mirror sync from `polymarket-client` `0.1.0b13` to `0.7.1`.

- `get_last_trade_price` returns `LastTradePrice | None`. It returns `None` for
  an untraded asset instead of the old made-up `side="BUY"` placeholder.
- `OrderBook`, `ClobTrade`, `OpenOrder` and `BuilderTrade` gained a
  `condition_id` field.
- `RejectedOrder.code` gained the `'post_only_mode'` member.
- `get_trading_approvals_state` (Public and Secure clients) and
  `merge_multiple_positions` (Secure) became paper-mode stubs that return
  honest values.
- The RFQ types gained the 0.6.0 Combo RFQ additions. Types only: the actions
  still raise `NotImplementedError`.
- Every other method new in 0.7.1 (Perps, session keys, builder API key CRUD,
  Combo RFQ actions, collateral return, `execute_transaction`,
  `wait_for_order_fill_settlement`) is listed as deferred in the compatibility
  matrix, and the parity gate enforces that list.

## 0.4.3 — on PyPI

Mirrors `polymarket-client` `0.1.0b13`. Superseded by 0.6.0.
