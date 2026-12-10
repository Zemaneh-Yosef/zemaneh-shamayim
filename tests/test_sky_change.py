"""build_sky_change.py and the "satellite" correction in light_pollution.py, on synthetic data, without network.

    python3 tests/test_sky_change.py          (needs rasterio and h5py)
"""
from __future__ import annotations

import math
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import h5py  # noqa: E402
import numpy as np  # noqa: E402
import rasterio  # noqa: E402
from rasterio.transform import from_origin  # noqa: E402

from zemaneh_shamayim.light import build_sky_change as bsc  # noqa: E402
from zemaneh_shamayim.light import light_pollution as lpm  # noqa: E402
from zemaneh_shamayim.common import load_config  # noqa: E402

COARSE = 0.25   # degrees: a small global grid (720 x 1440) for the convolution tests


def test_kernel():
    k = bsc.kernel(0.0, 200.0, COARSE)
    assert k.shape[0] % 2 == 1 and k.shape[1] % 2 == 1
    c = (k.shape[0] // 2, k.shape[1] // 2)
    assert k[c] == k.max() and np.allclose(k, k[::-1, ::-1])
    # Walker's law: twice as far, 2^-2.5 as bright (away from the core)
    dy = bsc.KM_PER_DEG * COARSE
    assert math.isclose(k[c[0] + 4, c[1]] / k[c[0] + 2, c[1]], ((4 * dy) ** 2 + (dy / 2) ** 2) ** -1.25
                        / ((2 * dy) ** 2 + (dy / 2) ** 2) ** -1.25, rel_tol=1e-9)
    n = int(200.0 // dy)                                   # out to radius_km, not past it
    assert k[c[0] - n, c[1]] > 0 and k[c[0] - n - 1, c[1]] == 0 and k[0, 0] == 0
    # wider in longitude toward the poles, as the degrees shrink
    assert bsc.kernel(60.0, 200.0, COARSE).shape[1] > k.shape[1]
    print("ok: kernel")


def coarse_grid():
    return np.zeros((int(180 / COARSE), int(360 / COARSE)), np.float32)


def test_convolution_and_change():
    g = coarse_grid()
    r, c = int((90 - 40.75) / COARSE), int((180 - 73.75) / COARSE)     # a "city" near New York
    g[r, c] = 100.0
    out = np.zeros_like(g)
    for r0, r1, rows, ksum in bsc.convolve_bands(g, 200.0, COARSE, band_rows=8):
        out[r0:r1] = rows
    k = bsc.kernel(90 - (r // 8 * 8 + 4) * COARSE, 200.0, COARSE)       # the kernel of the city's band
    kc = k.shape[1] // 2
    assert math.isclose(out[r, c], 100 * k[k.shape[0] // 2, kc], rel_tol=1e-6)
    assert math.isclose(out[r, c + 2], out[r, c - 2], rel_tol=1e-6) and out[r, c + 2] < out[r, c]
    assert abs(out[r, c + kc + 3]) < 1e-9                                # beyond 200 km: nothing
    # across the date line: a source at 179.9 E lights 179.9 W
    g2 = coarse_grid()
    g2[200, g2.shape[1] - 1] = 50.0
    o2 = np.concatenate([rows for _, _, rows, _ in bsc.convolve_bands(g2, 200.0, COARSE, band_rows=8)])
    assert o2[200, 0] > 0 and math.isclose(o2[200, 0], o2[200, -2], rel_tol=1e-6)

    # the city doubles: around it the ratio is near 2, far away it is 1; a place nobody lit stays 1
    base = coarse_grid() + 0.3
    base[r, c] = 200.0
    now = base.copy()
    now[r, c] = 400.0
    f = bsc.change(base, now, 200.0, 0.5, COARSE, band_rows=8)
    assert 1.8 < f[r, c] < 2.0, f[r, c]
    assert 1.0 < f[r, c + 3] < f[r, c]
    assert math.isclose(f[r + 60, c], 1.0, rel_tol=1e-5)
    # the floor keeps faint places from swinging: 0.3 -> 0.6 nW in the dark moves the ratio by less than 2
    dark = bsc.change(coarse_grid() + 0.3, coarse_grid() + 0.6, 200.0, 0.5, COARSE, band_rows=8)
    assert 1.3 < float(np.nanmedian(dark)) < 1.45
    # no data in either year: NaN
    nb, nn = base.copy(), now.copy()
    nb[0:4] = np.nan
    nn[0:4] = np.nan
    assert np.isnan(bsc.change(nb, nn, 200.0, 0.5, COARSE, band_rows=8)[0:4]).all()
    print("ok: convolution and change")


def test_nasa_tile(tmp: Path):
    """A VNP46A4 file as NASA lays it out: uint16 radiance x 0.1, 65535 = fill, under HDFEOS/GRIDS."""
    a = np.full((bsc.TILE_PX, bsc.TILE_PX), 50, np.uint16)        # 5.0 nW/cm^2/sr
    a[:6, :6] = 65535                                              # one cell all fill: NaN
    a[6:12, :3] = 65535                                            # half fill: the mean of the rest
    a[6:12, 3:6] = 300                                             # 30.0
    p = tmp / "VNP46A4.A2025001.h10v04.002.2026076173827.h5"
    with h5py.File(p, "w") as f:
        d = f.create_dataset("HDFEOS/GRIDS/VIIRS_Grid_DNB_2d/Data Fields/AllAngle_Composite_Snow_Free", data=a)
        d.attrs["scale_factor"] = 0.1
        d.attrs["add_offset"] = 0.0
        d.attrs["_FillValue"] = np.uint16(65535)
    v = bsc.read_h5_field(p)
    assert np.isnan(v[0, 0]) and math.isclose(v[100, 100], 5.0)
    cells = bsc.block_mean(v, bsc.AGG)
    assert cells.shape == (400, 400) and np.isnan(cells[0, 0]) and math.isclose(cells[1, 0], 30.0)
    assert bsc.tile_origin(p.name) == (50.0, -80.0)                 # h10v04: 80-70 W, 50-40 N
    grid = np.full((bsc.NROWS, bsc.NCOLS), np.nan, np.float32)
    bsc.put_tile(grid, 50.0, -80.0, cells)
    r, c = int(round(40 * 40)), int(round(100 * 40))                # 50 N, 80 W
    assert np.isnan(grid[r, c]) and math.isclose(grid[r + 1, c], 30.0) and math.isclose(grid[r + 5, c + 5], 5.0)
    assert np.isnan(grid[r - 1, c]) and np.isnan(grid[r + 400, c])
    print("ok: NASA tile")


def test_raster_source(tmp: Path):
    """lightpollutionmap.info's single-file copies (or any radiance GeoTIFF): averaged onto the grid."""
    px = 1 / 240
    a = np.full((480, 480), 2.0, np.float32)                        # 2 x 2 degrees at 15"
    a[:6, :6] = 20.0                                                # exactly the first cell
    p = tmp / "viirs.tif"
    with rasterio.open(p, "w", driver="GTiff", width=480, height=480, count=1, dtype="float32",
                       crs="EPSG:4326", transform=from_origin(-74.0, 41.0, px, px), nodata=np.nan) as d:
        d.write(a, 1)
    grid = np.zeros((bsc.NROWS, bsc.NCOLS), np.float32)
    bsc.year_from_raster(str(p), grid)
    r, c = int(round(49 * 40)), int(round(106 * 40))                 # 41 N, 74 W
    assert math.isclose(grid[r, c], 20.0, rel_tol=1e-5) and math.isclose(grid[r + 3, c + 3], 2.0, rel_tol=1e-5)
    # outside the raster: no data (GDAL's average also fills the one cell along a raster's own edge, which a
    # global source doesn't have)
    assert np.isnan(grid[r - 3, c]) and np.isnan(grid[r + 83, c]) and math.isclose(grid[r + 1, c], 2.0, rel_tol=1e-5)
    print("ok: raster source")


def write_change(path: Path, value_at, base=2014, year=2024):
    """A change file on the build's grid, but only 1 degree around 40.5 N, 74 W (the rest NaN)."""
    ratio = np.full((bsc.NROWS, bsc.NCOLS), np.nan, np.float32)
    r0, c0 = int(49 * 40), int(106 * 40)
    ratio[r0:r0 + 40, c0 - 40:c0 + 40] = value_at
    bsc.write(path, ratio, base, year, "synthetic", 200.0, 0.5)


def test_server(tmp: Path):
    cfg = load_config(None)
    cfg["data_dir"] = str(tmp)
    cfg["light_pollution"] = {**cfg["light_pollution"], "dir": str(tmp / "lp"), "url": "",
                              "measurements": {"file": str(tmp / "none.json"),
                                               "globe_at_night_file": str(tmp / "none2.json")}}
    lp = lpm.LightPollution(cfg)
    lp.point = lambda lat, lon, **_: {"lat": lat, "lon": lon, "coverage": True, "atlasMcdM2": 8.0, "pixel": None}
    # no change file yet: the regional trend, as before
    t = lp.estimate(40.72, -73.81, year=2026)
    assert t["correction"]["method"] == "trend", t["correction"]
    write_change(tmp / "lp" / "sky-change.tif", 1.21)
    p = lp.estimate(40.72, -73.81, year=2026)
    c = p["correction"]
    assert c["method"] == "satellite" and c["baseYear"] == 2014 and c["dataYear"] == 2024, c
    assert math.isclose(c["change"], 1.21, rel_tol=1e-3)
    # 2014 -> 2026 at the place's own rate: 1.21^(12/10)
    assert math.isclose(c["factor"], 1.21 ** 1.2, rel_tol=1e-3) and c["extrapolated"] is True
    assert math.isclose(p["artificialMcdM2"], 8.0 * 1.21 ** 1.2, rel_tol=1e-3)
    assert math.isclose(c["ratePerYear"], 1.21 ** 0.1 - 1, abs_tol=1e-4)
    assert lp.estimate(40.72, -73.81, year=2024)["correction"]["extrapolated"] is False
    # a dimmer place (from orbit) gets dimmer; a place the file doesn't cover falls back to the trend. (A rebuilt
    # file is picked up by its new size / time; Windows can't replace a file that is open, so close it here.)
    lp.close()
    write_change(tmp / "lp" / "sky-change.tif", 0.8, year=2025)
    d = lp.estimate(40.72, -73.81, year=2025)["correction"]
    assert d["method"] == "satellite" and d["dataYear"] == 2025 and math.isclose(d["factor"], 0.8, rel_tol=1e-3), d
    assert lp.estimate(31.77, 35.23, year=2026)["correction"]["method"] == "trend"
    # readings nearby still win, carried from their date at the place's own rate
    (tmp / "none.json").write_text('{"measurements": [{"lat": 40.72, "lon": -73.81, "date": "2020-07-01", '
                                   '"artificialMcdM2": 10.0}]}')
    m = lp.estimate(40.72, -73.81, year=2025)
    assert m["correction"]["method"] == "measured", m["correction"]
    carried = 10.0 * 0.8 ** ((2025.5 - 2020.5) / 11)
    want = (carried + lpm.NATURAL_MCD_M2) / (8.0 + lpm.NATURAL_MCD_M2) * (8.0 + lpm.NATURAL_MCD_M2) - lpm.NATURAL_MCD_M2
    assert math.isclose(m["artificialMcdM2"], want, rel_tol=1e-3), (m["artificialMcdM2"], want)
    # switched off in the config: the trend again
    cfg["light_pollution"]["change"] = {"enabled": False}
    lp2 = lpm.LightPollution(cfg)
    lp2.point = lp.point
    (tmp / "none.json").unlink()
    assert lp2.estimate(40.72, -73.81, year=2025)["correction"]["method"] == "trend"
    assert lp2.change.ds is None, "a change file switched off is never opened (the calibration used to open it)"
    lp.close(); lp2.close()
    print("ok: server correction")


def test_calibration(tmp: Path):
    """The satellite's change, calibrated by the readings' extra growth: fitted from bright sites only, per region
    (the world's rate where a region has too few), refitted when the readings change, carried readings too."""
    import json
    cfg = load_config(None)
    cfg["data_dir"] = str(tmp)
    cfg["light_pollution"] = {**cfg["light_pollution"], "dir": str(tmp / "lpc"), "url": "",
                              "measurements": {"file": str(tmp / "cal.json"), "globe_at_night_file": str(tmp / "none3.json")}}
    lp = lpm.LightPollution(cfg)
    # bright west of 74.5 W, dark east of it
    lp.point = lambda lat, lon, **_: {"lat": lat, "lon": lon, "coverage": True, "atlasMcdM2": 4.0 if lon < -74.5 else 0.3,
                                 "pixel": None}
    write_change(tmp / "lpc" / "sky-change.tif", 1.21)
    sat = lambda y: 1.21 ** ((y - 2014) / 10)
    ms = []
    for i in range(40):                       # bright: 5%/yr more than the satellite saw (a little scatter)
        y = 2020 + i % 6
        ms.append({"lat": 40.1 + i * 0.002, "lon": -74.9, "date": f"{y}-07-01",
                   "artificialMcdM2": 4.0 * sat(y + 0.5) * 1.05 ** (y + 0.5 - 2014) * (1.1 if i % 2 else 1 / 1.1)})
    for i in range(40):                       # dark sites "brightened" by airglow: must not count
        ms.append({"lat": 40.1 + i * 0.002, "lon": -74.2, "date": "2025-07-01", "artificialMcdM2": 3.0})
    (tmp / "cal.json").write_text(json.dumps({"measurements": ms}))
    fit = lp.calibration.current()
    assert fit["world"]["readings"] == 40 and fit["regions"]["north-america"]["readings"] == 40, fit
    assert abs(fit["regions"]["north-america"]["rate"] - 0.05) < 0.002, fit
    # far from every reading (no "measured"), in the change file: satellite x (1.05)^(2026-2014)
    c = lp.estimate(40.9, -73.1, year=2026)["correction"]
    assert c["method"] == "satellite" and c["calibration"]["region"] == "north-america", c
    assert math.isclose(c["satelliteFactor"], 1.21 ** 1.2, rel_tol=1e-3), c
    assert math.isclose(c["factor"], 1.21 ** 1.2 * (1 + c["calibration"]["ratePerYear"]) ** 12, rel_tol=1e-3), c
    # too few bright readings: no calibration, the satellite as it is (rewritten file is picked up)
    (tmp / "cal.json").write_text(json.dumps({"measurements": ms[:10] + ms[40:]}))
    c = lp.estimate(40.9, -73.1, year=2026)["correction"]
    assert "calibration" not in c and math.isclose(c["factor"], 1.21 ** 1.2, rel_tol=1e-3), c
    # switched off
    cfg["light_pollution"]["change"] = {"calibration": {"enabled": False}}
    lp2 = lpm.LightPollution(cfg)
    lp2.point = lp.point
    (tmp / "cal.json").write_text(json.dumps({"measurements": ms}))
    assert "calibration" not in lp2.estimate(40.9, -73.1, year=2026)["correction"]
    lp.close(); lp2.close()
    print("ok: satellite calibration")



def test_share_gaps():
    """A tile one year lacks is left out of both; one both lack, or both have, is kept as it is."""
    base = np.ones((8, 8), np.float32)
    now = np.ones((8, 8), np.float32) * 2
    base[0:4, 0:4] = np.nan          # missing from the base year only
    base[4:8, 4:8] = np.nan          # missing from both
    now[4:8, 4:8] = np.nan
    b2, n2 = bsc.share_gaps(base, now, tile_deg=4 * bsc.CELL)
    assert np.isnan(b2[0:4, 0:4]).all() and np.isnan(n2[0:4, 0:4]).all()
    assert (n2[0:4, 4:8] == 2).all() and (b2[4:8, 0:4] == 1).all()
    same = np.ones((8, 8), np.float32)
    assert bsc.share_gaps(same, same, tile_deg=4 * bsc.CELL)[0] is same


def test_nasa_resume_and_missing(tmp: Path):
    """A run picks up after the files it saved as done, and a file LAADS doesn't serve is skipped, not fatal."""
    import json
    names = [f"VNP46A4.A2014001.h{h:02d}v05.002.x.h5" for h in range(3)]
    listing = json.dumps({"content": [{"name": n, "size": 1} for n in names]}).encode()
    fetched = []

    def fake_get(url, dest, token="", tries=4):
        if dest is None:
            return listing
        fetched.append(Path(dest).name)
        if ".h02" in url:
            raise FileNotFoundError(url)
        Path(dest).write_bytes(b"")
        return dest

    saved = bsc.http_get, bsc.read_h5_field, bsc.put_tile
    bsc.http_get = fake_get
    bsc.read_h5_field = lambda p: np.ones((bsc.TILE_PX, bsc.TILE_PX), np.float32)
    bsc.put_tile = lambda *a: None
    try:
        progress = tmp / "p"
        grid = np.zeros((4, 4), np.float32)
        progress.with_suffix(".json").write_text(json.dumps([names[0]]))
        np.save(progress.with_suffix(".npy"), grid)
        bsc.year_from_nasa(2014, "t", grid, tmp, progress)
        assert fetched == [names[1], names[2]], fetched
    finally:
        bsc.http_get, bsc.read_h5_field, bsc.put_tile = saved


def test_year_grid_keeps_its_cache(tmp: Path):
    """The progress files are cleared when a year is done, the year's own cache kept."""
    saved = bsc.year_from_nasa, bsc.NROWS, bsc.NCOLS
    bsc.NROWS, bsc.NCOLS = 4, 8
    bsc.year_from_nasa = lambda year, token, grid, t, progress: (np.save(progress.with_suffix(".npy"), grid),
                                                                progress.with_suffix(".json").write_text("[]"),
                                                                "nasa-test")[2]
    try:
        work = tmp / "work"
        work.mkdir()
        bsc.year_grid(2014, "nasa", work, "t")
        left = sorted(p.name for p in work.iterdir())
        assert left == ["radiance_nasa_2014.json", "radiance_nasa_2014.npy"], left
    finally:
        bsc.year_from_nasa, bsc.NROWS, bsc.NCOLS = saved


def main():
    test_kernel()
    test_convolution_and_change()
    test_share_gaps()
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        test_nasa_resume_and_missing(tmp)
        test_year_grid_keeps_its_cache(tmp)
        test_nasa_tile(tmp)
        test_raster_source(tmp)
        test_server(tmp)
        test_calibration(tmp)
    print("all sky-change tests passed")


if __name__ == "__main__":
    main()

