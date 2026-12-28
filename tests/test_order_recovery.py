"""
Order failure tests: partial fills, rejected exits, lost replies, failed cancels,
restarts and Stop / EOD while an exit is failing. Offline, temporary database.

After every scenario the shares really held at the fake broker are checked, not just
what the app believes.

    .venv\\Scripts\\python.exe tests/test_order_recovery.py
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_end_to_end as T  # noqa: E402
from app import order_manager as om  # noqa: E402

fs, repo, se = T.fyers_service, T.repository, T.se
check, section = T.check, T.section
S = fs

se.PARTIAL_FILL_WAIT_SEC = 0.5
se.PARTIAL_POLL_SEC = 0.02
se.PARTIAL_REPRICE_GAP_SEC = 0.1
se.EXIT_CONFIRM_DELAY_SEC = 0.01
se.LEG_CANCEL_RETRY_DELAY_SEC = 0.01
se.FLAT_CONFIRM_DELAY_SEC = 0.01
om.LOOKUP_DELAY_SEC = 0.01
om.UNKNOWN_GRACE_SEC = 0.0


class Broker(T.FakeBroker):
    """Adds the failures, and a real share count per symbol."""

    def __init__(self):
        super().__init__()
        self.market_mode = "fill"  # fill | reject | late_reject | lost | lost_unsent | rest
        self.entry_mode = "ok"  # ok | lost
        self.cancel_ok = True
        self.book_down = False
        self.modified = []
        self.on_modify = None
        self.shares = {}
        self.bought = {}
        self.sold = {}
        self.flat_override = None

    def _record(self, order_id, kind, side, qty, **p):
        super()._record(order_id, kind, side, qty, **p)
        self.book[order_id].update(side=side, symbol=self._sym)

    def trade(self, order_id, qty, price):
        o = self.book[order_id]
        o["filled_qty"] += qty
        o["remaining_qty"] = o["qty"] - o["filled_qty"]
        o["traded_price"] = price
        if o["filled_qty"] >= o["qty"]:
            o["status"] = S.ORDER_STATUS_FILLED
        sym = o["symbol"]
        self.shares[sym] = self.shares.get(sym, 0) + o["side"] * qty
        side = self.bought if o["side"] == 1 else self.sold
        side[sym] = side.get(sym, 0) + qty

    def fill(self, order_id, price, qty=None):
        o = self.book[order_id]
        self.trade(order_id, qty or o["qty"] - o["filled_qty"], price)

    def place_market_order(self, symbol_name, side, quantity=1, order_tag=""):
        self._sym = symbol_name.upper()
        mode = self.market_mode
        err = {"s": "error", "code": -50, "message": "margin shortfall"}
        if mode == "reject":
            self.placed.append({"id": None, "kind": "MARKET", "side": side,
                                "qty": quantity, "key": order_tag})
            return {"request": {}, "response": err}
        if mode == "lost_unsent":
            return {"request": {}, "response": {"s": "error", "no_reply": True}}
        oid = self._next_id("M")
        self._record(oid, "MARKET", side, quantity, key=order_tag)
        if mode == "late_reject":
            self.book[oid]["status"] = S.ORDER_STATUS_REJECTED
            self.book[oid]["message"] = "RMS rejected"
        elif mode != "rest":
            self.fill(oid, self.depth[self._sym]["fill_price"])
        if mode == "lost":
            return {"request": {}, "response": {"s": "error", "no_reply": True}}
        return {"request": {}, "response": {"s": "ok", "id": oid}}

    def place_limit_order(self, symbol_name, side, quantity, limit_price, order_tag=""):
        self._sym = symbol_name.upper()
        meta = super().place_limit_order(symbol_name, side, quantity, limit_price, order_tag)
        if self.entry_mode == "lost" and "ENTRY" in order_tag:
            meta["response"] = {"s": "error", "no_reply": True}
        return meta

    def place_sl_market_order(self, symbol_name, side, quantity, trigger_price,
                              order_tag=""):
        self._sym = symbol_name.upper()
        return super().place_sl_market_order(
            symbol_name, side, quantity, trigger_price, order_tag)

    def cancel_order(self, order_id):
        self.cancelled.append(order_id)
        o = self.book.get(order_id)
        if self.cancel_ok and o and o["status"] == S.ORDER_STATUS_PENDING:
            o["status"] = S.ORDER_STATUS_CANCELLED
        return {"request": {}, "response": {"s": "ok" if self.cancel_ok else "error"}}

    def modify_order_price(self, order_id, limit_price):
        self.modified.append((order_id, limit_price))
        self.book[order_id]["limit_price"] = limit_price
        if self.on_modify:
            self.on_modify(order_id, limit_price)
        return {"request": {}, "response": {"s": "ok"}}

    def fetch_order_states(self, ids):
        if self.book_down:
            return {"error": "timeout", "orders": {}}
        return super().fetch_order_states(ids)

    def fetch_order_book(self):
        if self.book_down:
            return {"error": "timeout", "orders": []}
        return super().fetch_order_book()

    def fetch_net_position(self, symbol_name):
        sym = symbol_name.upper()
        net = self.shares.get(sym, 0) if self.flat_override is None else self.flat_override
        return {"ok": True, "found": sym in self.shares, "net": float(net),
                "buy_qty": float(self.bought.get(sym, 0)),
                "sell_qty": float(self.sold.get(sym, 0))}


B: Broker = None  # type: ignore[assignment]


def fresh() -> None:
    """Clean slate: new broker, no trades, no tracked orders."""
    global B
    depth = T.BROKER.depth
    B = T.BROKER = Broker()
    B.depth = depth
    T.install_broker()
    se._closing.clear()
    se._stop_event.clear()
    se._pending_leg_cancels.clear()
    se.reset_session_state()
    om._misses.clear()
    with T.database.get_connection() as c:
        for table in ("trades", "broker_orders", "pending_flattens"):
            c.execute(f"DELETE FROM {table}")
        c.commit()
    repo.set_strategy_running(True)
    for name in T.WATCH_SYMBOLS:
        T.disarm(name, 100.0)


def enter(side="BUY", symbol="ALPHA") -> tuple[int, dict]:
    T.scanner_bias(side)
    T.arm_entry(symbol, side, 100.0, 100.0)
    se._tick()
    T.disarm(symbol, 100.0)
    return repo.get_open_trade()["id"], B.legs("LIMIT", "entry")[-1]


def enter_filled(side="BUY") -> int:
    tid, entry = enter(side)
    B.fill(entry["id"], 100.0)
    se._tick()
    return tid


def held() -> int:
    return B.shares.get("ALPHA", 0)


def live(prefix: str) -> list[dict]:
    return [o for i, o in B.book.items()
            if i.startswith(prefix) and o["status"] == S.ORDER_STATUS_PENDING]


def ticks(n=1) -> None:
    for _ in range(n):
        se._retry_at.clear()
        se._tick()


# ---------------------------------------------------------------- entries
def test_partial_then_broker_cancels():
    for side, sl_price, tgt_price in (("BUY", 98.0, 102.0), ("SELL", 102.0, 98.0)):
        section(f"{side}: 40 fill, FYERS cancels the rest -> protect exactly 40")
        fresh()
        tid, entry = enter(side)
        B.trade(entry["id"], 40, 100.0)
        B.book[entry["id"]]["status"] = S.ORDER_STATUS_CANCELLED
        se._tick()
        t = repo.get_trade(tid)
        check("trade open as filled", (t["is_open"], t["entry_status"]), (True, "FILLED"))
        check("trade quantity is 40", t["quantity"], 40)
        check("ordered quantity kept", t["ordered_quantity"], entry["qty"])
        check("SL for 40", [(o["qty"], o["stop_price"]) for o in live("S")], [(40, sl_price)])
        check("target for 40", [(o["qty"], o["limit_price"]) for o in live("T")], [(40, tgt_price)])
        check("rest not chased", B.modified, [])
        check("counts as today's trade", repo.has_symbol_traded_today("ALPHA"), True)
        B.fill(live("T")[0]["id"], tgt_price)
        se._tick()
        t = repo.get_trade(tid)
        check("closed on target, flat", (t["exit_reason"], held()), ("TARGET", 0))
        check("pnl on 40 shares", round(t["pnl"], 2), 80.0)


def test_partial_repriced_and_completed():
    section("40 fill, rest pending -> moved to the ask and filled")
    fresh()
    tid, entry = enter()
    B.trade(entry["id"], 40, 100.05)
    B.depth["ALPHA"]["ask_price"] = 100.10
    B.on_modify = lambda oid, p: B.trade(oid, B.book[oid]["remaining_qty"], p)
    se._tick()
    check("price moved to live ask", B.modified, [(entry["id"], 100.10)])
    check("full quantity protected", live("S")[0]["qty"], entry["qty"])
    check("trade quantity full", repo.get_trade(tid)["quantity"], entry["qty"])
    check("only one entry order", len(B.legs("LIMIT", "entry")), 1)


def test_partial_never_completes():
    section("40 fill, price runs away -> capped chase, cancel, protect 40")
    fresh()
    tid, entry = enter()
    B.trade(entry["id"], 40, 100.05)
    B.depth["ALPHA"]["ask_price"] = 103.0
    se._tick()
    check("chase capped at 0.10%", [p for _, p in B.modified], [100.15])
    check("rest cancelled", B.book[entry["id"]]["status"], S.ORDER_STATUS_CANCELLED)
    check("SL for 40", live("S")[0]["qty"], 40)

    fresh()
    tid, entry = enter("SELL")
    B.trade(entry["id"], 40, 99.95)
    B.depth["ALPHA"]["bid_price"] = 97.0
    se._tick()
    # 0.10% below 99.95 is 99.85005, so 99.85 would already break the cap.
    check("sell chase capped at 0.10%", [p for _, p in B.modified], [99.9])
    check("short SL for 40", (live("S")[0]["qty"], live("S")[0]["side"]), (40, 1))


def test_partial_cancel_unconfirmed():
    section("Partial entry, cancel keeps failing -> never written off as unfilled")
    fresh()
    tid, entry = enter()
    B.trade(entry["id"], 40, 100.0)
    B.cancel_ok = False
    ticks(2)
    check("trade still open", repo.get_trade(tid)["is_open"], True)
    check("user is told", any("Entry order" in a for a in se.get_alerts()), True)
    B.trade(entry["id"], 10, 100.0)  # ten more trade meanwhile
    B.cancel_ok = True
    ticks()
    check("SL for the 50 really held", live("S")[0]["qty"], 50)


def test_orderbook_down_during_entry():
    section("Orderbook unreadable -> entry is not assumed unfilled")
    fresh()
    tid, entry = enter()
    B.book_down = True
    B.fill(entry["id"], 100.0)
    ticks(4)
    check("trade still open", repo.get_trade(tid)["is_open"], True)
    B.book_down = False
    ticks()
    check("protected once readable", len(live("S")), 1)


def test_lost_entry_reply():
    section("Entry reply lost -> found by key, never sent twice")
    fresh()
    B.entry_mode = "lost"
    tid, entry = enter()
    row = om.latest(tid, "ENTRY")
    check("matched by key", (row["order_id"], row["status"]), (entry["id"], "PENDING"))
    check("tag is FYERS-safe", row["client_key"].isalnum() and len(row["client_key"]) <= 30, True)
    again = om.submit(tid, "ENTRY", "ALPHA", 1, 10, limit_price=100.0)
    check("same entry refused", again.get("duplicate"), True)
    check("one order at broker", len(B.legs("LIMIT", "entry")), 1)
    B.fill(entry["id"], 100.0)
    ticks()
    check("protected", len(live("S")), 1)


# ---------------------------------------------------------------- exits
def test_rejected_exit_retries():
    for mode in ("reject", "late_reject"):
        section(f"Exit {mode} -> trade stays open, retried, then closed")
        fresh()
        tid = enter_filled()
        qty = held()
        B.market_mode = mode
        se.square_off_all_open_trades("EOD")
        t = repo.get_trade(tid)
        check("trade NOT closed", (t["is_open"], held()), (True, qty))
        check("alert shown", any("EXIT NOT CONFIRMED" in a for a in se.get_alerts()), True)
        T.arm_entry("BETA", "BUY", 100.0, 100.0)
        ticks()
        check("no new entry meanwhile", len(B.legs("LIMIT", "entry")), 1)
        T.disarm("BETA", 100.0)
        ticks(2)
        check("stop loss restored after repeated rejects", [o["qty"] for o in live("S")], [qty])
        B.market_mode = "fill"
        ticks()
        t = repo.get_trade(tid)
        check("closed and flat", (t["is_open"], held()), (False, 0))
        check("reason / status", (t["exit_reason"], t["exit_status"]), ("EOD", "FILLED"))
        check("no orders left live", live("S") + live("T"), [])


def test_restored_sl_fills():
    section("Restored stop loss fills between retries")
    fresh()
    tid = enter_filled()
    B.market_mode = "reject"
    se.square_off_all_open_trades("EOD")
    ticks(3)
    sl = live("S")[0]
    B.fill(sl["id"], 97.95)
    se._tick()
    t = repo.get_trade(tid)
    check("closed at SL price, flat", (t["exit_reason"], t["exit_price"], held()), ("SL", 97.95, 0))


def test_retry_backoff():
    section("Retries back off instead of hammering FYERS")
    fresh()
    enter_filled()
    B.market_mode = "reject"
    se.square_off_all_open_trades("EOD")
    for _ in range(20):
        se._tick()
    check("one attempt inside the wait", len(B.legs("MARKET")), 1)


def test_lost_exit_reply():
    section("Exit reply lost but it filled -> not sold twice")
    fresh()
    tid = enter_filled()
    B.market_mode = "lost"
    se.square_off_all_open_trades("EOD")
    ticks(2)
    check("one exit, flat, closed",
          (len(B.legs("MARKET")), held(), repo.get_trade(tid)["is_open"]), (1, 0, False))

    section("Exit never reached FYERS -> re-sent once that is certain")
    fresh()
    tid = enter_filled()
    B.market_mode = "lost_unsent"
    B.book_down = False
    se.square_off_all_open_trades("EOD")
    B.market_mode = "fill"
    ticks(3)
    check("flat and closed", (held(), repo.get_trade(tid)["is_open"]), (0, False))
    check("one real exit", len(B.legs("MARKET")), 1)


def test_partial_exit():
    section("Exit fills 100 then dies -> only the rest is sold")
    fresh()
    tid = enter_filled()
    qty = held()
    B.market_mode = "rest"
    se.square_off_all_open_trades("EOD")
    first = B.legs("MARKET")[0]
    B.trade(first["id"], 100, 101.0)
    B.book[first["id"]]["status"] = S.ORDER_STATUS_CANCELLED
    B.market_mode = "fill"
    ticks()
    t = repo.get_trade(tid)
    check("second order is the remainder", B.legs("MARKET")[1]["qty"], qty - 100)
    check("flat and closed", (held(), t["is_open"]), (0, False))
    check("true average pnl", round(t["pnl"], 1), 100.0)


def test_partial_leg_then_stop():
    section("Target sold 100, then Stop -> only the rest is sold")
    fresh()
    tid = enter_filled()
    qty = held()
    B.trade(live("T")[0]["id"], 100, 102.0)
    se.square_off_all_open_trades("SESSION")
    t = repo.get_trade(tid)
    check("remainder sold", B.legs("MARKET")[0]["qty"], qty - 100)
    check("flat and closed", (held(), t["is_open"]), (0, False))
    check("pnl counts both", round(t["pnl"], 1), 200.0)

    section("Target partly fills and FYERS kills it -> rest is exited")
    fresh()
    tid = enter_filled()
    leg = live("T")[0]
    B.trade(leg["id"], 100, 102.0)
    leg["status"] = S.ORDER_STATUS_CANCELLED
    ticks()
    check("flat, closed, no live orders",
          (held(), repo.get_trade(tid)["is_open"], live("S")), (0, False, []))


def test_partial_leg_never_oversells():
    for kind, label, price in (("S", "SL", 98.0), ("T", "TARGET", 102.0)):
        section(f"{label} fills 100 and stalls -> rest sold, other leg cannot sell twice")
        fresh()
        tid = enter_filled()
        qty = held()
        B.trade(live(kind)[0]["id"], 100, price)
        se._tick()
        check("short wait for the rest", (repo.get_trade(tid)["is_open"], len(B.legs("MARKET"))), (True, 0))
        wait, se.LEG_PARTIAL_WAIT_SEC = se.LEG_PARTIAL_WAIT_SEC, 0.0
        se._tick()
        se.LEG_PARTIAL_WAIT_SEC = wait
        t = repo.get_trade(tid)
        check("only the rest sold", B.legs("MARKET")[0]["qty"], qty - 100)
        check("closed, flat, nothing live",
              (t["exit_reason"], held(), live("S") + live("T")), (label, 0, []))


def past_stop(side="BUY", ltp=None) -> tuple[int, int]:
    """Filled trade whose stop loss sits unfilled while price is past it."""
    fresh()
    tid = enter_filled(side)
    T.set_depth("ALPHA", 100, 100, ltp or (95.0 if side == "BUY" else 105.0))
    return tid, held()


def test_stuck_stop_is_backed_up():
    wait = se.SL_BACKUP_SEC
    try:
        for side in ("BUY", "SELL"):
            section(f"{side}: price jumps past an unfilled stop loss -> sold at market after 3 s")
            tid, qty = past_stop(side)
            ticks(3)
            check("still waiting inside 3 s", (held(), len(B.legs("MARKET"))), (qty, 0))
            se._positions[tid].past_stop_since -= wait
            ticks()
            t = repo.get_trade(tid)
            check("closed as SL, flat, nothing live",
                  (t["exit_reason"], held(), live("S") + live("T")), ("SL", 0, []))
            check("one market order for all shares", [o["qty"] for o in B.legs("MARKET")], [abs(qty)])

        section("Price exactly at the stop counts as past it")
        tid, _ = past_stop(ltp=98.0)
        ticks()
        check("timer running", se._positions[tid].past_stop_since is not None, True)

        section("Price comes back inside 3 s -> timer starts again, trade kept")
        tid, qty = past_stop()
        ticks()
        se._positions[tid].past_stop_since -= wait - 0.5
        T.set_depth("ALPHA", 100, 100, 99.0)
        ticks()
        check("timer cleared", se._positions[tid].past_stop_since, None)
        T.set_depth("ALPHA", 100, 100, 95.0)
        ticks()
        check("bracket untouched", (held(), len(live("S") + live("T"))), (qty, 2))

        section("Stop loss fills normally inside 3 s -> no extra order")
        tid, _ = past_stop()
        ticks()
        B.fill(live("S")[0]["id"], 95.0)
        ticks()
        t = repo.get_trade(tid)
        check("closed by the stop order", (t["exit_reason"], t["exit_price"]), ("SL", 95.0))
        check("no market order, flat", (len(B.legs("MARKET")), held()), (0, 0))

        se.SL_BACKUP_SEC = 0.0
        section("Orderbook unreadable -> the stop may have sold, so nothing is sent")
        tid, qty = past_stop()
        B.book_down = True
        ticks(3)
        check("no cancel, no market order", (B.cancelled, B.legs("MARKET")), ([], []))
        B.fill(live("S")[0]["id"], 95.0)
        B.book_down = False
        ticks()
        check("closed by the stop, sold once",
              (repo.get_trade(tid)["exit_reason"], held(), B.legs("MARKET")), ("SL", 0, []))

        section("Stop loss sells while the backup is cancelling it -> sold once")
        tid, qty = past_stop()
        stop, cancel = live("S")[0]["id"], B.cancel_order
        def sells_first(order_id):
            if order_id == stop and B.book[stop]["status"] == S.ORDER_STATUS_PENDING:
                B.fill(stop, 95.0)
            return cancel(order_id)
        fs.cancel_order = sells_first
        ticks()
        check("closed, flat, no market order",
              (repo.get_trade(tid)["is_open"], held(), B.legs("MARKET")), (False, 0, []))

        section("Stop loss sold 100 before the backup -> only the rest is sold")
        tid, qty = past_stop()
        B.trade(live("S")[0]["id"], 100, 97.0)
        ticks()
        check("rest only", [o["qty"] for o in B.legs("MARKET")], [qty - 100])
        check("flat", held(), 0)

        section("Backup exit rejected -> stays open, retried until confirmed")
        tid, qty = past_stop()
        B.market_mode = "reject"
        ticks()
        check("open, alert shown", (held(), any("EXIT NOT CONFIRMED" in a for a in se.get_alerts())),
              (qty, True))
        ticks(4)
        B.market_mode = "fill"
        ticks()
        t = repo.get_trade(tid)
        check("closed and flat", (t["exit_reason"], held(), live("S") + live("T")), ("SL", 0, []))

        section("Backup market order rests unfilled -> cancelled and sent again")
        tid, qty = past_stop()
        B.market_mode = "rest"
        ticks()
        check("one order out, not doubled", len(B.legs("MARKET")), 1)
        stuck, se.EXIT_STUCK_SEC = se.EXIT_STUCK_SEC, -1.0
        ticks()
        se.EXIT_STUCK_SEC = stuck
        B.market_mode = "fill"
        ticks(2)
        check("closed, flat, one resend",
              (repo.get_trade(tid)["is_open"], held(), len(B.legs("MARKET"))), (False, 0, 2))

        section("Restart with price already past the stop -> still backed up")
        tid, _ = past_stop()
        restart()
        ticks()
        check("closed and flat", (repo.get_trade(tid)["exit_reason"], held()), ("SL", 0))
    finally:
        se.SL_BACKUP_SEC = wait


def test_both_legs_fill():
    section("Both legs execute and the flatten is rejected at first -> ends flat")
    fresh()
    tid = enter_filled()
    B.fill(live("T")[0]["id"], 102.0)
    B.fill(live("S")[0]["id"], 98.0)
    B.market_mode = "reject"
    se._tick()
    check("trade closed but short at broker", (repo.get_trade(tid)["is_open"], held() < 0), (False, True))
    T.arm_entry("BETA", "BUY", 100.0, 100.0)
    ticks()
    check("entries blocked", len(B.legs("LIMIT", "entry")), 1)
    T.disarm("BETA", 100.0)
    B.market_mode = "fill"
    ticks()
    check("flat", held(), 0)
    check("nothing unsettled", se._has_unsettled_orders(), False)


def test_closed_by_hand():
    section("User already closed it in the FYERS app -> no reverse position")
    fresh()
    tid = enter_filled()
    B.shares["ALPHA"] = 0
    se.square_off_all_open_trades("SESSION")
    t = repo.get_trade(tid)
    check("no market order sent", len(B.legs("MARKET")), 0)
    check("closed as reconciled", (t["is_open"], t["exit_status"]), (False, "RECONCILED"))


# ---------------------------------------------------------------- restart / stop
def restart() -> None:
    se._pending_leg_cancels.clear()
    se.reset_session_state()
    om._misses.clear()


def test_restart():
    section("Restart while the exit is failing -> continues")
    fresh()
    tid = enter_filled()
    B.market_mode = "reject"
    se.square_off_all_open_trades("EOD")
    restart()
    B.market_mode = "fill"
    check("resumed", se.resume_unfinished_exit(), True)
    check("flat and closed", (held(), repo.get_trade(tid)["is_open"]), (0, False))

    section("Restart right after a partial fill -> protected")
    fresh()
    tid, entry = enter()
    B.trade(entry["id"], 40, 100.0)
    B.book[entry["id"]]["status"] = S.ORDER_STATUS_CANCELLED
    restart()
    ticks()
    check("SL for 40", [o["qty"] for o in live("S")], [40])

    section("Restart with a normal bracket -> no duplicate legs")
    fresh()
    tid = enter_filled()
    restart()
    ticks(2)
    check("one SL, one target", (len(live("S")), len(live("T"))), (1, 1))


def wait_for(cond, seconds=15) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def test_stop_button(app):
    section("Stop button with a rejected exit -> stays connected, retries, then stops")
    fresh()
    logouts = []
    fs.reset_session_state = lambda: logouts.append(1)
    tid = enter_filled()
    B.market_mode = "reject"
    client = app.test_client()
    body = client.post("/api/strategy/stop").get_json()
    check("reports closing", (body["closing"], body["is_running"]), (True, True))
    check("warning in body", bool(body["alerts"]), True)
    check("not logged out", logouts, [])
    check("start refused", client.post("/api/strategy/start", json={}).status_code, 400)
    check("open trade cannot be deleted",
          client.delete(f"/api/logs/orders/{tid}").status_code, 400)
    B.market_mode = "fill"
    check("engine finishes by itself", wait_for(lambda: not se.is_closing()), True)
    check("flat, closed, logged out",
          (held(), repo.get_trade(tid)["is_open"], logouts), (0, False, [1]))
    check("not running", repo.get_strategy_settings()["is_running"], False)
    detail = client.get(f"/api/logs/orders/{tid}").get_json()
    check("orders listed on trade", len(detail["broker_orders"]) >= 4, True)

    section("Stop during a partial fill")
    fresh()
    tid, entry = enter()
    B.trade(entry["id"], 40, 100.0)
    check("stops cleanly", se.stop()[0], True)
    check("flat and closed", (held(), repo.get_trade(tid)["is_open"]), (0, False))


def make_yesterday() -> None:
    """Age everything in the database by one day, as if the night has passed."""
    with T.database.get_connection() as c:
        c.execute("UPDATE trades SET entry_time = datetime(entry_time, '-1 day'), "
                  "exit_time = datetime(exit_time, '-1 day')")
        for table in ("broker_orders", "pending_flattens"):
            c.execute(f"UPDATE {table} SET created_at = datetime(created_at, '-1 day')")
        c.commit()


def test_next_day():
    section("Next day: nothing left from yesterday blocks or sends orders")
    fresh()
    enter_filled()
    B.fill(live("T")[0]["id"], 102.0)
    B.fill(live("S")[0]["id"], 98.0)
    B.market_mode = "reject"
    se._tick()  # leaves an unfinished cleanup order
    check("stock locked today", repo.has_symbol_traded_today("ALPHA"), True)
    check("entries blocked today", se._has_unsettled_orders(), True)
    make_yesterday()
    restart()
    B.market_mode = "fill"
    sent = len(B.placed)
    ticks(2)
    check("no order sent for yesterday", len(B.placed), sent)
    check("entries free", se._has_unsettled_orders(), False)
    check("stock free, count reset",
          (repo.has_symbol_traded_today("ALPHA"), repo.count_trades_today()), (False, 0))
    tid, _ = enter()
    check("same stock trades again", repo.get_trade(tid)["is_open"], True)

    section("Next day: an exit that never confirmed yesterday")
    fresh()
    tid = enter_filled()
    B.market_mode = "reject"
    se.stop()
    check("closing overnight", se.is_closing(), True)
    with se._tick_lock:
        make_yesterday()
        repo.finalize_stale_open_trades()  # the 09:00 job
        sent = len(B.placed)
    check("closing ends by itself", wait_for(lambda: not se.is_closing()), True)
    check("no order sent for yesterday", len(B.placed), sent)
    check("can start again", se.start()[0], True)
    se.stop()


def test_reconcile():
    section("Reconciliation")
    fresh()
    tid = enter_filled()
    row = om.latest(tid, "SL")
    om._update(row["client_key"], status="CANCELLED")  # our record is wrong
    B.fill(row["order_id"], 97.9)
    report = om.reconcile()
    check("wrong record corrected", om.get(row["client_key"])["status"], "FILLED")
    check("flagged as late correction", report["corrections"][0]["was_final"], True)
    B.book["X1"] = {**B.book[row["order_id"]], "id": "X1", "order_tag": "261225T999ENTRY1"}
    check("untracked order reported", len(om.reconcile()["untracked"]), 1)


def test_quotes_only_when_stale():
    section("REST quotes only for symbols the WebSocket went quiet on")
    fresh()
    ages = {"ALPHA": 5.0, "BETA": 5.0, "GAMMA": 20.0}
    original = T.fyers_market_ws.get_ltp_with_age
    T.fyers_market_ws.get_ltp_with_age = lambda n: (100.0, ages[n])
    check("only the quiet one", fs._names_with_stale_ltp(list(ages)), ["GAMMA"])
    enter()
    check("open trade kept fresher", fs._names_with_stale_ltp(list(ages)), ["ALPHA", "GAMMA"])
    T.fyers_market_ws.get_ltp_with_age = original


def test_real_adapter():
    """The FYERS calls themselves, through the real SDK with a fake HTTP layer."""
    section("FYERS adapter: tags, lost replies, timeouts, price change, positions")
    import json

    import FyresIntegration as fyi
    from fyers_apiv3 import fyersModel

    model = fyersModel.FyersModel(client_id="X", token="t", is_async=False, log_path=str(T.TMP_DIR))
    fyi._apply_http_timeout(model)
    calls, reply = [], {}

    class Reply:
        status_code = 200

        def json(self):
            return reply["body"]

        def raise_for_status(self):
            pass

    session = model.service.session

    def send(prepared, **kw):
        calls.append((prepared.method, prepared.url, prepared.body, kw.get("timeout")))
        if reply["body"] is None:
            raise TimeoutError("read timed out")
        return Reply()

    session.send = send
    saved, fyi.fyers = fyi.fyers, model
    try:
        reply["body"] = None
        meta = fyi.place_order_with_meta("NSE:ACC-EQ", 5, 1, 1, 100.0, 0, "261225T1ENTRY1")
        check("timeout is 'no reply', not a rejection", om._no_reply(meta["response"]), True)
        check("request has a timeout", calls[-1][3], fyi.HTTP_TIMEOUT_SEC)
        check("key sent as tag", json.loads(calls[-1][2])["orderTag"], "261225T1ENTRY1")

        reply["body"] = {"s": "error", "code": -99, "message": "margin shortfall"}
        meta = fyi.place_order_with_meta("NSE:ACC-EQ", 5, 2, 1, 0)
        check("real rejection is a rejection", om._no_reply(meta["response"]), False)

        reply["body"] = {"s": "ok", "id": "1"}
        REAL["place_sl_market_order"]("ACC", -1, 5, 98.02, "261225T1SL1")
        sent = json.loads(calls[-1][2])
        check("stop loss is type 3, trigger only",
              (sent["type"], sent["side"], sent["stopPrice"], sent["limitPrice"], sent["orderTag"]),
              (3, -1, 98.0, 0, "261225T1SL1"))
        fyi.modify_order_price_with_meta("1", 100.1)
        check("modify is PATCH", calls[-1][0], "PATCH")
        check("modify sends price only", json.loads(calls[-1][2]),
              {"id": "1", "type": 1, "limitPrice": 100.1})

        reply["body"] = {"s": "ok", "orderBook": [
            {"id": "9", "status": 6, "qty": 100, "filledQty": 40, "remainingQuantity": 60,
             "tradedPrice": 100.05, "orderTag": "1:261225T1ENTRY1", "symbol": "NSE:ACC-EQ"}]}
        row = REAL["fetch_order_book"]()["orders"][0]
        check("tag prefix removed", row["order_tag"], "261225T1ENTRY1")
        check("partial read", (row["filled_qty"], row["remaining_qty"]), (40.0, 60.0))

        reply["body"] = {"s": "ok", "netPositions": [
            {"symbol": "NSE:ACC-EQ", "productType": "CNC", "netQty": 7, "buyQty": 7},
            {"symbol": "NSE:ACC-EQ", "productType": "INTRADAY", "netQty": -40, "sellQty": 40}]}
        pos = REAL["fetch_net_position"]("ACC")
        check("intraday position only", (pos["net"], pos["sell_qty"]), (-40.0, 40.0))

        rows = [{"id": 1, "title": "Total Balance", "equityAmount": 1000.0},
                {"id": 2, "title": "Utilized Amount", "equityAmount": 400.0},
                {"id": 10, "title": "Available Balance", "equityAmount": 590.0}]
        reply["body"] = {"s": "ok", "fund_limit": rows}
        check("sizes on Available Balance", REAL["fetch_balance"]()[0], 590.0)
        reply["body"] = {"s": "ok", "fund_limit": rows[:2]}
        check("else total minus used", REAL["fetch_balance"]()[0], 600.0)
        reply["body"] = {"s": "ok", "fund_limit": rows[:1]}
        check("never total alone", REAL["fetch_balance"]()[0], None)
    finally:
        fyi.fyers = saved

    from app import fyers_order_ws as ows

    ows.activity.clear()
    ows._on_message(None, "pong")
    check("ping reply does not wake the engine", ows.activity.is_set(), False)
    ows._on_message(None, '{"s":"ok","orders":{"id":"1"}}')
    check("order update wakes the engine", ows.activity.is_set(), True)


REAL = {n: getattr(fs, n) for n in ("fetch_order_book", "fetch_net_position", "fetch_balance",
                                      "place_sl_market_order")}


def main() -> int:
    T.install_broker()
    app = T.create_app()
    with app.app_context():
        T.assert_isolated_db()
        T.seed()
        for name, fn in list(globals().items()):
            if name.startswith("test_") and callable(fn):
                fn(app) if name == "test_stop_button" else fn()
    print("=" * 60)
    if T.FAILED:
        print(f"FAILED {len(T.FAILED)}: {T.FAILED}")
        return 1
    print(f"ALL {len(T.PASSED)} CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
