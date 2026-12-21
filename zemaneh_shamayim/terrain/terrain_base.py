"""The land the horizon lies on, without the mountains: candidate points for the elevated sunrise's base level.

The website measures an observer's height for elevated sunrise and sunset not from the sea but from the land the
horizon lies on (the base level, KosherJava's horizonElevationAtSunrise / AtSunset). This module supplies that
land; the site's calculator does the optics (which point is the horizon in the day's air, its dip, the base).

Definition C of the report "Elevation-adjusted sunrise from the terrain":
  1. Sample the bare-earth heights on a square grid of GRID_KM cells, far enough that every point of a
     150 km view is computed as if the grid had no edge (the view plus the reach of steps 2 and 3). Heights
     below 0 are raised to sea level (the sea is its surface, not the sea floor), except inside the listed
     depressions (DEPRESSIONS: the Dead Sea and Jordan valley, Death Valley, ...), whose land keeps its height.
  2. Fill dips narrower than fill_km (a grey closing with a disk that wide): a river like the Hudson by Monsey
     doesn't count, the sea, wide bays and broad lowlands do (Decision 2).
  3. Remove hills narrower than width_km (a grey opening with a disk that wide): the ridge under Jerusalem
     goes, plateaus like Moab stay as land (Decision 1).
  4. For every azimuth of an observer's horizon, sample that surface from 1 to 150 km and keep the points that
     could be the horizon in some air: those that maximise (z - eye)/d - d(1 - k)/2R for a refraction
     coefficient k from -0.5 (hot afternoons) to 0.9 (strong inversions), plus any other crest within
     NEAR_DEG of winning, so a real (curved, not constant-k) ray can't pick one that was dropped. At k >= 1
     the ray bends as fast as the Earth and no point wins on height alone; the site then uses its
     standard-air base.

The surface depends only on the terrain and the settings, never on who asked: its cells lie on one world
lattice (rows every GRID_KM of latitude; columns every GRID_KM of longitude, measured at the middle of each
whole degree of latitude), so every spot's candidates depend on its own coordinates alone, like its sunrise
and sunset, and not on the area it was asked from. Where the cells fall moves a time by several seconds, so a
grid centred on the area (or on each spot) would give one spot different times from different requests,
or two neighbouring spots different times. A surface is built around the lattice node (every ANCHOR_CELLS
cells) nearest the spot and wide enough that any spot within reach of that node sees the same heights as
from any other node; spots near each other share it (an in-process cache here; the horizons that carry its
candidates are stored on disk by serve.py). At whole degrees of latitude, where the column spacing changes,
the two bands' surfaces are mixed by distance within BLEND_DEG of the line (anchors_for), so the times change
smoothly there instead of jumping. Where the land it is built from
isn't bare earth (a fallback surface model, which raises the land under cities by the buildings), no
candidates are sent, and the site keeps its last good base (Decision 3).

The flag (Decision 1): where the times still move FLAG_S seconds or more between width_km and check_km, the
width decides the answer, and the place should be decided by hand (an override in terrain.base.overrides: a
width, or no base). The seconds are estimated from the horizon angle under standard refraction and the Sun's
vertical speed at the horizon, 15 deg/h * cos(lat) * |sin(azimuth)|.
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import json
import logging
import math
import multiprocessing
import os
import threading
import time
from collections import OrderedDict
from pathlib import Path

import numpy as np

from zemaneh_shamayim.terrain import sea, terrain

VERSION = 3                        # bump when the surface or the candidates change for the same settings
# Where the settings below come from, as recalled by the session that wrote them (commit cc26571). None is from a
# published source or ChaiTables. The report named above is not in this repository, and the scripts behind its
# measurements do not survive.
# GRID_KM: the report used 2 km cells (appendix A12), which were not fine enough: against 0.25 km cells at 30
# places near New York (equinox directions), times differed by 22-27 s at the 95th percentile with 2 or 1 km,
# 4-5 s with 0.5 km. 0.5 also fills the whole fill_km (at 2 km, a 5 km fill was 4 km).
GRID_KM = 0.5
ANCHOR_CELLS = 40                  # a surface is built around a world-lattice node every this many cells (20 km)
# 0.05 deg (5.5 km): unmixed, the seam reached 34 s (Philadelphia, 40 N); mixed over this width, 1.1 km steps
# across it are no larger than within one band (measured, commit eff990a).
BLEND_DEG = 0.05                   # within this of a whole degree of latitude, both bands' surfaces are mixed
D_KM = np.arange(1.0, 150.0 + 1e-9, 0.5)
K_RANGE = np.round(np.arange(-0.5, 0.9 + 1e-9, 0.1), 2)
# The safety margin for a curved ray (step 4 above): how near to winning a crest must come to be kept. A choice
# from appendix A12. Every such crest is kept: a cap of four (to version 2) dropped crests in 31% of directions
# near New York. Under a constant k, keeping them all errs by at most 0.7 s there, keeping none by 1.7 s; a ray
# whose k varies along it is untested.
NEAR_DEG = 0.02
AZ_STEP = 0.5                      # candidates on every entry at a multiple of this azimuth (the surface is smooth)
K_STANDARD = terrain.K_SELECT
DEPRESSION_M = terrain.DEPRESSION_M

# Land below sea level that is land (or a lake's surface), not the sea floor: [south, west, north, east]. Inside
# these boxes heights below 0 are kept; everywhere else they are the skadi tiles' bathymetry and raised to 0.
# Each box holds the depression and no sea coast. (Not listed: the Caspian, whose surface is -28 m but whose
# tiles carry its floor; the Afar, whose depressions touch the Gulf of Tadjoura.)
DEPRESSIONS = [
    {"name": "Jordan rift: Dead Sea, Jordan valley, Kinneret", "bbox": [30.6, 35.25, 32.95, 35.75]},
    {"name": "Death Valley", "bbox": [35.9, -117.4, 36.7, -116.6]},
    {"name": "Salton Sea and Imperial Valley", "bbox": [32.5, -116.2, 33.7, -115.3]},
    {"name": "Qattara Depression", "bbox": [28.5, 26.0, 30.5, 29.5]},
    {"name": "Turpan Depression", "bbox": [42.5, 88.5, 43.2, 90.0]},
]

# width_km: a choice the report (Decision 1) calls "a definition, not a measurement". At 60 places the largest
# gap in Israel from the 120 km result was 1 min 49 s at 40 km, 52 s at 60, 34 s at 80 and 26 s at 100; from
# 100 km real plateaus start to go (Sana'a moves 3 min 1 s). fill_km: a choice (Decision 2), so that the Hudson
# by Monsey is filled; no other fill width was tried. check_km: the widest width the report considered.
# flag_s: a choice; it marks a time that depends on the definition, not a measurable error.
DEFAULTS = {"enabled": True, "width_km": 80.0, "fill_km": 5.0, "check_km": 120.0, "flag_s": 30.0,
            "max_non_bare": 0.01, "overrides": [], "depressions": DEPRESSIONS}


def settings(cfg_base: dict | None) -> dict:
    s = dict(DEFAULTS)
    s.update(cfg_base or {})
    return s


def signature(s: dict) -> str:
    """What the candidates depend on besides the terrain: part of serve.py's cache key and /v1/terrain-version."""
    key = {"v": VERSION, "grid": GRID_KM, "anchor": ANCHOR_CELLS, "width": s["width_km"], "fill": s["fill_km"],
           "check": s["check_km"], "flag": s["flag_s"], "bare": s["max_non_bare"], "over": s["overrides"],
           "dep": [d["bbox"] for d in s["depressions"]]}
    if s.get("sea"):                                      # the measured sea level's file (sea.py)
        key["sea"] = s["sea"]
    return hashlib.sha1(json.dumps(key, sort_keys=True).encode()).hexdigest()[:10]


def override_for(s: dict, lat: float, lon: float) -> dict | None:
    """The first override whose circle holds (lat, lon): {"lat", "lon", "radius_km", "width_km" | "none": true}."""
    for o in s.get("overrides") or []:
        dy = (lat - o["lat"]) * 111.19
        dx = (lon - o["lon"]) * 111.19 * math.cos(math.radians(lat))
        if math.hypot(dx, dy) <= float(o.get("radius_km", 5.0)):
            return o
    return None


def _run(a: np.ndarray, w: int, op) -> np.ndarray:
    """The running maximum (or minimum) over 2w + 1 cells along each row, edges extended."""
    p = np.pad(a, ((0, 0), (w, w)), mode="edge")
    size, have = 2 * w + 1, 1
    while have * 2 <= size:                               # windows of 2, 4, 8, ... cells
        p, have = op(p[:, :-have], p[:, have:]), have * 2
    return op(p[:, :-(size - have)], p[:, size - have:]) if size > have else p


def _rank(a: np.ndarray, r: int, op) -> np.ndarray:
    """Grey dilation (op=np.maximum) or erosion (np.minimum) with a disk of radius r cells, edges extended.
    The disk is taken row by row (each row of it is a running window), so the cost grows with r, not r**2."""
    if r <= 0:
        return a.copy()
    n = a.shape[0]
    rows: dict[int, list[int]] = {}                       # half-width -> the disk's rows that wide
    for i in range(-r, r + 1):
        rows.setdefault(math.isqrt(r * r - i * i), []).append(i)
    out = None
    for w, offsets in rows.items():                       # one width's windows in memory at a time
        wide = np.pad(_run(a, w, op), ((r, r), (0, 0)), mode="edge")
        for i in offsets:
            win = wide[r + i:r + i + n]
            out = win.copy() if out is None else op(out, win, out=out)
    return out


def closing(a: np.ndarray, r: int) -> np.ndarray:
    return _rank(_rank(a, r, np.maximum), r, np.minimum)


def opening(a: np.ndarray, r: int) -> np.ndarray:
    return _rank(_rank(a, r, np.minimum), r, np.maximum)


def sea_level(H: np.ndarray, la: np.ndarray, lo: np.ndarray, depressions: list) -> np.ndarray:
    """Heights below 0 raised to sea level (the sea is its surface, not the skadi tiles' sea floor), except
    inside the listed depressions, whose land (and lakes' surfaces) below sea level is real. A list, not a
    test of whether land below 0 reaches the open sea: such a test depends on how far the grid reaches (the
    Jordan valley meets the edge of some grids and not others), and a spot's answer must not."""
    keep = np.zeros(H.shape, bool)
    for d in depressions:
        s_, w, n, e = d["bbox"]
        keep |= (la >= s_) & (la <= n) & (lo >= w) & (lo <= e)
    return np.where(keep, H, np.maximum(H, 0.0))


def cells(km: float) -> int:
    """A disk km wide, in grid cells of radius (at least one)."""
    return max(1, int(round(km / 2 / GRID_KM)))


def band_of(lat: float) -> int:
    """The whole degree of latitude whose middle sets the column spacing."""
    return int(math.floor(lat))


def lattice(band: int) -> tuple[float, float, float]:
    """(row step deg, column step deg, km per deg of longitude) of the world lattice in a band."""
    kx = 111.19 * math.cos(math.radians(band + 0.5))
    return GRID_KM / 111.19, GRID_KM / kx, kx


def anchor_for(lat: float, lon: float, band: int | None = None) -> tuple[int, int, int]:
    """(band, row, column) of the lattice node, every ANCHOR_CELLS cells, nearest (lat, lon) (in its own band,
    or in `band`)."""
    band = band_of(lat) if band is None else band
    dlat, dlon, _ = lattice(band)
    a = ANCHOR_CELLS
    return band, int(round(lat / dlat / a)) * a, int(round(lon / dlon / a)) * a


def anchors_for(lat: float, lon: float) -> list[tuple[tuple[int, int, int], float]]:
    """[(node, weight), ...] whose surfaces a spot's profiles mix. One node, except within BLEND_DEG of a whole
    degree of latitude, where the column spacing changes: there the nearest node of each band, weighted from
    1/2 each on the line to all its own at BLEND_DEG, so the times change smoothly across the line instead of
    jumping (the cells' phase differs between the bands: 34 s measured at Philadelphia, 40 N, with 2 km cells)."""
    band = band_of(lat)
    f = lat - band
    if f < BLEND_DEG:
        other, near = band - 1, f
    elif f > 1 - BLEND_DEG:
        other, near = band + 1, 1 - f
    else:
        return [(anchor_for(lat, lon), 1.0)]
    w = 0.5 + near / (2 * BLEND_DEG)
    return [(anchor_for(lat, lon), w), (anchor_for(lat, lon, other), 1.0 - w)]


class Blend:
    """Surfaces mixed by weight (anchors_for), with a Surface's profile() and summary fields."""

    def __init__(self, parts: list[tuple["Surface", float]]):
        self.parts = parts
        bad = [p for p, _ in parts if p.status != "ok"]
        self.status = bad[0].status if bad else "ok"
        self.reason = bad[0].reason if bad else None
        self.width_km = parts[0][0].width_km
        self.z_check = None if any(p.z_check is None for p, _ in parts) else True

    def profile(self, lat: float, lon: float, az: np.ndarray, which: str = "z") -> np.ndarray:
        return sum(w * p.profile(lat, lon, az, which) for p, w in self.parts)

    @property
    def anchors(self) -> list[list]:
        return [[*p.anchor, round(w, 3)] for p, w in self.parts]


def half_cells(width_km: float, s: dict) -> int:
    """Cells each way from the node: the view (D_KM) + the opening's reach (its full width: erosion, then
    dilation) + the closing's + how far, east or north, a spot can be from a node next to its nearest one, so
    any of those nodes gives it the same heights and no point of its view feels the grid's edge. (The check surface's wider opening can, at the far end; it only sets the flag.)"""
    reach = float(D_KM[-1]) + 2 * cells(width_km) * GRID_KM + 2 * cells(s["fill_km"]) * GRID_KM \
        + 1.5 * ANCHOR_CELLS * GRID_KM
    return int(math.ceil(reach / GRID_KM)) + 1


class LatticeSamples:
    """The raw heights at the world lattice's cells, each sampled once: neighbouring surfaces (20 km apart, ~500 km
    across) share over 90% of their cells, so a run building many of them (`build`) keeps what it has sampled. Only
    the cells asked for are sampled (no tile outside a surface is fetched for the cache's sake). A cell of a merged
    tile that isn't settled (it could not be built, or is provisional) is sampled again next time, as without the
    cache. A cell's coordinates can differ from the ones its surface computes in the last bit, so heights match a
    surface built alone to far below the stored float32's precision."""

    BLOCK = 64                                             # cells a side of one stored block

    def __init__(self, tiles):
        self.tiles = tiles
        self.blocks: dict[tuple[int, int, int], tuple[np.ndarray, np.ndarray]] = {}   # -> (heights, sampled)

    def heights(self, band: int, row0: int, col0: int, n: int) -> np.ndarray:
        """Heights of the n x n cells from lattice row row0 (south to north) and column col0 of a band."""
        dlat, dlon, _ = lattice(band)
        b = self.BLOCK
        out = np.empty((n, n))
        todo, rows, cols = [], [], []                      # per block: what of it is not sampled yet
        for bi in range(row0 // b, (row0 + n - 1) // b + 1):
            for bj in range(col0 // b, (col0 + n - 1) // b + 1):
                blk = self.blocks.get((band, bi, bj))
                if blk is None:
                    blk = self.blocks[(band, bi, bj)] = (np.zeros((b, b)), np.zeros((b, b), bool))
                r0, r1 = max(row0, bi * b), min(row0 + n, (bi + 1) * b)
                c0, c1 = max(col0, bj * b), min(col0 + n, (bj + 1) * b)
                inner = (slice(r0 - bi * b, r1 - bi * b), slice(c0 - bj * b, c1 - bj * b))
                outer = (slice(r0 - row0, r1 - row0), slice(c0 - col0, c1 - col0))
                out[outer] = blk[0][inner]
                i, j = np.nonzero(~blk[1][inner])
                if len(i):
                    todo.append((blk, inner, outer, i, j))
                    rows.append(i + r0)
                    cols.append(j + c0)
        if not todo:
            return out
        la = np.concatenate(rows) * dlat
        lo = np.concatenate(cols) * dlon
        h = np.asarray(self.tiles.heights(la, lo), dtype=float)
        ok = self._settled(la, lo)
        at = 0
        for blk, inner, outer, i, j in todo:
            part, good = h[at:at + len(i)], ok[at:at + len(i)]
            at += len(i)
            blk[0][inner][i, j] = part
            blk[1][inner][i, j] = good
            out[outer][i, j] = part
        return out

    def _settled(self, la: np.ndarray, lo: np.ndarray) -> np.ndarray:
        """Which of these points' heights are final for this run."""
        ok = np.ones(la.shape, bool)
        d = getattr(self.tiles, "layered_dir", None)
        if d is None or getattr(self.tiles, "builder", None) is None:
            return ok
        li = np.floor(la).astype(int)
        lj = np.floor((lo + 180) % 360 - 180).astype(int)
        keys = li * 1000 + lj
        for key in np.unique(keys):
            m = keys == key
            f = d / terrain.tile_name(int(li[m][0]), int(lj[m][0]))
            built = any(f.with_suffix(x).exists() for x in (".npy", ".sea", ".plain"))
            if not built or f.with_suffix(".provisional").exists():
                ok[m] = False
        return ok


class Surface:
    """The mountain-free land around a world-lattice node (anchor_for), in GRID_KM cells (north-south rows from
    the south, east-west columns from the west), at width_km and, for the flag, at check_km."""

    def __init__(self, tiles, anchor: tuple[int, int, int], s: dict, width_km: float | None = None, non_bare=None,
                 samples: LatticeSamples | None = None):
        band, row, col = anchor
        dlat, dlon, self.kx = lattice(band)
        self.anchor, self.s = anchor, s
        self.lat0, self.lon0 = row * dlat, col * dlon
        self.width_km = float(width_km or s["width_km"])
        n = 2 * half_cells(self.width_km, s) + 1
        tiles = getattr(tiles, "raw", tiles)              # the node's own sea level, not the asking place's
        self.k = (np.arange(n) - n // 2) * GRID_KM
        la = self.lat0 + self.k[:, None] / 111.19 + 0 * self.k[None, :]
        lo = self.lon0 + 0 * self.k[:, None] + self.k[None, :] / self.kx
        if samples is None:
            H = np.asarray(tiles.heights(la, lo), dtype=float)
        else:                                              # shared with the neighbouring surfaces
            H = samples.heights(band, row - n // 2, col - n // 2, n)
        level = getattr(tiles, "sea", None)
        if level is not None:                             # counted from the sea at the node (sea.py)
            H = sea.relative(H, level.at(self.lat0, self.lon0))
        H = sea_level(H, la, lo, s["depressions"]).astype(np.float32)   # half the memory, twice the speed
        self.status, self.reason = "ok", None
        if non_bare is not None:
            bad = {}
            for i, j in sorted({(int(math.floor(a)), int(math.floor(b))) for a, b in
                                zip(la[::5, ::5].ravel(), lo[::5, ::5].ravel())}):
                f = non_bare(i, j)
                if f is not None and f > s["max_non_bare"]:
                    bad[terrain.tile_name(i, j)] = round(f, 3)
            if bad:
                self.status = "no-bare-earth"
                self.reason = {"tiles": bad, "maxNonBare": s["max_non_bare"]}
        self.tiles_used = tiles_under(la, lo)
        filled = closing(H, cells(s["fill_km"]))
        self.z = opening(filled, cells(self.width_km))
        self.z_check = opening(filled, cells(s["check_km"])) if s.get("check_km") else None

    @property
    def anchors(self) -> list[list]:
        return [[*self.anchor, 1.0]]

    def profile(self, lat: float, lon: float, az: np.ndarray, which: str = "z") -> np.ndarray:
        """Heights of the surface along each azimuth at D_KM: shape (len(az), len(D_KM))."""
        grid = self.z if which == "z" else self.z_check
        pla, plo = terrain.destinations(lat, lon, np.asarray(az, float), D_KM * 1000)
        fy = (pla - self.lat0) * 111.19 / GRID_KM + len(self.k) // 2
        fx = (plo - self.lon0) * self.kx / GRID_KM + len(self.k) // 2
        n = len(self.k)
        fy, fx = np.clip(fy, 0, n - 1.000001), np.clip(fx, 0, n - 1.000001)
        i, j = fy.astype(int), fx.astype(int)
        ty, tx = fy - i, fx - j
        return (grid[i, j] * (1 - ty) * (1 - tx) + grid[i, j + 1] * (1 - ty) * tx
                + grid[i + 1, j] * ty * (1 - tx) + grid[i + 1, j + 1] * ty * tx)


def _score(z: np.ndarray, eye: float, k: float) -> np.ndarray:
    d = D_KM * 1000
    return (z - eye) / d - d * (1 - k) / (2 * terrain.R_EARTH)


def candidates(z: np.ndarray, eye: float) -> list[list[float]]:
    """[[distance km, height m], ...]: the points of one profile that can be the horizon for some k in K_RANGE,
    with every other crest within NEAR_DEG of the winner."""
    keep: set[int] = set()
    near: set[int] = set()                                # local maxima within NEAR_DEG of a winner
    tol = math.radians(NEAR_DEG)
    for k in K_RANGE:
        v = _score(z, eye, float(k))
        best = float(v.max())
        keep.add(int(np.argmax(v)))
        peak = np.r_[v[0] >= v[1], (v[1:-1] >= v[:-2]) & (v[1:-1] >= v[2:]), v[-1] >= v[-2]]
        near.update(int(i) for i in np.where(peak & (v >= best - tol))[0])
    # a near winner counts when it is another crest, not a step along one a k already won (one grid cell)
    won = np.array(sorted(keep))
    keep.update(i for i in near if np.min(np.abs(D_KM[won] - D_KM[i])) > GRID_KM)
    return [[round(float(D_KM[i]), 1), round(float(z[i]), 1)] for i in sorted(keep)]


def flag_seconds(surface: Surface, lat: float, lon: float, eye: float, az: np.ndarray) -> float:
    """Largest estimated shift of the time between width_km and check_km over these azimuths, seconds."""
    if surface.z_check is None or not len(az):
        return 0.0
    a = np.asarray(az, float)
    ang = []
    for which in ("z", "check"):
        prof = surface.profile(lat, lon, a, which)
        # land at or above eye level gives no adjustment (the site's base is then the eye itself)
        ang.append(np.minimum(0.0, np.degrees(np.arctan(_score(prof, eye, K_STANDARD).max(axis=1)))))
    rate = 15.0 / 3600.0 * math.cos(math.radians(lat)) * np.maximum(np.abs(np.sin(np.radians(a))), 0.2)
    return float(np.max(np.abs(ang[0] - ang[1]) / rate))


_CACHE: OrderedDict = OrderedDict()
_LOCK = threading.Lock()


def tiles_under(la: np.ndarray, lo: np.ndarray) -> list[tuple[int, int]]:
    """The 1x1 degree tiles (south-west corners) a grid's cells fall in."""
    return sorted({(int(math.floor(a)), int(math.floor(b))) for a, b in
                   zip(la[::5, ::5].ravel(), lo[::5, ::5].ravel())} |
                  {(int(math.floor(a)), int(math.floor(b))) for a, b in
                   zip(np.r_[la[0], la[-1], la[:, 0], la[:, -1]], np.r_[lo[0], lo[-1], lo[:, 0], lo[:, -1]])})


# Built surfaces on disk (serve.py: <data_dir>/base-surfaces; `terrain_base.py build` fills it ahead of time for
# prebuild.py: the regions, the listed places, and every place in the horizon cache). A surface reads ~30 1x1 degree tiles
# and takes some seconds to build; a stored one is compressed and loads in milliseconds. One folder per settings
# signature and terrain key; each file keeps the revisions of the merged tiles it was built from (dem_layers.py
# build --force), and is rebuilt when one changed.

def tiles_spanned(anchor: tuple[int, int, int], s: dict, width_km: float | None = None) -> list[tuple[int, int]]:
    """tiles_under for the surface at a lattice node, from its corners alone (Surface.tiles_used, not built)."""
    band, row, col = anchor
    dlat, dlon, kx = lattice(band)
    k = half_cells(float(width_km or s["width_km"]), s) * GRID_KM
    la = np.floor(row * dlat + np.array([-k, k]) / 111.19).astype(int)
    lo = np.floor(col * dlon + np.array([-k, k]) / kx).astype(int)
    return sorted({(i, (j + 180) % 360 - 180) for i in range(la[0], la[1] + 1) for j in range(lo[0], lo[1] + 1)})


def _store_path(store: Path, anchor, s: dict, width_km: float | None, key_extra: str) -> Path:
    b, r, c = anchor
    w = float(width_km or s["width_km"])
    return Path(store) / f"{signature(s)}-{key_extra or 'srtm'}" / f"{b}_{r}_{c}_w{w:g}.npz"


def _save(path: Path, surf: "Surface", revs: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = {"status": surf.status, "reason": surf.reason, "tiles": surf.tiles_used, "revs": revs}
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp.npz")   # one per process: builds may run side by side
    arrays = {"z": surf.z.astype(np.float32)}
    if surf.z_check is not None:
        arrays["z_check"] = surf.z_check.astype(np.float32)
    np.savez_compressed(tmp, meta=np.array(json.dumps(meta)), **arrays)
    tmp.replace(path)


def _load(path: Path, anchor, s: dict, width_km: float | None, revs_fn) -> "Surface | None":
    try:
        with np.load(path) as f:
            meta = json.loads(str(f["meta"]))
            if revs_fn is not None and revs_fn([tuple(x) for x in meta["tiles"]]) != meta["revs"]:
                return None
            z = f["z"].astype(np.float32)
            zc = f["z_check"].astype(np.float32) if "z_check" in f.files else None
    except (OSError, ValueError, KeyError):
        return None
    surf = Surface.__new__(Surface)
    band, row, col = anchor
    dlat, dlon, surf.kx = lattice(band)
    surf.anchor, surf.s = anchor, s
    surf.lat0, surf.lon0 = row * dlat, col * dlon
    surf.width_km = float(width_km or s["width_km"])
    n = z.shape[0]
    surf.k = (np.arange(n) - n // 2) * GRID_KM
    surf.z, surf.z_check = z, zc
    surf.status, surf.reason = meta["status"], meta["reason"]
    surf.tiles_used = [tuple(x) for x in meta["tiles"]]
    return surf


def surface_for(tiles, lat: float, lon: float, s: dict, width_km: float | None = None, non_bare=None,
                key_extra: str = "", store: Path | None = None, revs_fn=None) -> "Surface | Blend":
    """The surface a spot's candidates come from: around the lattice node nearest it (two, mixed, near a whole
    degree of latitude: anchors_for), each from a small in-process cache (spots within ~10 km of each other
    share it), then from `store` on disk, else built (and stored). revs_fn(tiles) -> str: the merged tiles'
    revisions, so a stored surface is rebuilt when one changed."""
    parts = [(surface_at(tiles, a, s, width_km, non_bare, key_extra, store, revs_fn), w)
             for a, w in anchors_for(lat, lon)]
    return parts[0][0] if len(parts) == 1 else Blend(parts)


def surface_ready(lat: float, lon: float, s: dict, width_km: float | None = None, key_extra: str = "",
                  store: Path | None = None) -> bool:
    """Whether surface_for would answer from memory or the store, without building: every lattice node it mixes
    is in the in-process cache or on disk. (A stored surface whose tiles were rebuilt since is still rebuilt by
    surface_for; that takes the same seconds as any build, so it is not told apart here.)"""
    for anchor, _ in anchors_for(lat, lon):
        with _LOCK:
            if (anchor, signature(s), width_km, key_extra) in _CACHE:
                continue
        if store is None or not _store_path(store, anchor, s, width_km, key_extra).exists():
            return False
    return True


def surface_at(tiles, anchor, s: dict, width_km: float | None = None, non_bare=None, key_extra: str = "",
               store: Path | None = None, revs_fn=None, samples: LatticeSamples | None = None) -> Surface:
    """The surface around one lattice node: cache, store, else built."""
    key = (anchor, signature(s), width_km, key_extra)
    with _LOCK:
        if key in _CACHE:
            _CACHE.move_to_end(key)
            return _CACHE[key]
    path = _store_path(store, anchor, s, width_km, key_extra) if store else None
    surf = _load(path, anchor, s, width_km, revs_fn) if path and path.exists() else None
    if surf is None:
        surf = Surface(tiles, anchor, s, width_km, non_bare, samples)
        if path is not None:
            try:
                _save(path, surf, revs_fn(surf.tiles_used) if revs_fn else "")
            except OSError as e:                          # a full disk costs only the next request's time
                logging.getLogger("terrain_base").warning("could not store the base surface %s: %s", path, e)
    with _LOCK:
        _CACHE[key] = surf
        while len(_CACHE) > 12:
            _CACHE.popitem(last=False)
    return surf


def annotate(hz: dict, surface: Surface | None, s: dict, *, none_reason: str | None = None) -> None:
    """Add the base fields to one horizon_for_point result: the sunrise / sunset entries at every AZ_STEP of
    azimuth get baseCandidates (the site uses the nearest such entry), and the point a "base" summary ({version, widthKm, fillKm, status, anchors?, reason?, flagSeconds?, flagged?}).
    The profiles start at the point's own lat / lon, on a surface that doesn't depend on the request."""
    base = {"version": VERSION, "fillKm": s["fill_km"]}
    if surface is None or surface.status != "ok":
        base.update(status="none" if surface is None else surface.status,
                    reason=none_reason if surface is None else surface.reason)
        hz["base"] = base
        return
    base.update(widthKm=surface.width_km, status="ok", anchors=surface.anchors)
    eye = float(hz["height"])
    flag = 0.0
    for side in ("sunrise", "sunset"):
        entries = hz.get(side) or []
        if not entries:
            continue
        near: dict[int, dict] = {}                         # the entry nearest each multiple of AZ_STEP
        for e in entries:
            m = round(e["azimuthDeg"] / AZ_STEP)
            if m not in near or abs(e["azimuthDeg"] - m * AZ_STEP) < abs(near[m]["azimuthDeg"] - m * AZ_STEP):
                near[m] = e
        on = list(near.values())
        az = np.array([e["azimuthDeg"] for e in on], float)
        prof = surface.profile(hz["lat"], hz["lon"], az)
        for e, z in zip(on, prof):
            e["baseCandidates"] = candidates(z, eye)
        flag = max(flag, flag_seconds(surface, hz["lat"], hz["lon"], eye, az))
    if surface.z_check is not None:
        base["checkKm"] = s["check_km"]
        base["flagSeconds"] = round(flag, 1)
        base["flagged"] = flag >= s["flag_s"]
    hz["base"] = base


def nodes_for(s: dict, lat: float, lon: float, radius_km: float = 0.0, bbox=None) -> list[tuple[tuple, float | None]]:
    """The (lattice node, width) pairs the spots of a place (a circle, or a bbox) use: every node nearest one of
    them, at the width of the override that holds it."""
    if bbox:
        s_, w, n, e = bbox
    else:
        dlat = radius_km / 111.19
        dlon = radius_km / (111.19 * max(0.05, math.cos(math.radians(lat))))
        s_, w, n, e = lat - dlat, lon - dlon, lat + dlat, lon + dlon
    step = 1.0                                            # km: well under the 20 km between nodes
    out = set()
    for a in np.arange(s_, n + 1e-9, step / 111.19) if n > s_ else [s_]:
        kx = 111.19 * max(0.05, math.cos(math.radians(a)))
        for b in np.arange(w, e + 1e-9, step / kx) if e > w else [w]:
            if not bbox and math.hypot((a - lat) * 111.19, (b - lon) * kx) > radius_km + step:
                continue
            ov = override_for(s, float(a), float(b))
            if ov and ov.get("none"):
                continue
            for node, _ in anchors_for(float(a), float(b)):
                out.add((node, (ov or {}).get("width_km")))
    return sorted(out, key=lambda x: (x[0], x[1] or 0))


_BUILD: dict = {}                                  # in a `build` process: its Horizons and shared samples


def _build_init(config: str | None) -> None:
    from zemaneh_shamayim.server import serve  # noqa: PLC0415 (the server's tiles and settings)
    from zemaneh_shamayim.common import load_config  # noqa: PLC0415
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    h = serve.Horizons(load_config(config), worker=True)
    _BUILD.update(h=h, samples=LatticeSamples(h.tiles))


def _build_one(item: tuple[tuple, float | None]) -> tuple[tuple, float | None, float, str | None]:
    """One surface built and stored: (node, width, seconds, error)."""
    anchor, width = item
    h = _BUILD["h"]
    t0 = time.monotonic()
    try:
        surface_at(h.tiles, anchor, h.base, width, h.non_bare, h.dem or "", h.base_store, h.base_revs,
                   _BUILD["samples"])
    except (OSError, RuntimeError, ValueError) as e:
        return anchor, width, time.monotonic() - t0, str(e)
    return anchor, width, time.monotonic() - t0, None


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="The base level's surfaces (see this module's docstring).")
    ap.add_argument("--config", default=None, help="config.json (default: in the repository folder)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="build and store the surfaces a place's horizons use, ahead of time")
    g = b.add_mutually_exclusive_group(required=True)
    g.add_argument("--around", nargs=2, type=float, metavar=("LAT", "LON"))
    g.add_argument("--bbox", type=lambda v: [float(x) for x in v.split(",")], metavar="S,W,N,E",
                   help="a region (a whole country: Israel is 29.4,34.2,33.4,35.95)")
    b.add_argument("--radius-km", type=float, default=0.0, help="the place's own radius around the point")
    b.add_argument("--count", action="store_true", help="only say how many surfaces that is")
    b.add_argument("--jobs", type=int, default=None,
                   help="processes building at once (default: terrain.max_parallel)")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    from zemaneh_shamayim.server import serve  # noqa: PLC0415 (the server's tiles and settings)
    from zemaneh_shamayim.common import load_config  # noqa: PLC0415
    cfg = load_config(a.config)
    h = serve.Horizons(cfg, worker=True)
    s = h.base
    lat, lon = a.around if a.around else ((a.bbox[0] + a.bbox[2]) / 2, (a.bbox[1] + a.bbox[3]) / 2)
    todo = nodes_for(s, lat, lon, a.radius_km, a.bbox)
    print(f"{len(todo)} surfaces")
    if a.count or not s.get("enabled", True):
        return 0
    pending = []                                          # (its number in the list, node and width) not stored yet
    for i, (anchor, width) in enumerate(todo, 1):
        path = _store_path(h.base_store, anchor, s, width, h.dem or "")
        if not (path.exists() and _load(path, anchor, s, width, h.base_revs) is not None):
            pending.append((i, (anchor, width)))
    failed = 0
    jobs = a.jobs if a.jobs else int(cfg["terrain"]["max_parallel"])
    jobs = max(1, min(jobs, len(pending)))
    pool = None
    try:
        items = [item for _, item in pending]
        if jobs > 1:
            # a process pool rather than multiprocessing.Pool: one killed (out of memory) is an error, not a hang
            methods = multiprocessing.get_all_start_methods()
            pool = concurrent.futures.ProcessPoolExecutor(
                jobs, mp_context=multiprocessing.get_context("forkserver" if "forkserver" in methods else "spawn"),
                initializer=_build_init, initargs=(a.config,))
            # in runs of neighbours (the list is in lattice order), which share their samples in one process
            results = pool.map(_build_one, items, chunksize=max(1, min(8, len(items) // jobs)))
        else:
            _BUILD.update(h=h, samples=LatticeSamples(h.tiles))
            results = map(_build_one, items)
        for (i, _), (anchor, width, seconds, error) in zip(pending, results):
            if error is not None:
                failed += 1
                print(f"  {anchor}: failed: {error}")
                continue
            print(f"  {i}/{len(todo)} {anchor} width {width or s['width_km']:g} km: {seconds:.1f} s")
    finally:
        if pool is not None:
            pool.shutdown(cancel_futures=True)
    if failed:
        print(f"{failed} failed - run this again to retry them")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
