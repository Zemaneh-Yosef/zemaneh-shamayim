"""Ground-first source selection and outage recovery on small synthetic grids."""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from zemaneh_shamayim.server import serve
from zemaneh_shamayim.terrain import dem_layers as dem, terrain


def source(name, **options):
    return dict(name=name, vertical_crs="EPSG:3855", paths=[name], **options)


class GroundPriority(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.surface = source("alos", bare_earth=False)
        self.ground = [source("fathom"), source("delta"), source("fabdem")]
        self.layers = {"sources": [self.surface, *self.ground]}

    def test_missing_source_keeps_next_ground_before_surface(self):
        builder = dem.Builder(self.layers, self.root, None)
        missing = np.nan
        values = {"delta": [[4, missing], [missing, missing]],
                  "fabdem": [[8, 30], [40, missing]], "alos": [[90, 90], [90, 90]]}
        calls = []

        def read(src, *args):
            calls.append(src["name"])
            if src["name"] == "fathom":
                raise dem.SourceError("offline")
            return np.array(values[src["name"]], dtype=float)

        skipped = []
        with patch.object(builder, "_read", read):
            heights, shares = builder.merge(None, 2, None, "test", [], skipped=skipped)
        self.assertEqual(calls, ["fathom", "delta", "fabdem", "alos"])
        self.assertEqual(skipped, ["fathom"])
        self.assertEqual(shares, {"delta": .25, "fabdem": .5, "alos": .25})
        np.testing.assert_array_equal(heights, [[4, 30], [40, 90]])

    def test_full_ground_coverage_stops_before_surface_read(self):
        builder = dem.Builder(self.layers, self.root, None)
        with patch.object(builder, "_read", return_value=np.full((2, 2), 12.0)) as read:
            heights, shares = builder.merge(None, 2, None, "test", [], skipped=[])
        self.assertEqual(read.call_count, 1)
        self.assertEqual(read.call_args.args[0]["name"], "fathom")
        self.assertEqual(shares, {"fathom": 1.0})
        np.testing.assert_array_equal(heights, 12.0)

    def test_fine_surface_cannot_override_ground(self):
        cfg = {"terrain": {"fine": self.layers}, "data_dir": str(self.root)}
        fine = dem.make_fine(cfg)
        self.assertEqual(fine.names, [s["name"] for s in self.ground])
        self.assertEqual(fine.builder.sources, self.ground)
        self.assertEqual(fine.sig, dem.fine_signature({"sources": self.ground}))
        self.assertIsNone(dem.fine_signature({"sources": [self.surface]}))

    def test_effective_priority_controls_signature(self):
        ordered = {"sources": [*self.ground, self.surface]}
        self.assertEqual(dem.signature(self.layers), dem.signature(ordered))
        self.assertNotEqual(dem.signature(self.layers), dem.signature({"sources": self.ground}))

    def test_outage_expires_in_memory_and_horizon_cache(self):
        builder = dem.Builder(self.layers, self.root, None)
        tiles = terrain.Tiles(self.root / "plain", None, layered_dir=self.root, builder=builder)
        hz = SimpleNamespace(dem="test", layers_out=self.root)
        query = dict(lat=31.5, lon=35.5, bbox=None, max_km=1, radius_km=0)
        marker = builder.path(31, 35).with_suffix(".provisional")
        marker.touch()
        start = marker.stat().st_mtime
        def version():
            return serve.Horizons.layers_version(hz, query)

        original = version()
        with patch.object(builder, "build", side_effect=[np.full((2, 2), h) for h in (90, 30)]) as build:
            self.assertEqual(tiles.height(31.5, 35.5), 90)
            self.assertEqual(tiles.height(31.5, 35.5), 90)
            self.assertEqual(build.call_count, 1)
            with patch("time.time", return_value=start + dem.RETRY_S):
                self.assertNotEqual(version(), original)
                self.assertEqual(tiles.height(31.5, 35.5), 30)


if __name__ == "__main__":
    unittest.main()
