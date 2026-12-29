"""The full tracer on the GPU skips terrain too low to matter (terrain/trace.cu). After Rust's corrections it must give
what the CPU gives when that reads every sample, to the last bit, and ask for the same tiles."""
import unittest

from test_kernel import kernel, np, terrain
from test_skipping import FINE_N, N, Fine, Made, rough


def uneven(shape, key, size):
    """Without ties, which Rust would decide."""
    return np.random.default_rng([key[0] + 5000, key[1] + 5000]).uniform(0, size, shape).astype(np.float32)


@unittest.skipUnless(kernel._mode == "cuda", "requires ZMANIM_KERNEL=cuda and the release Rust library")
class Skipping(unittest.TestCase):
    CASES = 60

    @classmethod
    def setUpClass(cls):
        from cuda_trace import Tracer
        cls.tracer = Tracer(kernel.sampler())

    def compare(self, label, tiles, fine, lat, lon, eye, az, ds, floor, offset, alternates, refine):
        opts = dict(floor=floor, sea_offset=offset, fine=fine, fine_deg=.1, reff=terrain.REFF,
                    kalt=terrain.K_ALTERNATES if alternates else (), kref=terrain.K_REFINE if alternates else (),
                    peaks=3, samples=81, reach=2, refine=refine, compact=False)
        asked = []
        for trace in (lambda *a, **k: kernel._angles(None, *a, **k), self.tracer.angles):
            for part in (tiles, fine):
                if part is not None:
                    part.asked = set()
            # the tiles can be written to, so the CPU reads every sample (test_skipping.py)
            asked.append((trace(tiles, lat, lon, eye, az, ds, **opts), tiles.asked, fine and fine.asked))
        (cpu, *want), (gpu, *got) = asked
        self.assertEqual(want, got, label)
        for name, a, b in zip(("angle", "distance", "height", "alternates", "lowest"), cpu, gpu, strict=True):
            if name == "alternates":
                self.assertEqual([list(x) for x in a], [list(x) for x in b], (label, name))
            else:
                np.testing.assert_array_equal(np.asarray(a).view(np.uint64), np.asarray(b).view(np.uint64),
                                              err_msg=str((label, name)))

    def test_random_terrain(self):
        rng = np.random.default_rng(11)
        # the last three are past the latitude where runs are judged, or reach past it
        places = [(31.75, 35.22), (-33.95, -70.6), (0.003, -0.004), (10.5, 179.97), (-10.5, -179.98),
                  (31.9999, 35.0001), (40.8, -73.73), (63.7, 20.3), (-59.9, 30.), (64.5, 20.), (78.9, 11.9), (83.5, -30.)]
        for case in range(self.CASES):
            kind = ("mixed", "hills", "spikes", "plain", "coast", "hollow", "hills")[case % 7]
            lat, lon = places[case % len(places)]
            tiles = Made(rough(case, kind, N, (np.float32, np.int16)[case % 2], holes=False))
            fine = None
            if case % 3:
                fine = Fine(rough(case, ("mixed", "hills")[case % 4 // 2], FINE_N, np.float32, holes=case % 5 != 0), 6.)
            ds = terrain.distance_steps(rng.choice([.05, 1., 3.]), rng.choice([8., 40., 120.]),
                                        near_step_m=fine and 30., near_km=fine.max_km if fine else 0.)
            start = rng.uniform(0, 300)
            az = np.arange(start, start + 25, .1) if case % 4 else rng.uniform(0, 360, 60)
            eye = float(rng.choice([-250., 2., 60., 500., 1500.]))
            floor = float(rng.choice([0., 0., -400.]))
            offset = float(rng.choice([0., .65, -.3]))
            for alternates, refine in ((True, True), (False, True), (False, False)):
                self.compare((case, kind, lat, lon, eye, floor, offset, alternates, refine), tiles, fine, lat, lon, eye,
                             az, ds, floor, offset, alternates, refine)
        # Rust decided the near ties, not everything
        self.assertLess(self.tracer.retraced, self.tracer.rays / 2)

    def test_gaps_between_fine_tiles(self):
        """Low fine terrain next to fine tiles that are missing or empty, where the coarse terrain is a wall along the
        border: the crest is in a run that crosses it."""
        def coarse(key):
            a = 40 + uneven((N, N), key, 1)
            for k in range(0, N, (N - 1) // 10):
                a[max(0, k - 2):k + 3] += 1500
                a[:, max(0, k - 2):k + 3] += 1500
            return a

        for gap in (None, np.nan):
            def make(key):
                if sum(key) % 2:
                    return 40 + uneven((FINE_N, FINE_N), key, 1)
                return None if gap is None else np.full((FINE_N, FINE_N), gap, np.float32)
            fine = Fine(make, 25.)
            ds = terrain.distance_steps(1., 40., near_step_m=30., near_km=25.)
            for eye in (60., 1500.):
                # without refinement there needn't be three peaks before anything is skipped
                for refine in (True, False):
                    before = self.tracer.retraced
                    self.compare((gap, eye, refine), Made(coarse), fine, 31.75, 35.25, eye, np.arange(0, 360, .5), ds,
                                 0., 0., True, refine)
                    self.assertLess(self.tracer.retraced - before, 360)      # of 720

    def test_sea_keeps_its_height(self):
        """Cells of exactly 0 aren't moved by the sea's offset: around them the order of heights changes."""
        def make(key):
            rng = np.random.default_rng([3, key[0] + 5000, key[1] + 5000])
            a = np.repeat(np.repeat(rng.choice([-.2, 0., .5], (31, 31)), 40, 0), 40, 1)[:N, :N]
            return np.where(a, a + uneven((N, N), key, .1), 0).astype(np.float32)

        ds = terrain.distance_steps(1., 40.)
        for offset in (.65, -.3):
            for eye in (-3., 2.):
                for refine in (True, False):
                    self.compare((offset, eye, refine), Made(make), None, 31.75, 35.22, eye, np.arange(0, 360, .5), ds,
                                 -400., offset, True, refine)


if __name__ == "__main__":
    unittest.main()
