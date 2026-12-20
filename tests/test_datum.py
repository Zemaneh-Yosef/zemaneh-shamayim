"""Every source converted to EGM2008 before merging (datum.py, dem_layers.py). Synthetic sources, real geoid
grids: needs PROJ's grids, installed or fetched (this test turns PROJ_NETWORK on).

    python3 tests/test_datum.py          (needs rasterio, pyproj)
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("PROJ_NETWORK", "ON")

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from zemaneh_shamayim.terrain import datum, dem_layers  # noqa: E402

N = 121


def grid(lat, lon, span=0.02):
    """An N x N grid of that size centred on (lat, lon): transform, bounds, pixel-centre lat and lon."""
    from rasterio.transform import Affine
    step = span / (N - 1)
    tr = Affine(step, 0, lon - span / 2 - step / 2, 0, -step, lat + span / 2 + step / 2)
    glon = lon - span / 2 + np.arange(N)[None, :] * step
    glat = lat + span / 2 - np.arange(N)[:, None] * step
    return tr, (lon - span / 2 - step, lat - span / 2 - step, lon + span / 2 + step, lat + span / 2 + step), \
        *np.broadcast_arrays(glat, glon)


def geotiff(path, lat, lon, values, crs="EPSG:4326", span=0.1, m=360):
    """values(lat, lon) on an m x m GeoTIFF of that size around (lat, lon)."""
    import rasterio
    from rasterio.transform import from_origin
    res = span / m
    plat = lat + span / 2 - (np.arange(m)[:, None] + 0.5) * res
    plon = lon - span / 2 + (np.arange(m)[None, :] + 0.5) * res
    a = np.broadcast_to(values(plat, plon), (m, m)).astype(np.float32)
    with rasterio.open(path, "w", driver="GTiff", width=m, height=m, count=1, dtype="float32", crs=crs,
                       nodata=-9999, transform=from_origin(lon - span / 2, lat + span / 2, res, res)) as ds:
        ds.write(a, 1)
    return str(path)


def merge(tmp, sources, lat, lon):
    b = dem_layers.Builder({"sources": sources}, tmp / "out", None)
    tr, bounds, glat, glon = grid(lat, lon)
    a, stats = b.merge(tr, N, bounds, "t", [])
    return a, stats, glat, glon


def main():
    ok = True

    def check(cond, msg):
        nonlocal ok
        print(("PASS " if cond else "FAIL ") + msg)
        ok &= bool(cond)

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
        tmp = Path(d)

        def flat(name, lat, lon, h, crs="EPSG:4326"):
            return geotiff(tmp / f"{name}.tif", lat, lon, lambda a, b: h + 0 * a, crs)

        def src(name, path, vertical, **kw):
            return {"name": name, "paths": [path], "vertical_crs": vertical, **kw}

        # Denver: NAVD88 -> EGM2008, checked against the geoid grids read directly
        lat, lon = 39.7392, -104.9903
        p = flat("denver", lat, lon, 1609.0, "EPSG:4269")
        a, _, _, _ = merge(tmp, [src("3dep", p, "EPSG:5703")], lat, lon)
        got = float(a[N // 2, N // 2]) - 1609.0
        from pyproj import Transformer
        import rasterio

        def n_of(g, la, lo):                                 # bilinear, straight from the grid file
            with rasterio.open(f"/vsicurl/https://cdn.proj.org/{g}") as ds:
                col, row = ~ds.transform * (lo % 360 if ds.bounds.left > 180 else lo, la)
                i, j = int(row - 0.5), int(col - 0.5)
                fy, fx = row - 0.5 - i, col - 0.5 - j
                w = ds.read(1, window=((i, i + 2), (j, j + 2)))
            return float(w[0, 0] * (1 - fy) * (1 - fx) + w[0, 1] * (1 - fy) * fx + w[1, 0] * fy * (1 - fx)
                         + w[1, 1] * fy * fx)

        h_nad = 1609.0 + n_of("us_noaa_g2018u0.tif", lat, lon)
        h_itrf = Transformer.from_crs("EPSG:6319", "EPSG:7912", always_xy=True).transform(lon, lat, h_nad)[2]
        want = h_itrf - n_of("us_nga_egm08_25.tif", lat, lon) - 1609.0
        check(-0.75 < got < -0.6 and abs(got - want) < 0.01,
              f"Denver: EGM2008 is {got:+.3f} m from NAVD88 (from the grids: {want:+.3f} m)")

        # EGM2008 sources are not touched, bit for bit
        wavy = geotiff(tmp / "wavy.tif", lat, lon, lambda a, b: 10 + 5 * np.sin(a * 900) * np.cos(b * 700))
        a, _, _, _ = merge(tmp, [src("fabdem", wavy, "EPSG:3855")], lat, lon)
        raw = dem_layers.Builder({"sources": []}, tmp / "raw", None)
        tr, bounds, _, _ = grid(lat, lon)
        from rasterio.warp import Resampling
        r = raw._read({"name": "raw", "paths": [wavy]}, tr, N, bounds, "t", [], Resampling.bilinear, heights=False)
        check(np.array_equal(a, r), "FABDEM (EGM2008) pixels unchanged")
        a, _, _, _ = merge(tmp, [src("delta", wavy, "EPSG:3855", max_valid=20)], lat, lon)
        check(np.array_equal(a, r), "DeltaDTM (EGM2008, max_valid) pixels unchanged")

        # the sea stays at 0; a source outside its datum's grids leaves its pixels to the next one
        p = flat("sea", lat, lon, 0.0, "EPSG:4269")
        a, _, _, _ = merge(tmp, [src("3dep", p, "EPSG:5703")], lat, lon)
        check(np.all(a == 0), "exact zeros (sea) stay zero")
        mex = flat("mex", 20.0, -100.0, 2000.0, "EPSG:4269")
        fab = flat("mexfab", 20.0, -100.0, 1990.0)
        a, stats, _, _ = merge(tmp, [src("3dep", mex, "EPSG:5703"), src("fabdem", fab, "EPSG:3855")], 20.0, -100.0)
        check(set(stats) == {"fabdem"} and np.all(a == 1990), "NAVD88 outside its geoid grids: the next source")

        # NAD83 -> WGS84 horizontally: a slope on NAD83 moves by about 1.4 m
        ramp = geotiff(tmp / "ramp.tif", lat, lon, lambda a, b: (b - lon) * 85000 + 100, "EPSG:4269")
        a, _, _, glon = merge(tmp, [src("3dep", ramp, "EPSG:5703")], lat, lon)
        moved = float(np.median(a - ((glon - lon) * 85000 + 100))) - got
        check(0.8 < moved * (85000 / 85600) < 1.4, f"NAD83 ground read {moved:.2f} m east of its WGS84 position")

        # CGVD2013 is close to EGM2008 (PROJ's one-step answer, taking NAD83 for WGS84, would say +1.06 m)
        s = float(datum.shift_at(6647, np.array(-73.57), np.array(45.5)))
        check(abs(s) < 0.2, f"Montreal: CGVD2013 -> EGM2008 {s:+.3f} m")

        # a source spanning two datums: France's grid on the mainland, Corsica's there
        both = datum.parse(["EPSG:5720", "EPSG:5721"])
        for name, la, lo, code in (("Paris", 48.85, 2.35, 5720), ("Corsica", 42.0, 9.0, 5721)):
            p = flat(name, la, lo, 100.0)
            a, _, _, _ = merge(tmp, [src("ign", p, [f"EPSG:{c}" for c in both])], la, lo)
            s = float(datum.shift_at(code, np.array(lo), np.array(la)))
            check(np.isfinite(s) and abs(float(a[N // 2, N // 2]) - 100 - s) < 0.01, f"{name}: EPSG:{code}, {s:+.3f} m")

        # the shift interpolated from the coarse nodes is within 1 cm of computing it at every point
        rng = np.random.default_rng(0)
        worst = {}
        for name, code, s0, w0 in (("Rockies", 5703, 39, -106), ("New York", 5703, 40, -74),
                                   ("Montreal", 6647, 45, -74), ("Jordan valley", 5773, 31, 35),
                                   ("Alps", 5720, 45, 6)):
            from rasterio.transform import Affine
            n, step = 3601, 1 / 3600
            tr = Affine(step, 0, w0 - step / 2, 0, -step, s0 + 1 + step / 2)
            g = datum.shift_grid([code], tr, n)
            i, j = rng.integers(0, n, 20000), rng.integers(0, n, 20000)
            exact = datum.shift_at(code, w0 + j * step, s0 + 1 - i * step)
            both_ok = np.isfinite(exact) & np.isfinite(g[i, j])
            worst[name] = float(np.abs(g[i, j] - exact)[both_ok].max())
        check(max(worst.values()) < 0.01,
              "interpolation error under 1 cm: " + ", ".join(f"{k} {v * 1000:.1f} mm" for k, v in worst.items()))

        # no "vertical_crs", or a grid that isn't there: the build fails, even for an "if_unavailable" source
        p = flat("fail", lat, lon, 100.0, "EPSG:4269")
        real = datum.DATUMS[5703]
        for label, s, grids in (("no vertical_crs", {"name": "x", "paths": [p]}, real),
                                ("missing grid", src("x", p, "EPSG:5703"),
                                 (real[0], [("no_such_grid.tif", real[1][0][1])]))):
            datum.DATUMS[5703] = grids
            datum._local.__dict__.clear()
            b = dem_layers.Builder({"sources": [{**s, "if_unavailable": "skip"}]}, tmp / "fail", None)
            tr, bounds, _, _ = grid(lat, lon)
            try:
                b.merge(tr, N, bounds, "t", [], skipped=[])
                failed = False
            except dem_layers.DatumError as e:
                failed, why = True, str(e)
            check(failed, f"{label}: the tile build fails" + (f" ({why[:90]})" if failed else ""))
        datum.DATUMS[5703] = real

        sig = lambda v: dem_layers.signature({"sources": [src("x", p, v)]})   # noqa: E731
        check(sig("EPSG:5703") != sig("EPSG:3855"), "vertical_crs is part of the signature")

    print("all passed" if ok else "FAILURES")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
