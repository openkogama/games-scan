import argparse
import base64
import hashlib
import json
import os
import shutil
import sqlite3
import struct
import sys
import zlib
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

from datahash import batches_of, get
from findtypes import parse, prototype_ids
from models import (BUCKETS, IMMUTABLE, PACKS, PAGE_SIZE, build_prefix, canonical, client, cubes_of, model_blob, pack, publish,
                    repaired, store_links, unique_games, upload_file)

PREFIX = "items/v1/"
MAGIC = b"OKI1"
FORMAT = 1
CUBE_MODEL = 1
CATEGORIES = {"gun": 1, "melee": 2, "costume": 3, "door": 4, "hovercraft": 5, "jetpack": 6, "fuel": 7}
ROOTS = {158: ("gun", {157}), 154: ("melee", {153}), 156: ("costume", {155}), 152: ("door", {151}),
         57: ("vehicle", {56, 59}), 119: ("fuel", {118})}
VEHICLES = {56: "hovercraft", 59: "jetpack"}
NAMES = {157: ("itemData", "Name"), 153: ("itemData", "Name"), 155: ("itemData", "Name"), 151: ("Name",),
         118: ("BlueprintData", "VehicleEnergyName")}
PLACEMENT = {"levelAmount", "gameCoinAmount", "RequiredRank"}
MAX_OBJECTS = 16
SAMPLES = 5
CARD = struct.Struct("<32sIIBBHIIH")
CARDS_PER_FILE = 16384


class Skip(Exception):
    pass


class Writer:
    def __init__(self):
        self.out = bytearray()

    def i32(self, value):
        self.out += struct.pack(">i", value)

    def f32(self, value):
        self.out += struct.pack(">f", value)

    def text(self, value):
        data = value.encode("utf-8")
        size = len(data)
        while size >= 0x80:
            self.out.append(size & 0x7F | 0x80)
            size >>= 7
        self.out.append(size)
        self.out += data

    def value(self, kind, value):
        if kind == 0:
            self.i32(value)
        elif kind in (1, 4):
            self.i32(len(value))
            for number in value:
                self.i32(number)
        elif kind == 2:
            self.f32(value)
        elif kind == 3:
            self.i32(len(value))
            for number in value:
                self.f32(number)
        elif kind == 5:
            self.out.append(1 if value else 0)
        elif kind == 6:
            data = base64.b64decode(value)
            self.i32(len(data))
            self.out += data
        elif kind == 7:
            self.text(value)
        elif kind == 8:
            self.table(value)
        elif kind == 9:
            self.out.append(value)
        elif kind == 10:
            self.out += struct.pack(">Q", value)
        elif kind == 11:
            self.i32(len(value))
            for number in value:
                self.out += struct.pack(">Q", number)
        else:
            raise Skip(f"type {kind}")

    def table(self, pairs):
        self.i32(len(pairs))
        for key, kind, value in pairs:
            self.text(key)
            self.out.append(kind)
            self.value(kind, value)


def remapped(pairs, objects, prototypes, model, children=False):
    out = []
    for key, kind, value in pairs:
        if kind == 0 and key == "protoTypeID":
            if value not in prototypes:
                raise Skip("missing prototype")
            value = prototypes[value]
        elif kind == 0 and key == "CubeModelId":
            value = objects.get(value, model)
        elif kind == 0 and children:
            if value not in objects:
                raise Skip("reference outside the item")
            value = objects[value]
        elif kind == 8:
            value = remapped(value, objects, prototypes, model, key == "ChildrenMap")
        out.append([key, kind, value])
    return out


def lookup(pairs, path):
    for key, kind, value in pairs:
        if key == path[0]:
            if len(path) == 1:
                return value if kind == 7 else None
            return lookup(value, path[1:]) if kind == 8 else None
    return None


def numbers(pairs, path, out):
    for key, kind, value in pairs:
        name = f"{path}.{key}"
        if kind in (0, 2, 9):
            out.append((name, kind, float(value)))
        elif kind == 3:
            for i, number in enumerate(value):
                out.append((f"{name}[{i}]", kind, float(number)))
        elif kind == 7:
            out.append((name, kind, float(len(value))))
        elif kind == 8:
            numbers(value, name, out)


def item_of(root, objects, children, prototypes):
    group, logic = ROOTS[root["type"]]
    order, stack = [], [root["id"]]
    while stack:
        wid = stack.pop()
        order.append(wid)
        if len(order) > MAX_OBJECTS:
            raise Skip("too many objects")
        stack.extend(sorted(children[wid], key=lambda child: (objects[child]["type"], objects[child]["transform"]), reverse=True))
    types = [objects[wid]["type"] for wid in order[1:]]
    if any(kind not in logic | {CUBE_MODEL} for kind in types) or not any(kind in logic for kind in types):
        raise Skip("unexpected children")
    category = group
    if group == "vehicle":
        found = {VEHICLES[kind] for kind in types if kind in VEHICLES}
        if len(found) != 1:
            raise Skip("vehicle kind")
        category = found.pop()

    ids = {wid: number for number, wid in enumerate(order, 1)}
    used = {}
    for wid in order:
        for pid in prototype_ids(objects[wid]["data"]):
            if pid in prototypes and pid not in used:
                used[pid] = len(used) + 1

    writer = Writer()
    writer.i32(len(used))
    models, cubes = [], 0
    for pid in used:
        scale, _, raw = prototypes[pid]
        parsed = cubes_of(raw)
        data = canonical(parsed)
        writer.i32(used[pid])
        writer.f32(scale)
        writer.i32(0)
        writer.i32(len(data))
        writer.out += data
        cubes += len(parsed)
        models.append((len(parsed), hashlib.sha256(model_blob(scale, parsed)).hexdigest()))

    writer.i32(len(order))
    model_id = next((ids[wid] for wid in order if objects[wid]["type"] == CUBE_MODEL), -1)
    name, stats = None, []
    for wid in order:
        obj = objects[wid]
        data = remapped([pair for pair in obj["data"] if pair[0] not in PLACEMENT], ids, used, model_id)
        transform = obj["transform"] if wid != root["id"] else [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0, *obj["transform"][7:]]
        writer.i32(ids[wid])
        writer.i32(ids.get(obj["parent"], -1) if wid != root["id"] else -1)
        writer.i32(obj["item"])
        writer.i32(obj["type"])
        for number in transform:
            writer.f32(number)
        writer.table(data)
        if obj["type"] in NAMES:
            name = name or lookup(data, NAMES[obj["type"]])
        numbers(data, str(obj["type"]), stats)
    writer.i32(0)
    writer.i32(0)
    model = max(models)[1] if models else ""
    return category, MAGIC + bytes(writer.out), cubes, (name or "").strip()[:100], model, stats


def items_in(batches):
    prototypes, objects = parse(batches)
    children = defaultdict(list)
    for obj in objects.values():
        children[obj["parent"]].append(obj["id"])
    found, skipped = {}, Counter()
    for root in objects.values():
        if root["type"] not in ROOTS:
            continue
        try:
            category, blob, cubes, name, model, stats = item_of(root, objects, children, prototypes)
        except (Skip, KeyError, ValueError, struct.error) as e:
            skipped[str(e)[:40]] += 1
            continue
        sha = hashlib.sha256(blob).hexdigest()
        entry = found.setdefault(sha, {"blob": blob, "category": category, "cubes": cubes, "names": Counter(), "model": model,
                                       "stats": stats})
        if name:
            entry["names"][name] += 1
    return found, skipped


def read_game(game):
    try:
        found, skipped = items_in(batches_of(get(game["urls"][0]), game["format"]))
        return found, skipped, None
    except Exception as e:
        return {}, Counter(), str(e)


def merge_limits(limits, stats):
    for name, kind, number in stats:
        entry = limits.get(name)
        if entry is None:
            limits[name] = [kind, number, number, 1]
        else:
            entry[1] = min(entry[1], number)
            entry[2] = max(entry[2], number)
            entry[3] += 1


def scan(shard, shards, limit):
    games = unique_games()
    mine = list(range(shard, len(games), shards))
    if limit:
        mine = mine[:limit]
    print(f"shard {shard}/{shards}: {len(mine)} of {len(games)}", flush=True)

    folder = f"out/item-blobs-{shard}"
    os.makedirs(folder, exist_ok=True)
    buckets = [open(os.path.join(folder, f"{bucket:x}.bin"), "wb") for bucket in range(BUCKETS)]
    items, limits, skipped, errors = {}, {}, Counter(), 0
    with ThreadPoolExecutor(8) as pool:
        results = pool.map(lambda index: (index, *read_game(games[index])), mine)
        for done, (index, found, missed, error) in enumerate(results, 1):
            errors += error is not None
            skipped.update(missed)
            for sha, item in found.items():
                merged = items.get(sha)
                if merged is None:
                    packed = zlib.compress(item["blob"], 9)
                    buckets[int(sha[0], 16)].write(bytes.fromhex(sha) + struct.pack(">I", len(packed)) + packed)
                    merge_limits(limits, item["stats"])
                    merged = items[sha] = {"category": item["category"], "cubes": item["cubes"], "model": item["model"],
                                           "names": Counter(), "games": []}
                merged["games"].append(index)
                merged["names"].update(item["names"])
            if done % 200 == 0:
                print(f"{done}/{len(mine)} maps, {len(items)} items", flush=True)
    for bucket in buckets:
        bucket.close()

    with open(f"out/items-{shard}.json", "w", encoding="utf-8") as f:
        json.dump({"maps": len(mine), "errors": errors, "skipped": skipped, "limits": limits, "items": items}, f,
                  ensure_ascii=False, separators=(",", ":"))
    print(f"shard {shard}: {len(items)} items, {errors} errors, skipped {dict(skipped)}")


def merged(paths):
    items, limits, maps, errors, skipped = {}, {}, 0, 0, Counter()
    for path in paths:
        with open(path, encoding="utf-8") as f:
            shard = json.load(f)
        maps += shard["maps"]
        errors += shard["errors"]
        skipped.update(shard["skipped"])
        for name, (kind, low, high, count) in shard["limits"].items():
            entry = limits.setdefault(name, [kind, low, high, 0])
            entry[1], entry[2], entry[3] = min(entry[1], low), max(entry[2], high), entry[3] + count
        for sha, item in shard["items"].items():
            entry = items.get(sha)
            if entry is None:
                entry = items[sha] = {**item, "names": Counter(), "games": []}
            entry["names"].update(item["names"])
            entry["games"].extend(item["games"])
    return items, limits, maps, errors, skipped


def search_database(words):
    if os.path.exists("out/item-search.db"):
        os.remove("out/item-search.db")
    db = sqlite3.connect("out/item-search.db")
    db.execute(f"PRAGMA page_size = {PAGE_SIZE}")
    db.execute("PRAGMA journal_mode = DELETE")
    db.execute("CREATE VIRTUAL TABLE item_search USING fts5(words, content='', detail='none')")
    db.executemany("INSERT INTO item_search(rowid, words) VALUES (?, ?)", words)
    db.execute("INSERT INTO item_search(item_search) VALUES ('optimize')")
    db.commit()
    db.execute("VACUUM")
    db.close()


def index(paths, build):
    games = unique_games()
    items, limits, maps, errors, skipped = merged(paths)
    with open("out/locations.tsv", encoding="utf-8") as f:
        locations = {sha: (int(number), int(offset), int(length)) for sha, number, offset, length in (line.split("\t") for line in f)}

    titles_by_game = {}

    def name(game):
        if game not in titles_by_game:
            titles_by_game[game] = repaired(games[game].get("name") or "")
        return titles_by_game[game]

    order = sorted((sha for sha in items if sha in locations), key=lambda sha: len(set(items[sha]["games"])), reverse=True)
    top, titled_games, words, models = [], set(), [], []
    cards = bytearray()
    for rank, sha in enumerate(order, 1):
        item = items[sha]
        samples = list(dict.fromkeys(item["games"]))
        number, offset, length = locations[sha]
        titled = next((game for game in samples if name(game)), samples[0] if samples else None)
        if titled is not None:
            titled_games.add(titled)
        cards += CARD.pack(bytes.fromhex(sha), len(samples), item["cubes"], CATEGORIES[item["category"]], 1, number, offset, length,
                           0 if titled is None else titled + 1)
        own = [text for text, _ in item["names"].most_common(3)]
        words.append((rank, " ".join(own + [name(game) for game in samples[:SAMPLES]] + ["zzcategory" + item["category"]])))
        models.append(item["model"])
        top.append({"sha256": sha, "pack": number, "offset": offset, "length": length})

    search_database(words)
    shutil.rmtree("out/item-cards", ignore_errors=True)
    os.makedirs("out/item-cards")
    chunk = CARDS_PER_FILE * CARD.size
    for number, start in enumerate(range(0, len(cards), chunk)):
        with open(f"out/item-cards/{number:03x}.bin", "wb") as f:
            f.write(cards[start : start + chunk])
    titles = [""] * (max(titled_games, default=-1) + 2)
    for game in titled_games:
        titles[game + 1] = name(game)
    with open("out/item-maps.json", "w", encoding="utf-8") as f:
        json.dump(titles, f, ensure_ascii=False, separators=(",", ":"))
    with open("out/item-models.json", "w", encoding="utf-8") as f:
        json.dump(models, f, separators=(",", ":"))
    with open("out/item-limits.json", "w", encoding="utf-8") as f:
        json.dump({name: {"type": kind, "min": low, "max": high, "count": count} for name, (kind, low, high, count) in sorted(limits.items())},
                  f, indent=1)

    s3 = client()
    base = build_prefix(build, PREFIX)
    upload_file(s3, base + "search.bin", "out/item-search.db", "application/octet-stream", IMMUTABLE)
    for card_file in sorted(os.listdir("out/item-cards")):
        upload_file(s3, base + "cards/" + card_file, os.path.join("out/item-cards", card_file), "application/octet-stream", IMMUTABLE)
    upload_file(s3, base + "maps.json", "out/item-maps.json", "application/json; charset=utf-8", IMMUTABLE)
    upload_file(s3, base + "models.json", "out/item-models.json", "application/json; charset=utf-8", IMMUTABLE)
    upload_file(s3, base + "limits.json", "out/item-limits.json", "application/json; charset=utf-8", IMMUTABLE)
    links = store_links(s3, base, ((rank, items[sha]["games"]) for rank, sha in enumerate(order, 1)), games, "item-")
    materials = {}
    if os.path.exists("out/materials/materials.json"):
        with open("out/materials/materials.json", encoding="utf-8") as f:
            materials = json.load(f)
        upload_file(s3, base + "atlas.png", "out/materials/atlas.png", "image/png", IMMUTABLE)

    counts = Counter(items[sha]["category"] for sha in order)
    latest = {
        "format": FORMAT,
        "kind": "items",
        "build": build,
        "maps": maps,
        "errors": errors,
        "items": len(order),
        "categories": {category: counts[category] for category in CATEGORIES},
        "images": len(top),
        "packs": PACKS,
        "search": {"path": "search.bin", "table": "item_search", "bytes": os.path.getsize("out/item-search.db"), "pageSize": PAGE_SIZE},
        "cards": {"path": "cards/", "record": CARD.size, "perFile": CARDS_PER_FILE},
        "titles": "maps.json",
        "models": "models.json",
        "limits": "limits.json",
        "links": links,
        "materials": {key: value for key, value in materials.items() if key != "colors"},
    }
    with open("out/latest.json", "w", encoding="utf-8") as f:
        json.dump(latest, f)
    with open("out/top.json", "w", encoding="utf-8") as f:
        json.dump({"build": build, "prefix": PREFIX, "models": top}, f)
    print(f"{maps} maps, {errors} errors, {len(order)} items {dict(counts)}, skipped {dict(skipped)}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser()
    p.add_argument("--shard", type=int, default=0)
    p.add_argument("--shards", type=int, default=1)
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--build", default="local")
    p.add_argument("--pack", default="")
    p.add_argument("--index", nargs="*")
    p.add_argument("--publish", action="store_true")
    args = p.parse_args()
    if args.pack:
        pack(args.pack, args.build, PREFIX)
    elif args.index is not None:
        index(args.index, args.build)
    elif args.publish:
        publish(PREFIX)
    else:
        scan(args.shard, args.shards, args.limit)
