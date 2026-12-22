#!/usr/bin/env python3
"""
Assigns coordinates to CIS JŘ stops (which have none) from OpenStreetMap.

  match_stops.py osm.tsv cis_dir out.csv [--rail] [--known known.csv]

cis_dir holds _stops_all.csv (stop_key, stop_name, calls) and _edges.csv (a, b, count) written by
jdf2gtfs.py / czptt2gtfs.py. --known adds fixed coordinates (e.g. SR70 rail matches: stop_id,lat,lon).

1. Candidates: OSM stop objects whose name tokens all appear in the CIS name (token prefix match, so
   "nám." ↔ "náměstí", "hl. n." ↔ "hlavní nádraží"); objects of the same name within 200 m are one cluster.
2. Anchors: stops whose full name (obec+část+místo) matches and whose candidates lie within 1 km.
3. Propagation: other stops take the best candidate near the expected position, the median of already
   placed neighbours on the timetable graph (or of placed stops of the same obec / district).
4. Still unplaced stops between placed neighbours get an interpolated position, marked approx=1.
Output: stop_key,lat,lon,approx,osm_id,method
"""
import argparse, collections, csv, math, statistics, sys, unicodedata, re

CANON = {"zeleznicni": "zel", "zelezn": "zel", "stanice": "st", "zastavka": "zast", "nadrazi": "nadr", "namesti": "nam",
         "rozcesti": "rozc", "autobusove": "aut", "autobusova": "aut", "autobusovy": "aut", "hlavni": "hl", "nad": "n",
         "pod": "p", "sidliste": "sidl", "nemocnice": "nem", "skola": "sk", "zakladni": "zakl", "obecni": "ob",
         "urad": "u", "mestsky": "m", "ulice": "ul", "kostel": "kost", "hospoda": "hosp", "hostinec": "host",
         "svaty": "sv", "svate": "sv", "svata": "sv", "trida": "tr"}
# district code (CIS "blízká obec" field) → district town; MHD-style stops fall back to it
DISTRICT_TOWN = {"AB": "Praha", "BN": "Benešov", "BE": "Beroun", "KD": "Kladno", "KO": "Kolín", "KH": "Kutná Hora",
    "ME": "Mělník", "MB": "Mladá Boleslav", "NB": "Nymburk", "PY": "Praha", "PZ": "Praha", "PB": "Příbram", "RA": "Rakovník",
    "CB": "České Budějovice", "CK": "Český Krumlov", "JH": "Jindřichův Hradec", "PI": "Písek", "PT": "Prachatice",
    "ST": "Strakonice", "TA": "Tábor", "DO": "Domažlice", "KT": "Klatovy", "PM": "Plzeň", "PJ": "Plzeň", "PS": "Plzeň",
    "RO": "Rokycany", "TC": "Tachov", "CH": "Cheb", "KV": "Karlovy Vary", "SO": "Sokolov", "DC": "Děčín", "CV": "Chomutov",
    "LT": "Litoměřice", "LN": "Louny", "MO": "Most", "TP": "Teplice", "UL": "Ústí n.L.", "CL": "Česká Lípa",
    "JN": "Jablonec n.Nisou", "LI": "Liberec", "SM": "Semily", "HK": "Hradec Králové", "JC": "Jičín", "NA": "Náchod",
    "RK": "Rychnov n.Kněž.", "TU": "Trutnov", "CR": "Chrudim", "PU": "Pardubice", "PA": "Pardubice", "SY": "Svitavy",
    "UO": "Ústí n.Orl.", "HB": "Havlíčkův Brod", "JI": "Jihlava", "PE": "Pelhřimov", "TR": "Třebíč", "ZR": "Žďár n.Sáz.",
    "BK": "Blansko", "BM": "Brno", "BO": "Brno", "BV": "Břeclav", "HO": "Hodonín", "VY": "Vyškov", "ZN": "Znojmo",
    "JE": "Jeseník", "OL": "Olomouc", "PV": "Prostějov", "PR": "Přerov", "SU": "Šumperk", "KM": "Kroměříž",
    "UH": "Uherské Hradiště", "VS": "Vsetín", "ZL": "Zlín", "BR": "Bruntál", "FM": "Frýdek-Místek", "KI": "Karviná",
    "NJ": "Nový Jičín", "OP": "Opava", "OV": "Ostrava"}
STOP = {"u", "na", "v", "ve", "k", "ke", "a", "z", "ze", "do", "o"}


class Tok(str):
    """Normalized token; .abbr = written as an abbreviation ("nám.", "n.") or a canonical short form."""
    abbr = False


def tokens(s):
    s = re.sub(r"\bAS\b", "aut.st.", s)   # bus station in CIS and Slovak names, not the town of Aš
    s = unicodedata.normalize("NFKD", s.lower().replace("ß", "ss"))
    s = "".join(c for c in s if not unicodedata.combining(c))
    out = []
    for m in re.finditer(r"[0-9a-z]+(\.?)", s):
        raw = m.group(0).rstrip(".")
        t = Tok(CANON.get(raw, raw))
        t.abbr = bool(m.group(1)) or raw in CANON or len(raw) <= 2
        out.append(t)
    return out


def tok_match(a, b):
    if a == b:
        return True
    if len(a) < len(b):
        return getattr(a, "abbr", False) and b.startswith(a)
    return getattr(b, "abbr", False) and a.startswith(b)


def match_count(osm, cis):
    """How many OSM tokens find a distinct CIS token (prefix-wise). Stop-words are optional."""
    used = [False] * len(cis)
    n = 0
    for o in osm:
        for i, c in enumerate(cis):
            if not used[i] and tok_match(o, c) and (len(o) > 1 or len(c) > 1 or o == c):
                used[i] = True; n += 1
                break
    return n


def dist(a, b):
    dy = (a[0] - b[0]) * 111.195
    dx = (a[1] - b[1]) * 111.195 * math.cos(math.radians(a[0]))
    return math.hypot(dx, dy)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("osm"); ap.add_argument("cis"); ap.add_argument("out")
    ap.add_argument("--rail", action="store_true")
    ap.add_argument("--known")
    ap.add_argument("--hints", help="CSV stop_key,town for MHD-style stops (jdf2gtfs _stop_hints.csv)")
    ap.add_argument("--gtfs", action="append", help="regional GTFS zip whose stops are extra candidates")
    a = ap.parse_args()
    log = lambda s: print(s, file=sys.stderr, flush=True)

    # ---- OSM objects (+ regional GTFS stops) → clusters by (normalized name, ~200 m) ----
    clusters = []   # [tokens, lat, lon, source_id, n, tail]; tail = name without its leading "Obec," part
    grid = collections.defaultdict(list)
    def add(nm, lat, lon, sid, foreign=False):
        variants = [(nm, False)]
        if "," in nm and not a.rail:
            variants.append((nm.split(",", 1)[1], True))
        for text, tail in variants:
            tk = tuple(tokens(text))
            if not tk:
                continue
            key = (tk, tail, foreign, round(lat * 200), round(lon * 130))
            for c in grid[key]:
                if dist((lat, lon), (c[1], c[2])) < 0.2:
                    n = c[4] + 1
                    c[1] = (c[1] * c[4] + lat) / n; c[2] = (c[2] * c[4] + lon) / n; c[4] = n
                    break
            else:
                c = [tk, lat, lon, sid, 1, tail, foreign]
                clusters.append(c); grid[key].append(c)
    def is_rail(r):
        return r.get("railway") in ("station", "halt") or r.get("train") == "yes"
    for file_no, osm_path in enumerate(a.osm.split(",")):
      with open(osm_path, encoding="utf-8") as f:
        for r in csv.DictReader(f, delimiter="\t"):
            if a.rail and not is_rail(r):
                continue
            if not a.rail and r.get("railway") in ("station", "halt") and r.get("bus") != "yes" and r.get("highway") != "bus_stop":
                continue
            lat, lon = float(r["@lat"]), float(r["@lon"])
            for nm in {r.get("name") or "", r.get("official_name") or "", r.get("name:cs") or ""} - {""}:
                add(nm, lat, lon, f"{r['@type'][0]}{r['@id']}", file_no > 0)   # later files = abroad
    for g in a.gtfs or ():
        import zipfile, io
        z = zipfile.ZipFile(g)
        for r in csv.DictReader(io.TextIOWrapper(z.open("stops.txt"), encoding="utf-8-sig")):
            if r.get("location_type", "0") not in ("", "0") or not r.get("stop_lat"):
                continue
            add(r["stop_name"], float(r["stop_lat"]), float(r["stop_lon"]), "g:" + r["stop_id"])
    index = collections.defaultdict(list)    # first 3 chars of each token → cluster ids
    for i, c in enumerate(clusters):
        for t in set(c[0]):
            if t not in STOP:
                index[t[:3]].append(i)
    log(f"OSM clusters: {len(clusters)}")

    # ---- CIS stops ----
    stops = {}
    with open(f"{a.cis}/_stops_all.csv", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            stops[r["stop_key"]] = r["stop_name"]
    hints = {}
    import os
    hp = a.hints or f"{a.cis}/_stop_hints.csv"
    if os.path.exists(hp):
        with open(hp, encoding="utf-8") as f:
            hints = {r["stop_key"]: r["town"] for r in csv.DictReader(f) if r["town"]}
    def town_of(key):
        """obec used for centroids: the key's own obec, or for MHD-style keys the batch town / district town."""
        obec, cast, misto, okres = parts(key)
        if cast or misto or a.rail:
            return obec
        return hints.get(key) or DISTRICT_TOWN.get(okres, obec)
    nb = collections.defaultdict(set)
    with open(f"{a.cis}/_edges.csv", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            nb[r["a"]].add(r["b"]); nb[r["b"]].add(r["a"])
    def parts(key):
        p = key.split("|")
        if len(p) >= 5:
            return p[0], p[1], p[2], p[3]
        return key, "", "", ""
    def stat_of(key):
        p = key.split("|")
        return p[4] if len(p) >= 5 else "CZ"
    def cis_tokens(key):
        obec, cast, misto, _ = parts(key)
        if a.rail:
            return tokens(stops[key])
        return tokens(" ".join(x for x in (obec, cast, misto) if x))

    cand = {}
    for k in stops:
        ct = cis_tokens(k)
        if not ct:
            continue
        obec, cast, misto, _ = parts(k)
        spec = tokens(misto or cast or obec) if not a.rail else ct
        keys = sorted({t[:3] for t in ct if t not in STOP}, key=lambda x: len(index.get(x, ())))
        seen = set(); out = []
        for kk in keys[:2]:
            for i in index.get(kk, ()):
                if i in seen:
                    continue
                seen.add(i)
                ot = clusters[i][0]
                if clusters[i][6] and stat_of(k) == "CZ":
                    continue          # stops abroad only for foreign CIS stops
                if clusters[i][5] and (cast or misto):
                    continue          # "Obec, místo" OSM names lose the obec only for MHD-style keys (name in obec field)
                m = match_count(ot, ct)
                need = len([t for t in ot if t not in STOP])
                if m < need:
                    continue                      # every OSM token must be explained by the CIS name
                if spec and match_count(spec, list(ot)) == 0 and match_count(list(ot), spec) == 0:
                    continue                      # the specific part (místo) must be in the OSM name
                out.append((m / len(ct) * (0.8 if clusters[i][5] else 1.0), i))
        cand[k] = out
    log(f"CIS stops: {len(stops)}, with candidates: {sum(1 for v in cand.values() if v)}")

    pos = {}   # key → (lat, lon, approx, osm_id, method)
    if a.known:
        with open(a.known, encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if r["stop_id"] in stops:
                    pos[r["stop_id"]] = (float(r["lat"]), float(r["lon"]), 0, "", "sr70")
    def group_centroids():
        g = collections.defaultdict(list)
        for k, p in pos.items():
            if p[2]:
                continue
            obec, cast, misto, okres = parts(k)
            if cast or misto or a.rail:
                g[("o", obec, okres)].append(p)
            g[("d", okres)].append(p)
        out = {}
        for gk, v in g.items():
            c = (statistics.median(x[0] for x in v), statistics.median(x[1] for x in v))
            spread = sorted(dist(c, x) for x in v)[len(v) // 2] if len(v) >= 3 else 0
            out[gk] = (c, spread)
        return out

    # anchors
    def mhd_style(k):
        o, c, m, _ = parts(k)
        return not a.rail and not c and not m and town_of(k) != o
    for k, cs in cand.items():
        if k in pos or not cs or mhd_style(k):
            continue
        full = [c for c in cs if c[0] >= 0.999]
        if not full:
            continue
        pts = [(clusters[i][1], clusters[i][2]) for _, i in full]
        if max(dist(pts[0], p) for p in pts) < 1.0:
            lat = statistics.median(p[0] for p in pts); lon = statistics.median(p[1] for p in pts)
            pos[k] = (lat, lon, 0, clusters[full[0][1]][3], "full")
    obec_size = collections.Counter(parts(k)[0] for k in stops)
    # unique names: every candidate cluster of the name lies within 1 km (e.g. "Černý Most")
    for k, cs in cand.items():
        if k in pos or not cs or mhd_style(k):
            continue
        good = [c for c in cs if c[0] >= 0.5 and not clusters[c[1]][5]]
        if not good:
            continue
        ot = clusters[good[0][1]][0]
        spec_len = max(len(t) for t in ot)
        obec = parts(k)[0]
        if match_count(tokens(obec), list(ot)) == 0 and obec_size[obec] < 15:
            continue      # only big towns drop their name from stop signs; elsewhere the obec must match too
        pts = [(clusters[i][1], clusters[i][2]) for _, i in good]
        if spec_len >= 5 and max(dist(pts[0], p) for p in pts) < 1.0:
            pos[k] = (statistics.median(p[0] for p in pts), statistics.median(p[1] for p in pts), 0, clusters[good[0][1]][3], "unique")
    def validate(kinds):
        for _ in range(2):
            cent = group_centroids()
            bad = []
            for k, p in pos.items():
                if p[4] not in kinds:
                    continue
                obec, cast, misto, okres = parts(k)
                c = cent.get(("o", town_of(k), okres))
                if c and c[1] and dist(p, c[0]) > max(8.0, 4 * c[1]):
                    bad.append(k); continue
                cd = cent.get(("d", okres))
                if okres and cd and cd[1] and dist(p, cd[0]) > max(35.0, 3 * cd[1]):
                    bad.append(k); continue
                near = [pos[n] for n in nb.get(k, ()) if n in pos]
                if len(near) >= 2 and max(dist(near[0], q) for q in near) < 10:
                    if min(dist(p, q) for q in near) > (40 if a.rail else 15):
                        bad.append(k)
            for k in bad:
                del pos[k]
        log(f"anchors: {len(pos)}")


    def propagate():
        for rnd in range(6):
            cent = group_centroids()
            added = 0
            for k, cs in cand.items():
                if k in pos or not cs:
                    continue
                near = [pos[n] for n in nb.get(k, ()) if n in pos and not pos[n][2]]
                obec, cast, misto, okres = parts(k)
                if near:
                    exp = (statistics.median(p[0] for p in near), statistics.median(p[1] for p in near)); R = 15.0 if not a.rail else 40.0
                elif ("o", town_of(k), okres) in cent:
                    exp, sp = cent[("o", town_of(k), okres)]; R = max(6.0, 3 * sp)
                elif rnd >= 2 and ("d", okres) in cent:
                    exp, sp = cent[("d", okres)]; R = 25.0
                else:
                    continue
                best = None
                for sc, i in cs:
                    c = clusters[i]
                    d = dist(exp, (c[1], c[2]))
                    if d > R:
                        continue
                    s = sc - 0.5 * d / R
                    if best is None or s > best[0]:
                        best = (s, i, d)
                if best:
                    c = clusters[best[1]]
                    pos[k] = (c[1], c[2], 0, c[3], f"near{rnd}")
                    added += 1
            log(f"round {rnd}: +{added} (total {len(pos)})")
            if not added and rnd >= 2:
                break


    validate(("full", "unique"))
    for it in range(3):
        propagate()
        validate(("full", "unique") + tuple(f"near{i}" for i in range(6)))
    propagate()
    # interpolation for the rest (between placed neighbours)
    for rnd in range(3):
        added = 0
        for k in stops:
            if k in pos:
                continue
            near = [pos[n] for n in nb.get(k, ()) if n in pos]
            if len(near) >= 2:
                pts = [(p[0], p[1]) for p in near]
                if max(dist(pts[0], p) for p in pts) < 30:
                    pos[k] = (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts), 1, "", "interp")
                    added += 1
        if not added:
            break
    approx = sum(1 for p in pos.values() if p[2])
    log(f"placed {len(pos)} of {len(stops)} ({approx} interpolated), unplaced {len(stops) - len(pos)}")
    with open(a.out, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f); w.writerow(["stop_key", "lat", "lon", "approx", "osm_id", "method"])
        for k, p in sorted(pos.items()):
            w.writerow([k, f"{p[0]:.6f}", f"{p[1]:.6f}", p[2], p[3], p[4]])


if __name__ == "__main__":
    main()
