# NOTES — API findings & deviations from the spec

Probed live on 2026-07-17. Everything below reflects the actual API shapes
observed, and how the implementation adapts.

## Gamma `/events`

- Confirmed fields: `negRisk`, `negRiskAugmented`, `liquidity`, `markets[]`,
  `tags`, `closed` — all present as documented.
- **Pagination has a hard upper bound.** `offset >= 2100` returns **HTTP 422**
  (not an empty list). `discovery.py` treats any non-429 4xx on a page as
  end-of-pagination and stops cleanly (`common.ClientError`, raised without
  burning retries).
- A full open-events sweep is ~21 pages (~2000 events) and takes ~60–70 s with
  our polite 0.12 s inter-request throttle. **80 eligible negRisk events** matched
  the filter (negRisk true, not augmented, not closed, liquidity ≥ $500,
  2 ≤ N ≤ 30) on the probe run.
- `liquidity` is a float already in USD (e.g. `16888.31`). Some events also carry
  `liquidityClob`; we fall back to it when `liquidity` is missing.

## Gamma `markets[]` (per-outcome)

- `clobTokenIds` is a **JSON-encoded string**, e.g.
  `"[\"<yesToken>\", \"<noToken>\"]"` — must be `json.loads`-ed. Index 0 = YES,
  index 1 = NO. `outcomes` confirms `["Yes","No"]`.
- **Live per-market fee data is richer than the spec's static table.** Each market
  carries `feesEnabled`, `feeType` (e.g. `culture_fees`), and a `feeSchedule`
  object: `{"exponent":1, "rate":0.05, "takerOnly":true, "rebateRate":0.25}`.
  We prefer `feeSchedule.rate` over the category table (`fees.rate_from_fee_schedule`),
  exactly as the spec asks ("prefer live values"). `makerBaseFee`/`takerBaseFee`
  (value `1000`) are legacy base-fee fields and are **not** used by the dynamic
  taker model.
- `negRiskOther: true` marks the placeholder "other" bucket. We use it (plus
  empty/`"other"` group titles) to detect and **skip** incomplete universes,
  satisfying hard rule #1 even for non-augmented events.
- `groupItemTitle` is the human outcome label (e.g. "No Prison Time"); used in
  alerts and leg breakdowns.
- `enableOrderBook` present per market; markets without a book are dropped.

## CLOB `/book`

- Response keys: `market`, `asset_id`, `timestamp`, `hash`, `bids`, `asks`,
  `min_order_size`, `tick_size`, `neg_risk`, `last_trade_price`.
- **`asks` are returned in DESCENDING price order** and `bids` ascending.
  `orderbook.normalize_levels` re-sorts unconditionally so book-walking always
  consumes true cheapest-first liquidity. (This is the single most important
  correctness detail — summing top-of-book would be wrong on multiple counts.)
- Levels are `{"price": "0.999", "size": "56.36"}` — strings, parsed to float.

## Observed market microstructure

- As the published research predicts, liquid markets are picked clean: LONG YES
  sums on the top-liquidity events sit at ~1.003–1.041 (normal vig, not arb).
- The one **genuinely fillable positive-net basket** seen on the probe run was a
  LONG on a low-liquidity geopolitics event ("How many different countries will
  Israel strike in 2026", YES-sum 0.9821, net **+$0.36 / +1.82%** at S=20) — a
  textbook long-tail hit, but below our $1.00 min-profit floor so logged as an
  opportunity, not flagged executable. Geopolitics also has fee rate 0.00, which
  is why its edges survive.
- Several SHORT baskets showed large notional "edges" that were **not fillable**
  at the requested size (a single leg's book was too thin). The fillability gate
  correctly excludes these — they are not real, tradeable arbs.

## WebSocket

- Endpoint `wss://ws-subscription-clob.polymarket.com/ws/market`; subscribe with
  `{"assets_ids": [...], "type": "market"}`.
- Message types: `book` (full snapshot per asset) and `price_change` (level
  deltas). `watchlist.py` keeps a full in-memory book per token, applying
  `price_change` deltas and replacing on `book` snapshots, and reconnects with a
  3 s backoff. Field names for deltas vary across deployments; the handler is
  defensive about `changes`/`price_changes` and `side` spellings.

## Execution / py-clob-client

- `py-clob-client` installs cleanly and imports. Auth uses `ApiCreds` +
  `POLY_PRIVATE_KEY`, chain_id 137 (Polygon). Orders use `OrderType.FOK`.
- **Not exercised live in this session** (LIVE unset by design). The live path is
  written and unit-reachable but should be validated with a tiny manual order
  before trusting auto-execution.

## Deviations summary

- Added `common.ClientError` + fast-fail on 4xx to handle the 422 pagination
  bound the spec did not mention.
- Fee rate is taken from the per-market `feeSchedule.rate` when available; the
  §2 category table is the documented fallback.
- Placeholder-outcome detection extended beyond `negRiskAugmented` to
  `negRiskOther` and empty/`"other"` group titles.
