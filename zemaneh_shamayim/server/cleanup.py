#!/usr/bin/env python3
"""Lists, and on request deletes, the terrain caches the config no longer uses.

    sudo -u zmanim-sky venv/bin/python -m zemaneh_shamayim.server.cleanup             # only lists them
    sudo -u zmanim-sky venv/bin/python -m zemaneh_shamayim.server.cleanup --delete

Merged tiles (dem-layers), fine chunks (dem-fine) and base-level surfaces (base-surfaces) are each kept in a
folder named after what they were made from. Changing the sources or settings starts a new folder and leaves the
old one, which can be hundreds of GB. Delete only once the new version has been checked: going back to the old
one after that means building its terrain again.

Run it with the code and config the service runs: "in use" means by them. Only folders named like a signature
are listed, and a kind whose current folder doesn't exist yet is left alone (nothing to tell it apart by: a wrong
config, or the new version not run yet).
"""
from __future__ import annotations

import argparse
import re
import shutil
from pathlib import Path

from zemaneh_shamayim.common import load_config
from zemaneh_shamayim.terrain import dem_layers, sea, terrain_base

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
    return [
        ("merged tiles", Path(layers.get("dir") or data / "dem-layers"), SIGNATURE, layers_sig),
        ("fine chunks", Path(fine.get("dir") or data / "dem-fine"), SIGNATURE, dem_layers.fine_signature(fine)),
        ("base surfaces", data / "base-surfaces", rf"{SIGNATURE}-(?:{SIGNATURE}|srtm)",
         f"{terrain_base.signature(base)}-{layers_sig or 'srtm'}"),
    ]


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


def size(folder: Path) -> int:
    """Bytes freed by deleting the folder: a file also linked from elsewhere (README, hard links) frees none."""
    total = 0
    for f in folder.rglob("*"):
        st = f.lstat()
        if f.is_file() and st.st_nlink == 1:
            total += st.st_size
    return total


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="List (or delete) terrain caches the config no longer uses.")
    ap.add_argument("--config", default=None, help="config.json (default: in the repository folder)")
    ap.add_argument("--delete", action="store_true", help="delete them (default: only list)")
    a = ap.parse_args(argv)
    found, notes = unused(load_config(a.config))
    for note in notes:
        print(note)
    total = 0
    for kind, folder in found:
        n = size(folder)
        total += n
        print(f"{'deleting' if a.delete else 'unused'}  {kind:14} {n / 1e9:8.1f} GB  {folder}", flush=True)
        if a.delete:
            shutil.rmtree(folder)
    if not found:
        print("nothing unused to delete")
    elif a.delete:
        print(f"freed {total / 1e9:.1f} GB")
    else:
        print(f"{total / 1e9:.1f} GB; run again with --delete to remove them")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
