import argparse
import gzip
import json
import os
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor

from describe import CDN, TYPES, get
from models import CARD, IMMUTABLE, PAGE_SIZE, PREFIX, SHORT, build_prefix, upload, upload_file
from scan import BUCKET, client

SITE_META = "https://openkogama.org/models/meta.json"
FIELDS = ["name", "type", "desc", "flags", "rating", "tags"]
JSON = "application/json; charset=utf-8"
HIDDEN = re.compile(r"swastika|\bnazi|hitler", re.I)


def dump(path, value):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False, separators=(",", ":"))


def card_rows(latest):
    cards = latest["cards"]
    shas = {}
    for part in range((latest["models"] - 1) // cards["perFile"] + 1):
        data = get(f"{CDN}builds/{latest['build']}/{cards['path']}{part:03x}.bin")
        for at in range(0, len(data) - CARD.size + 1, CARD.size):
            shas[data[at:at + 32].hex()] = part * cards["perFile"] + at // CARD.size + 1
    return shas


def search_database(path, rows):
    if os.path.exists(path):
        os.remove(path)
    db = sqlite3.connect(path)
    db.execute(f"PRAGMA page_size = {PAGE_SIZE}")
    db.execute("PRAGMA journal_mode = DELETE")
    db.execute("CREATE TABLE meta (id INTEGER PRIMARY KEY, name TEXT, type TEXT, desc TEXT, flags TEXT, rating TEXT, tags TEXT)")
    db.execute("CREATE VIRTUAL TABLE meta_names USING fts5(words, content='', detail='none')")
    db.execute("CREATE VIRTUAL TABLE meta_search USING fts5(words, content='', detail='none')")
    ordered = sorted(rows.items())
    db.executemany("INSERT INTO meta VALUES (?, ?, ?, ?, ?, ?, ?)", ((row, *entry) for row, entry in ordered))
    db.executemany("INSERT INTO meta_names(rowid, words) VALUES (?, ?)", ((row, e[0]) for row, e in ordered))
    db.executemany("INSERT INTO meta_search(rowid, words) VALUES (?, ?)",
                   ((row, " ".join((e[0], e[1], e[2], e[5].replace(",", " ")))) for row, e in ordered))
    for table in ("meta_names", "meta_search"):
        db.execute(f"INSERT INTO {table}({table}) VALUES ('optimize')")
    db.commit()
    db.execute("VACUUM")
    db.close()


def main():
    p = argparse.ArgumentParser()
    p.add_argument("descriptions")
    args = p.parse_args()

    latest = json.loads(get(CDN + "latest.json"))
    build = latest["build"]
    shas = card_rows(latest)
    with gzip.open(args.descriptions, "rt", encoding="utf-8") as f:
        described = json.load(f)["models"]
    rows = {shas[sha]: entry for sha, entry in described.items() if sha in shas}
    print(f"build {build}: {len(rows)} of {len(described)} described models found", flush=True)
    site = json.loads(get(SITE_META))
    if site.get("build") == build:
        rows.update((int(row), entry) for row, entry in site["rows"].items() if entry[0])
        print(f"{len(site['rows'])} rows from the site meta.json", flush=True)
    for entry in rows.values():
        if HIDDEN.search(f"{entry[0]} {entry[2]}"):
            entry[4] = "hidden"

    for kind in TYPES:
        ids = sorted(row for row, entry in rows.items() if entry[1] == kind)
        dump(f"out/meta/types/{kind}.json", [b - a for a, b in zip([0] + ids, ids)])
    dump("out/meta/ratings.json", {rating: sorted(row for row, entry in rows.items() if entry[4] == rating)
                                   for rating in ("mature", "hidden")})
    search_database("out/meta.db", rows)
    print(f"{len(rows)} rows, database {os.path.getsize('out/meta.db') // 1024 // 1024} MB", flush=True)

    s3 = client()
    base = build_prefix(build)
    folder = "meta/%s/" % time.strftime("%Y%m%d%H%M%S")
    paths = [os.path.join(root, name) for root, _, names in os.walk("out/meta") for name in names]
    with ThreadPoolExecutor(16) as pool:
        list(pool.map(lambda path: upload_file(s3, base + folder + os.path.relpath(path, "out/meta").replace(os.sep, "/"), path, JSON, IMMUTABLE), paths))
    upload_file(s3, base + folder + "meta.bin", "out/meta.db", "application/octet-stream", IMMUTABLE)
    master = {sha: rows[row] for sha, row in shas.items() if row in rows}
    upload(s3, PREFIX + "descriptions.json.gz", gzip.compress(json.dumps({"build": build, "models": master}, ensure_ascii=False,
           separators=(",", ":")).encode("utf-8")), "application/gzip", SHORT)

    current = json.loads(get(CDN + "latest.json"))
    if current["build"] != build:
        raise SystemExit(f"latest build changed to {current['build']}, run again")
    previous = current.get("meta") or {}
    keep = [folder] + [previous[key] for key in ("types", "ratings") if key in previous]
    if "database" in previous:
        keep.append(previous["database"]["path"])
    current["meta"] = {
        "fields": FIELDS,
        "types": folder + "types/",
        "ratings": folder + "ratings.json",
        "database": {"path": folder + "meta.bin", "bytes": os.path.getsize("out/meta.db"), "pageSize": PAGE_SIZE},
    }
    upload(s3, PREFIX + "latest.json", json.dumps(current).encode(), "application/json", SHORT)
    if not s3:
        return
    old = [item["Key"] for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=base + "meta")
           for item in page.get("Contents", []) if not any(item["Key"].startswith(base + path) for path in keep)]
    for at in range(0, len(old), 1000):
        s3.delete_objects(Bucket=BUCKET, Delete={"Objects": [{"Key": key} for key in old[at:at + 1000]]})
    print(f"published {len(paths)} files and meta.bin to {base}{folder}, removed {len(old)} old files")


if __name__ == "__main__":
    main()
