"""/v1/base: the base level's candidates for one person at the eye height the site gives, without network.

    python3 tests/test_base_point.py

1. terrain.base_point on test_terrain_base.py's stub terrain (a 600 m ridge under the observer, removed; a 500 m
   plateau 60 km east, kept; the plain at 0 m west):
   - entries at every 0.5 deg over the whole eastern half (sunrise) and western half (sunset), so no date,
     latitude or air can put the Sun's direction outside them;
   - the candidates are the ones a horizon's entry at the same azimuth and eye gets: the same surface and rule;
   - the eye is the height asked for, not the ground plus an assumed eye height;
   - a different eye can choose different candidates (they depend on where the eye is).
2. The server: height is required (400 without it); a place whose surface isn't built yet is answered 503
   "computing" while it is built in the background, then 200 at once; the surface is built once.
"""
from __future__ import annotations

import gzip
import json
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from zemaneh_shamayim.server import serve  # noqa: E402
from zemaneh_shamayim.terrain import terrain, terrain_base  # noqa: E402
from zemaneh_shamayim.common import load_config  # noqa: E402
from test_terrain_base import OBS, StubTiles  # noqa: E402


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("  ok:", msg)


def part1():
    print("1. terrain.base_point")
    s = terrain_base.settings(None)
    tiles = StubTiles()
    base = {"settings": s, "non_bare": None}
    eye = 612.34
    res = terrain.base_point(tiles, *OBS, height=eye, base=base)
    hz = res["points"][0]
    check(res["mode"] == "base" and hz["base"]["status"] == "ok", f"one point with a base ({hz['base']['status']})")
    rise = [e["azimuthDeg"] for e in hz["sunrise"]]
    sets = [e["azimuthDeg"] for e in hz["sunset"]]
    step = terrain_base.AZ_STEP
    check(rise[0] == 0 and rise[-1] == 180 and np.allclose(np.diff(rise), step) and
          sets[0] == 180 and sets[-1] == 360 and np.allclose(np.diff(sets), step),
          f"every {step} deg over 0-180 (sunrise) and 180-360 (sunset): {len(rise)} + {len(sets)} entries")
    check(all(e.get("baseCandidates") for e in hz["sunrise"] + hz["sunset"]), "every entry has candidates")
    check(hz["height"] == eye and hz["groundM"] == 600.0, f"the eye is the height asked for ({hz['height']}), "
          f"the ground is reported apart ({hz['groundM']})")

    # the candidates a horizon's entry gets (terrain_base.annotate) at the same azimuths and eye, from the same surface
    surf = terrain_base.surface_for(tiles, *OBS, s)
    entries = hz["sunrise"] + hz["sunset"]
    prof = surf.profile(hz["lat"], hz["lon"], np.array([e["azimuthDeg"] for e in entries]))
    same = [terrain_base.candidates(z, eye) == e["baseCandidates"] for z, e in zip(prof, entries)]
    check(all(same), f"the candidates a horizon entry at that azimuth and eye gets ({sum(same)} of {len(same)})")

    e90 = next(e for e in hz["sunrise"] if e["azimuthDeg"] == 90)["baseCandidates"]
    check(all(abs(h - 500) < 1 and d > 55 for d, h in e90), f"sunrise over the kept plateau, not the removed ridge ({e90})")
    hi = terrain.base_point(tiles, *OBS, height=3000.0, base=base)["points"][0]
    e90_hi = next(e for e in hi["sunrise"] if e["azimuthDeg"] == 90)["baseCandidates"]
    check(e90_hi != e90, f"another eye can choose other candidates ({len(e90_hi)} vs {len(e90)} points)")


def part2(tmp: Path):
    print("2. the server")
    tiles = tmp / "tiles"
    tiles.mkdir()
    (tiles / "N31E035.hgt").write_bytes(np.full((3601, 3601), 100, dtype=">i2").tobytes())
    cfgp = tmp / "config.json"
    cfgp.write_text(json.dumps({"data_dir": str(tmp / "data"),
                                "terrain": {"tiles_dir": str(tiles), "tiles_url": "", "answer_within_s": 0.3,
                                            "worker_processes": False}}))
    cfg = load_config(str(cfgp))
    builds = {"n": 0}
    real_surface_for = terrain_base.surface_for

    def slow_surface_for(tiles_, lat, lon, s, width_km=None, non_bare=None, key_extra="", store=None, revs_fn=None):
        # the stub terrain in place of the real tiles, built slowly the first time (a place's first surface)
        if not terrain_base.surface_ready(lat, lon, s, width_km, key_extra, None):
            builds["n"] += 1
            time.sleep(1.0)
        return real_surface_for(StubTiles(), lat, lon, s, width_km, None, key_extra, None, None)

    terrain_base.surface_for = slow_surface_for
    terrain_base._CACHE.clear()
    serve.Handler.store = serve.Store(cfg)
    serve.Handler.horizons = serve.Horizons(cfg)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    root = f"http://127.0.0.1:{srv.server_address[1]}/v1/base?lat=31.5&lon=35.5"

    def get(url):
        try:
            with urllib.request.urlopen(url) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return r.status, json.loads(raw), dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read()), dict(e.headers)

    st, body, _ = get(root)
    check(st == 400 and "height" in body["error"], f"no height: 400 ({body['error']})")
    url = root + "&height=101.5"
    t0 = time.monotonic()
    st, body, hdr = get(url)
    check(st == 503 and body.get("computing") and time.monotonic() - t0 < 1.0 and hdr.get("Cache-Control") == "no-store",
          f"a first surface: 503 computing within answer_within_s (retry in {body.get('retryAfterS')} s)")
    st2, _, _ = get(url)
    check(st2 == 503 and builds["n"] == 1, "asking again joins the same build")
    until = time.monotonic() + 120                        # the build itself takes some seconds
    st, body, hdr = get(url)
    while st == 503 and time.monotonic() < until:
        time.sleep(0.5)
        st, body, hdr = get(url)
    hz = body["points"][0] if st == 200 else {}
    check(st == 200 and body["mode"] == "base" and hz.get("height") == 101.5 and hz.get("groundM") == 100.0,
          f"then answered: eye {hz.get('height')}, ground {hz.get('groundM')}")
    # the CDN keeps it 30 days (a new terrain purges by its tag), browsers at most cdn.browser_max_age_s
    check("max-age=2592000" in (hdr.get("CDN-Cache-Control") or ""), f"the CDN keeps it 30 days ({hdr.get('CDN-Cache-Control')})")
    check("terrain" in (hdr.get("Cache-Tag") or ""), f"purged with the terrain ({hdr.get('Cache-Tag')})")
    check(body["terrain"]["base"] == terrain_base.signature(serve.Handler.horizons.base),
          "with the base settings' signature, as a horizon carries it")
    st, _, _ = get(root + "&height=250")
    check(st == 200 and builds["n"] == 1, "another eye at the same place: at once, no new build")
    check(serve.Handler.horizons.timing.v["base"] >= 0.9, f"the build's time learned ({serve.Handler.horizons.timing.v['base']:.2f} s)")
    srv.shutdown()
    terrain_base.surface_for = real_surface_for


if __name__ == "__main__":
    part1()
    with tempfile.TemporaryDirectory() as d:
        part2(Path(d))
    print("OK")
