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

## Still open

- **Nothing from 25 Dec 2026 has run against live FYERS.** First run: very small quantity,
  watching the FYERS terminal.
- **Waiting for the client's decision: do not change the stop loss until the owner says so.**
  Today it is a stop-limit (SL-L) that our code sends right after the fill, with the limit
  0.10 % past the trigger. If price jumps past the limit it stays unfilled, and the app sends
  nothing else until the price returns, the index exit fires, or stop time. In the 60-day
  simulation 13 of 334 trades were still open past their stop at stop time (it uses sudden
  3 % jumps, so real markets should show fewer). Proposed:
  1. send a stop loss *market* order (FYERS type 3, which has Market Price Protection);
  2. as a backup, if price is past the stop for 3 s and shares are unsold, cancel, sell at
     market and retry until confirmed.
- Confirm that FYERS accepts orders from this API app. The local log shows five refusals
  between 2 and 18 June 2026: "Algo orders are not allowed from this app". None since.
- An entry rejected by FYERS does not lock the stock, so it can be tried again every tick.
- With VWAP off, an entry that never fills has no time limit.
- Check in market hours whether the WebSocket sends full buy/sell totals.

## Testing

Last full run, 25 Dec 2026: all suites passed (542 checks, 60 simulated days, 400 trade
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
