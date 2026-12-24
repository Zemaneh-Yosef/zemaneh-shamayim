"""The horizon workers shut down when idle (serve.BuildPool, terrain.worker_idle_s) and started again on the next
need, without network: retired once idle, never during a computation or a fine_version call; a call that comes
during the shutdown answered by a new pool; many calls spaced around the idle time all answered; a worker that
dies; 0 for never.

    python3 tests/test_worker_idle.py
"""
from __future__ import annotations

import json
import os
import random
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from zemaneh_shamayim.common import load_config  # noqa: E402
from zemaneh_shamayim.server import serve  # noqa: E402

BOX = (31.0, 35.0, 31.05, 35.05)


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("  ok:", msg)


def until(cond, limit_s=30.0):
    t0 = time.monotonic()
    while not cond():
        if time.monotonic() - t0 > limit_s:
            return False
        time.sleep(0.02)
    return True


def make_pool(cfg, idle_s, retired=None):
    return serve.BuildPool(cfg, 2, lambda *a: None, idle_s=idle_s, on_retired=retired)


def run(tmp: Path):
    (tmp / "tiles").mkdir()
    (tmp / "config.json").write_text(json.dumps({
        "data_dir": str(tmp / "data"),
        "terrain": {"tiles_dir": str(tmp / "tiles"), "tiles_url": "", "max_parallel": 2, "worker_idle_s": 7,
                    # a fine source that builds nothing: fine_version answers None
                    "fine": {"auto_build": False, "sources": [{"name": "none", "paths": ["nothing.tif"]}]}}}))
    cfg = load_config(str(tmp / "config.json"))

    print("1. retired when idle, started again")
    check(serve.Horizons(cfg).pool.idle_s == 7, "terrain.worker_idle_s is the pool's idle time")
    retired = []
    pool = make_pool(cfg, 0.5, lambda: retired.append(time.monotonic()))
    check(pool._call(abs, -3) == 3, "a call answered")
    procs = pool.processes()
    check(procs and all(p.is_alive() for p in procs), f"by {len(procs)} worker process(es)")
    check(until(lambda: retired), "retired after the idle time")
    check(not pool.processes() and until(lambda: not any(p.is_alive() for p in procs), 5), "its processes have ended")
    check(pool._call(abs, -4) == 4 and pool.processes(), "the next call started a new pool")
    check(until(lambda: len(retired) == 2), "which retires in its turn")

    print("2. never while something is under way")
    n = len(retired)
    pool._call(abs, -1)
    first = pool.executor
    t0 = time.monotonic()
    pool._call(time.sleep, 2.0)
    check(pool.executor is first and len(retired) == n, "a computation four times the idle time kept its pool")
    check(until(lambda: len(retired) == n + 1) and time.monotonic() - t0 >= 2.45, "the idle time counts from its end")
    check(pool.fine_version(BOX) is None and until(lambda: len(retired) == n + 2), "fine_version counts as a use too")

    print("3. a call that comes during the shutdown")
    pool._call(abs, -1)
    old, real = pool.executor, pool.executor.shutdown
    entered, go = threading.Event(), threading.Event()

    def slow_shutdown(*a, **kw):
        entered.set()
        go.wait(30)
        return real(*a, **kw)
    old.shutdown = slow_shutdown
    check(entered.wait(30), "a shutdown under way (held up here)")
    check(pool._call(abs, -5) == 5 and pool.executor is not old, "the call was answered by a new pool meanwhile")
    go.set()
    n = len(retired)
    check(until(lambda: len(retired) >= n + 1), "and the old one's shutdown finished")

    print("4. calls spaced around the idle time, from several threads")
    retired.clear()
    pool = make_pool(cfg, 0.05, lambda: retired.append(1))
    errors, answered, end = [], [], time.monotonic() + 8

    def caller(seed):
        r = random.Random(seed)
        while time.monotonic() < end:
            x = r.randrange(1000)
            try:
                if x % 5 == 0:
                    ok = pool.fine_version(BOX) is None
                elif x % 7 == 0:
                    ok = pool._call(time.sleep, 0.08) is None
                else:
                    ok = pool._call(abs, -x) == x
                answered.append(ok)
            except Exception as e:                 # noqa: BLE001 (any failure is one)
                errors.append(repr(e))
            time.sleep(r.choice((0.0, 0.05, 0.06, 0.2, 0.3)))
    ts = [threading.Thread(target=caller, args=(s,)) for s in range(3)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(60)
    check(not any(t.is_alive() for t in ts), "no call hung")
    check(not errors and all(answered), f"all {len(answered)} answered right {errors[:2]}")
    check(len(retired) >= 2, f"while the pool was retired {len(retired)} times")
    check(until(lambda: pool.executor is None and pool.busy == 0), "and once more at the end, with nothing counted busy")

    print("5. a worker that dies")
    retired.clear()
    pool = make_pool(cfg, 0.5, lambda: retired.append(1))
    try:
        pool._call(os._exit, 1)
        check(False, "a dead worker is reported")
    except RuntimeError as e:
        check("worker process died" in str(e), "a dead worker is reported")
    check(pool.busy == 0 and pool._call(abs, -6) == 6, "the next call gets a new pool")
    check(until(lambda: retired), "which retires when idle")

    print("6. worker_idle_s 0: never")
    pool = make_pool(cfg, 0)
    pool._call(abs, -1)
    time.sleep(0.7)
    check(pool.processes() and not pool.watching, "the workers stay")
    pool.shutdown()
    print("OK")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as d:
        run(Path(d))
