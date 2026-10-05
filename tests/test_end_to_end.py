"""
End-to-end test for the entry + bracket-exit order flow.

Drives the real engine tick loop (scanner bias -> depth signal ->
market or VWAP-band limit entry -> exit legs -> OCO cancel -> position
released) against a fake Fyers broker, then checks the same data through
the Flask API the UI uses.

No external test runner needed:

    .venv\\Scripts\\python.exe tests/test_end_to_end.py
"""

from __future__ import annotations

import sys
import tempfile
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Point the app at a throwaway database BEFORE create_app() runs init_db,
# otherwise the test would write to the live data/symbols.db.
TMP_DIR = Path(tempfile.mkdtemp(prefix="e2e_"))
TEST_DB = TMP_DIR / "e2e.db"

from app.config import Config  # noqa: E402

Config.DATABASE_PATH = TEST_DB
Config.SCANNER_CSV_PATH = TMP_DIR / "absent-scanner.csv"

import app as app_pkg  # noqa: E402
from app import fyers_market_ws  # noqa: E402

# Keep background threads out of a deterministic test.
app_pkg.start_scheduler = lambda: None
fyers_market_ws.ensure_worker = lambda: None

from app import (  # noqa: E402
    create_app,
    database,
    fyers_service,
    market_tz,
    repository,
    scanner_service,
    strategy_engine as se,
)


def assert_isolated_db() -> None:
    active = Path(database._db_path) if database._db_path else None
    if active != TEST_DB:
        raise SystemExit(
            f"ABORT: tests are pointed at {active}, not the temp DB {TEST_DB}"
        )
    if repository.list_symbols() or repository.list_scanner_symbols():
        raise SystemExit("ABORT: expected an empty temp database")

PASSED: list[str] = []
FAILED: list[str] = []


def check(label: str, got, expected) -> None:
    if got == expected:
        PASSED.append(label)
        print(f"  OK  {label}: {got!r}")
    else:
        FAILED.append(label)
        print(f"  BAD {label}: {got!r} != {expected!r}")


def section(title: str) -> None:
    print(f"\n=== {title} ===")


# --------------------------------------------------------------------------
# Fake Fyers broker
# --------------------------------------------------------------------------
class FakeBroker:
    """Minimal stand-in for the Fyers order + market-data APIs."""

    def __init__(self) -> None:
        self.book: dict[str, dict] = {}
        self.placed: list[dict] = []
        self.cancelled: list[str] = []
        self.depth: dict[str, dict] = {}
        self.seq = 0
        self.reject_sl = False
        self.cancel_confirms = True
        self.balance = 10_000.0

    # ---- helpers ----
    def _next_id(self, prefix: str) -> str:
        self.seq += 1
        return f"{prefix}{self.seq}"

    def _record(self, order_id: str, kind: str, side: int, qty: int, **prices) -> None:
        self.book[order_id] = {
            "id": order_id,
            "status": fyers_service.ORDER_STATUS_PENDING,
            "status_label": "PENDING",
            "filled_qty": 0.0,
            "remaining_qty": float(qty),
            "qty": float(qty),
            "traded_price": None,
            "limit_price": prices.get("limit_price", 0),
            "stop_price": prices.get("stop_price", 0),
            "order_type": kind,
            "message": "",
        }
        self.placed.append(
            {"id": order_id, "kind": kind, "side": side, "qty": qty, **prices}
        )

    def fill(self, order_id: str, price: float, qty: float | None = None) -> None:
        order = self.book[order_id]
        order.update(
            {
                "status": fyers_service.ORDER_STATUS_FILLED,
                "status_label": "FILLED",
                "filled_qty": float(qty if qty is not None else order["qty"]),
                "traded_price": price,
            }
        )

    def legs(self, kind: str, tag: str | None = None) -> list[dict]:
        return [
            p
            for p in self.placed
            if p["kind"] == kind and (tag is None or p.get("tag") == tag)
        ]

    def reset(self) -> None:
        self.placed.clear()
        self.cancelled.clear()

    # ---- order API ----
    def place_market_order(self, symbol_name: str, side: int, quantity: int = 1) -> dict:
        order_id = self._next_id("M")
        self._record(order_id, "MARKET", side, quantity, tag="entry")
        # Market orders fill instantly at the configured fill price.
        self.fill(order_id, self.depth[symbol_name.upper()]["fill_price"])
        return {
            "request": {"symbol": symbol_name, "qty": quantity, "type": 2, "side": side},
            "response": {"s": "ok", "code": 1101, "id": order_id},
        }

    def place_limit_order(
        self, symbol_name, side, quantity, limit_price, order_tag="target"
    ) -> dict:
        order_id = self._next_id("T")
        self._record(
            order_id, "LIMIT", side, quantity, limit_price=limit_price, tag=order_tag
        )
        return {
            "request": {"type": 1, "side": side, "limitPrice": limit_price},
            "response": {"s": "ok", "code": 1101, "id": order_id},
        }

    def place_sl_limit_order(
        self, symbol_name, side, quantity, trigger_price, limit_price,
        order_tag="stoploss",
    ) -> dict:
        if self.reject_sl:
            return {
                "request": {"type": 4, "side": side, "stopPrice": trigger_price},
                "response": {"s": "error", "code": -99, "message": "insufficient margin"},
            }
        order_id = self._next_id("S")
        self._record(
            order_id, "SL-L", side, quantity,
            stop_price=trigger_price, limit_price=limit_price, tag=order_tag,
        )
        return {
            "request": {
                "type": 4, "side": side,
                "stopPrice": trigger_price, "limitPrice": limit_price,
            },
            "response": {"s": "ok", "code": 1101, "id": order_id},
        }

    def cancel_order(self, order_id: str) -> dict:
        self.cancelled.append(order_id)
        if not self.cancel_confirms:
            return {
                "request": {"id": order_id},
                "response": {"s": "error", "message": "cancel rejected"},
            }
        order = self.book.get(order_id)
        if order and order["status"] != fyers_service.ORDER_STATUS_FILLED:
            order.update(
                {"status": fyers_service.ORDER_STATUS_CANCELLED, "status_label": "CANCELLED"}
            )
        return {"request": {"id": order_id}, "response": {"s": "ok", "code": 1103}}

    def fetch_order_states(self, order_ids: list[str]) -> dict:
        return {"orders": {i: self.book[i] for i in order_ids if i in self.book}}

    # ---- market data API ----
    def get_market_depth(self, symbol_name: str) -> dict | None:
        row = self.depth.get((symbol_name or "").upper())
        if not row:
            return None
        return {
            "symbol": f"NSE:{symbol_name.upper()}-EQ",
            "bid_qty": row["bid_qty"],
            "ask_qty": row["ask_qty"],
            "bid_price": row["bid_price"],
            "ask_price": row["ask_price"],
            "qty_source": "full_book",
            "source": "websocket",
            "cache_age_sec": 0.1,
        }

    def get_ltp(self, symbol_name: str) -> float | None:
        row = self.depth.get((symbol_name or "").upper())
        return row["ltp"] if row else None


BROKER = FakeBroker()


def set_depth(symbol, bid_qty, ask_qty, price, fill_price=None, ltp=None):
    BROKER.depth[symbol.upper()] = {
        "bid_qty": bid_qty,
        "ask_qty": ask_qty,
        "bid_price": price - 0.05,
        "ask_price": price + 0.05,
        "ltp": ltp if ltp is not None else price,
        "fill_price": fill_price if fill_price is not None else price,
    }


def install_broker() -> None:
    fyers_service.is_connected = lambda: True
    fyers_service.sync_market_websocket = lambda: None
    fyers_service.is_market_ws_active = lambda: True
    fyers_service.tick_depth_refresh = lambda names: None
    fyers_service.fetch_balance = lambda: (BROKER.balance, {"source": "fake"})
    fyers_service.get_cached_balance = lambda: BROKER.balance
    fyers_service.get_market_depth = BROKER.get_market_depth
    fyers_service.fetch_market_depth_immediate = BROKER.get_market_depth
    fyers_service.get_ltp = BROKER.get_ltp
    fyers_service.place_market_order = BROKER.place_market_order
    fyers_service.place_limit_order = BROKER.place_limit_order
    fyers_service.place_sl_limit_order = BROKER.place_sl_limit_order
    fyers_service.cancel_order = BROKER.cancel_order
    fyers_service.fetch_order_states = BROKER.fetch_order_states


# --------------------------------------------------------------------------
# Fixture
# --------------------------------------------------------------------------
SCANNER_SYMBOLS = ["SCAN1", "SCAN2", "SCAN3", "SCAN4", "SCAN5"]
WATCH_SYMBOLS = ["ALPHA", "BETA", "GAMMA", "DELTA", "EPSILON"]


def seed() -> None:
    now = market_tz.now()
    repository.update_strategy_config(
        start_time=(now - timedelta(hours=1)).strftime("%H:%M"),
        stop_time=(now + timedelta(hours=1)).strftime("%H:%M"),
        max_trades=10,
        timezone="Asia/Kolkata",
        vwap_enabled=False,
        leverage_multiplier=5,
    )
    repository.set_strategy_running(True)

    for name in SCANNER_SYMBOLS:
        repository.create_scanner_symbol(name, "5m", 100)
        set_depth(name, 900, 100, 50.0)  # buy_diff 800 -> BUY bias
    for name in WATCH_SYMBOLS:
        repository.create_symbol(name, "5m", 500, 2.0, 2.0)
        set_depth(name, 100, 100, 100.0)  # flat -> no signal


def scanner_bias(direction: str) -> None:
    for name in SCANNER_SYMBOLS:
        if direction == "BUY":
            set_depth(name, 900, 100, 50.0)
        else:
            set_depth(name, 100, 900, 50.0)


def flatten_scanner() -> None:
    for name in SCANNER_SYMBOLS:
        set_depth(name, 100, 100, 50.0)


def arm_entry(symbol: str, direction: str, price: float, fill_price: float) -> None:
    """Give one watchlist symbol a passing depth signal."""
    if direction == "BUY":
        set_depth(symbol, 1000, 100, price, fill_price=fill_price)
    else:
        set_depth(symbol, 100, 1000, price, fill_price=fill_price)


def disarm(symbol: str, price: float) -> None:
    set_depth(symbol, 100, 100, price)


def fill_latest_entry(price: float) -> dict:
    """Fill the newest resting entry limit so exit legs can be parked."""
    entries = BROKER.legs("LIMIT", "entry")
    if not entries:
        raise AssertionError("no entry limit to fill")
    BROKER.fill(entries[-1]["id"], price)
    se._tick()
    return entries[-1]


def turn_vwap(enabled: bool) -> None:
    settings = repository.get_strategy_settings()
    repository.update_strategy_config(
        settings["start_time"],
        settings["stop_time"],
        settings["max_trades"],
        settings["timezone"],
        vwap_enabled=enabled,
        leverage_multiplier=settings["leverage_multiplier"],
    )


def fake_vwap(prev_close: float) -> dict:
    return {"vwap": 100.0, "prev_close": prev_close}


def test_vwap_band_math() -> None:
    section("VWAP entry pocket plus previous-close direction")
    buy_low, buy_high = fyers_service.vwap_entry_pocket_prices("BUY", 100, 2, 5)
    sell_low, sell_high = fyers_service.vwap_entry_pocket_prices("SELL", 100, 2, 5)
    check("buy pocket low is 5% below VWAP", round(buy_low, 2), 95.0)
    check("buy pocket high is 2% below VWAP", round(buy_high, 2), 98.0)
    check("sell pocket low is 2% above VWAP", round(sell_low, 2), 102.0)
    check("sell pocket high is 5% above VWAP", round(sell_high, 2), 105.0)
    check(
        "buy limit uses the live ask",
        fyers_service.live_entry_limit_price("BUY", 98.5, 99.15, 99.0),
        99.15,
    )
    check(
        "sell limit uses the live bid",
        fyers_service.live_entry_limit_price("SELL", 98.5, 99.15, 101.0),
        98.5,
    )

    ok, _, _ = fyers_service.passes_vwap_band_filter("BUY", 100, 96, 2, 5, 98)
    check("buy in 95-98 pocket from below", ok, True)
    ok, _, _ = fyers_service.passes_vwap_band_filter("BUY", 100, 97.5, 2, 5, 98)
    check("buy near inner edge still in pocket", ok, True)
    ok, _, _ = fyers_service.passes_vwap_band_filter("BUY", 100, 98, 2, 5, 98)
    check("buy at inner 98 blocked", ok, False)
    ok, _, _ = fyers_service.passes_vwap_band_filter("BUY", 100, 99, 2, 5, 98)
    check("buy in dead zone blocked", ok, False)
    ok, _, _ = fyers_service.passes_vwap_band_filter("BUY", 100, 95, 2, 5, 98)
    check("buy at outer 95 blocked", ok, False)
    ok, _, _ = fyers_service.passes_vwap_band_filter("BUY", 100, 94, 2, 5, 98)
    check("buy outside 5% blocked", ok, False)
    ok, _, _ = fyers_service.passes_vwap_band_filter("BUY", 100, 96, 2, 5, 103)
    check("buy blocked when prev close is above VWAP", ok, False)
    ok, _, _ = fyers_service.passes_vwap_band_filter("BUY", 100, 96, 2, 5, 100)
    check("buy blocked when prev close equals VWAP", ok, False)
    ok, _, _ = fyers_service.passes_vwap_band_filter("BUY", 100, 96, 2, 5)
    check("buy blocked without prev close", ok, False)

    ok, _, _ = fyers_service.passes_vwap_band_filter("SELL", 100, 103, 2, 5, 104)
    check("sell in 102-105 pocket from above", ok, True)
    ok, _, _ = fyers_service.passes_vwap_band_filter("SELL", 100, 102.5, 2, 5, 104)
    check("sell near inner edge still in pocket", ok, True)
    ok, _, _ = fyers_service.passes_vwap_band_filter("SELL", 100, 102, 2, 5, 104)
    check("sell at inner 102 blocked", ok, False)
    ok, _, _ = fyers_service.passes_vwap_band_filter("SELL", 100, 101, 2, 5, 104)
    check("sell in dead zone blocked", ok, False)
    ok, _, _ = fyers_service.passes_vwap_band_filter("SELL", 100, 105, 2, 5, 104)
    check("sell at outer 105 blocked", ok, False)
    ok, _, _ = fyers_service.passes_vwap_band_filter("SELL", 100, 106, 2, 5, 104)
    check("sell outside 5% blocked", ok, False)
    ok, _, _ = fyers_service.passes_vwap_band_filter("SELL", 100, 103, 2, 5, 97)
    check("sell blocked when prev close is below VWAP", ok, False)

    ok, _, _ = fyers_service.passes_vwap_band_filter(
        "BUY", 100, 96, 2, 5, require_direction=False
    )
    check("pending pocket check ignores direction", ok, True)

    check(
        "flat book is not SELL when volume diff is 0",
        scanner_service.evaluate_depth_signal(100, 100, 0),
        None,
    )
    check(
        "tiny buy imbalance counts only when threshold is 0",
        scanner_service.evaluate_depth_signal(101, 100, 0),
        "BUY",
    )
    check(
        "watchlist 500 threshold ignores a 100 buy imbalance",
        scanner_service.evaluate_depth_signal(200, 100, 500),
        None,
    )
    check(
        "watchlist 500 threshold accepts a 500 buy imbalance",
        scanner_service.evaluate_depth_signal(600, 100, 500),
        "BUY",
    )
    check(
        "buy-heavy book is BUY not SELL",
        scanner_service.evaluate_depth_signal(11000, 1000, 10000),
        "BUY",
    )
    check(
        "sell-heavy book is SELL not BUY",
        scanner_service.evaluate_depth_signal(1000, 11000, 10000),
        "SELL",
    )
    merged = fyers_service._merge_depth_snapshots(
        {
            "bid_qty": 68000,
            "ask_qty": 45000,
            "qty_source": "full_book",
            "bid_price": 1,
            "ask_price": 1,
        },
        {
            "bid_qty": 40000,
            "ask_qty": 70000,
            "qty_source": "full_book",
            "bid_price": 1,
            "ask_price": 1,
        },
    )
    check("live WS buy qty wins over stale REST", merged["bid_qty"], 68000)
    check("live WS sell qty wins over stale REST", merged["ask_qty"], 45000)


def test_vwap_band_gate_on_tick() -> None:
    section("VWAP-on entries are limits at live ask (buy) / bid (sell)")
    orig = fyers_service.get_vwap_with_meta
    fyers_service.get_vwap_with_meta = lambda *a, **k: fake_vwap(98)
    turn_vwap(True)
    BROKER.reset()
    scanner_bias("BUY")
    set_depth("ALPHA", 1000, 100, 100.10, fill_price=100.00, ltp=99.0)
    se._tick()
    check("buy blocked when LTP is in the 2% dead zone", len(BROKER.legs("LIMIT", "entry")), 0)
    check("no market entry while blocked", len(BROKER.legs("MARKET")), 0)

    set_depth("ALPHA", 1000, 100, 100.10, fill_price=100.00, ltp=96.0)
    se._tick()
    entries = BROKER.legs("LIMIT", "entry")
    check("buy limit sent when LTP is in 95-98 and prev close is below VWAP", len(entries), 1)
    check("buy limit price is the live ask", entries[0]["limit_price"], 100.15)
    check("buy limit is a buy", entries[0]["side"], 1)
    check("no market entry on VWAP path", len(BROKER.legs("MARKET")), 0)
    check("exit legs wait for the fill", len(BROKER.legs("SL-L")), 0)
    check("qty sized off the live ask", entries[0]["qty"], int(10_000 * 5 / 100.15))
    trade = repository.get_open_trade()
    check("pending trade occupies the slot", trade["entry_status"], "PENDING")

    se._tick()
    check("no duplicate limit while pending", len(BROKER.legs("LIMIT", "entry")), 1)

    BROKER.fill(entries[0]["id"], 96.0)
    se._tick()
    check("target placed after fill", len(BROKER.legs("LIMIT", "target")), 1)
    check("sl placed after fill", len(BROKER.legs("SL-L")), 1)
    check("filled trade status", repository.get_open_trade()["entry_status"], "FILLED")

    se.square_off_all_open_trades("STOP")
    repository.delete_trades(today_only=True)
    disarm("ALPHA", 100.10)
    BROKER.reset()
    fyers_service.get_vwap_with_meta = orig
    turn_vwap(False)


def test_vwap_sell_limit_at_band_high() -> None:
    section("VWAP sell limit sits at the live bid")
    orig = fyers_service.get_vwap_with_meta
    fyers_service.get_vwap_with_meta = lambda *a, **k: fake_vwap(103)
    turn_vwap(True)
    BROKER.reset()
    scanner_bias("SELL")
    set_depth("BETA", 100, 1000, 100.10, fill_price=100.00, ltp=103.0)
    se._tick()
    entries = BROKER.legs("LIMIT", "entry")
    check("sell limit sent when prev close is above VWAP and LTP is 103", len(entries), 1)
    check("sell limit price is the live bid", entries[0]["limit_price"], 100.05)
    check("sell limit is a sell", entries[0]["side"], -1)
    check("no market sell on VWAP path", len(BROKER.legs("MARKET")), 0)

    se.square_off_all_open_trades("STOP")
    repository.delete_trades(today_only=True)
    disarm("BETA", 100.10)
    BROKER.reset()
    fyers_service.get_vwap_with_meta = orig
    turn_vwap(False)


def test_unfilled_limit_cancelled_when_ltp_leaves_band() -> None:
    section("Unfilled VWAP limit is cancelled when LTP leaves the band")
    orig = fyers_service.get_vwap_with_meta
    fyers_service.get_vwap_with_meta = lambda *a, **k: fake_vwap(98)
    turn_vwap(True)
    BROKER.reset()
    scanner_bias("BUY")
    set_depth("GAMMA", 1000, 100, 100.10, fill_price=100.00, ltp=96.0)
    se._tick()
    entries = BROKER.legs("LIMIT", "entry")
    check("limit parked inside the buy pocket", len(entries), 1)
    trade_id = repository.get_open_trade()["id"]

    set_depth("GAMMA", 1000, 100, 100.10, fill_price=100.00, ltp=99.0)
    se._tick()
    closed = repository.get_trade(trade_id)
    check("resting limit cancelled", entries[0]["id"] in BROKER.cancelled, True)
    check("no market flatten of an unfilled limit", len(BROKER.legs("MARKET")), 0)
    check("exit reason is unfilled", closed["exit_reason"], "UNFILLED")
    check("zero pnl", closed["pnl"], 0.0)
    check("slot released", repository.get_open_trade(), None)
    check("position released", se.get_open_position(), None)
    check("unfilled does not lock the symbol", repository.has_symbol_traded_today("GAMMA"), False)

    repository.delete_trades(today_only=True)
    disarm("GAMMA", 100.10)
    BROKER.reset()
    fyers_service.get_vwap_with_meta = orig
    turn_vwap(False)


def test_scanner_neutral_blocks_even_when_depth_and_vwap_pass() -> None:
    section("Scanner NEUTRAL blocks a watchlist BUY that is inside the VWAP band")
    orig = fyers_service.get_vwap_with_meta
    fyers_service.get_vwap_with_meta = lambda *a, **k: fake_vwap(98)
    turn_vwap(True)
    BROKER.reset()
    flatten_scanner()
    set_depth("ALPHA", 1000, 100, 100.10, fill_price=100.00, ltp=96.0)
    se._tick()
    check("no limit while scanner is neutral", len(BROKER.legs("LIMIT", "entry")), 0)
    check("no market while scanner is neutral", len(BROKER.legs("MARKET")), 0)
    check("no open trade", repository.get_open_trade(), None)
    disarm("ALPHA", 100.10)
    fyers_service.get_vwap_with_meta = orig
    turn_vwap(False)
    scanner_bias("BUY")


def test_watchlist_depth_below_threshold_blocks() -> None:
    section("Watchlist depth below volume diff blocks even when scanner+VWAP pass")
    orig = fyers_service.get_vwap_with_meta
    fyers_service.get_vwap_with_meta = lambda *a, **k: fake_vwap(98)
    turn_vwap(True)
    BROKER.reset()
    scanner_bias("BUY")
    # ALPHA volume_difference is 500; buy_diff 100 is not enough
    set_depth("ALPHA", 200, 100, 100.10, fill_price=100.00, ltp=96.0)
    se._tick()
    check("no limit when watchlist depth fails", len(BROKER.legs("LIMIT", "entry")), 0)
    check("no market when watchlist depth fails", len(BROKER.legs("MARKET")), 0)
    disarm("ALPHA", 100.10)
    fyers_service.get_vwap_with_meta = orig
    turn_vwap(False)


def test_scanner_sell_blocks_watchlist_buy() -> None:
    section("Scanner SELL majority blocks a watchlist BUY inside the VWAP band")
    orig = fyers_service.get_vwap_with_meta
    fyers_service.get_vwap_with_meta = lambda *a, **k: fake_vwap(98)
    turn_vwap(True)
    BROKER.reset()
    scanner_bias("SELL")
    set_depth("ALPHA", 1000, 100, 100.10, fill_price=100.00, ltp=96.0)
    se._tick()
    check("no buy limit against a SELL scanner", len(BROKER.legs("LIMIT", "entry")), 0)
    check("no market buy against a SELL scanner", len(BROKER.legs("MARKET")), 0)
    disarm("ALPHA", 100.10)
    fyers_service.get_vwap_with_meta = orig
    turn_vwap(False)
    scanner_bias("BUY")


def test_buy_book_cannot_open_sell() -> None:
    section("Watchlist BUY book cannot open a SELL even if scanner is SELL")
    orig = fyers_service.get_vwap_with_meta
    fyers_service.get_vwap_with_meta = lambda *a, **k: fake_vwap(103)
    turn_vwap(True)
    BROKER.reset()
    scanner_bias("SELL")
    # ALPHA threshold 500; buy 1000 vs sell 100 is a BUY book
    set_depth("ALPHA", 1000, 100, 100.10, fill_price=100.00, ltp=103.0)
    se._tick()
    check("no sell when watchlist buy qty is greater", len(BROKER.legs("LIMIT", "entry")), 0)
    check("no market sell when watchlist buy qty is greater", len(BROKER.legs("MARKET")), 0)

    # Same tick family: a true SELL book on BETA still works
    set_depth("BETA", 100, 1000, 100.10, fill_price=100.00, ltp=103.0)
    se._tick()
    check("sell still opens when watchlist sell qty is greater", len(BROKER.legs("LIMIT", "entry")), 1)
    se.square_off_all_open_trades("STOP")
    repository.delete_trades(today_only=True)
    disarm("ALPHA", 100.10)
    disarm("BETA", 100.10)
    fyers_service.get_vwap_with_meta = orig
    turn_vwap(False)
    scanner_bias("BUY")


def test_sell_inside_band_does_not_wait_for_vwap_cross() -> None:
    section("SELL fires when prev close is above VWAP and LTP is in 102-105")
    orig = fyers_service.get_vwap_with_meta
    fyers_service.get_vwap_with_meta = lambda *a, **k: fake_vwap(103)
    turn_vwap(True)
    BROKER.reset()
    scanner_bias("SELL")
    set_depth("BETA", 100, 1000, 100.10, fill_price=100.00, ltp=104.0)
    se._tick()
    entries = BROKER.legs("LIMIT", "entry")
    check("sell sent in the 102-105 pocket", len(entries), 1)
    check("sell limit is the live bid", entries[0]["limit_price"], 100.05)
    se.square_off_all_open_trades("STOP")
    repository.delete_trades(today_only=True)
    disarm("BETA", 100.10)
    fyers_service.get_vwap_with_meta = orig
    turn_vwap(False)


def test_prev_close_direction_required() -> None:
    section("Previous close vs VWAP decides buy vs sell approach")
    orig = fyers_service.get_vwap_with_meta
    turn_vwap(True)
    BROKER.reset()

    fyers_service.get_vwap_with_meta = lambda *a, **k: fake_vwap(103)
    scanner_bias("SELL")
    set_depth("BETA", 100, 1000, 100.10, fill_price=100.00, ltp=103.0)
    se._tick()
    check("sell when prev close is above VWAP and LTP is 103", len(BROKER.legs("LIMIT", "entry")), 1)
    se.square_off_all_open_trades("STOP")
    repository.delete_trades(today_only=True)
    disarm("BETA", 100.10)
    BROKER.reset()

    fyers_service.get_vwap_with_meta = lambda *a, **k: fake_vwap(97)
    set_depth("BETA", 100, 1000, 100.10, fill_price=100.00, ltp=103.0)
    se._tick()
    check("sell blocked when prev close is below VWAP", len(BROKER.legs("LIMIT", "entry")), 0)
    disarm("BETA", 100.10)
    BROKER.reset()

    fyers_service.get_vwap_with_meta = lambda *a, **k: fake_vwap(97)
    scanner_bias("BUY")
    set_depth("ALPHA", 1000, 100, 100.10, fill_price=100.00, ltp=96.0)
    se._tick()
    check("buy when prev close is below VWAP and LTP is 96", len(BROKER.legs("LIMIT", "entry")), 1)
    se.square_off_all_open_trades("STOP")
    repository.delete_trades(today_only=True)
    disarm("ALPHA", 100.10)
    BROKER.reset()

    fyers_service.get_vwap_with_meta = lambda *a, **k: fake_vwap(103)
    set_depth("ALPHA", 1000, 100, 100.10, fill_price=100.00, ltp=96.0)
    se._tick()
    check("buy blocked when prev close is above VWAP", len(BROKER.legs("LIMIT", "entry")), 0)
    disarm("ALPHA", 100.10)

    fyers_service.get_vwap_with_meta = orig
    turn_vwap(False)
    scanner_bias("BUY")


def test_buy_target_hit(app):
    section("BUY entry -> target limit fills -> SL cancelled")
    BROKER.reset()
    scanner_bias("BUY")
    arm_entry("ALPHA", "BUY", 100.10, fill_price=100.00)

    se._tick()
    fill_latest_entry(100.00)

    entry = BROKER.legs("LIMIT", "entry")
    target = BROKER.legs("LIMIT", "target")
    stop = BROKER.legs("SL-L")
    check("one live-price limit entry sent", len(entry), 1)
    check("entry side buy", entry[0]["side"], 1)
    check("target leg placed", len(target), 1)
    check("sl leg placed", len(stop), 1)

    # 10,000 balance x 5 leverage / 100.15 live ask = 499 shares
    expected_qty = int(10_000 * 5 / 100.15)
    check("exposure-based quantity", entry[0]["qty"], expected_qty)
    check("legs use same quantity", target[0]["qty"], expected_qty)

    # SL/target come off the real fill (100.00), not the 100.10 ask
    check("target = entry +2%", target[0]["limit_price"], 102.00)
    check("target leg is a sell", target[0]["side"], -1)
    check("sl trigger = entry -2%", stop[0]["stop_price"], 98.00)
    check("sl limit below trigger", stop[0]["limit_price"], 97.90)
    check("sl leg is a sell", stop[0]["side"], -1)

    trade = repository.get_open_trade()
    check("trade open", trade is not None, True)
    check("trade levels realigned to fill", (trade["stop_loss"], trade["target"]),
          (98.0, 102.0))
    check("exit mode", trade["exit_mode"], "broker")

    # Another symbol also signals, but one-position-at-a-time must hold
    arm_entry("BETA", "BUY", 200.0, fill_price=200.0)
    se._tick()
    check("no second entry while position open", len(BROKER.legs("LIMIT", "entry")), 1)
    check("still one open trade", repository.get_open_trade()["id"], trade["id"])
    disarm("BETA", 200.0)

    # Target executes at the broker
    target_id = target[0]["id"]
    BROKER.fill(target_id, 102.05)
    se._tick()

    closed = repository.get_trade(trade["id"])
    check("sl leg cancelled", BROKER.cancelled, [stop[0]["id"]])
    check("sl order is dead", BROKER.book[stop[0]["id"]]["status"],
          fyers_service.ORDER_STATUS_CANCELLED)
    check("exit reason", closed["exit_reason"], "TARGET")
    check("exit price = broker traded price", closed["exit_price"], 102.05)
    check("pnl", round(closed["pnl"], 2), round((102.05 - 100.0) * expected_qty, 2))
    check("exit recorded as broker leg", closed["exit_via"], "broker_leg")
    check("position released", se.get_open_position(), None)
    check("no leftover legs", se.has_pending_leg_cancels(), False)
    check("no extra entry limits sent", len(BROKER.legs("LIMIT", "entry")), 1)
    return closed


def test_same_symbol_blocked_other_symbol_allowed():
    section("Same symbol cannot re-enter today; another symbol still can")
    BROKER.reset()
    scanner_bias("BUY")
    check("alpha already counted today", repository.has_symbol_traded_today("ALPHA"), True)

    before = len(BROKER.legs("LIMIT", "entry"))
    arm_entry("ALPHA", "BUY", 100.10, fill_price=100.00)
    se._tick()
    check("alpha does not re-enter", len(BROKER.legs("LIMIT", "entry")), before)
    check("no open trade after alpha skip", repository.get_open_trade(), None)
    disarm("ALPHA", 100.0)

    arm_entry("BETA", "BUY", 200.0, fill_price=200.0)
    se._tick()
    check("other symbol can enter after alpha exited", len(BROKER.legs("LIMIT", "entry")), 1)
    second = repository.get_open_trade()
    check("new trade is beta", (second or {}).get("symbol_name", "").upper(), "BETA")
    se.square_off_all_open_trades("STOP")
    disarm("BETA", 200.0)
    repository.delete_trades(symbol="BETA", today_only=True)
    check("beta lock cleared for later tests", repository.has_symbol_traded_today("BETA"), False)


def test_sell_stop_hit():
    section("SELL entry -> SL-L fills -> target cancelled")
    BROKER.reset()
    scanner_bias("SELL")
    disarm("ALPHA", 100.0)
    arm_entry("GAMMA", "SELL", 500.0, fill_price=500.0)

    se._tick()
    fill_latest_entry(500.0)
    target = BROKER.legs("LIMIT", "target")[0]
    stop = BROKER.legs("SL-L")[0]
    check("short target is a buy", target["side"], 1)
    check("short target = entry -2%", target["limit_price"], 490.00)
    check("short sl is a buy", stop["side"], 1)
    check("short sl trigger = entry +2%", stop["stop_price"], 510.00)
    check("short sl limit above trigger", stop["limit_price"], 510.55)

    trade = repository.get_open_trade()
    BROKER.fill(stop["id"], 510.20)
    se._tick()

    closed = repository.get_trade(trade["id"])
    check("target leg cancelled", BROKER.cancelled, [target["id"]])
    check("exit reason", closed["exit_reason"], "SL")
    check("short loss", round(closed["pnl"], 2),
          round((500.0 - 510.20) * trade["quantity"], 2))
    check("position released", se.get_open_position(), None)
    disarm("GAMMA", 500.0)


def test_rejected_sl_falls_back_to_local():
    section("SL leg rejected (margin) -> local monitoring still exits")
    BROKER.reset()
    scanner_bias("BUY")
    BROKER.reject_sl = True
    arm_entry("BETA", "BUY", 200.0, fill_price=200.0)

    se._tick()
    fill_latest_entry(200.0)
    trade = repository.get_open_trade()
    check("target leg still placed", len(BROKER.legs("LIMIT", "target")), 1)
    check("sl leg missing", len(BROKER.legs("SL-L")), 0)
    check("exit mode hybrid", trade["exit_mode"], "hybrid")

    # Price falls through the stop: local monitoring must exit at market
    set_depth("BETA", 100, 100, 195.0, ltp=195.0)
    se._tick()

    closed = repository.get_trade(trade["id"])
    check("local exit fired", closed["exit_reason"], "SL")
    check("exited with a market order", closed["exit_via"], "market_order")
    check("orphan target leg cancelled", BROKER.legs("LIMIT", "target")[0]["id"] in BROKER.cancelled,
          True)
    check("position released", se.get_open_position(), None)
    BROKER.reject_sl = False
    disarm("BETA", 200.0)


def test_unconfirmed_cancel_blocks_next_entry():
    section("Cancel not confirmed -> no new entry until the leg is cleared")
    BROKER.reset()
    scanner_bias("BUY")
    arm_entry("DELTA", "BUY", 300.0, fill_price=300.0)

    se._tick()
    fill_latest_entry(300.0)
    trade = repository.get_open_trade()
    target = BROKER.legs("LIMIT", "target")[0]
    stop = BROKER.legs("SL-L")[0]

    BROKER.cancel_confirms = False
    BROKER.fill(target["id"], 306.10)
    se._tick()

    closed = repository.get_trade(trade["id"])
    check("trade still closed on the fill", closed["exit_reason"], "TARGET")
    check("cancel retried", len(BROKER.cancelled), se.LEG_CANCEL_ATTEMPTS)
    check("leftover leg tracked", se.has_pending_leg_cancels(), True)

    # A fresh signal must still be refused while the leftover cancel is live
    BROKER.reset()
    disarm("DELTA", 300.0)
    arm_entry("EPSILON", "BUY", 100.0, fill_price=100.0)
    se._tick()
    check("no entry while leg unconfirmed", len(BROKER.legs("LIMIT", "entry")), 0)
    check("no open trade", repository.get_open_trade(), None)

    # Broker accepts the cancel -> trading resumes on the next tick
    BROKER.cancel_confirms = True
    se._tick()
    check("leftover leg cleared", se.has_pending_leg_cancels(), False)
    check("sl order cancelled", BROKER.book[stop["id"]]["status"],
          fyers_service.ORDER_STATUS_CANCELLED)
    check("entry taken after cleanup", len(BROKER.legs("LIMIT", "entry")), 1)
    fill_latest_entry(100.0)
    return repository.get_open_trade()


def test_eod_square_off(open_trade):
    section("EOD square-off cancels both legs before the market exit")
    BROKER.reset()
    legs_before = [
        o for o in BROKER.book
        if BROKER.book[o]["status"] == fyers_service.ORDER_STATUS_PENDING
    ]
    check("two legs live before square-off", len(legs_before), 2)

    se.square_off_all_open_trades("EOD")

    closed = repository.get_trade(open_trade["id"])
    check("both legs cancelled", sorted(BROKER.cancelled), sorted(legs_before))
    check("one market exit sent", len(BROKER.legs("MARKET")), 1)
    check("exit reason", closed["exit_reason"], "EOD")
    check("exit via market order", closed["exit_via"], "market_order")
    check("no open trade left", repository.get_open_trade(), None)
    check("nothing pending", se.has_pending_leg_cancels(), False)


def test_market_book_dashboard(app):
    section("Market book dashboard returns live totals")
    set_depth("ALPHA", 68000, 45000, 100.10, ltp=99.0)
    client = app.test_client()
    res = client.get("/api/symbols/market-book")
    data = res.get_json() or {}
    alpha = next(
        (s for s in data.get("symbols", []) if s.get("symbol_name") == "ALPHA"),
        {},
    )
    check("market-book http ok", res.status_code, 200)
    check("alpha row is live", alpha.get("status"), "live")
    check("alpha buy qty", alpha.get("book_buy_qty"), 68000.0)
    check("alpha sell qty", alpha.get("book_sell_qty"), 45000.0)
    check("alpha buy_diff", alpha.get("buy_diff"), 23000.0)
    check("scanner line present", "buy_count" in (data.get("scanner") or {}), True)
    check("session hours present", bool(data.get("start_time")), True)


def test_api_surface(app, first_trade):
    section("Flask API shows the bracket data the UI renders")
    client = app.test_client()

    status = client.get("/api/strategy").get_json()
    check("strategy endpoint ok", "is_running" in status, True)
    check("no open position", status["open_position"], None)
    check("pending legs exposed", status["pending_leg_cancels"], [])

    payload = client.get("/api/logs/orders").get_json()
    kinds = {(r["trade_id"], r["event_type"]) for r in payload["events"]}
    check("entry event present", (first_trade["id"], "ENTRY") in kinds, True)
    check("exit event present", (first_trade["id"], "EXIT") in kinds, True)
    check("summary counts closed trades", payload["summary"]["closed_trades"] > 0, True)

    detail = client.get(f"/api/logs/orders/{first_trade['id']}").get_json()
    check("target order id in detail", detail["target_order_id"] is not None, True)
    check("sl order id in detail", detail["sl_order_id"] is not None, True)
    check("sl trigger in detail", detail["sl_trigger_price"], 98.0)
    check("sl limit in detail", detail["sl_limit_price"], 97.9)
    check("executed leg in detail", detail["exit_leg"], "TARGET")
    check("target leg request stored", detail["target_leg_request"]["type"], 1)
    check("sl leg request stored", detail["sl_leg_request"]["type"], 4)

    order_logs = repository.list_order_logs()
    statuses = {r["status"] for r in order_logs}
    for expected in ("TARGET_PLACED", "SL_PLACED", "SL_CANCEL_OK", "EXIT_TARGET_FILLED"):
        check(f"order log has {expected}", expected in statuses, True)
    types = {r["order_type"] for r in order_logs}
    check("order log records LIMIT leg", "LIMIT" in types, True)
    check("order log records SL-L leg", "SL-L" in types, True)


def main() -> int:
    install_broker()
    app = create_app()
    with app.app_context():
        assert_isolated_db()
        seed()
        test_vwap_band_math()
        test_vwap_band_gate_on_tick()
        test_vwap_sell_limit_at_band_high()
        test_unfilled_limit_cancelled_when_ltp_leaves_band()
        test_scanner_neutral_blocks_even_when_depth_and_vwap_pass()
        test_watchlist_depth_below_threshold_blocks()
        test_scanner_sell_blocks_watchlist_buy()
        test_buy_book_cannot_open_sell()
        test_sell_inside_band_does_not_wait_for_vwap_cross()
        test_prev_close_direction_required()
        first_trade = test_buy_target_hit(app)
        test_same_symbol_blocked_other_symbol_allowed()
        test_sell_stop_hit()
        test_rejected_sl_falls_back_to_local()
        open_trade = test_unconfirmed_cancel_blocks_next_entry()
        test_eod_square_off(open_trade)
        test_market_book_dashboard(app)
        test_api_surface(app, first_trade)

    total = len(PASSED) + len(FAILED)
    print(f"\n{'=' * 60}")
    if FAILED:
        print(f"FAILED {len(FAILED)}/{total}")
        for name in FAILED:
            print(f"  - {name}")
        return 1
    print(f"ALL {total} CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
