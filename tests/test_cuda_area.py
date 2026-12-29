"""Exercise area batching, scoped tile residency and CUDA fallback.

The orchestration tests run without NVIDIA libraries. Set ZMANIM_KERNEL=cuda
to additionally test tile replacement and device errors on real hardware.
"""
import contextlib
import ctypes as C
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from test_kernel import Hills, kernel, np, terrain


class AreaBatch(unittest.TestCase):
    def test_grouping(self):
        def grid(params, az, na, ds, n, xy, keys, capacity):
            p = C.cast(params, C.POINTER(kernel._Params)).contents
            for a in range(na):
                for d in range(n):
                    pos = 2*(a*n+d)
                    xy[pos], xy[pos+1] = p.lat + az[a], ds[d]
            keys[0], keys[1], keys[2] = 0, 31, 35
            return 1

        cache = {}
        spots = [(float(i), 35.) for i in range(200)]
        def sample(xy, ds, table, arrays, params, resident, observers):
            self.assertIs(cache, resident)
            self.assertEqual(len(table), 1)
            self.assertEqual(observers, len(spots))
            return xy[:, 0]*10 + xy[:, 1]

        gpu = Mock()
        gpu.run.side_effect = sample
        tiles = Mock()
        tiles.tile.return_value = None
        az, ds = np.arange(9.), np.arange(1., 4.)
        expected = np.arange(200)[:, None, None]*10 + az[None, :, None]*10 + ds
        with patch.object(kernel, "_dll", Mock(kernel_grid=grid)), ThreadPoolExecutor(3) as pool:
            for executor in (None, pool):
                answer = kernel.area_fixed(gpu, cache, (tiles, None, 0.), spots, az, ds, 0., .1,
                                           executor, 3, contextlib.nullcontext())
                np.testing.assert_array_equal(answer, expected)

    def test_invalid_height_buffer(self):
        with self.assertRaises(ValueError):
            kernel.angles(None, 31., 35., 10., [1., 2.], [5., 6.], floor=0., reff=1., sea_offset=0.,
                          fine=None, fine_deg=.1, kalt=(), kref=(), refine=False, peaks=0, samples=0,
                          reach=0, fixed=np.zeros(3))


@unittest.skipUnless(kernel._mode == "cuda", "requires ZMANIM_KERNEL=cuda")
class Hardware(unittest.TestCase):
    def test_new_search_reloads_changed_tile_and_failure_retries(self):
        gpu = kernel.sampler()
        self.assertIsNotNone(gpu)
        with tempfile.TemporaryDirectory() as folder:
            tiles = Hills(Path(folder), 36, np.int16)
            def build(mode):
                with patch.object(kernel, "_mode", mode):
                    return terrain.horizon_set(tiles, 31.5, 35.5, radius_km=.25, max_km=8, threads=3)

            first = build("cuda")
            self.assertGreaterEqual(first["candidates"], 16)
            self.assertGreater(gpu.reuses, 0)
            tiles.tile(31, 35)[:] = 11
            reference = build("rust")
            self.assertNotEqual(first, reference)
            uploads = gpu.uploads
            self.assertEqual(build("cuda"), reference)
            self.assertGreater(gpu.uploads, uploads)
            original = gpu.run
            def fail(xy, *args, **kwargs):
                if len(xy) > 100000:
                    raise RuntimeError("simulated device failure during area search")
                return original(xy, *args, **kwargs)
            with patch.object(kernel, "_gpu", gpu), patch.object(gpu, "run", fail):
                self.assertEqual(build("cuda"), reference)
                self.assertFalse(kernel._gpu)


if __name__ == "__main__":
    unittest.main()
