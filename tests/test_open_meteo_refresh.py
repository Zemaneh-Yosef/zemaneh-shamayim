"""deploy/open-meteo/refresh.sh and runs.py on a made-up copy, with stand-ins for curl, df and Open-Meteo's software
(Linux, with bash, flock and timeout; skipped elsewhere): one model that fails, hangs or doesn't fit on the disk
falls behind alone, the others stay current in runs.json; a full disk is given the old files' room first.

    python3 tests/test_open_meteo_refresh.py
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

DEPLOY = Path(__file__).resolve().parent.parent / "deploy" / "open-meteo"
HOUR = 3600

CURL = r"""#!/bin/bash
url=; out=; while [ $# -gt 0 ]; do case "$1" in -o) out=$2; shift ;; http*) url=$1 ;; esac; shift; done
if [ -n "$out" ]; then echo x > "$out"; exit; fi
m=${url#*/data/}; m=${m%%/*}
case " $UNREADABLE " in *" $m "*) exit 22 ;; esac
echo "{\"last_run_modification_time\": $RUN, \"x\": 1}"
"""
DF = r"""#!/bin/bash
printf 'Avail\n %sG\n' "$FREE"
"""
SYNC = r"""#!/bin/bash
m=$5; echo "$m" >> "$LOG"                            # --library-path LP ./openmeteo-api sync MODEL
case " $FAILS " in *" $m "*) echo "Error: made to fail"; exit 1 ;; esac
case " $HANGS " in *" $m "*) cp "$OPEN_METEO_HOME/public/runs.json" "$OPEN_METEO_HOME/during.json"; sleep 60 ;; esac
mkdir -p "$DATA_DIRECTORY/$m/static"
echo "{\"last_run_modification_time\": $RUN, \"last_run_availability_time\": $RUN, \"update_interval_seconds\": 3600}" > "$DATA_DIRECTORY/$m/static/meta.json"
"""


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("  ok:", msg)


def main() -> int:
    if os.name == "nt" or not all(shutil.which(c) for c in ("bash", "flock", "timeout")):
        print("skipped: needs Linux with bash, flock and timeout")
        return 0
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        home, tools = d / "home", d / "tools"
        for p in ("rootfs/app", "rootfs/lib64", "local", "public"):
            (home / p).mkdir(parents=True)
        tools.mkdir()
        for path, text in ((tools / "curl", CURL), (tools / "df", DF), (home / "rootfs/lib64/ld-linux-x86-64.so.2", SYNC)):
            path.write_text(text)
            path.chmod(0o755)
        shutil.copy(DEPLOY / "runs.py", d)
        script = (DEPLOY / "refresh.sh").read_text()
        models = re.search(r'MODELS="([^"]*)"', script)[1].split()
        check(script.count("MODEL_LIMIT=30m") == 1, "a download has a time limit (2 s in this test)")
        (d / "refresh.sh").write_text(script.replace("MODEL_LIMIT=30m", "MODEL_LIMIT=2s"))
        log, status = d / "log", home / "public/runs.json"
        first = int(time.time()) - 5 * HOUR

        def refresh(run, free=500, **env):
            log.write_text("")
            p = subprocess.run(["bash", str(d / "refresh.sh")], capture_output=True, text=True, env={
                **os.environ, "PATH": f"{tools}:{os.environ['PATH']}", "OPEN_METEO_HOME": str(home), "LOG": str(log),
                "RUN": str(run), "FREE": str(free), "UNREADABLE": "", "FAILS": "", "HANGS": "", **env})
            return p.returncode, log.read_text().split(), json.loads(status.read_text()), p.stdout + p.stderr

        def age_all(hours):
            for f in (home / "checks").iterdir():
                os.utime(f, (time.time() - hours * HOUR,) * 2)

        def current(s):
            return {k for k, r in s["runs"].items() if time.time() * 1000 - r["checkedAt"] < HOUR * 1000}

        code, asked, s, out = refresh(first)
        check(code == 0 and asked == models, f"from nothing: every model downloaded ({out[-300:] if code else 'ok'})")
        everything = set(s["runs"])
        check(len(everything) == 11 and current(s) == everything and time.time() * 1000 - s["refreshedAt"] < 60_000, "all current")
        age_all(2)
        code, asked, s, _ = refresh(first)
        check(code == 0 and not asked and current(s) == everything, "nothing new: nothing downloaded, all found current")

        for what, env, lost in (
                ("its record can't be read", {"UNREADABLE": "ncep_hrrr_conus"}, {"ncep_hrrr_conus"}),
                ("its download fails", {"FAILS": "cams_global"}, {"cams_global"}),
                ("one of the two behind a name fails", {"FAILS": "dwd_icon_d2_ruc_native"}, {"dwd_icon_d2"}),
                ("its download hangs", {"HANGS": "cmc_gem_hrdps"}, {"cmc_gem_hrdps"})):
            age_all(2)
            first += 60
            t = time.time()
            code, _, s, out = refresh(first, **env)
            check(code != 0 and current(s) == everything - lost, f"{what}: only {', '.join(lost)} falls behind")
            check(time.time() * 1000 - s["refreshedAt"] > HOUR * 1000, "  an older website, which uses all or nothing, is told so")
            check(f"LATE, not used by the website: {', '.join(lost)} (" in out, "  and the journal names it")
            if "HANGS" in env:
                check(time.time() - t < 30, "  given up on")
                check("ncep_hrrr_conus" in current(json.loads((home / "during.json").read_text())), "  the others told of meanwhile")
            code, asked, s, _ = refresh(first)
            check(code == 0 and len(asked) == 1 and current(s) == everything, "  then only that one is downloaded, and all is current")

        old, new = home / "local/ncep_gfs025/chunk_1.om", home / "local/ncep_gfs025/chunk_2.om"
        for f in (old, new):
            f.write_text("x")
        os.utime(old, (time.time() - 11 * 24 * HOUR,) * 2)
        age_all(2)
        code, asked, s, out = refresh(first, free=99)
        check(code == 0 and not asked and current(s) == everything, "disk nearly full, nothing new: all still current")
        check(not old.exists() and new.exists(), "  and the old files are deleted")
        age_all(2)
        code, asked, s, out = refresh(first + 60, free=99)
        check(code != 0 and not asked and not current(s) and "NOT DOWNLOADED, 99 GB free" in out, "  new runs aren't downloaded, and it says so")
        code, asked, s, _ = refresh(first + 60, free=100)
        check(code == 0 and asked == models and current(s) == everything, "room again: all downloaded")
    print("all ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
