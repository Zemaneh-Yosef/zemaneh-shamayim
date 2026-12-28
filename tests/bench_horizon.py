"""Offline wall time and exact output digest. Run from the repository root."""
import argparse
import hashlib
import json
import statistics
import tempfile
import time
from pathlib import Path

from test_kernel import Hills, kernel, np, terrain, write_fine


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--radius", type=float, default=0.5)
    ap.add_argument("--km", type=float, default=150)
    ap.add_argument("--moon-pair", action="store_true", help="also compare full lunar rebuild with solar reuse")
    args = ap.parse_args()
    if args.repeat < 1:
        ap.error("--repeat must be positive")
    if not kernel.available():
        ap.error("build the release kernel first")
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        tiles = Hills(root / "tiles", 36, np.int16)
        tiles.fine = write_fine(root, 31.75, 35.22)
        times, hashes = [], set()
        for i in range(args.repeat + 1):
            start = time.perf_counter()
            answer = terrain.horizon_set(tiles, 31.75, 35.22, radius_km=args.radius, max_km=args.km,
                                         threads=args.threads, max_candidates=1200)
            elapsed = time.perf_counter() - start
            if i:
                times.append(elapsed)
            hashes.add(hashlib.sha256(json.dumps(answer).encode()).hexdigest())
            print(i, round(elapsed, 3), flush=True)
        assert len(hashes) == 1
        print(answer["candidates"], "spots,", len(answer["points"]), "kept, median",
              round(statistics.median(times), 3), "s,", hashes.pop())
        if args.moon_pair:
            for solar in (None, answer):
                start = time.perf_counter()
                result = terrain.horizon_set(tiles, 31.75, 35.22, radius_km=args.radius, max_km=args.km,
                                             threads=args.threads, max_candidates=1200, moon=True, solar=solar)
                print("full" if solar is None else "reuse", round(time.perf_counter() - start, 3), "s")
                if solar is None:
                    reference = result
                else:
                    assert result == reference


if __name__ == "__main__":
    main()
