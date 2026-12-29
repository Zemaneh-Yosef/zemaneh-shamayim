# Terrain tracing on the CPU

## What the Rust library reuses

Grid observers at one latitude share the destination latitude and the change in longitude of
each fixed sample. The calculation still adds the observer longitude in radians before converting
to degrees. Each observer samples its own terrain, with the original fine-data, sea-level and
tie rules. All lookups compare exact floating-point bits for the starting latitude, azimuths
and distances. No cache entry points into a Python array or contains a terrain height.

The process keeps four grids, enough for sunrise and sunset on two consecutive rows. Each ray
is initialized on first use. A mutex protects the list of grids. It is released before calculating
the coordinates. The four cached grids hold up to 96 MB of coordinate pairs. Workers still using
an evicted grid release it when they finish. Very small and unusually large grids run directly
without caching. The size checks affect reuse only.

A separate table shares refinement distances and their sine and cosine terms across observers
and directions. It retains one distance grid at a time, for the standard 81 samples per window
and grids of up to 4,096 steps (at most 8 MB of terms). Other grids use the same calculation on
demand. A sliding three-value comparison identifies the local peaks in one pass, preserving
the original order when values tie. No algorithm or horizon cache key changes.

## Terrain that is skipped

Most of a ray can't change the answer. The fixed steps are taken in runs of up to 16 (at most 2.5 km). For each
run the library finds the lowest and highest height the terrain can have there, and reads the samples only if
that height could reach what the ray already has, for any of the refraction coefficients, or could be one of
its three highest local maxima. The parts of the refinement windows are tested the same way. The lowest
height (`floorM`) reads a skipped run only if it could go lower. A run is skipped only when it is strictly
lower, with 1 cm to spare for rounding, so ties and the order of the points are untouched.

* The ranges come from squares of 8 x 8 and 32 x 32 cells, worked out when first needed and kept beside each
  array by `kernel.py` (`_bounds_of`) for as long as the array lives: at most 1.7 MB for a 1 arc-second tile
  and 0.16 MB for a fine chunk. Boxes of a few cells use the interpolated surface itself.
* Only arrays that can't be written to have them. `common.load_npy` maps files read only on Linux and now marks
  the array read only on Windows too. For any other array every sample is read, as before.
* A run is judged only where its box is in one tile, or in two that its own samples reach. Exactly the same tiles
  and chunks are asked for, so `seaTiles` and what gets built or downloaded don't change.
* The crests of the previous direction are read first, and 16 neighbouring directions share a first, wider range.
* Rays reaching past 80 degrees of latitude, and the CUDA sampler's heights, skip nothing.

`tests/test_skipping.py` traces 60 random terrains three ways each with and without skipping (holes, ties, coasts,
hollows below the sea, tile corners, the antimeridian, high latitudes) and compares every bit and every tile asked for.

Laptop, production snapshot, 150 km, median of rotating runs against the build before this change. All raw
results and JSON were identical, and the 493-spot JSON has the digest measured on myVPS (below).

| Area | Observers | Threads | Before | With skipping |
|---|---:|---:|---:|---:|
| Jerusalem 1.25 km | 493 | 5 | 12.19 s | 4.91 s |
| Jerusalem 0.5 km | 82 | 5 | 2.53 s | 0.96 s |
| Great Neck 0.5 km | 82 | 5 | 2.54 s | 1.10 s |
| Jerusalem point | 1 | 1 | 0.111 s | 0.048 s |
| Great Neck point | 1 | 1 | 0.136 s | 0.056 s |

The 493-observer medians are of two runs, the others of three (areas) or five (points). Terrain was in memory;
a first request that has to read its tiles from disk was not timed.

myVPS, 2026-12-29, isolated copies at low priority beside the live service, five threads for areas. "Deployed" is
4638079 (the live source), "Shared rows" b6fb97b. All three gave identical raw results and JSON in every case.

| Area | Observers | Deployed | Shared rows | With skipping |
|---|---:|---:|---:|---:|
| Jerusalem 1.25 km | 493 | 23.57 s | 15.11 s | 7.70 s |
| Jerusalem 0.5 km | 82 | 3.60 s | 2.68 s | 1.44 s |
| Great Neck 0.5 km | 82 | 4.21 s | 3.10 s | 1.44 s |
| Jerusalem point | 1 | 0.203 s | 0.137 s | 0.058 s |
| Great Neck point | 1 | 0.252 s | 0.177 s | 0.064 s |

Medians of three runs (two for 493 observers), with up to 42% between the fastest and slowest run of one build.

## Running

Build on the target machine with Rust 1.70 or newer for std::sync::OnceLock and a Cargo version
that supports the project's lockfile. Rebuild the library before starting a new worker.

```sh
cargo build --release --manifest-path zemaneh_shamayim/terrain/native/Cargo.toml
cargo test --manifest-path zemaneh_shamayim/terrain/native/Cargo.toml
python tests/test_cpu_geometry.py
python tests/test_skipping.py
python tests/test_kernel.py
```

The API retains one free core and shares the remaining tracing slots between its workers.
The standard prebuild command calls that API and therefore observes the same limit.
For a standalone area build, make_horizon accepts a fixed number of threads or auto. The
default remains one. Auto checks load once at launch. A one-minute load below 1 allows all
available cores. Otherwise it reserves one, including when load is unavailable. NumPy stays
single-threaded. This is a load heuristic, not a guarantee of spare capacity.

```sh
nice -n 19 python -m zemaneh_shamayim.terrain.make_horizon 31.784 35.2137 --radius-km 1.25 --eye 1.7 --threads auto --out jerusalem.json
```

## myVPS production-terrain test

The running API and its deployed library were left in place. A low-priority Python process
compared the installed Rust library with an isolated build compiled for the same AMD EPYC
processor. Both read existing elevation files directly, with downloads and builders disabled.
The comparison used the deployed Python terrain scheduler, with each library's matching
Python wrapper. No requests went through the live HTTP service.

The inputs were the same as in the [GPU production tests](cuda-terrain.md), with 1,554 fixed
distances per ray, 150 km range and the measured sea level. Timing includes horizon selection
and Python result construction. It excludes JSON encoding, base annotations and HTTP. There
was one separate audit per case followed by three timed searches per variant in rotating order.
The audit pairs the raw arrays and alternates with their input observer and sampling grids
and compares their sorted SHA-256 digests, independent of thread order. It also compares
complete serialized JSON bytes. Every timed search checks the JSON again. The measurements
are warm. A repeated point in particular benefits from cached geometry and does not measure
the first request for a new location.

| Area | Observers | Deployed 5 threads | New 5 threads | New 6 threads |
|---|---:|---:|---:|---:|
| Jerusalem 1.25 km | 493 | 20.229 s | 14.031 s | 12.454 s |
| Jerusalem 0.5 km | 82 | 3.472 s | 2.650 s | 2.313 s |
| Great Neck 0.5 km | 82 | 4.030 s | 2.934 s | 2.862 s |

Adaptive mode selected five threads throughout the Great Neck test and measured 2.933 s.
The idle six-thread choice was also tested explicitly. The timings are per search on a shared
virtual machine. Six-thread timings include both the code change and an extra tracing slot.

The 493-observer audit checked 1,479 angle calls and the final JSON digest was
`9668b0b957e43dcc2d3d383d73378d343dffea48f42035dc2ee5f52084b02e77`.
The separate Jerusalem point run measured 0.224 s deployed and 0.143 s optimized. A point
uses a single thread regardless of the requested area thread count.

All raw audits and JSON comparisons matched the deployed build on myVPS. A separate comparison
with the Windows laptop reproduced a pre-existing difference in Great Neck. At 260° in the
24th observer's sunset profile, the laptop lists the rounded alternate [8.186 km, 27.3 m]
twice and both server builds list it once. The primary crest and all other JSON fields matched.
No cross-platform normalization was applied.

An exploratory 82-observer run measured 3.31 s deployed, 2.56 s with shared rows, 2.55 s
after adding shared refinement terms and 2.49 s after the peak scan change. These were two
timings per variant. The incremental differences are small compared with run-to-run noise.
A separate three-run experiment compared groups of four AVX2-interpolated float32 samples
with scalar interpolation. Median times were 3.00 s and 2.44 s respectively. The slower
experimental AVX2 code was discarded.

To reproduce, run from the baseline checkout with the candidate's benchmark script and
the candidate's terrain directory containing kernel.py and native/target/release.
Use the snapshot layout described in tests/bench_cpu.py and the server's sea-level.tif.
The candidate folder name is used as the results label.

```sh
python tests/bench_cpu.py --candidate /path/to/candidate/zemaneh_shamayim/terrain --six --radius 1.25 .5 0
python tests/bench_cpu.py --candidate /path/to/candidate/zemaneh_shamayim/terrain --site great-neck --six --adaptive
```
