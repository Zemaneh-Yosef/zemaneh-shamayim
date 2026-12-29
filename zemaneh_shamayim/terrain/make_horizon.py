#!/usr/bin/env python3
"""Build terrain horizons for visible sunrise / sunset (command-line version of the server's /v1/horizon;
same output, from the same terrain).

    python3 -m zemaneh_shamayim.terrain.make_horizon LAT LON [--config PATH] [--height M | --eye 1.8] [--radius-km 0.8] [--out horizon.json]
    python3 -m zemaneh_shamayim.terrain.make_horizon --bbox SOUTH,WEST,NORTH,EAST [--grid-m 100] [--out neighbourhood.json]
    python3 -m zemaneh_shamayim.terrain.make_horizon LAT LON --srtm [--tiles DIR] [--no-download]
    add --moon for moonrise / moonset horizons too (vantage spots at --moon-percentile, default 90)

The terrain is the server's: make_horizon.py reads the server's config (--config; default the file serve.py
reads: $ZMANIM_SKY_CONFIG, else config.json beside the code) and builds it through server_terrain.py, as serve.py
does: the merged bare-earth layers (terrain.layers: FathomDEM, FABDEM, ...), the fine near-range terrain
(terrain.fine) and the plain SRTM tiles (terrain.tiles_dir) where the others have no data. It only reads: a
layer tile or fine chunk that is not built is not built here (the plain tile is used, as for a server without
terrain.layers.auto_build), and the base level's annotations (terrain.base), which do not change the sunrise /
sunset horizons, are left out. An unreadable config is an error.

Where the config is not readable (the server's is 0600, and holds secrets), name the folders directly:
    --layers DIR   the server's merged bare-earth tiles: <terrain.layers.dir>/<signature>, e.g.
                   /var/lib/zmanim-sky/dem-layers/4f4ce687ec (the live /v1/terrain-version names the signature)
    --fine DIR     its fine near-range chunks: <terrain.fine.dir>/<signature> (within --fine-km, default 10)
    --tiles DIR    its plain tiles (required then: there is no config to say where they are)
Given without --config, these make the config unnecessary; given with it, they replace what it names.

--srtm ignores the config and uses raw SRTM only: tiles (.hgt / .hgt.gz, 1" or 3", named like N31E035.hgt.gz)
read from --tiles (default ./tiles) and, unless --no-download, fetched there as needed from
https://s3.amazonaws.com/elevation-tiles-prod/skadi/ (free, no key). Where that tile set has no tile, the area
is open sea (0 m). Without --srtm, --tiles replaces terrain.tiles_dir and --no-download stops downloads.

Output (a HorizonSet; pass it straight to getVisibleSunrise / getVisibleSunset / getSunrises):
    {"mode": "point" | "vantage",
     "points": [{"lat", "lon", "ground", "height",
                 "sunrise": [{"azimuthDeg", "distanceKm", "heightM", ["alternates"]}, ...], "sunset": [...],
                 "wins": {"sunrise": [[az1, az2], ...], "sunset": [...]}}, ...], "params": {...}}

--radius-km 0 (default): the exact coordinates. With a radius (or --bbox), a grid of candidate spots (--grid-m)
and the area's peaks are each traced in full, and every one that sees lowest in some direction is kept with its
whole horizon; the calculator then gives the earliest sunrise / latest sunset among them, each from its own
position and height. --all-spots writes every candidate instead, to check that choice against them all:

    python3 -m zemaneh_shamayim.terrain.make_horizon 31.784 35.2137 --radius-km 1.5 --out jerusalem.json
    python3 -m zemaneh_shamayim.terrain.make_horizon 31.784 35.2137 --radius-km 1.5 --all-spots --out jerusalem-all.json
    (then, in royzmanimwebsite: node _denoDebug/checkVantage.mjs jerusalem.json jerusalem-all.json Asia/Jerusalem)
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path

from zemaneh_shamayim.terrain import kernel, terrain
from zemaneh_shamayim.common import DEFAULT_CONFIG, config_path, load_config
from zemaneh_shamayim.terrain.server_terrain import ServerTerrain


class Progress:
    """A vantage search's candidates traced so far, on stderr: one line redrawn in a terminal, a line every 10%
    otherwise (a log file, nohup), each with the time left at the pace so far."""

    def __init__(self, what: str):
        self.what, self.t0, self.tty, self.shown = what, time.monotonic(), sys.stderr.isatty(), -1

    @staticmethod
    def _clock(s: float) -> str:
        s = int(round(s))
        return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"

    def __call__(self, done: int, total: int) -> None:
        pct = 100 * done // total
        if not self.tty and pct // 10 == self.shown and done < total:
            return
        self.shown = pct // 10
        took = time.monotonic() - self.t0
        left = took / done * (total - done)
        bar = "#" * (pct // 4) + "-" * (25 - pct // 4)
        line = (f"# {self.what} [{bar}] {done}/{total} ({pct}%), {self._clock(took)} so far, "
                f"~{self._clock(left)} left")
        if self.tty:
            print("\r" + line + (" " * 4 if done < total else "\n"), end="", file=sys.stderr, flush=True)
        else:
            print(line, file=sys.stderr, flush=True)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("lat", type=float, nargs="?")
    ap.add_argument("lon", type=float, nargs="?")
    ap.add_argument("--bbox", help="vantage search inside SOUTH,WEST,NORTH,EAST (lat/lon default to its centre)")
    ap.add_argument("--config", help="server config (default: the file serve.py reads)")
    ap.add_argument("--layers", type=Path, help="the server's merged bare-earth tile folder (see above)")
    ap.add_argument("--fine", type=Path, help="the server's fine near-range chunk folder (see above)")
    ap.add_argument("--fine-km", type=float, default=10.0, help="reach of --fine (default 10, as terrain.fine.max_km)")
    ap.add_argument("--srtm", action="store_true",
                    help="raw SRTM only, not the server's terrain (for comparisons); --config is not read")
    ap.add_argument("--tiles", type=Path,
                    help="plain tile folder (default: terrain.tiles_dir of the config; with --srtm ./tiles)")
    ap.add_argument("--no-download", action="store_true", help="use only tiles already in the tile folder")
    ap.add_argument("--eye", type=float, default=terrain.EYE_M,
                    help=f"eye height above the ground, m (default {terrain.EYE_M}, ChaiTables' observer)")
    ap.add_argument("--height", type=float,
                    help="observer height above sea level, m (point mode; default ground + eye)")
    ap.add_argument("--radius-km", type=float, default=0.0, help="vantage search radius (default 0: this point)")
    ap.add_argument("--grid-m", type=float, default=100.0, help="vantage grid spacing, m (default 100)")
    ap.add_argument("--min-km", type=float, default=1.0,
                    help="ignore terrain closer than this (the observer's own surroundings), default 1")
    ap.add_argument("--max-km", type=float, default=150.0)
    ap.add_argument("--moon", action="store_true",
                    help="also moonrise / moonset horizons (the Moon's wider range of directions)")
    ap.add_argument("--moon-percentile", type=float, default=90.0,
                    help="vantage mode: moon spots at this percentile of horizon height (default 90)")
    ap.add_argument("--all-spots", action="store_true",
                    help="vantage mode: every candidate spot with its full horizon, kept or not (to check the "
                         "choice: royzmanimwebsite's _denoDebug/checkVantage.mjs compares the two)")
    ap.add_argument("--out", type=Path)
    ap.add_argument("--threads", default="1", help="area tracing threads, or auto for a standalone CPU build")
    a = ap.parse_args(argv)
    if a.threads == "auto":
        threads = kernel.offline_threads()
    elif a.threads.isdecimal() and int(a.threads) > 0:
        threads = int(a.threads)
    else:
        ap.error("--threads must be a positive integer or auto")
    bbox = [float(v) for v in a.bbox.split(",")] if a.bbox else None
    if bbox is None and (a.lat is None or a.lon is None):
        ap.error("give LAT LON, or --bbox")
    logging.basicConfig(level=logging.INFO, format="# %(message)s")
    if a.srtm:
        tiles = terrain.Tiles(a.tiles or Path("tiles"), None if a.no_download else terrain.SKADI)
    else:
        if (a.layers or a.fine) and not a.config:
            if a.tiles is None:
                ap.error("--layers / --fine without --config also need --tiles (the plain tile folder)")
            cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        else:
            path = config_path(a.config)
            try:
                if not Path(path).exists():
                    raise FileNotFoundError("no such file")
                cfg = load_config(path)
            except (OSError, ValueError) as e:
                sys.exit(f"cannot read the server config {path}: {e}\n"
                         "give --config PATH, or --layers DIR (and --fine DIR, --tiles DIR) naming the server's "
                         "terrain folders, or --srtm for raw SRTM only")
        if a.fine:
            cfg["terrain"]["fine"] = {**(cfg["terrain"].get("fine") or {}), "max_km": a.fine_km}
        try:
            st = ServerTerrain(cfg, builds=False, tiles_dir=a.tiles, download=not a.no_download,
                               layers_dir=a.layers, fine_dir=a.fine)
        except FileNotFoundError as e:
            sys.exit(str(e))
        tiles = st.tiles
        print(f"# {st.describe()}", file=sys.stderr)
    try:
        res = terrain.horizon_set(tiles, a.lat, a.lon, radius_km=a.radius_km, bbox=bbox, grid_m=a.grid_m, eye=a.eye,
                                  height=a.height, min_km=a.min_km, max_km=a.max_km,
                                  moon=a.moon, moon_percentile=a.moon_percentile, all_spots=a.all_spots,
                                  threads=threads, progress=Progress("tracing spots"))
    except (FileNotFoundError, RuntimeError) as e:
        sys.exit(str(e))
    text = json.dumps(res, separators=(",", ":"))
    pts = res["points"]
    print(f"# {res['mode']}: {len(pts)} point(s); "
          + ", ".join(f"{p['lat']:.5f},{p['lon']:.5f} ground {p['ground']} m eye at {p['height']} m" for p in pts[:3])
          + (" ..." if len(pts) > 3 else ""), file=sys.stderr)
    if res["seaTiles"]:
        print(f"# open sea (no elevation tile): {', '.join(res['seaTiles'])}", file=sys.stderr)
    if a.out:
        a.out.write_text(text)
    else:
        print(text)


if __name__ == "__main__":
    main()
