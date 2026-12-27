# Our own Open-Meteo

[Open-Meteo](https://github.com/open-meteo/open-meteo)'s software on our server, over a copy of the forecasts the website
uses (Europe with Israel, and North America). The website asks it first and Open-Meteo's hosted service when it can't
answer (its `assets/js/astro/open-meteo-server.js`).

- `refresh.sh`, every 5 minutes: compares each model's official record with the copy's and downloads the models with a
  new run, so the schedule is the weather services' own. Nothing is downloaded when nothing changed. Files no run has
  rewritten for 10 days are deleted first, and nothing is downloaded while less than 100 GB is free (`deploy/prebuild.sh`
  stops before that). A download is given up after 30 minutes, so that one that hangs doesn't hold up the others.
- `runs.py`: writes `runs.json`, by which the website knows which models of the copy are up to date (`checkedAt`, each one's
  last successful check, from the files in `checks/`). A model not checked for an hour is asked of the hosted service
  where it is needed; the others stay in use. The journal names it: `journalctl -u open-meteo-refresh | grep LATE`.
  Both scripts go in together. Websites and air services from before `checkedAt` read `refreshedAt`, the oldest check of all, so the
  order of updating doesn't matter, but they still use all of the copy or none.
- `open-meteo.service`: the API on that copy, on 127.0.0.1:8792. `open-meteo-archive.service`: past weather and haze,
  read from Open-Meteo's storage, on 8791.
- `open-meteo-air.service` (`install-air.sh`): a place's finished air in one answer, on 127.0.0.1:8793. Its code is the website's
  (`tools/air-server`, with `assets/`), in /var/lib/open-meteo/air.
- `nginx-*.conf`: their public address. Only our site and apps are answered, only what they ask for, with a limit an
  institution's shared address shouldn't reach (the numbers are in `nginx-limits.conf`). A new variable, model, app
  or site address has to be added there first.

## Install (December 2026: from the trial in ~/openmeteo-trial)

Run from this folder. The folders are on one disk, so moving the copy is immediate; the API is off in between, and the
website uses the hosted service meanwhile.

    systemctl --user disable --now openmeteo-refresh.timer openmeteo-local openmeteo-trial
    sudo useradd --system --home-dir /var/lib/open-meteo --shell /usr/sbin/nologin open-meteo
    sudo mkdir -p /var/lib/open-meteo/bin /var/lib/open-meteo/public /var/lib/open-meteo/archive
    sudo mv ~/openmeteo-trial/rootfs ~/openmeteo-trial/local /var/lib/open-meteo/
    sudo install -m 755 refresh.sh runs.py /var/lib/open-meteo/bin/
    sudo chown -R open-meteo:open-meteo /var/lib/open-meteo
    sudo chmod 755 /var/lib/open-meteo /var/lib/open-meteo/public
    sudo install -m 644 open-meteo.service open-meteo-archive.service open-meteo-refresh.service open-meteo-refresh.timer /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now open-meteo.service open-meteo-archive.service open-meteo-refresh.timer
    sudo install -m 644 nginx-limits.conf /etc/nginx/conf.d/open-meteo-limits.conf
    sudo mkdir -p /etc/nginx/snippets
    sudo install -m 644 nginx-location.conf /etc/nginx/snippets/open-meteo.conf

Then add `include /etc/nginx/snippets/open-meteo.conf;` to the `server { }` block of `hanetz.royzmanim.com`, and

    sudo nginx -t && sudo systemctl reload nginx
    curl -H 'Origin: https://royzmanim.com' https://hanetz.royzmanim.com/open-meteo/runs.json

### The combined request (`open-meteo-air.service`)

Its code is the website's, so installing it and updating it are the same steps, needed whenever the website's
`AIR_VERSION` (`assets/js/astro/open-meteo-path.js`) changes. Until it is done the website puts the air together itself.
Do it before the new website goes live, and visitors never notice: an answer of another version is left alone.

In a checkout of the website, with the new version committed, pack the files it runs and copy them over with this folder:

    git archive --prefix=air/ -o air.tar HEAD assets/js assets/libraries tools/air-server

On the server (Deno in /usr/local/bin, and the steps above done):

    tar xf air.tar && sudo bash /opt/zmanim-sky-server/deploy/open-meteo/install-air.sh air

It checks that the files are there, swaps them in and asks for a place's air: `DONE: version N`. If the new version doesn't
answer, the one before is put back by itself. To go back later, `install-air.sh /var/lib/open-meteo/air.old`.

`journalctl -u open-meteo-refresh` lists every download, its size and how long after publication it came.
