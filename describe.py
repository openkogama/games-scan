import argparse
import base64
import json
import os
import subprocess
import sys
import urllib.request

CDN = "https://cdn.openkogama.org/models/v2/"
MODEL = "claude-haiku-5-5"
PER_REQUEST = 50
BATCH_BYTES = 200_000_000
SIZE = 128

TYPES = ["object", "structure", "character", "building", "plant", "furniture", "vehicle", "decoration",
         "nature", "animal", "sign", "weapon", "food", "tool"]
TAGS = ["sci-fi", "cartoon", "fantasy", "game", "halloween", "modern", "city", "medieval", "parkour", "sports",
        "horror", "beach", "christmas", "pixel-art", "military", "farm", "space", "meme"]
EXAMPLES = """108|White modern house|building|White box house with flat roof.|||modern
235|Blue body part|object|Dark blue blocky torso piece.|broken||
351|Red hovercar|vehicle|Red and gray futuristic hover vehicle.|||sci-fi
537|Blue head piece|object|Blue round head with yellow beak.|||
841|Scattered black pieces|object|Small black fragments with red dots.|broken||
1069|Orange tribal totem|decoration|Black and orange chevron totem figure.|||
1571|White striped building|building|White building with black stripes.|||modern
1950|Mario|character|Mario in red cap and blue overalls with fireball.|||game,cartoon
2408|Blood splatter|decoration|Red blood splash on the ground.||mature|horror
3031|Blue roof mansion|building|Yellow house with blue roofs.|||
3844|Red rod|object|Thin red bar.|||
3853|Palm tree|plant|Small palm with brown trunk.|||beach
3884|Black egg chair|furniture|Dark curved chair on wooden base.|||
4286|Mickey Mouse|character|Black mouse in red shorts from behind.|||cartoon
4459|Black box|object|Tall dark block.|||
4759|Gothic hall walls|structure|Tan walls with arched windows.|||
4855|Drum kit|object|Red drum set with cymbals.|||
4948|Layered pine tree|plant|Green stepped cone tree.|||
4962|Dead branch|nature|Bare brown branch.|||"""

SYSTEM = f"""You name and describe 3D models for the OpenKogama model catalog. OpenKogama is a fan archive of KoGaMa, a browser game where players build everything from colored cubes. Each image is a small preview render of one model made of cubes, on a transparent background.

For every image, write one line with the id written right before that image, in this form:
id|name|type|desc|flags|rating|tags

- name: 1 to 4 words, sentence case, what the model is, the way a player would search for it. Use a color only when it helps tell similar models apart.
- type: one of {", ".join(TYPES)}.
- desc: one short sentence, at most 60 characters, ending with a period. Colors, parts, shape. Do not repeat the name word for word.
- flags: "broken" when the render is empty, unreadable, or only a loose fragment of something bigger; otherwise empty.
- rating: "hidden" for nazi symbols, nudity or sexual content; "mature" for blood and gore, a woman in a bikini, or an obscene gesture; otherwise empty.
- tags: empty, or one or two of {", ".join(TAGS)} joined with a comma, only when the theme is clear.

Never use the | character inside a field. Write in English. Output only the lines, nothing else. Examples:
{EXAMPLES}"""


def get(url):
    for attempt in range(3):
        try:
            return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "games-scan"}), timeout=120).read()
        except Exception as e:
            error = e
    raise RuntimeError(error)


def cards(build, wanted):
    from models import CARD, CARDS_PER_FILE
    wanted = set(wanted)
    rows = {}
    for part in sorted({(row - 1) // CARDS_PER_FILE for row in wanted}):
        data = get(f"{CDN}builds/{build}/cards/{part:03x}.bin")
        for at in range(0, len(data) - CARD.size + 1, CARD.size):
            row = part * CARDS_PER_FILE + at // CARD.size + 1
            if row in wanted:
                sha, maps, cubes, scale, image, number, offset, length, titled = CARD.unpack_from(data, at)
                rows[row] = {"sha256": sha.hex(), "pack": number, "offset": offset, "length": length}
    return rows


def catalog(shard, shards, limit):
    latest = json.loads(get(CDN + "latest.json"))
    first, last = latest["images"] + 1, latest["models"]
    total = last - first + 1
    start = first + total * shard // shards
    end = first + total * (shard + 1) // shards
    if limit:
        end = min(end, start + limit)
    return latest["build"], start, end, cards(latest["build"], range(start, end))


def render(build, rows):
    os.makedirs("out", exist_ok=True)
    with open("out/describe.json", "w", encoding="utf-8") as f:
        json.dump({"build": build, "models": list(rows.values())}, f)
    subprocess.run([sys.executable, "render.py", "--catalog", "out/describe.json", "--size", str(SIZE),
                    "--out", "out/describe-images"], check=True)


def request(ids, images):
    content = []
    for row in ids:
        content.append({"type": "text", "text": f"id {row}"})
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": images[row]}})
    content.append({"type": "text", "text": f"Write the {len(ids)} lines."})
    return {
        "model": MODEL,
        "max_tokens": 8000,
        "thinking": {"type": "disabled"},
        "output_config": {"effort": "low"},
        "system": SYSTEM,
        "messages": [{"role": "user", "content": content}],
    }


def parse(text, ids):
    entries = {}
    for line in text.splitlines():
        parts = [p.strip() for p in line.strip().split("|")]
        if len(parts) < 4 or not parts[0].isdigit() or int(parts[0]) not in ids or not parts[1]:
            continue
        row, name, kind, desc = parts[:4]
        rest = [x.strip() for part in parts[4:] for x in part.split(",")]
        rating = next((x for x in rest if x in ("hidden", "mature")), "")
        tags = list(dict.fromkeys(x for x in rest if x in TAGS))[:2]
        entries[int(row)] = [name, kind if kind in TYPES else "object", desc, "broken" if "broken" in rest else "",
                             rating, ",".join(tags)]
    return entries


def submit(rows, per_request=PER_REQUEST):
    import anthropic
    images = {}
    for row, entry in rows.items():
        path = os.path.join("out/describe-images", entry["sha256"] + ".png")
        if os.path.exists(path):
            with open(path, "rb") as f:
                images[row] = base64.standard_b64encode(f.read()).decode()
    ordered = sorted(images)
    if ordered:
        print(f"rows {ordered[0]}-{ordered[-1]}: {len(rows)} models, {len(images)} rendered", flush=True)
    client = anthropic.Anthropic()
    pending, size, batches = [], 0, []

    def send():
        nonlocal pending, size
        if pending:
            batch = client.messages.batches.create(requests=pending)
            batches.append(batch.id)
            print(f"batch {batch.id} {len(pending)} requests", flush=True)
        pending, size = [], 0

    for at in range(0, len(ordered), per_request):
        ids = ordered[at:at + per_request]
        size += sum(len(images[row]) for row in ids) + 8000
        pending.append({"custom_id": f"m{ids[0]}-{ids[-1]}", "params": request(ids, images)})
        if size > BATCH_BYTES:
            send()
    send()
    return batches


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--shard", type=int, default=0)
    p.add_argument("--shards", type=int, default=1)
    p.add_argument("--limit", type=int, default=0)
    args = p.parse_args()
    build, start, end, rows = catalog(args.shard, args.shards, args.limit)
    render(build, rows)
    submit(rows)


if __name__ == "__main__":
    main()
