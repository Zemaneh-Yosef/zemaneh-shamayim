"""Shared helpers for zmanim-sky-server: config, storage layout, sun and geodesy."""
from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import re
import shutil
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent      # the repository: config.json, sources/, deploy/

# Fields stored per forecast hour, in this order. Temperatures K, pressure Pa, heights m.
SURFACE_FIELDS = ["t2m", "tsfc", "psfc", "orog", "land"]


def field_names(levels_mb: list[int]) -> list[str]:
    """The fields of the own climatology's main store (and of forecast cycles, before near_fields)."""
    return SURFACE_FIELDS + [f"t{p}" for p in levels_mb] + [f"z{p}" for p in levels_mb]


def near_fields(near_m: list[int]) -> list[str]:
    """Air temperature at fixed heights above the ground (GFS's 80 m and 100 m): the bottom of the
    boundary layer, where the pressure levels (~250 m apart near the ground) see a dawn inversion only as
    a straight line from the 2 m air to 975 mb. Kept in a store of its own in the climatology."""
    return [f"t{h}m" for h in near_m]


def cycle_field_names(cfg: dict) -> list[str]:
    """The fields stored per forecast hour."""
    return field_names(cfg["pressure_levels_mb"]) + near_fields(cfg.get("near_surface_m", []))


DEFAULT_CONFIG = {
    "data_dir": "/var/lib/zmanim-sky",
    "contact": "",
    "regions": [
        # Include ~4 degrees of margin beyond the places you serve: profiles reach 400 km out.
        {"name": "conus", "north": 55.0, "south": 20.0, "west": -130.0, "east": -60.0},
    ],
    "pressure_levels_mb": [1000, 975, 950, 925, 900, 850, 800, 750, 700, 650, 600, 550, 500],
    # temperature at these heights above the ground too (GFS has 80 and 100 m, from GFS v16, March 2021)
    "near_surface_m": [80, 100],
    "forecast_hours": {"hourly_until": 120, "step_after": 3, "max": 168},
    "cycles": [0, 12],
    "cycles_to_keep": 2,
    "request_delay_s": 2.0,
    "climatology": {
        "archive": True,          # add the first hours of every GFS run to your own climatology
        "archive_hours": 12,
        "min_days": 8,            # days of data a month / time-of-day slot needs before it is used
        "ncep_prior": True,       # build the NOAA reanalysis climatology (the fallback) for each region, and the climate envelope
        "ncep_years": 10,         # ... averaged over the last N complete years (~600 MB download per year,
                                  # once; the window moves forward each March). 0 = NOAA's fixed
                                  # 1991-2020 long-term means (~2.1 GB, a couple of decades behind)
    },
    "grib_filter": {
        "hourly": "https://nomads.ncep.noaa.gov/cgi-bin/filter_gfs_0p25_1hr.pl",
        "three_hourly": "https://nomads.ncep.noaa.gov/cgi-bin/filter_gfs_0p25.pl",
    },
    # The GFS ensemble (fetch_gefs.py): how sure each forecast sunrise is (/v1/path-profiles?...&ensemble=1)
    "ensemble": {
        "enabled": False,
        "members": 10,            # perturbed members besides the control (GEFS has 30)
        "cycles": [0],            # runs fetched (each ~45 min of requests per region at 2 s apart)
        "max_hours": 168,
        "step_hours": 3,
        "cycles_to_keep": 1,
        "grib_filter": {
            "a": "https://nomads.ncep.noaa.gov/cgi-bin/filter_gefs_atmos_0p50a.pl",
            "b": "https://nomads.ncep.noaa.gov/cgi-bin/filter_gefs_atmos_0p50b.pl",
        },
    },
    "terrain": {
        "tiles_dir": "",          # default: <data_dir>/tiles (SRTM tiles are downloaded there as needed)
        "tiles_url": "https://s3.amazonaws.com/elevation-tiles-prod/skadi/{ns}/{name}.hgt.gz",
        "eye_m": 1.8,             # eye above the ground when no height is given (terrain.EYE_M: ChaiTables' 1.8 m)
        "min_km": 1.0,            # terrain nearer than this is the observer's own surroundings
        "day_walk_km": 38.4,      # what min_km=day means: 40 mil, by Rav Chaim Na'eh's 48 cm amah (the Chazon Ish's
                                  # 57.6 cm: 46.1, the most allowed)
        "max_km": 150.0,
        "sea_level": "",          # measured sea-height grid (terrain/sea.py), relative to data_dir; "": sea is 0
        "max_radius_km": 3.0,     # largest vantage radius (or bbox centre-to-corner) a request may ask for
        "max_area_radius_km": 30.0,  # largest official area (area=auto) the server will search
                                  # (bigger areas get a coarser grid: max_candidates spots in all, plus the peaks)
        "min_grid_m": 50.0,
        "max_candidates": 1200,   # larger areas get a coarser grid (~25 ms per candidate spot); the area's peaks are added
        "moon_percentile": 90.0,  # &moon=1 in an area: spots at this percentile of horizon height (high
                                  # horizon = late moonrise / early moonset; 100 = the single worst spot)
        "max_parallel": None,     # horizon computations at once: the number of worker processes that compute
                                  # them (each keeps its own tiles in memory). None: one per core, or fewer
                                  # where memory holds fewer (default_parallel)
        "worker_processes": True, # False: compute in the API process's threads (tests); they then share its GIL
        "worker_idle_s": 600.0,   # the worker processes are shut down (their memory given back) after this long with
                                  # nothing to compute; the next new place starts them again (~0.5 s). 0: never
        "answer_within_s": 45.0,  # a horizon not ready by then (a place's first: tiles to build) is answered
                                  # 503 {"computing": true, "retryAfterS"} and carries on in the background
        "max_waiting": None,      # requests that may wait (answer_within_s) for a computation at once; more are
                                  # answered 503 "computing" at once, so cached answers always find a free
                                  # thread. None: half of api.max_threads
        "max_jobs": 100,          # first horizons and map tiles queued or running at once; past that a new place
                                  # is answered 503 "computing" (ask again) instead of joining an hours-long queue
        "min_free_gb": 2.0,       # with less free disk than this, no terrain is fetched or built on request
                                  # (stored answers are still served). None: no floor
        # Bare-earth elevation merged from several sources (dem_layers.py). Off while "sources" is empty:
        # then only the tiles above are used. Each source: {"name", "paths": [GDAL-readable paths, globs
        # or /vsicurl/ URLs], "enabled": true}; earlier sources win wherever they have data.
        "layers": {
            "dir": "",            # default: <data_dir>/dem-layers (a subfolder per source list)
            "auto_build": False,  # build missing tiles during requests (needs rasterio in the venv);
                                  # otherwise only tiles built with `dem_layers.py build` are used
            "sources": [],
        },
        # Finer elevation data for the terrain near the observer (dem_layers.FineTiles), where a height error
        # costs the most time. Off while "sources" is empty. Sources as in "layers" (e.g. USGS 3DEP 1/3",
        # lidar DTMs); built on demand in 0.1 degree chunks (needs rasterio), ~4.5 MB each at 1/3".
        "fine": {
            "dir": "",            # default: <data_dir>/dem-fine (a subfolder per source list)
            "max_km": 10.0,       # terrain this close comes from the fine data, sampled every cell
            "step_arcsec": 1 / 3,
            "auto_build": True,
            "sources": [],
        },
    },
    "light_pollution": {
        # World Atlas of Artificial Night Sky Brightness (Falchi et al. 2016, CC BY-NC 4.0), in the
        # 4096-pixel tiles of github.com/astertaylor/halakhic_calc (or re-compressed copies, e.g. LERC)
        "dir": "",                # default: <data_dir>/light-pollution
        "file": "lp_{row}_{col}_lerc.tif",   # tile file name in dir (your own copies, or converted downloads)
        # where a tile missing from dir is downloaded from ({row}, {col}; {file} = the name above); "" = never
        # pinned to a commit: tiles from it are checked against atlas_manifest.py before they are opened
        "url": "https://raw.githubusercontent.com/astertaylor/halakhic_calc/c0974e59ccc552cc5334476415f1160125035ad0/data/lp_{row}_{col}.tif",
        # GeoTIFF creation options a download is re-compressed with before it is saved as `file` (checked,
        # then the original deleted). Lossy LERC: ~13% of the original size; max_z_error is in mcd/m^2.
        # {} = keep downloads as they come, under the URL's own file name.
        "convert": {"compress": "LERC_ZSTD", "max_z_error": 0.001},
        # the server downloads a missing tile in the background; a request waits this long for it, then is
        # answered 503 {"computing": true, "etaS", "retryAfterS"} (asking again joins the same download)
        "answer_within_s": 8.0,
        # Bringing the 2014 atlas to today. Sky-meter readings (a JSON file, see sky-measurements.example.json)
        # within radius_km of a place, or inside its area, calibrate it there; elsewhere the measured growth of
        # skyglow since the atlas (Kyba et al. 2023) is applied. "trend": {} = the atlas as it is.
        # file: your own readings (default <data_dir>/sky-measurements.json); globe_at_night_file: Globe at Night's,
        # written by build_sky_measurements.py (default <data_dir>/sky-measurements-gan.json)
        "measurements": {"file": "", "globe_at_night_file": "", "radius_km": 15.0},
        # Each place's own change since the atlas, seen from orbit (build_sky_change.py: NASA's yearly
        # night-lights composites, the light around the place weighted as skyglow spreads). Where the file has a
        # value it replaces the regional trend below (readings nearby still win), and it carries readings to
        # this year. file: default <dir>/sky-change.tif; source "nasa" needs an Earthdata token
        # (EARTHDATA_TOKEN or earthdata_token), "lpm" uses lightpollutionmap.info's copies.
        # calibration: the extra growth the sky-meter readings show over what the satellite saw, fitted per
        # region from readings where the atlas is at least min_atlas mcd/m^2 (a region with fewer than
        # min_readings uses the world's); "enabled": false = the satellite's change as it is.
        "change": {"enabled": True, "file": "", "work_dir": "", "base_year": 2014, "source": "nasa",
                   "radius_km": 200.0, "floor_nw": 0.5, "earthdata_token": "",
                   "calibration": {"enabled": True, "min_atlas": 1.0, "min_readings": 30}},
        "trend": {
            "base_year": 2014, "data_until": 2022, "rate": 0.096,
            "regions": [
                {"name": "north-america", "rate": 0.104, "south": 7.0, "north": 85.0, "west": -170.0, "east": -50.0},
                {"name": "europe", "rate": 0.065, "south": 35.0, "north": 72.0, "west": -25.0, "east": 45.0},
            ],
        },
        # blpCdM2 = the sky's average artificial luminance = this x the zenith (measured horizontal-illuminance /
        # zenith-luminance ratios peak at 2.25 pi under light pollution, Bara et al. 2022, MNRAS 512:2125; calc_time.py
        # itself uses pi)
        "sky_average_factor": 2.25,
        "area_percentile": 90.0,  # area=auto / bbox: this percentile of the area's pixels (brighter = later)
        "max_radius_km": 30.0,    # largest area / bbox (centre to corner) summarised
    },
    "haze_calibration": {
        # CAMS haze vs AERONET's measurements (haze_calibration.py; /v1/haze-calibration)
        "file": "",               # default: <data_dir>/haze-calibration.json
        "years": 2,               # period compared, back from now (CAMS on Open-Meteo starts Aug 2022)
        "level": "1.5",           # AERONET level: 1.5 cloud-screened (recent), 2.0 quality-assured (trails)
        "min_days": 60,           # days with both measurement and model a station needs
        "margin_deg": 2.0,        # stations this far outside the regions count too
        "request_delay_s": 8.0,   # between CAMS requests (each counts as ~25 Open-Meteo calls a year)
        "max_sites_per_run": None,
    },
    "areas": {
        "file": "",               # default: <data_dir>/areas.sqlite (written by build_areas.py)
        "tiger_year": 2024,       # US Census TIGER/Line vintage build_areas.py downloads
        # area=auto (the city rule): a settlement up to this size (centre to corner) is one area, a bigger one
        # is divided by its neighbourhoods. Jerusalem's size: the Chai Tables' one city with one sunrise.
        "city_radius_km": 13.0,
    },
    # Caching in front of the API (cdn.py): a CDN (Cloudflare) keeps each answer for its full lifetime and can be
    # purged; browsers, which can't, keep it at most browser_max_age_s. stale_if_error_s: how long the CDN may
    # keep serving an expired answer while the server is down. Purging (on terrain / areas changes, checked at
    # start and every check_every_s) needs the zone id and a token with Cache Purge (or CLOUDFLARE_API_TOKEN).
    "cdn": {
        "browser_max_age_s": 86400,
        "stale_if_error_s": 86400,
        "tag_prefix": "zsky",
        "check_every_s": 600,
        "cloudflare_zone_id": "",
        "cloudflare_api_token": "",
    },
    "api": {
        "host": "127.0.0.1",
        "port": 8787,
        "distances_km": [0, 10, 25, 50, 100, 150, 200, 300, 400],
        # Stand each column's lower air on the real ground (from the elevation tiles / bare-earth layers)
        # instead of the weather model's smoothed terrain (climatology.follow_terrain). Only columns within
        # max_km (beyond that the ray is far above the ground) and over land; ground_radius_m: the ground is
        # the mean of the elevation data within this distance of the column's point. OFF: on Rabbi Druk's
        # 1993-96 sunrises with ERA5 it made the fit worse (rms 15.2 s against 13.5 s; docs/validation.md).
        "follow_terrain": {"enabled": False, "max_km": 150.0, "full_m": 500.0, "fade_m": 2000.0,
                           "ground_radius_m": 1000.0},
        # No answers for places farther from the equator than this (deg, either hemisphere; null: no limit). Past
        # 65.73 deg the Sun does not set around the summer solstice (and past 67.40 does not rise around the winter
        # one), at sea level and to the sunrise/sunset convention of -0.8333 deg (sun_event; the obliquity's drift
        # moves it under 0.01 deg a century). Zemaneh Yosef does not support such places.
        "max_abs_lat": 65.7,
        "max_days": 400,          # longest date range one request may ask for
        "max_profile_jobs": 8,    # /v1/path-profiles computed at once; more are answered 503 (ask again in 5 s)
        "profiles_cache_size": 256,   # recent /v1/path-profiles answers kept in memory, each for profiles_cache_s
        "profiles_cache_s": 600,      # (a new forecast cycle starts a new set)
        "max_threads": 64,        # requests handled at once; more wait for a free thread
        "allow_origin": "*",
    },
}


def config_path(path: str | None = None) -> str:
    """The config file: `path`, else $ZMANIM_SKY_CONFIG / $REFRACTION_CONFIG, else config.json beside the code."""
    return path or (os.environ.get("ZMANIM_SKY_CONFIG") or os.environ.get("REFRACTION_CONFIG")) or str(ROOT / "config.json")


def load_config(path: str | None = None) -> dict:
    path = config_path(path)
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if Path(path).exists():
        user = json.loads(Path(path).read_text())
        for k, v in user.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    if not cfg["terrain"].get("max_parallel"):
        cfg["terrain"]["max_parallel"] = default_parallel()
    return cfg


def trim_memory() -> bool:
    """Hands memory this process has freed back to the system (glibc's malloc_trim: its allocator otherwise keeps
    it, for each thread arena apart); True if any was. Nothing in use is touched. Does nothing without glibc."""
    import ctypes
    try:
        return bool(ctypes.CDLL(None).malloc_trim(0))
    except (OSError, AttributeError, TypeError):           # musl, macOS; Windows has no CDLL(None)
        return False


def usable_cores() -> int:
    """The processor cores this process may run on (a service can be confined to fewer than the machine has)."""
    if hasattr(os, "process_cpu_count"):                   # Python 3.13+
        return os.process_cpu_count() or 1
    if hasattr(os, "sched_getaffinity"):
        return len(os.sched_getaffinity(0))
    return os.cpu_count() or 1


# For the default terrain.max_parallel, MB: the largest resident sizes seen on the live server (2026-12, a
# 6-core, 18 GB machine building first horizons) of the API process and of one worker process. (The API process
# reached 5.8 GB later, before its answers were kept compressed; not measured there since.)
API_MB, WORKER_MB = 3800, 3850
MEMORY_SHARE = 0.75          # of the machine's memory, as the API's unit allows it (deploy/zmanim-sky-api.service)


def memory_budget_mb(proc: Path = Path("/proc"), cgroups: Path = Path("/sys/fs/cgroup")) -> int | None:
    """The memory the API may use: MEMORY_SHARE of the machine's, or less where this process's cgroup (or one
    above it) has a lower memory.max. None where that can't be read (not Linux)."""
    try:
        total = re.search(r"^MemTotal:\s+(\d+) kB", (proc / "meminfo").read_text(), re.M)
    except OSError:
        return None
    if not total:
        return None
    budget = int(int(total[1]) * 1024 * MEMORY_SHARE)
    try:
        own = re.search(r"^0::/(.*)$", (proc / "self" / "cgroup").read_text(), re.M)
    except OSError:
        own = None
    if own:
        group = cgroups / own[1].strip()
        for g in (group, *group.parents):
            try:
                budget = min(budget, int((g / "memory.max").read_text()))
            except (OSError, ValueError):                  # no such file, or "max": no limit here
                pass
            if g == cgroups:
                break
    return budget // (1024 * 1024)


def default_parallel() -> int:
    """terrain.max_parallel when unset: one worker process per usable core, but no more than the memory budget
    holds beside the API process (at least 1)."""
    cores, budget = usable_cores(), memory_budget_mb()
    return cores if budget is None else max(1, min(cores, (budget - API_MB) // WORKER_MB))


def forecast_hours(cfg: dict) -> list[int]:
    fh = cfg["forecast_hours"]
    hours = list(range(0, min(fh["hourly_until"], fh["max"]) + 1))
    h = fh["hourly_until"] + fh["step_after"]
    while h <= fh["max"]:
        hours.append(h)
        h += fh["step_after"]
    return hours


# ---------------------------------------------------------------------------------------------
# Storage layout:  <data_dir>/gfs/<YYYYMMDDHH>/<region>/f<FFF>.npy  (+ meta.json per region)
#                  <data_dir>/gfs/current.json  -> {"cycle": "...", "hours": [...]}
# ---------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Cycle:
    time: datetime  # UTC

    @property
    def id(self) -> str:
        return self.time.strftime("%Y%m%d%H")

    @staticmethod
    def parse(s: str) -> "Cycle":
        return Cycle(datetime.strptime(s, "%Y%m%d%H").replace(tzinfo=timezone.utc))


def gfs_dir(cfg: dict) -> Path:
    return Path(cfg["data_dir"]) / "gfs"


def write_json_atomic(path: Path, obj) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj))
    os.replace(tmp, path)


# Data files are replaced (os.replace, replace_dir) or deleted while readers may still have them open. Linux allows
# that: a reader keeps the old file until it lets go. Windows refuses to rename over, or delete, a file that is
# open or memory-mapped, so there (development and tests only) readers take a copy in memory instead of a map.
KEEP_MAPS = os.name != "nt"


class DiskFloor:
    """Whether the disk holding `path` has less than `min_free_gb` free (None or 0: never). Terrain fetched or
    built because a request asked for it stops there, so that requests alone cannot fill the disk the forecast
    fetch and the stored answers need. The answer is kept for `ttl_s` (one statvfs per few seconds, not per request)."""

    def __init__(self, path, min_free_gb: float | None, ttl_s: float = 5.0):
        self.path, self.ttl_s = str(path), ttl_s
        self.min_free = float(min_free_gb or 0) * 1e9
        self._at, self._low = -1e9, False

    def low(self) -> bool:
        if self.min_free <= 0:
            return False
        now = time.monotonic()
        if now - self._at > self.ttl_s:
            try:
                self._low = shutil.disk_usage(self.path).free < self.min_free
            except OSError:
                self._low = False
            self._at = now
        return self._low


def load_npy(path):
    """A .npy file for reading only: memory-mapped on Linux (pages read as used, shared between processes),
    read into memory on Windows, where a map would keep the file from being replaced or deleted."""
    import numpy as np
    if KEEP_MAPS:
        return np.load(path, mmap_mode="r")
    a = np.load(path)
    a.flags.writeable = False              # as a map is: terrain/kernel.py keeps what it learns of such an array
    return a


def replace_dir(src: Path, dst: Path) -> None:
    """Put the finished directory `src` in place of `dst` (which may not exist). The old one is renamed aside
    first and removed after, so `dst` is only missing for the moment between two renames, and a rename never
    has to go over an existing directory (which Windows refuses)."""
    import shutil
    aside = dst.with_name(f".{dst.name}.old-{os.getpid()}")
    shutil.rmtree(aside, ignore_errors=True)
    if dst.exists():
        os.rename(dst, aside)
    os.rename(src, dst)
    shutil.rmtree(aside, ignore_errors=True)


# ---------------------------------------------------------------------------------------------
# Sun: Meeus, Astronomical Algorithms (2nd ed.), ch. 25 "low accuracy" (0.01 deg), solved for the moment the
# centre is at -0.8333 deg (34' refraction + 16' radius at sea level): within 4 s and 0.01 deg of DE421 up to
# 50 deg latitude (6 s at 64 deg), where the old formula was off by up to 2.5 min and 0.4 deg. Only picks the
# forecast hour and the azimuth the weather paths run along; the zmanim themselves are computed in the browser.
# ---------------------------------------------------------------------------------------------
def _sun_place(jd: float):
    """Apparent right ascension and declination of the Sun and the Greenwich apparent sidereal time (all
    radians) at a UT Julian day. Delta-T (about 69 s) is left out: it moves the Sun 3"."""
    T = (jd - 2451545.0) / 36525
    M = math.radians(357.52911 + 35999.05029 * T - 0.0001537 * T * T)
    C = ((1.914602 - 0.004817 * T - 0.000014 * T * T) * math.sin(M) + (0.019993 - 0.000101 * T) * math.sin(2 * M)
         + 0.000289 * math.sin(3 * M))
    om = math.radians(125.04 - 1934.136 * T)
    lam = math.radians(280.46646 + 36000.76983 * T + 0.0003032 * T * T + C - 0.00569 - 0.00478 * math.sin(om))
    eps = math.radians(23.4392911 - 0.0130042 * T + 0.00256 * math.cos(om))
    ra = math.atan2(math.cos(eps) * math.sin(lam), math.cos(lam))
    dec = math.asin(math.sin(eps) * math.sin(lam))
    gmst = 280.46061837 + 360.98564736629 * (jd - 2451545.0) + 0.000387933 * T * T
    return ra, dec, math.radians(gmst - 0.00478 * math.sin(om) * math.cos(eps))


def sun_event(d, lat: float, lon: float, event: str):
    """Approximate (time UTC, azimuth deg east of north) of sunrise/sunset on solar date d, or None
    if the Sun does not rise/set."""
    phi = math.radians(lat)
    h0 = math.radians(-0.8333)
    day0 = datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
    jd = (day0 - datetime(1970, 1, 1, tzinfo=timezone.utc)).total_seconds() / 86400 + 2440587.5 + 0.5 - lon / 360
    sign = -1 if event == "sunrise" else 1
    for i in range(8):                        # from local noon, then Meeus's correction (ch. 15) until it settles
        ra, dec, gast = _sun_place(jd)
        H = (gast + math.radians(lon) - ra + math.pi) % (2 * math.pi) - math.pi   # hour angle, [-pi, pi)
        if i == 0:
            cos_h = (math.sin(h0) - math.sin(phi) * math.sin(dec)) / (math.cos(phi) * math.cos(dec))
            if not -1 <= cos_h <= 1:
                return None
            jd += (sign * math.acos(cos_h) - H) / (2 * math.pi)
            continue
        h = math.asin(math.sin(phi) * math.sin(dec) + math.cos(phi) * math.cos(dec) * math.cos(H))
        step = (h - h0) / (2 * math.pi * math.cos(dec) * math.cos(phi) * math.sin(H))
        jd += step
        if abs(step) < 1e-6:                  # 0.09 s
            break
    t = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(days=jd - 2440587.5)
    az = math.degrees(math.atan2(math.sin(H), math.cos(H) * math.sin(phi) - math.tan(dec) * math.cos(phi))) + 180
    return t, az % 360


def solar_date(t: datetime, lon: float):
    """Calendar date at the place, by mean solar time (matches the civil date for sunrise/sunset)."""
    return (t + timedelta(hours=lon / 15)).date()


# ---------------------------------------------------------------------------------------------
# Geodesy
# ---------------------------------------------------------------------------------------------
def destination(lat: float, lon: float, azimuth_deg: float, distance_km: float):
    R = 6371.0088
    d = distance_km / R
    p1, l1, a = math.radians(lat), math.radians(lon), math.radians(azimuth_deg)
    p2 = math.asin(math.sin(p1) * math.cos(d) + math.cos(p1) * math.sin(d) * math.cos(a))
    l2 = l1 + math.atan2(math.sin(a) * math.sin(d) * math.cos(p1), math.cos(d) - math.sin(p1) * math.sin(p2))
    return math.degrees(p2), (math.degrees(l2) + 540) % 360 - 180


@contextlib.contextmanager
def exclusive(lock_file: Path, wait: bool = True):
    """An exclusive lock between processes on `lock_file` (created, left empty): flock on Linux, msvcrt's
    byte lock on Windows. Yields True once held (released at exit); with wait=False, False at once if another
    process holds it."""
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_file, "a") as fh:
        try:
            import fcntl
        except ImportError:                                   # Windows
            import msvcrt
            import time
            while True:
                fh.seek(0)
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if not wait:
                        yield False
                        return
                    time.sleep(0.05)
            try:
                yield True
            finally:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            return
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


@contextlib.contextmanager
def single_run(lock_file: Path):
    """Yields True if this process holds the lock (released at exit), False if another process does: one
    fetcher at a time, whether started by its timer or by hand (two would write the same cycle's files)."""
    with exclusive(lock_file, wait=False) as mine:
        yield mine


class Progress:
    """Log lines, not a bar that redraws itself: a run is started with nohup and read from a file, where a bar is
    unreadable. At most one line every `every_s` seconds (and the last): done / total, the share, the time spent
    and, once there is a rate, the time left. `extra` adds to the line (e.g. how many failed)."""

    def __init__(self, what: str, total: int, every_s: float = 15.0, clock=time.monotonic):
        self.what, self.total, self.every_s, self.clock = what, total, every_s, clock
        self.t0 = self.last = clock()

    def step(self, done: int, extra: str = "") -> str | None:
        """Logs (and returns) the line if one is due."""
        now = self.clock()
        if done < self.total and now - self.last < self.every_s:
            return None
        self.last = now
        spent = now - self.t0
        left = f", about {fmt_duration(spent / done * (self.total - done))} left" if 0 < done < self.total else ""
        line = f"  {self.what}: {done}/{self.total} ({done / max(1, self.total):.0%}), {fmt_duration(spent)} so far{left}{extra}"
        logging.getLogger("progress").info("%s", line)
        return line


def fmt_duration(s: float) -> str:
    s = int(round(s))
    return f"{s // 3600} h {s % 3600 // 60:02d} min" if s >= 3600 else f"{s // 60} min {s % 60:02d} s" if s >= 60 else f"{s} s"
