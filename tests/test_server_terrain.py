"""server_terrain.py: the terrain the server and make_horizon.py share, built from the config. Without network.

    python3 tests/test_server_terrain.py

Checks the plain-SRTM setup (no layers), a merged-layers folder given directly (--layers): open sea, the share
of a tile that isn't bare earth, revisions for the base level, a missing folder; and builds=False never building.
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

from zemaneh_shamayim.common import load_config  # noqa: E402
from zemaneh_shamayim.terrain import dem_layers  # noqa: E402
from zemaneh_shamayim.terrain.server_terrain import ServerTerrain  # noqa: E402


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("  ok:", msg)


def config(tmp: Path, layers: dict | None = None) -> dict:
    terrain = {"tiles_dir": str(tmp / "tiles"), "tiles_url": ""}
    if layers is not None:
        terrain["layers"] = layers
    path = tmp / "config.json"
    path.write_text(json.dumps({"data_dir": str(tmp / "data"), "terrain": terrain}))
    return load_config(str(path))


def write_plain(tiles: Path, name: str, height: int):
    tiles.mkdir(exist_ok=True)
    with gzip.open(tiles / f"{name}.hgt.gz", "wb") as f:
        f.write(np.full((3601, 3601), height, dtype=">i2").tobytes())


def test_plain(tmp: Path):
    """No layer sources: plain 1" tiles; the base level reads land straight from them."""
    st = ServerTerrain(config(tmp), download=False)
    check(not st.dem and st.dem_sources == [] and st.layers_out is None, "no layers configured")
    check("none (plain SRTM)" in st.describe() and "fine none" in st.describe(), "describe() says so")
    check(st.base_revs([(31, 35)]) == "", "no merged tiles: no revisions")
    write_plain(tmp / "tiles", "N31E035", 800)
    check(st.non_bare(31, 35) == 1.0, "land in the plain tile is a surface model, not bare earth")
    write_plain(tmp / "tiles", "N00W030", 0)
    check(st.non_bare(0, -30) is None, "a plain tile with no land is open sea")
    arg = st.base_arg()
    check(set(arg) == {"settings", "non_bare", "key", "store", "revs"} and arg["key"] == "",
          "base_arg() hands horizon_set the base level's helpers")
    check(arg["store"] == Path(tmp / "data" / "base-surfaces"), "base surfaces kept under data_dir")


def test_layers_dir(tmp: Path):
    """A merged-tiles folder given directly: markers and the per-tile source shares decide non_bare."""
    layers = {"dir": str(tmp / "layers"), "sources": [
        {"name": "lidar", "vertical_crs": "EPSG:3855", "paths": ["/none"]},
        {"name": "dsm", "vertical_crs": "EPSG:3855", "paths": ["/none"], "bare_earth": False}]}
    cfg = config(tmp, layers)
    out = tmp / "layers" / dem_layers.signature(layers)
    try:
        ServerTerrain(cfg, builds=False, download=False, layers_dir=out)
        raise AssertionError("expected a missing folder to be refused")
    except FileNotFoundError:
        check(True, "a --layers folder that doesn't exist is refused")
    out.mkdir(parents=True)
    (out / "N31E034.sea").write_text("")
    (out / "N31E035.json").write_text(json.dumps({"fraction_by_source": {
        "lidar": 0.5, "dsm": 0.1, "skadi (fallback)": 0.2, "sea (no data)": 0.2}}))
    (out / "N31E035.rev").write_text("3")
    (out / "N32E035.json").write_text(json.dumps({"fraction_by_source": {"sea (no data)": 1.0}}))
    st = ServerTerrain(cfg, builds=False, download=False, layers_dir=out)
    check(st.dem == out.name and st.dem_sources == ["lidar", "dsm"] and st.surface_sources == {"dsm"},
          "the folder's signature and the config's sources")
    check(st.tiles.builder is None, "builds=False: nothing is built")
    check(st.non_bare(31, 34) is None, "a .sea marker is open sea")
    check(abs(st.non_bare(31, 35) - 0.3 / 0.8) < 1e-12, "non-bare share = (fallback + surface sources) / land")
    check(st.non_bare(32, 35) is None, "a tile with no land is open sea")
    revs = json.loads(st.base_revs([(31, 35), (31, 34), (40, 40)]))
    check(revs == {"31,35": 3}, "revisions of the merged tiles a surface was built from (built ones only)")
    check(out.name in st.describe() and "lidar, dsm" in st.describe(), "describe() names the layers")


def main():
    for test in (test_plain, test_layers_dir):
        with tempfile.TemporaryDirectory() as t:
            test(Path(t))
    print("all server-terrain tests passed")


if __name__ == "__main__":
    main()
