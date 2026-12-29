"""Bitwise comparisons of shared and independent CPU traces."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_kernel import Hills, kernel, np, terrain, write_fine


class OfflineThreads(unittest.TestCase):
    def test_idle_busy_and_unknown(self):
        with patch("zemaneh_shamayim.common.usable_cores", return_value=6), patch.object(
                kernel, "available", return_value=True), patch.object(kernel.os, "getloadavg", create=True) as load:
            load.return_value = (.2, .2, .2)
            self.assertEqual(kernel.offline_threads(), 6)
            load.return_value = (3., .2, .2)
            self.assertEqual(kernel.offline_threads(), 5)
            load.side_effect = OSError()
            self.assertEqual(kernel.offline_threads(), 5)

    def test_no_native_library(self):
        with patch.object(kernel, "_dll", None):
            self.assertEqual(kernel.offline_threads(), 1)


@unittest.skipUnless(kernel.available(), "requires the release Rust library")
class SharedGeometry(unittest.TestCase):
    def test_grid_changes_and_concurrent_observers(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(kernel, "_mode", "rust", create=True):
            root = Path(folder)
            tiles = Hills(root / "tiles", 36, np.int16)
            tiles.fine = write_fine(root, 31.75, 35.22)
            az = np.linspace(57., 119., 240)
            ds = terrain.distance_steps(1., 20.)
            self.assertGreater(len(az)*len(ds), 100000)

            def trace(case, split):
                lat, lon, eye, direction, distances = case
                def run(a):
                    return terrain._angles(tiles, lat, lon, eye, a, distances, floor=0.,
                                           refine=True, alternates=True)
                if not split:
                    return run(direction)
                # Small slices bypass the row cache. Preserve azimuth order and alternate lists.
                parts = [run(a) for a in np.array_split(direction, 4)]
                return [sum(group, []) if i == 3 else np.concatenate(group)
                        for i, group in enumerate(zip(*parts))]

            other_az = az.copy()
            other_ds = ds.copy()
            other_az[45] += .01
            other_ds[114] += 2.
            cases = [(31.75, 35.21+i*.001, 300.+i, az, ds) for i in range(6)]
            cases += [(31.75, 35.21, 300., other_az, ds), (31.75, 35.21, 300., az, other_ds),
                      (31.751, 35.21, 300., az, ds)]
            references = [trace(c, True) for c in cases]
            with ThreadPoolExecutor(5) as pool:
                results = list(pool.map(lambda c: trace(c, False), cases))
            for reference, result in zip(references, results):
                for a, b in zip(reference, result):
                    if isinstance(a, list):
                        self.assertEqual(a, b)
                    else:
                        self.assertEqual(a.tobytes(), b.tobytes())

            # Terrain is mutable even when the geometry is unchanged.
            tiles.tile(31, 35)[:] = 0
            tiles.fine = None
            changed = trace(cases[0], False)
            self.assertFalse(np.array_equal(changed[2], references[0][2]))
            self.assertTrue(np.all(changed[2] == 0))


if __name__ == "__main__":
    unittest.main()
