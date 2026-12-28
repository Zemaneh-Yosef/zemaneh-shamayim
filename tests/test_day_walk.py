#!/usr/bin/env python3
"""min_km up to a day's walk (serve.MAX_MIN_KM): the value asked for is kept, and a nearer hill is left out. No network."""
import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from zemaneh_shamayim import common  # noqa: E402
from zemaneh_shamayim.server import serve  # noqa: E402
from zemaneh_shamayim.terrain import terrain  # noqa: E402


class Horizons:
    cfg = {"max_radius_km": 3, "min_grid_m": 50, "eye_m": 1.8, "min_km": 1, "day_walk_km": 38.4, "max_km": 150}


def params(**q):
    return serve.Horizons.params(Horizons(), {k: [str(v)] for k, v in {"lat": 40, "lon": -74, **q}.items()})


class TwoRidges:
    """Flat land at 10 m with a 300 m ridge 20 km east and an 800 m one 60 km east of 0 N, 0 E."""
    fine = None
    sea_tiles = set()

    def ground_heights(self, lat, lon):
        km = np.asarray(lon) * terrain.M_PER_DEG / 1000
        return np.where(abs(km - 20) < 1, 300.0, np.where(abs(km - 60) < 1, 800.0, 10.0))

    def ground(self, lat, lon):
        return float(self.ground_heights(lat, lon))

    heights = ground_heights


class DayWalk(unittest.TestCase):
    def test_limits(self):
        self.assertEqual(params(min_km=38.4)["min_km"], 38.4)
        self.assertEqual(params(min_km=500)["min_km"], serve.MAX_MIN_KM)
        self.assertEqual(params()["min_km"], 1)

    def test_day_by_name(self):
        self.assertEqual(params(min_km="day"), params(min_km=38.4))          # one stored answer, however it is asked for
        old = Horizons.cfg
        try:
            Horizons.cfg = {**old, "day_walk_km": 46.1}
            self.assertEqual(params(min_km="day")["min_km"], 46.1)
            Horizons.cfg = {**old, "day_walk_km": 90}
            self.assertEqual(params(min_km="day")["min_km"], serve.MAX_MIN_KM)
        finally:
            Horizons.cfg = old
        self.assertEqual(common.DEFAULT_CONFIG["terrain"]["day_walk_km"], 38.4)
        with self.assertRaises(ValueError):
            params(min_km="week")

    def test_nearer_ridge_disregarded(self):
        for min_km, want in ((1.0, 20), (38.4, 60)):
            hz = terrain.horizon_for_point(TwoRidges(), 0.0, 0.0, min_km=min_km, sides=("sunrise",),
                                           az_ranges={"sunrise": (89.5, 90.5)})
            for q in hz["sunrise"]:
                self.assertAlmostEqual(q["distanceKm"], want, delta=1.1)


if __name__ == "__main__":
    unittest.main()
