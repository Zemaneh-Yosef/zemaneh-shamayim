#!/usr/bin/env python3
"""Writes runs.json, what the website reads before asking this Open-Meteo server (its open-meteo-server.js):

    runs.py <data folder> <checks folder> <runs.json>

    {"refreshedAt": ms, "runs": {"ncep_hrrr_conus": {"availableAt": ms, "intervalMs": ms, "checkedAt": ms}, ...}}

checkedAt: when the model was last found up to date with Open-Meteo's own copy, or brought up to date (refresh.sh touches
<checks folder>/<model> then), so a model that falls behind shows it and the others stay in use. refreshedAt: the oldest of
all of these, for websites from before checkedAt, which use the whole copy or none of it. availableAt: when the
model's newest run reached this copy (the sync writes it in the copy's record), minutes after Open-Meteo's own record says.
Names are the ones Open-Meteo's API uses; one made of two downloads is as old as the older. A model that isn't here
yet is left out, and refreshedAt is then 0. Models not checked for an hour are named on the output (the journal).
"""
import json
import os
import sys
import time
from pathlib import Path

# the API's name: the downloads it is made of, the first being the one whose runs are told
NAMES = {"dwd_icon": ["dwd_icon_global_native"], "dwd_icon_eu": ["dwd_icon_eu_native"],
         "dwd_icon_d2": ["dwd_icon_d2_native", "dwd_icon_d2_ruc_native"],
         "ncep_hrrr_conus": ["ncep_hrrr_conus"], "ncep_gfs013": ["ncep_gfs013"], "ncep_gfs025": ["ncep_gfs025"],
         "cmc_gem_gdps": ["cmc_gem_gdps_15km", "cmc_gem_gdps_15km_upper_level"], "cmc_gem_rdps": ["cmc_gem_rdps_10km"],
         "cmc_gem_hrdps": ["cmc_gem_hrdps"],
         "meteofrance_sea_surface_temperature": ["meteofrance_sea_surface_temperature"], "cams_global": ["cams_global"]}
LATE_MS = 60 * 60 * 1000          # the website's MAX_COPY_AGE_MS: it stops using a model not checked for this long


def main(data: Path, checks: Path, out: Path) -> None:
    now = int(time.time() * 1000)
    runs, oldest, late = {}, now, []
    for name, folders in NAMES.items():
        try:
            checked = min(int((checks / f).stat().st_mtime * 1000) for f in folders)
            meta = json.loads((data / folders[0] / "static" / "meta.json").read_text())
            runs[name] = {"availableAt": meta["last_run_availability_time"] * 1000,
                          "intervalMs": meta["update_interval_seconds"] * 1000, "checkedAt": checked}
        except (OSError, ValueError, KeyError):
            checked = 0
        oldest = min(oldest, checked)
        if now - checked >= LATE_MS:
            late.append(f"{name} ({(now - checked) // 60000} min)" if checked else f"{name} (never)")
    tmp = out.with_suffix(".tmp")
    tmp.write_text(json.dumps({"refreshedAt": oldest, "runs": runs}))
    tmp.chmod(0o644)
    os.replace(tmp, out)
    if late:
        print("LATE, not used by the website: " + ", ".join(late), flush=True)


if __name__ == "__main__":
    main(*map(Path, sys.argv[1:4]))
