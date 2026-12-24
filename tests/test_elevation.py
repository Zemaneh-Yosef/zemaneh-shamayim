"""/v1/elevation: ground heights at points, sea or land, without network.

    python3 tests/test_elevation.py

1. The sea rule (terrain/elevation.py) on small tiles: sea floor in a plain tile is 0; land below 0 keeps its height
   in a tile merged from geoid sources (a polder) but not in one from a national datum (tidal water just below 0),
   nor below any polder's depth (sea floor in a merged tile); a listed depression keeps its height in either kind.
2. The server: Open-Meteo's form, points in the order asked, null (and a short cache) for a tile that isn't here,
   nothing downloaded or built, 400 for a bad list.
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from zemaneh_shamayim.common import load_config  # noqa: E402
from zemaneh_shamayim.server import serve  # noqa: E402
from zemaneh_shamayim.terrain import dem_layers, elevation  # noqa: E402

N = 1201                                      # a 3" tile: any square size reads the same
SOURCES = [{"name": "geoid", "vertical_crs": "EPSG:3855", "paths": ["none.tif"]},
           {"name": "national", "vertical_crs": "EPSG:5703", "paths": ["none.tif"]}]


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("  ok:", msg)


def merged(layers: Path, name: str, h: float, fractions: dict) -> None:
    np.save(layers / f"{name}.npy", np.full((N, N), h, dtype=np.float32))
    (layers / f"{name}.json").write_text(json.dumps({"fraction_by_source": fractions}))


def setup(tmp: Path) -> dict:
    tiles = tmp / "tiles"
    tiles.mkdir()
    cfgp = tmp / "config.json"
    cfgp.write_text(json.dumps({"data_dir": str(tmp / "data"), "terrain": {
        "tiles_dir": str(tiles), "tiles_url": "", "worker_processes": False,
        "layers": {"auto_build": False, "sources": SOURCES}}}))
    cfg = load_config(str(cfgp))
    layers = dem_layers.layers_dir(cfg)
    layers.mkdir(parents=True)

    def plain(name, h):
        (tiles / f"{name}.hgt").write_bytes(np.full((N, N), h, dtype=">i2").tobytes())
        (layers / f"{name}.plain").write_text("")

    plain("N39W073", -87)                                 # the shelf off New York
    plain("N31E034", 120)
    (tiles / "N20W050.sea").write_text("")                # no tile anywhere: open sea
    merged(layers, "N52E004", -4.6, {"geoid": 0.99, "skadi (fallback)": 0.01})
    merged(layers, "N51E003", -35.0, {"geoid": 0.5, "skadi (fallback)": 0.5})
    merged(layers, "N40W074", -1.2, {"national": 1.0})
    merged(layers, "N43E004", -1.2, {"national": 0.5, "geoid": 0.5})
    merged(layers, "N31E035", -427.4, {"geoid": 1.0})
    merged(layers, "N36W117", -85.6, {"national": 1.0})
    merged(layers, "N45E012", 0.3, {"geoid": 1.0})
    merged(layers, "N44E012", 0.02, {"geoid": 1.0})
    merged(layers, "N44E011", -0.02, {"geoid": 1.0})
    return cfg


CASES = [  # what, lat, lon, height
    ("sea floor in a plain tile: the sea", 39.9, -72.2, 0), ("land in a plain tile", 31.5, 34.5, 120),
    ("no tile anywhere: the sea", 20.5, -49.5, 0), ("a polder keeps its height", 52.3, 4.7, -4.6),
    ("below any polder: sea floor", 51.5, 3.5, 0), ("tidal water in a national datum: the sea", 40.6, -73.8, 0),
    ("partly from a national datum: the sea", 43.5, 4.5, 0), ("the Dead Sea keeps its height", 31.5, 35.48, -427.4),
    ("Death Valley, from a national datum, too", 36.2, -116.8, -85.6), ("low land is not the sea", 45.5, 12.5, 0.3), ("nor where it rounds to 0", 44.5, 12.5, 0.1),
    ("or just below it", 44.5, 11.5, -0.1),
    ("not on the server: null", 10.5, 10.5, None),
]


def main(tmp: Path) -> None:
    cfg = setup(tmp)
    serve.Handler.store = serve.Store(cfg)
    h = serve.Handler.horizons = serve.Horizons(cfg)
    print("1. the sea rule")
    got = elevation.heights(h.point_tiles, [(la, lo) for _, la, lo, _ in CASES], h.geoid_sources)
    for (what, _, _, want), v in zip(CASES, got):
        check(v == want, f"{what} ({v})")

    print("2. the server")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    root = f"http://127.0.0.1:{srv.server_address[1]}/v1/elevation"

    def get(pts=None, query=None):
        q = query if query is not None else ("?latitude=" + ",".join(str(p[0]) for p in pts)
                                             + "&longitude=" + ",".join(str(p[1]) for p in pts))
        try:
            with urllib.request.urlopen(root + q) as r:
                return r.status, json.loads(r.read()), dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read()), dict(e.headers)

    before = sorted(p.name for p in (tmp / "tiles").iterdir())
    st, body, hdr = get([(la, lo) for _, la, lo, _ in CASES])
    check(st == 200 and body == {"elevation": [c[3] for c in CASES]}, "every point, in the order asked")
    check("max-age=3600" in hdr["CDN-Cache-Control"], "with a null: kept an hour")
    st, body, hdr = get([(la, lo) for _, la, lo, v in CASES if v is not None])
    check(st == 200 and "max-age=2592000" in hdr["CDN-Cache-Control"] and "terrain" in hdr["Cache-Tag"],
          "without: 30 days, purged with the terrain")
    check(sorted(p.name for p in (tmp / "tiles").iterdir()) == before and not h.jobs, "nothing downloaded or built")
    check(get([(31.5, 34.5)] * elevation.MAX_POINTS)[0] == 200, f"{elevation.MAX_POINTS} points")
    for what, q in (("no points", ""), ("too many points", None), ("lists of different lengths", "?latitude=1,2&longitude=3"),
                    ("not a number", "?latitude=nan&longitude=3"), ("out of range", "?latitude=1&longitude=500")):
        st, body, _ = get([(31.5, 34.5)] * (elevation.MAX_POINTS + 1)) if q is None else get(query=q)
        check(st == 400, f"{what}: 400 ({body['error']})")
    srv.shutdown()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as d:
        main(Path(d))
    print("OK")
