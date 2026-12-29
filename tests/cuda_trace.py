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


class Tracer:
    def __init__(self, gpu):
        self.gpu = gpu
        self.keys = {}
        self.cache = None
        self.correct = True
        self.shared_launches = self.global_launches = 0
        self.retraced = self.rays = 0
        with device(gpu):
            self.module = compile_kernel(True)
            self.fn = check(drv.cuModuleGetFunction(self.module, b"trace"))
            device_id = check(drv.cuCtxGetDevice())
            maximum = check(drv.cuDeviceGetAttribute(
                drv.CUdevice_attribute.CU_DEVICE_ATTRIBUTE_MAX_SHARED_MEMORY_PER_BLOCK_OPTIN, device_id))
            static = check(drv.cuFuncGetAttribute(drv.CUfunction_attribute.CU_FUNC_ATTRIBUTE_SHARED_SIZE_BYTES,
                                                  self.fn))
            self.shared_bytes = max(0, maximum - static)
            if self.shared_bytes:
                check(drv.cuFuncSetAttribute(self.fn, drv.CUfunction_attribute.CU_FUNC_ATTRIBUTE_MAX_DYNAMIC_SHARED_SIZE_BYTES,
                                             self.shared_bytes))
        self.resample = kernel._dll.kernel_resample
        self.resample.restype = C.c_bool
        self.resample.argtypes = [C.POINTER(kernel._Params), C.POINTER(kernel._Tile), C.c_size_t,
                                  C.c_void_p, C.c_size_t, C.c_void_p, C.c_size_t]
        if (terrain.REFINE_PEAKS, terrain.REFINE_SAMPLES, terrain.REFINE_REACH) != (3, 81, 2):
            raise ValueError("unexpected refinement settings")
        if len(terrain.K_ALTERNATES) != 23 or terrain.K_REFINE != terrain.K_ALTERNATES[::2]:
            raise ValueError("unexpected coefficient grid")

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
                missing = self.launch(obs[start:end], az, ds, cfg, dev_table, rows[start:end], refine, nk)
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

    def launch(self, obs, az, ds, cfg, table, rows, refine, nk):
        missing = np.zeros(4096, np.uint32)
        inputs = [obs, az, ds, cfg, np.frombuffer(table, np.uint8), missing]
        rays = len(obs)*len(az)
        extra = (15 if nk else 3)*81 if refine else 0
        per_ray = (2*len(ds) + 3*extra)*8
        shared = per_ray if per_ray <= self.shared_bytes else 0
        # Reuse a bounded pool across launches if a ray exceeds shared memory.
        blocks = rays if shared else min(rays, max(1, (128 << 20)//per_ray))
        scratch = 0 if shared else blocks*per_ray
        needed = rows.nbytes + sum(a.nbytes for a in inputs) + 7*256 + scratch
        gpu = self.gpu
        if gpu.capacity < needed:
            if gpu.buffer is not None:
                check(drv.cuMemFree(gpu.buffer))
                gpu.buffer, gpu.capacity = None, 0
            capacity = (needed + 16777215) & ~16777215
            gpu.buffer = check(drv.cuMemAlloc(capacity))
            gpu.capacity = capacity
        ptr = int(gpu.buffer)
        args = []
        for arr in inputs:
            args.append(C.c_void_p(ptr))
            if arr.nbytes:
                check(drv.cuMemcpyHtoD(ptr, arr.ctypes.data, arr.nbytes))
            ptr += (arr.nbytes+255) & ~255
        args.append(C.c_void_p(ptr))
        check(drv.cuMemsetD8(ptr, 0, rows.nbytes))
        args.extend(C.c_int(v) for v in (len(table), len(az), len(ds), refine, nk, rows.shape[-1]))
        first = C.c_int()
        args.extend([C.c_void_p(0 if shared else ptr+rows.nbytes), first])
        params = np.array([C.addressof(v) for v in args], dtype=np.uintp)
        for start in range(0, rays, blocks):
            first.value = start
            check(drv.cuLaunchKernel(self.fn, min(blocks, rays-start), 1, 1, 128, 1, 1, shared, 0,
                                     params.ctypes.data, 0))
            gpu.calls += 1
            self.shared_launches += bool(shared)
            self.global_launches += not shared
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
