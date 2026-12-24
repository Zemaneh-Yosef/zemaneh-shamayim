"""Ground heights at a list of points (/v1/elevation), in the form of Open-Meteo's elevation API: the website asks
for them where its forecast columns stand, to tell open sea from land along the light's path (a height of exactly 0
is the sea) and for the height of a person's own ground.

From the merged 1" tiles already on the server (else the plain ones), to STEP_M: a question about heights never
downloads or builds terrain, and a point whose tile isn't here is null (the client asks Open-Meteo for it). Land that
would round to 0 is STEP_M above or below it, as 0 says sea.

A height below 0 is one of three things:
  - land or a lake's surface in a listed depression (terrain_base.DEPRESSIONS): kept;
  - land behind dikes or drained (Holland, Venice): kept, where every source of the merged tile counts heights from a
    global geoid (GEOID_CRS). Those write the sea as 0, so what they have below it is land. Not below
    terrain.DEPRESSION_M, deeper than any polder: that is sea floor from the plain tile, filled in where they end;
  - the sea: its floor in the plain tiles, or its surface in a national datum (NAVD88's zero lies up to ~2 m above the
    tidal water around New York and New Orleans): 0.

Checked in December 2026 at 433 points on the light paths of seven cities and 3,000 random ones in ten boxes of coast,
polder and delta. Where this, its variants and Copernicus' 90 m model (Open-Meteo's heights) did not all agree on sea
or land (220 points), ESA WorldCover 2021 (10 m) says this is wrong at 37 and Copernicus at 133.
None of the 37 is on a light path: 16 are US land just below 0 (New Orleans), 21 mostly rivers, ponds and lagoons a
little off 0. Heights alone can't settle those; a map of water would.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np

from zemaneh_shamayim.terrain import terrain, terrain_base

MAX_POINTS = 100                              # in one request, as Open-Meteo's
STEP_M = 0.1                                  # finer than the terrain is accurate
GEOID_CRS = ("EPSG:3855", "EPSG:5773")        # heights above EGM2008 and EGM96


def sea_at_zero(layers_out: Path | None, name: str, geoid_sources: set[str]) -> bool:
    """Whether the merged tile `name` comes from sources that write the sea as 0 (the plain tile's fill aside)."""
    f = layers_out and layers_out / f"{name}.json"
    if not f or not f.exists() or not f.with_suffix(".npy").exists():
        return False
    used = set(json.loads(f.read_text()).get("fraction_by_source", {})) - {"skadi (fallback)", "sea (no data)"}
    return bool(used) and used <= geoid_sources


def geoid_sources(sources: list[dict]) -> set[str]:
    return {s["name"] for s in sources if s.get("vertical_crs") in GEOID_CRS}


def heights(tiles: terrain.Tiles, points: list[tuple[float, float]], geoid: set[str]) -> list[float | None]:
    """Metres at each (lat, lon), 0 only over the sea; None where `tiles` (made without downloads) has no tile."""
    out: list[float | None] = [None] * len(points)
    by_tile: dict[tuple[int, int], list[int]] = {}
    for n, (la, lo) in enumerate(points):
        lo = (lo + 180) % 360 - 180
        by_tile.setdefault((math.floor(la), math.floor(lo)), []).append(n)
    for (i, j), idx in by_tile.items():
        la = np.array([points[n][0] for n in idx])
        lo = np.array([(points[n][1] + 180) % 360 - 180 for n in idx])
        try:
            raw = tiles.heights(la, lo)
        except FileNotFoundError:
            continue
        h = terrain_base.sea_level(raw, la, lo, terrain_base.DEPRESSIONS)
        dry = (raw < 0) & (raw >= terrain.DEPRESSION_M)
        if dry.any() and sea_at_zero(tiles.layered_dir, terrain.tile_name(i, j), geoid):
            h = np.where(dry, raw, h)
        for n, v in zip(idx, h):
            out[n] = 0 if v == 0 else round(float(v), 1) or math.copysign(STEP_M, v)
    return out


def query_points(q: dict) -> list[tuple[float, float]]:
    """The query's points: latitude=a,b,.. and longitude=a,b,.. (KeyError if missing, ValueError if wrong)."""
    lat, lon = ([float(v) for v in q[k][0].split(",")] for k in ("latitude", "longitude"))
    if len(lat) != len(lon):
        raise ValueError("latitude and longitude must have the same number of values")
    if len(lat) > MAX_POINTS:
        raise ValueError(f"at most {MAX_POINTS} points in one request")
    if not all(-90 <= a <= 90 and -180 <= o <= 180 for a, o in zip(lat, lon)):
        raise ValueError("latitude/longitude out of range")
    return list(zip(lat, lon))
