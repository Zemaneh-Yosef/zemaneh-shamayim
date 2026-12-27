#!/bin/bash
# Installs or updates the combined weather request (open-meteo-air.service): sudo bash install-air.sh AIR_FOLDER
# AIR_FOLDER: the website's files it runs, made as README.md says. The version in use is kept in /var/lib/open-meteo/air.old
# and put back if the new one doesn't answer. Running it again with the same folder changes nothing.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Run it with sudo."; exit 1; }
[ $# = 1 ] || { echo "Usage: sudo bash install-air.sh AIR_FOLDER"; exit 1; }
HERE=$(dirname "$(readlink -f "$0")"); NEW=$(readlink -f "$1"); H=/var/lib/open-meteo; UNIT=/etc/systemd/system/open-meteo-air.service
URL='http://127.0.0.1:8793/v1/air?latitude=40.67820&longitude=-73.94420&sea=1'

# nothing is changed until these pass
for f in "$NEW/tools/air-server/main.js" "$NEW/assets/js/astro/open-meteo-path.js" "$HERE/open-meteo-air.service" $H/public/runs.json /usr/local/bin/deno; do
  [ -e "$f" ] || { echo "Missing: $f"; exit 1; }
done
# Older archives declared the version in the provider. Only fall back if the module is absent.
version_file="$NEW/assets/js/astro/air-version.js"
[ -f "$version_file" ] || version_file="$NEW/assets/js/astro/open-meteo-path.js"
want=$(sed -n 's/^export const AIR_VERSION = \([0-9]*\);.*/\1/p' "$version_file")
[ -n "$want" ] || { echo "No AIR_VERSION in $NEW"; exit 1; }

# the version it answers with, or nothing: the models are read into memory first, so it is given up to a minute
answers() {
  local v
  for _ in $(seq 12); do
    sleep 5
    v=$(curl -s --compressed -m 40 "$URL" | grep -o '^{"version":[0-9]*' | grep -o '[0-9]*$' || true)
    if [ -n "$v" ]; then echo "$v"; return; fi
  done
}

replaced=
rm -rf $H/air.new; mkdir $H/air.new
cp -r "$NEW/assets" "$NEW/tools" $H/air.new/
chown -R root:root $H/air.new; chmod -R u=rwX,go=rX $H/air.new
if [ -d $H/air ] && diff -rq $H/air $H/air.new > /dev/null; then
  rm -rf $H/air.new                       # the same files: air.old stays the version before them
elif [ -d $H/air ]; then
  rm -rf $H/air.old; mv $H/air $H/air.old; mv $H/air.new $H/air; replaced=1
else
  mv $H/air.new $H/air
fi
install -m 644 "$HERE/open-meteo-air.service" $UNIT
systemctl daemon-reload; systemctl enable --quiet open-meteo-air.service; systemctl restart open-meteo-air.service

got=$(answers)
if [ "$got" != "$want" ]; then
  echo "It answers version '${got:-none}' instead of $want: journalctl -u open-meteo-air -n 50"
  if [ -n "$replaced" ]; then
    rm -rf $H/air.failed; mv $H/air $H/air.failed; mv $H/air.old $H/air; systemctl restart open-meteo-air.service
    echo "The version before is back in use; this one is in $H/air.failed."
  fi
  exit 1
fi
echo "DONE: version $got"
