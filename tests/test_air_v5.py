"""Synthetic columns only. Run with python tests/test_air_v5.py."""
import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from zemaneh_shamayim.weather.climatology import build_profile

# An isothermal column lets us check every pressure independently of the others.
T = 285.0
FIELDS = dict(orog=1000., t2m=T, t80m=T, t100m=T, psfc=90000., land=1., z700=3000., t700=270.)


def pressure(agl):
    return round(900 * math.exp(-9.80665 * agl / (287.05 * T)), 2)


class AirTest(unittest.TestCase):
    def test_sensor_and_fixed_levels(self):
        levels = build_profile(FIELDS, [700], 0, 0, 0)["levels"]
        self.assertEqual([l["p"] for l in levels], [pressure(h) for h in (2, 80, 100)] + [700])
        self.assertEqual([l["h"] - levels[0]["h"] for l in levels[1:3]], [78, 98])

    def test_geopotential_including_orography(self):
        for lat, gravity in [(0, 9.780356), (90, 9.780356 * (1 + 0.0052885))]:
            levels = build_profile(FIELDS, [700], 0, lat, 0)["levels"]
            for z, expected in [(levels[0]["h"] - 2, 1000), (levels[-1]["h"], 3000)]:
                self.assertAlmostEqual(z / (1 + z / 6356766) * gravity / 9.80665, expected, delta=0.051)

    def test_follow_moves_only_the_remaining_distance(self):
        ground = 1200.
        prof = build_profile(FIELDS, [], 0, 0, 0, ground_samples=[ground], follow={"enabled": True})
        self.assertEqual(prof["levels"][0]["h"], ground + 2)
        self.assertAlmostEqual(prof["levels"][0]["p"], pressure(ground + 2 - prof["modelGroundM"]), delta=0.02)

    def test_legacy(self):
        levels = build_profile(FIELDS, [700], 0, 0, 0, air_version=4)["levels"]
        self.assertEqual((levels[0]["p"], levels[0]["h"], levels[-1]["h"]), (900, 1002, 3000))


class InstallerVersion(unittest.TestCase):
    def test_version_preflight(self):
        import subprocess
        import tempfile
        import shutil

        installer = Path(__file__).resolve().parents[1] / "deploy/open-meteo/install-air.sh"
        # Exercise only the read-only version check, never the service commands.
        check = installer.read_text(encoding="utf8").split("\ndone\n", 1)[1].split("\n\n", 1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            astro = Path(tmp) / "assets/js/astro"
            astro.mkdir(parents=True)
            old = astro / "open-meteo-path.js"
            new = astro / "air-version.js"

            def probe():
                return subprocess.run([shutil.which("bash"), "-c", 'NEW=.\n' + check + '\necho "$want"'],
                                      cwd=tmp, capture_output=True, text=True)

            old.write_text("export const AIR_VERSION = 4;")
            self.assertEqual(probe().stdout.strip(), "4")
            new.write_text("export const AIR_VERSION = 5;")
            self.assertEqual(probe().stdout.strip(), "5")
            new.write_text("// missing version")
            self.assertNotEqual(probe().returncode, 0)


if __name__ == "__main__":
    unittest.main()
