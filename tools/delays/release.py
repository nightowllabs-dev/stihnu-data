#!/usr/bin/env python3
"""Keeps the delay archive in GitHub release assets without ever losing it to a failed transfer. Stdlib only.

  release.py get <dir> <name>...     download assets into <dir>
  release.py get-raw <dir> <days>    download the raw files of all regions, today and <days> - 1 days back
  release.py put <file>...           upload in this order; unchanged files are skipped

Raw files (<region>-<YYYYMMDD>.csv.gz) live in the release delays-raw-<YYYY-MM>, everything else in `delays`.
Releases are created when missing. An asset that does not exist yet is reported and skipped; any other failure ends
with a non-zero status, so the caller never mistakes it for an empty history.

GitHub cannot replace an asset. `put` uploads <name>.new, deletes <name> and renames, and `get` falls back to
<name>.new, so an interruption at any point leaves a complete copy.

Environment: GH_TOKEN, GITHUB_REPOSITORY (owner/name), GITHUB_API_URL (optional).
"""
import datetime as dt
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

REGIONS = ("praha", "jmk")
ATTEMPTS = 4


class Missing(Exception):
    """HTTP 404."""


def request(url, method="GET", data=None, accept="application/vnd.github+json", ctype="application/json"):
    req = urllib.request.Request(url, data=data, method=method, headers={"Accept": accept, "User-Agent": "stihnu-data"})
    if data is not None:
        req.add_header("Content-Type", ctype)
    # Not forwarded: asset downloads redirect to a storage host that rejects it.
    req.add_unredirected_header("Authorization", f"Bearer {os.environ['GH_TOKEN']}")
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise Missing(url) from None
        raise


def api(path, method="GET", obj=None):
    base = f"{os.environ.get('GITHUB_API_URL', 'https://api.github.com')}/repos/{os.environ['GITHUB_REPOSITORY']}"
    b = request(base + path, method, None if obj is None else json.dumps(obj).encode())
    return json.loads(b) if b else None


def retry(fn, *a):
    for n in range(ATTEMPTS):
        try:
            return fn(*a)
        except (OSError, ValueError, Missing) as e:     # Missing: the asset was replaced since it was listed
            if n == ATTEMPTS - 1:
                raise
            print(f"  {type(e).__name__}: {e}, trying again", file=sys.stderr)
            time.sleep(5 * 2 ** n)


def tag_of(name):
    m = re.fullmatch(r"[a-z]+-(\d{4})(\d\d)\d\d\.csv\.gz", name)
    return f"delays-raw-{m[1]}-{m[2]}" if m else "delays"


def find_release(tag):
    """The release or None if there is none (a wrong repository or token raises instead)."""
    try:
        return api(f"/releases/tags/{tag}")
    except Missing:
        api("")
        return None


def assets(release):
    out, page = {}, 1
    while True:
        lst = api(f"/releases/{release['id']}/assets?per_page=100&page={page}")
        out.update((a["name"], a) for a in lst)
        if len(lst) < 100:
            return out
        page += 1


def complete(a):
    return a is not None and a.get("state", "uploaded") == "uploaded"


def same(a, data):
    return a.get("digest") == "sha256:" + hashlib.sha256(data).hexdigest()


def get_group(d, tag, names):
    release = find_release(tag)
    have = assets(release) if release else {}
    for name in names:
        path = os.path.join(d, name)
        if os.path.exists(path):
            continue        # from an earlier attempt
        a = next((x for x in (have.get(name), have.get(name + ".new")) if complete(x)), None)
        if a is None:
            print(f"{tag}/{name}: does not exist yet")
            continue
        data = request(a["url"], accept="application/octet-stream")
        if len(data) != a["size"] or a.get("digest") and not same(a, data):
            raise ValueError(f"{name}: incomplete download")
        with open(path + ".tmp", "wb") as f:
            f.write(data)
        os.replace(path + ".tmp", path)
        print(f"{tag}/{name}: {len(data)} B")


def get(d, names):
    os.makedirs(d, exist_ok=True)
    groups = {}
    for n in names:
        groups.setdefault(tag_of(n), []).append(n)
    for tag, lst in groups.items():
        retry(get_group, d, tag, lst)


def put_file(path):
    name = os.path.basename(path)
    tag = tag_of(name)
    with open(path, "rb") as f:
        data = f.read()
    release = find_release(tag)
    if release is None:
        title = "Delays" if tag == "delays" else f"Delays, raw data {tag[-7:]}"
        release = api("/releases", "POST", {"tag_name": tag, "name": title, "make_latest": "false",
                                            "body": "Delay archive for Stihnu. Formats: tools/delays/collect.py."})
    have = assets(release)
    old, new = have.get(name), have.get(name + ".new")
    if complete(old) and same(old, data):
        print(f"{tag}/{name}: unchanged")
        return
    if new and not (complete(new) and same(new, data)):
        if old is None and complete(new):       # the only copy left by an interrupted run
            api(f"/releases/assets/{new['id']}", "PATCH", {"name": name})
            old = new
        else:
            api(f"/releases/assets/{new['id']}", "DELETE")
        new = None
    if new is None:
        url = release["upload_url"].split("{")[0] + "?" + urllib.parse.urlencode({"name": name + ".new"})
        new = json.loads(request(url, "POST", data, ctype="application/octet-stream"))
        if not complete(new) or new["size"] != len(data):
            raise ValueError(f"{name}: incomplete upload")
    if old:
        api(f"/releases/assets/{old['id']}", "DELETE")
    api(f"/releases/assets/{new['id']}", "PATCH", {"name": name})
    print(f"{tag}/{name}: {len(data)} B")


def main(a):
    if a[:1] == ["get"] and len(a) >= 3:
        get(a[1], a[2:])
    elif a[:1] == ["get-raw"] and len(a) == 3:
        today = dt.datetime.now(ZoneInfo("Europe/Prague")).date()
        days = [today - dt.timedelta(days=n) for n in range(int(a[2]))]
        get(a[1], [f"{r}-{d:%Y%m%d}.csv.gz" for d in days for r in REGIONS])
    elif a[:1] == ["put"] and len(a) >= 2:
        for p in a[1:]:
            retry(put_file, p)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
