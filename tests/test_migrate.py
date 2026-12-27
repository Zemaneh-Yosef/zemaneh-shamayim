"""terrain/migrate.py without network: new cache folders are filled from the names in the old ones.

    python3 tests/test_migrate.py          (needs rasterio)

The old config's sources are renamed in the new one, which starts new folders (the signature has the names) with
the same heights. The old folders hold one land tile, six sea tiles and six tiles with no land in any source
(.sea, .plain), one fine chunk with data and six with none. Checks: the tiles and chunks are built (and equal the
old ones), the markers are built a few at a time and the rest linked, a marker that comes out differently is not
linked, a run finds nothing left to do, and --dry-run builds nothing.
"""
from __future__ import annotations

import concurrent.futures
import gzip
import json
import math
import os
import sys
import tempfile
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from zemaneh_shamayim.common import load_config  # noqa: E402
from zemaneh_shamayim.terrain import dem_layers, migrate, terrain, terrain_base  # noqa: E402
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


def _die_once(item):
    """Kills its process on the first item asked for (a file marks it done), as the kernel does out of memory."""
    flag = Path(item[0])
    if not flag.exists():
        flag.write_text("")
        os._exit(1)
    return None


def _die_on_third(item):
    """As _die_once, on the item numbered 2."""
    return _die_once(item) if item[1] == 2 else None


def _surface_reads(item):
    """In a process set up as migrate sets one up for surfaces: whether it would build a tile."""
    return "builds tiles" if terrain_base._BUILD["h"].tiles.builder is not None else None


def disk_filter(a: np.ndarray, r: int, op) -> np.ndarray:
    """The disk filter by its definition: every row of the disk on its own."""
    n, p = a.shape[0], np.pad(a, r, mode="edge")
    out = np.full(a.shape, -np.inf if op is np.maximum else np.inf, a.dtype)
    for i in range(-r, r + 1):
        w = math.isqrt(r * r - i * i)
        for j in range(-w, w + 1):
            out = op(out, p[r + i:r + i + n, r + j:r + j + a.shape[1]])
    return out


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
    # memory: no more processes than the free memory holds, half as many after one is killed
    real, migrate.available_mb = migrate.available_mb, lambda: 9000
    try:
        check((migrate.fit_jobs(6, 1500), migrate.fit_jobs(2, 1500), migrate.fit_jobs(6, 0)) == (4, 2, 6),
              "9 GB free, 3 of them kept: 4 processes of 1.5 GB, not 6; 2 stay 2")
        migrate.available_mb = lambda: 1000
        check(migrate.fit_jobs(6, 1500) == 1, "hardly any memory: one process, not none")
        migrate.available_mb = lambda: None
        check(migrate.fit_jobs(6, 1500) == 6, "free memory unknown: as many as asked")
    finally:
        migrate.available_mb = real
    lines: list[str] = []
    handler = migrate.logging.Handler()
    handler.emit = lambda rec: lines.append(rec.getMessage())
    migrate.log.addHandler(handler)
    with tempfile.TemporaryDirectory() as d:
        got = migrate.run_pool("t", _die_once, [(str(Path(d) / "flag"), i) for i in range(9)], 4, _nothing, None, 0)
    check(got == [] and any("2 at a time" in m for m in lines), f"a killed process: every item still done, 2 at a time after 4 ({lines})")

    # the same while the items are still being handed out: each waits for the one before, so the pool is broken by then
    class OneByOne(concurrent.futures.ProcessPoolExecutor):
        def submit(self, fn, /, *args):
            f = super().submit(fn, *args)
            concurrent.futures.wait([f])
            return f

    lines.clear()
    plain, concurrent.futures.ProcessPoolExecutor = concurrent.futures.ProcessPoolExecutor, OneByOne
    try:
        with tempfile.TemporaryDirectory() as d:
            got = migrate.run_pool("t", _die_on_third, [(str(Path(d) / "flag"), i) for i in range(9)], 4, _nothing, None, 0)
    finally:
        concurrent.futures.ProcessPoolExecutor = plain
        migrate.log.removeHandler(handler)
    check(got == [] and any("7 items go on, 2 at a time" in m for m in lines),
          f"killed while items are handed out: the finished ones kept, the rest done ({lines})")

    # the surfaces' filters and tiles
    rng = np.random.default_rng(1)
    a = rng.normal(0, 100, (70, 70)).astype(np.float32)
    check(all(np.array_equal(terrain_base._rank(a, r, op), disk_filter(a, r, op))
              for r in (1, 2, 5, 13) for op in (np.maximum, np.minimum)), "the disk filters equal their definition")
    s = terrain_base.settings(None)
    same_tiles = []
    for lat, lon, width in ((31.75, 35.24, None), (40.02, -74.9, None), (-16.8, 179.9, 55.0), (0.1, -0.1, None)):
        node = terrain_base.anchor_for(lat, lon)
        n = 2 * terrain_base.half_cells(width or s["width_km"], s) + 1
        k = (np.arange(n) - n // 2) * terrain_base.GRID_KM
        dlat, dlon, kx = terrain_base.lattice(node[0])
        la, lo = np.meshgrid(node[1] * dlat + k / 111.19, node[2] * dlon + k / kx, indexing="ij")
        same_tiles.append(sorted({(i, (j + 180) % 360 - 180) for i, j in terrain_base.tiles_under(la, lo)})
                          == terrain_base.tiles_spanned(node, s, width))
    check(all(same_tiles), f"tiles_spanned gives the tiles a surface reads, also over 0 and 180 degrees ({same_tiles})")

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
        under = migrate.surface_tiles(todo, new_layers, st2.base)
        node = ((24, 5560, -15640), None)
        full = set(terrain_base.tiles_spanned(node[0], st2.base))
        check(under[node] == full and len(full) > 20, f"a surface far from the old tiles lacks all it reaches ({len(full)})")
        for k in full:
            (new_layers / f"{terrain.tile_name(*k)}.sea").write_text("")
        check(migrate.surface_tiles(todo, new_layers, st2.base)[node] == set(), "  and none once they are there")
        got = migrate.run_pool("s", _surface_reads, [1, 2], 1, migrate._surface_init, str(with_base), 0)
        check(got == [], f"the processes that build surfaces can't build tiles ({got})")

        # main: the tiles under the surfaces are built first; a surface whose tile fails waits for the next run
        for k in full:
            (new_layers / f"{terrain.tile_name(*k)}.sea").unlink()
        calls = []

        def pool(label, fn, items, jobs, init, config, nice, **kw):
            calls.append((label, len(items)))
            if fn is migrate._tile:
                for k in items[1:]:
                    (new_layers / f"{terrain.tile_name(*k)}.sea").write_text("")
                return [(items[0], "no network")]
            return []

        real, migrate.run_pool = migrate.run_pool, pool
        try:
            rc = migrate.main(["--config", str(with_base), "--from-layers", old_layers.name, "--only", "surfaces"])
        finally:
            migrate.run_pool = real
        both = set().union(*under.values())
        bad = min(both)
        waiting = sum(bad in v for v in under.values())
        check(rc != 0 and calls[0] == ("tiles under the surfaces", len(both))
              and calls[1:] == ([("surfaces", 2 - waiting)] if waiting < 2 else []),
              f"surfaces: their {len(both)} missing tiles first, then those that have them all ({calls}, {waiting} waiting)")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
