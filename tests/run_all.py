"""Runs every test (or those whose names contain an argument), each in its own process, and sums them up.
The same command on Linux, macOS and Windows:

    python3 tests/run_all.py                  # all of them
    python3 tests/run_all.py light sky        # test_light_pollution.py, test_sky_change.py, ...
    python3 tests/run_all.py -v               # show each test's output as well

A test that needs a package that isn't installed (rasterio, h5py, ...) counts as failed, with the import error
in its output. Exit status 0 only when every test run passed.
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def run(test: Path, verbose: bool) -> tuple[bool, float, str]:
    """(passed, seconds, output) of one test file run with this Python from the repository folder."""
    t0 = time.monotonic()
    p = subprocess.run([sys.executable, str(test)], cwd=HERE.parent, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    out = p.stdout + p.stderr
    if verbose:
        print(out)
    return p.returncode == 0, time.monotonic() - t0, out


def main(argv: list[str]) -> int:
    verbose = "-v" in argv
    words = [a for a in argv if a != "-v"]
    tests = [t for t in sorted(HERE.glob("test_*.py")) if not words or any(w in t.stem for w in words)]
    if not tests:
        print(f"no test matches {' '.join(words)}")
        return 1
    failed = []
    for t in tests:
        ok, s, out = run(t, verbose)
        print(f"{'PASS' if ok else 'FAIL'}  {t.stem:28} {s:6.1f} s", flush=True)
        if not ok:
            failed.append(t.stem)
            if not verbose:
                print("      " + "\n      ".join(out.strip().splitlines()[-15:]))
    print(f"\n{len(tests) - len(failed)} of {len(tests)} passed" + (f"; failed: {', '.join(failed)}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
