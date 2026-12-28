#!/usr/bin/env python3
"""Prepare the server's terrain and horizons ahead of requests, so a visitor doesn't wait for them.

    venv/bin/python -m zemaneh_shamayim.server.prebuild                      # after a deploy: every horizon visitors have asked for, again,
                                                     # the listed places' areas, and the regions' base surfaces
    venv/bin/python -m zemaneh_shamayim.server.prebuild --region-areas       # and every official area in the regions (Israel: all of it)
    venv/bin/python -m zemaneh_shamayim.server.prebuild --fine --tiles       # the listed places' fine terrain and 1" tiles
    venv/bin/python -m zemaneh_shamayim.server.prebuild --3d --only "Los Angeles"   # the 3D view's tiles for one listed place
    venv/bin/python -m zemaneh_shamayim.server.prebuild --dry-run            # only say what it would do

(deploy/prebuild.sh runs it as the service user; deploy/prebuild-fine.sh is the old name, still understood.)

Where, three sources:
  demand   every horizon in the server's cache (<data_dir>/horizons): the places visitors actually asked for,
           anywhere in the world. Files from before a deploy that changed the cache key are still there under
           their old keys, so they are exactly the list to compute again; remove them only after this has run.
  places   deploy/prebuild-places.txt: the main communities (name|lat|lon|km: the community's own radius plus
           terrain.fine.max_km, 10), for a first visitor there and for the jobs that need a list (fine, 3D).
  regions  deploy/prebuild-regions.txt: whole regions (name|south,west,north,east), at first Israel.

What, in this order (each skips what is already done, so a run can be stopped and started again):
  --tiles         the 1" merged tiles a listed place's horizons cross (dem_layers.py build --horizon)
  --fine          a listed place's fine near-range terrain (dem_layers.py build-fine): only where terrain.fine's
                  sources have data (the US, Canada, France); elsewhere its chunks are tried once and marked empty
  --base          a listed place's base-level surfaces (terrain_base.py build); --regions does the regions'
  --regions       the regions' base-level surfaces (Israel: ~260, ~30-40 min, ~20 MB) [default]
  --horizons      ask the running API for every horizon of the demand and of the listed places' official areas
                  [default]. The API builds what each needs (tiles, fine chunks, base surfaces) as a request
                  would, terrain.max_parallel at a time, and the answer is then in its cache. For a place
                  visitors use, this alone does all of the above.
  --popular LOG.. with --horizons: the stored horizons that the web server's access logs show visitors asking
                  for go first, the most visitors first. The logs are only read; no address is kept.
  --delete-old    with --horizons: once a place's horizon is in the cache, its old ones (an earlier algorithm's or
                  terrain's) are deleted, as server.cleanup would. Going back to the version before then means
                  computing them again.
  --min-free-gb N stop, with what is done kept, when the disk has less than this free (default terrain.min_free_gb;
                  deploy/prebuild.sh keeps clear of what the forecasts' downloads need)
  --region-areas  with --horizons: also every official area in the regions (Israel: a few thousand, hours of
                  CPU), so a first visit anywhere there is answered at once
  --3d            the 3D view's terrain tiles for the listed places (cesium_terrain.py build): 15-80 min a city,
                  so only on request, and only for the list

The fine terrain matters only for the visible sunrise (the near range and the observer's own ground); the base
level reads the 1" tiles alone, so it does not depend on --fine or on the list's fine coverage.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import gzip
import json
import logging
import math
import re
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from pathlib import Path

from zemaneh_shamayim.areas import areas
from zemaneh_shamayim.common import ROOT, DiskFloor, Progress, fmt_duration  # noqa: F401  (Progress: also read from here)

PLACES_FILE = ROOT / "deploy" / "prebuild-places.txt"
REGIONS_FILE = ROOT / "deploy" / "prebuild-regions.txt"
FINE_MAX_KM = 10.0     # the list's km is the community's radius plus this (terrain.fine.max_km)

log = logging.getLogger("prebuild")


# ─── Where ─────────────────────────────────────────────────────────────────────

def read_list(path: Path, fields: int) -> list[list[str]]:
    """Lines of name|... (blank lines and # comments skipped)."""
    out = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) != fields:
            raise SystemExit(f"{path.name}: expected {fields} fields separated by |: {line}")
        out.append(parts)
    return out


def places(only: str | None = None) -> list[dict]:
    """deploy/prebuild-places.txt: [{name, lat, lon, radius_km (the community's own), km (with the fine range)}]"""
    out = []
    for name, lat, lon, km in read_list(PLACES_FILE, 4):
        if only and only not in name:
            continue
        out.append({"name": name, "lat": float(lat), "lon": float(lon), "km": float(km),
                    "radius_km": max(float(km) - FINE_MAX_KM, 0.0)})
    return out


def regions(only: str | None = None) -> list[dict]:
    """deploy/prebuild-regions.txt: [{name, bbox: [s, w, n, e]}]"""
    out = []
    for name, box in read_list(REGIONS_FILE, 2):
        if only and only not in name:
            continue
        bbox = [float(v) for v in box.split(",")]
        if len(bbox) != 4 or not (bbox[0] < bbox[2] and bbox[1] < bbox[3]):
            raise SystemExit(f"{REGIONS_FILE.name}: {name}: the box must be south,west,north,east")
        out.append({"name": name, "bbox": bbox})
    return out


def stored_params(stored: dict, algo: int | None = None) -> dict:
    """A cached horizon's "params" (terrain.horizon_set's: lat, lon, radiusKm, bbox, gridM, eyeM, heightM, minKm,
    maxKm, moon) as Horizons.params gives them, the request's (radius_km, grid_m, eye, height, min_km, moon): what
    the query is made from. grid_m only counts with a radius or a box (horizon_set is given 100 otherwise).
    algo: the horizon's terrain.algo (default: today's); one from before areas were stored by their ID may be an area's ("maybe_area")."""
    from zemaneh_shamayim.server import serve  # noqa: PLC0415
    p = {"lat": stored["lat"], "lon": stored["lon"], "bbox": stored.get("bbox"),
         "radius_km": stored.get("radiusKm") or 0.0, "grid_m": stored.get("gridM"), "eye": stored["eyeM"],
         "height": stored.get("heightM"), "min_km": stored["minKm"]}
    if "areaId" in stored:
        p["area_id"] = stored["areaId"]
    elif p["bbox"] and algo is not None and algo < serve.AREA_KEY_ALGO:
        p["maybe_area"] = True
    if stored.get("borders") is False:
        p["borders"] = False
    if stored.get("moon"):
        p["moon"] = True
    return p


def query_from_params(p: dict) -> dict[str, str]:
    """The /v1/horizon query that gives a cached horizon's params again (Horizons.params, from stored_params), so
    the same cache key. requery restores official searches using their area ID or a legacy oversized box."""
    q: dict[str, str] = {}
    if p.get("bbox"):
        q["bbox"] = ",".join(f"{v:.5f}" for v in p["bbox"])
        q["grid_m"] = f"{p['grid_m']:g}"
    else:
        q["lat"], q["lon"] = f"{p['lat']:.5f}", f"{p['lon']:.5f}"
        if p.get("radius_km"):
            q["radius_km"] = f"{p['radius_km']:g}"
            q["grid_m"] = f"{p['grid_m']:g}"
        elif p.get("height") is not None:
            q["height"] = f"{p['height']:g}"
    q["eye"] = f"{p['eye']:g}"
    q["min_km"] = f"{p['min_km']:g}"
    if p.get("moon"):
        q["moon"] = "1"
    if p.get("borders") is False:
        q["borders"] = "0"
    return q


def area_query_for_box(index, cfg: dict, bbox: list[float], area_id: str | None = None) -> dict[str, str] | None:
    """Find a point and lookup rule selecting the cached area. Older entries only carry a box."""
    from zemaneh_shamayim.server import serve  # noqa: PLC0415
    s, w, n, e = bbox
    tol = 1e-3                                            # the R-tree keeps 32-bit floats
    con = index.connect()
    try:
        rows = con.execute("SELECT id FROM areas_box WHERE w BETWEEN ? AND ? AND e BETWEEN ? AND ? "
                           "AND s BETWEEN ? AND ? AND n BETWEEN ? AND ?",
                           (w - tol, w + tol, e - tol, e + tol, s - tol, s + tol, n - tol, n + tol)).fetchall()
        found = [index.area(con, rowid) for (rowid,) in rows]
    finally:
        con.close()
    for a in found:
        if a is None or (area_id is not None and a["id"] != area_id):
            continue
        if [round(v, 5) for v in a["bbox"]] != [round(v, 5) for v in bbox]:
            continue
        pt = inside_point(a)
        if not pt:
            continue
        for rule, name in (("city", "auto"), ("finest", "finest")):
            chosen = serve.find_area(index, cfg, pt[0], pt[1], rule)
            if chosen is not None and chosen["id"] == a["id"]:
                return {"lat": str(pt[0]), "lon": str(pt[1]), "area": name}
    return None


def requery(p: dict, cfg: dict, index) -> dict[str, str] | None:
    """Replay the original search options, resolving an official area by an interior point. An old box small enough
    for a visitor to have asked for is an area's when it is exactly that area's box."""
    q = query_from_params(p)
    own = "area_id" not in p and (not p.get("bbox") or
                                  areas.half_diagonal_km(p["bbox"]) <= float(cfg["terrain"]["max_radius_km"]))
    if own and not p.get("maybe_area"):
        return q
    aq = index is not None and area_query_for_box(index, cfg, p["bbox"], p.get("area_id"))
    if not aq:
        return q if own else None
    return {**aq, **{k: q[k] for k in ("grid_m", "eye", "min_km", "moon", "borders") if k in q}}


# A horizon request in a web server's access log (nginx's "combined" format): the client's address, the query.
LOGGED = re.compile(r'^(\S+) [^"]*"GET [^" ]*/v1/horizon\?([^" ]+) ')


def place_key(lat: float, lon: float, bbox) -> tuple:
    """What a logged request and a stored horizon of the same place share: the box, else the point."""
    return ("box", *(round(v, 5) for v in bbox)) if bbox else ("point", round(lat, 5), round(lon, 5))


def visitors(logs: list[Path], cfg: dict, index) -> dict[tuple, int]:
    """{place_key: how many client addresses asked for it} in the access logs (.gz ones too). An address counts
    once for a place, however often it asked again while the answer was being computed. A log that can't be
    read is said and left out."""
    from zemaneh_shamayim.server import serve  # noqa: PLC0415
    asked: dict[str, set[str]] = {}                       # query string -> addresses
    for path in logs:
        try:
            with (gzip.open if path.suffix == ".gz" else open)(path, "rt", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    m = LOGGED.match(line)
                    if m:
                        asked.setdefault(m[2], set()).add(m[1])
        except (OSError, EOFError) as e:
            log.warning("couldn't read %s (%s): left out of the order", path, e)
    places_: dict[tuple, set[str]] = {}
    for query, who in asked.items():
        q = urllib.parse.parse_qs(query)
        try:
            bbox = [float(v) for v in q["bbox"][0].split(",")] if "bbox" in q else None
            lat, lon = (float(q["lat"][0]), float(q["lon"][0])) if "lat" in q else (0.0, 0.0)
            if "area" in q and index is not None:          # the same area, and box, as the server picks
                run = serve.resolve_area(index, cfg, q)[0]
                if "bbox" in run:
                    bbox = [float(v) for v in run["bbox"][0].split(",")]
        except (ValueError, KeyError, IndexError):
            continue                                       # not a query the server would have answered
        places_.setdefault(place_key(lat, lon, bbox), set()).update(who)
    return {k: len(who) for k, who in places_.items()}


def read_params(f: Path) -> dict:
    """A cached horizon's params (stored_params). They and its terrain are written last, after megabytes of points
    that needn't be parsed (serve.py Horizons._build)."""
    raw = gzip.decompress(f.read_bytes())
    at = raw.rfind(b'"params":{')
    try:
        end = json.loads(b"{" + raw[at:]) if at > 0 else json.loads(raw)
    except ValueError:
        end = json.loads(raw)
    return stored_params(end["params"], (end.get("terrain") or {}).get("algo", 1))


class DemandIndex:
    """Disposable metadata only. The directory listing and current API keys remain authoritative."""
    def __init__(self, folder):
        self.db = None
        self.hits = 0
        self.pending = []
        try:
            self.db = sqlite3.connect(folder / "prebuild.sqlite", timeout=1)
            self.db.execute("CREATE TABLE IF NOT EXISTS params_v1 "
                            "(name TEXT PRIMARY KEY, stamp TEXT, params TEXT)")
        except sqlite3.Error as exc:
            self.disable(exc)

    def disable(self, exc):
        log.warning("ignoring prebuild index: %s", exc)
        if self.db:
            self.db.close()
            self.db = None

    def read(self, path):
        if not self.db:
            return read_params(path)
        st = path.stat()
        stamp = f"{st.st_ino}:{st.st_mtime_ns}:{st.st_ctime_ns}:{st.st_size}"
        try:
            row = self.db.execute("SELECT params FROM params_v1 WHERE name=? AND stamp=?",
                                  (path.name, stamp)).fetchone()
            if row:
                params = json.loads(row[0])
                self.hits += 1
                return params
        except (sqlite3.Error, ValueError) as exc:
            self.disable(exc)
            return read_params(path)
        params = read_params(path)
        self.pending.append((path.name, stamp, json.dumps(params)))
        if len(self.pending) >= 128:
            self.flush()
        return params

    def flush(self):
        if self.db and self.pending:
            try:
                with self.db:
                    self.db.executemany("INSERT OR REPLACE INTO params_v1 VALUES (?,?,?)", self.pending)
            except sqlite3.Error as exc:
                self.disable(exc)
            self.pending.clear()

    def close(self):
        self.flush()
        if self.db:
            self.db.close()
        log.info("%d unchanged horizon headers reused", self.hits)


def cached_queries(horizons_dir: Path, cfg: dict, index, manifest=None):
    """(file, its params, the query that asks for it again) for every horizon in the server's cache, in the files'
    order. The query is None for an area that is no longer in the index. Unreadable files are left out, and counted
    in the log, as is the progress: it takes minutes."""
    bad = 0
    files = sorted(horizons_dir.glob("*.json.gz"))
    log.info("reading the %d horizons in the cache (a few minutes)", len(files))
    progress = Progress("cache read", len(files))
    for n, f in enumerate(files, 1):
        progress.step(n - 1)
        try:
            p = manifest.read(f) if manifest else read_params(f)
            q = requery(p, cfg, index)
        except (OSError, EOFError, ValueError, KeyError, TypeError) as e:
            bad += 1
            if bad <= 3:                                  # the reason, for the first few
                log.info("couldn't read %s: %s: %s", f.name, type(e).__name__, e)
            continue
        yield f, p, q
    progress.step(len(files))
    if bad:
        log.info("%d cached files couldn't be read (skipped)", bad)


def area_index(cfg: dict):
    """The official areas' index, or None without an areas file."""
    from zemaneh_shamayim.server import serve  # noqa: PLC0415
    index = areas.AreaIndex(serve.areas_path(cfg))
    index.refresh()
    return None if index.stamp is None else index


def current_horizon(horizons, index, cfg: dict, query: dict[str, str]) -> Path | None:
    """The stored horizon today's settings, terrain and algorithm give this query, or None when there is none."""
    from zemaneh_shamayim.server import serve  # noqa: PLC0415
    q, cap = {k: [v] for k, v in query.items()}, None
    try:
        if "area" in q:
            q, _, cap = serve.resolve_area(index, cfg, q)
        return horizons.stored(horizons.params(q, cap))[0]
    except ValueError:                                     # refused by today's settings, so never computed again
        return None


class OldHorizons:
    """Deletes a place's old horizons once it has a current one (--delete-old). files: {query_key: its files in the cache}."""

    def __init__(self, cfg: dict):
        from zemaneh_shamayim.server import serve  # noqa: PLC0415
        self.cfg, self.index, self.horizons = cfg, area_index(cfg), serve.Horizons(cfg, worker=True)
        self.files: dict[str, list[Path]] = {}
        self.lock = threading.Lock()
        self.count = self.bytes = 0

    def replaced(self, query: dict[str, str]) -> None:
        with self.lock:
            files = self.files.get(query_key(query))
            if not files:
                return
            try:
                current = current_horizon(self.horizons, self.index, self.cfg, query)
            except Exception as e:                         # noqa: BLE001 (tidying never stops the prebuild)
                log.warning("old horizons of %s kept: %s", query, e)
                return
            if current is None:                            # a partial answer isn't stored: the old one stays
                return
            for f in files:
                if f == current:
                    continue
                try:
                    n = f.stat().st_size
                    f.unlink()
                except OSError as e:
                    if not isinstance(e, FileNotFoundError):
                        log.warning("couldn't delete %s: %s", f, e)
                    continue
                self.count += 1
                self.bytes += n
            del self.files[query_key(query)]


def query_key(query: dict[str, str]) -> str:
    return json.dumps(query, sort_keys=True)


def demand(horizons_dir: Path, cfg: dict, logs: list[Path] | None = None,
           files: dict[str, list[Path]] | None = None, *, manifest=None, min_visitors=0) -> list[dict[str, str]]:
    """Every horizon in the server's cache, as the query that asks for it again (one per distinct query: the same
    place under an old and a new key is asked for once). With access logs, the places the most visitors asked
    for come first (visitors); the others follow in the files' order. files: filled with each query's files (by query_key)."""
    index = area_index(cfg)
    seen, out, keys, gone = set(), [], [], 0
    for f, p, q in cached_queries(horizons_dir, cfg, index, manifest):
        if q is None:
            gone += 1
            continue
        key = query_key(q)
        if files is not None:
            files.setdefault(key, []).append(f)
        if key not in seen:
            seen.add(key)
            out.append(q)
            keys.append(place_key(p["lat"], p["lon"], p["bbox"]))
    log.info("%d distinct places", len(out))
    if gone:
        log.info("%d cached areas' horizons whose area isn't in areas.sqlite any more (skipped)", gone)
    if logs:
        count = visitors(logs, cfg, index)
        order = sorted(range(len(out)), key=lambda i: -count.get(keys[i], 0))   # stable: ties keep their order
        log.info("%d of these are in the access logs: they go first, the most visitors first",
                 sum(1 for k in keys if k in count))
        out = [out[i] for i in order if count.get(keys[i], 0) >= min_visitors]
        if min_visitors:
            log.info("%d places with at least %d visitors", len(out), min_visitors)
    return out


def inside_point(area: dict) -> tuple[float, float] | None:
    """A point inside an official area (its box's centre, else the first of a 9x9 grid over its box that is)."""
    s, w, n, e = area["bbox"]
    for i, j in [(4, 4)] + [(i, j) for i in range(9) for j in range(9)]:
        lat, lon = s + (n - s) * (i + 0.5) / 9, w + (e - w) * (j + 0.5) / 9
        if areas.area_contains(area, lat, lon):
            return lat, lon
    return None


def region_area_queries(cfg: dict, bbox: list[float]) -> list[dict[str, str]]:
    """area=auto at a point inside every official area in a box, one per area the server would pick (the city
    rule puts a city's neighbourhoods under the city, so most of them are the same horizon)."""
    import sqlite3                                        # noqa: PLC0415

    from zemaneh_shamayim.server import serve  # noqa: PLC0415
    index = areas.AreaIndex(serve.areas_path(cfg))
    index.refresh()
    if index.stamp is None:
        raise SystemExit(f"no areas file at {index.path} (build_areas.py)")
    s, w, n, e = bbox
    con = index.connect()
    try:
        rows = con.execute("SELECT id FROM areas_box WHERE w <= ? AND e >= ? AND s <= ? AND n >= ?",
                           (e, w, n, s)).fetchall()
        found = [index.area(con, rowid) for (rowid,) in rows]
    except sqlite3.Error as err:
        raise SystemExit(f"couldn't read {index.path}: {err}")
    finally:
        con.close()
    picked, out = set(), []
    for a in found:
        pt = a and inside_point(a)
        if not pt or not (s <= pt[0] <= n and w <= pt[1] <= e):
            continue
        chosen = serve.find_area(index, cfg, pt[0], pt[1], "city")
        if chosen is None or chosen["id"] in picked:
            continue
        picked.add(chosen["id"])
        out.append({"lat": f"{pt[0]:.5f}", "lon": f"{pt[1]:.5f}", "area": "auto"})
    return out


# ─── What ──────────────────────────────────────────────────────────────────────

def run(cmd: list[str], dry: bool) -> bool:
    """One of the build tools (a module, run with python -m from the repository folder); False if it failed."""
    log.info("$ python -m %s", " ".join(cmd))
    if dry:
        return True
    return subprocess.run([sys.executable, "-m", *cmd], cwd=ROOT).returncode == 0


def area_radius_km(cfg: dict, place: dict) -> float:
    """A listed place's radius: its own, or its official area's (centre to corner) where that is larger, so the
    vantage points of the area a visitor there is given are all covered."""
    try:
        from zemaneh_shamayim.server import serve  # noqa: PLC0415
        a = serve.find_area(areas.AreaIndex(serve.areas_path(cfg)), cfg, place["lat"], place["lon"], "city")
    except Exception:                                     # noqa: BLE001 (no areas file: the listed radius)
        a = None
    if a is None:
        return place["radius_km"]
    ky = 111.19
    kx = ky * math.cos(math.radians(place["lat"]))
    s, w, n, e = a["bbox"]
    far = max(math.hypot((y - place["lat"]) * ky, (x - place["lon"]) * kx) for y in (s, n) for x in (w, e))
    return max(place["radius_km"], round(far, 1))


def solar_first(queries):
    """Dispatch paired area requests in two steps without blocking unrelated work."""
    sun = {query_key(q): i for i, q in enumerate(queries) if "moon" not in q}
    after = {}
    for i, q in enumerate(queries):
        if q.get("moon") == "1" and any(k in q for k in ("area", "radius_km", "bbox")):
            parent = sun.get(query_key({k: v for k, v in q.items() if k != "moon"}))
            if parent is not None:
                after.setdefault(parent, []).append(i)
    children = {i for group in after.values() for i in group}
    return deque(i for i in range(len(queries)) if i not in children), after


class Warmer:
    """Asks the running API for horizons, `parallel` at a time, until each is in its cache: a 503 "computing"
    is asked again when it says (retryAfterS), as the website does."""

    def __init__(self, api: str, parallel: int, timeout_s: float, disk: DiskFloor | None = None,
                 old: OldHorizons | None = None):
        self.disk, self.old = disk, old
        self.stopped = False                               # the disk is too full (disk): nothing more is asked for
        self.api, self.parallel, self.timeout_s = api.rstrip("/"), parallel, timeout_s
        self.deadline = None
        self.paused = False
        self.local = None
        self.skipped = 0
        self.done = self.failed = 0
        self.every_s = 30.0

    def one(self, q: dict[str, str]) -> bool:
        if self.stopped or (self.disk and self.disk.low()):
            self.stopped = True
            return False
        url = f"{self.api}/v1/horizon?{urllib.parse.urlencode(q)}"
        for _ in range(200):                              # a first horizon is minutes at most; give up after that
            try:
                # gzip: the API keeps horizons gzipped, so it sends them as they are
                req = urllib.request.Request(url, headers={"Accept-Encoding": "gzip"})
                with urllib.request.urlopen(req, timeout=self.timeout_s) as r:
                    r.read()
                return True
            except urllib.error.HTTPError as e:
                body = e.read()
                if e.code == 503:
                    try:
                        wait = float(json.loads(gzip.decompress(body) if body[:2] == b"\x1f\x8b" else body)
                                     .get("retryAfterS", 15))
                    except ValueError:
                        wait = 15.0
                    time.sleep(min(max(wait, 2.0), 120.0))
                    continue
                log.warning("%s: HTTP %d %s", url, e.code, body[:200].decode("utf-8", "replace"))
                return False
            except urllib.error.URLError as e:
                raise SystemExit(f"can't reach the API at {self.api} ({e.reason}): is it running? (--api)")
        log.warning("%s: still computing after many tries; skipped", url)
        return False

    def current(self, q: dict[str, str]) -> bool:
        """Whether q's current horizon is stored. A check that fails counts as no: one place never stops the run."""
        try:
            return current_horizon(self.local.horizons, self.local.index, self.local.cfg, q) is not None
        except Exception as e:                             # noqa: BLE001
            log.warning("couldn't check the stored horizon of %s: %s: %s", q, type(e).__name__, e)
            return False

    def all(self, queries: list[dict[str, str]], label: str) -> int:
        if not queries:
            return 0
        n = len(queries)
        log.info("%s: %d horizons, %d at a time", label, n, self.parallel)
        progress = Progress("horizons", n, self.every_s)
        # Check current keys on the producer thread. Keep at most parallel
        # requests in flight, including pending 503 retries, and drain on pause.
        queue, after = solar_first(queries)
        submitted = finished = failures = 0
        with concurrent.futures.ThreadPoolExecutor(self.parallel) as pool:
            running = {}
            while True:
                while queue and len(running) < self.parallel and not self.stopped:
                    if self.deadline is not None and time.monotonic() >= self.deadline:
                        self.paused = True
                        break
                    i = queue.popleft()
                    q = queries[i]
                    submitted += 1
                    if self.local and self.current(q):
                        if self.old:
                            self.old.replaced(q)
                        queue.extendleft(after.get(i, ()))
                        self.skipped += 1
                        finished += 1
                        progress.step(finished, f"; {self.skipped} current so far")
                        continue
                    running[pool.submit(self.one, q)] = i
                if not running:
                    break
                ready, _ = concurrent.futures.wait(
                    running, timeout=self.every_s, return_when=concurrent.futures.FIRST_COMPLETED)
                for f in ready:
                    i = running.pop(f)
                    queue.extendleft(after.get(i, ()))
                    ok = f.result()
                    # A 200 can also be a provisional answer. Only count a
                    # resumed job as complete once its current file exists.
                    if ok and self.local:
                        ok = self.current(queries[i])
                        if not ok:
                            log.warning("no current file after successful response in %s, item %d", label, i + 1)
                    if ok and self.old:
                        self.old.replaced(queries[i])
                    self.done += ok
                    self.failed += not ok
                    failures += not ok
                    finished += 1
                progress.step(finished, f"; {failures} failed" if failures else "")
        if self.stopped:
            failures += n - submitted
            self.failed += n - submitted
        if self.paused:
            log.info("time budget reached, %d remaining in %s", n - submitted, label)
        return failures


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=None, help="config.json (default: in the repository folder)")
    ap.add_argument("--horizons", action="store_true", help="the demand's and the listed places' horizons")
    ap.add_argument("--regions", action="store_true", help="the regions' base-level surfaces")
    ap.add_argument("--region-areas", action="store_true", help="with --horizons: every official area in the regions")
    ap.add_argument("--tiles", action="store_true", help="the listed places' 1\" tiles")
    ap.add_argument("--fine", action="store_true", help="the listed places' fine terrain")
    ap.add_argument("--base", action="store_true", help="the listed places' base-level surfaces")
    ap.add_argument("--3d", dest="cesium", action="store_true", help="the listed places' 3D-view tiles")
    ap.add_argument("--only", help="only the listed places and regions whose name contains this (no demand)")
    ap.add_argument("--example", action="store_true", help="--fine with config.example.json's fine sources")
    ap.add_argument("--api", help="the running API (default http://127.0.0.1:<api.port>)")
    ap.add_argument("--parallel", type=int, help="horizons asked for at once (default terrain.max_parallel)")
    ap.add_argument("--popular", nargs="+", type=Path, metavar="LOG",
                    help="with --horizons: the web server's access logs, to do the most requested places first")
    ap.add_argument("--dry-run", action="store_true", help="only say what would be done")
    ap.add_argument("--delete-old", action="store_true",
                    help="with --horizons: delete a place's old horizons once its current one is there")
    ap.add_argument("--min-free-gb", type=float, help="stop when the disk has less free (default terrain.min_free_gb)")
    ap.add_argument("--min-visitors", type=int, default=0, help="minimum distinct visitors in --popular logs for demand")
    ap.add_argument("--minutes", type=float, help="soft horizon dispatch budget, resume from local cache on rerun")
    ap.add_argument("--resume", action="store_true", help="skip verified current local horizons without HTTP")
    ap.add_argument("--listed-first", action="store_true", help="warm the named communities ahead of historical demand")
    a = ap.parse_args(argv)
    if a.min_visitors < 0 or (a.min_visitors and not a.popular):
        ap.error("--min-visitors requires --popular and a nonnegative count")
    if a.minutes is not None:
        if not math.isfinite(a.minutes) or a.minutes <= 0:
            ap.error("--minutes must be positive and finite")
        a.resume = True
    if a.resume and a.api:
        ap.error("--resume and --minutes require the local API and its cache")
    if a.parallel is not None and a.parallel < 1:
        ap.error("--parallel must be positive")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    if not (a.horizons or a.regions or a.region_areas or a.tiles or a.fine or a.base or a.cesium):
        a.horizons = a.regions = True                     # what a deploy needs
    if a.region_areas:
        a.horizons = True

    from zemaneh_shamayim.common import load_config  # noqa: PLC0415
    cfg = load_config(a.config)
    t = cfg["terrain"]
    listed, regs = places(a.only), regions(a.only)
    conf = ["--config", a.config] if a.config else []
    failed: list[str] = []
    floor = t.get("min_free_gb") if a.min_free_gb is None else a.min_free_gb
    disk = DiskFloor(cfg["data_dir"], floor)

    def full() -> bool:
        """Whether to stop here for want of disk (said once, below)."""
        return not a.dry_run and disk.low()

    for p in listed:
        if not (a.tiles or a.fine or a.base or a.cesium) or full():
            break
        r = area_radius_km(cfg, p)
        log.info("=== %s (%.2f, %.2f; %.1f km)", p["name"], p["lat"], p["lon"], r)
        around = ["--around", str(p["lat"]), str(p["lon"])]
        if a.tiles and not run(["zemaneh_shamayim.terrain.dem_layers", *conf, "build", *around, "--horizon", "--radius-km", str(r)], a.dry_run):
            failed.append(f"{p['name']} (1\" tiles)")
        if a.fine and not run(["zemaneh_shamayim.terrain.dem_layers", *conf, "build-fine", *around, "--km", str(r + FINE_MAX_KM)]
                              + (["--example"] if a.example else []), a.dry_run):
            failed.append(f"{p['name']} (fine terrain)")
        if a.base and not run(["zemaneh_shamayim.terrain.terrain_base", *conf, "build", *around, "--radius-km", str(r)], a.dry_run):
            failed.append(f"{p['name']} (base level)")
        if a.cesium and not run(["zemaneh_shamayim.terrain.cesium_terrain", *conf, "build", *around, "--radius-km", str(r)], a.dry_run):
            failed.append(f"{p['name']} (3D view)")

    if a.regions:
        for g in regs:
            if full():
                break
            log.info("=== %s (base level)", g["name"])
            if not run(["zemaneh_shamayim.terrain.terrain_base", *conf, "build", "--bbox", ",".join(f"{v:g}" for v in g["bbox"])], a.dry_run):
                failed.append(f"{g['name']} (base level)")

    paused = False
    if a.horizons and not full():
        old = OldHorizons(cfg) if a.delete_old and not a.dry_run else None
        groups: list[tuple[str, list[dict[str, str]]]] = []
        if not a.only:
            folder = Path(cfg["data_dir"]) / "horizons"
            manifest = DemandIndex(folder) if not a.dry_run and folder.is_dir() else None
            try:
                qs = demand(folder, cfg, a.popular, old.files if old else None,
                            manifest=manifest, min_visitors=a.min_visitors)
            finally:
                if manifest:
                    manifest.close()
            groups.append(("asked for before (the server's cache)", qs))
        groups.append(("the listed places' areas", [{"lat": f"{p['lat']:.5f}", "lon": f"{p['lon']:.5f}", "area": "auto"}
                                                    for p in listed]))
        if a.listed_first:
            groups.reverse()
        if a.region_areas:
            for g in regs:
                groups.append((f"{g['name']}'s official areas", region_area_queries(cfg, g["bbox"])))
        api = a.api or f"http://127.0.0.1:{cfg['api']['port']}"
        w = Warmer(api, a.parallel or int(t["max_parallel"]), float(t.get("answer_within_s", 45.0)) + 30, disk, old)
        if a.resume and not a.dry_run:
            w.local = old or OldHorizons(cfg)
        if a.minutes:
            w.deadline = time.monotonic() + 60 * a.minutes
        for label, qs in groups:
            if a.dry_run:
                log.info("%s: %d horizons (from %s)", label, len(qs), api)
                continue
            if w.all(qs, label):
                failed.append(f"{label}: some horizons")
            if w.stopped or w.paused:
                break
        paused = w.paused
        log.info("%d current, %d warmed, %d failed", w.skipped, w.done, w.failed)
        if old:
            log.info("%d old horizons deleted, %.1f GB", old.count, old.bytes / 1e9)

    if full():
        log.warning("=== stopped: less than %g GB free (--min-free-gb). What is done is kept; with more room, run this again "
                    "for the rest", floor)
        return 1
    if failed:
        log.info("=== some work failed: %s - run this again to retry it", "; ".join(failed))
        return 1
    if paused:
        log.info("=== paused, repeat this command to resume")
    else:
        log.info("=== done")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
