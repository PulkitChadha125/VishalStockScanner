"""
Fyers order-update WebSocket: tells the engine to look NOW instead of on the next tick.

It is deliberately only a wake-up call. The REST orderbook stays the source of truth,
so a socket that goes silent costs speed, never correctness. (Orders themselves can
only be placed over REST.)

Same endpoint and subscribe message as the SDK's FyersOrderSocket. That class is not
used because it gives up after a few reconnects and leaves non-daemon threads behind.
"""

from __future__ import annotations

import json
import threading
import time

import FyresIntegration as fyi

ORDER_WS_URL = "wss://socket.fyers.in/trade/v3"
PING_INTERVAL_SEC = 10
RECONNECT_MAX_SEC = 30

# Set on every order / trade update; the engine loop waits on it.
activity = threading.Event()

_lock = threading.Lock()
_generation = 0
_socket = None
_connected = False


def is_active() -> bool:
    return _connected


def _on_message(_ws, message) -> None:
    if message == "pong":
        return
    try:
        payload = json.loads(message)
    except (TypeError, ValueError):
        return
    if isinstance(payload, dict) and ("orders" in payload or "trades" in payload):
        activity.set()


def _ping_loop(ws, generation: int) -> None:
    while generation == _generation:
        time.sleep(PING_INTERVAL_SEC)
        try:
            if not (ws.sock and ws.sock.connected):
                return
            ws.send("ping")
        except Exception:
            return


def _run(generation: int) -> None:
    global _socket, _connected
    import websocket

    from app.fyers_market_ws import _ws_access_token

    delay = 1.0
    while generation == _generation:
        token = _ws_access_token()
        if not token:
            return
        opened_at = [0.0]

        def on_open(ws) -> None:
            global _connected
            if generation != _generation:
                ws.close()
                return
            opened_at[0] = time.monotonic()
            _connected = True
            ws.send(json.dumps({"T": "SUB_ORD", "SLIST": ["orders", "trades"], "SUB_T": 1}))
            threading.Thread(
                target=_ping_loop, args=(ws, generation), name="fyers-order-ping", daemon=True
            ).start()
            print("[Fyers WS order] connected", flush=True)

        ws = websocket.WebSocketApp(
            ORDER_WS_URL,
            header={"authorization": token},
            on_open=on_open,
            on_message=_on_message,
            on_error=lambda _ws, err: print(f"[Fyers WS order] error: {err}", flush=True),
        )
        with _lock:
            if generation != _generation:
                return
            _socket = ws
        try:
            fyi.ensure_websocket_ssl_for_fyers()
            ws.run_forever()
        except Exception as e:
            print(f"[Fyers WS order] stopped: {e}", flush=True)
        if generation != _generation:
            return
        _connected = False
        # Anything could have happened while the socket was down.
        activity.set()
        if opened_at[0] and time.monotonic() - opened_at[0] > 60:
            delay = 1.0
        time.sleep(delay)
        delay = min(delay * 2, RECONNECT_MAX_SEC)


def start() -> None:
    """Non-blocking. Replaces any earlier connection (the token changes on login)."""
    global _generation
    stop()
    with _lock:
        generation = _generation
    threading.Thread(
        target=_run, args=(generation,), name="fyers-order-ws", daemon=True
    ).start()


def stop() -> None:
    global _generation, _socket, _connected
    with _lock:
        _generation += 1
        ws, _socket = _socket, None
        _connected = False
    if ws is not None:
        try:
            ws.close()
        except Exception:
            pass
