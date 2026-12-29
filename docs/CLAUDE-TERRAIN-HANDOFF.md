# Terrain acceleration review for Claude

Review branch `perf/terrain-cpu-cuda-review` starts at `origin/main` commit
`4638079aaa1c92d13f9d6f1db7eb36c17df5d299`. Nothing was deployed. The goal is to
reduce terrain search time while preserving the exact horizon inputs to visible sunrise
and sunset. The client solver was unchanged and its runtime was outside the benchmarks.

## Follow-up, 2026-12-29

The review found no correctness blocker in 91756bb. A further CPU change on top of this branch skips terrain that
can't affect a ray (see [CPU notes](cpu-terrain.md), "Terrain that is skipped"): 2.3 to 2.6 times faster on the
laptop, with identical results. It raises the native ABI to v3, so the library and `kernel.py` must be updated
together. On myVPS (isolated copies) it is 2.5 to 3.9 times
faster than the deployed build, with identical results. It is not deployed. The measurements below predate it.

The full CUDA tracer now skips terrain the same way ([GPU notes](cuda-terrain.md), "Terrain that is skipped"). It is
2.4 to 2.8 times faster than before on production areas, with identical corrected results. Against the CPU, which
gained as much, it is 1.16 times faster for Jerusalem 493, equal for Jerusalem 82, and slower for Great Neck 82 and
for points. It is still used only by the benchmark.

## Review order

1. **91756bb** is the standalone Rust CPU change for Contabo myVPS. Review this first.
   It can be cherry-picked alone onto the base. It retains ABI v1. See [CPU notes](cpu-terrain.md).
2. **36a993c** adds optional CUDA sampling, area batching and the experimental full
   tracer. It requires ABI v2. See [GPU notes and reproduction commands](cuda-terrain.md).
   Decide independently whether the sampler warrants the maintenance cost. It lost
   every resident-tile area comparison against Rust on the laptop.

```sh
git diff --stat 4638079...HEAD
git show 91756bb
git show 36a993c
git diff 4638079...HEAD -- zemaneh_shamayim/terrain
```

Use matching Python and native builds for each revision. Rebuild after switching.
The GPU notes linked from the CPU report arrive in the second commit.

## What to scrutinize

- In `native/src/lib.rs`, observers sharing latitude reuse fixed destination latitudes
  and longitude deltas. Longitude addition still precedes the conversion to degrees.
  Check exact bit keys for latitude, azimuth and distance arrays, including signed zero,
  and the operation order at tile boundaries. Heights and sea offsets remain per observer.
- Check the four-grid mutex, per-ray OnceLock initialization and Arc lifetimes under
  concurrent eviction. The cache accepts 100,000 to 1,500,000 samples per grid.
  Coordinate storage can retain about 96 MB per process plus 8 MB for refinement.
  Active evicted grids can temporarily increase memory. No Python tile pointers are cached.
- Review the shared refinement trigonometry and single-pass peak scan for endpoints,
  plateaus, stable first winners and alternate ordering. A four-sample AVX2 experiment
  was discarded after taking 3.00 s against 2.44 s scalar in an 82-observer test.
- In `make_horizon.py` and `kernel.py`, standalone `--threads auto` uses all cores
  when one-minute load is below 1 and reserves one otherwise, including missing load
  data. Default is still one. API and API-driven prebuild keep the existing shared
  five-slot budget on myVPS. Horizon cache keys are unchanged.
- At branch HEAD, `ZMANIM_KERNEL=rust` skips CUDA. Use this on the GPU-less VPS.
  `off` selects NumPy. Missing or incompatible Rust also falls back to NumPy.
  Default `auto` checks one eligible batch against Rust and requires exact results
  and at least 15% less time before selecting CUDA sampling. Forced `cuda` skips
  calibration and can still fall back. Check device failure, batch retry, memory
  limits, tile lifetime and progress reporting in `terrain.py` and `cuda_sampler.py`.
- Only `tests/bench_cuda.py --trace` exercises full tracing in the benchmark.
  Automatic selection never enables it. Its scratch space is in global
  memory, so rays can be of any length. Review the bounds for skipping, near-ties, missing
  tiles and refinement window selection in `trace.cu` and `tests/cuda_trace.py`.
  Rust rechecks selected heights and retraces ambiguous rays. This passed the
  tested cases, with no general guarantee for unseen terrain.

## Measurements and correctness

Contabo myVPS has six virtual AMD EPYC CPUs under KVM, AVX2, 18 GB RAM and no GPU.
The comparison ran at low priority with an isolated native CPU build targeting the
host processor, the deployed Python terrain scheduler and each library's own wrapper.
Deployed Rust source SHA-256 was
`bcae2ea2cd63b4afc2a682c4a743dd4cc8df016906b8b6f602c58cff09dc2104`.
The server measured the combined changes in Rust mode before splitting commits.
The isolated v1 commit was subsequently built and tested locally. It has no separate
server timing. The RTX figures come from earlier tests on a different computer.

| Warm median seconds | Deployed 5 | New 5 | New 6 | Laptop Rust 5 | Laptop RTX 3060 corrected |
|---|---:|---:|---:|---:|---:|
| Jerusalem 493 observers | 20.229 | 14.031 | 12.454 | 26.841 | 10.907 |
| Jerusalem 82 | 3.472 | 2.650 | 2.313 | 4.785 | 2.855 |
| Great Neck 82 | 4.030 | 2.934 | 2.862 | 3.867 | 3.412 |

Compare the first two columns to isolate the CPU improvement at equal concurrency.
Jerusalem 493 took 31% less time. Six threads consume the spare slot. Great Neck
auto chose five and took 2.933 s. A repeated Jerusalem point fell from 0.224 to
0.143 s. Cold requests and concurrent API latency still need measurement.

Each case used an audit followed by three rotating timed runs on production terrain.
The 150 km rays have 1,554 fixed distances, with 1 km minimum and 1.7 m eye height.
The CPU audit compares sorted digests of raw outputs including alternatives paired
with inputs, allowing for thread ordering. Every timed run compares full JSON bytes.
Timing excludes serialization, HTTP and base annotations. All VPS comparisons matched.
Jerusalem 493 had 1,479 audited calls and JSON SHA-256
`9668b0b957e43dcc2d3d383d73378d343dffea48f42035dc2ee5f52084b02e77`.

Two limits matter for review.

1. Uncorrected full CUDA differed in raw values in every production case and changed
   JSON for Jerusalem 493. Corrected CUDA matched local Rust in all audits and timed
   JSON comparisons. It retraced 222 of 611,320 directions in the largest run.
2. Great Neck already differs across platforms. Windows lists the rounded alternate
   [8.186 km, 27.3 m] twice at observer index 23, sunset index 247 (260°).
   Both Linux builds list it once. The primary crest and remaining fields agree.
   No deduplication or tolerance was added to hide this difference.

## Verification and reproduction

```sh
cargo build --release --manifest-path zemaneh_shamayim/terrain/native/Cargo.toml
cargo test --manifest-path zemaneh_shamayim/terrain/native/Cargo.toml
python tests/test_cpu_geometry.py
python tests/test_kernel.py
python tests/test_cuda_selection.py
python tests/test_skipping.py
python tests/test_search_gate.py
python tests/test_horizon_optimizations.py
python tests/test_observers.py
python tests/test_day_walk.py
```

The isolated CPU checkout passed geometry and kernel comparisons including eight
threads. Combined branch checks passed for Rust, geometry, CUDA selection, the gate,
horizon optimizations, observers and day walk. The prebuild suite passed outside the
sandbox after two sandbox timeouts on its deliberately unreachable localhost port 9.
See GPU notes for hardware tests, optional packages and strict fallback detection.

For VPS reproduction, use two isolated checkouts. Build the baseline and candidate
with matching release flags. Copy the candidate's `tests/bench_cpu.py` into the
baseline checkout's tests directory because imports resolve relative to the script.
From that baseline checkout run the following with CANDIDATE pointing to the
candidate's `zemaneh_shamayim/terrain` directory containing kernel.py and native/target/release.

```sh
nice -n 19 python tests/bench_cpu.py --candidate "$CANDIDATE" --six --radius 1.25 .5 0
nice -n 19 python tests/bench_cpu.py --candidate "$CANDIDATE" --site great-neck --six --adaptive
```

The CPU harness expects `/var/lib/zmanim-sky` or an equivalent `--data` root with
tiles, dem-layers/7cdde2c138, dem-fine/ccba8632cd and sea-level.tif (grid 5551bd9b46).
The ignored laptop snapshot `.gpu-deps/myvps-terrain` serves the separate GPU harness
with a checksum manifest and measured sea offsets. Terrain, local packages, binaries
and unrelated iOS test fixtures are excluded from the commits.

Please report correctness or deployment blockers by file and line, assess the CPU
commit separately, and identify additional parity or load tests needed before rollout.
Keep the live service unchanged during review.
