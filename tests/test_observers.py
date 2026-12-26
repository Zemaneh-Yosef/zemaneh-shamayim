"""Observer eligibility on the grid and before mosaic selection, without downloads."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from zemaneh_shamayim.areas import areas, build_areas
from zemaneh_shamayim.terrain import terrain
from zemaneh_shamayim.areas.observers import ObserverMask


def square(w, s, e, n):
    return [w, s, e, s, e, n, w, n, w, s]


class Ground:
    def ground_heights(self, y, x):
        return x * 1000

    def ground(self, y, x):
        return x * 1000


class ObserverTests(unittest.TestCase):
    def test_lookup_parity(self):
        polygons = [[square(0, 0, 4, 4), square(1, 1, 3, 3)], [square(5, 0, 6, 1)]]
        mask = ObserverMask(polygons)
        area = dict(bbox=[0, 0, 4, 6], polygons=polygons)
        xs = np.arange(-1, 7, .5)
        for y in np.arange(-1, 5, .5):
            np.testing.assert_array_equal(mask.row(y, xs), [areas.area_contains(area, y, x) for x in xs])

    def test_six_decimals(self):
        west = 2.123457
        coords = square(2.12345678, 1, 3, 2)
        ring = list(zip(coords[::2], coords[1::2]))
        unit = build_areas.Unit("id", "name", "town", 1, "test", [[ring]])
        result = build_areas.to_area(unit, 0)
        self.assertEqual(result["bbox"][1], west)
        self.assertEqual(result["polygons"][0][0][0], west)

    def test_higher_outsider_cannot_win_square_or_suppress_lower_peak(self):
        mask = ObserverMask([[square(0, 0, .0025, .004)], [square(.01, 0, .0125, .004)]])
        peaks, _ = terrain.peak_candidates(Ground(), 0, 0, bbox=[0, 0, .004, .015],
                                            step_deg=.001, observers=mask)
        np.testing.assert_allclose(sorted(x for _, x in peaks), [.002, .012])

    def test_no_dry_spot_inside_searches_the_box(self):
        class Shore(Ground):                                  # sea east of 0.002
            fine = None
            def ground_heights(self, y, x):
                return np.where(np.asarray(x) < .002, 5.0, -10.0)
            def ground(self, y, x):
                return 5.0
        seen = {}
        def stop(lat, lowest, base=None):
            raise InterruptedError
        def angles(tiles, spots, eyes, ds, floor=0.0):
            seen["spots"] = list(spots)
        box = dict(bbox=[0, 0, .003, .003], grid_m=100)
        with patch.object(terrain, "sun_azimuth_ranges", stop), patch.object(terrain, "angle_deg_fn", angles), \
                patch.object(terrain, "dem_step_deg", return_value=.001), patch.object(terrain, "steps_for", return_value=None):
            for polygons in (None, [[square(.0025, .0005, .003, .003)]]):
                with self.assertRaises(InterruptedError):
                    terrain.vantage_search(Shore(), .0015, .0015, polygons=polygons, **box)
                seen[polygons is None] = seen["spots"]
        self.assertTrue(seen[True])
        self.assertEqual(seen[True], seen[False])


if __name__ == "__main__":
    unittest.main()
