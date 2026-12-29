"""Benchmark-only tracer. No implicit CPU fallback or deployment to the API."""
import ctypes as C
from contextlib import contextmanager

import numpy as np

from zemaneh_shamayim.terrain import dem_layers, kernel, terrain
from zemaneh_shamayim.terrain.cuda_sampler import drv, check, compile_kernel


@contextmanager
def device(gpu):
    with gpu.lock:
        check(drv.cuCtxPushCurrent(gpu.context))
        try:
            yield
        finally:
            drv.cuCtxPopCurrent()


WORKSPACE_MB = 256


def split(ds, within):
    """Where each run of steps starts, and the end: at most 16 steps and 2.5 km, on one side of the fine data's reach
    (as native/src/lib.rs has them)."""
    out, start = [0], 0
    for s in range(1, len(ds)):
        if s - start == 16 or ds[s] - ds[start] > 2500. or (ds[s] <= within) != (ds[start] <= within):
            out.append(s)
            start = s
    return np.array([*out, len(ds)], np.int32)


class Tracer:
    def __init__(self, gpu):
        self.gpu = gpu
        self.keys = {}
        self.cache = None
        self.correct = True
        self.launches = 0
        self.retraced = self.rays = 0
        with device(gpu):
            self.module = compile_kernel(True)
            self.fn = check(drv.cuModuleGetFunction(self.module, b"trace"))
            self.squares = check(drv.cuModuleGetFunction(self.module, b"bounds"))
        self.resample = kernel._dll.kernel_resample
        self.resample.restype = C.c_bool
        self.resample.argtypes = [C.POINTER(kernel._Params), C.POINTER(kernel._Tile), C.c_size_t,
                                  C.c_void_p, C.c_size_t, C.c_void_p, C.c_size_t]
        if (terrain.REFINE_PEAKS, terrain.REFINE_SAMPLES, terrain.REFINE_REACH) != (3, 81, 2):
            raise ValueError("unexpected refinement settings")
        if len(terrain.K_ALTERNATES) != 23 or terrain.K_REFINE != terrain.K_ALTERNATES[::2]:
            raise ValueError("unexpected coefficient grid")

    def bounds(self, table, cache):
        """The lowest and highest heights by square of each tile, made on the GPU and kept with it."""
        out = np.zeros(max(1, len(table)), np.uint64)
        tiles = None
        for q, t in enumerate(table):
            if not t.data:
                continue
            key = "bounds", t.data
            if key not in cache:
                small = (t.n - 1 + 7) // 8
                large = (small + 3) // 4
                size = 8 * (small**2 + large**2)
                ptr = check(drv.cuMemAlloc(size))
                cache[key] = np.empty(0), ptr       # freed with the tiles (Sampler.resident)
                if tiles is None:
                    raw = np.frombuffer(table, np.uint8)
                    tiles = check(drv.cuMemAlloc(raw.nbytes))
                    check(drv.cuMemcpyHtoD(tiles, raw.ctypes.data, raw.nbytes))
                for level, side in enumerate((small, large)):
                    args = [C.c_void_p(int(tiles)), C.c_int(q), C.c_void_p(int(ptr)), C.c_int(level)]
                    params = np.array([C.addressof(v) for v in args], dtype=np.uintp)
                    check(drv.cuLaunchKernel(self.squares, (side*side + 255)//256, 1, 1, 256, 1, 1, 0, 0,
                                             params.ctypes.data, 0))
            out[q] = int(cache[key][1])
        if tiles is not None:
            check(drv.cuMemFree(tiles))
        return out

    def batch(self, cache, compiled, spots, eyes, az, ds, floor, profiles, refine=None):
        if cache is not self.cache:
            self.cache, self.keys = cache, {}
        tiles, fine, offset = compiled
        if refine is None:
            refine = profiles
        if not len(ds) or not np.isfinite(ds).all() or ds[0] <= 0 or np.any(np.diff(ds) <= 0) or not len(az):
            raise ValueError("unsupported distance grid")
        az = np.ascontiguousarray(az, np.float64)
        ds = np.ascontiguousarray(ds, np.float64)
        obs = np.ascontiguousarray(np.column_stack((spots, eyes)), np.float64)
        nk = 23 if profiles else 0
        cfg = np.array([fine.max_km*1000 if fine else -1., dem_layers.FINE_CHUNK_DEG,
                        fine.step if fine else 1., offset, floor, terrain.REFF, 1./(2*terrain.REFF),
                        *((1.-k)/(2*terrain.R_EARTH) for k in terrain.K_ALTERNATES)], dtype=np.float64)
        if cfg[1] < .1:
            raise ValueError("unsupported fine tile key size")
        rows = np.empty((len(obs), len(az), 5+2*nk), np.float64)
        # Discover the working set with the first observer, then retry any
        # launch that encounters a new tile. Never substitute zeros for unknown land.
        start = 0
        while start < len(obs):
            end = min(len(obs), start + (1 if not self.keys else max(1, 65000//len(az))))
            table = (kernel._Tile * len(self.keys))()
            arrays = list(self.keys.values())
            for t, (key, arr) in zip(table, self.keys.items()):
                t.kind, t.k0, t.k1 = key
                if arr is not None:
                    t.n, t.dtype, t.data = len(arr), kernel._DTYPES[arr.dtype], arr.ctypes.data
            with device(self.gpu):
                dev_table = (kernel._Tile * len(table)).from_buffer_copy(table)
                self.gpu.bind_tiles(dev_table, arrays, cache, limit=768 * 1024**2)
                squares = self.bounds(dev_table, cache)
                missing = self.launch(obs[start:end], az, ds, cfg, dev_table, squares, rows[start:end], refine, nk)
            if not missing.any():
                start = end
                continue
            for key in missing[missing != 0].tolist():
                kind, i, j = (key >> 24)-1, ((key >> 12) & 4095)-2048, (key & 4095)-2048
                if (kind, i, j) in self.keys or kind not in (0, 1) or len(self.keys) >= 256:
                    raise RuntimeError("invalid GPU terrain request")
                arr = tiles.tile(i, j) if kind == 0 else fine.chunk((i, j))
                if not kernel._usable(arr) or (arr is not None and len(arr)>46340):
                    raise ValueError("unsupported tile")
                self.keys[kind, i, j] = arr
        if not np.isfinite(rows).all() or (rows[:,:,1] <= 0).any():
            raise ArithmeticError("bad CUDA output")
        self.gpu.samples += len(obs)*len(az)*len(ds)
        self.gpu.max_observers = max(self.gpu.max_observers, len(obs))
        if profiles:
            self.gpu.max_profile_observers = max(self.gpu.max_profile_observers, len(obs))
        self.rays += len(obs)*len(az)
        if self.correct:
            for row, (lat, lon, eye) in zip(rows, obs):
                retry = np.flatnonzero(row[:, 3] < 0.)
                row[retry, 3] = 0.
                p = kernel._Params(lat, lon, eye, floor, offset, cfg[5], *cfg[:3])
                if not self.resample(C.byref(p), table, len(table), az.ctypes.data, len(az),
                                     row.ctypes.data, row.shape[1]):
                    raise RuntimeError("a selected sample required a different CPU tile")
                if len(retry):
                    self.retraced += len(retry)
                    a, d, h, alts, low = kernel._angles(
                        None, tiles, lat, lon, eye, az[retry], ds, floor=floor, reff=terrain.REFF,
                        sea_offset=offset, fine=fine, fine_deg=cfg[1], refine=refine,
                        kalt=terrain.K_ALTERNATES if profiles else (),
                        kref=terrain.K_REFINE if profiles else (), peaks=3, samples=81, reach=2)
                    row[retry] = 0.
                    row[retry, 0], row[retry, 1], row[retry, 2], row[retry, 4] = a, d, h, low
                    for i, pairs in zip(retry, alts):
                        if pairs:
                            row[i, 5:5+len(pairs)*2] = np.ravel(pairs)
        return rows

    def launch(self, obs, az, ds, cfg, table, squares, rows, refine, nk):
        missing = np.zeros(4096, np.uint32)
        runs = split(ds, cfg[0])
        run_of = np.repeat(np.arange(len(runs) - 1, dtype=np.int32), np.diff(runs))
        inputs = [obs, az, ds, cfg, np.frombuffer(table, np.uint8), missing, runs, run_of, squares]
        # trace.cu: PAD and Cubic hold to here
        quick = int(np.abs(obs[:, 0]).max() + np.degrees(ds[-1] / terrain.R_EARTH) < 65.)
        rays = len(obs)*len(az)
        extra = (15 if nk else 3)*81 if refine else 0
        nr = len(runs) - 1
        capacity = len(ds) + extra
        # as laid out in trace.cu
        per_ray = (max(nr, 15)*64 + nr*28 + capacity*32 + len(ds)*12 + 15) & ~15
        # Reuse a bounded pool across launches.
        blocks = min(rays, max(1, (WORKSPACE_MB << 20)//per_ray))
        scratch = blocks*per_ray
        needed = rows.nbytes + sum(a.nbytes for a in inputs) + 11*256 + scratch
        gpu = self.gpu
        if gpu.capacity < needed:
            if gpu.buffer is not None:
                check(drv.cuMemFree(gpu.buffer))
                gpu.buffer, gpu.capacity = None, 0
            size = (needed + 16777215) & ~16777215
            gpu.buffer = check(drv.cuMemAlloc(size))
            gpu.capacity = size
        ptr = int(gpu.buffer)
        args = []
        for arr in inputs:
            args.append(C.c_void_p(ptr))
            if arr.nbytes:
                check(drv.cuMemcpyHtoD(ptr, arr.ctypes.data, arr.nbytes))
            ptr += (arr.nbytes+255) & ~255
        args.append(C.c_void_p(ptr))
        check(drv.cuMemsetD8(ptr, 0, rows.nbytes))
        args.extend(C.c_int(v) for v in (len(table), len(az), len(ds), nr, refine, nk, rows.shape[-1],
                                        quick, per_ray))
        first = C.c_int()
        args.extend([C.c_void_p((ptr+rows.nbytes+255) & ~255), first])
        params = np.array([C.addressof(v) for v in args], dtype=np.uintp)
        for start in range(0, rays, blocks):
            first.value = start
            check(drv.cuLaunchKernel(self.fn, min(blocks, rays-start), 1, 1, 128, 1, 1, 0, 0,
                                     params.ctypes.data, 0))
            gpu.calls += 1
            self.launches += 1
        check(drv.cuMemcpyDtoH(missing.ctypes.data, args[5].value, missing.nbytes))
        if not missing.any():
            check(drv.cuMemcpyDtoH(rows.ctypes.data, ptr, rows.nbytes))
        return missing

    def angles(self, tiles, lat, lon, h_obs, az, ds, **kw):
        row = kw.get("fixed")
        if row is None:
            with self.gpu.resident() as cache:
                row = self.batch(cache, (tiles, kw["fine"], kw["sea_offset"]), [(lat,lon)], [h_obs],
                                 az, ds, kw["floor"], bool(kw["kalt"]), kw["refine"])[0]
        a, d, h, _, low = row[:,:5].T
        if not kw["kalt"]:
            return a, d, h, [], low
        if kw["compact"]:
            distances, heights = row[:,1::2], row[:,2::2]
            keep = distances > 0
            keep[:,1] = False
            counts = keep.sum(axis=1)
            return a, distances[keep], heights[keep], np.cumsum(counts)-counts, low
        alts = [[(float(x), float(y)) for x,y in zip(r[5::2],r[6::2]) if x] for r in row]
        return a, d, h, alts, low
