"""prebuild.py without network or terrain.

    python3 tests/test_prebuild.py

1. real horizons computed by the API (on a synthetic slope) and kept in its cache: a point, a point at a height
   with its own eye, a radius, a small box, the moon's, an official area's as the website asks for it
2. read back from the cache files as the API wrote them (terrain.horizon_set's params), and asked for again:
   every one the same cache entry, nothing new computed (an official area's box, too large to ask for directly,
   asked for as area=auto inside it); an unreadable file skipped
3. the warmer: a 503 "computing" asked again after its retryAfterS (plain or gzipped), a 400 given up, and an
   API that isn't running reported
4. the regions' official areas: one horizon per area the city rule picks (a small city's neighbourhoods are the
   city), areas outside the region left out
5. a dry run with the default jobs: the regions' base surfaces and the horizons, nothing built or asked
"""
from __future__ import annotations

import gzip
import json
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from zemaneh_shamayim.areas import areas  # noqa: E402
from zemaneh_shamayim.server import prebuild  # noqa: E402
from zemaneh_shamayim.server import serve  # noqa: E402
from zemaneh_shamayim.common import load_config  # noqa: E402


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("  ok:", msg)


def api_part(tmp: Path):
    print("1-2. real horizons in the API's cache, read back and asked for again")
    import urllib.request

    import numpy as np
    tiles = tmp / "tiles"
    tiles.mkdir()
    # a gentle slope on one tile (the rest is sea): enough for real horizons, quick to compute
    z = (np.add.outer(np.arange(3601), np.arange(3601)) // 40).astype(">i2")
    (tiles / "N31E035.hgt").write_bytes(z.tobytes())
    cfgp = tmp / "config.json"
    cfgp.write_text(json.dumps({"data_dir": str(tmp / "data"), "terrain": {
        "tiles_dir": str(tiles), "tiles_url": "", "worker_processes": False, "answer_within_s": 600,
        "max_km": 20, "base": {"enabled": False}}}))
    cfg = load_config(str(cfgp))
    city = {"id": "city", "name": "city", "kind": "x", "level": 2, "source": "test", "country": "ISR",
            "bbox": [31.60, 35.40, 31.66, 35.46], "radiusKm": 4.4, "polygons": square(31.60, 35.40, 31.66, 35.46)}
    # The excluded corner is on the high side of the slope.
    city["polygons"][0].append(square(31.601, 35.441, 31.62, 35.459)[0][0])
    (tmp / "data").mkdir()
    areas.write_areas(tmp / "data" / "areas.sqlite", [city], {"built": "test"})
    serve.Handler.store = serve.Store(cfg)
    serve.Handler.horizons = serve.Horizons(cfg)
    serve.Handler.areas = areas.AreaIndex(serve.areas_path(cfg))
    srv = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    api = f"http://127.0.0.1:{srv.server_address[1]}"
    asked = {
        "a point": "lat=31.5&lon=35.5",
        "a point at a height, its own eye": "lat=31.52&lon=35.52&height=812.5&eye=2",
        "a radius": "lat=31.55&lon=35.55&radius_km=0.4&grid_m=400",
        "a small box": "bbox=31.40,35.60,31.41,35.61&grid_m=500&min_km=0.5",
        "the moon's": "lat=31.45&lon=35.45&moon=1",
        "an official area (as the website asks)": "lat=31.63&lon=35.43&area=auto&grid_m=1500",
        "the same area past its borders": "lat=31.63&lon=35.43&area=auto&grid_m=1500&borders=0",
    }
    try:
        for name, q in asked.items():
            with urllib.request.urlopen(f"{api}/v1/horizon?{q}", timeout=600) as r:
                body = json.load(r)
                if "area=auto" in q:
                    inside = [areas.area_contains(city, p["lat"], p["lon"]) for p in body["points"]]
                    if "borders=0" in q:
                        check(body["candidates"] > within, "borders=0: more spots searched than inside the polygon")
                    else:
                        within = body["candidates"]
                        check(inside and all(inside), "all observers inside the polygon")
        hdir = tmp / "data" / "horizons"
        before = {f.name: f.stat().st_mtime_ns for f in hdir.glob("*.json.gz")}
        check(len(before) == len(asked), f"{len(asked)} horizons in the cache")
        (hdir / "broken.json.gz").write_bytes(b"not gzip")
        qs = prebuild.demand(hdir, cfg)
        access = tmp / "access.log"                        # the official area, asked for by two visitors
        access.write_text("".join(f'{ip} - - [-] "GET /v1/horizon?{asked["an official area (as the website asks)"]} '
                                  'HTTP/1.1" 200 1 "-" "-"\n' for ip in ("1.1.1.1", "2.2.2.2")))
        ordered = prebuild.demand(hdir, cfg, [access])
        check(ordered[0].get("area") == "auto" and sorted(map(str, ordered)) == sorted(map(str, qs)),
              "with the access log, the area visitors asked for goes first, and nothing is lost")
        check(len(qs) == len(asked), "every one read back (the broken file skipped)")
        aq = [q for q in qs if q.get("area")]
        check(len(aq) == 2 and all(q["area"] == "auto" and q["grid_m"] == "1500" for q in aq),
              "the area's horizons asked for as the area, with their own grid")
        check(sorted(q.get("borders", "") for q in aq) == ["", "0"], "one of them past its borders")
        failed = prebuild.Warmer(api, 2, 600).all(qs, "again")
        after = {f.name: f.stat().st_mtime_ns for f in hdir.glob("*.json.gz") if f.name != "broken.json.gz"}
        check(failed == 0 and after == before, "asked for again, each is the same cache entry (nothing new computed)")
        resume = prebuild.Warmer(api, 2, 600)
        resume.local = prebuild.OldHorizons(cfg)
        check(resume.all(qs, "resume") == 0 and resume.skipped == len(qs) and resume.done == 0,
              "resume recognizes all current files, including both area boundaries, without HTTP")
        delete_old_part(api, cfg, hdir, before)
    finally:
        srv.shutdown()


def delete_old_part(api: str, cfg: dict, hdir: Path, current: dict):
    """An old horizon beside each current one, and one of a place the API refuses to compute again."""
    import shutil
    old = [hdir / f"old{n}.json.gz" for n in range(len(current))]
    for src, dst in zip(sorted(current), old):
        shutil.copy(hdir / src, dst)
    waiting = hdir / "waiting.json.gz"                     # a place without a current one
    body = json.loads(gzip.decompress((hdir / sorted(current)[0]).read_bytes()))
    body["params"].update(lat=31.99, lon=35.99, bbox=None, radiusKm=0.0)
    for k in ("areaId", "borders", "heightM", "moon"):
        body["params"].pop(k, None)
    waiting.write_bytes(gzip.compress(json.dumps(body, separators=(",", ":")).encode()))

    keep = prebuild.OldHorizons(cfg)
    qs = prebuild.demand(hdir, cfg, None, keep.files)
    check(sum(map(len, keep.files.values())) == 2 * len(current) + 1, "every file known by its place")
    check(prebuild.Warmer(api, 2, 600).all(qs[:0], "none") == 0 and all(f.exists() for f in old), "nothing deleted by looking")
    for q in qs:
        if q.get("lat") == "31.99000":
            keep.replaced(q)                               # as after a partial answer, which isn't stored
    check(waiting.exists(), "a place without a stored current one keeps its old one")
    qs = [q for q in qs if q.get("lat") != "31.99000"]
    check(prebuild.Warmer(api, 2, 600, None, keep).all(qs, "with --delete-old") == 0, "asked for again, deleting as it goes")
    check(not any(f.exists() for f in old) and keep.count == len(old), "each place's old one gone once its current one is there")
    check(all((hdir / f).exists() for f in current) and waiting.exists(), "  the current ones, and the place still waiting, stay")
    waiting.unlink()


class FakeAPI(BaseHTTPRequestHandler):
    seen: dict[str, int] = {}

    def do_GET(self):  # noqa: N802
        n = FakeAPI.seen[self.path] = FakeAPI.seen.get(self.path, 0) + 1
        if "bad" in self.path:
            return self.reply(400, json.dumps({"error": "bbox too large"}).encode())
        if n == 1:   # computing: asked again after retryAfterS
            body = json.dumps({"error": "computing", "computing": True, "retryAfterS": 0.1}).encode()
            return self.reply(503, gzip.compress(body) if "gz" in self.path else body)
        return self.reply(200, gzip.compress(b'{"points": []}'))

    def reply(self, code, body):
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def warmer_part():
    print("3. the warmer")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeAPI)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        w = prebuild.Warmer(f"http://127.0.0.1:{srv.server_port}", 2, 10)
        failed = w.all([{"lat": "1", "lon": "2"}, {"lat": "3", "lon": "4", "gz": "1"}, {"bad": "1"}], "test")
        check(w.done == 2 and failed == 1, "two horizons in, the 400 given up")
        check(sorted(FakeAPI.seen.values()) == [1, 2, 2], "each 503 asked again once, the 400 not")
        FakeAPI.seen.clear()
        room = [True, False]
        w = prebuild.Warmer(f"http://127.0.0.1:{srv.server_port}", 1, 10, SimpleNamespace(low=lambda: not (room.pop(0) if room else False)))
        check(w.all([{"lat": str(n), "lon": "1"} for n in range(5)], "full") == 4 and w.done == 1 and w.stopped and len(FakeAPI.seen) == 1,
              "the disk full: what is under way is finished, nothing more is asked for")
    finally:
        srv.shutdown()
    try:
        prebuild.Warmer("http://127.0.0.1:9", 1, 2).one({"lat": "1", "lon": "2"})
        check(False, "an API that isn't running is reported")
    except SystemExit as e:
        check("is it running" in str(e), "an API that isn't running is reported")


def square(s, w, n, e):
    return [[[w, s, e, s, e, n, w, n, w, s]]]


def areas_part(cfg, tmp: Path):
    print("4. the regions' official areas")
    hood = areas.LEVEL_NEIGHBOURHOOD
    town = lambda aid, box, level, rad: {"id": aid, "name": aid, "kind": "x", "level": level, "source": "test",  # noqa: E731
                                         "country": "ISR", "bbox": box, "radiusKm": rad, "polygons": square(*box)}
    areas.write_areas(tmp / "areas.sqlite", [
        town("small-city", [31.70, 35.10, 31.80, 35.20], 2, 6.0),
        town("hood-a", [31.70, 35.10, 31.75, 35.20], hood, 3.0),     # under the small city: the city's horizon
        town("hood-b", [31.75, 35.10, 31.80, 35.20], hood, 3.0),
        town("village", [32.00, 35.00, 32.02, 35.02], 2, 1.5),
        town("abroad", [40.00, -74.00, 40.10, -73.90], 2, 5.0),     # outside the region
    ], {"built": "test"})
    village = dict(areaId="village", lat=32.01, lon=35.01, bbox=[32, 35, 32.02, 35.02],
                   gridM=100, eyeM=1.8, minKm=1)
    index = areas.AreaIndex(tmp / "areas.sqlite")
    query = prebuild.requery(prebuild.stored_params(village), cfg, index)
    check(query and query.get("area") == "auto" and "bbox" not in query, "replay small village as an area")
    check("borders" not in query, "within its borders")
    query = prebuild.requery(prebuild.stored_params({**village, "borders": False}), cfg, index)
    check(query and query.get("area") == "auto" and query.get("borders") == "0", "replay it past its borders")
    village.pop("areaId")
    check("bbox" in prebuild.requery(prebuild.stored_params(village), cfg, index), "keep explicit box searches")
    query = prebuild.requery(prebuild.stored_params(village, 7), cfg, index)
    check(query.get("area") == "auto" and "bbox" not in query, "before algorithm 8 a village's box was the village")
    nowhere = {**village, "bbox": [32.001, 35, 32.02, 35.02]}
    check("bbox" in prebuild.requery(prebuild.stored_params(nowhere, 7), cfg, index), "  and another box a visitor's")
    qs = prebuild.region_area_queries({**cfg, "data_dir": str(tmp)}, [29.4, 34.2, 33.4, 35.95])
    check(len(qs) == 2, "the small city once (not its neighbourhoods) and the village; nothing abroad")
    check(all(q["area"] == "auto" for q in qs), "asked for as the website asks (area=auto)")


def dry_run_part(tmp: Path):
    print("5. a dry run")
    conf = tmp / "config.json"
    conf.write_text(json.dumps({"data_dir": str(tmp / "data")}))
    (tmp / "data" / "horizons").mkdir(parents=True)
    import io
    import logging
    buf = io.StringIO()
    h = logging.StreamHandler(buf)
    logging.getLogger("prebuild").addHandler(h)
    try:
        rc = prebuild.main(["--config", str(conf), "--dry-run"])
    finally:
        logging.getLogger("prebuild").removeHandler(h)
    out = buf.getvalue()
    check(rc == 0, "it succeeds")
    check("-m zemaneh_shamayim.terrain.terrain_base " in out and "--bbox 29.4,34.2,33.4,35.95" in out, "the regions' base surfaces (Israel)")
    check("the listed places' areas:" in out and "asked for before" in out, "the horizons: the cache's and the list's")
    check("build-fine" not in out and "cesium_terrain" not in out, "no fine terrain or 3D unless asked for")
    check(not (tmp / "data" / "base-surfaces").exists(), "nothing built")


def full_disk_part(tmp: Path):
    print("  a full disk")
    conf = tmp / "config.json"
    conf.write_text(json.dumps({"data_dir": str(tmp)}))
    ran = []
    real, prebuild.run = prebuild.run, lambda *a: ran.append(a) or True
    try:
        check(prebuild.main(["--config", str(conf), "--min-free-gb", "1e9"]) == 1 and not ran, "stops before building anything, and says it isn't done")
    finally:
        prebuild.run = real


def progress_part():
    now = [0.0]
    p = prebuild.Progress("things", 200, every_s=15.0, clock=lambda: now[0])
    check(p.step(0) is None, "no line before the first interval")
    now[0] = 10.0
    check(p.step(20) is None, "nor 10 s in")
    now[0] = 30.0
    line = p.step(50)
    check(line is not None and "50/200 (25%)" in line and "30 s so far" in line and "about 1 min 30 s left" in line,
          f"a line when the interval is up, with the time left ({line.strip() if line else line})")
    now[0] = 31.0
    check(p.step(60) is None, "not again straight away")
    now[0] = 70.0
    line = p.step(200, "; 2 failed")
    check(line is not None and "200/200 (100%)" in line and "left" not in line and line.endswith("; 2 failed"),
          "the last line always, with no time left, and the extra text")
    check(prebuild.fmt_duration(59) == "59 s" and prebuild.fmt_duration(3725) == "1 h 02 min", "durations read plainly")


def popular_part(cfg: dict, tmp: Path):
    print("6. the most requested places first")
    line = '%s - - [21/Dec/2026:19:00:00 +0100] "GET /sky/v1/horizon?%s HTTP/1.1" 503 90 "-" "app"\n'
    log_ = tmp / "access.log"
    log_.write_text(line % ("1.1.1.1", "lat=31.5&lon=35.5") + line % ("1.1.1.1", "lat=31.5&lon=35.5") * 5
                    + line % ("2.2.2.2", "lat=31.6&lon=35.6") + line % ("3.3.3.3", "lat=31.6&lon=35.6&eye=2")
                    + 'junk\n')
    with gzip.open(tmp / "access.log.2.gz", "wt") as fh:
        fh.write(line % ("4.4.4.4", "bbox=31.4,35.6,31.41,35.61&grid_m=500"))
    got = prebuild.visitors([log_, tmp / "access.log.2.gz", tmp / "absent.log"], cfg, None)
    check(got == {("point", 31.5, 35.5): 1, ("point", 31.6, 35.6): 2, ("box", 31.4, 35.6, 31.41, 35.61): 1},
          f"each address once for a place; gzipped logs read; a missing one left out ({got})")


def main():
    cfg = load_config(str(HERE / "does-not-exist.json"))
    with tempfile.TemporaryDirectory() as d:
        api_part(Path(d))
    warmer_part()
    progress_part()
    with tempfile.TemporaryDirectory() as d:
        areas_part(cfg, Path(d))
    with tempfile.TemporaryDirectory() as d:
        dry_run_part(Path(d))
    with tempfile.TemporaryDirectory() as d:
        full_disk_part(Path(d))
    with tempfile.TemporaryDirectory() as d:
        popular_part(cfg, Path(d))
    print("all ok")


if __name__ == "__main__":
    main()
