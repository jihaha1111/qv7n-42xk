"""Carry only timestamped, allow-listed measurements between short-lived jobs."""

import json
import math
import time

from .model import handle, integer, target, url

COUNTS = ("likes", "replies", "reposts", "quotes", "reshares", "shares")
KINDS = {"original", "self_reply", "reply", "reply_unknown", "unknown"}
BASES = {"matched_id", "description", "accessibility", "label", "document"}


def snapshot(row):
    """Record identity and numeric evidence, never raw text or media links."""
    name = handle(row["user"])
    out = {"user": name, "checked_at": row.get("checked_at"), "status": row["status"], "posts": []}
    if integer(row.get("followers")) is not None:
        out.update(followers=row["followers"], approx=bool(row.get("approx")))
    for post in row.get("posts", ()):
        if post["user"] != name or post["kind"] not in KINDS:
            raise ValueError("identity mismatch")
        code = post["code"]
        kept = {
            k: post[k]
            for k in (*COUNTS, "at", "attachments", "images", "videos")
            if integer(post.get(k)) is not None
        }
        out["posts"].append(
            dict(kept, user=name, code=code, url=url(name, code), kind=post["kind"])
        )
    return out


def seed(db, prior, items, *, now=None, ttl=1800):
    """Restore only successful exact-key rows within the original freshness window."""
    now = time.time() if now is None else now
    targets = {target(item) for item in items}
    if not isinstance(prior, list) or len(prior) > 100:
        raise ValueError("prior size")
    best = {}
    for old in prior:
        if old.get("status") != "ok":
            continue
        key = (old.get("user"), old.get("code"))
        if key not in targets:
            continue
        stamp = old.get("measured")
        if (
            type(stamp) not in (int, float)
            or not math.isfinite(stamp)
            or not 0 <= now - stamp < ttl
        ):
            continue
        uri = url(*key)
        if (
            old.get("url") != uri
            or integer(old.get("views")) is None
            or type(old.get("approx")) is not bool
            or old.get("basis") not in BASES
        ):
            raise ValueError("invalid prior")
        keep = {
            k: old[k]
            for k in ("user", "code", "measured", "status", "url", "views", "approx", "basis")
        }
        keep.update({k: old[k] for k in COUNTS if integer(old.get(k)) is not None})
        if uri not in best or best[uri]["measured"] < stamp:
            best[uri] = keep
    with db:
        db.executemany(
            """INSERT INTO readings(key,ts,payload) VALUES(?,?,?)
         ON CONFLICT(key) DO UPDATE SET ts=excluded.ts,payload=excluded.payload WHERE excluded.ts>readings.ts""",
            [(k, v["measured"], json.dumps(v)) for k, v in best.items()],
        )
    return len(best)
