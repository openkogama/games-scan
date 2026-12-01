import argparse
import gzip
import json
import os
from collections import Counter
from datetime import datetime

import anthropic

from describe import catalog, parse


def batches(client, since):
    for batch in client.messages.batches.list(limit=100):
        if batch.created_at >= since:
            yield batch


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--since", required=True)
    p.add_argument("--out", default="out/descriptions.json.gz")
    args = p.parse_args()
    since = datetime.fromisoformat(args.since.replace("Z", "+00:00"))

    build, start, end, rows = catalog(0, 1, 0)
    client = anthropic.Anthropic()
    entries, stops, statuses, missing = {}, Counter(), Counter(), []
    found = 0
    for batch in batches(client, since):
        found += 1
        statuses[batch.processing_status] += 1
        if batch.processing_status != "ended":
            print(f"{batch.id} {batch.processing_status} {batch.request_counts}", flush=True)
            continue
        for item in client.messages.batches.results(batch.id):
            first, last = map(int, item.custom_id[1:].split("-"))
            result = item.result
            if result.type != "succeeded":
                stops[result.type] += 1
                missing.append([first, last, result.type])
                continue
            stops[result.message.stop_reason] += 1
            text = "".join(block.text for block in result.message.content if block.type == "text")
            got = parse(text, set(range(first, last + 1)))
            entries.update(got)
            if len(got) < 50 and last - first + 1 >= 50:
                missing.append([first, last, len(got)])

    out = {rows[row]["sha256"]: entry for row, entry in entries.items() if row in rows}
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with gzip.open(args.out, "wt", encoding="utf-8") as f:
        json.dump({"build": build, "models": out}, f, ensure_ascii=False, separators=(",", ":"))
    with open("out/missing.json", "w") as f:
        json.dump(missing, f)

    print(f"batches {found}: {dict(statuses)}")
    print(f"stop reasons: {dict(stops)}")
    print(f"catalog rows {start}-{end - 1}: {len(rows)}")
    print(f"described {len(out)}, without description {len(rows) - len(out)}")
    print(f"requests with fewer than 50 lines: {len(missing)}")
    print("flags", Counter(e[3] for e in out.values() if e[3]))
    print("ratings", Counter(e[4] for e in out.values() if e[4]))
    print("types", Counter(e[1] for e in out.values()).most_common())


if __name__ == "__main__":
    main()
