import argparse
import gzip
import json
import os
import time
from collections import Counter
from datetime import datetime

import anthropic

from describe import CDN, cards, get, parse, render, submit
from meta import SITE_META

RETRY_PER_REQUEST = 25
WAIT_SECONDS = 4 * 3600


def batches(client, since):
    for batch in client.messages.batches.list(limit=100):
        if batch.created_at >= since:
            yield batch


def answer(text, ids, rows):
    if not text.lstrip().startswith("{"):
        return parse(text, ids)
    try:
        models = json.loads(text)["models"]
    except (ValueError, KeyError, TypeError):
        return {}
    return {e["id"]: [e["name"].strip(), e["type"], e["desc"].strip(), "broken" if e["broken"] else "",
                      e["rating"], ",".join(e["tags"])]
            for e in models if e.get("id") in rows and e.get("name", "").strip()}


def collect(client, since, rows):
    entries, stops, statuses = {}, Counter(), Counter()
    for batch in batches(client, since):
        statuses[batch.processing_status] += 1
        if batch.processing_status != "ended":
            print(f"{batch.id} {batch.processing_status} {batch.request_counts}", flush=True)
            continue
        for item in client.messages.batches.results(batch.id):
            result = item.result
            if result.type != "succeeded":
                stops[result.type] += 1
                continue
            stops[result.message.stop_reason] += 1
            first, last = map(int, item.custom_id[1:].split("-"))
            text = "".join(block.text for block in result.message.content if block.type == "text")
            for row, entry in answer(text, set(range(first, last + 1)), rows).items():
                entries.setdefault(row, entry)
    print(f"batches {dict(statuses)}, stop reasons {dict(stops)}, described {len(entries)}", flush=True)
    return entries


def wait(client, ids):
    deadline = time.time() + WAIT_SECONDS
    while ids and time.time() < deadline:
        states = Counter(client.messages.batches.retrieve(batch).processing_status for batch in ids)
        print(time.strftime("%H:%M"), dict(states), flush=True)
        if set(states) == {"ended"}:
            return
        time.sleep(60)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--since", required=True)
    p.add_argument("--retry", type=int, default=0)
    p.add_argument("--out", default="out/descriptions.json.gz")
    args = p.parse_args()
    since = datetime.fromisoformat(args.since.replace("Z", "+00:00"))

    latest = json.loads(get(CDN + "latest.json"))
    build = latest["build"]
    rows = cards(build, range(1, latest["models"] + 1))
    client = anthropic.Anthropic()
    site = json.loads(get(SITE_META))
    named = {int(row) for row, entry in site["rows"].items() if entry[0]} if site.get("build") == build else set()
    entries = collect(client, since, rows)
    for round in range(args.retry):
        missing = {row: entry for row, entry in rows.items() if row not in entries and row not in named}
        if not missing:
            break
        print(f"retry {round + 1}: {len(missing)} models without a description", flush=True)
        render(build, missing)
        wait(client, submit(missing, RETRY_PER_REQUEST))
        entries = collect(client, since, rows)

    out = {rows[row]["sha256"]: entry for row, entry in entries.items() if row in rows}
    missing = sorted(row for row in rows if row not in entries and row not in named)
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with gzip.open(args.out, "wt", encoding="utf-8") as f:
        json.dump({"build": build, "models": out}, f, ensure_ascii=False, separators=(",", ":"))
    with open("out/missing.json", "w", encoding="utf-8") as f:
        json.dump(missing, f)

    print(f"build {build}: {len(rows)} models, described {len(out)}, without description {len(missing)}")
    print("flags", Counter(e[3] for e in out.values() if e[3]))
    print("ratings", Counter(e[4] for e in out.values() if e[4]))
    print("types", Counter(e[1] for e in out.values()).most_common())


if __name__ == "__main__":
    main()
