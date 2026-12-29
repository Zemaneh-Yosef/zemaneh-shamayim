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
from pathlib import Path

import numpy as np

log = logging.getLogger("terrain")

VERSION = 1                     # of native/src/lib.rs: a library built from other code is not used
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
               [(name, C.c_int32) for name in ("peaks", "samples", "reach", "refine")]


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
    dll.kernel_angles.restype = C.c_size_t
    dll.kernel_angles.argtypes = [C.POINTER(_Params), C.POINTER(_Tile), C.c_size_t, d, C.c_size_t, C.c_size_t, d,
                                  C.c_size_t, d, C.c_size_t, d, C.c_size_t, d, d, d, d, d, i, d, i]
    return dll


_dll = _load()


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


def _ptr(a: np.ndarray, kind=C.c_double):
    return a.ctypes.data_as(C.POINTER(kind))


def angles(tiles, lat: float, lon: float, h_obs: float, az, ds, *, floor: float, reff: float, sea_offset: float,
           fine, fine_deg: float, kalt, kref, refine: bool, peaks: int, samples: int, reach: int, compact: bool = False):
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
    table = (_Tile * 16)()
    held = []                                  # the arrays the table points into, alive until the call returns
    have, done = set(), 0
    while True:
        done = _dll.kernel_angles(C.byref(params), table, len(held), _ptr(az), na, done, _ptr(ds), len(ds), _ptr(kalt),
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
        table[len(held)] = _Tile(kind, k0, k1, 0 if a is None else a.shape[0], 0 if a is None else _DTYPES[a.dtype],
                                 None if a is None else a.ctypes.data)
        held.append(a)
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
