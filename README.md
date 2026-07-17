# Polymarket negRisk multi-bucket arbitrage system

Continuously scans Polymarket **negRisk events** (winner-take-all multi-outcome
markets — elections, awards, "which bucket" markets like temperature ranges) for
basket arbitrage, alerts on hits, paper-logs everything, and — **only when
`LIVE=1`** — executes with strict multi-leg discipline.

> Default mode is **scan / alert / paper**. No orders are ever placed unless the
> environment variable `LIVE=1` is set *and* valid `POLY_*` credentials exist.

## The math

A negRisk event has N mutually-exclusive outcomes; exactly one resolves YES.

- **LONG basket** — buy `S` YES on every outcome. Guaranteed payout `S × $1`.
  Arb iff `cost_to_buy_all_YES(S) + fees < S × 1.00`.
- **SHORT basket** — buy `S` NO on every outcome. Guaranteed payout `S × $(N−1)`
  (a complete NO set can also be converted early via the NegRiskAdapter).
  Arb iff `cost_to_buy_all_NO(S) + fees < S × (N−1)`.

Costs come from **marginal order-book walking** (`orderbook.walk_asks`) — sort
asks ascending and consume levels until `S` shares are filled. If any leg can't
fill `S`, the basket doesn't exist at that size; we try `S ∈ {20, 50, 100, 250}`.

**Fees (dynamic taker model):** `fee = shares × rate × p × (1−p)` per leg, peaking
at `p=0.5`. Per-category peak rates live in `fees.py`; the live per-market
`feeSchedule.rate` from the CLOB market object overrides the table when present.
A YES-sum of 1.02–1.05 is normal vig, **not** arb — only baskets clearing fees
plus the `min_profit_usd` / `min_profit_frac` threshold are flagged executable.

## Components

| File | Role |
|------|------|
| `fees.py` | Dynamic taker fee model + per-category rates + live override |
| `discovery.py` | Full Gamma sweep every 10 min; eligibility filter; new-outcome detection |
| `orderbook.py` / `arb.py` | Book-walking + LONG/SHORT basket evaluation |
| `books.py` | CLOB REST book fetching (sweep tier) |
| `scanner.py` | Two-tier scanner + `--once` smoke test |
| `watchlist.py` | WS-subscribed in-memory books for the top ~30 events |
| `paper.py` | Logs every opportunity with book snapshot + 60 s decay recheck |
| `executor.py` | `LIVE=1`-gated: caps → re-verify → FOK all legs → unwind-on-partial → SQLite ledger |
| `alerts.py` | Telegram (`TG_BOT_TOKEN`/`TG_CHAT_ID`) or `logs/alerts.log` fallback |
| `main.py` | Supervisor: heartbeat, `HALT` check, auto-restart, daily summary |
| `store.py` | SQLite: `opportunities`, `rechecks`, `executions` |

## Hard rules enforced

1. **Skip augmented negRisk** (`negRiskAugmented: true`) and any event with an
   unnamed/placeholder "other" outcome (`negRiskOther`) — incomplete universes.
2. **FOK every leg**; on any leg failure, immediately market-out filled legs.
3. **Re-verify books immediately before execution** — abort if the edge died.
4. Alert-first: auto-execution is the exception, not the norm.
5. Dry-run by default; `LIVE=1` required; risk caps always apply.

## Risk caps (`config.json`, enforced in `executor.py`)

- Max basket notional: `$200` or `10%` of bankroll, whichever is smaller.
- Max 3 executions/hour, 10/day.
- Daily realized loss ≥ 3% of bankroll → writes `HALT` and alerts.
- Never hold a partial basket longer than 30 s.

## Run

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# One-shot smoke test: walks real books, prints basket sums for 5 events
python -m scanner --once

# Run the service (paper mode)
./run.sh
# or under systemd (edit paths in the unit first):
sudo cp negrisk-arb.service /etc/systemd/system/ && sudo systemctl enable --now negrisk-arb
```

To arm live trading (only after reviewing paper data): copy `.env.example` to
`.env`, fill `POLY_*`, set `LIVE=1`. Never commit `.env`.

## Operations

- **Halt everything:** `touch HALT` — the supervisor cancels open orders and
  stops executing. Delete the file to resume.
- **State:** SQLite in `./data/negrisk.db`; heartbeat in `./data/heartbeat`.
- **Logs:** `./logs/*.log` (rotating, 5 MB × 5), alerts in `./logs/alerts.log`.

## Env vars

| Var | Purpose |
|-----|---------|
| `LIVE` | `1` arms real order placement (default: paper) |
| `POLY_PRIVATE_KEY`, `POLY_API_KEY`, `POLY_API_SECRET`, `POLY_API_PASSPHRASE` | CLOB auth |
| `TG_BOT_TOKEN`, `TG_CHAT_ID` | Telegram alerts (optional) |

See `NOTES.md` for API findings that differ from the original spec.
