"""
Background strategy loop: market depth scan, entries, SL/target exits.
One open position at a time; one counted trade per symbol per day;
max trades per day across the watchlist. Unfilled/rejected limits do not lock a symbol.
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime, time as dt_time

from app import (
    fyers_order_ws,
    fyers_service,
    index_scanner_service,
    market_tz,
    order_manager,
    repository,
    scanner_service,
)
from app.database import get_connection

_stop_event = threading.Event()
_thread: threading.Thread | None = None
_lock = threading.Lock()
# Only one thread at a time may act on orders: the engine loop, the Stop button and
# the scheduler all close positions.
_tick_lock = threading.RLock()
# Stop / EOD was asked for but shares or orders are still live: no entries, keep
# working the exit, then shut down.
_closing = threading.Event()
_closing_reason = "SESSION"
_logout_when_flat = False
# Open trades by trade id, oldest first (at most repository.MAX_OPEN_TRADES).
_positions: dict[int, OpenPosition] = {}
_last_tick_at: str | None = None
_last_signal: str | None = None
_last_scanner_bias: str | None = None
# Last index-gate block reported, so a block repeating every tick is logged once.
_last_index_block_key: tuple | None = None
# Exit legs whose cancellation the broker has not confirmed yet.
_pending_leg_cancels: list[dict] = []

FALLBACK_ENTRY_QTY = 1

# Exits are parked in the market right after entry: target = plain limit order (type 1),
# stop loss = SL-M (type 3, trigger only). Fyers rejects a sell trigger above LTP,
# which is why the target cannot be an SL order.
# Fyers caps the price of a triggered SL-M (Market Price Protection), so it can stay
# unfilled in a fast move. Price past the stop this long with shares unsold: we exit.
SL_BACKUP_SEC = 3.0
# Consecutive orderbook poll failures tolerated before falling back to local monitoring.
LEG_POLL_MAX_ERRORS = 10
# Polls in a row a leg may be absent from the orderbook before it counts as gone.
LEG_MISSING_MAX = 5
# A partly filled target / SL leaves the other leg larger than the position, which
# could sell shares twice. Give it this long to finish, then exit the rest.
LEG_PARTIAL_WAIT_SEC = 3.0
# A partly filled entry: chase the rest at the live ask / bid for a moment, then
# cancel it and protect what was bought.
PARTIAL_FILL_WAIT_SEC = 3.0
PARTIAL_POLL_SEC = 0.2
PARTIAL_MAX_REPRICES = 2
PARTIAL_REPRICE_GAP_SEC = 1.0
PARTIAL_MAX_CHASE_PCT = 0.10
# Market exits are confirmed from the orderbook, and retried when rejected.
EXIT_CONFIRM_POLLS = 5
EXIT_CONFIRM_DELAY_SEC = 0.3
EXIT_STUCK_SEC = 10.0
EXIT_RETRY_DELAYS_SEC = (1, 1, 2, 5, 10, 30)
EXIT_RESTORE_SL_AFTER = 3
LEG_CANCEL_BLOCK_TICKS = 5
FLAT_CONFIRM_DELAY_SEC = 0.5
RECONCILE_INTERVAL_SEC = 60.0
POSITION_CHECK_INTERVAL_SEC = 30.0
BALANCE_REFRESH_SEC = 15.0
RELOGIN_INTERVAL_SEC = 60.0
# After a fill, cancel or exit, give FYERS a moment to update the free balance
# before another trade is sized on it.
FUNDS_SETTLE_SEC = 3.0
OTHER_TRADES_CHECK_SEC = 1.0
FAST_POLL_SEC = 0.25
# A cancel is only trusted once the orderbook confirms the leg is gone.
LEG_CANCEL_ATTEMPTS = 3
LEG_CANCEL_RETRY_DELAY_SEC = 0.4


def _leverage_multiplier() -> float:
    settings = repository.get_strategy_settings()
    return float(settings.get("leverage_multiplier") or 1)


def calc_exposure_quantity(
    balance: float,
    leverage_multiplier: float,
    share_price: float,
) -> tuple[int | None, dict]:
    """
    Exposure = balance × leverage; qty = floor(exposure / share_price).
    Example: ₹1L × 5 = ₹5L exposure; share ₹5000 → 100 shares.
    """
    exposure = float(balance) * float(leverage_multiplier)
    meta: dict = {
        "available_balance": round(float(balance), 2),
        "leverage_multiplier": float(leverage_multiplier),
        "exposure": round(exposure, 2),
        "share_value": round(float(share_price), 2),
    }
    if share_price <= 0:
        meta["order_quantity"] = None
        meta["order_value"] = None
        return None, meta

    qty = int(math.floor(exposure / share_price))
    order_value = qty * share_price
    meta["order_quantity"] = qty
    meta["order_value"] = round(order_value, 2)
    if qty < 1:
        return None, meta
    return qty, meta


def resolve_entry_quantity(
    balance: float | None,
    leverage_multiplier: float,
    share_price: float,
) -> tuple[int, dict]:
    """
    Use exposure-based qty when balance supports at least 1 share.
    Otherwise fall back to 1 share and still send the order to Fyers.
    """
    if (
        balance is not None
        and balance > 0
        and share_price > 0
    ):
        qty, sizing = calc_exposure_quantity(balance, leverage_multiplier, share_price)
        if qty is not None and qty >= 1:
            sizing["sizing_mode"] = "exposure"
            return qty, sizing

        exposure = float(balance) * float(leverage_multiplier)
        return FALLBACK_ENTRY_QTY, {
            "available_balance": round(float(balance), 2),
            "leverage_multiplier": float(leverage_multiplier),
            "exposure": round(exposure, 2),
            "share_value": round(float(share_price), 2),
            "order_quantity": FALLBACK_ENTRY_QTY,
            "order_value": round(FALLBACK_ENTRY_QTY * share_price, 2),
            "sizing_mode": "fallback_insufficient_exposure",
        }

    return FALLBACK_ENTRY_QTY, {
        "available_balance": round(float(balance), 2) if balance is not None else None,
        "leverage_multiplier": float(leverage_multiplier),
        "exposure": None,
        "share_value": round(float(share_price), 2) if share_price > 0 else None,
        "order_quantity": FALLBACK_ENTRY_QTY,
        "order_value": round(FALLBACK_ENTRY_QTY * share_price, 2)
        if share_price > 0
        else None,
        "sizing_mode": "fallback_no_balance",
    }


ENTRY_WORKING_STATUSES = {"PENDING", "PLACED"}

# (trade_id, purpose) -> monotonic time before which a rejected exit is not re-sent.
_retry_at: dict[tuple[int, str], float] = {}
_exit_errors: dict[int, str] = {}
_position_mismatch: dict[int, str] = {}
_position_mismatch_hits: dict[int, int] = {}
_funds_changed_at = float("-inf")
_last_position_check = 0.0
_last_reconcile = 0.0
_last_balance_at = 0.0
_last_relogin = 0.0
_reported: set[str] = set()


@dataclass
class OpenPosition:
    trade_id: int
    symbol_name: str
    fyers_symbol: str
    side: int  # 1=BUY, -1=SELL
    side_label: str
    entry_price: float
    quantity: int
    stop_loss_pct: float
    target_pct: float
    stop_loss_price: float
    target_price: float
    opened_at: str
    entry_status: str
    # Broker-side exit legs (OCO emulated: a fill on one cancels the other)
    target_order_id: str | None = None
    sl_order_id: str | None = None
    sl_trigger_price: float | None = None
    exit_mode: str = "local"  # local | broker | hybrid
    leg_poll_errors: int = 0
    entry_order_id: str | None = None
    entry_limit_price: float | None = None
    vwap_value: float | None = None
    vwap_band_low: float | None = None
    vwap_band_high: float | None = None
    entry_buffer_pct: float | None = None
    entry_range_down_pct: float | None = None
    entry_range_up_pct: float | None = None
    # Set once we decide to get out / drop the entry; survives a restart.
    exit_pending_reason: str | None = None
    entry_cancel_reason: str | None = None
    leg_cancel_failures: int = 0
    leg_missing: int = 0
    last_partial_leg_qty: float = 0.0
    leg_partial_since: float | None = None
    # Since when the live price has been past the stop loss without a break.
    past_stop_since: float | None = None
    # IST fill time; the index exit only counts candles that close after it.
    filled_at: str | None = None
    ordered_quantity: int = 0
    # Entered while another trade was open.
    opened_alongside: bool = False


def _now_market() -> datetime:
    return market_tz.now()


def _in_trading_window(start_hhmm: str, stop_hhmm: str) -> bool:
    now = _now_market().time()
    sh, sm = map(int, start_hhmm.split(":"))
    eh, em = map(int, stop_hhmm.split(":"))
    start = dt_time(sh, sm)
    end = dt_time(eh, em)
    return start <= now < end


def _at_or_past_stop_time(stop_hhmm: str) -> bool:
    now = _now_market().time()
    eh, em = map(int, stop_hhmm.split(":"))
    return now >= dt_time(eh, em)


def is_in_trading_window(
    start_hhmm: str | None = None, stop_hhmm: str | None = None
) -> bool:
    settings = repository.get_strategy_settings()
    return _in_trading_window(
        start_hhmm or settings["start_time"],
        stop_hhmm or settings["stop_time"],
    )


def probe_symbol_market_data() -> list[dict]:
    """Depth probe via WebSocket cache or one REST call per symbol."""
    rows: list[dict] = []
    symbols = repository.list_symbols()
    ws_active = fyers_service.is_market_ws_active()
    for i, sym in enumerate(symbols):
        name = sym["symbol_name"]
        if not ws_active and i > 0:
            time.sleep(fyers_service.DEPTH_MIN_INTERVAL_SEC)
        depth = fyers_service.get_market_depth(name, max_age_sec=30)
        if not depth and not ws_active:
            depth = fyers_service.fetch_market_depth_immediate(name)
        rows.append({"symbol_name": name, "depth": depth})
        if depth and not depth.get("error"):
            print(
                f"[PROBE] {name} bid={depth.get('bid_price')} ask={depth.get('ask_price')} "
                f"book_buy={depth.get('bid_qty')} book_sell={depth.get('ask_qty')}",
                flush=True,
            )
        else:
            print(f"[PROBE] {name}: {depth.get('error') if depth else 'no data'}", flush=True)
    return rows


def _log_app(description: str, details: dict | None = None):
    repository.create_app_log(
        "strategy",
        description,
        page_path="/strategy/engine",
        details=details,
    )


def _log_order(
    symbol_name: str,
    side: str,
    status: str,
    price: float | None,
    quantity: float,
    stop_loss: float | None = None,
    target: float | None = None,
    order_type: str = "MARKET",
):
    repository.create_order_log(
        symbol_name=symbol_name,
        side=side,
        order_type=order_type,
        quantity=quantity,
        status=status,
        price=price,
        stop_loss=stop_loss,
        target=target,
    )


def _calc_sl_target(entry: float, side: int, sl_pct: float, tgt_pct: float):
    if side == 1:
        sl = entry * (1 - sl_pct / 100)
        tgt = entry * (1 + tgt_pct / 100)
    else:
        sl = entry * (1 + sl_pct / 100)
        tgt = entry * (1 - tgt_pct / 100)
    return sl, tgt


def _print_trade_result(trade: dict):
    print(
        (
            f"[TRADE] {trade['symbol_name']} {trade['side']} "
            f"entry={trade['entry_time']} @ {trade['entry_price']:.2f} "
            f"exit={trade['exit_time']} @ {trade['exit_price']:.2f} "
            f"reason={trade['exit_reason']} pnl={trade['pnl']:.2f} "
            f"(entry={trade['entry_status']}, exit={trade['exit_status']})"
        ),
        flush=True,
    )


def get_open_positions() -> list[dict]:
    # Never wait for a tick in progress just to answer a status request.
    if _tick_lock.acquire(blocking=False):
        try:
            _sync_positions_from_db()
        finally:
            _tick_lock.release()
    return [asdict(p) for p in _open_positions()]


def get_open_position() -> dict | None:
    """The oldest open trade."""
    positions = get_open_positions()
    return positions[0] if positions else None


def _open_positions() -> list[OpenPosition]:
    with _lock:
        return list(_positions.values())


def _position_from_trade(trade: dict) -> OpenPosition:
    sym = repository.get_symbol_by_name(trade["symbol_name"])
    side = 1 if trade["side"] == "BUY" else -1
    sl_pct = float(
        trade.get("stop_loss_pct")
        if trade.get("stop_loss_pct") is not None
        else (sym["stop_loss_pct"] if sym else 0.0)
    )
    tgt_pct = float(
        trade.get("target_pct")
        if trade.get("target_pct") is not None
        else (sym["target_pct"] if sym else 0.0)
    )
    target_id, sl_id = _tracked_leg_ids(trade, side)
    return OpenPosition(
        trade_id=trade["id"],
        symbol_name=trade["symbol_name"],
        fyers_symbol=fyers_service.to_fyers_symbol(trade["symbol_name"]),
        side=side,
        side_label=trade["side"],
        entry_price=float(trade["entry_price"]),
        quantity=int(trade["quantity"]),
        stop_loss_pct=sl_pct,
        target_pct=tgt_pct,
        stop_loss_price=float(trade["stop_loss"] or 0),
        target_price=float(trade["target"] or 0),
        opened_at=trade["entry_time"],
        entry_status=trade["entry_status"],
        target_order_id=target_id,
        sl_order_id=sl_id,
        sl_trigger_price=trade.get("sl_trigger_price"),
        exit_mode=trade.get("exit_mode") or "local",
        entry_order_id=trade.get("entry_order_id"),
        entry_limit_price=trade.get("entry_limit_price"),
        vwap_value=trade.get("vwap"),
        vwap_band_low=trade.get("vwap_band_low"),
        vwap_band_high=trade.get("vwap_band_high"),
        entry_buffer_pct=trade.get("entry_buffer_pct"),
        entry_range_down_pct=trade.get("entry_range_down_pct"),
        entry_range_up_pct=trade.get("entry_range_up_pct"),
        exit_pending_reason=trade.get("exit_pending_reason"),
        filled_at=trade.get("entry_filled_at"),
        ordered_quantity=int(trade.get("ordered_quantity") or trade["quantity"]),
        opened_alongside=bool(trade.get("opened_alongside")),
        entry_cancel_reason=trade.get("entry_cancel_reason"),
    )


def _tracked_leg_ids(trade: dict, side: int) -> tuple[str | None, str | None]:
    """Live leg ids from the order records (adopting trades that predate them)."""
    trade_id, qty = trade["id"], int(trade["quantity"])
    for purpose, order_id, leg_side, kind in (
        ("ENTRY", trade.get("entry_order_id"), side, "LIMIT"),
        ("TARGET", trade.get("target_order_id"), -side, "LIMIT"),
        ("SL", trade.get("sl_order_id"), -side, "SL-L"),
    ):
        if order_id and not order_manager.latest(trade_id, purpose):
            order_manager.adopt(
                trade_id, purpose, order_id, trade["symbol_name"], leg_side, qty, kind
            )

    def live(purpose: str) -> str | None:
        row = order_manager.latest(trade_id, purpose)
        # A finished leg with fills is kept so its fill is still acted on.
        if row and (row["status"] in order_manager.ACTIVE or row["filled_qty"] > 0):
            return row["order_id"]
        return None

    return live("TARGET"), live("SL")


def _sync_positions_from_db() -> list[OpenPosition]:
    """Open trades, loading any the engine does not hold yet (after a restart)."""
    for trade in repository.list_open_trades_today():
        with _lock:
            known = trade["id"] in _positions
        if known:
            continue
        pos = _position_from_trade(trade)
        with _lock:
            _positions[pos.trade_id] = pos
        _log_app(
            f"Restored open position in {pos.symbol_name}", {"trade_id": pos.trade_id}
        )
        print(
            f"[POSITION] Restored open trade in {pos.symbol_name} (id={pos.trade_id})",
            flush=True,
        )
    return _open_positions()


def _open_symbols() -> str:
    return ", ".join(p.symbol_name for p in _open_positions())


def _entry_slot_open() -> bool:
    """
    May another trade start? Always when flat. With one trade open, only when that
    trade left money free (partly filled entry) or was itself the second one, and it
    is fully protected at the broker. Never more than MAX_OPEN_TRADES.
    """
    positions = _open_positions()
    if not positions:
        return True
    if len(positions) >= repository.MAX_OPEN_TRADES:
        return False
    if time.monotonic() - _funds_changed_at < FUNDS_SETTLE_SEC:
        return False
    return all(
        p.entry_status == "FILLED"
        and p.exit_mode == "broker"
        and p.target_order_id
        and p.sl_order_id
        and not p.exit_pending_reason
        and (p.quantity < p.ordered_quantity or p.opened_alongside)
        for p in positions
    )


def get_engine_status(*, include_balance: bool = True) -> dict:
    settings = repository.get_strategy_settings()
    engine_alive = _thread is not None and _thread.is_alive() and not _stop_event.is_set()

    # On app restart/crash recovery, DB may say running but no engine thread exists.
    if settings.get("is_running") and not engine_alive:
        repository.set_strategy_running(False)
        settings = repository.get_strategy_settings()
    # Keep DB flag true when engine is live (scheduler start must show Stop in UI).
    elif engine_alive and not settings.get("is_running"):
        repository.set_strategy_running(True)
        settings = repository.get_strategy_settings()

    # Reflect live API connectivity so UI buttons are correct.
    if settings.get("api_connected") != fyers_service.is_connected():
        repository.set_api_connected(fyers_service.is_connected())
        settings = repository.get_strategy_settings()

    bal = fyers_service.get_cached_balance()
    if include_balance and bal is None and fyers_service.is_connected():
        bal, _ = fyers_service.fetch_balance()
    # Effective running for UI: DB flag OR live engine thread
    is_running = bool(settings.get("is_running")) or engine_alive
    positions = get_open_positions()
    return {
        **settings,
        "is_running": is_running,
        "trades_taken_today": repository.count_trades_today(),
        "can_take_more_trades": (
            repository.can_take_more_trades() and _entry_slot_open()
        ),
        "available_balance": bal,
        "open_position": positions[0] if positions else None,
        "open_positions": positions,
        "last_tick_at": _last_tick_at,
        "last_signal": _last_signal,
        "engine_alive": engine_alive,
        "pending_leg_cancels": list(_pending_leg_cancels),
        "closing": _closing.is_set(),
        "alerts": get_alerts(engine_alive),
    }


def get_alerts(engine_alive: bool = True) -> list[str]:
    """Plain-language problems the user must see, worst first."""
    alerts: list[str] = []
    for trade in repository.list_open_trades_today():
        if trade.get("exit_pending_reason"):
            left = int(trade["quantity"]) - order_manager.exited_qty(trade["id"])
            why = _exit_errors.get(trade["id"])
            alerts.append(
                f"EXIT NOT CONFIRMED: {left} {trade['symbol_name']} shares may still "
                "be open. Retrying automatically"
                + (f". FYERS says: {why}" if why else ".")
            )
            continue
        if not engine_alive:
            alerts.append(
                f"Open trade in {trade['symbol_name']} is not being monitored. "
                "Click Start to resume, or Stop to square it off."
            )
        if trade.get("entry_cancel_reason"):
            alerts.append(
                f"Entry order in {trade['symbol_name']} could not be confirmed as "
                "cancelled. Retrying."
            )
    for row in _open_flattens():
        alerts.append(
            f"Extra {row['quantity']} {row['symbol_name']} shares from a double fill "
            "are being closed."
        )
    for leg in list(_pending_leg_cancels):
        alerts.append(
            f"{leg['label']} order on {leg['symbol_name']} is not confirmed "
            "cancelled. New entries are blocked."
        )
    for row in order_manager.unresolved_orders():
        alerts.append(
            f"No reply from FYERS for {row['purpose']} order {row['client_key']} "
            f"({row['symbol_name']}). Checking before anything is re-sent."
        )
    alerts.extend(list(_position_mismatch.values()))
    return alerts


def is_engine_running() -> bool:
    return _thread is not None and _thread.is_alive() and not _stop_event.is_set()


def _evaluate_signal(
    total_bid_qty: float, total_ask_qty: float, volume_diff: float
) -> str | None:
    """Watchlist depth uses the same BUY/SELL rule as the scanner."""
    return scanner_service.evaluate_depth_signal(
        total_bid_qty, total_ask_qty, volume_diff
    )


def _vwap_enabled() -> bool:
    return bool(repository.get_strategy_settings().get("vwap_enabled", True))


def _vwap_allows_entry(sym: dict, signal: str) -> tuple[bool, dict]:
    if not _vwap_enabled():
        return True, {}
    time_frame = sym["time_frame"]
    ltp = fyers_service.get_ltp(sym["symbol_name"])
    vwap_meta = fyers_service.get_vwap_with_meta(sym["symbol_name"], time_frame)
    vwap = vwap_meta.get("vwap") if vwap_meta else None
    range_down, range_up = fyers_service.symbol_entry_ranges(sym)
    ok, _, details = fyers_service.passes_vwap_band_filter(
        signal,
        vwap,
        ltp,
        range_down,
        range_up,
        vwap_meta.get("prev_close") if vwap_meta else None,
    )
    if vwap_meta:
        details.setdefault("vwap_api_request", vwap_meta.get("request"))
        details.setdefault("vwap_api_response", vwap_meta.get("response"))
        details.setdefault("vwap_candle_count", vwap_meta.get("candle_count"))
    return ok, details


def _entry_candidate(
    sym: dict,
    depth: dict,
    scanner_bias: str | None = None,
    scanner_total: int = 0,
) -> dict | None:
    """
    Gate order for one watchlist symbol:
      1. Scanner majority already selected BUY-only or SELL-only
      2. This symbol's book vs its volume difference (must match that side)
      3. VWAP pocket + previous close (if the switch is on)
      4. Not already used for a counted trade today
    """
    if repository.has_symbol_traded_today(sym.get("symbol_name") or ""):
        return None
    if not depth or depth.get("error"):
        return None
    if not fyers_service.has_book_totals(depth):
        return None

    bid_qty = float(depth["bid_qty"])
    ask_qty = float(depth["ask_qty"])
    volume_diff = float(sym["volume_difference"])
    signal = _evaluate_signal(bid_qty, ask_qty, volume_diff)
    if not signal:
        return None

    if scanner_total and signal != scanner_bias:
        return None

    vwap_ok, crossover = _vwap_allows_entry(sym, signal)
    if not vwap_ok:
        return None

    margin = (ask_qty - bid_qty) if signal == "SELL" else (bid_qty - ask_qty)
    return {
        "sym": sym,
        "signal": signal,
        "depth": depth,
        "margin": margin,
        "crossover": crossover,
    }


def _enter_trade(
    symbol: dict, signal: str, depth: dict, index_gate: dict | None = None
):
    global _last_signal

    if _closing.is_set():
        return
    if _has_unsettled_orders():
        _log_app(
            f"Entry blocked — an exit leg from the previous trade is still live "
            f"at the broker (ignoring {signal} on {symbol['symbol_name']})"
        )
        _last_signal = "PENDING_LEG_CANCEL"
        return

    alongside = bool(_sync_positions_from_db())
    if not _entry_slot_open():
        print(
            f"[ENTRY BLOCKED] Open trade in {_open_symbols()} — "
            f"ignoring {signal} on {symbol['symbol_name']}",
            flush=True,
        )
        _last_signal = f"BLOCKED_{_open_symbols()}"
        return

    if repository.has_symbol_traded_today(symbol["symbol_name"]):
        print(
            f"[ENTRY BLOCKED] {symbol['symbol_name']} already traded today — skipped",
            flush=True,
        )
        _last_signal = f"TRADED_TODAY_{symbol['symbol_name']}"
        return

    side = 1 if signal == "BUY" else -1
    entry_price = depth["ask_price"] if side == 1 else depth["bid_price"]
    if not entry_price or entry_price <= 0:
        entry_price = fyers_service.get_ltp(symbol["symbol_name"]) or 0
    if entry_price <= 0:
        _log_app(f"Entry skipped — no price for {symbol['symbol_name']}")
        return

    time_frame = symbol["time_frame"]
    vwap_meta = None
    vwap = None
    crossover: dict = {}
    if _vwap_enabled():
        vwap_meta = fyers_service.get_vwap_with_meta(symbol["symbol_name"], time_frame)
        vwap = vwap_meta.get("vwap") if vwap_meta else None
        ltp = fyers_service.get_ltp(symbol["symbol_name"])
        range_down, range_up = fyers_service.symbol_entry_ranges(symbol)
        vwap_ok, vwap_reason, crossover = fyers_service.passes_vwap_band_filter(
            signal,
            vwap,
            ltp,
            range_down,
            range_up,
            vwap_meta.get("prev_close") if vwap_meta else None,
        )
        if vwap is None:
            _log_app(
                f"Entry skipped — VWAP unavailable for {symbol['symbol_name']} ({time_frame})",
                {
                    "entry_price": entry_price,
                    "time_frame": time_frame,
                    "entry_ltp": ltp,
                    "entry_range_down_pct": range_down,
                    "entry_range_up_pct": range_up,
                    "entry_buffer_pct": range_down,
                    "vwap_api_request": vwap_meta.get("request") if vwap_meta else None,
                    "vwap_api_response": vwap_meta.get("response") if vwap_meta else None,
                },
            )
            print(
                f"[VWAP] {symbol['symbol_name']} ({time_frame}): unavailable, entry skipped",
                flush=True,
            )
            return

        print(
            f"[VWAP] {symbol['symbol_name']} tf={time_frame} "
            f"vwap={vwap:.2f} ltp={crossover.get('ltp')} "
            f"band={crossover.get('vwap_band_low')}-{crossover.get('vwap_band_high')} "
            f"range={range_down:g}-{range_up:g}% prev_close={crossover.get('prev_close')} "
            f"signal={signal} allowed={vwap_ok}",
            flush=True,
        )
        if not vwap_ok:
            _log_app(
                f"{vwap_reason} on {symbol['symbol_name']}",
                {"signal": signal, **crossover},
            )
            return

    sl_pct = float(symbol["stop_loss_pct"])
    tgt_pct = float(symbol["target_pct"])

    live_ltp = fyers_service.get_ltp(symbol["symbol_name"])
    if live_ltp is None and crossover:
        live_ltp = crossover.get("ltp")
    limit_price = fyers_service.live_entry_limit_price(
        signal,
        depth.get("bid_price"),
        depth.get("ask_price"),
        live_ltp,
    )
    if not limit_price:
        _log_app(f"Entry skipped — no live ask/bid for {symbol['symbol_name']}")
        return
    entry_price = limit_price

    sl_price, tgt_price = _calc_sl_target(entry_price, side, sl_pct, tgt_pct)

    live = fyers_service.get_market_depth(symbol["symbol_name"])
    if live and not live.get("error") and fyers_service.has_book_totals(live):
        depth = live

    book_buy = float(depth.get("bid_qty") or 0)
    book_sell = float(depth.get("ask_qty") or 0)
    volume_threshold = float(symbol["volume_difference"])
    live_signal = _evaluate_signal(book_buy, book_sell, volume_threshold)
    if live_signal != signal:
        print(
            f"[ENTRY] {symbol['symbol_name']} {signal} blocked — live book is "
            f"buy={book_buy:.0f} sell={book_sell:.0f} "
            f"(need {volume_threshold:.0f} imbalance, signal={live_signal or 'NONE'})",
            flush=True,
        )
        _log_app(
            f"Entry skipped — live depth is not {signal} on {symbol['symbol_name']}",
            {
                "signal": signal,
                "live_signal": live_signal,
                "book_buy_qty": book_buy,
                "book_sell_qty": book_sell,
                "volume_difference": volume_threshold,
            },
        )
        return

    buy_diff = book_buy - book_sell
    sell_diff = book_sell - book_buy
    volume_trigger = buy_diff if signal == "BUY" else sell_diff

    balance, _bal_detail = fyers_service.fetch_balance()
    leverage = _leverage_multiplier()
    qty, sizing = resolve_entry_quantity(balance, leverage, entry_price)
    sizing["balance_detail"] = _bal_detail

    if alongside and sizing.get("sizing_mode") != "exposure":
        # The 1-share fallback is for the first trade only: never send a second one
        # that the free balance cannot pay for.
        if _last_signal != "NO_FREE_FUNDS":
            _last_signal = "NO_FREE_FUNDS"
            _log_app(
                f"Second trade skipped — free balance {balance} cannot buy 1 share "
                f"of {symbol['symbol_name']} @ {entry_price:.2f}"
            )
        return
    if sizing.get("sizing_mode") != "exposure":
        print(
            f"[ENTRY] {symbol['symbol_name']}: using fallback qty={qty} "
            f"({sizing.get('sizing_mode')}, balance={balance})",
            flush=True,
        )

    if _closing.is_set():
        return

    # The trade is saved first, so a crash or lost reply can never leave an order at
    # Fyers that this app does not know about.
    entry_time = _now_market().strftime("%Y-%m-%d %H:%M:%S")
    trade = repository.create_trade(
        symbol_name=symbol["symbol_name"],
        side=signal,
        quantity=qty,
        entry_price=entry_price,
        entry_status="PENDING",
        stop_loss=sl_price,
        target=tgt_price,
        entry_time=entry_time,
        details={
            "vwap": vwap,
            "time_frame": time_frame,
            "prev_prev_close": (
                crossover.get("prev_prev_close")
                or (vwap_meta.get("prev_prev_close") if vwap_meta else None)
            ),
            "prev_close": crossover.get("prev_close"),
            "approach": crossover.get("approach"),
            "vwap_crossover": crossover.get("crossover"),
            "entry_ltp": crossover.get("ltp"),
            "entry_buffer_pct": crossover.get("entry_range_down_pct"),
            "entry_range_down_pct": crossover.get("entry_range_down_pct"),
            "entry_range_up_pct": crossover.get("entry_range_up_pct"),
            "vwap_band_low": crossover.get("vwap_band_low"),
            "vwap_band_high": crossover.get("vwap_band_high"),
            "vwap_band_passed": crossover.get("vwap_band_passed"),
            "entry_limit_price": limit_price,
            "entry_order_type": "LIMIT",
            "ordered_quantity": qty,
            "opened_alongside": alongside,
            "stop_loss_pct": sl_pct,
            "target_pct": tgt_pct,
            "initial_stop_loss": sl_price,
            "volume_difference": volume_threshold,
            "book_buy_qty": book_buy,
            "book_sell_qty": book_sell,
            "volume_trigger": volume_trigger,
            "vwap_candle_count": vwap_meta.get("candle_count") if vwap_meta else None,
            "vwap_api_request": vwap_meta.get("request") if vwap_meta else None,
            "vwap_api_response": vwap_meta.get("response") if vwap_meta else None,
            "vwap_filter_passed": _vwap_enabled(),
            "index_gate": (
                index_scanner_service.gate_snapshot(index_gate) if index_gate else None
            ),
            **sizing,
        },
        max_open=repository.MAX_OPEN_TRADES,
    )
    if not trade:
        _log_app(
            f"Entry not sent — open trade already exists "
            f"(blocked {signal} on {symbol['symbol_name']})",
            {"entry_price": entry_price},
        )
        _last_signal = "BLOCKED_OPEN_TRADE"
        return

    order = order_manager.submit(
        trade["id"], "ENTRY", symbol["symbol_name"], side, qty, limit_price=limit_price
    )
    resp = order.get("response")
    entry_order_id = order["order_id"]
    rejected = (
        order["status"] not in order_manager.ACTIVE and not order["filled_qty"]
    )
    entry_status = "REJECTED" if rejected else "PENDING"
    repository.merge_trade_details(
        trade["id"],
        {
            "entry_order_id": entry_order_id,
            "entry_api_request": order.get("request"),
            "entry_api_response": resp,
        },
    )
    exposure_note = (
        f"exposure ₹{sizing['exposure']:,.0f}"
        if sizing.get("exposure") is not None
        else sizing.get("sizing_mode", "fallback")
    )
    _log_app(
        f"ENTRY {signal} {symbol['symbol_name']} qty={qty} @ {entry_price:.2f} "
        f"(LIMIT, {exposure_note}, {entry_status})",
        {
            "client_key": order["client_key"],
            "request": order.get("request"),
            "response": resp,
            "depth": depth,
            **sizing,
        },
    )
    _log_order(
        symbol["symbol_name"],
        signal,
        f"ENTRY_{entry_status}",
        entry_price,
        qty,
        stop_loss=sl_price,
        target=tgt_price,
        order_type="LIMIT",
    )

    if rejected:
        print(
            f"[ENTRY] {symbol['symbol_name']} {signal} rejected by Fyers — "
            f"not holding a position",
            flush=True,
        )
        repository.close_trade(
            trade_id=trade["id"],
            exit_price=entry_price,
            exit_reason="REJECTED",
            exit_status="REJECTED",
            pnl=0.0,
            details_update={"exit_via": "entry_rejected"},
        )
        with _lock:
            _positions.pop(trade["id"], None)
        return

    with _lock:
        _positions[trade["id"]] = OpenPosition(
            trade_id=trade["id"],
            symbol_name=symbol["symbol_name"],
            fyers_symbol=depth.get("symbol")
            or fyers_service.to_fyers_symbol(symbol["symbol_name"]),
            side=side,
            side_label=signal,
            entry_price=entry_price,
            quantity=qty,
            stop_loss_pct=sl_pct,
            target_pct=tgt_pct,
            stop_loss_price=sl_price,
            target_price=tgt_price,
            opened_at=entry_time,
            entry_status=entry_status,
            entry_order_id=entry_order_id,
            entry_limit_price=limit_price,
            ordered_quantity=qty,
            opened_alongside=alongside,
            vwap_value=vwap,
            vwap_band_low=crossover.get("vwap_band_low"),
            vwap_band_high=crossover.get("vwap_band_high"),
            entry_buffer_pct=crossover.get("entry_range_down_pct"),
            entry_range_down_pct=crossover.get("entry_range_down_pct"),
            entry_range_up_pct=crossover.get("entry_range_up_pct"),
        )
        _last_signal = f"{signal} {symbol['symbol_name']}"

    print(
        f"[ENTRY] {symbol['symbol_name']} {signal} LIMIT parked @ {entry_price:.2f} "
        f"waiting for fill (id={entry_order_id}, key={order['client_key']})",
        flush=True,
    )


def _place_exit_legs(
    pos: OpenPosition, entry_order_id: str | None, entry_state: dict | None = None
) -> None:
    """
    Park both exits in the market immediately after a filled entry:
      long  -> target = SELL LIMIT above entry, SL = SELL SL-M below entry
      short -> target = BUY LIMIT below entry, SL = BUY SL-M above entry
    Whichever fills first cancels the other (see _monitor_exit_legs).
    """
    if not fyers_service.is_connected():
        _log_app(
            "Exit legs not placed — Fyers not connected; "
            "SL/target will be monitored locally",
            {"trade_id": pos.trade_id},
        )
        return

    exit_side = -pos.side
    exit_label = "SELL" if exit_side == -1 else "BUY"

    fill_price = pos.entry_price
    sl_price, tgt_price = _calc_sl_target(
        fill_price, pos.side, pos.stop_loss_pct, pos.target_pct
    )
    sl_price = fyers_service.round_to_tick(sl_price)
    tgt_price = fyers_service.round_to_tick(tgt_price)

    pos.entry_price = fill_price
    pos.stop_loss_price = sl_price
    pos.target_price = tgt_price
    pos.sl_trigger_price = sl_price
    repository.update_trade_levels(pos.trade_id, sl_price, tgt_price, fill_price)

    # Stop loss first: if anything interrupts us, the protective order is the one in.
    sl_meta = order_manager.submit(
        pos.trade_id, "SL", pos.symbol_name, exit_side, pos.quantity,
        trigger_price=sl_price,
    )
    sl_resp = sl_meta.get("response")
    pos.sl_order_id = _live_order_id(sl_meta)

    target_meta = order_manager.submit(
        pos.trade_id, "TARGET", pos.symbol_name, exit_side, pos.quantity,
        limit_price=tgt_price,
    )
    target_resp = target_meta.get("response")
    pos.target_order_id = _live_order_id(target_meta)
    target_status = "PLACED" if pos.target_order_id else "REJECTED"
    _log_order(
        pos.symbol_name,
        exit_label,
        f"TARGET_{target_status}",
        tgt_price,
        pos.quantity,
        stop_loss=sl_price,
        target=tgt_price,
        order_type="LIMIT",
    )

    sl_status = "PLACED" if pos.sl_order_id else "REJECTED"
    _log_order(
        pos.symbol_name,
        exit_label,
        f"SL_{sl_status}",
        sl_price,
        pos.quantity,
        stop_loss=sl_price,
        target=tgt_price,
        order_type="SL-M",
    )

    if pos.target_order_id and pos.sl_order_id:
        pos.exit_mode = "broker"
    elif pos.target_order_id or pos.sl_order_id:
        pos.exit_mode = "hybrid"
    else:
        pos.exit_mode = "local"

    repository.merge_trade_details(
        pos.trade_id,
        {
            "entry_fill_price": fill_price,
            "entry_order_id": entry_order_id,
            "entry_fill_state": entry_state,
            "exit_mode": pos.exit_mode,
            "target_order_id": pos.target_order_id,
            "sl_order_id": pos.sl_order_id,
            "sl_trigger_price": sl_price,
            "target_leg_request": target_meta.get("request"),
            "target_leg_response": target_resp,
            "sl_leg_request": sl_meta.get("request"),
            "sl_leg_response": sl_resp,
        },
    )

    _log_app(
        f"Exit legs {pos.exit_mode} for {pos.symbol_name}: "
        f"target {exit_label} LIMIT @ {tgt_price:.2f} ({target_status}), "
        f"SL {exit_label} SL-M trigger {sl_price:.2f} ({sl_status})",
        {
            "trade_id": pos.trade_id,
            "entry_fill_price": fill_price,
            "target_order_id": pos.target_order_id,
            "sl_order_id": pos.sl_order_id,
            "target_leg_response": target_resp,
            "sl_leg_response": sl_resp,
        },
    )
    print(
        f"[EXIT LEGS] {pos.symbol_name} entry={fill_price:.2f} "
        f"target={tgt_price:.2f}({target_status}) "
        f"sl_trigger={sl_price:.2f}({sl_status}) "
        f"mode={pos.exit_mode}",
        flush=True,
    )

    if pos.exit_mode != "broker":
        _log_app(
            "One or both exit legs were not accepted — "
            "falling back to local SL/target monitoring for this trade",
            {
                "trade_id": pos.trade_id,
                "target_leg_response": target_resp,
                "sl_leg_response": sl_resp,
            },
        )


def _live_order_id(order: dict) -> str | None:
    """Order id unless Fyers already finished the order without trading it."""
    if order["status"] in order_manager.ACTIVE or order["filled_qty"] > 0:
        return order["order_id"]
    return None


def _leg_is_filled(state: dict | None, quantity: int) -> bool:
    if not state:
        return False
    if state["status"] == fyers_service.ORDER_STATUS_FILLED:
        return True
    return quantity > 0 and state["filled_qty"] >= float(quantity)


def _leg_book_status(order_id: str) -> tuple[str, dict | None]:
    """gone | dead | filled | live | unknown — read straight from the orderbook."""
    states = order_manager.read_states([order_id])
    if states.get("error"):
        return "unknown", None

    state = states.get("orders", {}).get(str(order_id))
    if state is None:
        return "gone", None
    if state["status"] == fyers_service.ORDER_STATUS_FILLED:
        return "filled", state
    if state["status"] in fyers_service.ORDER_STATUS_DEAD:
        # Partly traded before the cancel landed: finished, but those shares count.
        return ("filled" if state["filled_qty"] > 0 else "dead"), state
    return "live", state


def _cancel_leg(
    pos: OpenPosition, label: str, order_id: str | None, track_orphan: bool = True
) -> dict | None:
    """
    Cancel the surviving leg once its sibling has executed, then confirm from the
    orderbook that it is really gone. A leg left live would fire later and open an
    unwanted opposite position, so an unconfirmed cancel blocks further entries.
    """
    if not order_id:
        return None

    result: dict = {
        "order_id": order_id,
        "label": label,
        "confirmed": False,
        "book_status": "unknown",
        "filled_state": None,
        "attempts": 0,
        "responses": [],
    }

    for attempt in range(1, LEG_CANCEL_ATTEMPTS + 1):
        result["attempts"] = attempt
        meta = fyers_service.cancel_order(order_id)
        result["responses"].append(meta.get("response"))

        status, state = _leg_book_status(order_id)
        result["book_status"] = status
        if status in ("gone", "dead"):
            result["confirmed"] = True
            row = order_manager.by_order_id(order_id) if status == "gone" else None
            if row and row["status"] in order_manager.ACTIVE:
                order_manager.mark_cancelled(row)
            break
        if status == "filled":
            result["confirmed"] = True
            result["filled_state"] = state
            break
        if attempt < LEG_CANCEL_ATTEMPTS:
            time.sleep(LEG_CANCEL_RETRY_DELAY_SEC)

    if result["filled_state"]:
        outcome = "ALREADY_FILLED"
    elif result["confirmed"]:
        outcome = "OK"
    else:
        outcome = "UNCONFIRMED"

    _log_order(
        pos.symbol_name,
        "SELL" if pos.side == 1 else "BUY",
        f"{label}_CANCEL_{outcome}",
        None,
        pos.quantity,
        stop_loss=pos.stop_loss_price,
        target=pos.target_price,
        order_type="CANCEL",
    )
    print(
        f"[EXIT LEGS] {pos.symbol_name} cancel {label} leg {order_id}: "
        f"{outcome.lower()} after {result['attempts']} attempt(s)",
        flush=True,
    )

    if not result["confirmed"] and track_orphan:
        _register_orphan_leg(pos, label, order_id, result)

    return result


def _register_orphan_leg(
    pos: OpenPosition, label: str, order_id: str, result: dict
) -> None:
    """Leg we could not confirm as cancelled — no new entries until it is resolved."""
    global _pending_leg_cancels

    with _lock:
        if any(o["order_id"] == order_id for o in _pending_leg_cancels):
            return
        _pending_leg_cancels.append(
            {
                "order_id": order_id,
                "label": label,
                "symbol_name": pos.symbol_name,
                "trade_id": pos.trade_id,
                "entry_side": pos.side,
                "side_label": pos.side_label,
                "quantity": pos.quantity,
                "attempts": 0,
            }
        )

    _log_app(
        f"{label} leg {order_id} on {pos.symbol_name} could not be confirmed as "
        "cancelled — blocking new entries until it is cleared",
        {"trade_id": pos.trade_id, "cancel_result": result},
    )
    print(
        f"[EXIT LEGS] {pos.symbol_name} {label} leg {order_id} still live — "
        "entries blocked until cancelled",
        flush=True,
    )


def has_pending_leg_cancels() -> bool:
    with _lock:
        return bool(_pending_leg_cancels)


def _drop_pending_leg(order_id: str) -> None:
    global _pending_leg_cancels

    with _lock:
        _pending_leg_cancels = [
            o for o in _pending_leg_cancels if o["order_id"] != order_id
        ]


def _process_pending_leg_cancels() -> None:
    """Retry leftover cancels every tick until the broker confirms them gone."""
    with _lock:
        pending = list(_pending_leg_cancels)
    for entry in pending:
        entry["attempts"] += 1
        order_id = entry["order_id"]
        fyers_service.cancel_order(order_id)
        status, state = _leg_book_status(order_id)

        if status in ("gone", "dead"):
            row = order_manager.by_order_id(order_id)
            if row and row["status"] in order_manager.ACTIVE:
                order_manager.mark_cancelled(row)
            _drop_pending_leg(order_id)
            _log_app(
                f"Leftover {entry['label']} leg {order_id} on "
                f"{entry['symbol_name']} confirmed cancelled — entries resume",
                {"attempts": entry["attempts"]},
            )
        elif status == "filled":
            reason = f"leftover {entry['label']} order {order_id} executed"
            if entry["label"] == "ENTRY":
                # The trade was already written off, so nothing it bought is wanted.
                _queue_flatten(
                    entry["trade_id"], entry["symbol_name"], -entry["entry_side"],
                    int(state["filled_qty"] or entry["quantity"]), reason,
                )
            else:
                _flatten_over_exit(
                    entry["trade_id"], entry["symbol_name"], entry["entry_side"],
                    entry["quantity"], reason,
                )
            _drop_pending_leg(order_id)
        elif entry["attempts"] % 10 == 0:
            _log_app(
                f"Leftover {entry['label']} leg {order_id} on "
                f"{entry['symbol_name']} is still live at the broker after "
                f"{entry['attempts']} cancel attempts — entries stay blocked",
                {"book_status": status, "leg_state": state},
            )


# --------------------------------------------------------------------------
# Shares that must be traded back out of
# --------------------------------------------------------------------------
def _open_flattens() -> list[dict]:
    """
    Today's only. Positions are INTRADAY, so yesterday's are already squared off by
    FYERS; trading one back today would open a new position.
    """
    with get_connection() as conn:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM pending_flattens WHERE done = 0 "
                "AND date(created_at) = date(?) ORDER BY id",
                (market_tz.today_key_ist(),),
            ).fetchall()
        ]


def _queue_flatten(
    trade_id: int, symbol_name: str, side: int, quantity: int, reason: str
) -> None:
    if quantity <= 0:
        return
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO pending_flattens (trade_id, symbol_name, side, quantity, "
            "reason, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (trade_id, symbol_name, side, quantity, reason,
             _now_market().strftime("%Y-%m-%d %H:%M:%S")),
        )
        conn.commit()
    _log_app(
        f"Unwanted position in {symbol_name} ({reason}) — closing {quantity} qty",
        {"trade_id": trade_id},
    )
    _process_flattens()


def _flatten_over_exit(
    trade_id: int, symbol_name: str, entry_side: int, quantity: int, reason: str
) -> None:
    """More shares were exited than the trade held — trade the difference back."""
    with get_connection() as conn:
        already = conn.execute(
            "SELECT COALESCE(SUM(quantity), 0) FROM pending_flattens "
            "WHERE trade_id = ? AND side = ?",
            (trade_id, entry_side),
        ).fetchone()[0]
    excess = order_manager.exited_qty(trade_id) - quantity - int(already)
    _queue_flatten(trade_id, symbol_name, entry_side, excess, reason)


def _process_flattens() -> None:
    for row in _open_flattens():
        purpose = f"FLAT{row['id']}N"
        side_label = "BUY" if row["side"] == 1 else "SELL"
        left = row["quantity"] - order_manager.filled_qty(row["trade_id"], purpose)
        if left > 0:
            result = _step_market_order(
                row["trade_id"], purpose, row["symbol_name"], row["side"], left
            )
            if result["state"] == "rejected":
                _log_order(row["symbol_name"], side_label, "RECONCILE_FLATTEN_REJECTED",
                           None, left)
            left = row["quantity"] - order_manager.filled_qty(row["trade_id"], purpose)
        if left > 0:
            continue
        with get_connection() as conn:
            conn.execute("UPDATE pending_flattens SET done = 1 WHERE id = ?", (row["id"],))
            conn.commit()
        _log_order(row["symbol_name"], side_label, "RECONCILE_FLATTEN_FILLED",
                   None, row["quantity"])
        _log_app(
            f"Flattened {row['quantity']} qty in {row['symbol_name']} ({row['reason']})",
            {"trade_id": row["trade_id"]},
        )


def _step_market_order(
    trade_id: int, purpose: str, symbol_name: str, side: int, quantity: int
) -> dict:
    """
    Move one must-fill market order forward. Never sends a second order while an
    earlier one could still trade.
      settled  - finished with shares traded (maybe not all of them)
      rejected - finished with nothing traded; a retry is scheduled
      waiting  - still working, or waiting for the retry time
    """
    key = (trade_id, purpose)
    order = order_manager.latest(trade_id, purpose)
    sent: dict = {}
    if not order or order["status"] not in order_manager.ACTIVE:
        if time.monotonic() < _retry_at.get(key, 0.0):
            return {"state": "waiting", "order": order}
        order = sent = order_manager.submit(
            trade_id, purpose, symbol_name, side, quantity
        )

    for poll in range(EXIT_CONFIRM_POLLS):
        if order["status"] not in order_manager.ACTIVE:
            break
        order = order_manager.refresh(order)
        if order["status"] in order_manager.ACTIVE and poll < EXIT_CONFIRM_POLLS - 1:
            time.sleep(EXIT_CONFIRM_DELAY_SEC)

    result = {
        "order": order,
        "request": sent.get("request"),
        "response": sent.get("response"),
    }
    if order["status"] in order_manager.ACTIVE:
        created = datetime.strptime(order["created_at"], "%Y-%m-%d %H:%M:%S")
        age = (market_tz.now_ist().replace(tzinfo=None) - created).total_seconds()
        if age > EXIT_STUCK_SEC and order["order_id"]:
            # A market order should not rest; cancel so the balance can be re-sent.
            fyers_service.cancel_order(order["order_id"])
        return {**result, "state": "waiting"}

    if order["filled_qty"] > 0:
        _retry_at.pop(key, None)
        return {**result, "state": "settled"}

    tries = order_manager.attempts(trade_id, purpose)
    delay = EXIT_RETRY_DELAYS_SEC[min(tries, len(EXIT_RETRY_DELAYS_SEC)) - 1]
    _retry_at[key] = time.monotonic() + delay
    return {**result, "state": "rejected", "attempts": tries, "retry_in": delay}


# --------------------------------------------------------------------------
# Orders whose outcome is not settled yet
# --------------------------------------------------------------------------
def _has_unsettled_orders() -> bool:
    return bool(
        has_pending_leg_cancels()
        or _open_flattens()
        or order_manager.unresolved_orders()
    )


def _needs_attention() -> bool:
    """Anything that must finish before it is safe to stop watching."""
    return repository.has_open_trade() or _has_unsettled_orders()


def _track_orphan_order(row: dict) -> None:
    """An order is live although its trade is closed: cancel it."""
    entry_side = row["side"] if row["purpose"] == "ENTRY" else -row["side"]
    trade = repository.get_trade(row["trade_id"])
    with _lock:
        if any(o["order_id"] == row["order_id"] for o in _pending_leg_cancels):
            return
        _pending_leg_cancels.append(
            {
                "order_id": row["order_id"],
                "label": row["purpose"],
                "symbol_name": row["symbol_name"],
                "trade_id": row["trade_id"],
                "entry_side": entry_side,
                "side_label": "BUY" if entry_side == 1 else "SELL",
                "quantity": int(trade["quantity"]) if trade else int(row["quantity"]),
                "attempts": 0,
            }
        )
    _log_app(
        f"{row['purpose']} order {row['order_id']} on {row['symbol_name']} is live "
        "with no open trade — cancelling",
        {"client_key": row["client_key"]},
    )


def _resolve_unknown_orders() -> None:
    """Find out what happened to orders whose reply was lost."""
    for row in order_manager.unresolved_orders():
        if row["purpose"] not in ("ENTRY", "TARGET", "SL"):
            continue  # exits and flattens are resolved by their own retry step
        with _lock:
            pos = _positions.get(row["trade_id"])
        mine = pos is not None
        if mine and row["purpose"] == "ENTRY":
            continue  # handled by the pending-entry monitor
        row = order_manager.refresh(row)
        if not row["order_id"]:
            continue
        if mine:
            if row["purpose"] == "TARGET":
                pos.target_order_id = _live_order_id(row)
            else:
                pos.sl_order_id = _live_order_id(row)
            if pos.target_order_id and pos.sl_order_id:
                pos.exit_mode = "broker"
            repository.merge_trade_details(
                pos.trade_id,
                {
                    "exit_mode": pos.exit_mode,
                    "target_order_id": pos.target_order_id,
                    "sl_order_id": pos.sl_order_id,
                },
            )
        elif row["status"] in order_manager.ACTIVE or row["filled_qty"] > 0:
            _track_orphan_order(row)


def _track_orphans_of_closed_trades() -> None:
    for row in order_manager.active_orders():
        if row["purpose"] not in ("ENTRY", "TARGET", "SL") or not row["order_id"]:
            continue
        trade = repository.get_trade(row["trade_id"])
        if trade is None or trade.get("exit_time"):
            _track_orphan_order(row)


def _run_reconcile() -> None:
    """Check every order sent today against Fyers and report what differed."""
    global _last_reconcile
    _last_reconcile = time.monotonic()
    report = order_manager.reconcile()
    if not report["ok"]:
        return
    late = [c for c in report["corrections"] if c["was_final"]]
    if late:
        _log_app(
            f"Reconciliation corrected {len(late)} finished order(s) from FYERS",
            {"corrections": late},
        )
    for state in report["untracked"]:
        if state["id"] in _reported:
            continue
        _reported.add(state["id"])
        _log_app(
            f"FYERS has order {state['id']} with this app's tag "
            f"{state['order_tag']}, but it is not in the database",
            {"order": state},
        )
    _track_orphans_of_closed_trades()


def _check_position_matches() -> None:
    """Warn when the shares at Fyers differ from the shares each trade should hold."""
    global _last_position_check
    if time.monotonic() - _last_position_check < POSITION_CHECK_INTERVAL_SEC:
        return
    _last_position_check = time.monotonic()
    for pos in _open_positions():
        if pos.entry_status != "FILLED" or pos.exit_pending_reason:
            _position_mismatch.pop(pos.trade_id, None)
            _position_mismatch_hits.pop(pos.trade_id, None)
            continue
        actual = fyers_service.fetch_net_position(pos.symbol_name)
        if not actual.get("ok") or not actual.get("found"):
            continue
        held = int(round(actual["net"] * pos.side))
        expected = pos.quantity - order_manager.exited_qty(pos.trade_id)
        if held == expected:
            _position_mismatch.pop(pos.trade_id, None)
            _position_mismatch_hits.pop(pos.trade_id, None)
            continue
        hits = _position_mismatch_hits.get(pos.trade_id, 0) + 1
        _position_mismatch_hits[pos.trade_id] = hits
        # One odd reading can just be a fill in flight.
        if hits == 2:
            message = (
                f"Position mismatch in {pos.symbol_name}: this trade should hold "
                f"{expected} shares, FYERS shows {held}. Check the FYERS terminal."
            )
            _position_mismatch[pos.trade_id] = message
            _log_app(message, {"trade_id": pos.trade_id, "fyers": actual})


def _close_position_from_leg(
    pos: OpenPosition,
    reason: str,
    state: dict | None,
    leg_cancels: dict | None = None,
) -> dict | None:
    """Broker already executed the exit — record it without sending a new order."""
    existing = repository.get_trade(pos.trade_id)
    if existing and existing.get("exit_time"):
        return existing

    exit_price = state.get("traded_price") if state else None
    if not exit_price:
        exit_price = pos.target_price if reason == "TARGET" else pos.stop_loss_price
    exit_price = float(exit_price or pos.entry_price)

    exit_time = _now_market().strftime("%Y-%m-%d %H:%M:%S")
    pnl = repository.calc_trade_pnl(
        pos.side, pos.entry_price, exit_price, pos.quantity
    )
    status = f"EXIT_{reason}_FILLED"

    _log_app(
        f"{status} {pos.side_label} {pos.symbol_name} @ {exit_price:.2f} "
        f"pnl={pnl:.2f} (broker {reason.lower()} leg)",
        {
            "position": asdict(pos),
            "leg_state": state,
            "leg_cancels": leg_cancels,
            "pnl": pnl,
        },
    )
    _log_order(
        pos.symbol_name,
        "SELL" if pos.side == 1 else "BUY",
        status,
        exit_price,
        pos.quantity,
        stop_loss=pos.stop_loss_price,
        target=pos.target_price,
        order_type="LIMIT" if reason == "TARGET" else "SL-M",
    )

    trade = repository.close_trade(
        trade_id=pos.trade_id,
        exit_price=exit_price,
        exit_reason=reason,
        exit_status="FILLED",
        pnl=pnl,
        exit_time=exit_time,
        details_update={
            "exit_leg": reason,
            "exit_leg_state": state,
            "exit_leg_cancels": leg_cancels,
            "exit_via": "broker_leg",
        },
    )
    if trade:
        _print_trade_result(trade)
    _release_position(pos)
    return trade


def _monitor_exit_legs(pos: OpenPosition, states: dict | None = None) -> str:
    """
    Check the live legs once per tick. states is the orderbook read shared by all
    open trades in this tick; without it the legs are read here.

    Returns:
      "closed"  — a leg executed and the trade is now closed
      "covered" — both exits sit at the broker, nothing more to do this tick
      "local"   — caller must also run LTP-based SL/target checks
    """
    ids = [i for i in (pos.target_order_id, pos.sl_order_id) if i]
    if not ids:
        return "local"

    # Only a full broker bracket removes the need for local price checks.
    idle = "covered" if pos.exit_mode == "broker" else "local"

    if states is None:
        states = order_manager.read_states(ids)
    if states.get("error"):
        pos.leg_poll_errors += 1
        if pos.leg_poll_errors >= LEG_POLL_MAX_ERRORS:
            pos.exit_mode = "local"
            _log_app(
                "Exit leg status polling keeps failing — "
                "switching this trade to local SL/target monitoring",
                {"trade_id": pos.trade_id, "error": states.get("error")},
            )
            return "local"
        # Legs are still live at the broker; never exit twice on a poll hiccup.
        return idle

    pos.leg_poll_errors = 0
    orders = states.get("orders", {})
    target_state = orders.get(pos.target_order_id or "")
    sl_state = orders.get(pos.sl_order_id or "")

    target_filled = _leg_is_filled(target_state, pos.quantity)
    sl_filled = _leg_is_filled(sl_state, pos.quantity)

    # A just-placed order can be missing from the book for a moment; do not treat
    # it as cancelled (and exit on top of it) until that persists.
    if not (target_filled or sl_filled):
        if any(i not in orders for i in ids):
            pos.leg_missing += 1
            if pos.leg_missing < LEG_MISSING_MAX:
                return idle
        else:
            pos.leg_missing = 0

    if target_filled and sl_filled:
        pos.target_order_id = None
        pos.sl_order_id = None
        _flatten_over_exit(pos.trade_id, pos.symbol_name, pos.side, pos.quantity,
                           "both exit legs executed")
        _close_position_from_leg(pos, "TARGET", target_state)
        return "closed"

    if target_filled or sl_filled:
        reason = "TARGET" if target_filled else "SL"
        other_label = "SL" if target_filled else "TARGET"
        filled_state = target_state if target_filled else sl_state
        other_id = pos.sl_order_id if target_filled else pos.target_order_id
        pos.target_order_id = None
        pos.sl_order_id = None

        cancel_result = _cancel_leg(pos, other_label, other_id)
        if cancel_result and cancel_result.get("filled_state"):
            _flatten_over_exit(
                pos.trade_id, pos.symbol_name, pos.side, pos.quantity,
                f"{other_label} leg executed while being cancelled",
            )

        _close_position_from_leg(
            pos, reason, filled_state, {other_label: cancel_result}
        )
        return "closed"

    dead: list[str] = []
    for label, order_id, state in (
        ("TARGET", pos.target_order_id, target_state),
        ("SL", pos.sl_order_id, sl_state),
    ):
        if not order_id:
            continue
        if state is None or state["status"] in fyers_service.ORDER_STATUS_DEAD:
            if state and state["filled_qty"] > 0:
                # Partly sold, then cancelled: get the remaining shares out now.
                _log_app(
                    f"{label} leg on {pos.symbol_name} ended after "
                    f"{state['filled_qty']:.0f}/{pos.quantity} — exiting the rest",
                    {"trade_id": pos.trade_id, "leg_state": state},
                )
                _exit_trade(pos, label)
                return "closed"
            dead.append(label)
            if label == "TARGET":
                pos.target_order_id = None
            else:
                pos.sl_order_id = None
        elif 0 < state["filled_qty"] < float(pos.quantity):
            if pos.leg_partial_since is None:
                pos.leg_partial_since = time.monotonic()
            if time.monotonic() - pos.leg_partial_since >= LEG_PARTIAL_WAIT_SEC:
                _log_app(
                    f"{label} leg on {pos.symbol_name} stopped at "
                    f"{state['filled_qty']:.0f}/{pos.quantity} — exiting the rest",
                    {"trade_id": pos.trade_id, "leg_state": state},
                )
                _exit_trade(pos, label)
                return "closed"
            if state["filled_qty"] == pos.last_partial_leg_qty:
                continue
            pos.last_partial_leg_qty = state["filled_qty"]
            _log_app(
                f"{label} leg partially filled on {pos.symbol_name} "
                f"({state['filled_qty']:.0f}/{pos.quantity})",
                {"trade_id": pos.trade_id, "leg_state": state},
            )

    if dead:
        pos.exit_mode = "hybrid" if (pos.target_order_id or pos.sl_order_id) else "local"
        _log_app(
            f"Exit leg(s) {', '.join(dead)} no longer live at broker on "
            f"{pos.symbol_name} — monitoring SL/target locally",
            {
                "trade_id": pos.trade_id,
                "target_state": target_state,
                "sl_state": sl_state,
                "exit_mode": pos.exit_mode,
            },
        )
        return "local"

    return idle


def _resolve_exit_price(
    symbol_name: str, side: int, entry_price: float
) -> float | None:
    ltp = fyers_service.get_ltp(symbol_name)
    if ltp is not None:
        return ltp

    depth = fyers_service.get_market_depth(symbol_name)
    if depth and not depth.get("error"):
        price_key = "bid_price" if side == 1 else "ask_price"
        price = depth.get(price_key)
        if price is not None and float(price) > 0:
            return float(price)

    return None


def _release_position(pos: OpenPosition) -> None:
    global _funds_changed_at
    with _lock:
        _positions.pop(pos.trade_id, None)
    _funds_changed_at = time.monotonic()
    _position_mismatch.pop(pos.trade_id, None)
    _position_mismatch_hits.pop(pos.trade_id, None)
    _retry_at.pop((pos.trade_id, "EXIT"), None)
    _exit_errors.pop(pos.trade_id, None)


def _close_position_with_logs(pos: OpenPosition, reason: str) -> dict | None:
    """
    Get out of the position. Returns the closed trade, or None while shares or
    orders are still live — the trade then stays open and every tick continues here.
    """
    existing = repository.get_trade(pos.trade_id)
    if existing and existing.get("exit_time"):
        return existing

    if not pos.exit_pending_reason:
        pos.exit_pending_reason = reason
        repository.merge_trade_details(pos.trade_id, {"exit_pending_reason": reason})
    reason = pos.exit_pending_reason

    if _is_pending_entry(pos):
        order = _cancel_entry(pos, reason)
        if order is None:
            return None
        qty = _entry_filled_qty(pos, order)
        if qty is None:
            return None
        if qty == 0:
            return _close_unfilled_entry(pos, reason, order)
        _record_entry_fill(pos, order, qty)

    return _advance_exit(pos)


def _advance_exit(pos: OpenPosition) -> dict | None:
    """One step of an exit: clear the legs, sell what is left, confirm, close."""
    exit_side = -pos.side
    exit_order = order_manager.latest(pos.trade_id, "EXIT")
    in_flight = bool(exit_order and exit_order["status"] in order_manager.ACTIVE)
    waiting_retry = time.monotonic() < _retry_at.get((pos.trade_id, "EXIT"), 0.0)
    legs = [
        (label, order_id)
        for label, order_id in (("TARGET", pos.target_order_id), ("SL", pos.sl_order_id))
        if order_id
    ]

    if waiting_retry and not in_flight:
        # Between retries only the restored stop loss can trade.
        if not legs:
            return None
        order_manager.read_states([order_id for _, order_id in legs])
        if order_manager.exited_qty(pos.trade_id) < pos.quantity:
            return None

    # Legs go before any market exit, or a stale leg could open a new position.
    cancels: dict = {}
    stuck: list[tuple[str, str]] = []
    if not in_flight:
        for label, order_id in legs:
            result = _cancel_leg(pos, label, order_id, track_orphan=False)
            cancels[label] = result
            if result["confirmed"]:
                if label == "TARGET":
                    pos.target_order_id = None
                else:
                    pos.sl_order_id = None
            else:
                stuck.append((label, order_id))
        # A leg whose reply was lost might be live too.
        unknown = [
            r
            for r in order_manager.unresolved_orders()
            if r["trade_id"] == pos.trade_id and r["purpose"] in ("TARGET", "SL")
        ]
        if stuck or unknown:
            pos.leg_cancel_failures += 1
            _exit_errors[pos.trade_id] = "exit order cancel not confirmed"
            if pos.leg_cancel_failures < LEG_CANCEL_BLOCK_TICKS:
                return None
            # Do not hold a losing position hostage to a cancel that never confirms:
            # exit now, keep chasing the leg, and flatten it if it ever trades.
            for label, order_id in stuck:
                _register_orphan_leg(pos, label, order_id, cancels[label])
            pos.target_order_id = None
            pos.sl_order_id = None

    for _ in range(3):
        left = pos.quantity - order_manager.exited_qty(pos.trade_id)
        if left <= 0:
            _flatten_over_exit(
                pos.trade_id, pos.symbol_name, pos.side, pos.quantity,
                "exit orders sold more than the position",
            )
            return _finish_exit(pos, cancels)

        if not in_flight:
            held = _held_at_broker(pos)
            if held == 0:
                return _finish_exit(pos, cancels, already_flat=True)
            if held is not None:
                left = min(left, held)

        step = _step_market_order(
            pos.trade_id, "EXIT", pos.symbol_name, exit_side, left
        )
        in_flight = False
        if step.get("response") is not None:
            repository.merge_trade_details(
                pos.trade_id,
                {
                    "exit_api_request": step.get("request"),
                    "exit_api_response": step.get("response"),
                },
            )
        if step["state"] == "waiting":
            return None
        if step["state"] == "rejected":
            _report_rejected_exit(pos, step, left)
            return None
    return None


def _held_at_broker(pos: OpenPosition) -> int | None:
    """
    Shares of this trade still held per Fyers, or None when that cannot be trusted.
    Zero is only believed if Fyers also shows our entry and says it twice, because
    acting on a false zero would abandon a live position.
    """
    held = None
    for attempt in range(2):
        info = fyers_service.fetch_net_position(pos.symbol_name)
        if not info.get("ok") or not info.get("found"):
            return None
        entered = info["buy_qty"] if pos.side == 1 else info["sell_qty"]
        if entered < pos.quantity:
            return None
        held = max(int(round(info["net"] * pos.side)), 0)
        if held > 0:
            return held
        if attempt == 0:
            time.sleep(FLAT_CONFIRM_DELAY_SEC)
    return held


def _report_rejected_exit(pos: OpenPosition, step: dict, left: int) -> None:
    order = step["order"]
    why = order.get("message") or "no reason given"
    _exit_errors[pos.trade_id] = str(why)
    _log_order(
        pos.symbol_name,
        "SELL" if pos.side == 1 else "BUY",
        f"EXIT_{pos.exit_pending_reason}_REJECTED",
        None,
        left,
        stop_loss=pos.stop_loss_price,
        target=pos.target_price,
    )
    _log_app(
        f"EXIT REJECTED on {pos.symbol_name}: {left} shares still open "
        f"(attempt {step['attempts']}, retry in {step['retry_in']}s) — {why}",
        {"trade_id": pos.trade_id, "client_key": order["client_key"]},
    )
    print(
        f"[EXIT] {pos.symbol_name} exit REJECTED ({why}) — trade stays open, "
        f"retry in {step['retry_in']}s",
        flush=True,
    )
    if step["attempts"] >= EXIT_RESTORE_SL_AFTER and not pos.sl_order_id:
        _restore_stop_loss(pos, left)


def _restore_stop_loss(pos: OpenPosition, quantity: int) -> None:
    """Exits keep failing: put a stop loss back so the shares are not naked."""
    exit_side = -pos.side
    trigger = fyers_service.round_to_tick(pos.stop_loss_price)
    order = order_manager.submit(
        pos.trade_id, "SL", pos.symbol_name, exit_side, quantity,
        trigger_price=trigger,
    )
    pos.sl_order_id = _live_order_id(order)
    _log_app(
        f"Stop loss {'restored' if pos.sl_order_id else 'could not be restored'} for "
        f"{quantity} {pos.symbol_name} while the exit is retried",
        {"trade_id": pos.trade_id, "response": order.get("response")},
    )


def _finish_exit(
    pos: OpenPosition, leg_cancels: dict, already_flat: bool = False
) -> dict | None:
    """All shares are confirmed out: record the real average price and close."""
    fills = order_manager.exit_fills(pos.trade_id)
    pos.target_order_id = None
    pos.sl_order_id = None

    # One leg did the whole exit: record it as that leg.
    if fills and fills[0]["purpose"] != "EXIT" and fills[0]["filled_qty"] >= pos.quantity:
        label = fills[0]["purpose"]
        return _close_position_from_leg(
            pos, label,
            {"id": fills[0]["order_id"], "traded_price": fills[0]["avg_price"],
             "filled_qty": fills[0]["filled_qty"]},
            leg_cancels,
        )

    reason = pos.exit_pending_reason or "SESSION"
    estimate = _resolve_exit_price(pos.symbol_name, pos.side, pos.entry_price)
    estimate = float(estimate or pos.entry_price)
    left, value, estimated = pos.quantity, 0.0, False
    for fill in fills:
        qty = min(int(fill["filled_qty"]), left)
        estimated = estimated or not fill["avg_price"]
        value += qty * float(fill["avg_price"] or estimate)
        left -= qty
    if left > 0:
        estimated = True
        value += left * estimate
    exit_price = round(value / pos.quantity, 4)

    exit_status = "RECONCILED" if already_flat else "FILLED"
    pnl = repository.calc_trade_pnl(pos.side, pos.entry_price, exit_price, pos.quantity)
    status = f"EXIT_{reason}_{exit_status}"
    note = (
        " — FYERS shows no shares left; price is an estimate"
        if already_flat
        else " (price estimated)" if estimated else ""
    )
    _log_app(
        f"{status} {pos.side_label} {pos.symbol_name} @ {exit_price:.2f} "
        f"pnl={pnl:.2f}{note}",
        {"position": asdict(pos), "fills": fills, "pnl": pnl},
    )
    _log_order(
        pos.symbol_name,
        "SELL" if pos.side == 1 else "BUY",
        status,
        exit_price,
        pos.quantity,
        stop_loss=pos.stop_loss_price,
        target=pos.target_price,
    )
    trade = repository.close_trade(
        trade_id=pos.trade_id,
        exit_price=exit_price,
        exit_reason=reason,
        exit_status=exit_status,
        pnl=pnl,
        exit_time=_now_market().strftime("%Y-%m-%d %H:%M:%S"),
        details_update={
            "exit_leg_cancels": leg_cancels or None,
            "exit_via": "market_order",
            "exit_price_estimated": estimated,
            # Entries stay locked until an entry index closes a candle after this.
            "index_exit_at": (
                index_scanner_service.now_text() if reason == "INDEX_EXIT" else None
            ),
        },
    )
    if trade:
        _print_trade_result(trade)
    _release_position(pos)
    return trade


def _exit_trade(pos: OpenPosition, reason: str) -> bool:
    """One exit step; True once the trade is closed."""
    with _tick_lock:
        if _close_position_with_logs(pos, reason):
            _release_position(pos)
            return True
    return False


def square_off_all_open_trades(exit_reason: str = "EOD") -> list[int]:
    """
    Close every open trade today. Returns only the trades that really closed: a
    rejected or unconfirmed exit stays open and is retried by the engine.
    """
    with _tick_lock:
        # One stuck exit must not keep the other trade open.
        return [
            pos.trade_id
            for pos in _sync_positions_from_db()
            if _exit_trade(pos, exit_reason)
        ]


def _is_pending_entry(pos: OpenPosition) -> bool:
    return pos.entry_status in ENTRY_WORKING_STATUSES


def _pending_entry_still_in_band(pos: OpenPosition, ltp: float | None) -> bool:
    """Keep the resting limit only while live LTP is still inside the VWAP band."""
    if ltp is None:
        return True
    sym = repository.get_symbol_by_name(pos.symbol_name)
    if sym:
        range_down, range_up = fyers_service.symbol_entry_ranges(sym)
    else:
        range_down = float(
            pos.entry_range_down_pct
            if pos.entry_range_down_pct is not None
            else (pos.entry_buffer_pct or fyers_service.DEFAULT_RANGE_DOWN_PCT)
        )
        range_up = float(
            pos.entry_range_up_pct
            if pos.entry_range_up_pct is not None
            else fyers_service.DEFAULT_RANGE_UP_PCT
        )
    vwap = pos.vwap_value
    if _vwap_enabled():
        time_frame = sym["time_frame"] if sym else "5m"
        meta = fyers_service.get_vwap_with_meta(pos.symbol_name, time_frame)
        if meta and meta.get("vwap"):
            vwap = meta["vwap"]
    if vwap is None:
        low, high = pos.vwap_band_low, pos.vwap_band_high
        if low is None or high is None:
            return True
        return float(low) < float(ltp) < float(high)
    ok, _, _ = fyers_service.passes_vwap_band_filter(
        pos.side_label,
        vwap,
        ltp,
        range_down,
        range_up,
        require_direction=False,
    )
    return ok


def _cancel_entry(pos: OpenPosition, reason: str) -> dict | None:
    """
    Cancel the resting entry and return its finished order record, or None while
    Fyers has not confirmed it is finished (the reason is kept and retried).
    """
    order = order_manager.latest(pos.trade_id, "ENTRY")
    if order is None:
        # Trade saved but the app died before the order was even recorded.
        return {"status": order_manager.NOT_SENT, "filled_qty": 0, "order_id": None}
    if not pos.entry_cancel_reason:
        pos.entry_cancel_reason = reason
        repository.merge_trade_details(pos.trade_id, {"entry_cancel_reason": reason})
    order = order_manager.cancel_and_confirm(
        order, LEG_CANCEL_ATTEMPTS, LEG_CANCEL_RETRY_DELAY_SEC
    )
    if order["status"] in order_manager.ACTIVE:
        note = f"entry-cancel-{pos.trade_id}"
        if note not in _reported:
            _reported.add(note)
            _log_app(
                f"Entry order on {pos.symbol_name} not confirmed cancelled — "
                "still tracking it, retrying every tick",
                {"trade_id": pos.trade_id, "client_key": order["client_key"]},
            )
        return None
    return order


def _entry_filled_qty(pos: OpenPosition, order: dict) -> int | None:
    """Shares the finished entry really got. None = cannot tell yet."""
    filled = int(order["filled_qty"] or 0)
    if filled or order["status"] != order_manager.NOT_SENT or not order.get("client_key"):
        return filled
    if order.get("message") == "Fyers not connected":
        return 0
    # Fyers never listed the order. Make sure no shares arrived before writing it off.
    info = fyers_service.fetch_net_position(pos.symbol_name)
    if not info.get("ok"):
        return None
    if not info.get("found"):
        return 0
    return min(max(int(round(info["net"] * pos.side)), 0), pos.quantity)


def _record_entry_fill(pos: OpenPosition, order: dict, quantity: int) -> None:
    """Make the trade match what was really bought: quantity, price, SL and target."""
    global _funds_changed_at
    _funds_changed_at = time.monotonic()
    for _ in range(3):
        # The average price can trail the fill by a moment.
        if order.get("avg_price") or not order.get("order_id"):
            break
        time.sleep(PARTIAL_POLL_SEC)
        states = order_manager.read_states([order["order_id"]])
        if not states.get("error"):
            order = order_manager.get(order["client_key"]) or order

    ordered = pos.quantity
    fill_price = float(order.get("avg_price") or pos.entry_price)
    sl_price, tgt_price = _calc_sl_target(
        fill_price, pos.side, pos.stop_loss_pct, pos.target_pct
    )
    sl_price = fyers_service.round_to_tick(sl_price)
    tgt_price = fyers_service.round_to_tick(tgt_price)
    with _lock:
        pos.entry_status = "FILLED"
        pos.entry_price = fill_price
        pos.quantity = quantity
        pos.stop_loss_price = sl_price
        pos.target_price = tgt_price
        pos.entry_order_id = order.get("order_id") or pos.entry_order_id
        pos.entry_cancel_reason = None
        pos.filled_at = index_scanner_service.now_text()
    repository.update_trade_levels(
        pos.trade_id, sl_price, tgt_price, fill_price,
        entry_status="FILLED", quantity=quantity,
    )
    repository.merge_trade_details(
        pos.trade_id,
        {
            "entry_fill_price": fill_price,
            "entry_order_id": pos.entry_order_id,
            "entry_cancel_reason": None,
            "entry_filled_at": pos.filled_at,
            "ordered_quantity": ordered,
            "order_quantity": quantity,
            "order_value": round(quantity * fill_price, 2),
        },
    )
    partial = quantity < ordered
    _log_order(
        pos.symbol_name,
        pos.side_label,
        "ENTRY_PARTIAL" if partial else "ENTRY_FILLED",
        fill_price,
        quantity,
        stop_loss=sl_price,
        target=tgt_price,
        order_type="LIMIT",
    )
    _log_app(
        f"ENTRY {'PARTLY FILLED' if partial else 'FILLED'} {pos.side_label} "
        f"{pos.symbol_name} {quantity}/{ordered} @ {fill_price:.2f}",
        {"trade_id": pos.trade_id, "entry_order_id": pos.entry_order_id, "order": order},
    )
    print(
        f"[ENTRY] {pos.symbol_name} filled {quantity}/{ordered} @ {fill_price:.2f}",
        flush=True,
    )


def _finish_entry(pos: OpenPosition, order: dict, reason: str) -> None:
    """The entry order is over: protect whatever it bought, or drop the trade."""
    qty = _entry_filled_qty(pos, order)
    if qty is None:
        return
    if qty > 0:
        _record_entry_fill(pos, order, qty)
        _place_exit_legs(pos, pos.entry_order_id, order)
        return
    if order["status"] == order_manager.REJECTED:
        reason = "REJECTED"
    _close_unfilled_entry(pos, reason, order)
    _release_position(pos)


def _reprice_remaining(pos: OpenPosition, order: dict) -> bool:
    """Move the unfilled part to the live ask (BUY) / bid (SELL), within the cap."""
    depth = fyers_service.get_market_depth(pos.symbol_name) or {}
    live = depth.get("ask_price" if pos.side == 1 else "bid_price")
    original = pos.entry_limit_price or pos.entry_price
    current = float(order.get("limit_price") or original)
    if depth.get("error") or not live or float(live) <= 0:
        return False
    slack = max(original * PARTIAL_MAX_CHASE_PCT / 100, fyers_service.TICK_SIZE)
    if pos.side == 1:
        cap = fyers_service.round_to_tick(original + slack + 1e-9, "down")
        price = min(fyers_service.round_to_tick(live), cap)
        better = price > current
    else:
        cap = fyers_service.round_to_tick(original - slack - 1e-9, "up")
        price = max(fyers_service.round_to_tick(live), cap)
        better = price < current
    if not better:
        return False
    meta = fyers_service.modify_order_price(order["order_id"], price)
    ok = fyers_service.is_order_successful(meta.get("response"))
    left = int(order["quantity"] - order["filled_qty"])
    _log_order(
        pos.symbol_name, pos.side_label,
        "ENTRY_REPRICED" if ok else "ENTRY_REPRICE_REJECTED",
        price, left, order_type="LIMIT",
    )
    _log_app(
        f"Entry on {pos.symbol_name}: {left} shares pending, price "
        f"{current:.2f} -> {price:.2f} ({'ok' if ok else 'rejected'})",
        {"trade_id": pos.trade_id, **meta},
    )
    return True


def _complete_partial_entry(pos: OpenPosition, order: dict) -> None:
    """
    Some shares are in and the rest is pending. If Fyers cancels the rest, leave it.
    If it is still pending, move it to the live price. After a few seconds cancel it,
    because the shares already bought have no stop loss until the entry is finished.
    """
    deadline = time.monotonic() + PARTIAL_FILL_WAIT_SEC
    reprices = 0
    last_reprice = -PARTIAL_REPRICE_GAP_SEC + time.monotonic()
    others_checked = time.monotonic()
    while order["status"] in order_manager.ACTIVE:
        now = time.monotonic()
        if now >= deadline or _closing.is_set() or _stop_event.is_set():
            finished = _cancel_entry(pos, "UNFILLED")
            if finished is None:
                return
            order = finished
            break
        if (
            reprices < PARTIAL_MAX_REPRICES
            and now - last_reprice >= PARTIAL_REPRICE_GAP_SEC
            and _reprice_remaining(pos, order)
        ):
            reprices += 1
            last_reprice = now
        if now - others_checked >= OTHER_TRADES_CHECK_SEC:
            others_checked = now
            for other in _open_positions():
                if other is not pos and other.entry_status == "FILLED":
                    _monitor_safely(other)
        time.sleep(PARTIAL_POLL_SEC)
        order = order_manager.refresh(order)
    _finish_entry(pos, order, "UNFILLED")


def _close_unfilled_entry(
    pos: OpenPosition, reason: str, cancel_meta: dict | None = None
) -> dict | None:
    """Drop a resting limit with no position and no P&L."""
    existing = repository.get_trade(pos.trade_id)
    if existing and existing.get("exit_time"):
        return existing

    _log_order(
        pos.symbol_name,
        pos.side_label,
        "ENTRY_CANCELLED",
        pos.entry_limit_price or pos.entry_price,
        pos.quantity,
        stop_loss=pos.stop_loss_price,
        target=pos.target_price,
        order_type="LIMIT",
    )
    _log_app(
        f"ENTRY_CANCELLED {pos.side_label} {pos.symbol_name} ({reason})",
        {"trade_id": pos.trade_id, "cancel": cancel_meta},
    )
    print(
        f"[ENTRY] {pos.symbol_name} unfilled LIMIT cancelled ({reason})",
        flush=True,
    )
    return repository.close_trade(
        trade_id=pos.trade_id,
        exit_price=pos.entry_price,
        exit_reason=reason,
        exit_status="CANCELLED",
        pnl=0.0,
        details_update={
            "exit_via": "unfilled_limit",
            "entry_cancel": cancel_meta,
        },
    )


def _monitor_pending_entry(pos: OpenPosition) -> None:
    order = order_manager.latest(pos.trade_id, "ENTRY")
    if order:
        order = order_manager.refresh(order)
        if order["order_id"] and not pos.entry_order_id:
            pos.entry_order_id = order["order_id"]
            repository.merge_trade_details(
                pos.trade_id, {"entry_order_id": pos.entry_order_id}
            )
    if order and order["status"] not in order_manager.ACTIVE:
        _finish_entry(pos, order, pos.entry_cancel_reason or "UNFILLED")
        return
    if order and order["filled_qty"] > 0 and not pos.entry_cancel_reason:
        _complete_partial_entry(pos, order)
        return

    ltp = fyers_service.get_ltp(pos.symbol_name)
    if (
        order is None
        or pos.entry_cancel_reason
        or not _pending_entry_still_in_band(pos, ltp)
    ):
        finished = _cancel_entry(pos, pos.entry_cancel_reason or "UNFILLED")
        if finished:
            _finish_entry(pos, finished, pos.entry_cancel_reason or "UNFILLED")


def _monitor_safely(pos: OpenPosition, states: dict | None = None) -> None:
    """A failure in one trade must not stop the other from being watched."""
    try:
        _monitor_position(pos, states)
    except Exception as e:
        _log_app(
            f"Error while monitoring {pos.symbol_name}: {e}", {"trade_id": pos.trade_id}
        )


def _monitor_all_positions() -> None:
    positions = _sync_positions_from_db()
    states = None
    if len(positions) > 1:
        # One orderbook read for all trades keeps us inside the FYERS request limits.
        ids = [
            i for p in positions for i in (p.target_order_id, p.sl_order_id) if i
        ]
        states = order_manager.read_states(ids) if ids else None
    for pos in positions:
        _monitor_safely(pos, states)


def _monitor_position(pos: OpenPosition, states: dict | None = None) -> None:
    saved = repository.get_trade(pos.trade_id)
    if saved and saved.get("exit_time"):
        _release_position(pos)
        return

    if pos.exit_pending_reason:
        _exit_trade(pos, pos.exit_pending_reason)
        return

    if _is_pending_entry(pos):
        _monitor_pending_entry(pos)
        return

    # Exits sitting at the broker: a fill on one leg cancels the other.
    # Anything less than a full bracket still needs the local price check below.
    if pos.target_order_id or pos.sl_order_id:
        legs = _monitor_exit_legs(pos, states)
        if legs == "closed":
            return
        reason = _stuck_stop_reason(pos) if legs == "covered" else _local_exit_reason(pos)
    else:
        reason = _local_exit_reason(pos)
    if reason:
        _exit_trade(pos, reason)
        return
    _check_index_exit(pos)


def _local_exit_reason(pos: OpenPosition) -> str | None:
    """SL / target judged on the live price, for exits not parked at the broker."""
    ltp = _resolve_exit_price(pos.symbol_name, pos.side, pos.entry_price)
    if ltp is None:
        return None
    if (ltp - pos.stop_loss_price) * pos.side <= 0:
        return "SL"
    if (ltp - pos.target_price) * pos.side >= 0:
        return "TARGET"
    return None


def _stuck_stop_reason(pos: OpenPosition) -> str | None:
    """
    Backup for a stop loss at the broker that has not sold: "SL" once the live price
    has stayed past the stop for SL_BACKUP_SEC. Call after the legs were read.
    """
    ltp = _resolve_exit_price(pos.symbol_name, pos.side, pos.entry_price)
    if ltp is None:
        return None
    if (ltp - pos.stop_loss_price) * pos.side > 0:
        pos.past_stop_since = None
        return None
    now = time.monotonic()
    if pos.past_stop_since is None:
        pos.past_stop_since = now
    if now - pos.past_stop_since < SL_BACKUP_SEC:
        return None
    if pos.leg_poll_errors or pos.leg_missing:
        return None  # the stop may have sold already; wait until Fyers can be read
    _log_app(
        f"STOP LOSS NOT FILLED on {pos.symbol_name}: price {ltp:.2f} is past "
        f"{pos.stop_loss_price:.2f} — cancelling it and exiting at market",
        {"trade_id": pos.trade_id, "sl_order_id": pos.sl_order_id, "ltp": ltp},
    )
    return "SL"


def _check_index_exit(pos: OpenPosition) -> None:
    """Close the trade when every exit index has turned against it."""
    hit, info = index_scanner_service.evaluate_index_exit(
        pos.side_label, pos.filled_at or pos.opened_at
    )
    if not hit:
        return
    snapshot = index_scanner_service.gate_snapshot(info)
    repository.merge_trade_details(pos.trade_id, {"index_exit_gate": snapshot})
    message = (
        f"INDEX EXIT: closing {pos.side_label} {pos.symbol_name} - "
        f"{_describe_candles(info['symbols'])}"
    )
    print(f"[{message}]", flush=True)
    _log_app(message, {"trade_id": pos.trade_id, "index_exit_gate": snapshot})
    _exit_trade(pos, "INDEX_EXIT")


def _log_scanner_state(tick_ts: str, allowed: str | None, info: dict) -> None:
    global _last_scanner_bias

    bias_label = allowed or "NEUTRAL"
    print(
        (
            f"[SCANNER {tick_ts}] buy={info.get('buy_count', 0)} "
            f"sell={info.get('sell_count', 0)} none={info.get('none_count', info.get('flat_count', 0))} "
            f"missing={info.get('missing', 0)} total={info.get('total', 0)} "
            f"majority_need={info.get('majority', 0)} bias={bias_label}"
            + (f" -> only {allowed} entries" if allowed else " -> no entries")
        ),
        flush=True,
    )

    if allowed != _last_scanner_bias:
        _last_scanner_bias = allowed
        if allowed:
            _log_app(
                f"Scanner depth majority -> {allowed} "
                f"({info.get('buy_count')} BUY / {info.get('sell_count')} SELL, "
                f"need {info.get('majority')} of {info.get('total')})",
                info,
            )
        elif info.get("total"):
            _log_app(
                "Scanner neutral — neither side reached majority, entries paused",
                info,
            )


def _scan_for_entry():
    global _last_signal

    if not _entry_slot_open():
        blocked_key = f"WAITING_{_open_symbols()}"
        if _last_signal != blocked_key:
            _last_signal = blocked_key
            print(
                f"[ENTRY BLOCKED] Open trade in {_open_symbols()} — "
                "no new entries for now",
                flush=True,
            )
        return

    if not repository.can_take_more_trades():
        if _last_signal != "MAX_TRADES_REACHED":
            _last_signal = "MAX_TRADES_REACHED"
            settings = repository.get_strategy_settings()
            taken = repository.count_trades_today()
            _log_app(
                f"Max trades reached for day ({taken}/{settings['max_trades']}).",
                {"trades_taken_today": taken, "max_trades": settings["max_trades"]},
            )
        return

    if _has_unsettled_orders():
        if _last_signal != "PENDING_LEG_CANCEL":
            _last_signal = "PENDING_LEG_CANCEL"
            print(
                "[ENTRY BLOCKED] An earlier order is not settled at the broker — "
                "no new entries until it is",
                flush=True,
            )
        return

    symbols = repository.list_symbols()
    if not symbols:
        return

    tick_ts = market_tz.now_ist().strftime("%H:%M:%S")
    scanner_bias, scanner_info = scanner_service.get_live_bias()
    _log_scanner_state(tick_ts, scanner_bias, scanner_info)

    if scanner_info.get("total") and scanner_bias is None:
        if _last_signal != "SCANNER_NEUTRAL":
            _last_signal = "SCANNER_NEUTRAL"
        return

    symbol_names = [s["symbol_name"] for s in symbols]
    ws_active = fyers_service.is_market_ws_active()
    refreshed = fyers_service.tick_depth_refresh(symbol_names)
    traded_today = repository.symbols_traded_today()

    candidates: list[dict] = []

    for sym in symbols:
        name = sym["symbol_name"]
        already_traded = name.upper() in traded_today
        depth = fyers_service.get_market_depth(name)
        if not depth:
            wait_msg = (
                "waiting for websocket feed"
                if ws_active
                else "waiting for cache (1 symbol/sec REST refresh)"
            )
            print(f"[DEPTH {tick_ts}] {name}: {wait_msg}", flush=True)
            continue

        if depth.get("error"):
            print(
                f"[DEPTH {tick_ts}] {name}: error={depth.get('error')}",
                flush=True,
            )
            continue

        if not fyers_service.has_book_totals(depth):
            print(
                f"[DEPTH {tick_ts}] {name}: waiting for book totals (REST 1/sec)",
                flush=True,
            )
            continue

        if depth.get("source") == "websocket":
            cache_note = f" ws age={depth.get('cache_age_sec', '?')}s"
        elif name == refreshed:
            cache_note = " fresh"
        else:
            cache_note = f" cached={depth.get('cache_age_sec', '?')}s"

        bid_qty = float(depth["bid_qty"])
        ask_qty = float(depth["ask_qty"])
        bid_price = float(depth["bid_price"])
        ask_price = float(depth["ask_price"])
        volume_diff = float(sym["volume_difference"])
        sell_diff = ask_qty - bid_qty
        buy_diff = bid_qty - ask_qty

        signal = _evaluate_signal(bid_qty, ask_qty, volume_diff)
        scanner_ok = bool(
            signal
            and (not scanner_info.get("total") or signal == scanner_bias)
        )
        vwap_ok = False
        vwap_note = ""
        if signal and scanner_ok:
            if _vwap_enabled():
                vwap_ok, crossover = _vwap_allows_entry(sym, signal)
                if crossover:
                    vwap_note = (
                        f" vwap={crossover.get('vwap')} ltp={crossover.get('ltp')} "
                        f"band={crossover.get('vwap_band_low')}-"
                        f"{crossover.get('vwap_band_high')} "
                        f"range={crossover.get('entry_range_down_pct')}-"
                        f"{crossover.get('entry_range_up_pct')}% "
                        f"prev_close={crossover.get('prev_close')} "
                        f"band_ok={vwap_ok}"
                    )
                else:
                    vwap_note = " vwap=NA"
            else:
                vwap_ok = True
                vwap_note = " vwap=off"
        elif signal and not scanner_ok:
            vwap_note = f" scanner={scanner_bias or 'NEUTRAL'} blocks {signal}"
        if already_traded:
            vwap_note += " traded=today"

        print(
            (
                f"[DEPTH {tick_ts}] {name}{cache_note} "
                f"bid_p={bid_price:.2f} ask_p={ask_price:.2f} "
                f"book_buy={bid_qty:.0f} book_sell={ask_qty:.0f} "
                f"sell_diff={sell_diff:.0f} buy_diff={buy_diff:.0f} "
                f"threshold={volume_diff:.0f} tf={sym['time_frame']} "
                f"signal={signal or 'NONE'}{vwap_note}"
            ),
            flush=True,
        )

        if already_traded:
            continue

        candidate = _entry_candidate(
            sym, depth, scanner_bias, int(scanner_info.get("total") or 0)
        )
        if candidate:
            candidates.append(candidate)

    if not candidates:
        return

    # Pick strongest volume imbalance among symbols that pass depth (+ optional VWAP).
    best = max(candidates, key=lambda c: c["margin"])
    sym = best["sym"]
    signal = best["signal"]
    depth = best["depth"]

    fresh = fyers_service.fetch_market_depth_immediate(sym["symbol_name"])
    if not fresh or fresh.get("error") or not fyers_service.has_book_totals(fresh):
        fresh = fyers_service.get_market_depth(sym["symbol_name"])
    recheck = _entry_candidate(
        sym, fresh or {}, scanner_bias, int(scanner_info.get("total") or 0)
    )
    if not recheck or recheck["signal"] != signal:
        print(
            f"[ENTRY] {sym['symbol_name']}: live depth is not {signal} — skipped",
            flush=True,
        )
        return
    depth = recheck["depth"]
    signal = recheck["signal"]

    scanner_ok, gate_info = scanner_service.evaluate_scanner_gate(signal)
    if not scanner_ok:
        gate_key = f"SCANNER_BLOCK_{signal}"
        if _last_signal != gate_key:
            _last_signal = gate_key
            print(
                f"[SCANNER BLOCK] {signal} blocked — live bias is "
                f"{gate_info.get('allowed_signal') or 'NEUTRAL'} "
                f"(buy={gate_info.get('buy_count')} sell={gate_info.get('sell_count')})",
                flush=True,
            )
        return

    # Last gate before the order: every index's last closed candle must match.
    index_ok, index_info = index_scanner_service.evaluate_index_gate(signal)
    if not index_ok:
        _report_index_block(signal, sym["symbol_name"], index_info)
        return
    _clear_index_block()

    _log_app(
        f"Signal {signal} on {sym['symbol_name']}: "
        f"book_buy={depth['bid_qty']} book_sell={depth['ask_qty']} "
        f"need>={sym['volume_difference']}",
        {"depth": depth, "candidates": [c["sym"]["symbol_name"] for c in candidates]},
    )
    _enter_trade(sym, signal, depth, index_gate=index_info)


def _report_index_block(signal: str, symbol_name: str, info: dict) -> None:
    global _last_signal, _last_index_block_key

    rows = info.get("symbols") or []
    blocked_by = info.get("blocked_by")
    key = (
        signal,
        blocked_by,
        tuple(
            (r.get("symbol_name"), r.get("time_frame"), r.get("status"), r.get("candle_start"))
            for r in rows
        ),
    )
    _last_signal = f"INDEX_BLOCK_{signal}"
    if key == _last_index_block_key:
        return
    _last_index_block_key = key
    need = "GREEN" if signal == "BUY" else "RED"
    why = blocked_by or f"need all {need}"
    message = f"INDEX BLOCK: {signal} on {symbol_name} not sent - {why}"
    if rows:
        message += f"; {_describe_candles(rows)}"
    print(f"[{message}]", flush=True)
    _log_app(
        message,
        {
            "signal": signal,
            "symbol": symbol_name,
            "index_gate": index_scanner_service.gate_snapshot(info),
        },
    )


def _describe_candles(rows: list[dict]) -> str:
    parts = []
    for r in rows:
        window = r.get("time_frame") or ""
        if r.get("candle_start") and r.get("candle_end"):
            window += f", {r['candle_start']}-{r['candle_end']}"
        parts.append(f"{r.get('display_name')} ({window}) {str(r.get('status')).upper()}")
    return ", ".join(parts)


def _clear_index_block() -> None:
    global _last_index_block_key
    _last_index_block_key = None


def _try_relogin() -> None:
    """Shares or orders are live but the API session is gone: get it back."""
    global _last_relogin
    if time.monotonic() - _last_relogin < RELOGIN_INTERVAL_SEC:
        return
    _last_relogin = time.monotonic()
    ok, err, _ = fyers_service.login_from_csv()
    repository.set_api_connected(ok)
    _log_app(
        "Re-login to manage the open position "
        + ("succeeded" if ok else f"failed: {err}")
    )


def _tick():
    global _last_tick_at, _last_balance_at

    settings = repository.get_strategy_settings()
    if not settings.get("is_running"):
        return

    _last_tick_at = _now_market().strftime("%Y-%m-%d %H:%M:%S")

    if not fyers_service.is_connected():
        if "not-connected" not in _reported:
            _reported.add("not-connected")
            _log_app("Engine paused — Fyers not connected")
        if _needs_attention():
            _try_relogin()
        return
    _reported.discard("not-connected")

    _process_pending_leg_cancels()
    _resolve_unknown_orders()
    _process_flattens()

    if _closing.is_set():
        square_off_all_open_trades(_closing_reason)
        if not _needs_attention():
            _finish_stop()
        return

    if not _in_trading_window(settings["start_time"], settings["stop_time"]):
        if (
            _at_or_past_stop_time(settings["stop_time"])
            and repository.has_open_trade()
        ):
            _square_off_all_open_positions("EOD")
        return

    # Judged before monitoring too: a trade that closes in this tick frees its slot
    # from the next tick on.
    had_trades = bool(_sync_positions_from_db())
    slot_open = _entry_slot_open()
    if had_trades:
        _monitor_all_positions()
        _check_position_matches()
    if slot_open and _entry_slot_open():
        if time.monotonic() - _last_balance_at >= BALANCE_REFRESH_SEC:
            _last_balance_at = time.monotonic()
            fyers_service.fetch_balance()
        _scan_for_entry()

    if time.monotonic() - _last_reconcile >= RECONCILE_INTERVAL_SEC:
        _run_reconcile()


def _wait_for_next_tick(stop_event: threading.Event) -> None:
    """1s between ticks; sooner on an order update or while an entry is filling."""
    positions = _open_positions()
    if not positions:
        stop_event.wait(1.0)
        return
    delay = 1.0
    for pos in positions:
        if not _is_pending_entry(pos):
            continue
        opened = datetime.strptime(pos.opened_at, "%Y-%m-%d %H:%M:%S")
        age = (_now_market().replace(tzinfo=None) - opened).total_seconds()
        if age < PARTIAL_FILL_WAIT_SEC:
            delay = FAST_POLL_SEC
    if not stop_event.wait(0.15):
        fyers_order_ws.activity.wait(delay - 0.15)


def _run_loop(stop_event: threading.Event):
    global _thread
    _log_app("Strategy engine thread started")
    while not stop_event.is_set():
        fyers_order_ws.activity.clear()
        try:
            with _tick_lock:
                if not stop_event.is_set():
                    _tick()
        except Exception as e:
            _log_app(f"Engine tick error: {e}")
        if not stop_event.is_set():
            _wait_for_next_tick(stop_event)
    _log_app("Strategy engine thread stopped")
    with _lock:
        if _thread is threading.current_thread():
            _thread = None


def _square_off_all_open_positions(reason: str) -> None:
    """Exit every open position for today — broker-filled or paper (rejected entry)."""
    square_off_all_open_trades(reason)


def _start_thread() -> None:
    global _thread, _stop_event
    _stop_event = threading.Event()
    _thread = threading.Thread(
        target=_run_loop, args=(_stop_event,), name="strategy-engine", daemon=True
    )
    _thread.start()


def start() -> tuple[bool, str]:
    if not fyers_service.is_connected():
        return False, "Login to Fyers API first."

    symbols = repository.list_symbols()
    if not symbols:
        return False, "Add at least one symbol before starting."

    fyers_service.sync_market_websocket()

    if _closing.is_set():
        return False, "Still closing the previous position. Wait until it is flat."
    if is_engine_running():
        return False, "Strategy engine is already running."

    with _tick_lock:
        stale = repository.finalize_stale_open_trades()
        if stale:
            _log_app(
                f"Cleared {len(stale)} stale open trade(s) before session start",
                {"trade_ids": stale},
            )

        _sync_positions_from_db()
        _run_reconcile()

        repository.set_strategy_running(True)
        _start_thread()
    _log_app("Strategy started via engine")
    return True, ""


def _finish_stop() -> None:
    """Everything is flat and settled: actually shut down."""
    global _logout_when_flat
    logout, _logout_when_flat = _logout_when_flat, False
    _stop_event.set()
    fyers_order_ws.activity.set()
    _closing.clear()
    repository.set_strategy_running(False)
    reset_session_state()
    if logout:
        fyers_service.reset_session_state()
        repository.set_api_connected(False)
    _log_app("Strategy stopped via engine")


def stop(
    square_off: bool = True,
    exit_reason: str = "SESSION",
    logout_when_flat: bool = False,
) -> tuple[bool, str]:
    """
    Stop trading. Returns (True, "") once flat and shut down. Returns (False, why)
    when an exit was rejected or is unconfirmed: new entries are blocked, but the
    engine stays logged in and keeps retrying, then shuts itself down.
    """
    global _closing_reason, _logout_when_flat

    _closing_reason = exit_reason
    _logout_when_flat = _logout_when_flat or logout_when_flat
    _closing.set()  # before the lock, so an entry in progress gives up its wait
    with _tick_lock:
        if square_off:
            if fyers_service.is_connected():
                _process_pending_leg_cancels()
                _resolve_unknown_orders()
                square_off_all_open_trades(exit_reason)
                _process_flattens()
            if _needs_attention():
                repository.set_strategy_running(True)
                if not is_engine_running():
                    _start_thread()
                message = " ".join(get_alerts()) or "Position is still being closed."
                _log_app(f"Stop is waiting for the position to close: {message}")
                return False, message
        thread = _thread
        _finish_stop()

    if thread and thread is not threading.current_thread() and thread.is_alive():
        thread.join(timeout=3.0)
    return True, ""


def is_closing() -> bool:
    return _closing.is_set()


def resume_unfinished_exit() -> bool:
    """After a restart: carry on with an exit that was not confirmed before it."""
    if is_engine_running() or _closing.is_set() or not fyers_service.is_connected():
        return False
    trades = repository.list_open_trades_today()
    unfinished = [t for t in trades if t.get("exit_pending_reason")]
    if unfinished and len(unfinished) < len(trades):
        # The other trade is healthy: finish only the exit that was under way.
        with _tick_lock:
            for pos in _sync_positions_from_db():
                if pos.exit_pending_reason:
                    _exit_trade(pos, pos.exit_pending_reason)
        return True
    reason = unfinished[0]["exit_pending_reason"] if unfinished else None
    if not reason:
        if trades or not (_open_flattens() or order_manager.active_orders()):
            return False
        _run_reconcile()
        if not _has_unsettled_orders():
            return False
    _log_app("Resuming an exit that was not finished before the restart")
    stop(exit_reason=reason or "SESSION")
    return True


def reset_session_state() -> None:
    """Clear in-memory strategy flags after Stop."""
    global _last_signal, _last_tick_at, _thread, _last_scanner_bias
    global _last_index_block_key, _funds_changed_at

    _retry_at.clear()
    _exit_errors.clear()
    _reported.clear()
    _position_mismatch.clear()
    _position_mismatch_hits.clear()
    _funds_changed_at = float("-inf")
    with _lock:
        _positions.clear()
        _last_signal = None
        _last_scanner_bias = None
        _last_index_block_key = None
        _last_tick_at = None
        _thread = None
    fyers_service.clear_depth_cache()
