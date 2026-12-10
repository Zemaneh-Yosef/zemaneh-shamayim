"""ims_dawn.py: dawn temperatures at IMS stations for observed sunrises. A local server stands in for IMS's API
(a day's 10-minute records, a day without data, a refused token). No network.

    python3 tests/test_ims_dawn.py
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from zemaneh_shamayim.validation import ims_dawn  # noqa: E402

IST = ims_dawn.IST


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("  ok:", msg)


def day_records(d: date, start_c: float) -> dict:
    """10-minute TD records from 03:00 to 07:00 local, cooling by 0.1 deg each until 05:00, then warming."""
    recs = []
    t = datetime(d.year, d.month, d.day, 3, 0, tzinfo=IST)
    for k in range(25):
        v = start_c - 0.1 * min(k, 12) + 0.2 * max(0, k - 12)
        recs.append({"datetime": (t + timedelta(minutes=10 * k)).isoformat(),
                     "channels": [{"name": "TD", "value": round(v, 2), "valid": True},
                                  {"name": "RH", "value": 80, "valid": True}]})
    recs[1]["channels"][0]["valid"] = False                    # an invalid reading is left out
    return {"data": recs}


def serve(calls: list):
    class IMS(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            calls.append(self.path)
            if self.headers.get("Authorization") != "ApiToken good":
                self.send_error(401)
                return
            if self.path.endswith("2010/01/04"):
                self.send_error(404)                           # no data that day
                return
            if self.path == "/stations":
                body = [{"stationId": 23, "name": "Jerusalem", "active": True,
                         "location": {"latitude": 31.77, "longitude": 35.2},
                         "monitors": [{"name": "TD"}, {"name": "WS", "active": False}]}]
            else:
                y, m, d = (int(x) for x in self.path.rsplit("/", 3)[1:])
                body = day_records(date(y, m, d), 5.0 if "/23/" in self.path else 10.0)
            raw = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), IMS)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_dawn_temps():
    t_obs = datetime(2010, 1, 3, 6, 38, tzinfo=IST)
    rec = [(t_obs - timedelta(minutes=m), 5.0 + m / 100) for m in (0, 30, 90, 150)]
    check(ims_dawn.dawn_temps(rec, t_obs) == ("5.0", "5.0"), "nearest record, lowest within the two hours before")
    far = [(t_obs - timedelta(minutes=45), 4.0)]
    check(ims_dawn.dawn_temps(far, t_obs) == ("", "4.0"), "the nearest over 30 minutes away is no reading")
    check(ims_dawn.dawn_temps([], t_obs) == ("", ""), "no records: empty cells")


def test_read_obs(tmp: Path):
    f = tmp / "golan.csv"
    f.write_text("# local standard time, UTC+2: --tz Etc/GMT-2\ndate,time,event,code\n"
                 "2010-01-03,06:38:12,sunrise,\n2010-01-04,06:38,sunrise,K\n", encoding="utf-8")
    got = list(ims_dawn.read_obs(f))
    check(got == [(date(2010, 1, 3), datetime(2010, 1, 3, 6, 38, 12, tzinfo=IST)),
                  (date(2010, 1, 4), datetime(2010, 1, 4, 6, 38, 0, tzinfo=IST))],
          "observations.py's CSV read as Israel standard time (seconds optional)")
    return f


def test_main(tmp: Path, obs: Path, calls: list):
    out, cache = tmp / "dawn.csv", tmp / "cache"
    args = ["--token", "good", "--obs", str(obs), "--stations", "23, 178", "--out", str(out), "--cache", str(cache)]
    check(ims_dawn.main(args) == 0, "main() succeeds")
    rows = out.read_text().splitlines()
    check(rows[0] == "date,observed,23_t,23_min,178_t,178_min", "a pair of columns per station")
    # 06:38 is nearest the 06:40 record (k=22: 5.0 - 1.2 + 2.0 = 5.8); the coldest before it is 05:00's 3.8
    check(rows[1] == "2010-01-03,06:38:12,5.8,3.8,10.8,8.8", "nearest and coldest-before for each station")
    check(rows[2] == "2010-01-04,06:38:00,,,,", "a day IMS has no data for: empty cells")
    n = len(calls)
    ims_dawn.main(args)
    check(len(calls) == n, "a rerun is answered from the cache")
    check(out.read_text().splitlines() == rows, "with the same rows")
    try:
        ims_dawn.get("/stations", "bad")
        raise AssertionError("expected a refused token to stop the run")
    except SystemExit as e:
        check("refused the token" in str(e), "a refused token stops the run with a clear message")


def test_list():
    import contextlib
    import io
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        ims_dawn.main(["--token", "good", "--list"])
    line = buf.getvalue().strip()
    check(line.split("\t")[:2] == ["23", "Jerusalem"] and line.endswith("active\tTD"),
          "--list: id, name, place, state and the active channels")


def main():
    calls: list = []
    srv = serve(calls)
    saved = ims_dawn.API
    ims_dawn.API = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        test_dawn_temps()
        with tempfile.TemporaryDirectory() as t:
            obs = test_read_obs(Path(t))
            test_main(Path(t), obs, calls)
        test_list()
    finally:
        ims_dawn.API = saved
        srv.shutdown()
    print("all ims_dawn tests passed")


if __name__ == "__main__":
    main()
