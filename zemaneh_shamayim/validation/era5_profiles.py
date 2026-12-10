#!/usr/bin/env python3
"""Path profiles for past dates from ERA5, for checking the calculation against observed sunrises / sunsets.

/v1/path-profiles answers with GFS (a forecast, or typical values), so it can't say how well the whole
chain - air along the path, the 80 m / 100 m levels, columns stood on the real ground, the ray tracing, the
terrain - reproduces sunrises someone actually watched (Rabbi Druk's 1985-96 sunrises at Armon HaNatziv,
Yisroel Golan's at Nevei Yaakov, or your own). ERA5, ECMWF's reanalysis, has the air hour by hour back
to 1940 at 0.25 deg with 37 pressure levels. This writes, for the dates asked, exactly what
/v1/path-profiles would have served (same JSON, "source": "era5"), built by the same code (build_profile,
follow_terrain with the server's elevation tiles), for royzmanimwebsite's _denoDebug/validateSunrise.mjs.

    python3 -m zemaneh_shamayim.validation.era5_profiles --lat 31.7486 --lon 35.2374 --dates druk.csv --event sunrise --out era5.json
    python3 -m zemaneh_shamayim.validation.era5_profiles --lat 40.6093 --lon -73.9683 --from 2024-01-01 --to 2024-12-31 --out era5.json

--dates: a file with one date (YYYY-MM-DD) at the start of each line (a CSV of observations works: lines
that don't start with a date are skipped). Profiles reach api.distances_km (400 km) along the Sun's
azimuth, as the API's do; api.follow_terrain applies unless --no-follow-terrain.

Two places to get ERA5 from (--source):

* "cds" (default): the Copernicus Climate Data Store (free; needs an account and its API key in
  ~/.cdsapirc, see https://cds.climate.copernicus.eu/how-to-api; pip install cdsapi). Only a box around the
  paths is requested, one month at a time and only the hours around the events: a year of sunrises is a few
  MB, but requests wait in the CDS queue.
* "ncar": NSF NCAR's copy on AWS Open Data (s3://nsf-ncar-era5, ds633.0; no key; pip install h5py fsspec
  requests aiohttp). Its pressure-level files hold the whole globe per hour in one compressed chunk, so
  each hour of temperature and geopotential is ~110 MB read (and dropped after cutting out the box): about
  2 GB per 10 events, ~5 s per hour and variable; --parallel reads several at once.

Either way the box is kept in --cache (default <data_dir>/era5), so a rerun downloads nothing. --nc-dir reads
files you downloaded yourself instead (named era5-pl-YYYYMM.nc and era5-sl-YYYYMM.nc; pressure levels:
temperature + geopotential; single levels: 2 m temperature, surface pressure, geopotential, land-sea
mask, skin temperature), which is also what the tests do.

ERA5's own terrain is smoothed like GFS's (follow_terrain corrects that), and it has no 80 m / 100 m levels:
its lowest pressure levels are 1000 / 975 / 950 / 925 mb. Data: Hersbach et al. (2020), ERA5 hourly data on
pressure / single levels, Copernicus Climate Change Service (C3S) Climate Data Store.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np

from zemaneh_shamayim.weather.climatology import build_profile
from zemaneh_shamayim.common import destination, load_config, sun_event

log = logging.getLogger("era5_profiles")

G0 = 9.80665
LEVELS = [1000, 975, 950, 925, 900, 875, 850, 825, 800, 775, 750, 700, 650, 600, 550, 500]
PL_VARS = ["temperature", "geopotential"]
SL_VARS = ["2m_temperature", "surface_pressure", "geopotential", "land_sea_mask", "skin_temperature"]


def read_dates(path: Path) -> list[date]:
    out = []
    for line in path.read_text().splitlines():
        m = re.match(r"\s*(\d{4}-\d{2}-\d{2})", line)
        if m:
            out.append(date.fromisoformat(m.group(1)))
    return sorted(set(out))


def plan(cfg: dict, lat: float, lon: float, dates: list[date], events: list[str]):
    """[(date, event, time, azimuth, [(distance, lat, lon)])] and the box (N, W, S, E) around all paths."""
    out = []
    lats, lons = [lat], [lon]
    for d in dates:
        for ev in events:
            se = sun_event(d, lat, lon, ev)
            if se is None:
                continue
            t, az = se
            pts = [(dist, *destination(lat, lon, az, dist)) for dist in cfg["api"]["distances_km"]]
            lats += [p[1] for p in pts]
            lons += [p[2] for p in pts]
            out.append((d, ev, t, az, pts))
    m = 0.5                                             # a grid point beyond every path point
    box = (math.ceil((max(lats) + m) * 4) / 4, math.floor((min(lons) - m) * 4) / 4,
           math.floor((min(lats) - m) * 4) / 4, math.ceil((max(lons) + m) * 4) / 4)
    return out, box


def hours_needed(events) -> dict[str, dict]:
    """{YYYYMM: {"days": [...], "hours": [...], "pairs": [[day, hour], ...]}}: the hours on either side of each
    event (the CDS takes days x hours; "pairs" are just the hours wanted)."""
    out: dict[str, dict] = {}
    for _, _, t, _, _ in events:
        for h in (t.replace(minute=0, second=0, microsecond=0), t.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)):
            k = h.strftime("%Y%m")
            e = out.setdefault(k, {"days": set(), "hours": set(), "pairs": set()})
            e["days"].add(h.day)
            e["hours"].add(h.hour)
            e["pairs"].add((h.day, h.hour))
    return {k: {"days": sorted(v["days"]), "hours": sorted(v["hours"]), "pairs": [list(x) for x in sorted(v["pairs"])]}
            for k, v in sorted(out.items())}


def download(cache: Path, month: str, need: dict, box) -> tuple[Path, Path]:
    """The month's two files for this box (from the cache, or the CDS)."""
    tag = hashlib.sha1(json.dumps([box, need["days"], need["hours"]]).encode()).hexdigest()[:10]
    pl, sl = cache / f"era5-pl-{month}-{tag}.nc", cache / f"era5-sl-{month}-{tag}.nc"
    if pl.exists() and sl.exists():
        return pl, sl
    try:
        import cdsapi
    except ImportError:
        raise SystemExit("ERA5 downloads need the CDS API client: pip install cdsapi, and your key in ~/.cdsapirc "
                         "(https://cds.climate.copernicus.eu/how-to-api); or pass --nc-dir") from None
    cache.mkdir(parents=True, exist_ok=True)
    c = cdsapi.Client(quiet=True)
    common_req = {"product_type": ["reanalysis"], "year": [month[:4]], "month": [month[4:]],
                  "day": [f"{d:02d}" for d in need["days"]], "time": [f"{h:02d}:00" for h in need["hours"]],
                  "area": list(box), "data_format": "netcdf", "download_format": "unarchived"}
    for dataset, target, extra in (
            ("reanalysis-era5-pressure-levels", pl, {"variable": PL_VARS, "pressure_level": [str(p) for p in LEVELS]}),
            ("reanalysis-era5-single-levels", sl, {"variable": SL_VARS})):
        if target.exists():
            continue
        log.info("requesting %s for %s (%d days x %d hours)", dataset, month, len(need["days"]), len(need["hours"]))
        tmp = target.with_suffix(".part")
        c.retrieve(dataset, {**common_req, **extra}, str(tmp))
        tmp.replace(target)
    return pl, sl


NCAR = "https://nsf-ncar-era5.s3.amazonaws.com"


def _ncar_open(url: str):
    import fsspec
    import h5py
    return h5py.File(fsspec.open(url, block_size=8 * 2**20).open(), "r")


def _box_index(lat: np.ndarray, lon: np.ndarray, box):
    """Row slice and column index array (ascending runs) of the box in a global 0..360 grid."""
    n, w, s, e = box
    rows = np.where((lat >= s - 1e-6) & (lat <= n + 1e-6))[0]
    cols = np.array([int(round((x % 360) / 0.25)) % len(lon) for x in np.arange(w, e + 1e-9, 0.25)])
    return slice(rows[0], rows[-1] + 1), cols


def _read_cols(ds, lead, rows: slice, cols: np.ndarray):
    """ds[lead..., rows, cols] reading contiguous runs (the box may cross 0 degrees)."""
    parts, start = [], 0
    for k in range(1, len(cols) + 1):
        if k == len(cols) or cols[k] != cols[k - 1] + 1:
            parts.append(np.asarray(ds[(*lead, rows, slice(cols[start], cols[k - 1] + 1))]))
            start = k
    return np.concatenate(parts, axis=-1)


def _retried(what: str, fn, *args):
    """fn(*args), tried again up to 4 times when a read is cut short (S3 or a proxy dropping a 50 MB chunk
    midway), rather than losing the month."""
    import time
    import aiohttp
    for attempt in range(4):
        try:
            return fn(*args)
        except (OSError, aiohttp.ClientError) as e:
            log.warning("NCAR ERA5 %s: %s; retrying", what, e)
            time.sleep(5 * 2 ** attempt)
    return fn(*args)


def _ncar_hour(args):
    """One hour of temperature and geopotential in the box: (t, z) arrays [level, lat, lon]."""
    return _retried(f"{args[0]} {args[1]:02d}Z", _ncar_hour_once, args)


def _ncar_hour_once(args):
    day, hour, box, levels = args
    out = []
    for code, var in (("128_130_t", "T"), ("128_129_z", "Z")):
        url = f"{NCAR}/e5.oper.an.pl/{day:%Y%m}/e5.oper.an.pl.{code}.ll025sc.{day:%Y%m%d}00_{day:%Y%m%d}23.nc"
        with _ncar_open(url) as h:
            rows, cols = _box_index(h["latitude"][:], h["longitude"][:], box)
            lv = [int(round(x)) for x in h["level"][:]]
            a = _read_cols(h[var], (hour, slice(None)), rows, cols)
            out.append(a[[lv.index(p) for p in levels]])
    return out


def download_ncar(cache: Path, month: str, need: dict, box, parallel: int = 4) -> tuple[Path, Path]:
    """The month's two files for this box, from NCAR's ERA5 on AWS, written in the CDS layout."""
    import netCDF4
    from concurrent.futures import ProcessPoolExecutor

    tag = hashlib.sha1(json.dumps([box, need["pairs"], "ncar"]).encode()).hexdigest()[:10]
    pl, sl = cache / f"era5-pl-{month}-{tag}.nc", cache / f"era5-sl-{month}-{tag}.nc"
    if pl.exists() and sl.exists():
        return pl, sl
    cache.mkdir(parents=True, exist_ok=True)
    y, m = int(month[:4]), int(month[4:])
    hours = [datetime(y, m, d, h, tzinfo=timezone.utc) for d, h in need["pairs"]]
    log.info("NCAR ERA5 %s: %d hours of temperature and geopotential", month, len(hours))
    with ProcessPoolExecutor(parallel) as pool:
        tz = list(pool.map(_ncar_hour, [(h.date(), h.hour, box, LEVELS) for h in hours]))
    nxt = datetime(y + m // 12, m % 12 + 1, 1)
    span = f"{y:04d}{m:02d}0100_{nxt - timedelta(hours=1):%Y%m%d%H}"
    sfc = {}

    def surface(code, var):
        with _ncar_open(f"{NCAR}/e5.oper.an.sfc/{month}/e5.oper.an.sfc.{code}.ll025sc.{span}.nc") as h:
            rows, cols = _box_index(h["latitude"][:], h["longitude"][:], box)
            la = np.asarray(h["latitude"][rows])
            lo = (np.asarray(h["longitude"][:])[cols] + 180) % 360 - 180
            return la, lo, np.stack([_read_cols(h[var], ((hh.day - 1) * 24 + hh.hour,), rows, cols) for hh in hours])

    for code, var, name in (("128_167_2t", "VAR_2T", "t2m"), ("128_134_sp", "SP", "sp"), ("128_235_skt", "SKT", "skt")):
        lat, lon, sfc[name] = _retried(f"{month} {name}", surface, code, var)
    for code, var, name in (("128_129_z", "Z", "z"), ("128_172_lsm", "LSM", "lsm")):
        with _ncar_open(f"{NCAR}/e5.oper.invariant/197901/e5.oper.invariant.{code}.ll025sc.1979010100_1979010100.nc") as h:
            rows, cols = _box_index(h["latitude"][:], h["longitude"][:], box)
            sfc[name] = np.broadcast_to(_read_cols(h[var], (0,), rows, cols), sfc["t2m"].shape)
    base = datetime(1900, 1, 1, tzinfo=timezone.utc)
    for path, kind in ((pl, "pl"), (sl, "sl")):
        tmp = path.with_suffix(".part")
        with netCDF4.Dataset(tmp, "w") as ds:
            ds.createDimension("valid_time", len(hours))
            ds.createDimension("latitude", len(lat))
            ds.createDimension("longitude", len(lon))
            tv = ds.createVariable("valid_time", "i8", ("valid_time",))
            tv.units = "hours since 1900-01-01 00:00:00"
            tv[:] = [int((h - base).total_seconds() // 3600) for h in hours]
            ds.createVariable("latitude", "f8", ("latitude",))[:] = lat
            ds.createVariable("longitude", "f8", ("longitude",))[:] = lon
            dims = ("valid_time", "latitude", "longitude")
            if kind == "pl":
                ds.createDimension("pressure_level", len(LEVELS))
                ds.createVariable("pressure_level", "f8", ("pressure_level",))[:] = LEVELS
                d4 = ("valid_time", "pressure_level", "latitude", "longitude")
                ds.createVariable("t", "f4", d4, zlib=True)[:] = np.stack([a for a, _ in tz])
                ds.createVariable("z", "f4", d4, zlib=True)[:] = np.stack([b for _, b in tz])
            else:
                for name, arr in sfc.items():
                    ds.createVariable(name, "f4", dims, zlib=True)[:] = arr
        tmp.replace(path)
    return pl, sl


def _var(ds, *names):
    for n in names:
        if n in ds.variables:
            return ds.variables[n]
    raise KeyError(f"none of {names} in {list(ds.variables)}")


def _times(ds) -> list[datetime]:
    import netCDF4
    v = _var(ds, "valid_time", "time")
    return [datetime(t.year, t.month, t.day, t.hour, tzinfo=timezone.utc)
            for t in netCDF4.num2date(v[:], v.units, getattr(v, "calendar", "standard"))]


class Era5:
    """ERA5 fields by hour, [time][field] -> (lat ascending, lon ascending) arrays, under GFS-like names
    (t2m, tsfc, psfc, orog, land, t<p>, z<p>). Every month added must be on the same grid (one box)."""

    def __init__(self):
        self.fields: dict[datetime, dict[str, np.ndarray]] = {}
        self.lats = self.lons = None
        self.levels: list[int] = []

    def add(self, pl_path: Path, sl_path: Path) -> None:
        import netCDF4
        with netCDF4.Dataset(pl_path) as pl, netCDF4.Dataset(sl_path) as sl:
            lat = np.asarray(_var(pl, "latitude", "lat")[:], dtype=float)
            lon = (np.asarray(_var(pl, "longitude", "lon")[:], dtype=float) + 180) % 360 - 180
            fy, fx = np.argsort(lat), np.argsort(lon)
            if self.lats is not None and not (np.array_equal(self.lats, lat[fy]) and np.array_equal(self.lons, lon[fx])):
                raise ValueError(f"{pl_path}: not on the same grid as the other months")
            self.lats, self.lons = lat[fy], lon[fx]
            levels = [int(round(float(p))) for p in _var(pl, "pressure_level", "level")[:]]
            fix = lambda a: np.asarray(a, dtype=np.float64)[..., fy, :][..., fx]          # noqa: E731
            t, z = fix(_var(pl, "t")[:]), fix(_var(pl, "z")[:])
            sv = {k: fix(_var(sl, k)[:]) for k in ("t2m", "sp", "z", "lsm", "skt")}
            slt = {tt: i for i, tt in enumerate(_times(sl))}
            for i, tt in enumerate(_times(pl)):
                j = slt.get(tt)
                if j is None:
                    continue
                f = {"t2m": sv["t2m"][j], "tsfc": sv["skt"][j], "psfc": sv["sp"][j],
                     "orog": sv["z"][j] / G0, "land": sv["lsm"][j]}
                for k, p in enumerate(levels):
                    f[f"t{p}"], f[f"z{p}"] = t[i, k], z[i, k] / G0
                self.fields[tt] = f
        self.levels = sorted(set(self.levels) | set(levels), reverse=True)

    def at(self, t: datetime, lat: float, lon: float) -> dict | None:
        """Fields at a place and time (bilinear in space, linear in time between the hours around t)."""
        la, lo = self.lats, self.lons
        if not (la[0] <= lat <= la[-1] and lo[0] <= lon <= lo[-1]):
            return None
        h0 = t.replace(minute=0, second=0, microsecond=0)
        h1 = h0 + timedelta(hours=1)
        if h0 not in self.fields or h1 not in self.fields:
            return None
        w = (t - h0).total_seconds() / 3600
        i = min(int(np.searchsorted(la, lat, side="right") - 1), len(la) - 2)
        j = min(int(np.searchsorted(lo, lon, side="right") - 1), len(lo) - 2)
        fy = (lat - la[i]) / (la[i + 1] - la[i])
        fx = (lon - lo[j]) / (lo[j + 1] - lo[j])
        out = {}
        for k in self.fields[h0]:
            v = 0.0
            for hh, wt in ((h0, 1 - w), (h1, w)):
                a = self.fields[hh][k]
                v += wt * (a[i, j] * (1 - fy) * (1 - fx) + a[i, j + 1] * (1 - fy) * fx
                           + a[i + 1, j] * fy * (1 - fx) + a[i + 1, j + 1] * fy * fx)
            out[k] = float(v)
        return out


def make(cfg: dict, lat: float, lon: float, dates: list[date], events: list[str], files, ground=None) -> dict:
    """The /v1/path-profiles answer for these dates from ERA5. files(month, need, box) -> (pl, sl) paths."""
    evs, box = plan(cfg, lat, lon, dates, events)
    follow = cfg["api"].get("follow_terrain") or {}
    if not follow.get("enabled"):
        ground = None
    max_km = float(follow.get("max_km", 150.0))
    era5 = Era5()
    for month, need in hours_needed(evs).items():
        era5.add(*files(month, need, box))
    out = []
    for d, ev, t, az, pts in evs:
        near = [k for k, (dist, _, _) in enumerate(pts) if dist <= max_km]
        samples = [None] * len(pts)
        if ground is not None and near:
            for k, smp in zip(near, ground([pts[k][1:] for k in near])):
                samples[k] = smp
        profs = []
        for (dist, plat, plon), smp in zip(pts, samples):
            f = era5.at(t, plat, plon)
            if f is None:
                break
            kw = {"ground_samples": smp, "follow": follow} if smp is not None else {}
            profs.append(build_profile(f, era5.levels, dist, plat, plon, 2.0, **kw))
        if len(profs) == len(pts):
            out.append({"date": d.isoformat(), "event": ev, "source": "era5",
                        "timeUtc": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "azimuthDeg": round(az, 2), "profiles": profs})
        else:
            log.warning("%s %s: no ERA5 data for the whole path, left out", d, ev)
    return {"cycle": None, "location": {"lat": lat, "lon": lon},
            "sources": {"era5": "ERA5 hourly reanalysis (Copernicus C3S), 0.25 deg, 16 pressure levels"},
            "events": out}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config")
    ap.add_argument("--lat", type=float, required=True)
    ap.add_argument("--lon", type=float, required=True)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--dates", type=Path, help="file with a date (YYYY-MM-DD) at the start of each line")
    g.add_argument("--from", dest="start", type=date.fromisoformat)
    ap.add_argument("--to", dest="end", type=date.fromisoformat, help="with --from (default: that day)")
    ap.add_argument("--event", choices=["sunrise", "sunset", "both"], default="both")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--source", choices=["cds", "ncar"], default="cds",
                    help="the Copernicus CDS (key needed) or NSF NCAR's copy on AWS (no key, more to read)")
    ap.add_argument("--parallel", type=int, default=4, help="--source ncar: hours read at once (default 4)")
    ap.add_argument("--cache", type=Path, help="downloads kept here (default <data_dir>/era5)")
    ap.add_argument("--nc-dir", type=Path, help="read era5-pl-YYYYMM.nc / era5-sl-YYYYMM.nc from here instead")
    ap.add_argument("--no-follow-terrain", action="store_true", help="leave the columns on ERA5's terrain")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = load_config(a.config)
    if a.dates:
        dates = read_dates(a.dates)
    else:
        end = a.end or a.start
        dates = [a.start + timedelta(days=k) for k in range((end - a.start).days + 1)]
    if not dates:
        ap.error("no dates")
    events = ["sunrise", "sunset"] if a.event == "both" else [a.event]
    if a.nc_dir:
        files = lambda month, need, box: (a.nc_dir / f"era5-pl-{month}.nc", a.nc_dir / f"era5-sl-{month}.nc")   # noqa: E731
    else:
        cache = a.cache or Path(cfg["data_dir"]) / "era5"
        if a.source == "ncar":
            files = lambda month, need, box: download_ncar(cache, month, need, box, max(1, a.parallel))   # noqa: E731
        else:
            files = lambda month, need, box: download(cache, month, need, box)   # noqa: E731
    ground = None
    if not a.no_follow_terrain:
        from zemaneh_shamayim.server import serve
        ground = serve.Ground(serve.Horizons(cfg).tiles, cfg["api"].get("follow_terrain") or {})
    else:
        cfg["api"]["follow_terrain"] = {"enabled": False}
    body = make(cfg, a.lat, a.lon, dates, events, files, ground)
    a.out.write_text(json.dumps(body, separators=(",", ":")))
    log.info("%d events written to %s", len(body["events"]), a.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
