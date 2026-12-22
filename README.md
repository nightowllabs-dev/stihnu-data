# stihnu-data

Nightly timetable packs for the Stihnu Android app (NightOwlLabs), built by GitHub Actions and published as assets
of the [`timetables` release](../../releases/tag/timetables): `index.json` plus one `<region>.ttgz` per region.

## Data sources and licences

- **PID** (Prague and Central Bohemia): ROPID / Golemio, [data.pid.cz](https://data.pid.cz), CC BY 4.0.
- **IDS JMK** (South Moravia): KORDIS JMK, [kordis-jmk.cz/gtfs](https://kordis-jmk.cz/gtfs/), CC BY 4.0.
- **Whole Czechia** (`cr.ttgz`, [`Whole Czechia` workflow](.github/workflows/cr.yml)): trains and buses from
  CIS JŘ ([portal.cisjr.cz](https://portal.cisjr.cz), Ministry of Transport, free re-use), merged with PID and IDS JMK.
  Stop positions © OpenStreetMap contributors ([ODbL](https://www.openstreetmap.org/copyright)), matched by
  [`tools/cr`](tools/cr).

The packs are a derived, compact binary form of these GTFS feeds.

## Delay archive

The [`Delays` workflow](.github/workflows/delays.yml) polls the realtime feeds almost continuously (Prague every
150 s, South Moravia every 60 s) and records when each trip passed its stops. The formats are documented in
[`tools/delays/collect.py`](tools/delays/collect.py).

- **Raw daily archive**: releases `delays-raw-YYYY-MM`, one `<region>-<YYYYMMDD>.csv.gz` per service day with every
  observed trip: scheduled times, arrival and departure delays, cancellations.
- **Histograms v1**: `delays.json` plus one `<region>.dlgz` per region in the
  [`delays` release](../../releases/tag/delays): departure delays per line, station, day type (workday / Saturday /
  Sunday and holidays) and scheduled hour. Every trip is added once, when it is over. Counts decay with a 42-day
  half-life.
- **Statistics v2**: `delays2.json` plus one `<region>.dl2` per region in the same release, rebuilt daily by the
  [`Delay statistics` workflow](.github/workflows/delay-stats.yml) from the raw files of the last 56 service days:
  arrival and departure delays per line, station, next station, day type and time band with day counts, and
  cancelled trips per line.

- **PID**: Golemio GTFS-RT trip updates (delay reported at each stop), CC BY 4.0.
- **IDS JMK**: KORDIS GTFS-RT vehicle positions (delay estimated from consecutive
  positions against the timetable; no cancellations), CC BY 4.0.

GitHub disables scheduled workflows in public repositories after 60 days without activity in the repository.

## live.json

Switch for optional live sources in the app. Removing an id from `on` stops installed apps from calling that source within about an hour; deleting the file turns all of them off.
