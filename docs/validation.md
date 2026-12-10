# Validation: checking against observed sunrises

How well the computed visible sunrise matches sunrises people actually timed, and the tools used to check
it. See [How it works](how-it-works.md) for what is being checked.

**Summary:** on Rav Druk's 519 usable sunrises at Armon HaNatziv (1993–96; horizons from the live server's terrain: FathomDEM v1.0 layers plus the fine near-range
terrain within 10 km), the computed visible sunrise with ERA5's air along the path is 0.0 s on average
and 10.6 s rms (11.5 s with Jerusalem's monthly normals and Keller & Hall's inversion rule); his 1,400 sunrises
of 1985–92 and Yisroel Golan's 200 at Nevei Yaakov rank the same. Rav Zuriel's 88 sunrises in Bnei Brak (1961–92),
on the coast, do not: there ERA5 and the normals do not help, and the standard refraction is best (10.5 s rms).
On the SRTM horizons of the October 2026 run the ERA5 figures are 10.6 s (1993–96) and 12.1 s (1985–92).

## ERA5 profiles for past dates (`era5_profiles.py`)

The forecast and the climatology can't be checked against sunrises someone watched years ago. ERA5
(ECMWF's reanalysis: the air hour by hour since 1940, 0.25°, 37 pressure levels) can.
`era5_profiles.py` writes, for any past dates, exactly what `/v1/path-profiles` would have served (same
JSON, `"source": "era5"`), built by the same code: columns along the Sun's azimuth, on the real ground
(when the config enables `api.follow_terrain`, which is off by default; `--no-follow-terrain` turns it off for one run). royzmanimwebsite's `_denoDebug/validateSunrise.mjs`
then computes the visible sunrise for each observation with those profiles, with monthly normals (with and
without Keller & Hall's inversion rule) and with the standard refraction, and reports observed minus
computed: mean, mean absolute and rms, overall and by month.

The commands for the three sites (from the server folder; the dates files are the observation CSVs below):

```sh
venv/bin/pip install cdsapi            # and a CDS key in ~/.cdsapirc (https://cds.climate.copernicus.eu/how-to-api)
# horizons: Keller's spots, point mode, eye height above sea level from --height. make_horizon.py builds them from the
# server's terrain, read only: with the server's config (--config PATH, default the file serve.py reads), or, where that
# is not readable (0600), from the server's folders: --layers is its merged bare-earth tiles (<terrain.layers.dir>/<signature>;
# /v1/terrain-version names the signatures: FathomDEM v1.0 in Israel), --fine its fine near-range chunks
# (<terrain.fine.dir>/<signature>, within 10 km), --tiles its plain tiles
L=/var/lib/zmanim-sky/dem-layers/4f4ce687ec
F=/var/lib/zmanim-sky/dem-fine/ce251f1e25
A="--layers $L --fine $F --tiles /var/lib/zmanim-sky/tiles --no-download"
venv/bin/python -m zemaneh_shamayim.terrain.make_horizon 31.74855 35.23744 --height 754.9 $A --out armon.json
venv/bin/python -m zemaneh_shamayim.terrain.make_horizon 31.84216 35.24649 --height 692.5 $A --out golan-horizon.json
venv/bin/python -m zemaneh_shamayim.terrain.make_horizon 32.08432 34.83216 --height 52 $A --out zuriel-horizon.json
# the coordinates are rounded to 5 decimals, as /v1/horizon rounds them, so the horizons equal the server's; --srtm: raw SRTM only
# ERA5 path profiles (--cache keeps the downloaded box, so a rerun downloads nothing)
venv/bin/python -m zemaneh_shamayim.validation.era5_profiles --lat 31.748553 --lon 35.237436 --dates druk.csv --event sunrise --cache era5-cache --out era5-druk.json -v
venv/bin/python -m zemaneh_shamayim.validation.era5_profiles --lat 31.842162 --lon 35.246491 --dates golan.csv --event sunrise --cache era5-cache --out era5-golan.json -v
venv/bin/python -m zemaneh_shamayim.validation.era5_profiles --lat 32.084319 --lon 34.832159 --dates zuriel.csv --event sunrise --cache era5-cache --out era5-zuriel.json -v
# in royzmanimwebsite (Keller's times are Israel standard time all year, so --tz Etc/GMT-2):
node _denoDebug/validateSunrise.mjs --obs druk-9396.csv --tz Etc/GMT-2 --horizon armon.json \
     --profiles era5=era5-druk.json --normals jerusalem-normals.json --csv out.csv
```

The observations are in Israel standard time all year, so use `--tz Etc/GMT-2`. With `Asia/Jerusalem` the daylight-saving dates come out an hour
off: 266 of the 521 observations of 1993–96 differ by more than 300 s (mean −1,827 s).

For the 1993–96 subset, split the dates: `druk-9396.csv` holds the rows of `druk.csv` dated 1993 or later and
`druk-8592.csv` those up to 1992 (the same header lines, then `date,time,event,code`). `validateSunrise.mjs`
does not drop outliers: the figures below drop, after the run, every observation where any method differs
from the observation by more than 300 s.

Where the ERA5 data comes from (`--source`):

* `cds` (default): the Copernicus Climate Data Store. Only a box around the paths is requested, a month at
  a time and only the hours around the events: a few MB a year. Needs a free account, its key, and the ERA5
  licences accepted on that account (a key alone is refused); requests queue.
* `ncar`: NSF NCAR's copy on AWS (no key; `pip install h5py fsspec requests aiohttp`). It stores the whole
  globe per hour in one compressed chunk, so each hour of temperature and geopotential means reading
  ~110 MB (only the box is kept): about 20 GB per 100 sunrises, ~1 min per month of observations with
  `--parallel 8`.

Either way the box is kept in `--cache` (default `<data_dir>/era5`). `--nc-dir` reads files you downloaded
yourself instead. ERA5 has no 80 m / 100 m levels (its lowest are 1000 / 975 / 950 / 925 mb), so it checks
the path, the terrain and the ground-following but not the GFS boundary-layer levels.

## The observations (`observations.py`)

`--dates` takes any file with a date at the start of each line (the observations CSV itself:
`date,time[,event]`, local time). `observations.py` writes that CSV from Chaim Keller's observation files
([chaimkeller/software](https://github.com/chaimkeller/software), `observations-all-places/`): Rabbi Druk's at Armon HaNatziv 1985–96
(`DRUK_10 yr. observations.XLS`, the fullest: 1,921 sunrises; also `DRUK.001`, `DRUK9396.DAT`), Yisroel Golan's at Nevei
Yaakov 2009–13 (200), Rabbi Zuriel's in Bnei Brak 1961–92 (88); all in standard time all year (`--tz Etc/GMT-2`).
The spreadsheet needs `xlrd` (in requirements.txt):

```sh
venv/bin/python -m zemaneh_shamayim.validation.observations "DRUK_10 yr. observations.XLS" --out druk.csv     # all of Druk's, 1985-96
venv/bin/python -m zemaneh_shamayim.validation.observations Golan_20*.csv --out golan.csv
venv/bin/python -m zemaneh_shamayim.validation.observations Zuriel_*.csv --out zuriel.csv
```

Places and eye heights (above sea level):

| observations | latitude, longitude | eye |
|---|---|---|
| Druk, Armon HaNatziv (Keller's DRUK program; Keller & Hall) | 31.748553, 35.237436 | 754.9 m |
| Golan, Nevei Yaakov ("MA" shul) | 31.842162, 35.246491 | 692.5 m (ground) |
| Zuriel, Bnei Brak | 32.084319, 34.832159 | 52 m |

Zuriel's point is Keller's "fictitious observation point" (`optZuriel` in `Drukfrm.frm`), an average of three places near
Ponevezh at 52 m, whose locations and heights Keller & Hall (2022) say were surmised. The eye height moves the
mean by +0.5 s per metre (the horizon rises as the eye does): the −6 s mean of the normals and ERA5 vanishes near 64 m
(65 m for the normals, 64 m for ERA5, 55 m for the standard refraction), and the rms of the normals and ERA5 is lowest at 60–70 m
(10.7–11.2 s). The point is 8.4 m above the FathomDEM v1.0 ground there (43.6 m).

The monthly normals are Rabbi Keller's monthly minimum and mean temperatures in `Drukfrm.frm`
(`observations-all-places/`, routine `cmdRunNetzski6_Click`), one pair of rows per site (Druk, Golan, Zuriel):
`jerusalem-normals.json`, `golan-normals.json`, `bneibrak-normals.json`. All 12 × 2 values of each were
checked against the `.frm`.

Keller's file has two mis-recorded Druk sunrises, 1993-02-17 (+578 s) and 1993-04-27 (−1,210 s). They are
dropped in the figures below (|difference| > 300 s); no other observation reaches that.

## Results

Observed minus computed, in seconds (positive: the Sun was seen later than computed): mean / rms.
Horizons at the spots above (coordinates to 5 decimals) from the live server's terrain: the bare-earth layers
(FathomDEM v1.0 in Israel) plus the fine near-range terrain within 10 km (sources nrcan-hrdem-2m-dtm,
usgs-3dep-13arcsec, ign-rgealti-5m and jerusalem-dtm-10m); point mode, 100 m grid, 1–150 km. They equal the
server's `/v1/horizon` answers at the three spots. The atmospheres are Keller's normals, ERA5 profiles with `follow_terrain` off, as the server runs.

| atmosphere | Druk 1993–96 (519) | Druk 1985–92 (1,400) | all Druk (1,919) | Golan (200) | Zuriel (88) |
|---|---|---|---|---|---|
| standard 34.48′ | +5.2 / 16.4 | +3.1 / 17.5 | +3.7 / 17.2 | +8.7 / 15.2 | −1.4 / 10.5 |
| monthly normals | −4.0 / 13.7 | −5.8 / 15.9 | −5.3 / 15.3 | −0.8 / 10.5 | −6.6 / 12.3 |
| monthly normals + Keller & Hall's inversion rule | −0.8 / 11.5 | −2.1 / 13.2 | −1.7 / 12.8 | +0.9 / 9.2 | −6.6 / 12.3 |
| ERA5 path profiles | 0.0 / 10.6 | −1.6 / 12.5 | −1.2 / 12.0 | +0.2 / 8.8 | −5.9 / 12.1 |

Nov–Jan rms (November, December, January only; the same observations; Druk 1993–96 98 of them, 1985–92 299, all 397, Golan 18, Zuriel 30):

| atmosphere | Druk 1993–96 | Druk 1985–92 | all Druk | Golan | Zuriel |
|---|---|---|---|---|---|
| standard 34.48′ | 23.0 s | 25.4 s | 24.8 s | 15.2 s | 12.2 s |
| monthly normals | 25.5 s | 27.5 s | 27.0 s | 17.2 s | 14.1 s |
| monthly normals + Keller & Hall's inversion rule | 19.1 s | 20.1 s | 19.9 s | 6.9 s | 14.1 s |
| ERA5 path profiles | 17.0 s | 18.6 s | 18.3 s | 10.9 s | 13.7 s |

In Jerusalem and Nevei Yaakov real air along the path does best or ties, nearly unbiased and with nothing
tuned. Without dropping the two bad entries the 1993–96 rms is about 60 s for every method.

Bnei Brak is different. The standard refraction is best there; ERA5 and the normals leave the computed sunrise
6–7 s too early. The inversion rule never triggers (its row equals the normals'): the Sun rises over hills,
with the horizon above 0.01°. Split at 1979, when ERA5's satellite data begin (mean / rms):

| atmosphere | 1961–78 (61) | 1979–92 (27) |
|---|---|---|
| standard 34.48′ | −2.6 / 11.3 | +1.2 / 8.4 |
| monthly normals (with or without the rule) | −7.3 / 13.1 | −5.1 / 10.3 |
| ERA5 path profiles | −6.5 / 12.8 | −4.5 / 10.3 |

After 1979 every method is 2–3 s closer in rms, and ERA5 against the normals is unchanged: the better air after
1979 does not show at this site.

### Comparisons on the October 2026 horizons

The numbers in this subsection are from a run in October 2026 on SRTM horizons that also keep alternate crests and the lowest surface the line of sight crosses (`alternates`, `floorM`), with approximate Jerusalem normals (not Keller's recorded ones), not from the run above on the live server's horizons. They are comparisons between methods, not current scores.

Real air along the path did best in both periods, unbiased and with nothing tuned. The winter error is
scatter, not bias: fitted on one period and scored on the other, no winter correction (the 13 h rule at any
size, one scaled by ERA5's own inversion, by night length, or by calm clear mornings from ERA5's wind and
cloud) gained more than 0.5 s, and the rule's fixed 15 s made ERA5 worse (12.4 s and 13.0 s). Yisroel Golan's
200 sunrises at Nevei Yaakov (2009–13, from the "MA" shul, 31.842162 N 35.246491 E, ground 692.5 m) rank the
same: ERA5 8.9 s rms (mean +1.5 s), normals + rule 9.5 s, normals 10.9 s, the standard 34.48′ 15.8 s, with the
eye at ground level; an eye on the roof (+10 m) fits worse (10.2 / 10.5 / 11.1 s). An eye height of 802 m
at Armon HaNatziv fits clearly worse than 754.9 m.

These numbers use the October 2026 SRTM horizons (with `alternates` and `floorM`; refining the crests puts
Armon HaNatziv's sunrises 1.4 s later on average, and the Results above are scored with refined crests) and the client's terrain rays
traced through the day's air (royzmanimwebsite `terrainElevation`). With the one-curvature terrain
formula (`validateSunrise.mjs --terrain-compare`, row `era5:formula`) ERA5 scored +1.5 s / 10.8 s, +0.1 s /
12.2 s and +2.1 s / 9.2 s (Druk 1993–96, Druk 1985–92, Golan): the traced rays move sunrise about 0.65 s later
on average (at most 4 s) and lower the rms in all three sets. The alternates change at most 1.1 s on any
morning and leave every rms as it was (`era5:noalt`); `terrainImages.mjs` found no morning in the three sets
where a ridge near the Sun's azimuth had a second image. Nov–Jan rms is unchanged by either.

No sunrises have been timed at a shore, so the runs below only show how often the client's handling of air
over water moves the time: ERA5 air for every sunrise (sunset for Tel Aviv and Santa Monica) of 2023 and
horizons with `floorM`. Mornings changed by more than 0.5 s:

| place | refraction table near the horizon (fine against 0.1° steps) | image search on − off | early Sun images on − off |
|---|---|---|---|
| Chicago, Loyola Beach (Lake Michigan) | 127, up to 92.5 s | 1: 28 May, +100.8 s | 47, up to −57.9 s |
| Milwaukee (Lake Michigan) | 49, up to 14.7 s | 1: 11 Apr, +4.6 s | 2, up to −18.0 s |
| Duluth (Lake Superior) | 3, up to 0.9 s | 0 | 0 |
| Toronto waterfront (Lake Ontario) | 87, up to 18.5 s | 0 | 0 |
| Montreal, Côte-Saint-Luc | 0 | 0 | 0 |
| Great Neck, Steppingstone Park | 6, up to 3.8 s | 0 | 0 |
| Copenhagen, Amager Strand (Øresund) | 144, up to 12.9 s | 0 | 0 |
| Helsinki (Gulf of Finland) | 33, up to 5.7 s | 0 | 1, −3.7 s |
| Brooklyn, Manhattan Beach (Atlantic) | 32, up to 5.2 s | 0 | 0 |
| Tel Aviv beach, sunset (Mediterranean) | 0 | 0 | 0 |
| Santa Monica, sunset (Pacific) | 0 | 0 | 0 |
| Armon HaNatziv, Druk 1993–96 / 1985–92 (521 / 1,400) | 11 / 31, up to 1.3 s | 0 (1993–96) | 0 |
| Nevei Yaakov, Golan (200) | 4, up to 0.9 s | 0 | 0 |

The refraction table (`_refractionTable`) halves its 0.1° steps in the lowest degree above the sea horizon
wherever the refraction midway misses the straight line by more than 1e-4°, down to 0.1/32°, and traces
directly where it still misses (a jump between rays that run along a warm layer over the water and rays that
clear it). The image search (`setTerrainImageSearch('auto')`, on by default) finds the water's or far shore's
visible edge above rays that only skim the water. Early Sun images (`setEarlySunImages`, off by default) let a
ray aimed just above the horizon that the air bends more than the horizon ray see the Sun first. On the
October 2026 horizons all three leave the Jerusalem validation numbers unchanged; not checked on the horizons of the Results above.

## Columns on the real ground (`follow_terrain`) and radiosondes

On the 368 sunrises in Keller's text file (`DRUK9396.DAT`), ERA5 gave +0.6 s / 13.5 s rms, and ERA5 with
`follow_terrain` on −1.8 s / 15.2 s (Nov–Jan 23.8 s against 20.2 s, pushing an already late computed
sunrise later still): the shift, done with model air, made it worse, so it is off. On the Results sets above (with horizons from the FABDEM-based layer set) it does the same: with `follow_terrain` on, ERA5 gives
+1.2 / 10.8, +0.2 / 13.1, +0.5 / 12.5, +1.1 / 9.1 and −6.5 / 12.5 s (Druk 1993–96, 1985–92, all, Golan, Zuriel),
and 18.1, 19.4, 19.1, 12.8 and 14.4 s rms in Nov–Jan. Keller & Hall
(2022, *Computers & Geosciences* 161, 105044, Fig. 8) reported their version bringing the winter error from
32 s to 12 s.

Their version used Bet Dagan radiosondes shifted along a smoothed curve of the terrain. `sonde_profiles.py`
rebuilds that from NOAA's IGRA file for the station (`ISM00040179-data.txt`): the sounding nearest each
sunrise (6 h before to 1.5 h after), as measured (`raw`), shifted with pressure recomputed (`kh-t`), or
shifted with pressure kept as the paper words it (`kh-tp`). On the 336 of those sunrises with a sounding,
and on the 24 calm (surface wind ≤ 2 m/s) November–February mornings whose 05–06Z sounding shows an
inversion of at least 1 K in its lowest 300 m:

| atmosphere | rms, 336 days | mean \|difference\|, 24 calm winter inversion mornings |
|---|---|---|
| ERA5 path profiles | 13.4 s | 14.8 s |
| monthly normals + 13 h rule | 13.6 s | 17.2 s |
| ERA5, `follow_terrain` on | 15.0 s | 18.2 s |
| sounding, raw | 17.4 s | 22.0 s |
| sounding, shifted, pressure kept | 22.3 s | 24.8 s |
| sounding, shifted, pressure recomputed | 23.2 s | 28.3 s |

Shifting made it worse in every version, on all days and on theirs; a column every kilometre instead of every
5–10 km changed it by 0.1 s. Their baseline was off by 32 s on such days where these are off by ~20 s, and their
exact days, tracer (REF2017) and terrain (25 m DTM) differ, so this does not disprove their result, but it
gives no reason to turn `follow_terrain` on.
