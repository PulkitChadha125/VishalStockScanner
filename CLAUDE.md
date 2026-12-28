# Project guide for Claude

Read this first in every session. It records what this project is, how the owner wants to
work, what was decided and why, and what is still open. Details live in `STRATEGY.md`
(every trading rule) and `README.md` (setup, API, database, tests). Keep all three in step
with the code.

## What this is

A Flask web app that trades NSE stocks intraday through FYERS, fully automatically. It
handles **real money**: an untested change to entry, exit or order code is not acceptable.

## How the owner wants to work

- Explain in plain language first, with small worked examples (shares, rupees, clock times).
  Avoid jargon.
- For a new trading rule: explain today's behaviour, propose the approach, ask only the
  decisions that change the result, and build after a clear yes.
- After coding: test thoroughly on dummy data, then report what passed, what was found and
  what is still untested live.
- Never claim something works live when it was only tested against the fake broker.
- Commit or push only when asked.

## Trading rules in one page

1. Scanner majority sets the direction, then the stock's own buy/sell quantity, then VWAP
   (optional), then the **index entry filter**.
2. Entry is a LIMIT at the live ask (BUY) or bid (SELL). Quantity =
   available balance x leverage / price.
3. **Partly filled entry:** chase the rest for 3 s (2 price changes at most, 0.10 % cap),
   cancel it, then protect exactly what was filled.
4. Exits, whichever comes first: target, stop loss, **index exit filter**, stop time, Stop.
   The stop loss is a stop-market order (FYERS type 3); if price stays past it for 3 s with
   shares unsold, the app cancels it and exits at market until confirmed.
5. **Index filters** use only the last fully closed candle, all indexes must agree, and the
   entry and exit lists have their own indexes and timeframes.
6. After an index exit: no entry until an entry index closes a new candle, and never an
   entry while all exit indexes are against it.
7. **At most 2 open trades.** The second needs money left by a partly filled trade (or one of
   two trades closing), a first trade fully protected at FYERS, and normal entry conditions.
   It may be in the opposite direction.
8. One trade per stock per day. The daily maximum counts all trades. All locks end with the day.

## Where things are

| File | Role |
|---|---|
| `app/strategy_engine.py` | The 1-second loop: scan, enter, protect, exit, stop |
| `app/order_manager.py` | Every order: unique key saved before sending, status, reconciliation |
| `app/index_scanner_service.py` | Entry and exit index filters and the two locks |
| `app/scanner_service.py` | Scanner majority |
| `app/fyers_service.py`, `FyresIntegration.py` | All FYERS calls |
| `app/fyers_order_ws.py` | Order updates; only wakes the loop earlier |
| `app/strategy_scheduler.py` | 09:00 login, auto start, stop time |
| `app/repository.py`, `app/database.py` | SQLite access and schema (upgrades itself on start) |

`updates.txt` and `strategydescription.txt` are older requirement notes. Where they differ
from `STRATEGY.md`, `STRATEGY.md` is right.

## Rules that must not be broken

- **Never treat "sent" as "done".** A trade closes only when FYERS confirms the fill.
- **Never re-send an order whose reply was lost** until it has been looked up by its key.
  All engine orders go through `order_manager.submit()`.
- **Never assume an entry is unfilled.** Confirm zero filled shares first.
- Everything that touches orders holds `_tick_lock`; the loop, Stop button and scheduler run
  in different threads.
- Open trades live in `_positions` (trade id -> `OpenPosition`). Never assume there is one.
- Leftover orders and cleanups are valid only on the day they were made.
- A partly filled target or stop loss must not leave the other leg selling the full quantity.

## Decisions and their reasons

| Decision | Why |
|---|---|
| Stop loss is type 3 plus a 3 s backup | A stop-limit stayed unfilled when price jumped. FYERS price-protects type 3 as well, so it can also stay unfilled |
| Backup waits while the orderbook is unreadable | The stop may already have sold; selling again would open a reverse position |
| Orders over REST, not WebSocket | FYERS documents no WebSocket order placement |
| REST orderbook is the truth | WebSocket messages can be missed |
| REST price calls only when the live feed is quiet | Standard plan data limits: 5/s, 50/min, 5,000/day |
| Quantity (depth) REST calls unchanged | Owner wants a market-hours check of the WebSocket totals first |
| Size on "Available Balance", found by title | The first funds row is Total Balance, which includes money in use |
| Index exit counts only candles closed after entry | Otherwise a trade could close seconds after opening |
| `1d` not offered for the exit filter | It never closes during a trade |
| Second trade never uses the 1-share fallback | It would send an order the free money cannot pay for |

## Development history

- **Earlier:** scanner majority, depth, VWAP pocket, target + SL at the broker, scheduler,
  index entry filter.
- **25 Dec 2026:**
  1. Partly filled entries are protected; rejected exits stay open and retry; order keys,
     lost-reply lookup, reconciliation, red alerts.
  2. Order sizing uses Available Balance.
  3. Index exit filter with the re-entry locks.
  4. Up to two open trades.
  5. Bugs found by testing and fixed: yesterday's cleanup orders could be sent the next day;
     a partly filled stop loss followed by the target could sell shares twice.
  6. New tests, including a simulated market.
- **28 Dec 2026:** stop loss changed from stop-limit (type 4) to stop-market (type 3), with
  the 3-second backup exit.

## Still open

- **Nothing from 25 Dec 2026 or later has run against live FYERS.** First run: very small quantity,
  watching the FYERS terminal.
- **Stop loss change of 28 Dec 2026 is untested live.** On the first run check that FYERS
  accepts the type 3 order, and what the orderbook shows once it triggers. FYERS publishes no
  protection percentage for NSE cash stocks.
- Confirm that FYERS accepts orders from this API app. The local log shows five refusals
  between 2 and 18 June 2026: "Algo orders are not allowed from this app". None since.
- An entry rejected by FYERS does not lock the stock, so it can be tried again every tick.
  The owner chose on 28 Dec 2026 to leave this as it is.
- With VWAP off, an entry that never fills has no time limit.
- Check in market hours whether the WebSocket sends full buy/sell totals.

## Testing

Last full run, 28 Dec 2026: all suites passed (561 checks, 120 simulated days, 400 trade
cycles and the web load test, no memory leak).

All offline: fake broker, temporary database, no FYERS calls. Run everything after any
change to trading code. Suites are independent, so run them in parallel, but run the
simulation on its own because it already uses 12 processes.

| Command (`.\.venv\Scripts\python.exe ...`) | Covers |
|---|---|
| `tests/test_end_to_end.py` | Entry gates, brackets, index entry filter, API |
| `tests/test_order_recovery.py` | Partial fills, rejects, lost replies, restarts, Stop, next day |
| `tests/test_index_exit.py` | Index exit and re-entry locks |
| `tests/test_two_trades.py` | Two open trades |
| `tests/test_app_features.py` | Every page and API route |
| `tests/test_market_simulation.py` | 60 random market days, half with FYERS faults |
| `tests/stress_test.py engine` / `http` | Memory leaks, load, threads |

In the simulation, a failing day can be replayed alone: `tests/test_market_simulation.py 36 1`.
