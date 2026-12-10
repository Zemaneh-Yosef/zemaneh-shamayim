"""observations.py: each of Keller's file formats read into (date, time, observer code), and the CSV written
from them. Small synthetic files in each layout; the spreadsheet through a stand-in for xlrd. No network.

    python3 tests/test_observations.py
"""
from __future__ import annotations

import sys
import tempfile
import types
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from zemaneh_shamayim.validation import observations as obs  # noqa: E402


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("  ok:", msg)


def test_druk_dat():
    text = ("DRUK sunrises\n"
            " DOY DATE      1993        1994        1995\n"
            "   1 01-Jan  06:39:10B , 06:39:40K ,\n"
            "  60 29-Feb  06:12:00  , 06:12:30M , 06:13:00\n"
            "notes at the end\n")
    got = list(obs.druk_dat(text))
    check(got[:2] == [(date(1993, 1, 1), "06:39:10", "B"), (date(1994, 1, 1), "06:39:40", "K")],
          ".DAT: a time and its code per year column; an empty cell skipped")
    check(all(d.month != 2 or d.day != 29 for d, _, _ in got), ".DAT: 29 Feb dropped in the common years")
    check(len(got) == 2, ".DAT: 1993-95 have no 29 Feb")


def test_druk_001():
    text = ('"Day of"\n'
            '"", "1985", "1986", "1987", "1988"\n'
            '"02-Jan", "6:40:05K", "#N/A", "06:41:00", ""\n'
            '"29-Feb", "", "", "", "6:12:00B"\n')
    got = list(obs.druk_001(text))
    check(got == [(date(1985, 1, 2), "06:40:05", "K"), (date(1987, 1, 2), "06:41:00", ""),
                  (date(1988, 2, 29), "06:12:00", "B")], ".001: quoted cells, #N/A skipped, hours padded, a leap day")


def test_golan_and_zuriel():
    g = list(obs.golan("hebrew,date,time\nכ\"ה טבת,Jan-03-2010, 6:38:12\nbad line\n"))
    check(g == [(date(2010, 1, 3), "06:38:12", "")], "Golan: Mon-DD-YYYY and H:MM:SS")
    z = list(obs.zuriel(" 6:01:30,07/15/61\n05:59:59,12/31/92\nheader\n"))
    check(z == [(date(1961, 7, 15), "06:01:30", ""), (date(1992, 12, 31), "05:59:59", "")],
          "Zuriel: HH:MM:SS,MM/DD/YY in the 1900s")


def test_leap_doy():
    check(obs._leap_doy(1) == (1, 1) and obs._leap_doy(60) == (2, 29) and obs._leap_doy(61) == (3, 1)
          and obs._leap_doy(366) == (12, 31), "days of the year counted in a leap year (60 = 29 Feb)")


class FakeSheet:
    """A sheet laid out like Druk's spreadsheet: years in row 6 (column 4 on), days of the year in column 1."""

    def __init__(self, cells: dict):
        self.cells = cells
        self.nrows = 1 + max(r for r, _ in cells)
        self.ncols = 1 + max(c for _, c in cells)

    def cell_value(self, r, c):
        return self.cells.get((r, c), "")


def test_druk_xls():
    cells = {(6, 4): 1995.0, (6, 6): 1996.0, (6, 2): "note",
             (9, 1): 1.0, (9, 4): (6 * 3600 + 39 * 60 + 30) / 86400, (9, 5): " ב ", (9, 6): 42.0,
             (10, 1): 60.0, (10, 4): 0.26, (10, 6): (6 * 3600 + 12 * 60) / 86400, (10, 7): "מ",
             (11, 1): "total"}
    fake = types.ModuleType("xlrd")
    fake.open_workbook = lambda path: types.SimpleNamespace(sheets=lambda: [FakeSheet(cells)])
    saved = sys.modules.get("xlrd")
    sys.modules["xlrd"] = fake
    try:
        got = list(obs.druk_xls(Path("DRUK.XLS")))
    finally:
        if saved is None:
            sys.modules.pop("xlrd")
        else:
            sys.modules["xlrd"] = saved
    check(got == [(date(1995, 1, 1), "06:39:30", "B"), (date(1996, 2, 29), "06:12:00", "M")],
          ".XLS: fractions of a day, 42 = none, Hebrew codes as letters, 29 Feb only in a leap year")


def test_read_and_main(tmp: Path):
    golan = tmp / "Golan_2010.csv"
    golan.write_text("x,Jan-03-2010,6:38:12\nx,Jan-04-2010,6:38:30\n", encoding="utf-8")
    zuriel = tmp / "Zuriel_bb.csv"
    zuriel.write_text("06:00:00,01/04/10\n", encoding="utf-8")     # 1910: a different date from Golan's
    again = tmp / "golan_again.csv"
    again.write_text("x,Jan-03-2010,7:00:00\n", encoding="utf-8")   # the same date as the first file
    check(len(obs.read(golan)) == 2 and len(obs.read(zuriel)) == 1, "read() picks the format by file name")
    (tmp / "other.txt").write_text("06:00:00\n", encoding="utf-8")
    try:
        obs.read(tmp / "other.txt")
        raise AssertionError("expected an unknown format to be refused")
    except SystemExit as e:
        check("unknown format" in str(e), "an unknown file is refused")
    out = tmp / "out.csv"
    check(obs.main([str(golan), str(zuriel), str(again), "--out", str(out)]) == 0, "main() succeeds")
    lines = out.read_text().splitlines()
    check(lines[0].startswith("#") and "Etc/GMT-2" in lines[0] and lines[1] == "date,time,event,code",
          "the CSV says its time zone, then the header")
    check(lines[2:] == ["1910-01-04,06:00:00,sunrise,", "2010-01-03,06:38:12,sunrise,",
                        "2010-01-04,06:38:30,sunrise,"], "sorted by date; a date in two files keeps the first's")


def main():
    test_druk_dat()
    test_druk_001()
    test_golan_and_zuriel()
    test_leap_doy()
    test_druk_xls()
    with tempfile.TemporaryDirectory() as t:
        test_read_and_main(Path(t))
    print("all observations tests passed")


if __name__ == "__main__":
    main()
