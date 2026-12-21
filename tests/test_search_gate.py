"""terrain.SEARCH_GATE bounds how many spots are traced at once, whatever the number of threads.

    python tests/test_search_gate.py
"""
import sys
import tempfile
import threading
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from zemaneh_shamayim.terrain import kernel, terrain  # noqa: E402


def check(ok, what):
    print(("ok   " if ok else "FAIL ") + what)
    if not ok:
        sys.exit(1)


class Counting:
    def __init__(self, at_once):
        self.sem, self.lock = threading.BoundedSemaphore(at_once), threading.Lock()
        self.now = self.most = self.entered = 0

    def __enter__(self):
        self.sem.acquire()
        with self.lock:
            self.now += 1
            self.entered += 1
            self.most = max(self.most, self.now)
        time.sleep(0.01)                       # so that threads do overlap

    def __exit__(self, *exc):
        with self.lock:
            self.now -= 1
        self.sem.release()


with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
    for la in (30, 31, 32):
        for lo in (34, 35, 36):
            np.save(Path(d) / f"{terrain.tile_name(la, lo)}.npy", np.full((1201, 1201), 100, np.int16))
    tiles = terrain.Tiles(Path(d), "")
    args = dict(radius_km=0.25, max_km=25, max_candidates=20)
    plain = terrain.horizon_set(tiles, 31.5, 35.5, **args)
    gate = terrain.SEARCH_GATE = Counting(2)
    gated = terrain.horizon_set(tiles, 31.5, 35.5, threads=8, **args)
    check(gated == plain, "the same answer through the gate")
    check(gate.entered == plain["candidates"], f"every spot goes through it ({gate.entered})")
    want = 2 if kernel.available() else 1
    check(gate.most == want and gate.now == 0, f"never more than {want} at once ({gate.most}), all released")
