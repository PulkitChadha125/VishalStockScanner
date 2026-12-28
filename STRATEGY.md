# Strategy — Trading Conditions and Switches

Every rule the engine applies before, during and after a trade, and every setting (switch) that controls it.
For installation, pages and the API see [README.md](README.md).

---

## 1. At a glance

Each **1 second**, while the strategy is **running** and inside the **trading window**, the engine runs these gates in order. An entry is sent only if **every** gate passes.

| # | Gate | Passes when | Switch / setting |
|---|------|-------------|------------------|
| 0 | Pre-checks | API logged in, a free trade slot (section 9), no unconfirmed order, daily max not reached | Start/Stop, Max trades |
| 1 | **Scanner majority** | `floor(n/2)+1` scanner symbols show the same depth side | Scanner list + each symbol's volume difference |
| 2 | **Watchlist depth** | This symbol's book is on the scanner's side by ≥ its volume difference | Watchlist volume difference |
| 3 | **VWAP pocket** *(optional)* | LTP inside the side's pocket and previous close on the correct side of VWAP | **VWAP** checkbox, entry range down % / up % |
| 4 | Depth re-check | Live book still on the same side right before ordering | — |
| 5 | **Index candle colour** *(optional)* | All indexes' last closed candles green (BUY) / red (SELL) | Index Scanner list + per-index timeframe |
| 6 | Sizing + entry | Limit at live ask (BUY) / bid (SELL), `qty = floor(balance × leverage / price)` | Leverage multiplier |
| 7 | Bracket exits | Target limit + SL-M parked at the broker, OCO cancel | Stop loss %, Target % |

```
tick (1s) ─► running & in window? ─► monitor every open trade (step 7)
                                          │ free trade slot?
                                          ▼
              scanner majority ─► watchlist depth ─► [VWAP pocket] ─► strongest symbol
                                                                          │
                     re-read depth ─► [index candle colour] ─► size ─► LIMIT entry
```

---

## 2. Switches and settings

### 2.1 Strategy bar (Symbol Settings page, `strategy_settings` table)

| Setting | Default | Allowed values | Effect |
|---------|---------|----------------|--------|
| **Start time** | 09:30 | `HH:MM`, before stop time | No entries before this. Scheduler auto-starts here. |
| **Stop time** | 15:00 | `HH:MM`, after start time | No entries after this. Exit legs are cancelled and open positions squared off (`EOD`). |
| **Timezone** | Asia/Kolkata | list in the dropdown | Clock used for the trading window and scheduler. |
| **Max trades** | 2 | whole number ≥ 1 | Universe-wide cap on counted trades per IST day. |
| **Leverage multiplier** | 5 | number > 0 | `exposure = balance × leverage`. |
| **VWAP** checkbox | on | on / off | Turns gate 3 on or off for every watchlist symbol. |
| **Login / Logout** | — | — | Connects the FYERS API. Logout is refused while running. |
| **Start / Stop** | — | — | Starts or stops the 1-second engine. Stop cancels exit legs and squares off. |

Start/stop times and timezone cannot be changed while the strategy is running.

### 2.2 Watchlist (Symbol Settings page, `symbol_settings` table) — where trades are placed

| Setting | Default | Allowed values | Effect |
|---------|---------|----------------|--------|
| Symbol name | — | NSE cash symbol | Traded as `NSE:<NAME>-EQ`. |
| Time frame | — | `1m … 1d` | Candles for session VWAP and the previous completed close (gate 3). |
| **Volume difference** | — | ≥ 0 | Depth imbalance needed for this symbol (gate 2). |
| **Stop loss %** | — | > 0 | SL trigger distance from the real fill price. |
| **Target %** | — | > 0 | Target distance from the real fill price. |
| **Entry range down %** | 2 | ≥ 0, below range up | Dead zone around VWAP (gate 3). |
| **Entry range up %** | 5 | > range down | Outer limit of the VWAP pocket (gate 3). |

CSV import is refused while the strategy is running.

### 2.3 Scanner (Scanner page, `scanner_settings` table) — direction only, never traded

| Setting | Allowed values | Effect |
|---------|----------------|--------|
| Symbol name | NSE cash symbol | Scored with the same depth rule as the watchlist. |
| Time frame | `1m … 1d` | Stored with the symbol. |
| **Volume difference** | ≥ 0 | Depth imbalance needed for this scanner symbol to count as BUY or SELL. |

### 2.4 Index Scanner (Index Scanner page, `index_scanner_settings` table)

| Setting | Allowed values | Effect |
|---------|----------------|--------|
| Index | 24 NSE presets or any FYERS index symbol (`nifty pharma` → `NSE:NIFTYPHARMA-INDEX`) | Index whose candle colour is checked. |
| **Timeframe** | `1m 2m 3m 5m 10m 15m 20m 30m 45m 1h 2h 3h 4h 1d` | Each index is judged on its own last fully closed candle of this size. |

The page has two separate lists: the **entry filter** (gate 5) and the **exit filter** (section 10). The same index + timeframe can be added only once per list (enforced by a unique database index). **No indexes added = gate 5 is off.**

### 2.5 Built-in constants (code, not UI)

| Constant | Value | File | Meaning |
|----------|-------|------|---------|
| Engine tick | 1 s | `strategy_engine.py` | Scan / monitor frequency. |
| `SL_BACKUP_SEC` | 3 s | `strategy_engine.py` | Price past the stop this long with shares unsold: the app exits itself. |
| `LEG_CANCEL_ATTEMPTS` | 3 | `strategy_engine.py` | Cancel + re-read attempts per tick for the losing leg. |
| `LEG_POLL_MAX_ERRORS` | 10 | `strategy_engine.py` | Orderbook poll failures before falling back to local monitoring. |
| `FALLBACK_ENTRY_QTY` | 1 | `strategy_engine.py` | Quantity sent when the balance cannot fund one share (first trade only). |
| `MAX_OPEN_TRADES` | 2 | `repository.py` | Trades open at the same time. |
| `FUNDS_SETTLE_SEC` | 3 s | `strategy_engine.py` | Wait after a fill or exit before sizing another trade on the free balance. |
| `PARTIAL_FILL_WAIT_SEC` / `PARTIAL_MAX_CHASE_PCT` | 3 s / 0.10 % | `strategy_engine.py` | How long and how far the rest of a partly filled entry is chased. |
| `LEG_PARTIAL_WAIT_SEC` | 3 s | `strategy_engine.py` | Time a partly filled target / SL gets before the rest is exited at market. |
| `TICK_SIZE` | ₹0.05 | `fyers_service.py` | All order prices are rounded to this. |
| `VWAP_CACHE_TTL_SEC` | 45 s | `fyers_service.py` | VWAP / previous close re-fetch interval. |
| `AUTO_START_GRACE_MINUTES` | 30 | `strategy_scheduler.py` | Auto-start only within 30 min after start time. |
| `PENDING_RETRY_SEC` / `PENDING_SLOW_RETRY_SEC` | 3 s / 20 s | `index_scanner_service.py` | Retry for an index candle FYERS has not published yet (slow after 60 s). |
| `ERROR_RETRY_SEC` | 5 s | `index_scanner_service.py` | Retry after an index history API error. |

---

## 3. Pre-checks (every tick)

| Condition | If not met |
|-----------|------------|
| Strategy is **running** | Nothing happens. |
| FYERS API **connected** | Tick skipped and logged. |
| Inside **start – stop** time | No entry. At/after stop time an open position is squared off (`EOD`). |
| **Free trade slot** — flat, or one trade that allows a second (section 9) | Open trades are monitored; no scanning. |
| No **unconfirmed leg cancel** pending | Entries blocked (`PENDING_LEG_CANCEL`) until FYERS confirms the cancel. |
| **Max trades** not reached today | No new entries until the next IST day. |
| Symbol **not already traded today** | That symbol is skipped; other symbols can still trade. |

Trades closed as `UNFILLED` or `REJECTED` do **not** count toward max trades and do **not** lock the symbol.

---

## 4. Gate 1 — Scanner majority (direction)

Each scanner symbol gets a depth signal using **its own** volume difference:

```
buy_diff  = total_bid_qty − total_ask_qty
sell_diff = total_ask_qty − total_bid_qty
BUY   if buy_diff  > 0 and buy_diff  ≥ volume_difference
SELL  if sell_diff > 0 and sell_diff ≥ volume_difference
none  otherwise (a flat book is never a signal)
```

`majority = floor(n / 2) + 1` of all scanner symbols (6 of 10, 11 of 20).

| Scanner result | Allowed |
|----------------|---------|
| BUY count ≥ majority | **BUY only** |
| SELL count ≥ majority | **SELL only** |
| Neither | **No trades** |

Symbols with no depth count as missing and never help a side. The bias is recomputed every tick.

## 5. Gate 2 — Watchlist depth

Same formula on the watchlist symbol with **its** volume difference. The symbol's signal must **equal** the scanner side. If the book is already the other way (more sell qty on a BUY day), that symbol is skipped. Live WebSocket totals are used first; REST only when WebSocket totals are missing.

## 6. Gate 3 — VWAP pocket (switch: **VWAP** checkbox)

Off → skipped. On → session VWAP from today's candles of the symbol's time frame:

`VWAP = Σ(typical_price × volume) / Σ(volume)`

Example: VWAP 100, range down 2 %, range up 5 %:

| Side | LTP must be in | Previous completed close must be |
|------|----------------|----------------------------------|
| BUY | **95 < LTP < 98** | **below** VWAP |
| SELL | **102 < LTP < 105** | **above** VWAP |
| — | 98 – 102 = dead zone, no trade | — |

Missing VWAP, LTP or previous close → no entry. The pocket is only a filter: the order price is the live ask / bid, never 95/98/102/105.

## 7. Choosing the symbol and re-checking

Among watchlist symbols that passed gates 1–3, the one with the **largest volume margin** is chosen. Its depth is **re-read immediately before ordering**; if the book is no longer on that side, nothing is sent.

## 8. Gate 5 — Index candle colour (Index Scanner)

The **last check before the order is sent**.

| Index candles | Allowed |
|---------------|---------|
| Every index's last closed candle **green** (close > open) | **BUY only** |
| Every index's last closed candle **red** (close < open) | **SELL only** |
| Mixed colours | **No entry** |
| Any **doji** (close = open) | **No entry** |
| Any index's first candle of the day **not closed yet** | **No entry** |
| Candle **not published** by FYERS yet / API error / logged out | **No entry** |
| **No indexes added** | Gate off |

- **Per-index timeframe.** Candles align to 09:15 IST. At 14:37 a 5m index uses 14:30–14:35, a 15m index uses 14:15–14:30, a 1h index uses 13:15–14:15. `1d` uses the previous session's daily candle.
- **First candle.** 5m waits until 09:20, 15m until 09:30, 1h until 10:15.
- **Never stale.** If FYERS has not published the expected candle, the engine waits (retry 3 s, then 20 s) — it never falls back to an older candle.
- **Fetching.** One history call per index per candle close, cached until the next close.
- A blocked entry sends **no order**, does **not** count toward max trades and does **not** lock the symbol. It is re-checked next tick and logged once per state as `INDEX BLOCK: ...`.
- Only affects **opening** a trade. Exits are never blocked.
- The candles used are saved on the trade (`index_gate`) and shown as **Index candles** in the Order Logs detail.

## 9. Sizing and entry

```
exposure = available_balance × leverage_multiplier
quantity = floor(exposure / share_price)        (share_price = live ask for BUY, bid for SELL)
```

`available_balance` is the FYERS funds row **Available Balance** (money not in use), read again just before each order.

If the balance cannot fund one share, **1 share** is sent so the attempt and FYERS response are logged. A second trade is skipped instead.

- Order: **LIMIT** at the live **ask (BUY)** / **bid (SELL)**.
- It stays `PENDING` and holds its trade slot until it fills, is cancelled or rejected.
- **Partly filled** (e.g. 40 of 100): the rest is moved to the live ask / bid at most twice, never more than 0.10 % past the original limit. After 3 seconds whatever is still pending is cancelled. If FYERS cancels the rest itself, nothing more is bought.
- The trade then becomes the quantity **really filled** (40), at its real average price, and SL + target are placed for exactly that quantity. It counts as a normal trade.
- An entry is only written off as unfilled once FYERS confirms that no shares were bought.
- With VWAP on, if LTP leaves the pocket before the fill, the limit is cancelled and the trade closes as `UNFILLED` (zero P&L, not counted).

### Second trade at the same time

At most **2** trades are open together. With one trade open, another may start only when **all** of these hold:

- That trade was **partly filled** (so money is free), **or** it was itself opened next to another trade that has since closed.
- It is filled, its target **and** stop loss are live at FYERS, and it is not being closed.
- No order is unconfirmed, and 3 s have passed since the last fill or exit.
- The free balance buys at least 1 share, the daily maximum is not reached, and every normal gate passes.

The second trade is a different stock (one trade per stock per day) and may be in the opposite direction. Each trade has its own SL, target and index exit; Stop and stop time close both. A fully filled first trade allows no second one. If the exit of one trade is rejected, the other still closes normally.

## 10. Gate 7 — Bracket exits

After the fill, SL and target are recomputed from the **real traded price**:

| Leg | BUY entry | SELL entry |
|-----|-----------|------------|
| Target | SELL **LIMIT** at `fill × (1 + target%)` | BUY **LIMIT** at `fill × (1 − target%)` |
| Stop loss | SELL **SL-M**, trigger `fill × (1 − SL%)` | BUY **SL-M**, trigger `fill × (1 + SL%)` |

Example — BUY filled at 100, SL 2 %, target 2 %: target SELL limit 102.00; SL-M trigger 98.00.

- Both legs are full quantity and polled every tick.
- **Stop loss backup.** FYERS turns a triggered stop into a limit order at a protected price (Market Price Protection), so after a big jump it can stay unfilled. If the live price is at or past the stop for 3 s without a break and shares are unsold, both legs are cancelled and the rest is exited at market, retried until FYERS confirms. If price comes back, the 3 s start again. While the orderbook cannot be read the backup waits, because the stop may already have sold.
- When one fills, the other is **cancelled and re-read** to confirm (up to 3 attempts per tick). Until confirmed, new entries are blocked. If the leftover leg executes, the position is flattened at market (`RECONCILE_FLATTEN`).
- The trade closes at the leg's real traded price with reason `TARGET` or `SL`. Only then is the next entry allowed.

| Fallback | Behaviour |
|----------|-----------|
| Target / SL **partly filled** and stalled | After 3 s both legs are cancelled and only the remaining shares are sold at market, so the other leg cannot sell them twice |
| One leg rejected | `hybrid` mode — accepted leg at the broker, the other side watched locally on LTP |
| Both legs rejected | `local` mode — SL/target watched on LTP (`LTP ≤ SL` / `≥ target` for BUY, mirrored for SELL) |
| 10 orderbook poll failures | Drops to local monitoring |
| Manual **Stop** / **EOD** | Legs cancelled first, then a market exit |
| **Market exit rejected** or unconfirmed | Trade stays **open** and blocks new entries. Retried after 1, 1, 2, 5, 10, then every 30 s; from the 3rd rejection the stop loss is put back between retries. A red alert is shown. |
| Stop / EOD while an exit is failing | Engine stays logged in as **Closing** until flat, then shuts down |
| Position already closed in the FYERS app | No order is sent; trade closes as `RECONCILED` (price is an estimate) |
| App restart with an open trade | Leg ids restored from the trade record; monitoring resumes |

### Index exit filter

A second list of indexes, with its own timeframes, that closes an open trade early:

| Exit indexes' last closed candles | Open BUY | Open SELL |
|---|---|---|
| All **red** | **Closed at market** (`INDEX_EXIT`) | Kept |
| All **green** | Kept | **Closed at market** (`INDEX_EXIT`) |
| Mixed, doji, unpublished, error | Kept | Kept |
| No exit indexes added | Filter off | Filter off |

- All must match **at the same time**, and only candles that **closed after the entry filled** count. `1d` is not offered, because it never closes during a trade.
- Target and stop loss stay at the broker; whichever exit comes first closes the trade.
- **Candle lock:** after an index exit, no stock is entered until at least one entry index closes a new candle. It survives a restart, ends with the day, and does not apply after target or stop loss. With no entry indexes there is no candle to wait for, so only the next rule applies.
- **No entry against the exit filter:** while all exit indexes are red no BUY is sent, and while all are green no SELL is sent.
- The candles that closed the trade are saved on it (`index_exit_gate`) and shown as **Index exit candles** in the Order Logs detail.

### Order keys and reconciliation

Orders are **sent over REST** (FYERS offers no order placement over WebSocket). The order WebSocket only wakes the engine early; the REST orderbook decides.

- Every order is saved in `broker_orders` with a unique key such as `261225T125ENTRY1` **before** it is sent. The key is also the FYERS order tag.
- If the reply is lost, the order is looked up by its key. Nothing is re-sent until FYERS shows the first order does not exist or is finished.
- All of today's orders are compared with the FYERS orderbook at start and every 60 s. Shares held are compared every 30 s during a trade; a difference raises an alert.

## 11. Scheduler

| Time | Action |
|------|--------|
| 09:00 IST | Auto-login (once per day) |
| Start time | Auto-start — only within 30 min after start time |
| Stop time | Auto-stop: cancel legs, square off open positions (`EOD`) |

## 12. Exit reasons

| Reason | Meaning | Counts toward max trades / locks symbol |
|--------|---------|----------------------------------------|
| `TARGET` | Target leg filled | Yes |
| `SL` | Stop-loss leg filled | Yes |
| `INDEX_EXIT` | All exit indexes turned against the trade | Yes |
| `EOD` | Squared off at stop time | Yes |
| `SESSION` | Squared off by manual Stop | Yes |
| `UNFILLED` | Entry limit cancelled before fill (LTP left the VWAP pocket) | No |
| `REJECTED` | Entry rejected by FYERS | No |

> Known quirk: an entry limit that is still **unfilled** when Stop or EOD cancels it is recorded as `SESSION` / `EOD`, not `UNFILLED`, so it counts toward max trades and locks that symbol for the day.
