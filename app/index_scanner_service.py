"""Index candle-colour gate (last check before an entry order is sent).

Every index on the Index Scanner page is judged on its own last fully closed
candle, on its own timeframe:

    close > open  -> GREEN
    close < open  -> RED
    close == open -> DOJI (neither)

All indexes GREEN -> only BUY entries may be sent.
All indexes RED   -> only SELL entries may be sent.
Anything else (mixed, doji, first candle of the day not closed yet, candle not
published by Fyers yet, no data) -> no entry.
No indexes configured -> the gate is off.

The exit filter is a second, separate list of indexes. It closes an open BUY when
all of them are RED, an open SELL when all are GREEN, using only candles that
closed after the entry filled. Two locks stop repeated entry/exit: after an index
exit no entry is sent until an entry index closes a new candle, and an entry is
never sent while all exit indexes are against it.

Candles are aligned to the NSE session open (09:15 IST). The history API is
called once per index when a new candle closes; the result is cached until the
next close. A candle Fyers has not published yet is retried every few seconds
and never replaced by an older one.
"""

from __future__ import annotations

import re
import threading
import time
from datetime import datetime, timedelta

import pytz

from app import fyers_service, repository

IST = pytz.timezone("Asia/Kolkata")
SESSION_OPEN_HHMM = (9, 15)
SESSION_CLOSE_HHMM = (15, 30)

# Fyers history resolutions (minutes); "1d" uses the daily resolution.
INDEX_TIMEFRAME_MINUTES: dict[str, int | None] = {
    "1m": 1,
    "2m": 2,
    "3m": 3,
    "5m": 5,
    "10m": 10,
    "15m": 15,
    "20m": 20,
    "30m": 30,
    "45m": 45,
    "1h": 60,
    "2h": 120,
    "3h": 180,
    "4h": 240,
    "1d": None,
}

INDEX_TIMEFRAME_LABELS: dict[str, str] = {
    "1m": "1 minute",
    "2m": "2 minutes",
    "3m": "3 minutes",
    "5m": "5 minutes",
    "10m": "10 minutes",
    "15m": "15 minutes",
    "20m": "20 minutes",
    "30m": "30 minutes",
    "45m": "45 minutes",
    "1h": "1 hour",
    "2h": "2 hours",
    "3h": "3 hours",
    "4h": "4 hours",
    "1d": "1 day",
}

# Verified against the Fyers NSE_CM symbol master.
INDEX_PRESETS: list[tuple[str, str]] = [
    ("NSE:NIFTY50-INDEX", "NIFTY 50"),
    ("NSE:NIFTYBANK-INDEX", "NIFTY BANK"),
    ("NSE:FINNIFTY-INDEX", "NIFTY FIN SERVICE"),
    ("NSE:MIDCPNIFTY-INDEX", "NIFTY MIDCAP SELECT"),
    ("NSE:NIFTYNXT50-INDEX", "NIFTY NEXT 50"),
    ("NSE:NIFTY100-INDEX", "NIFTY 100"),
    ("NSE:NIFTYPHARMA-INDEX", "NIFTY PHARMA"),
    ("NSE:NIFTYHEALTHCARE-INDEX", "NIFTY HEALTHCARE"),
    ("NSE:NIFTYIT-INDEX", "NIFTY IT"),
    ("NSE:NIFTYAUTO-INDEX", "NIFTY AUTO"),
    ("NSE:NIFTYFMCG-INDEX", "NIFTY FMCG"),
    ("NSE:NIFTYMETAL-INDEX", "NIFTY METAL"),
    ("NSE:NIFTYENERGY-INDEX", "NIFTY ENERGY"),
    ("NSE:NIFTYOILANDGAS-INDEX", "NIFTY OIL & GAS"),
    ("NSE:NIFTYREALTY-INDEX", "NIFTY REALTY"),
    ("NSE:NIFTYMEDIA-INDEX", "NIFTY MEDIA"),
    ("NSE:NIFTYINFRA-INDEX", "NIFTY INFRA"),
    ("NSE:NIFTYPSUBANK-INDEX", "NIFTY PSU BANK"),
    ("NSE:NIFTYPVTBANK-INDEX", "NIFTY PVT BANK"),
    ("NSE:NIFTYPSE-INDEX", "NIFTY PSE"),
    ("NSE:NIFTYCONSRDURBL-INDEX", "NIFTY CONSUMER DURABLES"),
    ("NSE:NIFTYMIDCAP50-INDEX", "NIFTY MIDCAP 50"),
    ("NSE:NIFTYMIDCAP100-INDEX", "NIFTY MIDCAP 100"),
    ("NSE:NIFTYSMLCAP100-INDEX", "NIFTY SMALLCAP 100"),
]
_PRESET_LABELS = {sym: label for sym, label in INDEX_PRESETS}

_SYMBOL_RE = re.compile(r"^[A-Z]+:[A-Z0-9&_-]+-INDEX$")

# A candle Fyers has not published yet is re-requested this often; after
# PENDING_FAST_WINDOW_SEC without it (e.g. a market holiday) slow down.
PENDING_RETRY_SEC = 3.0
PENDING_SLOW_RETRY_SEC = 20.0
PENDING_FAST_WINDOW_SEC = 60.0
# A failed history call is retried after this long.
ERROR_RETRY_SEC = 5.0

_cache: dict[tuple[str, str], dict] = {}
_cache_lock = threading.Lock()
_last_logged_result: dict[str, str] = {}  # per filter


# --------------------------------------------------------------------------
# Symbols / timeframes
# --------------------------------------------------------------------------
def normalize_index_symbol(raw: str) -> tuple[str | None, str | None]:
    """'nifty pharma' / 'NIFTYPHARMA' / 'NSE:NIFTYPHARMA-INDEX' -> Fyers symbol."""
    text = re.sub(r"\s+", "", (raw or "").upper())
    if not text:
        return None, "Index symbol is required."
    if ":" not in text:
        text = f"NSE:{text}"
    if not text.endswith("-INDEX"):
        text = f"{text}-INDEX"
    if not _SYMBOL_RE.match(text):
        return None, f"'{raw}' is not a valid Fyers index symbol (e.g. NSE:NIFTY50-INDEX)."
    return text, None


def display_name_for(symbol: str) -> str:
    if symbol in _PRESET_LABELS:
        return _PRESET_LABELS[symbol]
    name = symbol.split(":", 1)[-1]
    return name[: -len("-INDEX")] if name.endswith("-INDEX") else name


def is_valid_timeframe(time_frame: str) -> bool:
    return (time_frame or "").strip().lower() in INDEX_TIMEFRAME_MINUTES


def is_valid_exit_timeframe(time_frame: str) -> bool:
    """1d is excluded: its candle never closes during a trade."""
    return INDEX_TIMEFRAME_MINUTES.get((time_frame or "").strip().lower()) is not None


def timeframe_options() -> list[dict]:
    return [
        {"value": tf, "label": INDEX_TIMEFRAME_LABELS[tf]}
        for tf in INDEX_TIMEFRAME_MINUTES
    ]


def preset_options() -> list[dict]:
    return [{"symbol": sym, "label": label} for sym, label in INDEX_PRESETS]


# --------------------------------------------------------------------------
# Clock + Fyers access (patched in tests)
# --------------------------------------------------------------------------
def _now() -> datetime:
    return datetime.now(IST)


def _fetch_candles(
    fyers_symbol: str, resolution: str, date_from: str, date_to: str
) -> tuple[list | None, dict, dict | None]:
    """Return (candles, request, response summary). candles is None on failure."""
    request = {
        "symbol": fyers_symbol,
        "resolution": resolution,
        "date_format": "1",
        "range_from": date_from,
        "range_to": date_to,
        "cont_flag": "1",
    }
    fyers = fyers_service.fyi.fyers
    if fyers is None:
        return None, request, {"s": "error", "message": "Fyers not connected"}
    try:
        response = fyers.history(data=request)
    except Exception as exc:
        return None, request, {"s": "error", "message": str(exc)}
    if not isinstance(response, dict) or response.get("s") != "ok":
        summary = (
            {k: response.get(k) for k in ("s", "code", "message")}
            if isinstance(response, dict)
            else {"s": "error", "message": str(response)}
        )
        return None, request, summary
    candles = response.get("candles") or []
    return candles, request, {"s": "ok", "candle_count": len(candles)}


# --------------------------------------------------------------------------
# Candle window maths
# --------------------------------------------------------------------------
def _session_bounds(now: datetime) -> tuple[datetime, datetime]:
    open_dt = now.replace(
        hour=SESSION_OPEN_HHMM[0], minute=SESSION_OPEN_HHMM[1], second=0, microsecond=0
    )
    close_dt = now.replace(
        hour=SESSION_CLOSE_HHMM[0], minute=SESSION_CLOSE_HHMM[1], second=0, microsecond=0
    )
    return open_dt, close_dt


def last_closed_window(time_frame: str, now: datetime | None = None) -> dict:
    """
    Which candle should be judged right now.

    Intraday: candles start at 09:15 every N minutes. Returns
      {"state": "ready", "start", "end", "next_close"} or
      {"state": "waiting_first", "first_close"} before the first candle closes.
    Daily: {"state": "daily"} - the previous session's daily candle.
    """
    now = (now or _now()).astimezone(IST)
    minutes = INDEX_TIMEFRAME_MINUTES.get(time_frame)
    if now.weekday() >= 5:
        return {"state": "closed"}
    if minutes is None:
        return {"state": "daily", "date": now.date()}

    open_dt, close_dt = _session_bounds(now)
    period = timedelta(minutes=minutes)
    first_close = min(open_dt + period, close_dt)
    if now < first_close:
        return {"state": "waiting_first", "first_close": first_close}

    if now >= close_dt:
        session_mins = int((close_dt - open_dt).total_seconds() // 60)
        idx = (session_mins - 1) // minutes
        start = open_dt + idx * period
        return {"state": "ready", "start": start, "end": close_dt, "next_close": None}

    elapsed_mins = int((now - open_dt).total_seconds() // 60)
    completed = elapsed_mins // minutes
    start = open_dt + (completed - 1) * period
    end = start + period
    next_close = min(end + period, close_dt)
    return {"state": "ready", "start": start, "end": end, "next_close": next_close}


def candle_color(open_price: float, close_price: float) -> str:
    if close_price > open_price:
        return "green"
    if close_price < open_price:
        return "red"
    return "doji"


# --------------------------------------------------------------------------
# Per-index evaluation
# --------------------------------------------------------------------------
def _fmt(dt: datetime | None) -> str | None:
    return dt.strftime("%H:%M") if dt else None


def _base_row(sym: dict) -> dict:
    return {
        "id": sym.get("id"),
        "symbol_name": sym["symbol_name"],
        "display_name": sym.get("display_name") or display_name_for(sym["symbol_name"]),
        "time_frame": sym["time_frame"],
        "status": "waiting",
        "candle_date": None,
        "candle_start": None,
        "candle_end": None,
        "open": None,
        "high": None,
        "low": None,
        "close": None,
        "next_check": None,
        "message": "",
    }


def _candle_row(row: dict, candle: list, start: datetime, end: datetime | None) -> dict:
    o, h, l, c = (float(candle[i]) for i in (1, 2, 3, 4))
    color = candle_color(o, c)
    row.update(
        {
            "status": color,
            "candle_date": start.strftime("%Y-%m-%d"),
            "candle_start": _fmt(start) if end else None,
            "candle_end": _fmt(end),
            "open": o,
            "high": h,
            "low": l,
            "close": c,
            "message": {
                "green": "Close above open",
                "red": "Close below open",
                "doji": "Close equals open - no direction",
            }[color],
        }
    )
    return row


def _evaluate_intraday(sym: dict, window: dict, now: datetime) -> tuple[dict, bool]:
    """Returns (row, found). found=False means retry soon."""
    row = _base_row(sym)
    minutes = INDEX_TIMEFRAME_MINUTES[sym["time_frame"]]
    start: datetime = window["start"]
    end: datetime = window["end"]
    row["next_check"] = _fmt(window.get("next_close"))

    today = now.date()
    candles, request, response = _fetch_candles(
        sym["symbol_name"],
        str(minutes),
        str(today),
        str(today + timedelta(days=1)),
    )
    row["api_request"] = request
    row["api_response"] = response
    if candles is None:
        row["status"] = "error"
        row["message"] = f"History API: {response.get('message') or response}"
        return row, False

    want = int(start.timestamp())
    match = next((c for c in candles if int(c[0]) == want), None)
    if match is None:
        # Fyers alignment differs from 09:15 steps: fall back to the newest
        # candle that has fully closed, but only if it is not older than the
        # expected one (never judge on a stale candle).
        period = timedelta(minutes=minutes)
        closed = [
            c
            for c in candles
            if datetime.fromtimestamp(int(c[0]), IST) + period <= now
            and int(c[0]) >= want
        ]
        if closed:
            match = max(closed, key=lambda c: int(c[0]))
            start = datetime.fromtimestamp(int(match[0]), IST)
            end = start + period

    if match is None:
        row["candle_start"] = _fmt(start)
        row["candle_end"] = _fmt(end)
        row["message"] = (
            f"Waiting for Fyers to publish the {_fmt(start)}-{_fmt(end)} candle"
        )
        return row, False

    return _candle_row(row, match, start, end), True


def _evaluate_daily(sym: dict, now: datetime) -> tuple[dict, bool]:
    row = _base_row(sym)
    today = now.date()
    candles, request, response = _fetch_candles(
        sym["symbol_name"],
        "1D",
        str(today - timedelta(days=12)),
        str(today + timedelta(days=1)),
    )
    row["api_request"] = request
    row["api_response"] = response
    if candles is None:
        row["status"] = "error"
        row["message"] = f"History API: {response.get('message') or response}"
        return row, False

    prior = [
        c for c in candles if datetime.fromtimestamp(int(c[0]), IST).date() < today
    ]
    if not prior:
        row["message"] = "No previous daily candle returned"
        return row, False
    last = max(prior, key=lambda c: int(c[0]))
    start = datetime.fromtimestamp(int(last[0]), IST)
    return _candle_row(row, last, start, None), True


def evaluate_index(sym: dict, now: datetime | None = None) -> dict:
    """Colour of one index's last closed candle (cached until the next close)."""
    now = (now or _now()).astimezone(IST)
    tf = (sym.get("time_frame") or "").strip().lower()
    sym = {**sym, "time_frame": tf}

    if tf not in INDEX_TIMEFRAME_MINUTES:
        row = _base_row(sym)
        row["status"] = "error"
        row["message"] = f"Unsupported timeframe '{tf}'"
        return row

    if not fyers_service.is_connected():
        row = _base_row(sym)
        row["status"] = "login_required"
        row["message"] = "Log in to the API to read candles"
        return row

    window = last_closed_window(tf, now)
    if window["state"] == "closed":
        row = _base_row(sym)
        row["message"] = "Market closed (weekend)"
        return row
    if window["state"] == "waiting_first":
        row = _base_row(sym)
        row["next_check"] = _fmt(window["first_close"])
        row["message"] = (
            f"First {tf} candle of the day closes at {_fmt(window['first_close'])}"
        )
        return row

    if window["state"] == "daily":
        key_id = f"D:{window['date']}"
    else:
        key_id = window["start"].isoformat()

    cache_key = (sym["symbol_name"].upper(), tf)
    with _cache_lock:
        entry = _cache.get(cache_key)
        if entry and entry["window"] == key_id:
            if entry["found"]:
                return {**entry["row"], "id": sym.get("id"),
                        "display_name": sym.get("display_name") or entry["row"]["display_name"]}
            if entry["row"]["status"] == "error":
                retry = ERROR_RETRY_SEC
            elif window["state"] == "ready" and (
                now - window["end"]
            ).total_seconds() > PENDING_FAST_WINDOW_SEC:
                retry = PENDING_SLOW_RETRY_SEC
            else:
                retry = PENDING_RETRY_SEC
            if time.monotonic() - entry["fetched_at"] < retry:
                return {**entry["row"], "id": sym.get("id")}

        if window["state"] == "daily":
            row, found = _evaluate_daily(sym, now)
        else:
            row, found = _evaluate_intraday(sym, window, now)
        _cache[cache_key] = {
            "window": key_id,
            "row": row,
            "found": found,
            "fetched_at": time.monotonic(),
        }

    if found:
        print(
            f"[INDEX] {row['display_name']} {tf} candle "
            f"{row.get('candle_start') or row.get('candle_date')}-{row.get('candle_end') or ''} "
            f"O={row['open']} C={row['close']} -> {row['status'].upper()}",
            flush=True,
        )
    return row


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def _prune_cache(symbols: list[dict]) -> None:
    """Drop cached candles for indexes that were deleted or re-timeframed."""
    live = {
        (s["symbol_name"].upper(), (s.get("time_frame") or "").strip().lower())
        for s in symbols
    }
    with _cache_lock:
        for key in [k for k in _cache if k not in live]:
            del _cache[key]


# --------------------------------------------------------------------------
# Combined gate
# --------------------------------------------------------------------------
def _public_row(row: dict) -> dict:
    return {k: v for k, v in row.items() if k not in ("api_request", "api_response")}


def _colour_summary(purpose: str, now: datetime | None) -> tuple[str | None, dict]:
    """("green" | "red" | None, details). A colour only when every index shows it."""
    symbols = repository.list_index_scanner_symbols(purpose)
    _prune_cache(repository.list_index_scanner_symbols(None))
    rows = [evaluate_index(s, now) for s in symbols]
    green = sum(1 for r in rows if r["status"] == "green")
    red = sum(1 for r in rows if r["status"] == "red")
    total = len(rows)
    colour = None
    if total and green == total:
        colour = "green"
    elif total and red == total:
        colour = "red"

    pending = [r["display_name"] for r in rows if r["status"] not in ("green", "red")]
    if pending:
        undecided = "Waiting / no colour: " + ", ".join(pending)
    else:
        undecided = f"Mixed colours ({green} green / {red} red)"
    return colour, {
        "total": total,
        "skipped": total == 0,
        "allowed_signal": None,
        "green_count": green,
        "red_count": red,
        "other_count": total - green - red,
        "reason": undecided,
        "symbols": [_public_row(r) for r in rows],
    }


def _log_result(purpose: str, result: str, details: dict) -> None:
    if _last_logged_result.get(purpose) == result:
        return
    _last_logged_result[purpose] = result
    summary = ", ".join(
        f"{r['display_name']} {r['time_frame']}={r['status'].upper()}"
        for r in details["symbols"]
    )
    label = "Exit filter result" if purpose == "exit" else "Result"
    print(f"[INDEX] {label} -> {result}: {summary}", flush=True)
    try:
        repository.create_app_log(
            "index_scanner",
            f"Index {'exit filter' if purpose == 'exit' else 'scanner'} result: "
            f"{result} ({details['reason']})",
            page_path="/index-scanner",
            details={"symbols": details["symbols"]},
        )
    except Exception:
        pass


def get_index_bias(now: datetime | None = None) -> tuple[str | None, dict]:
    """
    Entry filter colours only: (allowed_signal, details). BUY when every index is
    green, SELL when every index is red, otherwise None. details["skipped"] is True
    when no index is configured.
    """
    colour, details = _colour_summary("entry", now)
    if details["skipped"]:
        details["reason"] = "No indexes configured - index gate is off"
        return None, details
    allowed = {"green": "BUY", "red": "SELL"}.get(colour)
    if allowed:
        details["reason"] = f"All index candles {colour} - {allowed} only"
    elif not details["other_count"]:
        details["reason"] += " - no trade"
    details["allowed_signal"] = allowed
    _log_result("entry", allowed or "NONE", details)
    return allowed, details


def get_exit_bias(now: datetime | None = None) -> tuple[str | None, dict]:
    """
    Exit filter colours: (closes, details). closes is the side of trade the exit
    indexes are against: BUY when all are red, SELL when all are green.
    """
    colour, details = _colour_summary("exit", now)
    if details["skipped"]:
        details["reason"] = "No exit indexes configured - index exit is off"
        return None, details
    closes = {"red": "BUY", "green": "SELL"}.get(colour)
    if closes:
        details["reason"] = (
            f"All exit candles {colour} - closes an open {closes} trade, "
            f"blocks new {closes} entries"
        )
    else:
        details["reason"] += " - open trade is kept"
    details["closes_side"] = closes
    _log_result("exit", f"CLOSE {closes}" if closes else "NONE", details)
    return closes, details


# --------------------------------------------------------------------------
# Entry decision (colours + the two locks that stop entry/exit/entry/exit)
# --------------------------------------------------------------------------
def _closed_after(row: dict, moment: str) -> bool:
    """Did this row's candle close after moment ("YYYY-MM-DD HH:MM:SS", IST)?"""
    if row.get("status") not in ("green", "red", "doji") or not row.get("candle_end"):
        return False  # no candle, or a daily candle (always a previous session)
    return f"{row['candle_date']} {row['candle_end']}:00" > moment


def _entry_lock(signal: str, details: dict, now: datetime | None) -> str | None:
    """Why this entry must wait although the entry colours match, or None."""
    exited_at = repository.last_index_exit_at()
    rows = details["symbols"]
    if exited_at and rows and not any(_closed_after(r, exited_at) for r in rows):
        return (
            f"Locked after the index exit at {exited_at[11:16]} until an entry "
            "index closes a new candle"
        )
    closes, _ = get_exit_bias(now)
    if closes == signal:
        colour = "red" if signal == "BUY" else "green"
        return f"All exit indexes are {colour}, against a {signal}"
    return None


def get_entry_permission(now: datetime | None = None) -> tuple[str | None, dict]:
    """What the pages show: the entry colours with the locks applied."""
    allowed, details = get_index_bias(now)
    lock = _entry_lock(allowed, details, now) if allowed else None
    if lock:
        return None, {
            **details, "allowed_signal": None, "blocked_by": lock, "reason": lock,
        }
    return allowed, details


def evaluate_index_gate(signal: str, now: datetime | None = None) -> tuple[bool, dict]:
    """True when an entry on this side may be sent right now."""
    allowed, details = get_index_bias(now)
    details = {**details, "signal": signal, "passed": False}
    if not details["skipped"] and allowed != signal:
        return False, details
    lock = _entry_lock(signal, details, now)
    if lock:
        return False, {**details, "blocked_by": lock}
    details["passed"] = True
    return True, details


def evaluate_index_exit(
    side_label: str, entered_at: str, now: datetime | None = None
) -> tuple[bool, dict]:
    """
    True when every exit index is against this trade, judged only on candles that
    closed after the entry filled.
    """
    closes, details = get_exit_bias(now)
    hit = closes == side_label and all(
        _closed_after(r, entered_at) for r in details["symbols"]
    )
    return hit, details


def now_text() -> str:
    """Current IST time in the format the candle comparisons use."""
    return _now().astimezone(IST).strftime("%Y-%m-%d %H:%M:%S")


def gate_snapshot(details: dict) -> dict:
    """Compact copy stored on the trade record."""
    return {
        "skipped": details.get("skipped", False),
        "allowed_signal": details.get("allowed_signal"),
        "reason": details.get("reason"),
        "symbols": [
            {
                k: r.get(k)
                for k in (
                    "display_name",
                    "symbol_name",
                    "time_frame",
                    "status",
                    "candle_date",
                    "candle_start",
                    "candle_end",
                    "open",
                    "close",
                )
            }
            for r in details.get("symbols") or []
        ],
    }
