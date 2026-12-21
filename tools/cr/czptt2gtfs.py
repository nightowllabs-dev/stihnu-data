#!/usr/bin/env python3
"""
CIS JŘ rail timetables (CZPTTCISMessage / CZCanceledPTTMessage, Správa železnic) → GTFS.

Input: the directory written by fetch_czptt.py (JR<year>.ZIP + monthly folders of *.xml.zip).
Messages are applied in CZPTTCreation order: a CZPTT replaces any earlier one with the same PA ID,
a cancellation clears its days from the PA ID's calendar.

Stops are identified by SR70 station codes (stop_id "CZ12345" = ISO country + LocationPrimaryCode).
Coordinates come from --stations (CSV: stop_id,lat,lon,name; e.g. from osm_stops.py);
stops without coordinates and trips that are left with < 2 stops are dropped and reported.
"""
import argparse, collections, csv, datetime as dt, io, os, sys, zipfile
import xml.etree.ElementTree as ET

# KADR "komerční druh vlaku" (CommercialTrafficType, TAF code) → abbreviation.
CTT = {"50": "EC", "63": "IC", "69": "Ex", "70": "EN", "84": "Os", "94": "SC", "122": "Sp", "157": "R",
       "209": "rj", "9000": "Rx", "9001": "TLX", "9002": "TL", "9003": "LE", "9004": "RJ", "9005": "AEx",
       "9006": "NJ", "9007": "LET", "9010": "ES"}
# Extended GTFS route types (Google): 102 long distance, 103 inter-regional, 105 sleeper, 106 regional.
ROUTE_TYPE = {"EC": 102, "IC": 102, "SC": 102, "rj": 102, "RJ": 102, "LE": 102, "AEx": 102, "Ex": 102,
              "EN": 105, "NJ": 105, "ES": 105, "R": 103, "Rx": 103, "TLX": 103, "Os": 106, "Sp": 106,
              "TL": 106, "LET": 106}
PASSENGER = {"0001", "0028", "0029"}   # boarding and/or alighting (0030 "on request" always comes with 0001)


def iter_messages(src):
    """Yields (creation, kind, root) for every XML in the source tree (zips, nested zips, plain xml)."""
    def from_zip(zf):
        for n in zf.namelist():
            low = n.lower()
            if low.endswith(".xml"):
                yield n, zf.read(n)
            elif low.endswith(".zip"):
                with zipfile.ZipFile(io.BytesIO(zf.read(n))) as inner:
                    yield from from_zip(inner)
    for dirpath, _, files in os.walk(src):
        for f in sorted(files):
            p = os.path.join(dirpath, f)
            low = f.lower()
            if low.endswith(".zip") or low.endswith(".gz"):
                with open(p, "rb") as fh:
                    head = fh.read(2)
                if head == b"\x1f\x8b":          # some "*.xml.zip" update files are really gzip
                    import gzip
                    with gzip.open(p) as g:
                        yield f, g.read()
                else:
                    with zipfile.ZipFile(p) as zf:
                        yield from from_zip(zf)
            elif low.endswith(".xml"):
                with open(p, "rb") as fh:
                    yield f, fh.read()


def text(el, path, default=None):
    x = el.find(path)
    return x.text if x is not None and x.text is not None else default


def paid_of(root):
    for pti in root.iter("PlannedTransportIdentifiers"):
        if text(pti, "ObjectType") == "PA":
            return "/".join(text(pti, k, "") for k in ("Company", "Core", "Variant", "TimetableYear"))
    return None


def tr_of(root):
    for pti in root.iter("PlannedTransportIdentifiers"):
        if text(pti, "ObjectType") == "TR":
            return "/".join(text(pti, k, "") for k in ("Company", "Core", "Variant", "TimetableYear"))
    return None


def calendar_days(cal):
    bitmap = text(cal, "BitmapDays", "")
    start = dt.date.fromisoformat(text(cal, "ValidityPeriod/StartDateTime")[:10])
    return {start + dt.timedelta(days=i) for i, b in enumerate(bitmap) if b == "1"}


def parse_time(timing):
    """'05:38:30.0000000+01:00' + Offset → seconds since service-day midnight (local time)."""
    t = text(timing, "Time")
    off = int(text(timing, "Offset", "0"))
    h, m, s = t[:8].split(":")
    return off * 86400 + int(h) * 3600 + int(m) * 60 + int(float(s))


class Train:
    __slots__ = ("paid", "tr", "number", "category", "name", "operator", "orderer", "stops", "days")


def parse_train(root):
    info = root.find("CZPTTInformation")
    if info is None:
        return None
    t = Train()
    t.paid, t.tr = paid_of(root), tr_of(root)
    t.days = calendar_days(info.find("PlannedCalendar"))
    t.stops = []          # (stop_id, name, arr, dep, pickup, dropoff)
    t.number = t.category = t.name = t.operator = t.orderer = None
    for loc in info.findall("CZPTTLocation"):
        acts = {a.text for a in loc.findall("TrainActivity/TrainActivityType")}
        params = {text(p, "Name"): text(p, "Value") for p in loc.findall("NetworkSpecificParameter")}
        if params.get("CZPublicService") == "0":
            continue
        if not acts & PASSENGER:
            continue
        times = {tm.get("TimingQualifierCode"): parse_time(tm) for tm in loc.findall("TimingAtLocation/Timing")}
        arr = times.get("ALA", times.get("ALD")); dep = times.get("ALD", arr)
        if arr is None:
            continue
        L = loc.find("Location")
        sid = (text(L, "CountryCodeISO", "CZ")) + text(L, "LocationPrimaryCode", "")
        t.stops.append((sid, text(L, "PrimaryLocationName", sid), arr, dep,
                        1 if "0029" in acts else 0, 1 if "0028" in acts else 0))
        if t.number is None:
            t.number = text(loc, "OperationalTrainNumber")
            t.category = CTT.get(text(loc, "CommercialTrafficType", ""), "Os")
            t.operator = text(loc, "ResponsibleRU")
            t.orderer = params.get("CZPassengerPublicTransportOrderingCoName")
        t.name = t.name or params.get("CZTrainName")
    for p in root.findall("NetworkSpecificParameter"):
        if text(p, "Name") == "CZTrainName":
            t.name = text(p, "Value")
    return t


def load(src, log):
    msgs = []   # (creation, seq, kind, payload)
    seq = 0
    bad = 0
    for name, data in iter_messages(src):
        try:
            root = ET.fromstring(data)
        except ET.ParseError:
            bad += 1
            continue
        tag = root.tag.split("}")[-1]
        created = text(root, "CZPTTCreation") or text(root, "CZPTTCancelation") or ""
        if tag == "CZPTTCISMessage":
            msgs.append((created, seq, 0, parse_train(root)))
        elif tag == "CZCanceledPTTMessage":
            cal = root.find("PlannedCalendar")
            msgs.append((created, seq, 1, (paid_of(root), calendar_days(cal) if cal is not None else None)))
        seq += 1
    msgs.sort(key=lambda m: (m[0], m[2], m[1]))   # timetables before cancellations with the same timestamp
    trains = {}
    cancelled = unknown = 0
    for _, _, kind, payload in msgs:
        if kind == 0:
            if payload and payload.paid:
                trains[payload.paid] = payload
        else:
            paid, days = payload
            t = trains.get(paid)
            if t is None:
                unknown += 1
                continue
            t.days = set() if days is None else t.days - days
            cancelled += 1
    log(f"messages: {len(msgs)} (unparseable {bad}), trains: {len(trains)}, cancellations applied {cancelled}, unknown {unknown}")
    return [t for t in trains.values() if t.days and len(t.stops) >= 2]


def load_stations(path):
    out = {}
    if not path:
        return out
    with open(path, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            out[r["stop_id"]] = (float(r["lat"]), float(r["lon"]), r.get("name") or "")
    return out


def headsign_stop(st):
    """Last stop, unless the train runs on exit-only (e.g. to a depot): then the first stop of that tail."""
    i = len(st) - 1
    while i > 1 and st[i - 1][4] == 1 and st[i - 1][5] == 0:   # previous stop is exit-only too
        i -= 1
    return st[i][0] if i < len(st) - 1 else st[-1][0]


def write_gtfs(trains, stations, out, start, days, log):
    os.makedirs(out, exist_ok=True)
    end = start + dt.timedelta(days=days - 1) if days else None
    used_stops = {}
    missing = collections.Counter()
    names = {}; calls = collections.Counter(); edges = collections.Counter()
    for t in trains:
        for s in t.stops:
            names[s[0]] = s[1]; calls[s[0]] += 1
        for x, y in zip(t.stops, t.stops[1:]):
            if x[0] != y[0]:
                edges[(x[0], y[0]) if x[0] < y[0] else (y[0], x[0])] += 1
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "_stops_all.csv"), "w", newline="", encoding="utf-8") as f:
        cw = csv.writer(f); cw.writerow(["stop_key", "stop_name", "calls"])
        cw.writerows([[k, names[k], c] for k, c in calls.most_common()])
    with open(os.path.join(out, "_edges.csv"), "w", newline="", encoding="utf-8") as f:
        cw = csv.writer(f); cw.writerow(["a", "b", "count"])
        cw.writerows([[x, y, c] for (x, y), c in edges.items()])
    services = {}         # frozenset(days) → service_id
    routes = {}
    trips = []
    for t in sorted(trains, key=lambda t: (int(t.number or 0), t.paid)):
        d = {x for x in t.days if x >= start and (end is None or x <= end)}
        if not d:
            continue
        st = []
        for s in t.stops:
            if s[0] in stations:
                st.append(s)
                used_stops[s[0]] = s[1]
            else:
                missing[(s[0], s[1])] += 1
        if len(st) < 2:
            continue
        key = frozenset(d)
        sid = services.setdefault(key, f"S{len(services)}")
        rid = f"{t.category} {t.number}"
        routes.setdefault(rid, t)
        trips.append((t, rid, sid, st))

    def w(name, header, rows):
        with open(os.path.join(out, name), "w", newline="", encoding="utf-8") as f:
            cw = csv.writer(f)
            cw.writerow(header)
            cw.writerows(rows)

    w("agency.txt", ["agency_id", "agency_name", "agency_url", "agency_timezone", "agency_lang"],
      [[op, f"Dopravce {op}", "https://portal.cisjr.cz", "Europe/Prague", "cs"]
       for op in sorted({t.operator or "0" for t, *_ in trips})])
    srows = []
    for sid, name in sorted(used_stops.items()):
        lat, lon = f"{stations[sid][0]:.6f}", f"{stations[sid][1]:.6f}"
        nm = stations[sid][2] or name
        srows.append(["P" + sid, nm, lat, lon, 1, ""])
        srows.append([sid, nm, lat, lon, 0, "P" + sid])
    w("stops.txt", ["stop_id", "stop_name", "stop_lat", "stop_lon", "location_type", "parent_station"], srows)
    w("routes.txt", ["route_id", "agency_id", "route_short_name", "route_long_name", "route_type"],
      [[rid, t.operator or "0", rid, t.name or "", ROUTE_TYPE.get(t.category, 2)] for rid, t in routes.items()])
    w("trips.txt", ["route_id", "service_id", "trip_id", "trip_headsign", "trip_short_name"],
      [[rid, sid, t.paid, used_stops.get(headsign_stop(st), ""), f"{t.category} {t.number}"] for t, rid, sid, st in trips])
    def hms(x):
        return f"{x // 3600:02d}:{x // 60 % 60:02d}:{x % 60:02d}"
    rows = []
    for t, rid, sid, st in trips:
        for i, (s, _, a, d, pu, do) in enumerate(st):
            rows.append([t.paid, hms(a), hms(d), s, i + 1, pu if i < len(st) - 1 else 1, do if i > 0 else 1])
    w("stop_times.txt", ["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence", "pickup_type", "drop_off_type"], rows)
    w("calendar_dates.txt", ["service_id", "date", "exception_type"],
      [[sid, x.strftime("%Y%m%d"), 1] for key, sid in services.items() for x in sorted(key)])
    all_days = [x for key in services for x in key]
    w("feed_info.txt", ["feed_publisher_name", "feed_publisher_url", "feed_lang", "feed_start_date", "feed_end_date"],
      [["Stihnu (data: CIS JŘ, Správa železnic)", "https://portal.cisjr.cz", "cs",
        min(all_days).strftime("%Y%m%d"), max(all_days).strftime("%Y%m%d")]] if all_days else [])
    log(f"GTFS: {len(trips)} trips, {len(routes)} routes, {len(used_stops)} stops, {len(rows)} stop_times, {len(services)} services")
    if missing:
        log(f"stops without coordinates: {len(missing)} ({sum(missing.values())} calls), top: " +
            ", ".join(f"{n} ({sid})" for (sid, n), _ in missing.most_common(15)))
        with open(os.path.join(out, "_missing_stops.csv"), "w", newline="", encoding="utf-8") as f:
            cw = csv.writer(f); cw.writerow(["stop_id", "name", "calls"])
            cw.writerows([[sid, n, c] for (sid, n), c in missing.most_common()])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("out")
    ap.add_argument("--stations", help="CSV stop_id,lat,lon[,name]")
    ap.add_argument("--start", help="first service day (default today)")
    ap.add_argument("--days", type=int, default=0, help="limit to N days (0 = whole timetable)")
    a = ap.parse_args()
    log = lambda s: print(s, file=sys.stderr)
    trains = load(a.src, log)
    start = dt.date.fromisoformat(a.start) if a.start else dt.date.today()
    write_gtfs(trains, load_stations(a.stations), a.out, start, a.days, log)


if __name__ == "__main__":
    main()
