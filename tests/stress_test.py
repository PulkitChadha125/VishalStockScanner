r"""
Backend stress + leak test. Fake FYERS broker, temporary database, no live calls.

    .venv\Scripts\python.exe tests/stress_test.py

1. Engine soak: 400 full trade lifecycles (entry -> fill -> exit legs -> OCO),
   every other one with two trades open at once, plus blocked/idle ticks; Python heap must stay flat.
2. HTTP load: 32 threads hammer every page and API (reads + CRUD) for 3 x 30s
   while the real engine thread ticks; no 5xx, heap flat, no thread leak.
3. Duplicate race: 24 simultaneous POSTs of the same index -> exactly one row.

Phases 1 and 2-3 are independent; run them at the same time to save time:

    .venv\Scripts\python.exe tests/stress_test.py engine
    .venv\Scripts\python.exe tests/stress_test.py http

Exit code 0 when everything passes.
"""

import ctypes
import ctypes.wintypes as wt
import gc
import json
import random
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
import tracemalloc
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import test_end_to_end as T  # noqa: E402  (points Config at a temp DB)
from werkzeug.serving import make_server  # noqa: E402

se, repo, iss, database = T.se, T.repository, T.iss, T.database
RESULTS = {"fail": []}
se.FUNDS_SETTLE_SEC = 0.0


class PMC(ctypes.Structure):
    _fields_ = [("cb", wt.DWORD), ("PageFaultCount", wt.DWORD)] + [
        (n, ctypes.c_size_t)
        for n in ("Peak", "WS", "QPPeak", "QP", "QNPPeak", "QNP", "Pagefile", "PeakPagefile")
    ]


def rss_mb() -> float:
    k32, psapi = ctypes.windll.kernel32, ctypes.windll.psapi
    k32.GetCurrentProcess.restype = wt.HANDLE
    psapi.GetProcessMemoryInfo.argtypes = [wt.HANDLE, ctypes.POINTER(PMC), wt.DWORD]
    pmc = PMC()
    pmc.cb = ctypes.sizeof(PMC)
    ctypes.windll.psapi.GetProcessMemoryInfo(
        ctypes.windll.kernel32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb
    )
    return pmc.Pagefile / 1e6  # private bytes


def fail(msg):
    RESULTS["fail"].append(msg)
    print("  FAIL", msg, flush=True)


def traced_mb():
    gc.collect()
    return tracemalloc.get_traced_memory()[0] / 1e6


# ---------------------------------------------------------------- setup
T.install_broker()
T.install_index_fakes()
app = T.create_app()
ctx = app.app_context()
ctx.push()
T.seed()
s = repo.get_strategy_settings()
repo.update_strategy_config("00:00", "23:59", 100000, "Asia/Kolkata",
                            vwap_enabled=False, leverage_multiplier=5)
se._in_trading_window = lambda a, b: True
se._at_or_past_stop_time = lambda a: False
# Two green indexes so the gate allows BUY.
for sym, res in (("NSE:NIFTY50-INDEX", "5"), ("NSE:NIFTYPHARMA-INDEX", "15")):
    T.add_index(sym, res + "m")
    T.set_index_candles(sym, res, [T.candle(T.ist(9, 15), 100, 101)] + [
        T.candle(T.ist(9, 15) + __import__("datetime").timedelta(minutes=int(res) * k), 100, 101)
        for k in range(1, 80)
    ])


def wipe_trades():
    repo.delete_trades()
    repo.delete_order_logs()


# ---------------------------------------------------------------- 1. engine soak
def lifecycle(sym):
    T.BROKER.reset()
    T.scanner_bias("BUY")
    T.arm_entry(sym, "BUY", 100.10, fill_price=100.0)
    se._tick()
    entries = T.BROKER.legs("LIMIT", "entry")
    if not entries:
        return False
    T.BROKER.fill(entries[-1]["id"], 100.0)
    se._tick()                       # parks target + SL
    tgt = T.BROKER.legs("LIMIT", "target")
    if not tgt:
        return False
    T.disarm(sym, 102.0)
    T.BROKER.fill(tgt[-1]["id"], 102.0)
    se._tick()                       # OCO cancel + close
    se._tick()
    return se.get_open_position() is None


def two_trade_lifecycle(first, second):
    """40 shares fill, FYERS cancels the rest, a second stock is traded alongside."""
    T.BROKER.reset()
    T.scanner_bias("BUY")
    for sym, qty in ((first, 40), (second, 30)):
        T.arm_entry(sym, "BUY", 100.10, fill_price=100.0)
        se._tick()
        T.disarm(sym, 100.10)
        entry = T.BROKER.legs("LIMIT", "entry")[-1]
        T.BROKER.fill(entry["id"], 100.0, qty)
        T.BROKER.book[entry["id"]]["status"] = T.fyers_service.ORDER_STATUS_CANCELLED
        se._tick()
    if len(repo.list_open_trades_today()) != 2:
        return False
    for leg in T.BROKER.legs("LIMIT", "target"):
        T.BROKER.fill(leg["id"], 102.0)
        se._tick()
    se._tick()
    return not repo.list_open_trades_today()


def engine_soak(cycles=400, idle_per_cycle=10):
    print("\n=== 1. Engine soak (full trade lifecycles + idle/blocked ticks) ===", flush=True)
    syms = T.WATCH_SYMBOLS
    ok = 0
    samples = []
    t0 = time.perf_counter()
    for i in range(cycles):
        if i % 2:
            done = two_trade_lifecycle(syms[i % len(syms)], syms[(i + 2) % len(syms)])
        else:
            done = lifecycle(syms[i % len(syms)])
        if done:
            ok += 1
        # idle ticks: half with mixed index (blocked), half neutral scanner
        T.INDEX_CANDLES[("NSE:NIFTYPHARMA-INDEX", "15")][-1][4] = 99 if i % 2 else 101
        iss.clear_cache()
        T.arm_entry(syms[(i + 1) % len(syms)], "BUY", 100.1, 100.0)
        for _ in range(idle_per_cycle):
            se._tick()
        T.INDEX_CANDLES[("NSE:NIFTYPHARMA-INDEX", "15")][-1][4] = 101
        iss.clear_cache()
        if se.get_open_position():
            se.square_off_all_open_trades("TEST")
        wipe_trades()
        repo.delete_all_app_logs()
        T.BROKER.book.clear()
        if i == min(100, cycles // 2):
            snap_a = tracemalloc.take_snapshot()
        if i % (cycles // 8) == 0:
            samples.append((i, traced_mb(), rss_mb()))
            print(f"  cycle {i:4d}: traced {samples[-1][1]:.2f} MB, private {samples[-1][2]:.1f} MB", flush=True)
    dt = time.perf_counter() - t0
    ticks = cycles * (idle_per_cycle + 4)
    print(f"  {ok}/{cycles} lifecycles completed, {ticks} ticks in {dt:.1f}s "
          f"({dt / ticks * 1000:.2f} ms/tick)")
    if ok != cycles:
        fail(f"engine lifecycles {ok}/{cycles}")
    gc.collect()
    for st in tracemalloc.take_snapshot().compare_to(snap_a, "lineno")[:6]:
        print("   ", st)
    growth = samples[-1][1] - samples[min(2, len(samples) - 1)][1]
    print(f"  traced growth after warm-up: {growth:+.3f} MB")
    if growth > cycles / 400:  # 1 MB per 400 lifecycles
        fail(f"engine traced memory grew {growth:.2f} MB")
    return samples


# ---------------------------------------------------------------- 2. HTTP load
PORT = 5077
BASE = f"http://127.0.0.1:{PORT}"
GETS = [
    "/", "/scanner", "/index-scanner", "/order-logs", "/app-logs",
    "/api/strategy", "/api/symbols", "/api/symbols/market-book",
    "/api/scanner", "/api/scanner/status", "/api/index-scanner",
    "/api/index-scanner/status", "/api/index-scanner/options",
    "/api/logs/orders", "/api/logs/app", "/api/symbols/export.csv",
    "/api/scanner/export.csv",
    "/static/css/style.css", "/static/js/index_scanner.js",
]


def req(method, path, body=None, timeout=15):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(BASE + path, data=data, method=method,
                               headers={"Content-Type": "application/json"})
    t = time.perf_counter()
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            payload = resp.read()
            return resp.status, payload, time.perf_counter() - t
    except urllib.error.HTTPError as e:
        return e.code, e.read(), time.perf_counter() - t


def http_load(seconds=45, workers=32):
    print(f"\n=== 2. HTTP load: {workers} threads x {seconds}s, engine thread ticking ===", flush=True)
    lat, errors, codes, slow = [], [], {}, {}
    lock = threading.Lock()
    stop = time.time() + seconds

    def worker(n):
        rnd = random.Random(n)
        while time.time() < stop:
            roll = rnd.random()
            try:
                if roll < 0.80:
                    path = rnd.choice(GETS)
                    st, body, dt = req("GET", path)
                    ok = st == 200
                elif roll < 0.88:
                    st, body, dt = req("POST", "/api/index-scanner",
                                       {"symbol_name": f"STRESS{n}{rnd.randint(0, 9999)}",
                                        "time_frame": rnd.choice(["5m", "15m", "1h"])})
                    ok = st in (201, 400)
                    if st == 201:
                        rid = json.loads(body)["id"]
                        st2, _, _ = req("PUT", f"/api/index-scanner/{rid}",
                                        {"symbol_name": f"STRESSX{n}{rid}", "time_frame": "1d"})
                        st3, _, _ = req("DELETE", f"/api/index-scanner/{rid}")
                        ok = ok and st2 == 200 and st3 == 200
                        path = "index CRUD"
                    path = "POST index"
                elif roll < 0.94:
                    st, body, dt = req("POST", "/api/symbols",
                                       {"symbol_name": f"ST{n}X{rnd.randint(0, 99999)}",
                                        "time_frame": "5m", "volume_difference": 500,
                                        "stop_loss": 1, "target": 1})
                    ok = st in (201, 400)
                    if st == 201:
                        rid = json.loads(body)["id"]
                        ok = ok and req("DELETE", f"/api/symbols/{rid}")[0] == 200
                    path = "symbols CRUD"
                else:
                    st, body, dt = req("POST", "/api/logs/app",
                                       {"description": "stress", "details": {"n": n}})
                    ok = st in (200, 201)
                    path = "POST app log"
                with lock:
                    if dt > 2:
                        slow[path] = slow.get(path, 0) + 1
                    lat.append(dt)
                    codes[st] = codes.get(st, 0) + 1
                    if not ok:
                        errors.append((path, st, body[:200]))
            except Exception as exc:  # noqa: BLE001
                with lock:
                    errors.append(("exception", type(exc).__name__, str(exc)[:200]))

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    lat.sort()
    n = len(lat)
    print(f"  {n} requests ({n / seconds:.0f} req/s), status counts {codes}")
    print(f"  latency p50 {lat[n // 2] * 1000:.0f} ms, p95 {lat[int(n * .95)] * 1000:.0f} ms, "
          f"p99 {lat[int(n * .99)] * 1000:.0f} ms, max {lat[-1] * 1000:.0f} ms")
    if slow:
        print("  requests slower than 2s by path:", slow)
    if errors:
        fail(f"{len(errors)} HTTP errors; first: {errors[:5]}")
    else:
        print("  0 errors")


def duplicate_race(workers=24):
    print(f"\n=== 3. Duplicate race: {workers} simultaneous POSTs of the same index ===", flush=True)
    barrier = threading.Barrier(workers)
    out = []

    def go():
        barrier.wait()
        out.append(req("POST", "/api/index-scanner",
                       {"symbol_name": "NIFTYIT", "time_frame": "30m"})[0])

    ts = [threading.Thread(target=go) for _ in range(workers)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    rows = [r for r in repo.list_index_scanner_symbols()
            if r["symbol_name"] == "NSE:NIFTYIT-INDEX" and r["time_frame"] == "30m"]
    print(f"  statuses {sorted(out)}; rows in DB: {len(rows)}")
    if len(rows) != 1 or out.count(201) != 1:
        fail(f"duplicate race created {len(rows)} rows")
    for r in rows:
        repo.delete_index_scanner_symbol(r["id"])


def soak_without_disk_flushes(cycles=400):
    """The soak measures memory, not disk: skip fsync on its throwaway database."""
    connect = sqlite3.connect

    def fast_connect(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.execute("PRAGMA synchronous=OFF")
        return conn

    sqlite3.connect = fast_connect
    try:
        engine_soak(cycles)
    finally:
        sqlite3.connect = connect


def soak_in_parts(parts=4):
    """The same 400 lifecycles, split over processes with their own databases."""
    procs = [
        subprocess.Popen(
            [sys.executable, __file__, "engine-part"], text=True, encoding="utf-8",
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        for _ in range(parts)
    ]
    outputs = [None] * parts

    def read(n):
        outputs[n] = procs[n].communicate()[0]

    readers = [threading.Thread(target=read, args=(n,)) for n in range(parts)]
    [t.start() for t in readers]
    [t.join() for t in readers]
    for n, (proc, out) in enumerate(zip(procs, outputs), 1):
        print(f"\n--- part {n}: exit {proc.returncode} ---")
        print("\n".join(
            line for line in out.splitlines()
            if line.startswith(("  cycle", "  traced", "RESULT", "Traceback"))
            or "lifecycles" in line or "FAIL" in line or "Error" in line
        ))
        if proc.returncode:
            fail(f"engine part {n} failed")


def finish():
    print("\nRESULT:", "PASS" if not RESULTS["fail"] else f"FAIL {RESULTS['fail']}")
    return 1 if RESULTS["fail"] else 0


def main():
    phase = sys.argv[1] if len(sys.argv) > 1 else "all"
    if phase not in ("all", "engine", "engine-part", "http"):
        sys.exit("usage: stress_test.py [engine|http]")
    tracemalloc.start()  # one frame: results are grouped by line only
    if phase == "engine":
        soak_in_parts()
        return finish()
    if phase == "engine-part":
        soak_without_disk_flushes(100)
        return finish()
    if phase == "all":
        soak_without_disk_flushes()

    # Engine back to a quiet state but running in its real thread for the HTTP phase.
    wipe_trades()
    for name in T.WATCH_SYMBOLS:
        T.disarm(name, 100.0)
    server = make_server("127.0.0.1", PORT, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    ok, msg = se.start()
    print("\nengine start:", ok, msg)

    base_threads = threading.active_count()
    http_load(seconds=10, workers=16)  # warm-up
    m0, r0 = traced_mb(), rss_mb()
    snap0 = tracemalloc.take_snapshot()
    th0 = threading.active_count()
    for rnd in range(3):
        http_load(seconds=30, workers=32)
        print(f"  after round {rnd + 1}: traced {traced_mb():.2f} MB, private {rss_mb():.1f} MB, "
              f"threads {threading.active_count()}", flush=True)
    m1, r1 = traced_mb(), rss_mb()
    print(f"\n  HTTP phase traced growth {m1 - m0:+.2f} MB, private {r1 - r0:+.1f} MB, "
          f"threads {th0} -> {threading.active_count()} (base {base_threads})")
    top = tracemalloc.take_snapshot().compare_to(snap0, "lineno")[:8]
    for st in top:
        print("   ", st)
    if m1 - m0 > 5:
        fail(f"HTTP phase traced memory grew {m1 - m0:.1f} MB")
    if threading.active_count() > th0 + 2:
        fail("thread leak")

    duplicate_race()
    se.stop(square_off=True)
    server.shutdown()
    return finish()


if __name__ == "__main__":
    sys.exit(main())
