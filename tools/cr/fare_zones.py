#!/usr/bin/env python3
"""
Adds fare information to the merged national GTFS (merge.py), in place:

  fare_zones.py MERGED_DIR --pid PID_GTFS.zip --jmk jmk.zip [--jmk-api api.txt]

  trips.txt  stihnu_fare       tariffs the trip accepts, space separated: "pid", "jmk"
  stops.txt  stihnu_fare_zone  "<tariff>:<zone_id>:<in|out>", e.g. "pid:B,1:in", "jmk:570:in"

"out" marks stops outside the tariff's home region: a ride only between such stops is not sold on that tariff
(PID zone_region_type 4; IDS JMK stops outside the South Moravian districts, marked § in its timetables).

National trains (CIS JŘ) have no zones of their own. A train accepts a tariff when the regional feed carries the same
train number calling at the same minutes; its stations take the zone of the regional stop with that time.
Anything unclear stays empty, and the app then shows no price.
"""
import argparse, collections, csv, io, os, re, sys, zipfile

JMK_DISTRICTS = {"BI", "BK", "BM", "BO", "BV", "HO", "VY", "ZN"}
# Special fares (Airport Express, Petřín funicular); seat-reservation trains; trains with a fare table of their own.
SPECIAL_PID_ROUTES = {"AE"}
SPECIAL_JMK_ROUTES = {"R50", "R54"}
SPECIAL_JMK_TRAINS = {"4088", "4089", "24180", "24181"}


def zip_rows(z, name):
    if name not in z.namelist():
        return iter(())
    return csv.DictReader(io.TextIOWrapper(z.open(name), encoding="utf-8-sig"))


def rows(d, name):
    with open(os.path.join(d, name), encoding="utf-8-sig", newline="") as f:
        yield from csv.DictReader(f)


def minute(t):
    h, m = t.split(":")[:2]
    return (int(h) * 60 + int(m)) % 1440


def is_rail(route_type):
    t = int(route_type or 3)
    return t == 2 or 100 <= t < 200


def train_number(name):
    m = re.search(r"(\d+)\s*$", name or "")
    return m.group(1) if m else None


class Regional:
    def __init__(self, tag, path, api=None):
        self.tag = tag
        z = zipfile.ZipFile(path)
        self.routes = {r["route_id"]: r for r in zip_rows(z, "routes.txt")}
        self.stops = {r["stop_id"]: r for r in zip_rows(z, "stops.txt")}
        self.special = self._special_routes(z)
        api_numbers = {}
        if api:
            with open(api, encoding="utf-8-sig") as f:
                for line in f:
                    m = re.search(r"trip_id:\s*(\S+)/(\d+)\s*=\s*(\S+)", line)
                    if m:
                        api_numbers[m.group(3)] = m.group(2)
        number = {}
        for t in zip_rows(z, "trips.txt"):
            r = self.routes.get(t["route_id"])
            if r and is_rail(r["route_type"]) and t["route_id"] not in self.special:
                n = train_number(t.get("trip_short_name")) or api_numbers.get(t["trip_id"])
                if n and not (tag == "jmk" and n in SPECIAL_JMK_TRAINS):
                    number[t["trip_id"]] = n
        # train number → [{minute: zone stop}] per regional trip
        calls = collections.defaultdict(dict)
        for s in zip_rows(z, "stop_times.txt"):
            if s["trip_id"] in number:
                for t in (s["arrival_time"], s["departure_time"]):
                    if t:
                        calls[s["trip_id"]][minute(t)] = s["stop_id"]
        self.trains = collections.defaultdict(list)
        for tid, c in calls.items():
            self.trains[number[tid]].append(c)

    def _special_routes(self, z):
        names = SPECIAL_PID_ROUTES if self.tag == "pid" else SPECIAL_JMK_ROUTES
        out = {i for i, r in self.routes.items() if r["route_short_name"] in names or (self.tag == "pid" and r["route_type"] in ("7", "1400"))}
        # Zero or single-route fares: free shuttles, AE, funicular.
        return out | {r["route_id"] for r in zip_rows(z, "fare_rules.txt") if r.get("route_id")}


def rewrite(d, name, column, value):
    path = os.path.join(d, name)
    with open(path, encoding="utf-8-sig", newline="") as src, open(path + ".tmp", "w", encoding="utf-8", newline="") as dst:
        rd = csv.DictReader(src)
        w = csv.DictWriter(dst, [c for c in rd.fieldnames if c != column] + [column])
        w.writeheader()
        for r in rd:
            r[column] = value(r)
            w.writerow(r)
    os.replace(path + ".tmp", path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dir")
    ap.add_argument("--pid", required=True)
    ap.add_argument("--jmk", required=True)
    ap.add_argument("--jmk-api")
    a = ap.parse_args()
    # Same order as merge.py: the first feed keeps its ids, colliding ids of the next one are prefixed "pid:".
    feeds = [Regional("jmk", a.jmk, a.jmk_api), Regional("pid", a.pid)]

    def source(i, table):
        if i.startswith("pid:"):
            return feeds[1], i[4:]
        for f in feeds:
            if i in getattr(f, table):
                return f, i
        return None, i

    # ---- trips: which tariffs apply ----
    routes = {r["route_id"]: r for r in rows(a.dir, "routes.txt")}
    fare = {}
    national = {}                                       # CIS train trip → number
    for t in rows(a.dir, "trips.txt"):
        f, rid = source(t["route_id"], "routes")
        if f:
            if rid not in f.special:
                fare[t["trip_id"]] = {f.tag}
        elif is_rail(routes[t["route_id"]]["route_type"]):
            n = train_number(t.get("trip_short_name"))
            if n:
                national[t["trip_id"]] = n
    calls = collections.defaultdict(list)
    for s in rows(a.dir, "stop_times.txt"):
        if s["trip_id"] in national:
            calls[s["trip_id"]].append((s["stop_id"], minute(s["arrival_time"] or s["departure_time"]), minute(s["departure_time"] or s["arrival_time"])))
    votes = collections.defaultdict(collections.Counter)  # national station → {(tag, regional stop zone)}
    for tid, cs in calls.items():
        for f in feeds:
            for reg in f.trains.get(national[tid], ()):
                hits = [(sid, reg.get(dep) or reg.get(arr)) for sid, arr, dep in cs]
                hits = [(sid, r) for sid, r in hits if r]
                if len(hits) < 2:
                    continue
                fare.setdefault(tid, set()).add(f.tag)
                for sid, r in hits:
                    z = zone_of(f, r)
                    if z:
                        votes[sid][z] += 1

    # ---- stops: zones ----
    stops = list(rows(a.dir, "stops.txt"))
    # District of the nearest CIS stop within 3 km tells South Moravia from its neighbours.
    grid = collections.defaultdict(list)
    for r in stops:
        if r.get("stihnu_district"):
            la, lo = float(r["stop_lat"]), float(r["stop_lon"])
            grid[(int(la * 40), int(lo * 26))].append((la, lo, r["stihnu_district"]))

    def in_jmk(r):
        if r.get("stihnu_district"):
            return r["stihnu_district"] in JMK_DISTRICTS
        la, lo = float(r["stop_lat"]), float(r["stop_lon"])
        near = [(((y - la) * 111.2) ** 2 + ((x - lo) * 71.7) ** 2, d)
                for dy in (-1, 0, 1) for dx in (-1, 0, 1) for y, x, d in grid.get((int(la * 40) + dy, int(lo * 26) + dx), ())]
        return bool(near) and min(near)[0] < 9 and min(near)[1] in JMK_DISTRICTS

    stats = collections.Counter()
    unclear = []

    def stop_zone(r):
        f, sid = source(r["stop_id"], "stops")
        if f:
            z = zone_of(f, sid)
        else:
            v = votes.get(r["stop_id"])
            if not v:
                return ""
            (z, n), total = v.most_common(1)[0], sum(v.values())
            if n < 0.8 * total:
                unclear.append((r["stop_name"], dict(v)))
                return ""
        if not z:
            return ""
        tag, zone, out = z
        if tag == "jmk":
            out = not in_jmk(r)
        stats[(tag, "national" if not f else "regional", "out" if out else "in")] += 1
        return f"{tag}:{zone}:{'out' if out else 'in'}"

    rewrite(a.dir, "stops.txt", "stihnu_fare_zone", stop_zone)
    rewrite(a.dir, "trips.txt", "stihnu_fare", lambda t: " ".join(sorted(fare.get(t["trip_id"], ()))))
    print("fare trips:", dict(collections.Counter((" ".join(sorted(v)), "rail" if k in national else "local") for k, v in fare.items())), file=sys.stderr)
    print("fare stops:", dict(stats), file=sys.stderr)
    for name, v in unclear:
        print("unclear zone:", name, v, file=sys.stderr)


def zone_of(f, stop_id):
    r = f.stops.get(stop_id) or {}
    z = (r.get("zone_id") or "").strip()
    if f.tag == "jmk":
        return ("jmk", z, False) if z.isdigit() else None
    region = r.get("zone_region_type") or ""
    if not re.fullmatch(r"(P|0|B|\d+)(,(P|0|B|\d+))?", z) or region not in ("1", "2", "3", "4"):
        return None
    return ("pid", z, region == "4")


if __name__ == "__main__":
    main()
