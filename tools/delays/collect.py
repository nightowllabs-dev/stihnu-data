#!/usr/bin/env python3
"""Delay archive for Stihnu: polls GTFS-RT feeds, archives every trip of the day and folds delays into histograms.

Stdlib only.

  collect.py sched <region> <gtfs.zip> <out.pkl.gz>
      Build the schedule lookup (trip -> route, stops with scheduled times and position) from a static feed.
      An older lookup with other trips is kept as <out without .pkl.gz>.prev.pkl.gz.
  collect.py loop <outdir> --sched-dir <dir> --minutes M [--every MIN] [--publish CMD]
      Poll all regions for M minutes. Every MIN (20) minutes, at the end and on SIGTERM/SIGINT write a
      checkpoint: <outdir>/raw/*.csv.gz, *.dlgz, state.json, delays.json; then run the shell command CMD.
      Restarting with the same (or re-downloaded) outdir continues where the last checkpoint ended.
  collect.py index <dir>
      Write <dir>/delays.json (sizes, hashes, counts) for the app.
  collect.py stats <region> <rawdir> <out.dl2>
      Build the v2 statistics from the raw files of the last 56 complete service days.
  collect.py index2 <dir>
      Write <dir>/delays2.json (index of the *.dl2 files).
  collect.py dump <hist.dlgz>
      Print a summary of a v1 histogram.

Raw daily archive raw/<region>-<YYYYMMDD>.csv.gz (service day; CSV with header, one row per trip seen that day):
  trip_id, route   GTFS trip_id and route_short_name
  status           ok | cancelled (stops of a cancelled trip keep what was observed before the cancellation)
  stops            all stops of the trip joined by ";", each "station,schedArr,schedDep,arrDelay,depDelay[,c]":
                   times in seconds from the service day's midnight (noon - 12 h), delays in seconds, empty = not
                   observed, c = carried: the trip left the feed first and this is its last prediction
  seen             unix time of the last feed containing the trip
  folded           unix time of the checkpoint that added the trip to the v1 histogram, 0 = not yet
  pending          predictions of stops not passed yet, "index:arrDelay:depDelay" joined by ";" (running trips only)
A static feed change can reuse a trip_id for another trip; both then have a row of their own.

v1 histogram *.dlgz (gzip of the bytes below; all integers unsigned LEB128 varints, "zz" = zigzag):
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
  Delays are departure delays (arrival if there is none). A trip is added once, when it is over; "updated" is the
  checkpoint time, so a row with folded > updated belongs to a histogram that was never published and is added again.

v2 statistics *.dl2 (gzip; varints as above):
  magic "STDL", u8 version = 2, varint since, updated (unix s), firstDay, lastDay (yyyymmdd), calendarDays
  varint nEdges, zz edges; varint nRoutes, strings; varint nStations, strings
  varint nGroups, each: varint route, station, next (index + 1 of the trip's next station, 0 = last stop), nCells,
      each cell: u8 slot = dayType * 8 + band, varint days with an observation, arrival hist, departure hist
      hist = u8 k, then k times (u8 bin, varint count)
  varint nRouteStats, each: varint route, u8 dayType, varint days, tripsSeen, tripsCancelled
  dayType 3 = workday in a quiet school-holiday period; band = BANDS index of the scheduled departure (last stop:
  arrival). There is no arrival at a trip's first stop and no departure from its last one.

Delays come from the feed (praha) or are estimated from vehicle positions (jmk, see Jmk).
"""
import array
import bisect
import csv
import datetime as dt
import gzip
import hashlib
import io
import json
import os
import pickle
import random
import signal
import struct
import subprocess
import sys
import threading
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
MAX_ABS_DELAY = 3 * 3600
POLL_S = {"praha": 150, "jmk": 60}
MIN_FIT_VEHICLES = 10   # fewer say nothing about the version of the schedule
MIN_FIT = 0.5
MAX_FIT_DELAY = 1200
CARRY_MAX = 600         # a vanished trip's predictions are trusted at most this long after it was last seen
DONE_AFTER = 1800       # a trip missing this long is over: add it to the v1 histogram
KEEP_DAYS = 2           # service days kept open (today and yesterday)

# v2 statistics
EDGES2 = [-120, -60, -30, 0, 30, 60, 90, 120, 150, 180, 240, 300, 360, 420, 480, 600, 900, 1200, 1800]
NBINS2 = len(EDGES2) + 1
BANDS = [0, 5, 7, 9, 13, 15, 18, 21]    # first hour of each band
STATS_DAYS = 56

# jmk position estimates
MAX_VP_AGE = 180        # ignore vehicle positions older than this
MAX_VP_GAP = 180        # two positions further apart in time are not interpolated
AT_STOP_M = 40          # closer than this to a stop = standing at it
TERMINAL_M = 200        # a vehicle that switched trips this close to the old trip's last stop has finished it
MAX_NEXT_M = 50000      # further from its next stop the position is a dummy (e.g. latitude 47.0)
CRUISE_MS = 8           # assumed speed between a stop and the nearest position fix
# outside this range the vehicle is almost always logged into the wrong trip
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
        if i > n:
            raise ValueError("truncated message")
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


def day_type2(d):
    """v2: workdays in the quiet school-holiday periods (23 Dec - 2 Jan, July, August) are a type of their own."""
    md = (d.month, d.day)
    quiet = md >= (12, 23) or md <= (1, 2) or d.month in (7, 8)
    return day_type(d) or (3 if quiet else 0)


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


def prev_sched(path):
    return path.removesuffix(".pkl.gz") + ".prev.pkl.gz"


def load_sched(path):
    with gzip.open(path, "rb") as f:
        return pickle.load(f)["trips"]


def build_sched(region, zpath, out):
    zf = zipfile.ZipFile(zpath)
    names = set(zf.namelist())
    coords = {}
    for r in _csv(zf, "stops.txt"):
        try:
            coords[r["stop_id"]] = (station_of(r["stop_id"]), float(r["stop_lat"]), float(r["stop_lon"]))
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
        arr, dep = r["arrival_time"] or r["departure_time"], r["departure_time"] or r["arrival_time"]
        if not dep:
            continue
        c = coords.get(r["stop_id"]) or (station_of(r["stop_id"]), None, None)
        stops.setdefault(tid, []).append((int(r["stop_sequence"]), c, hms(arr), hms(dep)))
    trips = {}
    for tid, lst in stops.items():
        lst.sort(key=lambda x: x[0])
        trips[tid] = (trip_route[tid], lst)     # lst: (stop_sequence, (station, lat, lon), arr, dep)
    if os.path.exists(out):
        try:
            changed = load_sched(out) != trips
        except Exception as e:
            print(f"{region}: old schedule dropped: {type(e).__name__}: {e}")
            changed = False
        if changed:
            os.replace(out, prev_sched(out))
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
    return bisect.bisect_right(EDGES, delay)


def write_atomic(path, data):
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def write_json(path, obj, **kw):
    write_atomic(path, json.dumps(obj, **kw).encode())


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
    write_atomic(path, gzip.compress(bytes(out), 9, mtime=0))


# ---------------------------------------------------------------- trips of a service day

RAW_HEADER = ["trip_id", "route", "status", "stops", "seen", "folded", "pending"]


def _num(v):
    return "" if v is None else str(v)


def _opt(s):
    return int(s) if s else None


class Trip:
    """One trip of one service day. arr/dep: delays of passed stops (None = not observed), parr/pdep: latest
    predictions of the others, carried: stops booked from a prediction after the trip had left the feed."""
    __slots__ = ("tid", "route", "base", "stops", "arr", "dep", "parr", "pdep", "carried", "cancelled", "seen",
                 "folded", "sched", "owner")

    def __init__(self, tid, route, base, stops):
        n = len(stops)
        self.tid, self.route, self.base, self.stops = tid, route, base, stops    # stops: (station, arr, dep)
        self.arr, self.dep, self.parr, self.pdep = [None] * n, [None] * n, [None] * n, [None] * n
        self.carried = set()
        self.cancelled = False
        self.seen = self.folded = 0
        self.sched = self.owner = None

    def report(self, i, arr, dep, now):
        """The feed's current delays at stop i: booked if the event is over, otherwise kept as a prediction."""
        _, sa, sd = self.stops[i]
        past = arr is not None and self.base + sa + arr <= now
        self.arr[i], self.parr[i] = (arr, None) if past else (None, arr)
        past = dep is not None and self.base + sd + dep <= now
        self.dep[i], self.pdep[i] = (dep, None) if past else (None, dep)
        self.carried.discard(i)

    def predict(self, i, arr, dep):
        """Stop i has not been passed whatever was booked before (a carried value, a wrong match)."""
        self.arr[i] = self.dep[i] = None
        self.parr[i], self.pdep[i] = arr, dep
        self.carried.discard(i)

    def vanish(self, now):
        """The trip is missing from the feed: book what its last predictions put before now, forget the rest.
        A trip that returns reports or predicts all its remaining stops again, which undoes this."""
        limit = min(now, self.seen + CARRY_MAX)
        for i, (_, sa, sd) in enumerate(self.stops):
            for sched, pred, booked in ((sa, self.parr, self.arr), (sd, self.pdep, self.dep)):
                if pred[i] is not None:
                    if self.base + sched + pred[i] <= limit:
                        booked[i] = pred[i]
                        self.carried.add(i)
                    pred[i] = None

    def predicted(self):
        return any(v is not None for v in self.parr) or any(v is not None for v in self.pdep)

    def observed(self):
        return any(v is not None for v in self.arr) or any(v is not None for v in self.dep)

    def row(self):
        stops = ";".join(
            f"{s},{a},{d},{_num(da)},{_num(dd)}" + (",c" if i in self.carried else "")
            for i, ((s, a, d), da, dd) in enumerate(zip(self.stops, self.arr, self.dep)))
        pending = ";".join(f"{i}:{_num(a)}:{_num(d)}" for i, (a, d) in enumerate(zip(self.parr, self.pdep))
                           if a is not None or d is not None)
        return [self.tid, self.route, "cancelled" if self.cancelled else "ok", stops, str(self.seen),
                str(self.folded), pending]

    @classmethod
    def from_row(cls, r, base):
        items = [x.split(",") for x in r[3].split(";")]
        t = cls(r[0], r[1], base, [(x[0], int(x[1]), int(x[2])) for x in items])
        t.arr, t.dep = [_opt(x[3]) for x in items], [_opt(x[4]) for x in items]
        t.carried = {i for i, x in enumerate(items) if len(x) > 5}
        t.cancelled, t.seen, t.folded = r[2] == "cancelled", int(r[4]), int(r[5])
        for p in filter(None, r[6].split(";")):
            i, a, d = p.split(":")
            t.parr[int(i)], t.pdep[int(i)] = _opt(a), _opt(d)
        return t


def raw_name(region, day):
    return f"{region}-{day:%Y%m%d}.csv.gz"


def read_raw(path):
    csv.field_size_limit(1 << 24)
    with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
        rd = csv.reader(f)
        if next(rd, None) != RAW_HEADER:
            raise ValueError(f"{path}: not a raw delay archive")
        yield from rd


class Day:
    """All trips of a service day: running ones as Trip, finished (= folded) ones as their CSV row."""

    def __init__(self, date, by_schedule):
        self.date, self.base = date, service_midnight(date)
        self.live, self.rows = {}, {}
        self.dirty = False
        self.by_schedule = {} if by_schedule else None

    def _free_key(self, tid):
        k, n = tid, 0
        while k in self.live or k in self.rows:
            n += 1
            k = f"{tid}\n{n}"
        return k

    def _add(self, t):
        k = self._free_key(t.tid)
        self.live[k] = t
        if self.by_schedule is not None:
            self.by_schedule[t.route, tuple(t.stops)] = k
        return t

    def load(self, path, updated):
        for r in read_raw(path):
            t = Trip.from_row(r, self.base)
            if t.folded > updated:      # that histogram never got published
                t.folded = 0
            self._add(t)
            if t.folded:
                self._freeze(next(reversed(self.live)))

    def _freeze(self, k):
        self.rows[k] = self.live.pop(k).row()

    def _thaw(self, k):
        if k in self.rows:
            self.live[k] = Trip.from_row(self.rows.pop(k), self.base)
        return self.live.get(k)

    def find(self, tid, route, sched, create=True):
        """The record of a trip of the current static feed. by_schedule: trips with the same line and times are one
        (coupled vehicles; trip_ids renumbered by a new static feed)."""
        t = self.live.get(tid)
        if t is not None and t.sched is sched:
            return t
        stops = [(s[1][0], s[2], s[3]) for s in sched]
        if self.by_schedule is not None:
            k = self.by_schedule.get((route, tuple(stops)))
            t = self._thaw(k) if k is not None else None
        else:
            k, n = tid, 0
            while (t := self._thaw(k)) is not None and t.stops != stops:
                if not t.folded:        # rescheduled while running: the feed reports its passed stops again
                    del self.live[k]
                    t = None
                    break
                n += 1
                k = f"{tid}\n{n}"
        if t is None:
            if not create:
                return None
            t = self._add(Trip(tid, route, self.base, stops))
        t.sched = sched
        return t

    def finish(self, is_over, stamp):
        """Close the trips that are over; returns those not added to the v1 histogram before."""
        new = []
        for k, t in list(self.live.items()):
            if not is_over(t):
                continue
            t.vanish(t.seen)
            if not t.observed() and not t.cancelled:
                del self.live[k]        # announced but never tracked
                if self.by_schedule is not None:
                    del self.by_schedule[t.route, tuple(t.stops)]
                continue
            if not t.folded:
                t.folded = stamp
                new.append(t)
            self._freeze(k)
        return new

    def save(self, path):
        rows = list(self.rows.values()) + [t.row() for t in self.live.values()]
        rows.sort()
        buf = io.StringIO(newline="")
        w = csv.writer(buf, lineterminator="\n")
        w.writerow(RAW_HEADER)
        w.writerows(rows)
        write_atomic(path, gzip.compress(buf.getvalue().encode(), 9, mtime=0))
        self.dirty = False


# ---------------------------------------------------------------- regions

class Region:
    """Feed-independent part: open service days, resuming, checkpoints. Subclasses implement
    parse(raw) -> (feed time, messages) without side effects and update(messages, now) -> unknown trips."""
    by_schedule = False

    def __init__(self, name, trips, outdir, state, clock):
        self.name, self.trips, self.outdir, self.state = name, trips, outdir, state
        self.lock = threading.Lock()
        self.hist_path = os.path.join(outdir, f"{name}.dlgz")
        if state.get("observations") and not os.path.exists(self.hist_path):
            raise SystemExit(f"{name}: state.json knows a histogram but {self.hist_path} is missing")
        self.cells, self.meta = load_hist(self.hist_path)
        # Up to here passages were counted poll by poll by an older version: do not add them again.
        state.pop("seen", None)
        state.setdefault("foldFrom", state.get("last", 0))
        self.last, self.count = self.meta["updated"], 0
        self.days = {}
        today = dt.datetime.fromtimestamp(clock, TZ).date()
        for n in range(KEEP_DAYS, -1, -1):      # one more day than needed: it may hold trips not folded yet
            d = today - dt.timedelta(days=n)
            path = self.raw_path(d)
            if os.path.exists(path):
                self.day(d).load(path, self.meta["updated"])

    def raw_path(self, d):
        return os.path.join(self.outdir, "raw", raw_name(self.name, d))

    def day(self, d):
        if d not in self.days:
            self.days[d] = Day(d, self.by_schedule)
        return self.days[d]

    def today(self):
        return dt.datetime.fromtimestamp(self.last, TZ).date()

    def ingest(self, raw, clock=None):
        now, msgs = self.parse(raw)
        if not now or clock is not None and abs(clock - now) > 3600:
            raise ValueError(f"feed time {now} is off")
        if now <= self.last:
            return
        if len(msgs) < self.count // 2 and self.count > 50 and now - self.last < 900:
            raise ValueError(f"only {len(msgs)} trips after {self.count}, feed ignored")
        with self.lock:
            self.last, self.count = now, len(msgs)
            unknown = self.update(msgs, now)
            live = 0
            for day in self.days.values():
                for t in day.live.values():
                    live += t.seen == now
                    if t.seen < now and t.predicted():
                        t.vanish(now)
                day.dirty = day.dirty or bool(day.live)
        return live, unknown

    def checkpoint(self):
        """Fold finished trips and write everything. Raw files go first (here and when publishing), see "folded"."""
        with self.lock:
            if self.last <= self.meta["updated"]:
                return False
            today, oldest = self.today(), self.today() - dt.timedelta(days=KEEP_DAYS - 1)
            if self.meta["updated"]:
                prev = dt.datetime.fromtimestamp(self.meta["updated"], TZ).date()
                decay(self.cells, {"decayDay": prev.isoformat()}, today)
            n = 0
            for d, day in sorted(self.days.items()):
                for t in day.finish(lambda t: d < oldest or self.last - t.seen >= DONE_AFTER, self.last):
                    n += self.fold(t, day_type(d))
                if day.dirty:
                    os.makedirs(os.path.dirname(self.raw_path(d)), exist_ok=True)
                    day.save(self.raw_path(d))
                if d < oldest:
                    del self.days[d]
            if n:
                self.meta["since"] = self.meta["since"] or self.last
            self.meta["updated"] = self.last
            save_hist(self.hist_path, self.cells, self.meta)
            self.state.update(last=self.last, decayDay=today.isoformat(),
                              observations=self.state.get("observations", 0) + n)
        print(f"{self.name}: checkpoint, +{n} obs, {len(self.cells)} cells", flush=True)
        return True

    def fold(self, t, dtype):
        n = 0
        for (stn, sa, sd), arr, dep in zip(t.stops, t.arr, t.dep):
            sched, delay = (sd, dep) if dep is not None else (sa, arr)
            if delay is None or t.base + sched + delay <= self.state["foldFrom"]:
                continue
            k = (t.route, stn, dtype * 24 + (sd // 3600) % 24)
            h = self.cells.get(k)
            if h is None:
                h = self.cells[k] = [0] * NBINS
            h[bin_of(delay)] += 1
            n += 1
        return n


BAD_MESSAGE = (IndexError, KeyError, ValueError, TypeError, AttributeError, struct.error)


class Praha(Region):
    """TripUpdates: a running trip carries arrival and departure delays of all its stops, passed and future ones.
    It disappears as soon as it is finished. Until its vehicle is tracked every delay is exactly 0.
    start_date is the UTC date of the departure, so a night trip scheduled at 25:00 carries the next service day."""

    def parse(self, raw):
        now, ents = feed_entities(raw)
        out = []
        for e in ents:
            try:
                tu = pb_dict(e).get(3)
                if tu is None:
                    continue
                trip, stus = {}, []
                for f, v in pb_fields(tu):
                    if f == 1:
                        trip = pb_dict(v)
                    elif f == 2:
                        st = pb_dict(v)
                        if st.get(5, 0) == 0 and 1 in st:      # not SKIPPED / NO_DATA
                            # Trains name a platform the static feed does not have: U474V4 = U474Z301.
                            stus.append((st[1], station_of(st.get(4, b"").decode().replace("V", "Z")),
                                         self._delay(st.get(2)), self._delay(st.get(3))))
                if trip.get(4, 0) in (0, 1, 3):
                    out.append((trip[1].decode(), dt.datetime.strptime(trip[3].decode(), "%Y%m%d").date(),
                                trip.get(4, 0) == 3, stus))
            except BAD_MESSAGE:
                continue
        return now, out

    @staticmethod
    def _delay(ev):
        v = pb_dict(ev).get(1) if ev is not None else None
        v = None if v is None else s64(v)
        return v if v is not None and abs(v) <= MAX_ABS_DELAY else None

    def update(self, msgs, now):
        unknown = 0
        today = self.today()
        for tid, sd, cancelled, stus in msgs:
            entry = self.trips.get(tid)
            if entry is None:
                unknown += 1
                continue
            route, sched = entry
            # The feed knows a trip a few hours ahead at most.
            if sched[0][3] >= 86400 and service_midnight(sd) + sched[0][3] - now > 12 * 3600:
                sd -= dt.timedelta(days=1)
            if not 0 <= (today - sd).days < KEEP_DAYS:     # only days loaded at the start
                continue
            tracked = any(a or d for _, _, a, d in stus)
            t = self.day(sd).find(tid, route, sched, create=tracked or cancelled)
            if t is None:
                continue
            t.seen, t.cancelled = now, cancelled
            if cancelled:
                for i in range(len(t.stops)):
                    t.parr[i] = t.pdep[i] = None
            elif tracked or t.predicted() or t.observed():
                at = {s[0]: i for i, s in enumerate(sched)}
                for seq, stn, arr, dep in stus:
                    i = at.get(seq)
                    if i is not None and stn in ("", t.stops[i][0]):
                        t.report(i, arr, dep, now)
        return unknown


def _metres(a, b):
    """Equirectangular distance around 49.5 N."""
    return 111320 * (((a[0] - b[0]) ** 2) + ((a[1] - b[1]) * 0.65) ** 2) ** 0.5


class Jmk(Region):
    """VehiclePositions only, so passages are estimated. A vehicle reports its next stop X and switches to the
    following one on arrival, so while it stands at a stop it is already "in transit" to the next.

    Two consecutive fixes at most MAX_VP_GAP apart bound every passage between them. The time is split along the path
    fix -> passed stops -> fix by distance; if the vehicle stood (< AT_STOP_M) at the start or end of the path, the
    time not needed at CRUISE_MS is taken as standing there. Arrival and departure differ only at stops where the
    vehicle was seen standing.

    First fix of a trip: the scheduled time at the position is interpolated between the previous stop P and X by
    distance and the difference is booked as the delay at P, unless the vehicle stands there or P is the origin
    (vehicles report the next trip while on layover). Origin departures are booked only when a vehicle seen standing
    there leaves; the last such departure counts.

    A vehicle that switched trips near the last stop of the old one has arrived there; otherwise the last delay is
    carried to the remaining stops like a prediction (Trip.vanish). Delays outside JMK_DELAY_RANGE are dropped,
    fixes older than MAX_VP_AGE ignored. Coupled vehicles run trips of the same schedule: one record, first vehicle
    counts. There is no information about cancelled trips.
    trip_ids are renumbered with every static feed, but the live feed follows only hours later (static at 6:30, live
    around midnight). So the version of the schedule that the vehicles fit is used, and none if they fit no version."""
    by_schedule = True

    def __init__(self, *a):
        super().__init__(*a)
        self.tracks = {}    # vehicle -> (trip record, trip_id, next stop index, standing, fix time, position)
        self.versions = [self.trips]
        self.fits = True

    def _choose(self, msgs):
        """Sets trips to the version that most vehicles fit. The right one fits about 90 % of them, a wrong one 3 %."""
        logged = [m for m in msgs if m[1]]
        if len(logged) < MIN_FIT_VEHICLES:
            return
        def fit(trips):
            n = 0
            for _, tid, ts, stopped, stn, pos in logged:
                m = self._match(trips[tid][1], stn, stopped, ts, pos, None) if tid in trips else None
                n += m is not None and m[3] <= MAX_FIT_DELAY
            return n / len(logged)
        share, best = max(((fit(v), v) for v in self.versions), key=lambda x: x[0])
        if (share >= MIN_FIT) != self.fits or best is not self.trips and share >= MIN_FIT:
            print(f"{self.name}: {share:.0%} of vehicles fit schedule version {self.versions.index(best)}", flush=True)
            self.tracks.clear()
        self.fits = share >= MIN_FIT
        if self.fits:
            self.trips = best

    def parse(self, raw):
        now, ents = feed_entities(raw)
        out = []
        for e in ents:
            try:
                e = pb_dict(e)
                if 4 not in e:
                    continue
                vp = pb_dict(e[4])
                pos = pb_dict(vp[2])
                ts = vp.get(5, now)
                if now - ts > MAX_VP_AGE or ts > now + 60 or vp.get(4, 2) not in (1, 2):
                    continue
                tid = pb_dict(vp.get(1, b"")).get(1, b"").decode()
                vid = pb_dict(vp.get(8, b"")).get(1, b"").decode() or tid
                out.append((vid, tid, ts, vp.get(4, 2) == 1, station_of(vp.get(7, b"").decode()),
                            (struct.unpack("<f", pos[1])[0], struct.unpack("<f", pos[2])[0])))
            except BAD_MESSAGE:
                continue
        return now, out

    def update(self, msgs, now):
        self._choose(msgs)
        if not self.fits:
            return sum(1 for m in msgs if m[1])
        unknown = 0
        for vid, tid, ts, stopped, stn, pos in msgs:
            prev = self.tracks.get(vid)
            if prev and prev[1] == tid and ts <= prev[4]:
                prev[0].seen = now      # no new fix, but recent enough
                continue
            entry = self.trips.get(tid)
            if tid and entry is None:
                unknown += 1
            if prev and prev[1] != tid:
                self._left(prev, ts, pos)
                del self.tracks[vid]
                prev = None
            if entry is None:
                continue
            if prev and ts - prev[4] > MAX_VP_GAP:
                prev = None
            m = self._match(entry[1], stn, stopped, ts, pos, prev)
            if m is None and prev:
                prev = None
                m = self._match(entry[1], stn, stopped, ts, pos, None)
            if m is None:
                self.tracks.pop(vid, None)
                continue
            sd, nxt, standing, est = m
            t = self.day(sd).find(tid, entry[0], entry[1])
            own = self.tracks.get(t.owner)
            if t.owner not in (None, vid) and own and own[0] is t and now - own[4] <= MAX_VP_AGE:
                continue
            t.owner, t.seen = vid, now
            self.tracks[vid] = (t, tid, nxt, standing, ts, pos)
            if prev and prev[0] is t:
                self._passed(t, prev, nxt, standing, ts, pos)
            elif nxt >= 2 and not standing:
                i, sure = nxt - 1, nxt - 1 not in t.carried     # keep better values from before a gap or restart
                self._book(t, i, None if sure and t.arr[i] is not None else est,
                           None if sure and t.dep[i] is not None else est)
            self._predict(t, nxt, standing, ts, est)
        for vid in [v for v, x in self.tracks.items() if now - x[4] > DONE_AFTER]:
            del self.tracks[vid]
        return unknown

    @staticmethod
    def _estimate(sched, base, nxt, ts, pos):
        """Delay against the schedule interpolated at the current position."""
        if nxt == len(sched):
            return ts - base - sched[-1][2]
        p, x = sched[nxt - 1], sched[nxt]
        frac = 0.5
        if p[1][1] is not None and x[1][1] is not None:
            dp, dx = _metres(p[1][1:], pos), _metres(x[1][1:], pos)
            frac = dp / (dp + dx) if dp + dx > 0 else 0.5
        return round(ts - (base + p[3] + frac * (x[2] - p[3])))

    def _match(self, sched, stn, stopped, ts, pos, prev):
        """(service day, index of the next stop, standing at the stop before it?, estimated delay) or None.
        prev restricts it to a continuation of the same run."""
        n = len(sched)
        best = None
        today = dt.datetime.fromtimestamp(ts, TZ).date()
        days = (prev[0].base,) if prev else [service_midnight(today - dt.timedelta(days=k)) for k in (0, 1)]
        for base in days:
            for i, s in enumerate(sched):
                if s[1][0] != stn:
                    continue
                known = s[1][1] is not None
                near = _metres(s[1][1:], pos) if known else 0
                if near > MAX_NEXT_M:
                    continue
                if stopped and near < 150 or i == n - 1 and known and near < AT_STOP_M:
                    nxt, standing = i + 1, True
                elif i == 0:
                    continue
                else:
                    c = sched[i - 1][1]
                    nxt, standing = i, c[1] is not None and _metres(c[1:], pos) < AT_STOP_M
                est = self._estimate(sched, base, nxt, ts, pos)
                if prev:
                    if nxt < prev[2] or abs(est - self._estimate(sched, base, prev[2], prev[4], prev[5])) > 600:
                        continue
                    if best is None or nxt < best[1]:
                        best = (base, nxt, standing, est)
                elif best is None or abs(est) < abs(best[3]):
                    best = (base, nxt, standing, est)
        if best is None:
            return None
        base, nxt, standing, est = best
        # Waiting at the origin long before the departure is fine, anything else is a wrong login.
        if not (JMK_DELAY_RANGE[0] if nxt > 1 else -3600) <= est <= JMK_DELAY_RANGE[1]:
            return None
        return dt.datetime.fromtimestamp(base + 43200, TZ).date(), nxt, standing, est

    @staticmethod
    def _book(t, i, arr, dep):
        """arr/dep None = leave as it is."""
        lo, hi = JMK_DELAY_RANGE
        for v, booked, pred in ((arr, t.arr, t.parr), (dep, t.dep, t.pdep)):
            if v is not None:
                booked[i], pred[i] = (v if lo <= v <= hi else None), None
        t.carried.discard(i)

    def _passed(self, t, prev, nxt, standing, ts, pos):
        """Book the passages between two fixes of the same vehicle on the same trip."""
        _, _, nxt0, standing0, ts0, pos0 = prev
        if nxt == nxt0 and standing:
            return      # has not moved on
        path, points = [0.0], [pos0]
        for i in range(nxt0, nxt):
            c = t.sched[i][1]
            points.append(c[1:] if c[1] is not None else points[-1])
        points.append(pos)
        for a, b in zip(points, points[1:]):
            path.append(path[-1] + _metres(a, b))
        start, end = ts0, ts
        slack = max(0.0, ts - ts0 - path[-1] / CRUISE_MS)
        if standing0 and standing:
            start, end = start + slack / 2, end - slack / 2
        elif standing0:
            start += slack
        elif standing:
            end -= slack
        if standing0 and nxt0 <= len(t.stops):
            dep = round(start - t.base - t.stops[nxt0 - 1][2])
            if nxt0 > 1 or dep >= -60:      # leaving the origin earlier is a move to another platform
                self._book(t, nxt0 - 1, None, dep)
        for k, i in enumerate(range(nxt0, nxt), 1):
            at = start + (end - start) * (path[k] / path[-1] if path[-1] else 1)
            _, sa, sd = t.stops[i]
            stays = standing and i == nxt - 1 and nxt < len(t.stops)
            self._book(t, i, round(at - t.base - sa), None if stays else round(at - t.base - sd))

    def _left(self, prev, ts, pos):
        t, _, nxt, _, ts0, _ = prev
        n = len(t.stops)
        end = t.sched[-1][1]
        if (n - 3 <= nxt < n and nxt >= 2 and 0 < ts - ts0 <= MAX_VP_GAP and end[1] is not None
                and _metres(end[1:], pos) < TERMINAL_M):
            self._passed(t, prev, n, True, ts, end[1:])

    @staticmethod
    def _predict(t, nxt, standing, ts, est):
        """The current delay becomes the prediction of all remaining stops."""
        cur = None
        for i in range(min(nxt, len(t.stops)) - 1, -1, -1):
            cur = t.dep[i] if t.dep[i] is not None else t.arr[i]
            if cur is not None:
                break
        if cur is None and nxt >= 2 and not standing:
            cur = est
        if standing and 2 <= nxt < len(t.stops):    # still at stop nxt - 1
            i = nxt - 1
            t.dep[i], t.pdep[i] = None, max(ts - t.base - t.stops[i][2], -MAX_ABS_DELAY if cur is None else cur)
            cur = t.pdep[i] if cur is None else cur
        if cur is not None and nxt < len(t.stops):
            cur = max(cur, ts - t.base - t.stops[nxt][1])
        for i in range(nxt, len(t.stops)):
            t.predict(i, cur, cur)


REGIONS = {"praha": Praha, "jmk": Jmk}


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
    req = urllib.request.Request(url, headers={"User-Agent": "stihnu-data delay archive", "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=40) as r:
        b = r.read()
    return gzip.decompress(b) if b[:2] == b"\x1f\x8b" else b


# ---------------------------------------------------------------- long-running poller

def poll_forever(region, stop, period):
    """Thread of one region; nothing that goes wrong here may end it or touch the other regions."""
    while not stop.is_set():
        t0 = time.time()
        wait = period
        try:
            r = region.ingest(fetch(FEEDS[region.name]), clock=t0)
            if r:
                print(f"{region.name}: {region.last} {r[0]} running, {r[1]} unknown trips", flush=True)
        except Exception as e:
            print(f"{region.name}: {type(e).__name__}: {e}", flush=True)
            wait = min(period, 20)
        stop.wait(max(1.0, t0 + wait - time.time()))


def loop(outdir, sched_dir, minutes, every=20.0, publish=None):
    end = time.time() + minutes * 60
    stop, killed = threading.Event(), threading.Event()

    def on_signal(*_):
        killed.set()
        stop.set()
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, on_signal)
    state_path = os.path.join(outdir, "state.json")
    states = {}
    if os.path.exists(state_path):
        with open(state_path) as f:
            states = json.load(f)
    regions = []
    for name, cls in REGIONS.items():
        path = os.path.join(sched_dir, f"{name}.pkl.gz")
        try:
            trips = load_sched(path)
        except Exception as e:
            print(f"{name}: no schedule, region skipped: {type(e).__name__}: {e}", flush=True)
            continue
        r = cls(name, trips, outdir, states.setdefault(name, {}), time.time())
        if isinstance(r, Jmk) and os.path.exists(prev_sched(path)):
            try:
                r.versions.append(load_sched(prev_sched(path)))
            except Exception as e:
                print(f"{name}: no previous schedule: {type(e).__name__}: {e}", flush=True)
        regions.append(r)
    if not regions:
        sys.exit("no schedule at all")
    for r in regions:
        threading.Thread(target=poll_forever, args=(r, stop, POLL_S[r.name]), daemon=True).start()

    def checkpoint():
        ok, changed = True, False
        for r in regions:
            try:
                changed |= r.checkpoint()
            except Exception as e:
                print(f"{r.name}: checkpoint failed: {type(e).__name__}: {e}", flush=True)
                ok = False
        if changed:
            write_json(state_path, states, separators=(",", ":"))
            index(outdir, quiet=True)
        return ok, changed

    proc = None         # running publish command; the files must not change under it
    while not stop.is_set():
        due = min(end, time.time() + every * 60)
        while time.time() < due and not stop.is_set():
            stop.wait(min(5.0, max(0.1, due - time.time())))
        if time.time() >= end or stop.is_set():
            break
        if proc and proc.poll() is None:
            print("previous publish still running, checkpoint skipped", flush=True)
            continue
        if proc and proc.returncode:
            print(f"publish failed ({proc.returncode}), trying again", flush=True)
        if checkpoint()[1] and publish:
            proc = subprocess.Popen(publish, shell=True, start_new_session=True)
    stop.set()
    if proc and proc.poll() is None:
        if killed.is_set():     # seconds left: the final publish repeats it
            os.killpg(proc.pid, signal.SIGTERM)
        proc.wait()
    ok, _ = checkpoint()
    if publish and subprocess.run(publish, shell=True, start_new_session=True).returncode:
        ok = False
    if not ok:
        sys.exit("final checkpoint or publish failed")


# ---------------------------------------------------------------- v2 statistics

def observed_hours(rows):
    """Scheduled hours in which at least half of the stops of the seen trips were recorded. The rest of the hour's records
    come from an outage or from trips matched to a wrong schedule, both select unusual delays."""
    n = {}
    for _, _, status, stops, *_ in rows:
        if status == "cancelled":
            continue
        for x in stops.split(";"):
            x = x.split(",")
            c = n.setdefault(int(x[2] or x[1]) // 3600, [0, 0])
            c[0] += 1
            c[1] += bool(x[3] or x[4])
    return {h for h, (total, seen) in n.items() if 2 * seen >= total}


def stats(region, rawdir, out, today=None):
    """Reads one day at a time; memory is bounded by the number of distinct cells."""
    today = today or dt.datetime.now(TZ).date()
    rid, sid = {}, {}       # name -> provisional index
    cells = {}              # (route, station, next, slot) -> [days, last day no., arrival bins, departure bins]
    routes = {}             # (route, day type) -> [days, seen, cancelled]
    days = []
    empty = array.array("I", bytes(4 * (2 + 2 * NBINS2)))
    band = [bisect.bisect_right(BANDS, h % 24) - 1 for h in range(72)]
    edges, find = EDGES2, bisect.bisect_right
    for n in range(STATS_DAYS, 0, -1):
        d = today - dt.timedelta(days=n)
        path = os.path.join(rawdir, raw_name(region, d))
        if not os.path.exists(path):
            continue
        dno, dtype, rdays = len(days) + 1, day_type2(d), {}
        good = observed_hours(read_raw(path))
        for _, route, status, stops, *_ in read_raw(path):
            r = rid.setdefault(route, len(rid))
            items = [x.split(",") for x in stops.split(";")]
            ids = [sid.setdefault(x[0], len(sid)) for x in items]
            ids.append(-1)
            last, seen = len(items) - 1, False
            for i, x in enumerate(items):
                arr, dep = x[3], x[4]
                if not arr and not dep or int(x[2] or x[1]) // 3600 not in good:
                    continue
                seen = True
                if i == 0:
                    arr = ""
                if i == last:
                    dep = ""
                if not arr and not dep:
                    continue
                k = (r, ids[i], ids[i + 1], dtype * 8 + band[int(x[1] if i == last else x[2]) // 3600])
                c = cells.get(k)
                if c is None:
                    c = cells[k] = empty[:]
                if c[1] != dno:
                    c[0] += 1
                    c[1] = dno
                if arr:
                    c[2 + find(edges, int(arr))] += 1
                if dep:
                    c[2 + NBINS2 + find(edges, int(dep))] += 1
            if seen or status == "cancelled":
                rdays.setdefault(r, [0, 0])[status == "cancelled"] += 1
        if rdays:
            days.append(d)
        for r, (seen, cancelled) in rdays.items():
            x = routes.setdefault((r, dtype), [0, 0, 0])
            x[0] += 1
            x[1] += seen
            x[2] += cancelled
    if not days:
        print(f"{region}: no raw data, nothing written")
        return

    names, stations = sorted(rid), sorted(sid)
    ri = {rid[x]: i for i, x in enumerate(names)}
    si = {sid[x]: i for i, x in enumerate(stations)}
    si[-1] = -1
    b = bytearray(MAGIC)
    b.append(2)
    ymd = [d.year * 10000 + d.month * 100 + d.day for d in (days[0], days[-1])]
    for v in (service_midnight(days[0]), int(time.time()), *ymd, len(days), len(edges), *map(zz, edges)):
        _w_varint(b, v)
    for lst in (names, stations):
        _w_varint(b, len(lst))
        for s in lst:
            _w_str(b, s)
    groups = {}
    for k, c in cells.items():
        groups.setdefault((ri[k[0]], si[k[1]], si[k[2]] + 1), []).append((k[3], c))
    _w_varint(b, len(groups))
    for g in sorted(groups):
        for v in (*g, len(groups[g])):
            _w_varint(b, v)
        for slot, c in sorted(groups[g], key=lambda x: x[0]):
            b.append(slot)
            _w_varint(b, c[0])
            for h in (c[2:2 + NBINS2], c[2 + NBINS2:]):
                nz = [(j, v) for j, v in enumerate(h) if v]
                b.append(len(nz))
                for j, v in nz:
                    b.append(j)
                    _w_varint(b, v)
    _w_varint(b, len(routes))
    for (r, dtype), x in sorted((((ri[k[0]], k[1]), v) for k, v in routes.items())):
        _w_varint(b, r)
        b.append(dtype)
        for v in x:
            _w_varint(b, v)
    write_atomic(out, gzip.compress(bytes(b), 9, mtime=0))
    print(f"{region}: {len(days)} days, {len(cells)} cells -> {out} ({os.path.getsize(out)} B)")


def index2(d):
    regions = {}
    for name in sorted(os.listdir(d)):
        if not name.endswith(".dl2"):
            continue
        with open(os.path.join(d, name), "rb") as f:
            data = f.read()
        b = gzip.decompress(data)
        if b[:4] != MAGIC or b[4] != 2:
            raise ValueError(f"{name}: not a v2 statistics file")
        head, i = [], 5
        for _ in range(5):
            v, i = _varint(b, i)
            head.append(v)
        regions[name[:-4]] = {"file": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                              "updated": head[1], "firstDay": head[2], "lastDay": head[3], "calendarDays": head[4]}
    write_json(os.path.join(d, "delays2.json"), {"version": 2, "regions": regions}, indent=1)
    print(json.dumps(regions, indent=1))


# ---------------------------------------------------------------- v1 index and dump

def index(d, quiet=False):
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
        with open(p, "rb") as f:
            data = f.read()
        regions[region] = {
            "file": name,
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "since": meta["since"],
            "updated": meta["updated"],
            "cells": len(cells),
            "observations": sum(sum(h) for h in cells.values()),
        }
    idx = {"version": 1, "edges": EDGES, "regions": regions}
    write_json(os.path.join(d, "delays.json"), idx, indent=1)
    if not quiet:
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
    elif a[:1] == ["loop"] and len(a) >= 6 and len(a) % 2 == 0:
        opt = dict(zip(a[2::2], a[3::2]))
        loop(a[1], opt["--sched-dir"], float(opt["--minutes"]), float(opt.get("--every", 20)), opt.get("--publish"))
    elif a[:1] == ["index"] and len(a) == 2:
        index(a[1])
    elif a[:1] == ["stats"] and len(a) == 4:
        stats(a[1], a[2], a[3])
    elif a[:1] == ["index2"] and len(a) == 2:
        index2(a[1])
    elif a[:1] == ["dump"] and len(a) == 2:
        dump(a[1])
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
