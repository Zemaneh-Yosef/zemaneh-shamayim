#!/bin/bash
# Keeps this server's copy of Open-Meteo's forecasts as new as the official one. Run every few minutes (a timer):
# each model's own record on Open-Meteo's public storage (meta.json, published once a run is all there) is compared
# with the copy's, and a model is downloaded only when a newer run is out.
#
#     refresh.sh [model ...]      # default: every model below; heights by name only (copernicus_dem90, 10.5 GB, once)
#
# OPEN_METEO_HOME: the folder with rootfs/ (the software), local/ (the copy) and public/ (runs.json, for the website).
# OPEN_METEO_UNTIL (YYYY-MM-DD): a trial's last day.
set -u
T=${OPEN_METEO_HOME:?}; R=$T/rootfs; HERE=$(dirname "$(readlink -f "$0")")
export DATA_DIRECTORY=$T/local/ ICU_TIMEZONE_FILES_DIR=$R/usr/share/zoneinfo-icu/44/le
LP=$R/lib/x86_64-linux-gnu:$R/usr/lib/x86_64-linux-gnu:$R/usr/lib/swift/linux
STORAGE=https://openmeteo.s3.amazonaws.com/data
MIN_FREE_GB=100          # a choice: the rest of the disk is the terrain server's
KEEP_DAYS=10             # files no run has rewritten for this long; the website asks for yesterday at the earliest
[ -n "${OPEN_METEO_UNTIL:-}" ] && [ "$(date +%F)" \> "$OPEN_METEO_UNTIL" ] && exit 0
exec 9>"$T/sync.lock"; flock -n 9 || exit 0             # the last one is still downloading

# the website's pressure levels (open-meteo-path.js: DEFAULT_LEVELS_MB, GEM_LEVELS_MB, HIGH_LEVELS_MB)
levels(){ local v=temperature_2m,pressure_msl,surface_pressure l; for l in "$@"; do v=$v,temperature_${l}hPa,geopotential_height_${l}hPa; done; echo $v; }
STD=$(levels 1000 975 950 925 900 850 800 700 600 500)
GEM=$(levels 1015 1000 985 970 950 925 900 875 850 800 700 600 500)
box(){ echo "[[$1,$2],[$3,$2],[$3,$4],[$1,$4],[$1,$2]]"; }        # west south east north
# each region with the 400 km the light's paths reach beyond it
EUROPE=$(box -31 25 68 75); NAMERICA=$(box -150 20 -45 75); CANADA=$(box -148 37 -44 75)
what(){ case $1 in                                                # variables and area of a model
  ncep_hrrr_conus|dwd_icon_eu_native|dwd_icon_d2_native|dwd_icon_d2_ruc_native) echo "$STD";;
  dwd_icon_global_native) echo "$STD --polygon [[$EUROPE]]";;
  ncep_gfs025|ncep_gfs013) echo "$STD --polygon [[$EUROPE],[$NAMERICA]]";;
  cmc_gem_hrdps|cmc_gem_rdps_10km) echo "$GEM";;
  cmc_gem_gdps_15km|cmc_gem_gdps_15km_upper_level) echo "$GEM --polygon [[$CANADA]]";;
  cams_global) echo aerosol_optical_depth;;
  meteofrance_sea_surface_temperature) echo sea_surface_temperature;;    # what Open-Meteo answers with; once a day
  copernicus_dem90) echo static;; esac; }
# icon_seamless in central Europe is also made of ICON-D2-RUC, hourly
MODELS="ncep_hrrr_conus dwd_icon_eu_native dwd_icon_d2_native dwd_icon_d2_ruc_native dwd_icon_global_native ncep_gfs025 ncep_gfs013
 cmc_gem_hrdps cmc_gem_rdps_10km cmc_gem_gdps_15km cmc_gem_gdps_15km_upper_level cams_global
 meteofrance_sea_surface_temperature"

# when the newest run was finished: the same in the official record and in a copy of it (a copy's "availability" is when
# it arrived here)
finished(){ grep -oE '"last_run_modification_time": ?[0-9]+' | grep -oE '[0-9]+$'; }
# without it, places just outside ICON-D2's area come back without their height
D2=dwd_icon_d2/static/HSURF.om
[ -s "$T/local/$D2" ] || { mkdir -p "$T/local/${D2%/*}"; curl -sf -m 60 "$STORAGE/$D2" -o "$T/local/$D2.part" && mv "$T/local/$D2.part" "$T/local/$D2"; }
failed=0
for m in ${*:-$MODELS}; do
  if [ $m != copernicus_dem90 ]; then
    new=$(curl -sf -m 20 "$STORAGE/$m/static/meta.json" | finished) || { echo "$m: its record can't be read"; failed=1; continue; }
    old=$(finished 2>/dev/null < "$T/local/$m/static/meta.json" || true)
    [ "$new" = "$old" ] && continue
  fi
  free=$(df --output=avail -BG "$T" | tail -1 | tr -dc 0-9); [ "$free" -lt $MIN_FREE_GB ] && { echo "STOP: $free GB free"; exit 1; }
  t=$(date +%s); a=$(awk '/eth0/{print $2}' /proc/net/dev); days=3; [ $m = copernicus_dem90 ] && days=3650
  (cd "$R/app" && "$R/lib64/ld-linux-x86-64.so.2" --library-path "$LP" ./openmeteo-api sync $m $(what $m) --past-days $days \
    --concurrent 16 --max-concurrent-reads 16) 2>&1 | grep -E "rror|atal" | tail -3 | cut -c1-220
  x=${PIPESTATUS[0]}; [ $x = 0 ] || failed=1
  now=$(finished 2>/dev/null < "$T/local/$m/static/meta.json" || true)
  [ $x = 0 ] && [ $m != copernicus_dem90 ] && [ "${now:-0}" -lt "$new" ] && { echo "$m: the new run did not arrive"; failed=1; }
  echo "$(date +%FT%T) $m exit $x $(( $(date +%s)-t )) s, machine received $(( ($(awk '/eth0/{print $2}' /proc/net/dev)-a)/1000000 )) MB, published $(( ($(date +%s)-${new:-0})/60 )) min ago"
done
# the website uses this copy only while runs.json says a check has succeeded lately
[ $failed = 0 ] && [ $# = 0 ] && python3 "$HERE/runs.py" "$T/local" "$T/public/runs.json"
old=$(find "$T/local" -type f -name "chunk_*.om" -mtime +$KEEP_DAYS -print -delete | wc -l); [ "$old" = 0 ] || echo "$old old files deleted"
exit $failed
