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

    def test_preserve_precision(self):
        west = 2.12345678
        coords = square(west, 1, 3, 2)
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

    def test_no_unqualified_centre(self):
        with patch.object(terrain, "candidate_grid", return_value=[(0, 0)]), patch.object(
                terrain, "peak_candidates", return_value=([], np.array([]))):
            with self.assertRaisesRegex(ValueError, "observer"):
                terrain.vantage_search(Ground(), 0, 0, bbox=[0, 0, .003, .003],
                                       polygons=[[square(.001, .001, .003, .003)]])


if __name__ == "__main__":
    unittest.main()
