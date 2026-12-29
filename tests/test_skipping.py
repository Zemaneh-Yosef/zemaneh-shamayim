"""Rays that skip terrain too low to matter (native/src/lib.rs, trace) give what reading every sample gives, to the
last bit, and ask for the same tiles. Arrays that can be written to are never skipped over: the same terrain is traced
both ways. Synthetic, without network."""
import unittest
from unittest.mock import patch

from test_kernel import kernel, np, terrain
from zemaneh_shamayim.terrain import dem_layers, sea

N, FINE_N = 1201, 361
STEP = dem_layers.FINE_CHUNK_DEG / (FINE_N - 1)


class Fine(dem_layers.FineTiles):
    def __init__(self, make, max_km):
        self.make, self.max_km, self.step, self.n = make, max_km, STEP, FINE_N
        self.made, self.asked = {}, set()

    def chunk(self, k):
        self.asked.add(k)
        if k not in self.made:
            self.made[k] = self.make(k)
        return self.made[k]


class Made(terrain.Tiles):
    def __init__(self, make):
        self.make, self.made, self.asked = make, {}, set()

    def tile(self, i, j):
        self.asked.add((i, j))
        if (i, j) not in self.made:
            self.made[i, j] = self.make((i, j))
        return self.made[i, j]


def rough(seed, kind, n, dtype, holes):
    """Terrain by square: hills, spikes, plains of one height (ties), a coast, a hollow under the sea, or nothing."""
    def make(key):
        rng = np.random.default_rng([seed, key[0] + 5000, key[1] + 5000, n])
        x = np.linspace(0, 1, n)
        style = kind if kind != "mixed" else rng.choice(["hills", "spikes", "plain", "coast", "hollow", "none"])
        if style == "none":
            return None
        a = 300 + 250 * np.sin(rng.uniform(5, 60) * x)[None, :] * np.cos(rng.uniform(5, 60) * x)[:, None]
        if style == "hills":
            a += rng.normal(0, 10, a.shape)
        elif style == "spikes":
            a = np.full(a.shape, 40.)
            a[tuple(rng.integers(0, n, (2, 400)))] = rng.uniform(100, 2500, 400)
        elif style == "plain":
            a = np.full(a.shape, 120.)
        elif style == "coast":
            a[:, : n // 2] = 0
        elif style == "hollow":
            a -= 700
        a = np.rint(a).astype(dtype) if dtype == np.int16 else a.astype(dtype)
        if holes:
            a[rng.random(a.shape) < 0.002] = np.nan
            i, j = rng.integers(0, n - 60, 2)
            a[i:i + 60, j:j + 60] = np.nan
        return a
    return make


@unittest.skipUnless(kernel.available(), "requires the release Rust library")
class Skipping(unittest.TestCase):
    def trace(self, tiles, fine, writeable, call, offset):
        """(results, tiles asked for, bounds worked out)"""
        for part in (tiles, fine):
            if part is not None:
                part.asked = set()
                for a in part.made.values():
                    if a is not None:
                        a.flags.writeable = writeable
        tiles.fine = fine
        kernel._bounds.clear()
        make = tiles.make, fine and fine.make

        def frozen(f):
            def g(key):
                a = f(key)
                if a is not None:
                    a.flags.writeable = writeable
                return a
            return g
        tiles.make = frozen(make[0])
        if fine:
            fine.make = frozen(make[1])
        try:
            view = sea.AboveSea(tiles, offset) if offset else tiles
            out = call(view)
        finally:
            tiles.make = make[0]
            if fine:
                fine.make = make[1]
        used = 0
        for part in (tiles, fine):
            for a in (part.made.values() if part is not None else ()):
                held = kernel._bounds.get(id(a))
                if a is not None and held and held[0]() is a:
                    used += int((held[1] != 2 ** 64 - 1).sum())
        return out, (tiles.asked, fine.asked if fine else None), used

    def check(self, label, tiles, fine, call, offset=0.):
        with patch.object(kernel, "_mode", "rust"):
            every, asked, used = self.trace(tiles, fine, True, call, offset)
            self.assertEqual(used, 0, label)
            quick, asked2, used = self.trace(tiles, fine, False, call, offset)
        self.assertEqual(asked, asked2, label)
        for a, b in zip(every, quick, strict=True):
            if isinstance(a, list):
                self.assertEqual(a, b, label)
            else:
                self.assertEqual(a.tobytes(), b.tobytes(), label)
        return used

    def test_random_terrain(self):
        rng = np.random.default_rng(7)
        used = 0
        places = [(31.75, 35.22), (-33.95, -70.6), (0.003, -0.004), (10.5, 179.97), (-10.5, -179.98), (31.9999, 35.0001),
                  (69.6, 18.9), (78.9, 11.9), (83.5, -30.), (40.8, -73.73)]
        for case in range(60):
            kind = ("mixed", "hills", "spikes", "plain", "coast", "hollow")[case % 6]
            lat, lon = places[case % len(places)]
            dtype = (np.float32, np.int16)[case % 2]
            tiles = Made(rough(case, kind, N, dtype, holes=False))
            fine = None
            if case % 3:
                fine = Fine(rough(case, ("mixed", "hills")[case % 4 // 2], FINE_N, np.float32, holes=case % 5 != 0), 6.)
            ds = terrain.distance_steps(rng.choice([.05, 1., 3.]), rng.choice([8., 40., 120.]), near_step_m=fine and 30.,
                                        near_km=fine.max_km if fine else 0.)
            start = rng.uniform(0, 300)
            # wide enough to share a row, a few directions, and out of order
            az = (np.arange(start, start + 25, .1), np.arange(start, start + 2, .1),
                  rng.uniform(0, 360, 30))[case // 2 % 3]
            if case % 7 == 0:
                az = np.arange(start, start + 60, .1)
            eye = float(rng.choice([-250., 2., 60., 500., 1500.]))
            floor = float(rng.choice([0., 0., -400.]))
            offset = float(rng.choice([0., .65, -.3]))
            for alternates, refine in ((True, True), (False, True), (False, False)):
                used += self.check((case, kind, lat, lon, alternates, refine), tiles, fine, lambda t: terrain._angles(
                    t, lat, lon, eye, az, ds, floor=floor, alternates=alternates, refine=refine), offset)
        self.assertGreater(used, 10000)              # it did look at the terrain by square

    def test_numpy(self):
        """Read-only arrays against the numpy code too."""
        tiles = Made(rough(3, "hills", N, np.float32, holes=False))
        fine = Fine(rough(4, "hills", FINE_N, np.float32, holes=True), 4.)
        ds = terrain.distance_steps(1., 60., near_step_m=30., near_km=4.)
        az = np.arange(60, 75, .1)

        def call(t):
            return terrain._angles(t, 31.75, 35.22, 330., az, ds, alternates=True, refine=True)
        with patch.object(kernel, "_mode", "rust"):
            quick, _, used = self.trace(tiles, fine, False, call, 0.)
        self.assertGreater(used, 0)
        with patch.object(kernel, "_dll", None):
            slow = call(tiles)
        for a, b in zip(quick, slow, strict=True):
            np.testing.assert_allclose(np.concatenate([np.ravel(x) for x in a]) if isinstance(a, list) else a,
                                       np.concatenate([np.ravel(x) for x in b]) if isinstance(b, list) else b,
                                       rtol=1e-9, atol=1e-9)

    def test_bounds_go_with_their_array(self):
        a = np.zeros((9, 9), np.float32)
        self.assertIsNone(kernel._bounds_of(a))
        a.flags.writeable = False
        room, key = kernel._bounds_of(a), id(a)
        self.assertIs(kernel._bounds_of(a), room)
        del a
        self.assertNotIn(key, kernel._bounds)


if __name__ == "__main__":
    unittest.main()
