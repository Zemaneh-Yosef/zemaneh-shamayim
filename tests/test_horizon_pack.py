#!/usr/bin/env python3
"""/v1/horizon's packed form (server/horizon_pack.py): every value comes back exactly, the parts asked for (no base
candidates, some dates' directions) hold what they should, and serve.Horizons.packed keeps its answers. No network."""
import datetime as dt
import gzip
import json
import math
import random
import sys
import threading
from collections import OrderedDict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from zemaneh_shamayim.server import horizon_pack as hp  # noqa: E402
from zemaneh_shamayim.server import serve  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("ok   " if cond else "FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def raises(what, f):
    try:
        f()
    except what:
        return True
    return False


def unpack(j):
    """As the website's horizon-client.js does."""
    at = {}

    def take(name, n):
        i = at.get(name, 0)
        at[name] = i + n
        return j["columns"][name][i:i + n]

    def sums(steps, scale):
        out, v = [], 0
        for s in steps:
            v += s
            out.append(v / scale)
        return out

    points = [{k: v for k, v in p.items() if k != "lowest"} for p in j["points"]]
    for ev in hp.EVENTS:
        for p in points:
            n = take("count", 1)[0]
            az, km, m = (sums(take(f"{ev}.{c}", n), s) for c, s in (("azimuth", 100), ("distance", 1000), ("height", 10)))
            has = take(f"{ev}.hasFloor", n)
            floors = iter(sums(take(f"{ev}.floor", sum(has)), 10))
            p[ev] = []
            for i in range(n):
                e = {"azimuthDeg": az[i], "distanceKm": km[i], "heightM": m[i]}
                if has[i]:
                    e["floorM"] = next(floors)
                for key in hp.PAIRS:
                    if f"{ev}.{key}.count" in j["columns"]:
                        c = take(f"{ev}.{key}.count", 1)[0]
                        if c:
                            e[key] = [list(x) for x in zip(sums(take(f"{ev}.{key}.distance", c - 1), 1000),
                                                           sums(take(f"{ev}.{key}.height", c - 1), 10))]
                p[ev].append(e)
    return {**{k: v for k, v in j.items() if k not in ("packed", "id", "hasBase", "columns", "window")}, "points": points}


rnd = random.Random(5)


def entry(az):
    e = {"azimuthDeg": round(az % 360, 2), "distanceKm": round(rnd.uniform(1, 200), 3), "heightM": round(rnd.uniform(-430, 900), 1)}
    if rnd.random() < 0.9:
        e["floorM"] = round(rnd.uniform(-430, 100), 1)
    for key in hp.PAIRS:
        if rnd.random() < 0.6:
            e[key] = [[round(rnd.uniform(1, 200), 3), round(rnd.uniform(-430, 900), 1)] for _ in range(rnd.randrange(0, 5))]
    return e


horizon = {"mode": "vantage", "fullHorizons": True, "params": {"minKm": 1.0},
           "points": [{"lat": 40.6 + i / 100, "lon": -73.97, "ground": 5.2, "height": 7.0,
                       "sunrise": [entry(55 + k / 10) for k in range(693)], "sunset": [entry(235 + k / 10) for k in range(693)],
                       "wins": {"sunrise": [[60.0, 90.0]], "sunset": []}} for i in range(5)],
           "terrain": {"layers": "x", "algo": 7}}

full = hp.pack(horizon, hp.Ask(), "abc")
sent = json.loads(json.dumps(full))
check(unpack(sent) == horizon, "packed and unpacked: the same horizon, every value")
check(full["id"] == "abc" and full["hasBase"] and "window" not in full and "lowest" not in full["points"][0], "its own fields")
bare = json.loads(json.dumps(horizon))
for p in bare["points"]:
    for ev in hp.EVENTS:
        for e in p[ev]:
            e.pop("baseCandidates", None)
nobase = hp.pack(horizon, hp.Ask(base=False), "abc")
check(unpack(nobase) == bare and nobase["hasBase"], "base=0: the same without base candidates, and hasBase still says there are some")
check(not hp.pack(bare, hp.Ask(), "abc")["hasBase"], "hasBase false where there are none")

first, last = dt.date(2026, 12, 24), dt.date(2027, 1, 4)
part = hp.pack(horizon, hp.Ask(False, first, last, 16), "abc")
got = unpack(part)
check(part["window"] == {"from": "2026-12-24", "to": "2027-01-04"} and part["id"] == "abc", "a part names its dates, and the whole's id")
for ev in hp.EVENTS:
    ok = low = True
    for p, whole, meta in zip(got["points"], bare["points"], part["points"]):
        at = whole[ev].index(p[ev][0])
        ok = ok and at % 16 == 0 and whole[ev][at:at + len(p[ev])] == p[ev] and len(p[ev]) < len(whole[ev])
        floors = [e.get("floorM") for e in whole[ev]]
        low = low and meta["lowest"][ev] == [None if None in floors else min(floors), min(e["heightM"] for e in whole[ev])]
    check(ok, f"{ev}: whole blocks of the profile")
    check(low, f"{ev}: the whole profile's lowest floor and land")

# needed=1: a spot's profile only for the event it is kept for
split = json.loads(json.dumps(horizon))
split["terrain"]["algo"] = 8
for i, p in enumerate(split["points"]):
    p["wins"] = [{"sunrise": [[60.0, 90.0]]}, {"sunset": [[240.0, 270.0]]}, {"sunrise": [[60.0, 90.0]], "sunset": [[240.0, 270.0]]}][i % 3]
lean = json.loads(json.dumps(split))
for p in lean["points"]:
    for ev in hp.EVENTS:
        for e in p[ev]:
            e.pop("baseCandidates", None)
        if ev not in p["wins"]:
            p[ev] = []
few = hp.pack(split, hp.Ask(base=False, needed=True), "abc")
check(few["needed"] is True and unpack(few) == {**lean, "needed": True}, "needed=1: each spot's profile for its own event alone")
check(few["hasBase"] and few["id"] == "abc", "and still the whole's id, and whether it has base candidates")
partly = hp.pack(split, hp.Ask(False, first, last, 16, True), "abc")
check(partly["window"] == part["window"] and "sunset" not in partly["points"][0]["lowest"]
      and "sunrise" in partly["points"][0]["lowest"], "with from / to: no lowest for a profile left out")
whole_too = hp.pack(split, hp.Ask(needed=True), "abc")
check("needed" not in whole_too and unpack(whole_too) == split, "with base candidates (the nearest spot's are read): both sides")
older = hp.pack(horizon, hp.Ask(base=False, needed=True), "abc")
check("needed" not in older and unpack(older) == bare, "a shortlist from before algorithm 8: both sides")
unwon = json.loads(json.dumps(split))
for p in unwon["points"]:
    p["wins"].pop("sunset", None)
kept = unpack(hp.pack(unwon, hp.Ask(base=False, needed=True), "abc"))["points"]
check(all(p["sunset"] for p in kept) and not kept[1]["sunrise"], "an event no spot is kept for: every spot's")

# the directions against the Sun's own path, worked out independently (terrain._rise_path)
from zemaneh_shamayim.terrain import terrain  # noqa: E402
for lat in (0.0, 31.8, 40.6, -33.9, 58.0):
    flat = [{"lat": lat, "height": 7.0, "sunrise": [{"distanceKm": 9.0, "heightM": 1000.0}], "sunset": [{"distanceKm": 9.0, "heightM": 7.0}]}]
    top = math.degrees(math.atan((1000 - 7) / 9000))
    for day in (dt.date(2026, 12, 21), dt.date(2027, 3, 15), dt.date(2027, 6, 21)):
        d = hp.sun_directions(lat, flat, day, day + dt.timedelta(days=11))
        for k in (0, 5, 11):
            path = terrain._rise_path(lat, math.degrees(hp._declination(day + dt.timedelta(days=k))), max_alt=top)
            if not all(d["sunrise"][0] + 2 < a < d["sunrise"][1] - 2 for a, _ in path):
                check(False, f"sunrise directions at {lat} on {day}+{k}: {d['sunrise']}")
            a = 360 - path[0][0]
            if not d["sunset"][0] + 2 < a < d["sunset"][1] - 2:
                check(False, f"sunset directions at {lat} on {day}+{k}: {d['sunset']}")
check(True, "the Sun's directions are inside the part's, from the equator to 58 degrees (failures above, if any)")
check(abs(math.degrees(hp._declination(dt.date(2027, 6, 21))) - 23.436) < 0.02
      and abs(math.degrees(hp._declination(dt.date(2027, 3, 20)))) < 0.3, "the Sun's declination at a solstice and an equinox")

odd = json.loads(json.dumps(horizon))
odd["points"][0]["sunrise"][3]["heightM"] = 1.23
check(raises(hp.NotExact, lambda: hp.pack(odd, hp.Ask(), "")), "more decimals than the form holds: refused")
new = json.loads(json.dumps(horizon))
new["points"][0]["sunrise"][3]["later"] = 1
check(raises(hp.NotExact, lambda: hp.pack(new, hp.Ask(), "")), "a field the form doesn't know: refused")

q = lambda **kw: {k: [v] for k, v in kw.items()}  # noqa: E731
check(hp.Ask.of(q(lat="1")) is None and hp.Ask.of(q(packed="1")) == hp.Ask(), "packed=1 asks for it; nothing else does")
check(hp.Ask.of({"packed": ["1"], "base": ["0"], "from": ["2026-12-24"], "to": ["2027-01-04"], "block": ["16"]})
      == hp.Ask(False, first, last, 16)
      and hp.Ask.of({"packed": ["1"], "needed": ["1"]}) == hp.Ask(needed=True), "every option read")
for bad in ({"from": ["2026-12-24"]}, {"from": ["2027-01-04"], "to": ["2026-12-24"]}, {"from": ["2026-01-01"], "to": ["2027-01-01"]},
            {"block": ["0"]}, {"from": ["x"], "to": ["y"]}):
    check(raises(ValueError, lambda: hp.Ask.of({"packed": ["1"], **bad})), f"refused: {bad}")


class H:
    with_extra, packed = serve.Horizons.with_extra, serve.Horizons.packed

    def __init__(self):
        self.extra_cache, self.extra_lock = OrderedDict(), threading.Lock()


h, extra = H(), {"area": {"id": "x", "name": "ירושלים"}}
body = gzip.compress(json.dumps(horizon, separators=(",", ":")).encode())
out = h.packed(body, hp.Ask(), extra)
check(unpack(json.loads(gzip.decompress(out))) == {**horizon, **extra}, "served with the area")
check(h.packed(body, hp.Ask(), extra) is out, "asked again: the kept answer")
check(h.packed(body, hp.Ask(base=False), extra) != out and len(h.extra_cache) == 2, "another part is another answer")
check(json.loads(gzip.decompress(h.packed(body, hp.Ask(False, first, last, 16), extra)))["id"]
      == json.loads(gzip.decompress(out))["id"], "a part and the whole have one id")
check(json.loads(gzip.decompress(h.packed(gzip.compress(json.dumps(odd).encode()), hp.Ask(), extra))) == {**odd, **extra},
      "one the form can't hold: sent as it is")

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
