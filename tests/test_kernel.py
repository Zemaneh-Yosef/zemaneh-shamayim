"""The compiled angle calculation (terrain/kernel.py, native/) gives the numpy code's answers, and areas traced on
threads give the same ones as one at a time. Without network; skipped where the library isn't built.

    cargo build --release --manifest-path zemaneh_shamayim/terrain/native/Cargo.toml
    python3 tests/test_kernel.py

Synthetic terrain: rough hills (plain int16 tiles, one missing: open sea), a fine chunk folder with holes (NaN)
and ridges, a measured sea level, and places west and south of 0.
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from zemaneh_shamayim.terrain import dem_layers, kernel, sea, terrain  # noqa: E402

STEP_ARCSEC = 1.0          # the fine chunks here: coarse enough to write quickly


class Hills(terrain.Tiles):
    """1201 x 1201 tiles held in memory; the tiles east of `shore` are open sea."""

    def __init__(self, folder, shore: int, dtype):
        super().__init__(folder, url_template=None)
        self.made, self.shore, self.dtype = {}, shore, dtype

    def tile(self, i, j):
        if j >= self.shore:
            self.sea_tiles.add(terrain.tile_name(i, j))
            return None
        if (i, j) not in self.made:
            x = np.linspace(0, 1, 1201)
            a = 300 + 220 * np.sin(37 * x)[None, :] * np.cos(29 * x)[:, None]
            a = a + np.random.default_rng((i * 1000 + j) % 2 ** 32).normal(0, 12, a.shape)
            a[:200] = 0                                     # a strip of sea inside the tile
            self.made[(i, j)] = np.rint(a).astype(self.dtype)
        return self.made[(i, j)]


def write_fine(folder: Path, lat: float, lon: float) -> "dem_layers.FineTiles":
    fine = folder / "fine"
    fine.mkdir()
    ft = dem_layers.FineTiles.from_dir(fine, max_km=4.0, step_arcsec=STEP_ARCSEC)
    rng = np.random.default_rng(5)
    for i in range(int(np.floor(lat * 10)) - 1, int(np.floor(lat * 10)) + 2):
        for j in range(int(np.floor(lon * 10)) - 1, int(np.floor(lon * 10)) + 2):
            a = (320 + rng.normal(0, 25, (ft.n, ft.n))).astype(np.float32)
            a[rng.random(a.shape) < 0.05] = np.nan          # holes: the 1" tiles there
            if (i + j) % 3:                                 # some chunks have no file: no fine data
                np.save(fine / f"{ft.chunk_name((i, j))}.npy", a)
    return ft


def both(fn):
    """fn() with the compiled code and with numpy."""
    dll = kernel._dll
    compiled = fn()
    try:
        kernel._dll = None
        return compiled, fn()
    finally:
        kernel._dll = dll


def differences(a, b, path="", out=None) -> list:
    out = [] if out is None else out
    if isinstance(a, dict) and isinstance(b, dict):
        for k in a.keys() | b.keys():
            differences(a.get(k), b.get(k), f"{path}.{k}", out)
    elif isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)) and len(a) == len(b):
        for x, y in zip(a, b):
            differences(x, y, path, out)
    elif a != b:
        out.append((path, a, b))
    return out


def main() -> int:
    if not kernel.available():
        print("SKIP the compiled calculation isn't built (see this file's first lines)")
        return 0
    ok = True

    def check(cond, msg):
        nonlocal ok
        print(("PASS " if cond else "FAIL ") + msg)
        ok &= bool(cond)

    def same(msg, fn):
        a, b = both(fn)
        d = differences(a, b)
        check(not d, f"{msg}: same as numpy" + (f" ({len(d)} differ, e.g. {d[0]})" if d else ""))
        return a

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        places = ((31.75, 35.22, np.int16), (-33.91, -70.62, np.float32), (0.02, -0.02, np.int16))
        for n, (lat, lon, dtype) in enumerate(places):
            tiles = Hills(tmp / f"t{n}", int(np.floor(lon)) + 1, dtype)
            label = f"{lat}, {lon} {dtype.__name__}"
            r = same(f"point {label}", lambda: terrain.horizon_set(tiles, lat, lon, max_km=60))
            check(any("alternates" in q for q in r["points"][0]["sunrise"]), "  (it has alternates)")
            same(f"point with the Moon {label}", lambda: terrain.horizon_set(tiles, lat, lon, max_km=30, moon=True))

        lat, lon = places[0][:2]
        tiles = Hills(tmp / "fine-t", 36, np.int16)
        tiles.fine = write_fine(tmp, lat, lon)
        with_fine = same("point with fine terrain", lambda: terrain.horizon_set(tiles, lat, lon, max_km=30))
        fine, tiles.fine = tiles.fine, None
        without = terrain.horizon_set(tiles, lat, lon, max_km=30)
        tiles.fine = fine
        check(with_fine["points"][0]["sunrise"] != without["points"][0]["sunrise"], "  (the fine data is read)")

        class Sea:
            def at(self, lat, lon):
                return 0.65

        tiles.sea = Sea()
        check(isinstance(sea.view(tiles, lat, lon), sea.AboveSea), "heights counted from the sea")
        same("point above the measured sea", lambda: terrain.horizon_set(tiles, lat, lon, max_km=30))
        area = same("area", lambda: terrain.horizon_set(tiles, lat, lon, radius_km=0.25, max_km=25, moon=True,
                                                        max_candidates=40))
        threaded = terrain.horizon_set(tiles, lat, lon, radius_km=0.25, max_km=25, moon=True, max_candidates=40,
                                       threads=8)
        check(threaded == area, f"area on 8 threads: the same answer ({area['candidates']} spots)")
        seen = []
        terrain.horizon_set(tiles, lat, lon, radius_km=0.25, max_km=25, max_candidates=40, threads=4,
                            progress=lambda done, total: seen.append((done, total)))
        check(seen == [(k + 1, area["candidates"]) for k in range(area["candidates"])], "progress counts every spot")

        plain = terrain.Tiles(tmp / "none", url_template=None)
        try:
            terrain.horizon_set(plain, lat, lon, max_km=20)
            check(False, "a missing tile is an error")
        except FileNotFoundError:
            check(True, "a missing tile is the same error as with numpy")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
