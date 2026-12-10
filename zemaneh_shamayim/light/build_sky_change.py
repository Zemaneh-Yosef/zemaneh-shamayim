"""How much the light around each place has changed since the atlas, from NASA's yearly night-lights composites.

    python3 -m zemaneh_shamayim.light.build_sky_change [--config config.json] [--year 2025] [--source nasa|lpm] [--work DIR]

The World Atlas (light_pollution.py) is built from 2014 satellite data. Rather than bring it to today by a
fixed regional rate, this measures each place's own change: the light the satellite saw around it in --year
against 2014, each source weighted as skyglow spreads from it. The server multiplies the atlas by that
ratio (correction "method": "satellite"), and carries it to years past the data at the place's own rate.

Data: NASA's Black Marble yearly composites (VNP46A4, collection 2, Suomi NPP, 2012 on; CC0), the snow-free
all-angle radiance (nW/cm^2/sr, 15" pixels). --source nasa reads them from LAADS DAAC, one 10 x 10 degree
file at a time (~50 GB a year, nothing kept but this script's 1/40-degree average), which needs a free
Earthdata login: a token from urs.earthdata.nasa.gov ("Generate Token") in the EARTHDATA_TOKEN environment
variable or light_pollution.change.earthdata_token. --source lpm reads lightpollutionmap.info's single-file
copies (viirs_YYYY_raw.zip, ~0.9 GB, no login; no licence is stated for them, and from 2020 they are the
NOAA-20 satellite's VJ146A4, whose calibration differs a little from Suomi NPP's 2014).

How the light is weighted: the brightness a source adds to the zenith falls off about as distance^-2.5
(Walker's law, Garstang 1986), out to radius_km (200; the atlas's own propagation reaches ~200 km), with the
source's own cell taken as a disc. Each year's radiance, averaged onto a 1/40-degree grid, is convolved
with that kernel; the ratio of the two years (each plus the kernel's sum over an even floor_nw of light, the
composites' noise, so dark places don't swing on a few faint pixels) is written as a float32 GeoTIFF,
light_pollution.change.file (default <data_dir>/light-pollution/sky-change.tif), tagged with its years.
The yearly averages are kept in --work (default <data_dir>/light-pollution/sky-change-work, ~0.4 GB a year),
so a later run downloads only the new year.

What it cannot see: satellites see light sent up, not the light sent sideways that makes most skyglow, and
VIIRS is blind below 500 nm, where white LEDs emit. A city that changed to LEDs can look dimmer from orbit
while its sky got brighter: naked-eye star counts show skies brightening ~10%/yr (Kyba et al. 2023) against
~2%/yr seen from orbit. So this understates the growth, most where lighting went to LEDs; local sky-meter
readings (light_pollution.measurements) still take precedence where there are any. Rebuild once a year,
when NASA adds the last year (usually by spring).
"""
from __future__ import annotations

import argparse
import datetime
import http.cookiejar
import json
import logging
import math
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from urllib.parse import urlparse

import numpy as np

from zemaneh_shamayim.common import load_config

log = logging.getLogger("build_sky_change")

CELL = 1 / 40                    # degrees: 6 x 6 of the composites' 15" pixels
NROWS, NCOLS = 180 * 40, 360 * 40  # 90 N to 90 S, 180 W to 180 E
KM_PER_DEG = 111.19
BAND_ROWS = 40                   # rows convolved at once (1 degree), each with its own longitude scale
TILE_PX = 2400                   # a Black Marble tile: 10 degrees of 15" pixels
AGG = 6                          # 15" pixels per cell side

LAADS = "https://ladsweb.modaps.eosdis.nasa.gov/archive/allData/5200/VNP46A4"
LPM = "https://www2.lightpollutionmap.info/data/v2/viirs_{year}_raw.zip"
FIELD = "AllAngle_Composite_Snow_Free"
NASA_SOURCE = ("NASA Black Marble VNP46A4 (Roman et al. 2018, Remote Sens. Environ. 210:113), "
               "snow-free all-angle composite, Suomi NPP VIIRS")
LPM_SOURCE = "lightpollutionmap.info VIIRS raw yearly composite (Jurij Stare), from NASA Black Marble"

DEFAULTS = {"file": "", "work_dir": "", "base_year": 2014, "source": "nasa", "radius_km": 200.0,
            "floor_nw": 0.5, "earthdata_token": ""}


# --- the grid ------------------------------------------------------------------------------------------
def tile_origin(name: str):
    """(north edge, west edge) of a Black Marble tile from its file name's hXXvYY."""
    m = re.search(r"\.h(\d\d)v(\d\d)\.", name)
    if not m:
        raise ValueError(f"no tile index in {name}")
    return 90.0 - 10 * int(m.group(2)), -180.0 + 10 * int(m.group(1))


def block_mean(a: np.ndarray, k: int) -> np.ndarray:
    """Mean of each k x k block, ignoring NaN; NaN where a block has no value."""
    h, w = a.shape[0] // k * k, a.shape[1] // k * k
    b = a[:h, :w].reshape(h // k, k, w // k, k)
    ok = ~np.isnan(b)
    n = ok.sum(axis=(1, 3))
    s = np.where(ok, b, 0.0).sum(axis=(1, 3))
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(n > 0, s / np.maximum(n, 1), np.nan).astype(np.float32)


def put_tile(grid: np.ndarray, north: float, west: float, cells: np.ndarray) -> None:
    r0 = int(round((90.0 - north) / CELL))
    c0 = int(round((west + 180.0) / CELL))
    grid[r0:r0 + cells.shape[0], c0:c0 + cells.shape[1]] = cells


# --- reading a year ------------------------------------------------------------------------------------
def read_h5_field(path: Path) -> np.ndarray:
    """The snow-free all-angle radiance of one VNP46A4 file (nW/cm^2/sr), fill values as NaN."""
    import h5py
    found = []

    def visit(name, obj):
        if isinstance(obj, h5py.Dataset) and name.split("/")[-1] == FIELD:
            found.append(obj)
    with h5py.File(path, "r") as f:
        f.visititems(visit)
        if not found:
            raise ValueError(f"{path.name}: no {FIELD}")
        d = found[0]
        raw = d[()]
        att = {k: (v.item() if hasattr(v, "item") and np.size(v) == 1 else v) for k, v in d.attrs.items()}
    a = raw.astype(np.float64)
    fill = att.get("_FillValue")
    bad = np.zeros(a.shape, bool) if fill is None else (raw == fill)
    a = a * float(att.get("scale_factor", 1.0)) + float(att.get("add_offset", 0.0))
    a[bad] = np.nan
    return a


NASA_HOSTS = ("earthdata.nasa.gov", "eosdis.nasa.gov")


def nasa_url(url: str) -> bool:
    """An https URL on one of NASA's own hosts: the only place the Earthdata token is sent (a URL from the LAADS
    listing, e.g. its downloadsLink, is checked before the token goes with it)."""
    u = urlparse(url)
    host = u.hostname or ""
    return u.scheme == "https" and any(host == h or host.endswith("." + h) for h in NASA_HOSTS)


class _NasaOnlyAuth(urllib.request.HTTPRedirectHandler):
    """Follows redirects, sending the Earthdata token on only to NASA's own hosts."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and not nasa_url(newurl):
            new.remove_header("Authorization")
        return new


# LAADS sends a download through Earthdata's login and back with a session cookie: without a cookie jar each
# redirect starts the login over, and it ends in 401
_OPENER = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
                                      _NasaOnlyAuth())


def http_get(url: str, dest: Path | None, token: str = "", tries: int = 4):
    """GET url (into dest if given, else the body); Earthdata's bearer token if given."""
    hdr = {"User-Agent": "zmanim-sky-server build_sky_change.py"}
    if token and nasa_url(url):
        hdr["Authorization"] = f"Bearer {token}"
    for i in range(tries):
        try:
            with _OPENER.open(urllib.request.Request(url, headers=hdr), timeout=300) as r:
                if "html" in (r.headers.get("Content-Type") or "") and url.endswith((".h5", ".zip")):
                    raise PermissionError(f"{url}: got a web page (an Earthdata login?) - set EARTHDATA_TOKEN")
                if dest is None:
                    return r.read()
                with open(dest, "wb") as f:
                    shutil.copyfileobj(r, f, 1 << 20)
                return dest
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if isinstance(e, urllib.error.HTTPError) and e.code in (401, 403):
                raise PermissionError(
                    f"{url}: refused at {urlparse(e.geturl() or url).hostname} (HTTP {e.code}). Check that it is current (they last 60 "
                    "days) and that LAADS DAAC may use your login: sign in once at ladsweb.modaps.eosdis.nasa.gov, "
                    "or approve it under Applications > Authorized Apps at urs.earthdata.nasa.gov") from None
            if isinstance(e, urllib.error.HTTPError) and e.code == 404 and i == tries - 1:
                raise FileNotFoundError(url) from None
            log.warning("%s: %s (try %d)", url, e, i + 1)
            time.sleep(10 * (i + 1))
    raise RuntimeError(f"{url}: failed {tries} times")


def year_from_nasa(year: int, token: str, grid: np.ndarray, tmp: Path, progress: Path | None = None) -> str:
    """The year's VNP46A4 tiles onto grid. With progress (a path stem), the grid and the tiles done are saved every 20
    files, and a run that stopped picks up there."""
    listing = json.loads(http_get(f"{LAADS}/{year}/001.json", None))
    files = [c for c in listing.get("content", []) if c.get("name", "").endswith(".h5")]
    if not files:
        raise RuntimeError(f"no VNP46A4 files for {year} at {LAADS}/{year}/001")
    log.info("%d: %d files, %.1f GB", year, len(files), sum(c.get("size", 0) for c in files) / 1e9)
    done: set[str] = set()
    if progress is not None:
        g, names = progress.with_suffix(".npy"), progress.with_suffix(".json")
        if g.exists() and names.exists():
            grid[:] = np.load(g)
            done = set(json.loads(names.read_text()))
            log.info("%d: picking up after %d files", year, len(done))

    def save():
        if progress is not None:
            part = progress.with_suffix(".part.npy")
            np.save(part, grid)
            part.replace(progress.with_suffix(".npy"))
            progress.with_suffix(".json").write_text(json.dumps(sorted(done)))

    missing = []
    for i, c in enumerate(sorted(files, key=lambda c: c["name"])):
        if c["name"] in done:
            continue
        path = tmp / c["name"]
        try:
            http_get(c.get("downloadsLink") or f"{LAADS}/{year}/001/{c['name']}", path, token)
        except FileNotFoundError:
            # listed but not served: its tile is left without data (no change worked out there) rather than the run lost
            log.warning("%d: %s not found at LAADS; its tile is left out", year, c["name"])
            missing.append(c["name"])
            continue
        try:
            a = read_h5_field(path)
            if a.shape != (TILE_PX, TILE_PX):
                raise ValueError(f"{c['name']}: {a.shape}, expected {TILE_PX} x {TILE_PX}")
            put_tile(grid, *tile_origin(c["name"]), block_mean(a, AGG))
        finally:
            path.unlink(missing_ok=True)
        done.add(c["name"])
        if (i + 1) % 20 == 0:
            save()
            log.info("%d: %d of %d files", year, i + 1, len(files))
    if missing:
        log.warning("%d: %d tiles left out: %s", year, len(missing), ", ".join(missing))
    return NASA_SOURCE


def year_from_raster(path: str, grid: np.ndarray) -> None:
    """Any GeoTIFF (or /vsizip/ path) of radiance, averaged onto the grid."""
    import rasterio
    from rasterio.enums import Resampling
    from rasterio.transform import from_origin
    from rasterio.warp import reproject
    with rasterio.open(path) as src:
        grid[:] = np.nan
        reproject(rasterio.band(src, 1), grid, dst_transform=from_origin(-180.0, 90.0, CELL, CELL),
                  dst_crs="EPSG:4326", dst_nodata=np.nan, resampling=Resampling.average,
                  warp_mem_limit=2048)


def year_from_lpm(year: int, grid: np.ndarray, tmp: Path) -> str:
    z = http_get(LPM.format(year=year), tmp / f"viirs_{year}_raw.zip")
    try:
        with zipfile.ZipFile(z) as zf:
            tifs = [n for n in zf.namelist() if n.lower().endswith((".tif", ".tiff"))]
        if not tifs:
            raise RuntimeError(f"{z.name}: no GeoTIFF inside")
        year_from_raster(f"/vsizip/{z}/{tifs[0]}", grid)
    finally:
        z.unlink(missing_ok=True)
    return LPM_SOURCE


def year_grid(year: int, source: str, work: Path, token: str) -> tuple[np.ndarray, str]:
    """The year's radiance averaged onto the grid (cached in work)."""
    cache = work / f"radiance_{source}_{year}.npy"
    meta = cache.with_suffix(".json")
    if cache.exists() and meta.exists():
        log.info("%d: from %s", year, cache)
        return np.load(cache, mmap_mode="r"), json.loads(meta.read_text())["source"]
    grid = np.full((NROWS, NCOLS), np.nan, np.float32)
    with tempfile.TemporaryDirectory(dir=work) as t:
        progress = work / f"radiance_{source}_{year}_progress.x"  # its .npy and .json: apart from the cache's
        name = (year_from_nasa(year, token, grid, Path(t), progress) if source == "nasa"
                else year_from_lpm(year, grid, Path(t)))
    part = cache.with_suffix(".part.npy")
    np.save(part, grid)
    part.replace(cache)
    meta.write_text(json.dumps({"year": year, "source": name}))
    for f in (progress.with_suffix(".npy"), progress.with_suffix(".json")):
        f.unlink(missing_ok=True)
    return grid, name


# --- skyglow ---------------------------------------------------------------------------------------------
def kernel(lat: float, radius_km: float, cell_deg: float = CELL) -> np.ndarray:
    """Weights of the cells around one (rows x cols, odd): (d^2 + d0^2)^-1.25 within radius_km, d0 = the
    cell's own half-width, so its own light counts as from a disc rather than a point."""
    dy = KM_PER_DEG * cell_deg
    dx = dy * max(math.cos(math.radians(lat)), 1e-3)
    nr = int(math.ceil(radius_km / dy))
    nc = min(int(math.ceil(radius_km / dx)), int(360 / cell_deg) // 2 - 1)
    y = (np.arange(-nr, nr + 1) * dy)[:, None]
    x = (np.arange(-nc, nc + 1) * dx)[None, :]
    d2 = x * x + y * y
    d0 = 0.5 * math.sqrt(dx * dy)
    return np.where(d2 <= radius_km ** 2, (d2 + d0 * d0) ** -1.25, 0.0)


def convolve_bands(grid: np.ndarray, radius_km: float, cell_deg: float = CELL, band_rows: int = BAND_ROWS):
    """grid (north to south, longitudes wrapping) convolved with the skyglow kernel, a band of rows at a time
    (each band with the kernel for its latitude): yields (r0, r1, convolved rows, the kernel's sum: what an
    even 1 nW/cm^2/sr gives there)."""
    nrows, ncols = grid.shape
    for r0 in range(0, nrows, band_rows):
        r1 = min(r0 + band_rows, nrows)
        k = kernel(90.0 - (r0 + r1) / 2 * cell_deg, radius_km, cell_deg)
        kr, kc = k.shape[0] // 2, k.shape[1] // 2
        a0, a1 = r0 - kr, r1 + kr
        band = np.zeros((a1 - a0, ncols + 2 * kc), np.float64)
        s0, s1 = max(a0, 0), min(a1, nrows)
        src = np.nan_to_num(np.asarray(grid[s0:s1], np.float64), nan=0.0)
        band[s0 - a0:s1 - a0] = np.concatenate([src[:, ncols - kc:], src, src[:, :kc]], axis=1) if kc else src
        shape = (band.shape[0] + k.shape[0] - 1, band.shape[1] + k.shape[1] - 1)
        f = np.fft.irfft2(np.fft.rfft2(band, shape) * np.fft.rfft2(k, shape), shape)
        # the 'valid' part: the band's own rows, the grid's own columns
        yield r0, r1, f[2 * kr:2 * kr + (r1 - r0), 2 * kc:2 * kc + ncols], float(k.sum())


def share_gaps(base: np.ndarray, now: np.ndarray, tile_deg: float = 10.0, cell_deg: float = CELL):
    """base and now with a Black Marble tile that one year lacks (a file LAADS didn't serve) left out of both, so
    that it doesn't read as the lights going out or coming on; the arrays as given when there is none."""
    t = int(round(tile_deg / cell_deg))
    gaps = []
    for r in range(0, base.shape[0], t):
        for c in range(0, base.shape[1], t):
            b, n = np.asarray(base[r:r + t, c:c + t]), np.asarray(now[r:r + t, c:c + t])
            if np.isnan(b).all() != np.isnan(n).all():
                gaps.append((r, c))
    if not gaps:
        return base, now
    base, now = np.array(base), np.array(now)
    for r, c in gaps:
        base[r:r + t, c:c + t] = np.nan
        now[r:r + t, c:c + t] = np.nan
        log.warning("tile at %g N, %g E is in one year only: left out", 90 - r * cell_deg, -180 + c * cell_deg)
    return base, now


def change(base: np.ndarray, now: np.ndarray, radius_km: float, floor_nw: float,
           cell_deg: float = CELL, band_rows: int = BAND_ROWS) -> np.ndarray:
    """The ratio of the skyglow-weighted light, now / base (each plus floor_nw spread evenly); NaN where
    neither year has data around."""
    out = np.full(base.shape, np.nan, np.float32)
    for (r0, r1, cb, ksum), (_, _, cn, _) in zip(convolve_bands(base, radius_km, cell_deg, band_rows),
                                                  convolve_bands(now, radius_km, cell_deg, band_rows)):
        e = floor_nw * ksum
        ratio = (np.maximum(cn, 0) + e) / (np.maximum(cb, 0) + e)
        seen = ~(np.isnan(np.asarray(base[r0:r1])) & np.isnan(np.asarray(now[r0:r1])))
        out[r0:r1] = np.where(seen, ratio, np.nan)
    return out


def write(path: Path, ratio: np.ndarray, base_year: int, year: int, source: str, radius_km: float,
          floor_nw: float, cell_deg: float = CELL) -> None:
    import rasterio
    from rasterio.transform import from_origin
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(".part.tif")
    prof = dict(driver="GTiff", width=ratio.shape[1], height=ratio.shape[0], count=1, dtype="float32",
                crs="EPSG:4326", transform=from_origin(-180.0, 90.0, cell_deg, cell_deg), nodata=np.nan,
                tiled=True, blockxsize=256, blockysize=256, compress="LERC_ZSTD", max_z_error=0.0005)
    with rasterio.open(part, "w", **prof) as d:
        d.write(ratio, 1)
        d.update_tags(BASE_YEAR=str(base_year), DATA_YEAR=str(year), SOURCE=source,
                      KERNEL=f"(d^2+d0^2)^-1.25 within {radius_km:g} km", FLOOR_NW=f"{floor_nw:g}",
                      BUILT=datetime.date.today().isoformat())
    part.replace(path)


def settings(cfg: dict) -> dict:
    lp = cfg.get("light_pollution", {})
    s = {**DEFAULTS, **(lp.get("change") or {})}
    base_dir = Path(lp.get("dir") or Path(cfg["data_dir"]) / "light-pollution")
    s["file"] = Path(s["file"] or base_dir / "sky-change.tif")
    s["work_dir"] = Path(s["work_dir"] or base_dir / "sky-change-work")
    return s


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config")
    ap.add_argument("--year", type=int, help="the latest year to use (default: last year)")
    ap.add_argument("--source", choices=["nasa", "lpm"], help="default light_pollution.change.source (nasa)")
    ap.add_argument("--work", help="where the yearly averages are kept")
    ap.add_argument("--out", help="default light_pollution.change.file")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    s = settings(load_config(a.config))
    source = a.source or s["source"]
    year = a.year or datetime.date.today().year - 1
    base_year = int(s["base_year"])
    work = Path(a.work) if a.work else s["work_dir"]
    work.mkdir(parents=True, exist_ok=True)
    token = os.environ.get("EARTHDATA_TOKEN") or s["earthdata_token"]
    if source == "nasa" and not token:
        sys.exit("NASA's archive needs an Earthdata token: set EARTHDATA_TOKEN (or light_pollution.change."
                 "earthdata_token), from urs.earthdata.nasa.gov > Generate Token; or use --source lpm")
    base, src_b = year_grid(base_year, source, work, token)
    now, src_n = year_grid(year, source, work, token)
    base, now = share_gaps(base, now)
    log.info("convolving (%g km)", s["radius_km"])
    ratio = change(base, now, float(s["radius_km"]), float(s["floor_nw"]))
    out = Path(a.out) if a.out else s["file"]
    write(out, ratio, base_year, year, src_n if src_n == src_b else f"{src_b}; {src_n}",
          float(s["radius_km"]), float(s["floor_nw"]))
    ok = ratio[np.isfinite(ratio)]
    log.info("%s: %d to %d, median change %.3f (p10 %.3f, p90 %.3f)", out, base_year, year,
             float(np.median(ok)), float(np.percentile(ok, 10)), float(np.percentile(ok, 90)))


if __name__ == "__main__":
    main()
