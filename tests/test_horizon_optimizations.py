"""Regression checks for exact area selection, cache reuse and bounded warming."""
import gzip
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_kernel import Hills, np, terrain
from zemaneh_shamayim.common import load_config
from zemaneh_shamayim.server import prebuild, serve
from zemaneh_shamayim.terrain import terrain_base


class Optimizations(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        cfg = self.root / "config.json"
        cfg.write_text(json.dumps({"data_dir": str(self.root), "terrain": {
            "tiles_dir": str(self.root / "tiles"), "tiles_url": "", "worker_processes": False,
            "max_km": 8, "base": {"enabled": False}}}))
        self.cfg = load_config(str(cfg))

    def test_selection(self):
        tiles = Hills(self.root / "tiles", 36, np.int16)
        args = dict(radius_km=0.18, grid_m=120, max_km=8, threads=2)
        normal = terrain.horizon_set(tiles, 31.5, 35.5, **args)
        full = terrain.horizon_set(tiles, 31.5, 35.5, all_spots=True, **args)
        # Full mode preserves candidate order on tied scores. Compact mode uses
        # winner discovery order, so compare by observer as well as wins.
        def kept(result):
            return {(p["lat"], p["lon"]): p for p in result["points"] if p["wins"]}
        self.assertEqual(kept(normal), kept(full))
        self.assertTrue(kept(normal))

    def test_moon_reuse(self):
        server = serve.Horizons(self.cfg, worker=True)
        server.tiles = Hills(self.root / "tiles", 36, np.int16)
        q = {"lat": ["31.5"], "lon": ["35.5"], "radius_km": ["0.12"]}
        sun = server.params(q)
        moon = server.params({**q, "moon": ["1"]})

        def build(p):
            job = {"terrain_s": 0, "search_from": None}
            data, partial, _ = server._produce(p, job)
            self.assertFalse(partial)
            return json.loads(gzip.decompress(data))

        original = build(moon)
        server._prepare(moon)[0].unlink()
        build(sun)
        with patch.object(terrain, "_solar_points", side_effect=AssertionError("traced twice")):
            self.assertEqual(build(moon), original)
        self.assertIsNone(server._solar_for_moon(moon, "changed", None))
        self.assertIsNone(server._solar_for_moon({**moon, "eye": 20}, None, None))
        server.cfg["max_candidates"] = 12
        self.assertIsNone(server._solar_for_moon(moon, None, None))

    def test_moon_reuse_retries_failed_base(self):
        self.cfg["terrain"]["base"]["enabled"] = True
        server = serve.Horizons(self.cfg, worker=True)
        server.tiles = Hills(self.root / "tiles", 36, np.int16)
        q = {"lat": ["31.5"], "lon": ["35.5"], "radius_km": ["0.12"]}

        def bases(p, **surface):
            with patch.object(terrain_base, "surface_for", **surface) as made:
                data, partial, _ = server._produce(p, {"terrain_s": 0, "search_from": None})
            self.assertFalse(partial)
            return [hz["base"]["reason"] for hz in json.loads(gzip.decompress(data))["points"]], made.call_count

        sun, moon = server.params(q), server.params({**q, "moon": ["1"]})
        failed, _ = bases(sun, side_effect=OSError("disk"))
        self.assertTrue(all(r == "terrain unavailable: disk" for r in failed))
        with patch.object(terrain, "_solar_points", side_effect=AssertionError("traced twice")):
            retried, calls = bases(moon, return_value=None)
        self.assertEqual((retried, calls), ([None] * len(failed), len(failed)))
        for p in (sun, moon):
            server._prepare(p)[0].unlink()
        bases(sun, return_value=None)
        self.assertEqual(bases(moon, return_value=None)[1], 0)          # a good base level is reused

    def test_component_keys(self):
        server = serve.Horizons(self.cfg, worker=True)
        q = {"lat": ["31.5"], "lon": ["35.5"]}
        area = {**q, "radius_km": ["0.12"]}
        moon = {**area, "moon": ["1"]}

        def keys():
            return [server._prepare(server.params(query))[0] for query in (q, area, moon)]

        initial = keys()
        with patch.object(terrain, "MOON_VERSION", 2):
            self.assertEqual(keys()[:2], initial[:2])
            self.assertNotEqual(keys()[2], initial[2])
            self.assertEqual(server.terrain_version(moon)["moonAlgo"], 2)
        with patch.object(terrain, "AREA_VERSION", 2):
            self.assertEqual(keys()[0], initial[0])
            self.assertTrue(all(x != y for x, y in zip(keys()[1:], initial[1:])))

    def test_manifest(self):
        f = self.root / "x.json.gz"

        def write(lat):
            params = {"lat": lat, "lon": 35, "eyeM": 1.8, "minKm": 1}
            f.write_bytes(gzip.compress(json.dumps({"params": params}).encode()))

        write(31)
        index = prebuild.DemandIndex(self.root)
        self.assertEqual(index.read(f)["lat"], 31)
        index.close()
        index = prebuild.DemandIndex(self.root)
        self.addCleanup(index.close)
        with patch.object(prebuild, "read_params", side_effect=AssertionError("read twice")):
            self.assertEqual(index.read(f)["lat"], 31)
        write(32.12345)
        self.assertEqual(index.read(f)["lat"], 32.12345)
        self.assertEqual(index.hits, 1)
        log = self.root / "access.log"
        log.write_text('1.2.3.4 - - [-] "GET /v1/horizon?lat=32.12345&lon=35 HTTP/1.1" 200 1 "-" "-"\n')
        self.assertEqual(len(prebuild.demand(self.root, self.cfg, [log], min_visitors=1)), 1)
        self.assertEqual(prebuild.demand(self.root, self.cfg, [log], min_visitors=2), [])

    def test_dispatch_pairs(self):
        sun = {"bbox": "a"}
        moon = {**sun, "moon": "1"}
        other = {"bbox": "b", "moon": "1"}
        queue, after = prebuild.solar_first([moon, other, sun])
        self.assertEqual((list(queue), after), ([1, 2], {2: [0]}))
        w = prebuild.Warmer("http://localhost", 2, 30)
        with patch.object(w, "one", side_effect=[False, True]) as one:
            self.assertEqual(w.all([moon, sun], "pair"), 1)
            self.assertEqual([c.args[0] for c in one.call_args_list], [sun, moon])

    def test_partial_is_pending(self):
        w = prebuild.Warmer("http://localhost", 1, 30)
        w.local = prebuild.OldHorizons(self.cfg)
        with patch.object(prebuild, "current_horizon", return_value=None), patch.object(w, "one", return_value=True):
            with self.assertLogs("prebuild", level="WARNING"):
                self.assertEqual(w.all([{"lat": "1"}], "partial"), 1)
            self.assertEqual(w.done, 0)

    def test_failed_check_does_not_stop_the_run(self):
        w = prebuild.Warmer("http://localhost", 1, 30)
        w.local = prebuild.OldHorizons(self.cfg)
        # place 1: the check before fails, the one after works; place 2: the check after fails
        with patch.object(prebuild, "current_horizon", side_effect=[OSError("x"), Path("a"), None, OSError("x"),
                                                                    None, Path("c")]), \
                patch.object(w, "one", return_value=True) as one, self.assertLogs("prebuild", level="WARNING"):
            self.assertEqual(w.all([{"lat": "1"}, {"lat": "2"}, {"lat": "3"}], "errors"), 1)
        self.assertEqual((one.call_count, w.done, w.failed), (3, 2, 1))

    def test_resume_and_deadline(self):
        w = prebuild.Warmer("http://localhost", 1, 30)
        w.local = prebuild.OldHorizons(self.cfg)
        with patch.object(prebuild, "current_horizon", side_effect=[Path("current"), None, Path("built")]), \
                patch.object(w, "one", return_value=True) as one:
            self.assertEqual(w.all([{"lat": "1"}, {"lat": "2"}], "resume"), 0)
            one.assert_called_once_with({"lat": "2"})
            w.deadline = 0
            self.assertEqual(w.all([{}], "pause"), 0)
            self.assertTrue(w.paused)
            self.assertEqual((w.skipped, w.done, one.call_count), (1, 1, 1))


if __name__ == "__main__":
    unittest.main()
