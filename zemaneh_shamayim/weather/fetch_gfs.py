#!/usr/bin/env python3
"""Download the latest GFS 0.25 deg cycle for the configured regions and store it as numpy arrays.

Uses NOAA's NOMADS "grib filter", which cuts out only the requested variables, levels and region,
so each forecast hour is a small download. No API key or registration is needed.

Run it from a systemd timer / cron every hour or two; it does nothing when the newest available cycle
is already stored. A cycle becomes current only after every forecast hour of every region is stored.

    python3 -m zemaneh_shamayim.weather.fetch_gfs [--config config.json] [--cycle YYYYMMDDHH] [--source-dir DIR]

--source-dir reads <file name> GRIB files from a local directory instead of NOMADS (used by the tests).
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import logging
import shutil
import ssl
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

from zemaneh_shamayim.weather import weather_guard
from zemaneh_shamayim.common import Cycle, cycle_field_names, forecast_hours, gfs_dir, load_config, replace_dir, single_run, write_json_atomic

log = logging.getLogger("fetch_gfs")

# GRIB2 identification: (discipline, parameterCategory, parameterNumber)
TMP, HGT, PRES, LAND = (0, 0, 0), (0, 3, 5), (0, 3, 0), (2, 0, 0)
SURFACE, ISOBARIC, ABOVE_GROUND = 1, 100, 103


def grib_file_name(cycle: Cycle, hour: int) -> str:
    return f"gfs.t{cycle.time:%H}z.pgrb2.0p25.f{hour:03d}"


def filter_url(cfg: dict, cycle: Cycle, hour: int, region: dict) -> str:
    gf = cfg["grib_filter"]
    base = gf["hourly"] if hour <= cfg["forecast_hours"]["hourly_until"] else gf["three_hourly"]
    q = {
        "dir": f"/gfs.{cycle.time:%Y%m%d}/{cycle.time:%H}/atmos",
        "file": grib_file_name(cycle, hour),
        "var_TMP": "on", "var_HGT": "on", "var_PRES": "on", "var_LAND": "on",
        "lev_surface": "on", "lev_2_m_above_ground": "on",
        "subregion": "",
        "leftlon": region["west"], "rightlon": region["east"],
        "toplat": region["north"], "bottomlat": region["south"],
    }
    for p in cfg["pressure_levels_mb"]:
        q[f"lev_{p}_mb"] = "on"
    for h in cfg.get("near_surface_m", []):
        q[f"lev_{h}_m_above_ground"] = "on"
    return base + "?" + urllib.parse.urlencode(q)


_CONNS = threading.local()                       # .by_host: (scheme, host, port) -> an open HTTP(S) connection


def _get_keepalive(url: str, ua: str, timeout: float = 120) -> bytes:
    """GET url over a connection kept open between calls (a run is ~1,250 requests to the same NOMADS host: one TLS
    handshake instead of one each). A connection the server has closed meanwhile is opened again once; a redirect
    or an error status goes through urllib, which raises HTTPError as before."""
    u = urllib.parse.urlsplit(url)
    if u.scheme not in ("http", "https"):
        raise ValueError(f"unsupported URL {url}")
    key = (u.scheme, u.hostname, u.port)
    conns = getattr(_CONNS, "by_host", None)
    if conns is None:
        conns = _CONNS.by_host = {}
    target = (u.path or "/") + (f"?{u.query}" if u.query else "")
    for fresh in (False, True):
        conn = None if fresh else conns.get(key)
        if conn is None:
            if u.scheme == "https":
                conn = http.client.HTTPSConnection(u.hostname, u.port, timeout=timeout,
                                                   context=ssl.create_default_context())
            else:
                conn = http.client.HTTPConnection(u.hostname, u.port, timeout=timeout)
            conns[key] = conn
        try:
            conn.request("GET", target, headers={"User-Agent": ua, "Connection": "keep-alive"})
            r = conn.getresponse()
            data = r.read()
        except (http.client.RemoteDisconnected, http.client.CannotSendRequest, http.client.BadStatusLine,
                ConnectionResetError, BrokenPipeError):
            conn.close()
            conns.pop(key, None)
            if fresh:
                raise
            continue                                 # closed while idle: once more on a new connection
        except BaseException:
            conn.close()
            conns.pop(key, None)
            raise
        if r.will_close:
            conn.close()
            conns.pop(key, None)
        if r.status == 200:
            return data
        break
    # anything but 200 (a redirect, 404, 5xx): urllib's handling, which follows redirects and raises HTTPError
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": ua}), timeout=timeout) as r:
        return r.read()


def download(cfg: dict, url: str, dest: Path, attempts: int = 4) -> bool:
    """True if a GRIB file was saved; False if NOMADS says the file is not there (yet)."""
    ua = "zmanim-sky-server/0.1" + (f" ({cfg['contact']})" if cfg.get("contact") else "")
    for i in range(attempts):
        try:
            data = _get_keepalive(url, ua)
            if data[:4] == b"GRIB":
                dest.write_bytes(data)
                return True
            # NOMADS answers "data file is not present" with an HTML page
            log.debug("not a GRIB response: %r", data[:200])
            return False
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return False
            log.warning("HTTP %s (attempt %d): %s", e.code, i + 1, url)
        except (urllib.error.URLError, http.client.HTTPException, ssl.SSLError, TimeoutError, ConnectionError) as e:
            log.warning("%s (attempt %d)", e, i + 1)
        time.sleep(min(60, 5 * 2 ** i))
    raise RuntimeError(f"giving up on {url}")


def decode(path: Path, names: list[str]):
    """Decode one grib-filter file into (array[field, lat, lon] float32, lats ascending, lons), with the
    fields `names` (common.field_names / near_fields) in that order; each must be in the file."""
    import eccodes

    index = {n: i for i, n in enumerate(names)}
    out = None
    lats = lons = None
    flip = False
    with open(path, "rb") as f:
        while True:
            h = eccodes.codes_grib_new_from_file(f)
            if h is None:
                break
            try:
                gi = lambda k: eccodes.codes_get(h, k, ktype=int)  # noqa: E731 (numeric codes, not mnemonics)
                key = (gi("discipline"), gi("parameterCategory"), gi("parameterNumber"))
                surf = gi("typeOfFirstFixedSurface")
                level = gi("level")
                name = None
                if surf == ISOBARIC:
                    name = {TMP: f"t{level}", HGT: f"z{level}"}.get(key)
                elif surf == SURFACE:
                    name = {TMP: "tsfc", PRES: "psfc", HGT: "orog", LAND: "land"}.get(key)
                elif surf == ABOVE_GROUND and key == TMP:
                    name = "t2m" if level == 2 else f"t{level}m"
                if name not in index:
                    continue
                ni, nj = eccodes.codes_get(h, "Ni"), eccodes.codes_get(h, "Nj")
                vals = eccodes.codes_get_values(h).reshape(nj, ni)
                if eccodes.codes_get(h, "bitmapPresent"):
                    miss = eccodes.codes_get(h, "missingValue")
                    vals = np.where(vals == miss, np.nan, vals)
                if out is None:
                    la = eccodes.codes_get_array(h, "latitudes").reshape(nj, ni)[:, 0]
                    lo = eccodes.codes_get_array(h, "longitudes").reshape(nj, ni)[0, :]
                    flip = la[0] > la[-1]
                    lats = la[::-1] if flip else la
                    lons = (lo + 180) % 360 - 180
                    out = np.full((len(names), nj, ni), np.nan, dtype=np.float32)
                out[index[name]] = vals[::-1] if flip else vals
            finally:
                eccodes.codes_release(h)
    if out is None:
        raise ValueError(f"{path}: no usable GRIB messages")
    missing = [n for n in names if np.isnan(out[index[n]]).all()]
    if missing:
        raise ValueError(f"{path}: missing fields {missing}")
    # values no air or ground can have: the file is damaged (weather_guard.py)
    weather_guard.check(names, out, str(path))
    return out, lats.astype(np.float64), lons.astype(np.float64)


def latest_cycles(cfg: dict, now: datetime) -> list[Cycle]:
    """Candidate cycles, newest first (GFS output is complete ~5 h after the cycle time)."""
    out = []
    t = now.replace(minute=0, second=0, microsecond=0)
    t -= timedelta(hours=t.hour % 6)
    for _ in range(8):
        if t.hour in cfg["cycles"]:
            out.append(Cycle(t))
        t -= timedelta(hours=6)
    return out


def stored_matches_config(cfg: dict, cdir: Path, hours: list[int], partial: bool = False) -> bool:
    """True if a stored (or partly stored) cycle was made with the current regions, fields and hours."""
    try:
        if not partial:
            info = json.loads((cdir / "cycle.json").read_text())
            if info["hours"] != hours or info["regions"] != [r["name"] for r in cfg["regions"]]:
                return False
        for r in cfg["regions"]:
            meta_path = cdir / r["name"] / "meta.json"
            if not meta_path.exists():
                if partial:
                    continue                      # not started yet
                return False
            meta = json.loads(meta_path.read_text())
            if meta["region"] != r or meta["levels_mb"] != cfg["pressure_levels_mb"] \
                    or meta["fields"] != cycle_field_names(cfg):
                return False
        return True
    except (OSError, ValueError, KeyError):
        return False


def reuse_regions(cfg: dict, final: Path, work: Path, hours: list[int]) -> None:
    """When a stored cycle is fetched again because the regions changed (one added, say), the regions it
    already holds unchanged are linked into the new one instead of downloaded again."""
    if not (final / "complete").exists():
        return
    try:
        stored_hours = json.loads((final / "cycle.json").read_text())["hours"]
    except (OSError, ValueError, KeyError):
        return
    if stored_hours != hours:
        return
    for r in cfg["regions"]:
        src, dst = final / r["name"], work / r["name"]
        try:
            meta = json.loads((src / "meta.json").read_text())
        except (OSError, ValueError):
            continue
        if meta.get("region") != r or meta.get("levels_mb") != cfg["pressure_levels_mb"] \
                or meta.get("fields") != cycle_field_names(cfg) or dst.exists() \
                or not all((src / f"f{h:03d}.npy").exists() for h in hours):
            continue
        dst.mkdir()
        for f in src.iterdir():
            try:
                os.link(f, dst / f.name)                  # same disk: no copy
            except OSError:
                shutil.copy2(f, dst / f.name)
        log.info("%s %s: kept from the stored cycle", final.name, r["name"])


def fetch_cycle(cfg: dict, cycle: Cycle, source_dir: Path | None = None) -> bool:
    hours = forecast_hours(cfg)
    root = gfs_dir(cfg)
    final = root / cycle.id
    if (final / "complete").exists():
        if stored_matches_config(cfg, final, hours):
            log.info("cycle %s already stored", cycle.id)
            return True
        log.info("cycle %s was stored with different regions/levels/hours; fetching again", cycle.id)
    work = root / (cycle.id + ".partial")
    if work.exists() and not stored_matches_config(cfg, work, hours, partial=True):
        shutil.rmtree(work)                       # leftover from an older configuration
    work.mkdir(parents=True, exist_ok=True)
    reuse_regions(cfg, final, work, hours)
    delay = float(cfg.get("request_delay_s", 2.0))

    def get(hour: int, region: dict, dest: Path) -> bool:
        if source_dir is not None:
            src = source_dir / region["name"] / grib_file_name(cycle, hour)
            if not src.exists():
                return False
            shutil.copyfile(src, dest)
            return True
        ok = download(cfg, filter_url(cfg, cycle, hour, region), dest)
        time.sleep(delay)
        return ok

    with tempfile.TemporaryDirectory() as tmpd:
        tmp = Path(tmpd) / "x.grib2"
        # cheap availability probe: the last hour of the first region
        if not get(hours[-1], cfg["regions"][0], tmp):
            log.info("cycle %s not complete on the server yet", cycle.id)
            shutil.rmtree(work, ignore_errors=True)
            return False
        for region in cfg["regions"]:
            rdir = work / region["name"]
            rdir.mkdir(exist_ok=True)
            for hour in hours:
                dest = rdir / f"f{hour:03d}.npy"
                if dest.exists():
                    continue
                if not get(hour, region, tmp):
                    raise RuntimeError(f"{cycle.id} f{hour:03d} {region['name']}: missing on server")
                arr, lats, lons = decode(tmp, cycle_field_names(cfg))
                np.save(dest, arr)
                meta = rdir / "meta.json"
                if not meta.exists():
                    write_json_atomic(meta, {
                        "lats": lats.tolist(), "lons": lons.tolist(),
                        "fields": cycle_field_names(cfg),
                        "levels_mb": cfg["pressure_levels_mb"], "region": region,
                    })
                log.info("%s %s f%03d stored", cycle.id, region["name"], hour)
    jumps = jump_from_serving(cfg, cycle, work, hours)
    if jumps:
        # not new weather but a damaged or misread run: held back, fetched afresh next time; the serving run stays
        shutil.rmtree(work, ignore_errors=True)
        raise RuntimeError(f"cycle {cycle.id} differs from the serving run more than any update does, not published: "
                           + "; ".join(jumps[:6]))
    (work / "complete").write_text("")
    write_json_atomic(work / "cycle.json", {"cycle": cycle.id, "hours": hours,
                                            "regions": [r["name"] for r in cfg["regions"]]})
    replace_dir(work, final)
    write_json_atomic(root / "current.json", {"cycle": cycle.id, "published": time.time()})
    prune(cfg)
    return True


def jump_from_serving(cfg: dict, cycle: Cycle, work: Path, hours: list[int]) -> list[str]:
    """Where the new run (in `work`) differs from the serving run, at the valid times both forecast within
    weather_guard.JUMP_WITHIN_H hours of the new run, more than consecutive runs ever do (weather_guard.run_jump).
    [] when there is nothing to compare (no serving run, more than a day older, another grid or other fields)."""
    root = gfs_dir(cfg)
    try:
        serving = Cycle.parse(json.loads((root / "current.json").read_text())["cycle"])
    except (OSError, ValueError, KeyError):
        return []
    lag = (cycle.time - serving.time).total_seconds() / 3600
    if not 0 < lag <= 24 or lag != int(lag):
        return []
    names = cycle_field_names(cfg)
    out = []
    for region in cfg["regions"]:
        new_dir, old_dir = work / region["name"], root / serving.id / region["name"]
        try:
            m_new = json.loads((new_dir / "meta.json").read_text())
            m_old = json.loads((old_dir / "meta.json").read_text())
        except (OSError, ValueError):
            continue
        if m_new["fields"] != m_old["fields"] or m_new["lats"] != m_old["lats"] or m_new["lons"] != m_old["lons"]:
            continue
        for h in hours:
            if h > weather_guard.JUMP_WITHIN_H:
                break
            a, b = new_dir / f"f{h:03d}.npy", old_dir / f"f{h + int(lag):03d}.npy"
            if a.exists() and b.exists():
                out += [f"{region['name']} f{h:03d}: {p}" for p in weather_guard.run_jump(names, np.load(a), np.load(b))]
    return out


def prune(cfg: dict) -> None:
    root = gfs_dir(cfg)
    done = sorted(p for p in root.iterdir() if p.is_dir() and (p / "complete").exists())
    for p in done[:-int(cfg.get("cycles_to_keep", 2))]:
        log.info("removing old cycle %s", p.name)
        shutil.rmtree(p, ignore_errors=True)
    for p in root.glob("*.partial"):
        if p.stat().st_mtime < time.time() - 2 * 86400:
            shutil.rmtree(p, ignore_errors=True)


def after_fetch(cfg: dict, cycle: Cycle, prior_source_dir: Path | None = None) -> None:
    """Climatology upkeep; failures here never fail the forecast fetch."""
    ccfg = cfg.get("climatology", {})
    try:
        from zemaneh_shamayim.weather import climatology
        climatology.archive_cycle(cfg, cycle, gfs_dir(cfg) / cycle.id, log)
    except Exception:
        log.exception("adding %s to the climatology failed", cycle.id)
    if ccfg.get("ncep_prior", True):
        try:
            from zemaneh_shamayim.weather import build_prior
            missing = build_prior.regions_missing(cfg)
            if missing:
                log.info("building the NOAA reanalysis climatology for %s", [r["name"] for r in missing])
                build_prior.build(cfg, missing, prior_source_dir)
        except Exception:
            log.exception("building the NOAA reanalysis climatology failed (will retry next run)")
        try:
            from zemaneh_shamayim.weather import climate_envelope  # the same NOAA reanalysis, for /v1/climate-envelope
            if not climate_envelope.envelope_path(cfg).exists():
                log.info("building the climate envelope (website guardrails)")
                climate_envelope.build(cfg, prior_source_dir)
        except Exception:
            log.exception("building the climate envelope failed (will retry next run)")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config")
    ap.add_argument("--cycle", help="YYYYMMDDHH (default: newest available)")
    ap.add_argument("--source-dir", type=Path, help="read GRIB files from here instead of NOMADS")
    ap.add_argument("--prior-source-dir", type=Path, help="read the NOAA reanalysis files from here (tests)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    cfg = load_config(args.config)
    gfs_dir(cfg).mkdir(parents=True, exist_ok=True)
    with single_run(gfs_dir(cfg) / ".fetch.lock") as mine:
        if not mine:
            log.info("another fetch_gfs.py is running (the timer's, or one started by hand): leaving it to that one")
            return 0
        return fetch_latest(cfg, args)


def fetch_latest(cfg: dict, args) -> int:
    cycles = [Cycle.parse(args.cycle)] if args.cycle else latest_cycles(cfg, datetime.now(timezone.utc))
    for cycle in cycles:
        try:
            if fetch_cycle(cfg, cycle, args.source_dir):
                after_fetch(cfg, cycle, args.prior_source_dir)
                return 0
        except Exception:
            log.exception("cycle %s failed", cycle.id)
            return 1
    log.warning("no complete cycle available")
    return 2


if __name__ == "__main__":
    sys.exit(main())
