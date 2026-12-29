#!/usr/bin/env python3
"""HTTP API: temperature profiles along the sunrise / sunset direction.

    GET /v1/path-profiles?lat=40.71&lon=-74.01[&from=2026-10-05][&days=8][&ensemble=1][&typical=1]
    GET /v1/horizon?lat=31.7486&lon=35.2374[&radius_km=0.8 | &bbox=S,W,N,E][&grid_m=100][&eye=1.8][&height=..][&min_km=1][&moon=1]
    GET /v1/horizon?lat=40.609283058016736&lon=-73.96828881865329&area=auto[&radius_km=..][&outline=1][&borders=0][&stale=1]   (the official area containing the point; area=finest: its finest unit; outline=1 adds its polygons; borders=0 looks for spots in its whole box, past its borders)
    GET /v1/horizon?<the same query>&packed=1[&base=0][&from=2026-12-24&to=2027-01-04&block=16]   (a third the size; from / to: only the directions the Sun passes on those dates; see horizon_pack.py)
    GET /v1/terrain-version?<the same query as /v1/horizon>   ({"fine": ..., "layers": ..., "algo": ...}: is a stored horizon current?)
    GET /v1/base?lat=40.609283058016736&lon=-73.96828881865329&height=12.5   (base-level candidates for this eye, every 0.5 degrees of azimuth)
    GET /v1/area?lat=40.609283058016736&lon=-73.96828881865329[&area=finest][&outline=1]
    GET /v1/light-pollution?lat=31.7767&lon=35.2345[&area=auto | &area=finest | &bbox=S,W,N,E][&percentile=90][&year=2026]
    GET /v1/haze-calibration?lat=40.71&lon=-74.01
    GET /v1/climate-envelope?lat=40.71&lon=-74.01
    GET /v1/terrain-tiles/{z}/{x}/{y}.png   (Terrarium-encoded heights for the website's 3D horizon view)
    GET /v1/cesium-terrain/layer.json, /v1/cesium-terrain/{z}/{x}/{y}.terrain   (the same in Cesium's quantized-mesh)
    GET /v1/elevation?latitude=31.77,31.5&longitude=35.23,34.2   (ground heights, 0 only over the sea)
    GET /v1/status

With api.follow_terrain on (off by default: it made the fit to Rabbi Druk's sunrises worse), each column's
lower air is stood on the real ground instead of the weather model's ~25 km-smoothed terrain.

Each event comes from the best source available for it (its "source" field):
    "forecast"          the latest GFS run (about 7 days ahead)
    "climatology-gfs"   your own climatology, built from past GFS runs (once a month has enough data)
    "climatology-ncep"  NOAA reanalysis climatology of recent years (the fallback until then)
Events no source covers are left out; the app then uses its next provider. With typical=1 the forecast is
skipped and every date comes from climatology: a printed calendar that runs past the forecast uses the
same kind of air on every day, with no step where the forecast ends.

With ensemble=1 an event can also carry "ensemble": {"kind", "members": [{"member", "weight", "profiles"}]}:
for a forecast, every member of the stored GEFS run (fetch_gefs.py), whose spread is how sure the forecast
is; for a date from the own climatology, the representative variations of the air (climatology.
sigma_members), whose weighted mean time is the typical sunrise rather than the sunrise of the typical air.

/v1/horizon returns terrain horizon profiles for visible sunrise / sunset (terrain.py), computed from
elevation tiles (downloaded on first use; bare-earth layers from dem_layers.py when terrain.layers is
set) and cached on disk: with radius_km 0 the exact point, otherwise the
vantage points within that radius that see lowest in some direction. With area=auto (or area=city) the
server looks the point up in areas.sqlite (build_areas.py) and searches the whole official area it is in -
its town or city when that is no bigger than Jerusalem (areas.city_radius_km), else the neighbourhood or
district - so everyone in it gets the same visible sunrise; the response's "area" says which. area=finest
takes the finest official unit instead (a neighbourhood even in a small city; see areas.py).
With moon=1 it also returns moonrise / moonset horizons (terrain.py): over the Moon's wider range of
directions, and in an area from the spots at terrain.moon_percentile (default 90) of horizon height,
so the moonrise printed for the area is one nearly all of it can see. A
point in no known area (or in one over terrain.max_area_radius_km) gets the request as given instead.

/v1/base returns the base-level candidates (terrain_base.py) for a person's own place and eye, with no horizon:
the website's elevation measures that eye from the base its own candidates choose, not a vantage point's. height
(metres above sea level) is required: there is no default eye. Every multiple of terrain_base.AZ_STEP over 0-180
(sunrise) and 180-360 (sunset), since the Sun rises in the east and sets in the west on every date and latitude.

/v1/light-pollution returns the artificial zenith sky brightness for the star-visibility nightfall model
(light_pollution.py): the Falchi et al. 2016 world atlas (2014 satellite data) brought to `year` (default
this year) by sky-meter readings nearby, else by the place's own change in night lights seen from orbit
(build_sky_change.py), else by the measured growth of skyglow since then; at the point,
or with area=auto / bbox the `percentile` (default light_pollution.area_percentile, 90) over every atlas
pixel in the area.

/v1/haze-calibration returns the factor the app multiplies CAMS's aerosol optical depth by at a place:
AERONET's measured haze over CAMS's, estimated at the place from the stations by kriging (the network's
average where none is near). Built by haze_calibration.py; 503 until it has run.

/v1/climate-envelope returns the range of near-surface air the place's 5 degree cell has in each month (sea-level
equivalent, from NOAA's 1991-2020 reanalysis): the website's guardrails refuse a forecast far outside it when the
place's monthly normals did not download. Built by climate_envelope.py (fetch_gfs.py runs it once); 503 until then.

/v1/terrain-tiles serves the ground the horizons are computed from as web-map tiles (terrain_tiles.py), so the
website's 3D view and the app's sunrise countdown show the same terrain; 404 where the server doesn't have it (the
clients then use AWS's tiles), with "pending": true where it will once horizons nearby bring the data.

/v1/elevation answers up to 100 points like Open-Meteo's elevation API, from the terrain already here (elevation.py);
null where a point's tile isn't.

Run behind nginx (or any reverse proxy) for TLS. Standard library only, plus numpy (and rasterio for
/v1/light-pollution).
"""
from __future__ import annotations

import argparse
import concurrent.futures
import gzip
import hashlib
import json
import logging
import math
import multiprocessing
import os
import re
import threading
import time
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import numpy as np

from zemaneh_shamayim.areas import areas
from zemaneh_shamayim.server import cdn
from zemaneh_shamayim.server import horizon_pack
from zemaneh_shamayim.weather import climate_envelope
from zemaneh_shamayim.weather import climatology
from zemaneh_shamayim.terrain import dem_layers
from zemaneh_shamayim.terrain import elevation
from zemaneh_shamayim.weather import haze_calibration
from zemaneh_shamayim.light import light_pollution
from zemaneh_shamayim.terrain import terrain
from zemaneh_shamayim.terrain import terrain_base
from zemaneh_shamayim.terrain.server_terrain import ServerTerrain
from zemaneh_shamayim.terrain import terrain_tiles
from zemaneh_shamayim.terrain import cesium_terrain
from zemaneh_shamayim.weather.climatology import AIR_VERSION, LEGACY_AIR_VERSION, ClimGrid, build_profile, clim_dir
from zemaneh_shamayim.common import ROOT, Cycle, DiskFloor, destination, gfs_dir, load_config, load_npy, solar_date, sun_event, trim_memory, usable_cores, write_json_atomic

log = logging.getLogger("serve")

# gzip level for answers made per request: 6 is within a few percent of 9's size at a fraction of its time
GZIP_LEVEL = 6
# areas' answers kept in memory (Horizons.with_extra, Horizons.packed), bytes in all
EXTRA_CACHE_BYTES = 64 * 2 ** 20
# one horizon at a time is packed: it is Python's work, no quicker side by side, and a large one parsed takes ~200 MB
PACKING = threading.Lock()


def public_error(msg: str, cfg: dict) -> str:
    """An error message as a visitor sees it: the server's own folders (data_dir, the code's, the light-pollution
    and terrain folders) replaced by placeholders, so answers do not map out the filesystem."""
    roots = []
    for key, label in ((cfg.get("data_dir"), "<data>"), (str(ROOT), "<server>"),
                       ((cfg.get("light_pollution") or {}).get("dir"), "<light-pollution>")):
        if key:
            roots.append((str(key).rstrip("/\\"), label))
    for root, label in sorted(roots, key=lambda r: -len(r[0])):
        msg = msg.replace(root, label)
    return re.sub(r"(?<![\w:/>])/(?:[\w.@+-]+/)+[\w.@+-]*", "<path>", msg)


class Store:
    """The current cycle, reloaded when fetch_gfs.py publishes a new one."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.cycle_id = None
        self.regions: dict = {}
        self.hours: list[int] = []
        self.arrays: dict = {}
        self.clim: dict = {}            # (source, region) -> ClimGrid

    def refresh(self) -> None:
        self.refresh_climatology()
        cur = gfs_dir(self.cfg) / "current.json"
        if not cur.exists():
            return
        current = json.loads(cur.read_text())
        cid, stamp = current["cycle"], current.get("published")
        if (cid, stamp) == (self.cycle_id, getattr(self, "stamp", None)):
            return
        with self.lock:
            cdir = gfs_dir(self.cfg) / cid
            info = json.loads((cdir / "cycle.json").read_text())
            regions = {}
            for name in info["regions"]:
                meta = json.loads((cdir / name / "meta.json").read_text())
                meta["lats"] = np.asarray(meta["lats"])
                meta["lons"] = np.asarray(meta["lons"])
                meta["dir"] = cdir / name
                regions[name] = meta
            self.cycle_id, self.regions, self.hours, self.arrays = cid, regions, info["hours"], {}
            self.stamp = stamp
            log.info("serving cycle %s", cid)

    def refresh_climatology(self) -> None:
        for src in ("gfs", "gfs-near", "gfs-moments", "ncep"):
            for r in self.cfg["regions"]:
                path = clim_dir(self.cfg, src, r["name"])
                key = (src, r["name"])
                have = self.clim.get(key)
                ver = ClimGrid.version(path)
                if ver is None:
                    self.clim.pop(key, None)
                elif have is None or have.stamp != ver:
                    try:
                        g = ClimGrid(path)
                        if g.meta.get("region") == r:
                            self.clim[key] = g
                            log.info("loaded %s climatology for %s", src, r["name"])
                        else:
                            self.clim.pop(key, None)        # built for an older box
                    except Exception:
                        log.exception("could not load %s climatology for %s", src, r["name"])

    def array(self, region: str, hour: int) -> np.ndarray:
        key = (region, hour)
        a = self.arrays.get(key)
        if a is None:
            a = load_npy(self.regions[region]["dir"] / f"f{hour:03d}.npy")
            self.arrays[key] = a
        return a

    def region_for(self, lat: float, lon: float):
        for r in self.cfg["regions"]:
            if r["south"] <= lat <= r["north"] and r["west"] <= lon <= r["east"]:
                return r["name"]
        return None


def bilinear(store: Store, region: str, lat: float, lon: float):
    """Indices and weights for bilinear interpolation, or None outside the grid."""
    m = store.regions[region]
    la, lo = m["lats"], m["lons"]
    if not (la[0] <= lat <= la[-1]):
        return None
    lo_sorted = lo[0] < lo[-1]
    if not lo_sorted or not (lo[0] <= lon <= lo[-1]):
        return None
    i = min(int(np.searchsorted(la, lat, side="right") - 1), len(la) - 2)
    j = min(int(np.searchsorted(lo, lon, side="right") - 1), len(lo) - 2)
    fy = (lat - la[i]) / (la[i + 1] - la[i])
    fx = (lon - lo[j]) / (lo[j + 1] - lo[j])
    return i, j, fy, fx


def sample(store: Store, region: str, hour: int, ij) -> np.ndarray:
    i, j, fy, fx = ij
    a = store.array(region, hour)
    blk = np.asarray(a[:, i:i + 2, j:j + 2], dtype=np.float64)
    return (blk[:, 0, 0] * (1 - fy) * (1 - fx) + blk[:, 0, 1] * (1 - fy) * fx
            + blk[:, 1, 0] * fy * (1 - fx) + blk[:, 1, 1] * fy * fx)


def forecast_fields(store, region: str, t: datetime, lat: float, lon: float):
    """Forecast field values at a place and time (a Store, or one GEFS member's view), or None outside the
    grid / forecast window."""
    if store.cycle_id is None or region not in store.regions:
        return None
    ij = bilinear(store, region, lat, lon)
    if ij is None:
        return None
    c0 = Cycle.parse(store.cycle_id).time
    tau = (t - c0).total_seconds() / 3600
    hours = store.hours
    if tau < hours[0] or tau > hours[-1]:
        return None
    k = max(0, min(int(np.searchsorted(hours, tau, side="right") - 1), len(hours) - 2))
    h0, h1 = hours[k], hours[k + 1]
    w = (tau - h0) / (h1 - h0)
    v = sample(store, region, h0, ij) * (1 - w) + sample(store, region, h1, ij) * w
    return {n: v[i] for i, n in enumerate(store.regions[region]["fields"])}


def profile_at(store: Store, region: str, t: datetime, lat: float, lon: float, dist_km: float, **follow):
    """Forecast profile, or None outside the grid / forecast window."""
    f = forecast_fields(store, region, t, lat, lon)
    return None if f is None else build_profile(f, store.regions[region]["levels_mb"], dist_km, lat, lon, **follow)


def clim_min_samples(store: Store, source: str) -> int:
    return int(store.cfg["climatology"]["min_days"]) * climatology.GFS_SLOT_HOURS if source.startswith("gfs") else 1


def clim_fields_at(store: Store, source: str, region: str, t: datetime, lat: float, lon: float):
    g = store.clim.get((source, region))
    if g is None:
        return None
    f = g.fields_at(t, lat, lon, clim_min_samples(store, source))
    if f is None:
        return None
    near = store.clim.get(("gfs-near", region)) if source == "gfs" else None
    if near is not None:
        f.update(near.fields_at(t, lat, lon, clim_min_samples(store, source)) or {})   # until it has filled in: without them
    return f


def clim_profile_at(store: Store, source: str, region: str, t: datetime, lat: float, lon: float, dist_km: float,
                    **follow):
    f = clim_fields_at(store, source, region, t, lat, lon)
    if f is None:
        return None
    g = store.clim[(source, region)]
    return build_profile(f, g.levels_mb, dist_km, lat, lon, g.near_surface_agl, **follow)


class MemberView:
    """One GEFS member of the stored run, shaped like a Store for forecast_fields()."""

    def __init__(self, cycle_id: str, hours: list[int], regions: dict, member: str):
        self.cycle_id, self.hours, self.member = cycle_id, hours, member
        self.regions = {name: {**meta, "dir": meta["dir"] / member} for name, meta in regions.items()}
        self.arrays: dict = {}

    array = Store.array


class EnsembleStore:
    """The GEFS run fetch_gefs.py published last (reloaded when it publishes a new one)."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.cycle_id, self.stamp, self.members = None, None, {}

    def refresh(self) -> None:
        from zemaneh_shamayim.weather import fetch_gefs
        cur = fetch_gefs.gefs_dir(self.cfg) / "current.json"
        if not cur.exists():
            return
        current = json.loads(cur.read_text())
        if (current["cycle"], current.get("published")) == (self.cycle_id, self.stamp):
            return
        with self.lock:
            cdir = fetch_gefs.gefs_dir(self.cfg) / current["cycle"]
            info = json.loads((cdir / "cycle.json").read_text())
            regions = {}
            for name in info["regions"]:
                meta = json.loads((cdir / name / "meta.json").read_text())
                meta["lats"], meta["lons"], meta["dir"] = np.asarray(meta["lats"]), np.asarray(meta["lons"]), cdir / name
                regions[name] = meta
            self.members = {m: MemberView(current["cycle"], info["hours"], regions, m) for m in info["members"]}
            self.cycle_id, self.stamp = current["cycle"], current.get("published")
            log.info("serving GEFS run %s (%d members)", self.cycle_id, len(self.members))


def ensemble_for(store: Store, ens: EnsembleStore | None, source: str, region: str, t: datetime, points,
                 samples, follow: dict, air_version: int = AIR_VERSION) -> dict | None:
    """The `ensemble` of an event: every GEFS member's path for a forecast, or the representative variations
    of a climatology date (climatology.sigma_members); None when there is none for the whole path."""
    def build(f, levels, agl, dist, plat, plon, smp):
        kw = {"ground_samples": smp, "follow": follow} if smp is not None else {}
        return build_profile(f, levels, dist, plat, plon, agl, air_version=air_version, **kw)

    if source == "forecast" and ens is not None and ens.members:
        out = []
        for name, view in ens.members.items():
            profs = []
            for (dist, plat, plon), smp in zip(points, samples):
                f = forecast_fields(view, region, t, plat, plon)
                if f is None:
                    return None                          # beyond the GEFS run, or outside its grid
                profs.append(build(f, view.regions[region]["levels_mb"], 2.0, dist, plat, plon, smp))
            out.append({"member": name, "profiles": profs})
        for m in out:
            m["weight"] = round(1 / len(out), 6)
        return {"kind": "gefs", "cycle": ens.cycle_id, "members": out}
    if source == "climatology-gfs":
        g, mg = store.clim.get(("gfs", region)), store.clim.get(("gfs-moments", region))
        if g is None or mg is None:
            return None
        columns = []
        for (dist, plat, plon), smp in zip(points, samples):
            f = clim_fields_at(store, "gfs", region, t, plat, plon)
            mom = mg.fields_at(t, plat, plon, clim_min_samples(store, "gfs"))
            if f is None or mom is None:
                return None
            columns.append([(w, build(fm, g.levels_mb, g.near_surface_agl, dist, plat, plon, smp))
                            for w, fm in climatology.sigma_members(f, mom)])
        if len({len(c) for c in columns}) != 1 or len(columns[0]) < 2:
            return None
        return {"kind": "climatology", "members": [
            {"member": "mean" if k == 0 else f"mode{(k + 1) // 2}{'+' if k % 2 else '-'}",
             "weight": round(columns[0][k][0], 6), "profiles": [c[k][1] for c in columns]}
            for k in range(len(columns[0]))]}
    return None


SOURCES = ("forecast", "climatology-gfs", "climatology-ncep")


class Ground:
    """The real ground under the path's columns (api.follow_terrain): elevation samples from the horizon
    service's tiles within ground_radius_m of each point (climatology.real_ground averages them)."""

    def __init__(self, tiles: terrain.Tiles, follow: dict):
        self.tiles, self.follow = tiles, follow
        r = float(follow.get("ground_radius_m", 1000.0))
        k = np.linspace(-r, r, 5)
        dy, dx = np.meshgrid(k, k)
        keep = np.hypot(dx, dy) <= r * 1.0001
        self.dy, self.dx = dy[keep], dx[keep]

    def __call__(self, points: list[tuple[float, float]]) -> list[float]:
        lat = np.array([p[0] for p in points])[:, None] + self.dy[None, :] / 111195.0
        lon = np.array([p[1] for p in points])[:, None] + self.dx[None, :] / (111195.0 * np.cos(np.radians(lat)))
        h = self.tiles.heights(lat, lon)
        return [list(row) for row in h]


def path_profiles(store: Store, lat: float, lon: float, start, days: int, ground: Ground | None = None,
                  ensemble: bool = False, ens: EnsembleStore | None = None, typical: bool = False,
                  air_version: int = AIR_VERSION) -> dict:
    cfg = store.cfg
    region = store.region_for(lat, lon)
    if region is None:
        raise LookupError("location is outside the configured regions")
    follow = cfg["api"].get("follow_terrain") or {}
    if not follow.get("enabled"):
        ground = None
    max_km = float(follow.get("max_km", 150.0))

    def kw(g):
        return {"ground_samples": g, "follow": follow, "air_version": air_version}
    getters = {
        "forecast": lambda t, a, b, d, g: profile_at(store, region, t, a, b, d, **kw(g)),
        "climatology-gfs": lambda t, a, b, d, g: clim_profile_at(store, "gfs", region, t, a, b, d, **kw(g)),
        "climatology-ncep": lambda t, a, b, d, g: clim_profile_at(store, "ncep", region, t, a, b, d, **kw(g)),
    }
    events = []
    for k in range(days):
        d = start + timedelta(days=k)
        for ev in ("sunrise", "sunset"):
            se = sun_event(d, lat, lon, ev)
            if se is None:
                continue
            t, az = se
            points = [(dist, *destination(lat, lon, az, dist)) for dist in cfg["api"]["distances_km"]]
            near = [k for k, (d_, _, _) in enumerate(points) if d_ <= max_km]
            samples = [None] * len(points)
            if ground is not None and near:
                try:
                    for k, smp in zip(near, ground([points[k][1:] for k in near])):
                        samples[k] = smp
                except Exception as e:                # never fail the profiles over the terrain
                    log.warning("no ground heights for %.4f,%.4f (%s): columns left on the model's terrain", lat, lon, e)
            for src in SOURCES:
                if typical and src == "forecast":
                    continue
                profs = []
                for (dist, plat, plon), smp in zip(points, samples):
                    p = getters[src](t, plat, plon, dist, smp)
                    if p is None:
                        break                  # left the grid, the forecast window, or data too thin
                    profs.append(p)
                if profs:
                    e = {"date": d.isoformat(), "event": ev, "source": src,
                         "timeUtc": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "azimuthDeg": round(az, 2), "profiles": profs}
                    if ensemble:
                        n = len(profs)                 # the path as far as the main source reaches
                        en = ensemble_for(store, ens, src, region, t, points[:n], samples[:n], follow, air_version)
                        if en:
                            e["ensemble"] = en
                    events.append(e)
                    break
    used = {e["source"] for e in events}
    about = {"forecast": "NOAA GFS 0.25 deg via NOMADS"}
    if any(e.get("ensemble", {}).get("kind") == "gefs" for e in events):
        about["ensemble"] = f"NOAA GEFS 0.5 deg run {ens.cycle_id}, {len(ens.members)} members"
        used.add("ensemble")
    for src in ("gfs", "ncep"):
        g = store.clim.get((src, region))
        if g is not None:
            about[f"climatology-{src}"] = g.meta.get("source", src)
    return {"cycle": store.cycle_id, "location": {"lat": lat, "lon": lon},
            "sources": {k: v for k, v in about.items() if k in used}, "events": events}


def etag_tag(raw: bytes) -> str:
    return hashlib.sha1(raw).hexdigest()[:20]


class TTLCache:
    """At most `size` answers, each kept `ttl_s` seconds (least recently used dropped first). An expired one goes
    with the next put() or expire(), asked for again or not. Thread-safe."""

    def __init__(self, size: int = 256, ttl_s: float = 600.0):
        self.size, self.ttl_s = max(0, int(size)), float(ttl_s)
        self.items: OrderedDict = OrderedDict()
        self.lock = threading.Lock()

    def get(self, key):
        with self.lock:
            hit = self.items.get(key)
            if hit is None:
                return None
            if time.monotonic() - hit[0] > self.ttl_s:
                del self.items[key]
                return None
            self.items.move_to_end(key)
            return hit[1]

    def put(self, key, value) -> None:
        if not self.size:
            return
        self.expire()
        with self.lock:
            self.items[key] = (time.monotonic(), value)
            self.items.move_to_end(key)
            while len(self.items) > self.size:
                self.items.popitem(last=False)

    def expire(self) -> None:
        with self.lock:
            now = time.monotonic()
            for key in [k for k, (at, _) in self.items.items() if now - at > self.ttl_s]:
                del self.items[key]


class HorizonPending(Exception):
    """A horizon still being computed (in the background) when the request's wait ran out: about eta_s more
    seconds for `work` (what is left to fetch and build, and the spots to search)."""

    def __init__(self, eta_s: float, work: dict, what: str = "the horizon is still being computed (first request for this place)"):
        self.eta_s = max(1, round(eta_s))
        # ask again around when it should be done, but not much later than a minute: an estimate can be long
        self.retry_s = int(min(60, max(3, math.ceil(eta_s))))
        self.work = work
        super().__init__(f"{what}: about {self.eta_s} s more; ask again in {self.retry_s} s")


class TilePending(HorizonPending):
    """A map tile (/v1/terrain-tiles) still being made in the background (its 1" tiles downloaded or built, its fine
    chunks built) when the request's wait ran out: answered as a horizon is, 503 "computing" with etaS / retryAfterS."""

    def __init__(self, eta_s: float, work: dict):
        super().__init__(eta_s, work, "the terrain tile is still being made (its terrain is being fetched and built)")


class ServerBusy(HorizonPending):
    """A place's first horizon or map tile asked for while terrain.max_jobs others are queued or running: not
    queued. Answered as a pending one is (503 "computing", retryAfterS), so clients ask again as they already do."""

    def __init__(self, what: str):
        super().__init__(30, {}, f"the server is busy computing other places; {what} has not been started")


class LightPollutionPending(HorizonPending):
    """/v1/light-pollution whose World Atlas tile is still being downloaded (light_pollution.AtlasPending) when the
    request's wait (light_pollution.answer_within_s) ran out: answered as a horizon is, 503 "computing" with etaS /
    retryAfterS."""

    def __init__(self, eta_s: float, work: dict):
        super().__init__(eta_s, work, "the light-pollution atlas tile for this place is still being downloaded")


class HorizonTiming:
    """How long each part of a first horizon takes on this server, learned from the real ones (a moving
    average, kept in <data_dir>/horizon-timing.json across restarts): a 1" tile downloaded ("skadi"), a merged
    1" tile built ("tile"), a fine chunk built ("fine"), a base-level surface built from tiles already here ("base",
    for /v1/base; its default is the 5-10 s terrain_base.py measured), and the search itself ("compute": a scale on
    BASE_S + SPOT_S per spot, the measured costs of a point and of a vantage search on a modest VPS). The first
    measurement of each replaces its default (networks and CPUs differ by far more than the average's step)."""

    DEFAULTS = {"skadi": 15.0, "tile": 60.0, "fine": 6.0, "base": 10.0, "compute": 1.0}
    BASE_S, SPOT_S = 1.0, 0.9                     # SPOT_S: one vantage spot's full horizon (~0.85 s measured, 1" tiles)
    ALPHA = 0.3                                    # weight of the newest measurement

    def __init__(self, path: Path, layers_out: Path | None):
        self.path = path
        self.lock = threading.Lock()
        self.v = dict(self.DEFAULTS)
        if layers_out is not None:                 # merged tiles already built say how long one takes here
            secs = sorted(float(json.loads(f.read_text()).get("seconds", 0)) for f in layers_out.glob("*.json")
                          if f.name[:1] in "NS")
            secs = [x for x in secs if x > 0]
            if secs:
                self.v["tile"] = secs[len(secs) // 2]
        self.measured: set[str] = set()
        try:
            stored = {k: float(x) for k, x in json.loads(path.read_text()).items() if k in self.DEFAULTS}
            self.v.update(stored)
            self.measured |= set(stored)
        except (OSError, ValueError):
            pass
        self.local = threading.local()             # the job (if any) this thread is computing
        terrain.TIMING_LISTENERS.append(self.record)

    def record(self, kind: str, seconds: float) -> None:
        with self.lock:
            self.v[kind] = seconds if kind not in self.measured else (1 - self.ALPHA) * self.v[kind] + self.ALPHA * seconds
            self.measured.add(kind)
        job = getattr(self.local, "job", None)
        if job is not None:
            job["terrain_s"] += seconds

    def compute_s(self, spots: int) -> float:
        return self.v["compute"] * (self.BASE_S + self.SPOT_S * spots)

    def learn_compute(self, spots: int, seconds: float) -> None:
        with self.lock:
            scale = max(0.05, seconds) / (self.BASE_S + self.SPOT_S * spots)
            self.v["compute"] = scale if "compute" not in self.measured \
                else (1 - self.ALPHA) * self.v["compute"] + self.ALPHA * scale
            self.measured.add("compute")
            snapshot = {k: self.v[k] for k in self.measured}
        try:
            write_json_atomic(self.path, {k: round(x, 3) for k, x in snapshot.items()})
        except OSError as e:
            log.warning("could not save %s: %s", self.path, e)


def fine_box(p: dict, fine_km: float) -> tuple[float, float, float, float]:
    """(south, west, north, east) of the fine terrain, out to fine_km, that a horizon with these params reads."""
    km = fine_km + (0.0 if p["bbox"] else p["radius_km"])
    s, w, n, e = p["bbox"] or (p["lat"], p["lon"], p["lat"], p["lon"])
    dlat = km / 111.19
    dlon = km / (111.19 * max(0.05, math.cos(math.radians((s + n) / 2))))
    return s - dlat, w - dlon, n + dlat, e + dlon


def kept_answer(horizons: "Horizons", key: tuple) -> bytes | None:
    """An answer kept in horizons.extra_cache, now its most recently used."""
    with horizons.extra_lock:
        hit = horizons.extra_cache.get(key)
        if hit is not None:
            horizons.extra_cache.move_to_end(key)
        return hit


def keep_answer(horizons: "Horizons", key: tuple, out: bytes) -> None:
    """Keeps an answer, dropping the longest unused past EXTRA_CACHE_BYTES or 256 of them."""
    with horizons.extra_lock:
        horizons.extra_cache[key] = out
        held = sum(map(len, horizons.extra_cache.values()))
        while held > EXTRA_CACHE_BYTES or len(horizons.extra_cache) > 256:
            held -= len(horizons.extra_cache.popitem(last=False)[1])


def layer_tiles(p: dict):
    """The 1x1 degree tiles (lat_i, lon_i) within reach of a horizon with these params."""
    s, w, n, e = p["bbox"] or (p["lat"], p["lon"], p["lat"], p["lon"])
    km = p["max_km"] + (0.0 if p["bbox"] else p["radius_km"])
    dlat = km / 111.19
    dlon = km / (111.19 * max(0.05, math.cos(math.radians((s + n) / 2))))
    return dem_layers.tiles_in(s - dlat, w - dlon, n + dlat, e + dlon)


def horizon_key_params(params: dict) -> dict:
    """The boundary fingerprint already covers the rings. Keep them out of repeated key serialization."""
    return {k: v for k, v in params.items() if k != "polygons"}


# The algorithm (terrain.ALGO_VERSION) since which an official area's horizon is stored under its ID and outline, and
# the oldest one whose horizons may still be sent for a place being computed again (stale=1): 7 was the one before,
# with the same fields and the same eye height
AREA_KEY_ALGO = 8
OLDEST_STAND_IN_ALGO = 7


def key_params_of(params: dict, algo: int) -> dict:
    """horizon_key_params as the server wrote them at `algo`: before AREA_KEY_ALGO an area was only its box."""
    p = horizon_key_params(params)
    if algo >= AREA_KEY_ALGO or "area_id" not in p:
        return p
    s, w, n, e = box = [round(v, 5) for v in p["bbox"]]
    p = {k: v for k, v in p.items() if k not in ("area_id", "boundary", "borders")}
    return {**p, "bbox": box, "lat": round((s + n) / 2, 5), "lon": round((w + e) / 2, 5)}


class Horizons:
    """Terrain horizons, computed on demand and cached as gzip JSON files.

    A place's first horizon can take minutes (its elevation tiles are downloaded and built, and a whole area is
    searched): longer than a reverse proxy waits (nginx: 120 s). So each one is computed in the background,
    the request waits terrain.answer_within_s for it, and past that is answered 503 with "computing": true and
    a retryAfterS; asking again joins the same computation, and once it is done the answer is the stored file.

    The computation itself (tiles downloaded or built, fine chunks built, the search) runs in a pool of
    terrain.max_parallel worker processes (BuildPool), not in the API process: it is CPU-bound Python and numpy,
    and here it would hold the GIL from the threads answering other requests, slowing every reply (cached ones
    too) while a few places are computed at once, as right after a launch. Here a thread per computation only
    waits for its result. terrain.worker_processes = false computes in that thread instead (for tests that
    replace terrain.horizon_set). `worker`: the copy of this class inside a worker process (the terrain and
    the stored answers' names only).

    The pool also builds the fine chunks that /v1/terrain-version and the low-zoom map tiles read: their requests
    (or jobs) wait for it, and the building holds neither the GIL nor a request thread's turn at it.
    """

    pool: "BuildPool | None" = None                        # none in a worker process, or with worker_processes false

    def __init__(self, cfg: dict, worker: bool = False):
        t = cfg["terrain"]
        self.cfg = t
        data = Path(cfg["data_dir"])
        ua = f"zmanim-sky-server/0.1 ({cfg.get('contact') or 'no contact'})"
        # the terrain a horizon is computed from (server_terrain.py; make_horizon.py builds the same)
        self.st = st = ServerTerrain(cfg)
        folder, layered_dir = st.folder, st.layers_out
        self.dem, self.dem_sources, self.base = st.dem, st.dem_sources, st.base
        self.surface_sources, self.layers_out, self.base_store = st.surface_sources, st.layers_out, st.base_store
        self.tiles, self.fine = st.tiles, st.fine
        self.sea = st.sea and st.sea.signature
        self.dir = data / "horizons"
        self.dir.mkdir(parents=True, exist_ok=True)
        if not worker:
            log.info("%s", st.describe())
        self.tiles_folder = folder
        self.slots = threading.BoundedSemaphore(int(t["max_parallel"]))
        self.extra_cache: "OrderedDict[tuple, bytes]" = OrderedDict()   # with_extra's answers
        self.extra_lock = threading.Lock()
        if worker:
            return
        # the same terrain as web-map tiles; low zooms only from data already here (no downloads / builds)
        local = terrain.Tiles(folder, None, max_in_memory=4, user_agent=ua, layered_dir=layered_dir)
        local.fine = self.tiles.fine
        self.map_tiles = terrain_tiles.TerrainTiles(
            self.tiles, local, data / "terrain-tiles",
            f"{self.dem or 'srtm'}-{self.fine['sig'] if self.fine else 'nofine'}", layered_dir if self.dem else None)
        # heights at points (/v1/elevation), also only from data already here: a tile per degree the light's path crosses
        self.point_tiles = terrain.Tiles(folder, None, user_agent=ua, layered_dir=layered_dir)
        self.geoid_sources = elevation.geoid_sources(dem_layers.enabled_sources(t.get("layers")))
        # and in Cesium's own format (quantized-mesh) for the 3D view; its fine data only where it is on disk
        own = terrain.Tiles(folder, None, max_in_memory=4, user_agent=ua, layered_dir=layered_dir)
        self.cesium = cesium_terrain.CesiumTerrain(
            self.tiles, own, data / "cesium-terrain", data / "aws-terrarium",
            f"{self.dem or 'srtm'}-{self.fine['sig'] if self.fine else 'nofine'}", ua)
        self.answer_within_s = float(t.get("answer_within_s", 45.0))
        # a map tile that has to fetch or build terrain: how long its request waits before answering 503 "computing"
        # (shorter than a horizon's: the app reads tiles with a 20 s timeout, and stands AWS in meanwhile)
        self.tile_answer_within_s = float(t.get("tile_answer_within_s", 8.0))
        # Limits on what requests alone can make the server do (see _admit and _wait)
        threads = int(cfg.get("api", {}).get("max_threads", 64))
        waiting = t.get("max_waiting")
        self.waiters = threading.BoundedSemaphore(max(1, int(waiting) if waiting is not None else threads // 2))
        self.max_jobs = max(1, int(t.get("max_jobs", 100)))
        self.disk = DiskFloor(data, t.get("min_free_gb", 2.0))
        self.cesium.disk_low = self.cesium.aws.disk_low = self.disk.low
        for tl in (self.tiles, local, own, self.point_tiles):          # no unpacked .npy copies past the floor either
            tl.disk_low = self.disk.low
        self.timing = HorizonTiming(data / "horizon-timing.json", layered_dir if self.dem else None)
        self.jobs: dict[str, dict] = {}          # key -> the computation under way (or just failed)
        self.jobs_lock = threading.Lock()
        self.pool = BuildPool(
            cfg, int(t["max_parallel"]), self._event, idle_s=float(t.get("worker_idle_s") or 0),
            on_retired=trim_memory) if t.get("worker_processes", True) else None
        self.live: dict[int, dict] = {}          # BuildPool task -> its job, for the workers' progress events

    def params(self, q: dict, max_bbox_km: float | None = None) -> dict:
        t = self.cfg

        def get(k, d):
            if k not in q or q[k][0] == "":
                return d
            v = float(q[k][0])
            if not math.isfinite(v):                # nan passes min() / max() and would be stored in the answer
                raise ValueError(f"{k} must be a finite number")
            return v

        bbox = None
        if "bbox" in q:
            bbox = (q.area["bbox"] if isinstance(q, AreaQuery) else
                    [round(float(v), 5) for v in q["bbox"][0].split(",")])
            if len(bbox) != 4 or not (bbox[0] < bbox[2] and bbox[1] < bbox[3]):
                raise ValueError("bbox must be south,west,north,east")
            ky = 111.19                                  # km per degree
            kx = ky * math.cos(math.radians((bbox[0] + bbox[2]) / 2))
            half_diag = math.hypot((bbox[2] - bbox[0]) * ky, (bbox[3] - bbox[1]) * kx) / 2
            cap = float(max_bbox_km if max_bbox_km is not None else t["max_radius_km"])
            if half_diag > cap:
                raise ValueError(f"bbox too large: {half_diag:.1f} km from centre to corner, "
                                 f"max {cap:g} (terrain.max_radius_km)")
        lat, lon = get("lat", None), get("lon", None)
        if bbox and lat is None and lon is None:
            lat, lon = (bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2
        if lat is None or lon is None or not (-60 <= lat <= 60 and -180 <= lon <= 180):
            raise ValueError("lat/lon (or bbox) missing or outside SRTM coverage (60S..60N)")
        near = (float(t["day_walk_km"]) if q.get("min_km", [""])[0] == "day" else      # terrain.day_walk_km, by name
                get("min_km", float(t["min_km"])))
        p = {"lat": round(lat, 5), "lon": round(lon, 5), "bbox": bbox,
             "radius_km": round(min(max(get("radius_km", 0.0), 0.0), float(t["max_radius_km"])), 3),
             "grid_m": round(max(get("grid_m", 100.0), float(t["min_grid_m"])), 1),
             "eye": round(min(max(get("eye", float(t["eye_m"])), 0.0), 500.0), 2),
             "height": None if get("height", None) is None else round(get("height", None), 1),
             "min_km": round(min(max(near, 0.03), MAX_MIN_KM), 3),
             "max_km": float(t["max_km"])}
        if isinstance(q, AreaQuery):
            p["area_id"] = q.area["id"]
            if q.borders:
                p["polygons"] = q.area["polygons"]
                geometry = json.dumps([q.area["id"], bbox, p["polygons"]], separators=(",", ":"))
                p["boundary"] = hashlib.sha256(geometry.encode()).hexdigest()
            else:
                p["borders"] = False       # only when lifted, so the default's cache keys stay as they are
        if p["radius_km"] > 0 or bbox:
            p["height"] = None                 # each vantage point stands on its own ground
        else:
            p["grid_m"] = None
        if q.get("moon", [""])[0] in ("1", "true"):
            # added only when asked, so sun-only requests keep their cache keys (and cached files)
            p["moon"] = True
            p["moon_percentile"] = round(min(max(float(t.get("moon_percentile", 90.0)), 0.0), 100.0), 1)
        return p

    def get(self, q: dict, extra: dict | None = None, max_bbox_km: float | None = None) -> bytes:
        """gzip-compressed JSON; extra (e.g. the area) is added to the result, not to the cache key"""
        return self.get_ex(q, extra, max_bbox_km)[0]

    def get_ex(self, q: dict, extra: dict | None = None, max_bbox_km: float | None = None) -> tuple[bytes, bool]:
        """(get()'s answer, partial): partial when a fine-terrain chunk it needed could not be built, so the
        answer is not kept and the next request (after a while) builds it again: not for caches to keep long. So is
        an outdated one."""
        ask = horizon_pack.Ask.of(q)
        # stale=1: an earlier algorithm's horizon now, marked "outdated", rather than "computing"
        old = self.stored(self.params(q, max_bbox_km))[1] if q.get("stale", [""])[0] in ("1", "true") else None
        try:
            body, partial = self.compute_ex(q, max_bbox_km, 0.0 if old else None)
        except (HorizonPending, RuntimeError, OSError):   # not ready, the server busy or its disk full, or it failed
            if old is None:
                raise
            body, partial, extra = old.read_bytes(), True, {**(extra or {}), "outdated": True}
        if ask:
            return self.packed(body, ask, extra or {}), partial
        if extra:
            body = self.with_extra(body, extra)
        return body, partial

    def packed(self, body: bytes, ask: "horizon_pack.Ask", extra: dict) -> bytes:
        """The stored answer in horizon_pack's form with `extra`'s fields, made once and kept in memory as with_extra's;
        one that form can't hold exactly is sent as it is."""
        key = (hashlib.sha1(body).digest(), repr(ask) + json.dumps(extra, separators=(",", ":")))
        out = kept_answer(self, key)
        if out is not None:
            return out
        with PACKING:
            out = kept_answer(self, key)                   # made while this one waited
            if out is not None:
                return out
            raw = gzip.decompress(body)
            try:
                res = horizon_pack.pack(json.loads(raw), ask, horizon_pack.content_id(raw))
            except horizon_pack.NotExact as e:
                log.warning("a horizon sent unpacked: %s", e)
                return self.with_extra(body, extra) if extra else body
            out = gzip.compress(json.dumps({**res, **extra}, separators=(",", ":")).encode(), GZIP_LEVEL, mtime=0)
            keep_answer(self, key, out)
        return out

    def with_extra(self, body: bytes, extra: dict) -> bytes:
        """The stored answer with `extra`'s fields added (the area), made once per answer and area and kept in
        memory: an area's answer is asked for over and over, and unzipping, parsing and zipping a vantage set
        (up to several MB) each time was most of the cost of serving it. The JSON is spliced rather than parsed (the
        stored answer is an object written with these separators and has none of extra's keys), so the bytes
        are those json.dumps({**res, **extra}) gave; gzip's timestamp is 0, so the same answer is the same bytes."""
        tail = json.dumps(extra, separators=(",", ":"))
        key = (hashlib.sha1(body).digest(), tail)
        hit = kept_answer(self, key)
        if hit is not None:
            return hit
        raw = gzip.decompress(body).rstrip()
        if not (raw.endswith(b"}") and tail.startswith("{")):
            raise ValueError("a stored horizon is not a JSON object")
        sep = b"" if raw == b"{}" or tail == "{}" else b","
        out = gzip.compress(raw[:-1] + sep + tail[1:].encode(), GZIP_LEVEL, mtime=0)
        keep_answer(self, key, out)
        return out

    def fine_version(self, p: dict) -> str | None:
        """The fine terrain's part in a horizon with these params (FineTiles.version over the vantage points
        and max_km around them): None where it has no data, so places outside its sources keep their
        horizons (and cache keys) when it is turned on."""
        if not self.fine:
            return None
        box = fine_box(p, self.fine["km"])
        if getattr(self, "pool", None) is not None and self.tiles.fine.missing(*box):
            return self.pool.fine_version(box)             # chunks to build: in a worker process
        return self.tiles.fine.version(*box)

    def fine_version_soon(self, p: dict) -> str | None:
        """fine_version() for a request: chunks still to be built are built in the background, and the request
        waits tile_answer_within_s for them, then raises HorizonPending (503 "computing"). The workers may be
        busy with searches for a long time, and requests that waited for them without limit would take every
        request thread, so that nothing at all got answered."""
        if not self.fine or self.pool is None:
            return self.fine_version(p)
        box = fine_box(p, self.fine["km"])
        missing = self.tiles.fine.missing(*box)
        if not missing:
            return self.tiles.fine.version(*box)
        jkey = "fine:" + json.dumps(box)
        now = time.monotonic()
        with self.jobs_lock:
            job = self.jobs.get(jkey)
            if job is not None and job["done"].is_set() and now - job["finished"] > 300:
                job = None                         # an old failure: try again
            if job is None:
                self._admit("this place's terrain version", now)
                job = {"done": threading.Event(), "version": None, "error": None, "finished": 0.0, "started": now}
                self.jobs[jkey] = job
                threading.Thread(target=self._run_fine, args=(jkey, job, box), name=jkey, daemon=True).start()
        if not self._wait(job, self.tile_answer_within_s):
            raise HorizonPending(missing * self.timing.v["fine"], {"fineChunks": missing},
                                 "the fine terrain here is still being built (first request for this place)")
        if job["error"] is not None:
            with self.jobs_lock:
                if self.jobs.get(jkey) is job:
                    del self.jobs[jkey]            # reported once; the next request tries again
            raise job["error"]
        return job["version"]

    def _run_fine(self, jkey: str, job: dict, box: tuple[float, float, float, float]) -> None:
        """The fine chunks in `box` built by a worker, in their own thread; the version (or error) goes to
        `job`, which is dropped once it succeeds (later requests find the chunks on disk)."""
        try:
            job["version"] = self.pool.fine_version(box)
        except Exception as e:                     # handed to the request that waits for it
            if not isinstance(e, (KeyError, ValueError, LookupError, RuntimeError, FileNotFoundError)):
                log.exception("terrain version %s failed", jkey)
            job["error"] = e
        job["finished"] = time.monotonic()
        job["done"].set()
        if job["error"] is None:
            with self.jobs_lock:
                if self.jobs.get(jkey) is job:
                    del self.jobs[jkey]

    def layers_version(self, p: dict) -> str | None:
        """The bare-earth layers' part in a horizon with these params: their signature, plus the revisions of
        the merged tiles within its reach that were rebuilt with different heights (dem_layers.py build
        --force, e.g. after adding a region's FABDEM files), so such a rebuild renews those horizons only."""
        if not self.dem:
            return None
        revs = {f"{i},{j}": r for i, j in layer_tiles(p)
                if (r := dem_layers.horizon_revision(self.layers_out, i, j))}
        if not revs:
            return self.dem
        return f"{self.dem}.{hashlib.sha1(json.dumps(revs, sort_keys=True).encode()).hexdigest()[:8]}"

    def _components(self, p: dict) -> dict:
        """Keep the disk key, terrain-version and result metadata in sync."""
        versions = {}
        if p["bbox"] or p["radius_km"]:
            if terrain.AREA_VERSION != 1:
                versions["areaAlgo"] = terrain.AREA_VERSION
            # Historical default. A different grid budget can change solar winners.
            if int(self.cfg["max_candidates"]) != 1200:
                versions["maxCandidates"] = int(self.cfg["max_candidates"])
        if p.get("moon") and terrain.MOON_VERSION != 1:
            versions["moonAlgo"] = terrain.MOON_VERSION
        return versions

    def terrain_version(self, q: dict, max_bbox_km: float | None = None) -> dict:
        """/v1/terrain-version: what a horizon with this query would be made from, without computing it.
        A stored horizon whose terrain.fine.version, terrain.layers or terrain.algo (absent: 1) differs is out
        of date. "datum": the vertical datum the layered terrain's heights are in."""
        p = self.params(q, max_bbox_km)
        return {"fine": self.fine_version_soon(p), "layers": self.layers_version(p), "algo": terrain.ALGO_VERSION,
                "base": terrain_base.signature(self.base), **self._components(p),
                **({"boundary": p["boundary"]} if "boundary" in p else {}),
                **({"datum": "EGM2008"} if self.dem else {}),      # the merged tiles' vertical datum
                **({"sea": self.sea} if self.sea else {})}         # heights count from this measured sea level

    def base_revs(self, tiles) -> str:
        return self.st.base_revs(tiles)

    def base_params(self, q: dict) -> dict:
        """/v1/base's query: lat, lon and height, the eye's height above sea level the site computes with. The
        height has no default: the eye is the site's to give, so no assumed height above the ground enters."""
        def num(k):
            if k not in q or q[k][0] == "":
                raise ValueError(f"{k} is required")
            v = float(q[k][0])
            if not math.isfinite(v):
                raise ValueError(f"{k} must be a finite number")
            return v
        lat, lon, height = num("lat"), num("lon"), num("height")
        if not (-60 <= lat <= 60 and -180 <= lon <= 180):
            raise ValueError("lat/lon outside SRTM coverage (60S..60N)")
        return {"lat": round(lat, 5), "lon": round(lon, 5), "height": round(height, 2), "bbox": None,
                "radius_km": 0.0, "max_km": float(self.cfg["max_km"])}

    def base_point(self, q: dict) -> bytes:
        """/v1/base's answer (terrain.base_point), gzip-compressed JSON. Once the place's base surface is built
        (in memory or on disk) it is computed at once; the first time, the surface is built in the background
        (its tiles fetched or built as a horizon's are) and the request is answered 503 "computing" like a first
        horizon, after waiting answer_within_s for it."""
        p = self.base_params(q)
        s = self.base
        ov = terrain_base.override_for(s, p["lat"], p["lon"])
        width = (ov or {}).get("width_km")
        key = self.dem or ""
        ready = (not s.get("enabled", True) or (ov or {}).get("none")
                 or terrain_base.surface_ready(p["lat"], p["lon"], s, width, key, self.base_store))
        if not ready:
            jkey = "base:" + json.dumps([a for a, _ in terrain_base.anchors_for(p["lat"], p["lon"])] + [width])
            now = time.monotonic()
            with self.jobs_lock:
                job = self.jobs.get(jkey)
                if job is not None and job["done"].is_set() and now - job["finished"] > 300:
                    job = None
                if job is None:
                    self._admit("this place's base level", now)
                    job = {"done": threading.Event(), "error": None, "finished": 0.0, "started": now}
                    self.jobs[jkey] = job
                    threading.Thread(target=self._build_surface, args=(jkey, job, p, width), name=f"base-{jkey}",
                                     daemon=True).start()
            if not self._wait(job, self.answer_within_s):
                w = self.work(p)
                v = self.timing.v
                raise HorizonPending(w["tiles"] * v[w["tileKind"]] + v["base"], {**w, "spots": 0},
                                     "the base level's land is still being built (first request for this place)")
            if job["error"] is not None:
                with self.jobs_lock:
                    if self.jobs.get(jkey) is job:
                        del self.jobs[jkey]
                raise job["error"]
        res = terrain.base_point(self.tiles, p["lat"], p["lon"], height=p["height"], base=self.st.base_arg())
        layers_v = self.layers_version(p)
        res["terrain"] = {"base": terrain_base.signature(s), **({"layers": layers_v, "sources": self.dem_sources}
                                                                if layers_v else {})}
        return gzip.compress(json.dumps(res, separators=(",", ":")).encode(), GZIP_LEVEL, mtime=0)

    def _build_surface(self, jkey: str, job: dict, p: dict, width) -> None:
        """Builds (and stores) the base surface /v1/base reads, in its own thread; its time is learned as "base"."""
        try:
            with self.slots:
                t0 = time.monotonic()
                own = {"terrain_s": 0.0}            # the tiles fetched or built meanwhile record their own time
                self.timing.local.job = own
                try:
                    terrain_base.surface_for(self.tiles, p["lat"], p["lon"], self.base, width, self.non_bare,
                                             self.dem or "", self.base_store, self.base_revs)
                finally:
                    self.timing.local.job = None
                self.timing.record("base", max(0.0, time.monotonic() - t0 - own["terrain_s"]))
        except Exception as e:                     # handed to the request that waits for it
            if not isinstance(e, (KeyError, ValueError, LookupError, RuntimeError, FileNotFoundError, OSError)):
                log.exception("base surface %s failed", jkey)
            job["error"] = e
        job["finished"] = time.monotonic()
        job["done"].set()
        if job["error"] is None:
            with self.jobs_lock:
                if self.jobs.get(jkey) is job:
                    del self.jobs[jkey]

    def non_bare(self, lat_i: int, lon_i: int) -> float | None:
        return self.st.non_bare(lat_i, lon_i)

    def _reach(self, p: dict, km: float) -> tuple[float, float, float, float]:
        """south, west, north, east of the vantage points plus km around them"""
        s, w, n, e = p["bbox"] or (p["lat"], p["lon"], p["lat"], p["lon"])
        km = km + (0.0 if p["bbox"] else p["radius_km"])
        dlat = km / 111.19
        dlon = km / (111.19 * max(0.05, math.cos(math.radians((s + n) / 2))))
        return s - dlat, w - dlon, n + dlat, e + dlon

    def work(self, p: dict) -> dict:
        """What a horizon with these params still needs before and while it is computed: 1" tiles to download
        or build, fine chunks to build (file names only: nothing is fetched), and the spots to search. The tiles
        are the ones its rays cross: the year's sunrise and sunset directions (and the Moon's, with moon=1) out to
        max_km from the spots' extremes, not the whole box around them (~9 tiles rather than ~15)."""
        builds = self.dem and self.tiles.layered_dir is not None and self.tiles.builder is not None
        ends = terrain.area_ends(p["lat"], p["lon"], p["radius_km"], p["bbox"])
        lat0, lon0 = ends[0]
        crossed = terrain.horizon_tiles(ends, p["max_km"], moon=bool(p.get("moon")))
        tiles = 0
        for i, j in crossed:
            name = terrain.tile_name(i, j)
            if builds and any((self.layers_out / f"{name}{x}").exists() for x in (".npy", ".sea", ".plain")):
                continue
            if not builds and any((self.tiles_folder / f"{name}{x}").exists() for x in (".hgt", ".hgt.gz", ".sea")):
                continue
            tiles += 1
        fine = self.tiles.fine.missing(*self._reach(p, self.fine["km"])) if self.fine else 0
        # an area's vantage spots, each traced in full: every spot of its grid (max_candidates at most) and its
        # peaks, one per mosaic square at most (terrain.vantage_search); the moon's horizon reuses the grid
        spots = 1
        if p["bbox"] or p["radius_km"] > 0:
            spots = min(int(self.cfg["max_candidates"]), len(terrain.candidate_grid(
                lat0, lon0, radius_km=p["radius_km"], bbox=p["bbox"], grid_m=p["grid_m"] or 100.0)))
            spots += terrain.mosaic_squares(lat0, lon0, radius_km=p["radius_km"], bbox=p["bbox"])
        return {"tileKind": "tile" if builds else "skadi", "tiles": tiles, "fineChunks": fine, "spots": spots}

    def _admit(self, what: str, now: float) -> None:
        """Called with jobs_lock held, before a new background job is started: drops old finished jobs (failures
        and partial answers nobody asked for again), then refuses the new one (ServerBusy; RuntimeError on a
        nearly full disk) rather than let requests alone queue unbounded work or fill the disk."""
        for k in [k for k, j in self.jobs.items() if j["done"].is_set() and now - j["finished"] > 300]:
            del self.jobs[k]
        if self.disk.low():
            raise RuntimeError("the server's disk is nearly full: no new terrain is fetched or built for now "
                               "(terrain.min_free_gb)")
        if sum(1 for j in self.jobs.values() if not j["done"].is_set()) >= self.max_jobs:
            raise ServerBusy(what)

    def _wait(self, job: dict, seconds: float) -> bool:
        """Waits up to `seconds` for `job`; False if it is not done. At most terrain.max_waiting requests wait at
        once: past that a request is told "computing" at once, so the waiting ones never hold every thread."""
        if job["done"].is_set():
            return True
        if not self.waiters.acquire(blocking=False):
            return False
        try:
            return job["done"].wait(seconds)
        finally:
            self.waiters.release()

    def tile_work(self, z: int, x: int, y: int) -> dict:
        """What map tile z/x/y still needs before it can be made (file names only: nothing is fetched): the 1" tiles
        under it to download or build, and its fine chunks to build. Below terrain_tiles.DOWNLOAD_ZOOM a tile is made
        only from the 1" data already here, so it needs at most fine chunks (_low_zoom_fine)."""
        builds = bool(self.dem and self.tiles.layered_dir is not None and self.tiles.builder is not None)
        if z < terrain_tiles.DOWNLOAD_ZOOM:
            return {"tileKind": "tile" if builds else "skadi", "tiles": 0, "fineChunks": self._low_zoom_fine(z, x, y)}
        s, w, n, e = terrain_tiles.bounds(z, x, y)
        tiles = 0
        for i in range(math.floor(s), math.ceil(n)):
            for j in range(math.floor(w), math.ceil(e)):
                name = terrain.tile_name(i, j)
                if builds and any((self.layers_out / f"{name}{x_}").exists() for x_ in (".npy", ".sea", ".plain")):
                    continue
                if not builds and any((self.tiles_folder / f"{name}{x_}").exists() for x_ in (".hgt", ".hgt.gz", ".sea")):
                    continue
                tiles += 1
        fine = self.tiles.fine.missing(s, w, n, e) if self.fine and getattr(self.tiles, "fine", None) is not None else 0
        return {"tileKind": "tile" if builds else "skadi", "tiles": tiles, "fineChunks": fine}

    def _low_zoom_fine(self, z: int, x: int, y: int) -> int:
        """How many fine chunks making this low-zoom map tile would build, for them to be built by a worker. 0 when
        it needs none, and when it is answered at once without them: stored, not a tile served here, or its 1" data
        is not all here (NotYet)."""
        mt = self.map_tiles
        if self.pool is None or not self.fine or not (terrain_tiles.MIN_ZOOM <= z < terrain_tiles.DOWNLOAD_ZOOM
                                                       and 0 <= x < 2 ** z and 0 <= y < 2 ** z):
            return 0
        s, w, n, e = terrain_tiles.bounds(z, x, y)
        if s < -60.0 or n > 60.0:
            return 0
        rev = mt.revisions(z, x, y)
        if mt.path(z, x, y, rev).exists() or (not rev and (mt.old_dir / str(z) / str(x) / f"{y}.png").exists()):
            return 0
        layered = mt.local.layered_dir
        for i in range(math.floor(s), math.ceil(n)):
            for j in range(math.floor(w), math.ceil(e)):
                name = terrain.tile_name(i, j)
                if not (layered is not None and (layered / f"{name}.npy").exists()) and not any(
                        (self.tiles_folder / f"{name}{x_}").exists() for x_ in (".hgt", ".hgt.gz", ".sea")):
                    return 0
        return self.tiles.fine.missing(s, w, n, e)

    def tile_eta(self, z: int, x: int, y: int, job: dict | None) -> tuple[float, dict]:
        """Seconds map tile z/x/y should still take, and the work behind the estimate: what is left at the learned
        cost of each (HorizonTiming), less the time the job has spent on the part it began with."""
        w = self.tile_work(z, x, y)
        v = self.timing.v
        left = w["tiles"] * v[w["tileKind"]] + w["fineChunks"] * v["fine"]
        if job is None:
            return max(1.0, left), w
        elapsed = time.monotonic() - job["started"]
        # never "done" while it still runs: past the estimate, a share of what is left (or of the time taken so far)
        return max(1.0, min(left, job["est0"] - elapsed), 0.15 * left, 0.25 * elapsed if not left else 0.0), w

    def map_tile(self, z: int, x: int, y: int) -> tuple[bytes, bool]:
        """/v1/terrain-tiles' answer (terrain_tiles.TerrainTiles.get_ex). A tile whose terrain must still be fetched or
        built is made in the background, as a first horizon is: the request waits tile_answer_within_s for it, and past
        that raises TilePending (503 "computing", etaS, retryAfterS); asking again joins the same job."""
        terrain_tiles.check(z, x, y)               # before any arithmetic on z (tile_work: 2 ** z)
        mt = self.map_tiles
        w = self.tile_work(z, x, y)
        if not (w["tiles"] or w["fineChunks"]):
            return mt.get_ex(z, x, y)              # stored, or made from data already here: at once
        jkey = f"tile-{z}/{x}/{y}"
        now = time.monotonic()
        with self.jobs_lock:
            job = self.jobs.get(jkey)
            if job is not None and job["done"].is_set() and now - job["finished"] > 300:
                job = None                         # an old failure: try again
            if job is None:
                self._admit("this terrain tile", now)
                v = self.timing.v
                job = {"done": threading.Event(), "body": None, "partial": False, "error": None, "finished": 0.0,
                       "started": now, "est0": w["tiles"] * v[w["tileKind"]] + w["fineChunks"] * v["fine"]}
                self.jobs[jkey] = job
                threading.Thread(target=self._run_tile, args=(jkey, job, z, x, y), name=jkey, daemon=True).start()
        if not self._wait(job, self.tile_answer_within_s):
            raise TilePending(*self.tile_eta(z, x, y, job))
        if job["error"] is not None:
            with self.jobs_lock:
                if self.jobs.get(jkey) is job:
                    del self.jobs[jkey]            # reported once; the next request tries again
            raise job["error"]
        return job["body"], not job["partial"]

    def _run_tile(self, jkey: str, job: dict, z: int, x: int, y: int) -> None:
        """One map tile made in its own thread; its PNG (or error) goes to `job`. A final tile is kept on disk by
        get_ex, so the job is dropped then (later requests read the file)."""
        final = False
        try:
            if self._low_zoom_fine(z, x, y):       # built by a worker; the tile is then made from them here
                self.pool.fine_version(terrain_tiles.bounds(z, x, y))
            job["body"], final = self.map_tiles.get_ex(z, x, y)
            job["partial"] = not final
        except Exception as e:                     # handed to the request that waits for it
            if not isinstance(e, (KeyError, ValueError, LookupError, RuntimeError, FileNotFoundError)):
                log.exception("terrain tile %s failed", jkey)
            job["error"] = e
        job["finished"] = time.monotonic()
        job["done"].set()
        if job["error"] is None and final:
            with self.jobs_lock:
                if self.jobs.get(jkey) is job:
                    del self.jobs[jkey]

    def eta(self, p: dict, job: dict | None) -> tuple[float, dict]:
        """Seconds a horizon with these params should still take, and the work behind the estimate."""
        w = self.work(p)
        v = self.timing.v
        terrain_s = w["tiles"] * v[w["tileKind"]] + w["fineChunks"] * v["fine"]
        compute = self.timing.compute_s(w["spots"])
        if job is not None and job.get("search_from") is not None and not w["tiles"] and not w["fineChunks"]:
            done = time.monotonic() - job["search_from"] - (job["terrain_s"] - job["search_terrain_s"])
            # never "done" while it still runs: past the estimate, about a quarter of the time it has taken so far
            compute = max(compute - done, 0.15 * compute, 0.25 * done)
        return terrain_s + compute, w

    def _prepare(self, p: dict):
        """The stored answer's file and what it is made from. Builds the fine chunks it reads (fine_version)."""
        fine_v = self.fine_version(p)
        partial = bool(fine_v and fine_v.endswith("-partial"))
        # the terrain source list and the horizon algorithm's version are part of the key, so changing either
        # recomputes (neither changes the key while unset / at version 1, so old caches stay valid); the fine
        # terrain only where it has data
        layers_v = self.layers_version(p)
        return self._file(p, layers_v, fine_v, terrain.ALGO_VERSION), layers_v, fine_v, partial

    def _file(self, p: dict, layers_v: str | None, fine_v: str | None, algo: int) -> Path:
        """Where the horizon with these params is stored, as computed by the algorithm's version `algo`."""
        key_src = key_params_of(p, algo)
        key_src.update(self._components(p))
        if layers_v:
            key_src["dem"] = layers_v
        if fine_v:
            key_src["fine"] = self.fine
        if algo != 1:
            key_src["algo"] = algo
        key_src["base"] = terrain_base.signature(self.base)
        if self.sea:
            key_src["sea"] = self.sea
        key = hashlib.sha1(json.dumps(key_src, sort_keys=True).encode()).hexdigest()[:20]
        return self.dir / f"{key}.json.gz"

    def stored(self, p: dict) -> tuple[Path | None, Path | None]:
        """(the stored horizon with these params, None when there is none; else the one an earlier algorithm made from
        the same terrain, if it is still here). Only looks: nothing is built."""
        if self.fine and self.tiles.fine.missing(*self._reach(p, self.fine["km"])):
            return None, None                      # never computed with this terrain
        f, layers_v, fine_v, partial = self._prepare(p)
        if partial:
            return None, None
        if f.exists():
            return f, None
        older = (self._file(p, layers_v, fine_v, a)
                 for a in range(terrain.ALGO_VERSION - 1, OLDEST_STAND_IN_ALGO - 1, -1))
        return None, next((o for o in older if o.exists()), None)

    def compute(self, q: dict, max_bbox_km: float | None = None) -> bytes:
        return self.compute_ex(q, max_bbox_km)[0]

    def compute_ex(self, q: dict, max_bbox_km: float | None = None, wait_s: float | None = None) -> tuple[bytes, bool]:
        """(the answer, partial); HorizonPending when it isn't ready in wait_s (default terrain.answer_within_s)."""
        p = self.params(q, max_bbox_km)
        # a place seen before (its fine chunks on disk): the stored answer, at once
        if not (self.fine and self.tiles.fine.missing(*self._reach(p, self.fine["km"]))):
            f, _, _, partial = self._prepare(p)
            if f.exists() and not partial:
                return f.read_bytes(), False
        jkey = hashlib.sha1(json.dumps(horizon_key_params(p), sort_keys=True).encode()).hexdigest()[:20]
        now = time.monotonic()
        with self.jobs_lock:
            job = self.jobs.get(jkey)
            if job is not None and job["done"].is_set() and now - job["finished"] > 300:
                job = None                         # an old failure or partial answer: try again
            if job is None:
                self._admit("this place's horizon", now)
                job = {"done": threading.Event(), "body": None, "partial": False, "error": None, "finished": 0.0,
                       "started": now, "terrain_s": 0.0, "search_from": None, "search_terrain_s": 0.0}
                self.jobs[jkey] = job
                threading.Thread(target=self._run, args=(jkey, job, p), name=f"horizon-{jkey}", daemon=True).start()
        if not self._wait(job, self.answer_within_s if wait_s is None else wait_s):
            raise HorizonPending(*self.eta(p, job))
        if job["error"] is not None:
            with self.jobs_lock:
                if self.jobs.get(jkey) is job:
                    del self.jobs[jkey]            # reported once; the next request tries again
            raise job["error"]
        return job["body"], job["partial"]

    def _run(self, jkey: str, job: dict, p: dict) -> None:
        """One horizon computation, in its own thread (see the class doc); its result goes to `job`."""
        partial = False
        try:
            spots = self.work(p)["spots"]
            if self.pool is not None:
                task = self.pool.next_task()
                self.live[task] = job
                try:
                    body, partial, compute_s = self.pool.run(task, p)
                finally:
                    self.live.pop(task, None)
            else:
                self.timing.local.job = job
                try:
                    body, partial, compute_s = self._produce(p, job)
                finally:
                    self.timing.local.job = None
            job["body"], job["partial"] = body, partial
            if compute_s is not None:            # not when another request's job stored it meanwhile
                self.timing.learn_compute(spots, compute_s)
        except Exception as e:                     # handed to the request that waits for it
            if not isinstance(e, (KeyError, ValueError, LookupError, RuntimeError, FileNotFoundError)):
                log.exception("horizon %s failed", jkey)
            job["error"] = e
        job["finished"] = time.monotonic()
        job["done"].set()
        if job["error"] is None and not partial:
            with self.jobs_lock:                   # kept on disk: later requests read the file
                if self.jobs.get(jkey) is job:
                    del self.jobs[jkey]

    def _event(self, task: int, kind: str, seconds: float = 0.0) -> None:
        """A worker's progress (BuildPool), in the API process: each timing it measured, and the start of the
        search proper (for etaS)."""
        job = self.live.get(task)
        if kind == "search":
            if job is not None:
                job["search_from"], job["search_terrain_s"] = time.monotonic(), job["terrain_s"]
            return
        self.timing.record(kind, seconds)
        if job is not None:
            job["terrain_s"] += seconds

    def _produce(self, p: dict, job: dict) -> tuple[bytes, bool, float | None]:
        """(the answer, partial, the search's own seconds: None when it read a stored answer), in the thread
        or worker process that computes it. `job` counts the terrain time spent meanwhile (terrain_s) and gets
        search_from when the search starts (calling job["on_search"], if any, then)."""
        f, layers_v, fine_v, partial = self._prepare(p)
        if f.exists() and not partial:
            return f.read_bytes(), False, None
        body, partial = self._build(p, f, layers_v, fine_v, partial, job)
        if job["search_from"] is None:
            return body, partial, None
        # the search's own time: from its start (after any wait for a slot), less the terrain fetched and
        # built during it
        return body, partial, time.monotonic() - job["search_from"] - (job["terrain_s"] - job["search_terrain_s"])

    def _solar_for_moon(self, p, layers_v, fine_v):
        """Use only a complete current file. The terrain envelope is the same for both requests."""
        if not p.get("moon") or not (p["bbox"] or p["radius_km"]):
            return None
        sun = {k: v for k, v in p.items() if k not in ("moon", "moon_percentile")}
        path = self._file(sun, layers_v, fine_v, terrain.ALGO_VERSION)
        try:
            result = json.loads(gzip.decompress(path.read_bytes()))
            if (isinstance(result, dict) and result.get("mode") == "vantage" and result.get("fullHorizons")
                    and result.get("points") and "seaTiles" in result):
                return result
        except (OSError, EOFError, ValueError):
            pass  # absent, concurrently replaced or unreadable
        return None

    def _build(self, p: dict, f: Path, layers_v, fine_v, partial: bool, job: dict) -> tuple[bytes, bool]:
        """(the answer, partial). Partial: terrain it needed couldn't be built, so it is not stored."""
        with self.slots:
            if f.exists() and not partial:
                return f.read_bytes(), False
            job["search_from"], job["search_terrain_s"] = time.monotonic(), job["terrain_s"]
            if job.get("on_search"):
                job["on_search"]()
            solar = None if partial else self._solar_for_moon(p, layers_v, fine_v)
            res = terrain.horizon_set(self.tiles, p["lat"], p["lon"], radius_km=p["radius_km"], bbox=p["bbox"],
                                      polygons=p.get("polygons"), grid_m=p["grid_m"] or 100.0,
                                      eye=p["eye"], height=p["height"],
                                      min_km=p["min_km"], max_km=p["max_km"],
                                      max_candidates=int(self.cfg["max_candidates"]),
                                      moon=p.get("moon", False), moon_percentile=p.get("moon_percentile", 90.0),
                                      base=self.st.base_arg(), threads=job.get("threads", 1),
                                      **({"solar": solar} if solar is not None else {}))
            if layers_v and self.tiles.failed_layers(layer_tiles(p)):
                partial, layers_v = True, f"{layers_v}-partial"
            if layers_v:
                res["terrain"] = {"layers": layers_v, "sources": self.dem_sources}
            if fine_v:
                res.setdefault("terrain", {})["fine"] = {"signature": self.fine["sig"], "version": fine_v,
                                                         "withinKm": self.fine["km"], "sources": self.tiles.fine.names}
            if terrain.ALGO_VERSION != 1:
                res.setdefault("terrain", {})["algo"] = terrain.ALGO_VERSION
            res.setdefault("terrain", {})["base"] = terrain_base.signature(self.base)
            res["terrain"].update(self._components(p))
            if "area_id" in p:
                res["params"]["areaId"] = p["area_id"]
            if "boundary" in p:
                res["terrain"]["boundary"] = p["boundary"]
            if "borders" in p:
                res["params"]["borders"] = p["borders"]
            if self.sea:
                res["terrain"]["sea"] = self.sea
            body = gzip.compress(json.dumps(res, separators=(",", ":")).encode(), GZIP_LEVEL)
            if partial:
                return body, True            # a tile or chunk failed to build: not kept, so the next request retries
            tmp = f.with_name(f"{f.stem}.{os.getpid()}.tmp")   # one per process: workers may race
            tmp.write_bytes(body)
            tmp.replace(f)
            return body, False


class BuildPool:
    """terrain.max_parallel worker processes that compute horizons (Horizons._produce) for the API process.

    Started on first use (a server answering only from stored horizons starts none), with "forkserver" (a
    fresh process, not a fork of this threaded one) where there is one, else "spawn". Each worker has its own
    Horizons(cfg, worker=True): its own tiles in memory, the same files on disk (a tile or fine chunk is
    downloaded or built by one process at a time: terrain.file_lock). Workers report progress on a queue that a
    thread here hands to on_event(task, kind, seconds): each timing measured (for HorizonTiming), and "search"
    when the search proper starts. A worker that dies (killed, out of memory) fails the computations under way
    with a RuntimeError (503; the next request tries again) and the pool is started anew.

    A worker keeps the memory its computations gathered, so after idle_s seconds with no call under way the pool
    is retired: its processes end, on_retired() is called, and the next call starts a new pool. idle_s 0: never.
    A call is counted (busy) under the same lock that takes the executor, and the pool is retired only at
    busy 0 by taking the executor away under that lock: no call can be given an executor being shut down."""

    STOP_S = 60.0                                          # a worker not ended this long after a retirement is killed

    def __init__(self, cfg: dict, size: int, on_event, idle_s: float = 0.0, on_retired=None):
        self.cfg, self.size, self.on_event = cfg, max(1, size), on_event
        self.idle_s, self.on_retired = idle_s, on_retired
        self.busy, self.last_used = 0, 0.0                 # calls under way; when the last one ended (monotonic)
        self.watching = False                              # a thread is waiting to retire the pool
        methods = multiprocessing.get_all_start_methods()
        self.ctx = multiprocessing.get_context("forkserver" if "forkserver" in methods else "spawn")
        self.lock = threading.Lock()
        self.executor: concurrent.futures.ProcessPoolExecutor | None = None
        self.events = None
        self.tasks = 0
        # spots traced at once by all the workers together: every core but one, which stays free for the API
        # process's own requests and whatever else the machine runs
        self.search_cores = max(1, usable_cores() - 1)
        self.fine_running: dict[tuple, concurrent.futures.Future] = {}   # box -> fine_version under way

    def next_task(self) -> int:
        with self.lock:
            self.tasks += 1
            return self.tasks

    def _start(self) -> concurrent.futures.ProcessPoolExecutor:
        """The pool for one call, started if there is none; the call counts as under way until _done()."""
        with self.lock:
            if self.executor is None:
                if self.events is None:
                    self.events = self.ctx.SimpleQueue()
                    threading.Thread(target=self._relay, name="horizon-events", daemon=True).start()
                self.executor = concurrent.futures.ProcessPoolExecutor(
                    self.size, mp_context=self.ctx, initializer=_worker_init,
                    # a new semaphore with each pool: a worker that died may have left the old one held
                    initargs=(self.cfg, self.events, logging.getLogger().getEffectiveLevel(),
                              self.ctx.BoundedSemaphore(self.search_cores)))
                log.info("horizon worker pool: %d processes (%s)", self.size, self.ctx.get_start_method())
            if self.idle_s > 0 and not self.watching:
                threading.Thread(target=self._watch, name="horizon-idle", daemon=True).start()
                self.watching = True
            self.busy += 1                         # last: nothing above may fail and leave it counted
            return self.executor

    def _done(self) -> None:
        with self.lock:
            self.busy -= 1
            self.last_used = time.monotonic()

    def _watch(self) -> None:
        """Retires the pool once it has been idle for idle_s (in a thread that lives as long as the pool)."""
        while True:
            with self.lock:
                left = self.idle_s if self.busy else self.last_used + self.idle_s - time.monotonic()
                if self.executor is None or left <= 0:
                    ex, self.executor, self.watching = self.executor, None, False
                    break
            # a tenth of the idle time while busy: the end of the last call is not signalled here
            time.sleep(min(left, max(0.01, self.idle_s / 10)))
        if ex is not None:
            self._retire(ex)

    def _retire(self, ex: concurrent.futures.ProcessPoolExecutor) -> None:
        processes = list((getattr(ex, "_processes", None) or {}).values())

        def kill() -> None:
            for p in processes:
                if p.is_alive():
                    log.warning("horizon worker %d did not end; killing it", p.pid)
                    p.kill()
        late = threading.Timer(self.STOP_S, kill)
        late.daemon = True
        late.start()
        try:
            ex.shutdown(wait=True)
        finally:
            late.cancel()
        log.info("horizon worker pool: %d idle processes ended", len(processes))
        if self.on_retired is not None:
            self.on_retired()

    def _relay(self) -> None:
        while True:
            try:
                self.on_event(*self.events.get())
            except Exception:                      # never stop relaying
                log.exception("horizon worker event")

    def run(self, task: int, p: dict) -> tuple[bytes, bool, float | None]:
        """Horizons._produce(p) in a worker: (body, partial, compute_s), once it is done. Each computation has
        a thread for every core an area's spots may use (kernel.py); the workers' shared semaphore
        (terrain.SEARCH_GATE) lets only that many spots be traced at once, however many computations there are."""
        return self._call(_worker_build, task, p, self.search_cores)

    def fine_version(self, box: tuple[float, float, float, float]) -> str | None:
        """FineTiles.version(*box) in a worker (building the chunks missing there), once it is done; asked again
        for the same box meanwhile, the same call is waited for."""
        with self.lock:
            fut = self.fine_running.get(box)
            mine = fut is None
            if mine:
                fut = self.fine_running[box] = concurrent.futures.Future()
        if mine:
            try:
                fut.set_result(self._call(_worker_fine, box))
            except BaseException as e:
                fut.set_exception(e)
            finally:
                with self.lock:
                    del self.fine_running[box]
        return fut.result()

    def _call(self, fn, *args):
        ex = self._start()
        try:
            return ex.submit(fn, *args).result()
        except concurrent.futures.process.BrokenProcessPool as e:
            with self.lock:
                if self.executor is ex:            # the first to notice starts a new pool
                    self.executor = None
                    log.error("a horizon worker process died (%s); starting new ones", e)
            ex.shutdown(wait=False, cancel_futures=True)
            raise RuntimeError("the horizon computation stopped (its worker process died); "
                               "ask again to start it anew") from e
        finally:
            self._done()

    def processes(self) -> list:
        """The worker processes now running (for tests and logs)."""
        ex = self.executor
        return list((getattr(ex, "_processes", None) or {}).values()) if ex is not None else []

    def shutdown(self) -> None:
        with self.lock:
            ex, self.executor = self.executor, None
        if ex is not None:
            ex.shutdown(wait=True, cancel_futures=True)


_WORKER: dict = {}                                 # in a worker process: its Horizons, queue, current task


def _worker_init(cfg: dict, events, level: int, gate) -> None:
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s [horizon worker %(process)d] %(message)s")
    _WORKER.update(horizons=Horizons(cfg, worker=True), events=events, job=None, task=None)
    terrain.TIMING_LISTENERS.append(_worker_timing)
    terrain.SEARCH_GATE = gate


def _worker_timing(kind: str, seconds: float) -> None:
    job = _WORKER.get("job")
    if job is not None:
        job["terrain_s"] += seconds
    _WORKER["events"].put((_WORKER.get("task"), kind, seconds))


def _worker_build(task: int, p: dict, threads: int = 1) -> tuple[bytes, bool, float | None]:
    events = _WORKER["events"]
    job = {"terrain_s": 0.0, "search_from": None, "search_terrain_s": 0.0, "threads": threads,
           "on_search": lambda: events.put((task, "search", 0.0))}
    _WORKER.update(job=job, task=task)
    try:
        return _WORKER["horizons"]._produce(p, job)
    finally:
        _WORKER.update(job=None, task=None)


def _worker_fine(box: tuple[float, float, float, float]) -> str | None:
    _WORKER.update(job=None, task=None)
    return _WORKER["horizons"].tiles.fine.version(*box)


# The farthest min_km a client may ask for. A day's walk (40 mil, Pesachim 93b) is 38.4 km by Rav Chaim Na'eh's 48 cm amah
# and 46.1 km by the Chazon Ish's 57.6: for the view (Rabbi Yehoshua Leib Diskin) that only mountains farther than that
# are the horizon, and nearer ones are like a wall. min_km=day asks for the server's own measure, terrain.day_walk_km.
MAX_MIN_KM = 46.1


def areas_path(cfg: dict) -> Path:
    """areas.file, else <data_dir>/areas.sqlite (written by build_areas.py; read once it appears)."""
    return Path(cfg.get("areas", {}).get("file") or Path(cfg["data_dir"]) / "areas.sqlite")


def halachic_path(cfg: dict) -> Path:
    """areas.halachic_file, else <data_dir>/halachic-towns.sqlite (written by areas/import_outlines.py; optional)."""
    return Path(cfg.get("areas", {}).get("halachic_file") or Path(cfg["data_dir"]) / "halachic-towns.sqlite")


_halachic: dict[Path, areas.AreaIndex] = {}


def halachic_index(cfg: dict) -> areas.AreaIndex:
    path = halachic_path(cfg)
    return _halachic.setdefault(path, areas.AreaIndex(path))


def area_rule(q: dict) -> str | None:
    """The area= parameter: "city" (auto, city, 1, true), "finest", "ibur" (the halachic town), or None (no area
    asked for)."""
    v = q.get("area", [""])[0]
    if v in ("auto", "city", "1", "true"):
        return "city"
    if v in ("finest", "ibur"):
        return v
    if v in ("", "0", "false"):
        return None
    raise ValueError("area must be auto, city, finest or ibur")


def query_lat_lon(q: dict) -> tuple[float, float]:
    """The query's lat and lon (KeyError if missing, ValueError if not numbers or out of range)."""
    lat, lon = float(q["lat"][0]), float(q["lon"][0])
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("lat/lon out of range")
    return lat, lon


def profile_days(q: dict, lon: float, max_days: int) -> tuple[date, int]:
    """The first day and number of days path profiles are asked for: from=YYYY-MM-DD and days (31 by default),
    else yesterday (at the place) and one week ahead; at most max_days."""
    if "from" in q:
        start = date.fromisoformat(q["from"][0])
        days = int(q.get("days", ["31"])[0])
    else:
        start = solar_date(datetime.now(timezone.utc), lon) - timedelta(days=1)
        days = int(q.get("days", ["8"])[0]) + 1
    return start, max(1, min(days, max_days))


def beyond_max_lat(cfg: dict, q: dict) -> float | None:
    """The request's latitude (lat=, or the bbox edge farther from the equator) when it is past
    api.max_abs_lat, where the Sun stops rising or setting for part of the year; else None. Malformed values are
    left to the endpoint, which says what is wrong with them."""
    limit = cfg["api"].get("max_abs_lat")
    if limit is None:
        return None
    lats = []
    try:
        if q.get("lat", [""])[0] != "":
            lats.append(float(q["lat"][0]))
        if q.get("bbox", [""])[0] != "":
            b = [float(v) for v in q["bbox"][0].split(",")]
            if len(b) == 4:
                lats += [b[0], b[2]]
    except ValueError:
        return None
    worst = max(lats, key=abs, default=None)
    return worst if worst is not None and abs(worst) > float(limit) else None


def find_area(index: areas.AreaIndex, cfg: dict, lat: float, lon: float, rule: str) -> dict | None:
    """The point's area by rule. "ibur": its halachic town where one was imported, else as "city"."""
    if rule == "ibur":
        town = halachic_index(cfg).find(lat, lon)
        if town is not None:
            return town
        rule = "city"
    return index.find(lat, lon, rule, float(cfg.get("areas", {}).get("city_radius_km", areas.CITY_RADIUS_KM)))


class AreaQuery(dict):
    """Only an index lookup can supply observer polygons, never an HTTP parameter. borders: whether the spots
    must lie inside them (the default), or anywhere in the area's box (borders=0)."""

    def __init__(self, area, query):
        super().__init__((k, query[k]) for k in ("grid_m", "eye", "min_km", "moon", "stale", *horizon_pack.QUERY) if k in query)
        self["bbox"] = [",".join(map(str, area["bbox"]))]
        self.area = area
        self.borders = want_borders(query)


def resolve_area(index: areas.AreaIndex, cfg: dict, q: dict):
    """For area=auto / city / finest: (query to run, extra fields for the response, bbox cap). With outline=1
    the area keeps its polygons; the query run (and so the horizon's cache key) is the same either way, and
    the same for both rules when they pick the same area."""
    lat, lon = float(q["lat"][0]), float(q["lon"][0])
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("lat/lon out of range")
    a = find_area(index, cfg, lat, lon, area_rule(q) or "city")
    cap = float(cfg["terrain"]["max_area_radius_km"])
    rest = {k: v for k, v in q.items() if k != "area"}
    if a is None:
        return rest, {"area": None, "areaNote": "no official area here; used the request as given"}, None
    if a["radiusKm"] > cap:
        return rest, {"area": None, "areaNote": f"{a['name']} is {a['radiusKm']:g} km from centre to corner, "
                                                f"over terrain.max_area_radius_km ({cap:g}); used the request "
                                                f"as given"}, None
    run = AreaQuery(a, q)
    extra = {"area": areas.public(a, want_outline(q))}
    if area_rule(q) == "ibur" and a["kind"] != areas.HALACHIC_KIND:
        extra["areaNote"] = "no halachic town outline here; the official area"
    return run, extra, cap


def want_outline(q: dict) -> bool:
    return q.get("outline", [""])[0] in ("1", "true")


def want_borders(q: dict) -> bool:
    """The borders= parameter: whether an official area's spots must lie inside its outline (the default)."""
    v = q.get("borders", [""])[0]
    if v in ("", "1", "true"):
        return True
    if v in ("0", "false"):
        return False
    raise ValueError("borders must be 0 or 1")


def light_pollution_answer(lp: light_pollution.LightPollution, index: areas.AreaIndex, q: dict,
                           cfg: dict | None = None) -> tuple[dict, int]:
    """light_pollution_query, waiting up to lp.answer_within_s for atlas tiles still being downloaded (in the
    background: light_pollution.AtlasPending); past that LightPollutionPending (503 "computing", etaS, retryAfterS).
    Asking again joins the same download."""
    deadline = time.monotonic() + lp.answer_within_s
    for _ in range(64):                                # an area may span a few tiles, each fetched in turn
        try:
            return light_pollution_query(lp, index, q, cfg)
        except light_pollution.AtlasPending as e:
            job = lp.job(e.name)
            if job is None:
                continue                               # it finished meanwhile
            if not job["done"].wait(max(0.0, deadline - time.monotonic())):
                raise LightPollutionPending(*lp.eta(e.name)) from None
            if job["error"] is not None:
                lp.forget(e.name, job)                 # reported once; the next request tries again
                raise job["error"]
    raise RuntimeError("light-pollution tiles kept going missing; ask again")


def light_pollution_query(lp: light_pollution.LightPollution, index: areas.AreaIndex, q: dict,
                          cfg: dict | None = None) -> tuple[dict, int]:
    """/v1/light-pollution: (response, cache seconds)."""
    get = lambda k: q[k][0] if k in q and q[k][0] != "" else None
    pct = None if get("percentile") is None else float(get("percentile"))
    bbox = None
    if get("bbox") is not None:
        bbox = [float(v) for v in get("bbox").split(",")]
        if len(bbox) != 4 or not (bbox[0] < bbox[2] and bbox[1] < bbox[3]):
            raise ValueError("bbox must be south,west,north,east")
        if areas.half_diagonal_km(bbox) > lp.max_radius_km:
            raise ValueError(f"bbox too large: {areas.half_diagonal_km(bbox):.1f} km from centre to corner, "
                             f"max {lp.max_radius_km:g} (light_pollution.max_radius_km)")
    lat = None if get("lat") is None else float(get("lat"))
    lon = None if get("lon") is None else float(get("lon"))
    if bbox and lat is None and lon is None:
        lat, lon = (bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2
    if lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("lat/lon (or bbox) missing or out of range")
    year = None if get("year") is None else float(get("year"))
    if year is not None and not 1990 <= year <= 2100:
        raise ValueError("year must be between 1990 and 2100")
    area, extra = None, {}
    rule = area_rule(q)
    want_area = rule is not None
    if want_area:
        a = find_area(index, cfg or {}, lat, lon, rule)
        if a is None:
            extra = {"area": None, "areaNote": "no official area here; the value at the point"}
        elif a["radiusKm"] > lp.max_radius_km:
            extra = {"area": None, "areaNote": f"{a['name']} is {a['radiusKm']:g} km from centre to corner, over "
                                               f"light_pollution.max_radius_km ({lp.max_radius_km:g}); the value "
                                               f"at the point"}
        else:
            area, extra = a, {"area": areas.public(a)}
    res = lp.estimate(lat, lon, area=area, bbox=None if want_area else bbox, percentile=pct, year=year,
                      area_key=(area["id"], index.stamp) if area else None)
    res.update(extra)
    # the default year (and sky-meter readings) change; the atlas does not
    cache_s = 86400
    return res, cache_s


class Handler(BaseHTTPRequestHandler):
    store: Store = None  # set in main()
    horizons: Horizons = None
    ensemble: EnsembleStore = None
    lightpol: light_pollution.LightPollution = None
    areas: areas.AreaIndex = None
    server_version = "zmanim-sky-server/0.1"
    profiles_cache: TTLCache = TTLCache()    # recent /v1/path-profiles answers (sized in main())
    profiles_slots: threading.BoundedSemaphore = threading.BoundedSemaphore(8)
    timeout = 60                      # a client that stops sending mid-request frees its thread after this

    def log_message(self, fmt, *args):
        log.info("%s %s", self.address_string(), fmt % args)

    def send_cache(self, cache_s: int, tags: tuple[str, ...] = ()) -> None:
        """Cache-Control for browsers (at most cdn.browser_max_age_s), CDN-Cache-Control for the CDN (the full
        cache_s), stale-if-error and the Cache-Tag to purge by (cdn.py); no-store when cache_s is 0."""
        for k, v in cdn.cache_headers(self.store.cfg, cache_s, tags):
            self.send_header(k, v)

    def send_body(self, status: int, content_type: str, body: bytes, cache_s: int = 0, tags: tuple[str, ...] = (),
                  encoding: str | None = None, etag_of: bytes | str | None = None) -> None:
        """One answer. A cacheable 200 carries an ETag (of etag_of, else of the body, plus the encoding; a str
        etag_of is the hash itself, made before by etag_tag), and a
        request whose If-None-Match names it gets 304 with no body: a browser past its max-age, or the CDN,
        revalidates a horizon (up to several MB) or a tile for the price of its headers. Vary: Accept-Encoding where the
        body depends on it."""
        etag = None
        if status == 200 and cache_s:
            tag = etag_of if isinstance(etag_of, str) else etag_tag(body if etag_of is None else etag_of)
            etag = f'"{tag}-{encoding}"' if encoding and etag_of is not None else f'"{tag}"'
            match = self.headers.get("If-None-Match") or ""
            if etag in (t.strip().removeprefix("W/") for t in match.split(",")) or match.strip() == "*":
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Access-Control-Allow-Origin", self.store.cfg["api"]["allow_origin"])
                self.send_cache(cache_s, tags)
                if etag_of is not None:
                    self.send_header("Vary", "Accept-Encoding")
                self.end_headers()
                return
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Access-Control-Allow-Origin", self.store.cfg["api"]["allow_origin"])
        self.send_cache(cache_s, tags)
        if etag:
            self.send_header("ETag", etag)
        if encoding:
            self.send_header("Content-Encoding", encoding)
        if etag_of is not None:
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, status: int, obj, cache_s: int = 0, tags: tuple[str, ...] = ()) -> None:
        if status >= 400 and isinstance(obj, dict) and isinstance(obj.get("error"), str):
            obj = {**obj, "error": public_error(obj["error"], self.store.cfg)}
        raw = json.dumps(obj, separators=(",", ":")).encode()
        gz = "gzip" in (self.headers.get("Accept-Encoding") or "")
        # mtime 0: the same answer is the same bytes
        self.send_body(status, "application/json", gzip.compress(raw, GZIP_LEVEL, mtime=0) if gz else raw, cache_s, tags,
                       "gzip" if gz else None, etag_of=raw)

    def send_gzip_json(self, gz_body: bytes, cache_s: int, tags: tuple[str, ...] = ()) -> None:
        if "gzip" in (self.headers.get("Accept-Encoding") or ""):
            self.send_body(200, "application/json", gz_body, cache_s, tags, "gzip", etag_of=gz_body)
        else:
            self.send_body(200, "application/json", gzip.decompress(gz_body), cache_s, tags, None, etag_of=gz_body)

    def send_terrain_tile(self, path: str) -> None:
        m = re.fullmatch(r"/v1/terrain-tiles/(\d+)/(\d+)/(\d+)\.png", path)
        if not m:
            return self.send_json(404, {"error": "not found"})
        # A ?v= (the terrain version of the horizon the tiles are drawn with) is not read here: it only gives each
        # terrain release its own URLs in the CDN and the clients' caches.
        try:
            body, final = self.horizons.map_tile(*map(int, m.groups()))
        except terrain_tiles.NotYet as e:
            # short cache: a missing tile appears once horizons nearby bring its data
            return self.send_json(404, {"error": str(e), "pending": True}, cache_s=3600, tags=("terrain",))
        except (ValueError, LookupError) as e:
            return self.send_json(404, {"error": str(e), "pending": False}, cache_s=86400, tags=("terrain",))
        # made while some of its fine data was missing (not kept): not for long, like the horizons there
        self.send_body(200, "image/png", body, 2592000 if final else 600, ("terrain",))

    def send_cesium_terrain(self, path: str) -> None:
        """/v1/cesium-terrain/layer.json and /v1/cesium-terrain/{level}/{x}/{y}.terrain (cesium_terrain.py)."""
        ct = self.horizons.cesium
        if path == "/v1/cesium-terrain/layer.json":
            # the tiles' URL carries the terrain's signature: new terrain, new URLs (browsers keep tiles 30 days)
            return self.send_json(200, cesium_terrain.layer_json("{z}/{x}/{y}.terrain", f"v={ct.signature}"),
                                  cache_s=3600, tags=("terrain",))
        m = re.fullmatch(r"/v1/cesium-terrain/(\d+)/(\d+)/(\d+)\.terrain", path)
        if not m:
            return self.send_json(404, {"error": "not found"})
        try:
            body, final = ct.get(*map(int, m.groups()))
        except ValueError as e:
            return self.send_json(404, {"error": str(e)})
        # a tile made from AWS's data while the server's own is on its way: not for long
        self.send_body(200, "application/vnd.quantized-mesh", body, 2592000 if final else 3600, ("terrain",), "gzip")

    _cal: tuple = (None, None)          # (mtime, data) of haze-calibration.json
    _env: tuple = (None, None)          # (mtime, data) of climate-envelope.npz

    def haze_calibration(self) -> dict:
        path = haze_calibration.calibration_path(self.store.cfg)
        try:
            mt = path.stat().st_mtime_ns
        except OSError:
            raise FileNotFoundError("no haze calibration yet (run haze_calibration.py)") from None
        if Handler._cal[0] != mt:
            Handler._cal = (mt, json.loads(path.read_text()))
        return Handler._cal[1]

    def climate_envelope(self) -> dict:
        path = climate_envelope.envelope_path(self.store.cfg)
        try:
            mt = path.stat().st_mtime_ns
        except OSError:
            raise FileNotFoundError("no climate envelope yet (run climate_envelope.py)") from None
        if Handler._env[0] != mt:
            Handler._env = (mt, climate_envelope.load(path))
        return Handler._env[1]

    def area_index(self) -> areas.AreaIndex:
        if Handler.areas is None:
            Handler.areas = areas.AreaIndex(areas_path(self.store.cfg))
        return Handler.areas

    def do_OPTIONS(self):
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Access-Control-Allow-Origin", self.store.cfg["api"]["allow_origin"])
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.end_headers()

    # --- routing -----------------------------------------------------------------------------------
    # path -> method(path, query); the paths that start with a prefix are tiles under it
    ROUTES = {
        "/v1/horizon": "get_horizon",
        "/v1/terrain-version": "get_terrain_version",
        "/v1/base": "get_base",
        "/v1/light-pollution": "get_light_pollution",
        "/v1/haze-calibration": "get_haze_calibration",
        "/v1/climate-envelope": "get_climate_envelope",
        "/v1/area": "get_area",
        "/v1/elevation": "get_elevation",
        "/v1/status": "get_status",
        "/v1/path-profiles": "get_path_profiles",
    }
    PREFIX_ROUTES = (("/v1/terrain-tiles/", "get_terrain_tile"), ("/v1/cesium-terrain/", "get_cesium_terrain"))

    def route(self, path: str):
        """The method that answers `path`, or None."""
        name = self.ROUTES.get(path) or next((m for p, m in self.PREFIX_ROUTES if path.startswith(p)), None)
        return getattr(self, name) if name else None

    def do_GET(self):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        try:
            if self.send_if_beyond_max_lat(q):
                return None
            answer = self.route(url.path)
            if answer is None:
                return self.send_json(404, {"error": "not found"})
            return answer(url.path, q)
        except HorizonPending as e:
            return self.send_pending(e)
        except Exception as e:                            # noqa: BLE001  (every failure gets an answer)
            return self.send_error_json(e)

    def send_if_beyond_max_lat(self, q: dict) -> bool:
        """403 for a place past api.max_abs_lat: a fixed answer for the place, so the CDN keeps it as long as
        anything (and it is purged with the areas). True if sent."""
        past = beyond_max_lat(self.store.cfg, q)
        if past is None:
            return False
        limit = float(self.store.cfg["api"]["max_abs_lat"])
        self.send_json(403, {"error": f"latitude {past:g} is past {limit:g} deg, where the Sun stops "
                                      "rising or setting for part of the year: not supported",
                             "unsupported": True, "maxAbsLat": limit},
                       cache_s=86400, tags=("areas",))
        return True

    def send_pending(self, e: "HorizonPending") -> None:
        """503 "computing": the work behind the answer is under way; ask again after Retry-After."""
        self.send_response(503)
        body = json.dumps({"error": public_error(str(e), self.store.cfg), "computing": True, "etaS": e.eta_s,
                           "retryAfterS": e.retry_s, "work": e.work}).encode()
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", self.store.cfg["api"]["allow_origin"])
        self.send_header("Cache-Control", "no-store")
        self.send_header("Retry-After", str(e.retry_s))
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_error_json(self, e: Exception) -> None:
        """A failed request's answer: 400 for a bad query, 503 for data not (yet) there, 404 for nothing found,
        500 otherwise."""
        if isinstance(e, (KeyError, ValueError)):
            return self.send_json(400, {"error": f"bad request: {e}"})
        if isinstance(e, FileNotFoundError):
            return self.send_json(503, {"error": str(e)})
        if isinstance(e, LookupError):
            return self.send_json(404, {"error": str(e)})
        if isinstance(e, RuntimeError):
            log.warning("%s", e)
            return self.send_json(503, {"error": str(e)})
        log.error("request failed", exc_info=e)
        return self.send_json(500, {"error": "internal error"})

    # --- endpoints ---------------------------------------------------------------------------------
    def get_horizon(self, path: str, q: dict) -> None:
        # a partial answer (a fine-terrain chunk failed; built again after a while): 10 minutes, like
        # /v1/terrain-version's for the same place
        if area_rule(q):
            run, extra, cap = resolve_area(self.area_index(), self.store.cfg, q)
            body, partial = self.horizons.get_ex(run, extra, cap)
            return self.send_gzip_json(body, cache_s=600 if partial else 7 * 86400, tags=("terrain", "areas"))
        body, partial = self.horizons.get_ex(q)
        return self.send_gzip_json(body, cache_s=600 if partial else 30 * 86400, tags=("terrain",))

    def get_base(self, path: str, q: dict) -> None:
        return self.send_gzip_json(self.horizons.base_point(q), cache_s=30 * 86400, tags=("terrain",))

    def get_terrain_version(self, path: str, q: dict) -> None:
        run, extra, cap = q, None, None
        if area_rule(q):
            run, extra, cap = resolve_area(self.area_index(), self.store.cfg, q)
            if not want_outline(q):
                extra = None           # the area only when asked for its outline: same answer as before
        body = self.horizons.terrain_version(run, cap)
        if extra:
            body = {**body, **extra}
        partial = (body["fine"] or "").endswith("-partial")
        return self.send_json(200, body, cache_s=600 if partial else 86400, tags=("terrain", "areas"))

    def get_terrain_tile(self, path: str, q: dict) -> None:
        return self.send_terrain_tile(path)

    def get_cesium_terrain(self, path: str, q: dict) -> None:
        return self.send_cesium_terrain(path)

    def get_light_pollution(self, path: str, q: dict) -> None:
        body, cache_s = light_pollution_answer(self.lightpol, self.area_index(), q, self.store.cfg)
        return self.send_json(200, body, cache_s=cache_s, tags=("lightpol", "areas"))

    def get_haze_calibration(self, path: str, q: dict) -> None:
        lat, lon = query_lat_lon(q)
        body = haze_calibration.calibration_at(self.haze_calibration(), lat, lon)
        return self.send_json(200, body, cache_s=7 * 86400, tags=("haze",))

    def get_climate_envelope(self, path: str, q: dict) -> None:
        body = climate_envelope.at(self.climate_envelope(), float(q["lat"][0]), float(q["lon"][0]))
        return self.send_json(200, body, cache_s=30 * 86400, tags=("climate",))

    def get_area(self, path: str, q: dict) -> None:
        lat, lon = float(q["lat"][0]), float(q["lon"][0])
        a = find_area(self.area_index(), self.store.cfg, lat, lon, area_rule(q) or "city")
        if a is None:
            return self.send_json(404, {"area": None, "error": "no official area contains this point"})
        return self.send_json(200, {"area": areas.public(a, want_outline(q))}, cache_s=86400, tags=("areas",))

    def get_elevation(self, path: str, q: dict) -> None:
        h = self.horizons
        heights = elevation.heights(h.point_tiles, elevation.query_points(q), h.geoid_sources)
        # a point without a height gets one once horizons nearby bring its tile
        return self.send_json(200, {"elevation": heights}, cache_s=3600 if None in heights else 30 * 86400,
                              tags=("terrain",))

    def get_status(self, path: str, q: dict) -> None:
        self.store.refresh()
        return self.send_json(200, {"cycle": self.store.cycle_id, "hours": self.store.hours,
                                    "regions": {r["name"]: r for r in self.store.cfg["regions"]},
                                    "climatology": self.climatology_status(),
                                    "areas": {"count": len(self.area_index()),
                                              "built": self.area_index().meta.get("built")},
                                    "lightPollution": self.lightpol and {
                                        "tiles": len(list(self.lightpol.dir.glob("*.tif"))),
                                        "downloads": bool(self.lightpol.url)}})

    def climatology_status(self) -> dict:
        """Per region and source: where it came from, and how many days each month has (own archives)."""
        clim: dict = {}
        need = int(self.store.cfg["climatology"]["min_days"]) * climatology.GFS_SLOT_HOURS
        for (src, region), g in self.store.clim.items():
            info = {"source": g.meta.get("source")}
            if g.counts is not None:
                info["days_per_month"] = [round(float(c.mean()) / climatology.GFS_SLOT_HOURS, 1) for c in g.counts]
                info["months_ready"] = int((g.counts >= need).all(axis=1).sum())
            clim.setdefault(region, {})[src] = info
        return clim

    def get_path_profiles(self, path: str, q: dict) -> None:
        version = q.get("airVersion", [str(LEGACY_AIR_VERSION)])
        if version not in ([str(LEGACY_AIR_VERSION)], [str(AIR_VERSION)]):
            return self.send_json(400, {"error": "unsupported airVersion"})
        air_version = int(version[0])
        self.store.refresh()
        if self.store.cycle_id is None and not self.store.clim:
            return self.send_json(503, {"error": "no forecast or climatology data yet"})
        lat, lon = query_lat_lon(q)
        start, days = profile_days(q, lon, int(self.store.cfg["api"]["max_days"]))
        ground = None
        if Handler.horizons is not None:
            ground = Ground(Handler.horizons.tiles, self.store.cfg["api"].get("follow_terrain") or {})
        want_ens = q.get("ensemble", [""])[0] in ("1", "true")
        if want_ens and Handler.ensemble is not None:
            Handler.ensemble.refresh()
        typical = q.get("typical", [""])[0] in ("1", "true")
        body, tag, cache_s = self.cached_profiles(round(lat, 4), round(lon, 4), start, days, ground, want_ens, typical, air_version)
        gz = "gzip" in (self.headers.get("Accept-Encoding") or "")
        return self.send_body(200, "application/json", body if gz else gzip.decompress(body), cache_s, ("weather",),
                              "gzip" if gz else None, etag_of=tag)

    def cached_profiles(self, lat: float, lon: float, start: date, days: int, ground, want_ens: bool,
                        typical: bool, air_version: int = LEGACY_AIR_VERSION) -> tuple[bytes, str, int]:
        """path_profiles() as (gzip-compressed JSON, the JSON's etag_tag, how many seconds it may be cached), from
        the cache when the same data answered the same question already. As Python objects a 120-day answer
        takes ~10 MB (with the ensemble ~80 MB); compressed, under 1 MB (~3 MB)."""
        ens_id = Handler.ensemble.cycle_id if (want_ens and Handler.ensemble is not None) else None
        key = (air_version, lat, lon, start, days, want_ens, typical, ground is not None,
               self.store.cycle_id, ens_id, tuple(sorted((k, id(v)) for k, v in self.store.clim.items())))
        kept = Handler.profiles_cache.get(key)
        if kept is not None:
            return kept
        # pure-Python sampling on this thread (~2 s for a long ensemble request): a few at once, the rest
        # are told to ask again rather than taking every request thread
        if not Handler.profiles_slots.acquire(blocking=False):
            raise HorizonPending(5.0, {}, "the server is busy computing other path profiles")
        try:
            body = path_profiles(self.store, lat, lon, start, days, ground,
                                 ensemble=want_ens, ens=Handler.ensemble, typical=typical, air_version=air_version)
            if air_version == AIR_VERSION:
                body["airVersion"] = air_version
        finally:
            Handler.profiles_slots.release()
        only_clim = body["events"] and all(e["source"] != "forecast" for e in body["events"])
        raw = json.dumps(body, separators=(",", ":")).encode()
        answer = gzip.compress(raw, GZIP_LEVEL, mtime=0), etag_tag(raw), 86400 if only_clim else 1800
        Handler.profiles_cache.put(key, answer)
        return answer


class APIServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with at most api.max_threads requests handled at once: past that, new connections
    wait in the listen backlog (and nginx's queue) rather than each starting one more thread that slows the
    others. A request waiting for a horizon holds its thread up to terrain.answer_within_s."""

    request_queue_size = 128

    def __init__(self, address, handler, max_threads: int = 64):
        self.free = threading.BoundedSemaphore(max(1, int(max_threads)))
        super().__init__(address, handler)

    def process_request(self, request, client_address):
        self.free.acquire()
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.free.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.free.release()


def expire_profiles() -> None:
    """Drops expired path profiles every minute, so that they go on a quiet server too."""
    while True:
        time.sleep(60)
        Handler.profiles_cache.expire()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = load_config(args.config)
    Handler.store = Store(cfg)
    Handler.store.refresh()
    Handler.horizons = Horizons(cfg)
    if cfg["ensemble"].get("enabled"):
        Handler.ensemble = EnsembleStore(cfg)
    Handler.lightpol = light_pollution.LightPollution(cfg)
    Handler.lightpol.background = True             # a missing atlas tile: 503 "computing" rather than a long wait
    Handler.areas = areas.AreaIndex(areas_path(cfg))
    api = cfg["api"]
    Handler.profiles_cache = TTLCache(api.get("profiles_cache_size", 256), api.get("profiles_cache_s", 600))
    threading.Thread(target=expire_profiles, name="profiles-expire", daemon=True).start()
    Handler.profiles_slots = threading.BoundedSemaphore(max(1, int(api.get("max_profile_jobs", 8))))
    log.info("%d official areas from %s", len(Handler.areas), Handler.areas.path)
    srv = APIServer((cfg["api"]["host"], int(cfg["api"]["port"])), Handler, cfg["api"].get("max_threads", 64))
    log.info("listening on %s:%s", cfg["api"]["host"], cfg["api"]["port"])
    # once listening (a purged CDN asks again at once): terrain or areas changed since the last run -> purge them
    cdn.watch(cfg, Handler.horizons, lambda: Handler.areas)
    srv.serve_forever()


if __name__ == "__main__":
    main()
