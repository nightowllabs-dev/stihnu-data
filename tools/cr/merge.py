#!/usr/bin/env python3
"""
Merges regional GTFS feeds (PID, IDS JMK, … – they carry real-time ids and exact platforms) with the
national CIS JŘ feeds (czptt2gtfs.py rail, jdf2gtfs.py buses/MHD) into one GTFS without duplicates.

  merge.py OUT --regional pid=PID_GTFS.zip --regional jmk=jmk_dir[:api.txt] --rail cis_rail --bus cis_bus

Rules
  * Rail: CIS has every train in full length, regional feeds often cut trains at their border.
    A regional rail trip whose train number runs in CIS on an overlapping day is dropped. Where the
    regional trip id is what that region's real-time feed uses (PID), the CIS train is split by days
    and the matching part takes over the regional trip_id, so delays keep working.
    Other regions' ids (JMK: one per calendar variant) are appended as aliases, "id|alias|alias",
    which the app splits and resolves to the variant running that day.
  * Bus/MHD: a CIS trip is dropped when its line's licence number is one the regional feed publishes (PID),
    or when one regional trip serves ≥ 60 % (and ≥ 2) of its stops within 300 m at the same minute of the day
    (a night ride is 24:30 in one feed and 0:30 in the other). Regional data wins: better coordinates,
    platforms, real time.
  * City stops: a CIS stop "Praha, Anděl" takes the name the regional feed's "Anděl" gets, so that the feed
    builder makes them one station. Its stop_id stays: favourites are saved by it.
  * Regional ids are kept (real time needs them); CIS ids are already prefixed (CZ…, J…).
    Colliding ids from a later feed are prefixed with "<tag>:".
"""
import argparse, collections, csv, io, math, os, re, sys, zipfile

csv.field_size_limit(1 << 24)


class Feed:
    def __init__(self, tag, path):
        self.tag = tag
        self.api = None
        if ":" in path[2:]:          # dir_or_zip:api.txt (JMK train numbers)
            path, self.api = path.rsplit(":", 1)
        self.path = path
        self.zip = zipfile.ZipFile(path) if os.path.isfile(path) else None

    def has(self, name):
        return (name in self.zip.namelist()) if self.zip else os.path.exists(os.path.join(self.path, name))

    def rows(self, name):
        if not self.has(name):
            return iter(())
        f = io.TextIOWrapper(self.zip.open(name), encoding="utf-8-sig") if self.zip else open(os.path.join(self.path, name), encoding="utf-8-sig", newline="")
        return csv.DictReader(f)


def secs(t):
    if not t:
        return None
    h, m, s = t.split(":")
    return int(h) * 3600 + int(m) * 60 + int(s)


def service_days(feed):
    """service_id → set of yyyymmdd strings (calendar + calendar_dates)."""
    import datetime as dt
    out = collections.defaultdict(set)
    for r in feed.rows("calendar.txt"):
        d = dt.datetime.strptime(r["start_date"], "%Y%m%d").date()
        e = dt.datetime.strptime(r["end_date"], "%Y%m%d").date()
        days = [r[k] == "1" for k in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")]
        while d <= e:
            if days[d.weekday()]:
                out[r["service_id"]].add(d.strftime("%Y%m%d"))
            d += dt.timedelta(days=1)
    for r in feed.rows("calendar_dates.txt"):
        (out[r["service_id"]].add if r["exception_type"] == "1" else out[r["service_id"]].discard)(r["date"])
    return out


def train_numbers(feed, trips):
    """regional trip_id → train number, for rail trips."""
    nums = {}
    if feed.api:
        rx = re.compile(r"trip_id:\s*(\S+)/(\d+)\s*=\s*(\S+)")
        with open(feed.api, encoding="utf-8-sig") as f:
            for line in f:
                m = rx.search(line)
                if m and m.group(3) in trips:
                    nums[m.group(3)] = m.group(2)
    for tid, t in trips.items():
        m = re.search(r"(\d+)\s*$", t.get("trip_short_name") or "")
        if m:
            nums.setdefault(tid, m.group(1))
    return nums


def licences(feed, trips):
    """CIS line numbers of the routes that have trips in the feed (PID's route_sub_agencies.txt)."""
    running = {t["route_id"] for t in trips.values()}
    return {r["route_licence_number"].strip() for r in feed.rows("route_sub_agencies.txt")
            if r["route_id"] in running and (r.get("route_licence_number") or "").strip().isdigit()}


# City MHD stops of regional feeds carry no town in their name ("Hlavní nádraží" in Praha and Brno).
CITY_ZONES = {"pid": ("Praha", lambda z: "P" in z.split(",")), "jmk": ("Brno", lambda z: z in ("100", "101"))}
# Names are unique within a city, so a CIS stop further away than this from its namesake is a wrong geocode at most;
# the feed builder moves such stops to the surveyed ones up to the same distance.
SAME_CITY_KM = 15.0


def km(a, b):
    return math.hypot((a[0] - b[0]) * 111.2, (a[1] - b[1]) * 71.7)


def city_twins(cis_rows, regional_stops):
    """CIS stop_id → regional name for "<city>, <name>". regional_stops: [(city, original name, output name, (lat, lon))]."""
    by = collections.defaultdict(list)
    for city, name, out_name, pos in regional_stops:
        by[f"{city}, {name}".casefold()].append((out_name, pos))
    out = {}
    for r in cis_rows:
        near = by.get(r["stop_name"].casefold())
        if not near or not r.get("stop_lat"):
            continue
        pos = (float(r["stop_lat"]), float(r["stop_lon"]))
        name, at = min(near, key=lambda x: km(pos, x[1]))
        if km(pos, at) <= SAME_CITY_KM and name != r["stop_name"]:
            out[r["stop_id"]] = name
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--regional", action="append", default=[], help="tag=path[:api.txt]")
    ap.add_argument("--rail", help="CIS rail GTFS dir")
    ap.add_argument("--bus", help="CIS bus GTFS dir")
    ap.add_argument("--rt-trip-ids", default="pid", help="comma list of regional tags whose trip_ids the CIS train should inherit")
    a = ap.parse_args()
    log = lambda s: print(s, file=sys.stderr, flush=True)
    os.makedirs(a.out, exist_ok=True)
    regional = [Feed(*x.split("=", 1)) for x in a.regional]
    rail = Feed("cisrail", a.rail) if a.rail else None
    bus = Feed("cisbus", a.bus) if a.bus else None
    inherit = set(a.rt_trip_ids.split(",")) if a.rt_trip_ids else set()

    # ---------- regional feeds: trips, rail numbers, spatial-temporal index of bus/tram stop events ----
    CELL = 300 / 111_195.0
    LONS = math.cos(math.radians(49.8))
    def cell(lat, lon):
        return (int(lat // CELL), int(lon * LONS // CELL))
    reg = {}
    drop_regional = collections.defaultdict(set)    # tag → trip ids
    rail_index = collections.defaultdict(list)      # train number → [(tag, trip_id, days)]
    event_index = collections.defaultdict(set)      # (cell, minute of the day) → {(tag, trip_id)}
    regional_lines = set()                          # CIS line numbers published by regional feeds
    for f in regional:
        routes = {r["route_id"]: r for r in f.rows("routes.txt")}
        trips = {r["trip_id"]: r for r in f.rows("trips.txt")}
        sdays = service_days(f)
        regional_lines |= licences(f, trips)
        stops = {r["stop_id"]: (float(r["stop_lat"]), float(r["stop_lon"])) for r in f.rows("stops.txt") if r.get("stop_lat")}
        rail_trips = {t: r for t, r in trips.items() if routes.get(r["route_id"], {}).get("route_type") in ("2",) or
                      100 <= int(routes.get(r["route_id"], {}).get("route_type") or 3) < 200}
        for tid, num in train_numbers(f, rail_trips).items():
            rail_index[num].append((f.tag, tid, sdays.get(trips[tid]["service_id"], set())))
        n = 0
        for r in f.rows("stop_times.txt"):
            tid = r["trip_id"]
            if tid in rail_trips:
                continue
            p = stops.get(r["stop_id"])
            t = secs(r["departure_time"] or r["arrival_time"])
            if p is None or t is None:
                continue
            event_index[(cell(*p), t // 60 % 1440)].add((f.tag, tid)); n += 1
        reg[f.tag] = dict(trips=trips, sdays=sdays)
        log(f"{f.tag}: {len(trips)} trips ({len(rail_trips)} rail), {n} bus/tram stop events indexed")

    # ---------- CIS rail: drop regional duplicates, inherit RT trip ids --------------------------------
    rail_rename = {}   # cis trip_id → [(new_trip_id, days)]
    rail_alias = collections.defaultdict(list)   # cis trip_id → [(regional trip_id, days)] of the other regions
    if rail:
        cis_trips = {r["trip_id"]: r for r in rail.rows("trips.txt")}
        cdays = service_days(rail)
        matched = 0
        for tid, t in cis_trips.items():
            num = re.search(r"(\d+)\s*$", t.get("trip_short_name") or "")
            if not num:
                continue
            days = cdays.get(t["service_id"], set())
            for tag, rtid, rdays in rail_index.get(num.group(1), ()):
                common = days & rdays
                if not common:
                    continue
                drop_regional[tag].add(rtid)
                matched += 1
                if tag in inherit:
                    rail_rename.setdefault(tid, []).append((rtid, common))
                else:
                    rail_alias[tid].append((rtid, common))
        log(f"rail: {matched} regional rail trips replaced by full CIS trains, {len(rail_rename)} CIS trains take regional RT ids, "
            f"{len(rail_alias)} get aliases")

    def with_aliases(cis_id, new_id, days=None):
        """new_id plus the aliases valid on [days] (all when None). '|' never occurs in source ids."""
        return "|".join([new_id] + [r for r, d in rail_alias.get(cis_id, ()) if days is None or d & days])

    # ---------- CIS bus: drop trips that a regional feed already has --------------------------------
    drop_bus = set()
    if bus:
        stops = {r["stop_id"]: (float(r["stop_lat"]), float(r["stop_lon"])) for r in bus.rows("stops.txt")}
        cur, events = None, []
        by_line = 0
        def judge(tid, ev):
            nonlocal by_line
            if tid.split("/", 1)[0] in regional_lines:
                drop_bus.add(tid); by_line += 1
                return
            if len(ev) < 2:
                return
            counts = collections.Counter()
            for (cy, cx), m in ev:
                hit = set()
                for dy in (-1, 0, 1):
                    for dx in (-1, 0, 1):
                        for dm in (-1, 0, 1):
                            hit |= event_index.get(((cy + dy, cx + dx), (m + dm) % 1440), set())
                counts.update(hit)
            if counts:
                best = counts.most_common(1)[0][1]
                if best >= max(2, 0.6 * len(ev)):
                    drop_bus.add(tid)
        for r in bus.rows("stop_times.txt"):
            if r["trip_id"] != cur:
                if cur is not None:
                    judge(cur, events)
                cur, events = r["trip_id"], []
            p = stops.get(r["stop_id"])
            t = secs(r["departure_time"])
            if p is not None and t is not None:
                events.append((cell(*p), t // 60))
        if cur is not None:
            judge(cur, events)
        log(f"bus: {len(drop_bus)} CIS trips already in regional feeds → dropped ({by_line} by line number)")
    event_index.clear()

    # ---------- write merged feed ---------------------------------------------------------------------
    files = ["agency.txt", "stops.txt", "routes.txt", "trips.txt", "stop_times.txt", "calendar.txt", "calendar_dates.txt", "transfers.txt"]
    headers = collections.defaultdict(list)
    sources = [(f, True) for f in regional] + [(x, False) for x in (rail, bus) if x]
    for f, _ in sources:
        for name in files:
            if f.has(name):
                for col in next(f.rows(name)).keys() if False else (f.rows(name).fieldnames or []):
                    if col not in headers[name]:
                        headers[name].append(col)
    if rail_rename and "trip_short_name" not in headers["trips.txt"]:
        headers["trips.txt"].append("trip_short_name")
    writers, fhs = {}, []
    for name in files:
        if headers[name]:
            fh = open(os.path.join(a.out, name), "w", newline="", encoding="utf-8"); fhs.append(fh)
            w = csv.DictWriter(fh, headers[name], extrasaction="ignore"); w.writeheader(); writers[name] = w
    seen = collections.defaultdict(set)   # id namespace → ids
    ID_COLS = {"agency_id": "agency", "stop_id": "stop", "parent_station": "stop", "from_stop_id": "stop", "to_stop_id": "stop",
               "route_id": "route", "trip_id": "trip", "from_trip_id": "trip", "to_trip_id": "trip",
               "service_id": "service", "from_route_id": "route", "to_route_id": "route"}
    DEFINES = {"agency.txt": "agency_id", "stops.txt": "stop_id", "routes.txt": "route_id", "trips.txt": "trip_id"}
    extra_services = []
    # Where a city stop's name also exists in another feed, prepend the city, like the CIS MHD names.
    names_by_feed = {f.tag: {r["stop_name"] for r in f.rows("stops.txt")} for f, _ in sources}
    def city_name(tag, r):
        rule = CITY_ZONES.get(tag)
        if not rule or "," in r["stop_name"]:
            return r["stop_name"]
        city, in_city = rule
        if not in_city(r.get("zone_id") or ""):
            return r["stop_name"]
        if any(r["stop_name"] in names for t, names in names_by_feed.items() if t != tag):
            return f"{city}, {r['stop_name']}"
        return r["stop_name"]
    twins = {}
    if bus:
        twins = city_twins(bus.rows("stops.txt"), [
            (CITY_ZONES[f.tag][0], r["stop_name"], city_name(f.tag, r), (float(r["stop_lat"]), float(r["stop_lon"])))
            for f in regional if f.tag in CITY_ZONES for r in f.rows("stops.txt")
            if r.get("stop_lat") and CITY_ZONES[f.tag][1](r.get("zone_id") or "")])
        log(f"city stops: {len(twins)} CIS stops named like their regional twin")
    for f, is_reg in sources:
        # ids this feed defines that an earlier feed already used get prefixed
        clash = collections.defaultdict(set)
        for name, col in DEFINES.items():
            ns = ID_COLS[col]
            ids = {r[col] for r in f.rows(name)}
            clash[ns] = ids & seen[ns]
        svc_ids = set(service_days(f).keys())
        clash["service"] = svc_ids & seen["service"]
        def fix(r):
            for col, ns in ID_COLS.items():
                v = r.get(col)
                if v and v in clash[ns]:
                    r[col] = f"{f.tag}:{v}"
            return r
        dropped_trips = drop_regional.get(f.tag, set()) if is_reg else (drop_bus if f is bus else set())
        for name in files:
            if name not in writers or not f.has(name):
                continue
            w = writers[name]
            for r in f.rows(name):
                if name in ("trips.txt", "stop_times.txt") and r["trip_id"] in dropped_trips:
                    continue
                if name == "transfers.txt" and (r.get("from_trip_id") in dropped_trips or r.get("to_trip_id") in dropped_trips):
                    continue
                if f is rail and r.get("trip_id") in rail_rename and name in ("trips.txt", "stop_times.txt"):
                    parts = rail_rename[r["trip_id"]]
                    orig = dict(r)
                    for new_id, days in parts:
                        x = dict(orig); x["trip_id"] = with_aliases(r["trip_id"], new_id, days)
                        if name == "trips.txt":
                            sid = f"rt:{new_id}"
                            x["service_id"] = sid
                            extra_services.append((sid, days))
                        w.writerow(x)
                    # keep the original for the days that no regional trip covered
                    if name == "trips.txt":
                        covered = set().union(*(d for _, d in parts))
                        rest = service_days(rail).get(orig["service_id"], set()) if False else None
                        orig["_rest"] = covered
                    cis_id = orig["trip_id"]
                    fix(orig)
                    orig["trip_id"] = with_aliases(cis_id, orig["trip_id"])
                    w.writerow(orig)
                    continue
                if f is rail and r.get("trip_id") in rail_alias and name in ("trips.txt", "stop_times.txt"):
                    cis_id = r["trip_id"]
                    fix(r)
                    r["trip_id"] = with_aliases(cis_id, r["trip_id"])
                    w.writerow(r)
                    continue
                if name == "stops.txt" and is_reg:
                    r["stop_name"] = city_name(f.tag, r)
                if name == "stops.txt" and f is bus and r["stop_id"] in twins:
                    r["stop_name"] = twins[r["stop_id"]]
                w.writerow(fix(r))
            if name in DEFINES:
                for r in f.rows(name):
                    seen[ID_COLS[DEFINES[name]]].add(fix(dict(r))[DEFINES[name]])
        seen["service"] |= {f"{f.tag}:{s}" if s in clash["service"] else s for s in svc_ids}
        log(f"wrote {f.tag}: dropped {len(dropped_trips)} trips, prefixed ids: " + ", ".join(f"{k}={len(v)}" for k, v in clash.items() if v))
    # RT-inheriting train parts get their own day sets. The original CIS trip still runs on all its days,
    # so remove the inherited days from it with calendar_dates exceptions on a per-trip copy of the service.
    if extra_services:
        w = writers["calendar_dates.txt"]
        for sid, days in extra_services:
            for d in sorted(days):
                w.writerow({"service_id": sid, "date": d, "exception_type": "1"})
    for fh in fhs:
        fh.close()
    if rail_rename:
        subtract_inherited_days(a.out, rail, rail_rename, log)
    disambiguate_districts(a.out, log)
    write_feed_info(a.out)
    log("done")


def subtract_inherited_days(out, rail, rail_rename, log):
    """Gives every renamed CIS train a private service with the days its regional twins don't cover."""
    cdays = service_days(rail)
    trips_p = os.path.join(out, "trips.txt")
    rows = list(csv.DictReader(open(trips_p, encoding="utf-8")))
    hdr = list(rows[0].keys())
    extra = []
    keep = []
    for r in rows:
        cis_id = r["trip_id"].split("|", 1)[0]
        if cis_id in rail_rename:
            covered = set().union(*(d for _, d in rail_rename[cis_id]))
            rest = cdays.get(r["service_id"].split(":", 1)[-1] if r["service_id"].startswith("cisrail:") else r["service_id"], set()) - covered
            if not rest:
                continue
            sid = f"rest:{cis_id}"
            r["service_id"] = sid
            extra += [(sid, d) for d in sorted(rest)]
        keep.append(r)
    removed = {r["trip_id"] for r in rows} - {r["trip_id"] for r in keep}
    with open(trips_p, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, hdr); w.writeheader(); w.writerows(keep)
    with open(os.path.join(out, "calendar_dates.txt"), "a", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        for sid, d in extra:
            w.writerow([sid, d, "1"] + [""] * 0)
    if removed:
        st = os.path.join(out, "stop_times.txt")
        tmp = st + ".tmp"
        with open(st, encoding="utf-8") as src, open(tmp, "w", encoding="utf-8", newline="") as dst:
            rd = csv.reader(src); wr = csv.writer(dst)
            h = next(rd); wr.writerow(h); i = h.index("trip_id")
            for row in rd:
                if row[i] not in removed:
                    wr.writerow(row)
        os.replace(tmp, st)
    log(f"rail RT split: {len(removed)} CIS trains fully replaced by regional ids, {len(extra)} rest-day entries")


def disambiguate_districts(out, log, far_km=5.0):
    """Same stop name in different places (villages: Drnovice, Říčany …) → "Drnovice [BO]" like IDOS.
    District codes come from CIS stops (stihnu_district); other stops take the nearest CIS stop's within 3 km."""
    path = os.path.join(out, "stops.txt")
    with open(path, encoding="utf-8", newline="") as f:
        rd = csv.DictReader(f); hdr = rd.fieldnames; rows = list(rd)
    if "stihnu_district" not in hdr:
        return
    grid = collections.defaultdict(list)
    for r in rows:
        if r.get("stihnu_district") and r.get("stop_lat"):
            lat, lon = float(r["stop_lat"]), float(r["stop_lon"])
            grid[(int(lat * 40), int(lon * 26))].append((lat, lon, r["stihnu_district"]))
    def district(r):
        if r.get("stihnu_district"):
            return r["stihnu_district"]
        lat, lon = float(r["stop_lat"]), float(r["stop_lon"])
        best = None
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                for y, x, d in grid.get((int(lat * 40) + dy, int(lon * 26) + dx), ()):
                    km = math.hypot((y - lat) * 111.2, (x - lon) * 71.7)
                    if km < 3 and (best is None or km < best[0]):
                        best = (km, d)
        return best[1] if best else ""
    by = collections.defaultdict(list)
    for r in rows:
        if r.get("stop_lat") and "[" not in r["stop_name"]:
            by[r["stop_name"]].append(r)
    renamed = 0; names = 0
    for name, rs in by.items():
        pts = [(float(r["stop_lat"]), float(r["stop_lon"])) for r in rs]
        if max(math.hypot((p[0] - pts[0][0]) * 111.2, (p[1] - pts[0][1]) * 71.7) for p in pts) < far_km:
            continue
        ds = [district(r) for r in rs]
        if len(set(d for d in ds if d)) < 2:
            continue
        names += 1
        for r, d in zip(rs, ds):
            if d:
                r["stop_name"] = f"{name} [{d}]"; renamed += 1
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, hdr); w.writeheader(); w.writerows(rows)
    log(f"district suffixes: {names} names, {renamed} stops")


def write_feed_info(out):
    import datetime as dt
    days = []
    with open(os.path.join(out, "calendar_dates.txt"), encoding="utf-8") as f:
        for r in csv.DictReader(f):
            days.append(r["date"])
    if os.path.exists(os.path.join(out, "calendar.txt")):
        with open(os.path.join(out, "calendar.txt"), encoding="utf-8") as f:
            for r in csv.DictReader(f):
                days += [r["start_date"], r["end_date"]]
    with open(os.path.join(out, "feed_info.txt"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["feed_publisher_name", "feed_publisher_url", "feed_lang", "feed_start_date", "feed_end_date", "feed_version"])
        w.writerow(["Stihnu (data: CIS JŘ, ROPID/Golemio, KORDIS JMK, © přispěvatelé OpenStreetMap)", "https://portal.cisjr.cz", "cs",
                    min(days), max(days), dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%MZ")])


if __name__ == "__main__":
    main()
