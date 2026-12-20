#!/usr/bin/env python3
"""Delay archive for Stihnu: polls GTFS-RT feeds and folds observed delays into histograms.

Stdlib only.

  collect.py sched <region> <gtfs.zip> <out.pkl.gz>
      Build the schedule lookup (trip -> route, stops with scheduled departure and position) from a static feed.
  collect.py poll <region> <sched.pkl.gz> <hist.bin.gz> [--state state.json]
      Fetch the region's realtime feed once and add the new observations to hist.bin.gz.
  collect.py index <dir>
      Write <dir>/delays.json (sizes, hashes, counts) for the app.
  collect.py dump <hist.bin.gz>
      Print a summary of a histogram file.

Histogram file format (gzip of the bytes below; all integers unsigned LEB128 varints, "zz" = zigzag):
  magic "STDL", u8 version = 1
  varint since (unix s, first observation), varint updated (unix s)
  varint nEdges, then nEdges zz edges in seconds (bin i = [edge[i-1], edge[i]), first/last bins open)
  varint nRoutes, each string (varint byte length + UTF-8)        -- route_short_name
  varint nStations, each string                                     -- station id, e.g. "U651"
  varint nGroups, then per (route, station) group, sorted by route then station index:
      varint route index, varint station index, varint nCells, then per cell (ascending slot):
          u8 slot = dayType * 24 + hour   (dayType 0 workday, 1 Saturday, 2 Sunday/holiday;
                                            hour = scheduled departure hour, local time)
          u8 nonzero bins k, then k times (u8 bin index, varint count)
  Delays are departure delays in seconds (praha: reported by the feed at each passed stop;
  jmk: estimated from vehicle positions, see obs_jmk).
"""
import csv
import datetime as dt
import gzip
import hashlib
import io
import json
import os
import pickle
import random
import struct
import sys
import time
import urllib.request
import zipfile
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Prague")
FEEDS = {
    "praha": "https://api.golemio.cz/v2/vehiclepositions/gtfsrt/trip_updates.pb",
    "jmk": "https://kordis-jmk.cz/gtfs/gtfsReal.dat",
}
# Bin edges in seconds of departure delay. Fine around 0..5 min, where transfers are decided.
EDGES = [-120, -60, -30, 0, 30, 60, 90, 120, 180, 240, 300, 420, 600, 900, 1800]
NBINS = len(EDGES) + 1
HALF_LIFE_DAYS = 42     # counts decay daily so old timetables fade and the file stays < 5 MB
MAX_WINDOW = 3600       # praha: look back at most this far for stop passages since the last poll
MAX_VP_AGE = 180        # jmk: ignore vehicle positions older than this
MAX_ABS_DELAY = 3 * 3600
# jmk: outside this range the vehicle is almost always logged into the wrong trip
JMK_DELAY_RANGE = (-300, 3600)
MAGIC = b"STDL"


# ---------------------------------------------------------------- protobuf wire format

def _varint(b, i):
    r = s = 0
    while True:
        c = b[i]
        i += 1
        r |= (c & 0x7F) << s
        s += 7
        if c < 0x80:
            return r, i


def pb_fields(b):
    i, n = 0, len(b)
    while i < n:
        k, i = _varint(b, i)
        f, t = k >> 3, k & 7
        if t == 0:
            v, i = _varint(b, i)
        elif t == 2:
            ln, i = _varint(b, i)
            v = b[i:i + ln]
            i += ln
        elif t == 1:
            v = b[i:i + 8]
            i += 8
        elif t == 5:
            v = b[i:i + 4]
            i += 4
        else:
            raise ValueError(f"wire type {t}")
        yield f, v


def s64(v):
    return v - (1 << 64) if v >= 1 << 63 else v


def pb_dict(b):
    """Last value per field (scalars/sub-messages); repeated fields are read separately."""
    return {f: v for f, v in pb_fields(b)}


def feed_entities(raw):
    header, ents = None, []
    for f, v in pb_fields(raw):
        if f == 1:
            header = pb_dict(v)
        elif f == 2:
            ents.append(v)
    return (header or {}).get(3, 0), ents


# ---------------------------------------------------------------- calendar

def easter(y):
    a, b, c = y % 19, y // 100, y % 100
    d, e = b // 4, b % 4
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 19 * l) // 433
    n = (h + l - 7 * m + 90) // 25
    p = (h + l - 7 * m + 33 * n + 19) % 32
    return dt.date(y, n, p)


def day_type(d):
    fixed = {(1, 1), (5, 1), (5, 8), (7, 5), (7, 6), (9, 28), (10, 28), (11, 17), (12, 24), (12, 25), (12, 26)}
    e = easter(d.year)
    if (d.month, d.day) in fixed or d in (e - dt.timedelta(days=2), e + dt.timedelta(days=1)) or d.weekday() == 6:
        return 2
    return 1 if d.weekday() == 5 else 0


def service_midnight(d):
    """GTFS times count from noon minus 12 h of the service day (matters on DST days)."""
    noon = dt.datetime(d.year, d.month, d.day, 12, tzinfo=TZ)
    return int(noon.timestamp()) - 12 * 3600


# ---------------------------------------------------------------- static lookup

def station_of(stop_id):
    """U0651Z01P / U651Z1P -> U651; anything else is kept as is."""
    s = stop_id.strip()
    if len(s) > 1 and s[0] == "U":
        z = s.find("Z", 1)
        num = s[1:z] if z > 0 else s[1:]
        if num.isdigit():
            return "U" + str(int(num))
    return s


def hms(t):
    h, m, s = t.strip().split(":")
    return int(h) * 3600 + int(m) * 60 + int(s)


def _csv(zf, name):
    with zf.open(name) as f:
        yield from csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig"))


def build_sched(region, zpath, out):
    zf = zipfile.ZipFile(zpath)
    names = set(zf.namelist())
    coords = {}
    for r in _csv(zf, "stops.txt"):
        try:
            coords[r["stop_id"]] = (float(r["stop_lat"]), float(r["stop_lon"]))
        except (KeyError, ValueError):
            pass
    short = {r["route_id"]: r["route_short_name"] for r in _csv(zf, "routes.txt")}
    trip_route = {}
    if "trips.txt" in names:
        for t in _csv(zf, "trips.txt"):
            trip_route[t["trip_id"]] = short.get(t["route_id"], t["route_id"])
    elif "api.txt" in names:
        # KORDIS: "Linka/CVlaku = trip_id: 6/4904 = 41557"; route_id is L<linka>D<agency>.
        by_linka = {}
        for rid, sn in short.items():
            if rid.startswith("L") and "D" in rid:
                by_linka.setdefault(rid[1:rid.index("D")], sn)
        with zf.open("api.txt") as f:
            for line in io.TextIOWrapper(f, encoding="utf-8-sig"):
                if "=" not in line:
                    continue
                parts = line.split("=")
                lc, tid = parts[-2].split(":")[-1].strip(), parts[-1].strip()
                linka = lc.split("/")[0].strip()
                trip_route[tid] = by_linka.get(linka, linka)
    stops = {}
    for r in _csv(zf, "stop_times.txt"):
        tid = r["trip_id"]
        if tid not in trip_route:
            continue
        dep = r["departure_time"] or r["arrival_time"]
        if not dep:
            continue
        c = coords.get(r["stop_id"], (None, None))
        stops.setdefault(tid, []).append((int(r["stop_sequence"]), station_of(r["stop_id"]), hms(dep), c[0], c[1]))
    trips = {}
    for tid, lst in stops.items():
        lst.sort()
        trips[tid] = (trip_route[tid], lst)
    with gzip.open(out, "wb", compresslevel=6) as f:
        pickle.dump({"region": region, "built": int(time.time()), "trips": trips}, f, protocol=pickle.HIGHEST_PROTOCOL)
    print(f"{region}: {len(trips)} trips -> {out}")


# ---------------------------------------------------------------- histogram file

def _w_varint(out, v):
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            return


def _w_str(out, s):
    b = s.encode()
    _w_varint(out, len(b))
    out += b


def zz(v):
    return (v << 1) ^ (v >> 63)


def unzz(v):
    return (v >> 1) ^ -(v & 1)


def bin_of(delay):
    lo, hi = 0, len(EDGES)
    while lo < hi:
        mid = (lo + hi) // 2
        if delay < EDGES[mid]:
            hi = mid
        else:
            lo = mid + 1
    return lo


def load_hist(path):
    cells, meta = {}, {"since": 0, "updated": 0}
    if not path or not os.path.exists(path):
        return cells, meta
    with gzip.open(path, "rb") as f:
        b = f.read()
    if b[:4] != MAGIC or b[4] != 1:
        raise ValueError(f"{path}: not a v1 delay histogram")
    i = 5
    meta["since"], i = _varint(b, i)
    meta["updated"], i = _varint(b, i)
    n, i = _varint(b, i)
    edges = []
    for _ in range(n):
        v, i = _varint(b, i)
        edges.append(unzz(v))
    if edges != EDGES:
        raise ValueError(f"{path}: bin edges changed, refusing to merge")

    def strings(i):
        n, i = _varint(b, i)
        out = []
        for _ in range(n):
            ln, i = _varint(b, i)
            out.append(b[i:i + ln].decode())
            i += ln
        return out, i

    routes, i = strings(i)
    stations, i = strings(i)
    ng, i = _varint(b, i)
    for _ in range(ng):
        r, i = _varint(b, i)
        s, i = _varint(b, i)
        n, i = _varint(b, i)
        rk, sk = routes[r], stations[s]
        for _ in range(n):
            slot, k = b[i], b[i + 1]
            i += 2
            h = [0] * NBINS
            for _ in range(k):
                bi = b[i]
                c, i = _varint(b, i + 1)
                h[bi] = c
            cells[(rk, sk, slot)] = h
    return cells, meta


def save_hist(path, cells, meta):
    routes = sorted({k[0] for k in cells})
    stations = sorted({k[1] for k in cells})
    ri = {r: i for i, r in enumerate(routes)}
    si = {s: i for i, s in enumerate(stations)}
    out = bytearray(MAGIC)
    out.append(1)
    _w_varint(out, meta["since"])
    _w_varint(out, meta["updated"])
    _w_varint(out, len(EDGES))
    for e in EDGES:
        _w_varint(out, zz(e))
    for lst in (routes, stations):
        _w_varint(out, len(lst))
        for s in lst:
            _w_str(out, s)
    groups = {}
    for k in cells:
        groups.setdefault((ri[k[0]], si[k[1]]), []).append(k)
    _w_varint(out, len(groups))
    for g in sorted(groups):
        _w_varint(out, g[0])
        _w_varint(out, g[1])
        ks = sorted(groups[g], key=lambda k: k[2])
        _w_varint(out, len(ks))
        for k in ks:
            nz = [(j, c) for j, c in enumerate(cells[k]) if c]
            out.append(k[2])
            out.append(len(nz))
            for j, c in nz:
                out.append(j)
                _w_varint(out, c)
    tmp = path + ".tmp"
    with gzip.open(tmp, "wb", compresslevel=9) as f:
        f.write(out)
    os.replace(tmp, path)


# ---------------------------------------------------------------- observations

def obs_praha(raw, trips, state):
    """TripUpdates: every stop carries a delay; stops whose scheduled departure + delay fell into
    (last poll, feed time] were passed since the previous poll and are counted once."""
    now, ents = feed_entities(raw)
    last = state.get("last", 0)
    lo = max(last, now - MAX_WINDOW)
    out, unknown = [], 0
    for e in ents:
        tu = pb_dict(e).get(3)
        if tu is None:
            continue
        trip, stus = None, []
        for f, v in pb_fields(tu):
            if f == 1:
                trip = pb_dict(v)
            elif f == 2:
                stus.append(v)
        if not trip or 1 not in trip:
            continue
        if trip.get(4, 0) not in (0, 1):   # CANCELED / ADDED etc.
            continue
        sched = trips.get(trip[1].decode())
        if sched is None:
            unknown += 1
            continue
        route, stops = sched
        try:
            sd = dt.datetime.strptime(trip[3].decode(), "%Y%m%d").date()
        except (KeyError, ValueError):
            continue
        base, dtype = service_midnight(sd), day_type(sd)
        by_seq = {s[0]: s for s in stops}
        for st in stus:
            d = pb_dict(st)
            ev = d.get(3) or d.get(2)
            if ev is None or 1 not in d:
                continue
            evd = pb_dict(ev)
            if 1 not in evd:
                continue
            delay = s64(evd[1])
            s = by_seq.get(d[1])
            if s is None or abs(delay) > MAX_ABS_DELAY:
                continue
            t = base + s[2] + delay
            if lo < t <= now:
                out.append((route, s[1], dtype * 24 + (s[2] // 3600) % 24, delay))
    return now, out, unknown


def _dist2(a, b):
    """Squared equirectangular distance; only ratios are used."""
    k = 0.65  # cos(49.5 deg)
    return ((a[0] - b[0]) ** 2) + ((a[1] - b[1]) * k) ** 2


def obs_jmk(raw, trips, state):
    """VehiclePositions only, so delays are estimated from where the vehicle is:
    STOPPED_AT stop X       -> delay(X) = position time - scheduled departure(X)
    IN_TRANSIT_TO stop X    -> the vehicle left P (the stop before X); its scheduled time at the
                               current position is interpolated between P and X by distance and the
                               difference is booked as delay(P).
    Delays outside JMK_DELAY_RANGE are dropped. Each scheduled stop event is booked once (state["seen"] holds the previous poll's keys). The origin is never
    booked: vehicles report the next trip (stopped at or in transit from the origin) while on layover."""
    now, ents = feed_entities(raw)
    prev = set(state.get("seen", []))
    seen, out, unknown = set(), [], 0
    for e in ents:
        vp = pb_dict(e).get(4)
        if vp is None:
            continue
        vp = pb_dict(vp)
        status = vp.get(4, 2)
        if status not in (1, 2) or 1 not in vp or 7 not in vp:
            continue
        ts = vp.get(5, now)
        if now - ts > MAX_VP_AGE:
            continue
        tid = pb_dict(vp[1]).get(1, b"").decode()
        sched = trips.get(tid)
        if sched is None:
            unknown += 1
            continue
        route, stops = sched
        stn = station_of(vp[7].decode())
        pos = None
        if 2 in vp:
            pd = pb_dict(vp[2])
            if 1 in pd and 2 in pd:
                pos = (struct.unpack("<f", pd[1])[0], struct.unpack("<f", pd[2])[0])
        today = dt.datetime.fromtimestamp(ts, TZ).date()
        best = None
        for sd in (today, today - dt.timedelta(days=1)):
            base = service_midnight(sd)
            for idx, s in enumerate(stops):
                if s[1] != stn or idx == 0:
                    continue
                if status == 1:
                    at, booked = s[2], s
                elif idx == 1:
                    continue   # "in transit" from the origin is also reported while waiting there
                else:
                    p = stops[idx - 1]
                    frac = 0.5
                    if pos and p[3] is not None and s[3] is not None:
                        dp, dx = _dist2(p[3:], pos) ** 0.5, _dist2(pos, s[3:]) ** 0.5
                        if dp + dx > 0:
                            frac = dp / (dp + dx)
                    at, booked = p[2] + frac * (s[2] - p[2]), p
                delay = int(round(ts - (base + at)))
                if best is None or abs(delay) < abs(best[0]):
                    best = (delay, sd, booked)
        if best is None or not JMK_DELAY_RANGE[0] <= best[0] <= JMK_DELAY_RANGE[1]:
            continue
        delay, sd, s = best
        # Coupled vehicles report different trip ids of the same schedule: key on the schedule.
        key = f"{route}|{s[1]}|{sd:%m%d}|{s[2]}"
        if key in seen:
            continue
        seen.add(key)
        if key in prev:
            continue
        out.append((route, s[1], day_type(sd) * 24 + (s[2] // 3600) % 24, delay))
    state["seen"] = sorted(seen)
    return now, out, unknown


def decay(cells, state, today):
    """Once per local day multiply all counts by 2^(-days/HALF_LIFE_DAYS), rounding stochastically
    (unbiased, keeps integers); empty cells are dropped."""
    last = state.get("decayDay")
    state["decayDay"] = today.isoformat()
    if not last:
        return
    days = (today - dt.date.fromisoformat(last)).days
    if days <= 0:
        return
    f = 0.5 ** (days / HALF_LIFE_DAYS)
    rnd = random.random
    for k in list(cells):
        h = cells[k]
        for i, c in enumerate(h):
            if c:
                x = c * f
                n = int(x)
                h[i] = n + (rnd() < x - n)
        if not any(h):
            del cells[k]


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "stihnu-data delay archive"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except OSError:
            if attempt == 2:
                raise
            time.sleep(5 * (attempt + 1))


def poll(region, sched_path, hist_path, state_path=None, raw_path=None):
    with gzip.open(sched_path, "rb") as f:
        trips = pickle.load(f)["trips"]
    states = {}
    if state_path and os.path.exists(state_path):
        with open(state_path) as f:
            states = json.load(f)
    state = states.get(region, {})
    raw = open(raw_path, "rb").read() if raw_path else fetch(FEEDS[region])
    now, obs, unknown = (obs_praha if region == "praha" else obs_jmk)(raw, trips, state)
    if now <= state.get("last", 0):
        print(f"{region}: feed not newer than last poll, skipped")
        return
    cells, meta = load_hist(hist_path)
    decay(cells, state, dt.datetime.fromtimestamp(now, TZ).date())
    for route, stn, slot, delay in obs:
        k = (route, stn, slot)
        h = cells.get(k)
        if h is None:
            h = cells[k] = [0] * NBINS
        h[bin_of(delay)] += 1
    if obs:
        meta["since"] = meta["since"] or now
    meta["updated"] = now
    save_hist(hist_path, cells, meta)
    state["last"] = now
    state["observations"] = state.get("observations", 0) + len(obs)
    states[region] = state
    if state_path:
        with open(state_path, "w") as f:
            json.dump(states, f, separators=(",", ":"))
    print(f"{region}: +{len(obs)} obs, {unknown} unknown trips, {len(cells)} cells, "
          f"{os.path.getsize(hist_path)} B")


def index(d):
    states = {}
    sp = os.path.join(d, "state.json")
    if os.path.exists(sp):
        with open(sp) as f:
            states = json.load(f)
    regions = {}
    for name in sorted(os.listdir(d)):
        if not name.endswith(".dlgz"):
            continue
        region = name[:-5]
        p = os.path.join(d, name)
        cells, meta = load_hist(p)
        regions[region] = {
            "file": name,
            "size": os.path.getsize(p),
            "sha256": hashlib.sha256(open(p, "rb").read()).hexdigest(),
            "since": meta["since"],
            "updated": meta["updated"],
            "cells": len(cells),
            "observations": sum(sum(h) for h in cells.values()),
        }
    idx = {"version": 1, "edges": EDGES, "regions": regions}
    with open(os.path.join(d, "delays.json"), "w") as f:
        json.dump(idx, f, indent=1)
    print(json.dumps(idx, indent=1))


def dump(path):
    cells, meta = load_hist(path)
    tot = [0] * NBINS
    for h in cells.values():
        for i, c in enumerate(h):
            tot[i] += c
    print(f"since {meta['since']} updated {meta['updated']} cells {len(cells)} obs {sum(tot)}")
    labels = ["<%d" % EDGES[0]] + ["%d..%d" % (EDGES[i], EDGES[i + 1]) for i in range(len(EDGES) - 1)] + [">=%d" % EDGES[-1]]
    for lab, c in zip(labels, tot):
        print(f"  {lab:>10}s {c}")


def main(a):
    if a[:1] == ["sched"] and len(a) == 4:
        build_sched(a[1], a[2], a[3])
    elif a[:1] == ["poll"] and len(a) >= 4:
        opt = dict(zip(a[4::2], a[5::2]))
        poll(a[1], a[2], a[3], opt.get("--state"), opt.get("--raw"))
    elif a[:1] == ["index"] and len(a) == 2:
        index(a[1])
    elif a[:1] == ["dump"] and len(a) == 2:
        dump(a[1])
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
