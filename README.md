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

Every 10 minutes the [`Delays` workflow](.github/workflows/delays.yml) polls the realtime feeds and adds the observed
departure delays to histograms per region, line, station, day type (workday / Saturday / Sunday and holidays) and
scheduled hour. They are published as assets of the [`delays` release](../../releases/tag/delays):
`delays.json` (index: bin edges, sizes, SHA-256, observation counts) plus one `<region>.dlgz` per region.
Counts decay with a 42-day half-life, so the archive follows timetable changes and stays small. No raw feed data
is stored. The binary format is documented in [`tools/delays/collect.py`](tools/delays/collect.py).

- **PID**: Golemio GTFS-RT trip updates (delay reported at each passed stop), CC BY 4.0.
- **IDS JMK**: KORDIS GTFS-RT vehicle positions (delay estimated from position against the timetable), CC BY 4.0.

GitHub disables scheduled workflows in public repositories after 60 days without activity in the repository.

## live.json

Switch for optional live sources in the app. Removing an id from `on` stops installed apps from calling that source within about an hour; deleting the file turns all of them off.
