"""
Two trades at once: a partly filled first entry leaves money free, and a second stock
may use it. Offline, temporary database.

    .venv\\Scripts\\python.exe tests/test_two_trades.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_index_exit as X  # noqa: E402

R, T, repo, se = X.R, X.T, X.repo, X.se
check, section, S = T.check, T.section, R.S
se.FUNDS_SETTLE_SEC = 0.0


def start(balance: float = 10_000.0) -> None:
    R.fresh()
    T.clear_indexes()
    R.B.balance = balance
    settings = repo.get_strategy_settings()
    repo.update_strategy_config(
        settings["start_time"], settings["stop_time"], 10, "Asia/Kolkata",
        vwap_enabled=False, leverage_multiplier=1,
    )


def offer(name: str, side: str = "BUY", price: float = 100.0) -> dict | None:
    """A perfect signal on one stock for one tick; the entry order if one was sent."""
    before = len(R.B.legs("LIMIT", "entry"))
    T.scanner_bias(side)
    T.arm_entry(name, side, price, price)
    se._tick()
    T.disarm(name, price)
    sent = R.B.legs("LIMIT", "entry")
    return sent[-1] if len(sent) > before else None


def partial(name="ALPHA", side="BUY", qty=40, balance_left=6_000.0) -> int:
    """First trade: only qty shares fill, FYERS cancels the rest."""
    entry = offer(name, side)
    R.B.trade(entry["id"], qty, 100.0)
    R.B.book[entry["id"]]["status"] = S.ORDER_STATUS_CANCELLED
    R.B.balance = balance_left
    se._tick()
    return trade_of(name)["id"]


def filled(name: str, side="BUY", price=100.0) -> int:
    entry = offer(name, side, price)
    R.B.fill(entry["id"], price)
    se._tick()
    return trade_of(name)["id"]


def trade_of(name: str) -> dict:
    return next(t for t in repo.list_open_trades_today() if t["symbol_name"] == name)


def open_names() -> list[str]:
    return [t["symbol_name"] for t in repo.list_open_trades_today()]


def held(name: str) -> int:
    return int(R.B.shares.get(name, 0))


def legs(name: str) -> list[tuple]:
    return sorted(
        (o["order_type"], o["qty"]) for o in R.B.book.values()
        if o.get("symbol") == name and o["status"] == S.ORDER_STATUS_PENDING
    )


def live_leg(name: str, kind: str) -> str:
    return next(i for i, o in R.B.book.items() if o.get("symbol") == name
                and o["order_type"] == kind and o["status"] == S.ORDER_STATUS_PENDING)


def test_second_trade_uses_free_money():
    section("40 of 99 fill -> second stock bought with the free 6,000")
    start()
    partial()
    check("first protected for 40", legs("ALPHA"), [("LIMIT", 40.0), ("SL-M", 40.0)])
    second = offer("BETA", price=200.0)
    check("second sized on free balance", second["qty"], int(6_000 // 200.05))
    R.B.fill(second["id"], 200.0)
    se._tick()
    check("both open", open_names(), ["ALPHA", "BETA"])
    check("second has its own legs", legs("BETA"), [("LIMIT", 29.0), ("SL-M", 29.0)])
    check("counts as two trades", repo.count_trades_today(), 2)
    check("never a third", offer("GAMMA"), None)

    R.B.fill(live_leg("BETA", "LIMIT"), 204.0)
    se._tick()
    check("second closes on target alone", (open_names(), held("BETA")), (["ALPHA"], 0))
    check("first untouched", (legs("ALPHA"), held("ALPHA")),
          ([("LIMIT", 40.0), ("SL-M", 40.0)], 40))
    R.B.fill(live_leg("ALPHA", "SL-M"), 98.0)
    se._tick()
    check("first closes on stop loss alone", (open_names(), held("ALPHA")), ([], 0))


def test_no_second_after_full_fill():
    section("Fully filled entry -> no second trade")
    start()
    filled("ALPHA")
    check("no second", offer("BETA"), None)
    check("screen says no", se.get_engine_status()["can_take_more_trades"], False)


def test_new_trade_when_one_closes():
    section("First closes while second is open -> a new trade may start")
    start()
    partial()
    filled("BETA")
    R.B.fill(live_leg("ALPHA", "LIMIT"), 102.0)
    se._tick()
    check("only second left", open_names(), ["BETA"])
    R.B.balance = 4_000.0
    third = offer("GAMMA")
    check("new trade on the free balance", third and third["qty"], int(4_000 // 100.05))
    check("two open again", open_names(), ["BETA", "GAMMA"])
    R.B.fill(third["id"], 100.0)
    se._tick()
    R.B.fill(live_leg("BETA", "LIMIT"), 102.0)
    se._tick()
    check("and again when the next closes", offer("DELTA") is not None, True)


def test_opposite_directions():
    section("First BUY, second SELL")
    start()
    partial()
    filled("BETA", "SELL")
    check("long and short", (held("ALPHA"), held("BETA") < 0), (40, True))
    se.square_off_all_open_trades("EOD")
    check("both closed at stop time", (open_names(), held("ALPHA"), held("BETA")), ([], 0, 0))


def test_waits_until_first_is_safe():
    section("No second trade until the first is settled and protected")
    start()
    entry = offer("ALPHA")
    check("first still pending", offer("BETA"), None)
    R.B.trade(entry["id"], 40, 100.0)
    R.B.cancel_ok = False
    R.ticks()
    check("cancel not confirmed", offer("BETA"), None)
    R.B.cancel_ok = True
    R.ticks()
    check("confirmed -> allowed", offer("BETA") is not None, True)

    start()
    R.B.reject_sl = True
    partial()
    R.B.reject_sl = False
    check("first has no stop loss at FYERS -> no second", offer("BETA"), None)


def test_funds():
    section("Free money cannot buy one share -> nothing sent")
    start()
    partial(balance_left=90.0)
    check("skipped", offer("BETA"), None)
    R.B.balance = None
    check("balance unknown -> skipped", offer("BETA"), None)
    R.B.balance = 6_000.0
    check("same stock never twice", offer("ALPHA"), None)
    check("money back -> allowed", offer("BETA") is not None, True)

    section("Wait for FYERS to update the balance")
    start()
    se.FUNDS_SETTLE_SEC = 60.0
    partial()
    check("too soon", offer("BETA"), None)
    se.FUNDS_SETTLE_SEC = 0.0
    check("after the wait", offer("BETA") is not None, True)

    section("Daily maximum still applies")
    start()
    settings = repo.get_strategy_settings()
    repo.update_strategy_config(settings["start_time"], settings["stop_time"], 1,
                                "Asia/Kolkata", vwap_enabled=False, leverage_multiplier=1)
    partial()
    check("max 1 trade -> no second", offer("BETA"), None)


def test_second_partial():
    section("Second entry also fills partly -> protected, no third")
    start()
    partial()
    entry = offer("BETA")
    R.B.trade(entry["id"], 10, 100.0)
    R.B.book[entry["id"]]["status"] = S.ORDER_STATUS_CANCELLED
    se._tick()
    check("protected for 10", legs("BETA"), [("LIMIT", 10.0), ("SL-M", 10.0)])
    check("no third", offer("GAMMA"), None)

    section("Second rejected or unfilled -> first unaffected, slot free again")
    start()
    partial()
    entry = offer("BETA")
    R.B.book[entry["id"]]["status"] = S.ORDER_STATUS_REJECTED
    se._tick()
    check("only the first", open_names(), ["ALPHA"])
    check("another may be tried", offer("GAMMA") is not None, True)


def test_first_watched_while_second_fills():
    section("First hits its stop while the second entry is being chased")
    start()
    partial()
    entry = offer("BETA")
    R.B.trade(entry["id"], 10, 100.0)
    gap, se.OTHER_TRADES_CHECK_SEC = se.OTHER_TRADES_CHECK_SEC, 0.0
    sl, tgt = live_leg("ALPHA", "SL-M"), live_leg("ALPHA", "LIMIT")
    original = R.B.fetch_order_states
    seen = []

    def states(ids):
        seen.append(1)
        if len(seen) == 2:
            R.B.fill(sl, 98.0)
        return original(ids)

    T.fyers_service.fetch_order_states = states
    se._monitor_safely(se._positions[trade_of("BETA")["id"]])
    T.fyers_service.fetch_order_states = original
    se.OTHER_TRADES_CHECK_SEC = gap
    check("first closed during the chase", open_names(), ["BETA"])
    check("its target was cancelled", R.B.book[tgt]["status"], S.ORDER_STATUS_CANCELLED)
    check("second protected for 10", legs("BETA"), [("LIMIT", 10.0), ("SL-M", 10.0)])


def test_stuck_exit_does_not_hold_the_other():
    section("One exit rejected at stop time -> the other still closes")
    start()
    first = partial()
    filled("BETA")
    place = R.B.place_market_order

    def reject_alpha(symbol_name, side, quantity=1, order_tag=""):
        R.B.market_mode = "reject" if symbol_name == "ALPHA" else "fill"
        return place(symbol_name, side, quantity, order_tag)

    T.fyers_service.place_market_order = reject_alpha
    ok, problem = se.stop(exit_reason="EOD")
    check("stop reports the stuck one", (ok, "ALPHA" in problem, "BETA" in problem),
          (False, True, False))
    check("other closed", (open_names(), held("BETA")), (["ALPHA"], 0))
    T.fyers_service.place_market_order = place
    R.B.market_mode = "fill"
    check("finishes by itself", R.wait_for(lambda: not se.is_closing()), True)
    check("flat", (held("ALPHA"), repo.get_trade(first)["exit_reason"]), (0, "EOD"))


def test_error_in_one_trade():
    section("A crash while watching one trade does not blind the other")
    start()
    partial()
    filled("BETA")
    original = se._monitor_position

    def broken(pos, states=None):
        if pos.symbol_name == "ALPHA":
            raise RuntimeError("boom")
        return original(pos, states)

    R.B.fill(live_leg("BETA", "LIMIT"), 102.0)
    se._monitor_position = broken
    se._tick()
    se._monitor_position = original
    check("second still closed", open_names(), ["ALPHA"])


def test_restart():
    section("Restart with two open trades")
    start()
    partial()
    filled("BETA")
    before = (legs("ALPHA"), legs("BETA"))
    R.restart()
    R.ticks(2)
    check("both restored, no duplicate orders",
          (open_names(), (legs("ALPHA"), legs("BETA"))), (["ALPHA", "BETA"], before))
    check("still no third", offer("GAMMA"), None)
    R.B.fill(live_leg("ALPHA", "LIMIT"), 102.0)
    se._tick()
    check("free slot remembered after restart", offer("GAMMA") is not None, True)

    section("Restart while one exit was under way, the other healthy")
    start()
    first = partial()
    filled("BETA")
    R.B.market_mode = "reject"
    se._exit_trade(se._positions[first], "INDEX_EXIT")
    R.restart()
    R.B.market_mode = "fill"
    check("resumed", se.resume_unfinished_exit(), True)
    check("only the unfinished one closed", (open_names(), held("ALPHA")), (["BETA"], 0))
    check("other keeps its stop loss and target", len(legs("BETA")), 2)


def test_index_exit_closes_the_right_side():
    section("Index exit red -> closes the BUY, keeps the SELL")
    X.setup()
    entry_trade = X.try_entry("BUY")
    entry = R.B.legs("LIMIT", "entry")[-1]
    R.B.trade(entry["id"], 40, 100.0)
    R.B.book[entry["id"]]["status"] = S.ORDER_STATUS_CANCELLED
    se._tick()
    for row in repo.list_index_scanner_symbols():
        repo.delete_index_scanner_symbol(row["id"])  # let a SELL through
    short = next(X._unused)
    filled(short, "SELL")
    X.both_red()
    se._tick()
    check("BUY closed by index", repo.get_trade(entry_trade["id"])["exit_reason"], "INDEX_EXIT")
    check("SELL kept", open_names(), [short])


def test_one_orderbook_read():
    section("Two trades cost one orderbook read per tick, not two")
    start()
    partial()
    filled("BETA")
    calls = []
    original = R.B.fetch_order_states
    T.fyers_service.fetch_order_states = lambda ids: calls.append(1) or original(ids)
    se._last_reconcile = se.time.monotonic()
    se._tick()
    T.fyers_service.fetch_order_states = original
    check("reads", len(calls), 1)


def test_screens(app):
    section("Screens with two trades")
    start()
    partial()
    filled("BETA")
    c = app.test_client()
    status = c.get("/api/strategy").get_json()
    check("both in status", [p["symbol_name"] for p in status["open_positions"]], ["ALPHA", "BETA"])
    book = c.get("/api/symbols/market-book").get_json()
    check("market book names both", book["open_position_symbol"], "ALPHA, BETA")
    alerts = se.get_alerts(engine_alive=False)
    check("both warned when engine is off", len([a for a in alerts if "not being monitored" in a]), 2)


def main() -> int:
    T.install_broker()
    app = T.create_app()
    with app.app_context():
        T.assert_isolated_db()
        T.WATCH_SYMBOLS = list(T.WATCH_SYMBOLS) + X.STOCKS
        T.seed()
        T.install_index_fakes()
        for name, fn in list(globals().items()):
            if name.startswith("test_") and callable(fn):
                fn(app) if name == "test_screens" else fn()
    print("=" * 60)
    if T.FAILED:
        print(f"FAILED {len(T.FAILED)}: {T.FAILED}")
        return 1
    print(f"ALL {len(T.PASSED)} CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
