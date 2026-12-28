#!/usr/bin/env python3
"""area=ibur: halachic towns imported from GeoJSON, the official area where there is none. No network."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from zemaneh_shamayim.areas import areas, import_outlines  # noqa: E402
from zemaneh_shamayim.server import serve  # noqa: E402


def ring(w, s, e, n):
    return [[w, s], [e, s], [e, n], [w, n], [w, s]]


class HalachicTowns(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        d = Path(self.dir.name)
        self.cfg = {"data_dir": str(d), "terrain": {"max_area_radius_km": 30.0}, "areas": {"city_radius_km": 13.0}}
        village = {"id": "us-place:1", "name": "Village", "kind": "incorporated place", "level": 20, "source": "t",
                   "country": "USA", "bbox": [40.0, -74.0, 40.01, -73.99], "radiusKm": 0.7,
                   "polygons": [[[-74.0, 40.0, -73.99, 40.0, -73.99, 40.01, -74.0, 40.01]]]}
        areas.write_areas(d / "areas.sqlite", [village])
        self.index = areas.AreaIndex(d / "areas.sqlite")
        self.geojson, self.sqlite = d / "towns.geojson", d / "halachic-towns.sqlite"

    def tearDown(self):
        self.dir.cleanup()

    def write(self, *features):
        self.geojson.write_text(json.dumps({"type": "FeatureCollection", "features": [
            {"type": "Feature", "properties": {"id": i, "name": i}, "geometry": g} for i, g in features]}))
        return import_outlines.import_outlines(self.geojson, self.sqlite)

    def resolve(self, rule, lat=40.005, lon=-73.995):
        return serve.resolve_area(self.index, self.cfg, {"lat": [str(lat)], "lon": [str(lon)], "area": [rule]})

    def test_town_wider_than_the_village(self):
        self.write(("ibur:x", {"type": "MultiPolygon", "coordinates": [[ring(-74.03, 40.0, -73.99, 40.01)],
                                                                      [ring(-74.03, 40.01, -74.02, 40.03)]]}))
        run, extra, _ = self.resolve("ibur")
        self.assertEqual(extra["area"]["id"], "ibur:x")
        self.assertNotIn("areaNote", extra)
        self.assertEqual(run["bbox"], ["40.0,-74.03,40.03,-73.99"])
        self.assertEqual(len(run.area["polygons"]), 2)
        self.assertEqual(self.resolve("auto")[1]["area"]["id"], "us-place:1")        # the default is untouched
        self.assertEqual(self.resolve("ibur", 40.02, -74.025)[1]["area"]["id"], "ibur:x")   # outside the village
        self.assertIsNone(self.resolve("ibur", 40.02, -74.0)[1]["area"])                    # in the box, not the town

    def test_no_outline_gives_the_official_area(self):
        _, extra, _ = self.resolve("ibur")                                                  # no file at all
        self.assertEqual(extra["area"]["id"], "us-place:1")
        self.assertIn("areaNote", extra)

    def test_bad_outlines_refused(self):
        with self.assertRaises(ValueError):
            self.write(("p", {"type": "Point", "coordinates": [0, 0]}))
        with self.assertRaises(ValueError):
            self.write(("a", {"type": "Polygon", "coordinates": [ring(0, 0, 1, 1)]}),
                       ("a", {"type": "Polygon", "coordinates": [ring(0, 0, 1, 1)]}))
        self.assertFalse(self.sqlite.exists())


if __name__ == "__main__":
    unittest.main()
