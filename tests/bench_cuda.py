"""Offline benchmark. Fail on fallback, raw angle differences or nonidentical horizon JSON."""
import argparse
import hashlib
import json
import statistics
import tempfile
import time
from pathlib import Path

from test_kernel import Hills, kernel, np, terrain, write_fine
from zemaneh_shamayim.terrain import dem_layers, sea


# Offsets evaluated by the deployed SeaLevel.at on grid 5551bd9b46.
SITES = {"jerusalem": (31.784, 35.2137, -0.2657972574234009),
         "great-neck": (40.8007, -73.7285, -0.34676530957221985)}


def production(folder, site):
    """Use only the verified myVPS snapshot. A missing chunk is not open water."""
    folder = folder.resolve()
    manifest = {}
    for line in (folder / "sha256.txt").read_text().splitlines():
        digest, name = line.split()
        path = (folder / name).resolve()
        if not path.is_relative_to(folder) or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError(f"terrain snapshot checksum mismatch: {name}")
        manifest[path] = digest

    class Fine(dem_layers.FineTiles):
        def chunk(self, key):
            stem = self.dir / self.chunk_name(key)
            file = stem.with_suffix(".npy")
            if (file if file.exists() else stem.with_suffix(".none")) not in manifest:
                raise FileNotFoundError(stem)
            return super().chunk(key)

    class Merged(terrain.Tiles):
        def tile(self, i, j):
            name = terrain.tile_name(i, j) + ".npy"
            merged = self.layered_dir / name
            if (merged if merged.exists() else folder / "tiles" / name) not in manifest:
                raise FileNotFoundError(name)
            return super().tile(i, j)

    lat, lon, offset = SITES[site]
    tiles = Merged(folder / "tiles", None, layered_dir=folder / "dem-layers/7cdde2c138")
    tiles.fine = Fine.from_dir(folder / "dem-fine/ccba8632cd", 10., .3333333333, max_in_memory=64)
    return sea.AboveSea(tiles, offset), lat, lon


def compare(tiles, lat, lon, radius, threads, repeat, km, moon=False, tracer=None, eye=terrain.EYE_M):
    original = kernel.angles
    gpu = kernel.sampler()
    if not gpu:
        raise RuntimeError("CUDA unavailable (build Rust, set ZMANIM_KERNEL=cuda and install CUDA bindings)")
    calls = []
    expected = []
    base = {}
    differences = {}

    def capture(*args, **kw):
        expected.append(len(args[4]) * len(args[5]))
        before = implementation(*args, **kw)
        digest = hashlib.sha256()
        digest.update(np.asarray(args[1:4], np.float64).tobytes())
        digest.update(np.asarray(args[4], np.float64).tobytes())
        digest.update(np.asarray(args[5], np.float64).tobytes())
        if tracer:
            key = digest.digest()
            if kernel._mode == "rust":
                base[key] = before
            elif key in base:
                for name, x, y in zip(("angle","distance","height","alternates","low"), base[key], before):
                    if isinstance(x, list) or x.shape != y.shape:
                        if isinstance(x, list) and x == y:
                            continue
                        name += " lists or shape"
                        count = 1
                    else:
                        count = int(np.count_nonzero(x.view(np.uint64) != y.view(np.uint64)))
                    if count:
                        differences[name] = differences.get(name, 0) + count
        for item in before:
            digest.update(item.tobytes() if isinstance(item, np.ndarray) else json.dumps(item).encode())
        calls.append(digest.digest())
        return before

    def run(mode, audit=False):
        nonlocal implementation
        if tracer:
            tracer.correct = mode != "native"
        if mode == "native":
            mode = "cuda"
        calls.clear()
        expected.clear()
        kernel._mode = mode
        implementation = tracer.angles if mode == "cuda" and tracer else original
        kernel.angles = capture if audit else implementation
        differences.clear()
        start_calls, samples = gpu.calls, gpu.samples
        uploads, transferred, hits = gpu.uploads, gpu.upload_bytes, gpu.reuses
        gpu.max_observers = gpu.max_profile_observers = 0
        start = time.perf_counter()
        ans = terrain.horizon_set(tiles, lat, lon, radius_km=radius, max_km=km,
                                  threads=threads, max_candidates=1200, moon=moon, eye=eye)
        elapsed = time.perf_counter() - start
        if mode == "cuda" and (not kernel.sampler() or gpu.calls == start_calls or
                               (audit and gpu.samples - samples != sum(expected))):
            raise AssertionError(f"CUDA samples {gpu.samples-samples}, expected {sum(expected)}")
        if mode == "cuda" and ans.get("candidates", 1) >= 16:
            if gpu.max_profile_observers <= 1 or gpu.reuses == hits:
                raise AssertionError("batched tile reuse did not run")
            if audit:
                print(f"{gpu.calls-start_calls} launches, up to {gpu.max_observers} observers per launch "
                      f"({gpu.max_profile_observers} for full profiles), "
                      f"tile uploads {gpu.uploads-uploads} ({(gpu.upload_bytes-transferred)/2**20:.2f} MiB), "
                      f"{gpu.reuses-hits} tile reuses", flush=True)
        if mode == "rust" and gpu.calls != start_calls:
            raise AssertionError("GPU ran in Rust baseline")
        payload = json.dumps(ans, separators=(",", ":")).encode()
        return elapsed, payload, sorted(calls), gpu.samples - samples, ans.get("candidates", 1)

    previous = kernel._mode
    implementation = original
    try:
        _, reference, raw, _, spots = run("rust", True)
        if tracer:
            _, native, raw_gpu, _, _ = run("native", True)
            print("GPU alone: identical JSON", reference == native, "identical raw", raw == raw_gpu,
                  "differences", differences, flush=True)
            tracer.correct = True
            tracer.rays = tracer.retraced = 0
        _, result, actual, samples, _ = run("cuda", True)
        if tracer:
            print("Rust retraced", tracer.retraced, "of", tracer.rays, "rays", flush=True)
            print("CUDA launches so far, shared/global:", tracer.shared_launches, tracer.global_launches)
        if reference != result or raw != actual:
            print("remaining differences", differences)
            raise AssertionError(f"JSON equal: {reference == result}, raw results equal: {raw == actual}")
        print(f"{spots} spots, {threads} threads, {len(raw)} batches, {samples:,} CUDA samples,"
              f" identical raw results and JSON sha256={hashlib.sha256(result).hexdigest()}", flush=True)
        base.clear()
        times = {"rust": [], "native": [], "cuda": []} if tracer else {"rust": [], "cuda": []}
        for i in range(repeat):
            order = list(times)
            if tracer:
                order = order[i%3:] + order[:i%3]
            elif i % 2:
                order.reverse()
            for mode in order:
                seconds, payload, _, count, _ = run(mode)
                if payload != (native if mode == "native" else reference) or (mode != "rust" and count != samples):
                    raise AssertionError(f"{mode}: different result or CUDA sample count")
                times[mode].append(seconds)
        for mode, values in times.items():
            print(mode, [round(v, 5) for v in values], "median", round(statistics.median(values), 5), flush=True)
    finally:
        kernel.angles, kernel._mode = original, previous


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--radius", type=float, nargs="+", default=[0., .5])
    sources = ap.add_mutually_exclusive_group()
    sources.add_argument("--production", type=Path, help="offline myVPS snapshot with sha256.txt")
    ap.add_argument("--site", choices=SITES, default="jerusalem")
    sources.add_argument("--skadi", type=float, nargs=2, metavar=("LAT", "LON"),
                    help="download real elevation tiles to a temporary folder instead of synthetic hills")
    ap.add_argument("--threads", type=int, default=5)
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--km", type=float, default=150)
    ap.add_argument("--moon", action="store_true")
    ap.add_argument("--trace", action="store_true", help="experimental full CUDA trace and Rust winner resampling")
    ap.add_argument("--global-workspace", action="store_true",
                    help="force long-ray scratch storage even when a ray fits in shared memory")
    args = ap.parse_args()
    if args.global_workspace and not args.trace:
        ap.error("--global-workspace requires --trace")
    if not kernel.sampler():
        ap.error("CUDA unavailable. Check the Rust build and optional dependencies.")
    print(kernel.sampler().name, flush=True)
    tracer = None
    if args.trace:
        from cuda_trace import Tracer
        tracer = Tracer(kernel.sampler())
        if args.global_workspace:
            tracer.shared_bytes = 0
        kernel.sampler().trace_batch = tracer.batch
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        lat, lon = args.skadi or (31.75, 35.22)
        if args.production:
            tiles, lat, lon = production(args.production, args.site)
            print(args.site, "samples per ray", len(terrain.steps_for(tiles, 1., args.km)), flush=True)
        elif args.skadi:
            tiles = terrain.Tiles(root / "tiles")
        else:
            tiles = Hills(root / "tiles", 36, np.int16)
            tiles.fine = write_fine(root, lat, lon)
        for radius in args.radius:
            compare(tiles, lat, lon, radius, args.threads, args.repeat, args.km, args.moon, tracer,
                    1.7 if args.production else terrain.EYE_M)
