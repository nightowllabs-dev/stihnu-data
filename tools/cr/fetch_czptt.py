#!/usr/bin/env python3
"""Download CIS JŘ rail timetables (CZPTT, Správa železnic): base JR<year>.ZIP + monthly update files."""
import argparse, concurrent.futures as cf, os, re, sys, time, urllib.request

BASE = "https://portal.cisjr.cz/pub/draha/celostatni/szdc/"

def get(url, tries=4):
    for i in range(tries):
        try:
            with urllib.request.urlopen(url, timeout=120) as r:
                return r.read()
        except Exception as e:
            if i == tries - 1: raise
            time.sleep(2 * (i + 1))

def listing(url):
    html = get(url).decode("utf-8", "replace")
    return [h for h in re.findall(r'HREF="([^"]+)"', html, re.I) if h.startswith("/pub/") and len(h) > len(url.split("portal.cisjr.cz")[1])]

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("year", help="timetable year (GVD), e.g. 2027")
    ap.add_argument("out")
    a = ap.parse_args()
    root = f"{BASE}{a.year}/"
    os.makedirs(a.out, exist_ok=True)
    jobs = []
    for href in listing(root):
        name = href.rstrip("/").split("/")[-1]
        if href.endswith("/"):
            sub = os.path.join(a.out, name)
            os.makedirs(sub, exist_ok=True)
            for h in listing("https://portal.cisjr.cz" + href):
                if not h.endswith("/"):
                    jobs.append(("https://portal.cisjr.cz" + h, os.path.join(sub, h.split("/")[-1])))
        else:
            jobs.append(("https://portal.cisjr.cz" + href, os.path.join(a.out, name)))
    todo = [(u, p) for u, p in jobs if not os.path.exists(p)]
    print(f"{len(jobs)} files, {len(todo)} to download", file=sys.stderr)
    def dl(job):
        u, p = job
        data = get(urllib.request.quote(u, safe=":/"))
        with open(p + ".part", "wb") as f: f.write(data)
        os.replace(p + ".part", p)
    with cf.ThreadPoolExecutor(6) as ex:
        for i, _ in enumerate(ex.map(dl, todo)):
            if i % 1000 == 0: print(f"  {i}/{len(todo)}", file=sys.stderr)

if __name__ == "__main__":
    main()
