"""Measured sea level: terrain heights counted from the sea that is actually there.

The layered terrain's heights are on EGM2008 (datum.py), and the sea's surface is not the geoid: it stands up to
about a metre above or below it (the currents' own slope; below it off the US east coast). The website puts the
sea horizon at 0 m, so a horizon computation counts every height from the local mean sea level instead:
height above sea = EGM2008 height - sea height. Heights of exactly 0 are the sea itself (datum.py keeps them)
and stay 0. One sea height per computation, the one at its place: across the few km to a sea horizon it changes
by centimetres.

The sea height comes from two AVISO grids, built into one small file:

    python -m zemaneh_shamayim.terrain.sea --mdt mdt_hybrid_cnes_cls22_cmems2020_global.nc \\
        --mss mss_hybrid2023_SIO_CNES-CLS_DTU_Ewgs84.nc --out sea-level.tif

The mean dynamic topography (MDT, DOI 10.24400/527896/a01-2024.010) is the sea's height above a geoid, but not
above EGM2008. The mean sea surface (MSS, DOI 10.24400/527896/a01-2024.002) is its height above the WGS84
ellipsoid, so MSS - EGM2008 geoid is its height above EGM2008, but noisier near coasts. The constant between the
two is computed here: the median of (MSS - geoid - MDT) over the open ocean, so no fitted number is committed.
MSS is in the mean-tide system and the geoid tide-free; matching them first narrows the middle two thirds of the
differences from 0.20 m to 0.05 m. Against 152 US tide gauges the result is off by a median 0.09 m (90% within
0.17 m), against 0.18 m (0.48 m) for a sea taken as 0 on EGM2008.

Where the MDT has no value (coasts, harbours, land) the nearest sea's is used. Set `terrain.sea_level` to the
file's path (relative to data_dir). Both grids are AVISO's, licensed by CNES: attribute them, and don't commit
or serve the originals.
"""
from __future__ import annotations

import argparse
import hashlib
import math
from pathlib import Path

import numpy as np

# the latitudes the horizon service covers (README: between 60 S and 60 N); beyond them sea ice makes both grids poorer
OCEAN_LAT = 60.0
LOVE_K = 0.3                       # the conventional tidal Love number between the mean-tide and tide-free systems


class SeaLevel:
    """The sea's height above EGM2008 (m) anywhere, from the file `build` writes."""

    def __init__(self, path: Path):
        import rasterio
        path = Path(path)
        with rasterio.open(path) as d:
            self.grid = d.read(1)
            t = d.transform
        self.west, self.dx, self.north, self.dy = t.c, t.a, t.f, t.e
        self.signature = hashlib.sha1(path.read_bytes()).hexdigest()[:10]

    def at(self, lat: float, lon: float) -> float:
        h, w = self.grid.shape
        r = min(max((lat - self.north) / self.dy - 0.5, 0.0), h - 1.000001)
        c = ((lon - self.west) / self.dx - 0.5) % w
        i, j = int(r), int(c)
        fy, fx = r - i, c - j
        a, b = self.grid[i, j], self.grid[i, (j + 1) % w]
        c_, d_ = self.grid[i + 1, j], self.grid[i + 1, (j + 1) % w]
        return float(a * (1 - fy) * (1 - fx) + b * (1 - fy) * fx + c_ * fy * (1 - fx) + d_ * fy * fx)


class AboveSea:
    """A terrain.Tiles whose heights count from the local sea level (`offset` m above EGM2008); 0 stays the sea."""

    def __init__(self, tiles, offset: float):
        self.raw, self.offset = tiles, offset
        fine = getattr(tiles, "fine", None)
        self.fine = _Fine(fine, offset) if fine is not None else None

    def __getattr__(self, name):
        return getattr(self.raw, name)

    def heights(self, lat, lon):
        return relative(self.raw.heights(lat, lon), self.offset)

    def ground_heights(self, lat, lon):
        return relative(self.raw.ground_heights(lat, lon), self.offset)

    def height(self, lat: float, lon: float) -> float:
        return float(self.heights(np.array([lat]), np.array([lon]))[0])

    def ground(self, lat: float, lon: float) -> float:
        return float(self.ground_heights(np.array([lat]), np.array([lon]))[0])


class _Fine:
    def __init__(self, fine, offset: float):
        self.raw, self.offset = fine, offset

    def __getattr__(self, name):
        return getattr(self.raw, name)

    def heights(self, lat, lon):
        return relative(self.raw.heights(lat, lon), self.offset)


def relative(h: np.ndarray, offset: float) -> np.ndarray:
    return np.where(h == 0, 0.0, h - offset)


def view(tiles, lat: float, lon: float):
    """`tiles` counted from the sea at (lat, lon), if it has a measured sea level (tiles.sea)."""
    sea = getattr(tiles, "sea", None)
    if sea is None or isinstance(tiles, AboveSea):
        return tiles
    return AboveSea(tiles, sea.at(lat, lon))


def fill_nearest(a: np.ndarray) -> np.ndarray:
    """Every NaN cell takes the mean of its nearest ring of neighbours that have a value, ring by ring outward;
    columns wrap around the globe."""
    a = a.copy()
    h, w = a.shape
    todo = np.flatnonzero(np.isnan(a))
    while todo.size:
        r, c = np.divmod(todo, w)
        total, n = np.zeros(todo.size), np.zeros(todo.size)
        for dr, dc in ((-1, 0), (1, 0), (0, -1), (0, 1)):
            v = a[np.clip(r + dr, 0, h - 1), (c + dc) % w]
            ok = np.isfinite(v)
            total[ok] += v[ok]
            n[ok] += 1
        got = n > 0
        if not got.any():
            raise ValueError("the grid has no sea cell at all")
        a.flat[todo[got]] = total[got] / n[got]
        todo = todo[~got]
    return a


def tide(lat: np.ndarray) -> np.ndarray:
    """Mean-tide geoid minus tide-free geoid (m)."""
    return (1 + LOVE_K) * (0.099 - 0.296 * np.sin(np.radians(lat)) ** 2)


def ocean_constant(mdt: np.ndarray, transform, mss_path: str, step: int = 8) -> float:
    """Median of (MSS - EGM2008 geoid - tide - MDT) over open-ocean cells, weighted by their area: every
    `step`th MDT cell (1 degree on the 1/8 degree grid)."""
    import rasterio
    from zemaneh_shamayim.terrain import datum
    with rasterio.open(f"netcdf:{mss_path}:mssh") as d:
        mss, mt = d.read(1), d.transform
    rows = np.arange(step // 2, mdt.shape[0], step)
    cols = np.arange(step // 2, mdt.shape[1], step)
    lat = transform.f + (rows + 0.5) * transform.e
    rows, lat = rows[np.abs(lat) <= OCEAN_LAT], lat[np.abs(lat) <= OCEAN_LAT]
    lon = transform.c + (cols + 0.5) * transform.a
    lon, lat = np.meshgrid(lon, lat)
    m = mdt[np.ix_(rows, cols)]
    i = np.clip(((lat - mt.f) / mt.e).astype(int), 0, mss.shape[0] - 1)
    j = (((lon % 360) - mt.c) / mt.a).astype(int) % mss.shape[1]
    s = mss[i, j]
    ok = np.isfinite(m) & (s != np.iinfo(np.int32).max)
    # block by block: the geoid grid is read in blocks, and jumping about reloads them
    order = np.lexsort((np.floor(lon[ok] / 10), np.floor(lat[ok] / 10)))
    lo, la = lon[ok][order], lat[ok][order]
    geoid = np.asarray(datum._geoid(datum.EGM2008_GRID).transform(lo, la, np.zeros(lo.size))[2])
    diff = s[ok][order] * 1e-4 - geoid - tide(la) - m[ok][order]
    weight = np.cos(np.radians(la))
    by = np.argsort(diff)
    total = np.cumsum(weight[by])
    return float(diff[by][np.searchsorted(total, total[-1] / 2)])


def build(mdt_path: str, mss_path: str, out: Path) -> float:
    """Writes the sea-height grid (MDT + the ocean constant, filled to the whole globe); returns the constant."""
    import rasterio
    with rasterio.open(f"netcdf:{mdt_path}:mdt") as d:
        raw, transform = d.read(1), d.transform
    mdt = np.where(raw == -2147483647, np.nan, raw * 1e-4)
    if transform.e > 0:                                     # south-up: turn north-up
        mdt = mdt[::-1]
        transform = rasterio.Affine(transform.a, 0, transform.c, 0, -transform.e,
                                    transform.f + mdt.shape[0] * transform.e)
    constant = ocean_constant(mdt, transform, mss_path)
    grid = (fill_nearest(mdt) + constant).astype(np.float32)
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with rasterio.open(out, "w", driver="GTiff", width=grid.shape[1], height=grid.shape[0], count=1,
                       dtype="float32", crs="EPSG:4326", transform=transform, compress="deflate") as d:
        d.write(grid, 1)
        d.update_tags(constant_m=f"{constant:.4f}", sources="AVISO MDT 10.24400/527896/a01-2024.010 and MSS "
                      "10.24400/527896/a01-2024.002, licensed by CNES; modified (constant added, filled)")
    return constant


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Build the sea-height grid (see this module's docstring).")
    ap.add_argument("--mdt", required=True, help="AVISO mean dynamic topography (NetCDF)")
    ap.add_argument("--mss", required=True, help="AVISO mean sea surface above the WGS84 ellipsoid (NetCDF)")
    ap.add_argument("--out", required=True, type=Path)
    a = ap.parse_args(argv)
    constant = build(a.mdt, a.mss, a.out)
    s = SeaLevel(a.out)
    print(f"constant {constant:+.3f} m; off New York {s.at(40.3, -73.6):+.2f} m, off San Francisco "
          f"{s.at(37.7, -122.9):+.2f} m; written to {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
