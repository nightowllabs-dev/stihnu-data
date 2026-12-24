#!/usr/bin/env python3
"""Tests of the delay archive on synthetic feeds: python3 tools/delays/test_collect.py"""
import datetime as dt
import gzip
import hashlib
import http.server
import json
import os
import re
import signal
import struct
import sys
import tempfile
import threading
import time
import unittest
import zipfile

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import collect as c  # noqa: E402
import release as rel  # noqa: E402

DAY = dt.date(2026, 11, 3)      # a Tuesday
BASE = c.service_midnight(DAY)
H8 = 8 * 3600


def slurp(path):
    with open(path, "rb") as f:
        return f.read()


# ---- protobuf writer

def vint(v):
    b = bytearray()
    c._w_varint(b, v & (1 << 64) - 1)
    return bytes(b)


def fld(n, v):
    if isinstance(v, int):
        return vint(n << 3) + vint(v)
    if isinstance(v, float):
        return vint(n << 3 | 5) + struct.pack("<f", v)
    v = v.encode() if isinstance(v, str) else v
    return vint(n << 3 | 2) + vint(len(v)) + v


def feed(now, entities):
    return fld(1, fld(1, "2.0") + fld(3, now)) + b"".join(
        fld(2, fld(1, str(i)) + e) for i, e in enumerate(entities))


def trip_update(tid, delays, day=DAY, rel=0):
    """delays: (arrival, departure) per stop, None = event missing."""
    b = fld(1, fld(1, tid) + fld(3, f"{day:%Y%m%d}") + fld(4, rel))
    for i, (a, d) in enumerate(delays):
        b += fld(2, fld(1, i + 1) + (b"" if a is None else fld(2, fld(1, a)))
                 + (b"" if d is None else fld(3, fld(1, d))))
    return fld(3, b)


def vehicle(vid, tid, ts, stop, pos, status=2):
    return fld(4, (fld(1, fld(1, tid)) if tid else b"") + fld(2, fld(1, pos[0]) + fld(2, pos[1]))
               + fld(4, status) + fld(5, ts) + fld(7, stop) + fld(8, fld(1, vid)))


def sched(start, n=4, step=300, dwell=0, first=1, lat=49.0):
    """n stops 0.01 degrees (1113 m) apart."""
    return [(i + 1, (f"U{first + i}", lat + i * 0.01, 16.0), start + i * step, start + i * step + dwell)
            for i in range(n)]


def read_v2(path):
    """Independent reader of the v2 format."""
    b = gzip.open(path).read()
    pos = 5
    assert b[:5] == b"STDL\x02"

    def u8():
        nonlocal pos
        pos += 1
        return b[pos - 1]

    def v():
        r = s = 0
        while True:
            x = u8()
            r |= (x & 127) << s
            s += 7
            if x < 128:
                return r

    def text():
        nonlocal pos
        n = v()
        pos += n
        return b[pos - n:pos].decode()

    def hist():
        return {u8(): v() for _ in range(u8())}
    out = {"head": [v() for _ in range(5)], "edges": [(x >> 1) ^ -(x & 1) for x in (v() for _ in range(v()))]}
    routes, stations = [text() for _ in range(v())], [text() for _ in range(v())]
    cells = out["cells"] = {}
    for _ in range(v()):
        r, s, nxt = v(), v(), v()
        for _ in range(v()):
            slot = u8()
            cells[routes[r], stations[s], stations[nxt - 1] if nxt else None, slot] = (v(), hist(), hist())
    out["routes"] = {(routes[v()], u8()): (v(), v(), v()) for _ in range(v())}
    assert pos == len(b)
    return out


class Base(unittest.TestCase):
    region = "praha"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = tmp.name
        self.state = {}
        self.trips = {"T": ("9", sched(H8)), "N": ("91", sched(23 * 3600 + 3000, step=600))}

    def start(self, at):
        self.r = c.REGIONS[self.region](self.region, self.trips, self.out, self.state, at)
        return self.r

    def restart(self, at):
        self.r.checkpoint()
        return self.start(at)

    def rows(self, day=DAY):
        return {r[0]: r for r in c.read_raw(os.path.join(self.out, "raw", c.raw_name(self.region, day)))}

    def stops(self, tid="T", day=DAY):
        """'arr,dep[,c]' per stop."""
        self.r.checkpoint()
        return [x.split(",", 3)[3] for x in self.rows(day)[tid][3].split(";")]

    def hist(self):
        return c.load_hist(os.path.join(self.out, f"{self.region}.dlgz"))[0]

    def total(self):
        return sum(map(sum, self.hist().values()))


class PrahaTest(Base):
    def poll(self, t, *ents):
        """t in seconds from the service day's midnight."""
        self.r.ingest(feed(BASE + t, ents))

    def test_passages_and_corrections(self):
        self.start(BASE + H8)
        self.poll(H8 + 60, trip_update("T", [(0, 30), (60, 60), (60, 60), (60, 60)]))
        self.assertEqual(self.stops(), ["0,30", ",", ",", ","])
        self.poll(H8 + 400, trip_update("T", [(0, 40), (70, 90), (90, 90), (90, 90)]))
        self.assertEqual(self.stops(), ["0,40", "70,90", ",", ","])
        # Arrived but not departed; then the passage is withdrawn.
        self.poll(H8 + 700, trip_update("T", [(0, 40), (70, 90), (90, 200), (200, 200)]))
        self.assertEqual(self.stops(), ["0,40", "70,90", "90,", ","])
        self.poll(H8 + 720, trip_update("T", [(0, 40), (70, 90), (150, 200), (200, 200)]))
        self.assertEqual(self.stops(), ["0,40", "70,90", ",", ","])

    def test_vanish_carry(self):
        self.start(BASE + H8)
        self.poll(H8 + 600, trip_update("T", [(0, 0), (10, 10), (50, 50), (30, 30)]))
        self.poll(H8 + 750)
        self.assertEqual(self.stops(), ["0,0", "10,10", "50,50,c", ","])     # the last stop is still ahead
        self.poll(H8 + 1500)
        self.assertEqual(self.stops(), ["0,0", "10,10", "50,50,c", ","])

    def test_missing_poll(self):
        self.start(BASE + H8)
        self.poll(H8 + 600, trip_update("T", [(0, 0), (10, 10), (50, 50), (50, 50)]))
        self.poll(H8 + 750)
        self.poll(H8 + 760, trip_update("T", [(0, 0), (10, 10), (170, 170), (170, 170)]))
        self.assertEqual(self.stops(), ["0,0", "10,10", ",", ","])
        self.poll(H8 + 1100, trip_update("T", [(0, 0), (10, 10), (180, 185), (190, 190)]))
        self.assertEqual(self.stops(), ["0,0", "10,10", "180,185", "190,190"])
        self.poll(H8 + 3000)
        self.r.checkpoint()
        self.assertEqual(self.total(), 4)

    def test_untracked_trip(self):
        self.start(BASE + H8)
        self.poll(H8 + 60, trip_update("T", [(0, 0)] * 4))
        self.r.checkpoint()
        self.assertFalse(os.path.exists(self.r.raw_path(DAY)))
        self.poll(H8 + 70, trip_update("T", [(0, 0), (20, 20), (20, 20), (20, 20)]))
        self.assertEqual(self.stops(), ["0,0", ",", ",", ","])

    def test_restart_counts_once(self):
        self.start(BASE + H8)
        self.poll(H8 + 700, trip_update("T", [(0, 0), (10, 10), (50, 50), (-20, -20)]))
        self.r.checkpoint()
        self.assertEqual(self.total(), 0)           # still running
        self.restart(BASE + H8 + 800)
        self.poll(H8 + 900)
        self.assertEqual(self.stops(), ["0,0", "10,10", "50,50", "-20,-20,c"])  # predictions survive a restart
        self.restart(BASE + H8 + 1000)
        self.poll(H8 + 2700)
        self.r.checkpoint()
        self.assertEqual(self.total(), 4)
        for t in (2800, 5000):
            self.restart(BASE + H8 + t)
            self.poll(H8 + t, trip_update("T", [(0, 0), (10, 10), (50, 50), (-10, -10)]))
        self.r.checkpoint()
        self.assertEqual(self.total(), 4)
        self.assertEqual(self.stops()[3], "-10,-10")
        self.assertEqual(self.state["observations"], 4)

    def test_histogram_upload_lost(self):
        """Raw files published, the histogram not: the trip is added again to the old histogram."""
        self.start(BASE + H8)
        self.poll(H8 + 1000, trip_update("T", [(5, 5)] * 4))
        self.r.checkpoint()
        p = os.path.join(self.out, "praha.dlgz")
        old = slurp(p)
        self.poll(H8 + 3000)
        self.r.checkpoint()
        self.assertEqual(self.total(), 4)
        with open(p, "wb") as f:
            f.write(old)
        self.start(BASE + H8 + 3100)
        self.poll(H8 + 3200)
        self.r.checkpoint()
        self.assertEqual(self.total(), 4)

    def test_cancelled(self):
        self.start(BASE + H8)
        self.poll(H8 - 60, trip_update("T", [], rel=3))
        self.poll(H8, trip_update("T", [], rel=3))
        self.r.checkpoint()
        self.assertEqual(self.rows()["T"][2], "cancelled")
        self.restart(BASE + H8)
        self.poll(H8 + 60, trip_update("T", [(0, 5)] * 4))
        self.r.checkpoint()
        self.assertEqual((self.rows()["T"][2], self.stops()[0]), ("ok", "0,5"))
        self.poll(H8 + 700, trip_update("T", [], rel=3))
        self.r.checkpoint()
        self.assertEqual((self.rows()["T"][2], self.stops()), ("cancelled", ["0,5", ",", ",", ","]))

    def test_midnight(self):
        """Stops after midnight belong to the service day the trip started on; rows are closed two days later."""
        self.start(BASE + 86000)
        self.poll(86400 + 60, trip_update("N", [(0, 0), (30, 30), (30, 30), (30, 30)]))
        self.poll(86400 + 1500, trip_update("N", [(0, 0), (30, 30), (45, 45), (60, 60)]))
        self.assertEqual(self.stops("N"), ["0,0", "30,30", "45,45", "60,60"])
        self.assertEqual(self.r.today(), DAY + dt.timedelta(days=1))
        self.restart(BASE + 2 * 86400 + 10)
        self.poll(2 * 86400 + 20)
        self.r.checkpoint()
        self.assertEqual({k[2] for k in self.hist()}, {23, 0})
        self.assertNotIn(DAY, self.r.days)

    def test_night_trip_dated_by_utc(self):
        """A trip at 25:30 is announced with the next day's date, one at 24:30 with its own."""
        self.trips |= {"L": ("92", sched(25 * 3600 + 1800)), "E": ("93", sched(24 * 3600 + 1800))}
        self.start(BASE + 88000)
        late = lambda delays: trip_update("L", delays, day=DAY + dt.timedelta(days=1))
        self.poll(88300, trip_update("E", [(0, 20), (20, 20), (20, 20), (20, 20)]))
        self.poll(91800 + 60, late([(0, 30), (60, 60), (60, 60), (60, 60)]))
        self.assertEqual(self.stops("L"), ["0,30", ",", ",", ","])
        self.assertEqual(self.stops("E")[0], "0,20")
        self.assertFalse(os.path.exists(self.r.raw_path(DAY + dt.timedelta(days=1))))

    def test_static_feed_change(self):
        self.start(BASE + H8)
        self.poll(H8 + 60, trip_update("T", [(0, 5)] * 4))
        self.r.checkpoint()
        self.trips = {"T": ("9", sched(H8 + 60))}   # shifted while running
        self.start(BASE + H8 + 100)
        self.poll(H8 + 120, trip_update("T", [(0, 5)] * 4))
        self.r.checkpoint()
        self.assertEqual(self.stops(), ["0,5", ",", ",", ","])
        self.poll(H8 + 3000)
        self.r.checkpoint()
        self.trips = {"T": ("9", sched(H8 + 3600))}     # another trip under the same id
        self.start(BASE + H8 + 3700)
        self.poll(H8 + 3700, trip_update("T", [(0, 5)] * 4))
        self.r.checkpoint()
        rows = list(c.read_raw(self.r.raw_path(DAY)))
        self.assertEqual([r[0] for r in rows], ["T", "T"])
        self.trips = {}                                  # dropped from the static feed
        self.start(BASE + H8 + 3800)
        self.poll(H8 + 9000)
        self.r.checkpoint()
        self.assertEqual(self.total(), 6)       # three passages each within CARRY_MAX

    def test_bad_feeds(self):
        self.start(BASE + H8)
        good = feed(BASE + H8 + 60, [trip_update("T", [(0, 5)] * 4)])
        for bad in (good[:-3], b"<html>", b""):
            with self.assertRaises(ValueError):
                self.r.ingest(bad)
        with self.assertRaises(ValueError):
            self.r.ingest(good, clock=BASE + H8 + 9000)
        self.r.ingest(feed(BASE + H8 + 60, [fld(3, b"\x0a\xff"), trip_update("T", [(0, 5)] * 4)]))
        self.assertEqual(self.stops()[0], "0,5")

    def test_v1_compatible(self):
        """An old histogram and state.json are taken over; what the old version counted is not added again."""
        cells = {("9", "U1", 8): [0] * c.NBINS}
        cells["9", "U1", 8][4] = 7
        p = os.path.join(self.out, "praha.dlgz")
        c.save_hist(p, cells, {"since": BASE, "updated": BASE + H8 + 100})
        self.state = {"decayDay": DAY.isoformat(), "last": BASE + H8 + 100, "observations": 7, "seen": ["x"]}
        self.start(BASE + H8 + 200)
        self.poll(H8 + 1000, trip_update("T", [(0, 5), (0, None), (0, 130), (0, 7)]))
        self.poll(H8 + 3000)
        self.r.checkpoint()
        got = self.hist()
        self.assertEqual(got["9", "U1", 8][4], 7)
        self.assertEqual(self.total(), 10)
        self.assertEqual(got["9", "U2", 8][c.bin_of(0)], 1)      # no departure: arrival
        self.assertEqual(got["9", "U3", 8][c.bin_of(130)], 1)
        self.assertEqual(self.state["observations"], 10)
        c.index(self.out, quiet=True)
        with open(os.path.join(self.out, "delays.json")) as f:
            idx = json.load(f)
        self.assertEqual((idx["version"], idx["edges"]), (1, c.EDGES))
        self.assertEqual(idx["regions"]["praha"]["observations"], 10)
        self.assertEqual(idx["regions"]["praha"]["since"], BASE)
        os.remove(p)
        with self.assertRaises(SystemExit):
            self.start(BASE + H8 + 3000)

    def test_deterministic(self):
        def run():
            self.start(BASE + H8)
            self.poll(H8 + 1000, trip_update("T", [(5, 5)] * 4), trip_update("N", [(5, 5)] * 4))
            self.r.checkpoint()
            p = self.r.raw_path(DAY)
            data = slurp(p)
            os.remove(p)
            os.remove(self.r.hist_path)
            return data
        a = run()
        self.state = {}
        self.assertEqual(a, run())


class JmkTest(Base):
    region = "jmk"

    def setUp(self):
        super().setUp()
        self.trips["T2"] = ("9", sched(H8))                            # coupled vehicle
        self.trips["B"] = ("9", [(i, s[1], s[2] + 1500, s[3] + 1500)   # way back
                                 for i, s in enumerate(reversed(sched(H8, step=-300)), 1)])

    def poll(self, t, *vehicles):
        self.r.ingest(feed(BASE + t, [vehicle(v, tid, BASE + ts, stop, (49.0 + p * 0.01, 16.0), *st)
                                      for v, tid, ts, stop, p, *st in vehicles]))

    def test_passages(self):
        self.start(BASE + H8)
        self.poll(H8, ("v", "T", H8, "U2Z1", 0.0))                      # waiting at the origin
        self.poll(H8 + 60, ("v", "T", H8 + 60, "U2Z1", 0.0))
        self.assertEqual(self.r.days[DAY].live["T"].dep[0], None)
        self.poll(H8 + 120, ("v", "T", H8 + 120, "U2Z1", 0.2))
        # 0.2 of 1113 m at 8 m/s = 28 s: left at +92
        self.assertEqual(self.stops()[0], ",92")
        self.poll(H8 + 300, ("v", "T", H8 + 300, "U2Z1", 0.9))
        self.poll(H8 + 360, ("v", "T", H8 + 360, "U3Z1", 1.1))          # passed halfway in between
        self.assertEqual(self.stops()[1], "30,30")
        self.poll(H8 + 660, ("v", "T", H8 + 660, "U3Z1", 1.95))
        self.poll(H8 + 720, ("v", "T", H8 + 720, "U4Z1", 2.0))          # standing: arrived, not departed
        self.assertEqual(self.stops()[2], "67,")
        self.poll(H8 + 780, ("v", "T", H8 + 780, "U4Z1", 2.0))
        self.poll(H8 + 840, ("v", "T", H8 + 840, "U4Z1", 2.3))
        self.assertEqual(self.stops()[2], "67,198")

    def test_first_fix_and_carry(self):
        self.start(BASE + H8)
        self.poll(H8 + 510, ("v", "T", H8 + 510, "U3Z1", 1.5))          # should be there at +450
        self.assertEqual(self.stops(), [",", "60,60", ",", ","])
        self.poll(H8 + 650)
        self.assertEqual(self.stops(), [",", "60,60", ",", ","])        # +600 + 60 is still ahead
        self.start(BASE + H8 + 700)
        self.poll(H8 + 700, ("v", "T", H8 + 640, "U3Z1", 1.9))
        self.poll(H8 + 960)
        self.assertEqual(self.stops(), [",", "60,60", "60,60,c", "60,60,c"])

    def test_stale_position(self):
        self.start(BASE + H8)
        self.poll(H8 + 510, ("v", "T", H8 + 510 - c.MAX_VP_AGE - 1, "U3Z1", 1.5))
        self.r.checkpoint()
        self.assertEqual(self.r.days, {})

    def test_switch_at_terminal(self):
        self.start(BASE + H8)
        self.poll(H8 + 800, ("v", "T", H8 + 800, "U4Z1", 2.8))
        self.poll(H8 + 860, ("v", "B", H8 + 860, "U3Z1", 3.0))          # 223 m at 8 m/s = 28 s
        self.assertEqual(self.stops()[3], "-72,-72")
        self.assertEqual(self.stops("B"), [","] * 4)                    # layover is not a departure

    def test_coupled_and_renumbered(self):
        self.start(BASE + H8)
        self.poll(H8 + 510, ("v", "T", H8 + 510, "U3Z1", 1.5), ("w", "T2", H8 + 500, "U3Z1", 1.5))
        self.assertEqual(self.stops()[1], "60,60")
        self.assertEqual(list(self.rows()), ["T"])
        self.r.checkpoint()
        self.trips = {"777": self.trips["T"]}
        self.start(BASE + H8 + 560)
        self.poll(H8 + 570, ("v", "777", H8 + 570, "U3Z1", 1.6))
        self.assertEqual(list(self.rows()), ["T"])

    def test_schedule_version(self):
        """The live feed keeps the numbering of the previous static feed for hours."""
        old = {f"{i}": (f"{i}", sched(H8, first=10 * i)) for i in range(12)}
        new = {f"{i}": old[f"{(i + 1) % 12}"] for i in range(12)}
        def vehicles(t, trips):
            return [(f"v{i}", f"{i}", t, trips[f"{i}"][1][2][1][0] + "Z1", 1.5) for i in range(12)]
        self.trips = new
        self.start(BASE + H8)
        self.poll(H8 + 510, *vehicles(H8 + 510, old))
        self.r.checkpoint()
        self.assertEqual((self.r.days, self.r.fits), ({}, False))   # rather nothing than wrong trips
        self.r.versions.append(old)
        self.poll(H8 + 520, *vehicles(H8 + 520, old))
        self.r.checkpoint()
        self.assertIs(self.r.trips, old)
        self.assertEqual({r[1] for r in self.rows().values()}, set(old))
        self.poll(H8 + 530, *vehicles(H8 + 530, new))
        self.assertIs(self.r.trips, new)

    def test_wrong_login(self):
        self.start(BASE + H8)
        self.poll(H8 - 1000, ("v", "T", H8 - 1000, "U3Z1", 1.5))
        self.r.checkpoint()
        self.assertEqual(self.r.days, {})


class LoopTest(Base):
    def test_loop(self):
        """One region is down, the other goes on; SIGTERM leads to a checkpoint and a final publish."""
        now = int(time.time())
        day = dt.datetime.fromtimestamp(now, c.TZ).date()
        s = [(i, stop, a - c.service_midnight(day), d - c.service_midnight(day))
             for i, stop, a, d in sched(now - 450)]
        for r in c.REGIONS:
            with gzip.open(os.path.join(self.out, f"{r}.pkl.gz"), "wb") as f:
                c.pickle.dump({"trips": {"T": ("9", s)}}, f)
        polls = []

        def fetch(url):
            if url == c.FEEDS["praha"]:
                raise OSError("down")
            polls.append(1)
            if len(polls) == 3:
                os.kill(os.getpid(), signal.SIGTERM)
            if len(polls) == 2:
                return b"<html>"
            return feed(int(time.time()), [vehicle("v", "T", now, "U3Z1", (49.015, 16.0))])
        saved = c.fetch, c.POLL_S, [(x, signal.getsignal(x)) for x in (signal.SIGTERM, signal.SIGINT)]
        c.fetch, c.POLL_S = fetch, {"praha": 1, "jmk": 1}
        try:
            c.loop(self.out, self.out, 1, publish=f"ls {self.out}/raw > {self.out}/published")
        finally:
            c.fetch, c.POLL_S = saved[:2]
            for x, h in saved[2]:
                signal.signal(x, h)
        self.region = "jmk"
        self.assertEqual(self.rows(day)["T"][3].split(";")[1].split(",", 3)[3], "0,0")
        self.assertIn(b"jmk-", slurp(os.path.join(self.out, "published")))
        self.assertIn("jmk", json.loads(slurp(os.path.join(self.out, "delays.json")))["regions"])


class StatsTest(Base):
    def write(self, day, trips):
        """trips: (tid, route, cancelled, sched, [(arr, dep)])"""
        d = c.Day(day, False)
        for tid, route, cancelled, s, delays in trips:
            t = d.find(tid, route, s)
            t.cancelled = cancelled
            for i, (a, b) in enumerate(delays):
                t.arr[i], t.dep[i] = a, b
        os.makedirs(os.path.join(self.out, "raw"), exist_ok=True)
        d.save(os.path.join(self.out, "raw", c.raw_name("praha", day)))

    def test_outage_is_left_out(self):
        s, late = sched(H8, n=3), sched(H8 + 7200, n=3)
        self.write(DAY, [("A", "9", False, s, [(1, 1)] * 3), ("B", "9", False, late, [(None, None), (None, 3000), (None, None)])])
        out = os.path.join(self.out, "praha.dl2")
        c.stats("praha", os.path.join(self.out, "raw"), out, DAY + dt.timedelta(days=1))
        v = read_v2(out)
        self.assertEqual(sum(sum(a.values()) + sum(d.values()) for _, a, d in v["cells"].values()), 4)
        self.assertEqual(list(v["routes"].values()), [(1, 1, 0)])

    def test_day_types(self):
        for d, v1, v2 in (("2026-12-22", 0, 0), ("2026-12-23", 0, 3), ("2026-12-24", 2, 2), ("2026-12-26", 2, 2),
                          ("2026-12-31", 0, 3), ("2027-01-01", 2, 2), ("2027-01-02", 1, 1), ("2027-01-04", 0, 0),
                          ("2026-07-01", 0, 3), ("2026-07-04", 1, 1), ("2026-07-06", 2, 2), ("2026-08-31", 0, 3),
                          ("2026-09-01", 0, 0), ("2026-04-06", 2, 2)):
            d = dt.date.fromisoformat(d)
            self.assertEqual((c.day_type(d), c.day_type2(d)), (v1, v2), d)

    def test_roundtrip(self):
        s = sched(H8 + 3300, n=3)       # 8:55, 9:00, 9:05
        ok = [(1, 10), (20, 130), (160, 170)]
        late = sched(24 * 3600 + 600, n=2, first=7)
        self.write(DAY, [("T", "9", False, s, ok), ("U", "9", False, s, ok), ("X", "9", True, s, []),
                         ("E", "9", False, s, []), ("N", "91", False, late, [(None, -500), (None, None)])])
        self.write(DAY + dt.timedelta(days=1), [("T", "9", False, s, [(None, None), (5, None)])])
        self.write(dt.date(2026, 12, 23), [("T", "9", False, s, ok)])
        self.write(dt.date(2026, 12, 29), [("T", "9", False, s, ok)])      # today: not complete yet
        out = os.path.join(self.out, "praha.dl2")
        c.stats("praha", os.path.join(self.out, "raw"), out, today=dt.date(2026, 12, 29))
        v = read_v2(out)
        self.assertEqual(v["head"][0], BASE)
        self.assertEqual(v["head"][2:], [20261103, 20261223, 3])
        self.assertEqual(v["edges"], c.EDGES2)
        self.assertEqual(v["cells"], {
            ("9", "U1", "U2", 2): (1, {}, {4: 2}),
            ("9", "U2", "U3", 3): (2, {4: 3}, {8: 2}),
            ("9", "U3", None, 3): (1, {9: 2}, {}),
            ("91", "U7", "U8", 0): (1, {}, {0: 1}),
            ("9", "U1", "U2", 26): (1, {}, {4: 1}),
            ("9", "U2", "U3", 27): (1, {4: 1}, {8: 1}),
            ("9", "U3", None, 27): (1, {9: 1}, {}),
        })
        self.assertEqual(v["routes"], {("9", 0): (2, 3, 1), ("9", 3): (1, 1, 0), ("91", 0): (1, 1, 0)})
        c.index2(self.out)
        with open(os.path.join(self.out, "delays2.json")) as f:
            r = json.load(f)["regions"]["praha"]
        data = slurp(out)
        self.assertEqual(r, {"file": "praha.dl2", "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                             "updated": v["head"][1], "firstDay": 20261103, "lastDay": 20261223, "calendarDays": 3})

    def test_sched(self):
        z, out = os.path.join(self.out, "g.zip"), os.path.join(self.out, "s.gz")
        with zipfile.ZipFile(z, "w") as f:
            f.writestr("stops.txt", "stop_id,stop_lat,stop_lon\nU01Z1P,49.1,16.1\nU2Z1,49.2,16.2\n")
            f.writestr("routes.txt", "route_id,route_short_name\nR,9\n")
            f.writestr("trips.txt", "route_id,trip_id\nR,T\n")
            f.writestr("stop_times.txt", "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n"
                                         "T,25:00:00,25:01:00,U2Z1,2\nT,,24:00:00,U01Z1P,1\n")
        c.build_sched("praha", z, out)
        self.assertEqual(c.pickle.load(gzip.open(out))["trips"], {
            "T": ("9", [(1, ("U1", 49.1, 16.1), 86400, 86400), (2, ("U2", 49.2, 16.2), 90000, 90060)])})
        out = os.path.join(self.out, "jmk.pkl.gz")
        prev = c.prev_sched(out)
        c.build_sched("jmk", z, out)
        c.build_sched("jmk", z, out)
        self.assertFalse(os.path.exists(prev))              # nothing changed
        with gzip.open(out, "wb") as f:
            c.pickle.dump({"trips": {"old": 1}}, f)
        c.build_sched("jmk", z, out)
        self.assertEqual((c.load_sched(prev), list(c.load_sched(out))), ({"old": 1}, ["T"]))


class FakeGitHub(http.server.BaseHTTPRequestHandler):
    """Just enough of the releases API; `fail` = regexes of "METHOD path" answered with 500."""
    releases, blobs, fail, log = {}, {}, [], []

    def handle_any(self):
        cls = FakeGitHub
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n)
        call = f"{self.command} {self.path}"
        cls.log.append(call)
        path = self.path.split("?")[0].removeprefix("/repos/o/r")
        q = dict(x.split("=") for x in self.path.partition("?")[2].split("&") if x)
        code, out = 404, {}
        if any(re.search(f, call) for f in cls.fail):
            code = 500
        elif path == "":
            code = 200
        elif path.startswith("/releases/tags/"):
            r = cls.releases.get(path.split("/")[-1])
            code, out = (200, r) if r else (404, {})
        elif path == "/releases" and self.command == "POST":
            tag = json.loads(body)["tag_name"]
            out = cls.releases[tag] = {"id": tag, "upload_url": f"{self.server.url}/up/{tag}{{?name,label}}"}
            code = 201
        elif path.startswith("/up/"):
            i = str(len(cls.log))
            cls.blobs[i] = {"id": i, "name": q["name"], "size": n, "state": "uploaded", "rel": path[4:],
                            "digest": "sha256:" + hashlib.sha256(body).hexdigest(), "data": body}
            code, out = 201, self.public(cls.blobs[i])
        elif path.endswith("/assets"):
            code, out = 200, [self.public(b) for b in cls.blobs.values() if b["rel"] == path.split("/")[2]]
        elif path.startswith("/releases/assets/"):
            b = cls.blobs.get(path.split("/")[-1])
            if b:
                code = 200
                if self.command == "DELETE":
                    code = 204
                    del cls.blobs[b["id"]]
                elif self.command == "PATCH":
                    b["name"] = json.loads(body)["name"]
                else:
                    out = b["data"]
        data = b"" if code == 204 else out if isinstance(out, bytes) else json.dumps(out).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PATCH = do_DELETE = handle_any

    def public(self, b):
        return {k: v for k, v in b.items() if k != "data"} | {
            "url": f"{self.server.url}/repos/o/r/releases/assets/{b['id']}"}

    def log_message(self, *a):
        pass


class ReleaseTest(unittest.TestCase):
    RAW = "praha-20261103.csv.gz"

    def setUp(self):
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeGitHub)
        srv.url = f"http://127.0.0.1:{srv.server_port}"
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        FakeGitHub.releases, FakeGitHub.blobs, FakeGitHub.fail, FakeGitHub.log = {}, {}, [], []
        env = {"GH_TOKEN": "t", "GITHUB_REPOSITORY": "o/r", "GITHUB_API_URL": srv.url, "no_proxy": "127.0.0.1"}
        old = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        self.addCleanup(lambda: [os.environ.pop(k) if v is None else os.environ.update({k: v})
                                 for k, v in old.items()])
        self.addCleanup(setattr, rel.time, "sleep", rel.time.sleep)
        rel.time.sleep = lambda s: None

    def put(self, name, data):
        p = os.path.join(self.dir, name)
        with open(p, "wb") as f:
            f.write(data)
        rel.main(["put", p])

    def get(self, name):
        with tempfile.TemporaryDirectory() as d:
            rel.main(["get", d, name])
            p = os.path.join(d, name)
            return slurp(p) if os.path.exists(p) else None

    def test_cycle(self):
        self.assertIsNone(self.get(self.RAW))
        self.put(self.RAW, b"one")
        self.assertEqual(list(FakeGitHub.releases), ["delays-raw-2026-11"])
        self.put(self.RAW, b"two")
        self.assertEqual(self.get(self.RAW), b"two")
        n = len(FakeGitHub.log)
        self.put(self.RAW, b"two")
        self.assertFalse([x for x in FakeGitHub.log[n:] if not x.startswith("GET")])
        self.assertEqual([b["name"] for b in FakeGitHub.blobs.values()], [self.RAW])

    def test_failures_are_not_missing(self):
        self.put("praha.dlgz", b"history")
        for f in ("GET .*/tags/", "GET .*/assets[?]", "GET .*/assets/"):
            FakeGitHub.fail = [f]
            with self.assertRaises(OSError):
                self.get("praha.dlgz")
        FakeGitHub.fail = []
        next(iter(FakeGitHub.blobs.values()))["data"] = b"hist"
        with self.assertRaises(ValueError):
            self.get("praha.dlgz")

    def test_interrupted_put(self):
        self.put("praha.dlgz", b"old")
        for f, want in (("POST /up", b"old"), ("DELETE", b"old"), ("PATCH", b"new")):
            FakeGitHub.fail = [f]
            with self.assertRaises(OSError):
                self.put("praha.dlgz", b"new")
            FakeGitHub.fail = []
            self.assertEqual(self.get("praha.dlgz"), want, f)
        self.put("praha.dlgz", b"newer")
        self.assertEqual(self.get("praha.dlgz"), b"newer")
        self.assertEqual(len(FakeGitHub.blobs), 1)


if __name__ == "__main__":
    unittest.main()
