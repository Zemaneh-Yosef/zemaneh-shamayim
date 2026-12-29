# Optional CUDA terrain sampler

The default setting is `ZMANIM_KERNEL=auto`. Each tracing process probes the NVIDIA driver on demand
when it has both the matching Rust library and the optional CUDA packages. It compares a batch of
65,536 to 4,000,000 fixed samples against Rust after loading the tiles. It returns the Rust answer for
that batch. It keeps CUDA only if the angle arrays match byte for byte, the alternatives agree, and
the trial took at least 15% less time. This single trial is a heuristic and does not predict throughput
under contention. The CPU remains available throughout.

* `rust` skips GPU initialization. Use this to avoid the trial on CPU deployments.
* `cuda` requests CUDA even when slower and skips calibration. Use the strict benchmark below to check it.
* `off` runs NumPy. Missing or incompatible Rust builds also use NumPy.
* A failed CUDA probe or execution falls back to Rust. A batch over 4 million samples, 256 tiles or
  384 MiB of tile data stays on Rust. Unsupported terrain formats retain the existing NumPy path.

CUDA interpolates fixed-distance samples in double precision, including fine terrain, missing cells,
sea offsets and floors. Rust retains geographic coordinates, adaptive refinement, first-winner rules,
refraction alternatives and final reductions. This avoids using different CPU and GPU trigonometric
implementations. GPU transfers and computation are serialized within a worker. This design still pays for CPU
trigonometry and transfers in both directions. Horizon cache keys and client calculations are unchanged.

## Experimental full tracer

`tests/bench_cuda.py --trace` loads an additional kernel from `terrain/trace.cu` for this benchmark only.
It does not change what `auto` selects. Rebuild the release library to get the optional
`kernel_resample` entry point. The prototype uses the current 23 alternate coefficients and 12
refinement coefficients, and supports three peaks with 81 samples per window.

The tracer sizes its scratch space from the actual number of distances and refinement windows, in
global device memory. It processes consecutive groups of whole rays in a reusable 256 MiB workspace
(or one ray if larger). This avoids splitting a peak across distance segments. The samples used to be
in shared memory, but then only one ray fits on a processor at a time, and it mostly waits: that took
twice as long. The full-trace benchmark allows up to 768 MiB of resident terrain. The regular
sampler's cache budget remains unchanged.

### Terrain that is skipped

As on the CPU ([notes](cpu-terrain.md)), a stretch of a ray is read only if it could change the
result. A small kernel records the lowest and highest height of each 8×8 and 32×32 square of cells
when a tile is uploaded. For each ray:

1. The middle of every run (up to 16 steps and 2.5 km) gets a lowest and highest possible angle. The
   best lowest one is a floor for each coefficient, and for the third-highest peak.
2. A run whose highest possible angle is under all of those is skipped. The rest are read exactly.
3. The lowest height then reads only the skipped runs that could go lower.

Steps 1 and 2 use single precision, which this GPU computes much faster than double. They are bounds,
with about 13 m of allowance around positions and 1 cm in height, over the errors NVIDIA documents
for `sincosf`, `asinf` and `atan2f`
([CUDA 12.9 guide](https://docs.nvidia.com/cuda/archive/12.9.0/cuda-c-programming-guide/index.html)).
A run is always read where the terrain is partly missing or a tile hasn't been loaded. Positions
within a run come from a cubic through four exact points. Both hold to 65° of latitude. Rays that
could pass it are read in full.

Each CUDA block traces one direction for one observer. It generates geographic coordinates, samples
the resident elevation tiles, locates the highest local peaks, builds and deduplicates refinement
windows, and selects the main crest, alternatives and minimum. A missing tile triggers a request to
the Python loader and a retry. Only the selected results and tile requests return to the host.
Observer scheduling, candidate selection and final formatting still run on the CPU.

The benchmark compares three modes in rotating order after separate audit runs.

* `rust` runs the original CPU trace with five threads for the area tests.
* `native` measures the CUDA trace without corrections. Device trigonometry changes low bits.
  The diagnostic reports these differences even when the JSON agrees.
* `cuda` with `--trace` evaluates the selected distances using Rust's original trigonometry and
  interpolation. Where two different distances have scores within 1e-11, or two minima above the
  floor differ by less than 1e-7 m, the prototype retraces the direction on the CPU. These thresholds
  decide which rays to retrace. Comparisons use no tolerance.

The audit fails if the corrected raw outputs or serialized horizons differ from Rust. Timed runs
check the entire JSON again. A passing audit verifies the tested inputs. It cannot prove parity for
every possible terrain, especially near cell boundaries and nearly tied refinement windows.

## Resident tiles and observer batches

In CUDA mode, a compact solar area search with at least 16 candidates shares one GPU tile cache across
the range check, sunrise and sunset. The cache holds the original arrays while they are on the device.
It releases them when the search ends, including on error. The next search reloads the terrain. Point
requests, all-spots exports and the additional lunar pass still use the individual sampler.
Auto mode enables batching on subsequent searches if its individual sampler trial selected CUDA.

Each full-profile group takes up to 256 observers, limited to 1 GiB of host heights per side. The
worker traces a slice of azimuths for every observer in the group in a single GPU launch. The CPU
prepares the next slice concurrently. The four-million sample limit applies to each launch. Rust
then refines the results per observer, retaining the original order. Progress updates arrive in
groups. Resident terrain is capped at 384 MiB per search. An unsupported group retries individually.

## Reproduce

Build from the repository root. ABI version 3 is required. CUDA is optional. These PowerShell commands
use the Windows packages tested on the RTX 3060 Laptop GPU, driver 621.40, Python 3.14.

```powershell
cargo build --release --manifest-path zemaneh_shamayim/terrain/native/Cargo.toml
python -m pip install --target .gpu-deps cuda-bindings==12.9.11 nvidia-cuda-nvrtc-cu12==12.9.86
$env:PYTHONPATH = '.gpu-deps'
$env:CUDA_PATH = (Resolve-Path .gpu-deps/nvidia/cuda_nvrtc).Path
$env:PATH = "$env:CUDA_PATH\bin;$env:PATH"
$env:ZMANIM_KERNEL = 'cuda'
python tests/bench_cuda.py --radius 0 0.5 1.25
python tests/bench_cuda.py --moon --km 30 --radius 0 0.25 --repeat 1
python tests/bench_cuda.py --skadi 31.784 35.2137 --km 18 --radius 0.5 1.25
python tests/bench_cuda.py --skadi 40.8007 -73.7285 --km 18 --radius 0 0.5
python tests/test_kernel.py
python tests/test_cuda_selection.py
python tests/test_cuda_area.py
python tests/test_cuda_trace.py
python tests/test_cuda_skipping.py
python tests/bench_cuda.py --trace --radius 0 0.5 1.25
python tests/bench_cuda.py --trace --skadi 31.784 35.2137 --km 18 --radius 0.5 1.25
python tests/bench_cuda.py --trace --skadi 40.8007 -73.7285 --km 18 --radius 0.5
python tests/bench_cuda.py --trace --moon --km 30 --radius 0 0.25 --repeat 1
python tests/bench_cuda.py --trace --production .gpu-deps/myvps-terrain --site jerusalem --radius 1.25 0.5 0
python tests/bench_cuda.py --trace --production .gpu-deps/myvps-terrain --site great-neck --radius 0.5
Remove-Item Env:ZMANIM_KERNEL
```

With a system CUDA 12 installation, make NVRTC discoverable and install the matching cuda-bindings
in the Python environment. The prototype was exercised on Windows. No CUDA installation is required
on myVPS. The benchmark fails if CUDA is absent, any audited batch falls back, or results differ.
Only `--skadi` downloads terrain, into a temporary directory.

## Production terrain snapshot

`--production` uses an ignored local copy of selected myVPS files. It reads a SHA-256 manifest
created on the server and verifies the files before starting the timer. Paths are relative to
`/var/lib/zmanim-sky`, including `dem-layers/7cdde2c138`, `dem-fine/ccba8632cd` and the service's
plain elevation arrays in `tiles` where the merged layer is marked plain. There are no network
downloads or terrain builds in this mode. The snapshot includes explicit no-data markers for
unavailable fine terrain. Keep the underlying elevation files out of version control.

The two test centres are Jerusalem (31.784, 35.2137) and Great Neck (40.8007, -73.7285).
The fine-grid signature matches the configured 0.3333333333 arcsecond spacing with Jerusalem
enabled. The service's cached horizon metadata records a 10 km fine range, 1 km minimum,
150 km maximum, 100 m observer grid and 1.7 m eye height for the sampled request. Each benchmark
uses the corresponding offset returned by the deployed SeaLevel.at on grid `5551bd9b46`
(AVISO/CNES, see sea.py). These are local terrain searches on circular areas, excluding API base
annotations, network overhead and client sunrise calculations.

### Production benchmark results

With skipping on both the CPU and the GPU (2026-12-29). Median seconds of three rotating runs per
mode, five Rust threads for areas, 150 km:

| Place and radius | Observers | Rust | Uncorrected GPU | Corrected GPU | Rust / corrected |
|---|---:|---:|---:|---:|---:|
| Jerusalem point | 1 | 0.054 | 0.186 | 0.191 | 0.28× |
| Jerusalem 500 m | 82 | 1.025 | 0.895 | 1.011 | 1.01× |
| Great Neck 500 m | 82 | 1.136 | 1.073 | 1.252 | 0.91× |
| Jerusalem 1.25 km | 493 | 5.240 | 3.827 | 4.517 | 1.16× |

The GPU is 2.4 to 2.8 times faster than before skipping on these areas, but the CPU gained as much, so
it is ahead only on the largest search. Single runs of one mode varied by up to 16%, which is about
the size of that lead. All corrected raw results and JSON matched Rust. In the largest search Rust
retraced 845 of 611,320 directions.

`bench_cuda.py` without `--production` or `--skadi` makes its terrain in writable arrays, which the CPU
never skips over. Its Rust times are not comparable with these.

### Before skipping

All times are local median seconds on the RTX 3060 Laptop GPU machine, three rotating runs per
mode, five Rust tracing threads for areas. The timer includes host/device copies, horizon selection,
and corrections when enabled. It excludes the initial file checksum check, CUDA setup and JSON
serialization. The 150 km profiles have 1,554 fixed samples per direction before peak refinement.

| Place and radius | Observers | Range | Rust | Uncorrected GPU | Corrected GPU | Rust / corrected |
|---|---:|---:|---:|---:|---:|---:|
| Jerusalem point | 1 | 150 km | 0.195 | 0.207 | 0.208 | 0.94× |
| Jerusalem 500 m | 82 | 150 km | 4.785 | 3.050 | 2.855 | 1.68× |
| Jerusalem 1.25 km | 493 | 150 km | 26.841 | 10.854 | 10.907 | 2.46× |
| Great Neck 500 m | 82 | 150 km | 3.867 | 3.487 | 3.412 | 1.13× |
| Great Neck 500 m | 82 | 18 km | 2.484 | 1.964 | 1.731 | 1.43× |

The uncorrected GPU produced raw differences in every case and different JSON in the 493-observer
search. Corrected CUDA matched every audited angle output and every timed horizon JSON byte for
byte. In the largest search Rust retraced 222 of 611,320 directions. The resulting SHA-256 was
`9668b0b957e43dcc2d3d383d73378d343dffea48f42035dc2ee5f52084b02e77`. Differences smaller than
the observed timing variation, including some apparent savings from adding corrections, should
not be interpreted as speedups.

The synthetic regression tests cover 1,152, 1,153,
1,554, 8,192 and 100,001 samples, including multiple launches reusing the same global scratch buffer.

## Earlier full tracer benchmark on synthetic and public terrain

RTX 3060 Laptop GPU, driver 621.40, Python 3.14 on Windows. Median seconds of three runs per
mode for the full horizon search, including transfers and CPU work. Excludes compilation, network,
JSON serialization and time spent on the audit. The speedup compares Rust with corrected CUDA.

| Terrain | Spots | Ray length | Rust | CUDA alone | Corrected CUDA | Speedup | Retraced rays |
|---|---:|---:|---:|---:|---:|---:|---:|
| Synthetic, single point | 1 | 150 km | 0.111 | 0.066 | 0.067 | 1.67× | 3 / 1,238 |
| Synthetic, 500 m radius | 82 | 150 km | 1.917 | 1.407 | 1.266 | 1.51× | 77 / 101,516 |
| Synthetic, 1.25 km radius | 495 | 150 km | 11.527 | 4.909 | 5.003 | 2.30× | 559 / 612,810 |
| Jerusalem, 500 m radius | 82 | 18 km | 1.187 | 0.515 | 0.649 | 1.83× | 2,112 / 101,680 |
| Jerusalem, 1.25 km radius | 494 | 18 km | 6.927 | 3.059 | 3.479 | 1.99× | 11,992 / 612,560 |
| Great Neck, 500 m radius | 82 | 18 km | 1.442 | 0.638 | 0.782 | 1.84× | 2,230 / 114,144 |

All corrected raw results and JSON matched Rust. The uncorrected GPU matched the JSON in these
cases but differed in raw values, including two winning distances on the 495-observer test.
Timing variation was larger than the correction cost in some runs. The synthetic 495-observer run
used 18 launches including tile discovery, down from 161 for the resident sampler. The real tests
used public Skadi terrain. These results do not measure production merged tiles or client event times.
Additional checks passed for lunar profiles at 30 km, crossing the antimeridian, fine-data holes,
floating-point terrain and a sea-level offset.

## Resident tile benchmark

RTX 3060 Laptop GPU and five CPU tracing threads on the same laptop. Seconds are medians of three
alternating runs per backend after a separate audit. Times include tile uploads, coordinate transfers,
GPU work, height downloads, CPU refinement and observer selection. Downloads from Skadi, CUDA startup
and JSON encoding are outside the timer. Each search starts with an empty device tile cache.

| Terrain | Spots | Ray length | Rust | Batched CUDA + Rust | Launches | Tile uploads |
|---|---:|---:|---:|---:|---:|---:|
| Synthetic hills, 500 m radius | 82 | 150 km | 1.986 | 2.101 | 27 | 7 |
| Synthetic hills, 1.25 km radius | 495 | 150 km | 11.530 | 13.501 | 161 | 7 |
| Jerusalem, 500 m radius | 82 | 18 km | 1.192 | 1.250 | 17 | 1 |
| Jerusalem, 1.25 km radius | 494 | 18 km | 7.546 | 9.255 | 91 | 1 |
| Great Neck, 500 m radius | 82 | 18 km | 1.519 | 1.613 | 19 | 1 |

All five audited searches matched exactly. The benchmark compares raw angle outputs paired with the
input observer, directions and distances, checks the GPU sample count, and compares the complete JSON
bytes again for every timed run. A single-point control and a 22-observer Moon case also matched.
The hardware regression test changes a tile between searches and simulates device loss during a batch.

The 495-observer search used one launch for screening all observers and groups of up to 216 for full
profiles. The 494-observer search used groups of up to 256 for full profiles. One Jerusalem tile
(24.73 MiB) served all 91 launches. Despite this reduction, every fixed sample still sends two
double-precision coordinates to the device and returns a double-precision height. For 615,188,970
samples that is 14.76 GB of transfers in addition to the 17 MiB of terrain. Rust won all five area
comparisons. These runs measure the full calculation and do not isolate the cost of each stage.

## Original individual sampler benchmark

Median wall seconds for horizon_set on the same laptop. Five tracing threads for areas, three timed
runs per backend in alternating order after one audit run each. Includes CPU/GPU transfers. Excludes
JSON serialization, tile downloads, CUDA initialization, application caches and network time.
The 495-spot run overlapped a separate reference build and check for part of the test. Treat the
timings as indicative, especially small differences.

| Terrain | Spots | Ray length | Rust | CUDA + Rust |
|---|---:|---:|---:|---:|
| Synthetic rough hills with fine gaps | 1 | 150 km | 0.113 | 0.109 |
| Same, 500 m radius | 82 | 150 km | 2.328 | 2.805 |
| Same, 1.25 km radius | 495 | 150 km | 13.256 | 14.939 |
| Jerusalem, 31.784, 35.2137 | 1 | 18 km | 0.077 | 0.089 |
| Jerusalem, 500 m radius | 82 | 18 km | 1.212 | 1.748 |
| Great Neck, 40.8007, -73.7285 | 1 | 18 km | 0.084 | 0.095 |
| Great Neck, 500 m radius | 82 | 18 km | 1.384 | 1.906 |
| Brooklyn, 40.63, -73.96 | 1 | 18 km | 0.086 | 0.106 |
| Monsey, 41.111, -74.068 | 1 | 18 km | 0.082 | 0.103 |

The four locations use public Skadi tiles. These short rays do not reproduce the full server's merged
terrain. All audited batches matched the Rust angle results, and all horizon JSON matched exactly.
The three synthetic solar cases also matched a separate build of unmodified main at 4638079.
The 30 km Moon tests covered one point and 22 observers. No client sunrise solver was changed or timed.
