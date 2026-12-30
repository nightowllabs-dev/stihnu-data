#!/usr/bin/env python3
"""Looks for nonsense in the national GTFS and reports it as notices of the workflow run.

  * boarding at border checks (CLO) on long-distance lines,
  * one stop used for places far apart: the trips calling there pass other stops that can't be near each other.

Usage: check_gtfs.py cr-gtfs.zip
"""
import collections, csv, io, math, re, sys, zipfile

NEAR_SEC, FAR_M = 720, 45_000
CLO = re.compile(r"\bCLO\b")


def rows(z, name):
    return csv.DictReader(io.TextIOWrapper(z.open(name), "utf-8-sig"))


def sec(t):
    h, m, s = t.split(":")
    return int(h) * 3600 + int(m) * 60 + int(s)


def dist(a, b):
    return math.hypot((a[0] - b[0]) * 111_200, (a[1] - b[1]) * 111_200 * math.cos(math.radians(50)))


def notice(title, lines):
    print(f"::notice title={title}::" + "%0A".join(str(x).replace("%", "%25") for x in lines)[:3900])


def main(path):
    z = zipfile.ZipFile(path)
    stops = {s["stop_id"]: s for s in rows(z, "stops.txt")}
    pos = {i: (float(s["stop_lat"]), float(s["stop_lon"])) for i, s in stops.items()
           if s.get("stop_lat") and s.get("stihnu_approx_position") != "1"}
    line = {r["route_id"]: r["route_short_name"] or r.get("route_long_name", "") for r in rows(z, "routes.txt")}
    trip_line = {t["trip_id"]: line.get(t["route_id"], "?") for t in rows(z, "trips.txt")}
    trips = collections.defaultdict(list)
    clo = collections.Counter()
    opened = collections.Counter()
    for r in rows(z, "stop_times.txt"):
        s = r["stop_id"]
        trips[r["trip_id"]].append((int(r["stop_sequence"]), s, sec(r["departure_time"] or r["arrival_time"])))
        if CLO.search(stops[s]["stop_name"]):
            closed = r.get("pickup_type") == "1", r.get("drop_off_type") == "1"
            clo[closed] += 1
            if closed != (True, True):
                opened[trip_line[r["trip_id"]], stops[s]["stop_name"]] += 1

    # The nearest stops of known position around each call, by stop.
    around, lines, seen = collections.defaultdict(set), collections.defaultdict(set), set()
    for t, calls in trips.items():
        calls.sort()
        key = (trip_line[t], tuple(c[1] for c in calls))
        if key in seen:
            continue
        seen.add(key)
        for i, (_, s, at) in enumerate(calls):
            lines[s].add(trip_line[t])
            found = [q for k in range(1, 7) for j in (i - k, i + k) if 0 <= j < len(calls)
                     for q in [calls[j][1]] if q in pos and q != s and abs(calls[j][2] - at) <= NEAR_SEC]
            if found:
                around[s].add(found[0])
    shared = []
    for s, near in around.items():
        near = [pos[q] for q in near]
        far = max((dist(a, b) for i, a in enumerate(near) for b in near[:i]), default=0)
        if far > FAR_M:
            shared.append((far, s))
    shared.sort(key=lambda x: -len(lines[x[1]]))

    notice("Size", [f"stops {len(stops)}, placed {len(pos)}, trips {len(trips)}, calls {sum(map(len, trips.values()))}"])
    notice("Border checks", [f"calls closed {clo[True, True]}, not fully closed {sum(clo.values()) - clo[True, True]}"]
           + [f"{n}x {a} {b}" for (a, b), n in opened.most_common(40)])
    notice("One stop for places far apart", [f"{len(shared)} stops"]
           + [f"{stops[s]['stop_name']} {far / 1000:.0f} km: {' '.join(sorted(lines[s])[:8])}" for far, s in shared[:45]])
    notice("Chebska", [f"{s} {v['stop_name']} {v['stop_lat']},{v['stop_lon']}: {' '.join(sorted(lines[s]))}"
                       for s, v in stops.items() if s in lines and re.search(r"\bChebská\b", v["stop_name"])][:40])


if __name__ == "__main__":
    main(sys.argv[1])
