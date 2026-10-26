import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request

from datahash import community
from maps import index, publish_maps
from merge import CDN, SKIP_AUTHORS, clean
from models import SHORT
from scan import BUCKET, client, describe, store

QUEUE = os.environ.get("MAPS_QUEUE", "https://accounts.openkogama.org/maps/pending")
CATALOG = "community.json"
FORMATS = ("kgmap", "kgm")


def central(path="", method="GET"):
    req = urllib.request.Request(QUEUE + path, method=method, headers={"Authorization": "Bearer " + os.environ["MAPS_SECRET"].strip(), "User-Agent": "games-scan"})
    with urllib.request.urlopen(req, timeout=300) as r:
        return r.read()


def on_cdn(url):
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "games-scan"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status == 200
    except urllib.error.URLError:
        return False


def entry(rec, shared):
    stem = os.path.splitext(shared.get("name") or "")[0]
    return {
        "id": rec["id"],
        "site": rec["region"],
        "name": clean(rec["name"] or stem),
        "authorId": str(rec["authorId"] or ""),
        "authorName": "",
        "description": "",
        "likes": None,
        "plays": None,
        "createdDate": "",
        "publishedDate": "",
        "status": "",
        "scrapedAt": "",
        "format": rec["format"],
        "formatVersion": rec["formatVersion"],
        "exporter": rec["exporter"],
        "savedAt": rec["savedAt"],
        "size": rec["size"],
        "sha256": rec["sha256"],
        "urls": [CDN + rec["key"]],
        "archivedAt": shared.get("at") or "",
        "sharedBy": shared.get("nick") or "",
    }


def main():
    try:
        shared = json.loads(central())["maps"]
    except (urllib.error.URLError, TimeoutError) as e:
        if isinstance(e, urllib.error.HTTPError) and e.code < 500:
            raise
        print(f"central unreachable ({e}), trying again next run")
        return
    if not shared:
        print("no maps waiting")
        return
    s3 = client()
    catalog = community()
    official = {g["sha256"] for g in json.loads(urllib.request.urlopen(urllib.request.Request(CDN + "games.json", headers={"User-Agent": "games-scan"}), timeout=300).read())["games"]}
    earlier = {g["sha256"] for g in catalog}
    added, done, unfinished = [], [], []
    for item in shared:
        sha, fmt = item.get("sha", ""), item.get("format", "")
        if fmt not in FORMATS:
            print(f"{sha}: unknown format {fmt!r}, left in the queue")
            continue
        if sha in official:
            print(f"{sha}: already in the archive")
            done.append(sha)
            continue
        if sha in earlier:
            unfinished.append(sha)
            continue
        data = central("/" + sha)
        if hashlib.sha256(data).hexdigest() != sha:
            print(f"{sha}: file does not match its hash, left in the queue")
            continue
        rec = describe(data, f"{sha}.{fmt}", [])
        if str(rec["authorId"] or "") in SKIP_AUTHORS:
            done.append(sha)
            continue
        store(s3, rec, data)
        catalog.append(entry(rec, item))
        earlier.add(sha)
        added.append(rec)
        print(f"{sha}: {rec['format']} {rec['size']} bytes, saved {rec['savedAt'] or 'unknown'}, archived")

    if added:
        catalog.sort(key=lambda g: (g.get("archivedAt") or "", g["sha256"]))
        body = json.dumps({"schema": 1, "games": catalog}, indent=4, ensure_ascii=False).encode("utf-8") + b"\n"
        s3.put_object(Bucket=BUCKET, Key=CATALOG, Body=body, ContentType="application/json; charset=utf-8", CacheControl=SHORT)
    if added or unfinished:
        index(f"community-{int(time.time())}", None)
        publish_maps()

    listed = {g["sha256"]: g for g in community()}
    for sha in [rec["sha256"] for rec in added] + unfinished:
        if sha in listed and on_cdn(listed[sha]["urls"][0]):
            done.append(sha)
        else:
            print(f"{sha}: not on the cdn yet, left in the queue")
    for sha in done:
        central("/" + sha, method="DELETE")
    print(f"{len(added)} maps archived, {len(done)} removed from the queue")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()
