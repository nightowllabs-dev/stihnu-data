#!/usr/bin/env python3
"""OSM stops TSV (overpass csv, see fetch_osm.sh) → rail station coordinates by SR70: stop_id,lat,lon,name."""
import csv, sys, collections
src, out = sys.argv[1], sys.argv[2]
best = {}
rank = {"station": 0, "halt": 1, "stop": 3}
with open(src, encoding="utf-8") as f:
    for r in csv.DictReader(f, delimiter="\t"):
        ref = (r.get("ref:sr70") or r.get("railway:ref") or "").strip()
        if not ref.isdigit() or len(ref) not in (5, 6):
            continue
        code = ref[:5]
        # station/halt nodes beat stop positions/platforms; among equals keep the first
        k = rank.get(r.get("railway") or "", 2) + (0 if r["@type"] == "node" else 0.5)
        if code not in best or k < best[code][0]:
            best[code] = (k, float(r["@lat"]), float(r["@lon"]), r.get("name") or "")
with open(out, "w", newline="", encoding="utf-8") as f:
    w = csv.writer(f); w.writerow(["stop_id", "lat", "lon", "name"])
    for code, (_, lat, lon, name) in sorted(best.items()):
        w.writerow(["CZ" + code, f"{lat:.6f}", f"{lon:.6f}", name])
print(f"{len(best)} SR70 stations", file=sys.stderr)
