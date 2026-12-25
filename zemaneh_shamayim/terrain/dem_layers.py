#!/usr/bin/env python3
"""Merged bare-earth elevation tiles from several sources, best source first, pixel by pixel.

Why: the default AWS "skadi" tiles are USGS 3DEP (bare earth) in the US but mainly SRTM elsewhere, and
SRTM is a surface model - buildings and forest count as terrain and raise the horizon. This builds 1x1
degree tiles on the server's own grid (1 arc-second, 3601 x 3601, WGS84, like .hgt) where every pixel
comes from the highest-priority source that has data there, e.g.

    USGS 3DEP (US)  ->  NRCan MRDEM DTM (Canada)  ->  Israeli DTMs, if you have them  ->  DeltaDTM below 20 m
    (coasts, a local mirror)  ->  FABDEM (read from
    Bristol's zips over HTTP)  ->  ALOS AW3D30 outside forest (ESA WorldCover)  ->  skadi (SRTM, so in forest)

An optional coarse source whose server cannot be reached is left out of a tile, which is then
kept as provisional and rebuilt on its first use after RETRY_S; a source's "mask" leaves pixels of some
land-cover classes to the next source (see Builder.merge).

A source can be any raster GDAL reads, in any projection: a local GeoTIFF, a folder glob of tiles, a
VRT, a /vsicurl/ URL, or a per-tile template like USGS's 1x1 degree files (see tile_fields()). Pixels a source doesn't cover (its nodata, e.g. outside a country) fall through
to the next. Tiles are written as float32 .npy into terrain.layers.dir/<signature>/, so changing the
source list starts a fresh set automatically.

Needs rasterio (pip install rasterio); the server itself only needs it if terrain.layers.auto_build is
on. Usage:

    venv/bin/python -m zemaneh_shamayim.terrain.dem_layers build --around 40.609283058016736 -73.96828881865329     # tiles a 150 km horizon needs
    venv/bin/python -m zemaneh_shamayim.terrain.dem_layers build --bbox 31 34 33 36.5            # south west north east
    venv/bin/python -m zemaneh_shamayim.terrain.dem_layers info N40W074                          # which source filled what

Without terrain.layers sources, `build` downloads the plain 1" tiles a horizon there needs instead (what the
server uses then), so a place's first horizon doesn't wait for them either.

Every source is converted to the EGM2008 vertical datum before merging (datum.py), so each needs a
"vertical_crs" (an EPSG code); sources on NAD83 are also moved to WGS84 horizontally. A source without one,
or without its geoid grid, fails the tile build. The plain tiles used as the last fallback are EGM96 and are
converted the same way. Exact zeros stay zeros: they are how sources write the sea, which is at 0.
"""
from __future__ import annotations

import argparse
import contextlib
import glob
import hashlib
import json
import logging
import math
import os
import io
import threading
import time
import urllib.error
import urllib.request
import zipfile
from collections import OrderedDict
from pathlib import Path

import numpy as np

from zemaneh_shamayim.common import ROOT, load_config, load_npy
from zemaneh_shamayim.terrain import datum, terrain

log = logging.getLogger("dem_layers")

N = 3601                    # samples per side, as in 1 arc-second .hgt (edges shared with neighbours)
STEP = 1.0 / 3600.0
LAYERS_VERSION = 2          # bump if the tile format or the merge rule changes
BASE_VERTICAL = "EPSG:5773"  # the plain (skadi) tiles outside the US are SRTM: EGM96
RETRY_S = 3600              # a tile built without an unreachable source is rebuilt after this long
MAX_PARALLEL_BUILDS = 3     # tiles (and, apart, fine chunks) one process builds at once: each holds ~200 MB


class SourceError(RuntimeError):
    """An elevation source could not be read. Optional coarse layers can be retried later."""


class DatumError(SourceError):
    """A source's heights can't be converted to EGM2008 (no "vertical_crs", a geoid grid missing). Never
    skipped, whatever its "if_unavailable": unconverted heights must not be merged."""


def _is_missing(err: Exception) -> bool:
    """True when a per-tile file simply doesn't exist (the source doesn't cover this tile). For a remote
    file GDAL says the same when the server is down: _confirm_missing() tells the two apart."""
    msg = str(err)
    return any(k in msg for k in ("404", "No such file", "does not exist", "not exist in the file system"))


class _HTTPRange(io.RawIOBase):
    """A remote file read with HTTP range requests, for zipfile to read a zip's table of contents (a few
    hundred kB at the end) without downloading the zip."""

    def __init__(self, url: str, timeout: float = 60):
        self.url, self.pos, self.timeout = url, 0, timeout
        self.size = int(_http_range(url, 0, 0, timeout)[1]["Content-Range"].split("/")[1])

    def readable(self):
        return True

    def seekable(self):
        return True

    def seek(self, off, whence=0):
        self.pos = {0: off, 1: self.pos + off, 2: self.size + off}[whence]
        return self.pos

    def tell(self):
        return self.pos

    def readinto(self, b):
        n = min(len(b), self.size - self.pos)
        if n <= 0:
            return 0
        data = _http_range(self.url, self.pos, self.pos + n - 1, self.timeout)[0]
        b[:len(data)] = data
        self.pos += len(data)
        return len(data)


def _http_range(url: str, start: int, end: int, timeout: float = 60):
    """(body, headers) of bytes start..end of url. Raises urllib.error.HTTPError (with .body_text) on an error
    status, other exceptions on network failures."""
    req = urllib.request.Request(url, headers={"Range": f"bytes={start}-{end}", "User-Agent": "zmanim-sky-server"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read(), r.headers
    except urllib.error.HTTPError as e:
        e.body_text = (e.read(2000) or b"").decode("utf-8", "replace")
        raise


def _forget_failures():
    """GDAL remembers, for the life of the process, that a remote file "does not exist" or answered 503: after
    a failed read, forget its HTTP cache so the next attempt asks the server again (else a long-running server
    would keep a tile provisional after the outage ended)."""
    try:
        import rasterio.cache
        rasterio.cache.invalidate_all()
    except Exception as e:                                 # older rasterio: no rasterio.cache
        log.debug("could not clear GDAL's HTTP cache: %s", e)


_zip_names: dict[str, set[str]] = {}                       # zip URL -> names inside (central directory)


def _confirm_missing(path: str) -> bool:
    """For a GDAL path that failed to open with "does not exist": True only if the file is known to be absent.
    Local paths: yes. /vsicurl/ URLs: the server answered 404 (or S3's 403 with an <Error> document, for buckets
    that hide missing keys). /vsizip//vsicurl/<zip>/<member>: the zip is absent (as above), or it is there and its
    table of contents has no such member. Anything else - no answer, a 5xx, a proxy refusing - is an outage,
    not a missing file: False, and the caller treats it as a failure (nothing saved from a worse source)."""
    if "/vsicurl/" not in path:
        return True
    rest = path.split("/vsicurl/", 1)[1]
    member = None
    if path.startswith("/vsizip/"):
        i = rest.lower().find(".zip/")
        if i < 0:
            return False
        rest, member = rest[:i + 4], rest[i + 5:]
    try:
        if member is None:
            _http_range(rest, 0, 0)
            return False                                   # it is there after all: a real read failure
        if rest not in _zip_names:
            with zipfile.ZipFile(io.BufferedReader(_HTTPRange(rest), 1 << 20)) as z:
                _zip_names[rest] = set(z.namelist())
        return member not in _zip_names[rest]
    except urllib.error.HTTPError as e:
        return e.code == 404 or (e.code == 403 and "<Error>" in getattr(e, "body_text", ""))
    except Exception as e:                                 # network down, timeout, bad zip
        log.debug("could not confirm that %s is missing: %s", path, e)
        return False


def enabled_sources(cfg_layers: dict | None, *, fine: bool = False) -> list[dict]:
    """Preserve order within each tier. Fine samples take precedence over coarse ground,
    so a surface model can only be a last resort in the coarse merge."""
    sources = (cfg_layers or {}).get("sources", [])
    ground, surface = [], []
    for source in sources:
        if source.get("enabled", True) and source.get("paths"):
            tier = surface if source.get("bare_earth") is False else ground
            tier.append(source)
    return ground if fine else ground + surface


def retry_at(marker: Path) -> float | None:
    """UTC epoch seconds when the provisional tile next needs a fresh read."""
    try:
        return marker.stat().st_mtime + RETRY_S
    except FileNotFoundError:
        return None


def horizon_revision(out: Path, lat_i: int, lon_i: int):
    """Expire a saved horizon once per due retry, even before a new tile has been built."""
    rev = tile_rev(out, lat_i, lon_i)
    deadline = retry_at(out / f"{terrain.tile_name(lat_i, lon_i)}.provisional")
    return (rev, deadline) if deadline is not None and time.time() >= deadline else rev


def signature(cfg_layers: dict | None) -> str | None:
    """Short hash of the enabled sources (names + paths, in order); None when layering is off."""
    srcs = enabled_sources(cfg_layers)
    if not srcs:
        return None
    blob = json.dumps({"v": LAYERS_VERSION, "s": [_source_key(s) for s in srcs]}, sort_keys=True)
    return hashlib.sha1(blob.encode()).hexdigest()[:10]


def layers_dir(cfg: dict) -> Path | None:
    lay = cfg["terrain"].get("layers")
    sig = signature(lay)
    if not sig:
        return None
    base = Path(lay.get("dir") or Path(cfg["data_dir"]) / "dem-layers")
    return base / sig


class KeyedLocks:
    """A lock per key (a tile or chunk), made on first use and kept."""

    def __init__(self):
        self._guard = threading.Lock()
        self._locks: dict = {}

    def __call__(self, key) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(key, threading.Lock())


class Builder:
    """Builds merged tiles. Thread-safe: different tiles are fetched and merged side by side (their builds are
    mostly waiting on the network), a tile by one thread at a time, and the results written one at a time.
    Datasets are opened lazily and kept open, each set used by one thread at a time (GDAL's rule)."""

    def __init__(self, cfg_layers: dict, out_dir: Path, base_tiles: "terrain.Tiles | None"):
        import rasterio                                    # noqa: F401  (fail early if missing)
        self.sources = enabled_sources(cfg_layers)
        for s in self.sources:                             # said at startup; the builds themselves then fail
            try:
                datum.parse(s.get("vertical_crs"))
            except datum.DatumShiftError as e:
                log.error("source %s: %s: no tile that reaches it can be built", s["name"], e)
        self.out = Path(out_dir)
        self.out.mkdir(parents=True, exist_ok=True)
        self.base = base_tiles
        self.lock = threading.Lock()                       # held while a built tile is written
        self.tile_locks = KeyedLocks()
        self.slots = threading.BoundedSemaphore(MAX_PARALLEL_BUILDS)
        self._idle: dict[str, list[list]] = {}             # source name -> opened sets of its static files, not in use
        self._idle_lock = threading.Lock()
        self.env = {                                       # sensible defaults for remote VRTs / COGs
            "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
            "CPL_VSIL_CURL_ALLOWED_EXTENSIONS": ".tif,.tiff,.vrt,.TIF,.zip",
            "GDAL_HTTP_MAX_RETRY": "4", "GDAL_HTTP_RETRY_DELAY": "2",
            "VSI_CACHE": "TRUE", "GDAL_CACHEMAX": 512,
        }

    # -- sources -----------------------------------------------------------------------------------------
    @contextlib.contextmanager
    def _static(self, src: dict):
        """The datasets of a source's static paths / globs, for this thread alone until the block ends: a set
        opened before and idle, else a new one. They are kept open."""
        name = src["name"]
        with self._idle_lock:
            idle = self._idle.setdefault(name, [])
            kept = idle.pop() if idle else None
        if kept is None:
            kept = self._open_static(src)
        try:
            yield kept
        finally:
            with self._idle_lock:
                self._idle[name].append(kept)

    def _open_static(self, src: dict) -> list:
        import rasterio
        opts = src.get("open_options") or {}           # GDAL open options, e.g. {"OVERVIEW_LEVEL": "0"}
        static = [p for p in src["paths"] if "{" not in p]
        paths: list[str] = []
        for p in static:
            p = os.path.expanduser(p)
            if not p.startswith(("/", "/vsi", "<")) and "://" not in p and (ROOT / p).exists():
                p = str(ROOT / p)                      # e.g. sources/ign-rgealti-5m.xml, shipped here
            if any(ch in p for ch in "*?[") and not p.startswith("/vsi"):
                paths += sorted(glob.glob(p))
            else:
                paths.append(p)
        kept = []
        for p in paths:
            try:
                kept.append(rasterio.open(p, **opts))
            except Exception as e:
                for ds in kept:
                    ds.close()
                raise SourceError(f"source {src['name']}: cannot open {p}: {e}") from e
        if static and not kept:
            raise SourceError(f"source {src['name']}: no files match {static}")
        return kept

    def _open_tile(self, src: dict, lat_i: int, lon_i: int) -> list:
        """The datasets of a source's templated paths ("{...}") for this tile (the caller closes them)."""
        import rasterio
        opts = src.get("open_options") or {}
        templated = [p.format(**tile_fields(lat_i, lon_i)) for p in src["paths"] if "{" in p]
        per_tile = []
        for p in templated:
            try:
                per_tile.append(rasterio.open(p, **opts))
            except Exception as e:
                if _is_missing(e) and _confirm_missing(p):   # e.g. no USGS tile outside the US: expected
                    log.debug("source %s: no %s", src["name"], p)
                    continue
                for ds in per_tile:
                    ds.close()
                raise SourceError(f"source {src['name']}: cannot read {p}: {e}") from e
        return per_tile

    @staticmethod
    def _overlaps(ds, west, south, east, north) -> bool:
        from rasterio.warp import transform_bounds
        try:
            b = transform_bounds("EPSG:4326", ds.crs, west, south, east, north, densify_pts=21)
        except Exception:
            return True                                    # can't tell: let the warp decide
        return not (b[2] < ds.bounds.left or b[0] > ds.bounds.right or b[3] < ds.bounds.bottom or b[1] > ds.bounds.top)

    @staticmethod
    def _below(ds, max_valid: float, bounds):
        """The part of ds over bounds (plus a margin for the resampling kernel) as a float32 array, NaN where ds
        has nodata or a value >= max_valid, and the reproject() arguments that place it: (None, None) when ds
        has nothing there. Done before resampling, so a clipped value (DeltaDTM writes 30.0 wherever the ground
        is above its 30 m clip) is nodata to the interpolation and can't be blended into a neighbouring pixel."""
        from rasterio.warp import transform_bounds
        from rasterio.windows import Window, from_bounds
        try:
            b = transform_bounds("EPSG:4326", ds.crs, *bounds, densify_pts=21)
            w = from_bounds(*b, transform=ds.transform)
        except Exception:
            w = Window(0, 0, ds.width, ds.height)
        c0, r0 = max(0, math.floor(w.col_off) - 3), max(0, math.floor(w.row_off) - 3)
        c1 = min(ds.width, math.ceil(w.col_off + w.width) + 3)
        r1 = min(ds.height, math.ceil(w.row_off + w.height) + 3)
        if c1 <= c0 or r1 <= r0:
            return None, None
        win = Window(c0, r0, c1 - c0, r1 - r0)
        a = ds.read(1, window=win).astype(np.float32)
        bad = ~np.isfinite(a) | (a >= max_valid)
        if ds.nodata is not None:
            bad |= a == np.float32(ds.nodata)
        a[bad] = np.nan
        return a, {"src_transform": ds.window_transform(win), "src_crs": ds.crs, "src_nodata": np.nan}

    # -- building -----------------------------------------------------------------------------------------
    def _read(self, src: dict, transform, n: int, bounds, label: str, tiles, resampling,
              heights: bool = True) -> np.ndarray:
        """One source on the n x n grid: float32, NaN where it has no data (its files' nodata, or no file).
        With `heights`, converted to EGM2008 (not for a mask's classes); NaN also outside the geoid grids of
        its vertical datum, where the next source takes over."""
        import rasterio
        from rasterio.warp import reproject

        west, south, east, north = bounds
        out = np.full((n, n), np.nan, dtype=np.float32)
        codes = shift = None
        if heights:
            try:
                codes = datum.parse(src.get("vertical_crs"))
            except datum.DatumShiftError as e:
                raise DatumError(f"source {src['name']}: {e}") from e
        with self._static(src) as kept:
            opened = list(kept)
            try:
                for lat_i, lon_i in tiles:
                    opened += self._open_tile(src, lat_i, lon_i)
                for ds in opened:
                    if not self._overlaps(ds, west, south, east, north):
                        continue
                    tmp = np.full((n, n), np.nan, dtype=np.float32)
                    try:
                        if src.get("max_valid") is not None:
                            source, extra = self._below(ds, float(src["max_valid"]), (west, south, east, north))
                            if source is None:                 # the window is empty: nothing of this file here
                                continue
                        else:
                            source, extra = rasterio.band(ds, 1), {"src_nodata": ds.nodata}
                        dst_transform, dst_crs = transform, "EPSG:4326"
                        frame = datum.source_frame(ds.crs) if heights else None
                        if frame:                           # NAD83: the grid's points in that frame
                            dlon, dlat = datum.frame_offset(frame[0], (west + east) / 2, (south + north) / 2)
                            dst_transform = type(transform).translation(dlon, dlat) * transform
                            dst_crs = frame[1]
                        reproject(source=source, destination=tmp, dst_transform=dst_transform, dst_crs=dst_crs,
                                  dst_nodata=np.nan, resampling=resampling, **extra)
                    except Exception as e:
                        raise SourceError(f"source {src['name']}: reading {ds.name} for {label} failed: {e}") from e
                    take = np.isnan(out) & np.isfinite(tmp)
                    out[take] = tmp[take]
                if heights and np.isfinite(out).any():
                    try:
                        shift = datum.shift_grid(codes, transform, n)
                    except datum.DatumShiftError as e:
                        raise DatumError(f"source {src['name']}: {e}") from e
                    if shift is not None:
                        out = np.where(out == 0, out, out + shift)
            finally:
                for ds in opened[len(kept):]:                  # per-tile files are not reused
                    ds.close()
        return out

    def merge(self, transform, n: int, bounds: tuple[float, float, float, float], label: str,
              tiles: list[tuple[int, int]], skipped: list | None = None):
        """An n x n grid (geographic, `transform`) filled pixel by pixel from the sources in order: (float32
        array with NaN where no source has data, {source name: fraction filled}). bounds: west, south, east,
        north of the grid (with its half-pixel margin); tiles: the 1x1 degree tiles whose per-tile files
        (templated paths) are read.

        A source with "mask": {"paths": [...], "exclude": [classes]} gives up the pixels where the mask raster
        (e.g. ESA WorldCover, read by majority onto the grid) has one of those classes; they fall through to
        the next source. A source with "max_valid" gives up its pixels at or above that height (read as nodata,
        before resampling), e.g. DeltaDTM's 30 m clip plateau. With `skipped` (a list), unreadable sources are recorded
        for retry unless explicitly required. Datum errors always abort the merge."""
        import rasterio
        from rasterio.warp import Resampling

        dst = np.full((n, n), np.nan, dtype=np.float32)
        stats: dict[str, float] = {}
        with rasterio.Env(**self.env):
            for src in self.sources:
                if not np.isnan(dst).any():
                    break
                try:
                    tmp = self._read(src, transform, n, bounds, label, tiles, Resampling.bilinear)
                    if src.get("min_valid") is not None:  # e.g. sentinel values some products use
                        tmp[tmp < float(src["min_valid"])] = np.nan
                    mask = src.get("mask")
                    if mask and np.isfinite(tmp).any():
                        m = self._read({"name": f"{src['name']} (mask)", "paths": mask["paths"]}, transform, n,
                                       bounds, label, tiles, Resampling.mode, heights=False)
                        tmp[np.isin(m, [float(c) for c in mask.get("exclude", [])])] = np.nan
                except SourceError as e:
                    _forget_failures()
                    if skipped is None or src.get("if_unavailable", "skip") != "skip" or isinstance(e, DatumError):
                        raise
                    log.warning("%s: leaving out %s for now (%s)", label, src["name"], e)
                    skipped.append(src["name"])
                    continue
                take = np.isnan(dst) & np.isfinite(tmp)
                dst[take] = tmp[take]
                if take.any():
                    stats[src["name"]] = float(take.sum()) / dst.size
        return dst, stats

    def path(self, lat_i: int, lon_i: int) -> Path:
        return self.out / f"{terrain.tile_name(lat_i, lon_i)}.npy"

    def _bump_rev(self, lat_i: int, lon_i: int, changed: bool):
        if changed:
            r = tile_rev(self.out, lat_i, lon_i) + 1
            self.path(lat_i, lon_i).with_suffix(".rev").write_text(str(r))
            log.info("%s changed: revision %d", terrain.tile_name(lat_i, lon_i), r)

    def build(self, lat_i: int, lon_i: int, force: bool = False) -> "np.ndarray | None":
        """The merged tile (float32, N x N, row 0 = north edge), built and saved if not there yet;
        None for open sea (no source has data and there is no skadi tile), like Tiles.tile(). A provisional
        tile (built without an unreachable optional source) is rebuilt once RETRY_S has passed."""
        f = self.path(lat_i, lon_i)
        sea = f.with_suffix(".sea")
        prov = f.with_suffix(".provisional")

        def built() -> bool:
            return f.exists() or sea.exists() or f.with_suffix(".plain").exists()

        def stored():                                      # None: use the plain (skadi) tile, or open sea
            return load_npy(f) if f.exists() else None

        def due() -> bool:                                 # a provisional tile whose hour is up
            deadline = retry_at(prov)
            return deadline is not None and time.time() >= deadline

        if not force and built() and not due():
            return stored()
        # one build of a tile at a time, among this process's threads and across the horizon worker processes
        name = terrain.tile_name(lat_i, lon_i)
        with self.tile_locks(name), terrain.file_lock(self.out / ".locks" / name):
            retry = not force and built()
            if retry and not due():                        # another process just retried it
                return stored()
            if retry:
                try:
                    with self.slots:
                        return self._build(lat_i, lon_i, f, sea, prov)
                except Exception as e:                     # keep the provisional tile, try again in an hour
                    prov.touch()
                    log.warning("%s: still provisional (%s)", terrain.tile_name(lat_i, lon_i), e)
                    return stored()
            with self.slots:
                return self._build(lat_i, lon_i, f, sea, prov)

    def _build(self, lat_i: int, lon_i: int, f: Path, sea: Path, prov: Path) -> "np.ndarray | None":
        from rasterio.transform import Affine
        name = terrain.tile_name(lat_i, lon_i)
        # a rebuild that changes the heights raises the tile's revision (tile_rev), which is part of the
        # terrain version of every horizon reaching it (serve.Horizons.layers_version)
        plain = f.with_suffix(".plain")
        old = (np.load(f) if f.exists() else "sea" if sea.exists()
               else "plain" if plain.exists() else None)
        t0 = time.time()
        # sample centres on the 1" grid lines, edges included (like .hgt)
        transform = Affine(STEP, 0, lon_i - STEP / 2, 0, -STEP, lat_i + 1 + STEP / 2)
        skipped: list[str] = []
        dst, stats = self.merge(transform, N, (lon_i - STEP, lat_i - STEP, lon_i + 1 + STEP, lat_i + 1 + STEP),
                                name, [(lat_i, lon_i)], skipped=skipped)
        rest = np.isnan(dst)
        base = None
        if rest.any():
            base = self.base.tile(lat_i, lon_i) if self.base is not None else None
            if base is not None and base.shape == dst.shape:
                dst[rest] = base[rest]
                if (dst[rest] > 0).any():                  # land from the plain tile: EGM96 -> EGM2008
                    try:
                        shift = datum.shift_grid(datum.parse(BASE_VERTICAL), transform, N)
                    except datum.DatumShiftError as e:
                        raise DatumError(f"the plain tiles: {e}") from e
                    if shift is not None:
                        land = rest & (dst != 0) & np.isfinite(shift)
                        dst[land] += shift[land]
                stats["skadi (fallback)"] = float(rest.sum()) / dst.size
            else:                                          # no tile anywhere: open sea
                dst[rest] = 0.0
                stats["sea (no data)"] = float(rest.sum()) / dst.size
        with self.lock:
            return self._write(lat_i, lon_i, f, sea, prov, dst, stats, skipped, old, t0)

    def _write(self, lat_i: int, lon_i: int, f: Path, sea: Path, prov: Path, dst: np.ndarray, stats: dict,
               skipped: list, old, t0: float) -> "np.ndarray | None":
        """The merged tile (or its marker) saved, its revision raised if the heights changed."""
        name = terrain.tile_name(lat_i, lon_i)
        plain = f.with_suffix(".plain")
        # built without a source that couldn't be read (e.g. FABDEM's server down): kept, as better than the
        # plain tiles, but provisional - rebuilt on first use after RETRY_S until every source answers
        if skipped:
            prov.write_text(json.dumps({"skipped": skipped}))
        else:
            prov.unlink(missing_ok=True)
        if stats.get("sea (no data)") == 1.0:              # all sea: a marker, not 52 MB of zeros
            sea.write_text("")
            for x in (f, plain, f.with_suffix(".json")):
                x.unlink(missing_ok=True)
            self._bump_rev(lat_i, lon_i, old is not None and old != "sea")
            log.info("%s is open sea", name)
            return None
        if set(stats) == {"skadi (fallback)"} and not (dst > 0).any():  # no source has data, no land (e.g. sea
            plain.write_text("")                           # where the plain tile has depths): a marker, not a copy
            for x in (f, sea, f.with_suffix(".json")):     # of the plain tile, which is then read instead
                x.unlink(missing_ok=True)
            self._bump_rev(lat_i, lon_i, old is not None and old != "plain"
                           and (isinstance(old, str) or not np.array_equal(old, dst)))
            log.info("%s: no source has data, the plain tile is used", name)
            return None
        tmpf = f.with_name(f"{f.stem}.{os.getpid()}.tmp.npy")
        np.save(tmpf, dst)
        os.replace(tmpf, f)
        sea.unlink(missing_ok=True)
        plain.unlink(missing_ok=True)
        self._bump_rev(lat_i, lon_i, old is not None and (isinstance(old, str) or not np.array_equal(old, dst)))
        info = {"tile": name, "built": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "seconds": round(time.time() - t0, 1), "fraction_by_source": {k: round(v, 4) for k, v in stats.items()}}
        if skipped:
            info["provisional_without"] = skipped
        f.with_suffix(".json").write_text(json.dumps(info, indent=1))
        log.info("built %s in %.1f s: %s%s", name, time.time() - t0, ", ".join(f"{k} {v:.0%}" for k, v in stats.items()),
                 f" (provisional, without {', '.join(skipped)})" if skipped else "")
        terrain.report_timing("tile", time.time() - t0)
        return load_npy(f)


def slim(out: Path) -> tuple[int, int]:
    """Replace built tiles that no source contributed to (all "skadi (fallback)", e.g. open sea where the plain
    tile has depths) by .plain markers, as builds now do: the same heights, read from the plain tile. Their
    revision is unchanged. Returns (tiles replaced, bytes freed)."""
    n = freed = 0
    for j in sorted(Path(out).glob("*.json")):
        f = j.with_suffix(".npy")
        try:
            frac = json.loads(j.read_text()).get("fraction_by_source", {})
        except (OSError, ValueError):
            continue
        if set(frac) != {"skadi (fallback)"} or not f.exists() or j.with_suffix(".provisional").exists():
            continue
        freed += f.stat().st_size
        j.with_suffix(".plain").write_text("")
        f.unlink()
        j.unlink()
        n += 1
    return n, freed


def tile_rev(out: Path, lat_i: int, lon_i: int) -> int:
    """How many times a merged tile was rebuilt with different heights (0: as first built, or not built)."""
    try:
        return int((Path(out) / f"{terrain.tile_name(lat_i, lon_i)}.rev").read_text())
    except (OSError, ValueError):
        return 0


def tile_fields(lat_i: int, lon_i: int) -> dict:
    """Fields for templated source paths, for the 1x1 degree tile with south-west corner (lat_i, lon_i):
    {ns}/{ew}: n/s and e/w of the NORTH-WEST corner, {lat_top:02d}/{lon_left:03d}: its absolute values
    (USGS 3DEP naming, e.g. n41w074 = 40..41N, 74..73W); {NS}/{EW} upper-case; {lat}/{lon}: lat_i/lon_i;
    {name}: the server's own tile name (e.g. N40W074, south-west corner, like SRTM / FABDEM);
    {NS_sw}/{lat_sw}: N/S and absolute latitude of the SOUTH-west corner (ALOS: ALPSMLC30_N040W074_DSM.tif);
    {name3}: the 3x3 degree block holding the tile, by its south-west corner (ESA WorldCover: N39W075);
    {name10}/{name10_end}: the south-west and north-east corners of its 10x10 degree block (FABDEM's zips:
    N40W080-N50W070)."""
    top = lat_i + 1
    b3, b10 = (lat_i // 3 * 3, lon_i // 3 * 3), (lat_i // 10 * 10, lon_i // 10 * 10)
    return {"ns": "n" if top >= 0 else "s", "ew": "e" if lon_i >= 0 else "w",
            "NS": "N" if top >= 0 else "S", "EW": "E" if lon_i >= 0 else "W",
            "lat_top": abs(top), "lon_left": abs(lon_i), "lat": lat_i, "lon": lon_i,
            "name": terrain.tile_name(lat_i, lon_i),
            "NS_sw": "N" if lat_i >= 0 else "S", "lat_sw": abs(lat_i),
            "name3": terrain.tile_name(*b3),
            "name10": terrain.tile_name(*b10), "name10_end": terrain.tile_name(b10[0] + 10, b10[1] + 10)}


# ------------------------------------------------------------------------------------------------------------
# Fine near-range terrain (terrain.fine): a finer grid for the terrain close to the observer
# ------------------------------------------------------------------------------------------------------------
FINE_CHUNK_DEG = 0.1        # fine data is kept in 0.1 x 0.1 degree chunks (1081 x 1081 at 1/3")
FINE_VERSION = 2


def fine_signature(cfg_fine: dict | None) -> str | None:
    srcs = enabled_sources(cfg_fine, fine=True)
    if not srcs:
        return None
    blob = json.dumps({"v": FINE_VERSION, "step": float(cfg_fine.get("step_arcsec", 1 / 3)),
                       "s": [_source_key(s) for s in srcs]}, sort_keys=True)
    return hashlib.sha1(blob.encode()).hexdigest()[:10]


def _source_key(s: dict) -> list:
    """What of a source goes into a signature: name, paths and vertical datum, and its open options, mask and max_valid when it
    has them (so sources without them keep the signature they had). Not if_unavailable: it doesn't change the
    heights of a finished tile."""
    return ([s["name"], s["paths"], {"vertical_crs": s.get("vertical_crs"), "to": "EPSG:3855"}] + ([s["open_options"]] if s.get("open_options") else [])
            + ([{"mask": s["mask"]}] if s.get("mask") else [])
            + ([{"max_valid": s["max_valid"]}] if s.get("max_valid") is not None else []))


class FineTiles:
    """Heights from a finer elevation model, for terrain within `max_km` of the observer (terrain.py).

    The angle a ridge subtends is its height error over its distance, so the terrain nearby needs the most
    precise data: 5 m at 5 km is 3.4' - about 15 s of sunrise at 32 N, more at higher latitudes (Keller &
    Hall 2022) - while the same 5 m at 50 km is 0.3'. A 1" (30 m) grid also shaves the tops off narrow
    ridges. Where a finer bare-earth model is free (USGS 3DEP 1/3", ~10 m, in the US; lidar DTMs) this reads
    it for the near range only: built on demand in 0.1 degree chunks of `step_arcsec`, merged from
    terrain.fine.sources like the 1" layers, and NaN where none of them has data (the caller then uses the
    1" tiles). A chunk with no data at all is a marker file."""

    def __init__(self, cfg: dict, max_in_memory: int = 48):
        fine = cfg["terrain"].get("fine") or {}
        self.sig = fine_signature(fine)
        if not self.sig:
            raise ValueError("terrain.fine.sources has no enabled source")
        self.max_km = float(fine.get("max_km", 10.0))
        self.step = float(fine.get("step_arcsec", 1 / 3)) / 3600.0
        self.n = int(round(FINE_CHUNK_DEG / self.step)) + 1
        sources = enabled_sources(fine, fine=True)
        self.names = [s["name"] for s in sources]
        base = Path(fine.get("dir") or Path(cfg["data_dir"]) / "dem-fine")
        self.dir = base / self.sig
        self.dir.mkdir(parents=True, exist_ok=True)
        self.builder = None
        if fine.get("auto_build", True):
            try:
                self.builder = Builder({**fine, "sources": sources}, self.dir, None)
            except ImportError:
                log.warning("terrain.fine needs rasterio to build chunks: only prebuilt ones are used")
        self._init_state(max_in_memory)

    @classmethod
    def from_dir(cls, folder: Path, max_km: float = 10.0, step_arcsec: float = 1 / 3,
                 max_in_memory: int = 48) -> "FineTiles":
        """The chunks already built in `folder` (a <terrain.fine.dir>/<signature> folder, named by it), read only:
        nothing is built, and no config is needed (make_horizon.py --fine)."""
        self = cls.__new__(cls)
        self.dir = Path(folder)
        if not self.dir.is_dir():
            raise FileNotFoundError(f"no fine terrain folder {self.dir}")
        self.sig, self.names, self.builder = self.dir.name, [], None
        self.max_km = float(max_km)
        self.step = float(step_arcsec) / 3600.0
        self.n = int(round(FINE_CHUNK_DEG / self.step)) + 1
        self._init_state(max_in_memory)
        return self

    def _init_state(self, max_in_memory: int) -> None:
        self.cache: "OrderedDict[tuple[int, int], np.ndarray | None]" = OrderedDict()
        self.max = max_in_memory
        self.lock = threading.Lock()
        self.failed: dict[tuple[int, int], float] = {}     # chunk -> when a build failed (retried later)
        self.chunk_locks = KeyedLocks()                    # a chunk is built by one thread at a time
        self.slots = threading.BoundedSemaphore(MAX_PARALLEL_BUILDS)

    @property
    def step_m(self) -> float:
        return self.step * 111195.0

    def chunk_name(self, k: tuple[int, int]) -> str:
        return f"{'n' if k[0] >= 0 else 's'}{abs(k[0]):04d}{'e' if k[1] >= 0 else 'w'}{abs(k[1]):04d}"

    def chunk(self, k: tuple[int, int]) -> "np.ndarray | None":
        with self.lock:
            if k in self.cache:
                self.cache.move_to_end(k)
                return self.cache[k]
        a = self._load_or_build(k)
        if a is None and time.time() - self.failed_at(k) < 3600:
            return None                                  # not kept: retried once the hour is up
        with self.lock:
            self.cache[k] = a
            if len(self.cache) > self.max:
                self.cache.popitem(last=False)
        return a

    def _load_or_build(self, k: tuple[int, int]) -> "np.ndarray | None":
        f = self.dir / f"{self.chunk_name(k)}.npy"
        if f.exists():
            return load_npy(f)
        if f.with_suffix(".none").exists() or self.builder is None:
            return None
        with self.chunk_locks(k), terrain.file_lock(self.dir / ".locks" / self.chunk_name(k)):
            if f.exists() or f.with_suffix(".none").exists():
                return self._load_or_build(k)
            with self.slots:
                return self._build(k, f)

    def failed_at(self, k: tuple[int, int]) -> float:
        """When a build of this chunk last failed (0: never): here, or in another process (a .failed marker:
        horizons are built in worker processes, and the API process estimates what is left to build)."""
        try:
            on_disk = (self.dir / f"{self.chunk_name(k)}.failed").stat().st_mtime
        except OSError:
            on_disk = 0.0
        return max(self.failed.get(k, 0.0), on_disk)

    def _build(self, k: tuple[int, int], f: Path) -> "np.ndarray | None":
        if time.time() - self.failed_at(k) < 3600:
            return None
        from rasterio.transform import Affine
        lat0, lon0 = k[0] * FINE_CHUNK_DEG, k[1] * FINE_CHUNK_DEG
        st, top = self.step, lat0 + FINE_CHUNK_DEG
        transform = Affine(st, 0, lon0 - st / 2, 0, -st, top + st / 2)
        bounds = (lon0 - st, lat0 - st, lon0 + FINE_CHUNK_DEG + st, top + st)
        t0 = time.time()
        try:
            # the 1x1 degree files around the chunk: its edge samples can lie in a neighbour's
            dst, stats = self.builder.merge(transform, self.n, bounds, self.chunk_name(k),
                                            tiles_in(lat0 - st, lon0 - st, top + st, lon0 + FINE_CHUNK_DEG + st))
        except SourceError as e:                           # DatumError too
            self.failed[k] = time.time()
            try:
                f.with_suffix(".failed").write_text("")
            except OSError:
                pass
            log.warning("fine terrain %s not built (%s); using the 1\" tiles there", self.chunk_name(k), e)
            return None
        if not stats:
            f.with_suffix(".none").write_text("")
            return None
        tmpf = f.with_name(f"{f.stem}.{os.getpid()}.tmp.npy")
        np.save(tmpf, dst)
        os.replace(tmpf, f)
        f.with_suffix(".failed").unlink(missing_ok=True)
        log.info("built fine terrain %s in %.1f s: %s", self.chunk_name(k), time.time() - t0,
                 ", ".join(f"{n} {v:.0%}" for n, v in stats.items()))
        terrain.report_timing("fine", time.time() - t0)
        return load_npy(f)

    def missing(self, s: float, w: float, n: float, e: float) -> int:
        """How many chunks in the box would be built on first use (none on disk, not known empty, not failed
        within the hour): reads only file names, builds nothing."""
        if self.builder is None:
            return 0
        f = lambda x: math.floor(x / FINE_CHUNK_DEG + 1e-9)   # noqa: E731
        n_missing = 0
        for i in range(f(s), f(n) + 1):
            for j in range(f(w), f(e) + 1):
                p = self.dir / f"{self.chunk_name((i, j))}.npy"
                if not p.exists() and not p.with_suffix(".none").exists() \
                        and time.time() - self.failed_at((i, j)) >= 3600:
                    n_missing += 1
        return n_missing

    def version(self, s: float, w: float, n: float, e: float) -> str | None:
        """What the fine data adds over this box: None where it has no data, its signature where it has, and
        the signature + '-partial' while a chunk there could not be built (retried after an hour). Loads or
        builds every chunk in the box: the same ones a horizon there reads."""
        f = lambda x: math.floor(x / FINE_CHUNK_DEG + 1e-9)   # noqa: E731
        keys = [(i, j) for i in range(f(s), f(n) + 1) for j in range(f(w), f(e) + 1)]
        data = [self.chunk(k) is not None for k in keys]
        if any(time.time() - self.failed_at(k) < 3600 for k in keys):
            return f"{self.sig}-partial"
        return self.sig if any(data) else None

    def heights(self, lat: np.ndarray, lon: np.ndarray) -> np.ndarray:
        """Bilinear heights (m), NaN where the fine data has none (outside its sources, or not built)."""
        lat = np.asarray(lat, dtype=np.float64)
        lon = (np.asarray(lon, dtype=np.float64) + 180) % 360 - 180
        out = np.full(lat.shape, np.nan)
        ki = np.floor(lat / FINE_CHUNK_DEG + 1e-9).astype(int)
        kj = np.floor(lon / FINE_CHUNK_DEG + 1e-9).astype(int)
        keys = ki * 100000 + kj
        for key in np.unique(keys):
            m = keys == key
            k = (int(ki[m].flat[0]), int(kj[m].flat[0]))
            a = self.chunk(k)
            if a is None:
                continue
            r = (k[0] * FINE_CHUNK_DEG + FINE_CHUNK_DEG - lat[m]) / self.step
            c = (lon[m] - k[1] * FINE_CHUNK_DEG) / self.step
            i = np.clip(r.astype(int), 0, self.n - 2)
            j = np.clip(c.astype(int), 0, self.n - 2)
            fy, fx = r - i, c - j
            out[m] = (a[i, j] * (1 - fy) * (1 - fx) + a[i, j + 1] * (1 - fy) * fx
                      + a[i + 1, j] * fy * (1 - fx) + a[i + 1, j + 1] * fy * fx)
        return out


def build_fine(cfg: dict, around, bbox, km: float | None, example: bool = False) -> int:
    """dem_layers.py build-fine: every fine chunk within km of a point (or in a box), built and kept, one at a
    time (as the server does). Chunks already built are skipped; a failed one is listed and built by running it
    again (or by the first request that needs it)."""
    fine = json.loads((ROOT / "config.example.json").read_text())["terrain"]["fine"] if example \
        else cfg["terrain"].get("fine")
    if not fine_signature(fine):
        print("no enabled terrain.fine sources" + ("" if example else " in config.json (try --example)"))
        return 1
    ft = FineTiles({**cfg, "terrain": {**cfg["terrain"], "fine": fine}})
    if around:
        r = km if km is not None else ft.max_km
        dlat, dlon = r / 111.19, r / (111.19 * max(0.05, math.cos(math.radians(around[0]))))
        bbox = (around[0] - dlat, around[1] - dlon, around[0] + dlat, around[1] + dlon)
    s, w, n, e = bbox
    f = lambda x: math.floor(x / FINE_CHUNK_DEG + 1e-9)   # noqa: E731
    keys = [(i, j) for i in range(f(s), f(n) + 1) for j in range(f(w), f(e) + 1)]
    have = lambda k: (ft.dir / f"{ft.chunk_name(k)}.npy").exists() or (ft.dir / f"{ft.chunk_name(k)}.none").exists()  # noqa: E731
    todo = [k for k in keys if not have(k)]
    log.info("%d chunks (%.2f..%.2f N, %.2f..%.2f E) in %s: %d already built, %d to build", len(keys), s, n, w, e,
             ft.dir, len(keys) - len(todo), len(todo))
    t0, built, empty, failed = time.time(), 0, 0, []
    for m, k in enumerate(todo, 1):
        a = ft.chunk(k)
        if a is not None:
            built += 1
        elif k in ft.failed:
            failed.append(ft.chunk_name(k))
        else:
            empty += 1
        el = time.time() - t0
        log.info("%d/%d %s; about %.0f min left", m, len(todo), ft.chunk_name(k), el / m * (len(todo) - m) / 60)
    log.info("done in %.1f min: %d built, %d without fine data, %d failed%s", (time.time() - t0) / 60, built, empty,
             len(failed), f" ({', '.join(failed)}: run again)" if failed else "")
    return 1 if failed else 0


def test_fine(cfg: dict, lat: float, lon: float, example: bool = False) -> int:
    """dem_layers.py test-fine: one 0.1 degree chunk of fine terrain at (lat, lon), built in a temporary folder
    from the configured (or the example config's) fine sources, against the 1" data the server uses now."""
    import shutil
    import tempfile
    fine = json.loads((ROOT / "config.example.json").read_text())["terrain"]["fine"] if example \
        else cfg["terrain"].get("fine")
    if not fine_signature(fine):
        print("no enabled terrain.fine sources" + ("" if example else " in config.json (try --example)"))
        return 1
    tmp = tempfile.mkdtemp(prefix="test-fine-")
    try:
        ft = FineTiles({"data_dir": tmp, "terrain": {"fine": {**fine, "dir": tmp, "auto_build": True}}})
        if ft.builder is None:
            print("rasterio is not installed: it is needed to build fine terrain")
            return 1
        k = (math.floor(lat / FINE_CHUNK_DEG + 1e-9), math.floor(lon / FINE_CHUNK_DEG + 1e-9))
        t0 = time.time()
        a = ft.chunk(k)
        took = time.time() - t0
        if a is None:
            print(f"no fine data at {lat}, {lon}" + (" (the build FAILED: see the warning above)" if k in ft.failed
                                                       else " (no source covers it)") + f"; {took:.1f} s")
            return 1
        a = np.asarray(a)
        st = ft.step
        i, j = np.mgrid[0:ft.n:9, 0:ft.n:9]
        plat = k[0] * FINE_CHUNK_DEG + FINE_CHUNK_DEG - i * st
        plon = k[1] * FINE_CHUNK_DEG + j * st
        t = cfg["terrain"]
        coarse = terrain.Tiles(Path(t["tiles_dir"] or Path(cfg["data_dir"]) / "tiles"), t["tiles_url"] or None,
                               layered_dir=layers_dir(cfg))
        c = coarse.heights(plat.ravel(), plon.ravel()).reshape(plat.shape)
        f = a[i, j]
        d = f - c
        ok = np.isfinite(d)
        print(f"chunk {ft.chunk_name(k)} built in {took:.1f} s; fine data at {np.isfinite(a).mean():.0%} of it, "
              f"{np.nanmin(a):.1f} .. {np.nanmax(a):.1f} m")
        print(f"fine - 1\" data: median {np.median(d[ok]):+.2f} m, middle half {np.percentile(d[ok], 25):+.2f} .. "
              f"{np.percentile(d[ok], 75):+.2f} m, 99% within {np.percentile(np.abs(d[ok]), 99):.1f} m "
              f"({ok.sum()} points)")
        if abs(np.median(d[ok])) > 3:
            print("WARNING: the median differs by more than 3 m: a datum or units problem, or the wrong layer")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def make_fine(cfg: dict) -> "FineTiles | None":
    return FineTiles(cfg) if fine_signature(cfg["terrain"].get("fine")) else None


def make_builder(cfg: dict, base_tiles: "terrain.Tiles | None") -> "Builder | None":
    out = layers_dir(cfg)
    if out is None:
        return None
    return Builder(cfg["terrain"]["layers"], out, base_tiles)


def tiles_around(lat: float, lon: float, km: float) -> list[tuple[int, int]]:
    dlat = km / 111.19
    dlon = km / (111.19 * max(0.05, math.cos(math.radians(lat))))
    return tiles_in(lat - dlat, lon - dlon, lat + dlat, lon + dlon)


def tiles_in(s: float, w: float, n: float, e: float) -> list[tuple[int, int]]:
    return [(i, j) for i in range(math.floor(s), math.floor(n) + 1) for j in range(math.floor(w), math.floor(e) + 1)]


def build_list(a, t: dict) -> list[tuple[int, int]]:
    """The tiles `build` was asked for."""
    if a.horizon and a.around:
        ends = terrain.area_ends(a.around[0], a.around[1], a.radius_km)
        return sorted(terrain.horizon_tiles(ends, a.km or float(t["max_km"]), moon=True))
    return tiles_around(a.around[0], a.around[1], a.km or float(t["max_km"])) if a.around else tiles_in(*a.bbox)


def arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=None, help="config.json (default: in the repository folder)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="build merged tiles")
    g = b.add_mutually_exclusive_group(required=True)
    g.add_argument("--around", nargs=2, type=float, metavar=("LAT", "LON"))
    g.add_argument("--bbox", nargs=4, type=float, metavar=("S", "W", "N", "E"))
    b.add_argument("--km", type=float, default=None, help="radius for --around (default terrain.max_km)")
    b.add_argument("--horizon", action="store_true", help="with --around: only the tiles a horizon's rays cross "
                   "(the year's sunrise / sunset and moonrise / moonset directions, out to terrain.max_km from the "
                   "point or the edge of --radius-km), not the whole circle: ~9-12 tiles rather than ~15")
    b.add_argument("--radius-km", type=float, default=0.0, help="with --horizon: the area's own radius around the point")
    b.add_argument("--force", action="store_true", help="rebuild tiles that exist (e.g. after adding source files; "
                   "restart the API afterwards: it keeps tiles in memory, and purges the CDN's horizons when it "
                   "finds a tile's new revision: cdn.py)")
    b.add_argument("--existing", action="store_true", help="only tiles already built (with --force: rebuild "
                   "those; the others are built from the new files when first needed)")
    bf = sub.add_parser("build-fine", help="build the fine-terrain chunks around a place ahead of time, so the first "
                        "horizon request there doesn't wait for them")
    gf = bf.add_mutually_exclusive_group(required=True)
    gf.add_argument("--around", nargs=2, type=float, metavar=("LAT", "LON"))
    gf.add_argument("--bbox", nargs=4, type=float, metavar=("S", "W", "N", "E"))
    bf.add_argument("--km", type=float, default=None, help="radius for --around (default terrain.fine.max_km: what "
                    "a horizon at that point reads; give the city's radius + that for a whole city)")
    bf.add_argument("--example", action="store_true", help="use config.example.json's terrain.fine sources (the "
                    "chunks are kept where the server will look once config.json has the same sources)")
    tf = sub.add_parser("test-fine", help="build the fine-terrain chunk at a place in a temporary folder, time it "
                        "and compare it with the 1\" data (nothing is kept)")
    tf.add_argument("lat", type=float)
    tf.add_argument("lon", type=float)
    tf.add_argument("--example", action="store_true", help="try config.example.json's terrain.fine sources "
                    "(before copying them into config.json)")
    i = sub.add_parser("info", help="show which sources a built tile came from")
    i.add_argument("tile", help="e.g. N40W074")
    sub.add_parser("slim", help="replace built tiles no source contributed to (copies of the plain tile, e.g. "
                   "open sea) by markers, freeing ~52 MB each")
    return ap


def print_info(out: Path, tile: str) -> None:
    """Which sources a built tile came from (or that it is sea, plain or not built), and whether it is provisional."""
    f = out / f"{tile}.json"
    if f.exists():
        print(f.read_text())
    elif (out / f"{tile}.sea").exists():
        print(f"{tile}: open sea (no source and no plain tile has data)")
    elif (out / f"{tile}.plain").exists():
        print(f"{tile}: no source has data; the plain tile is used")
    else:
        print(f"{tile} is not built yet (in {out})")
    p = out / f"{tile}.provisional"
    if p.exists():
        print(f"provisional (built without {', '.join(json.loads(p.read_text() or '{}').get('skipped', []))}); "
              f"rebuilt on its first use after {RETRY_S // 60} min")


def base_tiles(cfg: dict, **kw) -> "terrain.Tiles":
    t = cfg["terrain"]
    return terrain.Tiles(Path(t["tiles_dir"] or Path(cfg["data_dir"]) / "tiles"), t["tiles_url"] or None, **kw)


def download_plain(cfg: dict, a: argparse.Namespace) -> None:
    """No merged layers: horizons use the 1" tiles as they are, so those are what to have ahead."""
    base = base_tiles(cfg, max_in_memory=2)
    todo = build_list(a, cfg["terrain"])
    log.info("no terrain.layers sources: downloading the %d 1\" tiles instead (those not there yet) -> %s",
             len(todo), base.folder)
    for lat_i, lon_i in todo:
        base.tile(lat_i, lon_i)


def build_tiles(cfg: dict, out: Path, a: argparse.Namespace) -> None:
    """The merged tiles `build` asks for (only those already built with --existing)."""
    builder = make_builder(cfg, base_tiles(cfg))
    todo = build_list(a, cfg["terrain"])
    if a.existing:
        todo = [k for k in todo if any(builder.path(*k).with_suffix(x).exists() for x in (".npy", ".sea", ".plain"))]
    log.info("%d tiles -> %s", len(todo), out)
    for lat_i, lon_i in todo:
        builder.build(lat_i, lon_i, force=a.force)


def main(argv=None):
    a = arg_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if a.cmd != "test-fine":   # GDAL's own notes, e.g. a per-tile source's (USGS 3DEP) 404 outside its coverage
        logging.getLogger("rasterio").setLevel(logging.WARNING)

    cfg = load_config(a.config)
    if a.cmd == "test-fine":
        return test_fine(cfg, a.lat, a.lon, a.example)
    if a.cmd == "build-fine":
        return build_fine(cfg, a.around, a.bbox, a.km, a.example)
    out = layers_dir(cfg)
    if out is None and a.cmd == "build":
        return download_plain(cfg, a)
    if out is None:
        raise SystemExit("terrain.layers.sources has no enabled source in the config: nothing to build")
    if a.cmd == "info":
        return print_info(out, a.tile)
    if a.cmd == "slim":
        n, freed = slim(out)
        print(f"{n} tiles that were only a copy of the plain tile replaced by markers: {freed / 1e9:.2f} GB freed")
        return None
    return build_tiles(cfg, out, a)


if __name__ == "__main__":
    raise SystemExit(main())
