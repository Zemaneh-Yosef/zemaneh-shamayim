"""terrain/migrate.py without network: new cache folders are filled from the names in the old ones.

    python3 tests/test_migrate.py          (needs rasterio)

The old config's sources are renamed in the new one, which starts new folders (the signature has the names) with
the same heights. The old folders hold one land tile, six sea tiles and six tiles with no land in any source
(.sea, .plain), one fine chunk with data and six with none. Checks: the tiles and chunks are built (and equal the
old ones), the markers are built a few at a time and the rest linked, a marker that comes out differently is not
linked, a run finds nothing left to do, and --dry-run builds nothing.
"""
from __future__ import annotations

import gzip
import json
import os
import sys
import tempfile
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from zemaneh_shamayim.common import load_config  # noqa: E402
from zemaneh_shamayim.terrain import dem_layers, migrate  # noqa: E402
from zemaneh_shamayim.terrain.server_terrain import ServerTerrain  # noqa: E402

LAT_I, LON_I = 31, 35
SEA = [(40 + i, 35) for i in range(6)]            # no skadi tile, no source: open sea
PLAIN = [(50 + i, 35) for i in range(6)]          # a skadi tile of zeros, no source: no land anywhere
NONE_CHUNKS = [(500 + i, 100) for i in range(6)]  # fine chunks no fine source covers
DATA_CHUNK = (315, 352)


def _nothing(config, nice):
    pass


def _echo(item):
    return "seven" if item == 7 else None


def write_sources(tmp: Path) -> None:
    import rasterio
    from rasterio.transform import from_origin
    n = 3601
    tiles = tmp / "tiles"
    tiles.mkdir()
    zeros = gzip.compress(np.zeros((n, n), ">i2").tobytes())
    for lat_i, lon_i in PLAIN + [(LAT_I, LON_I)]:                # the plain tiles (the land tile's edge row and column)
        (tiles / f"N{lat_i:02d}E{lon_i:03d}.hgt.gz").write_bytes(zeros)
    for lat_i, lon_i in SEA:                                      # open sea, as the plain tiles' own marker says
        (tiles / f"N{lat_i:02d}E{lon_i:03d}.sea").write_text("")
    m = 3600
    lat_c = LAT_I + 1 - (np.arange(m)[:, None] + 0.5) / 3600
    lon_c = LON_I + (np.arange(m)[None, :] + 0.5) / 3600
    fab = tmp / "fabdem"
    fab.mkdir()
    with rasterio.open(fab / "N31E035_FABDEM_V1-2.tif", "w", driver="GTiff", width=m, height=m, count=1,
                       dtype="float32", crs="EPSG:4326", nodata=-9999,
                       transform=from_origin(LON_I, LAT_I + 1, 1 / 3600, 1 / 3600)) as ds:
        ds.write((300 + 100 * (lat_c - LAT_I) - 80 * (lon_c - LON_I)).astype(np.float32), 1)
    step = 1 / 3 / 3600
    h, w = int(round(0.2 / step)), int(round(0.3 / step))
    with rasterio.open(tmp / "fine.tif", "w", driver="GTiff", width=w, height=h, count=1, dtype="float32",
                       crs="EPSG:4326", nodata=-9999, transform=from_origin(35.2, 31.7, step, step)) as ds:
        ds.write(np.full((h, w), 123.0, np.float32), 1)


def config(tmp: Path, suffix: str) -> Path:
    cfg = {"data_dir": str(tmp), "terrain": {
        "tiles_dir": str(tmp / "tiles"), "tiles_url": "", "base": {"enabled": False},
        "layers": {"auto_build": True, "sources": [
            {"name": f"fabdem{suffix}", "vertical_crs": "EPSG:3855",
             "paths": [str(tmp / "fabdem" / "{name}_FABDEM_V1-2.tif")]}]},
        "fine": {"max_km": 10.0, "step_arcsec": 1 / 3, "auto_build": True, "sources": [
            {"name": f"fine{suffix}", "vertical_crs": "EPSG:3855", "paths": [str(tmp / "fine.tif")]}]}}}
    path = tmp / f"config{suffix}.json"
    path.write_text(json.dumps(cfg))
    return path


def main() -> int:
    ok = True

    def check(cond, msg):
        nonlocal ok
        print(("PASS " if cond else "FAIL ") + msg)
        ok &= bool(cond)

    # a marker that comes out differently is not linked
    with tempfile.TemporaryDirectory() as d:
        old, new = Path(d) / "old", Path(d) / "new"
        old.mkdir()
        new.mkdir()
        keys = [(i, 0) for i in range(10)]
        for k in keys:
            (old / f"T{k[0]}.sea").write_text("")
        built = []

        def same(k):
            built.append(k)
            (new / f"T{k[0]}.sea").write_text("")
            return "sea"

        n, notes, build = migrate.link_markers(old, new, {k: "sea" for k in keys}, lambda k: f"T{k[0]}", same, "t")
        check(n == 10 - len(built) and len(built) == migrate.SAMPLES and not notes and not build,
              f"markers that come out the same: {len(built)} built, {n} linked")
        check(all(os.path.samefile(old / f"T{k[0]}.sea", new / f"T{k[0]}.sea") for k in keys if k not in built),
              "  and they are the old files, linked")
        for p in new.iterdir():
            p.unlink()
        n, notes, build = migrate.link_markers(old, new, {k: "sea" for k in keys}, lambda k: f"T{k[0]}",
                                               lambda k: "plain", "t")
        check(n == 0 and len(notes) == 1 and len(build) == 10 - migrate.SAMPLES and not list(new.iterdir()),
              "markers that come out differently: none linked, the rest left to build")

    if os.path.exists("/proc/self/oom_score_adj"):                 # Linux
        check(migrate.prefer_to_be_killed(0) is True, "the OOM score can be set (here to 0)")
    else:
        check(migrate.prefer_to_be_killed() is False, "no /proc: nothing set, no error")
    # recycling: more items than a pool's workers take (jobs x recycle), several batches, every item once
    got = migrate.run_pool("t", _echo, list(range(13)), 2, _nothing, None, 0, recycle=2)
    check(got == [(7, "seven")], f"13 items in batches of 4, one failing: all run, the failure listed ({got})")
    check(migrate.tile_key(migrate.TILE.fullmatch("S05W070.npy")) == (-5, -70)
          and migrate.chunk_key(migrate.CHUNK.fullmatch("s0012w0345.none")) == (-12, -345)
          and migrate.SURFACE.fullmatch("24_5560_-15640_w80.npz").groups() == ("24", "5560", "-15640", "80"),
          "file names read back as tiles, chunks and base surfaces")

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
        tmp = Path(d)
        write_sources(tmp)
        old_cfg, new_cfg = config(tmp, ""), config(tmp, "-b")
        cfg = load_config(str(old_cfg))
        st = ServerTerrain(cfg)
        for k in [(LAT_I, LON_I)] + SEA + PLAIN:
            st.tiles.builder.build(*k)
        for k in [DATA_CHUNK] + NONE_CHUNKS:
            st.tiles.fine._load_or_build(k)
        old_layers, old_fine = st.tiles.builder.out, st.tiles.fine.dir
        print("   old tiles:", sorted(p.name for p in old_layers.iterdir() if p.suffix != ".json"))
        check(len(list(old_layers.glob("*.sea"))) == 6 and len(list(old_layers.glob("*.plain"))) == 6
              and (old_layers / "N31E035.npy").exists(), "the old tiles: a land tile, 6 sea, 6 plain")
        check((old_fine / "n0315e0352.npy").exists() and len(list(old_fine.glob("*.none"))) == 6,
              "the old fine chunks: one with data, 6 empty")
        new_layers = dem_layers.layers_dir(load_config(str(new_cfg)))
        check(new_layers != old_layers and not new_layers.exists(), "the new config starts new folders")

        check(migrate.main(["--config", str(new_cfg), "--dry-run"]) == 0 and not list(new_layers.glob("*.npy")),
              "--dry-run builds nothing")
        rc = migrate.main(["--config", str(new_cfg), "--jobs", "2", "--nice", "0", "--only", "tiles", "fine"])
        check(rc == 0, "the migration succeeds")
        new_fine = ServerTerrain(load_config(str(new_cfg))).tiles.fine.dir
        a, b = np.load(old_layers / "N31E035.npy"), np.load(new_layers / "N31E035.npy")
        check(np.array_equal(a, b), "the land tile is built, and the same as the old one")
        fa, fb = np.load(old_fine / "n0315e0352.npy"), np.load(new_fine / "n0315e0352.npy") \
            if (new_fine / "n0315e0352.npy").exists() else None
        print("   fine:", sorted(p.name for p in new_fine.iterdir()), None if fb is None else (fa.shape, fb.shape))
        check(fb is not None and np.array_equal(fa, fb, equal_nan=True), "the fine chunk is built, and the same")
        for kind, suffix, count in (("sea", ".sea", 6), ("plain", ".plain", 6)):
            made = sorted(new_layers.glob(f"*{suffix}"))
            linked = [p for p in made if os.path.samefile(p, old_layers / p.name)]
            check(len(made) == count and len(linked) == count - migrate.SAMPLES,
                  f"{kind} tiles: {count} there, {len(linked)} linked and {migrate.SAMPLES} built the normal way")
        made = sorted(new_fine.glob("*.none"))
        linked = [p for p in made if os.path.samefile(p, old_fine / p.name)]
        check(len(made) == 6 and len(linked) == 6 - migrate.SAMPLES, f"empty fine chunks: 6 there, {len(linked)} linked")

        before = {p.name: p.stat().st_mtime_ns for p in new_layers.iterdir()}
        check(migrate.main(["--config", str(new_cfg), "--jobs", "2", "--nice", "0", "--only", "tiles", "fine"]) == 0
              and {p.name: p.stat().st_mtime_ns for p in new_layers.iterdir()} == before,
              "run again: nothing left to do, nothing rebuilt")

        # --no-link builds the markers too
        newer = config(tmp, "-c")
        rc = migrate.main(["--config", str(newer), "--jobs", "2", "--nice", "0", "--no-link", "--recycle", "1",
                           "--only", "tiles"])
        layers_c = dem_layers.layers_dir(load_config(str(newer)))
        check(rc == 0 and len(list(layers_c.glob("*.sea"))) == 6 and not any(
            os.path.samefile(p, old_layers / p.name) for p in layers_c.glob("*.sea") if (old_layers / p.name).exists()),
            "--no-link: the markers are built, none linked (every worker replaced after one item: --recycle 1)")

        # base surfaces: the old folder's names give (node, width) pairs the new folder lacks
        c = json.loads(new_cfg.read_text())
        c["terrain"]["base"] = {}
        with_base = tmp / "config-base.json"
        with_base.write_text(json.dumps(c))
        bcfg = load_config(str(with_base))
        store = tmp / "base-surfaces"
        (store / f"0000000000-{old_layers.name}").mkdir(parents=True)
        for name in ("24_5560_-15640_w80.npz", "24_5560_-15680_w55.npz", "25_5560_-15520_w80.npz", "readme.txt"):
            (store / f"0000000000-{old_layers.name}" / name).write_bytes(b"x")
        st2 = ServerTerrain(bcfg, builds=False)
        done = store / f"{migrate.terrain_base.signature(st2.base)}-{st2.dem}"
        done.mkdir()
        (done / "25_5560_-15520_w80.npz").write_bytes(b"x")                     # already there
        todo = migrate.surface_todo(bcfg, tmp, new_layers, None, old_layers)
        check(todo == [((24, 5560, -15640), None), ((24, 5560, -15680), 55.0)],
              f"base surfaces: the old folder's, less those already there, the default width as None ({todo})")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
