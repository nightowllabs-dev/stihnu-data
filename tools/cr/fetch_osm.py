#!/usr/bin/env python3
"""Downloads Czech public transport stops from OpenStreetMap (Overpass API) as TSV for match_stops.py."""
import sys, time, urllib.parse, urllib.request

QUERY = """[out:csv(::type,::id,::lat,::lon,name,official_name,"ref:sr70","railway:ref",railway,highway,public_transport,bus,tram,train,trolleybus,ferry,"name:cs",ref;true;"\\t")][timeout:600];
area["ISO3166-1"="CZ"][admin_level=2]->.cz;
(
  node(area.cz)[highway=bus_stop];
  node(area.cz)[public_transport~"^(platform|stop_position|station)$"];
  node(area.cz)[railway~"^(station|halt|tram_stop|stop)$"];
  way(area.cz)[public_transport~"^(platform|station)$"];
  way(area.cz)[railway~"^(station|halt|platform)$"];
  node(area.cz)[amenity=bus_station];
  way(area.cz)[amenity=bus_station];
);
out center;"""
# stops of neighbouring countries near the border (cross-border lines), everything outside CZ in the bbox
BORDER_QUERY = """[out:csv(::type,::id,::lat,::lon,name,official_name,"ref:sr70","railway:ref",railway,highway,public_transport,bus,tram,train,trolleybus,ferry,"name:cs",ref;true;"\\t")][timeout:900][bbox:48.0,11.6,51.4,19.4];
area["ISO3166-1"="CZ"][admin_level=2]->.cz;
(
  node[highway=bus_stop];
  node[public_transport~"^(platform|stop_position|station)$"];
  node[railway~"^(station|halt|tram_stop)$"];
  node[amenity=bus_station];
)->.all;
node.all(area.cz)->.incz;
(.all; - .incz;);
out;"""
SERVERS = ["https://overpass-api.de/api/interpreter", "https://overpass.private.coffee/api/interpreter",
           "https://maps.mail.ru/osm/tools/overpass/api/interpreter"]

def main(out, query=QUERY, min_rows=50000):
    body = urllib.parse.urlencode({"data": query}).encode()
    last = None
    for attempt in range(6):
        url = SERVERS[attempt % len(SERVERS)]
        try:
            req = urllib.request.Request(url, data=body, headers={"User-Agent": "stihnu-feed-builder/1.0"})
            with urllib.request.urlopen(req, timeout=900) as r:
                data = r.read()
            text = data.decode("utf-8")
            if not text.startswith("@type") or text.count("\n") < min_rows:
                raise RuntimeError(f"unexpected answer ({len(text)} B): {text[:200]!r}")
            with open(out, "w", encoding="utf-8") as f:
                f.write(text)
            print(f"{text.count(chr(10))} rows from {url}", file=sys.stderr)
            return
        except Exception as e:
            last = e
            print(f"{url}: {e}", file=sys.stderr)
            time.sleep(30 * (attempt + 1))
    raise SystemExit(f"Overpass failed: {last}")

if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[2] == "border":
        main(sys.argv[1], BORDER_QUERY, 5000)
    else:
        main(sys.argv[1])
