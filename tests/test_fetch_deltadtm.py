"""fetch_deltadtm.py: tiles read straight out of a remote zip with HTTP range requests. A local server that
answers byte ranges stands in for 4TU. No network.

    python3 tests/test_fetch_deltadtm.py
"""
from __future__ import annotations

import io
import os
import re
import sys
import tempfile
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from zemaneh_shamayim.terrain import fetch_deltadtm as fd  # noqa: E402


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("  ok:", msg)


TILES = {"N40W074": os.urandom(300_000), "N31E035": b"x" * 5000, "S01E010": b"sea"}


def make_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in TILES.items():
            z.writestr(f"DeltaDTM_v1_1/DeltaDTM_v1_1_{name}.tif", data)
        z.writestr("DeltaDTM_v1_1/README.txt", "not a tile")
    return buf.getvalue()


def serve(blob: bytes, requests: list):
    class Ranges(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            m = re.fullmatch(r"bytes=(\d+)-(\d+)", self.headers.get("Range", ""))
            if self.path != "/europe" or not m:
                self.send_error(404)
                return
            a, b = int(m.group(1)), min(int(m.group(2)), len(blob) - 1)
            requests.append((a, b))
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {a}-{b}/{len(blob)}")
            self.send_header("Content-Length", str(b - a + 1))
            self.end_headers()
            self.wfile.write(blob[a:b + 1])

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Ranges)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_http_range(url: str, blob: bytes):
    r = fd.HTTPRange(url)
    check(r.size == len(blob), "the size from the first range's Content-Range")
    r.seek(-10, 2)
    check(r.read(10) == blob[-10:] and r.tell() == len(blob), "seek from the end, read to it")
    r.seek(100)
    check(r.read(50) == blob[100:150], "a range in the middle")
    check(r.read(0) == b"" and fd.HTTPRange(url).readable() and r.seekable(), "file-like")


def test_lists(tmp: Path):
    f = tmp / "list.txt"
    f.write_text("# a comment\nN40W074  New York\n\nS01E010\n", encoding="utf-8")
    check(fd.read_list(f) == {"N40W074", "S01E010"}, "a tile list: first word per line, comments and blanks left out")
    check(fd.tile_of("DeltaDTM_v1_1/DeltaDTM_v1_1_N40W074.tif") == "N40W074", "a member's tile name")


def test_main(tmp: Path, url_base: str, requests: list):
    dest = tmp / "out"
    skip = tmp / "skip.txt"
    skip.write_text("S01E010\n", encoding="utf-8")
    saved = fd.BASE, fd.ZIPS
    fd.BASE, fd.ZIPS = url_base, {"Europe": "europe"}
    try:
        check(fd.main([str(dest), "--skip", str(skip)]) == 0, "main() succeeds")
        got = sorted(os.listdir(dest))
        check(got == ["DeltaDTM_v1_1_N31E035.tif", "DeltaDTM_v1_1_N40W074.tif"], "every tile but the skipped ones")
        check((dest / "DeltaDTM_v1_1_N40W074.tif").read_bytes() == TILES["N40W074"], "the bytes are the tile's")
        n = len(requests)
        fd.main([str(dest), "--skip", str(skip)])
        tile_bytes = sum(b - a + 1 for a, b in requests[n:])
        check(tile_bytes < 200_000, "a rerun skips the tiles already there (only the zip's directory is read)")
        only = tmp / "only.txt"
        only.write_text("S01E010\n", encoding="utf-8")
        fd.main([str(dest), "--skip", "", "--only", str(only)])
        check((dest / "DeltaDTM_v1_1_S01E010.tif").read_bytes() == b"sea", "--only fetches just those")
        check(not any(f.endswith(".part") for f in os.listdir(dest)), "no .part files left")
    finally:
        fd.BASE, fd.ZIPS = saved


def main():
    blob = make_zip()
    requests: list = []
    srv = serve(blob, requests)
    base = f"http://127.0.0.1:{srv.server_address[1]}/"
    try:
        test_http_range(base + "europe", blob)
        with tempfile.TemporaryDirectory() as t:
            test_lists(Path(t))
            test_main(Path(t), base, requests)
    finally:
        srv.shutdown()
    print("all fetch_deltadtm tests passed")


if __name__ == "__main__":
    main()
