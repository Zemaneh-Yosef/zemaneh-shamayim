"""Compare a candidate kernel folder against the installed Rust library on read-only terrain."""
import argparse
import hashlib
import importlib.util
import json
import statistics
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from zemaneh_shamayim.terrain import dem_layers, kernel, sea, terrain


def load_candidate(folder):
    spec = importlib.util.spec_from_file_location("candidate_kernel", folder / "kernel.py")
    candidate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(candidate)
    candidate._mode = "rust"
    if not candidate.available():
        raise RuntimeError(f"missing release build in {folder}")
    return candidate


def compare(tiles, lat, lon, radius, cases, repeat):
    def run(module, threads, audit):
        if threads == "auto":
            threads = module.offline_threads()
            print("offline threads", threads, flush=True)
        raw = []
        original = module.angles

        def capture(*args, **kwargs):
            result = original(*args, **kwargs)
            if result is None:
                raise AssertionError("unexpected NumPy fallback")
            digest = hashlib.sha256()
            for item in (np.asarray(args[1:4]), *args[4:6], *result):
                digest.update(item.tobytes() if isinstance(item, np.ndarray) else json.dumps(item).encode())
            raw.append(digest.digest())
            return result

        terrain.kernel = module
        if audit:
            module.angles = capture
        try:
            start = time.perf_counter()
            out = terrain.horizon_set(tiles, lat, lon, eye=1.7, radius_km=radius, max_km=150,
                                      threads=threads, max_candidates=1200)
            elapsed = time.perf_counter() - start
        finally:
            module.angles = original
            terrain.kernel = kernel
        payload = json.dumps(out, separators=(",", ":")).encode()
        return elapsed, sorted(raw), payload, out.get("candidates", 1)

    reference = None
    timings = {name: [] for name in cases}
    for name, (module, threads) in cases.items():
        seconds, raw, data, spots = run(module, threads, True)
        if not raw:
            raise AssertionError("no Rust calls")
        if reference is None:
            reference = raw, data
        if reference != (raw, data):
            raise AssertionError(f"{name}: raw equal {reference[0] == raw}, JSON equal {reference[1] == data}")
        print(lat, spots, name, "audit", round(seconds, 3), len(raw), hashlib.sha256(data).hexdigest(), flush=True)
    for i in range(repeat):
        order = list(cases)
        for name in order[i % len(order):] + order[:i % len(order)]:
            seconds, _, data, _ = run(*cases[name], False)
            if data != reference[1]:
                raise AssertionError(f"{name} changed JSON")
            timings[name].append(round(seconds, 4))
            print(name, round(seconds, 4), flush=True)
    for name, values in timings.items():
        if values:
            print(name, values, "median", statistics.median(values), flush=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data", type=Path, default=Path("/var/lib/zmanim-sky"))
    ap.add_argument("--candidate", type=Path, action="append", required=True)
    ap.add_argument("--radius", type=float, nargs="+", default=[.5])
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--site", choices=["jerusalem", "great-neck"], default="jerusalem")
    ap.add_argument("--six", action="store_true")
    ap.add_argument("--adaptive", action="store_true")
    args = ap.parse_args()
    if not kernel.available():
        ap.error("build the baseline Rust library first")
    kernel._mode = "rust"
    cases = {"baseline": (kernel, 5)}
    for folder in args.candidate:
        module = load_candidate(folder)
        cases[folder.name] = module, 5
        if args.six:
            cases[folder.name + "-6"] = module, 6
        if args.adaptive:
            cases[folder.name + "-auto"] = module, "auto"
    root = args.data
    tiles = terrain.Tiles(root/"tiles", None, layered_dir=root/"dem-layers/7cdde2c138")
    tiles.fine = dem_layers.FineTiles.from_dir(root/"dem-fine/ccba8632cd", 10., .3333333333, max_in_memory=64)
    tiles.sea = sea.SeaLevel(root/"sea-level.tif")
    lat, lon = (31.784, 35.2137) if args.site == "jerusalem" else (40.8007, -73.7285)
    for radius in args.radius:
        compare(tiles, lat, lon, radius, cases, args.repeat)


if __name__ == "__main__":
    main()
