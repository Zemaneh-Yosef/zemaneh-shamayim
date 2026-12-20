"""Measured sea level (terrain.sea), without network or AVISO files: a stub terrain and a stub sea.

    python3 tests/test_sea.py
"""
import sys
import tempfile
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from zemaneh_shamayim.terrain import sea, terrain, terrain_base  # noqa: E402

OK = True


def check(cond, msg):
    global OK
    print(("PASS " if cond else "FAIL ") + msg)
    OK &= bool(cond)


class Coast(terrain.Tiles):
    """Land 10 m above EGM2008 west of 35 E, the sea (0) east of it."""
    def __init__(self, level=None):
        self.fine, self.sea, self.sea_tiles = None, level, set()

    def heights(self, lat, lon):
        return np.where(np.asarray(lon, float) < 35.0, 10.0, 0.0)

    def ground_heights(self, lat, lon):
        return self.heights(lat, lon)


class Flat:
    def __init__(self, v):
        self.v, self.signature = v, "stub"

    def at(self, lat, lon):
        return self.v


# the sea 0.4 m below the geoid: the land stands 10.4 m above the sea, the sea stays 0
v = sea.view(Coast(Flat(-0.4)), 31.0, 34.99)
check(v.ground(31.0, 34.9) == 10.4 and v.height(31.0, 35.1) == 0.0, "land counted from the sea, the sea stays 0")
check(sea.view(v, 0, 0) is v, "not counted twice")
plain = Coast()
check(sea.view(plain, 31.0, 35.0) is plain, "no sea file: the tiles as they are")

hz = terrain.horizon_set(Coast(Flat(-0.4)), 31.0, 34.999)["points"][0]      # 100 m from the shore
check(hz["ground"] == 10.4 and hz["height"] == 12.2, f"a horizon's ground and eye ({hz['ground']}, {hz['height']})")
check(all(e["heightM"] == 0.0 for e in hz["sunrise"]), "the sea horizon is at 0")
hz = terrain.horizon_set(Coast(Flat(-0.4)), 31.0, 34.999, height=12.0)["points"][0]
check(hz["height"] == 12.0, "a height given above sea level is used as given")

s = terrain_base.settings({})
a, b = (terrain_base.Surface(Coast(level), terrain_base.anchor_for(31.0, 34.99), s) for level in (None, Flat(-0.4)))
check(float(b.z.max() - a.z.max()) > 0.39 and float(b.z.min()) == 0.0, "the base surface counts from the sea too")
check(terrain_base.signature({**s, "sea": "abc"}) != terrain_base.signature(s), "the sea file is in the signature")

# the grid: every cell filled from the nearest sea, round the date line; bilinear between cell centres
g = np.full((4, 8), np.nan)
g[1, 0], g[2, 4] = 1.0, 3.0
f = sea.fill_nearest(g)
check(np.isfinite(f).all() and f[1, 7] == 1.0 and f[2, 5] == 3.0, "filled from the nearest sea, wrapping")
with tempfile.TemporaryDirectory() as d:
    import rasterio
    p = Path(d) / "sea.tif"
    a_ = np.tile(np.arange(8, dtype=np.float32), (4, 1))
    with rasterio.open(p, "w", driver="GTiff", width=8, height=4, count=1, dtype="float32", crs="EPSG:4326",
                       transform=rasterio.Affine(45, 0, -180, 0, -45, 90)) as ds:
        ds.write(a_, 1)
    lv = sea.SeaLevel(p)
    check(abs(lv.at(0, -157.5) - 0.0) < 1e-6 and abs(lv.at(0, -135.0) - 0.5) < 1e-6
          and abs(lv.at(0, 180.0) - 3.5) < 1e-6, "read at cell centres, between them and across the date line")

print("ALL PASS" if OK else "SOME FAILED")
sys.exit(0 if OK else 1)
