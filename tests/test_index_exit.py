"""
Index exit filter tests: closing a trade on index candles and the two locks that stop
entry / exit / entry / exit. Offline, fake clock, temporary database.

    .venv\\Scripts\\python.exe tests/test_index_exit.py
"""

from __future__ import annotations

import sqlite3
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_order_recovery as R  # noqa: E402

T, repo, se, iss = R.T, R.repo, R.se, R.T.iss
check, section = T.check, T.section
NIFTY, IT = "NSE:NIFTY50-INDEX", "NSE:NIFTYIT-INDEX"
STOCKS = [f"EXIT{c}" for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"]
_unused = iter(STOCKS)


def at(hh: int, mm: int, ss: int = 5) -> None:
    """Move the clock; a few seconds past the minute, like a real tick."""
    T.INDEX_NOW = T.ist(hh, mm) + timedelta(seconds=ss)


def show(symbol: str, minutes: int, hh: int, mm: int, colour: str) -> None:
    """Publish the candle that STARTS at hh:mm."""
    close = {"green": 101, "red": 99, "doji": 100}[colour]
    T.INDEX_CANDLES.setdefault((symbol, str(minutes)), []).append(
        T.candle(T.ist(hh, mm), 100, close)
    )
    iss.clear_cache()


def setup(entry_colour: str = "green", exits=((NIFTY, 1), (IT, 3))) -> None:
    """Entry filter 5m + 15m in one colour at 14:37, exit filter on its own indexes."""
    R.fresh()
    T.clear_indexes()
    at(14, 37)
    for sym, minutes in ((NIFTY, 5), (IT, 15)):
        T.add_index(sym, f"{minutes}m")
    for sym, minutes in exits:
        repo.create_index_scanner_symbol(sym, iss.display_name_for(sym), f"{minutes}m", "exit")
    show(NIFTY, 5, 14, 30, entry_colour)
    show(IT, 15, 14, 15, entry_colour)


def try_entry(side: str) -> dict | None:
    """Offer a fresh stock with a perfect signal; return the trade if one opened."""
    name = next(_unused)
    T.scanner_bias(side)
    T.arm_entry(name, side, 100.0, 100.0)
    se._tick()
    T.disarm(name, 100.0)
    trade = repo.get_open_trade()
    return trade if trade and trade["symbol_name"] == name else None


def open_trade(side: str) -> dict:
    trade = try_entry(side)
    R.B.fill(R.B.legs("LIMIT", "entry")[-1]["id"], 100.0)
    se._tick()
    return repo.get_trade(trade["id"])


def shares(trade: dict) -> int:
    return R.B.shares.get(trade["symbol_name"], 0)


def is_open(trade: dict) -> bool:
    return repo.get_trade(trade["id"])["is_open"]


def test_user_example():
    for side, with_, against in (("BUY", "green", "red"), ("SELL", "red", "green")):
        section(f"{side}: 5m + 15m stay {with_}, 1m and 3m turn {against} -> exit, no re-entry")
        setup(with_)
        trade = open_trade(side)
        check("entered on 5m + 15m", (trade["is_open"], trade["entry_status"]), (True, "FILLED"))

        at(14, 38)
        show(NIFTY, 1, 14, 37, against)
        show(IT, 3, 14, 33, against)  # 14:33-14:36 closed before the entry
        se._tick()
        check("14:38 only 1m turned after entry -> hold", is_open(trade), True)

        at(14, 39)
        show(NIFTY, 1, 14, 38, against)
        show(IT, 3, 14, 36, against)
        se._tick()
        done = repo.get_trade(trade["id"])
        check("14:39 both turned -> closed", (done["is_open"], done["exit_reason"]),
              (False, "INDEX_EXIT"))
        check("flat at broker", shares(trade), 0)
        check("no order left live", R.live("S") + R.live("T"), [])
        check("exit candles saved",
              [(r["time_frame"], r["candle_start"], r["status"])
               for r in done["index_exit_gate"]["symbols"]],
              [("1m", "14:38", against), ("3m", "14:36", against)])

        # Exit indexes turn back, so only the used-candle lock can block now.
        at(14, 39, 30)
        T.INDEX_CANDLES[(NIFTY, "1")] = []
        show(NIFTY, 1, 14, 38, with_)
        check("same entry candles -> no new trade", try_entry(side), None)
        allowed, info = iss.get_entry_permission()
        check("page shows the lock", (allowed, "Locked after the index exit at 14:39" in info["reason"]),
              (None, True))
        R.restart()
        check("still locked after a restart", try_entry(side), None)

        at(14, 40)
        show(NIFTY, 1, 14, 39, with_)
        check("14:40 new 5m candle not published -> wait", try_entry(side), None)
        show(NIFTY, 5, 14, 35, with_)
        check("14:40 new 5m candle -> entries open again", try_entry(side) is not None, True)


def test_not_together():
    section("1m turns back before 3m turns -> hold")
    setup()
    trade = open_trade("BUY")
    at(14, 39)
    show(NIFTY, 1, 14, 38, "green")
    show(IT, 3, 14, 36, "red")
    se._tick()
    check("mixed -> hold", is_open(trade), True)

    section("Doji, unpublished or wrong-way candles -> hold")
    at(14, 42)
    show(NIFTY, 1, 14, 41, "red")
    show(IT, 3, 14, 39, "doji")
    se._tick()
    check("doji -> hold", is_open(trade), True)
    at(14, 45)
    show(NIFTY, 1, 14, 44, "red")  # 3m 14:42-14:45 not published yet
    se._tick()
    check("unpublished -> hold", is_open(trade), True)
    at(14, 48)
    show(NIFTY, 1, 14, 47, "green")
    show(IT, 3, 14, 45, "green")
    se._tick()
    check("all green does not close a BUY", is_open(trade), True)
    check("target and stop loss still live", (len(R.live("S")), len(R.live("T"))), (1, 1))


def test_old_candles():
    section("Exit candles already red at entry time do not close the trade")
    setup()
    trade = open_trade("BUY")
    show(NIFTY, 1, 14, 36, "red")
    show(IT, 3, 14, 33, "red")
    se._tick()
    check("hold", is_open(trade), True)
    R.restart()
    se._tick()
    check("hold after restart too", is_open(trade), True)


def test_blocks_entry_against_exit():
    section("New entry blocked while all exit indexes are against it")
    setup()
    show(NIFTY, 1, 14, 36, "red")
    show(IT, 3, 14, 33, "red")
    check("BUY blocked", try_entry("BUY"), None)
    logs = [r["description"] for r in repo.list_app_logs()[:10]]
    check("reason logged", any("All exit indexes are red, against a BUY" in d for d in logs), True)
    T.INDEX_CANDLES[(NIFTY, "1")] = []
    show(NIFTY, 1, 14, 36, "green")
    check("mixed exit colours -> BUY allowed", try_entry("BUY") is not None, True)


def test_target_or_sl_does_not_lock():
    for leg, price, reason in (("T", 102.0, "TARGET"), ("S", 98.0, "SL")):
        section(f"{reason} exit does not lock the candles")
        setup()
        trade = open_trade("BUY")
        R.B.fill(R.live(leg)[0]["id"], price)
        se._tick()
        check("closed", repo.get_trade(trade["id"])["exit_reason"], reason)
        check("next stock may enter on the same candles", try_entry("BUY") is not None, True)


def both_red():
    at(14, 39)
    show(NIFTY, 1, 14, 38, "red")
    show(IT, 3, 14, 36, "red")


def test_target_fills_during_index_exit():
    section("Target fills while the index exit is cancelling it -> sold once")
    setup()
    trade = open_trade("BUY")
    target = R.live("T")[0]["id"]
    cancel = R.B.cancel_order

    def fill_instead(order_id):
        if order_id == target and R.B.book[target]["status"] == R.S.ORDER_STATUS_PENDING:
            R.B.fill(target, 102.0)
        return cancel(order_id)

    T.fyers_service.cancel_order = fill_instead
    both_red()
    se._tick()
    done = repo.get_trade(trade["id"])
    check("recorded as target", (done["exit_reason"], done["exit_price"]), ("TARGET", 102.0))
    check("no extra sell, flat", (R.B.legs("MARKET"), shares(trade)), ([], 0))


def test_rejected_index_exit():
    section("Index exit rejected -> stays open, retried even if colours change")
    setup()
    trade = open_trade("BUY")
    R.B.market_mode = "reject"
    both_red()
    se._tick()
    check("still open", is_open(trade), True)
    at(14, 40)
    show(NIFTY, 1, 14, 39, "green")
    R.B.market_mode = "fill"
    R.ticks()
    done = repo.get_trade(trade["id"])
    check("closed and flat", (done["exit_reason"], shares(trade)), ("INDEX_EXIT", 0))


def test_no_exit_indexes():
    section("No exit indexes -> old behaviour")
    setup(exits=())
    trade = open_trade("BUY")
    at(14, 45)
    se._tick()
    check("hold", is_open(trade), True)
    check("filter reported off", iss.get_exit_bias()[1]["skipped"], True)


def test_entry_filter_off():
    section("Exit filter works without entry indexes")
    setup()
    for row in repo.list_index_scanner_symbols():
        repo.delete_index_scanner_symbol(row["id"])
    trade = open_trade("BUY")
    both_red()
    se._tick()
    check("closed by index", repo.get_trade(trade["id"])["exit_reason"], "INDEX_EXIT")
    check("BUY blocked while exit indexes are red", try_entry("BUY"), None)


def test_next_day_unlocks():
    section("Lock is gone the next day")
    setup()
    open_trade("BUY")
    both_red()
    se._tick()
    check("locked today", repo.last_index_exit_at() is not None, True)
    R.make_yesterday()
    check("free tomorrow", repo.last_index_exit_at(), None)


def test_api(app):
    section("API keeps the two lists apart")
    R.fresh()
    T.clear_indexes()
    at(14, 37)
    c, url = app.test_client(), "/api/index-scanner"
    entry = c.post(url, json={"symbol_name": "NIFTY50", "time_frame": "5m"})
    exit_ = c.post(url, json={"symbol_name": "NIFTY50", "time_frame": "5m", "purpose": "exit"})
    check("same index in both", (entry.status_code, exit_.status_code), (201, 201))
    dup = c.post(url, json={"symbol_name": "NIFTY50", "time_frame": "5m", "purpose": "exit"})
    check("duplicate refused", dup.status_code, 400)
    daily = c.post(url, json={"symbol_name": "NIFTY50", "time_frame": "1d", "purpose": "exit"})
    check("1d exit refused", daily.status_code, 400)
    bad = c.post(url, json={"symbol_name": "NIFTY50", "time_frame": "3m", "purpose": "x"})
    check("unknown filter refused", bad.status_code, 400)
    rid = exit_.get_json()["id"]
    put = c.put(f"{url}/{rid}", json={"symbol_name": "NIFTYIT", "time_frame": "3m"}).get_json()
    check("edit stays in exit list", (put["purpose"], put["time_frame"]), ("exit", "3m"))
    show(NIFTY, 5, 14, 30, "green")
    show(IT, 3, 14, 33, "red")
    status = c.get(f"{url}/status").get_json()
    check("status: entry list", [r["time_frame"] for r in status["symbols"]], ["5m"])
    check("status: exit list and side",
          ([r["time_frame"] for r in status["exit"]["symbols"]], status["exit"]["closes_side"]),
          (["3m"], "BUY"))
    check("status: BUY shown as blocked", status["allowed_signal"], None)
    check("page renders both", b"exit-tbody" in c.get("/index-scanner").data, True)
    check("delete", c.delete(f"{url}/{rid}").status_code, 200)
    check("entry list untouched", len(c.get(url).get_json()), 1)


def test_upgrade_old_database():
    section("Existing database: current indexes stay in the entry filter")
    path = T.TMP_DIR / "old_index.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE index_scanner_settings (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " symbol_name TEXT NOT NULL, display_name TEXT NOT NULL DEFAULT '',"
        " time_frame TEXT NOT NULL);"
        "CREATE UNIQUE INDEX idx_index_scanner_symbol_tf"
        " ON index_scanner_settings (symbol_name, time_frame);"
        f"INSERT INTO index_scanner_settings VALUES (7, '{NIFTY}', 'NIFTY 50', '5m');"
    )
    conn.close()
    current = T.database._db_path
    try:
        for _ in range(2):  # every start runs it again
            T.database.init_db(path)
        repo.create_index_scanner_symbol(NIFTY, "NIFTY 50", "5m", "exit")
        check("old row kept as entry",
              [(r["id"], r["time_frame"]) for r in repo.list_index_scanner_symbols()], [(7, "5m")])
        check("same index can be an exit", len(repo.list_index_scanner_symbols("exit")), 1)
    finally:
        T.database._db_path = current


def main() -> int:
    T.install_broker()
    app = T.create_app()
    with app.app_context():
        T.assert_isolated_db()
        T.WATCH_SYMBOLS = list(T.WATCH_SYMBOLS) + STOCKS
        T.seed()
        T.install_index_fakes()
        for name, fn in list(globals().items()):
            if name.startswith("test_") and callable(fn):
                fn(app) if name == "test_api" else fn()
    print("=" * 60)
    if T.FAILED:
        print(f"FAILED {len(T.FAILED)}: {T.FAILED}")
        return 1
    print(f"ALL {len(T.PASSED)} CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
