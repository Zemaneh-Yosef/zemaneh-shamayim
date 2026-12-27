#!/usr/bin/env python3
"""Builds, in parallel, the terrain the config now needs from what the old cache folders held.

    sudo -u zmanim-sky nohup venv/bin/python -m zemaneh_shamayim.terrain.migrate > migrate.log 2>&1 &
    venv/bin/python -m zemaneh_shamayim.terrain.migrate --dry-run         # only counts what it would do

Changing the terrain sources (their list, paths or vertical datums) or the base level's settings starts new cache
folders (dem-layers/<signature>, dem-fine/<signature>, base-surfaces/<signature>-<signature>): everything is built
again, by the horizons that need it, one tile after another. This builds the same set up front, from the names in
the old folders (the places visitors have used), several at a time and at low priority, so the API stays quick:

  1. markers: a tile that is open sea or has no land in any source (.sea, .plain) and a fine chunk with no data
     (.none) don't depend on the heights. A few of each are built the normal way and, if they come out the same,
     the others are hard-linked from the old folder instead of being built (--no-link: build them all);
  2. the merged 1" tiles, then 3. the fine chunks, each by `--jobs` processes (default one per usable core);
  4. the base-level surfaces (terrain_base.py), which read the tiles. A surface reaches ~265 km from its place, past
     the tiles the old folder held, so the tiles it lacks are built first, as in step 2; the processes that build
     surfaces only read tiles. A surface with a tile that couldn't be built is left for the next run.

Memory: before each batch the number of processes is cut to what the free memory holds (fit_jobs), and halved when
one is killed. That is an estimate. For a hard limit on this run, start it in a systemd unit of its own
(MemorySwapMax=0: killed at the limit instead of filling the swap; OOMPolicy=continue: one killed process does not
stop the unit). It limits only the migration: leave room for the API and the rest, and give --jobs to fit inside it,
since fit_jobs reads the whole machine's free memory (7G and 3 jobs: 18 GB, the API at about 9 GB):

    sudo systemd-run --unit=zmanim-migrate -p User=zmanim-sky -p MemoryMax=7G -p MemorySwapMax=0 \\
        -p OOMPolicy=continue -p Nice=10 -p WorkingDirectory=$PWD \\
        $PWD/venv/bin/python -m zemaneh_shamayim.terrain.migrate --jobs 3
    journalctl -fu zmanim-migrate                                         # its log

Only what the new folders lack is built, so a run can be stopped (Ctrl-C) and started again; it is safe beside the
running API (files are written whole, and a tile is built by one process at a time). A tile or chunk that can't be
built is listed at the end and tried again by the next run. The old folders are not touched: delete them
(server/cleanup.py) once this has finished and the new version is checked.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import logging
import multiprocessing
import os
import re
import time
from pathlib import Path

from zemaneh_shamayim.common import Progress, fmt_duration, load_config, usable_cores
from zemaneh_shamayim.terrain import dem_layers, terrain, terrain_base

log = logging.getLogger("migrate")

RECYCLE = 25                 # items a worker process does before a new one takes its place (--recycle)
# Memory one process may need, MB (choices, above the peaks measured: 0.8 GB for a merged tile, 0.6 GB for a surface). A
# tile may also fill GDAL's block cache (up to 512 MB, dem_layers.Builder); fine chunks are taken to need as much.
TILE_MB, SURFACE_MB = 1500, 900
RESERVE_MB = 3000            # left free for the API and the rest of the machine (a choice)
SAMPLES = 4                  # markers of each kind built the normal way before the rest are linked
TILE = re.compile(r"([NS])(\d{2})([EW])(\d{3})\.(npy|plain|sea)$")
CHUNK = re.compile(r"([ns])(\d{4})([ew])(\d{4})\.(npy|none)$")
SURFACE = re.compile(r"(-?\d+)_(-?\d+)_(-?\d+)_w([0-9.e+-]+)\.npz$")


def tile_key(m: re.Match) -> tuple[int, int]:
    return (int(m[2]) * (1 if m[1] == "N" else -1), int(m[4]) * (1 if m[3] == "E" else -1))


def chunk_key(m: re.Match) -> tuple[int, int]:
    return (int(m[2]) * (1 if m[1] == "n" else -1), int(m[4]) * (1 if m[3] == "e" else -1))


def listing(folder: Path, pattern: re.Pattern, key) -> dict[tuple, set[str]]:
    """{key: the suffixes it has} for the files of the folder named like `pattern`."""
    out: dict[tuple, set[str]] = {}
    if folder.is_dir():
        for p in folder.iterdir():
            m = pattern.fullmatch(p.name)
            if m:
                out.setdefault(key(m), set()).add(m[5])
    return out


def pick_old(root: Path, current: str | None, given: str | None, pattern: str) -> Path | None:
    """The old folder to read: the one named, else the other signature folder with the most files."""
    if given:
        return root / given
    others = [p for p in root.iterdir() if p.is_dir() and p.name != current and re.fullmatch(pattern, p.name)] \
        if root.is_dir() else []
    return max(others, key=lambda p: sum(1 for _ in p.iterdir()), default=None)


def link_markers(old: Path, new: Path, markers: dict[tuple, str], names, verify, label: str):
    """Hard-links the markers of `markers` ({key: suffix}) from the old folder into the new one, if a few built the
    normal way (verify(key) -> the suffix the new build ended with, or None) come out as the same marker.
    Returns (how many linked, notes, the keys not linked that still need building). Nothing is linked for a suffix
    whose samples differ."""
    linked, notes, build = 0, [], []
    for suffix in sorted(set(markers.values())):
        keys = sorted(k for k, s in markers.items() if s == suffix)
        step = max(1, len(keys) // SAMPLES)
        samples = keys[::step][:SAMPLES]
        got = [verify(k) for k in samples]
        if any(g != suffix for g in got):
            notes.append(f"{label} .{suffix}: {sum(g != suffix for g in got)} of {len(samples)} built differently "
                         f"({got}): all {len(keys)} are built instead of linked")
            build += [k for k in keys if k not in samples]
            continue
        for k in keys:
            if k in samples:
                continue
            src, dst = old / f"{names(k)}.{suffix}", new / f"{names(k)}.{suffix}"
            if dst.exists() or any(dst.with_suffix(f".{x}").exists() for x in ("npy", "plain", "sea", "none")):
                continue
            try:
                os.link(src, dst)
            except OSError:                               # another file system: a marker is empty, copy it
                dst.write_bytes(src.read_bytes())
            linked += 1
        log.info("%s .%s: %d built the same way, %d linked", label, suffix, len(samples), len(keys) - len(samples))
    return linked, notes, build


OOM_ADJ = 500                # added to the migration's score when the machine runs out of memory (-1000..1000)


def prefer_to_be_killed(adj: int = OOM_ADJ) -> bool:
    """Makes this process (and the workers it starts) the kernel's first choice when memory runs out, so that
    the API, which the visitors use, isn't killed instead (it was, once: it is the largest process). Raising the
    score needs no privilege. True if it was set; False where there is no /proc (not Linux)."""
    try:
        with open("/proc/self/oom_score_adj", "w") as f:
            f.write(str(adj))
        return True
    except OSError:
        return False


# ─── The workers ──────────────────────────────────────────────────────────────

_W: dict = {}


def _terrain_init(config: str | None, nice: int) -> None:
    from zemaneh_shamayim.terrain.server_terrain import ServerTerrain  # noqa: PLC0415
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s [migrate worker %(process)d] %(message)s")
    if nice and hasattr(os, "nice"):
        os.nice(nice)
    prefer_to_be_killed()
    _W["st"] = ServerTerrain(load_config(config))


def _surface_init(config: str | None, nice: int) -> None:
    if nice and hasattr(os, "nice"):
        os.nice(nice)
    prefer_to_be_killed()
    terrain_base._build_init(config)
    terrain_base._BUILD["h"].tiles.builder = None         # reads only: the tiles are there (surface_tiles)


def _tile(key: tuple[int, int]) -> str | None:
    """Builds one merged tile; None if it is there afterwards, else why not."""
    b = _W["st"].tiles.builder
    try:
        b.build(*key)
    except Exception as e:                                # noqa: BLE001  (every failure is listed, not fatal)
        return f"{type(e).__name__}: {e}"
    f = b.path(*key)
    return None if any(f.with_suffix(x).exists() for x in (".npy", ".plain", ".sea")) else "no result file"


def _chunk(key: tuple[int, int]) -> str | None:
    fine = _W["st"].tiles.fine
    try:
        fine._load_or_build(key)
    except Exception as e:                                # noqa: BLE001
        return f"{type(e).__name__}: {e}"
    f = fine.dir / f"{fine.chunk_name(key)}.npy"
    return None if f.exists() or f.with_suffix(".none").exists() else "not built (failed; retried after an hour)"


def _surface(item) -> str | None:
    anchor, width, seconds, error = terrain_base._build_one(item)
    return error


def available_mb() -> int | None:
    """The machine's memory free for new work (MemAvailable); None where that can't be read (not Linux)."""
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except OSError:
        pass
    return None


def fit_jobs(jobs: int, each_mb: int) -> int:
    """`jobs`, or fewer if the free memory less RESERVE_MB doesn't hold that many processes of each_mb (at least 1)."""
    free = available_mb()
    return jobs if free is None or not each_mb else max(1, min(jobs, (free - RESERVE_MB) // each_mb))


def run_pool(label: str, fn, items: list, jobs: int, init, config: str | None, nice: int,
             every_s: float = 30.0, restarts: int = 5, recycle: int | None = None, each_mb: int = 0) -> list[tuple]:
    """fn(item) for every item, `jobs` processes at once, with progress lines; [(item, error)] of those that failed.
    With `recycle`, the items go in batches of jobs x recycle, each with a new pool, so the memory long-lived
    workers gather (open files, GDAL's caches, fragmentation) is given back. (Not ProcessPoolExecutor's
    max_tasks_per_child: on the server every worker ended after its last item and none took its place.)
    A process that dies (killed, out of memory) takes the pool with it: the items not finished go round again in a
    new pool of half as many processes; after `restarts` such deaths, what is left fails. each_mb: the memory one
    process may need; every pool has no more processes than the free memory holds (fit_jobs)."""
    if not items:
        return []
    failed: list[tuple] = []
    finished: set = set()
    progress = Progress(label, len(items), every_s)
    methods = multiprocessing.get_all_start_methods()
    ctx = multiprocessing.get_context("forkserver" if "forkserver" in methods else "spawn")
    deaths = said = 0
    while len(finished) < len(items) and deaths <= restarts:
        todo = [it for it in items if it not in finished]
        now = fit_jobs(max(1, jobs), each_mb)
        if now < jobs and now != said:
            log.info("%s: %d at a time instead of %d, for the memory free now", label, now, jobs)
        said = now
        if recycle:
            todo = todo[:now * recycle]
        pool = concurrent.futures.ProcessPoolExecutor(min(now, len(todo)), mp_context=ctx,
                                                      initializer=init, initargs=(config, nice))
        broken = clean = False
        try:
            futures = {}
            try:
                for it in todo:
                    futures[pool.submit(fn, it)] = it
            except concurrent.futures.process.BrokenProcessPool:      # one died while the items were handed out
                broken = True
            pending = set(futures)
            while pending:                            # once more when broken: what is finished isn't done again
                done, pending = concurrent.futures.wait(pending, timeout=min(every_s, 5.0),
                                                        return_when=concurrent.futures.FIRST_COMPLETED)
                for f in done:
                    try:
                        error = f.result()
                    except concurrent.futures.process.BrokenProcessPool:
                        broken = True
                        continue
                    finished.add(futures[f])
                    if error:
                        failed.append((futures[f], error))
                progress.step(len(finished), f"; {len(failed)} failed" if failed else "")
                if broken:
                    break
            clean = True
        finally:                                          # an interrupt doesn't wait for the builds under way
            pool.shutdown(wait=clean and not broken, cancel_futures=True)
        if broken:
            deaths += 1
            jobs = max(1, now // 2)
            log.warning("a worker process died (out of memory?): %d items go on, %d at a time",
                        len(items) - len(finished), jobs)
    failed += [(it, "the worker process died") for it in items if it not in finished]
    progress.step(len(items))
    return failed


# ─── Main ─────────────────────────────────────────────────────────────────────

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=None, help="config.json (default: in the repository folder)")
    ap.add_argument("--jobs", type=int, default=None, help="processes at once (default: one per usable core)")
    ap.add_argument("--recycle", type=int, default=RECYCLE,
                    help="replace each worker process after this many tiles / chunks / surfaces, to give back the "
                         "memory it has gathered (0: never)")
    ap.add_argument("--nice", type=int, default=10, help="lower priority for the workers, so the API stays quick (0: none)")
    ap.add_argument("--dry-run", action="store_true", help="only count what would be done")
    ap.add_argument("--no-link", action="store_true", help="build the markers too, rather than link them")
    ap.add_argument("--only", choices=("tiles", "fine", "surfaces"), nargs="+",
                    help="only these (default: all three, in this order)")
    ap.add_argument("--from-layers", help="the old dem-layers folder's name (default: the other one with most files)")
    ap.add_argument("--from-fine", help="the old dem-fine folder's name (default: the other one with most files)")
    ap.add_argument("--from-base", help="the old base-surfaces folder's name (default: the one for the old layers)")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    do = set(a.only or ("tiles", "fine", "surfaces"))
    if prefer_to_be_killed():
        log.info("out of memory: this run's processes are killed before the API (oom_score_adj %d)", OOM_ADJ)

    cfg = load_config(a.config)
    t, data = cfg["terrain"], Path(cfg["data_dir"])
    jobs = a.jobs or usable_cores()
    new_layers, new_fine = dem_layers.layers_dir(cfg), None
    fine_cfg = t.get("fine") or {}
    if dem_layers.fine_signature(fine_cfg):
        new_fine = Path(fine_cfg.get("dir") or data / "dem-fine") / dem_layers.fine_signature(fine_cfg)
    old_layers = new_layers and pick_old(new_layers.parent, new_layers.name, a.from_layers, r"[0-9a-f]{10}")
    old_fine = new_fine and pick_old(new_fine.parent, new_fine.name, a.from_fine, r"[0-9a-f]{10}")
    log.info("merged tiles: %s -> %s", old_layers.name if old_layers else "(no old folder)", new_layers and new_layers.name)
    log.info("fine chunks:  %s -> %s", old_fine.name if old_fine else "(no old folder)", new_fine and new_fine.name)

    tiles_todo: list[tuple[int, int]] = []
    chunks_todo: list[tuple[int, int]] = []
    tile_markers: dict[tuple, str] = {}
    chunk_markers: dict[tuple, str] = {}
    if old_layers and new_layers and "tiles" in do:
        old, new = listing(old_layers, TILE, tile_key), listing(new_layers, TILE, tile_key)
        for k, sfx in sorted(old.items()):
            if k not in new:
                if "npy" in sfx:
                    tiles_todo.append(k)
                else:
                    tile_markers[k] = sorted(sfx)[0]
    if old_fine and new_fine and "fine" in do:
        old, new = listing(old_fine, CHUNK, chunk_key), listing(new_fine, CHUNK, chunk_key)
        for k, sfx in sorted(old.items()):
            if k not in new:
                if "npy" in sfx:
                    chunks_todo.append(k)
                else:
                    chunk_markers[k] = "none"
    log.info("to do: %d tiles (+%d markers), %d fine chunks (+%d markers)", len(tiles_todo), len(tile_markers),
             len(chunks_todo), len(chunk_markers))
    if a.dry_run:
        return 0

    t0, failed = time.monotonic(), []
    if tile_markers or chunk_markers:
        if a.no_link:
            tiles_todo += list(tile_markers)
            chunks_todo += list(chunk_markers)
        else:
            from zemaneh_shamayim.terrain.server_terrain import ServerTerrain  # noqa: PLC0415
            st = ServerTerrain(cfg)
            if (tile_markers and st.tiles.builder is None) or (chunk_markers and st.tiles.fine.builder is None):
                raise SystemExit("terrain.layers / terrain.fine auto_build is off (or rasterio is missing): "
                                 "nothing can be built here")

            def tile_result(k):
                st.tiles.builder.build(*k)
                f = st.tiles.builder.path(*k)
                return next((x for x in ("plain", "sea") if f.with_suffix(f".{x}").exists()), None)

            def chunk_result(k):
                st.tiles.fine._load_or_build(k)
                return "none" if (st.tiles.fine.dir / f"{st.tiles.fine.chunk_name(k)}.none").exists() else None

            for markers, old, new, names, verify, label in (
                    (tile_markers, old_layers, new_layers, lambda k: terrain.tile_name(*k), tile_result, "tile"),
                    (chunk_markers, old_fine, new_fine, lambda k: st.tiles.fine.chunk_name(k), chunk_result, "fine chunk")):
                if not markers:
                    continue
                _, notes, build = link_markers(old, new, markers, names, verify, label)
                for note in notes:
                    log.warning("%s", note)
                (tiles_todo if label == "tile" else chunks_todo).extend(build)

    if "tiles" in do and tiles_todo:
        log.info("merged tiles: %d, %d at a time", len(tiles_todo), jobs)
        failed += [("tile", k, e) for k, e in run_pool("tiles", _tile, tiles_todo, jobs, _terrain_init, a.config, a.nice,
                                                              recycle=a.recycle, each_mb=TILE_MB)]
    if "fine" in do and chunks_todo:
        log.info("fine chunks: %d, %d at a time", len(chunks_todo), jobs)
        failed += [("fine chunk", k, e) for k, e in run_pool("fine chunks", _chunk, chunks_todo, jobs, _terrain_init,
                                                              a.config, a.nice, recycle=a.recycle, each_mb=TILE_MB)]
    if "surfaces" in do:
        surfaces = surface_todo(cfg, data, new_layers, a.from_base, old_layers)
        if surfaces and new_layers and (t.get("layers") or {}).get("auto_build"):
            under = surface_tiles(surfaces, new_layers, terrain_base.settings(t.get("base")))
            lacking = sorted(set().union(*under.values()))
            if lacking:
                log.info("merged tiles under the surfaces: %d, %d at a time", len(lacking), jobs)
                failed += [("tile", k, e) for k, e in run_pool("tiles under the surfaces", _tile, lacking, jobs,
                                                               _terrain_init, a.config, a.nice, recycle=a.recycle,
                                                               each_mb=TILE_MB)]
                there = {k for k in lacking if has_tile(new_layers, k)}
                for item, need in under.items():
                    if need - there:
                        names = ", ".join(terrain.tile_name(*k) for k in sorted(need - there))
                        failed.append(("surface", item, f"left for the next run: no merged tile {names}"))
                surfaces = [item for item in surfaces if not under[item] - there]
        if surfaces:
            log.info("base surfaces: %d, %d at a time", len(surfaces), jobs)
            failed += [("surface", k, e) for k, e in run_pool("surfaces", _surface, surfaces, jobs, _surface_init,
                                                              a.config, a.nice, recycle=a.recycle, each_mb=SURFACE_MB)]
    for kind, k, e in failed[:50]:
        log.warning("failed: %s %s: %s", kind, k, e)
    if failed:
        log.info("=== %d failed (listed above, first 50) in %s: run this again to retry them", len(failed),
                 fmt_duration(time.monotonic() - t0))
        return 1
    log.info("=== done in %s", fmt_duration(time.monotonic() - t0))
    return 0


def has_tile(layers: Path, key: tuple[int, int]) -> bool:
    f = layers / terrain.tile_name(*key)
    return any(f.with_suffix(x).exists() for x in (".npy", ".plain", ".sea"))


def surface_tiles(surfaces: list, layers: Path, s: dict) -> dict:
    """{(node, width): the merged tiles under that surface that are not built yet}."""
    lacks: dict[tuple[int, int], bool] = {}
    out = {}
    for anchor, width in surfaces:
        keys = terrain_base.tiles_spanned(anchor, s, width)
        for k in keys:
            if k not in lacks:
                lacks[k] = not has_tile(layers, k)
        out[(anchor, width)] = {k for k in keys if lacks[k]}
    return out


def surface_todo(cfg: dict, data: Path, new_layers: Path | None, given: str | None, old_layers: Path | None) -> list:
    """The (lattice node, width) pairs of the old base-surface folder that the new one lacks."""
    from zemaneh_shamayim.terrain.server_terrain import ServerTerrain  # noqa: PLC0415
    st = ServerTerrain(cfg, builds=False)
    s = st.base
    if not s.get("enabled", True):
        return []
    store = data / "base-surfaces"
    new = store / f"{terrain_base.signature(s)}-{st.dem or 'srtm'}"
    if given:
        old = store / given
    else:
        key = old_layers.name if old_layers else None
        olds = [p for p in store.iterdir() if p.is_dir() and p != new and key and p.name.endswith(f"-{key}")] \
            if store.is_dir() else []
        old = max(olds, key=lambda p: sum(1 for _ in p.iterdir()), default=None)
    if old is None or not old.is_dir():
        log.info("base surfaces: no old folder to take the list from")
        return []
    log.info("base surfaces: %s -> %s", old.name, new.name)
    out = []
    for p in sorted(old.iterdir()):
        m = SURFACE.fullmatch(p.name)
        if not m or (new / p.name).exists():
            continue
        width = float(m[4])
        out.append(((int(m[1]), int(m[2]), int(m[3])), None if width == float(f"{float(s['width_km']):g}") else width))
    return out


if __name__ == "__main__":
    raise SystemExit(main())
