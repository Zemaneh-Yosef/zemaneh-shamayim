"""Optional CUDA fixed-distance sampler. Imported lazily in the tracing worker only."""
import ctypes as C
from contextlib import contextmanager
from pathlib import Path
from threading import Lock

import numpy as np

from cuda.bindings import driver as drv, nvrtc


def check(result):
    status, *values = result
    if int(status):
        raise RuntimeError(str(status))
    return values[0] if values else None


def compile_kernel(trace=False):
    source = Path(__file__).with_name("heights.cu").read_bytes()
    if trace:
        source += b"\n" + Path(__file__).with_name("trace.cu").read_bytes()
    program = check(nvrtc.nvrtcCreateProgram(source, b"heights.cu", 0, [], []))
    try:
        options = [b"--fmad=false", b"--prec-div=true", b"--ftz=false"]
        try:
            check(nvrtc.nvrtcCompileProgram(program, len(options), options))
        except RuntimeError as exc:
            log = bytearray(check(nvrtc.nvrtcGetProgramLogSize(program)))
            check(nvrtc.nvrtcGetProgramLog(program, log))
            raise RuntimeError(log.decode()) from exc
        ptx = bytearray(check(nvrtc.nvrtcGetPTXSize(program)))
        check(nvrtc.nvrtcGetPTX(program, ptx))
        return check(drv.cuModuleLoadData(ptx))
    finally:
        nvrtc.nvrtcDestroyProgram(program)


class Sampler:
    def __init__(self):
        check(drv.cuInit(0))
        device = check(drv.cuDeviceGet(0))
        self.name = check(drv.cuDeviceGetName(128, device)).split(b"\0")[0].decode()
        self.context = check(drv.cuDevicePrimaryCtxRetain(device))
        check(drv.cuCtxPushCurrent(self.context))
        try:
            self.module = compile_kernel()
            self.fn = check(drv.cuModuleGetFunction(self.module, b"heights"))
        finally:
            drv.cuCtxPopCurrent()
        self.lock = Lock()
        self.calls = self.samples = 0
        self.uploads = self.upload_bytes = self.reuses = 0
        self.max_observers = self.max_profile_observers = 0
        self.area_lock = Lock()
        self.trace_batch = None  # injected only by the experimental tracing benchmark
        self.buffer = None
        self.capacity = 0

    def release(self):
        with self.lock:
            if int(drv.cuCtxPushCurrent(self.context)[0]):
                return  # A failed driver must not prevent CPU fallback.
            try:
                if self.buffer is not None:
                    drv.cuMemFree(self.buffer)
                    self.buffer, self.capacity = None, 0
            finally:
                drv.cuCtxPopCurrent()

    @contextmanager
    def resident(self):
        # One immutable snapshot per search. Never carry a tile into a later
        # request, even if the loader reuses a buffer or replaces a file.
        cache = {}
        with self.area_lock:
            try:
                yield cache
            finally:
                with self.lock:
                    if not int(drv.cuCtxPushCurrent(self.context)[0]):
                        try:
                            for arr, ptr in cache.values():
                                drv.cuMemFree(ptr)
                        finally:
                            drv.cuCtxPopCurrent()
                    cache.clear()

    def bind_tiles(self, table, arrays, cache, upload=None, *, limit=384 * 1024**2):
        for t, arr in zip(table, arrays):
            if arr is None:
                continue
            if cache is not None and id(arr) in cache:
                t.data = int(cache[id(arr)][1])
                self.reuses += 1
                continue
            if cache is None:
                t.data = upload(arr)
            else:
                if sum(a.nbytes for a, _ in cache.values()) + arr.nbytes > limit:
                    raise MemoryError("resident terrain exceeds the GPU cache budget")
                ptr = check(drv.cuMemAlloc(arr.nbytes))
                cache[id(arr)] = arr, ptr  # strong reference prevents id reuse
                check(drv.cuMemcpyHtoD(ptr, arr.ctypes.data, arr.nbytes))
                t.data = int(ptr)
            self.uploads += 1
            self.upload_bytes += arr.nbytes

    def run(self, xy, ds, table, arrays, p, cache=None, observers=1):
        # One transfer set at a time bounds VRAM use across worker threads.
        with self.lock:
            check(drv.cuCtxPushCurrent(self.context))
            offset = 0

            def allocate(size):
                nonlocal offset
                pos = offset
                offset += (size + 255) & ~255
                if offset > self.capacity:
                    raise MemoryError("CUDA staging buffer exceeded")
                return int(self.buffer) + pos

            def upload(arr):
                ptr = allocate(arr.nbytes)
                check(drv.cuMemcpyHtoD(ptr, arr.ctypes.data, arr.nbytes))
                return ptr

            try:
                required = 0 if cache is not None else sum(a.nbytes for a in arrays if a is not None)
                required += xy.nbytes + ds.nbytes + C.sizeof(table) + len(xy)*8 + 256*(len(arrays)+4)
                if required > self.capacity:
                    if self.buffer is not None:
                        check(drv.cuMemFree(self.buffer))
                        self.buffer, self.capacity = None, 0
                    capacity = (required + 16777215) & ~16777215
                    self.buffer = check(drv.cuMemAlloc(capacity))
                    self.capacity = capacity
                self.bind_tiles(table, arrays, cache, upload)
                out = np.empty(len(xy), np.float64)
                dest = allocate(out.nbytes)
                args = [C.c_void_p(int(a)) for a in (upload(xy), upload(ds),
                        upload(np.frombuffer(table, np.uint8)), dest)]
                args.extend(C.c_int(i) for i in (len(out), len(ds), len(arrays)))
                args.extend(C.c_double(v) for v in (p.fine_within_m, p.fine_deg, p.fine_step,
                                                   p.sea_offset, p.floor))
                params = np.array([C.addressof(a) for a in args], dtype=np.uintp)
                check(drv.cuLaunchKernel(self.fn, (len(out)+255)//256, 1, 1, 256, 1, 1, 0, 0,
                                         params.ctypes.data, 0))
                check(drv.cuMemcpyDtoH(out.ctypes.data, dest, out.nbytes))
                if not np.isfinite(out).all():
                    raise ValueError("invalid CUDA height")
                self.calls += 1
                self.samples += len(out)
                self.max_observers = max(self.max_observers, observers)
                if len(xy) // (len(ds) * observers) > 4:
                    self.max_profile_observers = max(self.max_profile_observers, observers)
                return out
            finally:
                drv.cuCtxPopCurrent()
