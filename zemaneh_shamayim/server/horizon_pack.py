"""/v1/horizon with packed=1: the same horizon in a form a third the size, and only the part of it that is asked for.

A vantage set's JSON repeats its field names tens of thousands of times and writes neighbouring directions' nearly
equal numbers in full. Here each field is one list of whole numbers (the value times 10^its decimals), each the
difference from the one before it in its profile, which gzip packs far better: every value comes back exactly.

    {...the answer's other fields, "packed": 1, "id": "<of the whole horizon>", "hasBase": true,
     "points": [{lat, lon, ground, height, ..., "lowest": {...}}],        # without sunrise / sunset
     "columns": {"count": [entries per profile: every point's sunrise, then every point's sunset],
                 "sunrise.azimuth": [...], "sunrise.distance": [...], "sunrise.height": [...],
                 "sunrise.hasFloor": [0 / 1], "sunrise.floor": [...],
                 "sunrise.alternates.count": [0: none, else pairs + 1], ".distance", ".height",
                 "sunrise.baseCandidates.count", ...the same..., and "sunset.*"}}

base=0      without baseCandidates (nearly half of the rest), for a caller that has its own from /v1/base; hasBase
            still tells whether the horizon carries any.
needed=1    with base=0: a spot's profile only for the event it is kept for (its "wins"), the other empty (count 0); the
            answer then says "needed": true. The spots are chosen for each event by itself since algorithm 8
            (terrain.lowest_spots), and an older shortlist is sent whole, as is an event no spot is kept for.
            With base candidates both are sent: they are read from the nearest spot, whatever it is kept for.
from, to    only the directions the Sun passes on those dates (YYYY-MM-DD, at most MAX_DAYS apart), for a place's
            first visit; the answer's "window" repeats the dates. Then
block       cuts a profile only at multiples of this many entries: the site traces its ridges in groups that long,
            each from the one before, so a time is the same to the last digit from the part as from the whole.
            For the same reason a cut point carries "lowest": {event: [floorM, heightM]}, the lowest over its whole
            profile (floorM null where some entry has none), from which its rays' lowest surface is taken.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import math
from dataclasses import dataclass

import numpy as np

from zemaneh_shamayim.terrain.terrain import K_SELECT, R_EARTH, SUN_CLEAR_DEG

EVENTS = ("sunrise", "sunset")
# the query fields read here; nothing the horizon is computed (or stored) by
QUERY = ("packed", "base", "from", "to", "block", "needed")
# terrain.ALGO_VERSION since which each event's spots stand by themselves
SPLIT_ALGO = 8
PAIRS = ("alternates", "baseCandidates")
# decimals the terrain code rounds each value to (terrain.py's entries); a value with more is refused (NotExact)
AZIMUTH, KM, METRES = 100, 1000, 10
ENTRY_KEYS = {"azimuthDeg", "distanceKm", "heightM", "floorM", *PAIRS}
MAX_DAYS = 31
MAX_BLOCK = 1000
# as azimuth_ranges' margin, around the directions the Sun passes. Its path is followed from as far below level:
# the dip from a 2000 m eye (1.4 deg) and what the air lifts the Sun by there (under 1.6) are within it
MARGIN_DEG = 3.0


class NotExact(ValueError):
    """A horizon this form can't hold exactly: it is then sent as it is."""


@dataclass(frozen=True)
class Ask:
    base: bool = True
    first: dt.date | None = None
    last: dt.date | None = None
    block: int = 1
    needed: bool = False

    @staticmethod
    def of(q: dict) -> "Ask | None":
        """What the query asks for; None without packed=1. ValueError for a window that makes no sense."""
        def get(k):
            return q.get(k, [""])[0]
        if get("packed") not in ("1", "true"):
            return None
        first = last = None
        if get("from") or get("to"):
            first, last = dt.date.fromisoformat(get("from")), dt.date.fromisoformat(get("to"))
            if not 0 <= (last - first).days <= MAX_DAYS:
                raise ValueError(f"from / to must be in order and at most {MAX_DAYS} days apart")
        block = int(get("block") or 1)
        if not 1 <= block <= MAX_BLOCK:
            raise ValueError(f"block must be 1 to {MAX_BLOCK}")
        return Ask(get("base") not in ("0", "false"), first, last, block, get("needed") in ("1", "true"))


def _declination(day: dt.date) -> float:
    """The Sun's at noon UT, rad (Astronomical Almanac's low-precision formula, within 0.01 deg from 1950 to 2050)."""
    n = (day - dt.date(2000, 1, 1)).days
    g = math.radians(357.528 + 0.9856003 * n)
    lon = math.radians(280.460 + 0.9856474 * n + 1.915 * math.sin(g) + 0.020 * math.sin(2 * g))
    return math.asin(math.sin(math.radians(23.439 - 4e-7 * n)) * math.sin(lon))


def _top_deg(points: list[dict], event: str) -> float:
    """The highest any point sees its horizon in this event's directions, deg (level at least)."""
    top = 0.0
    for p in points:
        l = p.get(event) or []
        if l:
            d = np.array([e["distanceKm"] for e in l]) * 1000
            h = np.array([e["heightM"] for e in l])
            top = max(top, float(np.degrees((h - p["height"]) / d - d * (1 - K_SELECT) / (2 * R_EARTH)).max()))
    return top


def sun_directions(lat: float, points: list[dict], first: dt.date, last: dt.date) -> dict[str, tuple[float, float]]:
    """{event: (from, to)} azimuths, deg, the Sun passes from below the horizon until it stands clear of the highest
    land on that side, on every date from first to last, MARGIN_DEG wider at both ends."""
    phi = math.radians(lat)
    H = np.radians(np.arange(-180.0, 0.0, 0.1))           # the morning, by hour angle
    span = {e: (math.inf, -math.inf) for e in EVENTS}
    tops = {e: _top_deg(points, e) + SUN_CLEAR_DEG for e in EVENTS}
    for k in range(-1, (last - first).days + 2):          # a day more at both ends: the place's day is not UT's
        dec = _declination(first + dt.timedelta(days=k))
        alt = np.degrees(np.arcsin(math.sin(phi) * math.sin(dec) + math.cos(phi) * math.cos(dec) * np.cos(H)))
        az = np.degrees(np.arctan2(-math.cos(dec) * np.sin(H),
                                   math.sin(dec) * math.cos(phi) - math.cos(dec) * math.sin(phi) * np.cos(H))) % 360
        for e in EVENTS:
            a = az[(alt >= -MARGIN_DEG) & (alt <= tops[e])]
            if len(a):
                a = a if e == "sunrise" else 360 - a      # the evening is the morning's mirror image
                span[e] = (min(span[e][0], float(a.min())), max(span[e][1], float(a.max())))
    return {e: (lo - MARGIN_DEG, hi + MARGIN_DEG) for e, (lo, hi) in span.items()}


def _cut(entries: list[dict], lo: float, hi: float, block: int) -> list[dict]:
    """The entries within lo..hi, from and to whole blocks; all of them where none are (never an empty profile)."""
    at = [i for i, e in enumerate(entries) if (e["azimuthDeg"] - lo) % 360 <= hi - lo]
    return entries[at[0] // block * block:(at[-1] // block + 1) * block] if at else entries


def _whole(values: list[float], scale: int) -> list[int]:
    out = [round(v * scale) for v in values]
    if any(n / scale != v for n, v in zip(out, values)):
        raise NotExact("a value with more decimals than its column's")
    return out


def _steps(values: list[int], out: list[int]) -> None:
    last = 0
    for v in values:
        out.append(v - last)
        last = v


def split_events(horizon: dict) -> tuple[str, ...]:
    """The events whose spots are marked, so that the others' profiles can be left out."""
    if not horizon.get("fullHorizons") or (horizon.get("terrain") or {}).get("algo", 1) < SPLIT_ALGO:
        return ()
    return tuple(e for e in EVENTS if any((p.get("wins") or {}).get(e) for p in horizon["points"]))


def pack(horizon: dict, ask: Ask, whole_id: str) -> dict:
    """The horizon (the answer's JSON, parsed) as described above. whole_id: names its contents."""
    points = horizon["points"]
    spans = (sun_directions(points[0]["lat"], points, ask.first, ask.last)
             if ask.first and ask.last and points else None)
    columns: dict[str, list[int]] = {"count": []}
    head = [{k: v for k, v in p.items() if k not in EVENTS} for p in points]
    has_base = False
    split = split_events(horizon) if ask.needed and not ask.base else ()
    for event in EVENTS:
        def col(name, event=event):
            return columns.setdefault(f"{event}.{name}", [])
        for p, meta in zip(points, head):
            if event not in p:
                raise NotExact(f"a point with no {event}")
            whole = p[event]
            has_base = has_base or any(e.get("baseCandidates") for e in whole)
            left_out = event in split and not (p.get("wins") or {}).get(event)
            entries = [] if left_out else _cut(whole, *spans[event], ask.block) if spans else whole
            if 0 < len(entries) < len(whole):
                floors = [e.get("floorM") for e in whole]
                meta.setdefault("lowest", {})[event] = [None if None in floors else min(floors),
                                                        min(e["heightM"] for e in whole)]
            if any(not ENTRY_KEYS.issuperset(e) for e in entries):
                raise NotExact("an entry with a field this form does not know")
            columns["count"].append(len(entries))
            _steps(_whole([e["azimuthDeg"] for e in entries], AZIMUTH), col("azimuth"))
            _steps(_whole([e["distanceKm"] for e in entries], KM), col("distance"))
            _steps(_whole([e["heightM"] for e in entries], METRES), col("height"))
            col("hasFloor").extend(int("floorM" in e) for e in entries)
            _steps(_whole([e["floorM"] for e in entries if "floorM" in e], METRES), col("floor"))
            for key in PAIRS if ask.base else PAIRS[:1]:
                counts, km, metres = col(f"{key}.count"), col(f"{key}.distance"), col(f"{key}.height")
                for e in entries:
                    pairs = e.get(key)
                    counts.append(0 if pairs is None else len(pairs) + 1)
                    if pairs:
                        _steps(_whole([x[0] for x in pairs], KM), km)
                        _steps(_whole([x[1] for x in pairs], METRES), metres)
    out = {k: v for k, v in horizon.items() if k != "points"}
    out.update(packed=1, id=whole_id, hasBase=has_base, points=head, columns=columns)
    if split:
        out["needed"] = True
    if spans:
        out["window"] = {"from": ask.first.isoformat(), "to": ask.last.isoformat()}
    return out


def content_id(raw: bytes) -> str:
    """Names a stored horizon's contents."""
    return hashlib.sha1(raw).hexdigest()[:16]
