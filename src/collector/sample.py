"""Generated records. No outbound traffic."""

import json
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from .batch import collect, journal, split, unique
from .export import csv_result, sample_batches
from .model import target, url
from .parse import metrics, profile

OWNER = "sample_07"


def doc(data):
    return '<script type="application/json">' + json.dumps(data) + "</script>"


def post(i, reply=False):
    return {
        "pk": str(i + 100),
        "user": {"username": OWNER, "full_name": "Sample", "follower_count": 12},
        "code": f"S{i:05}",
        "text_post_app_info": {
            "reply_to_post_id": "100" if reply else None,
            "direct_reply_count": 0,
        },
        "like_count": i,
        "caption": {"text": f"Fixture {i}"},
        "taken_at": 1730000000 + i,
    }


def fixture():
    rows = [post(i, i % 2 == 1) for i in range(6)]
    return profile(doc({"items": rows}), OWNER)


def cost(key):
    return 1 + (int(target(key)[1][1:]) * 17) % 9


def mock(key, unit=0):
    u, c = target(key)
    i = int(c[1:])
    if unit:
        time.sleep(cost(key) * unit)
    return metrics(doc([dict(post(i), public_view_count=i * 317)]), u, c)


def example():
    p = fixture()
    items = [r["url"] for r in p["posts"] if r["kind"] == "original"]
    with TemporaryDirectory() as d, journal(Path(d) / "state") as db:
        r = collect(items, mock, db)
        return {
            "batches": sample_batches(p, r.rows, time.time()),
            "csv": csv_result(OWNER, r.rows, "240101"),
        }


def benchmark(parallel=1, shard=None, unit_ms=5):
    keys = [url(OWNER, f"S{i:05}") for i in range(240)]
    raw = keys + keys[::2] + [k + "?x=1" for k in keys[::4]]
    todo = unique(raw)
    buckets = split(todo, parallel, cost)
    n = parallel
    if shard is not None:
        if not 0 <= shard < len(buckets):
            raise ValueError("bad index")
        todo = buckets[shard]
        n = 1
    else:
        todo = [k for b in buckets for k in b]
    start = time.perf_counter()
    with TemporaryDirectory() as d, journal(Path(d) / "state") as db:
        first = collect(todo, lambda k: mock(k, unit_ms / 1000), db, parallel=n)
        fresh = time.perf_counter() - start
        warm = collect(todo + [todo[0]], mock, db, parallel=n)
        delta = collect(todo + [url(OWNER, f"S{240 + (shard or 0):05}")], mock, db, parallel=n)
    ids = [int(r["code"][1:]) for r in first.rows]
    correct = sum(row["views"] == i * 317 for row, i in zip(first.rows, ids, strict=True))
    if not (
        len(todo) == len(set(ids)) == first.calls == correct
        and warm.calls == 0
        and delta.calls == 1
    ):
        raise RuntimeError("benchmark failed")
    return dict(
        parallel=parallel,
        shard=shard,
        raw=len(raw),
        unique=len(keys),
        cold=first.calls,
        warm=warm.calls,
        delta=delta.calls,
        ids=ids,
        correct=correct,
        elapsed=round(fresh, 4),
        simulated_ms=round(sum(map(cost, todo)) * unit_ms),
    )
