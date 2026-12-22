"""Manual verification entry point. No task input or source HTML in logs."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import traceback
from collections import Counter
from pathlib import Path

from .batch import collect, journal
from .browser import Browser, require_hosted
from .discovery import explore, walk
from .envelope import publish
from .model import handle, url
from .state import seed, snapshot


def inspect_one(row):
    posts = row.get("posts", [])
    return {
        "state": row["status"],
        "checked_at": row.get("checked_at"),
        "signals": [
            k
            for k in ("name", "bio", "followers", "link", "photo_present")
            if (row.get(k) is not None if k == "followers" else row.get(k))
        ],
        "posts": len(posts),
        "types": dict(Counter(r["kind"] for r in posts)),
        "fields": {
            k: sum(r.get(k) is not None for r in posts)
            for k in ("text", "at", "likes", "replies", "reposts", "quotes", "shares", "reshares")
        },
        "with_media": sum(bool(r.get("attachments")) for r in posts),
    }


def check(config, client, mode, save=None):
    if mode == "views":
        items = config["urls"]
        if not 1 <= len(items) <= 50:
            raise ValueError("invalid size")
        out = {}
    else:
        owner = handle(config["owner"])
        row = client.load(owner)
        out = {"profile": inspect_one(row)}
        limit = 4
        if mode == "profile":
            out["snapshot"] = snapshot(row)
            limit = config.get("measure", 0)
            if type(limit) is not int or not 0 <= limit <= 50:
                raise ValueError("invalid limit")
        items = [url(owner, p["code"]) for p in row.get("posts", []) if p["kind"] == "original"][
            :limit
        ]
    if not items:
        return out
    with tempfile.TemporaryDirectory() as tmp, journal(Path(tmp) / "state") as db:
        seed(db, config.get("previous", []), items)
        checkpoint = None
        if save and mode in ("views", "profile"):

            def checkpoint(rows):
                save(dict(out, readings=rows))

            checkpoint([])
        r = collect(items, client.read, db, on_row=checkpoint)
        out.update(metrics=r.summary(), status=dict(Counter(x["status"] for x in r.rows)))
        if mode in ("views", "profile"):
            out["readings"] = r.rows
        else:
            lookup = {p["code"]: p for p in row.get("posts", [])}
            out["basis"] = dict(Counter(x.get("basis", "none") for x in r.rows))
            for k in ("likes", "replies", "quotes", "reposts", "reshares", "shares"):
                comparable = [
                    (x[k], lookup[x["code"]][k])
                    for x in r.rows
                    if k in x and k in lookup[x["code"]]
                ]
                out[k] = {
                    "present": sum(k in x for x in r.rows),
                    "compared": len(comparable),
                    "equal": sum(a == b for a, b in comparable),
                }
            out["unique_originals"] = len(items)
            out["approximate"] = sum(x.get("approx") is True for x in r.rows)
            if not r.stop:
                second = (
                    collect(items, client.read, db) if r.summary()["ok"] == len(items) else None
                )
                out["recheck_calls"] = second.calls if second else None
    return out


def execute(config, mode, save):
    started = time.monotonic()
    base = {"mode": mode, "run": os.environ["GITHUB_RUN_ID"], "version": os.environ["GITHUB_SHA"]}
    with Browser() as client:

        def record(data, done=False):
            save(
                dict(
                    base,
                    completed=done,
                    elapsed=round(time.monotonic() - started, 3),
                    data=data,
                    navigation_attempts=client.calls,
                    documents=client.documents,
                    requests=client.requests,
                    responses=client.responses,
                    halt=client.halt,
                    failures=client.failures,
                    listing_calls=client.listing_calls,
                )
            )

        if mode == "discovery" and config.get("walk") is True:
            if os.getenv("LISTINGS_ONLY") != "1":
                raise ValueError("stream requires listing job")
            client.positions = set()
            client.capture_page = config.get("capture_page")
            result = walk(config, client.search, record)
        elif mode == "discovery":
            loader = client.visible if config.get("visible_only") is True else client.load
            result = explore(config, client.search, loader, record)
        else:
            result = check(config, client, mode, record)
        record(result, True)


def main():
    require_hosted()
    config = json.loads(os.environ.pop("BATCH_SPEC"))
    if config["commit"] != os.environ["GITHUB_SHA"] or config["mode"] != os.environ["TASK"]:
        raise ValueError("config mismatch")
    if int(config["expires"]) < time.time():
        raise ValueError("expired")
    mode = config["mode"]
    if os.getenv("LISTINGS_ONLY") == "1" and (
        mode != "discovery"
        or config.get("listings_only") is not True
        or config.get("provided") is not None
    ):
        raise ValueError("listing input required")
    if os.getenv("SUPPLIED_ONLY") == "1" and (
        mode != "discovery" or not isinstance(config.get("provided"), dict)
    ):
        raise ValueError("missing input")
    if mode not in ("verify", "profile", "views", "discovery", "batch"):
        raise ValueError("invalid mode")
    output = Path(os.environ["RUNNER_TEMP"]) / "envelope.bin"

    def save(obj):
        publish(obj, config["public"], output)

    if mode == "batch":
        from .direct import process

        width = int(os.environ.get("WIDTH", "1"))
        if width != config.get("width", 1):
            raise ValueError("input width mismatch")
        if width == 1:
            process(config, save)
        else:
            from .partition import shard

            halt = shard(config, save, int(os.environ["SLOT"]), width)
            if halt and halt != "reader_error":
                with open(os.environ["GITHUB_OUTPUT"], "a") as out:
                    print("halt=1", file=out)
    else:
        execute(config, mode, save)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        lines = [
            f.lineno for f in traceback.extract_tb(exc.__traceback__) if "collector/" in f.filename
        ]
        print("Failure", type(exc).__name__, lines, file=sys.stderr)
        sys.exit(1)
