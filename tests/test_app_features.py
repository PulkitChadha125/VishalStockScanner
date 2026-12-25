"""
Every page and every API endpoint, with good and bad input. Fails if a route exists
that this file never called. Offline, temporary database.

    .venv\\Scripts\\python.exe tests/test_app_features.py
"""

from __future__ import annotations

import io
import sys
from pathlib import Path

from flask import request

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_order_recovery as R  # noqa: E402

T, repo, se = R.T, R.repo, R.se
fs = T.fyers_service
check, section = T.check, T.section
HIT: set[str] = set()

SYMBOL = {"symbol_name": "INFY", "time_frame": "5m", "volume_difference": 500,
          "stop_loss_pct": 1, "target_pct": 2, "entry_range_down_pct": 1,
          "entry_range_up_pct": 3}
TIMES = {"start_time": "00:00", "stop_time": "23:59", "timezone": "Asia/Kolkata",
         "max_trades": 5, "vwap_enabled": False, "leverage_multiplier": 3}


def code(res) -> int:
    return res.status_code


def upload(c, url, name, text):
    return c.post(url, data={"file": (io.BytesIO(text), name)},
                  content_type="multipart/form-data")


def test_pages(c):
    section("Pages")
    for page in ("/", "/scanner", "/index-scanner", "/order-logs", "/app-logs"):
        check(page, code(c.get(page)), 200)
    check("unknown page", code(c.get("/nope")), 404)


def test_watchlist(c):
    section("Watchlist")
    url = "/api/symbols"
    row = c.post(url, json=SYMBOL)
    check("add", code(row), 201)
    rid = row.get_json()["id"]
    check("listed", "INFY" in [s["symbol_name"] for s in c.get(url).get_json()], True)
    check("read", c.get(f"{url}/{rid}").get_json()["target_pct"], 2.0)
    for label, bad in (("missing field", {"symbol_name": "X"}),
                       ("text number", {**SYMBOL, "stop_loss_pct": "abc"}),
                       ("zero stop loss", {**SYMBOL, "stop_loss_pct": 0}),
                       ("negative volume", {**SYMBOL, "volume_difference": -1}),
                       ("range upside down", {**SYMBOL, "entry_range_up_pct": 0.5})):
        check(f"refused: {label}", code(c.post(url, json=bad)), 400)
    check("edit", c.put(f"{url}/{rid}", json={**SYMBOL, "target_pct": 4}).get_json()["target_pct"], 4.0)
    check("edit missing", code(c.put(f"{url}/99999", json=SYMBOL)), 404)
    exported = c.get(f"{url}/export.csv")
    check("export has the row", b"INFY" in exported.data, True)
    count = len(c.get(url).get_json())
    back = upload(c, f"{url}/import.csv", "s.csv", exported.data)
    check("export loads back unchanged", (code(back), back.get_json()["count"]), (200, count))
    check("wrong file type", code(upload(c, f"{url}/import.csv", "s.txt", b"x")), 400)
    check("broken csv", code(upload(c, f"{url}/import.csv", "s.csv", b"a,b\n1,2")), 400)
    check("list kept after a bad file", len(c.get(url).get_json()), count)
    check("market book", code(c.get(f"{url}/market-book")), 200)
    rid = next(s["id"] for s in c.get(url).get_json() if s["symbol_name"] == "INFY")
    check("delete", code(c.delete(f"{url}/{rid}")), 200)
    check("delete again", code(c.delete(f"{url}/{rid}")), 404)
    check("read deleted", code(c.get(f"{url}/{rid}")), 404)


def test_scanner(c):
    section("Scanner")
    url = "/api/scanner"
    body = {"symbol_name": "tcs", "time_frame": "5m", "volume_difference": 100}
    row = c.post(url, json=body)
    check("add, upper-cased", (code(row), row.get_json()["symbol_name"]), (201, "TCS"))
    rid = row.get_json()["id"]
    check("bad timeframe", code(c.post(url, json={**body, "time_frame": "7m"})), 400)
    check("negative volume", code(c.post(url, json={**body, "volume_difference": -5})), 400)
    check("read", code(c.get(f"{url}/{rid}")), 200)
    check("edit", code(c.put(f"{url}/{rid}", json={**body, "volume_difference": 9})), 200)
    check("list", len(c.get(url).get_json()) > 0, True)
    check("status", c.get(f"{url}/status").get_json()["connected"], True)
    exported = c.get(f"{url}/export.csv").data
    check("export loads back", code(upload(c, f"{url}/import.csv", "s.csv", exported)), 200)
    check("no file", code(c.post(f"{url}/import.csv")), 400)
    rid = c.get(url).get_json()[-1]["id"]
    check("delete", code(c.delete(f"{url}/{rid}")), 200)
    check("delete again", code(c.delete(f"{url}/{rid}")), 404)


def test_index_filters(c):
    section("Index filters")
    url = "/api/index-scanner"
    check("options", len(c.get(f"{url}/options").get_json()["presets"]) > 10, True)
    row = c.post(url, json={"symbol_name": "NIFTY50", "time_frame": "3m", "purpose": "exit"})
    rid = row.get_json()["id"]
    check("read", c.get(f"{url}/{rid}").get_json()["purpose"], "exit")
    check("edit", code(c.put(f"{url}/{rid}", json={"symbol_name": "NIFTYIT", "time_frame": "1m"})), 200)
    check("exit list", len(c.get(f"{url}?purpose=exit").get_json()), 1)
    check("bad list", code(c.get(f"{url}?purpose=x")), 400)
    check("status", "exit" in c.get(f"{url}/status").get_json(), True)
    check("delete", code(c.delete(f"{url}/{rid}")), 200)


def test_strategy(c):
    section("Settings, login, start, stop")
    url = "/api/strategy"
    repo.set_strategy_running(False)
    check("save settings", c.put(f"{url}/times", json=TIMES).get_json()["leverage_multiplier"], 3.0)
    for label, bad in (("bad time", {"start_time": "99:99"}), ("max trades 0", {"max_trades": 0}),
                       ("max trades text", {"max_trades": "x"}), ("leverage 0", {"leverage_multiplier": 0}),
                       ("timezone", {"timezone": "Mars/Base"})):
        check(f"refused: {label}", code(c.put(f"{url}/times", json={**TIMES, **bad})), 400)
    login = fs.login_from_csv
    fs.login_from_csv = lambda: (False, "bad pin", None)
    check("failed login shown", (code(c.post(f"{url}/login")), code(c.post(f"{url}/start"))), (400, 400))
    fs.login_from_csv = lambda: (True, None, 5000.0)
    check("login", c.post(f"{url}/login").get_json()["available_balance"], 5000.0)
    check("balance", code(c.get(f"{url}/balance")), 200)
    started = c.post(f"{url}/start", json={}).get_json()
    check("start", (started["is_running"], started["outside_trading_window"]), (True, False))
    check("second start refused", code(c.post(f"{url}/start", json={})), 400)
    check("settings locked while running", code(c.put(f"{url}/times", json=TIMES)), 400)
    check("CSV load locked while running",
          (code(upload(c, "/api/symbols/import.csv", "s.csv", b"x")),
           code(upload(c, "/api/scanner/import.csv", "s.csv", b"x"))), (400, 400))
    check("logout refused while running", code(c.post(f"{url}/logout")), 400)
    check("engine ticks", R.wait_for(lambda: c.get(url).get_json()["last_tick_at"]), True)
    fs.reset_session_state = lambda: None
    check("stop", c.post(f"{url}/stop").get_json()["is_running"], False)
    check("engine thread gone", se.is_engine_running(), False)
    fs.logout = lambda: None
    check("logout", code(c.post(f"{url}/logout")), 200)
    fs.login_from_csv = login


def test_logs(c):
    section("Order log and app log")
    R.fresh()
    T.clear_indexes()
    tid = R.enter_filled()
    B = R.B
    B.fill(R.live("T")[0]["id"], 102.0)
    se._tick()
    page = c.get("/api/logs/orders").get_json()
    check("entry and exit shown", {e["event_type"] for e in page["events"]}, {"ENTRY", "EXIT"})
    check("detail lists every order", len(c.get(f"/api/logs/orders/{tid}").get_json()["broker_orders"]), 3)
    check("orders sent today", len(c.get("/api/logs/broker-orders").get_json()), 3)
    check("missing trade", code(c.get("/api/logs/orders/99999")), 404)
    check("manual log needs fields", code(c.post("/api/logs/orders", json={})), 400)
    order = {"symbol_name": "INFY", "side": "BUY", "order_type": "LIMIT", "quantity": 1, "status": "X"}
    check("manual log", code(c.post("/api/logs/orders", json=order)), 201)
    check("delete one", code(c.delete(f"/api/logs/orders/{tid}")), 200)
    check("delete all", code(c.delete("/api/logs/orders")), 200)
    log = c.post("/api/logs/app", json={"description": "<b>hello</b>"})
    check("app log", code(log), 201)
    check("needs text", code(c.post("/api/logs/app", json={})), 400)
    check("listed", c.get("/api/logs/app").get_json()[0]["description"], "<b>hello</b>")
    lid = log.get_json()["id"]
    check("delete one", (code(c.delete(f"/api/logs/app/{lid}")), code(c.delete(f"/api/logs/app/{lid}"))), (200, 404))
    check("delete all", c.delete("/api/logs/app").get_json()["deleted"] > 0, True)
    check("empty now", c.get("/api/logs/app").get_json(), [])


def test_every_route_was_called(c):
    section("Coverage")
    rules = {
        f"{m} {r.rule}" for r in c.application.url_map.iter_rules()
        for m in r.methods - {"HEAD", "OPTIONS"} if r.endpoint != "static"
    }
    check(f"all {len(rules)} routes called", sorted(rules - HIT), [])


def main() -> int:
    T.install_broker()
    app = T.create_app()

    @app.before_request
    def note():
        if request.url_rule:
            HIT.add(f"{request.method} {request.url_rule.rule}")

    with app.app_context():
        T.assert_isolated_db()
        T.seed()
        repo.set_strategy_running(False)
        c = app.test_client()
        for name, fn in list(globals().items()):
            if name.startswith("test_") and callable(fn):
                fn(c)
    print("=" * 60)
    if T.FAILED:
        print(f"FAILED {len(T.FAILED)}: {T.FAILED}")
        return 1
    print(f"ALL {len(T.PASSED)} CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
