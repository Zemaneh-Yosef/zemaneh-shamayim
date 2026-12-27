#!/usr/bin/env bash
# Prepare terrain and horizons ahead of requests (prebuild.py: `deploy/prebuild.sh --help` for all of it).
#
#   cd /opt/zmanim-sky-server
#   sudo -u zmanim-sky nohup deploy/prebuild.sh > prebuild.log 2>&1 &                  # after every deploy
#   sudo -u zmanim-sky nohup deploy/prebuild.sh --region-areas > prebuild.log 2>&1 &   # and all of Israel's areas
#   sudo -u zmanim-sky nohup deploy/prebuild.sh --fine --tiles > prebuild.log 2>&1 &   # the listed places' terrain
#   sudo -u zmanim-sky deploy/prebuild.sh --3d --only "Los Angeles"                    # the 3D view, one place
#   sudo -u zmanim-sky deploy/prebuild.sh --dry-run                                    # what it would do
#
# With no job named it does what a deploy needs: every horizon visitors have asked for (the API's cache, old
# keys included: keep the old files until this has run), the listed places' areas, and the regions' base
# surfaces. The API must be running: the horizons are asked of it, terrain.max_parallel at a time.
set -u
cd "$(dirname "$0")/.."
# Where the forecasts' copy is on this machine too, stop short of the free space its downloads need (refresh.sh, in GiB):
# by what the copy itself takes without its fixed heights (20 GiB, December 2026), which a new set of runs can need beside it
COPY_GIB=20
if [ -d /var/lib/open-meteo ]; then
  need=$(sed -n 's/^MIN_FREE_GB=\([0-9]*\).*/\1/p' deploy/open-meteo/refresh.sh)
  [ -n "$need" ] || { echo "No MIN_FREE_GB in deploy/open-meteo/refresh.sh"; exit 1; }
  set -- --min-free-gb $(( (need + COPY_GIB) * 1073741824 / 1000000000 )) "$@"      # an option given by hand comes later, and wins
fi
exec venv/bin/python -m zemaneh_shamayim.server.prebuild "$@"
