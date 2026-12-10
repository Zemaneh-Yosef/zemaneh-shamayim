"""End-to-end test without network: synthetic GRIB -> fetch_gfs (decode/store) -> serve.py API.

    python3 tests/test_e2e.py [--keep DIR] [--json-out FILE]
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import threading
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from zemaneh_shamayim.weather import fetch_gfs  # noqa: E402
from zemaneh_shamayim.server import serve  # noqa: E402
from zemaneh_shamayim.common import Cycle, load_config  # noqa: E402
from make_synthetic import write  # noqa: E402

REGION = {"name": "nyc", "north": 43.0, "south": 38.0, "west": -78.0, "east": -68.0}
COAST = -74.0          # land west of here, water east (so sunrise from NYC looks over water)


def run(tmp: Path, json_out: Path | None):
    cfg_path = tmp / "config.json"
    # ncep_prior off: otherwise each fetch goes on to download NOAA's reanalysis (~6 GB) for the climatology
    cfg = {"data_dir": str(tmp / "data"), "regions": [REGION],
           "forecast_hours": {"hourly_until": 48, "step_after": 3, "max": 48},
           "request_delay_s": 0, "api": {"host": "127.0.0.1", "port": 0},
           "climatology": {"ncep_prior": False}}
    cfg_path.write_text(json.dumps(cfg))
    now = datetime.now(timezone.utc)
    c = now.replace(minute=0, second=0, microsecond=0)
    cycle = Cycle(c - timedelta(hours=c.hour % 6 + 6))
    src = tmp / "src"
    full = load_config(str(cfg_path))
    from zemaneh_shamayim.common import forecast_hours
    for h in forecast_hours(full):
        write(src / REGION["name"] / fetch_gfs.grib_file_name(cycle, h), REGION,
              t2m_land=283.15, t2m_sea=285.15, skin_sea=289.15, coast_lon=COAST, near_inversion_k=3.0)
    assert fetch_gfs.main(["--config", str(cfg_path), "--cycle", cycle.id, "--source-dir", str(src)]) == 0
    # second run must be a no-op
    assert fetch_gfs.main(["--config", str(cfg_path), "--cycle", cycle.id, "--source-dir", str(src)]) == 0
    # a region added: the stored cycle is fetched again, keeping nyc (its files are not in src2, so it must)
    reg2 = {"name": "extra", "north": 33.0, "south": 30.0, "west": 33.0, "east": 36.0}
    cfg2_path = tmp / "config2.json"
    cfg2_path.write_text(json.dumps({**cfg, "regions": [REGION, reg2]}))
    src2 = tmp / "src2"
    for h in forecast_hours(full):
        write(src2 / reg2["name"] / fetch_gfs.grib_file_name(cycle, h), reg2,
              t2m_land=283.15, t2m_sea=285.15, skin_sea=289.15, coast_lon=34.5, near_inversion_k=3.0)
    (src2 / REGION["name"]).mkdir(parents=True)
    first = sorted((src / REGION["name"]).iterdir())[-1]           # the availability probe's file only
    (src2 / REGION["name"] / first.name).write_bytes(first.read_bytes())
    nyc_before = (fetch_gfs.gfs_dir(full) / cycle.id / "nyc" / "f000.npy").stat().st_ino
    assert fetch_gfs.main(["--config", str(cfg2_path), "--cycle", cycle.id, "--source-dir", str(src2)]) == 0
    stored = fetch_gfs.gfs_dir(full) / cycle.id
    assert (stored / "extra" / "f000.npy").exists()
    assert (stored / "nyc" / "f000.npy").stat().st_ino == nyc_before, "nyc kept (linked), not fetched again"
    # back to the original config for the rest (the API serves this cycle)
    assert fetch_gfs.main(["--config", str(cfg_path), "--cycle", cycle.id, "--source-dir", str(src)]) == 0

    serve.Handler.store = serve.Store(full)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    status = json.loads(urllib.request.urlopen(base + "/v1/status").read())
    assert status["cycle"] == cycle.id, status
    body = json.loads(urllib.request.urlopen(base + "/v1/path-profiles?lat=40.7128&lon=-74.006&days=2").read())
    assert body["events"], body
    assert any(x["source"] == "forecast" for x in body["events"]), body
    # typical=1 (printed calendars that run past the forecast): no forecast events, climatology or nothing
    typ = json.loads(urllib.request.urlopen(base + "/v1/path-profiles?lat=40.7128&lon=-74.006&days=2&typical=1").read())
    assert all(x["source"] != "forecast" for x in typ["events"]), typ
    e = next(x for x in body["events"] if x["event"] == "sunrise")
    p0, plast = e["profiles"][0], e["profiles"][-1]
    print(f"cycle {body['cycle']}: {len(body['events'])} events; first {e['date']} {e['event']} "
          f"az {e['azimuthDeg']} with {len(e['profiles'])} profiles")
    print(f"  near: water={p0['water']} levels={len(p0['levels'])} 2m T={p0['levels'][0]['t']}C")
    print(f"  far ({plast['distanceKm']} km): water={plast['water']} skin={plast.get('skinC')}C "
          f"2m T={plast['levels'][0]['t']}C, 80 m T={plast['levels'][1]['t']}C")
    assert plast["water"] and abs(plast["skinC"] - 16.0) < 0.05
    assert abs(plast["levels"][0]["t"] - 12.0) < 0.05
    # the 80 m and 100 m air (3 K per 100 m warmer than the standard lapse: an inversion) between the
    # 2 m air and the pressure levels, heights ascending, pressure hydrostatic from the surface
    hs = [lv["h"] for lv in plast["levels"]]
    assert hs == sorted(hs) and hs[1:3] == [80.0, 100.0], hs
    t80 = plast["levels"][1]
    assert abs(t80["t"] - (12.0 - 0.0065 * 78 + 2.4)) < 0.05, t80
    assert abs(t80["p"] - 1013.25 * 2.718281828 ** (-9.80665 * 80 / (287.05 * (285.15 + t80["t"] + 273.15) / 2))) < 0.02, t80
    assert t80["t"] > plast["levels"][0]["t"], "the inversion reaches the client"
    # columns stood on the real ground (api.follow_terrain): sunsets look west, over land here
    full["api"]["follow_terrain"]["enabled"] = True      # off by default; on here to check it
    flat = serve.path_profiles(serve.Handler.store, 40.7128, -74.006, now.date(), 2)
    moved = serve.path_profiles(serve.Handler.store, 40.7128, -74.006, now.date(), 2,
                                ground=lambda pts: [[150.0] * 13 for _ in pts])
    ev0 = next(x for x in flat["events"] if x["event"] == "sunset")
    ev1 = next(x for x in moved["events"] if x["event"] == "sunset")
    for p0, p1 in zip(ev0["profiles"], ev1["profiles"]):
        if p1["distanceKm"] <= 150 and not p1["water"]:
            assert p1["groundM"] == 150.0 and p1["levels"][0]["h"] == 152.0, p1
        else:
            assert p1 == p0, p1                 # far columns (and water) as before
    assert any("groundM" in p for p in ev1["profiles"]), ev1
    full["api"]["follow_terrain"]["enabled"] = False
    off = serve.path_profiles(serve.Handler.store, 40.7128, -74.006, now.date(), 2,
                              ground=lambda pts: [[150.0] * 13 for _ in pts])
    assert off == flat, "follow_terrain.enabled false: as before"
    full["api"]["follow_terrain"]["enabled"] = True
    try:
        urllib.request.urlopen(base + "/v1/path-profiles?lat=10&lon=10")
        raise AssertionError("expected 404 outside region")
    except urllib.error.HTTPError as err:
        assert err.code == 404
    # past api.max_abs_lat (the Sun stops setting at 65.73 deg): refused on every endpoint, before any data is read
    for q in ("/v1/path-profiles?lat=69.65&lon=18.96", "/v1/horizon?lat=-70&lon=10",
              "/v1/light-pollution?bbox=65.6,18,65.8,19", "/v1/area?lat=78.2&lon=15.6"):
        try:
            urllib.request.urlopen(base + q)
            raise AssertionError(f"expected 403 for {q}")
        except urllib.error.HTTPError as err:
            assert err.code == 403 and json.loads(err.read())["unsupported"] is True, q
    assert serve.beyond_max_lat(full, {"lat": ["65.6"]}) is None
    assert serve.beyond_max_lat({**full, "api": {**full["api"], "max_abs_lat": None}}, {"lat": ["80"]}) is None
    srv.shutdown()
    if json_out:
        json_out.write_text(json.dumps(body))
    print("OK")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", type=Path)
    ap.add_argument("--json-out", type=Path)
    a = ap.parse_args()
    if a.keep:
        a.keep.mkdir(parents=True, exist_ok=True)
        run(a.keep, a.json_out)
    else:
        # the server keeps the climatology memory-mapped: Windows can't delete it while this process runs
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            run(Path(d), a.json_out)
