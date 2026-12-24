#!/usr/bin/env bash
# Upgrade the server from this clone: README's "Upgrading" steps, in order, stopping at the first error.
#
#   cd ~/zemaneh-shamayim          # your clone, as its owner: the script calls sudo where it needs it
#   deploy/upgrade.sh --dry-run    # what would change; only fetches from the remote
#   deploy/upgrade.sh              # shows the same, asks, then upgrades
#
# Options: --dry-run   change nothing
#          --yes       don't ask
#          --no-pull   install the clone as it is
#
# config.json, the venv and the data are kept. It never rebuilds or deletes terrain: see README, "Upgrading".
# $ZMANIM_SKY_APP and $ZMANIM_SKY_UNITS are the installation and systemd's folder, if they are elsewhere.
set -euo pipefail

APP=${ZMANIM_SKY_APP:-/opt/zmanim-sky-server}
UNITS=${ZMANIM_SKY_UNITS:-/etc/systemd/system}
STATUS_WAIT_S=${ZMANIM_SKY_STATUS_WAIT_S:-60}
SERVICE_USER=zmanim-sky
API=zmanim-sky-api.service
STOPPED=(zmanim-sky-fetch.timer zmanim-sky-gefs.timer "$API")

DRY_RUN=0 YES=0 PULL=1
STAGE=before       # before, stopped (the old code is in place), copied (the new code is), started
START=()           # the units to start again
KEPT=()            # units edited on this machine

say() { printf '\n== %s\n' "$*"; }
die() { printf 'upgrade.sh: %s\n' "$*" >&2; exit 1; }

on_exit() {
  local code=$?
  [ "$code" != 0 ] || return 0
  case "$STAGE" in
    before) echo "Stopped before anything was installed: the server runs as it did." >&2 ;;
    stopped)
      echo "Failed before the new code was in place: starting the old one again." >&2
      start_units || echo "That failed too: see 'systemctl status $API'." >&2 ;;
    copied)
      echo "FAILED with the new code in place and the services STOPPED. Fix the error above and run this again;" >&2
      echo "or start them as they are: sudo systemctl start ${START[*]:-}" >&2 ;;
    started) echo "The upgrade is installed, but the check above failed." >&2 ;;
  esac
}

start_units() {
  [ ${#START[@]} = 0 ] || sudo systemctl start "${START[@]}"
}

check_clone() {
  [ "$(id -u)" != 0 ] || [ -z "${SUDO_USER:-}" ] ||
    die "run it without sudo: it calls sudo itself, and git should run as you"
  git rev-parse --git-dir > /dev/null || die "$PWD is not a git clone"
  [ -e "$APP/config.json" ] && [ -x "$APP/venv/bin/pip" ] || die "no installation in $APP (README, \"Install\")"
  local changes
  changes=$(git status --short --untracked-files=no)
  [ -z "$changes" ] || die "the clone has uncommitted changes; commit or undo them first:
$changes"
}

# Bring the clone up to date, and go on with the new version of this script if that changed anything.
pull() {
  say "New commits"
  git fetch --quiet
  local old args=(--no-pull)
  old=$(git rev-parse HEAD)
  git --no-pager log --oneline 'HEAD..@{upstream}'
  [ "$DRY_RUN" = 0 ] || return 0
  git merge --quiet --ff-only '@{upstream}'
  if [ "$(git rev-parse HEAD)" != "$old" ]; then
    [ "$YES" = 0 ] || args+=(--yes)
    exec bash deploy/upgrade.sh "${args[@]}"
  fi
  echo "(none)"
}

show_files() {
  say "Files that differ from $APP"
  [ "$DRY_RUN" = 0 ] || echo "(compared with the clone as it is now, without any new commits above)"
  local f n=0
  while IFS= read -r -d '' f; do
    cmp -s -- "$f" "$APP/$f" || { echo "  $f"; n=$((n + 1)); }
  done < <(git ls-files -z)
  echo "$n files"
}

# A unit that is neither the version installed last nor the new one was edited here (ReadWritePaths= for another
# data_dir, say): it is kept. This has to look before the copy replaces the version installed last.
find_edited_units() {
  local new name
  for new in deploy/*.service deploy/*.timer; do
    name=$(basename "$new")
    [ -e "$UNITS/$name" ] || continue
    cmp -s "$UNITS/$name" "$new" || cmp -s "$UNITS/$name" "$APP/deploy/$name" || KEPT+=("$name")
  done
  [ ${#KEPT[@]} = 0 ] || say "Edited on this machine, so not replaced: ${KEPT[*]}"
}

confirm() {
  [ "$YES" = 0 ] || return 0
  [ -t 0 ] || die "nobody to ask: use --yes"
  local answer
  read -r -p $'\nInstall this? The API is down meanwhile. [y/N] ' answer
  case "$answer" in y|Y|yes) ;; *) die "not confirmed" ;; esac
}

stop_units() {
  local unit
  # The enabled ones, not the running ones: a run after a failed one has to start them too
  for unit in "${STOPPED[@]}"; do
    if systemctl is-enabled --quiet "$unit" 2> /dev/null; then START+=("$unit"); fi
  done
  say "Stopping ${START[*]:-nothing: no unit is enabled}"
  STAGE=stopped
  [ ${#START[@]} = 0 ] || sudo systemctl stop "${START[@]}"
}

# Only files git tracks are copied, so nothing else lying in the clone reaches the server. --delay-updates puts
# them all in place at the end: a copy that fails on the way leaves the old code whole.
install_code() {
  say "Copying the code"
  git ls-files -z |
    sudo rsync -a --checksum --from0 --files-from=- --delay-updates --chmod=go+rX --chown=root:root ./ "$APP/"
  STAGE=copied
  sudo chown "$SERVICE_USER:" "$APP/config.json"      # it can hold tokens
  sudo chmod 600 "$APP/config.json"
}

build_kernel() {
  say "Building the compiled angles"
  if ! command -v cargo > /dev/null; then
    echo "cargo is not installed: numpy does it, slower"
  elif ! (cd "$APP" && sudo cargo build --release --manifest-path zemaneh_shamayim/terrain/native/Cargo.toml); then
    echo "WARNING: the build failed: numpy does it, slower, until it is built (README, \"Install\")" >&2
  fi
}

install_packages() {
  say "Python packages"
  local lock=()
  [ ! -e "$APP/requirements.lock" ] || lock=(-c "$APP/requirements.lock")
  sudo "$APP/venv/bin/pip" install --quiet -r "$APP/requirements.txt" "${lock[@]}"
}

install_units() {
  say "systemd units"
  local new name
  for new in deploy/*.service deploy/*.timer; do
    name=$(basename "$new")
    case " ${KEPT[*]:-} " in
      *" $name "*) echo "kept $UNITS/$name; compare it with $APP/deploy/$name" ;;
      *) sudo install -m 644 "$new" "$UNITS/$name" ;;
    esac
  done
  sudo systemctl daemon-reload
}

# Reads config.json as the service's user; prints only section names or the API's address
from_config() {
  sudo -u "$SERVICE_USER" python3 - "$APP" "$1" <<'PY'
import json, sys
app, what = sys.argv[1:]
example, config = (json.load(open(f"{app}/{n}", encoding="utf-8")) for n in ("config.example.json", "config.json"))
if what == "new-sections":
    print(*sorted(set(example) - set(config)))
else:
    api = config.get("api", {})
    host = api.get("host", "127.0.0.1")
    host = {"": "127.0.0.1", "0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
    host = f"[{host}]" if ":" in host else host
    print(f"http://{host}:{api.get('port', 8787)}/v1/status")
PY
}

show_new_sections() {
  local new
  new=$(from_config new-sections)
  [ -z "$new" ] || say "In config.example.json but not in config.json (the defaults apply): $new"
}

check_status() {
  local url i
  case " ${START[*]:-} " in
    *" $API "*) ;;
    *) echo "$API is not enabled, so it was not started"; return 0 ;;
  esac
  url=$(from_config status-url)
  say "Waiting for $url"
  for ((i = 0; i < STATUS_WAIT_S; i++)); do
    if curl -fsS --max-time 5 -o /dev/null "$url" 2> /dev/null; then
      echo "the API answers"
      return 0
    fi
    sleep 1
  done
  sudo journalctl -u "$API" -n 40 --no-pager >&2 || true
  die "the API did not answer after $STATUS_WAIT_S tries; its log is above"
}

main() {
  while [ $# -gt 0 ]; do
    case "$1" in
      --dry-run) DRY_RUN=1 ;;
      --yes) YES=1 ;;
      --no-pull) PULL=0 ;;
      -h|--help) sed -n '2,/^set /{/^set /d;s/^# \{0,1\}//;p}' "$0"; exit 0 ;;
      *) die "unknown option $1 (--help lists them)" ;;
    esac
    shift
  done
  cd "$(dirname "$0")/.."
  trap on_exit EXIT
  check_clone
  [ "$PULL" = 0 ] || pull
  show_files
  find_edited_units
  if [ "$DRY_RUN" = 1 ]; then
    say "Dry run: nothing was changed"
    exit 0
  fi
  confirm
  sudo -v                  # asks for the password now, while the server still runs
  stop_units
  install_code
  build_kernel
  install_packages
  install_units
  show_new_sections
  say "Starting ${START[*]:-nothing}"
  start_units
  STAGE=started
  check_status
  say "Done: $(git --no-pager log -1 --format='%h %s')"
  echo "If this version changes the horizons' cache key or the terrain, prepare them again: README, \"Upgrading\"."
}

# One line, read whole before it runs: the pull may replace this file
main "$@"; exit
