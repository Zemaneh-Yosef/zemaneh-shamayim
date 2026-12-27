"""server/cleanup.py: only cache folders the config no longer uses, and horizons their place has a current one of, are
listed, and deleted only with --delete.

    python3 tests/test_cleanup.py
"""
from __future__ import annotations

import gzip
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from zemaneh_shamayim.areas import areas  # noqa: E402
from zemaneh_shamayim.server import cleanup, serve  # noqa: E402
from zemaneh_shamayim.terrain import terrain  # noqa: E402


def main() -> int:
    ok = True

    def check(cond, msg):
        nonlocal ok
        print(("PASS " if cond else "FAIL ") + msg)
        ok &= bool(cond)

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        source = {"name": "s", "vertical_crs": "EPSG:3855", "paths": ["a.tif"]}
        path = tmp / "config.json"
        path.write_text(json.dumps({"data_dir": str(tmp), "terrain": {"layers": {"sources": [source]},
                                                                       "fine": {"sources": [source]}}}))
        cfg = cleanup.load_config(str(path))
        kinds = {kind: (root, used) for kind, root, _, used in cleanup.current_folders(cfg)}

        def make(root, name):
            (root / name).mkdir(parents=True)
            (root / name / "x.npy").write_bytes(b"1234")
            return root / name

        old = [make(root, "0" * 10 if kind != "base surfaces" else "0" * 10 + "-srtm")
               for kind, (root, _) in kinds.items()]
        other = make(kinds["merged tiles"][0], "my-own-folder")

        found, notes = cleanup.unused(cfg)
        check(not found and len(notes) == 3, "the folders in use don't exist yet: nothing is offered")
        cleanup.main(["--config", str(path), "--delete"])
        check(all(p.exists() for p in old), "  and nothing is deleted")
        check(not any((root / used).exists() for root, used in kinds.values()), "  nor are the folders in use begun by looking")

        kept = [make(root, used) for root, used in kinds.values()]
        found, _ = cleanup.unused(cfg)
        check(sorted(p for _, p in found) == sorted(old), "the old folders are found")
        cleanup.main(["--config", str(path)])
        check(all(p.exists() for p in old), "without --delete they stay")
        cleanup.main(["--config", str(path), "--delete"])
        check(not any(p.exists() for p in old), "with --delete they are gone")
        check(all(p.exists() for p in kept) and other.exists(), "the folders in use and other folders stay")

        made_from = f"{kinds['merged tiles'][1]}-{kinds['fine chunks'][1]}"
        maps, scenes = tmp / "terrain-tiles", tmp / "cesium-terrain"
        gone = [make(maps, "v2-" + "0" * 10 + "-nofine"), make(maps, "v1-srtm-" + "0" * 10)]
        check(cleanup.unused(cfg) == ([], []), "map tiles, their folder in use not there yet: left alone, and nothing else held up")
        stay = [make(maps, f"v2-{made_from}"), make(maps, f"v1-{made_from}"), make(scenes, f"v1-{made_from}")]
        gone.append(make(scenes, "v1-" + "0" * 10 + "-" + "1" * 10))
        cleanup.main(["--config", str(path), "--delete"])
        check(not any(p.exists() for p in gone) and all(p.exists() for p in stay),
              "old map and 3D tiles go; those in use stay, with the format before, still read")

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        path = tmp / "config.json"
        path.write_text(json.dumps({"data_dir": str(tmp), "terrain": {"tiles_dir": str(tmp / "tiles"), "tiles_url": ""}}))
        cfg = cleanup.load_config(str(path))
        ring = lambda s, w, n, e: [[[w, s, e, s, e, n, w, n, w, s]]]  # noqa: E731
        areas.write_areas(serve.areas_path(cfg), [
            {"id": name, "name": name, "kind": "x", "level": 2, "source": "test", "country": "ISR", "bbox": box,
             "radiusKm": 1.5, "polygons": ring(*box)}
            for name, box in (("done", [32.0, 35.0, 32.02, 35.02]), ("waiting", [32.1, 35.0, 32.12, 35.02]))],
            {"built": "test"})
        hz = serve.Horizons(cfg, worker=True)
        index = areas.AreaIndex(serve.areas_path(cfg))
        index.refresh()

        def store(q, algo):
            """A horizon file as the server writes it (its params and terrain last), of that algorithm."""
            q, cap = {k: [str(v)] for k, v in q.items()}, None
            if "area" in q:
                q, _, cap = serve.resolve_area(index, cfg, q)
            p = hz.params(q, cap)
            k = serve.key_params_of(p, algo)
            end = {"lat": k["lat"], "lon": k["lon"], "radiusKm": 0.0, "bbox": k["bbox"], "gridM": k["grid_m"] or 100.0,
                   "eyeM": k["eye"], "heightM": k["height"], "minKm": k["min_km"], "maxKm": k["max_km"]}
            if "area_id" in k:
                end["areaId"] = k["area_id"]
            f = hz._file(p, None, None, algo)
            f.write_bytes(gzip.compress(json.dumps({"mode": "vantage", "points": [{"lat": 1}], "params": end,
                                                    "terrain": {"algo": algo}}, separators=(",", ":")).encode()))
            return f

        now, before = terrain.ALGO_VERSION, serve.OLDEST_STAND_IN_ALGO
        done, waiting = {"lat": 32.01, "lon": 35.01, "area": "auto"}, {"lat": 32.11, "lon": 35.01, "area": "auto"}
        point = {"lat": 31.5, "lon": 35.5}
        replaced = [store(done, before), store(point, before)]
        kept = [store(done, now), store(point, now), store(waiting, before), store({"lat": 31.6, "lon": 35.5}, before)]
        broken = hz.dir / "broken.json.gz"
        broken.write_bytes(b"not gzip")
        found, left = cleanup.replaced_horizons(cfg)
        check(sorted(found) == sorted(replaced) and left == 2, "old horizons whose place has a current one, areas and points")
        cleanup.main(["--config", str(path)])
        check(all(f.exists() for f in replaced), "without --delete they stay")
        cleanup.main(["--config", str(path), "--delete"])
        check(not any(f.exists() for f in replaced), "with --delete they are gone")
        check(all(f.exists() for f in kept) and broken.exists(), "the current ones, and old ones still waiting for theirs, stay")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
