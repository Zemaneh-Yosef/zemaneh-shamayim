"""The compiled angle calculation (native/, in Rust): terrain._angles, several times faster and able to run on
threads. Optional: build it with

    cargo build --release --manifest-path zemaneh_shamayim/terrain/native/Cargo.toml

and terrain.py uses it; without it, or with ZMANIM_KERNEL=off, the numpy code computes the same answers.
"""
from __future__ import annotations

import ctypes as C
import logging
import os
import sys
import threading
import time
import weakref
from pathlib import Path

import numpy as np

log = logging.getLogger("terrain")

VERSION = 3                     # of native/src/lib.rs: a library built from other code is not used
COARSE, FINE = 0, 1
_DTYPES = {np.dtype(np.int16): 0, np.dtype(np.float32): 1}
_NAME = {"win32": "terrain_kernel.dll", "darwin": "libterrain_kernel.dylib"}.get(sys.platform, "libterrain_kernel.so")
PATH = Path(__file__).parent / "native" / "target" / "release" / _NAME


class _Tile(C.Structure):
    _fields_ = [("kind", C.c_int32), ("k0", C.c_int32), ("k1", C.c_int32), ("n", C.c_int32), ("dtype", C.c_int32),
                ("data", C.c_void_p)]


class _Params(C.Structure):
    _fields_ = [(name, C.c_double) for name in ("lat", "lon", "h_obs", "floor", "sea_offset", "reff",
                                                 "fine_within_m", "fine_deg", "fine_step")] + \
               [(name, C.c_int32) for name in ("peaks", "samples", "reach", "refine")] + [("fixed", C.c_void_p)]


def _load():
    if os.environ.get("ZMANIM_KERNEL", "").lower() == "off" or not PATH.exists():
        return None
    try:
        dll = C.CDLL(str(PATH))
        if dll.kernel_version() != VERSION:
            log.warning("%s was built from other code: build it again (kernel.py). Using numpy.", PATH)
            return None
    except (OSError, AttributeError) as e:
        log.warning("could not load %s (%s): using numpy", PATH, e)
        return None
    d, i = C.POINTER(C.c_double), C.POINTER(C.c_int32)
    dll.kernel_grid.restype = C.c_size_t
    dll.kernel_grid.argtypes = [C.POINTER(_Params), d, C.c_size_t, d, C.c_size_t, d, i, C.c_size_t]
    dll.kernel_bounds_size.restype = C.c_size_t
    dll.kernel_bounds_size.argtypes = [C.c_size_t]
    dll.kernel_angles.restype = C.c_size_t
    dll.kernel_angles.argtypes = [C.POINTER(_Params), C.POINTER(_Tile), C.POINTER(C.c_void_p), C.c_size_t, d, C.c_size_t,
                                  C.c_size_t, d, C.c_size_t, d, C.c_size_t, d, C.c_size_t, d, d, d, d, d, i, d, i]
    return dll


_dll = _load()
_mode = os.getenv("ZMANIM_KERNEL", "auto").lower()
_lock = threading.Lock()
_gpu = None
_trial = threading.Lock()
_selected = False


def sampler():
    """Probe once per worker, after process creation. A CPU-only install needs no CUDA packages."""
    global _gpu
    if not available() or _mode not in ("auto", "cuda") or _gpu is False:
        return None
    with _lock:
        if _gpu is None:
            try:
                from .cuda_sampler import Sampler
                _gpu = Sampler()
                log.info("CUDA terrain sampler: %s", _gpu.name)
            except Exception as exc:
                _gpu = False
                log.log(logging.WARNING if _mode == "cuda" else logging.DEBUG, "Using Rust: %s", exc)
        return _gpu or None


def available() -> bool:
    return _dll is not None


def offline_threads() -> int:
    """Choose at launch for a standalone area build. The API keeps its shared search gate."""
    from zemaneh_shamayim.common import usable_cores
    if not available():
        return 1
    cores = usable_cores()
    try:
        idle = os.getloadavg()[0] < 1.0
    except (AttributeError, OSError):
        idle = False
    return cores if idle else max(1, cores - 1)


def _usable(a) -> bool:
    return a is None or (a.ndim == 2 and a.shape[0] == a.shape[1] and a.shape[0] >= 2 and a.dtype in _DTYPES
                         and a.dtype.isnative and a.flags.c_contiguous)


_bounds: dict = {}               # id of a tile's array -> (weak reference to it, its bounds)


def _bounds_of(a):
    """Room for the array's lowest and highest heights by square, which the library fills in as it needs them
    (lib.rs, Entry::range). Kept as long as the array is. Only for arrays that can't be written to, as the tiles
    mapped from disk are: None for others, and every sample is read."""
    if a is None or a.flags.writeable:
        return None
    key = id(a)
    held = _bounds.get(key)
    if held is None or held[0]() is not a:
        room = np.full(_dll.kernel_bounds_size(a.shape[0]), 2 ** 64 - 1, np.uint64)
        # the array's id can be used again only after this has run
        held = _bounds[key] = weakref.ref(a, lambda _: _bounds.pop(key, None)), room
    return held[1]


def _ptr(a: np.ndarray, kind=C.c_double):
    return a.ctypes.data_as(C.POINTER(kind))


def _fixed(gpu, p, az, ds, tiles, fine):
    size = len(az) * len(ds)
    if not 0 < size <= 4_000_000:
        return None
    xy = np.empty((size, 2), np.float64)
    keys = np.empty((256, 3), np.int32)
    count = _dll.kernel_grid(C.byref(p), _ptr(az), len(az), _ptr(ds), len(ds),
                             _ptr(xy), _ptr(keys, C.c_int32), len(keys))
    if not count:
        return None
    return _sample_grid(gpu, p, xy, ds, tiles, fine, keys[:count].tolist())


def _sample_grid(gpu, p, xy, ds, tiles, fine, keys, cache=None, observers=1):
    global _gpu
    count = len(keys)
    table = (_Tile * count)()
    arrays = []
    for index, (kind, i, j) in enumerate(keys):
        a = tiles.tile(i, j) if kind == COARSE else fine.chunk((i, j))
        if not _usable(a) or (a is not None and a.shape[0] > 46340):
            return None
        table[index] = _Tile(kind, i, j, 0 if a is None else a.shape[0], 0 if a is None else _DTYPES[a.dtype], None)
        arrays.append(a)
    if sum(a.nbytes for a in arrays if a is not None) > 384 * 1024**2:
        return None
    try:
        return gpu.run(xy, ds, table, arrays, p, cache, observers)
    except Exception as exc:
        log.warning("CUDA sampling failed, switching to Rust: %s", exc)
        _gpu = False
        try:
            gpu.release()
        except Exception:
            log.debug("CUDA cleanup failed", exc_info=True)
        return None


def area_sampler():
    # The normal auto trial must have succeeded before enabling this path.
    return sampler() if _mode == "cuda" or _selected else None


def area_fixed(gpu, cache, compiled, spots, az, ds, floor, fine_deg, pool, threads, gate):
    """One observer per row. Stream consecutive azimuths for all observers in each launch."""
    tiles, fine, offset = compiled
    az = np.ascontiguousarray(az, np.float64)
    ds = np.ascontiguousarray(ds, np.float64)
    count, n = len(spots), len(ds)
    if not count or not n or not len(az) or count * n > 4_000_000 or count * len(az) * n > 1 << 27:
        return None
    width = min(len(az), 4_000_000 // (count * n))
    result = np.empty((count, len(az), n), np.float64)
    params = [_Params(lat, lon, 0., floor, offset, 0.,
                      fine.max_km * 1000 if fine is not None else -1., fine_deg,
                      fine.step if fine is not None else 1.) for lat, lon in spots]
    workers = min(threads, count) if pool else 1
    distances = _ptr(ds)

    def prepare(start):
        directions = az[start:start + width]
        angles_ptr = _ptr(directions)
        size = len(directions) * n
        xy = np.empty((count * size, 2), np.float64)

        def fill(worker):
            found = {}
            keys = np.empty((256, 3), np.int32)
            key_ptr = _ptr(keys, C.c_int32)
            with gate:
                for row in range(worker, count, workers):
                    used = _dll.kernel_grid(C.byref(params[row]), angles_ptr, len(directions), distances, n,
                                            _ptr(xy[row*size:]), key_ptr, len(keys))
                    if not used:
                        return None
                    for key in keys[:used].tolist():
                        found[tuple(key)] = None
            return found

        futures = [pool.submit(fill, i) for i in range(workers)] if pool else []
        return xy, futures, fill

    pending = prepare(0)
    for start in range(0, len(az), width):
        xy, futures, fill = pending
        keys = {}
        for group in ([f.result() for f in futures] if pool else [fill(0)]):
            if group is None:
                return None
            keys.update(group)
        if len(keys) > 256:
            return None
        # Let Rust compute the next coordinates during the current GPU transfer.
        if start + width < len(az):
            pending = prepare(start + width)
        heights = _sample_grid(gpu, params[0], xy, ds, tiles, fine, keys, cache, count)
        if heights is None:
            return None
        result[:, start:start + width] = heights.reshape(count, -1, n)
    return result


def _same(a, b):
    return a is not None and b is not None and len(a) == len(b) and all(
        x.tobytes() == y.tobytes() if isinstance(x, np.ndarray) else x == y for x, y in zip(a, b))


def angles(tiles, lat, lon, h_obs, az, ds, **kwargs):
    """Auto tests a warm batch once. Other threads keep tracing on Rust during the trial."""
    global _selected, _gpu
    args = tiles, lat, lon, h_obs, az, ds
    if kwargs.get("fixed") is not None:
        return _angles(None, *args, **kwargs)
    gpu = sampler()
    if gpu is None or _mode == "cuda" or _selected:
        return _angles(gpu, *args, **kwargs)
    if not 65536 <= len(az) * len(ds) <= 4_000_000 or not _trial.acquire(False):
        return _angles(None, *args, **kwargs)
    try:
        reference = _angles(None, *args, **kwargs)  # load any missing tiles before timing
        if reference is None:
            return None
        before = gpu.calls
        start = time.perf_counter()
        candidate = _angles(gpu, *args, **kwargs)
        middle = time.perf_counter()
        if gpu.calls == before or not _same(reference, candidate):
            log.warning("CUDA trial skipped or unequal, keeping Rust")
        else:
            cpu_start = time.perf_counter()
            _angles(None, *args, **kwargs)
            rust_s, cuda_s = time.perf_counter() - cpu_start, middle - start
            _selected = cuda_s < rust_s * 0.85
            log.info("Terrain trial CUDA %.4fs Rust %.4fs, using %s", cuda_s, rust_s,
                     "CUDA + Rust" if _selected else "Rust")
        if not _selected and _gpu:
            _gpu = False
            gpu.release()
        return reference
    finally:
        _trial.release()


def _angles(gpu, tiles, lat: float, lon: float, h_obs: float, az, ds, *, floor: float, reff: float, sea_offset: float,
           fine, fine_deg: float, kalt, kref, refine: bool, peaks: int, samples: int, reach: int, compact: bool = False,
           fixed=None):
    """(best angle, distance, height, alternates, lowest heights) as terrain._angles gives them, from the terrain in
    `tiles` (a terrain.Tiles) and `fine` (its FineTiles or None). None where this can't compute them (an array of
    a type it doesn't read)."""
    az = np.ascontiguousarray(az, np.float64)
    ds = np.ascontiguousarray(ds, np.float64)
    kalt = np.ascontiguousarray(kalt, np.float64)
    kref = np.ascontiguousarray(kref, np.float64)
    na, nk = len(az), len(kalt)
    best_a, best_d, best_h, low = (np.zeros(na) for _ in range(4))
    alt_d, alt_h = np.zeros((na, nk)), np.zeros((na, nk))
    alt_n, need = np.zeros(na, np.int32), np.zeros(3, np.int32)
    params = _Params(lat, lon, h_obs, floor, sea_offset, reff,
                     fine.max_km * 1000 if fine is not None else -1.0, fine_deg, fine.step if fine is not None else 1.0,
                     peaks, samples, reach, int(refine))
    if gpu:
        fixed = _fixed(gpu, params, az, ds, tiles, fine)
    if fixed is not None:
        if fixed.dtype != np.float64 or fixed.size != na * len(ds) or not fixed.flags.c_contiguous:
            raise ValueError("invalid fixed terrain samples")
        params.fixed = fixed.ctypes.data
    table, bounds = (_Tile * 16)(), (C.c_void_p * 16)()
    held = []                                  # the arrays the table points into, alive until the call returns
    have, done = set(), 0
    while True:
        done = _dll.kernel_angles(C.byref(params), table, bounds, len(held), _ptr(az), na, done, _ptr(ds), len(ds), _ptr(kalt),
                                  nk, _ptr(kref), len(kref), _ptr(best_a), _ptr(best_d), _ptr(best_h), _ptr(alt_d),
                                  _ptr(alt_h), _ptr(alt_n, C.c_int32), _ptr(low), _ptr(need, C.c_int32))
        if done >= na:
            break
        key = (int(need[0]), int(need[1]), int(need[2]))
        if key in have:
            raise RuntimeError(f"terrain kernel asked twice for {key}")
        have.add(key)
        kind, k0, k1 = key
        a = tiles.tile(k0, k1) if kind == COARSE else fine.chunk((k0, k1))
        if not _usable(a):
            return None
        if len(held) == len(table):
            bigger = (_Tile * (2 * len(table)))()
            C.memmove(bigger, table, C.sizeof(table))
            table = bigger
            bounds = (C.c_void_p * len(table))(*bounds)
        table[len(held)] = _Tile(kind, k0, k1, 0 if a is None else a.shape[0], 0 if a is None else _DTYPES[a.dtype],
                                 None if a is None else a.ctypes.data)
        room = _bounds_of(a)
        bounds[len(held)] = None if room is None else room.ctypes.data
        held.append((a, room))
    if compact:
        # Pack each main crest followed by its alternatives. Don't retain the
        # worst-case (azimuths x coefficients) scratch arrays across observers.
        first = np.arange(na) + np.cumsum(alt_n) - alt_n
        count = int(alt_n.sum())
        if not count:
            return best_a, best_d, best_h, first, low
        d, h = np.empty(na + count), np.empty(na + count)
        d[first], h[first] = best_d, best_h
        rows = np.repeat(np.arange(na), alt_n)
        col = np.arange(count) - (first[rows] - rows)
        dest = first[rows] + col + 1
        d[dest], h[dest] = alt_d[rows, col], alt_h[rows, col]
        return best_a, d, h, first, low
    if not nk:
        return best_a, best_d, best_h, [], low
    alts = [[(float(alt_d[r, k]), float(alt_h[r, k])) for k in range(alt_n[r])] for r in range(na)]
    return best_a, best_d, best_h, alts, low
