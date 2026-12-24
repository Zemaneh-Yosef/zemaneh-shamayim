# Our own Open-Meteo

[Open-Meteo](https://github.com/open-meteo/open-meteo)'s software on our server, over a copy of the forecasts the website
uses (Europe with Israel, and North America). The website asks it first and Open-Meteo's hosted service when it can't
answer (its `assets/js/astro/open-meteo-server.js`).

- `refresh.sh`, every 5 minutes: compares each model's official record with the copy's and downloads the models with a
  new run, so the schedule is the weather services' own. Nothing is downloaded when nothing changed. Files no run has
  rewritten for 10 days are deleted, and it stops when less than 100 GB is free.
- `runs.py`: writes `runs.json`, by which the website knows the copy is up to date.
- `open-meteo.service`: the API, on 127.0.0.1:8792. `nginx-*.conf`: its public address, with limits per visitor.

## Install (December 2026: from the trial in ~/openmeteo-trial)

Run from this folder. The folders are on one disk, so moving the copy is immediate; the API is off in between, and the
website uses the hosted service meanwhile.

    systemctl --user disable --now openmeteo-refresh.timer openmeteo-local openmeteo-trial
    sudo useradd --system --home-dir /var/lib/open-meteo --shell /usr/sbin/nologin open-meteo
    sudo mkdir -p /var/lib/open-meteo/bin /var/lib/open-meteo/public
    sudo mv ~/openmeteo-trial/rootfs ~/openmeteo-trial/local /var/lib/open-meteo/
    sudo install -m 755 refresh.sh runs.py /var/lib/open-meteo/bin/
    sudo chown -R open-meteo:open-meteo /var/lib/open-meteo
    sudo chmod 755 /var/lib/open-meteo /var/lib/open-meteo/public
    sudo install -m 644 open-meteo.service open-meteo-refresh.service open-meteo-refresh.timer /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now open-meteo.service open-meteo-refresh.timer
    sudo install -m 644 nginx-limits.conf /etc/nginx/conf.d/open-meteo-limits.conf
    sudo mkdir -p /etc/nginx/snippets
    sudo install -m 644 nginx-location.conf /etc/nginx/snippets/open-meteo.conf

Then add `include /etc/nginx/snippets/open-meteo.conf;` to the `server { }` block of `hanetz.royzmanim.com`, and

    sudo nginx -t && sudo systemctl reload nginx
    curl https://hanetz.royzmanim.com/open-meteo/runs.json

`journalctl -u open-meteo-refresh` lists every download, its size and how long after publication it came.
