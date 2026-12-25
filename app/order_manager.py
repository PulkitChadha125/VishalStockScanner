"""
Tracked order submission and reconciliation.

Every order is written to `broker_orders` with a unique client key BEFORE it is sent,
and the key travels to Fyers as the order tag. That gives three guarantees:

  * the same logical order is never sent twice (UNIQUE key + one active order per
    trade and purpose);
  * if the reply is lost, the order is looked up in the orderbook by its tag instead
    of being guessed about;
  * fills are recorded per order, so "how many shares did we really get / sell"
    always comes from Fyers.

Fyers does not promise to reject a repeated tag, so the duplicate protection is ours.
"""

from __future__ import annotations

import re
import sqlite3
import time

from app import fyers_service, market_tz
from app.database import get_connection

CREATED = "CREATED"  # saved, not known to have been sent yet
UNKNOWN = "UNKNOWN"  # sent, no usable reply
PENDING = "PENDING"  # live at Fyers (may be partly filled, see filled_qty)
FILLED = "FILLED"
CANCELLED = "CANCELLED"
REJECTED = "REJECTED"
EXPIRED = "EXPIRED"
NOT_SENT = "NOT_SENT"  # confirmed never to have reached Fyers

ACTIVE = (CREATED, UNKNOWN, PENDING)
EXIT_PURPOSES = ("TARGET", "SL", "EXIT")

# An order with no reply is only declared "never arrived" after this many clean
# orderbook reads without it, and at least this long after it was sent.
UNKNOWN_MIN_READS = 3
UNKNOWN_GRACE_SEC = 5.0
UNKNOWN_INLINE_LOOKUPS = 3
LOOKUP_DELAY_SEC = 0.4
# Reads in a row in which an acknowledged order is absent from the orderbook.
MISSING_MAX_READS = 10

_KEY_RE = re.compile(r"^\d{6}T\d+[A-Z][A-Z0-9]*\d$")
_misses: dict[str, int] = {}
_sent_at: dict[str, float] = {}


def _now() -> str:
    return market_tz.now_ist().strftime("%Y-%m-%d %H:%M:%S")


def _forget(key: str) -> None:
    _misses.pop(key, None)
    _sent_at.pop(key, None)


# --------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------
def _query(sql: str, params: tuple = ()) -> list[dict]:
    with get_connection() as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _update(key: str, **fields) -> dict:
    fields["updated_at"] = _now()
    names = ", ".join(f"{k} = ?" for k in fields)
    with get_connection() as conn:
        conn.execute(
            f"UPDATE broker_orders SET {names} WHERE client_key = ?",
            (*fields.values(), key),
        )
        conn.commit()
    if fields.get("status") and fields["status"] not in ACTIVE:
        _forget(key)
    return get(key)


def get(key: str) -> dict:
    rows = _query("SELECT * FROM broker_orders WHERE client_key = ?", (key,))
    return rows[0] if rows else {}


def latest(trade_id: int, purpose: str) -> dict | None:
    rows = _query(
        "SELECT * FROM broker_orders WHERE trade_id = ? AND purpose = ? "
        "ORDER BY id DESC LIMIT 1",
        (trade_id, purpose),
    )
    return rows[0] if rows else None


def for_trade(trade_id: int) -> list[dict]:
    return _query(
        "SELECT * FROM broker_orders WHERE trade_id = ? ORDER BY id", (trade_id,)
    )


def attempts(trade_id: int, purpose: str) -> int:
    return _query(
        "SELECT COUNT(*) AS n FROM broker_orders WHERE trade_id = ? AND purpose = ?",
        (trade_id, purpose),
    )[0]["n"]


def active_orders() -> list[dict]:
    """Today's only: orders are DAY orders, so FYERS drops them overnight."""
    return _query(
        "SELECT * FROM broker_orders WHERE status IN (?, ?, ?) "
        "AND date(created_at) = date(?) ORDER BY id",
        (*ACTIVE, market_tz.today_key_ist()),
    )


def unresolved_orders() -> list[dict]:
    """Today's orders we cannot yet say reached Fyers or not."""
    return _query(
        "SELECT * FROM broker_orders WHERE status IN (?, ?) "
        "AND date(created_at) = date(?) ORDER BY id",
        (CREATED, UNKNOWN, market_tz.today_key_ist()),
    )


def exit_fills(trade_id: int) -> list[dict]:
    return _query(
        "SELECT * FROM broker_orders WHERE trade_id = ? AND filled_qty > 0 "
        "AND purpose IN (?, ?, ?) ORDER BY id",
        (trade_id, *EXIT_PURPOSES),
    )


def exited_qty(trade_id: int) -> int:
    return int(sum(r["filled_qty"] for r in exit_fills(trade_id)))


def filled_qty(trade_id: int, purpose: str) -> int:
    return int(
        sum(r["filled_qty"] for r in for_trade(trade_id) if r["purpose"] == purpose)
    )


def list_today() -> list[dict]:
    return _query(
        "SELECT * FROM broker_orders WHERE date(created_at) = date(?) ORDER BY id DESC",
        (market_tz.today_key_ist(),),
    )


def adopt(
    trade_id: int, purpose: str, order_id: str, symbol: str, side: int, quantity: int,
    order_type: str, limit_price: float | None = None,
) -> None:
    """Start tracking an order placed before this table existed."""
    now = _now()
    with get_connection() as conn:
        if conn.execute(
            "SELECT 1 FROM broker_orders WHERE order_id = ?", (str(order_id),)
        ).fetchone():
            return
        conn.execute(
            "INSERT OR IGNORE INTO broker_orders (client_key, trade_id, purpose, "
            "symbol_name, side, quantity, order_type, limit_price, order_id, status, "
            "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"ADOPTED{order_id}", trade_id, purpose, symbol, side, quantity,
             order_type, limit_price, str(order_id), PENDING, now, now),
        )
        conn.commit()


# --------------------------------------------------------------------------
# Applying what Fyers says
# --------------------------------------------------------------------------
_STATUS = {
    fyers_service.ORDER_STATUS_FILLED: FILLED,
    fyers_service.ORDER_STATUS_CANCELLED: CANCELLED,
    fyers_service.ORDER_STATUS_REJECTED: REJECTED,
    fyers_service.ORDER_STATUS_EXPIRED: EXPIRED,
}


def _apply(row: dict, state: dict) -> dict:
    """Write one orderbook row onto our record; fills never go backwards."""
    status = _STATUS.get(state["status"], PENDING)
    ordered = float(row["quantity"])
    filled = float(state.get("filled_qty") or 0)
    price = state.get("traded_price")
    if status == FILLED and filled <= 0:
        filled = ordered
    elif status in (CANCELLED, EXPIRED) and filled <= 0 and price:
        # A traded price means something traded even if filledQty is blank.
        remaining = float(state.get("remaining_qty") or 0)
        if 0 < remaining < ordered:
            filled = ordered - remaining
    filled = max(filled, float(row["filled_qty"] or 0))
    if filled >= ordered:
        status = FILLED

    changes = {
        "order_id": str(state.get("id") or row["order_id"]),
        "status": status,
        "filled_qty": filled,
        "avg_price": price or row["avg_price"],
        "limit_price": state.get("limit_price") or row["limit_price"],
        "message": state.get("message") or row["message"],
    }
    _misses.pop(row["client_key"], None)
    if all(row.get(k) == v for k, v in changes.items()):
        return row
    return _update(row["client_key"], **changes)


def refresh(row: dict) -> dict:
    """
    Re-read one order. The result carries "fresh": False when Fyers could not be
    read, so callers never mistake "don't know" for "not filled".
    """
    key = row["client_key"]
    if row["status"] not in ACTIVE:
        return {**row, "fresh": True}
    if not row["order_id"]:
        return _resolve_unknown(row)

    states = fyers_service.fetch_order_states([row["order_id"]])
    if states.get("error"):
        return {**row, "fresh": False}
    state = states.get("orders", {}).get(str(row["order_id"]))
    if state:
        return {**_apply(row, state), "fresh": True}

    _misses[key] = _misses.get(key, 0) + 1
    if _misses[key] >= MISSING_MAX_READS:
        return {
            **_update(key, status=NOT_SENT, message="Never appeared in the orderbook"),
            "fresh": True,
        }
    return {**row, "fresh": False}


def _resolve_unknown(row: dict) -> dict:
    key = row["client_key"]
    book = fyers_service.fetch_order_book()
    if book.get("error"):
        return {**row, "fresh": False}
    for state in book["orders"]:
        if state["order_tag"] == key and state["id"]:
            return {**_apply(row, state), "fresh": True}

    _misses[key] = _misses.get(key, 0) + 1
    sent = _sent_at.setdefault(key, time.monotonic())
    if (
        _misses[key] >= UNKNOWN_MIN_READS
        and time.monotonic() - sent >= UNKNOWN_GRACE_SEC
    ):
        return {
            **_update(key, status=NOT_SENT, message="Order never reached Fyers"),
            "fresh": True,
        }
    return {**row, "fresh": False}


def mark_cancelled(row: dict) -> dict:
    return _update(row["client_key"], status=CANCELLED)


def by_order_id(order_id: str) -> dict | None:
    rows = _query("SELECT * FROM broker_orders WHERE order_id = ?", (str(order_id),))
    return rows[0] if rows else None


def read_states(order_ids: list[str]) -> dict:
    """fetch_order_states() that also records what it saw."""
    states = fyers_service.fetch_order_states(order_ids)
    for order_id, state in (states.get("orders") or {}).items():
        row = by_order_id(order_id)
        if row:
            _apply(row, state)
    return states


# --------------------------------------------------------------------------
# Sending
# --------------------------------------------------------------------------
def _no_reply(response) -> bool:
    """True when the reply does not tell us whether the order was accepted."""
    if not isinstance(response, dict) or response.get("no_reply"):
        return True
    if response.get("s") == "ok":
        return not fyers_service.extract_order_id(response)
    try:
        code = int(response.get("code") or 0)
    except (TypeError, ValueError):
        code = 0
    # 201: "request was made but not acknowledged" (Fyers docs).
    return code == 201 or 500 <= code <= 599


def submit(
    trade_id: int,
    purpose: str,
    symbol: str,
    side: int,
    quantity: int,
    *,
    limit_price: float | None = None,
    trigger_price: float | None = None,
) -> dict:
    """
    Send one order. Returns the tracked row plus "request" / "response".
    If an order for this trade + purpose is still active, that one is returned and
    nothing is sent. An ENTRY is only ever sent once per trade.
    """
    previous = latest(trade_id, purpose)
    if previous and (previous["status"] in ACTIVE or purpose == "ENTRY"):
        return {**previous, "request": None, "response": None, "duplicate": True}

    order_type = "SL-L" if trigger_price else "LIMIT" if limit_price else "MARKET"
    key = (
        f"{market_tz.now_ist():%y%m%d}T{trade_id}{purpose}"
        f"{attempts(trade_id, purpose) + 1}"
    )
    now = _now()
    try:
        with get_connection() as conn:
            conn.execute(
                "INSERT INTO broker_orders (client_key, trade_id, purpose, symbol_name, "
                "side, quantity, order_type, limit_price, trigger_price, status, "
                "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (key, trade_id, purpose, symbol, side, int(quantity), order_type,
                 limit_price, trigger_price, CREATED, now, now),
            )
            conn.commit()
    except sqlite3.IntegrityError:
        # Someone else reserved this exact order a moment ago.
        return {**get(key), "request": None, "response": None, "duplicate": True}

    if not fyers_service.is_connected():
        row = _update(key, status=NOT_SENT, message="Fyers not connected")
        return {**row, "request": None,
                "response": {"s": "error", "message": "Fyers not connected"}}

    _sent_at[key] = time.monotonic()
    try:
        if order_type == "SL-L":
            meta = fyers_service.place_sl_limit_order(
                symbol, side, quantity, trigger_price, limit_price, order_tag=key
            )
        elif order_type == "LIMIT":
            meta = fyers_service.place_limit_order(
                symbol, side, quantity, limit_price, order_tag=key
            )
        else:
            meta = fyers_service.place_market_order(
                symbol, side, quantity, order_tag=key
            )
    except Exception as exc:
        meta = {
            "request": None,
            "response": {"s": "error", "message": str(exc), "no_reply": True},
        }

    response = meta.get("response")
    order_id = fyers_service.extract_order_id(response)
    message = response.get("message") if isinstance(response, dict) else None

    if fyers_service.is_order_successful(response) and order_id:
        row = _update(key, order_id=order_id, status=PENDING, message=message)
    elif _no_reply(response):
        row = _update(key, order_id=order_id, status=UNKNOWN, message=message)
        for attempt in range(UNKNOWN_INLINE_LOOKUPS):
            time.sleep(LOOKUP_DELAY_SEC)
            row = refresh(row)
            if row["status"] != UNKNOWN:
                break
    else:
        row = _update(key, order_id=order_id, status=REJECTED, message=message)

    return {**row, "request": meta.get("request"), "response": response}


def cancel_and_confirm(row: dict, tries: int, delay: float) -> dict:
    """Cancel, then re-read until Fyers shows it finished. May return it still active."""
    for attempt in range(tries):
        if row["status"] not in ACTIVE:
            break
        if row["order_id"]:
            fyers_service.cancel_order(row["order_id"])
        row = refresh(row)
        if row["status"] in ACTIVE and attempt < tries - 1:
            time.sleep(delay)
    return row


# --------------------------------------------------------------------------
# Whole-day reconciliation
# --------------------------------------------------------------------------
def reconcile() -> dict:
    """
    Compare every order sent today with the Fyers orderbook (one API call).
    Reports corrections made and app-tagged orders Fyers has that we do not.
    """
    today = market_tz.today_key_ist()
    # DAY orders cannot outlive the session they were placed in.
    for row in active_orders():
        if row["created_at"][:10] < today:
            _update(row["client_key"], status=EXPIRED, message="Prior-day order")

    book = fyers_service.fetch_order_book()
    if book.get("error"):
        return {"ok": False, "error": book["error"], "checked": 0,
                "corrections": [], "untracked": []}

    rows = list_today()
    by_key = {r["client_key"]: r for r in rows}
    by_id = {r["order_id"]: r for r in rows if r["order_id"]}
    corrections: list[dict] = []
    untracked: list[dict] = []
    checked = 0
    for state in book["orders"]:
        row = by_id.get(state["id"]) or by_key.get(state["order_tag"])
        if not row:
            if _KEY_RE.match(state["order_tag"] or ""):
                untracked.append(state)
            continue
        checked += 1
        after = _apply(row, state)
        if (after["status"], after["filled_qty"]) != (row["status"], row["filled_qty"]):
            corrections.append(
                {
                    "client_key": row["client_key"],
                    "order_id": after["order_id"],
                    "before": f"{row['status']} {row['filled_qty']:g}",
                    "after": f"{after['status']} {after['filled_qty']:g}",
                    "was_final": row["status"] not in ACTIVE,
                }
            )
    return {"ok": True, "checked": checked, "corrections": corrections,
            "untracked": untracked}
