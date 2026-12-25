import sqlite3

from flask import Blueprint, jsonify, request

from app import fyers_service, index_scanner_service, market_tz, repository

index_scanner_bp = Blueprint("index_scanner", __name__)

PURPOSES = ("entry", "exit")


def _log_server_activity(description: str, details: dict | None = None):
    repository.create_app_log(
        activity_type="api",
        description=description,
        page_path=request.path,
        details=details,
    )


def _parse_payload(existing_row: dict | None = None):
    data = request.get_json(silent=True) or {}
    if existing_row:
        purpose = existing_row["purpose"]  # an index never moves between filters
    else:
        purpose = str(data.get("purpose") or "entry").strip().lower()
    if purpose not in PURPOSES:
        return None, jsonify({"error": "Filter must be 'entry' or 'exit'."}), 400
    symbol, error = index_scanner_service.normalize_index_symbol(
        str(data.get("symbol_name", ""))
    )
    if error:
        return None, jsonify({"error": error}), 400

    time_frame = str(data.get("time_frame", "")).strip().lower()
    if not index_scanner_service.is_valid_timeframe(time_frame):
        return None, jsonify({"error": f"Invalid timeframe '{time_frame}'."}), 400
    if purpose == "exit" and not index_scanner_service.is_valid_exit_timeframe(time_frame):
        return (
            None,
            jsonify({"error": "1 day cannot be used for exit: it never closes during a trade."}),
            400,
        )

    existing = repository.find_index_scanner_symbol(symbol, time_frame, purpose)
    if existing and existing["id"] != (existing_row or {}).get("id"):
        return (
            None,
            jsonify({"error": f"{symbol} on {time_frame} is already in the list."}),
            400,
        )

    display_name = index_scanner_service.display_name_for(symbol)
    return (symbol, display_name, time_frame, purpose), None, None


def _duplicate_response(symbol: str, time_frame: str):
    return jsonify({"error": f"{symbol} on {time_frame} is already in the list."}), 400


@index_scanner_bp.route("", methods=["GET"])
def list_indexes():
    purpose = request.args.get("purpose", "entry")
    if purpose not in PURPOSES:
        return jsonify({"error": "Filter must be 'entry' or 'exit'."}), 400
    return jsonify(repository.list_index_scanner_symbols(purpose))


@index_scanner_bp.route("/options", methods=["GET"])
def index_options():
    return jsonify(
        {
            "presets": index_scanner_service.preset_options(),
            "timeframes": index_scanner_service.timeframe_options(),
        }
    )


@index_scanner_bp.route("/status", methods=["GET"])
def index_status():
    try:
        allowed, details = index_scanner_service.get_entry_permission()
        closes, exit_details = index_scanner_service.get_exit_bias()
    except Exception as exc:
        print(f"[INDEX] status failed: {exc}", flush=True)
        allowed, details = None, {
            "total": len(repository.list_index_scanner_symbols()),
            "skipped": False,
            "reason": f"Status error: {exc}",
            "symbols": [],
        }
        closes, exit_details = None, {**details}
    return jsonify(
        {
            "connected": fyers_service.is_connected(),
            "updated_at": market_tz.now_ist().strftime("%H:%M:%S"),
            "allowed_signal": allowed,
            "summary": details,
            "symbols": details.get("symbols") or [],
            "exit": {
                "closes_side": closes,
                "summary": exit_details,
                "symbols": exit_details.get("symbols") or [],
            },
        }
    )


@index_scanner_bp.route("/<int:index_id>", methods=["GET"])
def get_index(index_id):
    row = repository.get_index_scanner_symbol(index_id)
    if not row:
        return jsonify({"error": "Index not found."}), 404
    return jsonify(row)


@index_scanner_bp.route("", methods=["POST"])
def create_index():
    parsed, err_response, status = _parse_payload()
    if err_response is not None:
        return err_response, status

    symbol, display_name, time_frame, purpose = parsed
    try:
        row = repository.create_index_scanner_symbol(
            symbol, display_name, time_frame, purpose
        )
    except sqlite3.IntegrityError:
        return _duplicate_response(symbol, time_frame)
    _log_server_activity(
        f"Index {purpose} filter added: {display_name} ({time_frame})",
        {"index_id": row["id"], "symbol": symbol, "time_frame": time_frame},
    )
    return jsonify(row), 201


@index_scanner_bp.route("/<int:index_id>", methods=["PUT"])
def update_index(index_id):
    existing_row = repository.get_index_scanner_symbol(index_id)
    if not existing_row:
        return jsonify({"error": "Index not found."}), 404
    parsed, err_response, status = _parse_payload(existing_row)
    if err_response is not None:
        return err_response, status

    symbol, display_name, time_frame, purpose = parsed
    try:
        row = repository.update_index_scanner_symbol(
            index_id, symbol, display_name, time_frame
        )
    except sqlite3.IntegrityError:
        return _duplicate_response(symbol, time_frame)
    if not row:
        return jsonify({"error": "Index not found."}), 404
    _log_server_activity(
        f"Index {purpose} filter updated: {display_name} ({time_frame})",
        {"index_id": index_id, "symbol": symbol, "time_frame": time_frame},
    )
    return jsonify(row)


@index_scanner_bp.route("/<int:index_id>", methods=["DELETE"])
def delete_index(index_id):
    row = repository.get_index_scanner_symbol(index_id)
    if not repository.delete_index_scanner_symbol(index_id):
        return jsonify({"error": "Index not found."}), 404
    name = row["display_name"] if row else str(index_id)
    purpose = row["purpose"] if row else "scanner"
    _log_server_activity(f"Index {purpose} filter deleted: {name}", {"index_id": index_id})
    return jsonify({"message": "Deleted successfully."})
