"""Which of an area's spots are sent (terrain.lowest_spots): those lowest for some refraction, counted from one
place. Hand-made horizons, without terrain or network.

    python3 tests/test_shortlist.py
"""
import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from zemaneh_shamayim.terrain import terrain

R = terrain.R_EARTH


def spot(lat, lon, *ridges, height=0.0, azimuths=(90.0,)):
    """A spot that sees these (km, elevation in degrees without refraction) ridges in every direction."""
    pts = [[km, height + km * 1000 * math.radians(deg) + (km * 1000) ** 2 / (2 * R)] for km, deg in ridges]
    entry = {"distanceKm": pts[0][0], "heightM": pts[0][1]}
    if pts[1:]:
        entry["alternates"] = pts[1:]
    return {"lat": lat, "lon": lon, "height": height, "sunrise": [{"azimuthDeg": a, **entry} for a in azimuths]}


def kept(spots):
    return sorted(terrain.lowest_spots(spots, "sunrise"))


class Shortlist(unittest.TestCase):
    def test_nearer_the_sun_wins_between_equal_horizons(self):
        west, east = spot(40, -74.02, (20, .5)), spot(40, -74.0, (20, .5))
        self.assertEqual(kept([west, east]), [1])
        for h in (west, east):
            h["sunrise"][0]["azimuthDeg"] = 270.0
        self.assertEqual(kept([west, east]), [0])

    def test_position_outweighs_a_slightly_lower_horizon(self):
        # 0.02 deg of longitude at 40 N turns the vertical by 0.0153 deg
        for lower, winner in ((.01, 1), (.02, 0)):
            self.assertEqual(kept([spot(40, -74.02, (20, .5 - lower)), spot(40, -74.0, (20, .5))]), [winner])

    def test_position_across_the_date_line(self):
        self.assertEqual(kept([spot(0, 179.99, (20, .5)), spot(0, -179.99, (20, .5))]), [1])

    def test_each_refraction_has_its_lowest(self):
        # a ray over 100 km is lifted more by strong refraction than one over 5 km
        near, far = spot(40, -74, (5, .5)), spot(40, -74, (100, .4))
        self.assertEqual(kept([near, far]), [0, 1])

    def test_alternates_count(self):
        # its far ridge overtakes the near one in an inversion, so there the second spot is the lower
        both, near = spot(40, -74, (5, .5), (100, .45)), spot(40, -74, (5, .51))
        self.assertEqual(kept([both, near]), [0, 1])

    def test_never_lowest_is_left_out(self):
        self.assertEqual(kept([spot(40, -74, (20, .5)), spot(40, -74, (20, .6))]), [0])

    def test_directions_won(self):
        azimuths = [89.9, 90.0, 90.1]
        a, b = (spot(40, -74, (20, .5), azimuths=azimuths) for _ in range(2))
        b["sunrise"][2]["heightM"] -= 50
        self.assertEqual(terrain.lowest_spots([a, b], "sunrise"), {0: [89.9, 90.0], 1: [90.1]})

    def test_stored_horizons_are_made_again(self):
        self.assertGreaterEqual(terrain.ALGO_VERSION, 8)


if __name__ == "__main__":
    unittest.main()
