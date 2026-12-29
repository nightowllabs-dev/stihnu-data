#!/usr/bin/env python3
"""
CIS JŘ bus/MHD timetables (JDF 1.10 / 1.11 batches, one zip per line) → GTFS.

Stops are national: identified by the JDF name tuple (obec, část, bližší místo, blízká obec, stát),
which CIS keeps unique nationwide; the "blízká obec" field (usually a district code) separates
e.g. Říčany [PY] from Říčany [BO]. Coordinates come from --coords (CSV written by match_stops.py:
stop_key,lat,lon). Stops without coordinates are dropped from trips and listed in _missing_stops.csv;
_stops_all.csv lists every stop key with its call count (input for the matcher).
"""
import argparse, collections, csv, datetime as dt, hashlib, io, os, re, sys, zipfile

MODE = {"A": 3, "E": 0, "L": 6, "M": 1, "P": 4, "T": 11, "": 3}
DAY_CODES = {"1", "2", "3", "4", "5", "6", "7", "X", "+"}


def easter(y):
    a, b, c = y % 19, y // 100, y % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = (h + l - 7 * m + 114) % 31 + 1
    return dt.date(y, month, day)


_hol = {}
def is_holiday(d):
    if d.year not in _hol:
        y = d.year
        e = easter(y)
        _hol[y] = {dt.date(y, m, dd) for m, dd in [(1, 1), (5, 1), (5, 8), (7, 5), (7, 6), (9, 28), (10, 28), (11, 17), (12, 24), (12, 25), (12, 26)]} | {e - dt.timedelta(days=2), e + dt.timedelta(days=1)}
    return d in _hol[d.year]


def pdate(s):
    s = s.strip()
    return dt.date(int(s[4:8]), int(s[2:4]), int(s[0:2])) if len(s) == 8 else None


def read(z, names, fn):
    n = names.get(fn)
    if not n:
        return []
    raw = z.read(n)
    try:
        t = raw.decode("cp1250")
    except UnicodeDecodeError:
        t = raw.decode("utf-8", "replace")
    out = []
    for line in t.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.endswith(";"):
            line = line[:-1]
        out.append(next(csv.reader([line])))
    return out


def stop_key(r):
    return "|".join(x.strip() for x in r[1:6])


def stop_name(key):
    obec, cast, misto, _, _ = key.split("|")
    return ", ".join(x for x in (obec, cast, misto) if x)


def bare(key):
    """MHD-style stop of an older batch: a name alone, no town, no district. "Chebská" is then one stop in every town."""
    _, cast, misto, okres, _ = key.split("|")
    return not (cast or misto or okres)


def place_bare_stops(trips):
    """Gives [bare] stops the district of their line, as newer batches do, so that towns don't share a stop.

    The district comes from the same line's other stops, else from lines licensed by the same office (first three
    digits of the number). When neither knows it, the office itself keeps the stops apart. O(calls)."""
    by_line = collections.defaultdict(collections.Counter)
    by_office = collections.defaultdict(collections.Counter)
    for t in trips:
        num = t["line"]["num"]
        for k, *_ in t["seq"]:
            okres = k.split("|")[3]
            if okres:
                by_line[num][okres] += 1
                by_office[num[:3]][okres] += 1
    moved = {}
    for t in trips:
        num = t["line"]["num"]
        if not any(bare(s[0]) for s in t["seq"]):
            continue
        known = by_line.get(num) or by_office.get(num[:3])
        okres = known.most_common(1)[0][0] if known else ""
        for i, s in enumerate(t["seq"]):
            if bare(s[0]):
                name = s[0].split("|")[0]
                key = f"{name}|||{okres}|CZ" if okres else f"{name}||||CZ:{num[:3]}"
                moved.setdefault(s[0], set()).add(key)
                if s[0] in stats_hints:
                    stats_hints[key].update(stats_hints[s[0]])
                t["seq"][i] = (key,) + tuple(s[1:])
    return moved


def is_border_check(key, num):
    """"Mikulov, CLO" of an international coach is the customs check: nobody gets on or off there, though CIS has no
    mark for it. City and regional buses do stop at borders."""
    return num.startswith("000") and re.search(r"\bCLO\b", stop_name(key)) is not None


def stop_id(key):
    return "J" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]


def service_days(fixed, codes, start, end):
    """fixed: set of Pevnykod symbols of the trip; codes: [(type, from, to)] časové kódy."""
    day_syms = fixed & DAY_CODES
    def base_ok(d):
        if not day_syms:
            return True
        wd = d.isoweekday()
        hol = is_holiday(d)
        if str(wd) in day_syms and not (hol and wd <= 5 and "X" in day_syms and len(day_syms) == 1):
            return True
        if "X" in day_syms and wd <= 5 and not hol:
            return True
        if "+" in day_syms and (wd == 7 or hol):
            return True
        return False
    only_ranges = [(a, b or a) for t, a, b in codes if t in ("1", "3") and a]
    also = [(a, b or a) for t, a, b in codes if t == "2" and a]
    never = [(a, b or a) for t, a, b in codes if t == "4" and a]
    odd = any(t == "5" for t, *_ in codes); even = any(t == "6" for t, *_ in codes)
    days = set()
    d = start
    while d <= end:
        inr = lambda rs: any(a <= d <= b for a, b in rs)
        ok = base_ok(d)
        if only_ranges:
            # "1 – jede" restricts to the ranges (with fixed codes); "3 – jede jen" lists exact days
            ok = any(a <= d <= b and (t == "3" or base_ok(d)) for (t, a, b) in [(t, a, b or a) for t, a, b in codes if t in ("1", "3") and a])
        if odd or even:
            wk = d.isocalendar()[1]
            ok = ok and ((odd and wk % 2 == 1) or (even and wk % 2 == 0))
        if inr(also):
            ok = True
        if inr(never):
            ok = False
        if ok:
            days.add(d)
        d += dt.timedelta(days=1)
    return days


stats_hints = collections.defaultdict(collections.Counter)


def parse_batch(path, win_start, win_end, stats):
    z = zipfile.ZipFile(path)
    names = {n.lower().split("/")[-1]: n for n in z.namelist()}
    ver = read(z, names, "verzejdf.txt")
    v = ver[0][0].rstrip(";") if ver else ""
    if v not in ("1.10", "1.11"):
        stats["skipped_version_" + v] += 1
        return []
    v11 = v == "1.11"
    stops = {r[0]: stop_key(r) for r in read(z, names, "zastavky.txt")}
    pk = {r[0]: r[1] for r in read(z, names, "pevnykod.txt")}
    agencies = {r[0]: r[2] for r in read(z, names, "dopravci.txt")}
    lines = {}
    for r in read(z, names, "linky.txt"):
        od, do = pdate(r[-4]), pdate(r[-3])
        lines[(r[0], r[-1])] = dict(num=r[0], name=r[1], ic=r[2], typ=r[3], mode=r[4], od=od, do=do, rozl=r[-1])
    codes = collections.defaultdict(list)
    for r in read(z, names, "caskody.txt"):
        if len(r) < 7:
            continue
        rozl = r[8] if len(r) > 8 else "1"
        codes[(r[0], rozl, r[1])].append((r[4], pdate(r[5]), pdate(r[6])))
    calls = collections.defaultdict(list)
    km_i = 9 if v11 else 8
    for r in read(z, names, "zasspoje.txt"):
        rozl = r[-1] if v11 or len(r) > 11 else "1"
        arr, dep = r[km_i + 1].strip(), r[km_i + 2].strip()
        calls[(r[0], rozl, r[1])].append((int(r[2]), r[3], arr, dep, r[5].strip()))
    # town hint for MHD-style stops (name stored in "obec", no část/místo): the batch's real towns / line name
    towns = collections.Counter(v.split("|")[0] for v in stops.values() if v.split("|")[1] or v.split("|")[2])
    lname = next(iter(lines.values()), {}).get("name", "")
    hint = towns.most_common(1)[0][0] if towns else ""
    for v in stops.values():
        p = v.split("|")
        if not p[1] and not p[2] and hint:
            stats_hints[v][hint] += 1
    trips = []
    for r in read(z, names, "spoje.txt"):
        rozl = r[-1] if len(r) >= 14 else "1"
        key = (r[0], rozl, r[1])
        line = lines.get((r[0], rozl)) or next(iter(lines.values()), None)
        if line is None or not line["od"]:
            continue
        start = max(win_start, line["od"]); end = min(win_end, line["do"] or win_end)
        if start > end:
            stats["line_outside_window"] += 1
            continue
        fixed = {pk.get(x, "") for x in r[2:12] if x}
        days = service_days(fixed, codes.get(key, []), start, end)
        if not days:
            continue
        cs = sorted(calls.get(key, []), key=lambda c: c[0], reverse=int(r[1]) % 2 == 0)
        seq = []
        prev = -1; offset = 0
        for tarif, zst, arr, dep, plat in cs:
            if arr in ("<", "|") or dep in ("<", "|"):
                continue
            if not arr and not dep:
                continue
            def t(s):
                return int(s[:2]) * 3600 + int(s[2:4]) * 60 if s and s[:4].isdigit() else None
            a, d = t(arr), t(dep)
            a = a if a is not None else d
            d = d if d is not None else a
            a += offset; d += offset
            if a < prev:
                offset += 86400; a += 86400; d += 86400
            if d < a:
                d += 86400; offset += 86400
            prev = d
            if zst not in stops:
                continue
            seq.append((stops[zst], a, d, plat))
        if len(seq) < 2:
            continue
        trips.append(dict(line=line, trip=r[1], agency=line["ic"], agency_name=agencies.get(line["ic"], line["ic"]),
                          days=frozenset(days), seq=seq, batch=os.path.basename(path)))
    return trips


def load_coords(path):
    out = {}
    if path:
        with open(path, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                out[r["stop_key"]] = (float(r["lat"]), float(r["lon"]), r.get("approx") == "1")
    return out


def fill_missing(trips, coords):
    """Unplaced stops (no OSM match) get an estimated position (approx=True) so no stop is left out:
    1. between two placed stops of a trip: linear in scheduled time;
    2. at a trip end: continue from the last placed stop in the trip's direction, ~400 m per minute (max 15 km);
    3. otherwise: centroid of placed stops of the same obec, then of the district."""
    import math, statistics
    og = collections.defaultdict(list)
    for k, c in coords.items():
        p = k.split("|")
        if len(p) >= 5 and not c[2] and (p[1] or p[2]):
            og[(p[0], p[3])].append(c)
    ocent = {}
    for g, v in og.items():
        if len(v) >= 2:
            c = (statistics.median(x[0] for x in v), statistics.median(x[1] for x in v))
            sp = statistics.median(math.hypot((x[0] - c[0]) * 111.2, (x[1] - c[1]) * 71.7) for x in v)
            ocent[g] = (c, max(3.0, 3 * sp))
    import re as _re
    byname = {}
    for (o, d), v in sorted(ocent.items(), key=lambda x: -len(og[x[0]])):
        byname.setdefault(_re.sub(r"\s*\[.*?\]", "", o), v)      # biggest town of that name
    def town_centre(p):
        return ocent.get((p[0], p[3])) or (byname.get(_re.sub(r"\s*\[.*?\]", "", p[0])) if not p[3] or p[0].endswith("]") else None)
    for k, c in list(coords.items()):          # matcher interpolations that left their town
        p = k.split("|")
        oc = town_centre(p) if c[2] and len(p) >= 5 else None
        if oc and math.hypot((c[0] - oc[0][0]) * 111.2, (c[1] - oc[0][1]) * 71.7) > oc[1]:
            coords[k] = (oc[0][0], oc[0][1], True)
    for _ in range(3):
        est = collections.defaultdict(list)
        for t in trips:
            seq = t["seq"]
            placed = [i for i, s in enumerate(seq) if s[0] in coords]
            if not placed:
                continue
            for i, s in enumerate(seq):
                if s[0] in coords:
                    continue
                prev = max((j for j in placed if j < i), default=None)
                nxt = min((j for j in placed if j > i), default=None)
                if prev is not None and nxt is not None:
                    a_, b_ = coords[seq[prev][0]], coords[seq[nxt][0]]
                    span = max(1, seq[nxt][1] - seq[prev][2])
                    f = min(1.0, max(0.0, (s[1] - seq[prev][2]) / span)) if span > 1 else (i - prev) / (nxt - prev)
                    est[s[0]].append((a_[0] + (b_[0] - a_[0]) * f, a_[1] + (b_[1] - a_[1]) * f, 0))
                else:
                    end = prev if prev is not None else nxt
                    other = [j for j in placed if j != end]
                    e = coords[seq[end][0]]
                    if other:
                        o = coords[seq[other[-1] if prev is not None else other[0]][0]]
                        dy, dx = e[0] - o[0], (e[1] - o[1]) * 0.64
                    else:
                        dy, dx = 0.7, 0.7
                    norm = math.hypot(dy, dx) or 1.0
                    minutes = abs(s[1] - seq[end][1]) / 60
                    km = min(15.0, max(0.5, 0.4 * minutes))
                    est[s[0]].append((e[0] + dy / norm * km / 111.2, e[1] + dx / norm / 0.64 * km / 111.2, 1))
        if not est:
            break
        for k, v in est.items():
            inner = [x for x in v if x[2] == 0] or v      # prefer interpolation over extrapolation
            e = (statistics.median(x[0] for x in inner), statistics.median(x[1] for x in inner))
            p = k.split("|")
            oc = town_centre(p) if len(p) >= 5 else None
            if oc and math.hypot((e[0] - oc[0][0]) * 111.2, (e[1] - oc[0][1]) * 71.7) > oc[1]:
                e = oc[0]                                 # the timetable guess left the town: use the town centre
            coords[k] = (e[0], e[1], True)
    # never on a trip with any placed stop: obec / district centroid
    allkeys = {s[0] for t in trips for s in t["seq"]}
    groups = collections.defaultdict(list)
    for k, c in coords.items():
        p = k.split("|")
        if len(p) >= 5:
            groups[("o", p[0], p[3])].append(c); groups[("d", p[3])].append(c)
    for k in allkeys - coords.keys():
        p = k.split("|")
        g = groups.get(("o", p[0], p[3])) or groups.get(("d", p[3]))
        if g:
            coords[k] = (statistics.median(x[0] for x in g), statistics.median(x[1] for x in g), True)


def town_names(coords):
    """MHD-style keys (stop name in the obec field) → nearest real town (from placed 'Obec|…|místo' keys within 4 km)."""
    import math
    grid = collections.defaultdict(list)
    for k, (lat, lon, ap) in coords.items():
        o, c, m = k.split("|")[:3]
        if (c or m) and not ap:
            grid[(int(lat * 50), int(lon * 33))].append((lat, lon, o))
    out = {}
    for k, (lat, lon, _) in coords.items():
        o, c, m = k.split("|")[:3]
        if c or m:
            continue
        best = None
        gy, gx = int(lat * 50), int(lon * 33)
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                for y, x, town in grid.get((gy + dy, gx + dx), ()):
                    d = math.hypot((y - lat) * 111, (x - lon) * 72)
                    if d < 4 and (best is None or d < best[0]):
                        best = (d, town)
        if best and best[1] != o and not o.startswith(best[1]):
            out[k] = best[1]
    return out


# ODIS (Moravian-Silesian region): on the bus and at stops it is the last three digits (882677 and 884677 are both "677").
ODIS_PREFIXES = {"871", "872", "873", "874", "882", "883", "884", "902", "903", "904", "905", "912"}
CARRIER_BRANDS = {"STUDENT AGENCY": "RegioJet", "RegioJet": "RegioJet", "FlixBus": "FlixBus", "Leo Express": "Leo Express"}


def carrier_brand(name):
    """Short name of a carrier without its legal form, None when too long for a line badge."""
    for prefix, brand in CARRIER_BRANDS.items():
        if name.lower().startswith(prefix.lower()):
            return brand
    short = re.sub(r",?\s*(spol\.?\s*)?(s\.?\s*r\.?\s*o\.?|a\.\s*s\.|k\.\s*s\.)\s*$", "", name).strip(" ,.")
    return short if 0 < len(short) <= 12 else None


def line_label(num, typ, carrier):
    """What passengers know a line by; CIS numbers have 6 digits."""
    if len(num) != 6 or not num.isdigit():
        return num
    if num.startswith("000"):       # international coaches: nobody uses the number, they run under the carrier's name
        return carrier_brand(carrier) or "Bus"
    if num.startswith("103"):       # sightseeing buses in Praha: "907" would look like the night line
        return num
    if typ == "A" or num[:3] in ODIS_PREFIXES:
        return str(int(num[3:]))    # city MHD is known by its local number (895010 → "10" in Olomouc)
    return num


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("jdf", help="JDF.zip from CIS (zip of per-line zips) or a directory of them")
    ap.add_argument("out")
    ap.add_argument("--coords")
    ap.add_argument("--start", help="first service day (default today)")
    ap.add_argument("--days", type=int, default=60)
    a = ap.parse_args()
    log = lambda s: print(s, file=sys.stderr)
    start = dt.date.fromisoformat(a.start) if a.start else dt.date.today()
    end = start + dt.timedelta(days=a.days - 1)
    stats = collections.Counter()
    batches = []
    tmp = None
    if os.path.isdir(a.jdf):
        batches = [os.path.join(a.jdf, f) for f in sorted(os.listdir(a.jdf)) if f.lower().endswith(".zip")]
    else:
        import tempfile
        tmp = tempfile.mkdtemp()
        with zipfile.ZipFile(a.jdf) as outer:
            for n in outer.namelist():
                if n.lower().endswith(".zip"):
                    p = os.path.join(tmp, os.path.basename(n))
                    with open(p, "wb") as f:
                        f.write(outer.read(n))
                    batches.append(p)
    trips = []
    for p in batches:
        try:
            trips += parse_batch(p, start, end, stats)
        except Exception as e:  # one broken batch must not stop the national build
            stats["broken_batch"] += 1
            log(f"  {os.path.basename(p)}: {type(e).__name__}: {e}")
    log(f"batches: {len(batches)}, trips: {len(trips)}, {dict(stats)}")

    moved = place_bare_stops(trips)
    log(f"stops without a town: {len(moved)}, shared by several towns: {sum(len(v) > 1 for v in moved.values())}")

    # drop exact duplicates (same line, stops, times and days) coming from overlapping batch versions
    seen = set(); uniq = []
    for t in trips:
        k = (t["line"]["num"], tuple((s, x, y) for s, x, y, _ in t["seq"]), t["days"])
        if k in seen:
            continue
        seen.add(k); uniq.append(t)
    log(f"unique trips: {len(uniq)}")

    coords = load_coords(a.coords)
    if coords:
        n0 = len(coords)
        fill_missing(uniq, coords)
        log(f"positions estimated from timetables: {len(coords) - n0}")
    os.makedirs(a.out, exist_ok=True)
    calls = collections.Counter(s for t in uniq for s, *_ in t["seq"])
    with open(os.path.join(a.out, "_stops_all.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f); w.writerow(["stop_key", "stop_name", "calls"])
        for k, c in calls.most_common():
            w.writerow([k, stop_name(k), c])
    with open(os.path.join(a.out, "_stop_hints.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f); w.writerow(["stop_key", "town"])
        for k, c in stats_hints.items():
            w.writerow([k, c.most_common(1)[0][0]])
    edges = collections.Counter()
    for t in uniq:
        for x, y in zip(t["seq"], t["seq"][1:]):
            if x[0] != y[0]:
                edges[(x[0], y[0]) if x[0] < y[0] else (y[0], x[0])] += 1
    with open(os.path.join(a.out, "_edges.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f); w.writerow(["a", "b", "count"])
        w.writerows([[x, y, c] for (x, y), c in edges.items()])
    missing = collections.Counter()
    services = {}; routes = {}; used = set(); out_trips = []
    for t in uniq:
        seq = []
        for s in t["seq"]:
            if s[0] in coords:
                seq.append(s)
            else:
                missing[s[0]] += 1
        if len(seq) < 2:
            continue
        sid = services.setdefault(t["days"], f"S{len(services)}")
        L = t["line"]
        rid = f"{L['num']}"
        routes.setdefault(rid, t)
        used.update(s[0] for s in seq)
        out_trips.append((t, rid, sid, seq))

    def w(name, header, rows):
        with open(os.path.join(a.out, name), "w", newline="", encoding="utf-8") as f:
            cw = csv.writer(f); cw.writerow(header); cw.writerows(rows)
    hms = lambda x: f"{x // 3600:02d}:{x // 60 % 60:02d}:{x % 60:02d}"
    w("agency.txt", ["agency_id", "agency_name", "agency_url", "agency_timezone", "agency_lang"],
      sorted({(t["agency"], t["agency_name"], "https://portal.cisjr.cz", "Europe/Prague", "cs") for t, *_ in out_trips}))
    towns = town_names(coords)
    srows = []
    for k in sorted(used):
        nm = f"{towns[k]}, {stop_name(k)}" if k in towns else stop_name(k)
        lat, lon = f"{coords[k][0]:.6f}", f"{coords[k][1]:.6f}"
        okres = k.split("|")[3]
        srows.append(["P" + stop_id(k), nm, lat, lon, 1, "", int(coords[k][2]), okres])
        srows.append([stop_id(k), nm, lat, lon, 0, "P" + stop_id(k), int(coords[k][2]), okres])
    w("stops.txt", ["stop_id", "stop_name", "stop_lat", "stop_lon", "location_type", "parent_station", "stihnu_approx_position", "stihnu_district"], srows)
    w("routes.txt", ["route_id", "agency_id", "route_short_name", "route_long_name", "route_type"],
      [[rid, t["agency"], line_label(t["line"]["num"], t["line"]["typ"], t["agency_name"]), t["line"]["name"], MODE.get(t["line"]["mode"], 3)] for rid, t in routes.items()])
    w("trips.txt", ["route_id", "service_id", "trip_id", "trip_headsign"],
      [[rid, sid, f"{t['line']['num']}/{t['line']['rozl']}/{t['trip']}/{t['batch']}", stop_name(seq[-1][0])] for t, rid, sid, seq in out_trips])
    rows = []
    for t, rid, sid, seq in out_trips:
        tid = f"{t['line']['num']}/{t['line']['rozl']}/{t['trip']}/{t['batch']}"
        for i, (s, ar, de, _) in enumerate(seq):
            closed = int(is_border_check(s, t["line"]["num"]))
            rows.append([tid, hms(ar), hms(de), stop_id(s), i + 1, closed, closed])
    w("stop_times.txt", ["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence", "pickup_type", "drop_off_type"], rows)
    w("calendar_dates.txt", ["service_id", "date", "exception_type"],
      [[sid, d.strftime("%Y%m%d"), 1] for days, sid in services.items() for d in sorted(days)])
    w("feed_info.txt", ["feed_publisher_name", "feed_publisher_url", "feed_lang", "feed_start_date", "feed_end_date"],
      [["Stihnu (data: CIS JŘ)", "https://portal.cisjr.cz", "cs", start.strftime("%Y%m%d"), end.strftime("%Y%m%d")]])
    with open(os.path.join(a.out, "_missing_stops.csv"), "w", newline="", encoding="utf-8") as f:
        cw = csv.writer(f); cw.writerow(["stop_key", "stop_name", "calls"])
        cw.writerows([[k, stop_name(k), c] for k, c in missing.most_common()])
    log(f"GTFS: {len(out_trips)} trips, {len(routes)} routes, {len(used)} stops, {len(rows)} stop_times, {len(services)} services; "
        f"stops without coords: {len(missing)} of {len(calls)}")
    if tmp:
        import shutil; shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
