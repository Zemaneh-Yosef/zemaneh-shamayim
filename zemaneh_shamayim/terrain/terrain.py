"""Terrain horizons for visible sunrise / sunset, from SRTM-format elevation tiles.

Tiles come from the AWS Terrain Tiles "skadi" set (1 arc-second, free, no key; US data from USGS 3DEP,
elsewhere mainly SRTM), are downloaded on first use and kept in a cache folder. Over open sea there is
no tile; such places are sea level (0 m). With terrain.layers configured, merged bare-earth tiles from
dem_layers.py (3DEP, MRDEM, FABDEM, ...) are used instead wherever they exist.

horizon_for_point():  the horizon (the highest-angle terrain point, every 0.1 deg of azimuth across
                      the year's sunrise and sunset directions) seen from one observer.
vantage_search():     an area's grid spots and peaks, each traced in full, keeping every one that has the
                      lowest horizon in some direction, with its whole horizon: the client finds the
                      earliest sunrise / latest sunset among them.

moon_horizon():       with moon=True, a "moon" entry: ONE composite horizon over the Moon's wider range of
                      directions. At each azimuth it is the horizon of the spot at the `moon_percentile`
                      (default 90th) percentile of horizon height among all the area's spots - a HIGH
                      horizon, i.e. a late moonrise / early moonset. Birkat halevana needs the Moon actually
                      seen, so the time printed for a neighbourhood is when nearly all of it (not its best
                      spot) can see the Moon; the percentile keeps a few spots at the foot of a slope from
                      setting the time for everyone. The sun's output is unchanged.

Why a composite rather than vantage points: the 90th-percentile spot changes every few degrees on rolling
terrain (a 3 km box needed 100+ spots to represent it), while the Moon's position barely depends on which
spot in a few km it is seen from. So each azimuth carries its own spot's terrain point and eye height, and
`tiltDeg`: how much higher the Moon stands from that spot than from the reference point (the spot is
s metres from it towards bearing B: s/R * cos(azimuth - B)), so the client computes the Moon once.

With terrain.fine configured (dem_layers.FineTiles: e.g. USGS 3DEP 1/3", ~10 m), the observer's ground and
the terrain within its max_km come from that finer model, sampled every one of its cells; the 1" tiles fill
whatever it doesn't cover.

Terrain closer than min_km to an observer is ignored ("near obstructions removed"): buildings, trees
and the observer's own surroundings, which the elevation data represents badly.
The highest point is chosen with a standard refraction coefficient (k = 0.13); the calculator then
traces the real refraction to it. Which point is highest depends on the air, though: under strong
refraction (an inversion) a farther, higher ridge can overtake a nearer one, and in superadiabatic air the
reverse. So each sunrise / sunset entry also carries `alternates`, [[distanceKm, heightM], ...], the points
that are highest for some other coefficient in K_ALTERNATES (only where they differ from the main point);
the calculator traces each in the day's air and takes the highest.

Each entry also carries `floorM`: the lowest surface the line of sight crosses on its way out to the
farthest of its points (the terrain from min_km out, raised to sea level over the sea as below). The
calculator lets rays come down no lower than that: a lake's own surface (Lake Michigan, 176 m), a valley
floor, or the sea; before version 3 it used sea level everywhere above it, so rays to a far shore could
pass beneath a lake.
"""
from __future__ import annotations

import gzip
import logging
import contextlib
import math
import os
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple

import numpy as np

from zemaneh_shamayim.common import load_npy
from zemaneh_shamayim.areas.observers import ObserverMask
from zemaneh_shamayim.terrain import kernel, sea

log = logging.getLogger("terrain")

# Bump when a change here alters the horizons computed from the same terrain data (selection, sampling,
# floors, ...): it is part of serve.py's cache key, so cached horizons are recomputed. Version 1 leaves the
# key as it always was, so existing caches stay valid.
ALGO_VERSION = 8                    # 2: alternates; 3: floorM; 4: ranges past high horizons, crests refined;
                                    # 5: groundM, and the base level's candidates (terrain_base.py);
                                    # 6: eye 1.8 m; vantage spots: the grid and the peaks, each traced in
                                    # full, every spot lowest in some direction kept, horizons uncut
                                    # 7: alternates every 0.05 of k
                                    # 8: vantage spots lowest for any refraction, from one place; observers
                                    # inside the official outline; ground models before surface ones

# For changes confined to one component, invalidate only the affected files.
# Version 1 is the original algorithm-8 representation, omitted from keys and JSON.
AREA_VERSION = 1
MOON_VERSION = 1

DRY_TOLERANCE_M = 3.0              # allow small elevation errors near the water surface

# The observer's eye above the ground where no height is given: ChaiTables' "typical 1.8 m for observer
# height" (chaimkeller/software: hgtobs = 1.8 in rdhalba4.c, netzski6.c and MapModule.bas; the question in
# CalProgram/AstronForm.frm). The vantage spots' eyes are their ground + this.
EYE_M = 1.8

# Vantage spots, as ChaiTables' "Search for highest points" finds them in its Mosaic Search
# (chaimkeller/software, Maps&More/mapsearchfm.frm): the area is cut into squares MOSAIC_KM on a side and the
# highest point of each is taken; it is dropped when a higher point lies within PEAK_REACH squares of it
# along its east-west or north-south line ("check for a valid true and unique peak": it sits on a slope,
# and the real top is beyond the square's border), and of two within PEAK_REACH squares of each other only
# the higher is kept. Both numbers are that tool's own: txtMosaic defaults to "1" (km), and
# both checks reach "a quarter of a mosaic".
MOSAIC_KM = 1.0
PEAK_REACH = 0.25

R_EARTH = 6371008.8
# The refraction coefficient that picks each direction's main point. 0.13 is the surveyor's customary value, from
# Gauss's Hanover survey (mean 0.1306). ChaiTables uses about 0.17: netzski6_c_2/netzski6/netzski6.c
# (chaimkeller/software) applies 8.15e3 * P/T^2 * 0.0277, i.e. k = 503 * P[hPa]/T[K]^2 * (0.0343 + dT/dh) at
# 1013.25 hPa, 288.15 K and dT/dh = -0.0065 K/m. K_ALTERNATES covers both.
K_SELECT = 0.13
REFF = R_EARTH / (1 - K_SELECT)
# Refraction coefficients the alternates are chosen with: from superadiabatic air over hot ground through
# strong surface inversions (k = 1 is a ray as curved as the Earth). By the formula above (1013.25 hPa, 15 C),
# -0.2 is air cooling 0.067 K per m of height and 0.9 an inversion of 0.11 K per m. Every 0.05: on four places
# near New York, against every 0.01, the highest point offered is within 0.16' (3.0 points a direction). Five
# values (-0.2, 0, 0.3, 0.6, 0.9, to version 6) were up to 1.2' too low.
K_ALTERNATES = tuple(round(-0.2 + 0.05 * i, 2) for i in range(23))
# the alternates whose highest steps are also sampled finely (REFINE_PEAKS): the crests a few of them pick are
# those the ones between pick too
K_REFINE = K_ALTERNATES[::2]
SKADI = "https://s3.amazonaws.com/elevation-tiles-prod/skadi/{ns}/{name}.hgt.gz"

# Called as f(kind, seconds) after each piece of terrain is fetched or built: "skadi" (a 1" tile downloaded),
# "tile" (a merged 1" tile built, dem_layers.Builder), "fine" (a fine chunk built, dem_layers.FineTiles). The
# server (serve.HorizonTiming) learns from them how long a place's first horizon will take.
TIMING_LISTENERS: list = []
# Held while one spot of an area is traced. The server's worker processes share one semaphore here
# (serve.BuildPool), so that however many threads they have, only so many spots are traced at once.
SEARCH_GATE = contextlib.nullcontext()


def report_timing(kind: str, seconds: float) -> None:
    for f in TIMING_LISTENERS:
        try:
            f(kind, seconds)
        except Exception as e:                             # bookkeeping never fails the terrain
            log.debug("timing listener failed: %s", e)


@contextlib.contextmanager
def file_lock(path: Path):
    """Held by one process at a time (common.exclusive): horizons are built in worker processes
    (serve.Horizons), and two of them must not download or build the same tile at once. The lock file stays
    (empty) in a .locks folder beside the data."""
    from zemaneh_shamayim.common import exclusive
    with exclusive(path):
        yield


def write_atomic(path: Path, data: bytes) -> None:
    """Written whole or not at all, so another process never reads half a file."""
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def tile_name(lat_i: int, lon_i: int) -> str:
    return f"{'N' if lat_i >= 0 else 'S'}{abs(lat_i):02d}{'E' if lon_i >= 0 else 'W'}{abs(lon_i):03d}"


class Tiles:
    """Elevation tiles: local folder first, then download (if allowed); absent tile = open sea (0 m).

    With layered_dir, merged bare-earth tiles (dem_layers.py, float32 .npy on the same grid) are used
    wherever they exist; `builder` (optional) is called to make a missing one. Where it can't, the skadi tile stands in
    until the next try (dem_layers.RETRY_S) and failed_layers() tells: what is made from it is not to be kept.
    """

    fine = None                                            # dem_layers.FineTiles for the near range, if set

    def __init__(self, folder: Path, url_template: str | None = SKADI, max_in_memory: int = 12,
                 user_agent: str = "zmanim-sky-server/0.1", layered_dir: Path | None = None,
                 builder=None):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.url = url_template
        self.ua = user_agent
        self.cache: OrderedDict = OrderedDict()
        self.max = max_in_memory
        self.lock = threading.Lock()
        self.loading: dict[str, threading.Lock] = {}      # tile name -> held while it is loaded (see tile)
        self.unpack = True                                 # keep a gunzipped .npy beside each .hgt.gz (see _load)
        self.disk_low = lambda: False                      # serve.py: common.DiskFloor.low (no .npy then)
        self.sea_tiles: set[str] = set()
        self.layered_dir = Path(layered_dir) if layered_dir else None
        self.builder = builder
        self.retry_deadlines: dict[str, float] = {}         # tiles to load again: provisional, or not built
        self.layer_failures: dict[str, float] = {}          # merged tile that couldn't be built -> when
        self.layered_used = 0                              # tiles served from merged data (for logs / tests)

    def _load_layered(self, lat_i: int, lon_i: int):
        """Merged tile (memory-mapped) or None to fall back to skadi."""
        if self.layered_dir is None:
            return None
        f = self.layered_dir / f"{tile_name(lat_i, lon_i)}.npy"
        built = f.exists() or f.with_suffix(".sea").exists() or f.with_suffix(".plain").exists()
        if self.builder is not None and (not built or f.with_suffix(".provisional").exists()):
            name = tile_name(lat_i, lon_i)
            try:
                a = self.builder.build(lat_i, lon_i)
                self.layer_failures.pop(name, None)
                return a
            except Exception as e:                         # never fail a request over the better data
                log.warning("could not build merged tile %s (%s); using %s for now", name, e,
                            "the one there" if f.exists() else "skadi")
                self.layer_failures[name] = time.time()
        return load_npy(f) if f.exists() else None

    def failed_layers(self, tiles) -> list[str]:
        """Which of these (lat_i, lon_i) were read from a stand-in, as their merged tile couldn't be built."""
        return [n for n in (tile_name(*t) for t in tiles) if n in self.layer_failures]

    def _expire_provisional(self, name: str) -> None:
        """Under self.lock. Avoid checking the filesystem for each ray sample."""
        if name in self.retry_deadlines and time.time() >= self.retry_deadlines[name]:
            del self.retry_deadlines[name]
            self.cache.pop(name, None)
            self.sea_tiles.discard(name)

    def _load(self, name: str):
        unpacked = self.folder / f"{name}.npy"
        if unpacked.exists():
            try:
                return load_npy(unpacked)
            except (OSError, ValueError) as e:             # cut short: unpacked again below
                log.warning("unreadable %s (%s); unpacking it again", unpacked.name, e)
        for p in (self.folder / f"{name}.hgt", self.folder / f"{name}.hgt.gz"):
            if p.exists():
                raw = gzip.open(p).read() if p.suffix == ".gz" else p.read_bytes()
                a = np.frombuffer(raw, dtype=">i2")
                n = int(round(math.sqrt(a.size)))
                a = a.reshape(n, n).astype(np.int16)
                a = np.where(a == -32768, 0, a).astype(np.int16)
                if self.unpack and p.suffix == ".gz" and not self.disk_low():
                    # gunzipped once: later loads (in any worker) map the .npy, and the page cache is shared
                    try:
                        tmp = unpacked.with_name(f"{unpacked.stem}.{os.getpid()}.{threading.get_ident()}.tmp.npy")
                        np.save(tmp, a)
                        os.replace(tmp, unpacked)
                    except OSError as e:
                        log.warning("could not keep %s unpacked (%s)", name, e)
                return a
        if (self.folder / f"{name}.sea").exists():
            return None
        if not self.url:
            raise FileNotFoundError(f"elevation tile {name} is not in {self.folder} (downloads disabled)")
        with file_lock(self.folder / ".locks" / name):
            if any((self.folder / f"{name}{x}").exists() for x in (".hgt", ".hgt.gz", ".sea")):
                return self._load(name)           # another process fetched it while this one waited
            return self._download(name)

    def _download(self, name: str):
        url = self.url.format(ns=name[:3], name=name)
        t0 = time.monotonic()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": self.ua})
            with urllib.request.urlopen(req, timeout=120) as r:
                data = r.read()
        except urllib.error.HTTPError as e:
            body = e.read(2000) or b""
            # S3 answers a missing object (no tile = open sea) with 403/404 and an XML <Error>; anything
            # else (a proxy, a firewall) is a real failure and must not be taken for sea
            if e.code in (403, 404) and b"<Error>" in body:
                (self.folder / f"{name}.sea").write_text("")
                return None
            raise RuntimeError(f"could not download elevation tile {name} from {url}: HTTP {e.code}") from e
        except urllib.error.URLError as e:
            raise RuntimeError(f"could not download elevation tile {name} from {url}: {e.reason}") from e
        write_atomic(self.folder / f"{name}.hgt.gz", data)
        log.info("downloaded elevation tile %s (%.1f MB)", name, len(data) / 1e6)
        report_timing("skadi", time.monotonic() - t0)
        return self._load(name)

    def tile(self, lat_i: int, lon_i: int):
        """The tile's heights (None: open sea). The shared lock only guards the cache: a tile being loaded, built or
        downloaded (up to minutes) holds a lock of its own, so readers of tiles already in memory never wait."""
        name = tile_name(lat_i, lon_i)
        with self.lock:
            self._expire_provisional(name)
            if name in self.cache:
                self.cache.move_to_end(name)
                return self.cache[name]
            loading = self.loading.setdefault(name, threading.Lock())
        with loading:
            with self.lock:
                if name in self.cache:                     # another thread loaded it while this one waited
                    self.cache.move_to_end(name)
                    return self.cache[name]
            try:
                a = self._load_layered(lat_i, lon_i)
                layered = a is not None
                if not layered:
                    a = self._load(name)
                deadline = None
                if self.builder is not None and self.layered_dir is not None:
                    from zemaneh_shamayim.terrain.dem_layers import RETRY_S, retry_at
                    failed = self.layer_failures.get(name)
                    deadline = failed + RETRY_S if failed else retry_at(self.layered_dir / f"{name}.provisional")
            except BaseException:
                with self.lock:
                    self.loading.pop(name, None)
                raise
            with self.lock:                                # cached before its lock goes: no second load
                if layered:
                    self.layered_used += 1
                if a is None:
                    self.sea_tiles.add(name)
                self.cache[name] = a
                if deadline is not None:
                    self.retry_deadlines[name] = deadline
                if len(self.cache) > self.max:
                    evicted, _ = self.cache.popitem(last=False)
                    self.retry_deadlines.pop(evicted, None)
                self.loading.pop(name, None)
            return a

    def heights(self, lat: np.ndarray, lon: np.ndarray) -> np.ndarray:
        """Bilinear heights (m) for arrays of coordinates; 0 over open sea."""
        lat = np.asarray(lat, dtype=np.float64)
        lon = (np.asarray(lon, dtype=np.float64) + 180) % 360 - 180
        out = np.zeros(lat.shape, dtype=np.float64)
        li, lj = np.floor(lat).astype(int), np.floor(lon).astype(int)
        keys = li * 1000 + lj
        for key in np.unique(keys):
            m = keys == key
            ti, tj = int(li[m].flat[0]), int(lj[m].flat[0])
            a = self.tile(ti, tj)
            if a is None:
                continue
            n = a.shape[0]
            r = (ti + 1 - lat[m]) * (n - 1)
            c = (lon[m] - tj) * (n - 1)
            i = np.clip(r.astype(int), 0, n - 2)
            j = np.clip(c.astype(int), 0, n - 2)
            fy, fx = r - i, c - j
            out[m] = (a[i, j] * (1 - fy) * (1 - fx) + a[i, j + 1] * (1 - fy) * fx
                      + a[i + 1, j] * fy * (1 - fx) + a[i + 1, j + 1] * fy * fx)
        return out

    def height(self, lat: float, lon: float) -> float:
        return float(self.heights(np.array([lat]), np.array([lon]))[0])

    def ground_heights(self, lat: np.ndarray, lon: np.ndarray) -> np.ndarray:
        """Heights where people stand: the fine data where it has them, else heights()."""
        h = self.heights(lat, lon)
        if self.fine is not None:
            f = self.fine.heights(lat, lon)
            h = np.where(np.isfinite(f), f, h)
        return h

    def ground(self, lat: float, lon: float) -> float:
        return float(self.ground_heights(np.array([lat]), np.array([lon]))[0])


def destinations(lat: float, lon: float, az_deg: np.ndarray, d_m: np.ndarray):
    """Great-circle destinations for every (azimuth, distance) pair: arrays shaped (len(az), len(d))."""
    p1, l1 = math.radians(lat), math.radians(lon)
    a = np.radians(az_deg)[:, None]
    d = (d_m / R_EARTH)[None, :]
    sp2 = math.sin(p1) * np.cos(d) + math.cos(p1) * np.sin(d) * np.cos(a)
    p2 = np.arcsin(np.clip(sp2, -1, 1))
    l2 = l1 + np.arctan2(np.sin(a) * np.sin(d) * math.cos(p1), np.cos(d) - math.sin(p1) * sp2)
    return np.degrees(p2), np.degrees(l2)


def azimuth_ranges(lat: float, margin: float = 3.0):
    """{'sunrise': (from, to), 'sunset': (from, to)} azimuths over the year at this latitude (+margin)."""
    c = math.sin(math.radians(23.44)) / math.cos(math.radians(lat))
    spread = 90.0 if c >= 1 else math.degrees(math.asin(c))
    return {"sunrise": (90 - spread - margin, 90 + spread + margin),
            "sunset": (270 - spread - margin, 270 + spread + margin)}


# Over a high horizon the Sun is first seen (last seen) well above it, and by then it has moved along its slanted
# path: at the winter solstice further south than its sea-level rise / set direction (north in the southern
# hemisphere; the summer Sun moves inwards first, even in the tropics, where it comes back out past the edge
# only 40 deg up or more). azimuth_ranges() stops 3 deg past
# those directions, so where the terrain there is higher than the Sun stands on its way out, the visible sunrise
# of those mornings fell outside the horizon and was lost. sun_azimuth_ranges() widens a range edge only as far
# as that place's own terrain still hides the Sun: nothing is added where the horizon is low (most places).
SUN_MAX_DEC_DEG = 23.44
# terrain lower than the Sun's true altitude by this no longer hides any of its disk: its semidiameter (0.27 deg)
# plus room for terrestrial refraction; the astronomical refraction near the horizon (0.2-0.5 deg) only lowers the
# threshold further
# The largest semidiameter is 0.2667 * (1 + 0.017) = 0.271 deg (ChaiTables, CalProgram/Zmanimform.frm), which
# leaves 0.23 deg. With at least 0.2 deg of astronomical refraction, that covers a ridge 150 km away up to
# k = 0.77: (k - K_SELECT) * 150 km / (2 R_EARTH) <= 0.43 deg
SUN_CLEAR_DEG = 0.5
SUN_EDGE_PAD_DEG = 1.0      # past the last direction that hides it: the limb's reach (0.27 deg / cos alt) and more
SUN_EXTEND_STEP_DEG = 0.5
SUN_MAX_EXTEND_DEG = 45.0


def _rise_path(lat: float, dec_deg: float, max_alt: float = 45.0) -> list[tuple[float, float]]:
    """(azimuth, altitude) of a body of this declination from its rise up to max_alt (or culmination), deg."""
    phi, dec = math.radians(lat), math.radians(dec_deg)
    cos_h0 = -math.tan(phi) * math.tan(dec)
    if not -1 < cos_h0 < 1:
        return []
    out, H, step = [], -math.acos(cos_h0), math.radians(0.02)
    while H < 0:
        sin_alt = math.sin(phi) * math.sin(dec) + math.cos(phi) * math.cos(dec) * math.cos(H)
        alt = math.degrees(math.asin(max(-1.0, min(1.0, sin_alt))))
        az = math.degrees(math.atan2(-math.cos(dec) * math.sin(H),
                                     math.sin(dec) * math.cos(phi) - math.cos(dec) * math.sin(phi) * math.cos(H))) % 360
        out.append((az, alt))
        if alt >= max_alt:
            break
        H += step
    return out


def _outward_alt(path: list[tuple[float, float]], centre: float, sign: int, az: float):
    """The lowest altitude at which `path` reaches azimuth `az` while moving outwards (sign +1: to larger
    azimuths, -1: smaller) from `centre` (90 sunrise, 270 sunset); None if it never gets there."""
    prev = None
    for a, h in path:
        x = sign * (a - az)
        if prev is not None and prev[0] < 0 <= x:
            return prev[1] + (h - prev[1]) * (-prev[0]) / (x - prev[0])
        prev = (x, h)
    return None


def sun_azimuth_ranges(lat: float, horizon_deg, base: dict | None = None) -> dict:
    """azimuth_ranges(lat), each edge widened while the terrain there hides the Sun on its way out.

    horizon_deg(az: np.ndarray) -> the horizon's (geometric, standard-refraction) angle in degrees at those
    azimuths: the point's own, or for an area the lowest of its spots (the area's earliest sunrise). Only the
    solstice Sun, whose path leaves through an edge, matters there: every other declination crosses those
    azimuths higher up. An edge moves out in SUN_EXTEND_STEP_DEG steps while the terrain stands within
    SUN_CLEAR_DEG of the Sun's altitude there, and SUN_EDGE_PAD_DEG past the last such step; each round asks
    horizon_deg once for every edge still moving."""
    ranges = dict(base or azimuth_ranges(lat))
    edges = []                                    # [side, index (0 lo / 1 hi), sign, path, centre, az]
    for side, centre in (("sunrise", 90.0), ("sunset", 270.0)):
        for dec in (SUN_MAX_DEC_DEG, -SUN_MAX_DEC_DEG):
            path = _rise_path(lat, dec)
            if not path:
                continue
            if side == "sunset":                  # the evening is the morning's mirror image
                path = [((360 - a) % 360, h) for a, h in path]
            a0 = path[0][0]
            sign = 1 if a0 > centre else -1
            idx = 1 if sign > 0 else 0
            if not any(e[0] == side and e[1] == idx for e in edges):
                edges.append([side, idx, sign, [path], centre, ranges[side][idx]])
            else:
                next(e for e in edges if e[0] == side and e[1] == idx)[3].append(path)
    moving = [e for e in edges]
    out = {e[0] + str(e[1]): None for e in edges}  # the last azimuth that hides the Sun, per edge
    while moving:
        probe, alts = [], []
        for e in moving:
            nxt = e[5] + e[2] * SUN_EXTEND_STEP_DEG
            alt = [_outward_alt(p, e[4], e[2], nxt) for p in e[3]]
            alt = [a for a in alt if a is not None]
            if not alt or abs(nxt - ranges[e[0]][e[1]]) > SUN_MAX_EXTEND_DEG:
                e[5] = None
                continue
            probe.append(e)
            alts.append(min(alt))
        moving = [e for e in moving if e[5] is not None]
        if not probe:
            break
        hz = np.asarray(horizon_deg(np.array([e[5] + e[2] * SUN_EXTEND_STEP_DEG for e in probe])), dtype=float)
        for e, alt, h in zip(probe, alts, hz):
            if h < alt - SUN_CLEAR_DEG:             # the Sun clears the terrain here: it was seen before
                moving.remove(e)
            else:
                e[5] += e[2] * SUN_EXTEND_STEP_DEG
                out[e[0] + str(e[1])] = e[5]
    for e in edges:
        last = out[e[0] + str(e[1])]
        if last is not None:
            lo, hi = ranges[e[0]]
            edge = last + e[2] * SUN_EDGE_PAD_DEG
            ranges[e[0]] = (lo, edge) if e[1] else (edge, hi)
    return ranges


def angle_deg_fn(tiles: "Tiles", spots, eyes, ds, floor: float = 0.0, batch=None):
    """horizon_deg for sun_azimuth_ranges: the lowest horizon angle (deg) among `spots` at each azimuth."""
    def f(az):
        best = np.full(len(az), np.inf)
        az = np.asarray(az, float)
        fixed = batch(spots, eyes, az, ds, False) if batch else None
        for i, ((la, lo), h) in enumerate(zip(spots, eyes)):
            best = np.minimum(best, _angles(tiles, la, lo, h, az, ds, floor=floor,
                                            fixed=fixed[i] if fixed is not None else None)[0])
        return np.degrees(best)
    return f


# The Moon's declination reaches the ecliptic's 23.44 deg plus the orbit's 5.145 deg inclination, plus up to
# ~0.15 deg of perturbations (major lunar standstill: about 28.7 deg).
MOON_MAX_DEC_DEG = 28.75
# Over a high horizon the Moon is first seen well above it, and by then it has moved along its slanted path,
# outwards (away from due east / west) at the southern (northern) extreme. The range covers horizons up to
# this high; beyond it the client takes the edge's horizon as continuing.
MOON_MAX_HORIZON_DEG = 10.0


def _moon_drift(lat: float, max_alt: float) -> float:
    """Largest outward azimuth change (deg) of a rising body at the extreme declinations between the
    horizon and max_alt degrees of altitude (exact spherical astronomy, sampled)."""
    phi = math.radians(lat)
    worst = 0.0
    for dec_deg in (MOON_MAX_DEC_DEG, -MOON_MAX_DEC_DEG):
        dec = math.radians(dec_deg)
        def az_alt(H):                                     # hour angle (rad, negative = rising) -> az, alt
            sin_alt = math.sin(phi) * math.sin(dec) + math.cos(phi) * math.cos(dec) * math.cos(H)
            alt = math.asin(max(-1.0, min(1.0, sin_alt)))
            az = math.atan2(-math.cos(dec) * math.sin(H),
                            math.sin(dec) * math.cos(phi) - math.cos(dec) * math.sin(phi) * math.cos(H))
            return math.degrees(az) % 360, math.degrees(alt)
        cos_h0 = -math.tan(phi) * math.tan(dec)
        if not -1 < cos_h0 < 1:
            continue                                       # never rises / never sets here
        H, step = -math.acos(cos_h0), math.radians(0.05)
        az0, _ = az_alt(H)
        for _ in range(4000):                              # climb until max_alt (or culmination)
            H += step
            if H >= 0:
                break
            az, alt = az_alt(H)
            out = (az - az0) if az0 > 90 else (az0 - az)   # outward = away from due east
            worst = max(worst, out)
            if alt >= max_alt:
                break
    return worst


def moon_azimuth_ranges(lat: float, max_horizon_deg: float = MOON_MAX_HORIZON_DEG):
    """{'moonrise': (from, to), 'moonset': (from, to)}: every rise / set direction over the 18.6-year cycle,
    widened so a Moon first seen over a horizon up to max_horizon_deg high is still inside (the drift grows
    with latitude, as the Moon rises at a shallower angle), plus 1 deg and the lit limb's reach."""
    c = math.sin(math.radians(MOON_MAX_DEC_DEG)) / math.cos(math.radians(lat))
    spread = 90.0 if c >= 1 else math.degrees(math.asin(c))
    margin = min(_moon_drift(lat, max_horizon_deg) + 1.3, 179.0 - spread)
    return {"moonrise": (90 - spread - margin, 90 + spread + margin),
            "moonset": (270 - spread - margin, 270 + spread + margin)}


def distance_steps(min_km: float, max_km: float, fine: bool = True, near_step_m: float | None = None,
                   near_km: float = 0.0) -> np.ndarray:
    """~One elevation cell apart nearby, growing with range (coarser for the vantage pre-screen). With
    near_step_m, every near_step_m out to near_km (one cell of the fine near-range data) when fine."""
    out, d = [], max(30.0, min_km * 1000)
    grow, floor = (0.004, 15.0) if fine else (0.015, 40.0)
    while d <= max_km * 1000:
        out.append(d)
        step = max(floor, d * grow)
        if fine and near_step_m and d < near_km * 1000:
            step = near_step_m
        d += step
    return np.array(out)


def steps_for(tiles: "Tiles", min_km: float, max_km: float, fine: bool = True) -> np.ndarray:
    f = tiles.fine
    if f is None:
        return distance_steps(min_km, max_km, fine)
    return distance_steps(min_km, max_km, fine, near_step_m=f.step_m, near_km=f.max_km)


# The AWS "skadi" tiles carry ocean depths (bathymetry) where SRTM has no land: off New York they go to
# -85 m within the tile, -3200 m further out. The line of sight meets the water surface, not the sea
# floor, so heights are raised to sea level. Places really below sea level (Dead Sea, Jordan valley,
# Death Valley, Caspian) keep their heights when the observer stands in one (ground below
# DEPRESSION_M); there the floor is the observer's own ground instead. -20 m lies between the Netherlands'
# lowest polder (Zuidplaspolder, about -6.8 m, land held dry below the sea) and the shallowest of the great
# basins (the Caspian, about -28 m).
DEPRESSION_M = -20.0


def surface_floor(raw_ground: float) -> float:
    """Lowest height the visible surface can have around an observer whose raw tile height is raw_ground."""
    return raw_ground if raw_ground < DEPRESSION_M else 0.0


# Ridge crests between two distance steps (algorithm 4). The steps grow with range (0.4%: 200 m at 50 km, 600 m at
# 150 km, on 30 m data), so a narrow crest between two of them was read lower than it is: on the 1" tiles, against
# 5 m steps, Armon HaNatziv's horizon came out 0.2' low on average and up to 1.3' (sunrise up to ~6 s early), Salt
# Lake City's up to 4' (~21 s). Each direction is therefore re-sampled REFINE_REACH steps either side of its
# REFINE_PEAKS highest local maxima, and of each alternate coefficient's highest point, at REFINE_SAMPLES points
# (15 m apart at 150 km, a metre or less nearby). Two steps, not one: a crest one cell wide can stand between
# samples that only climb (Armon HaNatziv, azimuth 103.7: 0.7' missed with one). Against 5 m steps the worst
# direction is then 0.18' (under 1 s) at all three places checked, for about the same time as before.
REFINE_PEAKS = 3
REFINE_SAMPLES = 81
REFINE_REACH = 2           # steps either side of a window's centre


def _heights_on(tiles: Tiles, plat, plon, d, floor: float):
    """Terrain heights at (plat, plon) for ground distances d (same shape): the fine data within its reach."""
    H = tiles.heights(plat, plon)
    if tiles.fine is not None:
        near = d <= tiles.fine.max_km * 1000
        if near.any():
            Hf = tiles.fine.heights(plat[near], plon[near])
            H[near] = np.where(np.isfinite(Hf), Hf, H[near])
    return np.maximum(H, floor)


def _compiled(tiles) -> "tuple | None":
    """(tiles, fine, sea offset) for the compiled calculation (kernel.py), or None where it isn't built or these
    tiles compute heights their own way."""
    if not kernel.available():
        return None
    offset = 0.0
    if isinstance(tiles, sea.AboveSea):
        tiles, offset = tiles.raw, tiles.offset
    fine = getattr(tiles, "fine", None)
    if getattr(type(tiles), "heights", None) is not Tiles.heights:
        return None
    if fine is not None:
        from zemaneh_shamayim.terrain import dem_layers
        if type(fine).heights is not dem_layers.FineTiles.heights:
            return None
    return tiles, fine, offset


def _angles(tiles: Tiles, lat, lon, h_obs, az, ds, chunk: int = 128, floor: float = 0.0,
            alternates: bool = False, refine: bool = False, compact: bool = False, fixed=None):
    """For each azimuth: (best angle proxy [rad], its distance [m], its terrain height [m]). With alternates,
    also a fourth item: for each azimuth the [(distance, height), ...] of the points that are highest under
    the coefficients of K_ALTERNATES but are not the main one (usually none), and a fifth: the lowest terrain
    height out to the farthest of them (floorM, see the module notes). With refine, crests between the steps
    are found (see REFINE_PEAKS); the coarse pre-screens leave it off."""
    compiled = _compiled(tiles)
    if compiled is not None:
        from zemaneh_shamayim.terrain import dem_layers
        raw, fine, offset = compiled
        out = kernel.angles(raw, lat, lon, h_obs, az, ds, floor=floor, reff=REFF, sea_offset=offset, fine=fine,
                            fine_deg=dem_layers.FINE_CHUNK_DEG, kalt=K_ALTERNATES if alternates else (),
                            kref=K_REFINE if alternates else (), refine=refine, peaks=REFINE_PEAKS,
                            samples=REFINE_SAMPLES, reach=REFINE_REACH, compact=compact, fixed=fixed)
        if out is not None:
            return out if alternates else out[:3]
    best_a, best_d, best_h = np.empty(len(az)), np.empty(len(az)), np.empty(len(az))
    alts: list[list[tuple[float, float]]] = [[] for _ in range(len(az))]
    lows = np.empty(len(az))
    n = len(ds)
    for s in range(0, len(az), chunk):                   # in chunks, to keep memory small
        a = az[s:s + chunk]
        plat, plon = destinations(lat, lon, a, ds)
        H = _heights_on(tiles, plat, plon, np.broadcast_to(ds, plat.shape), floor)
        rise = (H - h_obs) / ds[None, :]
        ang = rise - ds[None, :] / (2 * REFF)
        rows = np.arange(len(a))
        kcs = K_ALTERNATES if alternates else ()
        if refine and n >= 3:
            # the windows: around the highest local maxima under standard refraction, and each alternate's highest
            peak = np.full(ang.shape, -np.inf)
            inner = (ang[:, 1:-1] >= ang[:, :-2]) & (ang[:, 1:-1] >= ang[:, 2:])
            peak[:, 1:-1] = np.where(inner, ang[:, 1:-1], -np.inf)
            peak[:, 0], peak[:, -1] = ang[:, 0], ang[:, -1]
            top = np.argsort(-peak, axis=1)[:, :REFINE_PEAKS]
            centres = [top] + [np.argmax(rise - ds[None, :] * ((1 - kc) / (2 * R_EARTH)), axis=1)[:, None]
                               for kc in (K_REFINE if alternates else ())]
            centres = np.sort(np.concatenate(centres, axis=1), axis=1)     # (rows, windows)
            # many coefficients share a highest step: sample each window once (rows with fewer repeat their last)
            first = np.ones(centres.shape, bool)
            first[:, 1:] = centres[:, 1:] != centres[:, :-1]
            count = first.sum(axis=1)
            packed = np.take_along_axis(centres, np.argsort(~first, axis=1, kind="stable"), axis=1)
            slot = np.minimum(np.arange(count.max())[None, :], count[:, None] - 1)
            centres = np.take_along_axis(packed, slot, axis=1)
            lo, hi = ds[np.clip(centres - REFINE_REACH, 0, n - 1)], ds[np.clip(centres + REFINE_REACH, 0, n - 1)]
            f = np.linspace(0.0, 1.0, REFINE_SAMPLES)
            dr = (lo[:, :, None] + (hi - lo)[:, :, None] * f[None, None, :]).reshape(len(a), -1)
            # destinations for each row's own distances
            p1, l1 = math.radians(lat), math.radians(lon)
            ar, dd = np.radians(a)[:, None], dr / R_EARTH
            sp2 = math.sin(p1) * np.cos(dd) + math.cos(p1) * np.sin(dd) * np.cos(ar)
            rlat = np.degrees(np.arcsin(np.clip(sp2, -1, 1)))
            rlon = np.degrees(l1 + np.arctan2(np.sin(ar) * np.sin(dd) * math.cos(p1), np.cos(dd) - math.sin(p1) * sp2))
            Hr = _heights_on(tiles, rlat, rlon, dr, floor)
            rise_r = (Hr - h_obs) / dr
        else:
            dr = Hr = rise_r = None

        def pick(coef_term, sub=rows):
            """(angle, distance, height) of the highest point under this curvature term, coarse and refined,
            for the directions `sub` of the chunk."""
            v = (rise if sub is rows else rise[sub]) - ds[None, :] * coef_term
            k = np.argmax(v, axis=1)
            at = np.arange(len(sub))
            val, d, h = v[at, k], ds[k], H[sub, k]
            if dr is not None:
                vr = (rise_r if sub is rows else rise_r[sub]) - (dr if sub is rows else dr[sub]) * coef_term
                kr = np.argmax(vr, axis=1)
                better = vr[at, kr] > val
                val = np.where(better, vr[at, kr], val)
                d = np.where(better, dr[sub, kr], d)
                h = np.where(better, Hr[sub, kr], h)
            return val, d, h

        def every_alternate():
            """(distance, height) of the highest point for every coefficient in kcs: arrays (len(kcs), directions).
            The winner's distance never falls as k rises, so where two coefficients share it, so do all between
            them: halve the range only where they differ."""
            da, ha = np.empty((len(kcs), len(a))), np.empty((len(kcs), len(a)))

            def at(i, sub):
                _, da[i, sub], ha[i, sub] = pick((1 - kcs[i]) / (2 * R_EARTH), sub if len(sub) < len(a) else rows)

            def between(i, j, sub):
                same = da[i, sub] == da[j, sub]
                flat = sub[same]
                da[i + 1:j, flat], ha[i + 1:j, flat] = da[i, flat], ha[i, flat]
                sub = sub[~same]
                if j - i < 2 or not len(sub):
                    return
                m = (i + j) // 2
                at(m, sub)
                between(i, m, sub)
                between(m, j, sub)

            at(0, rows)
            at(len(kcs) - 1, rows)
            between(0, len(kcs) - 1, rows)
            return da, ha

        best_a[s:s + chunk], best_d[s:s + chunk], best_h[s:s + chunk] = pick(1 / (2 * REFF))
        if alternates:
            for da, ha in zip(*every_alternate()):
                for r in range(len(a)):
                    d0 = best_d[s + r]
                    # the same crest as the main point (within two steps of it) is no alternative, nor is a point at
                    # the floor (sea level): the calculator's sea horizon covers it
                    if abs(da[r] - d0) <= 2 * max(15.0, 0.004 * d0) or ha[r] <= floor:
                        continue
                    pt = (float(da[r]), float(ha[r]))
                    if pt not in alts[s + r]:
                        alts[s + r].append(pt)
            for r in range(len(a)):
                far = max([best_d[s + r]] + [d for d, _ in alts[s + r]])
                lows[s + r] = H[r, ds <= far].min()
    if alternates:
        return best_a, best_d, best_h, alts, lows
    return best_a, best_d, best_h


class _Profile(NamedTuple):
    """Rounded crest pairs in azimuth order. first indexes each main crest."""
    az: list
    d: np.ndarray
    h: np.ndarray
    first: np.ndarray
    lows: np.ndarray

    def entries(self):
        out = []
        for i, start in enumerate(self.first):
            end = self.first[i + 1] if i + 1 < len(self.az) else len(self.d)
            q = {"azimuthDeg": self.az[i], "distanceKm": float(self.d[start]),
                 "heightM": float(self.h[start]), "floorM": round(float(self.lows[i]), 1)}
            if end > start + 1:
                q["alternates"] = [[float(self.d[k]), float(self.h[k])] for k in range(start + 1, end)]
            out.append(q)
        return out


def _profile(angles, az):
    _, dist, hgt, first, lows = angles
    if isinstance(first, list):  # NumPy fallback returns lists of alternate pairs
        alts = first
        first = np.cumsum([0] + [1 + len(a) for a in alts[:-1]])
        dist, hgt = np.array([pt for d, h, a in zip(dist, hgt, alts) for pt in ((d, h), *a)]).T
    # Selection uses the same decimal rounding as the wire format. np.round
    # differs at half steps, enough to change the winner of a close tie.
    d = np.array([round(x / 1000, 3) for x in dist.tolist()])
    h = np.array([round(x, 1) for x in hgt.tolist()])
    return _Profile(az, d, h, first, lows)


def _observer(tiles, lat, lon, eye, height, floor):
    raw = tiles.ground(lat, lon)
    floor = surface_floor(raw) if floor is None else floor
    ground = max(raw, floor)
    h_obs = height if height is not None else ground + eye
    out = {"lat": round(lat, 6), "lon": round(lon, 6), "ground": round(ground, 1), "height": round(h_obs, 1),
           "groundM": round(raw, 1)}
    return out, h_obs, floor


def horizon_for_point(tiles: Tiles, lat: float, lon: float, *, eye: float = EYE_M, height: float | None = None,
                      min_km: float = 1.0, max_km: float = 150.0, az_step: float = 0.1,
                      sides=("sunrise", "sunset"), az_ranges: dict | None = None,
                      floor: float | None = None, _sampling=None) -> dict:
    out, h_obs, floor = _observer(tiles, lat, lon, eye, height, floor)
    ds = _sampling[0] if _sampling else steps_for(tiles, min_km, max_km, fine=True)
    ranges = az_ranges or azimuth_ranges(lat)
    for side in sides:
        if _sampling:
            az, rounded = _sampling[1][side]
            angles = _angles(tiles, lat, lon, h_obs, az, ds, floor=floor, alternates=True, refine=True, compact=True)
            out[side] = _profile(angles, rounded)
            continue
        lo, hi = ranges[side]
        az = np.arange(lo, hi + 1e-9, az_step)
        _, dist, hgt, alts, lows = _angles(tiles, lat, lon, h_obs, az, ds, floor=floor, alternates=True, refine=True)
        out[side] = []
        for a, d, h, al, lo_ in zip(az, dist, hgt, alts, lows):
            e = {"azimuthDeg": round(float(a) % 360, 2), "distanceKm": round(float(d) / 1000, 3),
                 "heightM": round(float(h), 1), "floorM": round(float(lo_), 1)}
            if al:
                e["alternates"] = [[round(dd / 1000, 3), round(hh, 1)] for dd, hh in al]
            out[side].append(e)
    return out


M_PER_DEG = 111194.9


def horizon_tiles(ends: list[tuple[float, float]], max_km: float, moon: bool = False) -> set[tuple[int, int]]:
    """The 1x1 degree tiles (lat_i, lon_i) a horizon's rays cross: from each of `ends` (the vantage points'
    extremes, or the point itself), out to max_km over the year's sunrise and sunset directions (and the
    Moon's, with moon) at the first end's latitude: ~9 tiles for a 150 km horizon rather than the ~15 of the
    whole circle. Rays are sampled every 0.5 deg and 2 km."""
    lat0 = ends[0][0]
    ranges = list(azimuth_ranges(lat0).values()) + (list(moon_azimuth_ranges(lat0).values()) if moon else [])
    az = np.concatenate([np.arange(lo, hi + 0.5, 0.5) for lo, hi in ranges])
    d = np.arange(0.0, max_km * 1000 + 1, 2000.0)
    out: set[tuple[int, int]] = set()
    for la, lo in ends:
        plat, plon = destinations(la, lo, az, d)
        out |= set(zip(np.floor(plat).astype(int).ravel().tolist(),
                       np.floor((plon + 180) % 360 - 180).astype(int).ravel().tolist()))
    return out


def area_ends(lat: float, lon: float, radius_km: float = 0.0, bbox=None) -> list[tuple[float, float]]:
    """The points horizon_tiles() starts rays from for a point, a radius or a box: the centre and the extremes."""
    if bbox is not None:
        s, w, n, e = bbox
        return [((s + n) / 2, (w + e) / 2), (s, w), (s, e), (n, w), (n, e)]
    r = radius_km / M_PER_DEG * 1000
    rx = r / max(0.05, math.cos(math.radians(lat)))
    return [(lat, lon)] + ([(lat + r, lon), (lat - r, lon), (lat, lon + rx), (lat, lon - rx)] if r > 0 else [])


def candidate_grid(lat: float, lon: float, *, radius_km: float = 0.0, bbox=None, grid_m: float = 100.0):
    """Grid of candidate spots: within radius_km of (lat, lon), or inside bbox (south, west, north, east).
    Local flat approximation; fine at neighbourhood scale."""
    kx = M_PER_DEG * math.cos(math.radians(lat))
    if bbox is not None:
        s, w, n, e = bbox
        ny, nx = int((n - s) * M_PER_DEG // grid_m), int((e - w) * kx // grid_m)
        # centre the grid in the box so its edges are covered evenly
        oy = ((n - s) * M_PER_DEG - ny * grid_m) / 2
        ox = ((e - w) * kx - nx * grid_m) / 2
        return [(s + (oy + iy * grid_m) / M_PER_DEG, w + (ox + ix * grid_m) / kx)
                for iy in range(ny + 1) for ix in range(nx + 1)]
    n = int(radius_km * 1000 // grid_m)
    return [(lat + iy * grid_m / M_PER_DEG, lon + ix * grid_m / kx)
            for iy in range(-n, n + 1) for ix in range(-n, n + 1)
            if math.hypot(ix * grid_m, iy * grid_m) <= radius_km * 1000 + 1e-6]


def _area_box(lat: float, lon: float, radius_km: float, bbox):
    """(south, west, north, east) of the area: bbox, or the square around the radius circle."""
    if bbox is not None:
        return tuple(bbox)
    kx = M_PER_DEG * math.cos(math.radians(lat))
    dy, dx = radius_km * 1000 / M_PER_DEG, radius_km * 1000 / kx
    return lat - dy, lon - dx, lat + dy, lon + dx


def mosaic_squares(lat: float, lon: float, *, radius_km: float = 0.0, bbox=None,
                   mosaic_km: float = MOSAIC_KM) -> int:
    """How many squares peak_candidates cuts the area into: the most peaks it can find there."""
    s, w, n, e = _area_box(lat, lon, radius_km, bbox)
    kx = M_PER_DEG * math.cos(math.radians(lat))
    return (max(1, math.ceil((n - s) * M_PER_DEG / (mosaic_km * 1000) - 1e-9))
            * max(1, math.ceil((e - w) * kx / (mosaic_km * 1000) - 1e-9)))


def dem_step_deg(tiles: Tiles, lat: float, lon: float) -> float:
    """The spacing (degrees) of the heights people stand on at (lat, lon): the fine data's where there is
    any, else the elevation tile's own (1 arcsecond for SRTM / skadi)."""
    if tiles.fine is not None:
        return float(tiles.fine.step)
    a = tiles.tile(math.floor(lat), math.floor(lon))
    return 1.0 / (a.shape[0] - 1) if a is not None else 1.0 / 3600


def peak_candidates(tiles: Tiles, lat: float, lon: float, *, radius_km: float = 0.0, bbox=None,
                    floor: float = 0.0, mosaic_km: float = MOSAIC_KM, reach: float = PEAK_REACH,
                    max_peaks: int | None = None, step_deg: float | None = None,
                    observers: ObserverMask | None = None):
    """The area's vantage spots, found as ChaiTables' Mosaic Search finds them (see MOSAIC_KM): its heights
    sampled at the terrain's own spacing (dem_step_deg), squares mosaic_km on a side from its south-west
    corner, the highest dry point of each square, kept when it is a true peak and the higher of any two within
    reach * mosaic_km. The area's single highest point is always kept, even where higher land just outside it
    makes it a slope: it is the highest place the area has. With max_peaks, the highest max_peaks (for
    callers that need a bound; ChaiTables' Mosaic Search has none, and vantage_search sets none).

    Returns ([(lat, lon)], ground heights): highest first."""
    s, w, n, e = _area_box(lat, lon, radius_km, bbox)
    kx = M_PER_DEG * math.cos(math.radians(lat))
    step = step_deg or dem_step_deg(tiles, lat, lon)
    mlat, mlon = mosaic_km * 1000 / M_PER_DEG, mosaic_km * 1000 / kx
    ny, nx = (max(1, math.ceil((n - s) / mlat - 1e-9)), max(1, math.ceil((e - w) / mlon - 1e-9)))
    lats = np.arange(s, n + step / 2, step)
    lons = np.arange(w, e + step / 2, step)
    row_of = np.minimum(((lats - s) / mlat).astype(int), ny - 1)
    col_of = np.minimum(((lons - w) / mlon).astype(int), nx - 1)
    tops = []                                     # (height, lat, lon) of each square, in ChaiTables' order
    for iy in range(ny):
        la = lats[row_of == iy]
        if not len(la):
            continue
        LA, LO = np.meshgrid(la, lons, indexing="ij")
        H = tiles.ground_heights(LA.ravel(), LO.ravel()).reshape(LA.shape)
        ok = H >= floor - DRY_TOLERANCE_M         # not in the sea / a bay (as vantage_search's spots)
        if bbox is None:
            ok &= np.hypot((LA - lat) * M_PER_DEG, (LO - lon) * kx) <= radius_km * 1000 + 1e-6
        if observers is not None:
            for row, y in zip(ok, la):
                row &= observers.row(y, lons)
        H = np.where(ok, H, -np.inf)
        for ix in range(nx):
            cols = np.where(col_of == ix)[0]
            if not len(cols):
                continue
            sub = H[:, cols]
            k = int(np.argmax(sub))
            r, c = divmod(k, sub.shape[1])
            if np.isfinite(sub[r, c]):
                tops.append((float(sub[r, c]), float(la[r]), float(lons[cols[c]])))
    if not tops:
        return [], np.array([])
    best = max(tops)
    # the true-peak check: nothing higher along the square's east-west and north-south lines through it
    k = np.arange(1, math.floor(reach * mosaic_km * 1000 / (step * M_PER_DEG)) + 1)
    kl = np.arange(1, math.floor(reach * mosaic_km * 1000 / (step * kx)) + 1)
    valid = []
    for h, la, lo in tops:
        ys = np.concatenate([la + k * step, la - k * step, np.full(2 * len(kl), la)])
        xs = np.concatenate([np.full(2 * len(k), lo), lo + kl * step, lo - kl * step])
        if observers is not None:
            eligible = observers.points(ys, xs)
            ys, xs = ys[eligible], xs[eligible]
        if not len(ys) or tiles.ground_heights(ys, xs).max() <= h:
            valid.append((h, la, lo))
    # the uniqueness check: of two peaks nearer than reach * mosaic_km, the higher (the earlier on a tie)
    kept: list = []
    for h, la, lo in valid:
        near = [j for j, (_, a, b) in enumerate(kept)
                if math.hypot((a - la) * M_PER_DEG, (b - lo) * kx) < reach * mosaic_km * 1000]
        if not near:
            kept.append((h, la, lo))
        elif h > kept[near[0]][0]:
            kept[near[0]] = (h, la, lo)
    if best not in kept:
        kept.append(best)
    kept.sort(key=lambda t: -t[0])
    if max_peaks:
        kept = kept[:max_peaks]
    return [(la, lo) for _, la, lo in kept], np.array([h for h, _, _ in kept])


def lowest_spots(horizons: list[dict], side: str) -> dict[int, list[float]]:
    """{index: azimuths where it is the lowest} of the horizons that are the lowest at some azimuth for some
    refraction coefficient (K_SELECT or one of K_REFINE), each by its highest point there, alternates counted.

    All are compared in the directions of the first spot: the vertical of a spot s metres away towards bearing
    B leans s/R * cos(azimuth - B) towards the azimuth, and the Sun stands that much higher there (as in
    moon_horizon)."""
    lat0, lon0 = horizons[0]["lat"], horizons[0]["lon"]
    ref = horizons[0][side]
    az = ref.az if isinstance(ref, _Profile) else [q["azimuthDeg"] for q in ref]              # the same azimuths for every spot
    north, east = np.cos(np.radians(az)), np.sin(np.radians(az))
    curve = np.array([(1 - k) / (2 * R_EARTH) for k in (K_SELECT, *K_REFINE)])[:, None]
    low = np.full((len(curve), len(az)), np.inf)
    who = np.zeros(low.shape, dtype=int)
    for i, hz in enumerate(horizons):
        entries = hz[side]
        lean = (math.radians(hz["lat"] - lat0) * north
                + math.radians((hz["lon"] - lon0 + 180) % 360 - 180) * math.cos(math.radians(lat0)) * east)
        if isinstance(entries, _Profile):
            d, h, first = entries.d, entries.h, entries.first
        else:
            first = np.cumsum([0] + [1 + len(q.get("alternates", ())) for q in entries[:-1]])
            d, h = np.array([pt for q in entries for pt in ((q["distanceKm"], q["heightM"]), *q.get("alternates", ()))]).T
        d = d * 1000
        ang = np.maximum.reduceat((h - hz["height"]) / d - d * curve, first, axis=1) - lean
        lower = ang < low
        low[lower], who[lower] = ang[lower], i
    return {int(i): [az[j] for j in np.flatnonzero((who == i).any(axis=0))] for i in np.unique(who)}


def vantage_search(tiles: Tiles, lat: float, lon: float, radius_km: float = 0.0, *, bbox=None, polygons=None,
                   grid_m: float = 100.0, eye: float = EYE_M, min_km: float = 1.0, max_km: float = 150.0,
                   max_candidates: int | None = None, moon: bool = False, moon_percentile: float = 90.0,
                   all_spots: bool = False, progress=None, threads: int = 1, solar=None) -> dict:
    """Spots within radius_km of (lat, lon), or inside bbox (south, west, north, east), whose horizon is
    the lowest in some sunrise / sunset direction for some refraction (lowest_spots), each with its full horizon
    (every direction of the area's ranges, uncut) and the azimuths where it is the lowest (wins): the client
    takes the earliest sunrise and latest sunset among them, as ChaiTables takes among its vantage points.

    The candidates are every dry spot of a grid_m grid (widened until max_candidates fit) and the area's peaks
    (peak_candidates, as ChaiTables' Mosaic Search finds them): the grid finds a lower spot facing a gap in the
    horizon, the peaks the summits a grid steps over. Every candidate's horizon is computed in full
    (horizon_for_point: every 0.1 degree, the full distance steps with the crests refined), and a spot is kept
    when its horizon is the lowest at one of those azimuths. A coarser screen (0.5 degree, coarse distances)
    misses narrow gaps and the exact tops of near ridges, and cutting a kept spot's horizon to where it wins
    drops it where, by its own height's refraction, it still sees the Sun first: both put the result seconds
    to tens of seconds from tracing every spot (docs/how-it-works.md, Areas).
    With moon, also the composite moon horizon at moon_percentile (see moon_horizon), over the grid alone: the
    Moon uses the area's grid. When no dry grid sample qualifies, use the eligible peaks.
    polygons restricts observers only. Terrain outside the area can still block the view.
    all_spots: every candidate with its full horizon, kept or not (for checking the choice against them all:
    make_horizon.py --all-spots).
    progress: called as progress(done, total) after each candidate is traced (make_horizon.py shows it).
    threads: how many spots are traced at once, where the compiled calculation is used (kernel.py; numpy holds
    Python's lock, so threads gain nothing there). The answer is the same for any number."""
    floor = surface_floor(tiles.ground(lat, lon))
    grid = candidate_grid(lat, lon, radius_km=radius_km, bbox=bbox, grid_m=grid_m)
    while max_candidates and len(grid) > max_candidates:
        grid_m *= math.sqrt(len(grid) / max_candidates) * 1.02
        grid = candidate_grid(lat, lon, radius_km=radius_km, bbox=bbox, grid_m=grid_m)
    observers = ObserverMask(polygons) if polygons is not None else None
    if observers is not None and grid:
        eligible = observers.points(*np.asarray(grid).T)
        grid = [spot for spot, keep in zip(grid, eligible) if keep]
    graw = tiles.ground_heights(np.array([c[0] for c in grid]), np.array([c[1] for c in grid])) \
        if grid else np.array([])
    # spots in the sea / a bay (below sea level where the area isn't a depression) can't be stood on
    dry = graw >= floor - DRY_TOLERANCE_M
    if observers is not None or dry.any():
        grid, graw = [c for c, k in zip(grid, dry) if k], graw[dry]
    peaks, praw = peak_candidates(tiles, lat, lon, radius_km=radius_km, bbox=bbox, floor=floor,
                                  observers=observers)
    cands, raw = list(grid) + list(peaks), np.concatenate([graw, praw]) if len(praw) else graw
    if not cands:
        if observers is not None:              # a sliver, or an outline off its land
            log.warning("no dry spot inside the area's outline around %.4f, %.4f: its whole box searched", lat, lon)
            return vantage_search(tiles, lat, lon, radius_km, bbox=bbox, grid_m=grid_m, eye=eye, min_km=min_km,
                                  max_km=max_km, max_candidates=max_candidates, moon=moon,
                                  moon_percentile=moon_percentile, all_spots=all_spots, progress=progress,
                                  threads=threads, solar=solar)
        grid, graw = [(lat, lon)], np.array([tiles.ground(lat, lon)])
        cands, raw = grid, graw
    # Only the observer grid is needed again when adding lunar profiles to a
    # complete solar result from the same terrain and algorithm.
    if solar is None:
        points = _solar_points(tiles, lat, cands, raw, floor, eye, min_km, max_km, observers,
                               all_spots, progress, threads)
    else:
        points = solar["points"]
    out = {"candidates": len(cands), "gridM": round(grid_m, 1), "peaks": len(peaks), "mosaicKm": MOSAIC_KM,
           "fullHorizons": True, "points": points}
    if moon:
        if not grid:  # a narrow area may have only DEM samples
            grid, graw = peaks, praw
        out["moon"] = moon_horizon(tiles, lat, lon, grid, np.maximum(graw, floor) + eye, floor=floor,
                                   min_km=min_km, max_km=max_km, percentile=moon_percentile)
    return out


def _solar_points(tiles, lat, cands, raw, floor, eye, min_km, max_km, observers, all_spots, progress, threads):
    compiled = _compiled(tiles)
    gpu = kernel.area_sampler() if compiled and not all_spots and len(cands) >= 16 else None
    with contextlib.ExitStack() as stack:
        pool = None
        if threads > 1 and compiled:
            pool = ThreadPoolExecutor(min(threads, len(cands)))
            stack.callback(pool.shutdown, cancel_futures=True)
        batch = None
        if gpu:
            from zemaneh_shamayim.terrain import dem_layers
            cache = stack.enter_context(gpu.resident())

            def batch(spots, eyes, az, ds, profiles):
                if kernel.area_sampler() is not gpu:
                    return None
                if gpu.trace_batch is not None:
                    return gpu.trace_batch(cache, compiled, spots, eyes, az, ds, floor, profiles)
                try:
                    return kernel.area_fixed(gpu, cache, compiled, spots, az, ds, floor,
                                             dem_layers.FINE_CHUNK_DEG, pool, threads, SEARCH_GATE)
                except MemoryError:
                    log.warning("Insufficient memory for batched heights, tracing individually")
                    return None

        return _solar_search(tiles, lat, cands, raw, floor, eye, min_km, max_km, observers,
                             all_spots, progress, pool, batch)


def _solar_search(tiles, lat, cands, raw, floor, eye, min_km, max_km, observers, all_spots, progress, pool, batch):
    grounds = np.maximum(raw, floor)
    ds_coarse = steps_for(tiles, min_km, max_km, fine=False)
    # the area's earliest sunrise / latest sunset is over its lowest horizon: widen where even that hides the Sun
    options = {"batch": batch} if batch else {}
    ranges = sun_azimuth_ranges(lat, angle_deg_fn(tiles, cands, grounds + eye, ds_coarse, floor, **options))

    sampling = None
    if not all_spots:
        directions = {}
        for side, (lo, hi) in ranges.items():
            az = np.arange(lo, hi + 1e-9, 0.1)
            directions[side] = az, [round(float(a) % 360, 2) for a in az]
        sampling = steps_for(tiles, min_km, max_km, fine=True), directions

    def trace(spot):
        with SEARCH_GATE:
            return horizon_for_point(tiles, spot[0], spot[1], eye=eye, min_km=min_km, max_km=max_km,
                                     az_ranges=ranges, floor=floor, _sampling=sampling)

    full = []
    if batch:
        horizons = _batch_horizons(tiles, cands, floor, eye, sampling, pool, batch)
    else:
        horizons = pool.map(trace, cands) if pool else map(trace, cands)
    for hz in horizons:
        full.append(hz)
        if progress:
            progress(len(full), len(cands))
    wins: dict[int, dict] = {}
    for side in ranges:
        for p, azs in lowest_spots(full, side).items():
            wins.setdefault(p, {})[side] = _ranges(azs, 0.1)
    # each kept spot with both sides whole: apps from before the split by event (horizon_pack.py's needed=1) trace
    # them all. Before algorithm 8 one lowest only at sunset could still see the Sun rise first
    points = []
    for p in (range(len(full)) if all_spots else wins):
        hz = full[p]
        if sampling:
            for side in ranges:
                hz[side] = hz[side].entries()
        if observers is not None:  # coordinate rounding can move a point across the boundary
            hz["lat"], hz["lon"] = cands[p]
        hz["wins"] = wins.get(p, {})
        points.append(hz)
    points.sort(key=lambda q: -sum(((b - a) % 360) for r in q["wins"].values() for a, b in r))
    return points


def _batch_horizons(tiles, cands, floor, eye, sampling, pool, batch):
    ds, directions = sampling
    # Bound the host array of fixed heights to 1 GiB, one side at a time.
    per_side = max(len(az) for az, _ in directions.values()) * len(ds) * 8
    limit = max(1, min(256, (1 << 30) // max(per_side, 1)))
    for start in range(0, len(cands), limit):
        spots = cands[start:start + limit]
        rows, heights, _ = zip(*(_observer(tiles, la, lo, eye, None, floor) for la, lo in spots))
        for side, (az, rounded) in directions.items():
            fixed = batch(spots, heights, az, ds, True)

            def finish(i):
                la, lo = spots[i]
                with SEARCH_GATE:
                    angles = _angles(tiles, la, lo, heights[i], az, ds, floor=floor, alternates=True,
                                     refine=True, compact=True, fixed=fixed[i] if fixed is not None else None)
                    return _profile(angles, rounded)

            indices = range(len(spots))
            profiles = pool.map(finish, indices) if pool else map(finish, indices)
            for row, profile in zip(rows, profiles):
                row[side] = profile
            del fixed
        yield from rows


def _offsets(lat0: float, lon0: float, spots):
    """Distance (m) and bearing (deg) of each spot from (lat0, lon0); local flat approximation."""
    kx = M_PER_DEG * math.cos(math.radians(lat0))
    dx = np.array([(lo - lon0) * kx for _, lo in spots])
    dy = np.array([(la - lat0) * M_PER_DEG for la, _ in spots])
    return np.hypot(dx, dy), np.degrees(np.arctan2(dx, dy))


def moon_horizon(tiles: Tiles, lat0: float, lon0: float, spots, heights, *, floor: float = 0.0,
                 min_km: float = 1.0, max_km: float = 150.0, percentile: float = 90.0,
                 az_step: float = 0.1, coarse_step: float = 0.5) -> dict:
    """Composite moonrise / moonset horizon of an area, seen from the reference point (lat0, lon0).

    spots: [(lat, lon)], heights: eye heights above sea level. At each coarse azimuth the spots are ranked
    by horizon height in the reference frame (their own horizon minus the tilt of their zenith towards
    that azimuth), and the one at `percentile` ("higher": a real spot, at or above it) is taken; each fine
    azimuth then uses the spot taken for the nearest coarse azimuth, traced at full resolution.

    Entries: {azimuthDeg, distanceKm, heightM (terrain point), observerM (that spot's eye height), tiltDeg}.
    The client's elevation for an entry is geometricElevation(observerM, heightM, distance) - tiltDeg."""
    heights = np.asarray(heights, dtype=float)
    dist, bearing = _offsets(lat0, lon0, spots)
    ranges = moon_azimuth_ranges(lat0)
    ds_coarse = steps_for(tiles, min_km, max_km, fine=False)
    ds_fine = steps_for(tiles, min_km, max_km, fine=True)
    out = {"lat": round(lat0, 6), "lon": round(lon0, 6), "percentile": percentile, "spots": len(spots)}
    used = set()
    for side, (lo, hi) in ranges.items():
        fine = np.arange(lo, hi + 1e-9, az_step)
        if len(spots) == 1:
            pick = np.zeros(len(fine), dtype=int)
        else:
            coarse = np.arange(lo, hi + 1e-9, coarse_step)
            prof = np.empty((len(spots), len(coarse)))
            for k, ((la, lo_), h) in enumerate(zip(spots, heights)):
                prof[k] = _angles(tiles, la, lo_, h, coarse, ds_coarse, floor=floor)[0]
            # in the reference frame: a spot's zenith leans towards its bearing, so the Moon stands higher
            # (its horizon is effectively lower) in that direction
            tilt = (dist[:, None] / R_EARTH) * np.cos(np.radians(coarse[None, :] - bearing[:, None]))
            eff = prof - tilt
            target = np.percentile(eff, percentile, axis=0, method="higher")
            chosen = np.argmin(np.abs(eff - target[None, :]), axis=0)     # the spot at the percentile
            nearest = np.clip(np.rint((fine - lo) / coarse_step).astype(int), 0, len(coarse) - 1)
            pick = chosen[nearest]
        entries = [None] * len(fine)
        for k in np.unique(pick):
            idx = np.where(pick == k)[0]
            la, lo_ = spots[k]
            _, d, hgt = _angles(tiles, la, lo_, heights[k], fine[idx], ds_fine, floor=floor, refine=True)
            t = math.degrees(dist[k] / R_EARTH) * np.cos(np.radians(fine[idx] - bearing[k]))
            for j, a, dd, hh, tt in zip(idx, fine[idx], d, hgt, t):
                entries[j] = {"azimuthDeg": round(float(a) % 360, 2), "distanceKm": round(float(dd) / 1000, 3),
                              "heightM": round(float(hh), 1), "observerM": round(float(heights[k]), 1),
                              "tiltDeg": round(float(tt), 5)}
            used.add(int(k))
        out[side] = entries
    out["spotsUsed"] = len(used)
    return out


def _in_range(a: float, lo: float, hi: float) -> bool:
    return ((a - lo) % 360) <= ((hi - lo) % 360)


def _ranges(azs: list[float], step: float):
    """Sorted azimuths -> [[from, to], ...] merged ranges, widened by one step on each side."""
    azs = sorted(azs)
    out = [[azs[0], azs[0]]]
    for a in azs[1:]:
        if a - out[-1][1] <= step * 1.5:
            out[-1][1] = a
        else:
            out.append([a, a])
    return [[round((a - step) % 360, 2), round((b + step) % 360, 2)] for a, b in out]


def horizon_set(tiles: Tiles, lat: float | None = None, lon: float | None = None, *, radius_km: float = 0.0,
                bbox=None, polygons=None, grid_m: float = 100.0, eye: float = EYE_M, height: float | None = None,
                min_km: float = 1.0, max_km: float = 150.0, max_candidates: int | None = None,
                moon: bool = False, moon_percentile: float = 90.0, base: dict | None = None,
                all_spots: bool = False, progress=None, threads: int = 1, solar=None) -> dict:
    """What the API returns: the exact point, or the vantage winners within radius_km of it or inside
    bbox (south, west, north, east; lat / lon then default to the box centre). With moon, also the
    moonrise / moonset sides (vantage mode: the spots at moon_percentile of horizon height).
    With base ({"settings": terrain_base.settings(...), "non_bare": fn(lat_i, lon_i) -> fraction or None,
    "key": str, "store": folder of built surfaces, "revs": fn(tiles) -> str}), every point also gets the base level's candidates (terrain_base.annotate)."""
    if bbox is not None:
        s_, w, n, e = bbox
        if not (s_ < n and w < e):
            raise ValueError("bbox must be south,west,north,east with south < north and west < east")
        lat = (s_ + n) / 2 if lat is None else lat
        lon = (w + e) / 2 if lon is None else lon
    params = {"lat": lat, "lon": lon, "radiusKm": radius_km, "bbox": list(bbox) if bbox else None,
              "gridM": grid_m, "eyeM": eye, "heightM": height, "minKm": min_km, "maxKm": max_km}
    if moon:                                     # only when asked, so the sun-only output is unchanged
        params["moon"] = True
        params["moonPercentile"] = moon_percentile
    tiles = sea.view(tiles, lat, lon)                 # heights counted from the measured sea, where there is one
    if solar is not None and (not moon or all_spots or (radius_km <= 0 and bbox is None)):
        raise ValueError("solar reuse requires a Moon area request")
    if radius_km <= 0 and bbox is None:
        fl = surface_floor(tiles.ground(lat, lon))
        h_obs = height if height is not None else max(tiles.ground(lat, lon), fl) + eye
        r = sun_azimuth_ranges(lat, angle_deg_fn(tiles, [(lat, lon)], [h_obs],
                                                 steps_for(tiles, min_km, max_km, fine=False), fl))
        hz = horizon_for_point(tiles, lat, lon, eye=eye, height=height, min_km=min_km, max_km=max_km, az_ranges=r)
        hz["wins"] = {s: [[round(a % 360, 2), round(b % 360, 2)]] for s, (a, b) in r.items()}
        res = {"mode": "point", "points": [hz]}
        if moon:
            fl = surface_floor(tiles.ground(lat, lon))
            res["moon"] = moon_horizon(tiles, lat, lon, [(lat, lon)], [hz["height"]], floor=fl,
                                       min_km=min_km, max_km=max_km, percentile=moon_percentile)
    else:
        res = {"mode": "vantage", **vantage_search(tiles, lat, lon, radius_km, bbox=bbox, polygons=polygons,
                                                   grid_m=grid_m, eye=eye,
                                                   min_km=min_km, max_km=max_km, max_candidates=max_candidates,
                                                   moon=moon, moon_percentile=moon_percentile,
                                                   all_spots=all_spots, progress=progress, threads=threads, solar=solar)}
        if all_spots:
            params["allSpots"] = True
    if base is not None:
        # reused points have their base level, except where its terrain couldn't be read when they were made
        add_base(tiles, lat, lon, res["points"] if solar is None else
                 [hz for hz in res["points"] if base_failed(hz)], base)
    res["params"] = params
    res["seaTiles"] = sorted(tiles.sea_tiles.union(solar["seaTiles"]) if solar is not None else tiles.sea_tiles)
    return res


BASE_FAILED = "terrain unavailable"      # a base level's reason when its terrain couldn't be read: another try may work


def base_failed(hz: dict) -> bool:
    return ((hz.get("base") or {}).get("reason") or "").startswith(BASE_FAILED)


def add_base(tiles: Tiles, lat: float, lon: float, points: list, base: dict) -> None:
    """The base level's candidates on every point (terrain_base.py): each from its own coordinates, its own
    override and the world-lattice surface nearest it, so a spot's answer doesn't depend on the area asked."""
    from zemaneh_shamayim.terrain import terrain_base
    s = base["settings"]
    for hz in points:
        plat, plon = hz.get("lat", lat), hz.get("lon", lon)
        ov = terrain_base.override_for(s, plat, plon)
        surf, reason = None, None
        if not s.get("enabled", True):
            reason = "disabled"
        elif ov and ov.get("none"):
            reason = "override: no base"
        else:
            try:
                surf = terrain_base.surface_for(tiles, plat, plon, s, (ov or {}).get("width_km"),
                                                base.get("non_bare"), base.get("key", ""),
                                                base.get("store"), base.get("revs"))
            except (OSError, RuntimeError, ValueError) as e:  # never fail the visible horizon over the base:
                log.warning("no base level at %.4f,%.4f: %s", plat, plon, e)   # the site keeps its last good one
                reason = f"{BASE_FAILED}: {e}"
        terrain_base.annotate(hz, surf, s, none_reason=reason)
        if ov:
            hz["base"]["override"] = ov


def base_point(tiles: Tiles, lat: float, lon: float, *, height: float, base: dict) -> dict:
    """/v1/base: the base level's candidates for one observer whose eye is `height` m above sea level, the
    height the site computes the person's elevated times with. The answer has the shape of a point-mode
    horizon_set with one point, so the site reads it the way it reads a vantage spot's, but no visible horizon
    is traced: the candidates come from the stored surface alone, a few milliseconds once it is built.

    The entries cover every multiple of terrain_base.AZ_STEP over the half of the sky each event happens in:
    the Sun rises in the east (azimuth 0 to 180 deg) and sets in the west (180 to 360) whatever the date, the
    latitude or the air, so no range here depends on the year's declinations, the refraction or a margin."""
    from zemaneh_shamayim.terrain import terrain_base
    tiles = sea.view(tiles, lat, lon)
    raw = tiles.ground(lat, lon)
    floor = surface_floor(raw)
    n = int(round(180.0 / terrain_base.AZ_STEP))
    east = [round(i * terrain_base.AZ_STEP, 3) for i in range(n + 1)]
    hz = {"lat": round(lat, 6), "lon": round(lon, 6), "ground": round(max(raw, floor), 1), "height": round(height, 2),
          "groundM": round(raw, 1),
          "sunrise": [{"azimuthDeg": a} for a in east],
          "sunset": [{"azimuthDeg": round(180.0 + a, 3)} for a in east]}
    add_base(tiles, lat, lon, [hz], base)
    return {"mode": "base", "points": [hz], "params": {"lat": lat, "lon": lon, "heightM": height}}
