"""make_horizon.py builds from the server's terrain (server_terrain.py), without network.

    python3 tests/test_make_horizon.py

A merged bare-earth tile N31E035 (flat 300 m) stands in the layers folder the config names; the plain tile
N31E035 is flat 100 m. The horizon from --config, from --layers alone (no config) and the server's own
Horizons must agree, and --srtm must ignore the layers.
"""
from __future__ import annotations

import gzip
import json
import sys
import tempfile
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from zemaneh_shamayim.terrain import dem_layers  # noqa: E402
from zemaneh_shamayim.terrain import make_horizon  # noqa: E402
from zemaneh_shamayim.server import serve  # noqa: E402
from zemaneh_shamayim.common import load_config  # noqa: E402

ok = True


def check(cond, what):
    global ok
    print(("ok   " if cond else "FAIL ") + what)
    ok = ok and bool(cond)


def run(args, tmp):
    out = tmp / "o.json"
    make_horizon.main(args + ["--out", str(out)])
    return json.loads(out.read_text())


def main():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        tiles = tmp / "tiles"
        cfg = {"data_dir": str(tmp / "data"),
               "terrain": {"tiles_dir": str(tiles), "tiles_url": "", "max_km": 25.0,
                           "layers": {"dir": str(tmp / "layers"), "sources": [{"name": "x", "vertical_crs": "EPSG:3855", "paths": ["/none"]}]}}}
        sig = dem_layers.signature(cfg["terrain"]["layers"])
        out = tmp / "layers" / sig
        out.mkdir(parents=True)
        np.save(out / "N31E035.npy", np.full((3601, 3601), 300.0, dtype=np.float32))
        tiles.mkdir()
        with gzip.open(tiles / "N31E035.hgt.gz", "wb") as f:                 # the plain tile: flat 100 m
            f.write(np.full((3601, 3601), 100, dtype=">i2").tobytes())
        cfg_path = tmp / "config.json"
        cfg_path.write_text(json.dumps(cfg))
        obs = ["31.6", "35.3", "--max-km", "25"]
        a = run(obs + ["--config", str(cfg_path)], tmp)
        b = run(obs + ["--layers", str(out), "--tiles", str(tiles)], tmp)
        s = run(obs + ["--srtm", "--tiles", str(tiles), "--no-download"], tmp)
        check(a["points"][0]["ground"] == 300.0, "--config: ground from the merged layer")
        check(a["points"] == b["points"], "--layers without a config: the same horizon")
        check(s["points"][0]["ground"] == 100.0, "--srtm: raw tiles only")
        h = serve.Horizons(load_config(str(cfg_path)))
        h.cfg["worker_processes"] = False
        r = json.loads(gzip.decompress(h.get({"lat": ["31.6"], "lon": ["35.3"], "min_km": ["1"]})))
        check(r["points"][0]["ground"] == a["points"][0]["ground"] and
              r["points"][0]["sunrise"][0]["heightM"] == a["points"][0]["sunrise"][0]["heightM"],
              "the server's horizon agrees")
        try:
            make_horizon.main(obs + ["--config", str(tmp / "missing.json")])
            check(False, "a missing config is an error")
        except SystemExit as e:
            check("cannot read the server config" in str(e), "a missing config is an error")
    print("all passed" if ok else "FAILED")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
