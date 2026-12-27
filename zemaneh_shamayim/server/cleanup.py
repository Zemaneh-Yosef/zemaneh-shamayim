#!/usr/bin/env python3
"""Lists, and on request deletes, the terrain caches and horizons that are no longer used.

    sudo -u zmanim-sky venv/bin/python -m zemaneh_shamayim.server.cleanup             # only lists them
    sudo -u zmanim-sky venv/bin/python -m zemaneh_shamayim.server.cleanup --delete

Merged tiles (dem-layers), fine chunks (dem-fine), base-level surfaces (base-surfaces) and the map's tiles
(terrain-tiles, cesium-terrain) are each kept in a folder named after what they were made from. Changing the sources or settings starts a new folder and leaves the
old one, which can be hundreds of GB. Delete only once the new version has been checked: going back to the old
one after that means building its terrain again.

Run it with the code and config the service runs: "in use" means by them. Only folders named like a signature
are listed, and a kind whose current folder doesn't exist yet is left alone (nothing to tell it apart by: a wrong
config, or the new version not run yet).

A horizon is stored under the settings, terrain and algorithm it was made with, so a new one leaves the old. An old
one is listed only once its place has a current one: until then it is what prebuild.py knows the place by, and what a
visitor is shown meanwhile (serve.py, stale=1). Reading them all takes minutes.
"""
from __future__ import annotations

import argparse
import logging
import re
import shutil
from pathlib import Path

from zemaneh_shamayim.common import load_config
from zemaneh_shamayim.server import prebuild, serve
from zemaneh_shamayim.terrain import cesium_terrain, dem_layers, sea, terrain_base, terrain_tiles

SIGNATURE = r"[0-9a-f]{10}"


def current_folders(cfg: dict) -> list[tuple[str, Path, str, str | None]]:
    """(kind, the folder its caches are in, what a cache folder's name looks like, the name in use or None)."""
    t = cfg["terrain"]
    data = Path(cfg["data_dir"])
    layers, fine = t.get("layers") or {}, t.get("fine") or {}
    layers_sig = dem_layers.signature(layers)
    base = terrain_base.settings(t.get("base"))
    if t.get("sea_level"):
        base["sea"] = sea.SeaLevel(data / t["sea_level"]).signature
    fine_sig = dem_layers.fine_signature(fine)
    kinds = [
        ("merged tiles", Path(layers.get("dir") or data / "dem-layers"), SIGNATURE, layers_sig),
        ("fine chunks", Path(fine.get("dir") or data / "dem-fine"), SIGNATURE, fine_sig),
        ("base surfaces", data / "base-surfaces", rf"{SIGNATURE}-(?:{SIGNATURE}|srtm)",
         f"{terrain_base.signature(base)}-{layers_sig or 'srtm'}"),
    ]
    # the map's tiles are made as they are looked at, so their folder in use may not be there yet: nothing is said of them
    # then. The one of the format before is still read (terrain_tiles.py), so it isn't an old one
    made_from = f"{layers_sig or 'srtm'}-{fine_sig or 'nofine'}"
    for kind, folder, version in (("map tiles", "terrain-tiles", terrain_tiles.FORMAT_VERSION),
                                  ("3D tiles", "cesium-terrain", cesium_terrain.FORMAT_VERSION)):
        used = f"v{version}-{made_from}"
        if (data / folder / used).is_dir():
            kinds.append((kind, data / folder, rf"(?!v{version - 1}-{made_from}$)v\d+-(?:{SIGNATURE}|srtm)-(?:{SIGNATURE}|nofine)", used))
    return kinds


def unused(cfg: dict) -> tuple[list[tuple[str, Path]], list[str]]:
    """([(kind, folder) not in use], [why a kind was left alone])."""
    out, notes = [], []
    for kind, root, pattern, used in current_folders(cfg):
        if not root.is_dir():
            continue
        others = sorted(p for p in root.iterdir()
                        if p.is_dir() and not p.is_symlink() and re.fullmatch(pattern, p.name) and p.name != used)
        if not others:
            continue
        if used is None or not (root / used).is_dir():
            notes.append(f"{kind} left alone: the folder in use ({used or 'none configured'}) is not in {root}")
            continue
        out += [(kind, p) for p in others]
    return out, notes


def replaced_horizons(cfg: dict) -> tuple[list[Path], int]:
    """(the stored horizons whose place has a current one beside them, how many old ones have none yet)."""
    horizons = serve.Horizons(cfg, worker=True)
    index = prebuild.area_index(cfg)
    current: dict[str, Path | None] = {}
    out, waiting = [], 0
    for f, _, query in prebuild.cached_queries(horizons.dir, cfg, index):
        if query is None:
            waiting += 1                                   # its area is gone: nothing to tell by
            continue
        key = prebuild.query_key(query)
        if key not in current:
            current[key] = prebuild.current_horizon(horizons, index, cfg, query)
        if current[key] is None:
            waiting += 1
        elif f != current[key]:
            out.append(f)
    return out, waiting


def size(folder: Path) -> int:
    """Bytes freed by deleting the folder: a file also linked from elsewhere (README, hard links) frees none."""
    total = 0
    for f in folder.rglob("*"):
        st = f.lstat()
        if f.is_file() and st.st_nlink == 1:
            total += st.st_size
    return total


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="List (or delete) terrain caches and horizons that are no longer used.")
    ap.add_argument("--config", default=None, help="config.json (default: in the repository folder)")
    ap.add_argument("--delete", action="store_true", help="delete them (default: only list)")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    cfg = load_config(a.config)
    found, notes = unused(cfg)
    # (reading the horizons opens the terrain, which starts its folder: a second run would then take a wrong config's
    # empty folder for the one in use)
    old, waiting = ([], 0) if notes else replaced_horizons(cfg)
    if notes:
        notes.append("horizons left alone too")
    if waiting:
        notes.append(f"horizons: {waiting} old ones kept, their places have no current one yet (deploy/prebuild.sh)")
    for note in notes:
        print(note)
    total = 0
    for kind, folder in found:
        n = size(folder)
        total += n
        print(f"{'deleting' if a.delete else 'unused'}  {kind:14} {n / 1e9:8.1f} GB  {folder}", flush=True)
        if a.delete:
            shutil.rmtree(folder)
    if old:
        n = sum(f.stat().st_size for f in old)
        total += n
        print(f"{'deleting' if a.delete else 'unused'}  {'horizons':14} {n / 1e9:8.1f} GB  {len(old)} files in {old[0].parent}",
              flush=True)
        if a.delete:
            for f in old:
                f.unlink()
    if not found and not old:
        print("nothing unused to delete")
    elif a.delete:
        print(f"freed {total / 1e9:.1f} GB")
    else:
        print(f"{total / 1e9:.1f} GB; run again with --delete to remove them")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
