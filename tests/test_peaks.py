"""The area's vantage spots as ChaiTables' Mosaic Search finds them (terrain.peak_candidates), on made-up terrain:

  1. the tool's own numbers: 1 km squares, checks a quarter of a square out, an eye 1.8 m above the ground
  2. a plain slope: every square's top leans on the next square's, so none is a true peak; the area's
     highest point is kept all the same (the highest place it has)
  3. two hills and a pair of tops 180 m apart in neighbouring squares: one peak per hill, the lower of the
     pair dropped as not unique
  4. max_peaks keeps the highest
  5. vantage_search searches the grid and those peaks together (gridM, peaks, mosaicKm)
  6. it keeps exactly the spots whose full horizon is the lowest at some azimuth, each with both sides whole
     (all_spots: every candidate, kept or not)

    python3 tests/test_peaks.py
"""
from __future__ import annotations

import math
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from zemaneh_shamayim.terrain import terrain  # noqa: E402

S, W = 31.5, 35.0                                  # the area's south-west corner
KX = terrain.M_PER_DEG * math.cos(math.radians(S))


def at(x_km: float, y_km: float) -> tuple[float, float]:
    """(lat, lon) of a point x_km east and y_km north of the corner."""
    return S + y_km * 1000 / terrain.M_PER_DEG, W + x_km * 1000 / KX


BBOX = (S, W, *at(3.0, 3.0))                       # 3 x 3 km: nine squares
HILL_A, HILL_B, HILL_C = (0.5, 0.5), (0.93, 2.45), (1.06, 2.58)


class FakeTiles(terrain.Tiles):
    """A slope rising 20 m per km to the east, with narrow hills (200, 180 and 150 m) where asked."""

    def __init__(self, hills=()):
        self.sea_tiles = set()
        self.hills = hills

    def tile(self, lat_i, lon_i):              # no tile array: dem_step_deg takes the SRTM spacing
        return None

    def heights(self, lat, lon):
        lat, lon = np.asarray(lat, dtype=float), np.asarray(lon, dtype=float)
        x = (lon - W) * KX / 1000
        y = (lat - S) * terrain.M_PER_DEG / 1000
        h = 100 + 20 * x
        for (hx, hy), top in self.hills:
            h = h + top * np.exp(-((x - hx) ** 2 + (y - hy) ** 2) / (2 * 0.05 ** 2))
        return h

    def height(self, lat, lon):
        return float(self.heights(np.array([lat]), np.array([lon]))[0])


def km(p) -> tuple[float, float]:
    return (p[1] - W) * KX / 1000, (p[0] - S) * terrain.M_PER_DEG / 1000


def near(p, target, tol_km=0.05) -> bool:
    x, y = km(p)
    return math.hypot(x - target[0], y - target[1]) <= tol_km


def main():
    lat0, lon0 = (BBOX[0] + BBOX[2]) / 2, (BBOX[1] + BBOX[3]) / 2
    print("1. ChaiTables' numbers")
    assert terrain.MOSAIC_KM == 1.0 and terrain.PEAK_REACH == 0.25 and terrain.EYE_M == 1.8
    assert terrain.mosaic_squares(lat0, lon0, bbox=BBOX) == 9
    print("   ok: 1 km squares (9 in a 3 x 3 km area), a quarter of a square, eye 1.8 m")

    print("2. a plain slope")
    spots, h = terrain.peak_candidates(FakeTiles(), lat0, lon0, bbox=BBOX)
    assert len(spots) == 1, spots
    x, _ = km(spots[0])
    assert x > 3.0 - 0.05 and h[0] > 100 + 20 * 2.95, (x, h)
    print(f"   ok: no true peak; the area's highest point kept ({x:.2f} km east, {h[0]:.1f} m)")

    print("3. two hills and a pair of tops 180 m apart")
    hills = ((HILL_A, 200.0), (HILL_B, 180.0), (HILL_C, 150.0))
    tiles = FakeTiles(hills)
    spots, h = terrain.peak_candidates(tiles, lat0, lon0, bbox=BBOX)
    assert len(spots) == 2, [km(p) for p in spots]
    assert near(spots[0], HILL_A) and near(spots[1], HILL_B), [km(p) for p in spots]
    assert not any(near(p, HILL_C) for p in spots)
    assert list(h) == sorted(h, reverse=True)
    print(f"   ok: {[tuple(round(v, 2) for v in km(p)) for p in spots]}, highest first; the lower of the pair dropped")

    print("4. max_peaks")
    spots1, _ = terrain.peak_candidates(tiles, lat0, lon0, bbox=BBOX, max_peaks=1)
    assert len(spots1) == 1 and near(spots1[0], HILL_A)
    print("   ok: the highest only")

    print("5. vantage_search searches the grid and the peaks together")
    grid_m = 400.0                                  # coarse enough to step over the hilltops
    res = terrain.vantage_search(tiles, lat0, lon0, bbox=BBOX, grid_m=grid_m, max_km=20.0)
    grid = [c for c in terrain.candidate_grid(lat0, lon0, bbox=BBOX, grid_m=grid_m)
            if tiles.ground(*c) >= -3.0]
    assert res["peaks"] == 2 and res["candidates"] == len(grid) + 2, (res["peaks"], res["candidates"], len(grid))
    assert res["gridM"] == grid_m and res["mosaicKm"] == terrain.MOSAIC_KM
    assert res["points"]
    for q in res["points"]:
        assert abs(q["height"] - (q["ground"] + terrain.EYE_M)) < 0.11, q   # (rounded to 0.1 m)
    print(f"   ok: {res['candidates']} spots ({len(grid)} grid + 2 peaks), {len(res['points'])} vantage point(s), "
          f"eye ground + {terrain.EYE_M} m")
    print("6. the spots kept: the lowest at some azimuth, horizons whole")
    every = terrain.vantage_search(tiles, lat0, lon0, bbox=BBOX, grid_m=grid_m, max_km=20.0, all_spots=True)
    assert len(every["points"]) == res["candidates"]
    lowest = set()
    for side in ("sunrise", "sunset"):
        ang = np.array([[(q["heightM"] - p["height"]) / (q["distanceKm"] * 1000) - q["distanceKm"] * 1000 / (2 * terrain.REFF)
                         for q in p[side]] for p in every["points"]])
        lowest |= {(every["points"][k]["lat"], every["points"][k]["lon"]) for k in np.argmin(ang, axis=0)}
    kept = {(q["lat"], q["lon"]) for q in res["points"]}
    assert kept == lowest, (sorted(kept), sorted(lowest))
    whole = {(p["lat"], p["lon"]): p for p in every["points"]}
    for q in res["points"]:
        for side in ("sunrise", "sunset"):
            assert q[side] == whole[(q["lat"], q["lon"])][side], side
    assert res["fullHorizons"] is True
    print(f"   ok: {len(kept)} kept of {len(every['points'])}, each lowest somewhere, both sides whole")
    print("all peak tests passed")


if __name__ == "__main__":
    main()
