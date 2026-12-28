"""
Simulated live market on dummy data. Prices move randomly, the scanner and the index
candles change side, and the fake FYERS fills orders fully or partly from those prices.
In "faulty" days it also rejects, loses replies, refuses cancels, stops answering, and
the app restarts. After every tick the shares really held are compared with what the
app believes.

    .venv\\Scripts\\python.exe tests/test_market_simulation.py          # all, in parallel
    .venv\\Scripts\\python.exe tests/test_market_simulation.py 7 1      # only day 7
"""

from __future__ import annotations

import collections
import contextlib
import io
import json
import random
import sqlite3
import subprocess
import sys
import time
import traceback
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_index_exit as X  # noqa: E402

R, T, repo, se, om, iss = X.R, X.T, X.repo, X.se, X.R.om, X.iss
S, fs = R.S, T.fyers_service
PROCESSES, DAYS_EACH, TICKS = 12, 5, 150
STOCKS = [f"SIM{i}" for i in range(12)]
CAPITAL, LEVERAGE = 50_000.0, 2
LOST = {"request": {}, "response": {"s": "error", "no_reply": True}}
REJECTED = {"request": {}, "response": {"s": "error", "code": -50, "message": "RMS reject"}}

se.PARTIAL_FILL_WAIT_SEC = 0.06
se.PARTIAL_POLL_SEC = 0.01
se.PARTIAL_REPRICE_GAP_SEC = 0.02
se.EXIT_CONFIRM_DELAY_SEC = se.LEG_CANCEL_RETRY_DELAY_SEC = 0.001
se.FLAT_CONFIRM_DELAY_SEC = om.LOOKUP_DELAY_SEC = 0.001
se.LEG_PARTIAL_WAIT_SEC = 0.0
se.FUNDS_SETTLE_SEC = se.BALANCE_REFRESH_SEC = 0.0
se.SL_BACKUP_SEC = 0.0
PROTECTION = 0.01  # a triggered stop loss will not trade further than this past its trigger


class Market(R.Broker):
    """Fills orders from the simulated price and keeps the real money and shares."""

    def __init__(self, rnd: random.Random, faulty: bool):
        super().__init__()
        self.rnd, self.faulty = rnd, faulty
        self.cash = CAPITAL
        self.down = 0
        self.events = collections.Counter()
        self.overspent = 0

    def bad(self, chance: float, name: str) -> bool:
        hit = self.faulty and self.rnd.random() < chance
        self.events[name] += hit
        return hit

    def trade(self, order_id, qty, price):
        o = self.book[order_id]
        before = o["filled_qty"] * (o["traded_price"] or 0)
        super().trade(order_id, qty, price)
        o["traded_price"] = (before + qty * price) / o["filled_qty"]  # FYERS: average
        self.cash -= o["side"] * qty * price

    def price(self, sym):
        return self.depth[sym]["ltp"]

    def used(self) -> float:
        held = sum(abs(q) * self.price(s) for s, q in self.shares.items() if q)
        resting = sum(
            o["remaining_qty"] * o["limit_price"] for o in self.book.values()
            if o["status"] == S.ORDER_STATUS_PENDING and "ENTRY" in o["order_tag"]
        )
        return (held + resting) / LEVERAGE

    def worth(self) -> float:
        return self.cash + sum(q * self.price(s) for s, q in self.shares.items() if q)

    def free(self) -> float:
        return self.worth() - self.used()

    # ---- orders
    def place_limit_order(self, symbol_name, side, quantity, limit_price, order_tag=""):
        entry = "ENTRY" in order_tag
        if self.bad(0.05, "limit rejected"):
            return REJECTED
        if self.bad(0.03, "limit never arrived"):
            return LOST
        if entry and quantity * limit_price / LEVERAGE > self.free() + limit_price:
            self.overspent += 1
        meta = super().place_limit_order(symbol_name, side, quantity, limit_price, order_tag)
        self.match(self.book[meta["response"]["id"]])
        return LOST if self.bad(0.04, "limit reply lost") else meta

    def place_sl_market_order(self, *args, **kw):
        if self.bad(0.05, "stop loss rejected"):
            return REJECTED
        meta = super().place_sl_market_order(*args, **kw)
        return LOST if self.bad(0.04, "stop loss reply lost") else meta

    def place_market_order(self, symbol_name, side, quantity=1, order_tag=""):
        modes = ("reject", "late_reject", "lost", "lost_unsent")
        self.market_mode = "fill"
        if self.bad(0.25, "market order trouble"):
            self.market_mode = self.rnd.choice(modes)
        return super().place_market_order(symbol_name, side, quantity, order_tag)

    def cancel_order(self, order_id):
        if order_id in self.book:
            self.match(self.book[order_id])  # it may trade just before the cancel lands
        self.cancel_ok = not self.bad(0.2, "cancel refused")
        return super().cancel_order(order_id)

    def modify_order_price(self, order_id, limit_price):
        if self.bad(0.2, "price change refused"):
            return REJECTED
        meta = super().modify_order_price(order_id, limit_price)
        self.match(self.book[order_id])
        return meta

    @property
    def book_down(self):
        return self.down > 0

    @book_down.setter
    def book_down(self, value):
        self.down = int(value)

    # ---- matching
    def match(self, o) -> None:
        if o["status"] != S.ORDER_STATUS_PENDING or o["remaining_qty"] <= 0:
            return
        ltp, side = self.price(o["symbol"]), o["side"]
        if o["order_type"] == "SL-M" and not o["limit_price"]:
            if (ltp - o["stop_price"]) * side < 0:
                return
            # Triggered: FYERS turns it into a limit order at a protected price.
            o["limit_price"] = round(o["stop_price"] * (1 + PROTECTION * side), 2)
        touch = ltp + 0.05 * side
        if (o["limit_price"] - touch) * side < -1e-9:
            return
        price = min(touch, o["limit_price"]) if side == 1 else max(touch, o["limit_price"])
        left = int(o["remaining_qty"])
        some = left if self.rnd.random() < 0.6 else self.rnd.randint(0, left)
        if some:
            self.trade(o["id"], some, round(price, 2))
        if "ENTRY" in o["order_tag"] and o["status"] == S.ORDER_STATUS_PENDING \
                and self.rnd.random() < 0.2:
            o["status"] = S.ORDER_STATUS_CANCELLED  # FYERS cancels the rest itself
            self.events["rest cancelled by FYERS"] += 1

    def match_all(self) -> None:
        for o in list(self.book.values()):
            self.match(o)


def day(seed: int) -> dict:
    rnd = random.Random(seed)
    faulty = seed % 2 == 1
    R.fresh()
    T.clear_indexes()
    B = R.B = T.BROKER = Market(rnd, faulty)
    T.install_broker()
    fs.fetch_balance = lambda: (None if B.bad(0.03, "balance unavailable") else B.free(), {})
    fs.get_cached_balance = B.free
    settings = repo.get_strategy_settings()
    repo.update_strategy_config(settings["start_time"], settings["stop_time"], 12,
                                "Asia/Kolkata", vwap_enabled=False,
                                leverage_multiplier=LEVERAGE)
    if seed % 3:
        T.add_index(X.NIFTY, "5m")
        for sym, tf in ((X.NIFTY, "1m"), (X.IT, "3m")):
            repo.create_index_scanner_symbol(sym, sym, tf, "exit")

    def candles(symbol, resolution, *_):
        """Every candle of the day, always the same for the same seed."""
        step = int(resolution)
        rows, start = [], T.ist(9, 15)
        while start + timedelta(minutes=step) <= T.INDEX_NOW:
            up = random.Random(f"{seed}{symbol}{step}{start}").random() < 0.55
            rows.append(T.candle(start, 100, 101 if up else 99))
            start += timedelta(minutes=step)
        return rows, {}, {"s": "ok"}

    iss._fetch_candles = candles
    prices = {s: rnd.uniform(80, 900) for s in STOCKS}
    problems: list[str] = []
    side = "BUY"

    def quote():
        for s, p in prices.items():
            T.set_depth(s, 100, 100, round(p, 1))

    def verify(step, final=False):
        opened = repo.list_open_trades_today()
        names = [t["symbol_name"] for t in opened]
        stats["most open"] = max(stats["most open"], len(opened))
        if len(opened) > 2 or len(set(names)) != len(names):
            problems.append(f"tick {step}: open trades {names}")
        for o in opened:
            pos = se._positions.get(o["id"])
            if not pos or pos.entry_status != "FILLED" or pos.exit_pending_reason:
                continue
            if B.down or se._has_unsettled_orders():
                continue
            sls = [b for b in B.book.values() if b["symbol"] == pos.symbol_name
                   and b["order_type"] == "SL-M" and b["status"] == S.ORDER_STATUS_PENDING]
            shares = abs(int(B.shares.get(pos.symbol_name, 0)))
            if pos.exit_mode == "broker" and (
                len(sls) != 1 or sls[0]["remaining_qty"] < shares
            ):
                problems.append(f"tick {step}: {pos.symbol_name} holds {shares} but "
                                f"stop loss covers {[x['remaining_qty'] for x in sls]}")
        if final or not (B.down or se._has_unsettled_orders()):
            for sym, qty in B.shares.items():
                if qty and sym not in names:
                    problems.append(f"tick {step}: {qty} {sym} held with no open trade")

    stats = collections.Counter()
    late = collections.Counter()
    quote()
    for step in range(TICKS):
        T.INDEX_NOW = T.ist(10, 0) + timedelta(seconds=10 * step)
        for s in prices:
            prices[s] *= 1 + rnd.gauss(0, 0.004)
            if rnd.random() < 0.004:
                prices[s] *= 1 + rnd.choice((-1, 1)) * 0.03  # sudden jump
        quote()
        if rnd.random() < 0.05:
            side = "SELL" if side == "BUY" else "BUY"
        T.scanner_bias(side)
        for s in rnd.sample(STOCKS, 2):
            T.arm_entry(s, side, round(prices[s], 1), round(prices[s], 1))
        B.match_all()
        B.down = max(0, B.down - 1)
        if B.bad(0.02, "orderbook down"):
            B.down = rnd.randint(1, 4)
        if B.bad(0.02, "app restarted"):
            R.restart()
            se._sync_positions_from_db()
            se._run_reconcile()
        se._retry_at.clear()  # simulated time runs faster than the retry clock
        if step % 6 == 0:
            se._last_position_check = se._last_reconcile = float("-inf")
        se._tick()
        verify(step)
        # A readable orderbook and a price past the stop must always end the trade.
        for p in se._open_positions():
            if (p.entry_status == "FILLED" and p.exit_mode == "broker" and not B.down
                    and not p.exit_pending_reason and not p.leg_missing
                    and (B.price(p.symbol_name) - p.stop_loss_price) * p.side < 0):
                late[p.trade_id] += 1
                if late[p.trade_id] > 2:
                    problems.append(f"tick {step}: {p.symbol_name} left open past its stop")
            else:
                late.pop(p.trade_id, None)

    for p in se._open_positions():
        if (B.price(p.symbol_name) - p.stop_loss_price) * p.side < 0:
            stats["open past the stop at stop time"] += 1

    # Stop time: FYERS behaves again and everything must end flat.
    B.faulty, B.down = False, 0
    se._closing_reason = "EOD"
    se._closing.set()
    for _ in range(40):
        se._retry_at.clear()
        se._tick()
        if not se.is_closing():
            break
    else:
        problems.append(f"never finished closing: {se.get_alerts()}")
    B.match_all()
    verify("end", final=True)
    left = [o["order_tag"] for o in B.book.values() if o["status"] == S.ORDER_STATUS_PENDING]
    if left:
        problems.append(f"orders still live at the end: {left}")

    with T.database.get_connection() as c:
        trades = [dict(r) for r in c.execute("SELECT * FROM trades")]
    real = [t for t in trades if t["exit_reason"] not in ("UNFILLED", "REJECTED")]
    per_stock = collections.Counter(t["symbol_name"] for t in real)
    if per_stock and max(per_stock.values()) > 1:
        problems.append(f"stock traded twice: {per_stock}")
    if len(real) > 12:
        problems.append(f"{len(real)} trades, maximum is 12")
    tags = [o["order_tag"] for o in B.book.values()]
    if len(tags) != len(set(tags)):
        problems.append("the same order key was sent twice")
    if B.overspent:
        problems.append(f"{B.overspent} entries larger than the free balance")
    booked = sum(t["pnl"] or 0 for t in real)
    estimated = any('"exit_price_estimated": true' in (t["details"] or "") for t in real)
    extra = any("FLAT" in tag for tag in tags)  # double fills traded back
    if not estimated and not extra and abs(booked - (B.cash - CAPITAL)) > 1:
        problems.append(f"booked P&L {booked:.2f}, money really moved {B.cash - CAPITAL:.2f}")
    errors = [r["description"] for r in repo.list_app_logs(limit=10_000)
              if "rror while monitoring" in r["description"] or "tick error" in r["description"]]
    problems += errors[:3]

    stats["trades"] = len(real)
    stats["stuck stops sold by the backup"] = sum(
        "STOP LOSS NOT FILLED" in r["description"] for r in repo.list_app_logs(limit=10_000))
    stats["pnl compared"] = int(not estimated and not extra)
    stats["second trades"] = sum('"opened_alongside": true' in (t["details"] or "") for t in real)
    stats["partly filled"] = sum(
        t["quantity"] < (json.loads(t["details"] or "{}").get("ordered_quantity") or 0) for t in real)
    for t in real:
        stats[f"closed by {t['exit_reason']}"] += 1
    stats.update({f"fault: {k}": v for k, v in B.events.items() if v})
    repo.delete_all_app_logs()
    return {"seed": seed, "problems": problems, "stats": dict(stats)}


def run_days(first: int, count: int) -> int:
    connect = sqlite3.connect

    def fast_connect(*args, **kw):  # throwaway database: no disk flushes needed
        conn = connect(*args, **kw)
        conn.execute("PRAGMA synchronous=OFF")
        return conn

    sqlite3.connect = fast_connect
    T.install_broker()
    app = T.create_app()
    results = []
    with app.app_context():
        T.assert_isolated_db()
        T.WATCH_SYMBOLS = STOCKS
        T.seed()
        T.install_index_fakes()
        for seed in range(first, first + count):
            out = io.StringIO()
            try:
                with contextlib.redirect_stdout(out):
                    results.append(day(seed))
            except Exception:
                results.append({"seed": seed, "problems": [traceback.format_exc()], "stats": {}})
    print(json.dumps(results))
    return 0


def main() -> int:
    if len(sys.argv) == 3:
        return run_days(int(sys.argv[1]), int(sys.argv[2]))
    began = time.time()
    procs = [
        subprocess.Popen([sys.executable, __file__, str(i * DAYS_EACH), str(DAYS_EACH)],
                         stdout=subprocess.PIPE, text=True)
        for i in range(PROCESSES)
    ]
    results = [r for p in procs for r in json.loads(p.communicate()[0].splitlines()[-1])]
    total: collections.Counter = collections.Counter()
    for r in results:
        most = max(total["most open"], r["stats"].pop("most open", 0))
        total.update(r["stats"])
        total["most open"] = most
    print(f"{len(results)} market days, {len(results) * TICKS} ticks, {time.time() - began:.0f}s")
    for name, value in sorted(total.items()):
        print(f"  {name:32} {value}")
    bad = [r for r in results if r["problems"]]
    for r in bad:
        print(f"\nDay {r['seed']}:")
        for p in r["problems"][:6]:
            print("  BAD", p)
    if len(results) != PROCESSES * DAYS_EACH or not total["second trades"]:
        print("BAD: days missing, or no second trade was ever taken")
        return 1
    print("=" * 60)
    print(f"FAILED: {len(bad)} days" if bad else f"ALL {len(results)} DAYS PASSED")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
