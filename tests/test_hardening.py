"""The second round of hardening, without network: error messages without server paths, the path-profile cache,
the atlas checksum, the Earthdata host check, config.json's permissions, the terrain tile cache's locking and its
unpacked .npy copies, and the PNG decoder's fallback.

    python3 tests/test_hardening.py
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import struct
import sys
import tempfile
import threading
import time
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import numpy as np  # noqa: E402

from zemaneh_shamayim.server import serve  # noqa: E402


def check(cond, what):
    if not cond:
        raise SystemExit(f"FAIL: {what}")
    print(f"  ok: {what}")


print("1. error messages")
cfg = {"data_dir": "/var/lib/zmanim-sky", "light_pollution": {"dir": "/srv/lp"}}
m = serve.public_error("tile /var/lib/zmanim-sky/dem/N31E035.hgt is missing", cfg)
check("/var/lib" not in m and "<data>" in m, f"data_dir hidden: {m}")
m = serve.public_error("light-pollution tile lp_0_0.tif is not in /srv/lp (downloads disabled)", cfg)
check("/srv/lp" not in m, f"light-pollution dir hidden: {m}")
m = serve.public_error("not in /home/someone/elsewhere/x.tif", cfg)
check("/home" not in m, f"other absolute paths hidden: {m}")
m = serve.public_error("from https://example.com/a/b.tif: HTTP 404", cfg)
check("https://example.com/a/b.tif" in m, "URLs left alone")

print("2. path-profile cache")
c = serve.TTLCache(2, 0.2)
c.put("a", 1); c.put("b", 2); c.put("c", 3)
check(c.get("a") is None and c.get("c") == 3, "least recently used dropped past its size")
time.sleep(0.25)
check(c.get("c") is None, "entries expire")
check(serve.TTLCache(0).put("x", 1) is None and serve.TTLCache(0).get("x") is None, "size 0 keeps nothing")

print("3. atlas checksum")
from zemaneh_shamayim.light import light_pollution  # noqa: E402
from zemaneh_shamayim.light.atlas_manifest import ATLAS_BLOBS, ATLAS_COMMIT  # noqa: E402
url = f"https://raw.githubusercontent.com/astertaylor/halakhic_calc/{ATLAS_COMMIT}/data/lp_0_0.tif"
try:
    light_pollution.verify_atlas_tile(url, b"not the atlas")
    check(False, "a tampered tile is refused")
except RuntimeError:
    check(True, "a tampered tile is refused")
data = b"pretend tile"
blob = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
saved = ATLAS_BLOBS["lp_0_0.tif"]
ATLAS_BLOBS["lp_0_0.tif"] = (blob, len(data))
try:
    light_pollution.verify_atlas_tile(url, data)
    check(True, "a matching tile is kept")
finally:
    ATLAS_BLOBS["lp_0_0.tif"] = saved
light_pollution.verify_atlas_tile("https://example.org/own/lp_0_0.tif", b"anything")
check(True, "your own copies (another URL) are not checked")
check(len(ATLAS_BLOBS) == 55, "the manifest lists all 55 tiles")

print("4. Earthdata token")
from zemaneh_shamayim.light import build_sky_change  # noqa: E402
check(build_sky_change.nasa_url("https://ladsweb.modaps.eosdis.nasa.gov/archive/x.h5"), "LAADS gets the token")
check(not build_sky_change.nasa_url("https://evil.example/x.h5"), "another host does not")
check(not build_sky_change.nasa_url("https://eosdis.nasa.gov.evil.example/x.h5"), "a look-alike host does not")
check(not build_sky_change.nasa_url("http://ladsweb.modaps.eosdis.nasa.gov/x.h5"), "plain http does not")

print("5. config.json permissions")
from zemaneh_shamayim.weather import suggest_region  # noqa: E402
with tempfile.TemporaryDirectory() as d:
    p = Path(d) / "config.json"
    p.write_text("{}")
    os.chmod(p, 0o644)
    suggest_region.write_config(p, {"cdn": {"cloudflare_api_token": "x"}})
    check(json.loads(p.read_text())["cdn"]["cloudflare_api_token"] == "x", "written")
    if os.name == "posix":
        check(p.stat().st_mode & 0o077 == 0, "owner-only after a save")

print("6. terrain tiles")
from zemaneh_shamayim.terrain import terrain  # noqa: E402
with tempfile.TemporaryDirectory() as d:
    folder = Path(d)
    a = (np.arange(121 * 121, dtype=">i2") % 500).reshape(121, 121)
    (folder / "N31E035.hgt.gz").write_bytes(gzip.compress(a.astype(">i2").tobytes()))
    t = terrain.Tiles(folder, None)
    got = t.tile(31, 35)
    check((np.asarray(got) == a).all(), "a .hgt.gz tile reads right")
    check((folder / "N31E035.npy").exists(), "and is kept unpacked")
    t2 = terrain.Tiles(folder, None)
    check((np.asarray(t2.tile(31, 35)) == a).all(), "the unpacked copy reads the same")
    (folder / "N32E035.hgt.gz").write_bytes(gzip.compress(a.astype(">i2").tobytes()))
    t3 = terrain.Tiles(folder, None)
    t3.disk_low = lambda: True
    t3.tile(32, 35)
    check(not (folder / "N32E035.npy").exists(), "no unpacked copy with the disk low")

    # a slow tile does not hold up one already in memory
    t4 = terrain.Tiles(folder, None)
    t4.tile(31, 35)
    started, release = threading.Event(), threading.Event()
    real = t4._load

    def slow(name):
        if name == "N33E035":
            started.set()
            release.wait(5)
            return None
        return real(name)
    t4._load = slow
    th = threading.Thread(target=t4.tile, args=(33, 35)); th.start()
    started.wait(5)
    t0 = time.monotonic()
    t4.tile(31, 35)
    check(time.monotonic() - t0 < 0.5, "a tile in memory is served while another loads")
    release.set(); th.join()
    check("N33E035" in t4.sea_tiles and not t4.loading, "the slow one is cached when done")

print("7. PNG decoder fallback")
from zemaneh_shamayim.terrain import cesium_terrain  # noqa: E402


def png(img):
    h, w, ch = img.shape
    rows = []
    flat = img.reshape(h, w * ch).astype(int)
    for r in range(h):
        f = r % 5
        cur, prev = flat[r], (flat[r - 1] if r else np.zeros(w * ch, int))
        out = []
        for x in range(w * ch):
            a = cur[x - ch] if x >= ch else 0
            b, cc = prev[x], (prev[x - ch] if x >= ch else 0)
            p = a + b - cc
            pa, pb, pc = abs(p - a), abs(p - b), abs(p - cc)
            pred = [0, a, b, (a + b) >> 1, a if pa <= pb and pa <= pc else b if pb <= pc else cc][f]
            out.append((cur[x] - pred) & 255)
        rows.append(bytes([f]) + bytes(out))

    def chunk(k, dd):
        return struct.pack(">I", len(dd)) + k + dd + struct.pack(">I", zlib.crc32(k + dd) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2 if ch == 3 else 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows))) + chunk(b"IEND", b""))


rng = np.random.default_rng(3)
for ch in (3, 4):
    img = rng.integers(0, 256, (20, 17, ch))
    data = png(img)
    check((cesium_terrain._decode_png_rgb(data) == img).all(), f"fallback decodes all five filters ({ch} channels)")
    check((cesium_terrain.decode_png_rgb(data) == img).all(), f"decode_png_rgb agrees ({ch} channels)")

print("OK")
