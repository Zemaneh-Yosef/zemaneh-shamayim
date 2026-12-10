"""What requests alone cannot make the server do (no network): a map tile's zoom is checked before any arithmetic
on it, non-finite parameters are refused, at most terrain.max_waiting requests wait for a computation at once and
at most terrain.max_jobs computations are queued (the rest are told "computing" at once), old finished jobs are
dropped, and nothing new is started on a nearly full disk while stored answers are still served.

    python3 tests/test_request_limits.py

terrain.horizon_set is replaced by a slow one, computed in threads (terrain.worker_processes = false), as in
test_horizon_pending.py.
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from zemaneh_shamayim.server import serve  # noqa: E402
from zemaneh_shamayim.terrain import terrain  # noqa: E402
from zemaneh_shamayim.terrain import terrain_tiles  # noqa: E402
from zemaneh_shamayim.common import DiskFloor, load_config  # noqa: E402


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("  ok:", msg)


def run(tmp: Path):
    tiles = tmp / "tiles"
    tiles.mkdir()
    (tiles / "N31E035.hgt").write_bytes(np.full((3601, 3601), 100, dtype=">i2").tobytes())
    cfgp = tmp / "config.json"
    cfgp.write_text(json.dumps({"data_dir": str(tmp / "data"),
                                "terrain": {"tiles_dir": str(tiles), "tiles_url": "", "answer_within_s": 1.0,
                                            "worker_processes": False, "max_waiting": 2, "max_jobs": 4}}))
    cfg = load_config(str(cfgp))
    slow = {"s": 3.0}

    def slow_horizon_set(*a, **k):
        time.sleep(slow["s"])
        return {"mode": "point", "points": [{"lat": a[1], "lon": a[2], "ground": 100.0, "height": 101.7, "sunrise": []}]}

    terrain.horizon_set = slow_horizon_set
    serve.Handler.store = serve.Store(cfg)
    hz = serve.Handler.horizons = serve.Horizons(cfg)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    root = f"http://127.0.0.1:{srv.server_address[1]}"

    def get(path):
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(root + path) as r:
                return r.status, json.loads(r.read()) if "json" in r.headers["Content-Type"] else r.read(), time.monotonic() - t0
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read()), time.monotonic() - t0

    print("1. a map tile's zoom")
    for z in ("30000000000", "9" * 300, "15", "7"):
        st, body, dt = get(f"/v1/terrain-tiles/{z}/0/0.png")
        check(st == 404 and dt < 1.0, f"zoom {z[:12]}{'...' if len(z) > 12 else ''}: 404 at once ({dt * 1000:.0f} ms)")
    st, _, dt = get(f"/v1/terrain-tiles/14/{2 ** 14}/0.png")
    check(st == 404, "x past the zoom's range: 404")
    try:
        terrain_tiles.check(10 ** 10, 0, 0)
        check(False, "terrain_tiles.check refuses a huge zoom")
    except ValueError:
        check(True, "terrain_tiles.check refuses a huge zoom before 2 ** z")
    st, body, _ = get("/v1/terrain-tiles/12/2452/1670.png")          # inside N31E035, which is on disk
    check(st == 200 and body[:4] == b"\x89PNG", "a real tile is still served")

    print("2. non-finite parameters")
    for q in ("eye=nan", "grid_m=inf", "height=nan", "min_km=-inf", "radius_km=nan"):
        st, body, _ = get(f"/v1/horizon?lat=31.5&lon=35.5&{q}")
        check(st == 400 and "finite" in body["error"], f"{q}: 400")
    check(not hz.jobs, "none of them started a computation")

    print("3. requests waiting at once (max_waiting = 2)")
    out = []
    ths = [threading.Thread(target=lambda i=i: out.append(get(f"/v1/horizon?lat=31.5&lon=35.{50 + i}"))) for i in range(4)]
    for t in ths:
        t.start()
        time.sleep(0.05)
    for t in ths:
        t.join()
    quick = [o for o in out if o[2] < 0.5]
    waited = [o for o in out if o[2] >= 0.9]
    check(all(o[0] == 503 and o[1].get("computing") for o in out), "all four are computing")
    check(len(waited) == 2 and len(quick) == 2, "two waited answer_within_s; the other two were told at once")
    check(len(hz.jobs) == 4, "all four computations run in the background all the same")

    print("4. computations queued at once (max_jobs = 4)")
    st, body, dt = get("/v1/horizon?lat=31.5&lon=35.60")
    check(st == 503 and body.get("computing") and "busy" in body["error"] and dt < 0.5 and body["retryAfterS"] == 30,
          f"a fifth place is not queued: {body['error']}")
    check(len(hz.jobs) == 4, "and no job was made for it")
    st, body, _ = get("/v1/horizon?lat=31.5&lon=35.50")
    check(st in (200, 503) and "busy" not in body.get("error", ""), "a place already queued is still joined")
    t0 = time.monotonic()                          # two at a time (terrain.max_parallel)
    while hz.jobs and time.monotonic() - t0 < 20:
        time.sleep(0.2)
    st, body, dt = get("/v1/horizon?lat=31.5&lon=35.50")
    check(st == 200 and not hz.jobs, "once they are done, served from the stored files, and the queue is empty")
    slow["s"] = 0.05
    st, _, _ = get("/v1/horizon?lat=31.5&lon=35.60")
    check(st == 200, "and the fifth place is computed when asked again")

    print("5. old finished jobs")
    done = threading.Event()
    done.set()
    hz.jobs["old"] = {"done": done, "finished": time.monotonic() - 301, "body": b"x" * 1000, "error": None}
    hz.jobs["recent"] = {"done": done, "finished": time.monotonic() - 10, "body": b"x", "error": None}
    get("/v1/horizon?lat=31.5&lon=35.61")
    check("old" not in hz.jobs and "recent" in hz.jobs, "dropped when the next computation starts (after 300 s)")
    del hz.jobs["recent"]

    print("6. a nearly full disk")
    check(not DiskFloor(tmp, None).low() and not DiskFloor(tmp, 0).low(), "no floor: never low")
    check(DiskFloor(tmp, 1e9).low() and not DiskFloor(tmp, 1e-6).low(), "low under the floor, not above it")
    hz.disk.min_free, hz.disk._at = 1e30, -1e9
    st, body, _ = get("/v1/horizon?lat=31.5&lon=35.70")
    check(st == 503 and "disk" in body["error"] and not body.get("computing"), f"a new place: 503 ({body['error'][:40]}...)")
    st, _, _ = get("/v1/horizon?lat=31.5&lon=35.50")
    check(st == 200, "a stored answer is still served")
    before = len(hz.cesium.fetching)
    hz.cesium._fetch_later(np.array([[40.5]]), np.array([[20.5]]))
    check(len(hz.cesium.fetching) == before, "the 3D view fetches no 1\" tile")
    try:
        hz.cesium.aws.tile(5, 1, 1)
        check(False, "nor an AWS tile")
    except RuntimeError as e:
        check("disk" in str(e), "nor an AWS tile")
    srv.shutdown()
    print("OK")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as d:
        run(Path(d))
