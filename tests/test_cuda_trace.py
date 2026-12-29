"""Hardware regression tests for the optional full tracer. No network access."""
import tempfile
import unittest
from pathlib import Path

from test_kernel import Hills, kernel, np, terrain, write_fine


@unittest.skipUnless(kernel._mode == "cuda", "requires ZMANIM_KERNEL=cuda and the release Rust library")
class FullTrace(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from cuda_trace import Tracer
        cls.tracer = Tracer(kernel.sampler())

    def check_site(self, tiles, lat, lon, floor, offset, ds=None, az=None):
        if az is None:
            az = np.arange(0., 360., .5)
        if ds is None:
            ds = terrain.distance_steps(1., 25.)
        opts = dict(floor=floor, sea_offset=offset, fine=tiles.fine, fine_deg=.1, reff=terrain.REFF,
                    kalt=terrain.K_ALTERNATES, kref=terrain.K_REFINE, peaks=3, samples=81,
                    reach=2, refine=True, compact=True)
        args = (tiles, lat, lon, tiles.ground(lat, lon)+1.8, az, ds)
        expected = kernel._angles(None, *args, **opts)
        actual = self.tracer.angles(*args, **opts)
        for label, rust, gpu in zip(("angle", "distance", "height", "index", "minimum"), expected, actual):
            self.assertEqual(rust.shape, gpu.shape)
            np.testing.assert_array_equal(rust.view(np.uint64), gpu.view(np.uint64), err_msg=label)

    def test_antimeridian(self):
        with tempfile.TemporaryDirectory() as folder:
            self.check_site(Hills(Path(folder), 181, np.float32), -.01, 179.98, -10., .65)

    def test_fine_holes(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            tiles = Hills(root / "tiles", 36, np.int16)
            tiles.fine = write_fine(root, 31.75, 35.22)
            self.check_site(tiles, 31.75, 35.22, 0., .65)

    def test_variable_length_and_global_workspace(self):
        with tempfile.TemporaryDirectory() as folder:
            tiles = Hills(Path(folder), 36, np.int16)
            for count in (1152, 1153, 1554, 8192, 100001):
                with self.subTest(samples=count):
                    az = np.linspace(60., 120., 900 if count == 8192 else 16)
                    before = self.tracer.global_launches
                    self.check_site(tiles, 31.75, 35.22, 0., .65, np.linspace(1000., 25000., count), az)
                    if count == 8192:
                        # 900 rays require more than one 128 MiB scratch allocation.
                        self.assertGreaterEqual(self.tracer.global_launches - before, 3)


if __name__ == "__main__":
    unittest.main()
