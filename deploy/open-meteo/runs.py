#!/usr/bin/env python3
"""Writes runs.json, what the website reads before asking this Open-Meteo server (its open-meteo-server.js):

    runs.py <data folder> <runs.json>

    {"refreshedAt": ms, "runs": {"ncep_hrrr_conus": {"availableAt": ms, "intervalMs": ms}, ...}}

refreshedAt: now (refresh.sh runs this only when every model's record was read and every download succeeded, so a
copy that falls behind shows it). availableAt: when the model's newest run reached this copy (the sync writes it in the copy's
record), minutes after Open-Meteo's own record says. Names are the ones Open-Meteo's API uses.
"""
import json
import os
import sys
import time
from pathlib import Path

NAMES = {"dwd_icon": "dwd_icon_global_native", "dwd_icon_eu": "dwd_icon_eu_native", "dwd_icon_d2": "dwd_icon_d2_native",
         "ncep_hrrr_conus": "ncep_hrrr_conus", "ncep_gfs013": "ncep_gfs013", "ncep_gfs025": "ncep_gfs025",
         "cmc_gem_gdps": "cmc_gem_gdps_15km", "cmc_gem_rdps": "cmc_gem_rdps_10km", "cmc_gem_hrdps": "cmc_gem_hrdps"}


def main(data: Path, out: Path) -> None:
    runs = {}
    for name, folder in NAMES.items():
        meta = json.loads((data / folder / "static" / "meta.json").read_text())
        runs[name] = {"availableAt": meta["last_run_availability_time"] * 1000,
                      "intervalMs": meta["update_interval_seconds"] * 1000}
    tmp = out.with_suffix(".tmp")
    tmp.write_text(json.dumps({"refreshedAt": int(time.time() * 1000), "runs": runs}))
    tmp.chmod(0o644)
    os.replace(tmp, out)


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
