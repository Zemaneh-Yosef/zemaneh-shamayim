"""The API process's in-memory answers stay small: /v1/path-profiles kept as the gzip bytes sent, expired ones dropped
without being asked for again; areas' answers kept up to a number of bytes; the same bytes and ETags sent as before.
No network needed.

    python3 tests/test_answer_caches.py
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from zemaneh_shamayim.common import trim_memory  # noqa: E402
from zemaneh_shamayim.server import serve  # noqa: E402


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("  ok:", msg)


def main():
    print("1. path profiles, from the cache and not")
    made = []

    def fake_profiles(store, lat, lon, start, days, ground, **kw):
        made.append(lat)
        source = "forecast" if lat < 41 else "climatology-gfs"
        return {"cycle": "x", "location": {"lat": lat, "lon": lon},
                "events": [{"date": str(start), "source": source, "note": "é", "t": [k / 7 for k in range(500)]}]}
    real, serve.path_profiles = serve.path_profiles, fake_profiles
    H = serve.Handler
    H.store = SimpleNamespace(cfg={"api": {"max_days": 400, "allow_origin": "*"}}, cycle_id="c1", clim={},
                              refresh=lambda: None)
    H.horizons = H.ensemble = None
    H.profiles_cache = serve.TTLCache(256, 600)
    srv = serve.APIServer(("127.0.0.1", 0), H, 4)
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    def get(lat, version='', **headers):
        url = f"http://127.0.0.1:{srv.server_address[1]}/v1/path-profiles?lat={lat}&lon=-74&from=2027-01-01&days=1" + version
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=20) as r:
                return r.status, r.read(), r.headers
        except urllib.error.HTTPError as e:
            return e.code, e.read(), e.headers
    try:
        for lat, max_age in ((40.5, 1800), (41.5, 86400)):
            made.clear()
            raw = json.dumps(fake_profiles(None, lat, -74.0, "2027-01-01", 1, None), separators=(",", ":")).encode()
            made.clear()
            tag = hashlib.sha1(raw).hexdigest()[:20]
            for turn in ("computed", "from the cache"):
                st, body, h = get(lat, **{"Accept-Encoding": "gzip"})
                check(st == 200 and body == gzip.compress(raw, serve.GZIP_LEVEL, mtime=0)
                      and h["Content-Encoding"] == "gzip" and h["ETag"] == f'"{tag}-gzip"',
                      f"{turn}, gzip: the bytes and ETag json.dumps + gzip give")
                st, body, h = get(lat)
                check(st == 200 and body == raw and h["Content-Encoding"] is None and h["ETag"] == f'"{tag}"',
                      f"{turn}, plain: the JSON itself")
                check(str(max_age) in h["Cache-Control"], f"may be kept {max_age} s, by its source")
                check(get(lat, **{"Accept-Encoding": "gzip", "If-None-Match": f'"{tag}-gzip"'})[0] == 304, "revalidated: 304")
            check(len(made) == 1, "computed once")
        made.clear()
        v5 = "&airVersion=5"
        check(json.loads(get(lat, v5)[1])["airVersion"] == 5, "v5 is acknowledged")
        check(get(lat)[1] == raw and get(lat, v5)[0] == 200 and len(made) == 1, "distinct cached answers")
        check(get(lat, "&airVersion=6")[0] == 400, "unsupported version")
        kept = [v for _, v in H.profiles_cache.items.values()]
        check(all(not isinstance(x, (dict, list)) for v in kept for x in v), "no Python objects kept, only the bytes to send")
    finally:
        srv.shutdown()
        serve.path_profiles = real

    print("2. expired answers go without being asked for again")
    c = serve.TTLCache(10, 0.2)
    c.put("a", 1)
    time.sleep(0.12)
    c.put("b", 2)
    check(c.get("a") == 1, "still there within its time")       # and now the most recently used
    time.sleep(0.12)
    c.expire()
    check(list(c.items) == ["b"], "the expired one dropped, however recently used; the other kept")
    time.sleep(0.25)
    c.put("c", 3)
    check(list(c.items) == ["c"], "a new answer drops the expired ones too")

    print("3. areas' answers, up to a number of bytes")
    h = SimpleNamespace(extra_cache=OrderedDict(), extra_lock=threading.Lock())
    body = gzip.compress(json.dumps({"x": os.urandom(20000).hex()}).encode())
    size = len(serve.Horizons.with_extra(h, body, {"area": 0}))
    check(serve.EXTRA_CACHE_BYTES == 64 * 2 ** 20, "64 MB")
    limit, serve.EXTRA_CACHE_BYTES = serve.EXTRA_CACHE_BYTES, int(size * 3.5)
    try:
        for k in range(6):
            serve.Horizons.with_extra(h, body, {"area": k})
            serve.Horizons.with_extra(h, body, {"area": 0})      # asked for all along
        areas = [json.loads(tail)["area"] for _, tail in h.extra_cache]
        check(sum(map(len, h.extra_cache.values())) <= serve.EXTRA_CACHE_BYTES and sorted(areas) == [0, 4, 5],
              f"the most recently used ones that fit are kept: {areas}")
        serve.EXTRA_CACHE_BYTES = 10
        out = serve.Horizons.with_extra(h, body, {"area": 9})
        check(json.loads(gzip.decompress(out))["area"] == 9 and not h.extra_cache, "one over the limit: answered, not kept")
    finally:
        serve.EXTRA_CACHE_BYTES = limit

    print("4. freed memory handed back")
    check(trim_memory() in (True, False), "trim_memory runs on any system")
    print("OK")


if __name__ == "__main__":
    main()
