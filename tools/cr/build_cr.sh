#!/usr/bin/env bash
# Builds the national GTFS for Stihnu: CIS JŘ trains + buses/MHD, PID and IDS JMK, OSM stop positions.
#   build_cr.sh WORK_DIR OUT_DIR [START_DATE] [DAYS]
# Needs: python3 (stdlib only), curl, unzip. ~10 GB disk, ~6 GB RAM, ~15–25 min on a GitHub runner.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
W="$1"; OUT="$2"; START="${3:-$(date +%F)}"; DAYS="${4:-14}"
PY="python3 -I"
mkdir -p "$W/src" "$OUT"
YEAR=$(( $(date -d "$START" +%Y) + ( $(date -d "$START" +%m%d) >= 1210 ? 1 : 0 ) ))   # GVD year starts mid-December

# ---- sources ----
[ -s "$W/src/cz_stops.tsv" ] || $PY "$HERE/fetch_osm.py" "$W/src/cz_stops.tsv"
[ -s "$W/src/border_stops.tsv" ] || $PY "$HERE/fetch_osm.py" "$W/src/border_stops.tsv" border || true
$PY "$HERE/fetch_czptt.py" "$YEAR" "$W/src/czptt"
curl -fsSL --retry 3 -o "$W/src/JDF.zip" https://portal.cisjr.cz/pub/JDF/JDF.zip
curl -fsSL --retry 3 -o "$W/src/pid.zip" https://data.pid.cz/PID_GTFS.zip
# IDS JMK: the live KORDIS gtfs.zip sometimes ships without trips.txt; JMK_GTFS can point to a good build.
curl -fsSL --retry 3 -o "$W/src/jmk.zip" "${JMK_GTFS:-https://kordis-jmk.cz/gtfs/gtfs.zip}"
unzip -l "$W/src/jmk.zip" | grep -q trips.txt || { echo "JMK feed has no trips.txt" >&2; exit 1; }
rm -rf "$W/src/jmkapi"; unzip -o -q "$W/src/jmk.zip" api.txt -d "$W/src/jmkapi" || true

# ---- rail ----
$PY "$HERE/czptt2gtfs.py" "$W/src/czptt" "$W/rail" --start "$START" --days "$DAYS"
$PY "$HERE/osm_rail.py" "$W/src/cz_stops.tsv" "$W/rail_sr70.csv"
$PY "$HERE/match_stops.py" "$W/src/cz_stops.tsv" "$W/rail" "$W/rail_match.csv" --rail --known "$W/rail_sr70.csv"
$PY -c "import csv,sys; r=csv.DictReader(open(sys.argv[1])); w=csv.writer(open(sys.argv[2],'w',newline='')); w.writerow(['stop_id','lat','lon','name']); [w.writerow([x['stop_key'],x['lat'],x['lon'],'']) for x in r]" "$W/rail_match.csv" "$W/rail_coords.csv"
$PY "$HERE/czptt2gtfs.py" "$W/src/czptt" "$W/rail" --start "$START" --days "$DAYS" --stations "$W/rail_coords.csv"

# ---- buses / MHD ----
$PY "$HERE/jdf2gtfs.py" "$W/src/JDF.zip" "$W/bus" --start "$START" --days "$DAYS"
OSM_ALL="$W/src/cz_stops.tsv"; [ -s "$W/src/border_stops.tsv" ] && OSM_ALL="$OSM_ALL,$W/src/border_stops.tsv"
$PY "$HERE/match_stops.py" "$OSM_ALL" "$W/bus" "$W/bus_coords.csv" --gtfs "$W/src/pid.zip" --gtfs "$W/src/jmk.zip"
$PY "$HERE/jdf2gtfs.py" "$W/src/JDF.zip" "$W/bus" --start "$START" --days "$DAYS" --coords "$W/bus_coords.csv"

# ---- merge ----
API=""; [ -s "$W/src/jmkapi/api.txt" ] && API=":$W/src/jmkapi/api.txt"
rm -rf "$W/cr"
$PY "$HERE/merge.py" "$W/cr" --regional "jmk=$W/src/jmk.zip$API" --regional "pid=$W/src/pid.zip" --rail "$W/rail" --bus "$W/bus"
# Tariff zones for the fare estimate. Not worth failing the nightly build: without them the app shows no prices.
JMKAPI=""; [ -s "$W/src/jmkapi/api.txt" ] && JMKAPI="--jmk-api $W/src/jmkapi/api.txt"
$PY "$HERE/fare_zones.py" "$W/cr" --pid "$W/src/pid.zip" --jmk "$W/src/jmk.zip" $JMKAPI || echo "::warning::fare zones failed, pack without prices"
(cd "$W/cr" && rm -f "$OUT/cr-gtfs.zip" && zip -q -9 "$OUT/cr-gtfs.zip" *.txt)
cp "$W/bus/_missing_stops.csv" "$OUT/missing_bus_stops.csv"; cp "$W/rail/_missing_stops.csv" "$OUT/missing_rail_stops.csv"
echo "→ $OUT/cr-gtfs.zip"
