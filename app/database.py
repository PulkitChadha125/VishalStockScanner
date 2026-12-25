import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

_db_path: Path | None = None


def init_db(database_path: Path) -> None:
    global _db_path
    _db_path = database_path
    with get_connection() as conn:
        # WAL lets the API read while the engine writes; persists in the file.
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS symbol_settings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol_name TEXT NOT NULL,
                time_frame TEXT NOT NULL,
                volume_difference REAL NOT NULL DEFAULT 0,
                stop_loss_pct REAL NOT NULL,
                target_pct REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS order_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol_name TEXT NOT NULL,
                side TEXT NOT NULL,
                order_type TEXT NOT NULL,
                quantity REAL NOT NULL,
                price REAL,
                status TEXT NOT NULL,
                stop_loss REAL,
                target REAL,
                placed_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            );

            CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol_name TEXT NOT NULL,
                side TEXT NOT NULL,
                quantity REAL NOT NULL,
                entry_time TEXT NOT NULL,
                entry_price REAL NOT NULL,
                entry_status TEXT NOT NULL,
                exit_time TEXT,
                exit_price REAL,
                exit_reason TEXT,
                exit_status TEXT,
                stop_loss REAL,
                target REAL,
                pnl REAL
            );

            CREATE TABLE IF NOT EXISTS app_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                activity_type TEXT NOT NULL,
                description TEXT NOT NULL,
                page_path TEXT,
                element TEXT,
                details TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            );

            CREATE TABLE IF NOT EXISTS strategy_settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                start_time TEXT NOT NULL DEFAULT '09:30',
                stop_time TEXT NOT NULL DEFAULT '15:00',
                is_running INTEGER NOT NULL DEFAULT 0,
                api_connected INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS scanner_settings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol_name TEXT NOT NULL,
                time_frame TEXT NOT NULL,
                volume_difference REAL NOT NULL DEFAULT 0,
                prev_close REAL,
                prev_close_fetched_at TEXT
            );

            CREATE TABLE IF NOT EXISTS index_scanner_settings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol_name TEXT NOT NULL,
                display_name TEXT NOT NULL DEFAULT '',
                time_frame TEXT NOT NULL,
                purpose TEXT NOT NULL DEFAULT 'entry'  -- 'entry' or 'exit' filter
            );

            -- Every order this app sends, written BEFORE it is sent. client_key is the
            -- idempotency key and also travels to Fyers as the order tag.
            CREATE TABLE IF NOT EXISTS broker_orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                client_key TEXT NOT NULL UNIQUE,
                trade_id INTEGER,
                purpose TEXT NOT NULL,
                symbol_name TEXT NOT NULL,
                side INTEGER NOT NULL,
                quantity INTEGER NOT NULL,
                order_type TEXT NOT NULL,
                limit_price REAL,
                trigger_price REAL,
                order_id TEXT,
                status TEXT NOT NULL,
                filled_qty REAL NOT NULL DEFAULT 0,
                avg_price REAL,
                message TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_broker_orders_trade
                ON broker_orders (trade_id);
            CREATE INDEX IF NOT EXISTS idx_broker_orders_order
                ON broker_orders (order_id);
            CREATE INDEX IF NOT EXISTS idx_broker_orders_status
                ON broker_orders (status);

            -- Shares that must be traded back out of (an exit leg over-filled).
            CREATE TABLE IF NOT EXISTS pending_flattens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trade_id INTEGER,
                symbol_name TEXT NOT NULL,
                side INTEGER NOT NULL,
                quantity INTEGER NOT NULL,
                reason TEXT NOT NULL,
                done INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            INSERT OR IGNORE INTO strategy_settings (id, start_time, stop_time)
            VALUES (1, '09:30', '15:00');
            """
        )
        try:
            conn.execute(
                "ALTER TABLE strategy_settings ADD COLUMN max_trades INTEGER NOT NULL DEFAULT 2"
            )
        except sqlite3.OperationalError:
            pass
        try:
            conn.execute(
                "ALTER TABLE strategy_settings ADD COLUMN timezone TEXT NOT NULL DEFAULT 'Asia/Kolkata'"
            )
        except sqlite3.OperationalError:
            pass
        try:
            conn.execute(
                "ALTER TABLE strategy_settings ADD COLUMN vwap_enabled INTEGER NOT NULL DEFAULT 1"
            )
        except sqlite3.OperationalError:
            pass
        try:
            conn.execute(
                "ALTER TABLE strategy_settings ADD COLUMN leverage_multiplier REAL NOT NULL DEFAULT 5"
            )
        except sqlite3.OperationalError:
            pass
        conn.execute(
            "UPDATE strategy_settings SET vwap_enabled = 1 WHERE id = 1 AND vwap_enabled IS NULL"
        )
        conn.execute(
            """
            UPDATE strategy_settings
            SET leverage_multiplier = 5
            WHERE id = 1 AND leverage_multiplier IS NULL
            """
        )
        try:
            conn.execute(
                "ALTER TABLE symbol_settings ADD COLUMN volume_difference REAL NOT NULL DEFAULT 0"
            )
        except sqlite3.OperationalError:
            pass
        conn.execute(
            "UPDATE strategy_settings SET max_trades = 2 WHERE id = 1 AND max_trades IS NULL"
        )
        conn.execute(
            "UPDATE symbol_settings SET volume_difference = 0 WHERE volume_difference IS NULL"
        )
        try:
            conn.execute(
                "ALTER TABLE symbol_settings ADD COLUMN tsl REAL NOT NULL DEFAULT 0"
            )
        except sqlite3.OperationalError:
            pass
        conn.execute(
            "UPDATE symbol_settings SET tsl = 0 WHERE tsl IS NULL"
        )
        try:
            conn.execute(
                "ALTER TABLE symbol_settings ADD COLUMN entry_buffer_pct REAL NOT NULL DEFAULT 2"
            )
        except sqlite3.OperationalError:
            pass
        conn.execute(
            "UPDATE symbol_settings SET entry_buffer_pct = 2 "
            "WHERE entry_buffer_pct IS NULL"
        )
        try:
            conn.execute(
                "ALTER TABLE symbol_settings ADD COLUMN entry_range_down_pct "
                "REAL NOT NULL DEFAULT 2"
            )
        except sqlite3.OperationalError:
            pass
        try:
            conn.execute(
                "ALTER TABLE symbol_settings ADD COLUMN entry_range_up_pct "
                "REAL NOT NULL DEFAULT 5"
            )
        except sqlite3.OperationalError:
            pass
        conn.execute(
            """
            UPDATE strategy_settings
            SET timezone = 'Asia/Kolkata'
            WHERE id = 1 AND (timezone IS NULL OR timezone = '')
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS app_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        migrated = conn.execute(
            "SELECT 1 FROM app_meta WHERE key = 'default_timezone_ist'"
        ).fetchone()
        if not migrated:
            conn.execute(
                """
                UPDATE strategy_settings
                SET timezone = 'Asia/Kolkata'
                WHERE id = 1 AND timezone = 'Asia/Dubai'
                """
            )
            conn.execute(
                "INSERT INTO app_meta (key, value) VALUES ('default_timezone_ist', '1')"
            )
        range_migrated = conn.execute(
            "SELECT 1 FROM app_meta WHERE key = 'entry_range_pockets'"
        ).fetchone()
        if not range_migrated:
            conn.execute(
                """
                UPDATE symbol_settings
                SET entry_range_down_pct = COALESCE(entry_buffer_pct, 2)
                """
            )
            conn.execute(
                """
                UPDATE symbol_settings
                SET entry_range_up_pct = CASE
                    WHEN COALESCE(entry_range_up_pct, 5) <= entry_range_down_pct
                    THEN entry_range_down_pct + 3
                    ELSE COALESCE(entry_range_up_pct, 5)
                END
                """
            )
            conn.execute(
                "INSERT INTO app_meta (key, value) VALUES ('entry_range_pockets', '1')"
            )
        try:
            conn.execute("ALTER TABLE trades ADD COLUMN details TEXT")
        except sqlite3.OperationalError:
            pass
        try:
            conn.execute(
                "ALTER TABLE scanner_settings ADD COLUMN volume_difference REAL NOT NULL DEFAULT 0"
            )
        except sqlite3.OperationalError:
            pass
        conn.execute(
            "UPDATE scanner_settings SET volume_difference = 0 WHERE volume_difference IS NULL"
        )
        # Indexes added before the exit filter existed are all entry filters.
        try:
            conn.execute(
                "ALTER TABLE index_scanner_settings "
                "ADD COLUMN purpose TEXT NOT NULL DEFAULT 'entry'"
            )
        except sqlite3.OperationalError:
            pass
        conn.execute("DROP INDEX IF EXISTS idx_index_scanner_symbol_tf")
        # One row per filter + index + timeframe, so two simultaneous Adds cannot
        # both land.
        conn.execute(
            """
            DELETE FROM index_scanner_settings WHERE id NOT IN (
                SELECT MIN(id) FROM index_scanner_settings
                GROUP BY purpose, symbol_name, time_frame
            )
            """
        )
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_index_scanner_purpose_symbol_tf
            ON index_scanner_settings (purpose, symbol_name, time_frame)
            """
        )
        conn.commit()


@contextmanager
def get_connection():
    if _db_path is None:
        raise RuntimeError("Database not initialized. Call init_db first.")
    # Engine thread, scheduler and API requests write concurrently; wait for the
    # lock instead of failing with "database is locked" after the 5s default.
    conn = sqlite3.connect(_db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def scanner_row_to_dict(row: sqlite3.Row) -> dict:
    keys = row.keys()
    volume_difference = (
        row["volume_difference"] if "volume_difference" in keys else 0
    )
    return {
        "id": row["id"],
        "symbol_name": row["symbol_name"],
        "time_frame": row["time_frame"],
        "volume_difference": volume_difference,
        "prev_close": row["prev_close"] if "prev_close" in keys else None,
        "prev_close_fetched_at": (
            row["prev_close_fetched_at"] if "prev_close_fetched_at" in keys else None
        ),
    }


def index_scanner_row_to_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "symbol_name": row["symbol_name"],
        "display_name": row["display_name"] or row["symbol_name"],
        "time_frame": row["time_frame"],
        "purpose": row["purpose"],
    }


def symbol_row_to_dict(row: sqlite3.Row) -> dict:
    keys = row.keys()
    tsl = row["tsl"] if "tsl" in keys else 0
    entry_buffer = (
        row["entry_buffer_pct"] if "entry_buffer_pct" in keys else 2
    )
    range_down = (
        row["entry_range_down_pct"] if "entry_range_down_pct" in keys else entry_buffer
    )
    range_up = (
        row["entry_range_up_pct"] if "entry_range_up_pct" in keys else 5
    )
    return {
        "id": row["id"],
        "symbol_name": row["symbol_name"],
        "time_frame": row["time_frame"],
        "volume_difference": row["volume_difference"],
        "stop_loss_pct": row["stop_loss_pct"],
        "target_pct": row["target_pct"],
        "entry_buffer_pct": float(range_down if range_down is not None else entry_buffer or 0),
        "entry_range_down_pct": float(range_down if range_down is not None else 2),
        "entry_range_up_pct": float(range_up if range_up is not None else 5),
        "tsl": tsl,
    }


def order_row_to_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "symbol_name": row["symbol_name"],
        "side": row["side"],
        "order_type": row["order_type"],
        "quantity": row["quantity"],
        "price": row["price"],
        "status": row["status"],
        "stop_loss": row["stop_loss"],
        "target": row["target"],
        "placed_at": row["placed_at"],
    }


def _parse_trade_details(row: sqlite3.Row) -> dict:
    raw = row["details"] if "details" in row.keys() else None
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def trade_row_to_dict(row: sqlite3.Row) -> dict:
    details = _parse_trade_details(row)
    return {
        "id": row["id"],
        "symbol_name": row["symbol_name"],
        "side": row["side"],
        "quantity": row["quantity"],
        "entry_time": row["entry_time"],
        "entry_price": row["entry_price"],
        "entry_status": row["entry_status"],
        "exit_time": row["exit_time"],
        "exit_price": row["exit_price"],
        "exit_reason": row["exit_reason"],
        "exit_status": row["exit_status"],
        "stop_loss": row["stop_loss"],
        "target": row["target"],
        "pnl": row["pnl"],
        "is_open": row["exit_time"] is None,
        "vwap": details.get("vwap"),
        "time_frame": details.get("time_frame"),
        "prev_prev_close": details.get("prev_prev_close"),
        "prev_close": details.get("prev_close"),
        "approach": details.get("approach"),
        "vwap_crossover": details.get("vwap_crossover"),
        "entry_ltp": details.get("entry_ltp"),
        "entry_buffer_pct": details.get("entry_buffer_pct"),
        "entry_range_down_pct": details.get("entry_range_down_pct"),
        "entry_range_up_pct": details.get("entry_range_up_pct"),
        "vwap_band_low": details.get("vwap_band_low"),
        "vwap_band_high": details.get("vwap_band_high"),
        "vwap_band_passed": details.get("vwap_band_passed"),
        "index_gate": details.get("index_gate"),
        "index_exit_gate": details.get("index_exit_gate"),
        "index_exit_at": details.get("index_exit_at"),
        "entry_filled_at": details.get("entry_filled_at"),
        "entry_limit_price": details.get("entry_limit_price"),
        "entry_order_type": details.get("entry_order_type"),
        "stop_loss_pct": details.get("stop_loss_pct"),
        "target_pct": details.get("target_pct"),
        "tsl": details.get("tsl"),
        "initial_stop_loss": details.get("initial_stop_loss"),
        "volume_difference": details.get("volume_difference"),
        "book_buy_qty": details.get("book_buy_qty"),
        "book_sell_qty": details.get("book_sell_qty"),
        "volume_trigger": details.get("volume_trigger"),
        "vwap_candle_count": details.get("vwap_candle_count"),
        "vwap_api_request": details.get("vwap_api_request"),
        "vwap_api_response": details.get("vwap_api_response"),
        "vwap_filter_passed": details.get("vwap_filter_passed"),
        "entry_api_request": details.get("entry_api_request"),
        "entry_api_response": details.get("entry_api_response"),
        "exit_api_request": details.get("exit_api_request"),
        "exit_api_response": details.get("exit_api_response"),
        "entry_order_id": details.get("entry_order_id"),
        "entry_fill_price": details.get("entry_fill_price"),
        "exit_mode": details.get("exit_mode"),
        "target_order_id": details.get("target_order_id"),
        "sl_order_id": details.get("sl_order_id"),
        "sl_trigger_price": details.get("sl_trigger_price"),
        "sl_limit_price": details.get("sl_limit_price"),
        "target_leg_request": details.get("target_leg_request"),
        "target_leg_response": details.get("target_leg_response"),
        "sl_leg_request": details.get("sl_leg_request"),
        "sl_leg_response": details.get("sl_leg_response"),
        "exit_leg": details.get("exit_leg"),
        "exit_leg_state": details.get("exit_leg_state"),
        "exit_leg_cancels": details.get("exit_leg_cancels"),
        "exit_via": details.get("exit_via"),
        "ordered_quantity": details.get("ordered_quantity"),
        "opened_alongside": details.get("opened_alongside"),
        "exit_pending_reason": details.get("exit_pending_reason"),
        "entry_cancel_reason": details.get("entry_cancel_reason"),
        "available_balance": details.get("available_balance"),
        "leverage_multiplier": details.get("leverage_multiplier"),
        "exposure": details.get("exposure"),
        "share_value": details.get("share_value"),
        "order_value": details.get("order_value"),
        "sizing_mode": details.get("sizing_mode"),
    }


def app_log_row_to_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "activity_type": row["activity_type"],
        "description": row["description"],
        "page_path": row["page_path"],
        "element": row["element"],
        "details": row["details"],
        "created_at": row["created_at"],
    }
