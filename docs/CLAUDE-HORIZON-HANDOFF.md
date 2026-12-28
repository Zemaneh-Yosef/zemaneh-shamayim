# Horizon prebuild review for Claude

Branch `perf/horizon-prebuild` starts at `origin/main` commit `44a355c`. The local
`main` ref was older. Review with `git diff 44a355c...HEAD`. This branch has not
been deployed. The working VPS tree differed from its Git HEAD when inspected,
so compare deployed files against the intended release before replacing them.
Do not use a hard reset to deploy over that tree.

## Why these changes

The six-core VPS was CPU-bound during the observed prebuild. In one hour, 135
area files accounted for 61,895 observer positions. Median area size among
recent builds was 523. The four workers already share a five-slot trace gate.
There was no observed active swapping during sampling, despite full swap.
I kept concurrency defaults and sampling resolution unchanged.

1. **Fewer Python objects.** In `terrain/terrain.py`, the usual area path shares
   azimuth and distance grids, then keeps main and alternate crests in compact
   arrays. `terrain/kernel.py` removes unused alternate slots. Only winners get
   full response dictionaries. The selection still uses Python's rounded wire
   values, observer tilt, all selection coefficients and first-winner tie
   order. The diagnostic `all_spots=True` path remains a reference.
2. **Fewer repeated comparisons.** In `terrain/native/src/lib.rs` the 32-sample
   block bound is max(rise) minus the first distance times the curvature term.
   For ordered distances and nonnegative terms it bounds every angle in the
   block. A tie cannot replace the earlier winner. Unordered distances and
   negative terms use the full search. Peak selection keeps stable top entries.
   The floor scans only through the farthest selected obstruction. Coarse tiles
   are still discovered before fine data, while coarse interpolation is deferred
   until needed. The native ABI is unchanged. Rebuild the release library to get
   these gains.
3. **Reuse solar work.** In `server/serve.py`, a complete area-plus-Moon build
   can load its exact solar sibling. The request loses only the Moon fields for
   that lookup. The area, boundary, terrain layers, fine source, base, sea and
   algorithm keys still apply. Partial builds bypass reuse. The grid is rebuilt
   for lunar percentiles, including polygon fallback. Cached points already have
   base annotations. Sea tile names are unioned. The prebuilder releases a
   paired Moon request after the matching solar request completes or is skipped.
   A failed solar job still releases the Moon job for an independent attempt.
4. **Selective invalidation.** `AREA_VERSION` affects areas and `MOON_VERSION`
   affects lunar requests. Both start at 1 and are omitted at that value.
   Keep using `ALGO_VERSION` for shared changes. The historical 1,200-candidate
   default retains its existing keys. Other budgets now have distinct keys,
   so those installations will rebuild areas once. Older files do not record
   custom budgets. Check historical settings before trusting legacy entries
   if a server changed from a custom budget back to the default. Before a
   component bump, check client handling of the added version fields and CDN
   purging. Server invalidation alone cannot refresh a client-held response.
5. **Repeat runs.** `server/prebuild.py` indexes normalized request parameters
   in SQLite by filename, inode, timestamps and size. The first run reads the
   gzip files. Subsequent runs enumerate real files and resolve current areas.
   Bump the table suffix if stored parameter interpretation changes. The index
   is disposable and contains location information, so keep it private alongside
   the cache. Deleted entries are ignored and may remain in SQLite until it is
   rebuilt. Cleanup and dry runs still read the files directly.
6. **Dispatch.** At most `--parallel` futures are submitted. The queue is rebuilt
   from demand on restart, with the actual current files as completion records.
   `--resume` checks the local API key before dispatch and again after success.
   A partial 200 without its file fails. `--minutes` implies resume and stops new
   work after the dispatch budget. Discovery, earlier base jobs and draining
   admitted requests can extend elapsed time. `--min-visitors` filters historical
   demand only. `--listed-first` puts the community list ahead of demand. See
   README for a short first pass and a full follow-up. On this VPS try
   `--parallel 3` for daytime headroom. The worker pool has no preemption.

## Measurements

Local Windows, Python 3.14, release Rust, four tracing threads, deterministic
synthetic rough hills with fine holes, 150 km rays. One warm-up excluded.
The benchmark times `horizon_set`, excluding JSON, gzip, API and disk transfers.
The full JSON digests agreed on both sides.

| Radius | Observers | Winners | Main median | Branch median | Time saved |
| --- | ---: | ---: | ---: | ---: | ---: |
| 0.50 km | 82 | 22 | 2.628 s | 2.283 s | 13.1% |
| 1.25 km | 495 | 42 | 15.927 s | 13.108 s | 17.7% |

The smaller case used three timed runs on main and five on the branch.
The larger case used two per revision, with main built from a clean archive.
One additional in-memory Moon comparison on 82 observers took 3.132 s for
a full calculation and 0.734 s with the solar answer supplied. It checked
complete result equality. Actual reuse also pays for reading and decoding
the gzip file. Its contribution depends on how many requests are paired.
These are local measurements. A multi-day production speedup is unmeasured.

## Reproduce and review

Run from the repository root. Copy the benchmark script alone to a clean
baseline checkout for comparison. Use the same machine and release flags.
The Moon reuse option requires this branch.

```sh
cargo build --release --manifest-path zemaneh_shamayim/terrain/native/Cargo.toml
cargo test --manifest-path zemaneh_shamayim/terrain/native/Cargo.toml
python tests/bench_horizon.py --radius 1.25 --repeat 2
python tests/bench_horizon.py --moon-pair
python tests/test_horizon_optimizations.py
ZMANIM_KERNEL=off python tests/test_horizon_optimizations.py
python tests/test_kernel.py
python tests/test_prebuild.py
python tests/test_cleanup.py
```

Review the Rust bound at block edges, tie order, alternate packing, and
the distinction between rounded positions for selection and exact polygon
positions in the response. Check a representative local copy of production
terrain, especially coastlines, narrow polygons, depressions and distant
ridges. Compare complete JSON on both revisions and measure resident memory,
throughput and live API latency before promoting. Use the same configuration
and separate data directories. Do not point a new prebuilder at an old API
with `--resume` or `--delete-old`.

## Limits and rollback

All terrain samples are still read. A spatial maximum pyramid that skips
terrain reads needs a proof covering refined peaks, alternates, floor minima,
fine holes and missing-tile discovery. A maximum alone cannot recover a
minimum. This implementation only skips repeated coefficient comparisons
after sampling. It also avoids cross-area observer caching because identical
coordinates can have different floors, sampling ranges and terrain versions.
No new external worker, service, database server or cloud resources are needed.

For rollback, restore the previous code and matching release library together,
restart the API and use its prebuilder. The old code ignores the SQLite index
and new keys. Keep the previous cache until validation is complete. Avoid
`--delete-old` during the trial because rollback cannot restore deleted files.
