"""/v1/terrain-version while the workers are busy: a request whose fine terrain is still to be built is told
"computing" after tile_answer_within_s, and never holds a request thread until a worker is free (which once
left the whole API unanswering). The workers are stood in for by a build that waits until told.

    python3 tests/test_terrain_version_wait.py
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import numpy as np
import rasterio
from rasterio.transform import from_origin

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from zemaneh_shamayim.server import serve  # noqa: E402
from zemaneh_shamayim.common import load_config  # noqa: E402


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("  ok:", msg)


def get(url):
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return r.status, json.loads(r.read()), time.monotonic() - t0
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read()), time.monotonic() - t0


def run(tmp: Path):
    step = 1 / 1200
    with rasterio.open(tmp / "fine.tif", "w", driver="GTiff", width=1200, height=1200, count=1, dtype="float32",
                       crs="EPSG:4326", nodata=-9999, transform=from_origin(35.0, 32.0, step, step)) as ds:
        ds.write(np.full((1200, 1200), 200, "float32"), 1)
    cfgp = tmp / "config.json"
    cfgp.write_text(json.dumps({
        "data_dir": str(tmp / "data"),
        "terrain": {"tiles_dir": str(tmp / "tiles"), "tiles_url": "", "tile_answer_within_s": 0.3, "max_parallel": 2,
                    "fine": {"max_km": 2.0, "step_arcsec": 1, "auto_build": True,
                             "sources": [{"name": "fine", "vertical_crs": "EPSG:3855",
                                          "paths": [str(tmp / "fine.tif")]}]}},
        "api": {"max_threads": 4}}))
    cfg = load_config(str(cfgp))
    serve.Handler.store = serve.Store(cfg)
    hz = serve.Handler.horizons = serve.Horizons(cfg)
    free = threading.Event()
    calls = []

    def build(box):                                  # a worker that is busy until `free`
        calls.append(box)
        free.wait(30)
        return hz.tiles.fine.version(*box)
    hz.pool.fine_version = build
    srv = serve.APIServer(("127.0.0.1", 0), serve.Handler, cfg["api"]["max_threads"])
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    urls = [f"{base}/v1/terrain-version?lat={lat}&lon=35.45" for lat in np.arange(31.15, 31.90, 0.1).round(2)]
    got = []
    ts = [threading.Thread(target=lambda u=u: got.append(get(u))) for u in urls]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    check(len(got) == 8 and all(st == 503 and b.get("computing") and b.get("retryAfterS") for st, b, _ in got),
          "8 places at once, more than api.max_threads = 4, the workers busy: each told \"computing\"")
    st, _, dt = get(base + "/v1/nothing-here")
    check(st == 404 and dt < 2, f"another request answered meanwhile ({dt * 1000:.0f} ms)")
    get(urls[0])
    check(len(calls) == 8, "asking again joins the build under way")

    free.set()
    t0 = time.monotonic()
    while hz.jobs and time.monotonic() - t0 < 20:
        time.sleep(0.05)
    st, body, _ = get(urls[0])
    check(st == 200 and body["fine"] == hz.fine["sig"] and not hz.jobs, "once built: the version, at once")
    srv.shutdown()
    print("OK")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
        run(Path(d))
